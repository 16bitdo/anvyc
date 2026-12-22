# 로컬 MCP 등록 기준값과 Vanta 접근 경로 점검 설계

- **날짜**: 2026-12-15
- **상태**: 설계 승인됨 (2026-12-16) — 검토자 확인 반영(D11–D17), D18 사용자 결정(A, 12-16)과 그 세부(D19–D21), 머신별 배포 순서(§12.1) 포함. 2026-12-22 main 실측 검증에서 나온 보정 반영(D22·D23, §2·§5.2·§5.4·§5.7·§6–§10·§13)과 `/mcp` 끔 기록의 비교 단위 보정(D24, §5.1·§5.2·§5.4·§5.6·§9·§10)
- **프로젝트**: anvyc (L2-environment)
- **근거**: Vanta 접근 정책(§1)에 따른 로컬 MCP 재활성화 탐지·회귀 시험 요구 중 anvyc 몫
- **관련 코드**: `core/doctor.py`(`_REGISTRY`) · `checks/base.py`(`CheckContext`·`Severity`) · `core/config.py`(`DoctorConfig`·`load_config`·`build_check_context`·`_deep_merge`) · `core/mcp_setup.py`(원자적 쓰기 패턴) · `checks/hook_integrity.py`(`discover_claude_settings`) · `core/identity_cache.py`(`ANVYC_CACHE_DIR` 관례) · `cli.py`(`mcp_app`)

## 1. 배경 / 문제

2026-12-15 업무 프로필(Claude Code 프로필 중 하나) 세션에서 1Password 승인 창이 반복됐다. 원인으로 판단한 것은 user 범위에 등록된 로컬 stdio MCP `vanta` 다. 실행 스크립트(`~/.local/bin` 아래)가 서버를 띄울 때 `op` 로 자격을 읽는다. 그날 실행 중이던 Vanta MCP 프로세스 2개가 모두 업무 프로필 세션 것이었다(직접 관측한 것은 프로세스 분포이고, 팝업과의 연결은 판단이다).

조치는 등록을 지우지 않고 프로필 `settings.json` 의 `deniedMcpServers`(이름·명령 두 항목)로 막는 것이었다. 프로필 설정은 별도 저장소(이하 "프로필 설정 저장소")에서 머신마다 배포한다. 기본 프로필과 Codex 에도 같은 등록이 차단·꺼짐 상태로 남아 있다.

**Vanta 접근 정책**(에이전트 운영 규칙으로 따로 정해 둔 것, 이 설계의 판정 기준): 에이전트는 정해진 공식 경로(예: Codex 의 ChatGPT 공식 Vanta 앱)로만 Vanta 에 접근한다. 로컬 Vanta MCP 는 꺼 둔다. 직접 등록한 원격 Vanta 서버나 공식 Claude Vanta 플러그인도 접근 경로가 아니어서, 켜려면 대상·사유·기간을 정한 승인 예외가 있어야 한다. 에이전트는 차단을 풀거나 로컬 Vanta MCP 를 다시 등록·활성화하지 않고, 실행 스크립트·설정을 고치지 않으며, Vanta 자격을 `op` 로 꺼내지 않고, `/mcp` 재연결·재시작을 권하지 않는다. 일반 1Password 사용은 그대로 둔다.

**문제**: 차단은 설정 한 줄로 풀린다. `/mcp` 토글, 차단 항목 삭제, `enabled = true`, 다른 이름으로 재등록, 실행 스크립트 수정 중 무엇이 일어나도 지금은 알려 주는 장치가 없다. Vanta 접근 정책은 에이전트에게 이런 행동을 금지하지만, 사람이나 다른 도구가 바꾼 것은 규칙으로 보이지 않는다.

**요구 사항**: 기존 doctor 구조로 로컬 MCP 신규 등록·재활성화·실행 스크립트 변경·`op` 의존성을 읽기 전용으로 탐지한다. 변경 여부는 이전 기준값이 있을 때만 판정하고 최초 발견·미확인과 구분한다. 공식 앱과 승인 예외를 구분한다. 자동 삭제·종료·인증 호출은 하지 않는다. 출력과 기준값에 비밀정보를 저장하지 않는다.

### 1.1 실측 (2026-12-15, 첫 머신, 읽기 전용)

| 위치 | 로컬(stdio) 등록 | 비고 |
|---|---|---|
| Claude 기본 프로필 `~/.claude.json` | user 2건(`anvyc`·`vanta`), local 1건 | `vanta` 는 이름·명령 차단 |
| Claude 업무 프로필 | user 1건(`vanta`), 원격 1건 별도 | `vanta` 는 이름·명령 차단 |
| Claude 개인 프로필 | user 2건(`anvyc` 포함) | 프로젝트별 끔 목록에 `plugin:vanta:*` 등 |
| Claude 관리자 프로필 | 없음 | `enabledPlugins` 의 `vanta@claude-plugins-official: true`(프로필 설정 저장소 원본도 true) |
| `~/.codex/config.toml` | 4건(`anvyc`·`vanta`(꺼짐) 포함, 다른 1건도 꺼짐) | 다른 Codex 홈(`~/.codex-*`) 2곳은 0건 |
| `~/.cursor/mcp.json` | 1건 (원격 1건 별도) | |
| 프로젝트 1곳의 `.mcp.json` | 1건 | |
| Claude Desktop 설정 | 0건 | |

합계 stdio 12건, 그중 `op` 의존 3건이다. 3건은 모두 같은 Vanta 실행 스크립트이고, 각 등록은 env 에 `op://` 참조 1개를 갖고 스크립트 안에 `op` 호출이 2곳 있다. 관리형 설정(`/Library/Application Support/ClaudeCode/`)은 없다. `.claude.json` 크기는 99–300KB 다. 관리자·업무 프로필의 `settings.json` 에는 `mcpServers` 키가 있지만 Claude Code 는 이 키를 읽지 않는다(§2 Non-goals).

2026-12-22 에 다시 재어 등록 수와 차단 상태가 모두 같음을 확인했다(`.claude.json` 크기만 99–375KB 로 늘었다).

## 2. 목표 / Non-goals / Anti-goals

**목표**

1. 클라이언트별 MCP 등록을 파일만 읽어 하나의 목록(인벤토리)으로 만든다. 각 항목에는 실제로 켜지는지(실효 상태)를 함께 계산해 둔다.
2. 사람이 확인하고 기록한 기준값과 비교해 새 등록·켜짐 방향 변화·실행 정보 변경·`op` 의존 추가·사라짐을 판정한다. 기준값이 없으면 변화로 보지 않고 "최초 발견(미확인)" 으로 구분한다.
3. Vanta 접근 정책의 접근 경로 판정을 기준값과 무관하게 낸다. 기준값이 없는 새 머신에서도 동작해야 한다. 예외 적용만 기준값의 확인 기록을 따른다(D21).
4. 승인 예외(대상·이유·기간)를 설정으로 받되, 사람이 확인 기록한 것만 두 판정에 반영한다.
5. 변화를 그대로 둔 채 경고를 없애는(흡수하는) 길은 사람이 터미널에서 확인한 기록 하나뿐이다. 에이전트가 기록 명령 실행·기준값 삭제·예외 추가로 경고를 흡수시키지 못한다(D18–D21).

**Non-goals**

- 설정 수정·자동 복구·서버 종료, 그리고 `op`·MCP 서버·`claude mcp list` 를 포함한 어떤 외부 실행도 하지 않는다.
- Claude 플러그인이 띄우는 서버의 세부(명령·인자)는 추적하지 않는다. 플러그인 켜짐은 프로필 설정 저장소와 ccinspector 설치가 관리한다. Vanta 플러그인의 켜짐만 본다.
- claude.ai·ChatGPT 공식 커넥터는 로컬 등록이 아니라 보지 않는다. Codex 의 `apps.connector_<id>` 는 이름이 없어 식별도 되지 않는다.
- `--mcp-config` 로 실행할 때만 주는 서버, Claude Desktop 확장(DXT), Cursor 의 켜고 끄기(파일에 남지 않음)는 보지 않는다.
- 다음 등록 경로도 보지 않는다.
  - Claude 에이전트 정의 파일(`~/.claude*/agents/`, `<프로젝트>/.claude/agents/`)에 직접 적은 `mcpServers`. 차단 목록은 이 서버에도 적용된다(공식 문서).
  - Codex 플러그인이 띄우는 서버. 공식 Vanta 앱이 플러그인 형태로 들어올 수 있어, 경고하지 않고 범위 밖으로 둔다.
  - Codex 프로필 파일(`<이름>.config.toml`). 서버 등록을 담을 수 있는지 문서에서 확인하지 못했다.
  - MDM(macOS 관리형 환경설정)이나 서버로 배포되는 관리형 설정. 관리형 설정은 파일(§5.2)만 읽는다.
  - 2026-12-22 기준 첫 머신에는 에이전트 정의 폴더와 Codex 프로필 파일이 없고, Codex 플러그인 중 Vanta 는 없다.
- `settings.json` 의 `mcpServers` 는 보지 않는다. Claude Code 공식 문서의 설정 디버깅 페이지(`debug-your-config`)가 "`settings.json` does not read an `mcpServers` key" 라고 밝힌다.
- 기존 `op-references-valid` 점검이 `op whoami`·`op read` 를 실행하는 동작은 바꾸지 않는다(Vanta 접근 정책도 일반 1Password 동작은 그대로 둔다).
- 기준값을 머신 간에 공유하지 않는다(`anvyc sync` 대상 아님). 경로에 홈 디렉터리가 들어가 머신마다 다르다.
- 실행 중인 MCP 프로세스는 보지 않는다. 설정만 읽으므로, 차단 전에 띄운 세션의 서버가 그 세션을 재시작할 때까지 남아 있어도 잡지 못한다. 프로세스를 보려면 외부 실행이 필요하다.

