# Agent Bridge Usage Reference

**English** | [한국어](https://github.com/firejune/AgentBridge/blob/main/docs/ko/usage.md)

A local CLI for real-time peer-to-peer correspondence across AI coding agents. Requires Python 3.10+ and uses only the Python standard library over Unix domain sockets on macOS and Linux — no third-party packages, API keys, or network ports required.

The broker keeps owner-private routing in `routes.json` and bounded correspondence in `correspondence.json`. Restart restores captured messages and delivery state without replaying delivery. Credentials, signed tokens, provider diagnostics and event streams remain in memory. See [correspondence storage](#correspondence-storage-issue-94).

## Registration ownership

`register` protects each `(project, name)`: another transport, session UUID or canonical workspace is refused with `Route name is already in use; use a different name`. Same names in different projects are independent. Exact-binding retries return the existing route without rewriting it. An omitted `--executable` preserves the old value; an explicitly different executable is also refused. Existing channels and message routes stay pinned.

Claude Desktop `/clear` keeps the sidebar row but gives the conversation a new session UUID. `register NAME --session NEW` then moves the existing `claude-peer` route to it, with the same project, name, workspace and executable, when Desktop's metadata proves the change: no live process claims the old UUID, exactly one Desktop session names it, and every metadata copy of that session is readable, lists the old UUID in `priorCliSessionIds` and has `NEW` as `cliSessionId`. A stopped process alone is not proof, because Desktop pauses idle sessions. The result adds `previous_session` and `moved_channels`: active channels the route owns move in the same write, each with a new generation, so read the generation again before the next `channel-bind` or `channel-close`. Pending direct mail moves only when its kept `wakes` show the old session could not be reached; it is not pushed, so run `deliver ID`. Channel mail and submitted, dispatching or uncertain messages stay where they are. Without the proof the conflict error says why and how to release the name. If the new session already has another route name, drop the old one with `close NAME` (no `--archive`) instead; it accepts the same proof, terminates nothing and writes no Desktop metadata. The move needs the updated broker.

New-session registration commands check an occupied name before opening a session; the broker still checks atomically at final registration. In the Codex result, a known final conflict preserves the created session with `registered: false` and `uncertain: false`; an ambiguous registration write stays uncertain. Neither path automatically removes the registration or retries it. This protection requires the updated broker; client preflight does not reserve a name.

## Architecture

```mermaid
flowchart LR
    subgraph Live["Live Session Participants (Direct Push · No Polling)"]
        C["Claude Code / Desktop<br/>(claude-peer)"]
        X["Codex / ChatGPT Desktop<br/>(codex)"]
        A["Antigravity IDE & Desktop<br/>(agy)"]
    end
    B(("In-Memory Broker<br/>Unix socket"))
    W["CLI Participants<br/>(realtime · watch)"]

    C <-->|"send / ask / reply<br/>peerProtocol 1"| B
    X <-->|"send / ask / reply<br/>IPC steer-turn"| B
    A <-->|"send / ask / reply<br/>SendAgentMessage + NEXT_INVOCATION"| B
    W <-->|"send / reply / watch"| B
```

Distinguish broker receipt from model execution completion. `watch` prints events to a connected CLI stream; by itself it does not inject a turn into a running conversation. Register live Claude, Codex, and Antigravity (IDE & Desktop) sessions with `claude-peer`, `codex`, and `agy` respectively to **push directly into the peer's active turn or idle conversation**. Running a `watch` polling loop inside a live agent session is an anti-pattern — reserve `watch` for `realtime` CLI workers.

## Getting Started

Start the broker in one terminal. The default socket path is `~/.local/share/agent-bridge/bridge.sock` with owner-only permissions (`0600`).

```bash
bridge_cli="$HOME/.agents/skills/agent-bridge/scripts/bridge.py"
python3 "$bridge_cli" serve
```

Register participants and bind project channels:

```bash
python3 "$bridge_cli" register codex-agent --project my-app --transport codex --session CODEX_UUID --discover
python3 "$bridge_cli" register claude-agent --project my-app --transport claude-peer --session CLAUDE_UUID --discover
python3 "$bridge_cli" register agy-agent --project my-app --transport agy --session AGY_UUID --discover

python3 "$bridge_cli" channel-bind modal-view --project my-app --owner codex-agent --description 'Modal UI & responsive layout'
python3 "$bridge_cli" channel-bind game-logic --project my-app --owner claude-agent --description 'Core rules & state contracts'
python3 "$bridge_cli" channel-bind motion-rig --project my-app --owner agy-agent --description 'Rigging & render verification'
python3 "$bridge_cli" channels --project my-app
python3 "$bridge_cli" ping
```

`channels` reports the owner, description, bound session, generation number, and current subscriber count. Subscriber count does not indicate whether an AI model is actively working; `active` means the channel accepts new requests.

A process lock prevents two brokers from sharing the same socket. Stop the broker with `stop` or `Ctrl-C`:

```bash
python3 "$bridge_cli" stop
```

To run an isolated broker instance, pass an explicit temporary `--socket` to every command and `serve --state-dir /absolute/private/state` to the server. Never stop a shared broker for testing.

## Real-Time Correspondence

Live sessions registered with `claude-peer`, `codex`, or `agy` receive messages automatically via direct push on `send`, `ask`, and `reply`. `realtime` CLI participants first subscribe to a channel with `watch` to receive JSON Lines events (ready once the initial `subscribed` event prints):

```bash
python3 "$bridge_cli" watch --project my-app --channel modal-view
```

Ask a question from the sender (`ask` prints the request ID first and waits for the reply):

```bash
python3 "$bridge_cli" ask --project my-app --from-channel game-logic --channel modal-view \
  --key hp-contract-001 --file - --timeout 60 <<'MESSAGE'
Please review the health state contract.
Follow the project guidelines and reply with the view-layer requirements without modifying files in this step.
MESSAGE
```

The receiver responds to the request ID from another shell invocation:

```bash
python3 "$bridge_cli" ack REQUEST_ID
python3 "$bridge_cli" progress REQUEST_ID --note 'Checking view rendering conditions'
python3 "$bridge_cli" reply REQUEST_ID --key hp-contract-response-001 --file - <<'MESSAGE'
We need current and max values; a single change event is enough to refresh the view.
MESSAGE
```

- `ack` sets status to `received` and `progress` sets `in_progress`. Neither counts as a reply or triggers auto-responses.
- `reply` uses the return route captured on the original request. Replying to a reply ID continues the same `conversation`.
- `send` takes the same arguments as `ask` without waiting. You can wait later with `wait REQUEST_ID --timeout 60`.
- When `ask` or `wait` times out, it exits with code 2 (`timed_out: true`). It does not cancel the request; run `wait` again on the same ID to collect a late reply.
- Reuse the same `--key` when retrying a send. Reusing a key with different payload parameters is rejected. Idempotency keys survive restart while their message or opt-in compact receipt remains retained.
- Inspect queued or retained messages with `inbox`, `show`, and `conversation`:

```bash
python3 "$bridge_cli" inbox --project my-app --channel modal-view
python3 "$bridge_cli" show REQUEST_ID
python3 "$bridge_cli" conversation REQUEST_ID
```

## Disconnection, Retention & Reconnection

Every `watch` event carries the broker `instance` UUID and a monotonic `seq` number. Reconnect within the same broker run using the last processed sequence number:

```bash
python3 "$bridge_cli" watch --project my-app --channel modal-view \
  --instance BROKER_INSTANCE_UUID --after LAST_PROCESSED_SEQ
```

- **Event window**: The broker keeps the most recent 1,024 events in memory. Out-of-range cursors or stale broker instances are rejected; re-check `channels` and `inbox` when that happens.
- **Message size & retention**: Individual message bodies are limited to 32 KiB UTF-8. `serve --max-messages 2048` sets the message retention capacity. With TTL disabled, at capacity the oldest eligible terminal message is evicted before accepting a new send or reply:
  - `done`: explicitly completed with `resolve --state done --note ...`.
  - `answered`: a bridge reply has been recorded.
  - `failed`: a definite dispatch failure, not an uncertain outcome.
- **Protected messages with TTL disabled**: `pending`, `dispatching`, `submitted`, `received`, `in_progress`, and `uncertain` are unfinished and never evicted. The current reply parent, active waits, and terminal replies needed by an unfinished or actively waited parent are also protected. If no eligible message remains, sends/replies fail with `In-memory message limit reached: no evictable terminal messages`.

## Opt-in correspondence TTL (issue #105)

TTL retention is opt-in with `serve --retention-ttl`. Leaving the flag off keeps the existing retention policy. It separates delivery state from the lifetime of an explicitly one-way message or request. `submitted` and `received` records are removed 24 hours after `created`, whether legacy or new and whether ACKed or not. This is a retention deadline, not evidence that the work completed.

- `send --one-way` explicitly declares that no reply is expected. `send` and `ask` also accept `--reply-deadline SECONDS` (positive seconds, at most 604800), mutually exclusive with `--one-way`. This deadline is independent of `ask`/`wait --timeout`. A local wait timeout still does not cancel a request.
- Deadline intent works with TTL enabled or disabled. An explicit request exposes `request_status` (`open`, `answered`, `completed`, or `expired`), `reply_deadline_at` (epoch seconds), and `late_reply`. Expiry preserves the delivery state. An expired pending request cannot be claimed for delivery. The refusal is visible. While the request remains retained, a late reply uses the captured return route and leaves the request expired. After hard removal, its ID has no retained correlation for a late reply.
- Eligible explicitly one-way or completed bodies have a 24-hour TTL. One-way age starts at proven delivery. Completed age starts at completion. The separate creation-age rule removes `submitted` and `received` records outright. It takes precedence over one-way and reply-deadline body compaction. Compact lookup/deduplication receipts retain the original identity and frozen routing for seven days from `compacted_at`, with a separate limit of 8192 receipts. An active child or wait can protect a compact receipt beyond seven days. A compact lookup returns `body_expired: true`, an empty `body`, `body_sha256`, `body_chars`, `body_bytes`, `body_ttl_anchor_at`, `compacted_at` and `lookup_expires_at`. It does not recover the original text.

Hard removal deletes the active record and its matching idempotency keys. It leaves no compact receipt and consumes no compact-receipt capacity. Subsequent lookup and reply correlation by that ID are unavailable. Reusing its key can create a new message, so do not treat a missing record as permission to retry an ambiguous delivery. The exact parent of a post currently being committed, a live waiter on the row or its reply parent, and unrecovered provider control/source references needed for retry safety remain protected. ACK, deadlines and parent-child relations alone do not delay this removal.

`body_ttl_anchor_at` is the immutable qualifying timestamp in epoch seconds. Late reply completion does not move this body-retention anchor.

- `pending`, `dispatching`, `uncertain`, `in_progress`, active waits and dependent replies/work retain their existing protection outside the `submitted`/`received` hard-removal rule. That rule also spares a close request until its archive is verified (#403). The message capacity stays bounded by `--max-messages` (default and TTL maximum 2048). An oversized compact record remains a full message with protection reason `compact_record_too_large`. TTL never deletes protected or unexpired work to make room. If these occupy all capacity, a new send/reply is visibly refused.

Legacy terminal records without a transition timestamp use conservative bounds. An `answered` record uses a correlated reply creation time. A `done` record uses an existing ACK timestamp. Otherwise it uses a persisted `retention_adopted_at` baseline. The separate `submitted`/`received` rule uses creation age without marking work complete. An active provider-retry episode remains protected.

Plan before enabling or restarting a shared broker.

```bash
# Read offline counts without changing the live broker or checkpoint.
python3 "$bridge_cli" retention --dry-run --state-dir /absolute/private-state --max-messages 2048
# Read counts including live wait protection on the updated running broker.
python3 "$bridge_cli" retention --live
# Enable only after reviewing capacity and coordinating the restart.
python3 "$bridge_cli" serve --retention-ttl
```

Both planners return counts only, including `legacy_adoptions`, `would_remove`, `would_compact`, `would_forget`, `free_slots_after`, `admission_blocked` and protection-reason counts. `would_remove` counts creation-aged `submitted`/`received` records separately from body compaction. A prepare-mode plan predicts these removals but does not execute them. The offline plan reports `live_waiters_visible: false`. Its estimates are upper bounds because it cannot see live waiters. Review the live counts before rollout. If there is no immediate headroom, hold strict TTL rollout. Do not delete protected rows or relabel legacy deliveries. If missing legacy completion timestamps are the blocker, coordinate a restart with `serve --retention-prepare` instead.

Preparation is mutually exclusive with `--retention-ttl`. Startup, each 60-second maintenance tick and admission may persist conservative adoption timestamps without TTL deletion, while existing capacity admission/terminal eviction remains in force. Keep preparation active while the 24-hour body age elapses. Then check `retention --live` again and activate strict TTL only when it reports immediate headroom. Otherwise resolve or drain work through its normal lifecycle. The live summary reports `retention_mode` (`legacy`, `prepare`, `ttl`) and `retention_prepare_enabled`.

Preserve a private copy of the checkpoint before preparation or the first explicit-intent send. The first save with explicit one-way/deadline intent or compact receipts writes a version-2 checkpoint. Timestamp-only preparation stays version 1. Once that happens, do not start an older binary against it. The updated reader with the flag off preserves compact receipts. Turning the flag off does not restore expired bodies.

## Routing Storage and Opt-In launchd

`serve --state-dir PATH` stores `routes.json` beneath an owner-private directory (`0700`, file `0600`). Without this option, the socket path's suffix is replaced by `.state` (default: `~/.local/share/agent-bridge/bridge.state/`). Every registration, route removal (`unregister`, used by `close`), channel bind, and channel close atomically writes an allowlisted snapshot (`routes.json`).

- **Routing snapshot fields**. Project/name, transport, session UUID, workspace, optional executable, channel ownership/description/generation/active flag and pinned route. Correspondence has a separate checkpoint described below. Provider tokens, discovered peer sockets and PIDs are excluded from both.
- **Startup validation**:
  - `claude-peer`: requires the exact live registry UUID/PID/protocol, owned socket, and matching workspace.
  - `agy`: requires its exact live trajectory and workspace.
  - `codex`: revalidates saved identity without requiring live Desktop ownership at startup. A route whose workspace is gone is kept only if the saved UUID and canonical path still match.
  - `realtime` / `claude`: validates UUID/workspace syntax and existence only.
- **Opt-in macOS `launchd` service**: Supervision is **off by default**. Inspect a generated per-user plist before installing:

```bash
python3 "$bridge_cli" --socket /absolute/private/bridge.sock install-service \
  --state-dir /absolute/private/state --plist /absolute/review/agent.plist --generate-only \
  --retention-prepare
plutil -lint /absolute/review/agent.plist
```

For owner-approved installation, run `install-service` without `--generate-only` (writes `~/Library/LaunchAgents/com.agent-bridge.broker.SOCKET_HASH.plist` and calls `launchctl bootstrap gui/UID PLIST`). Because `KeepAlive` restarts the broker after `stop` or `SIGTERM`, use `uninstall-service` to keep a supervised broker down.

`install-service` accepts mutually exclusive `--retention-prepare` and `--retention-ttl` flags and places the selected mode in the generated broker arguments. Omit both for legacy mode. The review path above is outside `~/Library/LaunchAgents`. `--generate-only` never calls `launchctl`. Installation refuses to overwrite an existing plist. To change a supervised broker mode, coordinate its maintenance window, review a new plist at a separate path, then use `uninstall-service` and install the reviewed configuration with the selected mode. Uninstall recognizes either known mode flag. It rejects arbitrary appended arguments.

Strict TTL rollout through the private MCP facade requires an updated facade runtime as well as the broker. The updated facade maps a definite capacity refusal to `failed`/`BACKEND_UNAVAILABLE` with a capacity explanation and releases the session. Ambiguous disconnect handling is unchanged. This requires no MCP tool schema change. Update any pinned facade deployment before enabling strict TTL. An observing operation also ends as `failed`/`BACKEND_UNAVAILABLE` and releases the session when its reply is definitively absent, or when a previously delivered message is confirmed absent in the same broker epoch. Network failures and epoch ambiguity remain `unknown`. The facade never resends automatically.

## Session Discovery, Opening & Handoff

Discovery commands work even when no broker is running and never trigger model turns:

```bash
python3 "$bridge_cli" sessions --cwd /path/to/workspace
python3 "$bridge_cli" sessions --provider claude --search 'feature'
python3 "$bridge_cli" sessions --provider codex --limit 100
python3 "$bridge_cli" sessions --provider codex --with-model
python3 "$bridge_cli" sessions --provider agy --cwd /path/to/workspace
python3 "$bridge_cli" session codex SESSION_UUID
python3 "$bridge_cli" session claude SESSION_UUID
python3 "$bridge_cli" session agy SESSION_UUID
```

The default list omits the `model` field. Use `--with-model` to read live model details for each discovered session. `--no-model` explicitly selects the default and is mutually exclusive with `--with-model`.

| Provider | Discovery Mechanism | Scope |
| --- | --- | --- |
| **Claude** | `claude agents --json --all` & `~/.claude/sessions/*.json` | Active conversations and completed background sessions tracked by the CLI |
| **Codex (shared)** | `codex app-server proxy` metadata query | Conversations and runtime state known to the shared app-server |
| **Codex (saved)** | Temporary `codex app-server --stdio` metadata query | Unarchived CLI conversations (`unknown` runtime status for other apps) |
| **Antigravity (`agy`)** | Local `language_server` / `agy --hub` (`GetAllCascadeTrajectories` & `GetConversationMetadata`, skipping `--enable_lsp`) | Live workspace conversations (`running`/`idle`) across Antigravity IDE and Desktop |

### 1. Opening & Registering Antigravity Sessions (`agy`)

```bash
# Standalone creation (Desktop by default, or IDE with --host ide):
python3 "$bridge_cli" open --provider agy [--host ide] --cwd /path/to/workspace \
  --title "Motion Worker" --model claude-opus-4-6-thinking

# Create and register in one step:
python3 "$bridge_cli" register agy-worker --project my-app --transport agy \
  --new [--host ide] --cwd /path/to/workspace --title "Motion Worker"
```

- **Desktop (default)**: Calls `StartCascade` and `UpdateConversationAnnotations` on the Desktop `language_server` (`--app_data_dir antigravity`), links the workspace to its matching Desktop project (`~/.gemini/config/projects/*.json`) when present, and initializes `customAgentSpec` (`builtinAgent.defaultAgent` + `planModel`) so a 0-step session wakes and runs its first turn when a bridge message is pushed.
- **IDE (`--host ide`)**: Creates the conversation on the IDE hub server (`agy --hub`, preferring the window whose `--add-dir` matches `--cwd`, or legacy `--app_data_dir antigravity-ide`) with `workspaceUris`. Idle orphaned `agy --hub` processes (`ppid == 1`) are automatically reaped during discovery so stale processes do not hijack IDE session creation or status reporting.

### 2. Opening & Registering Claude Sessions (`claude-peer`)

```bash
# Desktop (opens prefilled composer; waits for user Enter):
python3 "$bridge_cli" open --provider claude --cwd /path/to/workspace --title "First message"
python3 "$bridge_cli" register claude-worker --project PROJECT --transport claude-peer \
  --new --cwd /path/to/workspace --title "First message" --timeout 300

# IDE (autonomous; no human step required):
python3 "$bridge_cli" open --provider claude --host ide --cwd /path/to/workspace [--ide antigravity-ide|vscode|cursor]
python3 "$bridge_cli" register claude-worker --project PROJECT --transport claude-peer \
  --new --host ide --cwd /path/to/workspace --timeout 120
```

- **Desktop**: Opens `claude://code/new?folder=<cwd>&q=<title>&source=url_external` and waits for a single new live record under `--cwd` with `entrypoint == "claude-desktop"` and `hostSessionId: "local_…"` (ignoring the short-lived probe CLI spawned after workspace trust). Pressing Enter remains a human step.
- **IDE (`--host ide`)**: Focuses/opens the workspace window via the IDE CLI (`antigravity-ide`, `code`, or `cursor`), waits 3 s, and opens `<scheme>://anthropic.claude-code/open`. The extension opens a new conversation tab whose CLI starts immediately (`entrypoint == "claude-vscode"`, `peerProtocol == 1`) without requiring Enter. If a new record appears under another folder, it fails immediately as `stray` without registering. While the owner's `policy.json` has `"open_locks": ["claude/ide"]`, both commands refuse before the IDE is touched.

### 3. Opening & Registering Codex Desktop Sessions (`codex`)

```bash
python3 "$bridge_cli" open --provider codex --cwd PATH --title "Worker" --model MODEL \
  [--register codex-worker --project PROJECT]
python3 "$bridge_cli" register codex-worker --project PROJECT --transport codex \
  --new --cwd /path/to/workspace --title "Worker" --model MODEL --timeout 180
```

- **Desktop adoption**. Codex `open` and `register --new` create one saved thread and verify its identity before Desktop adoption. A reachable IPC transport uses exact-owner readback and requires Full Access with approval policy `never`. When the default IPC socket is missing or refuses connection, the local CLI can use the signed Desktop app and its default queue store. Queue-wake preflight requires the signed app to declare the `codex` URL scheme and its bundled CLI’s `queue --help` to advertise `--thread`, `--message`, and `--disable`. The observed app version and build are diagnostic only. An explicit IPC endpoint and remote MCP creation still require the IPC handshake before creation. On the queue path, the bridge submits one authorized startup prompt and wakes the exact thread. Success requires that queued turn to complete with the requested model. The result reports `adoption_mode: "desktop-queue-wake"`, `wake_turn_id`, and the turn’s effective `permission_settings`. The bridge does not replay creation, queue submission, or wake after an ambiguous outcome.
- **Desktop queue wake permissions.** Add `"codex_desktop_wake_permissions": "workspace-write"` to the existing JSON object in the local operator’s `<state-dir>/policy.json`. Both local commands use `--state-dir` when supplied and otherwise derive the policy directory from the broker socket. Use the exact value `"workspace-write"` or omit the key. This policy applies when `open` or `register --new` creates a new local Codex Desktop thread and selects queue wake.

  Desktop reads settings saved in the rollout when it wakes the thread. The bridge materializes the rollout and uses `thread/settings/update` to save `:workspace` with approval policy `on-request` before queueing the startup prompt. The profile allows writes in the exact workspace and default OS temporary locations, with network access restricted. The exact queued turn must confirm `:workspace`, `workspaceWrite` with `networkAccess: false`, and `on-request`. Use `permission_settings` for the queued turn’s actual permissions and `creator_settings` for the creation process. The saved permissions carry forward to subsequent queue turns on the same thread until its settings change.

  With the key omitted, the bridge saves Full Access with `never` for new queue-wake threads. In that default flow, a recognized restricted wake with `readOnly` or `workspaceWrite` and `on-request` reports `CODEX_DESKTOP_WAKE_RESTRICTED`. IPC adoption still requires Full Access with `never`. Sending a queue notice to an existing thread uses that thread’s settings.

- **Model selection**. The precedence is `--model` > `AGENT_BRIDGE_CODEX_MODEL` > `policy.json` `defaults.codex` > `gpt-6.3-astra`.
- **Reasoning effort**. `--effort LEVEL` sets the reasoning effort of a new Codex session (for example `high`). The level must be one that the chosen model advertises, or nothing is created. The result's `effort` is what the wake turn ran with, and a different effort fails the open. Without the flag, the session follows the Codex config.
- **Duplicate guard**: When `--title` is provided, ordinary `open --provider codex` scans unarchived saved threads for the exact title and resolved `cwd` and refuses duplicates with `stage: "duplicate"` (`existing_sessions`). Pass `--new` (`open --new` or `register --new`) to bypass duplicate checking.
- **Envelope fields**: Emits a single JSON object containing `created`, `adopted`, `registered`, `uncertain`, `adoption_mode`, `wake_turn_id`, `stage`, `error`, `registration_error`, `warning`, `session`, `owner`, `url`, `model`, `model_source`, `creator_settings`, `permission_settings`, `permission_settings_source`, `settings_update`, and `existing_sessions`. Never automatically repeat a failed or `uncertain` creation. When a thread was created and no route points at it, the result's `recovery` names the exact thread and the one command that binds it (`register NAME --project P --transport codex --session UUID --discover`). When the requested name is taken, `route_conflict` gives the holder's transport, session and workspace, and nothing is created. An unreachable broker is reported as such before any thread exists.

The rollout observer uses the native saved path for each registered Codex thread and checks its workspace and rollout identity. A terminal `task_complete.error` exposes `last_turn_error: {code, turn_id, at}` in `routes` and in `show ID` for the matched message until a later clean turn completes. An errored collaborator is visible from the registered parent's record as `collab_agent_errored`. The observer reads the parent's rollout only. A saved rollout carried `task_complete.payload.error.codex_error_info == "usage_limit_exceeded"`. For this error, the observer may also include UTC `resets_at` from a structured error, an exhausted same-turn usage window, or a recent exhausted Codex usage sample. Missing completions and empty usage alone produce no error report.

Only the most recent completed turn in rollout order is eligible for a notice. With an exact IPC turn receipt or a broker-corroborated queue pointer in the rollout, the bridge sends the last correspondent one one-way `codex_turn_error` notice with fixed text and the provider code. For a collaborator notice, the parent turn must have completed. The broker reserves the notice before using the existing push path and never retries it. Provider messages and details stay out of the notice. Zstandard archives require Python's optional `compression.zstd` to read and verify the content. The observer uses the same `--codex-failure-interval` setting as live failure observation. Rollout evidence does not authorize Resume.

Codex provider failure observation checks every registered Codex thread, with 10 seconds between passes. Configure `serve --codex-failure-interval SECONDS` (`0` disables observation). It pins the registered thread, current Desktop owner and latest terminal turn, and requires an idle runtime, the latest turn's `failed` completion and a matching terminal error with `willRetry: false`. Known network/stream failures produce one normalized `provider_failure_detected` notice to the originating message's frozen return route. Inspect the owner's `inbox`, then `show ID`, or read the notice through the MCP inbox. The original task keeps its state. Completed tool calls remain eligible for detection.

The notice records `observed_at`, the turn ID and failure kind. `failed_at` is derived from turn start plus duration when available and carries `failure_time_source: turn_duration`, otherwise it is null. Provider text, tool output and Desktop owner metadata stay out of the notice/checkpoint. Native capacity retries stay with the app. Observation resumes from registered routes after a broker restart. With no task in flight, the notice goes to the last retained sender to that route. If no sender remains in bounded correspondence, it stays in the registered thread's own inbox. Deduplication survives restart while the notice remains in bounded correspondence. Missing owners, unsupported snapshots and inactivity provide no provider-failure signal.

Codex recovery uses the native Resume continuation with the existing thread ID, empty `input`, `turnTrigger: "resume_interrupted_task"` and inherited thread settings. The bridge has no composer. It omits `additionalContext` and marks writing-block context prepared, matching Resume with an empty composer. The default minimum delays are 15/30/60 seconds before up to 3 accepted attempts. Configure `serve --provider-retry-backoff 15,30,60 --provider-retry-cap 3`. A shorter schedule reuses its last delay. Polling can add one observation interval, and policy is fixed for each failure episode.

Before each write, recovery rechecks the pinned owner, latest failed turn and input fingerprint, idle state, terminal `willRetry: false`, outstanding requests and tool completion. Completed tool calls are allowed. A newer turn, intervening input, owner change or started call without output stops with `provider_retry_unsafe`. Each attempt is reserved durably before IPC and appears as a `provider_retry` k/N message in the original detection notice's conversation. Accepted attempts count toward `provider_retry_exhausted` when the cap's continuation also fails. An ambiguous write, or restart with an unresolved reservation, stops as `provider_retry_uncertain` and is never resent. A later completed or interrupted turn resets the counter. Aliases of the same Codex thread share the counter. Normalized reservation/count/fingerprint metadata persists privately with correspondence, while the notice and event bodies stay immutable. Active episode counters remain protected from retention until reset. A known lost correspondence checkpoint stops recovery as `provider_retry_uncertain`.

Antigravity (`agy`) provider failure observation checks every registered `agy` route with one `GetAllCascadeTrajectories` poll per live server every 10 seconds (`serve --agy-failure-interval SECONDS`, `0` disables observation) and fetches the tail step (`GetCascadeTrajectorySteps`, `stepOffset = stepCount - 1`) only when the trajectory is `IDLE` and `stepCount` changed. Internal retry attempts (`1–8`, while `RUNNING` or without `shouldShowUser: true`) are ignored. Terminal user-visible errors (`shouldShowUser: true`, `CORTEX_STEP_STATUS_DONE`, no trailing step) are deduplicated by `(sid, step_index, errorId)` with correlation `agy:<step_index>`: a terminal step matching `WAKE_ELIGIBLE_ERROR_SUBSTRINGS` (`"http2: timeout awaiting response headers"`) arms the shared `15/30/60` s, cap `3` retry policy (`provider_retry` k/N, `provider_retry_exhausted`, `provider_retry_unsafe`, `provider_retry_uncertain`) and wakes via `wake_session` (empty-items `SendUserCascadeMessage` with `NEXT_INVOCATION`), while any other terminal `shouldShowUser: true` error records `provider_failure_detected` only and does not wake. With or without an in-flight message, notices go to the last retained sender to that route (or the route's own inbox if no sender remains). If `stepCount` has not advanced and `status` is not `RUNNING` on the next poll window after a wake, the monitor records `provider_retry_uncertain` and never double-wakes. In-memory tail-step caches reset on broker restart.

### 4. Session Handoff
To reach an existing Codex thread, send to its registered route as usual. If the default IPC socket is missing or refuses connection and the queue checks pass, the bridge uses the official `codex queue` to enqueue a notice for that thread. Desktop can process the notice when the exact thread is eligible to start an idle turn; the wake loads an unloaded one.

Project channels act as stable addresses. Agent registration and channel binding are separate, and each channel binding tracks its own generation counter:

```bash
python3 "$bridge_cli" register codex-agent --project my-app --transport codex --session NEW_SESSION_UUID --discover
python3 "$bridge_cli" channel-bind modal-view --project my-app --owner codex-agent \
  --description 'Modal UI & responsive layout' --expect-generation 1
```

Handoff succeeds only when `--expect-generation` matches the current generation. New requests route to the new generation, while existing in-flight requests keep their original return routes. Close a channel with `channel-close modal-view --project my-app --expect-generation 2`.

## Live Push & Delivery Mechanics

`codex`, `claude-peer`, and `agy` push automatically during `send`, `ask`, and `reply`, and can be retried explicitly with `deliver` if left `pending`. Idle dedicated `claude` CLI sessions are dispatched explicitly via `deliver`.

- **Claude (`claude-peer`)**:
  - Re-reads `~/.claude/sessions/<pid>.json` for the registered `sessionId`, confirming the PID is alive, `peerProtocol == 1`, and `messagingSocketPath` exists.
  - Writes two JSON lines (`{"type":"auth","token":<peerToken>}` and `{"type":"user","message":{...},"session_id":<sessionId>,...}`) and closes the socket. The `peerToken` is read in memory only.
  - Uses at most 5 seconds for peer connect, write and the expected empty EOF combined. For `deliver ID --timeout SECONDS`, broker lookup, claim, peer I/O and a definite pre-write failure report share the caller's budget. After a possible write, the broker finish request has its own 10-second limit, even if the caller's budget has elapsed.
  - Returns `submitted` with a `pushed` event on clean EOF. A definite pre-write error returns `pending` with a `push_failed` event. Once the write starts, a write or shutdown error, a missing EOF, or unexpected response bytes records `uncertain` if the broker confirms the finish. These failures exit 1.
  - If the guarded claim reply is lost before the client touches the peer socket, the client waits until the claim admission deadline and makes one release request with a separate 2-second limit. A broker may only release the live `dispatching` reservation with the exact client token and admission deadline. Expired claims cannot be admitted, and a broker restart clears live claim ownership. A confirmed release exits 1 with `push_failed: true` and leaves the message `pending` with a `push_failed` event. The client never sends the peer frame on this path.
  - Older brokers explicitly refuse the guarded claim operation before the CLI falls back to their legacy claim. If that legacy reply is lost, its reservation stays protected. When a claim, release or finish remains unconfirmed, the CLI exits 1 with `id`, `stage` (`claim`, `claim-release` or `finish`) and `uncertain: true`. Use `show ID` to inspect the recorded message state.
  - When the session has no live record, it is woken once first (see "Waking an Idle-Closed Claude Session") inside the same budget, leaving 5 seconds for the push, and pushed once if its inbox appears. Any failure or interrupt before the peer write (lookup, wake, frame) returns the message to `pending` with a `push_failed` event; only a possible write records `uncertain`.
- **Codex (`codex`)**:
  - If saved metadata confirms that the exact Codex recipient is archived, the CLI reports `state: "failed"` and `reason: "archived"` and exits 1 before contacting Desktop. `send`, `ask`, `reply` and `deliver` keep the failed message and its reason across broker restarts. `deliver --dry-run` reports the reason without changing the message. If saved metadata is unavailable, the selected delivery path applies its own checks.
  - On the IPC path, if the exact Desktop owner lookup times out, is unavailable or finds no owner supporting untrusted input, delivery stays `pending`. The CLI and MCP report the specific outcome and also report a missing workspace when the exact saved workspace can be verified missing. The bridge does not reopen the thread or resend the message automatically.
  - Connects to the exact registered thread owner over `CODEX_HOME/ipc/ipc.sock` (or `AGENT_BRIDGE_CODEX_IPC`).
  - Delivers peer bodies as standalone `toolOutput` (`agent_bridge`), calling `thread-follower-steer-turn` first to join an active turn and falling back to `thread-follower-start-turn` only when inactive.
  - The bridge uses the Desktop queue path when the default IPC socket is missing or refuses connection, the signed bundled Codex CLI and the verified single local Desktop owner share the default queue store, and the default local broker socket is in use. The Desktop queue path enqueues a fixed notice containing only the bridge message UUID. The notice carries the retrieval command and UUID. The retrieved envelope supplies the peer provenance, and the recipient acts within existing user authorization. It shares the Desktop owner’s queue store and never uses `--resume`. A thread can consume the notice when eligible to start a turn; the wake request loads an unloaded one. An interrupted thread may leave it queued. When queue-wake preflight passes, both regular and close handoff notifications request one wake for the exact recipient after confirmed queue acceptance, with `wake_requested` and, when false, `wake_reason` in the receipt. Queue acceptance (`delivery_path: "codex-desktop-queue"`) does not confirm that the thread woke or read the body. Ambiguous writes are never retried automatically.
  - When the Desktop queue is attempted and refuses a delivery before submission, the CLI and MCP report the queue-side cause. The CLI stores it in the pending message note and reports it again on `deliver ID`. `routes` reports an informational `cwd_warning` when the registered directory is gone. Queue eligibility still requires the exact saved UUID and path to match the registered route and the Desktop queue owner to be verified. In a Desktop build 33106 measurement, one disposable registered thread completed a single queued marker turn, the queue was empty afterward, and the directory stayed absent. A Desktop queue ownership refusal in CLI or MCP delivery or queued archival reports the holders’ PIDs, verified roles, parent PIDs, and elapsed times when available.

    A Desktop queue CLI signature refusal keeps its existing summary and reports one cause: `requirement_not_met` when codesign exits unsuccessfully, or `probe_error` for other probe failures.

    Read-only queue checks (codesign, lsof, ps, the saved-config read and `codex queue --help`) run to completion with no time limit of their own: their results refuse, their duration does not. While one is still running, the bridge prints one progress line to stderr every 15 seconds with the stage and elapsed seconds. CLI Codex open and register --new default to 300 seconds for the whole command, and queued self-archive keeps its close `--timeout`; very slow checks still count against those. After queue acceptance, only the Desktop wake `open` request is bounded (10 seconds). `ping` keeps a 2-second bound for its owner check and reports `codex_delivery.path` `checking` with `queue owner check still running (STAGE, SECONDS s)` when it has not finished; the close-operator dry run reports `checking` after 10 seconds. ChatGPT Dot and a runner’s browser tool may share the queue store: `ping` still reports `desktop-queue`. A `checking` ping never blocks a delivery, which makes its own checks.

    The queue submit itself (`codex queue --thread ... --message ...`) also runs to completion: the bridge never kills it on time, prints the same progress line while it runs, and decides acceptance from its exit code and receipt. Interrupting it leaves the delivery `uncertain`. Codex open and register --new give each app-server step (`thread/start`, `thread/name/set`, `thread/read`, `thread/settings/update`) what is left of the whole-command `--timeout` instead of a per-step limit, and a failed step keeps its cause in the error, such as `Codex thread/name/set timed out`.

    Delivery, queued archive, and open recheck competing queue holders for up to 10 seconds. The recheck only reads the holder list, and a recheck read that returns after the window still decides. The queue operation can proceed once a fresh check verifies Desktop as the sole holder. A persistent conflict is refused with the observed holder list.
  - From the addressed thread run `python3 "$bridge_cli" receive-codex MESSAGE_ID`. The read checks the exact broker ID, frozen Codex destination and ambient `CODEX_THREAD_ID`, and returns the message ID, sender, peer provenance and `text`: the same envelope, body and reply command (or one-way note) that direct delivery hands the thread. It confirms a read of retained dispatched correspondence (next item). The broker makes the claimed `dispatching` message readable from the exact addressed Codex thread before submitting the queue notice. `receive-codex` reads it immediately without waiting for `submitted`, sleeping, or retrying. The command distinguishes socket access denial, other connection failure, an unusable broker response, invalid input, and why addressed correspondence cannot be received (not dispatched yet, already complete, archived, expired, or a close handoff). Unknown message IDs and messages for a different thread share the same no-match error. A restricted automatic Desktop turn may be unable to connect to the local Unix socket even though it received the notice. Native close handoffs use a separate control request. From the enrolled operator chat, claim it with `close-operator`.
  - On the Desktop queue path, `submitted` records queue acceptance. The ordinary queue read confirms retrieval. A read after `submitted` moves the message to `received` with the existing note (“Codex received the message from the queue notice”). An early read during `dispatching` records retrieval, then queue acceptance moves the message to `received` without a note on that transition. `marked_received` reports whether the read command itself moved the message to `received`. A retained queue message in `answered` or `done` returns `already_handled: true` without text. Stop processing it. A message in `received` or `in_progress` still returns its body if there is no recorded queue read. Existing retrieved markers, including those saved by older builds, return `already_retrieved: true` without text for unsettled messages. Older queue notices and explicit `--reread` use the best-effort acknowledgement path. `show ID` adds `read_by_recipient` for a Codex route, derived by the CLI: `false` while `submitted`, `true` from `received` on. A message that stays `submitted` has queue acceptance recorded and no confirmed read. The marker does not change retention: a Codex message's `delivered_at` is already set at `submitted`.
  - Agent Bridge opens Codex's `state_5.sqlite` read-only and never writes it (#212). An accepted task no longer initializes the native sidebar `preview`, and delivery results carry no `preview` field.
- **Antigravity (`agy`)**:
  - Verifies the exact `conversationId` and workspace against the local `language_server` / `agy --hub` ConnectRPC (`GetAllCascadeTrajectories` / `GetConversationMetadata`).
  - Injects `<SYSTEM_MESSAGE>` (`MESSAGE_PRIORITY_HIGH`) via `SendAgentMessage` so `running` turns steer on the next step without interruption, and calls an empty `SendUserCascadeMessage` (`MESSAGE_DELIVERY_STRATEGY_NEXT_INVOCATION`) when `idle` or waiting on background tasks/subagents so the session wakes immediately without a synthetic user prompt.
- **Dedicated Claude CLI (`claude`)**:
  - ⛔ **Never use `--transport claude` on a live session** — it spawns a duplicate CLI process. Use `claude` only for idle dedicated CLI sessions (`deliver` runs `claude --resume UUID` in read-only `plan` mode).
- **Blocked deliveries**. `show` and CLI `inbox` include `blocked_by: {id, state, since}` and a `pending behind <id> since <time>` note when another message to the same transport and session is `dispatching` or `uncertain`. A refusal to claim a queued message names both message IDs. An older checkpoint may have `since: null`. The guard also covers aliases to the same session. Verify that the originating delivery client has stopped and inspect the blocker and the exact receiving session before resolving it. The broker never expires or replays the blocker automatically.
- **Explicit retry & manual resolution**:

```bash
python3 "$bridge_cli" deliver MESSAGE_ID --dry-run
python3 "$bridge_cli" deliver MESSAGE_ID --timeout 180

# After verifying whether an uncertain message arrived in the target session:
python3 "$bridge_cli" resolve MESSAGE_ID --state submitted --note 'Confirmed in target session'
python3 "$bridge_cli" resolve MESSAGE_ID --state pending --note 'Confirmed not received and prior run exited'
python3 "$bridge_cli" resolve MESSAGE_ID --state done --note 'Completed'
```

### Codex in-turn correspondence

`bridge.py codex-hook install` previews the same `PreToolUse` entry used for
cooperative stop. Add `--apply` to install it into the selected
`$CODEX_HOME/hooks.json`. Check the entry with `codex-hook status`, or remove it
with `codex-hook uninstall --apply`. Review and trust the hook when prompted by
Codex. Use the same installed Agent Bridge build for the hook, queue submission,
broker and receiving CLI. If the hook and broker use incompatible mail protocols,
the hook handles cooperative stop and mail falls back to the Desktop queue.

At a covered call the hook has 250 ms to check for a stop request or unread
Desktop-queue correspondence for the exact registered route or active channel
pin. A pending stop takes priority over a correspondence offer. Correspondence
routed to the Desktop queue becomes eligible after the adapter verifies that
path, before native enqueue, while `dispatching` or `submitted`. Existing queued
rows from older senders continue through the normal queue. IPC messages and native close handoffs use their existing paths.

The hook previews mail in order. A denial containing the selected peer
envelopes offers correspondence to the current turn and preserves the original
peer provenance. The model acts within existing user authorization. Each denial
is at most 4,096 UTF-8 bytes and covers at most eight messages. A message that
fits better in a new batch waits for a later covered call. A long first message gets a clipped body and a command to reread
the full retained text. An unavailable broker, invalid preview, timeout, or a
queue read that wins the race leaves the covered call free to proceed.

In Code Mode, a nested tool denial rejects the tool promise. The model sees
the denial reason if the surrounding code includes it in the tool output. The
pinned Codex test catches and prints the rejection to make the reason visible.
[Codex CLI `rust-v0.171.0-alpha.13.2` nested hook test](https://github.com/openai/codex/blob/rust-v0.171.0-alpha.13.2/codex-rs/core/tests/suite/hooks.rs#L4265-L4333).

The broker records the offer once per message, leaving the ordinary Desktop
queue read available. A reply based on a visible offer can move the original
message directly to `answered` without a hook `received` event.

Use matching denial text already visible in the current turn. If the whole
denial was hidden or lost, use the ordinary `receive-codex MESSAGE_ID` read,
which still offers the body if no queue read or settlement is recorded. Keep
the read result visible. Stop processing the message if it returns
`already_handled: true`. If neither a matching denial nor a read result is visible, the queue
pointer permits one retry of that same read. End the turn if the hook asks you
to stop. If the queue returns the body again, match the message ID and skip
work already done. Repeating work can duplicate replies, tool calls, or other
side effects.

If a visible denial says its body was clipped, run
`receive-codex MESSAGE_ID --reread` in the exact addressed thread to recover the
full retained text, including after a concurrent ordinary read or settlement.
Manual rereads require shell access to the broker Unix socket, which a restricted
workspace-write turn can deny. A thread without a covered call still receives
its notices through the Desktop queue. [Codex PreToolUse behavior](https://github.com/openai/codex/blob/rust-v0.171.0-alpha.13.2/codex-rs/hooks/src/events/pre_tool_use.rs).

## Models: Read, Switch, Policy

`model NAME --project P [--set M]` is a single provider-neutral command over per-transport adapters (`scripts/models.py`):

| Provider | Read | Switch (`model NAME --project P --set M`) | New-Session Model |
| --- | --- | --- | --- |
| **Antigravity (`agy`)** | Last generator's `plannerConfig` (`GetCascadeTrajectoryGeneratorMetadata`, tail only via `generatorMetadataOffset`) | Idle only; sends empty `SendUserCascadeMessage` + `cascadeConfig` preserving existing planner fields (`knowledgeConfig`, etc.) with `requestedModel` updated. Runs one real turn (2–8 generators, 10–90 s) and reports `generators_spent` / `busy_after` | `open` / `register --new --model` (Desktop server, or IDE server with `--host ide`) |
| **Claude (`claude-peer`)** | Transcript newest assistant `message.model` | **Desktop**: Relayed through a `command_post` route configured in `policy.json` (`{"command_post": {"claude": "<route>"}}`), which calls `mcp__ccd_session_mgmt__set_session_model` and replies with `bridge-model-reply: {"model", "changed", "applies"}`. **VS Code / IDE**: `unsupported (STOP)` | `unsupported (STOP)` — select in the composer or IDE picker |
| **Codex (`codex`)** | Exact Desktop owner's resumed **NEXT-TURN settings** (`latestThreadSettings`). If the default local IPC socket is missing or unserved, reports the last recorded model from the exact Desktop rollout (`turn_context`), with its source. | Validates advertised model in `model/list`, sends `{model: M}` via `thread-follower-update-thread-settings` to the exact owner, and verifies readback without interrupting an active turn (`codex-model` is a deprecated UUID alias) | `open` / `register --new`: `--model` > `AGENT_BRIDGE_CODEX_MODEL` > `policy.json` `defaults.codex` > `gpt-6.3-astra` |

## Closing a Session

```bash
python3 "$bridge_cli" close NAME --project PROJECT --retro-file /absolute/retro.txt [--archive] [--keep-route] [--timeout SECONDS]
python3 "$bridge_cli" close --archive --session UUID --provider agy [--timeout 10]
python3 "$bridge_cli" close NAME --project PROJECT --retro-file /absolute/retro.txt --archive --handoff
python3 "$bridge_cli" close NAME --project PROJECT --finish CLOSE_ID --expect-session UUID
```

Plain `close` stops or detaches the session and removes its route unless you pass `--keep-route`. Use `--archive` to archive the exact session as part of closing. When an Antigravity (`agy`) session's route and worktree have already been removed, `close --archive --session UUID --provider agy` archives the idle conversation directly by UUID without requiring a registered route or existing workspace directory.

Run `close NAME --project PROJECT --archive --remove-worktree [--landed-in PR_OR_SHA] --retro-file FILE` from outside the runner's worktree. The flag requires a registered route and is incompatible with `--keep-route` and `--handoff`. You can pass `--remove-worktree` and optional `--landed-in` to `--finish` for a pending Codex archive. Worktree cleanup starts after verified close and route removal, including verified archival when requested. See [Removing worktrees](#removing-worktrees).

With `--remove-worktree`, a running Antigravity turn is checked again until it becomes idle or the `--timeout` budget expires. This applies only to a refusal before the provider sends an archive request.

After archive is confirmed, the broker removes eligible retained correspondence for the exact session, including aliases, and expires inbox snapshots affected by removal. Provider transcripts remain available. Ordinary close preserves correspondence. Direct archive with `--keep-route` still cleans correspondence. Before direct archive, the CLI checks broker support and active delivery, continuation and wait. Any of those active operations blocks archive. Cleanup matches the frozen transport, UUID and workspace at either endpoint. Activity that races archive and uncertain deliveries are protected. Cleanup and route removal are separate writes. Archive succeeds when the provider archive and requested route operation are confirmed and only uncertain correspondence is retained. The cleanup receipt still reports `retained`, `complete: false` and `active_retained: 0`. Exit 1 reports retained active or unclassified correspondence, unconfirmed cleanup, or unconfirmed route removal alongside the confirmed archive result. The CLI leaves retries to the caller.

| Transport | Plain close | With direct `--archive` |
| --- | --- | --- |
| `claude-peer` | Sends `SIGTERM` to the exact registered CLI process | Archives supported Desktop sessions and re-reads the flag for 5 s |
| `agy` | Detaches an idle conversation | Archives the conversation and checks readback |
| `codex` | Detaches the route | Checks and archives the workspace-matched subtree, with native Desktop handoff for the root when enabled |
| `realtime` / `claude` | Removes the route | — |

On a Claude Desktop session, direct archive writes `isArchived: true` to the session's `claude-code-sessions/**/local_*.json` metadata and re-reads it for 5 s. The running app keeps each session in memory and its debounced save (1 s, 3 s while running) rewrites that file, so an outside write can be lost. If a re-read shows the flag gone or the file unreadable, close reports `archived: false`, `status: archive_unconfirmed` and `archive_incomplete: true` with what was read in `note`, exits 1 and keeps the route. Archive that session in the app, then run the same `close` again: when no CLI process runs the session and every Desktop metadata copy reads `isArchived: true`, close reports `status: already_archived`, terminates and writes nothing, and removes the route. A session that `/clear` replaced has the same way out with plain `close`: on the proof `register` uses, it reports `status: superseded` and `successor_session`, terminates nothing, writes no Desktop metadata and removes the route unless it owns an active channel. `--archive` is refused for it and `--remove-worktree` keeps the worktree, because the conversation continues under the new UUID. A flag that survives the window is reported archived, and a later app save of that session can still revert it.

### Removing worktrees

Explicit `close --remove-worktree` checks the linked worktree containing the route's original working directory. `wt remove PATH` checks one worktree by path or `<repo>/<agent>-<issue>` under the managed root. Both require an owned, clean, unused worktree and successful discovery. An open PR or a PR closed without merging blocks automatic removal of its branch. Close excludes the exact closed provider and session pair from the live-session check. Both commands exempt the calling session from the owner liveness check when its provider and session ID match the owner record. The caller's working directory and open files are still checked.

Automatic landing proof includes a merged PR head that contains the runner's `HEAD`, such as a squash-merged train whose later commits edited the same files. `--landed-in PR_OR_SHA` (`#N`, `N`, PR URL, or squash merge / PR head SHA) requires the specified PR to be merged and its head to contain the assessed tip. An ancestry refusal identifies both SHAs. Detached worktrees also require exact ancestry on the origin base.

If automatic landing proof is the only missing check for an eligible branched worktree, explicit removal creates or reuses the local Git ref `refs/bridge/closed/<full-tip-oid>` before removing the worktree. The ref preserves the tip and its ancestors. A ref collision refuses removal. To recover a branch, run `git branch recovered <retained_ref>` in the same repository. Confirm the recovery ref before using it in any other checkout.

`wt remove` returns `{path, branch, removed, reason?}`. `close` includes that object as `worktree`. Retention adds `retained_ref`, `retained_tip` and `retention_reason` once the ref is confirmed, even if a later operation fails. Git checks the worktree again at removal and the CLI deletes the branch ref only at the assessed tip. Branch configuration entries remain in Git config. If the worktree was removed but branch deletion failed, the result includes `worktree_removed: true`, `removed: false` and a reason. A branch that advanced stays at its new tip. Removal refusals exit 1, and `wt remove` also prints `refused: <path>: <reason>` on stderr.

`wt sweep` keeps unproven worktrees and checks the repository's retained refs even when their worktrees are gone. It previews `retained_refs` rows with `repo`, `ref`, `tip`, `base`, `base_tip` and `action` (`keep` or `expire`). Retention expires on exact commit ancestry from the configured local origin tracking branch, regardless of age. Configure it with `--base BRANCH` for `origin/BRANCH`. An absent explicit base keeps the refs. The default is `origin/HEAD`, then `origin/main`, then `origin/master`. Sweep uses that local Git ref and its exact commit, and ignores replacement history.

`wt sweep --apply` verifies the same base SHA and deletes the same retained tip in one Git ref transaction. The transaction requires direct refs and both assessed SHAs. A planned expiry reports `result.expired` and a `result.reason` on refusal or dry run. The summary counts `retention_expirable`, `retention_expired` and `retention_keep`. An apply with a failed planned removal or expiry exits 1.

### Codex archive sweep

```bash
(umask 077; python3 "$bridge_cli" archive-sweep --cwd-prefix /absolute/workspace > archive-manifest.json)
python3 "$bridge_cli" archive-sweep --apply --manifest archive-manifest.json
```

The default command reads the broker routing snapshot and reads the native SQLite database. While Codex has the database open, the read is one read-only transaction on the original, which stays consistent beside the writer (#424). When the WAL or shared-memory file is missing, it queries an owner-private temporary copy instead, so SQLite creates bookkeeping files only in the temporary directory; it then refuses to generate a manifest if the source changes during copying or a rollback journal exists. It does not start Codex or send broker requests. `--cwd-prefix` is an absolute, resolved path matched by component and checked for descendants as well as roots. Omit it to survey the entire store. The manifest lists IDs, titles, working directories, last activity (Unix seconds), reasons, descendant sets and refusals. Keep it private. Review it before applying. Apply verifies the SHA-256 digest of the manifest body, binds it to the store, routing directory and scope, and rechecks the reviewed groups. The digest detects edits to the reviewed data and is not a signature. If an explicit prefix is passed to apply, it must match the manifest. Use the broker's actual `--state-dir` when it differs from the socket's `.state` directory. Preview locates `state_5.sqlite` through `CODEX_SQLITE_HOME`, then `CODEX_HOME`, then the default Codex home. For a nondefault SQLite location set `CODEX_SQLITE_HOME` accordingly. Apply checks that the bundled Codex resolves the same database.

Sweep starts with an unarchived root whose working directory is missing or which has an archived spawn ancestor. A qualifying root authorizes its reviewed descendants even if their working directories still exist. Explicit Codex `close --archive` supplies the same working-directory exemption for its exact root and its recorded descendants. Only the exact closing route is exempt from route protection. Other registered endpoints, active channel bindings, and current process working directories inside the thread workspace block archival. For an explicit close, only processes started by Codex count (#422). Sweep also refuses unarchived threads with activity less than 24 hours old. Explicit close exempts its exact root and recorded descendants from that age check. A candidate is refused if any descendant is protected, outside the prefix or missing from the reviewed set. Sweep leaves broker routes and correspondence alone.

An explicit Codex `close --archive` exempts the verified Desktop app-server's helpers and every process that Codex did not start from the workspace process check (#422). A Codex process, or one started below it, blocks close while archive is unverified. So does a process whose parent chain cannot be read. A process that outlived its Codex parent no longer counts as started by Codex. Sweep grants no exemption. When the root and all descendants already have verified native archives, the same close can remove the route while those processes are present. Direct close normally queues one fixed self-archive instruction for the exact registered root after reviewing the subtree. A busy thread can take the entry after its active turn. The broker reserves the route before submission and removes it only after native archive readback confirms the exact UUID, workspace, archive bit, and rollout in `archived_sessions`. In the #211 measurement on Desktop 26.1117.41037 (29803), the queued turn called the native archive tool on itself, its rollout moved to `archived_sessions`, and the sidebar entry disappeared without a restart.

Queued Codex self-archive defaults to 180 seconds for the broker reservation, queue checks, submission, and archive verification. Other close paths, including `--finish`, default to 10 seconds. An explicit `--timeout` overrides the default. If the close reports that the deadline expired before queue submission, retry with `--timeout 180`. No queue entry was submitted.

Only the default queued Codex close can archive Desktop-held descendants with the parent’s single self-archive queue entry, after read-only checks of the exact reviewed subtree and its on-disk terminal lifecycle, ending with an empty queue check, a stable terminal rollout check, a shared one-second settle, then a repeat check of the stable terminal rollout followed by a final empty queue check.

Reservation and queue admission still require the exact reviewed subtree. For a pending close with a saved reviewed list, `close --finish` preserves the original reviewed members and digest. Route removal requires the native archive bit and a verified rollout in `archived_sessions` for the root and all descendants, including any added later. Finish can complete by readback alone when late descendants are already archived and verified. Verified late descendants appear as extra result rows with `method: late_native_readback`. If a late descendant is unarchived, finish reports `reason: late_descendant_not_archived`, identifies the thread in `descendant`, and prints the same command in `finish_command`. Archive that thread manually in Desktop, then rerun the printed command. When a registered route or active channel protects a thread, finish reports `reason: native_close_subtree_protected` and keeps the reservation. Leave the protected thread as is. Legacy reservations without a reviewed list still require the original whole-set digest, so finish remains unavailable if the set changes.

Codex close verifies the archive bit and the exact rollout bound to the thread under `archived_sessions` using read-only checks. For a Zstandard rollout, it checks the decoded `session_meta` UUID when Python's optional `compression.zstd` module is available. Without the module, the exact rollout filename UUID and Zstandard magic bytes can establish archive identity only. A Zstandard proof reports `rollout_format: zstd` and indicates whether identity came from `filename` or `session_meta`. When per-thread readback is available, an unverified row in `results` gives its own `reason`. Commands, flags, and exit codes stay the same. Plain JSONL uses the UUID in the first `session_meta` record. If the Zstandard decoder is available, an unreadable or mismatched `session_meta` leaves the archive unverified. Reading transcript content, including `session-usage`, requires decoding the records. Archive proof writes no Codex state and adds no dependency. Python added the optional module in version 3.14. [Python `compression.zstd` documentation](https://docs.python.org/3/library/compression.zstd.html).

The accepted residual risk is interruption from new worker input after the final checks, dispatched work whose turn start becomes durable after the one-second settle, or other timing while Desktop runs the root archive.

After verification, the close result and the broker's `close_archive` event report `archive_path: "self_archive"` or `archive_path: "root_cascade"` when the confirmed root queue entry also archives deferred descendants. If the queue is unavailable before submission, close reports `not_archived` with the reason and releases the reservation while retaining the route. The `reason` field can include a fixed queue diagnostic such as a queue CLI launch failure. An already-set archive bit counts only when the native archived rollout is also verified. Set `"codex_self_archive": false` in the broker's owner-edited `policy.json` to select direct native archival.

After confirmed self-archive queue acceptance, the broker records the confirmation on the reservation and requests one wake for the exact registered thread when queue-wake preflight passes. The wake has its own 30-second budget (`QUEUED_WAKE_TIMEOUT`, `codex_wake_open.py`). Close reports `wake_requested: true` when the opener succeeds or `wake_requested: false` with a `wake_reason` otherwise.

Direct Codex self-archive exits 1 with `pending_self_archive` and the matching `close_id` if queue acceptance is uncertain or archival remains unverified at timeout. The result always includes a non-null top-level `reason`. An already reserved close returns the same status and reservation. The JSON result contains one shell-quoted `finish_command` that uses the same CLI, broker socket, route, project, close ID, and expected session UUID. It includes `--remove-worktree` if the caller requested it. Repeating `close --archive` only reports the existing reservation, without enqueueing or waking the thread. Run the returned command to finish. If finish is still pending, its JSON result includes the command again. A definite refusal that releases the reservation omits `finish_command`. The route stays closing across broker restart.

`close NAME --project PROJECT --finish CLOSE_ID --expect-session UUID` verifies the native archive and completes route cleanup. If archival is still unverified and the reservation has a confirmed queue receipt, finish requests one wake with the same budget before checking again. An already verified archive, an uncertain submission, or an older reservation without a confirmed receipt gets `wake_requested: false` with a `wake_reason`. Finish records the pending closing retrospective after verification.

Direct native archival may return `not_archived` with `reason: "desktop_holds_thread"` for a thread with an active Desktop writer. The route stays registered. If an unarchived descendant held by Desktop blocks the parent archive, the parent's close result reports the blocker in `note` and keeps the parent route. Agent Bridge reads Codex state (`state_5.sqlite`) to verify the outcome.

Direct close and sweep process the reviewed subtree leaves first, with fresh protection and descendant checks. The saved app-server path uses the bundled Codex's `thread/archive`. `count` comes from archive-bit readback. The route's own thread counts as closed only when `verify_archive` confirms the native archive: the archive bit and the exact rollout under `archived_sessions`. A thread with the bit set but its rollout still in `sessions/` is reported `not_archived` (`reason: "rollout_not_archived"`) and keeps the route. `provider_error` records RPC rejection or uncertainty separately. A partial `not_archived` result exits 1 and other independent candidates can continue. On the saved app-server path, ancestors of a failed descendant are skipped to avoid retry through a native cascade. On that path, close removes the matching route only after the root's native archive is verified, subject to the existing correspondence and route checks.

Protection checks and native archival are separate operations. Routes, process working directories, activity and descendant relationships can change after the final check. On the saved app-server path, if readback finds a newly archived unlisted descendant, the CLI immediately calls `thread/unarchive` on that descendant and verifies the result. `restored_unlisted` lists confirmed recoveries. Failed restoration, detected collateral archive-bit changes or unavailable readback stop further archival with exit 1. There is no automatic retry. The saved app-server path prints an `undo` command for the same Codex profile after confirming an archive. Native unarchive can itself cascade, including to already-archived or subsequently archived descendants, and may fail partway. An undo command therefore does not guarantee restoration of only the printed ID or of the full prior state. Review the current subtree before using it. The sweep verifies stored archive bits. Every Codex close, direct or through the Desktop handoff, also verifies the archived rollout file.

### Native Codex archive handoff

Use `--archive --handoff` to prepare the exact registered Codex thread for native archive. Prepare returns `session`, `cwd` and `close_id`, and refuses active channels, other aliases for the same thread, and queued or active correspondence, including active waits and provider continuations. For close, a one-way message or reply in `received` counts as finished. The unfinished-correspondence check skips outgoing `codex_turn_error` notices for the route they report on. The active-delivery guard still applies while a notice is being dispatched. A `submitted` reply sent directly to a live `claude-peer` or `agy` session also qualifies when closing the sender. A reply in `submitted` after Codex queue acceptance still blocks close. An ordinary request in `received` and any message in `in_progress` still block close. The refusal lists the blocking message IDs. Uncertain correspondence for the exact session and workspace can remain through a verified archive. Its records and idempotency keys are retained without resending. The closing route survives broker restart and blocks delivery, replacement and bulk reopen. Repeating the handoff command inspects the pending close. Handoff requires route removal.

An authorized operator in a separate Codex Desktop chat verifies the target UUID, workspace and that no target turn is active. An unloaded target can be accepted when the exact thread and workspace can be verified and there is no active turn. Use the exact local Desktop owner for the target and call `set_thread_archived` once with the exact `threadId`, verified local host, `source: codex` and `archived: true`. The user can also archive the exact thread in Desktop. Run `--finish` with the original identifiers. Finish checks the archive flag and readable native archived rollout, then cleans eligible correspondence and removes the matching route. Sidebar refresh can be checked separately in Desktop. Verification failure or timeout preserves the closing route. Use finish to verify an ambiguous app response before any further archive action.

#### Enrolling a Codex close operator

With no operator enrolled, use `close NAME --project PROJECT --archive --handoff` with the usual retrospective option. Archive the exact thread in Desktop, then run `close NAME --project PROJECT --finish CLOSE_ID --expect-session UUID` with the returned identifiers. This path starts no turn in the target thread. The manual handoff was verified end to end on Desktop build 33106.

The owner can authorize one existing Codex Desktop chat with access to `set_thread_archived`. Register its exact Codex UUID and a `realtime` sender in the same project. Save the enrollment in the broker’s owner-private `<state-dir>/close-operator.json` with mode `0600`.

```json
{"project":"ops","name":"archive","session":"OPERATOR_UUID","sender":"trigger"}
```

Set the optional boolean `"prefer_native_for_direct": true` in that enrollment to use the native Desktop handoff for the root of a direct Codex `close --archive`. It defaults to `false`. The default direct close queues self-archive. Passing `--keep-route` uses direct native archival and retains the route. With the preference enabled, direct close runs its existing safety and descendant checks and processes the subtree leaves first. It hands off the exact root only after verifying archival of the reviewed descendants. Once the native handoff is selected, the root is reserved for that path. Agent Bridge never writes the archive bit into Codex state, on this path or any other.

When an operator is enrolled, a new handoff creates one guarded control request and reports `operator_message_id` and `operator_delivery`. With `prefer_native_for_direct` enabled, a guarded handoff selected by direct close can use the verified Desktop notification queue over the default local broker socket if default Desktop IPC is missing or refuses the connection. Explicit `--handoff` uses IPC for operator dispatch. Queue eligibility uses the same verified local owner, signed bundled CLI and default queue store as regular Codex notices. Two competing local Desktop app-server processes, or any holder the bridge cannot verify, cause queue delivery to be refused. The fixed notice points to `close-operator MESSAGE_ID` and carries only the bridge message UUID. Regular correspondence uses `receive-codex`. The enrolled operator chat must be eligible to start a turn to process the notice, with access to the local broker socket to claim the request. The wake request loads an unloaded operator chat (#413). Closes that run in parallel share the operator chat, so each waits up to 60 seconds for the others' requests to be delivered before it sends its own. A request that was not sent stays `pending`, and `operator_error` gives the reason: run the same `close` command again to send it, because `--finish` only verifies the archive (#401). If the request is missing from the broker's records, the same command creates it again under the same close ID (#403).

On the default local broker, direct closes take turns (#424). At most one close request is in the operator chat: the others stay `pending` in the broker, the close reports `operator_delivery: "waiting"`, and the broker sends the oldest one when the request ahead ends. A request without progress for ten minutes stops holding the line, but it is never sent again by itself. The broker sends each request by itself once. If its checks refuse the request before anything is sent, it looks again after two minutes, behind the other requests, three times at most. A request that was dispatched and then released by the operator, or refused at the claim, stays `pending` until someone runs the same `close` command. `show MESSAGE_ID` gives the last reason. Uncertain deliveries are outside this and are never resent. Explicit `--handoff` requests are sent directly.

Queue acceptance confirms submission. A pending direct-close handoff reports `status: "awaiting_native_archive"` and exits 1. Use `wait MESSAGE_ID --timeout 60` with the reported operator message ID, or use `close NAME --project PROJECT --finish CLOSE_ID --expect-session UUID` with the original route and returned identifiers to verify completion. A failed or interrupted delivery leaves the route closing for manual reconciliation. Uncertain delivery is never replayed.

If the operator has already removed the route, finish returns exit 0 and `already_finished: true` when it finds a retained `done` receipt for the exact project, route, close ID and session, and verifies that session's native archive again.

When no operator will take the handoff, for example because the operator chat was archived or the dispatch failed, archive the thread natively in Codex and then run `close NAME --project PROJECT --finish CLOSE_ID --expect-session UUID`, which verifies that native archive before it removes the route. The former `--saved-state` release, which wrote the archive bit into Codex state from outside, was removed (#212): Codex never archived those threads, so `codex unarchive` and the Codex queue refused them. `--finish --saved-state` now exits 1 with that reason. An explicit `--handoff` checks the enrolled operator before it reserves the route and refuses when the operator cannot be reached over IPC.

With `prefer_native_for_direct` enabled, a terminal descendant whose exact Desktop writer refusal and unchanged rollout were verified can be deferred to the root archive. `close-operator` rechecks the reviewed subtree, workspace processes, descendant queues, and turn stability before returning the root. Use the same root archive and finish commands. Finish keeps the route if the root or any descendant lacks verified native archive evidence.

Run the supplied `close-operator MESSAGE_ID` in the enrolled chat to claim the control request. It verifies enrollment, caller thread and the broker’s exact closing target and generation. Then verify the native target, archive it and finish with the returned identifiers. After verified route removal, `operator_receipt: needs_reconciliation` and exit 1 mean the completion receipt needs to be recorded manually. Inspect the archive and route before resolving the control message.

## Reopening a Codex session

```sh
python3 "$bridge_cli" reopen codex-worker --project my-app --session CODEX_UUID
```

The CLI requires the default local Desktop store and the signed bundled Codex CLI. With `--session` omitted, it reads the project's retro ledger and refuses different UUIDs for the runner. Use `--state-dir` for a broker with a custom state directory. The saved cwd must still exist or be replaced with an existing absolute `--cwd`. A changed cwd goes through native `thread/resume`. Omit `--title` to keep the saved name. The operation defaults to 60 seconds and accepts `--timeout` up to 180 seconds.

An occupied name or a registered route for the target or a descendant is refused before restore. For Codex, the CLI invokes `codex unarchive` once, confirms the archive bit and exact rollout in `sessions/`, and reports changed descendant archive bits in `restored_descendants`. The existing-route queue workspace check verifies the saved cwd. A CLI restore can leave the thread missing from the running Desktop sidebar, and an interrupted turn can pause its queue. A verified saved restore reports `stage: desktop_resume_required` with exit 1, `restored: true` and `registered: false`. Reload Desktop if the exact restored thread is not visible. Run the printed recovery command to register the route. If the first message stays queued under “Queue paused because the turn was interrupted”, press Resume once in that thread. For Antigravity, a running language server is required; running conversations and differing `--cwd` values are refused before any write. Bridge sends `UpdateConversationAnnotations` once with `archived: false` (plus `title` when `--title` is given) and `mergeAnnotations: true`, verifies via `GetAllCascadeTrajectories` that `archived` is not true (and that `annotations.title` matches when overridden), and registers the route (printing `recovery` if registration fails). After an uncertain unarchive, use `readback` to inspect the native state before taking further action. Claude Desktop sessions are covered below.

## Reopening a Claude Desktop session

```sh
python3 "$bridge_cli" reopen claude-worker --project my-app --session CLAUDE_UUID
```

A session archived in Claude Desktop is restored through the app's own resume link, `claude://resume?session=UUID`. Desktop unarchives the session it already holds and saves the change itself. Writing `isArchived=false` from outside would be overwritten by the app's next save. The CLI refuses a running session, a session with no Claude Desktop metadata, a scheduled-task session, an occupied name and a route already bound to the session in any project. Claude Desktop cannot move a session, so a missing saved workspace or a different `--cwd` is refused. The link is opened once. The CLI then waits for `isArchived=false` and requires it to hold across the settle window. A read that stays archived or flips back exits 1 with `uncertain: true` and is never retried. `--title` writes the transcript title with overwrite after the restore. A verified restore reports `stage: restored`, `registered: false` and exit 0. Run the printed `recovery` command to register the route. The first message wakes the session.

## Waking an Idle-Closed Claude Session (issue #115)

```bash
python3 "$bridge_cli" wake NAME --project PROJECT [--timeout 30]
```

Claude Desktop closes sessions itself (measured in its `main.log`, CLI 2.1.317): `[WarmLifecycle:session] Idle timeout reached` pauses a hidden session 900 s after its last turn, and `[CliGovernor] pressure evicting` pauses the longest-idle session under memory pressure. The CLI exits; `~/.claude/sessions/<pid>.json` and the inbox socket go away; the transcript and the Desktop metadata (`claude-code-sessions/**/local_*.json`, field `cliSessionId`) stay.

`wake` (and a `claude-peer` push whose target is gone) finds the Desktop session by `cliSessionId` and opens `claude://claude.ai/epitaxy/<local_id>` with `open -g`. The app focuses and warms that session: its own CLI starts with `--resume`, the same `sessionId` and `hostSessionId` come back under a new PID, and the CLI binds its inbox socket during startup, before any turn. The bridge never starts a CLI and never types into the composer. `open -g` itself is bounded by the remaining wake budget (at most 10 s, at least 0.25 s); when the budget is already spent the link is not opened.

| Outcome | Meaning | Push |
| --- | --- | --- |
| `already-live` | The inbox is running; nothing opened | Pushed once |
| `woken` | The same session came back with an inbox socket within `--timeout` | Pushed once (`wake` in the result, note `after wake (woken)`) |
| `unsupported` | Nothing opened: archived, scheduled-task session (the app starts those with `CLAUDE_CODE_HARBOR_KITE=0`, so the inbox stays off), running with the inbox off, IDE session (`<scheme>://anthropic.claude-code/open?session=ID` exists but is unmeasured), or no Desktop session maps to the ID | Back to `pending`, nothing sent |
| `uncertain` | Opening the link failed or timed out, or it was opened but no record, no socket, or a record under another host appeared in time | Back to `pending`, nothing sent; never reopened or resent automatically |

While a wake runs, the message is held in `dispatching`. A second `claude-peer` push to the same session waits behind it once, instead of opening a second link. The wait is bounded by the wake timeout plus 10 s and by the second push's own delivery budget, keeping 5 s for its write. If the first ends delivered, the second is claimed once more through the same caller-token `claim-guarded` path, including its one release after a lost reply, and pushed once (`behind: {id, state}` in the result). Otherwise it stays `pending`, nothing is sent, and the blocked-delivery note above is recorded with how the blocker ended: `pending behind <id> since <time> (<state>); not sent`. A message behind an `uncertain` delivery gets that note at once, without waiting. The broker's `note-pending` operation records the note only while the message is still `pending` and returns `noted: false` otherwise, so it never rewrites a claim another caller took meanwhile. A broker without that operation answers `Unknown operation`; the note then appears only in the CLI result (`note_scope: local`) and nothing durable is written. After `unsupported` or `uncertain`, check the session in the app and retry once with `deliver MESSAGE_ID`. Opening the link changes which session the app shows and can bring the app forward even with `open -g`.

## Remote MCP session model selection

On the private MCP facade, `bridge_models_list` uses `bridge:read` to list model IDs for an approved workspace and provider. Pass a listed ID as `model` to `bridge_session_create` for Codex or Antigravity, or omit it to use the existing default behavior. Changing the model under the same creation key conflicts. [Session model selection](remote-mcp.md#session-model-selection).

With the facade stopped, local operators can reconcile an unknown message post using `--recover-message-send`. [Message recovery procedure](remote-mcp.md#recover-an-unknown-message-send).

## Private MCP Independent Inbox

A confirmed route/session conflict before broker posting returns `BACKEND_UNAVAILABLE` with a fixed `ROUTE_CHANGED:` message. Initial acceptance returns a tool error without creating an operation; a conflict detected after acceptance ends that operation as `failed`, releasing its slot. The facade never changes the route or resends. A route mismatch discovered after the broker send was attempted remains `unknown`.

The CLI `inbox`/`ack` contract above is unchanged. The private MCP facade (`scripts/mcp_server.py`) supports an explicit `"inbox_enabled": true` opt-in in `--phase1-config` for independent (`reply_to: null`) inbound messages via four tools. Read with `bridge_inbox_list` and `bridge_message_get` without consuming the message. Use `bridge_message_ack` to record receipt or `bridge_message_reply({message_id, message, idempotency_key})` to answer using the message's signed inbox ID. Both mutations require `bridge:message:send`. The reply follows the frozen return route, and its parent normally becomes `answered`. While the original handle and broker record are retained, passing the same reply arguments reads the recorded delivery state without resending. An ambiguous write is never retried automatically. Correlated replies remain operation-only (`bridge_operation_get`). Realtime routes the owner adopts with the optional `inbox_route_prefixes` config field also appear in `bridge_inbox_list`, and their arrivals raise the same event ([owner realtime routes](remote-mcp.md#owner-realtime-routes-in-the-inbox-issue-186)). See [remote-mcp.md](remote-mcp.md#independent-inbox-issue-48-explicit-opt-in) for pagination, limits, restart semantics, and owner deployment gates.

Independently keyed MCP requests can queue for the same authorized session while it is busy or awaiting replies. Submission order is preserved per exact UUID and transport. Each operation retains its own result. An ambiguous write quarantines only that destination and can return `SESSION_BUSY`. Unknown operations are never resent and count toward the 64 active/unknown operation limit.

A confirmed route conflict before broker posting reports `BACKEND_UNAVAILABLE` with `ROUTE_CHANGED:`. A conflict during initial admission creates no operation. A conflict after admission marks the operation `failed`. A route mismatch detected after the send attempt remains `unknown`.

Remote MCP Events require `events_enabled: true`, `inbox_enabled: true` and `bridge:read`. A matching signed `bridge.inbox.message.created` webhook can wake a supported ChatGPT Work chat on web or Desktop Work with Cloud selected. Read a captured reply with `bridge_operation_get` when the event carries `operation_id`. Read independent mail with the inbox tools and ACK it explicitly. After a gap, list the inbox and query known operations. Notifications have no replay or automatic retry. [Events contract and setup](remote-mcp.md#optional-mcp-events).

## Security & Verification

Agent Bridge is a local tool trusting the current OS user account. Participant names are routing labels, not cryptographic identities, and peer messages do not substitute for human authorization.

Run the full test suite before committing changes:

```bash
python3 -m unittest discover -s tests -v
```


## Correspondence storage (issue #94)

The existing RouteStore lock and owner-private directory cover correspondence as
well. Files are `0600`. Routing and correspondence share a temporary-file writer
that flushes/fsyncs the file, replaces the destination, then opens and fsyncs its
parent directory. Where available, `F_FULLFSYNC` follows fsync on both descriptors.
Unsupported full-flush operations retain the fsync fallback. These barriers finish
before the broker publishes a mutation or returns acceptance. Tests assert the
barrier calls and their order. They do not simulate an OS crash or power loss. A failure
before replacement leaves the previous checkpoint intact. Failed saves reject
the in-memory mutation. A failure after replacement leaves the disk commit
outcome uncertain and does not return acceptance. There
is no automatic retry or delivery on load.

A recorded Codex hook offer persists on the owner-private correspondence
record as `codex_hook_offer_recorded: true`. The field, when present, is the
boolean `true` and can appear in `show MESSAGE_ID`. It records that the broker
registered an offer. A confirmed read requires separate evidence from the queue
read.

Each save selects version 2 when explicit one-way/deadline intent or compact receipts remain. Later saves use version 1 once those records and intents are gone. Both versions can carry optional `delivered_at`, `completed_at`, `retention_adopted_at` and `last_reply_at` message metadata. The `one_way` and `reply_deadline_at` message fields require version 2. Version 2 adds `compact` records with the body-expiry fields described in the [TTL policy](#opt-in-correspondence-ttl-issue-105), and compact idempotency intents use a fingerprint instead of a retained body. Both versions preserve the `archived` reason for failed Codex delivery. The original version-1 field allowlist is as follows.

- `messages` preserves `id`, `conversation`, `project`, `sender`, `recipient`,
  `channel`, `sender_channel`, `body`, `reply_to`, `state`, `created`, and optional
  `acknowledged_at` and `dispatch_started_at`. Captured `route` and `return_route` each contain project,
  name, transport, cwd, session, executable and optional channel/generation.
  These are the original pinned identities, independent of current registration.
- `keys` contains the idempotency key, message ID and exact original intent fields
  project, sender, recipient, channel, sender_channel, body, key and reply_to.
- `receipts` contains owner/context digests and message ID, plus result fields
  id, acknowledged, acknowledged_at, broker_instance, reconcile_until and expiry.
  Original receipt times and the one-hour reconciliation deadline never slide.
- `snapshots` contains snapshot UUID, owner/context digests, frozen list metadata,
  original expiry and encoded byte count. Metadata has the same fields as inbox
  list output before signing. No signed handle, cursor or signing key is stored.

Bodies and captured workspace/session identities are private conversation data.
Do not commit checkpoints or attach them to diagnostic bundles. Peer tokens,
CSRF tokens, runtime socket metadata, provider diagnostic notes and event payloads
are excluded. After restart, the stored message `note` is null and `events` is empty. The
CLI derives current blocker notes from retained dispatch start times. Live waits,
subscribers and event cursors must reconnect. New events use a new broker
instance. Persisted message IDs and conversations remain unchanged.

All retained terminal messages keep their terminal state. With TTL disabled they remain eligible for
normal oldest-terminal eviction; enabled TTL adds expiry and protection checks, including 24-hour creation-age removal for `submitted` and `received`. `pending`, `in_progress`
and `uncertain` retain their state. `dispatching` becomes `uncertain` because the
broker cannot know whether the external recipient accepted the interrupted push.
Resolve that outcome explicitly. No recovery path invokes a provider.

The message count is the existing `--max-messages` limit (default 2048). Pending
and protected work is never evicted to admit a new message. The existing 32768-byte
body limit remains. A checkpoint message must fit the existing 1 MiB frame budget.
Inbox limits remain 16 snapshots, 4 MiB per snapshot, 16 MiB total and 8192 ACK
receipts, with the existing fixed one-hour expiry. The encoded write ceiling
is `max_messages * 1 MiB + 16 MiB + 8192 * 1024 + 8192 * 16384` bytes. The last term budgets up to 8192 compact records at up to 16384 bytes each. Capacity or write failures
reject the mutation before publication, without consuming the message. The
payload, metadata index and loss ledger start with the same byte ceiling formula, using at least 2048 messages even if retention is set lower. For larger prior stores,
a validated metadata index can raise the payload read ceiling to its recorded
message count times 1 MiB plus the inbox budgets. An oversized file without a
usable index refuses startup. With TTL disabled, lowering `--max-messages` reuses the broker's
oldest-terminal eviction policy and its parent/ancestor guards. Retained messages
keep checkpoint order, and keys are filtered only for messages actually evicted.
Protected and non-terminal mail survives even when the retained count exceeds the
new limit. Startup reports `correspondence.json`, the kept count and the limit to
stderr. `ping.correspondence_over_limit` reports that condition and
`ping.max_messages` reports the configured limit. New sends need room for their
message and fail with the existing message-limit error until enough mail drains.
Only actual terminal evictions produce a loss record. A limit change that drops
nothing leaves the loss ledger untouched. The encoded byte ceiling still applies
to saves, including an over-limit restored set.

Snapshots and ACK receipts remain valid only within the broker epoch. Startup
validates their checkpoint records and releases them, while message ACK state
and `acknowledged_at` remain durable. A fresh list issues new handles. Read-only
`inbox_list` updates pagination state in memory and skips the durable write.
Other mutations still rewrite the checkpoint. A save validates and encodes only records that are new or changed since the last encoded save and reuses the validated bytes of the rest. Startup still validates every record. Active message records in either version include the body. Any corresponding idempotency entry also stores the body as part of the original intent. Compact TTL records omit the body and any corresponding idempotency entry stores a fingerprint. Compact lookup receipts follow the TTL policy across broker epochs. The facade instance ping shares
the bounded 3-second socket-operation timeout used by other RPCs so it can wait
behind a busy broker.

`correspondence-index.json` is an atomic metadata-only index written before each
replacement checkpoint. The first save writes the payload before creating the
index, preventing a failed initial payload write from creating a false loss record.
It records each retained message's id, sender, recipient and created
time. It never supplies replay data. An I/O failure or unsafe ownership, mode or
type of the checkpoint or loss ledger refuses startup for owner repair. Raised
read errors and unsafe-file diagnostics name the affected path. The index is
read when needed for an oversized payload or loss diagnostics. An unsafe index
can be ignored during loss recovery, and an otherwise intact checkpoint starts
with a 0644 index and rewrites that index as 0600. A corrupt, truncated, missing or invalid
checkpoint produces a stderr diagnostic naming `correspondence.json` and dropped
IDs, and a durable `correspondence-lost.json` with those identities, original
times, detection time and reason. Previous incident records remain in its
`previous` array. A malformed loss ledger is named in stderr and preserved as
`correspondence-lost-corrupt.json`, with timestamp/UUID suffixes for subsequent
incidents so earlier quarantines survive. Its replacement records that the previous
history is unknown. Startup validates that ledger even when the mail checkpoint
is intact. Invalid idempotency row shapes and excessive JSON nesting use the same
loss-recovery path. If the index is also unavailable, identities are explicitly
unknown. Recovery preserves the damaged checkpoint as
`correspondence-corrupt.json` and starts without that mail. Subsequent corrupt
checkpoints use timestamp/UUID-suffixed names and preserve earlier files.
Quarantine copies have no count limit. Further recovery at
the loss-ledger byte ceiling requires owner intervention instead of deleting
prior loss evidence. The index can contain an unaccepted attempted write when
its following checkpoint write failed, so corruption reports conservatively name
all potentially affected IDs. The broker's `ping.correspondence_lost` remains
true while a loss ledger exists.

### Per-session consumption (`session-usage`)

`bridge.py session-usage NAME --project P [--json] [--prices FILE]` reads one
registered session; `bridge.py session-usage --provider codex --id ID --json`
works without a route or running broker. The command starts no turn, makes no
network requests, and never writes provider files. Codex uses the existing session
lookup interface in offline record mode, searching exact IDs under `CODEX_HOME`
(or the default Codex home), including archived rollouts. Missing, ambiguous,
unreadable, or malformed records fail with the searched path.

An exact plain JSONL record takes precedence. If none exists, the reader accepts
one matching `rollout-…-UUID.jsonl.zst` directly under `archived_sessions`. The file
must be a regular file owned by the current user, with no symlink and no group or
other write permission. Multiple matches in the selected format fail. The reader
decodes the records with Python's optional `compression.zstd` module and verifies
the decoded `session_meta` UUID. If the module is unavailable for the target,
the command fails with `rollout_zstd_decoder_unavailable`. If only the needed
fork-parent record requires the missing decoder, token fields stay null with the
existing unavailable-baseline note.

JSON reports `provider`, `id`, `model`, `input_tokens` (including cached reads),
`cached_input_tokens`, `cache_write_tokens`, `output_tokens`, `first_ts`, `last_ts`,
`wall_seconds`, `active_seconds`, `usd`, `source`, and `notes`. Unknown values are
null with a note. The readable form prints the same fields on one line. Codex
uses the final cumulative `total_token_usage`, never sums snapshots, and never
adds reasoning to output again. Active time excludes entire gaps over 600 seconds;
it measures record activity, not CPU time. Multiple recorded models retain the
last model with a note and no USD attribution. Claude sums the unique responses of
the transcript under `CLAUDE_CONFIG_DIR` (or `~/.claude`), deduplicated on message
and request id, and reports sub-agent transcripts separately under `subagents`;
Antigravity copies `conversations/<id>.db` (with `-wal`/`-shm`) to a temporary
directory and sums `gen_metadata` protobuf rows deduplicated by response ID `#11`
(skipping all-zero rows and verifying `#9 + #10 == #3`), normalising
`input_tokens = #2 + #5 + #4`, `cached_input_tokens = #5`, `cache_write_tokens = #4`,
and `output_tokens = #3` while leaving timestamps null and noting that retry-usage
inclusion in `gen_metadata` is unknown.

`--prices FILE` accepts a Markdown table headed `model id | input | cached input |
output`, with USD per million tokens. There is no default price file. USD is
`((input - cached) * input_price + cached * cached_price + output * output_price)
/ 1000000`; missing model rows leave USD null. This is the supplied table's formula,
not a subscription invoice. Provider lanes extend `read_claude(sid)` or
`read_agy(sid)` in `session_usage.py`, returning the same shape (`empty` is a helper),
without changing CLI routing or the Codex reader.

The cumulative and reasoning interpretation follows the [Codex session source](https://github.com/openai/codex/blob/main/codex-rs/core/src/session/mod.rs)
and [response usage conversion](https://github.com/openai/codex/blob/main/codex-rs/codex-api/src/sse/responses.rs).

Forks/subagents subtract inherited cumulative snapshots only with a recorded
`subagent_history_start_ordinal` boundary or an exact parent-snapshot prefix match.
An unavailable/unverifiable parent baseline (including unsupported referenced
`history_base`) yields null token fields with a note; timestamp-burst guesses are
not used. `token_usage_record` entries are not added to cumulative snapshots.
`scope: "session-alone"` and `subagents: null` reserve separate sub-agent figures;
a provider reader may fill `subagents` with independently scoped result objects.
Each reader documents its cached-input normalisation in notes and fixture tests.
See [Codex history boundaries](https://github.com/openai/codex/blob/main/codex-rs/thread-store/src/types.rs)
and the [ccusage replay reader](https://github.com/ccusage/ccusage/blob/main/rust/adapters/codex/src/parser.rs)
(the latter also uses timestamp heuristics, intentionally not adopted here).

`ping` also reports `build` (a digest of the modules the broker started from) and `cli_build` (the same digest for this CLI). When they differ, or the broker reports none, `ping` adds `warning: BROKER_BUILD_SKEW …` and still exits 0. A command the broker refuses with `Unknown operation` carries the same warning.

`ping` includes `checkpoint_last_save_seconds`, `checkpoint_max_save_seconds` and `checkpoint_bytes`: the last save attempt duration, the maximum since broker start (seconds, including failed attempts), and the payload bytes of the last successful `correspondence.json` save (excluding the metadata index). Without a checkpoint store, these are `null`, `0.0` and `0`. A save taking more than 1 second emits one volatile JSON stderr line with `event` set to `checkpoint_save_slow` and fields `timestamp` (UTC), `duration_seconds`, `thread_cpu_seconds`, `bytes` (last successful payload size on failure), `retained_count`, `outcome` (`saved` or `failed`) and `stages_seconds` (validation and serialization, manifest writes, and payload writes). Timing covers validation, serialization and durable writes, not mutation staging. The measurements reset on restart. During a save, `ping` reports the last completed attempt and committed message counts. Watch events appear after the corresponding save commits. Mutations, inbox snapshot operations and wait registration queue behind an in-progress save. Shutdown finishes an admitted commit before releasing the state lock. On macOS, `ping` also reports `codex_delivery`, which the CLI checks within about 2 seconds without sending anything to Codex: `path` is `ipc` (the legacy socket accepts a connection), `desktop-queue` (the default queue store is owned and has a single Desktop owner) or `unavailable`, and `reason` names the failed check (`null` otherwise). Another app-server holding the queue store, such as a tool running `codex app-server`, reads as `no single Desktop queue owner`. It also reports `close_operator`: `state` is `none` (nobody enrolled), `ok` or `unavailable`, with a fixed `reason` such as `operator chat is archived`. `closing_routes` counts routes reserved for a close handoff.

`ping` also includes `attention`, a read-only summary of work that is not progressing: `pending_over_hour` (pending messages to a pushed recipient, `codex`, `claude-peer` or `agy`, created more than an hour ago; mail waiting for a `realtime` recipient to collect is not counted), `oldest_pending_seconds`, `dispatching`, `oldest_dispatching_seconds` and `uncertain`. The ages are whole seconds, or `null` when there is no such message. It holds counts and ages only, never message IDs, bodies, routes or names.

A message stays in `dispatching` for at most 600 seconds. If the pushing command dies or never reports, the broker moves the message to `uncertain` with the note `Dispatch outcome was not reported within 600 s; check the receiving session before resolving` and a `push_failed` event. It never resends the message and never returns it to `pending`. A late report from the original push cannot settle it. While a message is still dispatching, `close --archive` names it in its refusal with its ID and how long it has been dispatching; after the bound it is kept as an uncertain message and no longer blocks the close.

Codex `open` / `register --new` does not register a route when permission verification fails. A one-line stderr summary reports success or failure, the stage, and the observed `approvalPolicy` and sandbox type.


### Project retrospectives and closing (#139)

`close NAME --project P` requires `--retro-file FILE` or `--no-retro "reason"`.
Missing retros (`RETRO_REQUIRED`), blank files (`RETRO_EMPTY`) and blank opt-out
reasons (`RETRO_REASON_EMPTY`) are refused before any provider action or route
removal. Towers and HQ use an explicit `--no-retro` reason. A retro is read and
validated before the provider is touched and saved only after the close is
confirmed. A direct archive records it after the native archive is verified. Explicit and configured native handoffs record it before preparing the handoff because a closing route cannot send the retro notification. A close that fails before that point
saves none and reports `retro_recorded: false`; repeating it later records once.
If the session closed but the save failed, `retro_error` names it; add the
record with `retro add`.

```bash
python3 "$bridge_cli" retro add --project P --card repo#139 --runner worker \
  --model MODEL --from-file /absolute/retro.txt --urgency repeat --tags delivery,tests \
  --session SESSION_ID --notify hq
python3 "$bridge_cli" close worker --project P --retro-file /absolute/retro.txt \
  --card repo#139 --urgency note --tags tests
python3 "$bridge_cli" close tower --project P --no-retro "tower session"
python3 "$bridge_cli" retro list --project P --tag tests --since 2026-11-01 --urgency repeat --json
python3 "$bridge_cli" retro tally --project P --since 2026-11-01
```

Urgencies: **stop** means work stopped or a wrong thing shipped; **repeat** means
the same failure was seen before; **note** covers everything else. The tag
vocabulary is the caller's. `--tower` is optional. Close takes runner and session
from the registered route and reads the model through the existing model adapter;
an unavailable model is `unknown`. Opt-outs have null text and model, with the
reason in `no_retro`. Close's optional `--card` defaults to null, never an inferred
card. Standalone add takes `--session`, defaulting to `CODEX_THREAD_ID` or
`CLAUDE_CODE_SESSION_ID` when available (otherwise null).

Each project uses `<state-dir>/retros/<project>.jsonl`, with a 0600 file, exclusive
append lock and fsync; readers take a shared lock. `--store FILE` overrides
`AGENT_BRIDGE_RETRO_STORE`, which overrides that default. An override may share a
file across projects; queries still filter by project. Project names must be a
single ASCII name, not a path. `--state-dir DIR` must match the broker's custom
state directory when it differs from the socket path with `.state` suffix.
Entries are append-only, containing UTC time, project, tower, card, runner, model,
urgency, tags, verbatim text and session ID. This separate local ledger intentionally
retains retros; it is not bounded correspondence or part of the routing snapshot.
Keep the ledger and session IDs out of Git unless the owner explicitly arranges
private ledger storage. Add/close receipts expose the store path and record ID,
not the retro text. `list` is the explicit local read command; `--json` prints full
records. Tally prints tag, count, first/last date and unique cards. `--since` accepts
an ISO date or timestamp (timezone-free values mean UTC).

No HQ hierarchy is inferred. `--notify ROUTE` selects a registered route in the
same project. The optional owner-edited `<state-dir>/policy.json` setting
`{"retro_notify":{"P":"hq"}}` provides a per-project default. Other policy
settings are preserved. Only **stop** and **repeat** send one message, using the
registered runner as sender, with card, runner, urgency, tags and at most the first
five lines / 1000 characters. **note** sends nothing. With no configured target,
no message is sent. A missing notification sender/target is refused before saving
or closing. Delivery is attempted once; its ID/state or error appears in the
receipt. A notification error does not undo the saved retro or prevent close;
inspect that receipt and message before any manual follow-up. Delivery acceptance
is not HQ action. No other route receives the text. No broker changes or restart
are needed: these commands use existing broker operations.

### Verified run receipts and handovers (#141)

`run --label TEXT [--cwd DIR] [--state-dir DIR] -- COMMAND...` captures a local
command without contacting the broker. `<state-dir>/receipts/<id>.json` records
`schema: agent-bridge-run/1`, `id`, `label`, `argv`, `cwd`, UTC `started`/`finished`,
`exit_code`, sibling `log`, `log_sha256`, `log_bytes`, `capture`, `log_order`, `head` and `dirty`.
Git HEAD/dirty are sampled before the command; unavailable metadata is null, never
inferred clean. This does not freeze the source tree. The command's exit status
is returned (signals use 128 + signal), and the last stderr line is
`RUN_RECEIPT: <id>`. No shell expansion is applied; use `sh -c` explicitly if needed.

All TTY/redirection combinations preserve each child's stdio `isatty()` state.
Stdin is inherited unchanged in every layout, including full TTY and piped input.
The recorder does not read ahead, flush queued input or change original terminal
settings. With TTY stdin the child retains the caller's session/process group;
terminal SIGINT reaches it through that group and is not forwarded a second time.
With TTY stdin, `kill -INT <recorder_pid>` targeting only the recorder is
suppressed and does not interrupt the child; use terminal/group SIGINT instead.
Each terminal output uses an output-only PTY with window-size propagation;
outputs on the same terminal share one PTY. Each redirected output uses its own
pipe and is teed to its original stdout or stderr destination. The intermediate
PTY disables `OPOST` so the destination terminal applies line processing once.
This supports ordinary `printf 'answer\n' | ...` from a terminal, and independent
`>out 2>err` redirections.

Receipts record `capture: routed` and `log_order`. Strict combined write order is
guaranteed only for shared terminal output (`log_order: shared-pty`). For distinct
pipes/terminals, the log records observed relay read order (`observed-read-order`);
original global cross-stream write order cannot generally be recovered. Each
stream retains its own byte order and fd routing. The log contains captured
stdout/stderr only: input echo on the original terminal and explicit `/dev/tty`
writes bypass capture. This foreground recorder does not implement full shell
job control or record stdin independently. Output PTY log bytes are captured
before destination-terminal line processing; child-emitted ANSI/CRLF are not
stripped or normalized. A missing final stderr newline is added before the
receipt marker so it starts on the last stderr line.

Receipt/log files are 0600 under a 0700 receipts directory. Writers use
`O_NOFOLLOW`, exclusive locks, `fchmod`, and file/directory `fsync` as retros do;
readers use shared locks and reject symlinks/nonregular files. JSON is published
only after capture finishes and the log is synced. Capture failure may leave an
orphan log but no completed receipt. There is no automatic expiry: the owner
manages these files privately. Logs can contain sensitive command output.

A reference is a bridge id or a JSON path. Bridge logs are checked against their
recorded byte count and SHA-256. The remote pool shape reads integer `exitCode`,
optional `sourceCommit` (full SHA or empty/absent = unknown), and **sibling
`command.log`** beside `result.json`; remote `root`/`out` are not local log paths.
A generic external JSON may instead supply integer `exit_code`, `log` (relative
to that JSON or absolute), and optional `head`. External receipts have no required
log hash. None of these formats authenticates provenance: the owner can edit
files, and matching figures does not establish that a claim is meaningful.

`handover check --rows FILE --head FULL_SHA [--state-dir DIR]` verifies locally,
without a broker. Rows are a nonempty JSON list of
`{claim, receipt, exit, figures:["literal text"]}`. An optional row `head` explicitly
states another full SHA. Missing/unreadable receipts/logs, invalid shapes, exit
mismatches, missing literal UTF-8 figures, known-head mismatches and native log
hash/size mismatches refuse as `HANDOVER_UNVERIFIED: row N: ...` (one-based).
Unknown recorded heads remain visibly unknown. No tests are chosen or run.

`handover --project P --from RUNNER --to TOWER --card REF --head FULL_SHA --rows FILE
[--note-file FILE] [--state-dir DIR]` checks every row before sending one existing
broker message. Claim/figure/reference cells are JSON-quoted, preserving text and
escaping table delimiters. Each row shows exit, verification scope, receipt kind,
reference and stated/recorded HEAD; earlier/different heads are marked explicitly.
The optional note follows verbatim under an **unverified free-text** separator.
Only references and stated row content are sent, never receipt JSON or full logs.
The message must fit 32768 UTF-8 bytes. Existing explicit routes are required;
identical content has a deterministic broker idempotency key. Never retry an
ambiguous dispatch. Delivery acceptance is not completion; no restart is needed.

Worked example (replace `FULL_CURRENT_SHA` with the actual full commit SHA and
`RECEIPT_ID` with the id printed by `run`; choose tests yourself):

```bash
bridge_cli="$HOME/.agents/skills/agent-bridge/scripts/bridge.py"
lane="$HOME/.local/share/agent-bridge/bridge.state/example-141"
mkdir -p "$lane"
# In an ordinary terminal, all three stdio descriptors are TTYs.
python3 "$bridge_cli" run --label stdin-smoke -- python3 -c \
  'import sys; value=input("Value: "); print("INPUT="+value); print("checks=1")'
# Enter probe-141. Copy the printed receipt id into this private rows file.
cat > "$lane/rows.json" <<'JSON'
[{"claim":"stdin smoke","receipt":"RECEIPT_ID","exit":0,"figures":["INPUT=probe-141","checks=1"]}]
JSON
python3 "$bridge_cli" handover check --head FULL_CURRENT_SHA --rows "$lane/rows.json"
python3 "$bridge_cli" handover --project P --from runner --to tower --card repo#141 \
  --head FULL_CURRENT_SHA --rows "$lane/rows.json"
# Noninteractive input from the same terminal keeps child stdio False,True,True:
printf 'probe-141\n' | python3 "$bridge_cli" run --label pipe-smoke -- python3 -c \
  'import os,sys; print([os.isatty(i) for i in range(3)]); x=input(); print("INPUT="+x); sys.exit(7)'
# Independent destinations stay separate; the log promises observed read order:
printf 'probe-141\n' | python3 "$bridge_cli" run --label routed-smoke -- python3 -c \
  'import sys; print("OUT="+input()); print("ERR",file=sys.stderr)' >"$lane/out" 2>"$lane/err"
# A retrieved pool result can replace the receipt id with an absolute path to
# result.json; keep its sibling command.log. An earlier run needs an explicit
# row "head" when its sourceCommit differs. Empty sourceCommit stays unknown.
```
