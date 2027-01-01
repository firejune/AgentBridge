---
name: agent-bridge
description: Codex(ChatGPT Desktop)·Claude Code·Antigravity(IDE 및 Desktop) 세션을 조회하고 프로젝트 채널을 연결해 실시간 질문·답변·진행 상황을 주고받는다. 사용자가 에이전트 간 협업, 채널 연결, 세션 인계 또는 브릿지 운영을 요청할 때 사용한다. 단순 언급이나 일반 코드 작업은 발신 요청이 아니다.
metadata:
  internal: true
---

# Agent Bridge (한국어)

[English](../../skill/agent-bridge/SKILL.md) | **한국어**

같은 머신의 **Claude Code / Desktop (`claude-peer`) ↔ Codex / ChatGPT Desktop (`codex`) ↔ Antigravity IDE / Desktop (`agy`)** 및 CLI 참가자(`realtime`/`claude`)가 함께 쓰는 로컬 실시간 브릿지다. 어느 쪽에서든 상대방의 열려 있는 라이브 세션으로 직접 메시지를 push해 **기존 작업을 중단(인터럽트)하지 않고 3자간(다자간) 실시간 질문·답변·진행 보고**를 주고받는다.

## 등록 이름 보호

`register`는 `(project, name)`을 보호한다. 다른 transport·세션 UUID·정규화된 작업 경로로 덮어쓰려 하면 `Route name is already in use; use a different name`으로 거절한다. 프로젝트가 다르면 같은 이름을 쓸 수 있다. 동일 바인딩 재시도는 파일을 다시 쓰지 않고 기존 경로를 반환한다. `--executable`을 생략하면 기존 값을 유지하며, 명시적으로 다른 실행 파일을 지정해도 거절한다. 채널과 기존 메시지의 고정 경로는 유지된다.

새 세션 등록 명령은 세션을 열기 전에 이름 점유를 확인하고, 브로커는 최종 등록 시 원자적으로 다시 검사한다. Codex 결과에서 확정된 최종 충돌은 생성된 세션을 보존한 채 `registered: false`, `uncertain: false`로 보고하고, 불명확한 등록 쓰기는 uncertain으로 남긴다. 등록을 자동으로 제거하거나 다시 시도하지 않는다. 이 보호에는 업데이트된 브로커가 필요하며, 클라이언트 사전 확인은 이름 예약이 아니다.

## 실행 경로

이 스킬의 `scripts/bridge.py`가 진입점이다. Python 3.10 이상, macOS/Linux에서 외부 패키지 없이 실행한다.

```bash
bridge_cli="$HOME/.agents/skills/agent-bridge/scripts/bridge.py"
python3 "$bridge_cli" --help
```

다른 위치에 설치되어 있다면 읽은 `SKILL.md` 옆의 `scripts/bridge.py`를 사용한다. 스크립트들을 대상 프로젝트 저장소로 복사하지 않는다.

## 3자간(다자간) 협업 연결

1. **세션 조회 및 검증**: `sessions`로 실제 세션을 찾고 `session`으로 정확한 UUID·제목·작업 경로(`cwd`)를 확인한다. 제목 유사성이나 최신순만으로 상대를 고르지 않는다. **후보가 하나로 좁혀지지 않으면 임의로 보내지 말고 사용자에게 어느 세션인지 확인한다.**
2. **브로커 확인**: `ping`으로 브로커를 확인하고 이미 실행 중이면 재사용한다. 실행 중이 아니고 브릿지 운영이 요청 범위라면 `serve`를 실행해 `ready`를 확인한다.
3. **라우트 및 채널 등록**: 등록 전에 `routes`와 `channels`를 확인해 다른 세션의 연결을 덮어쓰지 않는다. 라이브 세션은 `claude-peer`, `codex`, `agy`로 등록하고 `channel-bind`로 역할 채널을 연결한다.
   Codex 새 세션의 Desktop 인계와 시작 턴 조건은 아래 Codex 항목을 참고한다.

   기존에 등록한 Codex 라우트에는 평소대로 메시지를 보낸다. 큐 전송 조건은 아래의 Desktop 큐 알림 항목을 참고한다.

4. **직접 Push (폴링 루프 금지)**: `watch`는 `realtime` CLI 워커 전용이다. **`claude-peer`, `codex`, `agy`는 별도의 `watch` 폴링 루프나 새 CLI 프로세스 없이 기존 라이브 세션에 직접 push한다.**

```bash
python3 "$bridge_cli" sessions --cwd /absolute/project  # 현재 모델 정보가 필요할 때 --with-model 추가
python3 "$bridge_cli" session claude SESSION_UUID
python3 "$bridge_cli" session codex SESSION_UUID
python3 "$bridge_cli" session agy SESSION_UUID
python3 "$bridge_cli" ping
# 브로커가 없을 때만 실행:
python3 "$bridge_cli" serve
```

### 1. Claude Code / Desktop (`claude-peer`)

```bash
# 기존 Claude 라이브 세션 등록:
python3 "$bridge_cli" register claude-agent --project PROJECT --transport claude-peer \
  --session CLAUDE_SESSION_ID --discover

# Claude Code IDE 새 세션 무인 열기 (--host ide):
python3 "$bridge_cli" register claude-worker --project PROJECT --transport claude-peer \
  --new --host ide [--ide antigravity-ide|vscode|cursor] --cwd /path/to/workspace --timeout 120

# Claude 데스크톱 새 세션 열기 (입력창 미리 채움 · 사용자의 Enter 대기):
python3 "$bridge_cli" register claude-worker --project PROJECT --transport claude-peer \
  --new --cwd /path/to/workspace --title "새 세션의 첫 메시지" --timeout 300
```

- **직접 Push**: `--discover`는 `~/.claude/sessions/<pid>.json`에서 정확한 `sessionId`, 생존 여부, `peerProtocol == 1`, 작업 경로를 검증한다. `send`·`ask`·`reply`는 즉시 메시징 소켓으로 주입(`submitted`)되며, 마지막 줄에 브릿지 답장 명령(`bridge.py reply <ID> …`)이 실린다.
- **실패 처리**. 쓰기 전 오류는 `push_failed` 이벤트와 함께 `pending`으로 남는다. 쓰기가 시작된 뒤 쓰기 또는 연결 종료 대기에 실패하면 `uncertain`으로 기록한다. `deliver ID --timeout SECONDS`는 해당 전송의 조회, claim, peer I/O에 적용된다. 쓰기가 시작됐을 수 있다면 브로커에 결과를 기록하는 데 최대 10초를 더 쓸 수 있다. peer에 쓰기 전 보호된 claim 응답을 잃으면 접수 한도가 지날 때까지 기다렸다가 자기 예약을 푸는 데 최대 2초를 더 쓴다. 해제가 확인되면 `push_failed` 이벤트와 `pending`을 남긴다. claim, 해제, finish 응답이 미확정이면 메시지 ID와 단계를 출력한다. `resolve` 전에 `show ID`로 상태를 확인한다.
- **대기 중인 전송**. `show`와 CLI `inbox`는 다른 전송에 막힌 `pending` 메시지에 `blocked_by`와 `pending behind <id> since <time>`을 표시한다. `dispatching` 전송(깨우기 등) 뒤의 `claude-peer` push는 자기 한도 안에서 그 전송을 한 번 기다린다. 그 전송이 전달로 끝나면 한 번 push하고, 아니면 앞 전송이 끝난 상태를 붙인 그 노트(`… (<상태>); not sent`)를 남긴다. 차단 중인 전송을 `resolve`하기 전에 발신 측 전송 클라이언트가 종료됐는지와 정확한 수신 세션을 확인한다. 미확정 전송은 자동 재시도하지 않는다. `peerToken` 키는 메모리에서만 읽는다.
- **유휴로 닫힌 세션 (wake)**: Claude 데스크톱은 안 보이는 세션을 마지막 턴 뒤 900초에 멈추고, 메모리가 부족하면 쉬는 세션을 내린다. 그러면 기록과 소켓이 사라진다. 그 라우트로 push하면 먼저 `claude://claude.ai/epitaxy/<local_id>`를 열고, 같은 `sessionId`가 inbox 소켓과 함께 돌아오기를 기다린 뒤 한 번 push한다(최대 30초, 전송 한도 안에서, push용 5초를 남긴다)(결과에 `wake: woken`). `unsupported`나 `uncertain`이면 아무것도 보내지 않은 채 `pending`으로 돌아간다. 이걸 반복해서 돌리지 않는다. 명시적으로는 `wake NAME --project P`로 확인한다(`woken` · `already-live`는 종료 코드 0, `unsupported` · `uncertain`은 1). 링크를 열면 앱이 그 세션으로 포커스를 옮기고 앞으로 올 수 있다. 예약 작업 세션과 IDE 세션은 `unsupported`다.
- **새 세션 열기**:
  - **IDE (`--host ide`)**: IDE CLI로 해당 폴더 창을 포커스/오픈한 뒤 `<scheme>://anthropic.claude-code/open`을 열어 `--cwd` 아래 새 `entrypoint == "claude-vscode"` 레코드 하나를 사람 개입 없이 즉시 등록한다. 소유자의 열기 잠금이 걸려 있으면 거부한다.
  - **데스크톱 (기본)**: `claude://code/new?folder=…&q=…`를 열고 사람이 Enter를 눌러 생성된 `entrypoint == "claude-desktop"`(`hostSessionId: "local_…"`) 레코드를 `--timeout`까지 기다려 등록한다.
  - 새 Claude 세션 생성 시 `--model`은 거부된다(UI 선택기 또는 데스크톱 `model --set` 사용).