**Anti-goals** — 기술적으로 돌아가도 실패로 본다.

- 점검이 어떤 경로로든 실행 스크립트·`op`·MCP 서버를 띄운다. 승인 창을 한 번이라도 부르면 실패다.
- 출력·기준값·로그에 env 값, args 원문, 헤더 값, URL 경로·쿼리, `op://` 참조 원문이 남는다.
- doctor 실행이 파일을 쓴다(DESIGN §27.5 "Doctor는 read-only").
- 주의 대상 변화가 사람 확인 없이 기준값이나 예외에 흡수돼 경고가 사라진다. 기록 명령 실행·기준값 삭제·손상·예외 추가 중 어느 길이든 마찬가지다.
- 일반 서버 변화로 WARNING 이 나와 anvyx 자동 실행이 멈춘다.

## 3. 결정

| # | 결정 | 출처 |
|---|---|---|
| D1 | 범위는 로컬 MCP 등록 전체(B안). Vanta·`op` 의존이 아닌 변화는 INFO 로만 낸다 | 사용자 (12-15) |
| D2 | 기준값은 기록 명령 + 머신 로컬 파일(방식 1). doctor 는 읽기만 한다 | 사용자 (12-15) |
| D3 | 점검 2개가 읽기 모듈 1개를 공유한다: `mcp-registration-drift`(기준값 비교), `vanta-local-mcp`(Vanta 접근 정책 판정) | 내 판단 — `--skip` 을 따로 쓸 수 있고, Vanta 판정은 기준값 없이 동작해야 한다 |
| D4 | 경고 수준표(§6) | 내 제안 — 사용자가 고칠 수 있음 |
| D5 | 기록 명령 `anvyc mcp baseline`: 기본 미리보기, `--apply` 일 때만 기록 | 내 판단 — anvyc 안전 표준(`apply`·`snapshot restore`·`creds rotate`·`sync` 의 dry-run 기본) |
| D6 | 기준값 위치 `~/.config/anvyc/state/mcp-baseline.json`, 파일 0600·폴더 0700, `ANVYC_STATE_DIR` 로 바꿀 수 있음 | 내 판단 — `ANVYC_CACHE_DIR` 관례, `anvyc sync` 스캔 경로(`accounts`·`health`·snapshot meta) 밖 |
| D7 | 승인 예외는 `anvyc.yaml` 의 `doctor.mcp_exceptions` | 내 판단 |
| D8 | args 는 솔트 해시만, env 는 키 이름과 `op://` 개수만, 실행 스크립트는 sha256 과 `op` 호출 수만 저장한다 | 내 판단 — 요구 사항 "비밀정보 저장 금지" |
| D9 | 파일로 켜짐이 확정되지 않는 상태(Cursor·Desktop 등록, 승인 대기 `.mcp.json`)는 Vanta 판정에서 켜진 것으로 본다 | 내 판단 — 보수적 기본값 |
| D10 | 확인 기록된 예외(D21)에 일치하는 항목은 두 점검 모두 WARNING 대신 INFO 로 낸다(만료 전까지) | 내 판단 — 승인된 상태가 자동 실행을 막지 않게 |
| D11 | 상태를 정하는 파일을 다시 읽어도 못 읽으면 그 파일이 정하는 항목은 `unreadable`(판정 보류)로 두고 비교·Vanta 판정에서 INFO "미확인" 으로만 낸다. D9 의 "켜진 것으로 본다" 는 켜짐 정보가 원래 파일에 없는 구조적 미상(`unknown`)에만 적용한다 | 내 판단(검토 반영) — 기존 원칙 "모름은 위반 아님", 일시적 쓰기 중 읽기가 흔한 경우라서 |
| D12 | 프로젝트는 저장소 단위로 묶는다. git 저장소 안의 경로는 공통 git 폴더를 식별자로 쓰고(worktree 합침), 경로의 생성·삭제는 변화로 보지 않는다 | 내 판단(검토 반영) — worktree 운용이 경로를 계속 만든다 |
| D13 | 승인 예외는 홈 설정(`~/.anvyc/anvyc.yaml` 과 같은 폴더의 호스트 overlay)에서만 읽는다. 작업 폴더의 `anvyc.yaml` 에 든 예외는 무시한다 | 내 판단(검토 반영) — `load_config` 는 작업 폴더 파일을 먼저 쓰므로, 저장소에 든 설정이 Vanta 경고를 끌 수 있다 |
| D14 | `blocked_by` 는 맞은 사유를 모두 적고, 사유가 줄면(두 겹 차단 중 한 겹 삭제 등) INFO 로 낸다 | 내 판단(검토 반영) — 차단 항목 삭제를 첫 겹부터 알린다 |
| D15 | 만료된 예외는 없는 것으로 보고 원래 수준대로 판정하고, 정리 안내 INFO 를 따로 낸다 | 내 판단(검토 반영) — 만료 뒤가 예외를 안 단 경우보다 나빠지지 않게 |
| D16 | `vanta` 판정은 대소문자 무시 단어 경계 일치(앞뒤가 영문자가 아님). `vantage`·`advantage` 는 대상이 아니다. 영구 제외 목록은 두지 않는다 | 내 판단(검토 반영) — 부분 일치는 비용 도구 Vantage 등을 잡아 자동 실행을 멈춘다 |
| D17 | 홈 밖 경로와 macOS 보호 폴더(`~/Desktop`·`~/Documents`·`~/Downloads`·`~/Library/Mobile Documents`·`/Volumes/…`) 아래 프로젝트는 읽지도 stat 하지도 않는다. doctor 에는 보고하지 않고 기록 명령 미리보기에만 보인다 | 내 판단(검토 반영) — OS 권한 확인 창을 부를 수 있다(미검증). doctor 결과가 늘 INFO 로 남지 않게 |
| D18 | 에이전트가 경고를 흡수시키는 길(기록 명령 실행·기준값 삭제·예외 추가)은 anvyc 안에서 사람 확인을 요구해 막는다(A안) | 사용자 (12-16) — §15 |
| D19 | 사람 확인은 세 조건을 모두 요구한다. 표준 입력·출력이 터미널이고, 알려진 에이전트 실행 표시 env(`CLAUDE_CODE_CHILD_SESSION`·`CODEX_THREAD_ID`·`CODEX_TOOL_CALL_ID`·`CODEX_SANDBOX`)가 없고, 화면에 보인 임의 4글자 확인 코드를 그대로 입력해야 한다. 확인을 건너뛰는 플래그·환경변수는 두지 않는다 | 내 판단(A 세부) — Codex 셸 도구는 `tty=true` 로 가상 터미널을 열고 `write_stdin` 으로 입력도 보낼 수 있어(Codex 소스 문서) 터미널 검사만으로는 부족하다. `yes \|` 같은 일괄 입력은 임의 코드가 막는다 |
| D20 | 기준값을 못 읽으면(없음·사라짐·손상) 빈 기준값과 비교한다. 결과에는 "최초 발견(미확인)" 이름을 붙여 변화와 구분하고, 주의 대상이면 WARNING 이다. 기준값이 있었는데 사라졌거나 깨졌으면 WARNING 1건을 더한다 | 내 판단(A 세부) — 기준값을 지우거나 망가뜨려도 경고가 줄지 않게 한다. 요구 사항의 "최초 발견·미확인과 구분" 은 결과 이름으로 지킨다 |
| D21 | 승인 예외는 기준값에 확인 기록된 것만 적용한다. 새 예외와 고친 예외(만료일 연장 포함)는 기록 명령의 사람 확인(D19)을 거쳐야 효력이 생기고, 지운 예외는 확인 없이 빠진다 | 내 판단(A 세부) — 예외 추가가 흡수 경로로 남지 않게 |
| D22 | 프로젝트 `.claude/settings.json`·`.claude/settings.local.json` 의 `deniedMcpServers` 는 차단으로 세지 않는다. 관리형 설정과 프로필 `settings.json` 의 차단만 센다 | 사용자 (12-22) — 공식 문서의 평가 단계와 설정 참조는 관리형·사용자 설정(과 `--settings` 플래그)의 차단만 적고, 한 표만 모든 범위라고 적는다. 세었는데 실제로는 안 막히면 켜진 서버를 숨기므로 세지 않는 쪽이 안전하다 |
| D23 | 승인 예외를 담은 홈 설정이 있는데 못 읽으면(문법 오류·권한) 예외를 하나도 적용하지 않고 INFO 로 알린다. 기록 명령은 원본을 못 읽을 때와 같이 거부한다(종료 코드 2) | 알림은 사용자 (12-22), 기록 거부는 내 판단 — 기존 YAML 읽기 함수는 오류를 빈 설정으로 바꿔, 승인한 예외가 이유 없이 사라진 것처럼 보인다. 그 상태로 기록하면 예외의 확인 기록까지 지워진다 |
| D24 | `/mcp` 끔 기록(`disabled_in`)은 저장소로 묶지 않는다(D12 의 예외). `.claude.json` 에 적힌 프로젝트 경로 그대로 적고 경로끼리 비교한다 | 내 제안, 사용자 승인 (12-22) — 저장소로 묶으면 끔 기록이 있는 worktree 를 지웠을 때 다시 켠 것으로 오판한다. 반대로 같은 저장소의 다른 경로에 끔 기록이 남아 있으면 실제로 다시 켠 것을 놓친다. Claude Code 2.1.63 부터는 worktree 가 저장소의 프로젝트 설정을 함께 쓰므로, 주로 옛 버전이 남긴 worktree 항목이 있을 때 생긴다 |

## 4. 접근 방식 (검토한 것)

