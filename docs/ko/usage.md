# Agent Bridge 사용법 (한국어)

[English](../../skill/agent-bridge/references/usage.md) | **한국어**

에이전트끼리 실시간으로 질문과 답변을 주고받는 로컬 CLI. Python 3.10 이상, 표준 라이브러리만 사용한다. macOS/Linux의 Unix 도메인 소켓으로 연결하며 외부 패키지, API 키, 네트워크 포트가 필요 없다.

브로커는 소유자 전용 라우팅 파일(`routes.json`)과 상한이 있는 우편 체크포인트(`correspondence.json`)를 쓴다. 재시작하면 받아 둔 메시지와 전달 상태를 복원하되 전달을 재생하지 않는다. 자격 증명·서명 토큰·공급자 진단·이벤트 스트림은 메모리에만 둔다. 저장 필드와 손상 복구는 [영문 usage.md의 Correspondence storage (issue #94)](../../skill/agent-bridge/references/usage.md#correspondence-storage-issue-94)를 따른다.

## 등록 이름 보호

`register`는 `(project, name)`을 보호한다. 다른 transport·세션 UUID·정규화된 작업 경로로 덮어쓰려 하면 `Route name is already in use; use a different name`으로 거절한다. 프로젝트가 다르면 같은 이름을 쓸 수 있다. 동일 바인딩 재시도는 파일을 다시 쓰지 않고 기존 경로를 반환한다. `--executable`을 생략하면 기존 값을 유지하며, 명시적으로 다른 실행 파일을 지정해도 거절한다. 채널과 기존 메시지의 고정 경로는 유지된다.

새 세션 등록 명령은 세션을 열기 전에 이름 점유를 확인하고, 브로커는 최종 등록 시 원자적으로 다시 검사한다. Codex 결과에서 확정된 최종 충돌은 생성된 세션을 보존한 채 `registered: false`, `uncertain: false`로 보고하고, 불명확한 등록 쓰기는 uncertain으로 남긴다. 등록을 자동으로 제거하거나 다시 시도하지 않는다. 이 보호에는 업데이트된 브로커가 필요하며, 클라이언트 사전 확인은 이름 예약이 아니다.

## 연결 구조

```mermaid
flowchart LR
    subgraph Live["라이브 세션 참가자 (Push · No Polling)"]
        C["Claude Code / Desktop<br/>(claude-peer)"]
        X["Codex / ChatGPT Desktop<br/>(codex)"]
        A["Antigravity IDE & Desktop<br/>(agy)"]
    end
    B(("메모리 브로커<br/>Unix socket"))
    W["CLI 참가자<br/>(realtime · watch)"]

    C <-->|"send / ask / reply<br/>peerProtocol 1"| B
    X <-->|"send / ask / reply<br/>IPC steer-turn"| B
    A <-->|"send / ask / reply<br/>SendAgentMessage + NEXT_INVOCATION"| B
    W <-->|"send / reply / watch"| B
```

브로커 수신과 AI 모델의 실제 처리 완료를 구분한다. `watch`는 연결된 CLI에 이벤트를 출력할 뿐 실행 중인 대화에 새 턴을 주입하지 않는다. 살아 있는 Claude·Codex·Antigravity(IDE 및 Desktop) 라이브 세션은 각각 `claude-peer`, `codex`, `agy`로 등록해 **상대방의 활성 턴이나 유휴 대화에 직접 push**한다. 라이브 세션에서 `watch` 폴링 루프를 돌리는 것은 안티패턴이며, `watch`는 `realtime` CLI 워커용으로만 사용한다.

## 시작

터미널 하나에서 브로커를 실행한다. 기본 주소는 `~/.local/share/agent-bridge/bridge.sock`(`0600`)이다.

```bash
bridge_cli="$HOME/.agents/skills/agent-bridge/scripts/bridge.py"
python3 "$bridge_cli" serve
```

참가자(Claude · Codex · Antigravity 또는 CLI)를 등록하고 작업 채널을 연결한다.

```bash
python3 "$bridge_cli" register codex-agent --project my-app --transport codex --session CODEX_UUID --discover
python3 "$bridge_cli" register claude-agent --project my-app --transport claude-peer --session CLAUDE_UUID --discover
python3 "$bridge_cli" register agy-agent --project my-app --transport agy --session AGY_UUID --discover

python3 "$bridge_cli" channel-bind modal-view --project my-app --owner codex-agent --description '모달 UI·반응형 담당'
python3 "$bridge_cli" channel-bind game-logic --project my-app --owner claude-agent --description '게임 규칙·상태 계약 담당'
python3 "$bridge_cli" channel-bind motion-rig --project my-app --owner agy-agent --description '리깅·렌더 검증 담당'
python3 "$bridge_cli" channels --project my-app
python3 "$bridge_cli" ping
```

`channels`에는 담당자, 역할, 세션, 세대 번호와 현재 구독 연결 수가 나온다. 구독자 수는 AI 모델이 작업 중이라는 뜻이 아니며, `active`는 채널이 새 요청을 받도록 열려 있다는 뜻이다.

같은 소켓을 쓰는 두 브로커가 동시에 뜨지 않도록 프로세스 잠금을 사용한다. `stop` 또는 `Ctrl-C`로 종료한다.

```bash
python3 "$bridge_cli" stop
```

격리 인스턴스는 모든 명령에 명시적 임시 `--socket`을 주고 서버에 `serve --state-dir /absolute/private/state`를 지정한다. 테스트를 위해 공유 브로커를 멈추지 않는다.

## 실시간 티키타카

`claude-peer`·`codex`·`agy`로 등록된 라이브 세션은 별도 구독 없이 `send`·`ask`·`reply` 시점에 즉시 상대 세션으로 push된다. `realtime` 참가자는 먼저 채널에 `watch`를 연결해 새 메시지와 상태 변경을 JSON Lines로 받는다(초기 `subscribed` 이벤트가 나오면 준비된 상태다).

```bash
python3 "$bridge_cli" watch --project my-app --channel modal-view
```

발신 측에서 질문한다(`ask`는 요청 ID를 먼저 출력하고 답변을 기다린다):

```bash
python3 "$bridge_cli" ask --project my-app --from-channel game-logic --channel modal-view \
  --key hp-contract-001 --file - --timeout 60 <<'MESSAGE'
체력 상태 계약을 검토해 주세요.
프로젝트 지침을 따르고, 이번 요청에서는 코드 수정 없이 표시 측 요구사항을 답해 주세요.
MESSAGE
```

수신 측은 다른 CLI 호출로 같은 요청 ID에 답한다:

```bash
python3 "$bridge_cli" ack REQUEST_ID
python3 "$bridge_cli" progress REQUEST_ID --note '화면 표시 조건 확인 중'
python3 "$bridge_cli" reply REQUEST_ID --key hp-contract-response-001 --file - <<'MESSAGE'
현재값과 최대값이 필요하고, 변경 이벤트 한 번으로 표시를 갱신하면 됩니다.
MESSAGE
```

- `ack`는 `received`, `progress`는 `in_progress` 상태를 알린다. 답변으로 계산하지 않으며 자동 응답도 만들지 않는다.
- `reply`는 질문에 고정된 답장 주소를 사용한다. 답장 ID에 다시 reply하면 같은 `conversation` 안에서 협의를 이어간다.
- `send`는 `ask`와 같은 인수를 받되 기다리지 않는다. 전송 후 `wait REQUEST_ID --timeout 60`으로 답변을 기다릴 수 있다.
- `ask`/`wait`의 시간 초과는 종료 코드 2(`timed_out: true`)다. 질문 취소가 아니므로 같은 ID로 다시 `wait`하면 늦은 답변을 받을 수 있다.
- 같은 메시지를 다시 보내야 할 때는 같은 `--key`를 사용한다. 중복키는 메시지 또는 선택적 축약 영수증이 보존되는 동안 재시작 뒤에도 유지된다.
- 브로커가 보존 중인 메시지 목록과 대화 이력은 `inbox`, `show`, `conversation`으로 확인한다:

```bash
python3 "$bridge_cli" inbox --project my-app --channel modal-view
python3 "$bridge_cli" show REQUEST_ID
python3 "$bridge_cli" conversation REQUEST_ID
```

## 끊김, 보존 상한과 재연결

`watch` 이벤트에는 브로커 `instance`와 증가하는 `seq`가 있다. 마지막으로 처리한 이벤트 번호를 이용해 같은 브로커 실행 내에서 재연결한다:

```bash
python3 "$bridge_cli" watch --project my-app --channel modal-view \
  --instance BROKER_INSTANCE_UUID --after LAST_PROCESSED_SEQ
```

- **이벤트 창**: 최근 1,024개 이벤트를 메모리에 유지한다. 범위를 벗어난 커서나 재시작 전 `instance`는 거부되며, 이때는 `channels`와 `inbox`를 다시 확인한다.
- **메시지 크기 및 보존 상한**: 한 메시지는 UTF-8 32 KiB까지다. `serve --max-messages 2048`은 메시지 보존 상한이다. TTL을 끈 경우 상한 도달 시 보호되지 않은 종료 항목(`done`, `answered`, `failed`) 중 가장 오래된 것을 제거한다.
- **TTL을 끈 경우의 보호 대상**: `pending`·`dispatching`·`submitted`·`received`·`in_progress`·`uncertain`은 미완료 상태라 제거하지 않는다. 현재 답변의 부모, 실행 중인 `wait`, 미완료 또는 대기 중인 부모에게 필요한 종료 답변도 보호된다. 제거 후보가 없으면 `In-memory message limit reached: no evictable terminal messages`로 새 전송을 거부한다.

## 선택적 메시지 TTL (issue #105)

`serve --retention-ttl`로 명시적으로 켤 때만 TTL 보존 정책을 적용한다. 플래그를 생략하면 기존 보존 정책을 유지한다. 전달 상태와 명시적 단방향 메시지·요청의 수명을 따로 관리하며, `submitted`·`received` 항목은 기존·신규 여부나 ACK 여부와 관계없이 `created`부터 24시간 뒤 제거한다. 보존 기한이며 작업 완료 판정은 아니다.

- `send --one-way`는 답장을 기대하지 않는 단방향 메시지라고 명시한다. `send`와 `ask`는 `--reply-deadline SECONDS`(0보다 크고 최대 604800초)도 받으며 `--one-way`와 함께 쓸 수 없다. 이 기한은 `ask`/`wait --timeout`과 별개다. 로컬 대기 시간이 끝나도 요청을 취소하지 않는다.
- 기한 지정은 TTL을 켜거나 꺼도 동작한다. 명시적 요청은 `request_status`(`open`·`answered`·`completed`·`expired`), `reply_deadline_at`(epoch 초), `late_reply`를 표시한다. 만료돼도 전달 상태는 유지한다. 만료된 pending 요청은 전달 claim을 거부하고 그 사유를 표시한다. 요청이 남아 있는 동안 늦은 답장은 원래 고정된 답장 주소로 보내며 요청은 만료 상태로 남는다. 완전히 제거된 뒤에는 그 ID로 늦은 답장을 연결할 수 없다.
- 제거 조건을 충족한 명시적 단방향 메시지·완료 메시지의 본문 TTL은 24시간이다. 단방향 메시지는 전달이 확인된 시점부터, 완료 메시지는 완료 시점부터 계산한다. `submitted`·`received` 항목은 별도의 생성 시각 규칙으로 완전히 제거하며, 이 규칙은 단방향·답장 기한에 따른 본문 축약보다 우선한다. 조회·중복 방지용 축약 영수증은 원래 식별자와 고정 주소를 `compacted_at`부터 7일간 보존하며 별도 상한은 8192개다. 연결된 하위 메시지나 대기가 활성 상태면 축약 영수증을 7일보다 오래 보호할 수 있다. 축약 항목 조회는 `body_expired: true`, 빈 `body`, `body_sha256`·`body_chars`·`body_bytes`·`body_ttl_anchor_at`·`compacted_at`·`lookup_expires_at`을 반환한다. 원문을 복구하는 기능은 아니다.

완전 제거는 활성 항목과 연결된 중복키를 지운다. 축약 영수증을 남기지 않아 축약 영수증 상한을 차지하지 않는다. 이후 그 ID로 조회하거나 답장을 연결할 수 없다. 같은 키를 쓰면 새 메시지가 생길 수 있으므로 기록이 없다는 이유로 불명확한 전달을 다시 보내지 않는다. 현재 저장 중인 답장의 정확한 부모, 해당 항목이나 답장 부모의 실제 활성 대기, 재시도 안전성에 필요한 미복구 공급자 제어·원본 참조는 보호한다. ACK·기한·부모 자식 관계만으로는 제거를 늦추지 않는다.

`body_ttl_anchor_at`은 본문 제거 조건을 충족한 기준 시각(epoch 초)이며 이후 바뀌지 않는다. 늦은 답장이 완료돼도 이 본문 보존 기준은 유지한다.

- `pending`·`dispatching`·`uncertain`·`in_progress`, 활성 대기와 그에 필요한 답장·작업은 `submitted`·`received` 완전 제거 규칙 외에는 기존 보호 정책을 따른다. 이 규칙은 보관이 확인되지 않은 종료 요청도 제거하지 않는다(#403). 메시지 상한은 `--max-messages`(기본값이자 TTL 최대값 2048개)다. 축약 레코드가 너무 크면 `compact_record_too_large` 사유를 표시하고 본문 전체를 유지한다. 자리 확보를 위해 보호 항목이나 보존 기한이 남은 항목을 지우지 않는다. 이 항목들이 상한을 모두 차지하면 새 전송·답장을 명시적으로 거부한다. TTL 활성화로 상한을 우회할 수 없다.

상태 전환 시각이 없는 기존 종료 항목은 보수적인 기준을 쓴다. `answered`는 연결된 답장의 생성 시각, `done`은 기존 ACK 시각을 사용하고, 그 근거도 없으면 `retention_adopted_at`을 저장해 기준으로 삼는다. 별도의 `submitted`·`received` 규칙은 작업을 완료로 바꾸지 않고 생성 시각부터 계산해 제거한다. 진행 중인 공급자 재시도 묶음도 보호한다.

공유 브로커를 활성화하거나 재시작하기 전에 계획을 확인한다.

```bash
# 오프라인 개수 집계만 수행하며 라이브 브로커·체크포인트를 바꾸지 않는다.
python3 "$bridge_cli" retention --dry-run --state-dir /absolute/private-state --max-messages 2048
# 업데이트된 실행 중 브로커에서 활성 wait 보호까지 포함해 개수만 확인한다.
python3 "$bridge_cli" retention --live
# 여유와 재시작 일정을 확인한 뒤에만 활성화한다.
python3 "$bridge_cli" serve --retention-ttl
```

두 계획은 `legacy_adoptions`·`would_remove`·`would_compact`·`would_forget`·`free_slots_after`·`admission_blocked`와 보호 사유별 개수만 반환한다. `would_remove`는 생성 기한이 지난 `submitted`·`received` 항목을 본문 축약과 별도로 센다. 준비 모드의 계획도 이 제거 수를 예측하지만 실제로 지우지는 않는다. 오프라인 계획은 `live_waiters_visible: false`를 표시한다. 실행 중인 대기자를 볼 수 없어 예상 정리 수는 상한값이다. 적용 전에 라이브 집계도 확인한다. 즉시 사용할 여유가 없으면 엄격한 TTL 적용을 보류한다. 보호 항목을 지우거나 기존 전달을 완료로 바꾸지 않는다. 기존 완료 시각 누락이 원인이면 조율 후 `serve --retention-prepare`로 재시작해 준비할 수 있다. 이 플래그는 `--retention-ttl`과 함께 쓸 수 없다. 시작 시·60초마다·새 메시지 수용 시 보수적 시각을 저장하되 TTL 제거는 하지 않으며, 기존 상한·종료 항목 제거 정책은 유지한다. 준비 모드는 저장 동결이나 무제한 큐가 아니다. 준비 모드를 유지하며 본문 나이 24시간을 기다린 뒤 `retention --live`를 다시 확인해 즉시 여유가 있을 때만 엄격한 TTL을 켠다. 여전히 여유가 없으면 정상 작업 흐름에서 완료·처리한다.

라이브 집계는 `retention_mode`(`legacy`·`prepare`·`ttl`)와 `retention_prepare_enabled`도 표시한다.

준비 단계나 처음으로 전달 목적을 명시해 전송하기 전에 체크포인트를 비공개 사본으로 보존한다. 명시적 단방향·기한 지정 또는 축약 영수증을 처음 저장하면 버전 2 체크포인트를 쓴다. 시각만 준비하는 단계는 버전 1을 유지한다. 그 뒤에는 예전 바이너리로 그 파일을 열지 않는다. 업데이트된 브로커는 플래그를 꺼도 축약 영수증을 보존하며, 플래그를 끈다고 제거된 본문이 돌아오지는 않는다.

## 라우팅 저장과 선택적 launchd

`serve --state-dir PATH`는 소유자 전용 디렉터리(`0700`)의 `routes.json`(`0600`)에 엔드포인트와 채널을 원자적으로 저장한다(기본 경로: `~/.local/share/agent-bridge/bridge.state/`).

- **저장 항목**: 프로젝트·이름·전송 방식·세션 UUID·작업 경로·선택 실행 파일과 채널 소유자·설명·세대·활성 여부·고정 주소만 저장한다. 메시지·전달 상태·중복키·이벤트·토큰·소켓 경로·PID는 저장하지 않는다.
- **시작 시 재검증**:
  - `claude-peer`: 정확한 라이브 레지스트리 UUID·PID·프로토콜·소유 소켓·작업 경로를 확인한다.
  - `agy`: 정확한 라이브 trajectory와 작업 경로를 확인한다.
  - `codex`: 시작 시 라이브 Desktop 소유자 없이 저장된 신원을 다시 확인한다. 작업 디렉터리가 사라진 라우트는 저장된 UUID와 정규 경로가 계속 일치할 때만 유지한다.
  - `realtime` / `claude`: UUID와 작업 경로의 형식·존재만 검증한다.
- **선택적 macOS `launchd` 서비스**: 자동 기동 서비스는 **기본 꺼짐**이다. 설치 전에 로드 없이 plist를 생성·검토할 수 있다:

```bash
python3 "$bridge_cli" --socket /absolute/private/bridge.sock install-service \
  --state-dir /absolute/private/state --plist /absolute/review/agent.plist --generate-only \
  --retention-prepare
plutil -lint /absolute/review/agent.plist
```

실제 설치는 `--generate-only` 없이 `install-service`를 실행한다(`~/Library/LaunchAgents/com.agent-bridge.broker.SOCKET_HASH.plist` 생성 및 `launchctl bootstrap`). `KeepAlive`는 `stop`이나 `SIGTERM` 후에도 브로커를 재기동하므로 계속 중지하려면 `uninstall-service`를 사용한다.

`install-service`는 서로 함께 쓸 수 없는 `--retention-prepare`·`--retention-ttl` 플래그를 받아 생성할 브로커 인수에 해당 모드를 넣는다. 둘 다 생략하면 기존 모드다. 위 검토 경로는 `~/Library/LaunchAgents` 밖이며 `--generate-only`는 `launchctl`을 호출하지 않는다. 기존 plist는 덮어쓰지 않는다. 감독 중인 브로커의 모드를 바꿀 때는 점검 시간을 조율하고 별도 경로에 새 plist를 생성해 검토한 뒤 `uninstall-service`와 선택한 모드의 설치를 진행한다. 제거 명령은 두 모드 중 하나가 붙은 알려진 구성을 인식하며 임의의 추가 인수는 거부한다.

비공개 MCP facade에서 엄격한 TTL을 적용하려면 브로커와 facade 런타임을 함께 업데이트해야 한다. 새 facade는 확정된 용량 거부를 용량 설명이 있는 `failed`/`BACKEND_UNAVAILABLE`로 반환하고 세션 점유를 해제한다. 연결 끊김으로 결과가 불명확한 경우의 처리는 그대로다. MCP 도구 스키마 변경은 없다. 기존 고정 facade 배포도 엄격한 TTL 활성화 전에 업데이트한다. 관찰 중인 작업의 답장이 확실히 없거나 같은 브로커 epoch에서 전달됐던 메시지의 부재가 확인되면 `failed`/`BACKEND_UNAVAILABLE`로 끝내고 세션 점유를 해제한다. 네트워크 실패나 epoch가 불명확하면 `unknown`을 유지한다. 자동으로 다시 보내지 않는다.

## 세션 조회, 생성과 인계

조회 명령은 브로커 없이도 동작하며 대화 본문을 가져오거나 모델 턴을 실행하지 않는다:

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

기본 목록은 `model` 필드를 생략한다. 조회된 세션별 현재 모델 정보가 필요하면 `--with-model`을 추가한다. `--no-model`은 기본 동작을 명시하며 `--with-model`과 함께 쓸 수 없다.

| 제공자 | 조회 방식 | 범위 |
| --- | --- | --- |
| **Claude** | `claude agents --json --all` 및 `~/.claude/sessions/*.json` | 활성 대화와 CLI가 보관한 완료 백그라운드 세션 |
| **Codex (공유 서버)** | `codex app-server proxy` 메타데이터 조회 | 공유 서버가 아는 대화와 실행 상태 |
| **Codex (저장 목록)** | 임시 `codex app-server --stdio` 메타데이터 조회 | 보관 처리되지 않은 CLI 대화 (다른 앱의 실행 상태는 `unknown`) |
| **Antigravity (`agy`)** | 로컬 `language_server` / `agy --hub` (`GetAllCascadeTrajectories` · `GetConversationMetadata`, `--enable_lsp` 제외) | 실행 중인 Antigravity IDE 및 Desktop의 라이브 워크스페이스 대화(`running`/`idle`) |

### 1. Antigravity 세션 열기 및 등록 (`agy`)

```bash
# 단독 생성 (기본 데스크톱, --host ide 추가 시 IDE):
python3 "$bridge_cli" open --provider agy [--host ide] --cwd /path/to/workspace \
  --title "Motion Worker" --model claude-opus-4-6-thinking

# 생성과 동시에 브로커 등록:
python3 "$bridge_cli" register agy-worker --project my-app --transport agy \
  --new [--host ide] --cwd /path/to/workspace --title "Motion Worker"
```

- **데스크톱 (기본)**: 실행 중인 데스크톱 `language_server`(`--app_data_dir antigravity`)에 `StartCascade`와 `UpdateConversationAnnotations`를 호출하고, 데스크톱 프로젝트(`~/.gemini/config/projects/*.json`) 자동 매칭 및 `customAgentSpec`(`builtinAgent.defaultAgent` + `planModel`) 초기화를 수행해 0-step 신규 세션도 첫 브릿지 메시지 수신 즉시 깨어나 첫 턴을 시작한다.
- **IDE (`--host ide`)**: IDE 허브 서버(`agy --hub`, 여러 창이 열려 있으면 `--cwd`와 일치하는 `--add-dir` 창 서버 우선, 또는 구버전 `--app_data_dir antigravity-ide`)에 `workspaceUris`로 대화를 생성한다. 탐색 시 유휴 상태인 고아 `agy --hub` 프로세스(`ppid == 1`)를 자동으로 정리(`SIGTERM`)해 죽은 창 프로세스가 세션 생성이나 상태 판정을 가로채지 않도록 한다.

### 2. Claude 세션 열기 및 등록 (`claude-peer`)

```bash
# 데스크톱 (첫 메시지가 채워진 입력창 오픈 · 사용자의 Enter 대기):
python3 "$bridge_cli" open --provider claude --cwd /path/to/workspace --title "첫 메시지"
python3 "$bridge_cli" register claude-worker --project PROJECT --transport claude-peer \
  --new --cwd /path/to/workspace --title "첫 메시지" --timeout 300

# IDE (사람 단계 없이 즉시 무인 생성):
python3 "$bridge_cli" open --provider claude --host ide --cwd /path/to/workspace [--ide antigravity-ide|vscode|cursor]
python3 "$bridge_cli" register claude-worker --project PROJECT --transport claude-peer \
  --new --host ide --cwd /path/to/workspace --timeout 120
```

- **데스크톱**: `claude://code/new?folder=<cwd>&q=<title>&source=url_external`을 열고 `--cwd` 아래 `entrypoint == "claude-desktop"` 및 `hostSessionId: "local_…"`인 새 라이브 레코드 하나를 기다린다(폴더 신뢰 직후 뜨는 임시 조회 CLI는 무시). Enter 입력은 사람 단계로 남는다.
- **IDE (`--host ide`)**: IDE CLI(`antigravity-ide`·`code`·`cursor`)로 폴더 창을 먼저 열고 3초 뒤 `<scheme>://anthropic.claude-code/open`을 연다. 확장이 새 탭을 열면서 Enter 없이 즉시 `entrypoint == "claude-vscode"`, `peerProtocol == 1` 레코드가 생성된다. 다른 폴더 창에 생성되면 즉시 `stray`로 실패하고 등록하지 않는다. 소유자의 `policy.json`에 `"open_locks": ["claude/ide"]`가 있으면 두 명령 모두 IDE를 건드리기 전에 거부한다.

### 3. Codex 데스크톱 세션 무인 생성 및 등록 (`codex`)

```bash
python3 "$bridge_cli" open --provider codex --cwd PATH --title "작업 세션" --model MODEL \
  [--register codex-worker --project PROJECT]
python3 "$bridge_cli" register codex-worker --project PROJECT --transport codex \
  --new --cwd /path/to/workspace --title "작업 세션" --model MODEL --timeout 180
```

- **Desktop 인계**. Codex `open`과 `register --new`는 저장 스레드를 하나 만들고 정확한 ID를 확인한 뒤 Desktop에 인계한다. IPC에 연결되면 정확한 소유자에게 설정을 재조회해 Full Access와 승인 정책 `never`를 확인한다. 기본 IPC 소켓이 없거나 연결을 거부하면 로컬 CLI는 서명된 Desktop 앱과 기본 큐 저장소를 사용할 수 있다. 큐 깨우기 사전 검사를 통과하려면 서명된 앱에 `codex` URL 스킴이 선언되어 있고, 번들 CLI의 `queue --help`에 `--thread`, `--message`, `--disable`이 표시되어야 한다. 확인한 앱 버전과 빌드는 진단용으로만 사용한다. IPC 엔드포인트를 명시했거나 원격 MCP에서 생성하는 경우에는 스레드를 만들기 전에 IPC 초기화 응답을 확인한다. 큐 경로에서는 승인된 시작 프롬프트 하나를 제출하고 정확한 스레드를 깨운다. 해당 큐 턴이 지정한 모델로 완료되어야 성공한다. 결과의 `adoption_mode: "desktop-queue-wake"`와 `wake_turn_id`는 인계 방식과 턴 ID를, `permission_settings`는 해당 턴의 실효 권한을 나타낸다. 결과가 모호하면 생성, 큐 제출, 깨우기를 자동으로 반복하지 않는다.
- **Desktop 큐 깨우기 권한**. 로컬 운영자는 `<state-dir>/policy.json`의 기존 JSON 객체에 `"codex_desktop_wake_permissions": "workspace-write"`를 추가할 수 있다. 두 로컬 명령은 `--state-dir`을 지정하면 해당 경로를 사용하고, 생략하면 브로커 소켓 경로에서 정책 디렉터리를 구한다. 키의 값은 정확히 `"workspace-write"`로 지정하거나 키를 생략한다. 이 정책은 `open` 또는 `register --new`가 로컬 Codex Desktop 스레드를 새로 만들고 큐 깨우기 경로를 선택할 때 적용된다.

  Desktop은 스레드를 깨울 때 rollout에 저장된 설정을 읽는다. 브리지는 rollout을 생성한 뒤 시작 프롬프트를 제출하기 전에 `thread/settings/update`로 `:workspace`와 승인 정책 `on-request`를 저장한다. 이 프로필은 정확한 작업 공간과 OS 기본 임시 경로에 쓰기를 허용하며 네트워크 접근을 제한한다. 해당 큐 턴에서 `:workspace`, `workspaceWrite`와 `networkAccess: false`, `on-request`를 확인해야 성공한다. 실제 큐 턴의 권한은 `permission_settings`에서, 생성 프로세스의 권한은 `creator_settings`에서 확인한다. 스레드 설정을 바꾸기 전까지 같은 스레드의 이후 큐 턴에도 저장된 권한이 적용된다.

  키를 생략하면 새 큐 깨우기 스레드에 Full Access와 `never`를 저장한다. 이 기본 경로에서 확인된 깨우기 권한이 `readOnly` 또는 `workspaceWrite`와 `on-request`이면 `CODEX_DESKTOP_WAKE_RESTRICTED` 경고가 표시된다. IPC 인계에는 계속 Full Access와 `never`가 필요하다. 기존 스레드로 큐 알림을 보낼 때는 그 스레드의 설정을 그대로 사용한다.

- **모델 선택**. 우선순위는 `--model` → `AGENT_BRIDGE_CODEX_MODEL` → `policy.json`의 `defaults.codex` → `gpt-6.3-astra`이다.
- **추론 강도**. `--effort LEVEL`은 새 Codex 세션의 추론 강도를 정한다(예: `high`). 고른 모델이 지원하는 값이 아니면 아무것도 만들지 않는다. 결과의 `effort`는 깨우기 턴이 실제로 쓴 강도이고, 요청과 다르면 열기가 실패한다. 지정하지 않으면 Codex 설정을 따른다.
- **중복 생성 방지**: `--title`이 있는 일반 `open --provider codex`는 보관되지 않은 저장 세션에서 동일한 제목과 정규화한 `cwd`를 검사해 일치 항목이 있으면 종료 코드 1·`stage: "duplicate"`(`existing_sessions`)로 거부한다. `open --new` 또는 `register --new`는 중복 검사를 건너뛴다.
- **출력 JSON 필드**: `created`, `adopted`, `registered`, `uncertain`, `adoption_mode`, `wake_turn_id`, `stage`, `error`, `registration_error`, `warning`, `session`, `owner`, `url`, `model`, `model_source`, `creator_settings`, `permission_settings`, `permission_settings_source`, `settings_update`, `existing_sessions`를 고정 키로 반환한다. 실패하거나 `uncertain`인 생성을 자동 재시도하지 않는다. 대화는 만들어졌는데 그것을 가리키는 경로가 없으면 결과의 `recovery`가 정확한 대화와 그것을 묶는 명령 하나(`register NAME --project P --transport codex --session UUID --discover`)를 알려 준다. 요청한 이름이 이미 쓰이고 있으면 `route_conflict`가 그 경로의 transport·세션·작업 폴더를 알려 주고 아무것도 만들지 않는다. 브로커에 연결할 수 없으면 대화를 만들기 전에 그 사실을 알린다.

rollout 관찰기는 등록된 Codex 스레드의 네이티브 저장 경로를 사용해 작업 디렉터리와 rollout 식별자를 대조한다. `task_complete.error`가 있으면 후속 턴이 오류 없이 완료될 때까지 `routes`와 귀속된 메시지의 `show ID`에 `last_turn_error: {code, turn_id, at}`를 표시한다. 등록된 부모의 기록에 협업 에이전트 오류가 있으면 `collab_agent_errored`를 표시하며 부모의 rollout만 읽는다. 실제 저장된 rollout에서 `task_complete.payload.error.codex_error_info == "usage_limit_exceeded"`를 관찰했다. 이 오류에는 구조화된 오류, 같은 턴의 소진된 사용량 창 또는 최근 소진된 Codex 사용량 표본에서 확인한 UTC `resets_at`이 추가될 수 있다. 완료 기록 부재나 사용량 소진만으로는 오류를 보고하지 않는다.

rollout 기록 순서상 가장 최근에 완료된 턴만 알림 대상이다. 정확한 IPC 턴 영수증이나 브로커 기록으로 검증한 rollout 큐 포인터가 있으면 마지막 발신자에게 고정 문구와 공급자 코드를 담은 단방향 `codex_turn_error` 알림을 한 번 보낸다. 협업 에이전트 알림은 부모 턴이 완료되어야 전송 대상이 된다. 브로커는 기존 push 경로로 보내기 전에 알림을 예약하며 재시도하지 않는다. 공급자 오류 문구와 세부 진단은 알림에 싣지 않는다. Zstandard 보관 파일의 내용 검증에는 Python 선택 모듈 `compression.zstd`가 필요하다. 기존 `--codex-failure-interval` 설정이 관찰 주기를 정한다. rollout 기록으로 Resume을 승인하지 않는다.

Codex 공급자 실패는 등록된 모든 Codex 스레드를 대상으로 관찰하며 관찰 회차 사이 기본 간격은 10초다. `serve --codex-failure-interval SECONDS`로 주기를 정하며 `0`은 관찰을 끈다. 등록된 스레드·현재 Desktop 소유자·최신 최종 턴를 고정하고, 실행 상태가 idle이며 최신 턴의 완료 상태가 `failed`이고 일치하는 최종 오류가 `willRetry: false`일 때 알려진 네트워크·스트림 실패를 감지한다. 원래 메시지의 고정 반환 주소로 정규화한 `provider_failure_detected` 알림 하나를 남긴다. 소유자의 `inbox`에서 ID를 찾고 `show ID`로 읽거나 MCP inbox를 사용한다. 원본 작업 상태는 유지하며 완료된 도구 호출이 있는 턴도 감지한다.

알림에는 `observed_at`·턴 ID·실패 종류를 담는다. `failed_at`은 턴 시작 시각과 실행 시간이 모두 있으면 합산하고 `failure_time_source: turn_duration`을 표시하며, 자료가 없으면 null이다. 공급자 원문·도구 출력·Desktop 소유자 메타데이터는 알림과 체크포인트에서 제외한다. 앱의 capacity 재시도를 따른다. 브로커 재시작 뒤 등록 라우트에서 관찰을 재개한다. 진행 중 작업이 없어도 해당 라우트의 마지막 보관 발신자에게 알린다. 보관 한도 내에 발신자가 없으면 등록 스레드 자신의 inbox에 알림을 남긴다. 보관 한도 내 알림의 중복 방지는 재시작 후에도 유지한다. 소유자 부재·미지원 스냅샷·무응답 시간만으로 공급자 실패를 판정하지 않는다.

Codex 복구는 네이티브 Resume와 같은 기존 스레드 ID·빈 `input`·`turnTrigger: "resume_interrupted_task"`·상속된 스레드 설정을 사용한다. 브릿지에는 composer가 없으므로 `additionalContext`를 생략하고 writing-block 문맥 준비를 표시해 빈 composer의 Resume와 맞춘다. 기본 최소 대기는 시도별 15·30·60초이며 수락된 시도를 최대 3회 센다. `serve --provider-retry-backoff 15,30,60 --provider-retry-cap 3`으로 바꾼다. 짧은 대기 목록은 마지막 값을 재사용한다. 관찰 주기만큼 대기가 추가될 수 있으며 정책은 각 실패 묶음을 시작할 때 고정한다.

전송 직전에 고정 소유자·최신 실패 턴·입력 fingerprint·idle 상태·최종 `willRetry: false`·미결 요청·도구 완료를 다시 확인한다. 완료된 도구 호출은 허용한다. 더 최신 턴·중간 입력·소유자 변경·출력 없는 시작 호출이 있으면 `provider_retry_unsafe`로 멈춘다. IPC 전에 시도를 영구 예약하며 원래 감지 알림과 같은 대화에 `provider_retry` k/N 메시지를 남긴다. 수락된 시도만 세고 마지막 시도까지 실패하면 `provider_retry_exhausted`를 알린다. 전송 결과가 모호하거나 재시작 시 미결 예약이 있으면 `provider_retry_uncertain`으로 멈추고 재전송하지 않는다. 이후 턴이 completed 또는 interrupted로 끝나면 횟수를 초기화한다. 같은 Codex 스레드의 별칭도 횟수를 공유한다. 정규화한 예약·횟수·fingerprint만 비공개 correspondence 메타데이터로 저장하고 알림·이벤트 본문은 보존한다. 초기화 전까지 활성 실패 묶음의 횟수는 보관 한도로 삭제하지 않는다. correspondence 체크포인트 유실이 확인되면 `provider_retry_uncertain`으로 멈춘다.

Antigravity (`agy`) 공급자 실패 관찰은 등록된 모든 `agy` 라우트를 대상으로 기본 10초마다 서버당 `GetAllCascadeTrajectories`를 1회 폴링하며(`serve --agy-failure-interval SECONDS`, `0`은 비활성화), 세션이 `IDLE`이고 `stepCount`가 바뀌었을 때만 마지막 스텝(`GetCascadeTrajectorySteps`, `stepOffset = stepCount - 1`)을 조회한다. 내부 재시도(`1–8`차, `RUNNING` 상태이거나 `shouldShowUser: true`가 없는 스텝)는 무시한다. 최종 사용자 노출 오류(`shouldShowUser: true`, `CORTEX_STEP_STATUS_DONE`, 뒤따르는 스텝 없음)는 `(sid, step_index, errorId)`로 중복을 방지하고 `agy:<step_index>` 상관 ID를 사용한다. `WAKE_ELIGIBLE_ERROR_SUBSTRINGS`(`"http2: timeout awaiting response headers"`)와 일치하는 최종 스텝만 공통 `15/30/60`초·최대 `3`회 정책(`provider_retry` k/N, `provider_retry_exhausted`, `provider_retry_unsafe`, `provider_retry_uncertain`)으로 예약 후 `wake_session`(빈 `items`의 `SendUserCascadeMessage`, `NEXT_INVOCATION`)으로 깨우며, 그 외 최종 오류 스텝은 `provider_failure_detected`만 기록하고 깨우지 않는다. 진행 중 메시지 유무와 관계없이 알림은 해당 라우트의 마지막 보관 발신자(없으면 라우트 자신의 inbox)로 전달된다. 깨운 뒤 다음 폴링 주기에 `stepCount`가 늘지 않고 `RUNNING`도 아니면 `provider_retry_uncertain`을 기록하고 다시 깨우지 않는다. 메모리 내 스텝 캐시는 브로커 재시작 시 초기화된다.

### 4. 세션 인계 (Handoff)
기존에 등록한 Codex 라우트에는 평소대로 메시지를 보낸다. 기본 IPC 소켓이 없거나 연결을 거부할 때 큐 전송 조건이 충족되면 브리지는 공식 `codex queue`로 해당 스레드에 알림을 넣는다. Desktop은 지정된 스레드가 유휴 턴을 시작할 수 있을 때 알림을 처리한다. 로드되지 않은 스레드는 깨우기 요청이 불러온다.

프로젝트 채널은 고정 주소 역할을 하며 채널 바인딩마다 세대 번호(`generation`)를 관리한다:

```bash
python3 "$bridge_cli" register codex-agent --project my-app --transport codex --session NEW_SESSION_UUID --discover
python3 "$bridge_cli" channel-bind modal-view --project my-app --owner codex-agent \
  --description '모달 UI·반응형 담당' --expect-generation 1
```

`--expect-generation`이 현재 세대와 일치할 때만 인계된다. 새 요청은 새 세대로 가고, 이미 진행 중인 요청의 답장 주소는 원래 세대를 유지한다. 채널을 닫을 때는 `channel-close modal-view --project my-app --expect-generation 2`를 사용한다.

## 라이브 세션 Push 및 전달 메커니즘

[Codex Desktop 큐 수신 및 작업 실행 문제 해결](codex-desktop-troubleshooting.md)

`codex`, `claude-peer`, `agy`는 `send`·`ask`·`reply` 시 자동으로 대상 라이브 세션에 push하며, `pending` 실패 후에는 `deliver`로 명시적 재시도가 가능하다. 쉬고 있는 전용 `claude` CLI 세션은 `deliver`로 실행한다.

- **Claude (`claude-peer`)**:
  - `~/.claude/sessions/<pid>.json`에서 등록된 `sessionId`, 프로세스 생존, `peerProtocol == 1`, `messagingSocketPath`를 확인한다.
  - 소켓에 JSON 두 줄(`{"type":"auth","token":<peerToken>}`, `{"type":"user","message":{...},"session_id":<sessionId>,...}`)을 쓰고 닫는다. `peerToken`은 메모리에서만 읽는다.
  - peer 연결, 쓰기, 빈 EOF 확인에는 합계 최대 5초를 쓴다. `deliver ID --timeout SECONDS`의 한도는 브로커 조회, claim, peer I/O, 쓰기 전 실패가 확실할 때의 결과 기록에 함께 적용된다. 쓰기가 시작됐을 수 있다면 이 한도가 지나도 브로커 finish 요청에는 별도의 10초 한도를 적용한다.
  - 빈 EOF를 받으면 `pushed` 이벤트와 `submitted`를 기록한다. 쓰기 전 오류가 확실하면 `push_failed` 이벤트와 `pending`을 기록한다. 쓰기가 시작된 뒤 쓰기나 종료에 실패하거나, EOF가 없거나 응답 바이트가 오면 브로커가 finish를 확인한 경우 `uncertain`을 기록한다. 이 실패들은 종료 코드 1을 반환한다.
  - 클라이언트가 peer 소켓을 열기 전에 보호된 claim 응답을 잃으면 접수 한도가 지날 때까지 기다렸다가 별도의 2초 한도로 해제를 한 번 요청한다. 브로커는 클라이언트 토큰과 접수 한도가 둘 다 일치하는 현재 `dispatching` 예약만 해제한다. 한도가 지난 claim은 접수하지 않으며 재시작하면 기존 예약의 소유 정보는 사라진다. 해제가 확인되면 종료 코드 1과 `push_failed: true`를 반환하고 `push_failed` 이벤트와 `pending`을 기록한다. 이 경로에서는 peer 프레임을 보내지 않는다.
  - 구버전 브로커가 보호된 claim 작업을 명시적으로 거부한 뒤에만 기존 claim 방식을 사용한다. 기존 방식의 응답을 잃으면 예약을 보호 상태로 둔다. claim, 해제, finish가 미확정이면 종료 코드 1과 `id`, `stage`(`claim`, `claim-release` 또는 `finish`), `uncertain: true`를 출력한다. 기록된 메시지 상태는 `show ID`로 조회한다.
  - 세션의 라이브 기록이 없으면 같은 한도 안에서 push용 5초를 남기고 먼저 한 번 깨우고(「유휴로 닫힌 Claude 세션 깨우기」), inbox가 뜨면 한 번 push한다. peer 쓰기 전(조회 · 깨우기 · 프레임)에 실패하거나 중단되면 `push_failed` 이벤트와 함께 `pending`으로 돌아간다. `uncertain`은 쓰기가 일어났을 수 있을 때만 기록한다.
- **Codex (`codex`)**:
  - 저장된 메타데이터에서 정확한 수신 Codex 대화의 보관이 확인되면 CLI는 Desktop에 연결하기 전에 `state: "failed"`와 `reason: "archived"`를 반환한다. 종료 코드는 1이다. `send`, `ask`, `reply`, `deliver`의 실패 메시지와 이유는 브로커 재시작 뒤에도 남는다. `deliver --dry-run`은 메시지를 바꾸지 않고 이유만 반환한다. 저장된 메타데이터를 읽을 수 없으면 선택된 전달 경로의 검사를 적용한다.
  - IPC 경로에서 정확한 Desktop 소유자 조회의 시간이 초과되거나, 조회할 수 없거나, 외부 입력을 지원하는 소유자가 없으면 전달은 `pending`에 머문다. CLI와 MCP는 조회 결과를 구분해 보고하며, 저장된 정확한 작업 경로가 없음을 확인하면 함께 알린다. 브리지는 대화를 자동으로 다시 열거나 메시지를 재전송하지 않는다.
  - `CODEX_HOME/ipc/ipc.sock`(또는 `AGENT_BRIDGE_CODEX_IPC`)에서 정확한 대화 소유자에 연결한다.
  - 동료 본문을 standalone `toolOutput`(`agent_bridge`)로 전달하며, 활성 턴이면 `thread-follower-steer-turn`을 먼저 호출해 현재 턴에 합류하고 유휴 상태일 때만 `thread-follower-start-turn`을 호출한다.
  - 기본 IPC 소켓이 없거나 연결을 거부하고, 서명된 앱 번들 Codex CLI와 확인된 단일 로컬 Desktop 소유자가 기본 큐 저장소를 공유하며, 기본 로컬 브로커 소켓을 사용할 때 Desktop 큐 경로를 사용한다. Desktop 큐 경로는 브릿지 메시지 UUID만 담은 고정 알림을 큐에 넣는다. 알림에는 조회 명령과 UUID가 담긴다. 조회한 봉투에 동료 출처가 표시되며 수신자는 기존 사용자 승인 범위에서 대응한다. Desktop 소유자와 같은 큐 저장소를 사용하며 `--resume`을 쓰지 않는다. 대화는 턴을 시작할 수 있을 때 알림을 가져가고, 로드되지 않은 대화는 깨우기 요청이 불러온다. 중단된 대화는 알림을 큐에 남겨 둘 수 있다. 큐 깨우기 사전 검사를 통과하면 일반 알림과 종료 인계 알림 모두 큐 접수가 확인된 뒤 정확한 수신 스레드에 wake를 한 번 요청하고, 영수증에 `wake_requested`와 값이 false일 때의 `wake_reason`을 반환한다. 큐 접수(`delivery_path: "codex-desktop-queue"`)만으로 대화가 깨어났거나 본문을 읽었다고 판정하지 않는다. 결과가 모호한 쓰기는 자동 재시도하지 않는다.
  - Desktop 큐 경로를 시도한 뒤 제출 전에 거부되면 CLI와 MCP가 큐 측 원인을 보고한다. CLI는 대기 중인 메시지의 노트에 원인을 기록하고 `deliver ID`에서도 같은 원인을 표시한다. 등록한 작업 디렉터리가 사라지면 `routes`가 안내용 `cwd_warning`을 표시한다. 큐를 사용하려면 저장된 UUID와 경로가 등록 라우트와 정확히 일치하고 Desktop 큐 소유자가 확인되어야 한다. Desktop 빌드 33106에서 작업 디렉터리가 없는 일회용 등록 스레드가 큐에 넣은 확인용 턴 한 건을 완료했다. 완료 뒤 큐는 비어 있었고 디렉터리는 생기지 않았다. CLI·MCP 전달이나 큐를 이용한 보관에서 Desktop 큐 소유권을 확인할 수 없으면 보유 프로세스의 PID, 확인된 역할, 부모 PID, 경과 시간을 파악 가능한 범위에서 보고한다.

    Desktop 큐 CLI 서명 검사가 거부되면 기존 요약을 유지하고 원인 하나를 표시한다. codesign 비정상 종료는 `requirement_not_met`, 그 밖의 검사 오류는 `probe_error`다.

    읽기 전용 큐 검사(codesign, lsof, ps, 저장 설정 읽기, `codex queue --help`)는 자체 시간 한도 없이 끝날 때까지 실행된다. 거부는 검사 결과로만 하고, 걸린 시간으로는 하지 않는다. 검사가 아직 실행 중이면 15초마다 단계와 경과 초를 담은 진행 줄 하나를 stderr에 출력한다. CLI의 Codex open과 register --new는 명령 전체에 기본 300초를 사용하고, 큐를 통한 자체 보관은 close의 `--timeout`을 유지한다. 아주 느린 검사도 이 시간에는 포함된다. 큐가 항목을 수락한 뒤에는 Desktop 깨우기 `open` 요청만 10초로 제한한다. `ping`은 소유자 확인에 2초 한도를 유지하고, 끝나지 않았으면 `codex_delivery.path`를 `checking`으로, 사유를 `queue owner check still running (단계, 초 s)`로 보고한다. close 운영자 예행 검사는 10초가 지나면 `checking`을 보고한다. ChatGPT Dot이나 러너의 브라우저 도구가 큐 저장소를 함께 써도 `ping`은 `desktop-queue`를 보고한다. `checking`인 ping은 전달을 막지 않는다. 전달은 자체 검사를 한다.

    전달, 큐를 통한 보관, open은 최대 10초 동안 큐 보유 프로세스를 다시 확인한다. 이때는 보유 프로세스 목록만 읽고, 이 시간이 지난 뒤 끝난 재확인 결과도 판정에 쓴다. 최신 확인에서 Desktop이 유일한 보유자로 검증되면 큐 작업을 진행한다. 충돌이 지속되면 관찰한 보유 프로세스 목록과 함께 작업을 거부한다.
  - 수신 Codex 대화에서 `python3 "$bridge_cli" receive-codex MESSAGE_ID`를 실행한다. 정확한 브로커 ID, 메시지에 고정된 Codex 목적지, 환경의 `CODEX_THREAD_ID`를 대조해 메시지 ID·발신자·동료 출처와 `text`를 반환한다. `text`는 직접 전달이 대화에 넘기는 것과 같은 봉투·본문·회신 명령(또는 단방향 안내)이다. 이미 전달을 시도했고 보관 중인 서신의 조회를 확정한다(다음 항목). 브로커는 큐 알림을 제출하기 전에 전달을 맡긴 `dispatching` 메시지를 정확한 수신 Codex 스레드에서 읽을 수 있게 한다. `receive-codex`는 `submitted`를 기다리거나, 지연을 넣거나, 재시도하지 않고 즉시 읽는다. 이 명령은 소켓 접근 거부, 그 밖의 연결 실패, 사용할 수 없는 브로커 응답, 잘못된 입력, 수신 서신을 읽을 수 없는 이유(아직 전달 전, 이미 완료, 보관됨, 본문 만료, 종료 인계)를 구분한다. 알 수 없는 메시지 ID와 다른 스레드로 보낸 메시지는 같은 불일치 오류를 반환한다. 권한이 제한된 Desktop 자동 턴은 알림을 받았어도 로컬 Unix 소켓에 연결하지 못할 수 있다. 네이티브 종료 인계는 별도의 제어 요청을 사용한다. 등록된 담당자 대화에서 `close-operator`로 요청을 받는다.
  - Desktop 큐 경로에서 `submitted`는 큐 접수를 기록한다. 일반 큐 조회가 본문 조회를 확정한다. `submitted` 이후에 조회하면 기존 노트(“Codex received the message from the queue notice”)와 함께 `received`로 전환된다. `dispatching` 중에 먼저 조회하면 조회를 기록하고, 나중에 큐 접수가 확정될 때 노트 없이 `received`로 전환된다. `marked_received`는 조회 명령 자체가 상태를 `received`로 바꿨는지 알려 준다. 본문을 보관 중인 `answered`·`done` 서신은 일반 큐 조회에서 본문 없이 `already_handled: true`를 반환한다. 해당 서신의 처리를 끝낸다. `received`·`in_progress`라도 큐 조회 기록이 없으면 본문을 반환한다. 처리 완료 전에는 이전 빌드가 저장한 기록을 포함해 큐 조회 기록이 있으면 본문 없이 `already_retrieved: true`를 반환한다. 이전 큐 알림과 명시적 `--reread`는 기존처럼 최선 노력으로 조회를 표시한다. `show ID`는 Codex 경로의 메시지에 CLI가 계산한 `read_by_recipient`를 덧붙인다. `submitted`이면 `false`, `received` 이후면 `true`다. `submitted`에 머문 메시지는 큐 접수가 기록됐고 확정된 조회가 없는 상태다. 이 표시는 보존 기한을 바꾸지 않는다. Codex 메시지의 `delivered_at`은 이미 `submitted`에서 기록된다.
  - Agent Bridge는 Codex의 `state_5.sqlite`를 읽기 전용으로만 열고 쓰지 않는다(#212). 수락된 과제가 네이티브 사이드바 `preview`를 초기화하지 않으며, 전달 결과에 `preview` 항목이 없다.
- **Antigravity (`agy`)**:
  - 로컬 `language_server` / `agy --hub`의 ConnectRPC로 정확한 `conversationId`와 워크스페이스를 검증한다.
  - `SendAgentMessage`로 `<SYSTEM_MESSAGE>`(`MESSAGE_PRIORITY_HIGH`)를 주입해 `running` 턴이면 작업을 끊지 않고 다음 스텝에 합류시키고, `idle`이거나 백그라운드 명령/서브에이전트 대기 중이면 빈 `SendUserCascadeMessage`(`MESSAGE_DELIVERY_STRATEGY_NEXT_INVOCATION`)를 이어 호출해 즉시 깨운다.
- **전용 Claude CLI (`claude`)**:
  - ⛔ **라이브 세션에는 `--transport claude`를 절대 쓰지 않는다** — 별개의 CLI 사본을 띄운다. 쉬고 있는 전용 CLI 세션에만 사용하며 `deliver`가 읽기 전용 `plan` 모드로 `--resume`한다.
- **차단된 전송**. 같은 transport와 세션의 다른 메시지가 `dispatching` 또는 `uncertain`이면 `show`와 CLI `inbox`는 `blocked_by: {id, state, since}`와 `pending behind <id> since <time>`을 표시한다. 대기 중인 메시지의 claim을 거부할 때는 두 메시지 ID를 출력한다. 이전 체크포인트에는 `since: null`이 표시될 수 있다. 같은 세션을 가리키는 별칭도 보호 범위에 포함된다. 발신 측 전송 클라이언트가 종료됐는지 확인하고 차단 중인 메시지와 정확한 수신 세션을 확인한 후 `resolve`를 사용한다. 브로커는 차단 중인 메시지를 자동 만료하거나 재전송하지 않는다.
- **명시적 재전달 및 수동 상태 확정 (`deliver`, `resolve`)**:

```bash
python3 "$bridge_cli" deliver MESSAGE_ID --dry-run
python3 "$bridge_cli" deliver MESSAGE_ID --timeout 180

# uncertain 메시지의 실제 수신 여부를 대상 세션에서 확인한 뒤 확정:
python3 "$bridge_cli" resolve MESSAGE_ID --state submitted --note '수신 대화에서 확인'
python3 "$bridge_cli" resolve MESSAGE_ID --state pending --note '미수신 및 기존 실행 종료 확인'
python3 "$bridge_cli" resolve MESSAGE_ID --state done --note '결과 확인 완료'
```

### Codex 턴 중 서신 수신

`bridge.py codex-hook install`로 협조적 중단과 함께 쓰는 기존 `PreToolUse` 항목을
미리 본다. `--apply`를 붙이면 선택한 `$CODEX_HOME/hooks.json`에 설치된다.
`codex-hook status`로 확인하고 `codex-hook uninstall --apply`로 제거한다. Codex가
요청하면 훅을 검토하고 신뢰한다. 훅, 큐 제출 CLI, 브로커, 수신 CLI에서 같은 Agent
Bridge 빌드를 사용한다. 훅과 브로커의 서신 프로토콜이 호환되지 않으면 훅은
협조적 중단만 처리하고 서신은 Desktop 큐로 받는다.

지원 대상 호출마다 훅은 250ms 안에 정확히 등록된 라우트나 활성 채널에 고정된
스레드에 중단 요청이나 아직 읽지 않은 Desktop 큐 서신이 있는지 확인한다. 대기 중인
중단 요청은 서신 제시보다 우선한다. 큐 경로를 검증하고 실제 제출하기
전부터 `dispatching` 또는 `submitted` 상태의 새 서신을 받을 수 있다. 구버전 발신자가
이미 넣은 대기열은 기존 큐로 처리한다. IPC 서신과 네이티브 종료 인계에는 각각의
기존 경로를 쓴다.

훅은 서신을 순서대로 확인한다. 선택한 동료 봉투가 담긴 거부 사유는 현재 턴에 서신을
제시하며 원래 동료 출처를 보존한다. 모델은 기존 사용자 승인 범위에서 대응한다.
거부 사유는 UTF-8 최대 4,096바이트, 서신 최대 여덟 건이다.
현재 묶음에 들어가지 않는 다음 서신은 이후 지원 대상 호출에서 확인한다. 첫 서신의
본문이 너무 길면 잘림 표시와 전체 조회 명령이 붙는다. 브로커에 연결할 수 없거나
확인 결과가 올바르지 않거나 시간이 초과되거나 큐 조회가 먼저 끝나면 호출은 진행된다.

Code Mode에서 중첩 도구 호출이 거부되면 해당 도구의 Promise가 거절된다. 바깥 코드가
거부 사유를 도구 출력에 포함하면 모델이 그 사유를 볼 수 있다. 아래 버전의 Codex
테스트는 거절을 잡아 출력하는 방식으로 사유를 보여 준다.
[Codex CLI `rust-v0.171.0-alpha.13.2` 중첩 훅 테스트](https://github.com/openai/codex/blob/rust-v0.171.0-alpha.13.2/codex-rs/core/tests/suite/hooks.rs#L4265-L4333).

브로커는 메시지마다 서신 제시를 한 번 기록하며 일반 Desktop 큐 조회는 계속 가능하다.
제시된 본문을 보고 회신하면 훅의 `received` 이벤트 없이 원래 메시지가 바로
`answered`로 전환될 수 있다.

현재 턴에서 같은 서신의 거부 사유를 이미 봤다면 그 본문을 사용한다. 거부 사유 전체가
숨겨졌거나 유실됐다면 일반 `receive-codex MESSAGE_ID` 조회를 사용한다. 큐 조회나 처리 완료 기록이
없으면 본문을 받을 수 있다. 조회 결과가 보이게 한다. `already_handled: true`가
반환되면 해당 서신의 처리를 끝낸다. 같은 서신의 거부
사유와 조회 결과가 둘 다 보이지 않을 때만 큐 알림의 안내에 따라 같은 조회를 한 번 더
실행할 수 있다. 훅이 중단을 요청하면 턴을 끝낸다. 큐에서 본문이 다시 나오면 메시지
ID를 대조하고 이미 처리한 작업은 건너뛴다. 같은 작업을 반복하면 회신, 도구 호출 또는
다른 부수 효과가 중복될 수 있다.

보이는 거부 사유에서 본문이 잘렸다면 정확한 수신 스레드에서
`receive-codex MESSAGE_ID --reread`로 보관 중인 전체 본문을 읽는다. 일반 조회나 처리를 마친 뒤에도
본문이 보관 중이면 이 명령을 쓸 수 있다. 수동 조회에는 브로커 Unix 소켓 접근이 필요하며,
제한된 workspace-write 턴에서는 접근이 거부될 수 있다. 지원 대상 호출이 없는 스레드는
Desktop 큐로 알림을 받는다. [Codex PreToolUse 동작](https://github.com/openai/codex/blob/rust-v0.171.0-alpha.13.2/codex-rs/hooks/src/events/pre_tool_use.rs).

## 모델: 읽기 · 전환 · 정책

`model NAME --project P [--set M]` 명령 하나가 transport별 어댑터(`scripts/models.py`)를 호출한다:

| 공급자 | 읽기 | 전환 (`model NAME --project P --set M`) | 새 세션 모델 |
| --- | --- | --- | --- |
| **Antigravity (`agy`)** | 마지막 generator `plannerConfig` (`GetCascadeTrajectoryGeneratorMetadata`, `generatorMetadataOffset` 꼬리 조회) | 대기 중일 때만 허용. 기존 플래너 설정(`knowledgeConfig` 등)을 복사해 `requestedModel`만 바꿔 빈 `SendUserCascadeMessage`로 1회 호출(실제 턴: generator 2–8개, 10–90초) 후 `generators_spent`·`busy_after` 보고 | `open` / `register --new --model` (데스크톱 서버, `--host ide`면 IDE 서버) |
| **Claude (`claude-peer`)** | 대화 기록의 최근 assistant `message.model` | **데스크톱**: `policy.json`에 지정된 사령탑(`{"command_post": {"claude": "<경로>"}}`)으로 중계해 `mcp__ccd_session_mgmt__set_session_model`을 호출하고 `bridge-model-reply: {"model", "changed", "applies"}`로 응답. **VS Code / IDE**: `unsupported (STOP)` | `unsupported (STOP)` — 입력창 또는 IDE 모델 선택기 사용 |
| **Codex (`codex`)** | 정확한 데스크톱 소유자의 재개된 **다음 턴 설정** (`latestThreadSettings`). 기본 로컬 IPC 소켓이 없거나 수신 서버가 없으면 해당 데스크톱 롤아웃의 마지막 턴 모델(`turn_context`)과 출처를 표시한다. | `model/list` 광고 여부 확인 후 정확한 소유자에게 `thread-follower-update-thread-settings`로 `{model: M}`만 전송하고 재조회로 검증. 활성 턴을 끊지 않음 (`codex-model`은 폐기 예정 UUID 별칭) | `open` / `register --new`: `--model` > `AGENT_BRIDGE_CODEX_MODEL` > `policy.json` `defaults.codex` > `gpt-6.3-astra` |

## 세션 닫기

```bash
python3 "$bridge_cli" close NAME --project PROJECT --retro-file /absolute/retro.txt [--archive] [--keep-route] [--timeout SECONDS]
python3 "$bridge_cli" close NAME --project PROJECT --retro-file /absolute/retro.txt --archive --handoff
python3 "$bridge_cli" close NAME --project PROJECT --finish CLOSE_ID --expect-session UUID
```

일반 `close`는 세션을 중지하거나 분리하고 라우트를 제거한다. `--keep-route`로 라우트를 유지할 수 있다. `--archive`를 사용하면 정확한 세션을 보관한다.

러너의 워크트리 밖에서 `close NAME --project PROJECT --archive --remove-worktree [--landed-in PR_OR_SHA] --retro-file FILE`을 실행한다. 등록된 라우트가 필요하며 `--keep-route`나 `--handoff`와 함께 쓸 수 없다. 대기 중인 Codex 보관을 확인하는 `--finish`에도 `--remove-worktree`와 선택적 `--landed-in`을 붙일 수 있다. 종료와 라우트 제거, 요청한 보관을 확인한 뒤 워크트리 정리를 시작한다. [워크트리 제거](#워크트리-제거)를 참고한다.

`--remove-worktree`를 지정했을 때 Antigravity 턴이 실행 중이면 턴이 끝나거나 `--timeout`이 될 때까지 다시 확인한다. 보관 요청을 보내기 전에 실행 중임을 확인하고 거부한 경우에만 적용한다.

보관이 확인되면 브로커는 별칭을 포함해 정확한 세션의 정리 가능한 서신을 삭제하고, 영향을 받은 수신함 스냅샷을 만료시킨다. 공급자 대화 원문은 유지한다. 일반 종료는 서신을 유지한다. 직접 보관에 `--keep-route`를 사용해도 서신 정리는 수행한다. 직접 보관 전에 브로커 지원 여부와 전달·이어하기·대기 상태를 확인한다. 진행 중인 작업이 있으면 보관을 거부한다. 정리는 서신의 양쪽 주소에 저장된 transport, UUID, 작업 경로를 대조한다. 보관 도중 시작된 작업과 전달이 불명확한 서신은 보존한다. 서신 정리와 라우트 제거는 별도로 저장한다. 공급자의 보관과 요청한 라우트 처리를 확인했고 전달이 불명확한 서신만 남았으면 종료 코드 0을 반환한다. 정리 결과에는 `retained`, `complete: false`, `active_retained: 0`이 표시된다. 진행 중인 서신이나 상태를 분류할 수 없는 보호 기록이 남거나, 정리·라우트 제거를 확인하지 못하면 보관 결과와 함께 보고하며 종료 코드 1을 반환한다. 재시도는 호출자가 결정한다.

| Transport | 일반 종료 | 직접 보관 (`--archive`) |
| --- | --- | --- |
| `claude-peer` | 정확히 등록된 CLI 프로세스에 `SIGTERM`을 보낸다 | 지원되는 Desktop 세션을 보관하고 플래그를 5초 동안 다시 읽는다 |
| `agy` | 대기 중인 대화를 분리한다 | 대화를 보관하고 상태를 재확인한다 |
| `codex` | 라우트를 분리한다 | 작업 경로가 일치하는 스레드와 하위 스레드를 확인해 보관한다. 설정에 따라 루트를 Desktop 네이티브 보관으로 인계한다 |
| `realtime` / `claude` | 라우트를 제거한다 | — |

Claude Desktop 세션의 직접 보관은 세션의 `claude-code-sessions/**/local_*.json` 메타데이터에 `isArchived: true`를 쓰고 5초 동안 다시 읽는다. 실행 중인 앱은 세션을 메모리에 두고 지연 저장(1초, 실행 중에는 3초)으로 그 파일을 다시 쓰므로 바깥에서 쓴 값이 사라질 수 있다. 다시 읽은 값에서 플래그가 사라졌거나 파일을 읽을 수 없으면 `archived: false`, `status: archive_unconfirmed`, `archive_incomplete: true`와 읽은 내용을 `note`에 보고하고 종료 코드 1로 라우트를 유지한다. 그 세션은 앱에서 보관한 뒤 같은 `close`를 다시 실행한다. 그 세션을 실행하는 CLI 프로세스가 없고 Desktop 메타데이터 사본이 모두 `isArchived: true`이면 close는 `status: already_archived`를 보고하고, 아무것도 종료하거나 쓰지 않은 채 라우트를 지운다. 창이 끝날 때까지 남은 플래그는 보관으로 보고하지만, 이후 앱이 그 세션을 저장하면 되돌아갈 수 있다.

### 워크트리 제거

명시적 `close --remove-worktree`는 라우트의 원래 작업 경로가 속한 연결 워크트리를 검사한다. `wt remove PATH`는 관리 대상 루트 아래의 경로나 `<repo>/<agent>-<issue>`로 워크트리 하나를 검사한다. 두 명령 모두 소유자 기록, 변경 사항, 사용 중인 세션과 파일, 탐색 성공 여부를 확인한다. 열린 PR이나 머지 없이 닫힌 PR은 해당 브랜치의 자동 제거를 막는다. `close`는 공급자와 세션 ID가 모두 일치하는 종료한 세션을 실행 여부 검사에서 제외한다. 두 명령 모두 호출자의 공급자와 세션 ID가 소유자 기록과 일치하면 소유자 실행 여부 검사에서 호출자를 제외한다. 호출자의 작업 경로와 열린 파일은 계속 검사한다.

자동 머지 판정은 이후 커밋이 같은 파일을 수정한 스쿼시 트레인처럼 머지된 PR의 헤드가 러너의 `HEAD`를 조상으로 포함하는 경우도 인정한다. `--landed-in PR_OR_SHA`(`#N`, `N`, PR URL, 또는 스쿼시 머지/PR 헤드 SHA)를 지정하면 해당 PR의 머지와 러너 팁이 PR 헤드의 조상인지 검증한다. 조상 관계가 없으면 양쪽 SHA를 표시한다. 분리된 워크트리는 정확한 HEAD가 origin 베이스의 조상이어야 한다.

브랜치가 있는 워크트리가 자동 머지 판정만 통과하지 못하면, 명시적 제거는 로컬 Git의 `refs/bridge/closed/<full-tip-oid>`를 생성하거나 재사용한 뒤 워크트리를 제거한다. 이 ref가 팁과 조상 커밋을 보존한다. ref 이름이 충돌하면 제거를 거부한다. 같은 저장소에서 `git branch recovered <retained_ref>`로 브랜치를 복구할 수 있다. 다른 체크아웃에서 사용하기 전에 해당 ref를 확인한다.

`wt remove`는 `{path, branch, removed, reason?}`을 출력한다. `close`에서는 같은 객체가 `worktree`에 담긴다. 보존 ref가 확인되면 이후 단계의 성공 여부와 관계없이 `retained_ref`, `retained_tip`, `retention_reason`이 포함된다. Git은 워크트리 제거 시 다시 검사하며, CLI는 검사한 팁과 브랜치 ref가 일치할 때만 그 ref를 삭제한다. 브랜치 설정은 Git 설정에 남는다. 워크트리가 제거된 뒤 브랜치 삭제가 실패하면 `worktree_removed: true`, `removed: false`와 사유를 반환한다. 그 사이 브랜치가 전진했다면 새 팁을 유지한다. 제거를 거부하면 종료 코드 1을 반환하며 `wt remove`는 stderr에도 `refused: <path>: <reason>`을 표시한다.

`wt sweep`은 머지가 입증되지 않은 워크트리를 유지하고, 워크트리가 이미 사라진 저장소의 보존 ref도 검사한다. `retained_refs`의 각 항목에는 `repo`, `ref`, `tip`, `base`, `base_tip`, `action`(`keep` 또는 `expire`)이 있다. 보존 기간과 관계없이 정확한 커밋이 설정된 로컬 origin 추적 브랜치의 조상일 때 만료 대상이 된다. `--base BRANCH`는 `origin/BRANCH`를 지정한다. 명시한 베이스가 없으면 ref를 유지한다. 기본 순서는 `origin/HEAD`, `origin/main`, `origin/master`다. Sweep은 로컬 Git ref와 그 정확한 커밋을 사용하며 대체 이력을 무시한다.

`wt sweep --apply`는 같은 베이스 SHA를 검증하고 같은 보존 팁을 삭제하는 작업을 단일 Git ref 트랜잭션으로 수행한다. 두 ref가 각각 검사한 SHA를 직접 가리켜야 한다. 만료 대상은 `result.expired`를 표시하고 실패나 미리 보기에는 `result.reason`을 포함한다. 요약에는 `retention_expirable`, `retention_expired`, `retention_keep` 수가 표시된다. 적용 중 제거 또는 만료에 실패하면 종료 코드 1을 반환한다.

### Codex 세션 다시 열기

```sh
python3 "$bridge_cli" reopen codex-worker --project my-app --session CODEX_UUID
```

기본 로컬 Desktop 저장소와 서명된 번들 Codex CLI가 필요하다. `--session`을 생략하면 프로젝트 회고 원장에서 러너의 세션을 찾고 서로 다른 UUID가 있으면 거부한다. 브로커가 별도 상태 디렉터리를 사용하면 `--state-dir`로 지정한다. 저장된 작업 디렉터리가 사라졌다면 기존 절대 경로를 `--cwd`로 지정한다. 디렉터리 변경에는 네이티브 `thread/resume`을 쓴다. `--title`의 기본값은 저장된 제목이다. `--timeout`은 기본 60초이며 최대 180초다.

사용 중인 이름이나 해당 스레드 또는 하위 스레드에 연결된 라우트는 복원 전에 거부한다. Codex는 `codex unarchive`를 한 번 실행하고 보관 비트와 `sessions/` 아래의 정확한 rollout을 확인한다. 보관 비트가 바뀐 하위 스레드는 `restored_descendants`에 표시하고 기존 큐 작업 디렉터리 검사로 저장된 cwd를 확인한다. CLI 복원 직후에는 스레드가 실행 중인 Desktop 사이드바에 보이지 않을 수 있고, 마지막 턴이 중단됐으면 큐가 일시 정지될 수 있다. 저장 복원이 확인되면 `stage: desktop_resume_required`, `restored: true`, `registered: false`와 종료 코드 1을 반환한다. 정확한 복원 스레드가 안 보이면 Desktop을 다시 불러온다. 출력된 등록 명령을 실행한다. 첫 메시지가 “Queue paused because the turn was interrupted” 배너 아래에 계속 대기하면 해당 스레드에서 Resume을 한 번 누른다. Antigravity는 실행 중인 언어 서버가 필요하며, 실행 중인 대화와 다른 `--cwd`는 쓰기 전에 거부한다. `UpdateConversationAnnotations`를 `archived: false`(및 `--title` 지정 시 `title`)와 `mergeAnnotations: true`로 한 번 보낸 뒤 `GetAllCascadeTrajectories`로 보관 해제(및 제목 일치)를 확인하고 라우트를 등록한다(등록 실패 시 `recovery` 명령 출력). 복원이 불확실하면 `readback`으로 상태를 확인한다. Claude Desktop 세션은 아래에서 다룬다.

### Claude Desktop 세션 다시 열기

```sh
python3 "$bridge_cli" reopen claude-worker --project my-app --session CLAUDE_UUID
```

Claude Desktop에서 보관한 세션은 앱 자체의 재개 링크 `claude://resume?session=UUID`로 복원한다. Desktop이 이미 가진 세션의 보관을 풀고 그 변경을 직접 저장한다. 외부에서 `isArchived=false`를 쓰면 앱의 다음 저장이 덮어쓴다. 실행 중인 세션, Claude Desktop 메타데이터가 없는 세션, 예약 작업 세션, 사용 중인 이름, 어느 프로젝트에서든 그 세션에 연결된 라우트는 거부한다. Claude Desktop은 세션의 작업 디렉터리를 옮길 수 없으므로 저장된 작업 디렉터리가 없거나 `--cwd`가 다르면 거부한다. 링크는 한 번만 연다. 그다음 `isArchived=false`가 나타나고 안정화 구간 동안 유지되는지 확인한다. 보관 상태가 계속되거나 다시 보관되면 `uncertain: true`와 종료 코드 1을 반환하고 다시 시도하지 않는다. `--title`은 복원 뒤 트랜스크립트 제목을 덮어쓴다. 복원이 확인되면 `stage: restored`, `registered: false`와 종료 코드 0을 반환한다. 출력된 `recovery` 명령으로 라우트를 등록한다. 첫 메시지가 세션을 깨운다.

### Codex 일괄 보관

```bash
(umask 077; python3 "$bridge_cli" archive-sweep --cwd-prefix /absolute/workspace > archive-manifest.json)
python3 "$bridge_cli" archive-sweep --apply --manifest archive-manifest.json
```

기본 명령은 브로커 라우팅 스냅샷을 읽고 네이티브 SQLite DB를 조회한다. Codex가 DB를 열고 있으면 원본을 읽기 전용 트랜잭션 하나로 읽으며, 쓰기가 계속돼도 일관된 상태를 본다(#424). WAL이나 공유 메모리 파일이 없으면 소유자 전용 임시 디렉터리에 복사해 조회하므로 SQLite의 보조 파일은 임시 디렉터리에만 생긴다. 이때 복사 중 원본이 바뀌거나 롤백 저널이 있으면 매니페스트 생성을 거부한다. Codex를 시작하거나 브로커에 요청을 보내지 않는다. 절대 경로 `--cwd-prefix`는 경로를 정규화하고 구성 요소 단위로 하위 스레드까지 검사한다. 생략하면 저장소 전체를 조사한다. 매니페스트에 ID, 제목, 작업 경로, 마지막 활동 시각(Unix 초), 사유, 하위 스레드 집합, 거부 내역이 담긴다. 비공개로 보관하고 적용 전에 검토한다. 적용은 본문의 SHA-256 다이제스트, 저장소, 라우팅 디렉터리, 범위를 확인하고 검토한 그룹을 재검사한다. 다이제스트는 편집 검사용이며 서명은 아니다. 적용 시 접두사를 명시하면 매니페스트와 같아야 한다. 브로커가 소켓의 `.state`와 다른 디렉터리를 쓰면 실제 `--state-dir`을 지정한다. 미리보기는 `CODEX_SQLITE_HOME`, `CODEX_HOME`, 기본 Codex 홈 순서로 `state_5.sqlite`를 찾는다. SQLite가 다른 위치에 있으면 `CODEX_SQLITE_HOME`을 지정한다. 적용할 때 번들 Codex도 같은 DB를 사용해야 한다.

일괄 적용은 작업 경로가 사라졌거나 보관된 생성 조상이 있는 미보관 스레드를 후보로 삼는다. 이 후보에 속한 검토된 하위 스레드는 작업 경로가 남아 있어도 대상이 될 수 있다. Codex 직접 종료(`close --archive`)도 지정한 루트와 기록된 하위 스레드에 같은 작업 경로 예외를 적용한다. 라우트 보호에서 제외되는 라우트는 정확한 종료 대상뿐이다. 다른 등록 라우트, 활성 채널 바인딩, 스레드 작업 공간 안에 현재 작업 경로를 둔 프로세스는 보관을 막는다. 직접 종료에서는 Codex가 띄운 프로세스만 센다(#422). 일괄 보관은 미보관 스레드의 마지막 활동이 24시간 미만이면 거부한다. 직접 종료에서는 지정한 루트와 기록된 하위 스레드에 활동 시각 제한을 적용하지 않는다. 하위 스레드가 보호 대상이거나 접두사 밖이거나 검토 목록에 없으면 후보를 거부한다. 일괄 보관은 브로커 라우트와 서신을 유지한다.

직접 종료와 일괄 보관은 검토된 하위 집합을 말단부터 처리하고 보호 조건과 하위 집합을 다시 확인한다. 저장 모드 경로에서는 번들 Codex 앱 서버의 `thread/archive`를 호출한다. `count`는 보관 비트를 다시 읽어 판정한다. 라우트의 스레드는 `verify_archive`가 네이티브 보관(보관 비트와 `archived_sessions` 아래의 정확한 rollout)을 확인해야만 종료로 본다. 보관 비트만 있고 rollout이 `sessions/`에 남아 있으면 `not_archived`(`reason: "rollout_not_archived"`)로 알리고 라우트를 유지한다. RPC 거부나 응답 불확실성은 `provider_error`에 별도로 담는다. 일부가 `not_archived`면 종료 코드는 1이며 독립 후보는 계속 처리할 수 있다. 저장 앱 서버 경로에서는 실패한 하위 스레드의 조상을 연쇄 보관으로 재시도하지 않도록 건너뛴다. 이 경로의 직접 종료는 루트의 네이티브 보관이 확인된 뒤 기존 서신·라우트 검사를 거쳐 일치하는 라우트를 제거한다.

직접 종료(`close --archive`)는 검증된 Desktop 앱 서버가 띄운 도우미와 Codex가 띄우지 않은 모든 프로세스를 작업 폴더의 점유 검사에서 제외한다(#422). 보관을 확인하지 못한 상태에서 Codex 프로세스나 그 아래에서 시작된 프로세스가 있으면 종료를 거부한다. 부모 관계를 읽지 못한 프로세스가 있어도 거부한다. Codex 부모가 먼저 끝나고 남은 프로세스는 Codex가 띄운 것으로 세지 않는다. 일괄 보관에는 예외가 없다. 루트와 모든 하위 스레드의 네이티브 보관이 확인되면 해당 프로세스가 있어도 같은 종료 명령으로 라우트를 제거한다. 직접 종료는 하위 스레드를 검사한 뒤 등록된 루트 스레드에 자기 보관 지시 한 건을 큐에 넣는다. 턴이 진행 중이면 그 턴 뒤에 처리할 수 있다. 브로커는 제출 전에 라우트를 예약하고, UUID와 작업 경로가 일치하고 보관 비트와 `archived_sessions`의 rollout이 모두 확인되면 라우트를 제거한다. #211에서 Desktop 26.1117.41037 (29803)으로 측정했을 때, 큐 턴이 자기 스레드에 네이티브 보관 도구를 호출했고 rollout이 `archived_sessions`로 이동했다. Desktop 사이드바에서도 재시작 없이 대화가 사라졌다.

Codex 자기 보관의 큐 경로에서는 브로커 예약, 큐 검사, 제출, 보관 확인에 기본 180초를 사용한다. `--finish`를 포함한 다른 종료 경로의 기본값은 10초다. `--timeout`을 지정하면 해당 값을 사용한다. 큐 제출 전에 기한이 만료됐다는 결과가 나오면, 제출된 큐 항목이 없으므로 `--timeout 180`으로 다시 실행할 수 있다.

기본 Codex 큐 종료에서만 부모의 자기 보관 큐 항목 한 건으로 Desktop이 점유한 하위 스레드까지 보관할 수 있으며, 검토한 정확한 하위 트리와 디스크에 기록된 턴 종료 상태를 읽기 전용으로 확인하고 마지막에 빈 큐 → 안정된 종료 상태의 rollout → 공통 1초 대기 → 안정된 종료 상태의 rollout → 빈 큐 순으로 확인한다.

종료 예약과 큐 제출에는 계속 검토한 하위 트리가 정확히 일치해야 한다. 검토 목록이 저장된 대기 중 종료에서 `close --finish`는 기존 검토 구성원과 다이제스트를 보존한다. 라우트를 제거하려면 루트와 나중에 추가된 스레드를 포함한 모든 하위 스레드의 네이티브 보관 비트와 `archived_sessions`의 rollout을 확인해야 한다. 늦게 추가된 스레드의 보관이 이미 확인되면 재확인만으로 종료할 수 있다. 보관이 확인된 늦은 하위 스레드는 추가 결과 행에 `method: late_native_readback`으로 표시된다. 늦게 추가된 스레드가 보관되지 않았으면 finish는 `reason: late_descendant_not_archived`를 반환하고, `descendant`에 해당 스레드를, `finish_command`에 같은 종료 명령을 표시한다. Desktop에서 해당 스레드를 직접 보관한 뒤 출력된 명령을 다시 실행한다. 등록된 라우트나 활성 채널이 스레드를 보호하면 finish는 `reason: native_close_subtree_protected`를 반환하고 예약을 유지한다. 보호된 스레드는 그대로 둔다. 검토 목록이 없는 이전 예약에는 기존 전체 집합의 다이제스트가 계속 적용되므로 집합이 바뀌면 finish를 완료할 수 없다.

Codex 종료는 스레드의 보관 비트와 `archived_sessions` 아래에 연결된 정확한 rollout을 읽기 전용으로 확인한다. Zstandard rollout은 Python의 선택 모듈 `compression.zstd`를 사용할 수 있으면 압축을 풀어 `session_meta`의 UUID를 대조한다. 모듈이 없으면 정확한 rollout 파일명의 UUID와 Zstandard 매직 바이트로 보관 대상의 식별만 확인한다. Zstandard 보관 판정은 `rollout_format: zstd`와 식별 근거(`filename` 또는 `session_meta`)를 표시한다. 스레드별 보관 판정이 제공되면 `results`에서 확인되지 않은 행마다 `reason`이 표시된다. 명령, 옵션, 종료 코드는 그대로다. 일반 JSONL은 첫 `session_meta` 레코드의 UUID를 대조한다. Zstandard 디코더를 사용할 수 있는 환경에서 `session_meta`를 읽을 수 없거나 UUID가 다르면 보관을 확인하지 못한 것으로 처리한다. `session-usage` 등 대화 기록을 읽는 기능은 레코드를 디코딩해야 한다. 보관 판정은 Codex 상태에 쓰지 않으며 의존성을 추가하지 않는다. Python은 3.14에서 이 선택 모듈을 추가했다. [Python `compression.zstd` 문서](https://docs.python.org/3/library/compression.zstd.html).

최종 확인 뒤에 들어온 새 워커 입력, 이미 전달됐지만 1초 대기 뒤에야 턴 시작이 디스크에 기록되는 작업, 그 밖에 Desktop의 루트 보관과 맞물리는 타이밍으로 워커 작업이 중단될 수 있으며, 이는 감수하는 잔여 위험이다.

종료 결과와 브로커의 `close_archive` 이벤트는 검증이 끝나면 `archive_path: "self_archive"`를 표시하며, 큐 접수가 확인된 루트 항목이 보관을 미룬 하위 스레드까지 보관한 경우에는 `archive_path: "root_cascade"`를 표시한다. 제출 전에 큐를 사용할 수 없으면 이유와 함께 `not_archived`를 반환하고 예약을 풀어 라우트를 유지한다. `reason`에는 큐 CLI를 실행하지 못했다는 등 정해진 거절 사유가 표시될 수 있다. 보관 비트가 이미 설정돼 있어도 네이티브 보관 rollout까지 확인해야 완료로 처리한다. 브로커 소유자의 `policy.json`에 `"codex_self_archive": false`를 설정하면 직접 네이티브 보관을 사용한다.

자기 보관 큐 접수가 확인되면 브로커는 예약에 접수 확인을 기록하고, 큐 깨우기 사전 검사를 통과하면 해당 스레드를 한 번 깨우도록 요청한다. 깨우기에는 별도의 30초 한도가 있다(`codex_wake_open.py`의 `QUEUED_WAKE_TIMEOUT`). URL 열기에 성공하면 `wake_requested: true`를, 그 외에는 `wake_requested: false`와 `wake_reason`을 반환한다.

Codex 직접 자기 보관에서 큐 접수가 불확실하거나 제한 시간 안에 보관을 확인하지 못하면 종료 코드 1과 함께 `pending_self_archive` 및 해당 예약의 `close_id`를 반환한다. 이 결과의 최상위 `reason`에는 항상 값이 들어 있다. 이미 예약된 종료도 같은 상태와 예약을 반환한다. JSON 결과에는 같은 CLI, 브로커 소켓, 라우트, 프로젝트, 종료 ID, 예상 세션 UUID를 사용하는 셸 인용 처리된 `finish_command` 문자열 하나가 들어 있다. 호출자가 요청한 경우 `--remove-worktree`도 포함된다. `close --archive`를 다시 실행하면 기존 예약만 보고하며 큐에 다시 넣거나 스레드를 깨우지 않는다. 반환된 명령으로 종료를 마무리한다. 아직 대기 중이면 `--finish`의 JSON 결과에도 명령이 다시 표시된다. 확정적으로 거부되어 예약이 해제되면 `finish_command`는 생략한다. 브로커가 재시작해도 라우트는 종료 중으로 유지된다.

`close NAME --project PROJECT --finish CLOSE_ID --expect-session UUID`로 네이티브 보관 상태를 확인하고 라우트를 정리한다. 보관이 아직 확인되지 않았고 예약에 큐 접수 확인이 기록되어 있으면, 같은 시간 한도로 깨우기를 한 번 요청한 뒤 보관을 다시 확인한다. 이미 보관이 확인됐거나, 큐 접수가 불확실하거나, 이전 예약에 접수 확인 기록이 없으면 `wake_requested: false`와 `wake_reason`을 반환한다. 보관을 확인한 뒤 대기 중인 회고를 기록한다.

보호 조건 확인과 네이티브 보관은 별도 동작이다. 마지막 확인 뒤에 라우트, 프로세스 작업 경로, 활동, 하위 관계가 바뀔 수 있다. 저장 앱 서버 경로에서 검토 목록 밖 스레드가 새로 보관되면 해당 하위 스레드 UUID로 즉시 `thread/unarchive`를 호출해 결과를 다시 읽는다. `restored_unlisted`는 복구를 확인한 목록이다. 복구 실패, 다른 스레드의 보관 비트 변경, 상태 확인 불가를 감지하면 추가 보관을 중단하고 종료 코드 1을 반환한다. 자동 재시도는 없다. 저장 앱 서버 경로는 보관을 확인한 뒤 같은 Codex 프로필에서 실행할 `undo` 명령을 출력한다. 네이티브 보관 해제는 이미 보관되어 있거나 이후 보관된 하위 스레드에도 연쇄 적용될 수 있으며 일부만 처리될 수도 있다. 따라서 출력된 ID만 해제하거나 앞선 상태를 모두 복원한다고 보장할 수 없다. 실행 전에 현재 하위 집합을 검토한다. 일괄 보관과 직접 종료의 저장 상태 경로에서는 저장된 보관 비트를 확인한다. Desktop 종료 인계는 보관된 원문 파일까지 확인한다.

직접 네이티브 보관에서 Desktop이 쓰기 권한을 쥐고 있으면 `not_archived`와 `reason: "desktop_holds_thread"`를 반환하고 라우트를 유지한다. Desktop이 미보관 하위 스레드를 점유해 부모 보관을 막으면, 부모의 종료 결과 `note`에 그 이유가 표시되고 부모 라우트는 유지된다. Agent Bridge는 Codex 상태(`state_5.sqlite`)를 읽어 결과를 확인한다.

보호 조건 확인과 네이티브 보관은 별도 동작이다. 마지막 확인 뒤에 라우트, 프로세스 작업 경로, 활동, 하위 관계가 바뀔 수 있다. 저장 앱 서버 경로에서 검토 목록 밖 스레드가 새로 보관되면 해당 하위 스레드 UUID로 즉시 `thread/unarchive`를 호출해 결과를 다시 읽는다. `restored_unlisted`는 복구를 확인한 목록이다. 복구 실패, 다른 스레드의 보관 비트 변경, 상태 확인 불가를 감지하면 추가 보관을 중단하고 종료 코드 1을 반환한다. 자동 재시도는 없다. 저장 앱 서버 경로는 보관을 확인한 뒤 같은 Codex 프로필에서 실행할 `undo` 명령을 출력한다. 네이티브 보관 해제는 이미 보관되어 있거나 이후 보관된 하위 스레드에도 연쇄 적용될 수 있으며 일부만 처리될 수도 있다. 따라서 출력된 ID만 해제하거나 앞선 상태를 모두 복원한다고 보장할 수 없다. 실행 전에 현재 하위 집합을 검토한다. 일괄 보관은 저장된 보관 비트를 확인한다. Codex 종료는 직접 종료든 Desktop 인계든 보관된 원문 파일까지 확인한다.

### Codex 네이티브 보관 인계

등록된 종료 담당자가 없으면 기존 회고 옵션과 함께 `close NAME --project PROJECT --archive --handoff`를 실행한다. Desktop에서 정확한 스레드를 보관한 뒤 반환된 식별자로 `close NAME --project PROJECT --finish CLOSE_ID --expect-session UUID`를 실행한다. 이 경로에서는 대상 스레드에 턴을 시작하지 않는다. Desktop 빌드 33106에서 수동 인계 전 과정을 검증했다.

`--archive --handoff`는 정확히 등록된 Codex 대화의 보관 인계를 준비하고 `session`, `cwd`, `close_id`를 반환한다. 활성 채널, 같은 대화의 다른 별칭, 전송 대기 중이거나 진행 중인 서신과 응답 대기·공급자 이어하기가 있으면 준비를 거부한다. `received` 상태의 단방향 메시지와 회신은 종료 검사에서 완료로 본다. 해당 경로에서 보낸 `codex_turn_error` 알림은 그 경로의 미완료 서신 검사에서 제외한다. 알림을 발송 중일 때는 활성 전송 보호가 적용된다. 발신자를 종료할 때는 라이브 `claude-peer` 또는 `agy` 세션에 직접 전송한 `submitted` 회신도 완료로 본다. Codex 큐에 접수된 `submitted` 회신은 계속 종료를 막는다. `received` 상태의 일반 요청과 `in_progress` 상태의 모든 메시지는 여전히 종료를 막는다. 오류에 종료를 막는 메시지 ID가 표시된다. 정확히 같은 세션과 작업 경로에 속한 전달 불명확 기록은 보관을 확인한 뒤에도 멱등성 키와 함께 유지하며 재전송하지 않는다. 종료 대기 라우트는 재시작 후에도 남고 전달, 교체, 일괄 다시 열기를 막는다. 인계 명령을 다시 실행하면 대기 상태를 확인한다. 인계에는 `--keep-route`를 사용할 수 없다.

권한을 받은 별도의 Codex Desktop 담당자가 대상의 UUID, 작업 경로, 활성 턴이 없는 상태를 확인한다. 로드되지 않은 대상도 정확한 대화와 작업 경로를 확인할 수 있고 활성 턴이 없으면 처리할 수 있다. 정확한 로컬 Desktop 소유자를 확인하고 `set_thread_archived`에 정확한 `threadId`, 확인한 로컬 호스트, `source: codex`, `archived: true`를 전달해 한 번 호출한다. 사용자가 Desktop에서 정확한 대화를 직접 보관할 수도 있다. 원래 식별자로 `--finish`를 실행한다. 보관 플래그와 읽을 수 있는 네이티브 보관 원문 파일을 확인한 뒤 서신을 정리하고 일치하는 라우트를 제거한다. 사이드바 갱신 여부는 Desktop에서 별도로 확인할 수 있다. 검증 실패나 시간 초과 시 종료 대기 라우트를 유지한다. 앱 응답이 불명확하면 보관을 다시 시도하기 전에 finish로 확인한다.

#### Codex 종료 담당자 등록

소유자는 `set_thread_archived`를 사용할 수 있는 기존 Codex Desktop 채팅 하나를 지정할 수 있다. 해당 Codex UUID와 `realtime` 발신자를 같은 프로젝트에 등록한다. 브로커의 소유자 전용 `<state-dir>/close-operator.json`에 권한 `0600`으로 저장한다.

```json
{"project":"ops","name":"archive","session":"OPERATOR_UUID","sender":"trigger"}
```

등록 정보에 선택 항목인 불리언 `"prefer_native_for_direct": true`를 설정하면 Codex 직접 종료(`close --archive`)에서 루트를 Desktop 네이티브 보관으로 인계한다. 기본값은 `false`다. 기본 직접 종료는 자기 보관을 큐에 넣는다. `--keep-route`를 지정하면 직접 네이티브 보관을 사용하고 라우트를 유지한다. 설정을 켜면 기존 보호 조건과 하위 집합을 검사하고 말단부터 처리한다. 검토된 하위 스레드의 보관을 확인한 뒤 정확한 루트만 인계한다. 네이티브 인계를 선택한 루트는 해당 경로에서만 처리한다. Agent Bridge는 어느 경로에서도 보관 비트를 Codex 상태에 직접 기록하지 않는다.

담당자가 등록되어 있으면 새 인계는 대상과 종료 식별자가 고정된 제어 요청을 한 건 만들고 `operator_message_id`와 `operator_delivery`를 반환한다. `prefer_native_for_direct`를 켠 상태에서 직접 종료가 보호 조건을 검사한 뒤 인계를 선택하면, 기본 Desktop IPC 소켓이 없거나 연결을 거부할 때 기본 로컬 브로커 소켓에서 검증된 Desktop 알림 큐를 사용할 수 있다. 명시적 `--handoff`는 IPC로 담당자에게 알린다. 일반 Codex 알림과 같은 로컬 소유자, 서명된 번들 CLI, 기본 큐 저장소를 확인한다. 로컬 Desktop 앱 서버 프로세스가 두 개이거나 브리지가 확인하지 못하는 프로세스가 큐를 쥐고 있으면 큐 전달을 거부한다. 고정 알림은 `close-operator MESSAGE_ID`를 안내하며 브리지 메시지 UUID만 담는다. 일반 서신은 `receive-codex`로 읽는다. 등록된 담당자 대화가 새 턴을 시작할 수 있어야 알림을 처리할 수 있다. 제어 요청을 받으려면 로컬 브로커 소켓에도 접근할 수 있어야 한다. 로드되지 않은 담당자 채팅은 깨우기 요청이 불러온다(#413). 동시에 실행한 종료는 같은 담당자 채팅을 쓰므로, 각 종료는 다른 요청이 전달될 때까지 최대 60초 기다린 뒤 자기 요청을 보낸다. 보내지 못한 요청은 `pending`으로 남고 `operator_error`에 이유가 나온다. `--finish`는 보관 여부만 확인하므로, 같은 `close` 명령을 다시 실행해 요청을 보낸다(#401). 브로커 기록에 요청이 없으면 같은 명령이 같은 종료 ID로 요청을 다시 만든다(#403).

기본 로컬 브로커에서 직접 종료는 차례로 처리된다(#424). 담당자 채팅에는 종료 요청이 한 번에 하나만 들어간다. 나머지는 브로커에 `pending`으로 남고 종료 결과에는 `operator_delivery: "waiting"`이 나온다. 앞 요청이 끝나면 브로커가 가장 오래된 요청을 보낸다. 10분 동안 진행이 없는 요청은 줄을 더 막지 않지만 자동으로 다시 보내지도 않는다. 브로커가 요청을 스스로 보내는 것은 한 번뿐이다. 보내기 전 검사에서 거부되면 2분 뒤 다른 요청 다음 순서로 다시 검사하며, 세 번까지 한다. 한 번 전달된 뒤 담당자가 놓아주었거나 접수 단계에서 거부된 요청은 같은 `close` 명령을 실행할 때까지 `pending`으로 남는다. 마지막 사유는 `show MESSAGE_ID`에 나온다. 전달 결과가 불명확한 요청은 여기에 해당하지 않으며 다시 보내지 않는다. 명시적 `--handoff` 요청은 바로 보낸다.

큐 접수는 알림 제출을 확인한다. 직접 종료의 인계가 대기 중이면 `status: "awaiting_native_archive"`와 종료 코드 1을 반환한다. 반환된 담당자 메시지 ID로 `wait MESSAGE_ID --timeout 60`을 실행하거나, 원래 라우트와 반환된 식별자를 사용해 `close NAME --project PROJECT --finish CLOSE_ID --expect-session UUID`로 완료를 확인한다. 전달이 실패하거나 중단되면 수동 확인을 위해 종료 대기 라우트가 남는다. 전달 결과가 불명확하면 자동으로 재전송하지 않는다.

담당자가 이미 라우트를 제거했다면, finish는 프로젝트, 라우트, 종료 ID, 세션이 모두 일치하는 `done` 기록이 남아 있고 해당 세션의 네이티브 보관이 다시 확인될 때 종료 코드 0과 `already_finished: true`를 반환한다.

담당자 채팅이 보관됐거나 전달이 실패해서 인계를 받을 담당자가 없으면 Codex에서 스레드를 네이티브로 보관한 뒤 `close NAME --project PROJECT --finish CLOSE_ID --expect-session UUID`를 실행한다. 이 명령은 네이티브 보관을 확인한 뒤 라우트를 제거한다. 외부에서 Codex 상태에 보관 비트를 기록하던 `--saved-state` 해제는 제거됐다(#212). Codex가 실제로 보관한 적이 없어 `codex unarchive`와 Codex 큐가 그 스레드를 거부했기 때문이다. 이제 `--finish --saved-state`는 그 사유와 함께 종료 코드 1로 끝난다. 명시적 `--handoff`는 라우트를 예약하기 전에 등록된 담당자를 확인하고, IPC로 닿지 않으면 거부한다.

`prefer_native_for_direct`가 켜져 있으면 Desktop의 정확한 writer 거절이 확인되고 턴이 종료된 자식의 롤아웃이 그대로일 때 루트 보관으로 넘길 수 있다. `close-operator`는 루트를 반환하기 전에 검토한 하위 트리, 작업 경로를 쓰는 프로세스, 자식의 큐와 턴 상태를 다시 확인한다. 기존과 같은 루트 보관 및 finish 명령을 사용한다. 루트나 자식 중 하나라도 네이티브 보관 증거가 확인되지 않으면 finish는 라우트를 유지한다.

등록된 채팅에서 전달받은 `close-operator MESSAGE_ID`를 실행한다. 이 명령은 등록 정보, 호출자 대화, 종료 대상과 세대를 대조한다. 대상이 대기 중인지 확인한 뒤 보관하고, 반환받은 식별자로 finish를 실행한다. 라우트 제거를 확인한 뒤 `operator_receipt: needs_reconciliation`과 종료 코드 1이 표시되면 완료 기록을 수동으로 남겨야 한다. 보관과 라우트 상태를 확인한 뒤 제어 요청을 완료로 처리한다.

## 유휴로 닫힌 Claude 세션 깨우기 (이슈 #115)

```bash
python3 "$bridge_cli" wake NAME --project PROJECT [--timeout 30]
```

Claude 데스크톱은 세션을 스스로 닫는다(앱 `main.log`에서 관찰, CLI 2.1.317). `[WarmLifecycle:session] Idle timeout reached`는 안 보이는 세션을 마지막 턴 뒤 900초에 멈추고, `[CliGovernor] pressure evicting`은 메모리가 부족할 때 가장 오래 쉰 세션을 멈춘다. CLI가 끝나고 `~/.claude/sessions/<pid>.json`과 inbox 소켓이 사라진다. 대화 기록과 데스크톱 메타데이터(`claude-code-sessions/**/local_*.json`의 `cliSessionId`)는 남는다.

`wake`(그리고 대상이 사라진 `claude-peer` push)는 `cliSessionId`로 데스크톱 세션을 찾고 `open -g`로 `claude://claude.ai/epitaxy/<local_id>`를 연다. 앱이 그 세션으로 포커스를 옮기며 데운다. 앱 자신의 CLI가 `--resume`으로 뜨고, 같은 `sessionId`와 `hostSessionId`가 새 PID로 돌아오며, CLI는 턴 없이 시작 단계에서 inbox 소켓을 연다. 브릿지는 CLI를 직접 띄우지 않고 입력창에 타이핑하지 않는다. `open -g` 자체도 남은 깨우기 한도 안에서만 기다린다(최대 10초, 최소 0.25초). 한도가 이미 다 쓰였으면 링크를 열지 않는다.

| 결과 | 뜻 | Push |
| --- | --- | --- |
| `already-live` | inbox가 이미 돌고 있다. 아무것도 열지 않는다 | 한 번 push |
| `woken` | 같은 세션이 `--timeout` 안에 inbox 소켓과 함께 돌아왔다 | 한 번 push (결과에 `wake`, 노트 `after wake (woken)`) |
| `unsupported` | 아무것도 열지 않는다: 보관됨, 예약 작업 세션(앱이 `CLAUDE_CODE_HARBOR_KITE=0`으로 띄워 inbox가 꺼져 있다), inbox가 꺼진 채 실행 중, IDE 세션(`<scheme>://anthropic.claude-code/open?session=ID`는 있으나 측정 안 됨), ID에 맞는 데스크톱 세션 없음 | `pending`으로 복귀, 보낸 것 없음 |
| `uncertain` | 링크 열기가 실패하거나 시간을 넘겼다. 또는 링크는 열었지만 제한 시간 안에 기록이 안 뜨거나, 소켓이 없거나, 다른 호스트의 기록이 떴다 | `pending`으로 복귀, 보낸 것 없음. 자동으로 다시 열거나 다시 보내지 않는다 |

깨우는 동안 메시지는 `dispatching`에 묶여 있다. 같은 세션으로 두 번째 `claude-peer` push가 오면 링크를 또 열지 않고 그 뒤에서 한 번 기다린다. 기다림은 깨우기 제한 시간 + 10초와 두 번째 push 자신의 전송 한도 안이고, 쓰기용 5초를 남긴다. 앞 메시지가 전달로 끝나면 두 번째도 같은 호출자 토큰 `claim-guarded` 경로(응답을 잃었을 때의 1회 해제 포함)로 다시 claim해서 한 번 push한다(결과에 `behind: {id, state}`). 아니면 아무것도 보내지 않고 `pending`으로 남으며, 위의 차단된 전송 노트에 앞 전달이 끝난 상태를 붙여 기록한다: `pending behind <id> since <time> (<상태>); not sent`. 앞 전달이 `uncertain`이면 기다리지 않고 바로 그 노트를 단다. 브로커의 `note-pending` 작업은 메시지가 아직 `pending`일 때만 노트를 기록하고, 아니면 `noted: false`를 돌려준다. 그래서 그사이 다른 호출자가 잡은 claim을 덮어쓰지 않는다. 이 작업이 없는 브로커는 `Unknown operation`으로 답하고, 그때 노트는 CLI 결과에만 나오며(`note_scope: local`) 브로커에는 아무것도 기록하지 않는다. `unsupported`나 `uncertain` 뒤에는 앱에서 세션을 확인하고 `deliver MESSAGE_ID`로 한 번 다시 시도한다. 링크를 열면 앱이 보여 주는 세션이 바뀌고, `open -g`여도 앱이 앞으로 올 수 있다.

## 원격 MCP 세션 모델 선택

비공개 MCP에서 `bridge:read` 권한으로 `bridge_models_list`를 호출하면 승인된 워크스페이스와 에이전트 종류에 맞는 모델 ID가 나온다. Codex와 Antigravity는 반환된 ID를 `bridge_session_create`의 `model`에 지정할 수 있다. 생략하면 기존 기본값을 사용한다. 같은 생성 멱등성 키로 모델을 바꾸면 충돌한다. [세션 모델 선택 계약](../../skill/agent-bridge/references/remote-mcp.md#session-model-selection).

파사드를 중지한 뒤 로컬 운영자는 `--recover-message-send`로 결과가 불명확한 메시지 전송을 복구할 수 있다. [메시지 복구 절차](../../skill/agent-bridge/references/remote-mcp.md#recover-an-unknown-message-send).

## 비공개 MCP 독립 inbox

브로커에 메시지를 기록하기 전에 라우트 또는 세션 충돌이 확인되면 `BACKEND_UNAVAILABLE`과 고정된 `ROUTE_CHANGED:` 메시지를 반환한다. 최초 접수에서 발견하면 작업을 만들지 않고 도구 오류를 반환하며, 접수 후 발견하면 해당 작업을 `failed`로 끝내 점유를 해제한다. 파사드는 라우트를 자동으로 바꾸거나 메시지를 다시 보내지 않는다. 브로커 send를 시도한 뒤 발견한 라우트 불일치는 `unknown`으로 남긴다.

기존 CLI `inbox`·`ack` 의미는 그대로 유지된다. 비공개 MCP 파사드(`scripts/mcp_server.py`)에서 `--phase1-config`에 `"inbox_enabled": true`를 명시하면 `bridge_inbox_list`·`bridge_message_get`으로 독립(`reply_to: null`) 수신 메시지를 소비 없이 읽고, 처리 후 `bridge_message_ack`로 명시적으로 `done` 처리할 수 있다. `bridge_message_reply({message_id, message, idempotency_key})`는 서명된 수신함 ID를 받아 원문에 고정된 반환 경로로 답장한다. ACK와 답장에는 모두 `bridge:message:send` 권한이 필요하다. 답장하면 원문은 보통 `answered`로 바뀐다. 원래 핸들과 브로커 기록이 남아 있는 동안 동일한 인자로 호출하면 재전송 없이 기록된 전송 상태를 읽는다. 쓰기 결과가 불명확해도 자동 재전송하지 않는다. 질문에 대한 답장(correlated reply)은 기존 `bridge_operation_get` 전용이다. 소유자가 `inbox_route_prefixes`로 편입한 realtime 라우트도 `bridge_inbox_list`에 나온다. 페이지네이션·용량·토큰 검증·배포 게이트는 [remote-mcp.md](../../skill/agent-bridge/references/remote-mcp.md#independent-inbox-issue-48-explicit-opt-in)를 따른다.

비공개 설정에 선택 필드 `inbox_route_prefixes`를 넣을 수 있다. 승인된 워크스페이스의 `project`를 라우트 이름 접두어 목록에 대응시키는 맵이다(예: `{"my-project": ["coord-"]}`). 파사드는 다음 네 조건을 모두 만족하는 살아 있는 브로커 라우트를 소유자의 수신함에 편입한다. 라우트의 project가 맵의 키이면서 승인된 워크스페이스의 project일 것, 이름이 그 project의 접두어 중 하나로 시작할 것, transport가 `realtime`일 것, session이 없을 것. 라우트의 다른 속성은 믿지도 요구하지도 않으며 cwd는 어디여도 된다. 원격 호출자가 라우트를 고를 수는 없다. 편입된 라우트는 불투명한 `ar_` 수신함 ID를 받고, 이미 소유 세션의 반환 라우트인 이름은 그 세션에 남는다. 이 설정이 넓히는 것은 그 라우트의 메일을 읽고, ACK하고, 답장하고, 알림을 받는 일뿐이다. 세션 생성, 새 워크스페이스, 다른 라우트로의 전송 권한은 생기지 않으며 `bridge_message_send`는 `ar_` ID를 거부한다. 답장은 메일이 도착한 그 편입 라우트 이름으로 나간다. 필드가 없거나 `{}`이면 동작은 이전과 같다. 접두어는 `[a-z][a-z0-9_-]{0,31}` 형식이어야 하고, project당 최대 8개, 맵에는 최대 8개 project까지 쓸 수 있으며, 승인되지 않은 project는 시작할 때 거부된다. 필드를 쓰면 수신함 호출마다 설정된 project별로 브로커 라우트를 한 번 읽고, 브로커에 닿지 않으면 `BACKEND_UNAVAILABLE`을 반환한다. 편입 전에 도착한 메일은 알림을 만들지 않지만 `bridge_inbox_list`에는 나온다. 설정 변경은 파사드를 다시 시작한 뒤 적용된다. 자세한 내용은 [remote-mcp.md](../../skill/agent-bridge/references/remote-mcp.md#owner-realtime-routes-in-the-inbox-issue-186)를 따른다.

허용된 세션이 작업 중이거나 답장을 기다리는 동안에도 서로 다른 키의 MCP 요청을 접수한다. 전송 순서는 같은 UUID와 transport 안에서 유지되고 결과는 각 작업에 따로 연결된다. 쓰기 결과가 불명확하면 해당 대상만 격리되고 `SESSION_BUSY`가 반환될 수 있다. 결과를 알 수 없는 작업은 재전송하지 않으며 전체 active/unknown 작업 64개 한도에 포함된다.

브로커 발송 전에 라우트 충돌이 확인되면 `BACKEND_UNAVAILABLE`과 `ROUTE_CHANGED:` 메시지를 반환한다. 최초 접수에서 발견하면 작업을 만들지 않고, 접수 뒤에 발견하면 작업을 `failed`로 종료한다. 발송 시도 뒤에 확인된 라우트 불일치는 `unknown`으로 남긴다.

원격 MCP Events에는 `events_enabled: true`, `inbox_enabled: true`, `bridge:read`가 필요하다. 활성 구독과 일치하는 서명된 `bridge.inbox.message.created` 웹훅이 도착하면 웹의 ChatGPT Work 채팅이나 Cloud를 선택한 Desktop Work 채팅이 깨어날 수 있다. 알림에 `operation_id`가 있으면 `bridge_operation_get`으로 기록된 답장을 읽는다. 독립 메시지는 수신함 도구로 읽고 명시적으로 ACK한다. 알림이 누락되면 수신함과 알고 있는 작업 ID를 다시 조회한다. 알림의 재생과 자동 재시도는 지원하지 않는다. [Events 계약과 설정](../../skill/agent-bridge/references/remote-mcp.md#optional-mcp-events)을 참고한다.

## 메시지 체크포인트 복원

Codex 훅의 서신 제시는 소유자 전용 서신 레코드에 `codex_hook_offer_recorded: true`로
저장되며 `show MESSAGE_ID`에 나타날 수 있다. 이 필드가 있으면 값은 불리언 `true`이며,
브로커가 서신 제시를 기록했다는 뜻이다. 조회 확정 여부는 큐 조회 상태로 확인한다.

소유자 전용 `correspondence.json`은 메시지·전달 상태·중복키·ACK 시각과 차단 중인 전송의 `dispatch_started_at`을 보존한다. 저장할 때마다 내용으로 버전을 정한다. 명시적 단방향·답장 기한 또는 축약 영수증이 남아 있으면 버전 2를 쓰고, 그 조건이 모두 사라진 뒤의 저장은 버전 1을 쓴다. 완료 시각 등만 채우는 TTL 준비는 버전을 올리지 않는다. 전달 이유는 실패한 Codex 전송의 `archived`를 저장한다. 재시작은 메시지를 자동 전송하지 않는다. TTL을 끈 상태에서 `--max-messages`를 줄이면 브로커의 기존 `make_room`을 재사용해 보호되지 않은 종료 메시지부터 오래된 순서로 제거한다. 부모·조상 보호 조건을 적용하고 남은 메시지는 저장 순서를 유지한다. 중복키는 실제 제거한 메시지의 것만 해제한다. 비종료 메시지와 보호된 메시지는 새 한도를 넘어도 유지한다. 시작 시 stderr에 `correspondence.json`·보존 건수·한도를 기록하고, `ping.correspondence_over_limit`과 `ping.max_messages`로 상태를 알린다. 새 메시지를 넣을 자리가 생길 때까지 전송은 기존 메시지 한도 오류로 거부된다. 실제 제거한 종료 메시지 ID만 손실 원장에 기록하며, 제거한 메시지가 없으면 원장을 새로 쓰지 않는다.

쓰기 상한은 바이트 단위로 `max_messages * 1 MiB + 16 MiB + 8192 * 1024 + 8192 * 16384`이며 건수 한도를 초과해 복원된 집합에도 적용한다. 마지막 항은 별도 상한인 축약 레코드 8192개의 몫이다. 각 축약 레코드는 최대 16384바이트다. 기본 읽기 상한은 쓰기 식에서 `max_messages` 대신 `max(max_messages, 2048)`을 쓴다. 더 큰 이전 저장본은 검증된 메타데이터 인덱스의 건수에 메시지당 1 MiB와 인박스 예산을 더한 값까지 읽기 상한을 높일 수 있다. 기본 상한을 넘고 인덱스를 사용할 수 없거나 계산된 상한을 넘으면 시작을 거부한다.

체크포인트와 손실 원장의 읽기 I/O 오류·소유권·파일 유형·권한 오류는 시작을 거부하고 파일 경로를 오류에 표시한다. 인덱스는 큰 본문을 읽거나 손실 ID를 확인할 때 사용한다. 손실 복구에서는 안전하지 않은 인덱스를 무시할 수 있으며, 본문이 정상이라면 0644 인덱스가 있어도 시작하고 이를 0600으로 다시 쓴다. 손상된 JSON·레코드는 손실 ID를 기록하고 원본을 `correspondence-corrupt.json`에 격리한다. 후속 격리에는 시각·UUID 접미사를 붙여 이전 파일을 보존한다. 손실 원장 자체의 손상도 `correspondence-lost-corrupt.json`과 같은 접미사 규칙을 따른다. 격리 사본에는 건수 상한이 없다. 최초 저장은 본문을 먼저 쓰고 인덱스를 만들어 허위 손실 기록을 방지한다. 이후 교체 저장은 인덱스를 먼저 기록한다.

이전 epoch의 인박스 스냅샷·ACK 영수증은 시작 시 검증 후 해제한다. 메시지의 소비 상태와 ACK 시각은 유지된다. 새 목록으로 핸들을 다시 발급받는다. 읽기 전용 `inbox_list`는 페이지 상태를 메모리에 두며 체크포인트 쓰기를 생략한다. 다른 변경을 저장할 때는 전체 파일을 다시 쓴다. 검증과 변환은 마지막 저장 이후 새로 생기거나 바뀐 레코드에만 하고, 나머지는 이미 검증한 바이트를 그대로 쓴다. 시작할 때는 모든 레코드를 검증한다. 버전 1과 2 모두 활성 메시지에는 본문을 저장하고, 연결된 중복키가 있으면 원래 intent에도 같은 본문을 저장한다. 버전 2의 축약 레코드에는 원문 대신 본문 해시·크기·만료 시각을 보존하고, 연결된 중복키의 intent에는 fingerprint를 저장한다. TTL 축약 영수증은 조회·중복 방지에 쓰이며 앞서 설명한 인박스 ACK 영수증의 epoch 제한과 별도로 관리한다. TTL을 꺼도 남아 있는 축약 영수증은 보존된다. 제거된 본문은 돌아오지 않는다. 구버전으로 되돌릴 때는 버전 2 파일을 그대로 열지 말고 준비 또는 첫 명시적 전송 전에 보존한 호환 체크포인트 사본을 사용한다. 파사드 ping은 느린 저장을 기다릴 수 있도록 다른 RPC와 같은 소켓 작업당 3초 제한을 사용한다. 자세한 필드·한도·복원 계약은 [영문 저장 계약](../../skill/agent-bridge/references/usage.md#correspondence-storage-issue-94)을 따른다.

## 운영 경계와 검증

같은 OS 계정을 신뢰하는 로컬 도구다. 참가자 이름은 라우팅 라벨일 뿐 암호학적 신원이 아니며, 동료 메시지가 새로운 사용자 승인을 대신하지 않는다.

변경 사항을 커밋하기 전에 전체 테스트 스위트를 실행한다:

```bash
python3 -m unittest discover -s tests -v
```

### 세션별 소비량 (`session-usage`)

`bridge.py session-usage NAME --project P [--json] [--prices FILE]`은 등록된
세션 하나를 읽는다. `bridge.py session-usage --provider codex --id ID --json`은
라우트와 브로커 없이 동작한다. 턴·네트워크 요청을 시작하거나 provider 파일을 쓰지 않는다.
Codex는 기존 세션 조회 인터페이스의 offline record 모드로 `CODEX_HOME`(기본 Codex 홈 포함)의
현재·보관 rollout에서 정확한 ID를 찾는다. 없거나 여러 개이거나 읽을 수 없는 기록은 경로와 함께 실패한다.

정확히 일치하는 일반 JSONL이 우선이다. 없으면 `archived_sessions` 바로 아래에서
일치하는 `rollout-…-UUID.jsonl.zst` 한 개를 찾는다. 파일은 현재 사용자 소유의
일반 파일이어야 하며 심볼릭 링크나 그룹·기타 사용자 쓰기 권한이 있으면 거부한다.
선택한 형식에서 여러 파일이 일치하면 거부한다. Python의 선택 모듈
`compression.zstd`로 레코드를 읽고 압축을 푼 `session_meta`의 UUID를 대조한다.
대상 기록에 필요한 모듈이 없으면 `rollout_zstd_decoder_unavailable`로 종료한다.
포크 부모 기록에만 디코더가 필요하고 모듈이 없으면 토큰 필드는 기존 기준선 미확인
설명과 함께 null로 남는다.

JSON 필드는 `provider`, `id`, `model`, `input_tokens`(캐시 포함), `cached_input_tokens`,
`cache_write_tokens`, `output_tokens`, `first_ts`, `last_ts`, `wall_seconds`,
`active_seconds`, `usd`, `source`, `notes`다. 모르는 값은 설명과 함께 null이며 일반 출력도
같은 필드를 한 줄로 표시한다. Codex는 마지막 누적 `total_token_usage`만 읽고 reasoning을
output에 다시 더하지 않는다. active 시간은 600초를 넘는 간격 전체를 제외한 기록 간 시간이다.
여러 모델이면 마지막 모델과 설명을 표시하고 USD는 null이다. Claude는 `CLAUDE_CONFIG_DIR`(기본 `~/.claude`)의
transcript에서 message·request id로 중복을 뺀 응답을 합산하고 sub-agent transcript는 `subagents`에
따로 보고한다. Antigravity는 `conversations/<id>.db`(`-wal`/`-shm` 포함)를 임시 디렉터리로 복사해
응답 ID `#11`로 중복 제거한 `gen_metadata` 행을 합산하며(전체 0 행 건너뜀, `#9 + #10 == #3` 항등식 검증),
`input_tokens = #2 + #5 + #4`, `cached_input_tokens = #5`, `cache_write_tokens = #4`,
`output_tokens = #3`으로 정규화하고 타임스탬프는 null로 두며 재시도 사용량 포함 여부가 미확인임을 설명에 남긴다.

`--prices FILE`은 `model id | input | cached input | output` 헤더의 Markdown 표를 읽는다.
단위는 백만 토큰당 USD이고 기본 파일은 없다. 계산식은
`((input-cached)*input_price + cached*cached_price + output*output_price)/1000000`이다.
모델 행이 없으면 USD는 null이다. 제공한 표의 계산값이며 구독 청구액을 뜻하지 않는다.
담당자는 `session_usage.py`의 `read_claude(sid)` 또는 `read_agy(sid)`와 자체 테스트만
추가하면 된다. 공통 반환 형태는 `empty` 헬퍼로 만들 수 있다.

fork·subagent는 `subagent_history_start_ordinal` 경계 또는 부모 snapshot prefix의 정확한
일치가 있을 때만 상속 누적값을 뺀다. 기준을 확인할 수 없거나 참조형 `history_base`만 있으면
토큰은 null과 설명으로 표시한다. 시간 간격으로 추측하지 않고 `token_usage_record`도
누적값에 더하지 않는다. `scope: "session-alone"`, `subagents: null`은 세션 단독 수치와
하위 에이전트 수치를 분리한다. provider reader는 독립적인 결과 객체 목록으로 `subagents`를
채울 수 있으며 캐시 입력 정규화는 notes와 fixture 테스트에 명시한다.

`ping`은 `build`(브로커가 시작할 때 읽은 모듈의 다이제스트)와 `cli_build`(이 CLI의 같은 다이제스트)도 반환한다. 둘이 다르거나 브로커가 `build`를 보고하지 않으면 `warning: BROKER_BUILD_SKEW …`를 붙이고 종료 코드는 0을 유지한다. 브로커가 `Unknown operation`으로 거절한 명령에도 같은 경고가 붙는다.

`ping`은 `checkpoint_last_save_seconds`, `checkpoint_max_save_seconds`, `checkpoint_bytes`를 반환한다. 각각 마지막 저장 시도 시간, 브로커 시작 이후 최대 시간(실패한 시도 포함, 초), 마지막으로 성공한 `correspondence.json` 페이로드 크기(메타데이터 인덱스 제외, 바이트)다. 저장소가 없으면 각각 `null`, `0.0`, `0`이다. 저장이 1초를 넘으면 `checkpoint_save_slow` JSON 로그 한 줄을 stderr에 남긴다. `event`의 값은 `checkpoint_save_slow`이며, 로그에는 `timestamp`(UTC), `duration_seconds`, `thread_cpu_seconds`, `bytes`(실패 시 마지막 성공 페이로드 크기), `retained_count`, `outcome`(`saved` 또는 `failed`), `stages_seconds`(검증과 직렬화, 인덱스 쓰기, 페이로드 쓰기의 시간)가 포함된다. 시간에는 검증·직렬화·영속 쓰기가 포함되며 변경 상태 준비는 제외한다. 계측은 재시작하면 초기화된다. 저장 중 `ping`은 마지막으로 끝난 저장 시도와 커밋된 메시지 수를 반환한다. watch 이벤트는 해당 저장이 끝난 뒤 공개된다. 상태 변경, inbox 스냅샷 작업, wait 등록은 진행 중인 저장이 끝날 때까지 기다린다. 브로커가 종료되면 이미 시작한 커밋을 마친 뒤 상태 잠금을 해제한다. macOS에서는 `ping`이 `codex_delivery`도 반환한다. CLI가 Codex에 아무것도 보내지 않고 약 2초 안에 확인하는 값이다. `path`는 `ipc`(기존 소켓이 연결을 받음), `desktop-queue`(기본 큐 저장소가 사용자 소유이고 Desktop 소유자가 하나뿐), `unavailable` 중 하나이고, `reason`은 실패한 검사를 가리킨다(그 밖에는 `null`). 다른 도구가 `codex app-server`를 띄워 큐 저장소를 함께 잡고 있으면 `no single Desktop queue owner`로 나온다. `close_operator`도 반환한다. `state`는 `none`(등록 없음), `ok`, `unavailable` 중 하나이고 `reason`은 `operator chat is archived` 같은 고정 문구다. `closing_routes`는 종료 인계로 예약된 라우트 수다.

`ping`은 진행되지 않는 작업을 읽기 전용으로 요약한 `attention`도 반환한다. `pending_over_hour`(푸시 대상 수신자 `codex`·`claude-peer`·`agy`에게 가는, 만든 지 한 시간이 넘은 pending 메시지 수. `realtime` 수신자가 가져가길 기다리는 서신은 세지 않는다), `oldest_pending_seconds`, `dispatching`, `oldest_dispatching_seconds`, `uncertain`이다. 나이는 정수 초이고, 해당 메시지가 없으면 `null`이다. 개수와 나이만 담고 메시지 ID · 본문 · 경로 · 이름은 담지 않는다.

메시지는 `dispatching`에 최대 600초까지만 머문다. 푸시한 명령이 죽거나 결과를 보고하지 않으면 브로커가 그 메시지를 `uncertain`으로 옮기고, 노트 `Dispatch outcome was not reported within 600 s; check the receiving session before resolving`과 `push_failed` 이벤트를 남긴다. 다시 보내지 않고 `pending`으로 되돌리지도 않는다. 원래 푸시가 뒤늦게 보고해도 그 메시지를 확정하지 못한다. 아직 dispatching인 메시지가 있으면 `close --archive`의 거절 문구가 그 메시지의 ID와 dispatching이 이어진 시간을 밝힌다. 한도가 지나면 그 메시지는 uncertain으로 보존되고 close를 더는 막지 않는다.

Codex `open` / `register --new`는 권한 확인에 실패하면 라우트를 등록하지 않는다. 성공·실패 단계와 확인된 `approvalPolicy`, 샌드박스 유형을 stderr 한 줄에 출력한다.


### 프로젝트 회고와 종료 (#139)

`close NAME --project P`에는 `--retro-file FILE` 또는 `--no-retro "사유"`가
필수다. 누락은 `RETRO_REQUIRED`, 빈 파일은 `RETRO_EMPTY`, 빈 사유는
`RETRO_REASON_EMPTY`로 공급자 동작과 경로 삭제 전에 거절한다. 타워와 HQ는
`--no-retro` 사유를 남긴다.
회고는 공급자 동작 전에 읽고 검증하며 일반적으로 종료가 확인된 뒤에 저장한다. 직접 보관은 네이티브 보관을 확인한 뒤 저장한다. 명시적 또는 설정으로 선택된 네이티브 인계는 닫는 중인 라우트가 회고 알림을 보낼 수 없으므로 인계 준비 전에 저장한다. 그 시점에 이르기 전에 실패한 close는 회고를 저장하지 않고 `retro_recorded: false`를
반환하며, 나중에 다시 실행하면 한 번만 기록된다. 세션은 닫혔는데 저장이 실패하면
`retro_error`로 알리고, 그 기록은 `retro add`로 넣는다.

```bash
python3 "$bridge_cli" retro add --project P --card repo#139 --runner worker \
  --model MODEL --from-file /absolute/retro.txt --urgency repeat --tags delivery,tests \
  --session SESSION_ID --notify hq
python3 "$bridge_cli" close worker --project P --retro-file /absolute/retro.txt --card repo#139
python3 "$bridge_cli" close tower --project P --no-retro "tower session"
python3 "$bridge_cli" retro list --project P --tag tests --since 2026-11-01 --urgency repeat --json
python3 "$bridge_cli" retro tally --project P --since 2026-11-01
```

긴급도는 **stop**(작업 중단 또는 잘못된 결과 출하), **repeat**(같은 실패 재발),
**note**(그 외)다. 태그 어휘는 호출자가 정한다. `--tower`는 선택이다. close는
등록 경로에서 runner/session을 가져오고 기존 모델 어댑터로 model을 읽으며 읽지
못하면 `unknown`이다. opt-out은 text/model이 null이고 `no_retro`에 사유를 기록한다.
close의 `--card`는 생략하면 null이며 추측하지 않는다. add의 `--session` 기본은
`CODEX_THREAD_ID` 또는 `CLAUDE_CODE_SESSION_ID`이며 둘 다 없으면 null이다.

기본 저장소는 `<state-dir>/retros/<project>.jsonl`이다. 파일 권한은 0600이며
배타 잠금으로 append하고 fsync한다. 읽기는 공유 잠금을 쓴다. 우선순위는
`--store FILE` > `AGENT_BRIDGE_RETRO_STORE` > 기본 경로다. 공유 파일에서도 조회는
프로젝트별로 필터링한다. 프로젝트명은 단일 ASCII 이름이며 경로는 거절한다.
커스텀 브로커 상태 경로는 `--state-dir DIR`로 맞춘다. 기본 상태 경로는 소켓 경로의
접미사를 `.state`로 바꾼 것이다. UTC 시각·project·tower·card·runner·model·urgency·tags·
원문 text·session ID를 수정 없는 줄로 저장한다. 이 로컬 원장은 bounded correspondence나
routing snapshot과 별개로 보존된다. 소유자가 비공개 원장 저장을 정하지 않았다면
원장과 세션 ID를 Git에 넣지 않는다. add/close 출력에는 원문 대신 경로·기록 ID를
표시한다. `list`는 명시적인 로컬 조회이며 `--json`은 전체 기록을 출력한다.
tally는 태그별 횟수·최초/최종 시각·중복 제거한 카드를 출력한다. `--since`는 ISO
날짜/시각이고 시간대가 없으면 UTC다.

HQ 계층을 추론하지 않는다. `--notify ROUTE`는 같은 프로젝트의 등록 경로를 고른다.
소유자가 편집하는 `<state-dir>/policy.json`의 `{"retro_notify":{"P":"hq"}}`로
프로젝트별 기본값을 둘 수 있다. 다른 설정은 바꾸지 않는다. **stop/repeat**만 등록된
runner를 발신자로 한 번 전송하며 card·runner·urgency·tags와 첫 5줄/1000자 이내
발췌를 보낸다. **note** 또는 대상 미설정은 전송하지 않는다. 알림 발신/수신 경로가
없으면 저장·종료 전에 거절한다. 전송은 한 번만 시도하고 영수증에 ID/상태 또는 오류를
표시한다. 알림 실패도 이미 저장한 회고를 되돌리거나 close를 막지는 않는다.
수동 후속 조치 전에 영수증과 메시지를 확인한다. 전달 접수는 HQ의 조치 완료가 아니다.
다른 경로로 원문을 보내지 않는다. 기존 routes/send/unregister를 쓰므로 브로커 변경이나
재시작은 필요 없다.

### 실행 영수증과 검증된 인계 (#141)

`run --label TEXT [--cwd DIR] [--state-dir DIR] -- COMMAND...`는 브로커 접속 없이
명령을 실행하고 `<state-dir>/receipts/<id>.json`과 같은 위치의 `.log`를 저장한다.
JSON은 `schema: agent-bridge-run/1`, `id`, `label`, `argv`, `cwd`, UTC
`started`/`finished`, `exit_code`, `log`, `log_sha256`, `log_bytes`, `capture`,
`log_order`, `head`, `dirty`를 기록한다. HEAD/dirty는 실행 직전에 읽고 실패하면 null이다.
소스 동결을 보장하지 않는다. 명령의 종료 코드를 반환하며 시그널 종료는 128+시그널이다.
마지막 stderr 줄은 `RUN_RECEIPT: <id>`다. 셸 확장은 없으며 필요하면 `sh -c`를 명시한다.

TTY/리다이렉션 조합별로 자식의 각 stdio `isatty()` 상태를 보존한다.
전체 TTY와 파이프 입력을 포함한 모든 조합에서 stdin을 그대로 상속한다. 기록기가 입력을
미리 읽거나 큐를 비우거나 원래 터미널 설정을 바꾸지 않는다. stdin이 TTY면 자식은 기존
세션/프로세스 그룹을 유지하며, 그룹으로 도착하는 터미널 SIGINT를 다시 전달하지 않는다.
stdin이 TTY일 때 기록기 PID만 겨냥한 `kill -INT <recorder_pid>`는 억제되며 자식을
중단하지 않는다. 자식을 중단하려면 터미널/그룹 SIGINT를 사용한다.
터미널 출력마다 크기를 전달하는 출력 전용 PTY를 쓰고, 같은 터미널을 향한 두 출력은
PTY 하나를 공유한다. 리다이렉션된 출력마다 별도 파이프를 쓰며 원래 stdout 또는 stderr로
전달한다. 중간 PTY의 `OPOST`를 꺼서 최종 터미널이 줄 처리를 한 번만 하게 한다.
일반 터미널의 `printf 'answer\n' | ...`와 `>out 2>err`를 모두 지원한다.

영수증은 `capture: routed`와 `log_order`를 기록한다. 엄격한 합산 쓰기 순서 보장은
같은 터미널의 공유 PTY 출력(`log_order: shared-pty`)에 한정한다. 별도 파이프/터미널의
로그는 관측된 읽기 순서(`observed-read-order`)이며 원래의 전역 교차 스트림 쓰기 순서는
일반적으로 복원할 수 없다. 각 스트림 내부 바이트 순서와 원래 fd 경로는 유지한다.
로그는 캡처된 stdout/stderr만 담는다. 원래 터미널의 입력 에코와 명시적인 `/dev/tty` 쓰기는
캡처를 우회한다. 셸 전체 job control이나 별도 stdin 기록은 제공하지 않는다. 출력 PTY의
로그는 최종 터미널 줄 처리 전 바이트이며 자식이 출력한 ANSI/CRLF를 정규화하지 않는다.
stderr가 개행 없이 끝나면 표식 전에 개행을 넣어 마지막 stderr 줄에서 시작하게 한다.

receipts 폴더는 0700, 영수증과 로그는 0600이다. retros와 같은 `O_NOFOLLOW`, 배타 잠금,
`fchmod`, 파일/디렉터리 `fsync`를 쓰고 읽기는 공유 잠금을 쓴다. 심볼릭 링크·비정규 파일은
거부한다. 로그가 완성·동기화된 뒤 JSON을 게시한다. 캡처 실패 시 JSON 없이 로그만 남을 수
있다. 자동 만료는 없으며 소유자가 비공개로 관리한다. 명령 출력에는 민감한 정보가 있을 수 있다.

영수증 참조는 bridge id 또는 JSON 경로다. bridge 로그는 바이트 수와 SHA-256을 검사한다.
원격 풀 `result.json`은 정수 `exitCode`, 선택적 `sourceCommit`(전체 SHA 또는 빈 값/누락 = unknown),
**형제 `command.log`**를 읽는다. 원격 `root`/`out`은 로컬 경로로 쓰지 않는다.
일반 외부 JSON은 정수 `exit_code`, JSON 기준 상대/절대 `log`, 선택적 `head`를 받는다.
외부 형식에는 필수 로그 해시가 없다. 어떤 형식도 암호학적 출처를 인증하지 않으며,
문자열이 존재한다고 주장 자체의 적절성을 보장하지 않는다.

`handover check --rows FILE --head FULL_SHA [--state-dir DIR]`는 브로커 없이 검증한다.
rows는 `{claim, receipt, exit, figures:["문자열"]}`의 비어 있지 않은 JSON 목록이다.
행의 선택적 `head`는 다른 전체 SHA를 명시한다. 영수증/로그 읽기 실패, 잘못된 형식,
종료 코드 불일치, UTF-8 원문 문자열 누락, 알려진 HEAD 불일치, bridge 로그 크기/해시 불일치는
`HANDOVER_UNVERIFIED: row N: ...`로 거부한다(1부터 시작). 모르는 HEAD는 unknown으로 남긴다.
테스트 선택이나 실행은 하지 않는다.

`handover --project P --from RUNNER --to TOWER --card REF --head FULL_SHA --rows FILE
[--note-file FILE] [--state-dir DIR]`는 모든 행을 검사한 뒤 기존 등록 경로로 메시지 하나를 보낸다.
표의 주장·수치·참조는 JSON 인용으로 원문을 보존하고 표 구분자를 이스케이프한다.
각 행의 종료 코드, 검사 범위, 영수증 종류·참조, 명시/기록 HEAD를 표시하고 다른 HEAD는 표시한다.
노트는 **검증하지 않은 자유 텍스트** 구분 뒤에 원문 그대로 붙는다. 영수증 JSON/전체 로그는
전송하지 않으며 메시지 상한은 UTF-8 32768바이트다. 동일 내용은 결정적 멱등 키를 쓴다.
불명확한 발신은 재시도하지 않는다. 접수는 작업 완료가 아니며 브로커 재시작은 필요 없다.

실행 예시 (`FULL_CURRENT_SHA`는 실제 전체 커밋 SHA, `RECEIPT_ID`는 출력된 id로 바꾼다):

```bash
bridge_cli="$HOME/.agents/skills/agent-bridge/scripts/bridge.py"
lane="$HOME/.local/share/agent-bridge/bridge.state/example-141"
mkdir -p "$lane"
# 일반 터미널에서 세 stdio가 모두 TTY인 상태로 실행하고 probe-141을 입력한다.
python3 "$bridge_cli" run --label stdin-smoke -- python3 -c \
  'import sys; value=input("Value: "); print("INPUT="+value); print("checks=1")'
cat > "$lane/rows.json" <<'JSON'
[{"claim":"stdin smoke","receipt":"RECEIPT_ID","exit":0,"figures":["INPUT=probe-141","checks=1"]}]
JSON
python3 "$bridge_cli" handover check --head FULL_CURRENT_SHA --rows "$lane/rows.json"
python3 "$bridge_cli" handover --project P --from runner --to tower --card repo#141 \
  --head FULL_CURRENT_SHA --rows "$lane/rows.json"
# 파이프 입력과 터미널 출력의 stdio는 False,True,True이며 종료 코드는 7이다.
printf 'probe-141\n' | python3 "$bridge_cli" run --label pipe-smoke -- python3 -c \
  'import os,sys; print([os.isatty(i) for i in range(3)]); x=input(); print("INPUT="+x); sys.exit(7)'
# stdout/stderr를 별도로 보존하며 합산 로그는 관측된 읽기 순서다.
printf 'probe-141\n' | python3 "$bridge_cli" run --label routed-smoke -- python3 -c \
  'import sys; print("OUT="+input()); print("ERR",file=sys.stderr)' >"$lane/out" 2>"$lane/err"
# 회수된 원격 풀 결과는 receipt를 result.json 절대 경로로 바꾸고 형제 command.log를 유지한다.
# sourceCommit이 이전 SHA면 행에 head를 명시한다. 비어 있으면 unknown으로 남는다.
```