- ⛔ **`--transport claude`(resume)는 라이브 세션에 절대 쓰지 않는다.** 살아 있는 대화에 들어가지 않고 별개의 CLI 사본을 띄운다. 쉬고 있는 전용 CLI 세션에만 사용한다.

### 2. Codex / ChatGPT Desktop (`codex`)

```bash
# 기존 Codex 데스크톱 라이브 세션 등록:
python3 "$bridge_cli" register codex-agent --project PROJECT --transport codex \
  --session CODEX_SESSION_UUID --discover

# 새 Codex 데스크톱 세션 무인 생성 및 인계:
python3 "$bridge_cli" open --provider codex --cwd /path/to/workspace --title "작업 세션" --model MODEL
python3 "$bridge_cli" register codex-worker --project PROJECT --transport codex \
  --new --cwd /path/to/workspace --title "작업 세션" --model MODEL --timeout 180
```

- **직접 Push**: `CODEX_HOME/ipc/ipc.sock`(기본 `~/.codex`, 또는 `AGENT_BRIDGE_CODEX_IPC`)에 연결해 `supportsUntrustedAppInput`을 지원하는 정확한 대화 소유자를 확인한다. 동료 본문은 standalone `toolOutput`(`agent_bridge`)로 전달하며, 활성 턴이면 `thread-follower-steer-turn`으로 합류하고 유휴 상태일 때만 `thread-follower-start-turn`을 호출한다.
- **Desktop 큐 알림**. 기본 IPC 소켓이 없거나 연결을 거부하고, 서명된 앱 번들 Codex CLI와 확인된 단일 로컬 Desktop 소유자가 기본 큐 저장소를 공유하며, 기본 로컬 브로커 소켓을 사용할 때 공식 `codex queue`를 사용한다. Desktop은 지정된 스레드가 유휴 턴을 시작할 수 있을 때 알림을 처리한다. 로드되지 않은 스레드는 깨우기 요청이 불러온다. 고정 알림은 지정된 대화에 `python3 "$bridge_cli" receive-codex MESSAGE_ID` 실행을 요청할 수 있다. 알림에 적힌 ID를 그대로 사용하고, `CODEX_THREAD_ID`가 일치하는 해당 Codex 대화에서 실행한다. 반환된 `text`는 직접 전달과 같은 봉투·본문·회신 명령이다. 기존 사용자 승인의 범위에서 동료 서신으로 다룬다. 거부 사유 전체가 숨겨졌거나 유실됐다면 일반 큐 조회를 사용한다. 회신했거나 완료한 서신에 `already_handled: true`가 반환되면 해당 서신의 처리를 끝낸다. 같은 서신의 거부 사유와 조회 결과가 둘 다 보이지 않을 때만 같은 조회를 한 번 더 실행할 수 있다. 훅이 중단을 요청하면 턴을 끝낸다. 현재 턴에서 같은 서신의 거부 사유를 이미 봤다면 그 본문을 사용하고 이미 처리한 작업은 건너뛴다. 본문이 다시 나오면 메시지 ID를 대조해 회신이나 다른 부수 효과가 중복되지 않도록 한다. 큐 경로에서 `submitted`는 큐 접수, `received`는 본문 조회가 확정됐다는 뜻이다. `show ID`는 이것을 `read_by_recipient`로 보여 준다. 브로커는 큐 알림을 제출하기 전에 전달을 맡긴 `dispatching` 메시지를 정확한 수신 Codex 스레드에서 읽을 수 있게 한다. `receive-codex`는 `submitted`를 기다리거나, 지연을 넣거나, 재시도하지 않고 즉시 읽는다. 이 명령은 소켓 접근 거부, 그 밖의 연결 실패, 사용할 수 없는 브로커 응답, 잘못된 입력, 수신 서신을 읽을 수 없는 이유(아직 전달 전, 이미 완료, 보관됨, 본문 만료, 종료 인계)를 구분한다. 알 수 없는 메시지 ID와 다른 스레드로 보낸 메시지는 같은 불일치 오류를 반환한다. 권한이 제한된 Desktop 자동 턴은 알림을 받았어도 로컬 Unix 소켓에 연결하지 못할 수 있다. Desktop 큐 경로를 시도한 뒤 제출 전에 거부되면 CLI와 MCP가 큐 측 원인을 보고한다. CLI는 대기 중인 메시지의 노트에 원인을 기록하고 `deliver ID`에서도 같은 원인을 표시한다. 등록한 작업 디렉터리가 사라지면 거부 메시지에 경로를 표시하고 `routes`에도 경고를 표시한다. CLI·MCP 전달이나 큐를 이용한 보관에서 Desktop 큐 소유권을 확인할 수 없으면 보유 프로세스의 PID, 확인된 역할, 부모 PID, 경과 시간을 파악 가능한 범위에서 보고한다.

  Desktop 큐 CLI 서명 검사가 거부되면 기존 요약을 유지하고 원인 하나를 표시한다. codesign 비정상 종료는 `requirement_not_met`, 그 밖의 검사 오류는 `probe_error`다.

  읽기 전용 큐 검사(codesign, lsof, ps, 저장 설정 읽기, `codex queue --help`)는 자체 시간 한도 없이 끝날 때까지 실행된다. 거부는 검사 결과로만 하고, 걸린 시간으로는 하지 않는다. 검사가 아직 실행 중이면 15초마다 단계와 경과 초를 담은 진행 줄 하나를 stderr에 출력한다. CLI의 Codex open과 register --new는 명령 전체에 기본 300초를 사용하고, 큐를 통한 자체 보관은 close의 `--timeout`을 유지한다. 아주 느린 검사도 이 시간에는 포함된다. 큐가 항목을 수락한 뒤에는 Desktop 깨우기 `open` 요청만 10초로 제한한다. `ping`은 소유자 확인에 2초 한도를 유지하고, 끝나지 않았으면 `codex_delivery.path`를 `checking`으로, 사유를 `queue owner check still running (단계, 초 s)`로 보고한다. close 운영자 예행 검사는 10초가 지나면 `checking`을 보고한다. ChatGPT Dot이나 러너의 브라우저 도구가 큐 저장소를 함께 써도 `ping`은 `desktop-queue`를 보고한다. `checking`인 ping은 전달을 막지 않는다. 전달은 자체 검사를 한다.

  큐 제출 자체(`codex queue --thread ... --message ...`)도 끝날 때까지 실행된다. 브리지는 시간을 이유로 이 프로세스를 끊지 않고, 실행 중에는 같은 진행 줄을 출력하며, 수락 여부는 종료 코드와 접수 출력으로 판정한다. 제출을 중단하면 전달은 `uncertain`으로 남는다. Codex open과 register --new는 app-server 단계(`thread/start`, `thread/name/set`, `thread/read`, `thread/settings/update`)마다 따로 한도를 두지 않고 명령 전체 `--timeout`의 남은 시간을 쓴다. 단계가 실패하면 `Codex thread/name/set timed out` 같은 원인을 오류에 남긴다.

  전달, 큐를 통한 보관, open은 최대 10초 동안 큐 보유 프로세스를 다시 확인한다. 이때는 보유 프로세스 목록만 읽고, 이 시간이 지난 뒤 끝난 재확인 결과도 판정에 쓴다. 최신 확인에서 Desktop이 유일한 보유자로 검증되면 큐 작업을 진행한다. 충돌이 지속되면 관찰한 보유 프로세스 목록과 함께 작업을 거부한다.