1. **기록 명령 + 머신 로컬 기준값 파일 — 채택(사용자).** 요구 사항의 "이전 기준값" 을 그대로 구현하고, 실행 스크립트 내용 변경까지 잡는다. doctor 는 읽기 전용으로 남는다. 비용은 파일·시험이 가장 많고, MCP 를 추가할 때마다 기록 명령을 한 번 돌려야 한다는 것이다.
2. **`anvyc.yaml` 허용 목록 — 기각(사용자).** 상태 파일은 없지만, 스크립트 변경을 보려면 해시를 손으로 적어야 하고 "최초 발견/미확인" 구분이 사라진다. MCP 를 추가할 때마다 YAML 을 손으로 고쳐야 한다.
3. **doctor 가 매번 자동 기록 — 기각.** DESIGN §27.5 위반이고, 다시 켜진 상태가 한 번 보고된 뒤 다음 실행에서 기준값에 흡수된다.
4. **편집 순간을 잡는 훅 — 기각.** `/mcp` 토글·다른 도구·사람의 직접 편집을 못 보고, 요구 사항은 doctor 구조 활용이다.
5. **프로필 설정 저장소의 허용 목록 — 기각.** `.claude.json`·Codex·Cursor 등록은 그 저장소가 관리하지 않는 파일이라 목록이 실물과 따로 논다.

## 5. 아키텍처

```
src/anvyc/core/mcp_inventory.py              # 표면별 읽기 → McpEntry 목록 + Vanta 플러그인 사실 + 읽기 실패 목록. 실행·쓰기 없음
src/anvyc/core/mcp_baseline.py               # 기준값 경로·load·save(원자적)·diff·확인된 예외 지문 (D20·D21)
src/anvyc/checks/mcp_registration_drift.py   # 기준값 비교 → CheckResult
src/anvyc/checks/vanta_local_mcp.py          # Vanta 접근 정책 판정 → CheckResult
src/anvyc/core/mcp_exceptions.py             # 홈 설정에서만 예외 읽기·검증 (D13)
src/anvyc/core/doctor.py                     # _REGISTRY 에 2줄 (31 → 33 check)
src/anvyc/cli.py                             # @mcp_app.command("baseline") + 사람 확인 (D19)
```

데이터 흐름: `mcp_inventory.collect()` → (doctor) 두 점검이 같은 결과를 받아 판정 / (CLI) `mcp_baseline.diff()` 로 미리보기 → `--apply` 면 사람 확인이 필요한지 판정하고(D19) 통과하면 `mcp_baseline.save()`. doctor 한 번 실행에서 인벤토리는 한 번만 읽도록 공유한다(모듈 수준 캐시든 컨텍스트 주입이든 방식은 빌더 판단, §13).

### 5.1 인벤토리 항목 (`McpEntry`)

| 필드 | 내용 | 기준값 저장 |
|---|---|---|
| `entry_id` | `"{client}:{profile}:{scope}:{project_key or '-'}:{name}"` — 기준값 비교 키. `project_key` 는 §5.2 "프로젝트 식별자" | 키 |
| `client` | `claude` · `codex` · `cursor` · `claude-desktop` | ○ |
| `profile` | Claude 는 설정 폴더 이름에서 점을 뺀 것(`.claude`→`claude`, `.claude-work`→`claude-work`), Codex 는 홈 폴더 이름(`.codex`→`codex`), Cursor·Desktop 은 `-` | ○ |
| `scope` | Claude `user`·`local`·`project`·`managed`, Codex `user`·`project`, Cursor `user`·`project`, Desktop `user` | ○ |
| `project` | local·project 범위의 프로젝트 식별자(§5.2)와, 그 식별자에 속한 경로 목록(정렬) | ○ |
| `name` | 등록 이름 | ○ |
| `transport` | `stdio`·`http`·`sse`·`unknown` | ○ |
| `command` | stdio 실행 파일 문자열. `^[\w./~@+-]+$` 에 맞을 때만 원문, 아니면 `command_hash`(솔트 해시) | ○ |
| `args_hash` · `n_args` | args 목록의 솔트 해시와 개수 | ○ |
| `args_op_refs` · `args_op_call` | args 중 `op://` 를 포함한 개수, args 문자열에 `op (run\|read\|inject\|item\|signin)` 호출이 있는지 | ○ |
| `env_keys` · `env_op_refs` | env 키 이름(정렬), 값이 `op://` 로 시작하는 개수 | ○ |
| `env_passthrough` | Codex `env_vars` 의 이름(문자열 또는 `name`) | ○ |
| `header_keys` | 원격 헤더 키 이름, Codex `bearer_token_env_var` 의 변수 이름 | ○ |
| `url_host` | 원격 URL 의 호스트만 | ○ |
| `script` | 실행 스크립트의 `{sha256, op_calls}` 또는 `missing`/`unreadable`/없음(§5.3) | ○ |
| `op_dependent` | `command` 이름이 `op`, 또는 `env_op_refs`·`args_op_refs`>0, 또는 `args_op_call`, 또는 `script.op_calls`>0 | ○ |
| `vanta_related` | 이름·command·args·env 키 이름·`url_host` 중 하나에 `vanta` 가 단어로 있음 — 대소문자 무시, 앞뒤가 영문자가 아님(`(?<![a-z])vanta(?![a-z])`). `VANTA_REGION`·`start-vanta-mcp.sh`·`api.vanta.com` 은 일치, `vantage`·`advantage` 는 불일치(D16) | ○ |
| `state` · `blocked_by` · `disabled_in` | 실효 상태(§5.4). `blocked_by` 는 맞은 사유 전부(정렬, D14). `disabled_in` 은 `/mcp` 끔 기록이 있는 프로젝트 경로 목록(정렬, D24) | ○ |
| `launch_fps` | 실행 정보 지문(`command`/`command_hash`·`args_hash`·`transport`·`url_host`·`script`)의 집합. 같은 저장소의 worktree 마다 `.mcp.json` 이 다를 수 있어 집합으로 둔다 | ○ |
| `source` | 등록을 읽은 파일 경로 | ○ |

args·env 값은 메모리에서 판정(`op` 의존·`vanta` 여부·해시)에만 쓰고 저장·출력하지 않는다.

**Vanta 플러그인 사실** (`PluginFact`): `client=claude`, `profile`, `plugin_id`(예: `vanta@claude-plugins-official`), `enabled`, `source`. `enabledPlugins` 키 중 `vanta@` 로 시작하는 것만 모은다. 기준값에는 넣지 않는다(§5.7 은 기준값 없이 판정).

### 5.2 표면별 읽기 규칙

**Claude Code** — 프로필은 `~/.claude*` 중 `settings.json` 이 있는 폴더다(`discover_claude_settings` 와 같은 규칙).

- `.claude.json` 위치: `.claude` 프로필은 `~/.claude.json`, 나머지는 `<폴더>/.claude.json`(실측).
- **user**: `.claude.json` 최상위 `mcpServers`.
- **local**: `.claude.json` 의 `projects[<경로>].mcpServers`(문서: local 범위는 `~/.claude.json` 의 프로젝트 경로 아래 저장).
- **project**: `.claude.json` 의 `projects` 키 중 디스크에 있는 폴더의 `<경로>/.mcp.json` `mcpServers`. 승인 상태가 프로필마다 다르므로 같은 `.mcp.json` 이라도 프로필별 항목을 만든다.
- **managed**: 관리형 폴더(macOS `/Library/Application Support/ClaudeCode/`, Linux `/etc/claude-code/`)의 `managed-mcp.json` 과, 관리형 설정의 `managedMcpServers`.
- **관리형 설정**: `managed-settings.json` 을 먼저 읽고 `managed-settings.d/*.json` 을 파일 이름 순서로 합친다. 숨김 파일과 `.json` 이 아닌 파일은 무시한다. 합치는 규칙은 공식 문서(managed-settings)를 따른다. 목록은 이어 붙여 중복을 없애고, 중첩 블록은 키별로 합치고, 그 밖의 값은 뒤 파일이 대신한다.
- **차단 목록**: `deniedMcpServers` 는 관리형 설정과 프로필 `settings.json` 에서만 모은다. 프로젝트 `.claude/settings.json`·`.claude/settings.local.json` 의 차단은 세지 않는다(D22).
- **허용 목록**: `allowedMcpServers` 는 관리형 설정·프로필 `settings.json`·프로젝트 설정을 모두 합친다(문서: "Allowlist entries from every settings scope combine"). 프로젝트 설정의 목록은 그 프로젝트의 local·project 항목 판정에만 쓴다.
- **프로젝트별 끔**: `.claude.json` 의 `projects[<경로>].disabledMcpServers`(문서: `/mcp` 토글 기록, user·plugin·claude.ai 이름). `enabledMcpServers` 는 기본 꺼짐 내장 서버용이라 무시한다. Claude Code 2.1.63 부터 같은 저장소의 worktree 는 프로젝트 설정을 함께 쓴다(변경 이력). 그래서 worktree 경로의 항목은 주로 옛 버전이 남긴 것이지만, 있으면 경로마다 따로 읽는다(D24).
- **`.mcp.json` 승인**: `enabledMcpjsonServers`·`disabledMcpjsonServers`·`enableAllProjectMcpServers` 를 프로필 `settings.json`, 프로젝트 `.claude/settings.json`·`.claude/settings.local.json`, 그리고 `.claude.json` 의 `projects[<경로>]` 안 같은 이름 키(실측된 옛 저장 위치)에서 모두 읽는다. 거절이 승인보다 우선한다(문서).
- **Vanta 플러그인**: 프로필 `settings.json`·관리형 설정·알려진 프로젝트 `.claude/settings*.json` 의 `enabledPlugins`.

**Codex** — 홈은 `~/.codex` 와 `~/.codex-*` 중 `config.toml` 이 있는 폴더, 그리고 `CODEX_HOME` 이 가리키는 폴더다(실측 3곳).

- **user**: `config.toml` 의 `[mcp_servers.<name>]` — `command`·`args`·`env`·`env_vars`·`cwd`·`url`·`bearer_token_env_var`·`enabled`(문서·실측).
- **project**: 같은 `config.toml` 의 `[projects."<경로>"]` 중 `trust_level = "trusted"` 인 경로의 `<경로>/.codex/config.toml` `[mcp_servers]`(문서: 신뢰한 프로젝트의 설정만 합쳐진다).
- 상태: `enabled = false` 면 `disabled`(`blocked_by: enabled=false`), 아니면 `active`.

**Cursor** — `~/.cursor/mcp.json`(user)과 알려진 프로젝트의 `<경로>/.cursor/mcp.json`(project). 상태는 늘 `unknown`(켜고 끄기가 파일에 없다).

**Claude Desktop** — `~/Library/Application Support/Claude/claude_desktop_config.json` 의 `mcpServers`. 상태 `unknown`.

**알려진 프로젝트** = 모든 Claude 프로필 `.claude.json` 의 `projects` 키 ∪ Codex 신뢰 프로젝트, 그중 디스크에 있는 폴더.

- **건너뛰는 경로(D17)**: 홈 밖 경로, 그리고 `~/Desktop`·`~/Documents`·`~/Downloads`·`~/Library/Mobile Documents`·`/Volumes/` 아래 경로는 stat·읽기를 하지 않는다. 이 판정은 문자열로만 한다. local 범위 등록은 `.claude.json` 안에 있으므로 이런 경로라도 목록에는 들어간다(프로젝트 폴더를 열지 않음). 건너뛴 경로는 기록 명령 미리보기에만 보인다.
- **프로젝트 식별자(D12)**: 경로가 git 저장소 안이면 공통 git 폴더의 실제 경로를 식별자로 쓴다. 파일만 읽어 계산하고 git 은 실행하지 않는다. 경로의 `.git` 이 폴더면 그 폴더가 공통 폴더다. 파일이면(linked worktree) `gitdir: <X>` 를 읽고, `<X>/commondir` 의 상대경로를 `<X>` 기준으로 풀어 공통 폴더를 얻는다. 둘 다 아니면 경로 자체가 식별자다. 판정이 안 되면(파일 깨짐·권한) 경로 자체를 쓴다.
- 같은 식별자에 속한 여러 경로의 항목은 이름별로 하나로 합친다. 상태는 가장 켜진 쪽(§5.4 순위 최대)으로 하고, `launch_fps` 는 경로별 지문의 합집합으로 한다. 경로가 생기거나 사라지는 것 자체는 변화가 아니다.

### 5.3 실행 스크립트

- `command` 가 절대경로나 `~` 경로이고 일반 파일이면 그 파일을 실행 스크립트로 본다.
- `command` 이름이 인터프리터(`bash`·`sh`·`zsh`·`python`·`python3`·`node` — 목록은 빌더가 다듬는다)이고 `args[0]` 가 절대경로나 `~` 경로인 파일이면 그 파일을 본다.
- 1 MiB 이하이고 앞 4 KiB 에 NUL 이 없으면 텍스트로 보고 `sha256` 과 `op` 호출 수(`op (read|run|inject|item|signin|whoami)` 패턴)를 센다. 크거나 바이너리면 `sha256` 만, 없으면 `missing`, 권한이 없으면 `unreadable`.
- 심볼릭 링크는 대상 내용을 해시한다(경로 문자열은 등록 원문 그대로).

### 5.4 실효 상태 (`state`)

순위: 꺼짐 계열(`blocked`·`disabled`·`rejected`) < 대기 계열(`pending`·`unknown`) < `active`. "켜짐 방향 변화" 는 이 순위가 오르는 것이다.

`unreadable`(D11)은 순위 밖의 "판정 보류" 다. 상태를 정하는 파일을 한 번 다시 읽어도 못 읽었을 때 쓴다. 그 파일이 정하는 범위는 다음과 같다.

| 못 읽은 파일 | `unreadable` 이 되는 항목 |
|---|---|
| 관리형 설정(`managed-settings.json`·`managed-settings.d/*.json` 중 하나라도) | 모든 Claude 프로필의 모든 항목 |
| 프로필 `settings.json` | 그 프로필의 모든 항목 |
| 프로젝트 `.claude/settings.json`·`.claude/settings.local.json` | 그 프로젝트의 local·project 항목. user 항목은 영향이 없다(`disabled_in` 은 `.claude.json` 의 끔 기록만 본다, D22) |
| `.mcp.json` | 그 파일의 project 항목(목록 자체를 알 수 없으면 "원본 읽기 실패") |
| `.claude.json`·`managed-mcp.json`·Codex `config.toml`·Cursor·Desktop 설정 | 그 파일의 등록 자체를 알 수 없음 → "원본 읽기 실패" |

**Claude** — 위에서부터 처음 맞는 것:

1. 합친 차단 목록에 맞으면 `blocked`. 맞은 사유를 모두 `blocked_by` 에 적는다(`deny:name`·`deny:command`·`deny:url`, 허용 목록에서 빠지면 `allowlist`). `serverName` 은 이름 완전 일치, `serverCommand` 는 `[command, *args]` 완전 일치(문자열 그대로), `serverUrl` 은 `*` 와일드카드 패턴.
2. 합친 허용 목록이 있고 맞지 않으면 `blocked`(`allowlist`). 문서 규칙을 따른다: 목록에 `serverCommand` 항목이 하나라도 있으면 stdio 는 `serverCommand` 로만, `serverUrl` 항목이 하나라도 있으면 원격은 `serverUrl` 로만 통과한다. 빈 목록은 전부 막는다. 차단이 허용보다 우선한다.
3. project 범위는 `disabledMcpjsonServers` 에 있으면 `rejected`, `enabledMcpjsonServers` 에 있거나 `enableAllProjectMcpServers: true` 면 `active`, 아니면 `pending`.
4. local 범위는 자기 프로젝트의 `disabledMcpServers` 에 있으면 `disabled`.
5. 그 밖은 `active`. user 범위는 `disabledMcpServers` 에 이름이 있는 프로젝트의 경로를 `disabled_in` 에 정렬해 적는다(저장소로 묶지 않음, D24). 상태는 `active` 로 둔다 — 다른 프로젝트(새 프로젝트 포함)에서는 켜지기 때문이다.

**Codex**·**Cursor**·**Desktop** 은 §5.2 의 규칙.

### 5.5 기준값 파일

```json
{
  "schema": 1,
  "created_at": "2026-12-15T08:40:00Z",
  "updated_at": "2026-12-15T08:40:00Z",
  "anvyc_version": "x.y.z",
  "hostname": "<호스트 이름>",
  "salt": "<32바이트 hex>",
  "entries": { "<entry_id>": { "...": "§5.1 의 저장 필드" } },
  "confirmed_exceptions": ["<예외 지문 sha256>"]
}
```

- **저장 금지**: env 값, args 원문, 헤더 값, URL 경로·쿼리, `op://` 참조 원문, `command` 원문이 §5.1 패턴에 안 맞을 때의 원문.
- **쓰기**: 같은 폴더의 임시 파일에 쓰고 `os.replace`(`mcp_setup` 의 원자적 쓰기 패턴). 파일 0600, 폴더 0700. 기존 파일은 `mcp-baseline.json.prev` 로 한 세대 보존한다.
- **솔트**: 첫 기록 때 `secrets.token_hex(32)` 로 만들고 이후 유지한다. 현재 인벤토리의 해시는 기준값의 솔트로 계산해 비교한다.
- **못 읽으면 빈 기준값(D20)**: 아래 세 경우 모두 빈 기준값과 비교하고, 현재 항목을 "최초 발견(미확인)" 으로 판정한다(§5.6). 확인된 예외도 없는 것으로 본다(D21).
  - **처음부터 없음**(기준값·`.prev` 모두 없음): 위 판정만 한다.
  - **있었는데 사라짐**(기준값은 없고 `.prev` 는 있음): 위 판정에 WARNING 1건("기준값 사라짐 — 사용자가 확인 후 다시 기록")을 더한다.
  - **읽기 실패**(JSON 깨짐·이 버전이 모르는 `schema`·권한): 위 판정에 WARNING 1건("기준값 손상")을 더한다. 기록 명령은 덮어쓰기 전에 깨진 파일을 `.prev` 로 옮긴다.
- **지키는 성질**: 기준값을 지우거나 망가뜨려도 경고는 줄지 않는다. 변화를 그대로 둔 채 경고를 없애는 길은 사람 확인(D19)을 거친 기록뿐이다. "사라짐" 경고는 알림일 뿐이고, 흡수를 막는 것은 빈 기준값 비교다. 기준값과 `.prev` 를 함께 지우면 "처음부터 없음" 으로 보이지만 주의 대상 경고는 그대로 남는다.
- **확인된 예외**: `confirmed_exceptions` 는 사람 확인을 거쳐 기록한 예외의 지문 목록이다(§8).
- 기준값 파일을 형식에 맞게 직접 위조하는 것은 막지 못한다(의도적 우회, §15).

### 5.6 판정 — `mcp-registration-drift`

비교 키는 `entry_id`. 한 항목에 변화가 여럿이면 결과 1건에 모두 적고 수준은 가장 높은 것을 쓴다.