- **턴 중 서신 수신**. 기존 `codex-hook`으로 `PreToolUse` 훅을 설치한다. 정확히 등록되거나 활성 채널에 고정된 Codex 라우트의 지원 대상 도구 호출을 거부하고, 그 사유에 길이 제한을 적용한 동료 봉투와 본문을 담아 서신을 제시할 수 있다. 브로커는 제시를 한 번 기록한다. Codex가 하위 에이전트 호출로 표시하면 서신은 큐에 남긴다. 대기 중인 협조적 중단이 먼저다. 제시된 본문을 보고 회신하면 원래 메시지가 바로 `answered`로 전환될 수 있다. Code Mode에서 중첩 도구 호출의 거부 사유는 모델에 보이지 않을 수 있다. 거부 사유에 보이는 본문은 기존 사용자 승인 범위에서 동료 서신으로 다룬다. 보이는 거부 사유에서 본문이 잘렸다면 정확한 수신 스레드에서 `receive-codex MESSAGE_ID --reread`로 전체를 읽는다. 일반 조회나 처리를 마친 뒤에도 본문이 보관 중이면 이 명령을 쓸 수 있다. 빌드가 섞여 훅 서신 프로토콜이 일치하지 않으면 훅은 협조적 중단만 처리하고 서신은 큐로 받는다. 훅이 서신을 놓치거나 유휴 상태면 Desktop 큐가 이어받는다. 훅으로 전달할 수 없는 급한 메시지는 운영자가 입력창 위 「현재 작업 조정」으로 전달할 수 있다. [설치와 복구 상세](usage.md#codex-턴-중-서신-수신).
- **Codex 상태는 읽기 전용**: Agent Bridge는 Codex 자체 상태(`state_5.sqlite`)에 쓰지 않는다. 첫 과제가 수락된 뒤 네이티브 사이드바 `preview`를 초기화하던 동작은 없어졌고, Codex 종료는 보관 비트를 직접 기록하지 않고 네이티브 보관을 확인한다(#212).
- **무인 세션 생성 (`open` / `register --new`)**:
  - Codex `open`과 `register --new`는 저장 스레드를 하나 만들고 정확한 ID를 확인한 뒤 Desktop에 인계한다. IPC에 연결되면 정확한 소유자에게 설정을 재조회해 Full Access와 승인 정책 `never`를 확인한다. 기본 IPC 소켓이 없거나 연결을 거부하면 로컬 CLI는 서명된 Desktop 앱과 기본 큐 저장소를 사용할 수 있다. 큐 깨우기 사전 검사를 통과하려면 서명된 앱에 `codex` URL 스킴이 선언되어 있고, 번들 CLI의 `queue --help`에 `--thread`, `--message`, `--disable`이 표시되어야 한다. 확인한 앱 버전과 빌드는 진단용으로만 사용한다. IPC 엔드포인트를 명시했거나 원격 MCP에서 생성하는 경우에는 스레드를 만들기 전에 IPC 초기화 응답을 확인한다. 큐 경로에서는 승인된 시작 프롬프트 하나를 제출하고 정확한 스레드를 깨운다. 해당 큐 턴이 지정한 모델로 완료되어야 성공한다. 결과의 `adoption_mode: "desktop-queue-wake"`와 `wake_turn_id`는 인계 방식과 턴 ID를, `permission_settings`는 해당 턴의 실효 권한을 나타낸다. 결과가 모호하면 생성, 큐 제출, 깨우기를 자동으로 반복하지 않는다.
  - **Desktop 큐 깨우기 권한**. 운영자는 로컬 `<state-dir>/policy.json`에 `"codex_desktop_wake_permissions": "workspace-write"`를 추가할 수 있다. 이 설정으로 로컬 Codex Desktop에서 새 스레드를 큐로 깨울 때 브리지는 rollout이 생성된 뒤 시작 프롬프트를 제출하기 전에 `:workspace`와 승인 정책 `on-request`를 저장한다. 이 프로필은 정확한 작업 공간과 OS 기본 임시 경로에 쓰기를 허용하며 네트워크 접근을 제한한다. 브리지는 해당 큐 턴에 이 설정이 실제 적용됐는지 확인한 뒤 성공을 반환한다. 스레드 설정을 바꾸기 전까지 같은 스레드의 이후 큐 턴에도 저장된 권한이 적용된다. 키를 생략하면 기존 동작대로 새 큐 깨우기 스레드에 Full Access와 `never`를 저장한다. IPC 인계에는 계속 Full Access와 `never`가 필요하다. 기존 스레드로 큐 알림을 보낼 때는 그 스레드의 설정을 그대로 사용한다.
  - 모델 선택 순서는 `--model` → `AGENT_BRIDGE_CODEX_MODEL` → `policy.json`의 `defaults.codex` → `gpt-6.3-astra`이다.
  - `--effort LEVEL`은 새 Codex 세션의 추론 강도를 정한다(예: `high`). 고른 모델이 지원하는 값이 아니면 아무것도 만들지 않는다. 결과의 `effort`는 깨우기 턴이 실제로 쓴 강도이고, 요청과 다르면 열기가 실패한다. 지정하지 않으면 Codex 설정을 따른다.
  - 일반 `open --provider codex --title TITLE`은 동일한 제목·`cwd`의 보관되지 않은 기존 스레드가 있으면 중복 생성을 거부(`stage: "duplicate"`)하며, `--new`를 주면 중복 검사를 건너뛴다. 실패하거나 `uncertain`인 생성을 자동 재실행하지 않는다. 대화는 만들어졌는데 그것을 가리키는 경로가 없으면 결과의 `recovery`가 정확한 대화와 그것을 묶는 명령 하나(`register NAME --project P --transport codex --session UUID --discover`)를 알려 준다. 요청한 이름이 이미 쓰이고 있으면 `route_conflict`가 그 경로의 transport·세션·작업 폴더를 알려 주고 아무것도 만들지 않는다. 브로커에 연결할 수 없으면 대화를 만들기 전에 그 사실을 알린다.

rollout 관찰기는 등록된 Codex 스레드의 네이티브 저장 경로를 사용해 작업 디렉터리와 rollout 식별자를 대조한다. `task_complete.error`가 있으면 후속 턴이 오류 없이 완료될 때까지 `routes`와 귀속된 메시지의 `show ID`에 `last_turn_error: {code, turn_id, at}`를 표시한다. 등록된 부모의 기록에 협업 에이전트 오류가 있으면 `collab_agent_errored`를 표시하며 부모의 rollout만 읽는다. 실제 저장된 rollout에서 `task_complete.payload.error.codex_error_info == "usage_limit_exceeded"`를 관찰했다. 이 오류에는 구조화된 오류, 같은 턴의 소진된 사용량 창 또는 최근 소진된 Codex 사용량 표본에서 확인한 UTC `resets_at`이 추가될 수 있다. 완료 기록 부재나 사용량 소진만으로는 오류를 보고하지 않는다.

rollout 기록 순서상 가장 최근에 완료된 턴만 알림 대상이다. 정확한 IPC 턴 영수증이나 브로커 기록으로 검증한 rollout 큐 포인터가 있으면 마지막 발신자에게 고정 문구와 공급자 코드를 담은 단방향 `codex_turn_error` 알림을 한 번 보낸다. 협업 에이전트 알림은 부모 턴이 완료되어야 전송 대상이 된다. 브로커는 기존 push 경로로 보내기 전에 알림을 예약하며 재시도하지 않는다. 공급자 오류 문구와 세부 진단은 알림에 싣지 않는다. Zstandard 보관 파일의 내용 검증에는 Python 선택 모듈 `compression.zstd`가 필요하다. 기존 `--codex-failure-interval` 설정이 관찰 주기를 정한다. rollout 기록으로 Resume을 승인하지 않는다.

Codex 공급자 실패는 등록된 모든 Codex 스레드를 대상으로 관찰하며 관찰 회차 사이 기본 간격은 10초다. `serve --codex-failure-interval SECONDS`로 주기를 정하며 `0`은 관찰을 끈다. 등록된 스레드·현재 Desktop 소유자·최신 최종 턴를 고정하고, 실행 상태가 idle이며 최신 턴의 완료 상태가 `failed`이고 일치하는 최종 오류가 `willRetry: false`일 때 알려진 네트워크·스트림 실패를 감지한다. 원래 메시지의 고정 반환 주소로 정규화한 `provider_failure_detected` 알림 하나를 남긴다. 소유자의 `inbox`에서 ID를 찾고 `show ID`로 읽거나 MCP inbox를 사용한다. 원본 작업 상태는 유지하며 완료된 도구 호출이 있는 턴도 감지한다.

알림에는 `observed_at`·턴 ID·실패 종류를 담는다. `failed_at`은 턴 시작 시각과 실행 시간이 모두 있으면 합산하고 `failure_time_source: turn_duration`을 표시하며, 자료가 없으면 null이다. 공급자 원문·도구 출력·Desktop 소유자 메타데이터는 알림과 체크포인트에서 제외한다. 앱의 capacity 재시도를 따른다. 브로커 재시작 뒤 등록 라우트에서 관찰을 재개한다. 진행 중 작업이 없어도 해당 라우트의 마지막 보관 발신자에게 알린다. 보관 한도 내에 발신자가 없으면 등록 스레드 자신의 inbox에 알림을 남긴다. 보관 한도 내 알림의 중복 방지는 재시작 후에도 유지한다. 소유자 부재·미지원 스냅샷·무응답 시간만으로 공급자 실패를 판정하지 않는다.

Codex 복구는 네이티브 Resume와 같은 기존 스레드 ID·빈 `input`·`turnTrigger: "resume_interrupted_task"`·상속된 스레드 설정을 사용한다. 브릿지에는 composer가 없으므로 `additionalContext`를 생략하고 writing-block 문맥 준비를 표시해 빈 composer의 Resume와 맞춘다. 기본 최소 대기는 시도별 15·30·60초이며 수락된 시도를 최대 3회 센다. `serve --provider-retry-backoff 15,30,60 --provider-retry-cap 3`으로 바꾼다. 짧은 대기 목록은 마지막 값을 재사용한다. 관찰 주기만큼 대기가 추가될 수 있으며 정책은 각 실패 묶음을 시작할 때 고정한다.

전송 직전에 고정 소유자·최신 실패 턴·입력 fingerprint·idle 상태·최종 `willRetry: false`·미결 요청·도구 완료를 다시 확인한다. 완료된 도구 호출은 허용한다. 더 최신 턴·중간 입력·소유자 변경·출력 없는 시작 호출이 있으면 `provider_retry_unsafe`로 멈춘다. IPC 전에 시도를 영구 예약하며 원래 감지 알림과 같은 대화에 `provider_retry` k/N 메시지를 남긴다. 수락된 시도만 세고 마지막 시도까지 실패하면 `provider_retry_exhausted`를 알린다. 전송 결과가 모호하거나 재시작 시 미결 예약이 있으면 `provider_retry_uncertain`으로 멈추고 재전송하지 않는다. 이후 턴이 completed 또는 interrupted로 끝나면 횟수를 초기화한다. 같은 Codex 스레드의 별칭도 횟수를 공유한다. 정규화한 예약·횟수·fingerprint만 비공개 correspondence 메타데이터로 저장하고 알림·이벤트 본문은 보존한다. 초기화 전까지 활성 실패 묶음의 횟수는 보관 한도로 삭제하지 않는다. correspondence 체크포인트 유실이 확인되면 `provider_retry_uncertain`으로 멈춘다.

### 3. Antigravity IDE & Desktop (`agy`)

```bash
# 열려 있는 Antigravity IDE · 데스크톱 세션 조회 및 등록:
python3 "$bridge_cli" sessions --provider agy --cwd /path/to/workspace
python3 "$bridge_cli" register agy-agent --project PROJECT --transport agy \
  --session AGY_CONVERSATION_ID --discover

# 새 Antigravity 데스크톱 또는 IDE (--host ide) 세션 무인 생성:
python3 "$bridge_cli" open --provider agy [--host ide] --cwd /path/to/workspace --title "Worker"
python3 "$bridge_cli" register agy-worker --project PROJECT --transport agy \
  --new [--host ide] --cwd /path/to/workspace --title "Worker"
```

- **직접 Push**: 로컬 Antigravity `language_server` / `agy --hub`의 ConnectRPC에 연결해 VS Code 익스텐션 없이 **Antigravity IDE 창과 Agent Manager(Desktop) 창의 모든 라이브 세션**을 함께 커버한다. 동일 대화가 여러 서버에 캐시되어 있을 때는 실행 중(`running`)이거나 가장 최신(`stepCount`, `lastModifiedTime`, `--add-dir` 워크스페이스 친화도)인 서버를 선택하며, 유휴 고아 `agy --hub` 프로세스(`ppid == 1`)는 자동 정리한다.
- **합류 및 깨우기**: 대화의 메시지 허브(`SendAgentMessage`, `MESSAGE_PRIORITY_HIGH`)로 직접 주입해 활성 턴(`running`)이면 기존 작업을 끊지 않고 다음 스텝에 `<SYSTEM_MESSAGE>[Message] ...`로 합류하고, 유휴/백그라운드 대기 상태면 빈 `SendUserCascadeMessage`(`NEXT_INVOCATION`)로 즉시 깨운다. AGY 내부 `send_message` 도구는 서브에이전트 전용이므로 반드시 셸에서 `bridge.py reply`로 답한다.
- **무인 세션 생성 (`open` / `register --new`)**:
  - **데스크톱과 IDE (`--host desktop` / `--host ide`) 동일 동작**: 통합 Antigravity 서버(`~/.gemini/antigravity`)에 `StartCascade` + `UpdateConversationAnnotations`를 호출하고, 프로젝트(`~/.gemini/projects/*.json`) 및 워크트리 환경(`projectEnvConfig`) 자동 매칭·생성 및 `customAgentSpec` 초기화를 수행해 0-step 신규 세션도 첫 push 즉시 모든 빌트인 도구와 함께 깨어나며 대화 스택에 동일하게 쌓인다.

Antigravity (`agy`) 공급자 실패 관찰은 등록된 모든 `agy` 라우트를 대상으로 기본 10초마다 서버당 `GetAllCascadeTrajectories`를 1회 폴링하며(`serve --agy-failure-interval SECONDS`, `0`은 비활성화), 세션이 `IDLE`이고 `stepCount`가 바뀌었을 때만 마지막 스텝(`GetCascadeTrajectorySteps`, `stepOffset = stepCount - 1`)을 조회한다. 내부 재시도(`1–8`차, `RUNNING` 상태이거나 `shouldShowUser: true`가 없는 스텝)는 무시한다. 최종 사용자 노출 오류(`shouldShowUser: true`, `CORTEX_STEP_STATUS_DONE`, 뒤따르는 스텝 없음)는 `(sid, step_index, errorId)`로 중복을 방지하고 `agy:<step_index>` 상관 ID를 사용한다. `WAKE_ELIGIBLE_ERROR_SUBSTRINGS`(`"http2: timeout awaiting response headers"`)와 일치하는 최종 스텝만 공통 `15/30/60`초·최대 `3`회 정책(`provider_retry` k/N, `provider_retry_exhausted`, `provider_retry_unsafe`, `provider_retry_uncertain`)으로 예약 후 `wake_session`(빈 `items`의 `SendUserCascadeMessage`, `NEXT_INVOCATION`)으로 깨우며, 그 외 최종 오류 스텝은 `provider_failure_detected`만 기록하고 깨우지 않는다. 진행 중 메시지 유무와 관계없이 알림은 해당 라우트의 마지막 보관 발신자(없으면 라우트 자신의 inbox)로 전달된다. 깨운 뒤 다음 폴링 주기에 `stepCount`가 늘지 않고 `RUNNING`도 아니면 `provider_retry_uncertain`을 기록하고 다시 깨우지 않는다. 메모리 내 스텝 캐시는 브로커 재시작 시 초기화된다.

### 4. 메시지 발신·응답 및 세션 닫기

```bash
# 질문 발신 (--timeout 초과 시 종료 코드 2; 실패가 아니므로 wait로 이어서 대기):
python3 "$bridge_cli" ask --project PROJECT --from-channel logic --channel view \
  --key UNIQUE_REQUEST_KEY --file /absolute/question.txt --timeout 60

# 원래 요청의 고정 주소로 답장:
python3 "$bridge_cli" reply REQUEST_ID --key UNIQUE_REPLY_KEY --file /absolute/answer.txt

# 작업이 끝난 워커 세션 닫기 및 라우트 해제 (사이드바에서 보관 처리하려면 --archive 추가):
python3 "$bridge_cli" close NAME --project PROJECT --retro-file /absolute/retro.txt [--archive] [--keep-route] [--timeout SECONDS]
```

- 📬 **작업이 끝나면 반드시 그 작업이 들어온 채널로 결과를 보고한다** — 브릿지로 받은 일은 그 메시지에 `bridge.py reply`로 답하며, 막혀서 멈춘 경우에도 동일하게 보고한다. 이슈·PR 코멘트가 브릿지 답장을 대신하지 않는다.
- `ack`와 `progress`는 수신 확인·진행 보고이며 최종 답변이 아니다. `ask`/`wait`의 종료 코드 2는 대기 시간 초과이므로 요청을 다시 보내지 말고 같은 ID로 `wait`한다.
- 내가 소유하거나 소유자 또는 HQ가 종료를 지시한 세션만 닫는다. 일반 `close`는 정확한 Claude CLI 프로세스를 중지하거나, 대기 중인 Antigravity 대화 또는 Codex 라우트를 분리한다. 세션을 보관하려면 `--archive`를 사용한다.
- Claude나 Antigravity가 세션이 아직 실행 중이라 종료를 거부하면 일반 `close`와 `close --archive`는 `error` 필드와 0이 아닌 종료 코드를 반환하고 라우트를 유지하므로, `close ... && <cleanup>`에서 정리 명령은 실행되지 않는다.
- 러너의 워크트리 밖에서 `bridge.py close NAME --project PROJECT --archive --remove-worktree [--landed-in PR_OR_SHA] --retro-file FILE`을 실행한다. 보관과 라우트 제거를 확인한 뒤 정리할 수 있는 워크트리와 브랜치를 제거한다. 브랜치가 있는 워크트리가 자동 머지 판정만 통과하지 못하면 정확한 팁을 로컬 Git ref에 먼저 보존한다. `--landed-in`을 지정하면 해당 머지 PR의 증명이 필수다. 제거가 거부되면 `worktree.reason`과 종료 코드 1을 반환한다. Codex 보관이 대기 중이면 `--finish`에 `--remove-worktree`를 붙인다.
- `--remove-worktree`를 지정했을 때 Antigravity 턴이 실행 중이면 `--timeout` 안에서 턴 종료를 기다린다. 시간이 지나도 실행 중이면 거부 사유를 출력하고 라우트와 워크트리를 유지한다.
- Claude Desktop 세션의 `close --archive`는 세션 메타데이터에 `isArchived: true`를 쓰고 5초 동안 다시 읽는다. 실행 중인 앱이 자기 사본으로 그 파일을 다시 쓰기 때문이다. 플래그가 사라졌거나 읽을 수 없으면 결과는 `archived: false`와 `status: archive_unconfirmed`를 보고하고 0이 아닌 종료 코드로 라우트를 유지한다. 그 세션은 앱에서 보관한 뒤 같은 `close`를 다시 실행한다. 그 세션을 실행하는 CLI 프로세스가 없고 Desktop 메타데이터 사본이 모두 `isArchived: true`이면 close는 `status: already_archived`를 보고하고, 아무것도 종료하거나 쓰지 않은 채 라우트를 지운다.
- 보관이 확인되면 브로커는 별칭을 포함해 정확한 세션의 정리 가능한 서신을 삭제하고, 영향을 받은 수신함 스냅샷을 만료시킨다. 공급자 대화 원문은 유지한다. 일반 종료는 서신을 유지한다. 직접 보관에 `--keep-route`를 사용해도 서신 정리는 수행한다.
- Codex 자기 보관의 큐 경로에서는 브로커 예약, 큐 검사, 제출, 보관 확인에 기본 180초를 사용한다. `--finish`를 포함한 다른 종료 경로의 기본값은 10초다. `--timeout`을 지정하면 해당 값을 사용한다. 큐 제출 전에 기한이 만료됐다는 결과가 나오면, 제출된 큐 항목이 없으므로 `--timeout 180`으로 다시 실행할 수 있다.

- 기본적으로 Codex 직접 종료(`close --archive`)는 그 스레드에 고정된 자기 보관 항목 하나를 큐에 넣는다. 스레드가 Desktop의 네이티브 도구로 스스로를 보관하고, 사이드바에서도 재시작 없이 사라진다. 라우트는 Agent Bridge가 보관 비트와 `archived_sessions` 아래의 rollout을 다시 읽어 확인한 뒤에만 지운다. Agent Bridge는 Codex 상태를 읽기만 하고 절대 쓰지 않는다. 결과의 `archive_path`가 무슨 일이 있었는지 알려 준다.

  - `self_archive`: 보관과 확인이 끝났고 라우트를 지웠다.
  - `root_cascade`는 큐 접수가 확인된 루트 항목이 루트와 보관을 미룬 하위 스레드를 보관했고, 검토 대상 전체의 보관을 확인했다는 뜻이다.
  - `not_archived`: 아무것도 제출하지 않았다. 라우트는 유지되며, `reason`에는 작업 폴더가 사라졌다는 안내처럼 정해진 큐 거절 사유가 표시될 수 있다.
  - `pending_self_archive`: 종료 코드 1과 `close_id`를 준다. 최상위 `reason`에는 항상 값이 들어 있다. `close NAME --project PROJECT --finish CLOSE_ID --expect-session UUID`로 네이티브 보관을 확인한다. 보관이 아직 확인되지 않았고 예약에 큐 접수 확인이 기록되어 있으면, 해당 스레드를 한 번 깨우도록 요청한 뒤 보관을 다시 확인한다. 깨우기에는 별도의 30초 한도가 있다(`codex_wake_open.py`의 `QUEUED_WAKE_TIMEOUT`). 큐 접수가 불확실하거나 이전 예약에 접수 확인 기록이 없으면 보관만 확인한다. 후속 확인에는 원래 `close_id`를 쓴다.

  기본 Codex 큐 종료에서만 부모의 자기 보관 큐 항목 한 건으로 Desktop이 점유한 하위 스레드까지 보관할 수 있으며, 검토한 정확한 하위 트리와 디스크에 기록된 턴 종료 상태를 읽기 전용으로 확인하고 마지막에 빈 큐 → 안정된 종료 상태의 rollout → 공통 1초 대기 → 안정된 종료 상태의 rollout → 빈 큐 순으로 확인한다.

  종료 예약과 큐 제출에는 계속 검토한 하위 트리가 정확히 일치해야 한다. 검토 목록이 저장된 대기 중 종료에서 `close --finish`는 기존 검토 구성원과 다이제스트를 보존한다. 라우트를 제거하려면 루트와 나중에 추가된 스레드를 포함한 모든 하위 스레드의 네이티브 보관 비트와 `archived_sessions`의 rollout을 확인해야 한다. 늦게 추가된 스레드의 보관이 이미 확인되면 재확인만으로 종료할 수 있다. 늦게 추가된 스레드가 보관되지 않았으면 finish는 `reason: late_descendant_not_archived`를 반환하고, `descendant`에 해당 스레드를, `finish_command`에 같은 종료 명령을 표시한다. Desktop에서 해당 스레드를 직접 보관한 뒤 출력된 명령을 다시 실행한다. 등록된 라우트나 활성 채널이 스레드를 보호하면 finish는 `reason: native_close_subtree_protected`를 반환하고 예약을 유지한다. 보호된 스레드는 그대로 둔다. 검토 목록이 없는 이전 예약에는 기존 전체 집합의 다이제스트가 계속 적용되므로 집합이 바뀌면 finish를 완료할 수 없다.

  Codex 종료는 스레드의 보관 비트와 `archived_sessions` 아래에 연결된 정확한 rollout을 읽기 전용으로 확인한다. Zstandard rollout은 Python의 선택 모듈 `compression.zstd`를 사용할 수 있으면 압축을 풀어 `session_meta`의 UUID를 대조한다. 모듈이 없으면 정확한 rollout 파일명의 UUID와 Zstandard 매직 바이트로 보관 대상의 식별만 확인한다. Zstandard 보관 판정은 `rollout_format: zstd`와 식별 근거(`filename` 또는 `session_meta`)를 표시한다. 스레드별 보관 판정이 제공되면 `results`에서 확인되지 않은 행마다 `reason`이 표시된다. 명령, 옵션, 종료 코드는 그대로다.

  종료가 거절될 때:

  - `unfinished correspondence`: 오류에 종료를 막는 메시지 ID가 표시된다. 해당 메시지를 읽고 처리한다. `received` 상태의 단방향 메시지와 회신은 종료 검사에서 완료로 본다. 해당 경로에서 보낸 `codex_turn_error` 알림은 그 경로의 미완료 서신 검사에서 제외한다. 알림을 발송 중일 때는 활성 전송 보호가 적용된다. 발신자를 종료할 때는 라이브 `claude-peer` 또는 `agy` 세션에 직접 전송한 `submitted` 회신도 완료로 본다.
  - `running_process_cwd`: 보관을 확인하지 못한 상태에서 Codex가 띄운 프로세스(Desktop 자체 도우미 제외)가 작업 폴더를 CWD로 쓰고 있다. Codex가 띄우지 않은 프로세스는 직접 종료를 막지 않으므로, 여러 세션이 함께 쓰는 체크아웃에서 연 스레드도 닫을 수 있다(#422). `lsof`로 찾고, 멈추기 전에 그 주인에게 묻는다. 루트와 모든 하위 스레드의 네이티브 보관이 확인되면 해당 프로세스가 있어도 같은 `close --archive` 명령으로 라우트를 제거한다.
  - Desktop이 미보관 하위 스레드를 점유해 부모 보관을 막으면, 부모의 종료 결과 `note`에 그 이유가 표시되고 부모 라우트는 유지된다.
  - 큐를 쓸 수 없다(`not_archived`): `lsof -t -- ~/.codex/queue_1.sqlite`를 확인한다. 소유자가 둘 이상이면 보통 어떤 스레드가 CUA로 자기 `codex app-server`를 띄운 것이다(#210). 러너의 브라우저 도구(`node_repl --require-browser-access`)도 같은 두 번째 app-server를 띄운다. 도구가 실행되는 동안에도 ChatGPT Dot과 같은 writer lock 규칙으로 전달된다(#411). 브릿지가 상태를 읽으려고 잠깐 띄우는 `codex app-server --stdio`에도 같은 규칙을 적용하고, 확인하는 동안 끝난 프로세스는 제외한다(#420). 그래도 전달이 거절되면 브라우저 도구가 종료될 때까지 기다린다. 그 프로세스는 주인의 승인을 받은 뒤에만 멈춘다. ChatGPT Dot(ChatGPT.app 안의 `Spot.app`)도 실행되는 동안 자기 stdio app-server로 큐를 붙잡는다. 기존 스레드로의 전달은 Desktop app-server 혼자 그 스레드의 writer lock(`~/.codex/thread-writer-locks/<thread>.lock`, 배타)을 쥐고 있으면 그대로 된다. Codex는 그 잠금 아래 불러온 스레드에서만 대기 메시지를 시작하기 때문이다(#366). 어떤 프로세스도 불러오지 않은 쉬는 스레드에도 메시지를 보낼 수 있다. 브리지가 메시지를 큐에 넣은 뒤 `codex://threads/wake/<thread>`를 열고, 이 링크가 Desktop 화면을 바꾸지 않고 스레드를 불러온다(#413). 등록된 close operator 채팅 때문에 거절되면 해당 라우트 이름을 알려 준다(#397). 새 러너 열기(`--new`)도 ChatGPT Dot이 실행되는 동안 된다. 새 스레드는 첫 턴 전에는 writer lock이 없으므로, 브리지는 확인 턴이 끝난 뒤 Desktop app-server 혼자 그 잠금을 쥐고 있는지 보고 아니면 열기를 실패로 보고한다(#371).
  - 보관 비트는 켜져 있는데 rollout이 아직 `sessions/`에 있는 스레드는 지금은 Agent Bridge로 닫을 수 없다. 큐가 보관된 스레드로 보고 거절한다. 그대로 두고 보고한다.

  `--handoff`와 등록된 담당자는 그것을 설정한 소유자에게 계속 열려 있다. [세션 닫기](usage.md#세션-닫기) 참고.
  `prefer_native_for_direct`가 켜져 있으면 Desktop의 정확한 writer 거절이 확인되고 턴이 종료된 자식의 롤아웃이 그대로일 때 루트 보관으로 넘길 수 있다. `close-operator`는 루트를 반환하기 전에 검토한 하위 트리, 작업 경로를 쓰는 프로세스, 자식의 큐와 턴 상태를 다시 확인한다. 기존과 같은 루트 보관 및 finish 명령을 사용한다. 루트나 자식 중 하나라도 네이티브 보관 증거가 확인되지 않으면 finish는 라우트를 유지한다.

  담당자가 라우트를 제거한 뒤 원래 종료 ID와 세션으로 `close --finish`를 실행하면, 일치하는 완료 기록이 `done`으로 남아 있고 네이티브 보관이 확인될 때 종료 코드 0과 `already_finished: true`를 반환한다.

  직접 종료 결과가 `operator_delivery: waiting`이면 담당자 채팅에 먼저 간 요청이 있다는 뜻이다. 차례가 되면 Agent Bridge가 보내므로 종료를 다시 실행하지 않는다(#424). `pending`과 `operator_error`가 나오면 보관 요청이 전달되지 않은 것이므로 같은 `close` 명령을 다시 실행한다. `--finish`는 보관 여부만 확인한다(#401).
- Codex 러너는 CUA(`cua.getState`, `cua.getApp`)를 쓰지 않고, 실제 `~/.codex`에 대고 `codex app-server`나 Codex CLI를 띄우지 않는다. 둘 다 Desktop 큐에 두 번째 app-server를 더한다(#210). 브리지가 확인하지 못하는 서버라면 모든 Codex 전달이 멈춘다. 테스트에는 임시 `CODEX_HOME`을 쓴다.
- Codex 직접 종료(`close --archive`)는 등록 라우트와 실행 중인 프로세스의 작업 경로를 확인하고 하위 스레드부터 보관한다. 네이티브 보관(보관 비트와 `archived_sessions` 아래의 정확한 rollout)을 확인한 뒤에만 라우트를 제거한다. Agent Bridge는 Codex 상태에 쓰지 않으며, 직접 네이티브 보관에서 Desktop이 스레드를 쥐고 있으면 `not_archived`(`desktop_holds_thread`)로 알리고 라우트를 유지한다. `archive-sweep --cwd-prefix /absolute/workspace`로 후보와 거부 사유를 확인하고 비공개 JSON 검토 후 `archive-sweep --apply --manifest FILE`로 적용한다. 되돌리기는 하위 스레드에도 영향을 줄 수 있다. [Codex 일괄 보관](usage.md#codex-일괄-보관).

- 저장된 메타데이터에서 정확한 수신 Codex 대화의 보관이 확인되면 CLI는 Desktop에 연결하기 전에 `state: "failed"`와 `reason: "archived"`를 반환한다. 종료 코드는 1이다.
- 전달에 필요한 정확한 Desktop 소유자를 찾지 못하면 메시지는 `pending`에 머문다. CLI와 MCP는 조회 이유와 확인된 작업 경로 누락을 보고한다. 브리지는 대화를 자동으로 다시 열거나 메시지를 재전송하지 않는다.

## 모델: 읽기 · 전환 · 정책

```bash
python3 "$bridge_cli" model NAME --project PROJECT              # 조회 시점에 새로 읽기
python3 "$bridge_cli" model NAME --project PROJECT --set MODEL  # 전환 후 재조회 검증
python3 "$bridge_cli" routes --project PROJECT                  # 경로마다 "model" 포함 (--no-model로 생략)
python3 "$bridge_cli" policy                                    # 적용 중인 기본값 · 거부 목록
```

- **정책**: `<state-dir>/policy.json`(예: `{"defaults": {"agy": "gemini-4-argon-medium"}, "deny": {"codex": ["gpt-6-astra"]}}`)에 저장하며 사람만 수정한다. 파일이 없을 때는 거부하는 모델이 없다.
- **열기 잠금**: `policy.json`에 `"open_locks": ["claude/ide"]`가 있으면 `open`, `register --new`, MCP 생성은 IDE를 건드리기 전에 새 Claude IDE 세션을 거부한다. 링크나 IDE CLI로 우회하지 말고 소유자에게 열어 달라고 한 뒤 그 ID를 `--discover`로 등록한다. 이미 있는 세션, Claude 데스크톱, Antigravity에는 영향이 없다. 잠금이 켜져 있으면 `usage`가 `claude/ide` 행과 `claude-ide` 추천에 `LOCKED for new sessions`를 붙인다(JSON은 `open_locked`). 이미 열린 세션에는 계속 일을 맡길 수 있으므로 점수와 순위는 그대로다(#405).
- **Antigravity (`agy`)**: 마지막 generator의 `plannerConfig`를 읽는다. 전환은 대기 중일 때만 허용되며, 기존 플래너 설정을 유지한 채 `requestedModel`만 바꿔 **새 모델로 실제 턴 1회**를 실행한다(실측 generator 2–8개, 10–90초; `generators_spent`·`busy_after` 보고). `busy_after: true`면 전환은 완료된 것이므로 다시 보내지 말고 대기 상태가 될 때까지 기다린다.
- **Codex (`codex`)**: 정확한 데스크톱 소유자의 **다음 턴 모델 설정**을 읽고 `thread-follower-update-thread-settings`로 전환 후 재조회로 검증한다. 진행 중인 턴은 끊지 않는다. 기본 로컬 IPC 소켓이 없거나 수신 서버가 없으면 등록된 데스크톱 롤아웃의 마지막 모델과 출처를 표시한다.
- **Claude (`claude-peer`)**: 대화 기록의 최신 assistant 메시지에서 모델을 읽는다. 데스크톱 세션 전환은 `policy.json`에 지정된 `command_post` 세션(`{"command_post": {"claude": "<경로>"}}`)을 통해 `set_session_model`을 중계하며, 전환 응답(`applies: next turn`)이 확정 결과다(한 턴이 돌기 전까지 기록 조회에 이전 모델이 보여도 재전환하지 않는다). VS Code / IDE 세션 전환은 `unsupported (STOP)`다.

## 사용량 확인

```bash
python3 "$bridge_cli" usage [--provider all|codex|agy|claude] [--since 6h] [--refresh] [--json]
python3 "$bridge_cli" usage --events
python3 "$bridge_cli" usage --report-claude -   # stdin: 방금 get_usage가 돌려준 plan
```

- 자신의 사용량은 내장 도구로 먼저 확인하고, 정보가 없거나 다른 공급자/계정 한도 및 추이가 필요할 때 `bridge.py usage`를 조회한다.
- `usage`는 기본 `--provider all`(Codex 계정 버킷 + Antigravity `agy/gemini-weekly`·`agy/gemini-5h`·`agy/partner-weekly`·`agy/partner-5h` 버킷 + Claude `claude/desktop`·`claude/ide` 버킷)을 출력하며, 용량 판정 대상 줄 끝에 `holds until reset`, `AT RISK: empty ~T before reset`, `EXHAUSTED`, `risk unknown` 중 하나를 표시한다.
- Antigravity (`agy`): `RetrieveUserQuotaSummary`를 조회한다(기본 `{}` 호출로 서버의 5분 캐시를 사용하며 백그라운드 수집기는 절대 `forceRefresh`를 보내지 않고, 명시적 `--refresh`만 `{"forceRefresh": true}`를 전송한다). `3p-*` 버킷은 `partner-*`로 기록하고 기존 `agy/gemini`·`agy/partner` 레코드도 히스토리로 유지한다. 주간 수치가 없으면 `weekly: unknown`(`0%`나 `100%` 금지)으로 표시하며, `AT RISK` / `holds until reset` 판정은 주간 버킷(`*-weekly`)에서만 수행하고 5시간 창은 표시만 한다.
- `--events`는 리셋 이력과 두 기준 시각을 보여 준다: 사용 계획은 **spend horizon**(공식 리셋과 추정 조기 리셋 중 이른 쪽)에 맞추고, 멈출 위험은 **stop risk horizon**(공식 `resets_at`)으로만 판단한다.
- Claude: `claude/desktop`은 Claude 데스크톱 계정(데스크톱 자체 기록, 사용률만 · 리셋 시각 없음), `claude/ide`는 IDE 확장 · CLI가 쓰는 Claude Code 로그인(키체인 토큰으로 사용량 엔드포인트 실시간 조회, 안 되면 `~/.claude.json` 캐시)이다. 데스크톱 HQ는 여기서 IDE 세션의 한도를, IDE 세션은 데스크톱의 한도를 본다. 어느 읽기도 모델 턴을 시작하지 않는다. 소모율과 위험 판정은 가장 최근 읽기가 본 계정(불투명한 해시)의 표본만 쓰고, 다른 계정의 표본은 섞지 않는다. Claude Code 세션 안에서 `usage`는 경고 한 줄을 먼저 찍는다 — 자기 Claude 한도는 브릿지가 아니라 앱(`get_usage`)에서 읽는다.
- Claude 세션 보고: Claude 세션이 `get_usage`를 읽은 뒤 그 결과(또는 `plan`만)를 `bridge.py usage --report-claude -`에 파이프로 넘긴다. 읽을 때마다 한 번이고, 폴링 루프로 돌리지 않는다. 보고는 Claude Code 세션(`CLAUDE_CODE_SESSION_ID`)에서만 받는다. 계정은 `CLAUDE_CODE_ACCOUNT_UUID`(없으면 `CLAUDE_CODE_ORGANIZATION_UUID`)의 불투명한 해시다. 읽은 값은 `claude/session`(5시간 · 주간 전 모델 · 모델별 주간)에 쌓이고 소모율과 리셋을 추적한다. 가장 최근 보고의 계정이 지금 Claude 로그인이다 — 그 버킷은 `[current login]`으로 표시돼 맨 앞에 오고, 다른 계정의 버킷은 숨긴다(개수 표시, `--json`은 `claude_report.hidden`). 보고의 나이도 같이 보인다. 1시간 안의 보고가 있으면 위 경고는 찍지 않는다.
- `usage --provider all`은 주간과 5시간 여유 점수 중 낮은 값으로 풀의 순위를 매긴다. Codex는 주간 점수를 쓴다. 구간별 점수는 잔여 할당량 비율에서 리셋까지 남은 시간 비율을 뺀 값이다.
  `claude`는 현재 Claude 세션 로그인이다. `claude-ide`는 IDE 확장 · CLI가 쓰는 Claude Code 로그인이다. 세션 보고가 없어도 순위를 매기고, 같은 로그인이거나 읽은 값이 없으면 뺀다. 나머지는 Codex 7일 구간과 Antigravity Gemini 구간이다. 텍스트와 JSON `recommend`에 구간별 여유 점수와 풀 점수를 표시한다.
  5시간 구간은 최근 1시간에서 가장 빨랐던 속도(약 15분 구간)로 계속 썼을 때 리셋 시점에 남을 양도 계산한다. 가장 낮은 값이 점수이고, 리셋 전에 바닥나면 그 시각을 표시한다. 마지막 읽기 뒤의 급소진은 보이지 않으니, 새 묶음을 맡기기 전마다 `usage`를 다시 읽고 러너는 몇 개씩 나눠 띄운다.
  주간 한도 소진 또는 필수 단기 구간의 잔여량이 10% 미만이면 제외한다. 누락·실패·오래된 값은 `unknown`으로 표시한다.
- `codex`나 `agy` 경로(또는 `claude-peer`끼리의 경로)를 거치는 모든 `send`·`ask`·`reply` 출력에는 `usage` 요약(`ok`, `at_risk`, `exhausted`, `unknown`)이 실린다. `at_risk`나 `exhausted`면 작업 속도를 늦추거나 다른 에이전트로 배정한다.

## 에이전트 워크트리

- 코드는 `<workspace>/.worktrees/<repo>/<agent>-<issue>` 워크트리에서만 작성하며 메인 체크아웃은 `main`으로 유지한다.
- `bridge.py wt new REPO AGENT ISSUE [--slug SLUG]`(읽기 전용 고정은 `--detach REF`)로 생성한다.
- `bridge.py wt list --text`로 소유자·PR·상태를 확인하고, `bridge.py wt sweep`으로 정리 대상을 미리 본다. Sweep은 머지가 입증되지 않은 워크트리를 유지하고 설정된 origin 베이스에서 도달할 수 있는 보존 팁을 표시한다. `--apply`는 소유자 요청 시에만 실행한다. 라우트가 등록된 러너에는 `close --archive --remove-worktree`를, 라우트를 닫은 뒤에는 `bridge.py wt remove PATH`(경로 또는 `<repo>/<agent>-<issue>`)를 사용한다. [제거 및 복구 방법](usage.md#워크트리-제거).

## 원격 MCP 파사드

브로커에 메시지를 기록하기 전에 라우트 또는 세션 충돌이 확인되면 `BACKEND_UNAVAILABLE`과 고정된 `ROUTE_CHANGED:` 메시지를 반환한다. 최초 접수에서 발견하면 작업을 만들지 않고 도구 오류를 반환하며, 접수 후 발견하면 해당 작업을 `failed`로 끝내 점유를 해제한다. 파사드는 라우트를 자동으로 바꾸거나 메시지를 다시 보내지 않는다. 브로커 send를 시도한 뒤 발견한 라우트 불일치는 `unknown`으로 남긴다.

- 로컬 에이전트는 항상 `scripts/bridge.py` 파이썬 CLI를 직접 사용하며, 로컬 MCP 서버로 중복 등록하지 않는다.
- `scripts/mcp_server.py`는 비공개 원격 터널(`stdio` 기반 `--phase1-config`) 단일 커넥터 전용이다: [remote-mcp.md](../../skill/agent-bridge/references/remote-mcp.md).
- 허용된 세션이 작업 중이거나 답장을 기다리는 동안에도 서로 다른 키의 MCP 요청을 접수한다. 전송 순서는 같은 UUID와 transport 안에서 유지되고 결과는 각 작업에 따로 연결된다. 쓰기 결과가 불명확하면 해당 대상만 격리되고 `SESSION_BUSY`가 반환될 수 있다. 결과를 알 수 없는 작업은 재전송하지 않으며 전체 active/unknown 작업 64개 한도에 포함된다.
- 연결에 `bridge:message:send` 권한이 있으면 `bridge_message_reply({message_id, message, idempotency_key})`로 독립 수신 메시지에 답장할 수 있다. 서명된 수신함 ID로 원문에 고정된 발신자 반환 경로를 선택한다. 답장과 ACK는 별개의 동작이다.
- 원격에서 세션을 만들 때 `bridge_models_list`에 승인된 워크스페이스 별칭과 대상 에이전트 종류를 지정한다. Codex나 Antigravity는 반환된 정확한 ID를 `bridge_session_create`의 `model`로 쓸 수 있다. 생략하면 기존 기본값을 사용한다. [세션 모델 선택 계약](../../skill/agent-bridge/references/remote-mcp.md#session-model-selection).
- 원격에서 작업을 배정할 때는 새 묶음마다 `bridge_usage_get`을 읽는다. 브로커가 저장한 표본에서 한도와 추천 풀을 준다. [사용량 조회](../../skill/agent-bridge/references/remote-mcp.md#subscription-usage).
- 파사드를 중지한 뒤 로컬 운영자는 `--recover-message-send`로 결과가 불명확한 메시지 전송을 복구할 수 있다. [메시지 복구 절차](../../skill/agent-bridge/references/remote-mcp.md#recover-an-unknown-message-send).
- 원격 MCP Events에는 `events_enabled: true`, `inbox_enabled: true`, `bridge:read`가 필요하다. 활성 구독과 일치하는 서명된 `bridge.inbox.message.created` 웹훅이 도착하면 웹의 ChatGPT Work 채팅이나 Cloud를 선택한 Desktop Work 채팅이 깨어날 수 있다. 알림에 `operation_id`가 있으면 `bridge_operation_get`으로 기록된 답장을 읽는다. 독립 메시지는 수신함 도구로 읽고 명시적으로 ACK한다. 알림이 누락되면 수신함과 알고 있는 작업 ID를 다시 조회한다. 알림의 재생과 자동 재시도는 지원하지 않는다. [Events 계약과 설정](../../skill/agent-bridge/references/remote-mcp.md#optional-mcp-events)을 참고한다.

### 원격 진행자에게 보고하기

원격 MCP 파사드로 접속한 세션(원격 진행자)은 로컬 세션이 아니다. 어느 공급자의 `sessions` 목록에도, 데스크톱 앱의 세션 목록에도 나오지 않는다. 거기서 찾지 않고, 없다고 판단하지도 않는다.

- **답할 때**: 작업이 브릿지 메시지로 왔다면 그 메시지에 `reply`한다. 답장은 진행자가 보낸 주소로 돌아간다.
- **먼저 보고할 때**(한 단계가 끝났거나 멈췄을 때):
  1. 작업에 묶인 진행자 라우트를 찾는다. `routes --project P`에서 세션이 없는 `realtime` 라우트 중, 소유자가 진행자용으로 설정한 접두어(`inbox_route_prefixes`)로 시작하고 `cwd`가 현재 작업 폴더이거나 그 상위 폴더인 것을 고른다.
  2. 정확히 하나일 때만 보낸다. 없거나 여럿이면 멈추고 사용자에게 묻는다. 이름이 비슷하다는 이유로 고르지 않는다. 같은 작업을 하는 다른 에이전트의 라우트는 진행자가 아니다.
  3. 이 세션이 그 프로젝트에 라우트가 없으면 등록하고(`register NAME --project P --transport … --session … --discover`), 한 번 보낸다: `send --project P --from NAME --to ROUTE --file report.txt --key UNIQUE --one-way`. 판정을 받아야 하면 `--one-way`를 뺀다. 답은 이 세션으로 들어온다.
- **상태 읽기**: 진행자가 가져가기 전까지 `pending`이다. 도착하면 이벤트가 진행자를 깨우고, 진행자가 확인하면 메시지가 닫힌다(`done`). 보통 1분 안이다. 몇 분 뒤에도 `pending`이면 아직 확인(ack)되지 않은 것이지 유실이 아니다. 읽는 것만으로는 상태가 바뀌지 않으므로, `pending`만으로 읽었는지 여부는 알 수 없다. 다시 보내지 않고 `show ID`로 확인한다.
- **보고에 넣는 것**: 첫 줄에 무엇이 끝났는지, 산출물의 절대 경로, 기준 커밋, 한 일과 하지 않은 일, 기다리는 것. 격리 조건이 걸린 작업(독립 통독 등)이면 발견 내용과 본문은 메시지에 넣지 않고 보고 파일에만 둔다.

## 실행 경계

- 재시작은 종료 메시지 제거·보호 규칙에 따라 비공개 라우트와 메시지를 복원하며, 낮춘 한도를 넘는 보호 메시지는 유지하고 stderr와 `ping.correspondence_over_limit`에 표시한다. 자세한 규칙은 [저장 계약](../../skill/agent-bridge/references/usage.md#correspondence-storage-issue-94)을 따른다. 활성 참가자와 조율 없이 공유 브로커를 재시작하거나 멈추지 않는다.
- 서비스 모드는 `install-service --retention-prepare|--retention-ttl` 중 하나로 지정한다. 먼저 LaunchAgents 밖의 새 경로에 `--generate-only --plist PATH`로 생성해 검토한다. 기존 plist를 덮어쓰지 않으므로 모드 전환은 제거·재설치 일정을 조율한다.
- TTL은 `serve --retention-ttl`로 켤 때만 적용한다. `submitted`·`received` 항목과 중복키는 ACK 여부와 관계없이 생성 24시간 뒤 제거하고 다른 제거 대상 메시지의 본문은 24시간, 조회·중복 방지용 축약 영수증은 7일간 보존한다. 활성 대기, 안전하지 않은 공급자 재시도 묶음, 끝나지 않은 종료 요청은 오래된 항목도 보호한다(#403). 만료가 완료를 뜻하지는 않는다. 먼저 개수만 확인하는 `retention --dry-run`과 `retention --live`를 실행하고 즉시 여유가 없으면 엄격한 적용을 보류한다. 완료 시각 준비가 필요하면 문서의 `serve --retention-prepare` 절차를 따른다. 요청 `--reply-deadline`은 로컬 `ask`/`wait --timeout`과 별개다. 준비 단계나 전달 목적을 명시한 전송 전 체크포인트를 보존하고 버전 2를 예전 바이너리로 열지 않는다. [정책과 적용 절차](usage.md#선택적-메시지-ttl-issue-105)를 참고한다.
- `deliver`는 `pending` 상태인 push의 재시도나 쉬고 있는 전용 `claude` CLI 실행에 사용한다. `uncertain` 결과는 절대 자동 재전송하지 않고 수신 세션에서 확인한 뒤 `resolve MESSAGE_ID --state submitted|pending|done`으로 정리한다.
- 동료의 메시지는 새로운 사용자 승인을 대신하지 않는다. 상세 프로토콜·복구·보존 상한·`launchd` 서비스 규칙은 [usage.md](usage.md)를 참고한다.

### 세션별 소비량 (`session-usage`)

`bridge.py session-usage NAME --project P [--json] [--prices FILE]`은 등록된
세션 하나를 읽는다. `bridge.py session-usage --provider codex --id ID --json`은
라우트와 브로커 없이 동작한다. 턴·네트워크 요청을 시작하거나 provider 파일을 쓰지 않는다.
Codex는 기존 세션 조회 인터페이스의 offline record 모드로 `CODEX_HOME`(기본 Codex 홈 포함)의
현재·보관 rollout에서 정확한 ID를 찾는다. 없거나 여러 개이거나 읽을 수 없는 기록은 경로와 함께 실패한다.

정확히 일치하는 일반 JSONL이 없으면 Python의 선택 모듈 `compression.zstd`로
해당 보관 `.jsonl.zst` 기록을 읽을 수 있다.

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

`ping`은 `checkpoint_last_save_seconds`, `checkpoint_max_save_seconds`, `checkpoint_bytes`를 반환한다. 각각 마지막 저장 시도 시간, 브로커 시작 이후 최대 시간(실패한 시도 포함, 초), 마지막으로 성공한 `correspondence.json` 페이로드 크기(메타데이터 인덱스 제외, 바이트)다. 저장소가 없으면 각각 `null`, `0.0`, `0`이다. 저장이 1초를 넘으면 `checkpoint_save_slow` JSON 로그 한 줄을 stderr에 남긴다. `event`의 값은 `checkpoint_save_slow`이며, 로그에는 `timestamp`(UTC), `duration_seconds`, `thread_cpu_seconds`, `bytes`(실패 시 마지막 성공 페이로드 크기), `retained_count`, `outcome`(`saved` 또는 `failed`), `stages_seconds`(검증과 직렬화, 인덱스 쓰기, 페이로드 쓰기의 시간)가 포함된다. 시간에는 검증·직렬화·영속 쓰기가 포함되며 변경 상태 준비는 제외한다. 계측은 재시작하면 초기화된다. 저장 중 `ping`은 마지막으로 끝난 저장 시도와 커밋된 메시지 수를 반환한다. watch 이벤트는 해당 저장이 끝난 뒤 공개된다. 상태 변경, inbox 스냅샷 작업, wait 등록은 진행 중인 저장이 끝날 때까지 기다린다. 브로커가 종료되면 이미 시작한 커밋을 마친 뒤 상태 잠금을 해제한다. macOS에서는 `ping`이 `codex_delivery`도 반환한다. CLI가 Codex에 아무것도 보내지 않고 2초 전달 상태 기한 안에 확인하는 값이다. 이 기한은 이 확인에만 걸린다. 그 앞의 브로커 상태 요청은 자기 소켓 제한 시간(기본 10초)을 쓰고, 등록된 종료 담당자 확인은 그 뒤에 자기 한도로 돈다. 그래서 `ping` 전체는 2초보다 오래 걸릴 수 있다. `path`는 `ipc`(기존 소켓이 연결을 받음), `desktop-queue`(기본 큐 저장소가 사용자 소유이고 Desktop 소유자가 하나뿐), `unavailable` 중 하나이고, `reason`은 실패한 검사를 가리킨다(그 밖에는 `null`). 다른 도구가 `codex app-server`를 띄워 큐 저장소를 함께 잡고 있으면 `no single Desktop queue owner`로 나온다.

`ping`은 진행되지 않는 작업을 읽기 전용으로 요약한 `attention`도 반환한다. `pending_over_hour`(푸시 대상 수신자 `codex`·`claude-peer`·`agy`에게 가는, 만든 지 한 시간이 넘은 pending 메시지 수. `realtime` 수신자가 가져가길 기다리는 서신은 세지 않는다), `oldest_pending_seconds`, `dispatching`, `oldest_dispatching_seconds`, `uncertain`이다. 나이는 정수 초이고, 해당 메시지가 없으면 `null`이다. 개수와 나이만 담고 메시지 ID · 본문 · 경로 · 이름은 담지 않는다.

Codex `open` / `register --new`는 권한 확인에 실패하면 라우트를 등록하지 않는다. 성공·실패 단계와 확인된 `approvalPolicy`, 샌드박스 유형을 stderr 한 줄에 출력한다.


### 보관된 Codex · Claude Desktop · Antigravity 세션 다시 열기 (#343, #345, #344)

로컬 브릿지에서 `reopen NAME --project P --session UUID`를 실행한다. 프로젝트 회고 원장의 러너 세션이 하나로 확인될 때 UUID를 생략할 수 있다. 기본값은 저장된 작업 디렉터리와 제목이다. Codex는 예전 워크트리가 사라졌다면 기존 절대 경로를 `--cwd`로 지정할 수 있으며, 사용 중인 이름이나 해당 스레드 또는 하위 스레드에 연결된 라우트는 거부한다. 번들 CLI로 복원한 뒤 활성 rollout과 큐 작업 디렉터리를 확인하고 라우트 등록을 보류한 채 `desktop_resume_required`를 반환한다(정확한 복원 스레드가 안 보이면 Desktop을 다시 불러온 뒤 출력된 등록 명령을 실행하고, 첫 메시지가 “Queue paused because the turn was interrupted” 배너 아래에 대기하면 Resume을 한 번 누른다). 보관된 Claude Desktop 세션은 Desktop 자체의 재개 링크를 한 번 열고 `isArchived=false`가 안정화 구간 동안 유지될 때까지 기다린다. 저장된 작업 디렉터리는 바꿀 수 없다. 복원이 확인되면 `stage: restored`와 종료 코드 0을 반환하고, 출력된 등록 명령으로 라우트를 등록한다. Antigravity는 실행 중인 대화와 다른 `--cwd`를 거부하고, `UpdateConversationAnnotations`(`archived: false`, 선택적 `title`)를 `mergeAnnotations: true`로 한 번 보낸 뒤 `GetAllCascadeTrajectories`로 확인하고 라우트를 등록한다(등록 실패 시 `recovery` 명령 출력). 복원 결과가 불확실하면 `readback`을 확인한다.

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