| 변화 | 조건 |
|---|---|
| 새 등록 | 현재에만 있음 |
| 최초 발견(미확인) | 기준값을 못 읽어 빈 기준값과 비교할 때의 현재 항목 전부(D20). "새 등록" 과 같은 수준 규칙을 쓰고 이름으로만 구분한다 |
| 사라짐 | 기준값에만 있음 |
| 켜짐 방향 변화 | `state` 순위가 오름. 또는 `disabled_in` 에서 경로가 빠졌는데, 그 경로가 `.claude.json` 의 `projects` 에 아직 있고 그 항목의 `disabledMcpServers` 에서 이름만 빠진 경우(경로끼리 비교, D24). 그 경로의 항목·폴더가 통째로 사라진 것은 정리이지 변화가 아니다. 같은 저장소의 다른 경로가 남아 있어도 마찬가지다 |
| 차단 겹 줄어듦 | `state` 는 여전히 꺼짐 계열인데 `blocked_by` 에서 사유가 빠짐(D14) |
| 실행 정보 변경 | `launch_fps` 에 기준값에 없던 지문이 생김. 지문이 빠지기만 한 것(worktree 삭제 등)은 보고하지 않는다 |
| `op` 의존 추가 | 기준값 `op_dependent=false` → 현재 `true` |
| env·헤더 키 변경 | `env_keys`·`env_passthrough`·`header_keys` 가 다름 |

꺼짐 방향 변화(차단이 추가됨 등)는 doctor 에 보고하지 않는다. 기록 명령 미리보기에만 보인다. 현재 `unreadable` 인 항목은 비교에서 빼고, 못 읽은 파일마다 INFO "미확인" 1건만 낸다(D11).

### 5.7 판정 — `vanta-local-mcp`

대상은 `vanta_related` 항목과 Vanta 플러그인 사실이다. 요구 사항의 "공식 앱과 승인 예외 구분" 은 다음과 같이 대응한다.

- **ChatGPT 공식 Vanta 앱(Codex 의 허용 경로)**: 로컬 등록이 아니라 인벤토리에 나타나지 않는다. 보고하지 않는다.
- **공식 Claude Vanta 플러그인**: Vanta 접근 정책상 접근 경로가 아니고 켜려면 예외 승인이 필요하다. 켜져 있으면 INFO.
- **승인 예외**: 확인 기록된(D21) 예외가 기간 안이면 INFO. 만료됐거나 아직 확인 기록되지 않았으면 예외가 없는 것으로 보고 원래대로 판정한다(D15·D21).
- **로컬 Vanta MCP**: 켜져 있으면 WARNING.

| 상황 | 수준 |
|---|---|
| 로컬(stdio) Vanta 등록, `state` 가 `active`·`pending`·`unknown`, 예외 아님 | WARNING |
| 로컬 Vanta 등록, `blocked`·`disabled`·`rejected` | 보고 안 함(아래 한 겹 행 제외) |
| Claude 로컬 Vanta 등록이 `blocked` 인데 `deny:*` 사유가 1개뿐 | INFO — "차단이 한 겹만 남음"(이름·명령 두 항목을 권함, D14). Codex 는 `enabled = false` 한 가지 수단뿐이라 이 행을 적용하지 않는다 |
| 직접 등록한 원격 Vanta(http·sse), 켜짐, 예외 아님 | INFO — "Vanta 접근 정책: 접근 경로 아님, 켜려면 예외 승인" |
| 공식 플러그인 `vanta@…` 켜짐, 예외 아님 | INFO — 위와 같은 문구 |
| 예외 기간 안 | INFO — "승인 예외(만료 YYYY-MM-DD)" |
| 예외 만료 | 예외가 없는 것으로 보고 위 행대로 판정 + INFO — "예외 만료, 설정에서 정리"(예외 1건당 1줄, 맞는 항목이 없어도). 예외를 안 단 경우보다 나빠지지 않는다(D15) |
| 예외가 아직 확인 기록되지 않음(새로 적음·고침, 또는 기준값을 못 읽음) | 예외가 없는 것으로 보고 위 행대로 판정 + INFO — "예외 미확인: `anvyc mcp baseline` 미리보기 뒤 사용자가 터미널에서 `--apply`"(D21) |
| 예외 항목 형식 오류 | INFO — 그 예외는 적용하지 않음 |
| 홈 설정 밖(작업 폴더 `anvyc.yaml` 등)에 적힌 예외 | INFO — "무시함"(D13) |
| 예외를 담은 홈 설정(`~/.anvyc/anvyc.yaml`·호스트 overlay)이 있는데 못 읽음 | 예외가 없는 것으로 보고 위 행대로 판정 + INFO — "홈 설정을 읽지 못해 예외를 적용하지 않음"(파일 1개당 1줄, D23) |
| Vanta 항목이 `unreadable` 이거나 원본 파일 읽기 실패 | INFO — "미확인"(모름은 위반이 아님, D11) |

제안 문구(`suggestion`)에는 차단을 되돌리는 위치(프로필 `settings.json` 의 `deniedMcpServers`, Codex `enabled = false`)만 적는다. `/mcp` 재연결·재시작·`op` 호출은 권하지 않는다(Vanta 접근 정책의 금지 사항).

## 6. 경고 수준표 (D4)

WARNING 은 `doctor --strict` 를 실패시키고 statusline ⚠️ 를 켜며, anvyx C6 게이트(기본 strict: critical·warning 모두 0 이어야 통과)가 자동 실행을 멈춘다. 그래서 WARNING 은 "사람이 확인하기 전까지 자동 실행을 멈출 이유" 에만 쓴다. CRITICAL 은 쓰지 않는다.

**`mcp-registration-drift`** — "주의 대상" = (`vanta_related` 또는 `op_dependent`) 이면서 현재 `state` 가 꺼짐 계열이 아님.

| 변화 | 주의 대상 | 그 밖 |
|---|---|---|
| 새 등록 | WARNING | INFO |
| 켜짐 방향 변화 | WARNING | INFO |
| 실행 정보 변경 | WARNING | INFO |
| `op` 의존 추가 | WARNING | INFO |
| 차단 겹 줄어듦 | INFO | INFO |
| env·헤더 키 변경 | INFO | INFO |
| 사라짐 | INFO | INFO |
| 최초 발견(기준값을 못 읽음, D20) | WARNING — 항목마다 "최초 발견(미확인)" | INFO 1건으로 묶음 — "기준값 없음: 현재 N건(로컬 M건) 미확인, `anvyc mcp baseline` 으로 확인 후 `--apply`" |
| 기준값이 있었는데 사라짐·읽기 실패 | WARNING 1건 + 위 행 판정 (D20) | WARNING 1건 + 위 행 판정 |
| 원본 설정 파일·상태 파일 읽기 실패 | INFO 파일당 1건 — "미확인" | |

확인 기록된 예외(D10·D21)에 일치하면 WARNING 대신 INFO 다. 만료된 예외의 정리 안내와 확인 안 된 예외의 안내는 예외 1건당 한 번만 낸다. Vanta 항목이나 플러그인에 걸린 예외는 `vanta-local-mcp` 가, 그 밖의 예외는 drift 가 낸다. 홈 설정 밖 예외(D13)와 못 읽은 홈 설정(D23)의 안내는 `vanta-local-mcp` 만 낸다. 같은 Vanta 항목이 두 점검 모두에서 WARNING 이 될 수 있다(drift 는 "바뀌었다", vanta 는 "지금 정책 위반"). 중복을 허용하고 drift 메시지에 `vanta-local-mcp` 도 보라고 적는다.

**첫 머신의 예상 결과**(§1.1 기준, 배포 직후, 기준값 없음): drift INFO 1건(기준값 없음) + vanta INFO 1건(관리자 프로필의 공식 플러그인). `op` 의존 3건이 모두 차단·꺼짐이라 주의 대상인 최초 발견은 0건이다. WARNING 0건이라 anvyx 게이트는 그대로 통과한다. 첫 기록에도 주의 대상과 새 예외가 없어 사람 확인 없이 기록된다(`!` 실행 가능).

## 7. CLI — `anvyc mcp baseline`

```bash
anvyc mcp baseline                  # 미리보기(쓰기 없음): 기준값과의 차이 + 기록될 항목 수
anvyc mcp baseline --apply          # 기록
anvyc mcp baseline --json           # 기계 가독 출력 (미리보기·결과 공통)
anvyc mcp baseline --apply --allow-partial   # 원본 일부를 못 읽어도 기록
```

- 미리보기 표 열: 변화 종류 · `entry_id` · transport · 실행 파일 이름(경로의 마지막 부분) · `op` 의존 · Vanta · 상태(전→후). 기준값이 없으면 모든 항목을 "새로 기록" 으로 보인다. 꺼짐 방향 변화와 새로 확인할 예외·빠질 예외도 여기에는 보인다. 기록할 때 사람 확인이 필요한 줄에는 표시를 단다.
- `--apply` 는 같은 표를 먼저 출력한다. 기록하면 경고가 사라지는 것, 곧 주의 대상 변화(§6 에서 WARNING 인 변화와 최초 발견)나 새로 확인할 예외(D21)가 있으면 표 위에 "다음 항목을 확인된 상태로 기록합니다" 를 강조하고, 사람 확인(D19)을 통과해야만 쓴다. 없으면 확인 없이 쓴다.
- **사람 확인 절차(D19)** — 순서대로 보고, 하나라도 걸리면 쓰지 않고 종료 코드 3 으로 끝낸다.
  1. 표준 입력과 표준 출력이 모두 터미널이 아니면 거부한다(에이전트 Bash 도구·Claude Code 의 `!` 실행·파이프).
  2. 에이전트 실행 표시 env 가 하나라도 있으면 거부한다. 목록은 `CLAUDE_CODE_CHILD_SESSION`(Claude Code 2.1.172 이상이 Bash 도구·훅으로 띄운 프로세스), `CODEX_THREAD_ID`·`CODEX_TOOL_CALL_ID`(Codex 셸 도구), `CODEX_SANDBOX` 다. 메시지에는 걸린 이름만 적고 값은 적지 않는다. `CLAUDECODE` 는 쓰지 않는다. IDE 통합 터미널에도 설정돼 사람이 직접 실행한 것까지 막기 때문이다(Claude Code 문서).
  3. 확인할 목록과 임의 4글자 확인 코드(헷갈리는 글자 제외)를 보여 주고 입력을 받는다. 같으면 기록하고, 다르거나 입력이 끝나면(EOF·Ctrl-C) 거부한다.
- 거부 메시지에는 "사용자가 Claude·Codex 밖의 터미널에서 직접 실행해야 한다. 에이전트는 이 확인을 대신하거나 우회하지 말고 사용자에게 알린다" 를 담는다. 우회 방법은 적지 않는다.
- `--yes`·`--force` 같은 확인 생략 플래그와 생략용 환경변수는 두지 않는다. 시험은 확인 함수를 monkeypatch 한다.
- `--json` 과 `--apply` 를 함께 썼는데 사람 확인이 필요하면 묻지 않고 거부한다(종료 코드 3). 기계 출력에는 사람이 답할 수 없다.
- 원본 설정 파일이나 상태를 정하는 파일을 하나라도 못 읽으면 `--apply` 는 기록하지 않고 종료 코드 2 로 끝난다. 일부만 담긴 기준값이 나중에 "새 등록" 소음을 만들기 때문이다. `--allow-partial` 이면 진행하되, 못 읽은 항목은 기준값의 이전 기록을 그대로 둔다(이전 기록이 없으면 빼고 쓴다). 승인 예외를 담은 홈 설정을 못 읽을 때도 같은 규칙이다(D23). `--allow-partial` 이면 이전 `confirmed_exceptions` 를 그대로 둔다.
- 종료 코드: 0 정상(미리보기 포함), 2 원본·홈 설정 읽기 실패로 기록 거부, 3 사람 확인(D19)을 통과하지 못해 기록 거부, 1 그 밖의 오류.
- 쓰는 파일은 기준값 파일과 `.prev` 뿐이다.
- 기존 `anvyc mcp status`(anvyc 자기 등록 표)는 바꾸지 않는다. anvyc MCP 서버의 read-only 도구에는 기록 명령을 노출하지 않는다(새 점검 2개는 기존 `doctor` 도구 결과에 자동으로 포함된다).

## 8. 승인 예외 설정 (D7)

```yaml
# ~/.anvyc/anvyc.yaml, 또는 머신 전용 ~/.anvyc/anvyc.<hostname>.yaml
doctor:
  mcp_exceptions:
    - client: claude                         # 필수
      profile: claude-work                   # 선택 — 없으면 모든 프로필
      plugin: vanta@claude-plugins-official  # plugin 또는 name 중 하나 필수
      # name: vanta                          # MCP 등록 이름
      # scope: user                          # 선택
      # project: /abs/path                   # 선택
      reason: "예외 사유와 대안이 없는 이유"   # 필수
      approved_on: 2026-12-15                # 필수 (YYYY-MM-DD)
      expires_on: 2027-01-15                 # 필수 (YYYY-MM-DD, 그날 끝까지 유효)
```

- **확인 기록이 있어야 적용한다(D21).** 예외는 적어 두기만 해서는 효력이 없다. `anvyc mcp baseline --apply` 가 사람 확인(D19)을 거쳐 예외의 지문(키를 정렬한 JSON 의 sha256)을 기준값 `confirmed_exceptions` 에 기록해야 적용된다. 내용을 고치면(만료일 연장 포함) 지문이 바뀌어 다시 확인해야 한다. 지운 예외는 다음 기록 때 확인 없이 빠진다. 기준값을 못 읽으면 확인된 예외도 없다(D20).
- 적힌 키가 모두 같을 때만 적용한다. `name` 예외는 MCP 등록에, `plugin` 예외는 플러그인 사실에 적용한다.
- 만료 판정은 로컬 날짜 기준이다. `expires_on` 당일까지 유효하고 다음 날부터 만료다.
- 필수 키가 없거나 날짜 형식이 틀리면 형식 오류다(§5.7 INFO). 기간이 없는 예외는 Vanta 접근 정책의 "기간" 요건을 못 채우므로 형식 오류로 본다.
- **홈 설정에서만 읽는다(D13).** 기존 `load_config` 는 `cwd/anvyc.yaml` → `cwd/.anvyc/anvyc.yaml` → `~/.anvyc/anvyc.yaml` 순으로 처음 찾은 파일 하나만 쓰고(`_candidate_paths`), 호스트 overlay 도 그 파일 폴더에서 찾는다. 그래서 doctor 를 부르는 곳(anvyx 게이트·statusline·장기 실행 MCP 서버)의 작업 폴더에 따라 예외가 사라지거나, 저장소에 든 `anvyc.yaml` 이 예외를 넣을 수 있다. 예외 전용 로더가 `~/.anvyc/anvyc.yaml` 과 같은 폴더의 `anvyc.<hostname>.yaml` 만 읽는다(`_resolve_overlay`·`_deep_merge` 재사용). `DoctorConfig`·`CheckContext` 경로로는 넘기지 않는다.
- **못 읽으면 알린다(D23).** 파일이 없으면 예외가 없는 것이다. 파일이 있는데 읽기·문법 오류가 나거나 최상위가 매핑이 아니면, 두 파일 중 하나만 그래도 예외를 하나도 적용하지 않고 그 파일을 INFO 로 알린다. 기존 `_read_yaml` 은 이런 오류를 빈 설정으로 바꾸므로 쓰지 않는다. 작업 폴더 쪽 파일이 깨진 것은 알리지 않는다(어차피 적용하지 않는다).
- 작업 폴더 쪽 설정 파일에 `doctor.mcp_exceptions` 가 있으면 적용하지 않고 INFO "무시함" 1건을 낸다.
- 검증(필수 키·날짜 형식)은 점검 쪽에서 한다. 형식 오류를 결과로 보여 주기 위해서다.
- 호스트 overlay 는 목록을 통째로 대체한다(`_deep_merge`: list 는 overlay 가 대체). 머신 전용 예외는 overlay 파일 한 곳에만 적는 것을 권한다.

## 9. 에러 처리 / 엣지

- 파일이 없으면 그 표면을 건너뛴다(보고 없음).
- JSON·TOML 이 깨졌으면 drift 는 INFO "읽기 실패(미확인)", vanta 는 그 파일 몫을 INFO "미확인" 으로 낸다. Claude 세션이 `.claude.json` 을 수시로 다시 쓰므로, 디코드 오류면 짧게 한 번 다시 읽는다.
- 승인 예외를 담은 홈 설정 YAML 이 깨졌으면 예외 없이 판정하고 INFO 로 알린다(D23, §8).
- 형식이 이상한 항목(예: `mcpServers` 값이 dict 가 아님)은 그 항목만 건너뛴다.
- 상태를 정하는 파일을 다시 읽어도 못 읽으면 §5.4 표의 범위가 `unreadable` 이 된다(D11).
- 기준값 파일을 못 읽는 것은 설정 파일과 달리 판정 보류(D11)가 아니라 빈 기준값 비교(D20)다. 기준값은 에이전트가 지우거나 망가뜨릴 수 있는 anvyc 자신의 파일이라서, 못 읽을 때 경고가 줄어드는 쪽으로 기울면 안 된다.
- 홈 밖·macOS 보호 폴더 아래 프로젝트는 열지 않는다(D17). doctor 가 OS 권한 확인 창을 부르지 않게 하기 위해서다. 이 판정은 경로 문자열로만 한다.
- worktree 를 만들거나 지워도 결과가 바뀌지 않아야 한다(D12). 프로젝트 식별자를 못 구하면 경로 자체를 쓴다. `/mcp` 끔 기록은 식별자가 아니라 경로로 비교해야 이 성질이 지켜진다(D24).
- 이름 비교는 문자열 그대로, `vanta` 판정만 소문자로 비교한다.
- 시간은 UTC ISO8601 이다.
- 성능 목표: doctor 실행 시간 증가 200ms 이하(`.claude.json` 4개 약 0.9MB 파싱 + 알려진 프로젝트 stat).

## 10. 테스트 (TDD)

가짜 HOME(`monkeypatch.setattr(Path, "home", …)` — `test_session_bridge_check.py` 의 `_home` 패턴)으로 격리한다. 예외 로더는 홈 설정만 읽으므로(D13) 가짜 HOME 이 곧 설정 격리다. 그러려면 홈 경로를 `os.path.expanduser` 가 아니라 `Path.home()` 으로 구해야 한다. 기준값 위치는 `ANVYC_STATE_DIR`, 호스트 overlay 는 기존 `ANVYC_HOSTNAME` 으로 고정한다.

1. **실행 없음**: 인벤토리·두 점검·미리보기·`--apply` 동안 `subprocess.run`·`subprocess.Popen`·`os.system`·`os.exec*`·`os.spawn*` 를 예외로 막아도 통과한다.
2. **설정 불변**: 실행 전후 가짜 HOME 아래 모든 파일의 sha256·mtime 이 같다(`--apply` 의 기준값·`.prev` 만 예외).
3. **비밀 미저장**: env 값·args·헤더 값·URL 경로에 표식 문자열(`SECRET-MARKER-…`, `op://vault/item/field` 형태)을 넣는다. 그 뒤 기준값 파일·doctor `--json`·미리보기 출력·`--json` 출력 어디에도 표식이 없어야 한다.
4. **drift 판정**: 기준값 없음 → 주의 대상이 없으면 INFO 1건, 있으면 항목마다 WARNING "최초 발견"(D20) / 새 등록(일반·`op` 의존·차단 상태) / 켜짐 방향 변화 4경로(차단 항목 삭제, `enabled=false→true`, `disabled_in` 에서 빠짐, `.mcp.json` 거절→승인) / 실행 스크립트 내용 변경 / args 변경 / `op` 의존 추가 / 사라짐 / env 키 변경 / 꺼짐 방향 변화는 보고 없음.
5. **실효 상태**: 차단 name·command·url 와일드카드, 허용 목록 규칙(`serverCommand` 항목이 있으면 이름 일치로 통과 못 함, 빈 목록은 전부 차단), 차단 우선, `.mcp.json` 승인 3키와 거절 우선, Codex `enabled`. 프로젝트 설정의 차단은 세지 않는다(D22). 관리형 설정은 `managed-settings.d/*.json` 까지 합쳐 읽고, 숨김 파일과 `.json` 이 아닌 파일은 무시한다.
6. **Vanta 판정**: 켜진 로컬 → WARNING(기준값 없어도) / 차단 → 보고 없음 / 공식 플러그인 켜짐 → INFO / 직접 등록 원격 → INFO / 확인된 예외 기간 안 → INFO / 만료 → 예외가 없을 때와 같은 수준 + 정리 INFO(D15) / 확인 기록 없는 예외 → 적용 안 함 + INFO(D21) / 형식 오류 → INFO / 다른 프로필은 예외 밖이라 그대로 WARNING / 이름이 vanta 가 아니어도 실행 스크립트 경로·args 에 vanta 가 있으면 대상.
7. **다른 MCP·일반 1Password 보존**: Vanta 가 아닌 `op run` 서버가 기준값에 있으면 결과 0건이다. 기존 `op-references-valid` 의 등록·결과가 그대로다.
8. **기록 명령**: 미리보기는 파일을 만들지 않는다 / `--apply` 는 0600 파일·0700 폴더, `.prev` 보존, 쓰기 중 실패하면 기존 파일 유지 / 원본 읽기 실패 시 종료 코드 2, `--allow-partial` 이면 기록 / 솔트 유지.
9. **등록표 동기**: `test_doctor_check_registry_drift.py` 통과 — DESIGN §27.1.1 표 2줄·헤더 계수(31 → 33), README `환경 진단 (33 check`, DESIGN `✓ N/33 checks clean` 예시.
10. **CLI 통합**(가짜 HOME): `anvyc mcp baseline`·`--apply`·`--json`.
11. **검토 반영 판정**:
    - D11: 프로필 `settings.json` 을 못 읽으면 그 프로필 항목이 `unreadable` 이 되고, Vanta 항목도 WARNING 이 아니라 INFO "미확인" 이다. 한 번 다시 읽어 성공하면 정상 판정이다.
    - D12: `.mcp.json` 이 있는 저장소에 worktree 를 추가·삭제해도 결과가 0건이다. worktree 브랜치의 `.mcp.json` 이 `op` 의존 서버의 명령을 바꾸면 실행 정보 변경(WARNING)이다.
    - D13: 작업 폴더의 `anvyc.yaml` 에 든 예외는 적용되지 않고 INFO "무시함" 이 나온다. 홈 설정의 예외는 작업 폴더와 무관하게 적용된다.
    - D14: 이름·명령 두 겹 중 하나를 지우면 drift INFO + vanta INFO "한 겹" 이다. 둘 다 지우면 WARNING 이다.
    - D15: 공식 플러그인 예외가 만료돼도 WARNING 이 아니라 INFO(원래 수준) + 정리 안내 INFO 다. 로컬 Vanta 예외가 만료되면 WARNING 이다.
    - D16: 이름·args·env 키·호스트에 `vantage`·`advantage` 가 있는 서버는 대상이 아니다. `VANTA_REGION`·`api.vanta.com` 은 대상이다.
    - D17: 보호 폴더·홈 밖 경로에 대해 `os.stat`·`open` 이 호출되지 않는다(monkeypatch 로 확인). 미리보기에는 건너뛴 경로가 보인다.
    - D23: 홈 설정 YAML 이 깨지면 확인된 예외가 있어도 적용되지 않고 INFO 1건이 나온다. `--apply` 는 종료 코드 2 이고 기준값은 그대로다. `--allow-partial` 이면 기록하되 이전 `confirmed_exceptions` 가 남는다.
    - D24: 끔 기록이 있는 worktree 를 지우면, 메인 클론이 남아 있어도 결과가 0건이다. 메인 클론과 worktree 에 모두 끔 기록이 있을 때 메인 클론에서만 다시 켜면 켜짐 방향 변화다. 끔 기록이 없는 worktree 가 새로 생겨도 결과가 0건이다.
12. **사람 확인과 흡수 방지(D18–D21)**:
    - 주의 대상도 새 예외도 없으면 터미널이 아니어도 기록한다(첫 머신의 첫 기록 경로).
    - 주의 대상이 있으면: 표준 입력이 터미널이 아님 → 종료 코드 3 / D19 의 env 이름 각각 → 종료 코드 3 / 코드 틀림·EOF → 종료 코드 3 / 코드 맞음 → 기록. 거부된 경우 기준값·`.prev` 는 바이트 단위로 그대로다.
    - `CLAUDECODE` 만 있는 환경(IDE 통합 터미널)은 거부하지 않는다.
    - `--json --apply` 에 사람 확인이 필요하면 묻지 않고 종료 코드 3 이다. `--yes`·`--force` 는 모르는 옵션으로 거부된다.
    - 확인 기록한 `op` 의존 서버가 있는 상태에서 기준값을 지우면 그 서버가 WARNING "최초 발견" 이 되고, `.prev` 가 있으면 "기준값 사라짐" WARNING 이 더해진다. 기준값·`.prev` 를 모두 지워도 주의 대상 WARNING 은 남는다.
    - 기준값 JSON 을 깨면 WARNING "기준값 손상" + 최초 발견 판정이고, 확인된 예외가 적용되지 않는다.
    - 새 예외나 만료일만 바꾼 예외는 적용되지 않고 INFO "예외 미확인" 이 나오며, 기록에 사람 확인이 필요하다. 예외를 지우는 기록은 확인 없이 된다.

회귀 시험 요구 중 에이전트별 경로 선택·위임 시 제한 유지·업로드 후 미제출 오판·새 worktree 연결과 생성물 반영은 에이전트 규칙·스킬 배포 쪽 시험이라 이 설계 범위 밖이다.

## 11. 문서 / 영향

- README: doctor 계수, 새 점검 2개 설명, `anvyc mcp baseline` 복붙 가능한 사용 예시.
- DESIGN: §27.1.1 표·계수, 새 절(MCP 등록 기준값 — 데이터 모델·판정표·비밀 처리).
- RELEASE_NOTES: Unreleased.
- CONTEXT.md: 저장소에서 제외된 로컬 문서에 결정·진행 기록.
- **anvyx 게이트 영향**: 첫 머신은 등록 3곳이 차단 상태라 배포 직후 WARNING 이 없다(§6 예상 결과). 다른 머신에서 로컬 Vanta 등록이 켜져 있거나 켜진 `op` 의존 서버가 있으면, 배포 직후 대기 중인 anvyx 실행이 게이트에서 막힌다(D20 — 기준값이 없어도 주의 대상인 최초 발견은 WARNING). 막힌 실행은 다시 시도되지 않고 `aborted`(`gate_blocked`)로 끝난다. 프로필 설정 저장소가 모든 머신에서 `anvyx tick` 을 1시간마다 켜 두므로(머신별 덮어쓰기 없음) 사람이 없어도 일어난다. 판정은 의도대로지만, 실행을 잃지 않도록 머신마다 §12.1 순서로 올린다. 급하면 다시 제출하는 실행의 run spec `gate_skip` 에 두 점검 이름을 넣는다(게이트가 `--skip` 으로 넘기고, 그 실행에만 적용된다).

## 12. 배포 / 되돌리기

- 브랜치 `feat/20261215-mcp-registration-baseline`. Draft PR 로 올린다(에이전트 규칙 쪽 변경과는 저장소별로 나눈다). 머지는 사용자 몫이다.
- 머지 후: dev 설치 갱신(`scripts/dev-install.sh`). 장기 실행 중인 anvyc MCP 서버 재시작은 사용자 결정이다.
- 첫 운영: `anvyc mcp baseline`(미리보기) → 사용자 확인 → `anvyc mcp baseline --apply` → `anvyc doctor --only mcp-registration-drift --only vanta-local-mcp`(`--only` 는 반복 옵션이고 쉼표로 나누지 않는다). 첫 머신은 주의 대상이 없어 사람 확인 없이 기록되므로 `!` 실행도 된다. 주의 대상이 있는 머신은 Claude·Codex 밖의 터미널에서 실행한다.
- 되돌리기: 코드는 PR revert. 기준값은 `.prev` 를 제자리로 옮겨 한 세대 복원한다(사용자가 직접 실행). 기능을 걷어낸 뒤에는 기준값 폴더를 지운다(사용자가 직접 실행). 기능이 남아 있는 동안 기준값을 지우면 D20 에 따라 경고가 다시 나온다.

### 12.1 머신별 배포 순서

**순서가 필요한 이유**

- 게이트에서 막힌 anvyx 실행은 다시 시도되지 않고 `aborted`(`gate_blocked`)로 끝난다.
- 프로필 설정 저장소가 모든 머신에서 `anvyx tick` 을 1시간마다 켠다. 대기 실행이 있으면 사람이 없어도 다음 정각에 게이트를 거친다.
- 그 머신 프로필에 Vanta 차단이 아직 없으면 새 Vanta 점검은 곧바로 WARNING 이다(의도된 판정). 켜진 `op` 의존 서버도 기록 전까지 WARNING 이다(D20).

**머신 순서**: 첫 머신(§1.1 실측 머신)에서 먼저 하고, 스케줄러 정각 실행을 하루 지켜본 뒤 두 번째 머신 → 세 번째 머신으로 간다. 기준값은 머신마다 따로 기록한다(D6, `anvyc sync` 대상 아님).

**머신마다**

1. **Vanta 차단 먼저** — 그 머신에 프로필 설정 저장소의 최신 설정(업무·기본 프로필의 Vanta 차단 포함)을 받는다. Vanta 가 켜진 채로 기록하면 정책 위반 상태를 "확인됨" 으로 남기게 되므로 차단이 먼저다. 차단 전에 띄운 세션은 재시작해야 Vanta MCP 가 내려간다(새 점검은 설정만 본다, §2 Non-goals).
2. **대기 실행 확인** — `anvyx run list --status queued`(anvyx 가 없는 머신은 건너뛴다). 대기 실행이 있으면 3–6단계를 스케줄러 정각 직후에 시작해 다음 정각 전에 끝낸다.
3. **anvyc 올리기** — 그 머신의 설치 방식대로 올린다. dev 설치는 `git pull` 뒤 `scripts/dev-install.sh`, Homebrew 는 릴리스 뒤 `brew upgrade anvyc`, 그 밖은 README §5.7 을 따른다. Homebrew 로 설치한 머신은 릴리스 전에 `brew pin anvyc` 로 묶어 두어, 평소 `brew upgrade` 에 섞여 이 순서 밖에서 올라가지 않게 한다(이 단계에서 `brew unpin`).
4. **미리보기**(그 머신의 터미널, Claude·Codex 밖) — `anvyc mcp baseline`. Vanta 행이 켜짐이면 기록하지 말고 1단계를 먼저 바로잡는다. Codex 등록은 그 머신 `config.toml` 의 `enabled = false` 로 사용자가 직접 끈다. 켜진 `op` 의존 서버는 의도한 등록인지 본다.
5. **기록** — `anvyc mcp baseline --apply`. 주의 대상이 있으면 확인 코드를 입력한다.
6. **확인** — `anvyc doctor --only mcp-registration-drift --only vanta-local-mcp` 가 WARNING 0 이어야 한다. 홈 경로가 차단 항목에 적힌 경로와 다른 머신(세 번째 머신)은 명령 차단이 맞지 않는다. 그래서 Vanta 등록이 있으면 INFO "차단이 한 겹만 남음" 이 남는다. 정상이고, 보완은 §14 에 적었다.
7. **마무리** — 열린 세션의 anvyc MCP 서버를 재시작해 MCP `doctor` 도구에 새 점검을 반영한다(사용자 결정).
8. **관측**(다음 정각 뒤) — statusline ⚠️ 없음, OS 권한 창·1Password 승인 창 없음, 대기 실행이 게이트를 통과했는지(`anvyx run list`).

**막혔을 때**: 실행이 `aborted`(`gate_blocked`)로 끝났으면 그 머신에서 4–6단계를 한 뒤 실행을 다시 제출한다. 급하면 다시 제출하는 실행의 run spec `gate_skip` 에 두 점검 이름을 넣는다. 그 실행에만 적용되므로 다음 실행부터는 다시 검사된다.

## 13. 빌더에게 맡기는 것

- 함수·클래스 이름, 모듈 내부 구조, 인벤토리를 doctor 실행 한 번에 한 번만 읽는 공유 방식, rich 표 서식.
- 인터프리터 목록, 텍스트 판정 세부, 디코드 오류 재시도 간격.
- 알려진 프로젝트에 anvyc project roots 를 더할지(판정은 같고 범위만 넓어진다).
- 구현 전 공식 문서 확인: `serverCommand` 비교에서 `~`·상대경로 처리(기본은 문자열 그대로), `serverUrl` 와일드카드의 정확한 일치 규칙. 확인 결과는 구현 계획 P4·P5 에 적었다.
- 결과 메시지 문구. 단 비밀값·`/mcp` 재연결·`op` 호출 권고는 넣지 않고, 거부 메시지에 우회 방법을 넣지 않는다.
- 확인 코드의 글자 집합·길이(기본 4글자, 헷갈리는 글자 제외), 입력을 표준 입력으로 받을지 `/dev/tty` 로 받을지.
- D19 의 에이전트 표시 env 목록: 구현 때 설치된 Claude Code·Codex 버전에서 실제로 설정되는지 보고 다듬는다. 지금 목록은 각 공식 문서·소스 기준이고, 실측한 것은 Claude Code Bash 도구 프로세스의 `CLAUDE_CODE_CHILD_SESSION` 존재뿐이다.
- 구현 뒤 운영 확인: 첫 머신에서 터미널·statusline·anvyc MCP 서버 경로로 doctor 를 실행했을 때 OS 권한 확인 창·1Password 승인 창이 뜨지 않는지 본다. Claude Desktop 설정(`~/Library/Application Support/Claude/`) 읽기가 창을 부르면 그 표면을 뺀다.

## 14. 이 설계 밖의 사용자 결정

- 관리자 프로필의 공식 Vanta 플러그인(`true`, 프로필 설정 저장소 원본): 승인 예외로 둘지(§8 항목 추가) 끌지(설정 저장소 변경)는 따로 정한다. 이 점검은 INFO 로만 보고한다.
- 프로필 설정 저장소의 `serverCommand` 차단을 머신 홈 경로에 맞춰 렌더할지: 지금은 첫 머신의 홈 경로로 적혀 있어, 홈 경로가 다른 머신에서는 이름 차단 한 겹만 작동한다. 이 설계는 그 상태를 INFO "차단이 한 겹만 남음" 으로 알리기만 한다(§12.1 6단계).

## 15. D18 — 에이전트가 경고를 기준값에 흡수시키는 길 (결정: A, 12-16)

**지적(검토자)**: anvyx 가 drift WARNING 으로 멈추면, 원인을 보던 에이전트가 안내문대로 `anvyc mcp baseline --apply` 를 실행하는 것이 가장 자연스러운 다음 행동이다. 기준값 파일 삭제·손상과 `doctor.mcp_exceptions` 추가도 같은 효과를 낸다. 지금 설계에서 이를 막는 장치는 "doctor 는 쓰지 않음" 과 "MCP 도구에 노출 안 함" 둘뿐이다.

**전제(결정 당시)**: `vanta-local-mcp` 는 기준값과 무관하게 판정한다. 그래서 흡수가 일어나도 로컬 Vanta MCP 재활성화는 계속 WARNING 이다. 흡수 위험이 남는 곳은 Vanta 가 아닌 `op` 의존 서버의 새 등록·변경, 그리고 예외 추가다. 예외는 홈 설정 편집이라 D13 으로도 막히지 않는다.

| 선택지 | 내용 | 비용 |
|---|---|---|
| **A. anvyc 안에서 사람 확인 요구 (권장)** | `--apply` 가 주의 대상 변화를 기록하려 하면 터미널(TTY)에서 확인 입력을 받는다. 입력이 없는 실행(에이전트 Bash·`!` 실행)은 거부한다(종료 코드 3). 주의 대상 변화가 없으면 확인 없이 기록한다. 기준값이 있었는데 사라지거나 깨지면 WARNING 이다 | 주의 대상 변화가 있을 때만 Claude 밖 터미널에서 실행해야 한다. 가상 터미널(`script` 등)을 일부러 쓰는 우회는 못 막는다. Codex 셸 도구가 가상 터미널을 열 수 있는지는 미확인이다(→ 결정 뒤 확인: 열 수 있다, 아래) |
| **B. 다른 저장소 후속** | 프로필 설정 저장소의 `permissions.deny` 에 기록 명령·`~/.anvyc/` 편집을 넣고, Vanta 접근 정책 금지 목록에 "기준값 기록·예외 추가는 사용자 승인" 한 줄을 넣는다. anvyc 는 문서만 고친다 | Claude Code 문서상 Bash 규칙은 Claude 가 쓴 명령 문자열만 맞춘다. 경로를 바꾸거나 `sh -c` 로 감싸면 통과하므로 보안 경계가 아니다. Codex 는 별도 장치가 필요하다. 설정 저장소·에이전트 규칙 변경 승인 2건이 추가된다 |
| **C. 위험 수용** | 이 문서에만 기록한다. 기준값이 사라지거나 깨져도 INFO 다 | 일반 `op` 의존 서버의 흡수를 막지 못한다 |

**결정**: A (사용자, 12-16).

**결정 뒤 확인한 것**

- Codex 셸 도구(`exec_command`)는 `tty=true` 로 가상 터미널을 열고 `write_stdin` 으로 입력을 보낼 수 있다(Codex 소스 `unified_exec`). 그래서 터미널 검사만으로는 Codex 가 확인 질문을 읽고 답하는 것을 막지 못한다.
- 에이전트가 띄운 프로세스에는 표시 env 가 있다. Claude Code 는 Bash 도구·훅 프로세스에 `CLAUDE_CODE_CHILD_SESSION=1` 을 넣는다(2.1.172 이상, 공식 문서, 실측으로 존재 확인). `CLAUDECODE=1` 은 IDE 통합 터미널에도 들어가 사람의 실행과 구분하지 못한다. Codex 는 셸 도구 프로세스에 `CODEX_THREAD_ID`·`CODEX_TOOL_CALL_ID` 를 넣는다(Codex 소스).

**A 세부(내 판단)**: D19(터미널 + 에이전트 표시 env 없음 + 임의 코드 입력), D20(못 읽은 기준값은 빈 기준값으로 비교), D21(예외도 확인 기록이 있어야 적용).

**막는 것과 못 막는 것**

- 막는 것: 안내문을 따라 기록 명령을 실행하는 흡수(Claude Code Bash 도구·`!` 실행·Codex 셸 도구·`yes |` 같은 일괄 입력), 기준값 삭제·손상, 예외 추가·만료일 연장.
- 못 막는 것(의도적 우회, 이 설계 범위 밖): 에이전트 표시 env 를 지우고 가상 터미널에서 코드를 읽어 입력하는 스크립트(`expect` 등), 기준값 파일 직접 위조, 화면 조작으로 사람의 터미널에 입력하기.
