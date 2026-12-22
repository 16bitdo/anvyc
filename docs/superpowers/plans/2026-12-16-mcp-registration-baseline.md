# 로컬 MCP 등록 기준값과 Vanta 접근 경로 점검 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** doctor 에 `mcp-registration-drift`(기준값 대비 로컬 MCP 등록 변화)·`vanta-local-mcp`(Vanta 접근 정책 판정, 설계 §1) 점검 2개와, 사람 확인을 거쳐 기준값을 기록하는 `anvyc mcp baseline` 명령을 더한다.

**Architecture:** 파일만 읽는 수집기(`mcp_inventory.collect`)가 클라이언트별 등록을 비밀값 없는 `McpEntry` 로 바꾸고, `mcp_scan.build_scan` 이 머신 로컬 기준값·홈 설정 예외와 묶는다. 두 점검은 `CheckContext.memo` 로 스캔을 한 번만 만들어 공유하고 판정만 한다. 쓰기는 CLI `--apply` 만 하며, 주의 대상 변화·새 예외가 있으면 사람 확인(D19)을 통과해야 쓴다.

**Tech Stack:** Python 3.11+ (stdlib `tomllib`·`hmac`·`secrets`), Typer, Rich, PyYAML, pytest, ruff, mypy(strict)

**Spec:** `docs/superpowers/specs/2026-12-15-mcp-registration-baseline-design.md`. 결정 번호 D1–D24·절 번호 §는 이 문서를 가리킨다.

## Global Constraints

- 읽기 전용: 수집·두 점검·미리보기는 파일을 쓰지 않고 `subprocess.*`·`os.system`·`os.exec*`·`os.spawn*`·`os.posix_spawn*` 를 부르지 않는다(`op`·MCP 서버·`claude mcp list` 포함). 쓰는 곳은 `anvyc mcp baseline --apply` 의 기준값과 `.prev` 뿐이다.
- 저장·출력 금지: env 값, args 원문, 헤더 값, URL 경로·쿼리, `op://` 참조 원문, `^[\w./~@+-]+$` 에 안 맞는 `command` 원문. 이 값들은 메모리에서 판정·해시에만 쓴다.
- 홈은 `Path.home()` 으로만 구한다. `os.path.expanduser`·`Path.expanduser` 는 쓰지 않고, `~/x` 는 `Path.home() / "x"` 로 푼다.
- 프로젝트 경로가 홈 밖이거나 `~/Desktop`·`~/Documents`·`~/Downloads`·`~/Library/Mobile Documents`·`/Volumes/` 아래면 stat·open 하지 않는다(D17). 판정은 경로 구성요소 비교로만 한다.
- Vanta 판정 정규식 `(?<![a-z])vanta(?![a-z])` + `re.IGNORECASE` (D16).
- `op` 호출 패턴: args 는 `op (run|read|inject|item|signin)`, 실행 스크립트는 `op (read|run|inject|item|signin|whoami)`.
- 실행 스크립트: 1 MiB 이하이고 앞 4 KiB 에 NUL 이 없으면 텍스트로 본다(§5.3).
- 기준값: 기본 `~/.config/anvyc/state/mcp-baseline.json`, `ANVYC_STATE_DIR` 로 폴더를 바꾼다. 파일 0600·폴더 0700, `.prev` 한 세대, `"schema": 1`, 솔트 `secrets.token_hex(32)`, 시간은 UTC ISO8601.
- 예외는 `Path.home()/.anvyc/anvyc.yaml` 과 같은 폴더의 `anvyc.<hostname>.yaml` 에서만 읽는다(D13). 파일이 있는데 못 읽으면 예외를 하나도 적용하지 않고 알린다(D23).
- 수준은 `Severity.WARNING`·`Severity.INFO` 만 쓴다(CRITICAL 금지, §6).
- `anvyc mcp baseline` 종료 코드: 0 정상 · 1 그 밖 오류 · 2 원본·홈 설정 읽기 실패로 기록 거부 · 3 사람 확인 실패로 기록 거부.
- 확인 생략 플래그(`--yes`·`--force`)와 생략용 환경변수는 만들지 않는다. 거부 메시지에 우회 방법을 적지 않는다.
- 제안 문구에 `/mcp` 재연결·재시작·`op` 호출 권고를 넣지 않는다(설계 §5.7, Vanta 접근 정책).
- 기존 `op-references-valid`·`anvyc mcp status` 동작은 바꾸지 않는다. anvyc MCP 서버 도구에 기록 명령을 노출하지 않는다.
- 성능: doctor 실행 시간 증가 200ms 이하(§9).
- 코드: ruff `line-length = 100`·`target-version = "py311"`, mypy `strict`, 모듈 docstring 은 한국어, 커밋 메시지는 한국어 conventional(`feat(doctor): …`)로 쓰고 세션 링크·도구 트레일러를 넣지 않는다(공개 저장소). git 은 `git -C <worktree 절대경로> …` 로 대상 저장소를 명시한다.

## Review Focus

1. 서버 이름에 rich 마크업 문자(`[red]x[/red]`)가 있어도 미리보기 표에 글자 그대로 보인다. doctor 출력은 이미 `escape()` 한다(`cli.py:648`). → Task 12 `test_markup_in_server_name_is_literal`
2. YAML 날짜를 따옴표 없이(`2026-12-15` → `datetime.date`) 써도, 따옴표로(`"2026-12-15"`) 써도 같은 예외로 읽고 지문도 같다. → Task 6 `test_yaml_date_forms_share_fingerprint`
3. `~/Documents-old`·`/Users/u2`(홈이 `/Users/u` 일 때) 처럼 앞부분만 같은 경로를 보호 폴더나 홈 안으로 오판하지 않는다. → Task 1 `test_prefix_lookalikes_are_not_protected`
4. `CODEX_HOME` 이 `~/.codex`(또는 그 심볼릭 링크)를 가리켜도 같은 등록이 두 번 잡히지 않는다. → Task 5 `test_codex_home_duplicate_is_read_once`
5. Claude 세션이 쓰는 중이라 `.claude.json` 이 잘린 JSON 으로 두 번 읽히면, 그 프로필의 기준값 항목이 "사라짐" 으로 보고되지 않고 INFO "미확인" 1건만 남는다. → Task 4 `test_truncated_claude_json_is_source_failure` + Task 8 `test_failed_source_hides_removed`

## 계획 단계 판단 (설계에서 빌더에게 맡긴 것 + 공식 문서 확인 반영)

설계 §13 이 빌더에게 맡긴 것을 아래처럼 정했다. 구현자는 바꾸지 말고, 바꿔야 하면 멈추고 알린다.

| # | 판단 | 근거 |
|---|---|---|
| P1 | 수집기를 `mcp_model`·`mcp_facts`·`mcp_policy`·`mcp_projects`·`mcp_inventory` 5개 모듈로 나눈다. 스캔 묶음은 `mcp_scan`, 사람 확인은 `human_confirm` | 한 파일이 600줄을 넘지 않게, 시험 단위와 맞춤 |
| P2 | doctor 한 번에 스캔 한 번: `CheckContext` 에 `memo: dict[str, object]`(repr·compare 제외)를 더하고 `mcp_scan.scan_for_doctor(ctx)` 가 첫 호출 때 채운다 | `run_doctor` 가 실행마다 컨텍스트를 하나 만든다(`doctor.py:144-146`). 장기 실행 MCP 서버에서도 실행 사이에 낡은 값이 남지 않는다 |
| P3 | **프로젝트 `.claude/settings*.json` 의 `deniedMcpServers` 는 차단으로 세지 않는다**(설계 D22). 허용 목록·`.mcp.json` 승인·`enabledPlugins` 는 읽는다 | 공식 문서의 평가 단계와 설정 참조는 관리형·사용자 설정(과 `--settings`)의 차단만 적고, 한 표만 모든 범위라고 적는다. 세었는데 실제로는 안 막히면 켜진 Vanta 를 숨긴다. 사용자 확인 2026-12-22 |
| P4 | `serverCommand` 비교 전에 양쪽의 `${VAR}`·`${VAR:-default}` 를 현재 프로세스 env 로 편다(메모리에서만). `~`·상대경로는 문자열 그대로 | 공식 문서(managed-mcp): 정책 항목과 서버 설정 값이 모두 변수를 편 뒤 비교된다. 정책 쪽은 고정된 환경에서 펴므로(2.1.219 이상), 설정 파일이 넣은 변수를 쓰는 항목은 실제 판정과 다를 수 있다. 문서도 강제하려는 항목에는 변수 없는 값을 권한다 |
| P5 | `serverUrl`: `*` 는 아무 글자열(빈 문자열 포함). 호스트는 대소문자와 끝의 점을 무시하고, 경로는 대소문자를 구분한다. 패턴 호스트에 `*` 가 없으면 기본 포트(http 80·https 443·생략)만, `*` 가 있으면 모든 포트. 패턴에 경로가 없으면 모든 경로. 스킴은 대소문자를 무시하고, 쿼리는 구분한다 | 공식 문서(managed-mcp "How `serverUrl` entries match"). 스킴의 대소문자와 쿼리는 문서에 없어 우리가 정했다(URL 표준에서 스킴은 대소문자를 구분하지 않는다) |
| P6 | 관리형 폴더는 macOS `/Library/Application Support/ClaudeCode/`, Linux `/etc/claude-code/` 다. `managed-mcp.json` 에서 `mcpServers` 를, 관리형 설정에서 `deniedMcpServers`·`allowedMcpServers`·`allowManagedMcpServersOnly`·`managedMcpServers`·`enabledPlugins` 를 읽는다. 관리형 설정은 `managed-settings.json` 다음에 `managed-settings.d/*.json` 을 파일 이름 순서로 합친 것이다(합치는 규칙은 Task 4). `managedMcpServers` 는 이름→설정 매핑만 받는다. 관리형 항목은 `profile="-"`, 관리형 목록으로만 판정하고 허용 목록 검사는 건너뛴다. `allowManagedMcpServersOnly: true` 면 관리형 밖 허용 목록은 무시한다 | 공식 문서(managed-settings·managed-mcp). 문서상 사용자 차단도 관리형 서버를 막지만, 프로필마다 달라 세지 않는다. 켜진 것으로 더 보고하는 쪽이라 안전하다 |
| P7 | 보호 폴더 아래 실행 스크립트는 열지 않는다 → `ScriptInfo(status="skipped")` | D17 취지(OS 권한 창 금지)를 스크립트 경로로 넓힘 |
| P8 | 사람 확인이 필요한지는 예외 적용 전 판정으로 정한다. 예외가 걸린 주의 대상 변화도 기록하려면 확인이 필요하다 | 확인된 예외 뒤에 변화가 기준값에 흡수되면, 예외가 만료돼도 drift 가 다시 경고하지 않는다 |
| P9 | 확인 코드: `secrets.choice` 로 `ACDEFHJKMNPRTUVWXY3479` 에서 4글자. 표준 입력으로 받고 `strip().upper()` 로 비교 | 헷갈리는 글자(0 O 1 I L 2 Z 5 S 8 B 6 G) 제외, 대소문자 실수는 보안과 무관 |
| P10 | RELEASE_NOTES 는 이 PR 에서 고치지 않는다(설계 §11 과 다름). §27.1.1 "추가" 열은 `v0.26.0` | 저장소에 Unreleased 절이 없고 노트는 릴리스 PR 에서 쓴다(최신 v0.25.0 = pyproject) |
| P11 | 같은 프로젝트 식별자로 합칠 때 대표 항목은 "가장 열린 것" — 상태 순위 최대 → `blocked_by` 사유 최소 → 경로 문자열 최소. `launch_fps`·`project_paths`·키 목록은 합집합, `op_dependent`·`vanta_related` 는 OR. `unreadable` 은 꺼짐 계열만 이긴다 | D12 의 "가장 켜진 쪽" 을 동률까지 정함 |
| P12 | 디스크에 없는 프로젝트 경로는 local 등록까지 통째로 뺀다(설계 §5.2 는 local 을 디스크와 무관하게 넣음) | 지워진 worktree 는 `.git` 을 못 읽어 식별자가 경로로 바뀌므로, 남겨 두면 같은 등록이 "새 등록" 으로 다시 보인다(D12). 폴더가 없으면 그 local 등록으로 세션을 열 수 없다 |
| P13 | 알려진 프로젝트에 anvyc project roots 를 더하지 않는다(설계 §13) | 판정은 같고 범위만 넓어진다. 디스크 순회가 200ms 예산을 쓴다 |

## 실행 전 준비

- **작업 폴더**: 이 계획의 명령은 세션의 작업 폴더가 worktree 루트일 때 적힌 그대로 실행한다. 다른 폴더에서 `cd … &&` 를 붙이거나 절대경로로 바꿔 실행하지 않는다. 상대경로 `.venv/bin/pytest` 는 지금 작업 폴더의 클론을 시험하고, 에이전트 실행 환경의 명령 정책이 바꾼 형태를 거부할 수 있다. 서브에이전트가 구현해도 같다.
- **명령 형태**: 시험은 명령 하나에 대상 1개만 준다(시험 파일 하나, 또는 `tests/unit` 에 `-k "낱말 or 낱말"`). 시험 파일이 둘이면 명령도 둘이다. ruff·mypy 는 파일을 고르지 않고 늘 전체를 본다. 이 계획의 "ruff·mypy 오류 0" 은 `.venv/bin/ruff check src tests` 와 `.venv/bin/mypy src tests` 를 각각 실행해 오류가 없다는 뜻이다.
- **시험 코드 조각은 줄인 표기다**: 한 줄에 여러 문장, `f = lambda …`, 변수 이름 `l`, 타입 표기 생략은 지면을 줄이려는 것이다. 그대로 옮기면 ruff(E701·E702·E731·E741)와 mypy strict 에 걸린다. 시험 이름·값·단언은 그대로 두고 풀어 쓴다.
- **사용자에게 넘기는 명령**: 가상환경 만들기, `.venv/bin/anvyc …` 실행, `gh pr create` 는 에이전트 실행 환경이 막을 수 있다. 막히면 우회하지 않고 명령을 사용자에게 넘긴다.
- **가상환경**: worktree 에 `.venv` 가 없으면 가상환경만 만든다(다른 클론의 `.venv` 를 심볼릭 링크로 걸지 않는다 — 그 클론의 코드를 시험하게 된다): `python3.13 -m venv <worktree>/.venv` → `<worktree>/.venv/bin/python -m pip install -e "<worktree>[dev,mcp,tui]"`(extras 는 `scripts/dev-install.sh` 기본값과 같다. `python3.13` 이 PATH 에 없으면 dev-install.sh 처럼 `uv python find 3.13` 이 알려 주는 인터프리터로 만든다). 이미 `.venv` 가 있으면 새로 만들지 않는다. `scripts/dev-install.sh` 는 쓰지 않는다. 이유는 둘이다. 첫째, 4단계가 worktree 의 `scripts/anvyc-wrapper.sh` 가 설치본과 다르면 전역 `~/.local/bin/anvyc` 를 교체한다. 둘째, 7–8단계는 그 전역 wrapper 로 검증하는데, wrapper 는 `ANVYC_VENV` 가 없으면 기본 클론 위치(`~/dev/anvyc/.venv`)의 가상환경을 쓰므로 worktree 설치를 확인하지 못한다. Python 파일을 커밋하려면 pre-commit 의 `.venv/bin/ruff`·`mypy` 훅 때문에 이 가상환경이 먼저 있어야 한다.
- 시험 실행: `env -u FORCE_COLOR .venv/bin/pytest <대상 1개> -q`(실행 환경이 `FORCE_COLOR` 를 강제하면 색 출력에 민감한 기존 시험이 거짓 실패한다). `uv run`·`uv sync` 는 쓰지 않는다(기존 가상환경을 바꿀 수 있다).
- 시험은 가짜 HOME 으로 격리한다. 실제 `~/.claude*`·`~/.codex*`·`/Library/Application Support/ClaudeCode` 를 읽는 시험을 만들지 않는다.

## File Structure

| 파일 | 책임 | Task |
|---|---|---|
| `src/anvyc/core/mcp_model.py` (신규) | `State`·`ScriptInfo`·`LaunchFacts`·`McpEntry`·`PluginFact`·`ReadFailure`·`Inventory`, `make_entry_id`, 직렬화 | 1 |
| `src/anvyc/core/mcp_facts.py` (신규) | 서버 원문 설정 1건 → 비밀 없는 `LaunchFacts`(해시·개수·Vanta·`op`·실행 스크립트) | 1 |
| `src/anvyc/core/mcp_policy.py` (신규) | Claude 차단·허용 목록 일치, `.mcp.json` 승인, 실효 상태 | 2 |
| `src/anvyc/core/mcp_projects.py` (신규) | 보호·홈 밖 경로 판정(D17), 프로젝트 식별자(D12), 경로별 항목 합치기 | 1·3 |
| `src/anvyc/core/mcp_inventory.py` (신규) | `InventoryPaths`, 표면별 읽기(Claude·Codex·Cursor·Desktop), 재시도·읽기 실패, `collect()` | 4·5 |
| `src/anvyc/core/mcp_exceptions.py` (신규) | 홈 설정 예외 로드·검증·지문·만료·일치·읽기 실패(D13·D15·D21·D23) | 6 |
| `src/anvyc/core/mcp_baseline.py` (신규) | 기준값 경로·load·save, 비교(`diff_inventory`), 기록 계획(`plan_update`) | 7·8·12 |
| `src/anvyc/core/mcp_scan.py` (신규) | 기준값+수집+예외 묶음 `McpScan`, doctor 실행당 1회(`scan_for_doctor`) | 9 |
| `src/anvyc/core/human_confirm.py` (신규) | 사람 확인(D19): TTY·에이전트 표시 env·확인 코드, 거부 문구 | 11 |
| `src/anvyc/checks/mcp_registration_drift.py` (신규) | drift 판정 → `CheckResult` | 9 |
| `src/anvyc/checks/vanta_local_mcp.py` (신규) | Vanta 접근 정책 판정 → `CheckResult` | 10 |
| `src/anvyc/checks/base.py` | `CheckContext.memo` 필드 | 9 |
| `src/anvyc/core/doctor.py` | `_REGISTRY` 끝에 2줄(31 → 33) | 9·10 |
| `src/anvyc/cli.py` | `@mcp_app.command("baseline")` | 12 |
| `tests/unit/_mcp_env.py` (신규) | 시험 도우미(가짜 HOME·쓰기 함수·실행 차단·파일 지문·표식 문자열) | 1 |
| `tests/unit/test_mcp_*.py`·`test_vanta_local_mcp_check.py`·`test_human_confirm.py`·`test_cli_mcp_baseline.py` (신규) | 각 Task 의 시험 | 1–12 |
| `DESIGN.md`·`README.md`·`docs/mcp-integration.md` | §27.1.1 표·계수, 새 절, 사용 예시 | 9·10·12·13 |

---

## Task 0: 대외 점검 — 설계·계획 문서 일반화 (완료 2026-12-22)

anvyc 저장소는 공개라 설계·계획 문서의 내부 정보(머신 이름, 개인·업무 프로필 이름, 회사 저장소 경로, 개인 홈 경로, 다른 저장소의 커밋·PR 번호와 파일 경로)가 push 와 함께 공개된다. 구현 커밋이 쌓이기 전, push 전에 정리했다.

- [x] **Step 1:** 저장소 공개 여부 확인 — 공개.
- [x] **Step 2:** 대외 문서 점검 기준으로 두 문서를 점검하고, 결정 내용은 그대로 둔 채 이름만 일반화했다(예: 머신 → "첫 머신·두 번째 머신", 프로필 → "업무 프로필·관리자 프로필", 회사 저장소 경로 → "프로젝트 1곳", 홈 경로 → `~`).
- [x] **Step 3:** 설계·계획 문서를 origin/main 기준 커밋 2개로 다시 만들었다.

구현 때도 같은 기준을 쓴다. 시험 코드에는 처음부터 개인·회사 이름을 쓰지 않는다(프로필 예시 `claude-work`·`claude-team`, 홈 예시 `/Users/u`).

## Task 1: 공통 모델과 등록 사실

**Files:**
- Create: `src/anvyc/core/mcp_model.py`, `src/anvyc/core/mcp_facts.py`, `src/anvyc/core/mcp_projects.py`(경로 판정 두 함수만, 나머지는 Task 3), `tests/unit/_mcp_env.py`
- Test: `tests/unit/test_mcp_facts.py`, `tests/unit/test_mcp_projects.py`(경로 판정 부분)

**Interfaces:**
- Consumes: 없음
- Produces (`mcp_model`):
  - `class State(StrEnum)`: `ACTIVE="active"`, `PENDING="pending"`, `UNKNOWN="unknown"`, `BLOCKED="blocked"`, `DISABLED="disabled"`, `REJECTED="rejected"`, `UNREADABLE="unreadable"`; `OFF_STATES: frozenset[State]` = blocked·disabled·rejected; `def state_rank(s: State) -> int | None` (꺼짐 0, pending·unknown 1, active 2, unreadable `None`)
  - `@dataclass(frozen=True) ScriptInfo(status: str, sha256: str | None = None, op_calls: int | None = None)` — status ∈ `ok`·`missing`·`unreadable`·`skipped`
  - `@dataclass(frozen=True) LaunchFacts(transport: str, command: str | None, command_hash: str | None, args_hash: str, n_args: int, args_op_refs: int, args_op_call: bool, env_keys: tuple[str, ...], env_op_refs: int, env_passthrough: tuple[str, ...], header_keys: tuple[str, ...], url_host: str | None, script: ScriptInfo | None, op_dependent: bool, vanta_related: bool, launch_fp: str)`
  - `@dataclass(frozen=True) McpEntry` — 필드 순서: `entry_id, client, profile, scope, project_key: str | None, project_paths: tuple[str, ...], name`, 이어서 `LaunchFacts` 의 필드(`launch_fp` 제외) 그대로, 이어서 `state: State, blocked_by: tuple[str, ...], disabled_in: tuple[str, ...], launch_fps: tuple[str, ...], source: str`. 메서드 `to_dict() -> dict[str, object]`(entry_id 제외, `project` 는 `{"key", "paths"}` 또는 `None`, `script` 는 dict 또는 `None`), `@classmethod from_dict(entry_id: str, data: Mapping[str, object]) -> McpEntry`(형식 오류면 `ValueError`), `@classmethod from_facts(*, client, profile, scope, project_key, project_path: str | None, name, facts: LaunchFacts, state: State, blocked_by: tuple[str, ...] = (), disabled_in: tuple[str, ...] = (), source: str) -> McpEntry`
  - `def make_entry_id(client: str, profile: str, scope: str, project_key: str | None, name: str) -> str` → `"{client}:{profile}:{scope}:{project_key or '-'}:{name}"`
  - `@dataclass(frozen=True) PluginFact(client: str, profile: str, plugin_id: str, enabled: bool, scope: str, project: str | None, source: str)`
  - `@dataclass(frozen=True) ReadFailure(path: str, role: str, entry_prefixes: tuple[str, ...])` — role ∈ `source`·`state`(수집기), `exceptions`(못 읽은 홈 설정, Task 12 의 기록 계획에서만)
  - `@dataclass(frozen=True) Inventory(entries: tuple[McpEntry, ...], plugins: tuple[PluginFact, ...], failures: tuple[ReadFailure, ...], skipped_paths: tuple[str, ...], claude_project_paths: Mapping[str, frozenset[str]])` — `claude_project_paths` 는 프로필마다 아직 있는 프로젝트 경로 전부(Task 4 가 채우고 Task 8 이 쓴다)
- Produces (`mcp_facts`):
  - `VANTA_RE`, `ARGS_OP_CALL_RE`, `SCRIPT_OP_CALL_RE`, `SIMPLE_COMMAND_RE = re.compile(r"[\w./~@+-]+")`, `INTERPRETERS = frozenset({"bash", "sh", "zsh", "python", "python3", "node"})`
  - `def is_vanta(text: str) -> bool`
  - `def salted_hash(salt: str, value: object) -> str` — `hmac.new(salt.encode(), json.dumps(value, sort_keys=True, ensure_ascii=False).encode(), sha256).hexdigest()`
  - `def server_facts(name: str, raw: Mapping[str, object], *, salt: str, home: Path) -> LaunchFacts | None` — `command`·`url` 둘 다 없거나 `args` 가 list 가 아니거나 `env` 가 dict 가 아니면 `None`
  - `def inspect_script(command: str, args: Sequence[str], home: Path) -> ScriptInfo | None`
  - `def expand_home(path: str, home: Path) -> Path` — `~` 와 `~/x` 만 푼다
- Produces (`mcp_projects`): `def is_protected_path(path: str, home: Path) -> bool`, `def is_skipped_project(path: str, home: Path) -> bool`(홈 밖이거나 보호) — 둘 다 stat 없이 경로 구성요소만 비교
- Produces (`tests/unit/_mcp_env.py`): `PLANTED = "PLANTED-MARKER-9c1e"`, `OP_REF = "op://vault-x/item-y/field-z"`(표식 상수의 이름에 secret·key·token·auth·password·credential 같은 단어를 넣지 않는다 — pre-commit gitleaks 의 `generic-api-key` 규칙이 이름+값 모양으로 잡아 커밋을 거부한다), `fake_home(tmp_path, monkeypatch) -> Path`(HOME env·`Path.home`(classmethod)·`ANVYC_STATE_DIR=<home>/.config/anvyc/state`·`ANVYC_HOSTNAME=testhost` 고정, `CLAUDE_CONFIG_DIR`·`CODEX_HOME`·D19 표시 env 4개 제거), `write_json(path, data) -> Path`, `write_text(path, text) -> Path`, `claude_profile(home, dirname=".claude", *, settings=None, state=None) -> Path`(`.claude` 는 `home/.claude.json`, 그 밖은 `<dir>/.claude.json`), `block_exec(monkeypatch) -> None`, `tree_digest(root, *, exclude: Path | None = None) -> dict[str, tuple[str, int]]`

- [ ] **Step 1: Write the failing tests** (`tests/unit/test_mcp_facts.py`)

```python
@pytest.mark.parametrize(("text", "hit"), [
    ("vanta", True), ("VANTA_REGION", True), ("start-vanta-mcp.sh", True),
    ("api.vanta.com", True), ("my_vanta", True), ("vantage", False), ("advantage", False)])
def test_vanta_word_match(text, hit): assert is_vanta(text) is hit

def test_vanta_related_sources(tmp_path, monkeypatch):
    home = fake_home(tmp_path, monkeypatch)
    f = lambda raw: server_facts("x", raw, salt="s", home=home)
    assert f({"command": "bash", "args": ["/h/.local/bin/start-vanta-mcp.sh"]}).vanta_related
    assert f({"command": "node", "env": {"VANTA_REGION": "v"}}).vanta_related
    assert f({"url": "https://api.vanta.com/mcp"}).vanta_related
    assert not f({"command": "node", "env": {"K": "vanta"}}).vanta_related  # env 값은 보지 않는다

def test_op_dependency_signals(tmp_path, monkeypatch):
    home = fake_home(tmp_path, monkeypatch)
    f = lambda raw: server_facts("x", raw, salt="s", home=home)
    assert f({"command": "op", "args": ["run", "--", "x"]}).op_dependent
    assert f({"command": "node", "env": {"T": OP_REF}}).env_op_refs == 1
    assert f({"command": "sh", "args": ["-c", "op run -- srv"]}).args_op_call
    script = write_text(home / "bin" / "l.sh", "op read a\nop item get b\n")
    facts = f({"command": str(script)})
    assert facts.script == ScriptInfo("ok", hashlib.sha256(script.read_bytes()).hexdigest(), 2)
    assert facts.op_dependent
    assert not f({"command": "node", "args": ["srv.js"]}).op_dependent

def test_command_kept_only_when_simple(tmp_path, monkeypatch):
    home = fake_home(tmp_path, monkeypatch)
    plain = server_facts("x", {"command": "/usr/local/bin/srv"}, salt="s", home=home)
    odd = server_facts("x", {"command": "/opt/My App/srv"}, salt="s", home=home)
    assert (plain.command, plain.command_hash) == ("/usr/local/bin/srv", None)
    assert odd.command is None and len(odd.command_hash) == 64

def test_facts_hold_no_secret(tmp_path, monkeypatch):
    home = fake_home(tmp_path, monkeypatch)
    facts = server_facts("x", {"command": "srv", "args": [PLANTED, OP_REF],
                               "env": {"TOKEN": PLANTED, "REF": OP_REF},
                               "url": f"https://h.example/p/{PLANTED}?q={PLANTED}",
                               "headers": {"Authorization": PLANTED}}, salt="s", home=home)
    dumped = json.dumps(dataclasses.asdict(facts))
    assert PLANTED not in dumped and OP_REF not in dumped and "/p/" not in dumped
    assert "TOKEN" in dumped and "Authorization" in dumped and "h.example" in dumped

def test_args_hash_depends_on_salt(tmp_path, monkeypatch): ...  # 같은 솔트 같은 값, 다른 솔트 다른 값

@pytest.mark.parametrize("case", ["missing", "dangling", "unreadable", "large", "binary", "symlink"])
def test_inspect_script_cases(case, tmp_path, monkeypatch): ...
# missing·dangling → ScriptInfo("missing"); chmod 000 → ("unreadable") (root 면 skip);
# 1 MiB + 1 바이트 텍스트 → op_calls None; 앞 4 KiB 에 b"\0" → op_calls None;
# 심볼릭 링크 → 대상 내용의 sha256

def test_script_paths_resolve_home_and_interpreter(tmp_path, monkeypatch):
    home = fake_home(tmp_path, monkeypatch)
    s = write_text(home / "bin" / "v.sh", "op read x\n")
    assert inspect_script("~/bin/v.sh", [], home).op_calls == 1
    assert inspect_script("bash", ["~/bin/v.sh"], home).op_calls == 1
    assert inspect_script("node", ["srv.js"], home) is None

def test_protected_script_is_not_opened(tmp_path, monkeypatch):  # P7
    home = fake_home(tmp_path, monkeypatch)
    opened = spy_paths(monkeypatch)  # _mcp_env 의 os.stat·os.lstat·builtins.open 기록 도우미
    assert inspect_script(str(home / "Documents" / "l.sh"), [], home) == ScriptInfo("skipped")
    assert not [p for p in opened if "Documents" in p]

@pytest.mark.parametrize(("raw", "transport"), [
    ({"type": "sse", "url": "https://a"}, "sse"), ({"url": "https://a"}, "http"),
    ({"command": "x"}, "stdio"), ({"type": "ws", "url": "https://a"}, "unknown")])
def test_transport(raw, transport, tmp_path, monkeypatch): ...

def test_malformed_raw_returns_none(tmp_path, monkeypatch): ...  # {} · args="x" · env=["A"]

def test_entry_dict_roundtrip(): ...  # from_dict(to_dict()) == 원래, 키 하나 빼면 ValueError
```

`spy_paths(monkeypatch) -> list[str]` 도 `_mcp_env.py` 에 둔다(감싼 뒤 원래 함수를 부른다).

`tests/unit/test_mcp_projects.py`(경로 판정):

```python
@pytest.mark.parametrize(("rel", "skipped"), [
    ("Desktop/r", True), ("Documents", True), ("Downloads/a/b", True),
    ("Library/Mobile Documents/x", True), ("dev/r", False), ("Library/Other", False)])
def test_skip_rules_under_home(rel, skipped):
    home = Path("/Users/u")
    assert is_skipped_project(str(home / rel), home) is skipped

def test_outside_home_and_volumes():
    home = Path("/Users/u")
    assert is_skipped_project("/tmp/r", home) and is_skipped_project("/Volumes/ext/r", home)
    assert is_protected_path("/Volumes/ext/r", home) and not is_protected_path("/tmp/r", home)

def test_prefix_lookalikes_are_not_protected():  # Review Focus 3
    home = Path("/Users/u")
    assert not is_skipped_project("/Users/u/Documents-old/r", home)
    assert not is_skipped_project("/Users/u/Desktop2/r", home)
    assert is_skipped_project("/Users/u2/r", home)  # 홈 밖
```

- [ ] **Step 2: Run** `env -u FORCE_COLOR .venv/bin/pytest tests/unit/test_mcp_facts.py -q`, `env -u FORCE_COLOR .venv/bin/pytest tests/unit/test_mcp_projects.py -q` → 둘 다 FAIL(`ModuleNotFoundError: anvyc.core.mcp_facts`·`anvyc.core.mcp_projects`)
- [ ] **Step 3: Implement** `mcp_model.py`·`mcp_facts.py`. 규칙:
  - transport: `type` 이 `stdio`·`http`·`sse` 면 그것, 다른 문자열이면 `unknown`, 없으면 `command`→`stdio`·`url`→`http`.
  - 헤더 키: `headers`·`http_headers`·`env_http_headers` 의 키 + `bearer_token_env_var` 값(변수 이름). `env_passthrough`: `env_vars` 의 문자열 또는 `{"name": …}` 의 이름.
  - `url_host` = `urlsplit(url).hostname`(소문자). Vanta 판정 대상 = 이름·command 원문·args 각각·env 키·`url_host`.
  - `op_dependent` = command 의 마지막 경로 부분이 `op` 또는 `env_op_refs`·`args_op_refs` > 0 또는 `args_op_call` 또는 `script.op_calls` > 0.
  - `inspect_script`: command 가 절대경로·`~` 경로면 그것, command 이름이 `INTERPRETERS` 이고 `args[0]` 이 절대경로·`~` 경로면 그것, 아니면 `None`. `mcp_projects.is_protected_path` 가 참이면 열지 않고 `ScriptInfo("skipped")`. 1 MiB 초과는 1 MiB 단위로 읽어 sha256 만.
  - `mcp_projects` 경로 판정: `Path(path).parts` 와 `home.parts` 를 비교한다(문자열 접두사 비교 금지). 홈 아래 첫 구성요소가 `Desktop`·`Documents`·`Downloads` 이거나 앞 두 구성요소가 `Library`·`Mobile Documents` 이면 보호, `parts[:2] == ("/", "Volumes")` 도 보호.
  - `launch_fp` = `sha256(json.dumps([command or command_hash, args_hash, transport, url_host, script dict], sort_keys=True))`.
- [ ] **Step 4: Run** 같은 명령 둘 → PASS, ruff·mypy 오류 0
- [ ] **Step 5: Commit** `feat(mcp): 로컬 MCP 등록 사실 모델과 비밀 없는 추출`

## Task 2: Claude 차단·허용·승인 규칙

**Files:**
- Create: `src/anvyc/core/mcp_policy.py`
- Test: `tests/unit/test_mcp_policy.py`

**Interfaces:**
- Consumes: `mcp_model.State`
- Produces:
  - `@dataclass(frozen=True) ServerRef(name: str, transport: str, command_line: tuple[str, ...] | None, url: str | None)` — 판정용 원문. 저장·출력 금지
  - `@dataclass(frozen=True) AccessLists(denied: tuple[Mapping[str, object], ...], allowed: tuple[Mapping[str, object], ...] | None)` — `allowed is None` = 어느 파일에도 키가 없음
  - `def merge_access_lists(*, managed: Mapping[str, object] | None, user: Sequence[Mapping[str, object]], project: Sequence[Mapping[str, object]] = ()) -> AccessLists` — 차단은 관리형·user 설정에서만(P3), 허용은 세 곳 모두(관리형 `allowManagedMcpServersOnly: true` 면 관리형만, P6)
  - `def blocked_reasons(server: ServerRef, lists: AccessLists, *, environ: Mapping[str, str], skip_allowlist: bool = False) -> tuple[str, ...]` — 정렬된 `deny:command`·`deny:name`·`deny:url`·`allowlist`
  - `def url_matches(pattern: str, url: str) -> bool` (P5), `def expand_vars(text: str, environ: Mapping[str, str]) -> str` (P4)
  - `@dataclass(frozen=True) McpjsonApproval(enabled: frozenset[str], disabled: frozenset[str], enable_all: bool)`, `def merge_approvals(*sources: Mapping[str, object]) -> McpjsonApproval`
  - `def claude_state(*, scope: str, name: str, reasons: tuple[str, ...], approval: McpjsonApproval | None = None, project_disabled: frozenset[str] = frozenset()) -> State` — §5.4 Claude 1–5단계

- [ ] **Step 1: Write the failing tests**

```python
STDIO = ServerRef("vanta", "stdio", ("/h/.local/bin/start-vanta-mcp.sh",), None)
ENV = {"HOME": "/h"}

def lists(denied=(), allowed=None): return AccessLists(tuple(denied), None if allowed is None else tuple(allowed))

def test_deny_name_and_command_all_reasons():
    l = lists([{"serverName": "vanta"}, {"serverCommand": ["${HOME}/.local/bin/start-vanta-mcp.sh"]}])
    assert blocked_reasons(STDIO, l, environ=ENV) == ("deny:command", "deny:name")

def test_command_match_is_exact_per_argument():
    l = lists([{"serverCommand": ["/h/.local/bin/start-vanta-mcp.sh", "--x"]}])
    assert blocked_reasons(STDIO, l, environ=ENV) == ()

@pytest.mark.parametrize(("pattern", "url", "hit"), [
    ("https://api.vanta.com/*", "https://api.vanta.com/mcp", True),
    ("https://*.vanta.com", "https://api.vanta.com/x/y", True),
    ("https://api.vanta.com", "https://api.vanta.com:8443/x", False),
    ("https://*.vanta.com", "https://api.vanta.com:8443/x", True),
    ("*://api.vanta.com", "http://api.vanta.com/", True),
    ("https://api.vanta.com/MCP", "https://API.VANTA.COM/MCP", True),
    ("https://api.vanta.com", "https://api.vanta.com./mcp", True),
    ("https://api.vanta.com/MCP", "https://api.vanta.com/mcp", False)])
def test_url_matches(pattern, url, hit): assert url_matches(pattern, url) is hit

def test_allowlist_rules():
    a = ServerRef("a", "stdio", ("x",), None)
    assert blocked_reasons(a, lists(), environ={}) == ()
    assert blocked_reasons(a, lists(allowed=[]), environ={}) == ("allowlist",)
    assert blocked_reasons(a, lists(allowed=[{"serverName": "a"}]), environ={}) == ()
    by_cmd = [{"serverName": "a"}, {"serverCommand": ["y"]}]
    assert blocked_reasons(a, lists(allowed=by_cmd), environ={}) == ("allowlist",)
    remote = ServerRef("r", "http", None, "https://other/x")
    assert blocked_reasons(remote, lists(allowed=[{"serverName": "r"}, {"serverUrl": "https://ok/*"}]),
                           environ={}) == ("allowlist",)
    assert blocked_reasons(a, lists(allowed=[]), environ={}, skip_allowlist=True) == ()

def test_deny_beats_allow():
    l = lists([{"serverName": "vanta"}], [{"serverName": "vanta"}])
    assert blocked_reasons(STDIO, l, environ=ENV) == ("deny:name",)

def test_project_files_add_allow_but_not_deny():  # P3
    proj = {"deniedMcpServers": [{"serverName": "vanta"}], "allowedMcpServers": [{"serverName": "z"}]}
    merged = merge_access_lists(managed=None, user=[{}], project=[proj])
    assert merged.denied == () and merged.allowed == ({"serverName": "z"},)

def test_managed_only_allowlist():  # P6
    managed = {"allowManagedMcpServersOnly": True, "allowedMcpServers": [{"serverName": "m"}]}
    merged = merge_access_lists(managed=managed, user=[{"allowedMcpServers": [{"serverName": "u"}]}])
    assert merged.allowed == ({"serverName": "m"},)

def test_mcpjson_approval_and_states():
    ap = merge_approvals({"enabledMcpjsonServers": ["p"]}, {"disabledMcpjsonServers": ["p"]})
    assert claude_state(scope="project", name="p", reasons=(), approval=ap) is State.REJECTED
    assert claude_state(scope="project", name="q", reasons=(),
                        approval=merge_approvals({"enableAllProjectMcpServers": True})) is State.ACTIVE
    assert claude_state(scope="project", name="q", reasons=(), approval=merge_approvals()) is State.PENDING
    assert claude_state(scope="local", name="l", reasons=(), project_disabled=frozenset({"l"})) is State.DISABLED
    assert claude_state(scope="user", name="u", reasons=("deny:name",)) is State.BLOCKED
    assert claude_state(scope="user", name="u", reasons=()) is State.ACTIVE
```

- [ ] **Step 2: Run** `env -u FORCE_COLOR .venv/bin/pytest tests/unit/test_mcp_policy.py -q` → FAIL(import)
- [ ] **Step 3: Implement** `mcp_policy.py`. 규칙(공식 문서 managed-mcp, P4·P5):
  - 항목은 키 하나짜리 dict(`serverName`·`serverCommand`·`serverUrl`). 모양이 다르면 그 항목만 무시한다.
  - `serverCommand` 는 stdio 에만, `serverUrl` 은 http·sse·unknown 에만 적용한다. 비교 전 양쪽에 `expand_vars`.
  - 허용 목록: `allowed is None` 이면 통과. 목록에 `serverCommand` 가 하나라도 있으면 stdio 는 `serverCommand` 일치로만, `serverUrl` 이 하나라도 있으면 원격은 `serverUrl` 일치로만 통과하고, 그 밖은 `serverName` 일치로 통과한다. 빈 목록은 전부 막는다.
  - `url_matches`: 패턴을 `scheme://host[:port][path…]` 로 나눠 `*` → `.*` 정규식(나머지는 `re.escape`), 스킴·호스트는 `re.IGNORECASE`, 경로·쿼리는 구분. 비교 전에 양쪽 호스트 끝의 점 하나를 뗀다. 경로 없는 패턴은 아무 경로나 맞는다.
- [ ] **Step 4: Run** 같은 명령 → PASS, ruff·mypy 오류 0
- [ ] **Step 5: Commit** `feat(mcp): Claude MCP 차단·허용·승인 판정`

## Task 3: 프로젝트 식별자와 경로별 항목 합치기

**Files:**
- Modify: `src/anvyc/core/mcp_projects.py`
- Test: `tests/unit/test_mcp_projects.py`

**Interfaces:**
- Consumes: `McpEntry`, `State`, `state_rank` (Task 1)
- Produces:
  - `def project_key(path: str, home: Path) -> str` — 건너뛰는 경로면 경로 그대로(stat 없음). `<path>/.git` 이 폴더면 그 실제 경로, 파일이면 `gitdir: <X>`(상대면 `<path>` 기준)의 `<X>/commondir` 를 `<X>` 기준으로 푼 실제 경로(없으면 `<X>` 실제 경로), 실패하면 경로 그대로. git 을 실행하지 않는다
  - `def merge_by_project(entries: Iterable[McpEntry]) -> list[McpEntry]` — `(client, profile, scope, project_key, name)` 로 묶어 P11 규칙으로 하나로 만든다. `project_key is None` 인 항목은 그대로 둔다

- [ ] **Step 1: Write the failing tests** (같은 파일에 추가)

```python
def make_worktree(tmp_path) -> tuple[Path, Path]:
    repo = tmp_path / "home" / "dev" / "repo"; (repo / ".git" / "worktrees" / "wt").mkdir(parents=True)
    (repo / ".git" / "worktrees" / "wt" / "commondir").write_text("../..\n")
    wt = tmp_path / "home" / "worktrees" / "wt"; wt.mkdir(parents=True)
    (wt / ".git").write_text(f"gitdir: {repo / '.git' / 'worktrees' / 'wt'}\n")
    return repo, wt

def test_main_and_linked_worktree_share_key(tmp_path):
    repo, wt = make_worktree(tmp_path)
    home = tmp_path / "home"
    expected = str((repo / ".git").resolve())
    assert project_key(str(repo), home) == expected == project_key(str(wt), home)

def test_key_fallbacks(tmp_path): ...
# .git 없음 → 경로 그대로 / .git 파일에 "gitdir:" 없음 → 경로 그대로 / commondir 없음 → gitdir 실제 경로

def test_skipped_path_is_not_touched(tmp_path, monkeypatch):
    home = fake_home(tmp_path, monkeypatch); seen = spy_paths(monkeypatch)
    p = str(home / "Documents" / "r")
    assert project_key(p, home) == p and not [s for s in seen if "Documents" in s]

def test_merge_takes_most_exposed_member():
    a = entry("p", project_key="K", path="/a", state=State.BLOCKED, blocked_by=("deny:name",), fp="f1")
    b = entry("p", project_key="K", path="/b", state=State.ACTIVE, fp="f2", op_dependent=True)
    (m,) = merge_by_project([a, b])
    assert (m.state, m.project_paths, m.launch_fps, m.op_dependent) == (
        State.ACTIVE, ("/a", "/b"), ("f1", "f2"), True)

def test_merge_unreadable_beats_only_off_states():
    off = entry("p", project_key="K", path="/a", state=State.BLOCKED)
    unr = entry("p", project_key="K", path="/b", state=State.UNREADABLE)
    act = entry("p", project_key="K", path="/c", state=State.ACTIVE)
    assert merge_by_project([off, unr])[0].state is State.UNREADABLE
    assert merge_by_project([off, unr, act])[0].state is State.ACTIVE

def test_merge_tie_prefers_fewest_reasons():
    two = entry("p", project_key="K", path="/a", state=State.BLOCKED, blocked_by=("deny:command", "deny:name"))
    one = entry("p", project_key="K", path="/b", state=State.BLOCKED, blocked_by=("deny:name",))
    assert merge_by_project([two, one])[0].blocked_by == ("deny:name",)
```

`entry(name, **kw) -> McpEntry` 는 `_mcp_env.py` 에 둔다(기본값: claude·profile `claude`·scope `project`·stdio·active, `entry_id` 는 `make_entry_id` 로 계산). `path=` 는 `project_paths=(path,)`, `fp=` 는 `launch_fps=(fp,)` 로 넣고, 나머지 키워드는 같은 이름의 필드로 넣는다. `make_worktree` 도 `_mcp_env.py` 에 둔다(Task 4 시험도 쓴다). 두 경로는 `fake_home` 이 돌려주는 `tmp_path / "home"` 아래에 만든다.

- [ ] **Step 2: Run** `env -u FORCE_COLOR .venv/bin/pytest tests/unit/test_mcp_projects.py -q` → 새 시험 FAIL
- [ ] **Step 3: Implement** `project_key`·`merge_by_project`(P11)
- [ ] **Step 4: Run** → PASS, ruff·mypy 오류 0
- [ ] **Step 5: Commit** `feat(mcp): 프로젝트 식별자(worktree 합침)와 경로별 항목 합치기`

## Task 4: Claude 표면 읽기

**Files:**
- Create: `src/anvyc/core/mcp_inventory.py`
- Test: `tests/unit/test_mcp_inventory_claude.py`

**Interfaces:**
- Consumes: Task 1–3 전부, `anvyc.checks.hook_integrity.discover_claude_settings(home) -> list[Path]`
- Produces:
  - `@dataclass(frozen=True) InventoryPaths(home: Path, managed_dir: Path | None, desktop_config: Path | None, codex_home: Path | None)` + `@classmethod default() -> InventoryPaths`(darwin: `/Library/Application Support/ClaudeCode`, `home/Library/Application Support/Claude/claude_desktop_config.json` · linux: `/etc/claude-code`, `None` · `codex_home` = env `CODEX_HOME`) + `@classmethod for_home(home: Path) -> InventoryPaths`(시험용: `home/"_managed"`, `home/"_desktop.json"`, `None`)
  - `def collect(salt: str, *, paths: InventoryPaths | None = None, environ: Mapping[str, str] | None = None, sleep: Callable[[float], None] = time.sleep, retry_delay: float = 0.05) -> Inventory` — 이 Task 에서는 Claude 만 채운다

읽기 규칙(§5.2·§5.4·P3·P6, 이 Task 에서 고정):

- 프로필 = `discover_claude_settings(paths.home)` 의 부모 폴더, 이름은 앞 점을 뺀 것. 상태 파일은 `.claude` 면 `home/.claude.json`, 그 밖은 `<폴더>/.claude.json`. 상태 파일이 없으면 그 프로필은 등록 0건.
- JSON 읽기는 `_read_json(path)` 한 곳: 없음·성공·실패 3상태. 디코드·OS 오류면 `sleep(retry_delay)` 뒤 한 번 다시 읽는다.
- 관리형 설정: `managed-settings.json` 을 먼저 읽고 `managed-settings.d/` 의 파일을 이름 순서로 합친다(P6). 이름이 `.` 으로 시작하는 파일과 `.json` 이 아닌 파일은 건너뛴다. 목록은 이어 붙여 중복을 없애고, dict 는 키별로 재귀해 합치고, 그 밖의 값은 뒤 파일이 대신한다. `core.config._deep_merge` 는 목록을 뒤 파일 것으로 대체해 앞 파일의 차단을 지우므로 쓰지 않는다.
- 실패 처리: 관리형 설정 파일(`managed-settings.json`·`managed-settings.d/*.json`)이 하나라도 실패 → 모든 Claude 항목 `UNREADABLE` + 실패한 파일마다 `ReadFailure(path, "state", ("claude:",))`. `managed-mcp.json` → `ReadFailure(path, "source", ("claude:-:managed:",))`. 프로필 `settings.json` → 그 프로필 항목 `UNREADABLE` + `("claude:{p}:",)`. `.claude.json` → 그 프로필 등록 없음 + `ReadFailure(path, "source", ("claude:{p}:",))`. 프로젝트 `.claude/settings*.json` → 그 프로젝트 local·project 항목 `UNREADABLE` + `ReadFailure(path, "state", ("claude:{p}:local:{k}:", "claude:{p}:project:{k}:"))`(user 항목은 영향 없음, P3). `.mcp.json` → `ReadFailure(path, "source", ("claude:{p}:project:{k}:",))`.
- `projects` 의 경로마다: 건너뛰는 경로(D17)면 `skipped_paths` 에 넣고 식별자는 경로 그대로, local 등록만 목록에 넣는다(폴더를 열지 않음). 디스크에 없는 경로는 통째로 무시한다(local 등록도 넣지 않음 — worktree 삭제가 "새 등록" 을 만들지 않게, D12). 그 밖은 `project_key` 를 쓰고 `.claude/settings.json`·`.claude/settings.local.json`·`.mcp.json` 을 읽는다.
- 차단·허용 목록: `merge_access_lists(managed=관리형, user=[프로필 settings], project=[그 프로젝트 settings 2개])`. user 항목은 `project=()` 로 판정한다.
- `disabled_in`(user 항목): 디스크에 있거나 건너뛴 프로젝트 중 `disabledMcpServers` 에 이름이 있는 것의 경로(`projects` 의 키 그대로, 정렬). `project_key` 로 묶지 않는다(D24). 프로젝트 차단 목록은 반영하지 않는다(P3).
- `claude_project_paths[프로필]` = 디스크에 있거나 건너뛴 프로젝트 경로 전부. 끔 기록이 없는 경로도 넣는다(다시 켠 경로를 Task 8 이 알아보는 근거).
- `.mcp.json` 승인: `merge_approvals(프로필 settings, 프로젝트 settings 2개, .claude.json 의 projects[경로])`.
- 관리형 서버: `managed-mcp.json` 의 `mcpServers` + 합친 관리형 설정의 `managedMcpServers`(이름→설정 매핑만) → `profile="-"`, scope `managed`, 관리형 목록만, `skip_allowlist=True`.
- 플러그인: 프로필 settings(scope `user`)·관리형(`managed`, profile `-`)·프로젝트 settings(`project`, project=경로)의 `enabledPlugins` 중 키가 소문자로 `vanta@` 로 시작하는 것.
- 경로별 항목을 다 만든 뒤 `merge_by_project` 로 합친다.

- [ ] **Step 1: Write the failing tests**

```python
def test_scopes_user_local_project(tmp_path, monkeypatch):
    home = fake_home(tmp_path, monkeypatch)
    repo = home / "dev" / "repo"; (repo / ".git").mkdir(parents=True)
    write_json(repo / ".mcp.json", {"mcpServers": {"p": {"command": "node"}}})
    claude_profile(home, settings={}, state={"mcpServers": {"u": {"command": "node"}},
        "projects": {str(repo): {"mcpServers": {"l": {"command": "node"}}, "enabledMcpjsonServers": ["p"]}}})
    inv = collect("s", paths=InventoryPaths.for_home(home), sleep=lambda _: None)
    key = str((repo / ".git").resolve())
    assert {e.entry_id: e.state for e in inv.entries} == {
        "claude:claude:user:-:u": State.ACTIVE, f"claude:claude:local:{key}:l": State.ACTIVE,
        f"claude:claude:project:{key}:p": State.ACTIVE}

def test_profile_state_file_locations(tmp_path, monkeypatch): ...
# ".claude-team" 은 <dir>/.claude.json, settings.json 없는 ".claude-x" 는 무시

def test_profile_deny_blocks_with_all_reasons(tmp_path, monkeypatch): ...
# deniedMcpServers 이름·명령 → State.BLOCKED, blocked_by == ("deny:command", "deny:name")

def test_managed_lists_and_servers(tmp_path, monkeypatch): ...
# _managed/managed-settings.json 의 deny 이름 "x" → 모든 프로필에서 blocked
# _managed/managed-mcp.json 의 "m" → entry_id "claude:-:managed:-:m"

def test_managed_drop_ins_are_merged(tmp_path, monkeypatch):  # P6
    home = fake_home(tmp_path, monkeypatch); drop_in = home / "_managed" / "managed-settings.d"
    claude_profile(home, settings={}, state={"mcpServers": {n: {"command": "node"} for n in "abc"}})
    write_json(home / "_managed" / "managed-settings.json", {"deniedMcpServers": [{"serverName": "a"}]})
    write_json(drop_in / "10-x.json", {"deniedMcpServers": [{"serverName": "b"}]})
    write_json(drop_in / ".hidden.json", {"deniedMcpServers": [{"serverName": "c"}]})
    write_text(drop_in / "note.txt", "{")
    inv = collect("s", paths=InventoryPaths.for_home(home), sleep=lambda _: None)
    assert {e.name: e.state for e in inv.entries} == {
        "a": State.BLOCKED, "b": State.BLOCKED, "c": State.ACTIVE}
    write_text(drop_in / "20-y.json", "{")
    inv = collect("s", paths=InventoryPaths.for_home(home), sleep=lambda _: None)
    assert {e.state for e in inv.entries} == {State.UNREADABLE}
    assert inv.failures == (ReadFailure(str(drop_in / "20-y.json"), "state", ("claude:",)),)

def test_disabled_in_comes_from_toggle_only(tmp_path, monkeypatch): ...  # P3
# projects[A].disabledMcpServers=["v"] → disabled_in == (A 경로,), state ACTIVE
# B/.claude/settings.json deniedMcpServers=[{"serverName":"v"}] → B 경로는 들어가지 않음

def test_toggle_is_recorded_per_path(tmp_path, monkeypatch):  # D24
    home = fake_home(tmp_path, monkeypatch); repo, wt = make_worktree(tmp_path)
    claude_profile(home, settings={}, state={"mcpServers": {"v": {"command": "node"}},
        "projects": {str(repo): {}, str(wt): {"disabledMcpServers": ["v"]}}})
    inv = collect("s", paths=InventoryPaths.for_home(home), sleep=lambda _: None)
    assert inv.entries[0].disabled_in == (str(wt),)
    assert inv.claude_project_paths["claude"] == {str(repo), str(wt)}
    shutil.rmtree(wt)
    inv = collect("s", paths=InventoryPaths.for_home(home), sleep=lambda _: None)
    assert inv.entries[0].disabled_in == ()
    assert inv.claude_project_paths["claude"] == {str(repo)}

def test_mcpjson_pending_rejected_active(tmp_path, monkeypatch): ...
# 승인 키 없음 → PENDING / 프로젝트 .claude/settings.local.json disabledMcpjsonServers → REJECTED
# .claude.json projects[경로].enabledMcpjsonServers → ACTIVE (옛 저장 위치)
def test_vanta_plugin_facts(tmp_path, monkeypatch): ...
# enabledPlugins {"vanta@claude-plugins-official": true, "other@x": true} → PluginFact 1건 enabled

def test_settings_retry_then_ok_and_then_unreadable(tmp_path, monkeypatch):  # D11
    home = fake_home(tmp_path, monkeypatch)
    prof = claude_profile(home, settings={}, state={"mcpServers": {"vanta": {"command": "x"}}})
    (prof / "settings.json").write_text("{")
    repair = lambda _: write_json(prof / "settings.json", {})
    assert collect("s", paths=InventoryPaths.for_home(home), sleep=repair).entries[0].state is State.ACTIVE
    (prof / "settings.json").write_text("{")
    inv = collect("s", paths=InventoryPaths.for_home(home), sleep=lambda _: None)
    assert inv.entries[0].state is State.UNREADABLE
    assert inv.failures == (ReadFailure(str(prof / "settings.json"), "state", ("claude:claude:",)),)

def test_truncated_claude_json_is_source_failure(tmp_path, monkeypatch):  # Review Focus 5
    home = fake_home(tmp_path, monkeypatch)
    claude_profile(home, settings={}, state={}); (home / ".claude.json").write_text('{"mcpServers": {')
    inv = collect("s", paths=InventoryPaths.for_home(home), sleep=lambda _: None)
    assert inv.entries == ()
    assert inv.failures == (ReadFailure(str(home / ".claude.json"), "source", ("claude:claude:",)),)

def test_protected_project_is_not_opened(tmp_path, monkeypatch): ...  # D17
# projects 키 home/Documents/r 에 local "l" → entry 있음(project_key == 경로), skipped_paths 에 경로,
# spy_paths 에 "Documents" 가 든 경로 없음

def test_worktrees_merge_into_one_entry(tmp_path, monkeypatch): ...  # D12
# make_worktree 의 repo·wt 가 둘 다 projects 에 있고 같은 .mcp.json 서버 → project 항목 1건, project_paths 2개

def test_missing_project_dir_is_ignored(tmp_path, monkeypatch): ...
```

- [ ] **Step 2: Run** `env -u FORCE_COLOR .venv/bin/pytest tests/unit/test_mcp_inventory_claude.py -q` → FAIL
- [ ] **Step 3: Implement** 위 규칙대로 `mcp_inventory.py`(`InventoryPaths`·`_read_json`·Claude 수집·`collect`)
- [ ] **Step 4: Run** → PASS, ruff·mypy 오류 0
- [ ] **Step 5: Commit** `feat(mcp): Claude MCP 등록 읽기(범위·차단·승인·플러그인·읽기 실패)`

## Task 5: Codex·Cursor·Desktop 읽기와 수집 전체 성질

**Files:**
- Modify: `src/anvyc/core/mcp_inventory.py`
- Test: `tests/unit/test_mcp_inventory_other.py`

**Interfaces:**
- Consumes: Task 4 의 `collect`·`_read_json`
- Produces: `collect()` 가 네 클라이언트를 모두 채운다(시그니처 불변)

읽기 규칙:

- Codex 홈: `paths.home.glob(".codex*")` 중 `config.toml` 이 있는 폴더(정렬) + `paths.codex_home`(있으면). **`Path.resolve()` 가 같은 폴더는 한 번만 읽는다.** 프로필 = 폴더 이름에서 앞 점을 뺀 것. TOML 은 `tomllib`, 실패 처리는 JSON 과 같다(재시도 1회).
- user: `mcp_servers.<name>`. project: `projects."<경로>"` 중 `trust_level == "trusted"` 이고 건너뛰지 않으며 디스크에 있는 경로의 `<경로>/.codex/config.toml` `mcp_servers`. 상태: `enabled` 가 `False` 면 `DISABLED`·`blocked_by=("enabled=false",)`, 아니면 `ACTIVE`. 실패 접두사: `("codex:{p}:",)`, 프로젝트 파일은 `("codex:{p}:project:{k}:",)`.
- Cursor: `home/.cursor/mcp.json`(user) + 알려진 프로젝트(Claude 의 디스크 위 프로젝트 ∪ Codex 신뢰 프로젝트, 건너뛴 경로 제외)의 `<경로>/.cursor/mcp.json`(project). 상태 `UNKNOWN`. 실패 접두사 `("cursor:-:user:",)`·`("cursor:-:project:{k}:",)`.
- Desktop: `paths.desktop_config` 의 `mcpServers` → `"claude-desktop:-:user:-:{name}"`, 상태 `UNKNOWN`, 실패 접두사 `("claude-desktop:",)`.

- [ ] **Step 1: Write the failing tests**

```python
CODEX = '''
[mcp_servers.vanta]
command = "/h/.local/bin/start-vanta-mcp.sh"
enabled = false
[mcp_servers.anvyc]
command = "anvyc"
args = ["mcp", "serve"]
env_vars = ["A", { name = "B" }]
[mcp_servers.remote]
url = "https://r.example/mcp"
bearer_token_env_var = "TOK"
'''

def test_codex_user_project_and_trust(tmp_path, monkeypatch):
    home = fake_home(tmp_path, monkeypatch)
    trusted = home / "dev" / "t"; (trusted / ".codex").mkdir(parents=True)
    (trusted / ".codex" / "config.toml").write_text('[mcp_servers.p]\ncommand = "x"\n')
    untrusted = home / "dev" / "u"; (untrusted / ".codex").mkdir(parents=True)
    (untrusted / ".codex" / "config.toml").write_text('[mcp_servers.q]\ncommand = "x"\n')
    write_text(home / ".codex" / "config.toml", CODEX + f'[projects."{trusted}"]\ntrust_level = "trusted"\n'
               f'[projects."{untrusted}"]\ntrust_level = "untrusted"\n')
    by_id = {e.entry_id: e for e in collect("s", paths=InventoryPaths.for_home(home)).entries}
    v = by_id["codex:codex:user:-:vanta"]
    assert (v.state, v.blocked_by, v.vanta_related) == (State.DISABLED, ("enabled=false",), True)
    assert by_id["codex:codex:user:-:anvyc"].env_passthrough == ("A", "B")
    assert "TOK" in by_id["codex:codex:user:-:remote"].header_keys
    assert f"codex:codex:project:{trusted}:p" in by_id
    assert not [i for i in by_id if i.endswith(":q")]

def test_codex_home_duplicate_is_read_once(tmp_path, monkeypatch):  # Review Focus 4
    home = fake_home(tmp_path, monkeypatch)
    write_text(home / ".codex" / "config.toml", CODEX)
    (home / "codex-link").symlink_to(home / ".codex")
    for target in (home / ".codex", home / "codex-link"):
        paths = dataclasses.replace(InventoryPaths.for_home(home), codex_home=target)
        ids = [e.entry_id for e in collect("s", paths=paths).entries]
        assert len(ids) == len(set(ids)) == 3

def test_cursor_and_desktop_have_unknown_state(tmp_path, monkeypatch): ...
# ~/.cursor/mcp.json "c" → "cursor:-:user:-:c" UNKNOWN / Claude 프로젝트 R 의 .cursor/mcp.json "d"
#   → f"cursor:-:project:{keyR}:d" UNKNOWN / _desktop.json "e" → "claude-desktop:-:user:-:e" UNKNOWN

def test_collect_never_executes(tmp_path, monkeypatch):
    home = full_fixture(tmp_path, monkeypatch)   # _mcp_env: 네 클라이언트 + 프로젝트 + Vanta 차단 상태
    block_exec(monkeypatch)
    assert collect("s", paths=InventoryPaths.for_home(home)).entries

def test_collect_leaves_files_untouched(tmp_path, monkeypatch):
    home = full_fixture(tmp_path, monkeypatch); before = tree_digest(home)
    collect("s", paths=InventoryPaths.for_home(home))
    assert tree_digest(home) == before

def test_collect_output_has_no_secrets(tmp_path, monkeypatch):
    home = full_fixture(tmp_path, monkeypatch)
    inv = collect("s", paths=InventoryPaths.for_home(home))
    text = json.dumps([e.to_dict() for e in inv.entries]) + repr(inv)
    assert PLANTED not in text and OP_REF not in text
```

`full_fixture(tmp_path, monkeypatch) -> Path` 를 `_mcp_env.py` 에 둔다. 설계 §1.1 실측을 줄인 모양으로, 주의 대상(켜진 Vanta·`op` 의존)이 0건이어야 한다.
- 기본·`.claude-team` 프로필: 둘 다 `vanta` user 등록(`<home>/.local/bin/start-vanta-mcp.sh`, 내용 `op read`·`op item get`)을 프로필 settings 의 이름·명령 두 겹으로 차단.
- `PLANTED`·`OP_REF` 를 env 값·args·헤더 값·URL 경로·쿼리에 둔 서버 2개(stdio·http). `op` 의존이라 프로필 settings 의 이름 차단으로 꺼 둔다.
- `~/.codex/config.toml`(`CODEX`).
- Cursor user `mcp.json`, Desktop 설정, `.mcp.json` 이 있는 저장소 1개. 셋 다 Vanta·`op` 와 무관한 일반 서버.

- [ ] **Step 2: Run** `env -u FORCE_COLOR .venv/bin/pytest tests/unit/test_mcp_inventory_other.py -q` → FAIL
- [ ] **Step 3: Implement** 위 규칙
- [ ] **Step 4: Run** → PASS. Task 1–5 시험 전체도 `env -u FORCE_COLOR .venv/bin/pytest tests/unit -q -k "mcp"` → PASS. ruff·mypy 오류 0
- [ ] **Step 5: Commit** `feat(mcp): Codex·Cursor·Claude Desktop MCP 등록 읽기`

## Task 6: 승인 예외

**Files:**
- Create: `src/anvyc/core/mcp_exceptions.py`
- Test: `tests/unit/test_mcp_exceptions.py`

**Interfaces:**
- Consumes: `core.config._resolve_overlay(base) -> Path | None`·`_deep_merge(base, overlay)`, `McpEntry`·`PluginFact`·`Inventory`, `mcp_facts.is_vanta`
- Produces:
  - `@dataclass(frozen=True) McpException(index: int, client: str, profile: str | None, scope: str | None, project: str | None, name: str | None, plugin: str | None, reason: str, approved_on: date, expires_on: date)` + `fingerprint: str`(property) · `is_expired(today: date) -> bool`(`today > expires_on`) · `matches_entry(e: McpEntry) -> bool` · `matches_plugin(f: PluginFact) -> bool` · `describe() -> str`(대상과 만료일, 사유 제외)
  - `@dataclass(frozen=True) ExceptionError(index: int, problem: str, target: str, vanta: bool)`
  - `@dataclass(frozen=True) ExceptionsLoad(valid: tuple[McpException, ...], errors: tuple[ExceptionError, ...], ignored_files: tuple[str, ...], unreadable_files: tuple[str, ...])`
  - `def load_exceptions(*, home: Path | None = None, cwd: Path | None = None) -> ExceptionsLoad`
  - `def applicable_exception(target: McpEntry | PluginFact, load: ExceptionsLoad, *, confirmed: frozenset[str], today: date) -> McpException | None` — 확인됨·미만료·일치하는 첫 예외
  - `def is_vanta_exception(exc: McpException, inv: Inventory) -> bool` — `plugin` 이 있거나, `name` 이 `is_vanta` 이거나, `vanta_related` 항목에 일치

규칙(§8):
- 홈 설정 = `home/.anvyc/anvyc.yaml` + `_resolve_overlay` 결과를 `_deep_merge`(목록은 overlay 가 통째로 대체). `doctor.mcp_exceptions` 가 list 가 아니면 오류 1건.
- 홈 설정을 못 읽는 경우(D23): 파일이 있는데 `OSError`·`yaml.YAMLError`·`UnicodeDecodeError` 가 나거나 최상위가 매핑이 아니면 그 경로를 `unreadable_files` 에 넣는다(빈 파일은 빈 설정). 두 파일 중 하나라도 그러면 `valid`·`errors` 를 비운다. `core.config._read_yaml` 은 오류를 `{}` 로 바꾸므로 쓰지 않고, 이 모듈에 읽기 함수를 둔다. 작업 폴더 쪽 파일을 못 읽는 것은 무시한다.
- 작업 폴더 쪽 = `cwd/anvyc.yaml`·`cwd/.anvyc/anvyc.yaml` 과 각각의 overlay. `resolve()` 가 홈 설정 두 파일과 다르고 `doctor.mcp_exceptions` 가 비어 있지 않으면 `ignored_files` 에 넣는다(D13).
- 검증: mapping 이어야 함 · `client` ∈ `claude`·`codex`·`cursor`·`claude-desktop` · `name`·`plugin` 중 정확히 하나(`plugin` 은 `claude` 만) · `reason` 비지 않은 문자열 · `approved_on`·`expires_on` 은 `datetime.date`(datetime 제외) 또는 `YYYY-MM-DD` 문자열 · `expires_on >= approved_on` · 그 밖의 키는 오류(오타 방지).
- 지문: 값이 있는 필드만 담은 dict(날짜는 `isoformat()`, `index` 제외)를 `json.dumps(sort_keys=True, ensure_ascii=False, separators=(",", ":"))` 한 sha256.
- `matches_entry`: 적힌 키가 모두 같아야 한다. `project` 는 `e.project_key` 또는 `e.project_paths` 중 하나와 같으면 일치.

- [ ] **Step 1: Write the failing tests**

```python
EXC = {"client": "claude", "profile": "claude-work", "plugin": "vanta@claude-plugins-official",
       "reason": "감사 대응", "approved_on": "2026-12-15", "expires_on": "2027-01-15"}

def home_cfg(home, items, name="anvyc.yaml"):
    write_text(home / ".anvyc" / name, yaml.safe_dump({"doctor": {"mcp_exceptions": items}}))

def test_home_only_and_cwd_file_is_ignored(tmp_path, monkeypatch):  # D13
    home = fake_home(tmp_path, monkeypatch); home_cfg(home, [EXC])
    proj = tmp_path / "proj"; write_text(proj / "anvyc.yaml", yaml.safe_dump(
        {"doctor": {"mcp_exceptions": [dict(EXC, profile="claude")]}}))
    load = load_exceptions(home=home, cwd=proj)
    assert [e.profile for e in load.valid] == ["claude-work"]
    assert load.ignored_files == (str(proj / "anvyc.yaml"),)

def test_host_overlay_replaces_list(tmp_path, monkeypatch): ...  # anvyc.testhost.yaml 의 목록만 남음

@pytest.mark.parametrize("name", ["anvyc.yaml", "anvyc.testhost.yaml"])
@pytest.mark.parametrize("text", ["doctor: [", "- a\n"])
def test_unreadable_home_config_drops_exceptions(name, text, tmp_path, monkeypatch):  # D23
    home = fake_home(tmp_path, monkeypatch); home_cfg(home, [EXC])
    assert load_exceptions(home=home, cwd=tmp_path).unreadable_files == ()
    write_text(home / ".anvyc" / name, text)
    load = load_exceptions(home=home, cwd=tmp_path)
    assert (load.valid, load.errors) == ((), ())
    assert load.unreadable_files == (str(home / ".anvyc" / name),)

@pytest.mark.parametrize("bad", [
    {k: v for k, v in EXC.items() if k != "reason"}, dict(EXC, name="vanta"),
    {k: v for k, v in EXC.items() if k != "plugin"}, dict(EXC, expires_on="2027/01/15"),
    dict(EXC, expires_on="2026-12-01"), dict(EXC, expire_on="2027-01-15"), "vanta"])
def test_validation_errors(bad, tmp_path, monkeypatch):
    home = fake_home(tmp_path, monkeypatch); home_cfg(home, [bad])
    load = load_exceptions(home=home, cwd=tmp_path)
    assert load.valid == () and len(load.errors) == 1

def test_yaml_date_forms_share_fingerprint(tmp_path, monkeypatch):  # Review Focus 2
    home = fake_home(tmp_path, monkeypatch)
    write_text(home / ".anvyc" / "anvyc.yaml", "doctor:\n  mcp_exceptions:\n"
        "    - {client: claude, plugin: vanta@x, reason: r, approved_on: 2026-12-15, expires_on: 2027-01-15}\n"
        "    - {client: claude, plugin: vanta@x, reason: r, approved_on: '2026-12-15', expires_on: '2027-01-15'}\n")
    a, b = load_exceptions(home=home, cwd=tmp_path).valid
    assert a.fingerprint == b.fingerprint

def test_fingerprint_changes_when_expiry_extended(): ...
def test_expiry_boundary(): ...  # today == expires_on → 유효, 다음 날 → 만료
def test_matching_keys(): ...    # profile 다르면 불일치, plugin 예외는 PluginFact 에만, project 는 경로·식별자 둘 다
def test_applicable_needs_confirmed_and_unexpired(): ...
def test_vanta_exception_ownership(): ...  # plugin·name vanta·vanta 항목 일치 → True, 일반 서버 → False
```

- [ ] **Step 2: Run** `env -u FORCE_COLOR .venv/bin/pytest tests/unit/test_mcp_exceptions.py -q` → FAIL
- [ ] **Step 3: Implement** 위 규칙
- [ ] **Step 4: Run** → PASS, ruff·mypy 오류 0
- [ ] **Step 5: Commit** `feat(mcp): 홈 설정의 MCP 승인 예외 로드·검증·지문`

## Task 7: 기준값 저장소

**Files:**
- Create: `src/anvyc/core/mcp_baseline.py`
- Test: `tests/unit/test_mcp_baseline_store.py`

**Interfaces:**
- Consumes: `McpEntry.to_dict`·`from_dict`, `anvyc.__version__`, `core.config._hostname_short`
- Produces:
  - `SCHEMA = 1`, `class BaselineStatus(StrEnum)`: `OK="ok"`, `ABSENT="absent"`, `VANISHED="vanished"`, `CORRUPT="corrupt"`
  - `@dataclass(frozen=True) Baseline(salt: str, created_at: str, updated_at: str, anvyc_version: str, hostname: str, entries: Mapping[str, McpEntry], confirmed_exceptions: frozenset[str])` + `to_json() -> dict[str, object]`(§5.5 모양, `confirmed_exceptions` 정렬)
  - `@dataclass(frozen=True) BaselineLoad(status: BaselineStatus, baseline: Baseline | None, path: Path)`
  - `def state_dir() -> Path`(`ANVYC_STATE_DIR` 또는 `Path.home()/.config/anvyc/state`), `def baseline_path() -> Path`, `def prev_path(path: Path) -> Path`(`<이름>.prev`)
  - `def load_baseline(path: Path | None = None) -> BaselineLoad` — 파일 없음: `.prev` 있으면 `VANISHED`, 없으면 `ABSENT`. 읽기·JSON·`schema != 1`·필드 형식 오류·`OSError` 는 `CORRUPT`
  - `def save_baseline(baseline: Baseline, path: Path | None = None) -> None`

`save_baseline` 순서(쓰기 중 실패하면 기존 파일 유지, §5.5):
1. 폴더를 만들고 `chmod 0o700`(상태 폴더만, 상위는 건드리지 않음).
2. 새 내용을 같은 폴더의 `mkstemp` 임시 파일에 쓰고 `fchmod 0o600`, `fsync`.
3. 기존 파일이 있으면(깨진 것 포함) 그 바이트를 또 다른 임시 파일에 써서 `os.replace(→ .prev)`.
4. `os.replace(임시 → 기준값)`, `chmod 0o600`. 어느 단계든 예외면 남은 임시 파일을 지우고 다시 올린다.

- [ ] **Step 1: Write the failing tests**

```python
def test_paths_default_and_env(tmp_path, monkeypatch):
    home = fake_home(tmp_path, monkeypatch)
    assert baseline_path() == home / ".config" / "anvyc" / "state" / "mcp-baseline.json"
    monkeypatch.delenv("ANVYC_STATE_DIR")
    assert baseline_path() == home / ".config" / "anvyc" / "state" / "mcp-baseline.json"

@pytest.mark.parametrize(("setup", "status"), [
    ("none", BaselineStatus.ABSENT), ("prev-only", BaselineStatus.VANISHED),
    ("bad-json", BaselineStatus.CORRUPT), ("schema-2", BaselineStatus.CORRUPT),
    ("bad-entry", BaselineStatus.CORRUPT), ("ok", BaselineStatus.OK)])
def test_load_statuses(setup, status, tmp_path, monkeypatch): ...

def test_save_modes_and_prev_rotation(tmp_path, monkeypatch):
    fake_home(tmp_path, monkeypatch); p = baseline_path()
    save_baseline(sample_baseline(salt="a")); first = p.read_bytes()
    assert stat.S_IMODE(p.stat().st_mode) == 0o600 and stat.S_IMODE(p.parent.stat().st_mode) == 0o700
    assert not prev_path(p).exists()
    save_baseline(sample_baseline(salt="a", updated_at="2026-12-17T00:00:00Z"))
    assert prev_path(p).read_bytes() == first

def test_save_moves_corrupt_file_to_prev(tmp_path, monkeypatch): ...

def test_save_failure_keeps_existing(tmp_path, monkeypatch):
    fake_home(tmp_path, monkeypatch); p = baseline_path(); save_baseline(sample_baseline(salt="a"))
    before = p.read_bytes(); real = os.replace
    def boom(src, dst):
        if Path(dst) == p: raise OSError("disk full")
        return real(src, dst)
    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError): save_baseline(sample_baseline(salt="b"))
    assert p.read_bytes() == before and sorted(x.name for x in p.parent.iterdir()) == [
        "mcp-baseline.json", "mcp-baseline.json.prev"]

def test_saved_file_has_no_secrets(tmp_path, monkeypatch): ...  # full_fixture 수집 결과로 저장 → 파일에 PLANTED·OP_REF 없음
```

`sample_baseline(**kw) -> Baseline` 을 `_mcp_env.py` 에 둔다.

- [ ] **Step 2: Run** `env -u FORCE_COLOR .venv/bin/pytest tests/unit/test_mcp_baseline_store.py -q` → FAIL
- [ ] **Step 3: Implement** 위 순서대로
- [ ] **Step 4: Run** → PASS, ruff·mypy 오류 0
- [ ] **Step 5: Commit** `feat(mcp): 머신 로컬 MCP 기준값 파일 읽기·원자적 기록`

## Task 8: 기준값 비교

**Files:**
- Modify: `src/anvyc/core/mcp_baseline.py`
- Test: `tests/unit/test_mcp_baseline_diff.py`

**Interfaces:**
- Consumes: `Baseline`, `Inventory`, `McpEntry`, `State`·`OFF_STATES`·`state_rank`
- Produces:
  - `class ChangeKind(StrEnum)`: `FIRST_SEEN="first-seen"`, `NEW="new"`, `ENABLED="enabled"`, `LAUNCH_CHANGED="launch-changed"`, `OP_ADDED="op-added"`, `BLOCK_REDUCED="block-reduced"`, `KEYS_CHANGED="keys-changed"`, `REMOVED="removed"`, `DISABLED="disabled"`
  - `CHANGE_LABEL: Mapping[ChangeKind, str]` = 최초 발견(미확인) · 새 등록 · 켜짐 방향 변화 · 실행 정보 변경 · op 의존 추가 · 차단 겹 줄어듦 · env·헤더 키 변경 · 사라짐 · 꺼짐 방향 변화
  - `WARNING_KINDS = frozenset({FIRST_SEEN, NEW, ENABLED, LAUNCH_CHANGED, OP_ADDED})`
  - `def is_attention(e: McpEntry) -> bool` — `(e.vanta_related or e.op_dependent)` 이고 상태가 꺼짐 계열·`UNREADABLE` 이 아님
  - `@dataclass(frozen=True) EntryChange(entry_id: str, kinds: tuple[ChangeKind, ...], before: McpEntry | None, after: McpEntry | None)` + property `attention: bool`(`after` 가 주의 대상이고 `kinds` 가 `WARNING_KINDS` 와 겹침)
  - `@dataclass(frozen=True) InventoryDiff(changes: tuple[EntryChange, ...], first_seen: bool)` — `entry_id` 순 정렬
  - `def diff_inventory(baseline: Baseline | None, inv: Inventory) -> InventoryDiff`

비교 규칙(§5.6, 설계 그대로):
- 비교 대상 = 현재 항목 중 `UNREADABLE` 이 아닌 것. `baseline is None` 이면 전부 `FIRST_SEEN`, `first_seen=True`.
- `REMOVED` 는 기준값에만 있고, 현재 `UNREADABLE` 항목 id 도 아니고, 어느 `ReadFailure.entry_prefixes` 로도 시작하지 않는 것.
- `ENABLED` = 상태 순위 오름, 또는 `before.disabled_in − after.disabled_in` 중 `inv.claude_project_paths` 의 그 프로필 경로에 있는 것이 하나라도 있음. 경로끼리 비교하고 저장소로 묶지 않는다(D24).
- `DISABLED` = 상태 순위 내림 또는 `disabled_in` 에 경로가 늘어남(미리보기 전용).
- `BLOCK_REDUCED` = 전후 모두 꺼짐 계열이고 `blocked_by` 에서 사유가 빠짐. `LAUNCH_CHANGED` = `launch_fps` 에 새 지문. `OP_ADDED` = `op_dependent` False→True. `KEYS_CHANGED` = `env_keys`·`env_passthrough`·`header_keys` 중 하나가 다름.

- [ ] **Step 1: Write the failing tests**

```python
def test_no_baseline_marks_first_seen():
    inv = inventory(entry("op-srv", op_dependent=True), entry("plain"),
                    entry("v", vanta_related=True, state=State.BLOCKED, blocked_by=("deny:name",)))
    d = diff_inventory(None, inv)
    assert d.first_seen and {c.kinds for c in d.changes} == {(ChangeKind.FIRST_SEEN,)}
    assert [c.after.name for c in d.changes if c.attention] == ["op-srv"]

def test_new_entry_attention_rules(): ...
# 새 op 의존 active → attention / 새 일반 → 아님 / 새 op 의존 blocked → 아님

def test_enabled_four_paths(): ...
# blocked→active(차단 삭제) · codex disabled→active · disabled_in 에서 아직 있는 경로가 빠짐 · rejected→active

@pytest.mark.parametrize(("before", "after", "known", "kinds"), [
    (("/r", "/wt"), ("/wt",), {"/r", "/wt"}, [(ChangeKind.ENABLED,)]),  # 메인 클론에서만 다시 켬
    (("/wt",), (), {"/r"}, []),                                        # worktree 삭제, 메인 클론은 남음
    (("/r",), ("/r",), {"/r", "/wt"}, []),                             # 끔 기록 없는 worktree 가 생김
])
def test_disabled_in_is_compared_per_path(before, after, known, kinds):  # D24
    base = baseline_of(entry("u", scope="user", disabled_in=before))
    inv = inventory(entry("u", scope="user", disabled_in=after),
                    claude_project_paths={"claude": frozenset(known)})
    assert [c.kinds for c in diff_inventory(base, inv).changes] == kinds

def test_launch_change_only_on_new_fingerprint(): ...
def test_op_added_keys_changed_removed_block_reduced(): ...
def test_off_direction_is_disabled_kind_only(): ...

def test_failed_source_hides_removed():  # Review Focus 5
    base = baseline_of(entry("u", profile="claude"), entry("w", profile="claude-team"))
    inv = inventory(entry("w", profile="claude-team"),
                    failures=(ReadFailure("/h/.claude.json", "source", ("claude:claude:",)),))
    assert diff_inventory(base, inv).changes == ()
```

`inventory(*entries, **kw) -> Inventory`, `baseline_of(*entries, confirmed=frozenset()) -> Baseline` 을 `_mcp_env.py` 에 둔다.

- [ ] **Step 2: Run** `env -u FORCE_COLOR .venv/bin/pytest tests/unit/test_mcp_baseline_diff.py -q` → FAIL
- [ ] **Step 3: Implement** 위 규칙
- [ ] **Step 4: Run** → PASS, ruff·mypy 오류 0
- [ ] **Step 5: Commit** `feat(mcp): 기준값 대비 MCP 등록 변화 판정`

## Task 9: 공유 스캔과 `mcp-registration-drift` 점검

**Files:**
- Modify: `src/anvyc/checks/base.py`(`CheckContext.memo`), `src/anvyc/core/doctor.py`(import + `_REGISTRY` 끝 1줄), `DESIGN.md`(§27.1.1 헤더 `(32 check)`·MCP 표의 `mcp-extra-importable` 다음 줄·1391행 `/32`), `README.md:346`(`32 check`), `docs/mcp-integration.md:148`(`(32 check)`)
- Create: `src/anvyc/core/mcp_scan.py`, `src/anvyc/checks/mcp_registration_drift.py`
- Test: `tests/unit/test_mcp_registration_drift_check.py`, 기존 `tests/unit/test_doctor_check_registry_drift.py`

**Interfaces:**
- Consumes: Task 4–8 전부
- Produces:
  - `CheckContext.memo: dict[str, object] = field(default_factory=dict, repr=False, compare=False)`
  - `@dataclass(frozen=True) McpScan(load: BaselineLoad, salt: str, inventory: Inventory, exceptions: ExceptionsLoad, today: date)` + property `confirmed: frozenset[str]`(`load.status is OK` 일 때만 기준값의 것, 아니면 빈 집합 — D20·D21)
  - `def build_scan(*, paths: InventoryPaths | None = None, cwd: Path | None = None, today: date | None = None, sleep: Callable[[float], None] = time.sleep) -> McpScan` — 솔트는 기준값이 OK 면 그 솔트, 아니면 `secrets.token_hex(32)`. `today` 기본 `date.today()`(로컬 날짜, §8)
  - `def scan_for_doctor(ctx: CheckContext) -> McpScan` — `ctx.memo["mcp_scan"]` 에 한 번 만든다
  - `class McpRegistrationDriftCheck: name = "mcp-registration-drift"; def run(self, ctx: CheckContext) -> list[CheckResult]`
  - `SUGGEST_RECORD = "사용자가 `anvyc mcp baseline` 미리보기로 확인한 뒤 터미널에서 `--apply`"`(두 점검 공용, `mcp_scan` 에 둔다)

결과 규칙(§6, 문구는 시험이 고정하는 부분만 아래 그대로):
- 비교는 `diff_inventory(load.baseline if load.status is BaselineStatus.OK else None, inventory)` 로 한다(D20).
- 기준값 `VANISHED` → WARNING `기준값 사라짐 — 사용자가 확인 후 다시 기록` / `CORRUPT` → WARNING `기준값 손상`. 둘 다 아래 최초 발견 판정을 함께 낸다.
- `first_seen` 이면: 주의 대상마다 WARNING `최초 발견(미확인): <entry_id>`, 그 밖은 INFO 1건 `기준값 없음: 현재 N건(로컬 M건) 미확인, `anvyc mcp baseline` 으로 확인 후 `--apply``(N = 주의 대상이 아닌 비교 대상 수, M = 그중 stdio).
- 아니면 변화 1건당 결과 1건: 메시지 `<CHANGE_LABEL 들을 " · " 로>: <entry_id>`, `DISABLED` 만 있는 변화는 내지 않는다. `change.attention` 이면 WARNING, 아니면 INFO.
- Vanta 항목 WARNING 메시지 끝에 ` — vanta-local-mcp 도 확인` 을 붙인다.
- 확인된 예외가 적용되면(`applicable_exception`) WARNING → INFO, 메시지 끝에 ` — 승인 예외(만료 YYYY-MM-DD)`. Vanta 항목도 같다(D10). Vanta·비 Vanta 구분은 아래 예외 안내를 어느 점검이 내느냐에만 쓴다.
- `ReadFailure` 마다 INFO `미확인: 읽지 못함(<원본|상태 파일>)`, `location` 은 그 경로.
- Vanta 가 아닌 예외(`is_vanta_exception` 거짓, `ExceptionError.vanta` 거짓)의 안내를 예외 1건당 1줄: 만료 → INFO `예외 만료, 설정에서 정리: <describe>`, 확인 안 됨 → INFO `예외 미확인: `anvyc mcp baseline` 미리보기 뒤 사용자가 터미널에서 `--apply` — <describe>`, 형식 오류 → INFO `예외 형식 오류(#<index>): <problem>`.
- `location` 은 항목의 `source`(기준값 결과는 기준값 경로), `suggestion` 은 WARNING 에만 `SUGGEST_RECORD`.

- [ ] **Step 1: Write the failing tests**

```python
# _mcp_env.py 에 둔다 (Task 10·12 시험도 쓴다)
def run_drift(home, monkeypatch, cwd=None, ctx=None) -> list[CheckResult]:
    use_test_paths(monkeypatch, home)            # InventoryPaths.default → for_home(home)
    monkeypatch.chdir(cwd or home)
    return McpRegistrationDriftCheck().run(ctx or CheckContext())

def test_registered():
    assert isinstance(_REGISTRY["mcp-registration-drift"], McpRegistrationDriftCheck)

def test_no_baseline_single_info(tmp_path, monkeypatch):
    home = full_fixture(tmp_path, monkeypatch)        # op 의존 서버는 전부 차단 상태
    (r,) = run_drift(home, monkeypatch)
    assert r.severity is Severity.INFO and r.message.startswith("기준값 없음: 현재 ")

def test_no_baseline_attention_warns_each(tmp_path, monkeypatch):
    home = full_fixture(tmp_path, monkeypatch); add_user_server(home, "op-srv", {"command": "op", "args": ["run"]})
    warns = [r for r in run_drift(home, monkeypatch) if r.severity is Severity.WARNING]
    assert [r.message for r in warns] == ["최초 발견(미확인): claude:claude:user:-:op-srv"]

def test_vanished_and_corrupt_add_one_warning(tmp_path, monkeypatch): ...
# record_baseline 두 번(.prev 생김) → 기준값 삭제 → "기준값 사라짐" WARNING + "기준값 없음" INFO
# 기준값을 "{" 로 덮음 → "기준값 손상" WARNING

def test_changes_after_record(tmp_path, monkeypatch): ...
# record 뒤: op 의존 active 추가 → WARNING "새 등록: …" / 일반 추가 → INFO / 하나 삭제 → INFO "사라짐: …"
# 차단된 vanta 의 차단 두 겹 삭제 → WARNING "켜짐 방향 변화: …" 이고 "vanta-local-mcp 도 확인" 포함
# 차단 한 겹 삭제 → INFO "차단 겹 줄어듦: …" (D14) / 일반 서버에 차단 추가(꺼짐 방향) → 결과 없음

def test_confirmed_exception_downgrades(tmp_path, monkeypatch): ...
# op-srv 예외(만료 2027-01-15)를 홈 설정에 적고 record_baseline(confirmed={지문}) → op-srv 변경이 INFO "… — 승인 예외(만료 2027-01-15)"

def test_non_vanta_exception_notices(tmp_path, monkeypatch): ...  # 만료·미확인·형식 오류 INFO 각 1줄
def test_read_failure_is_info(tmp_path, monkeypatch): ...         # 깨진 ~/.cursor/mcp.json → INFO "미확인: 읽지 못함(원본)"

def test_scan_built_once_per_context(tmp_path, monkeypatch):
    home = full_fixture(tmp_path, monkeypatch); use_test_paths(monkeypatch, home)
    calls = count_calls(monkeypatch, mcp_scan, "collect")       # _mcp_env: 감싸서 횟수만 센다
    ctx = CheckContext(); check = McpRegistrationDriftCheck()
    check.run(ctx); check.run(ctx)
    assert calls == [1]

def test_doctor_path_is_read_only_and_secret_free(tmp_path, monkeypatch):
    home = full_fixture(tmp_path, monkeypatch); before = tree_digest(home); block_exec(monkeypatch)
    results = run_drift(home, monkeypatch)
    assert tree_digest(home) == before
    text = json.dumps([r.to_dict() for r in results])
    assert PLANTED not in text and OP_REF not in text
```

`run_drift`, `add_user_server(home, name, raw, dirname=".claude")`, `record_baseline(home, monkeypatch, confirmed=frozenset()) -> Baseline`(build_scan → 비교 대상 항목과 `confirmed` 로 `save_baseline`, 사람 확인 없이 저장하는 시험 전용), `use_test_paths`, `count_calls(monkeypatch, module, name) -> list[int]`(원소 1개, 호출마다 +1) 를 `_mcp_env.py` 에 둔다. `mcp_scan` 은 `collect` 를 자기 이름공간으로 import 해야 `count_calls` 로 감쌀 수 있다.

- [ ] **Step 2: Run** `env -u FORCE_COLOR .venv/bin/pytest tests/unit/test_mcp_registration_drift_check.py -q` → FAIL. `env -u FORCE_COLOR .venv/bin/pytest tests/unit/test_doctor_check_registry_drift.py -q` → PASS(등록 전이라 문서와 아직 일치)
- [ ] **Step 3: Implement** `memo` 필드, `mcp_scan.py`, 점검 클래스, `_REGISTRY` 끝에 `"mcp-registration-drift": McpRegistrationDriftCheck(),`, 문서 3개 파일 5곳(위 Files 줄, 새 행 내용: `` | `mcp-registration-drift` | 로컬 MCP 등록의 기준값 대비 변화(새 등록·켜짐·실행 정보·`op` 의존) | v0.26.0 | ``)
- [ ] **Step 4: Run** 같은 명령 둘 → PASS. `env -u FORCE_COLOR .venv/bin/pytest tests/unit -q -k "doctor or mcp"` → PASS(다른 doctor 시험이 새 점검 때문에 깨지지 않는지). ruff·mypy 오류 0
- [ ] **Step 5: Commit** `feat(doctor): mcp-registration-drift — 로컬 MCP 등록 기준값 비교`

## Task 10: `vanta-local-mcp` 점검

**Files:**
- Create: `src/anvyc/checks/vanta_local_mcp.py`
- Modify: `src/anvyc/core/doctor.py`(`_REGISTRY` 끝 1줄), `DESIGN.md`(헤더 `(33 check)`·drift 행 다음 줄·1391행 `/33`), `README.md:346`, `docs/mcp-integration.md:148`
- Test: `tests/unit/test_vanta_local_mcp_check.py`, `tests/unit/test_doctor_check_registry_drift.py`

**Interfaces:**
- Consumes: `scan_for_doctor`, `applicable_exception`, `is_vanta_exception`, `McpScan.confirmed`
- Produces: `class VantaLocalMcpCheck: name = "vanta-local-mcp"; def run(self, ctx: CheckContext) -> list[CheckResult]`, `SUGGEST_BLOCK: str`

판정(§5.7, 기준값과 무관 — 예외 확인 여부만 기준값을 본다):

| 대상 | 결과 |
|---|---|
| `vanta_related` 항목, 상태 `UNREADABLE` | INFO `미확인: <entry_id>` |
| 확인된 예외가 걸린 켜진 항목·켜진 플러그인 | INFO `승인 예외(만료 YYYY-MM-DD): <대상>` |
| transport `stdio`·`unknown`, 상태 `active`·`pending`·`unknown` | WARNING `로컬 Vanta MCP 켜짐(<state>): <entry_id>`, `suggestion=SUGGEST_BLOCK` |
| transport `http`·`sse`, 켜짐 | INFO `Vanta 접근 정책: 접근 경로 아님, 켜려면 예외 승인 — <entry_id>` |
| Claude 항목 `blocked`, `deny:` 로 시작하는 사유가 1개 | INFO `차단이 한 겹만 남음: <entry_id>` + 두 항목(serverName·serverCommand) 권고 |
| 그 밖의 꺼짐 계열(Codex `enabled=false` 포함) | 결과 없음 |
| `PluginFact.enabled` | INFO `Vanta 접근 정책: 접근 경로 아님, 켜려면 예외 승인 — 플러그인 <plugin_id> (<profile>)` |
| role `source` 인 `ReadFailure` 마다(role `state` 는 위 `UNREADABLE` 행으로만 낸다 — 원본은 읽었으니 Vanta 가 아닌 항목은 알 필요가 없다) | INFO `미확인: 읽지 못함 — Vanta 등록 여부 판정 불가` |
| Vanta 쪽 예외 안내(만료·미확인·형식 오류) | Task 9 와 같은 문구, 예외 1건당 1줄 |
| `ignored_files` 마다 | INFO `작업 폴더 설정의 예외는 무시함: <path>` |
| `unreadable_files` 마다 | INFO `홈 설정을 읽지 못해 예외를 적용하지 않음: <path>`(D23) |

`SUGGEST_BLOCK` = `차단 위치: Claude 는 프로필 settings.json 의 deniedMcpServers(serverName·serverCommand 두 항목), Codex 는 config.toml 의 enabled = false. 사용자가 직접 고친다.` — `/mcp`·재연결·재시작·`op` 를 쓰지 않는다.

- [ ] **Step 1: Write the failing tests**

```python
def run_vanta(home, monkeypatch, cwd=None, ctx=None) -> list[CheckResult]: ...  # _mcp_env, run_drift 와 같은 방식

def test_active_local_vanta_warns_without_baseline(tmp_path, monkeypatch):
    home = fake_home(tmp_path, monkeypatch)
    add_user_server(home, "vanta", {"command": "/h/.local/bin/start-vanta-mcp.sh"})
    (r,) = run_vanta(home, monkeypatch)
    assert r.severity is Severity.WARNING and "claude:claude:user:-:vanta" in r.message

def test_block_layers(tmp_path, monkeypatch): ...
# 이름·명령 두 겹 → 결과 0 / 이름만 → INFO "차단이 한 겹만 남음" / 둘 다 없음 → WARNING (D14)
# Codex enabled=false → 결과 0

def test_pending_and_unknown_warn(tmp_path, monkeypatch): ...  # 승인 안 된 .mcp.json vanta · Cursor vanta
def test_official_plugin_and_remote_are_info(tmp_path, monkeypatch): ...

def test_exception_lifecycle(tmp_path, monkeypatch): ...
# 확인된 예외 기간 안 → INFO "승인 예외(만료 2027-01-15)"
# ctx = CheckContext(memo={"mcp_scan": build_scan(today=date(2027, 1, 16))}) 로 실행
#   → 플러그인은 INFO(원래 수준)+"예외 만료" INFO,
#   로컬 Vanta 예외는 WARNING + "예외 만료" INFO (D15)
# 지문이 confirmed 에 없음 → 적용 안 함 + "예외 미확인" INFO (D21)
# 형식 오류 → INFO / 작업 폴더 anvyc.yaml 의 예외 → "무시함" INFO (D13)
# 예외 profile=claude-work 인데 등록은 claude-team → 그대로 WARNING
# 확인된 예외가 있는데 홈 설정이 깨짐 → 로컬 Vanta 는 WARNING + "홈 설정을 읽지 못해" INFO 1건 (D23)

def test_vantage_is_not_target_but_script_path_is(tmp_path, monkeypatch): ...  # D16
def test_unreadable_vanta_is_info(tmp_path, monkeypatch): ...                 # D11
def test_source_failure_is_one_info_and_state_failure_is_per_item(tmp_path, monkeypatch): ...
# 깨진 ~/.cursor/mcp.json → INFO 1건 / 깨진 프로필 settings.json(Vanta 1·일반 1) → INFO "미확인: <vanta id>" 1건만

def test_vanta_check_is_read_only_and_secret_free(tmp_path, monkeypatch): ...  # drift 의 같은 시험과 같은 방식

def test_suggestion_avoids_forbidden_advice():
    for word in ("/mcp", "재연결", "재시작", "restart", "op read", "op run", "op signin"):
        assert word not in SUGGEST_BLOCK

def test_non_vanta_op_server_is_untouched(tmp_path, monkeypatch):  # 설계 시험 7
    home = fake_home(tmp_path, monkeypatch)
    add_user_server(home, "secrets", {"command": "op", "args": ["run", "--", "srv"]})
    record_baseline(home, monkeypatch)   # 사람 확인 없이 저장하는 시험 도우미
    assert run_vanta(home, monkeypatch) == [] and run_drift(home, monkeypatch) == []
    assert "op-references-valid" in _REGISTRY
```

- [ ] **Step 2: Run** `env -u FORCE_COLOR .venv/bin/pytest tests/unit/test_vanta_local_mcp_check.py -q` → FAIL
- [ ] **Step 3: Implement** 위 표, `_REGISTRY` 끝에 `"vanta-local-mcp": VantaLocalMcpCheck(),`, 문서 3개 파일 5곳(위 Files 줄, 새 행: `` | `vanta-local-mcp` | 로컬 Vanta MCP 접근 경로(켜짐·차단 한 겹·승인 예외) | v0.26.0 | ``)
- [ ] **Step 4: Run** 같은 명령, `env -u FORCE_COLOR .venv/bin/pytest tests/unit/test_doctor_check_registry_drift.py -q`, `env -u FORCE_COLOR .venv/bin/pytest tests/unit -q -k "doctor or mcp or vanta"` → 모두 PASS, ruff·mypy 오류 0
- [ ] **Step 5: Commit** `feat(doctor): vanta-local-mcp — 로컬 Vanta MCP 접근 경로 점검`

## Task 11: 사람 확인(D19)

**Files:**
- Create: `src/anvyc/core/human_confirm.py`
- Test: `tests/unit/test_human_confirm.py`

**Interfaces:**
- Consumes: 없음
- Produces:
  - `AGENT_ENV_MARKERS = ("CLAUDE_CODE_CHILD_SESSION", "CODEX_THREAD_ID", "CODEX_TOOL_CALL_ID", "CODEX_SANDBOX")`, `CODE_ALPHABET = "ACDEFHJKMNPRTUVWXY3479"`, `CODE_LENGTH = 4`
  - `REFUSAL_MESSAGE = "기록하지 않았습니다. 이 기록은 사람이 직접 확인해야 합니다: 사용자가 Claude·Codex 밖의 터미널에서 `anvyc mcp baseline --apply` 를 실행해야 합니다. 에이전트는 이 확인을 대신하거나 우회하지 말고 사용자에게 알리세요."`
  - `class ConfirmOutcome(StrEnum)`: `CONFIRMED`·`NOT_TTY`·`AGENT_ENV`·`MISMATCH`·`ABORTED`; `@dataclass(frozen=True) ConfirmResult(outcome: ConfirmOutcome, markers: tuple[str, ...] = ())`
  - `def agent_markers(environ: Mapping[str, str]) -> tuple[str, ...]` — 값과 무관하게 키가 있으면 포함
  - `def make_code() -> str` — `secrets.choice` 4회
  - `def confirm_by_code(items: Sequence[str], *, stdin: TextIO | None = None, stdout: TextIO | None = None, environ: Mapping[str, str] | None = None, read: Callable[[str], str] = input, code: str | None = None) -> ConfirmResult` — 순서: `stdin.isatty() and stdout.isatty()` 아니면 `NOT_TTY` → 표시 env 있으면 `AGENT_ENV` → `stdout` 에 항목·코드를 쓰고 `read()` → `strip().upper() == code` 면 `CONFIRMED`, 다르면 `MISMATCH`, `EOFError`·`KeyboardInterrupt` 면 `ABORTED`
  - `def refusal_text(result: ConfirmResult) -> str` — 이유 1줄(표시 env 는 이름만) + `REFUSAL_MESSAGE`

- [ ] **Step 1: Write the failing tests**

```python
class Tty(io.StringIO):
    def isatty(self) -> bool: return True

def confirm(environ=None, answer="ABCD", stdin=None, stdout=None, code="ABCD"):
    def read(_: str) -> str:
        if isinstance(answer, BaseException): raise answer
        return answer
    return confirm_by_code(["claude:p:user:-:x"], stdin=stdin or Tty(), stdout=stdout or Tty(),
                           environ=environ or {}, read=read, code=code)

def test_not_tty_is_refused():
    assert confirm(stdin=io.StringIO()).outcome is ConfirmOutcome.NOT_TTY
    assert confirm(stdout=io.StringIO()).outcome is ConfirmOutcome.NOT_TTY

@pytest.mark.parametrize("name", AGENT_ENV_MARKERS)
def test_each_agent_marker_is_refused(name):
    r = confirm(environ={name: "seatbelt-value"})
    assert (r.outcome, r.markers) == (ConfirmOutcome.AGENT_ENV, (name,))
    text = refusal_text(r)
    assert name in text and "seatbelt-value" not in text

def test_claudecode_alone_is_allowed():  # IDE 통합 터미널
    assert confirm(environ={"CLAUDECODE": "1"}, answer=" abcd ").outcome is ConfirmOutcome.CONFIRMED

def test_wrong_code_eof_and_interrupt():
    assert confirm(answer="ABCE").outcome is ConfirmOutcome.MISMATCH
    assert confirm(answer=EOFError()).outcome is ConfirmOutcome.ABORTED
    assert confirm(answer=KeyboardInterrupt()).outcome is ConfirmOutcome.ABORTED

def test_code_shape():
    code = make_code()
    assert len(code) == 4 and set(code) <= set(CODE_ALPHABET)
    assert not set("0O1IL2Z5S8B6G") & set(CODE_ALPHABET)

def test_items_and_code_shown_before_reading():
    out = Tty(); confirm(stdout=out)
    assert "claude:p:user:-:x" in out.getvalue() and "ABCD" in out.getvalue()

def test_refusal_has_no_bypass_hint():
    for outcome in ConfirmOutcome:
        text = refusal_text(ConfirmResult(outcome))
        for word in ("unset", "expect", "script ", "env -u", "CLAUDECODE", "--yes", "--force"):
            assert word not in text
```

- [ ] **Step 2: Run** `env -u FORCE_COLOR .venv/bin/pytest tests/unit/test_human_confirm.py -q` → FAIL
- [ ] **Step 3: Implement** 위 인터페이스대로
- [ ] **Step 4: Run** → PASS, ruff·mypy 오류 0
- [ ] **Step 5: Commit** `feat(mcp): 기준값 기록용 사람 확인(터미널·에이전트 표시 env·확인 코드)`

## Task 12: `anvyc mcp baseline` 명령

**Files:**
- Modify: `src/anvyc/core/mcp_scan.py`(`plan_update`·`plan_to_json`), `src/anvyc/cli.py`(`mcp status` 다음에 명령 추가), `README.md`(§8 명령어 요약에 3줄 + MCP 절에 사용법)
- Test: `tests/unit/test_cli_mcp_baseline.py`

**Interfaces:**
- Consumes: `build_scan`·`McpScan`, `diff_inventory`·`InventoryDiff`·`CHANGE_LABEL`, `save_baseline`·`Baseline`·`BaselineStatus`, `human_confirm`(모듈째 import 해 `human_confirm.confirm_by_code(...)` 로 부른다 — 시험이 모듈 속성을 바꿔 끼운다)
- Produces:
  - `@dataclass(frozen=True) BaselinePlan(diff: InventoryDiff, exceptions_to_confirm: tuple[McpException, ...], exceptions_to_drop: tuple[str, ...], needs_confirmation: bool, failures: tuple[ReadFailure, ...], skipped_paths: tuple[str, ...], new_baseline: Baseline)`
  - `def plan_update(scan: McpScan, *, now: datetime, allow_partial: bool) -> BaselinePlan`
    - `new_baseline.entries` = 비교 대상 현재 항목 + (이전 기준값이 OK 일 때) 실패 접두사 아래이거나 지금 `UNREADABLE` 인 id 의 이전 기록. `allow_partial` 이 거짓이어도 같게 계산한다(그때는 CLI 가 기록을 거부한다)
    - `confirmed_exceptions` = 형식이 맞고 만료 전인 예외의 지문. `exceptions_to_confirm` = 그중 `scan.confirmed` 에 없는 것. `exceptions_to_drop` = `scan.confirmed` 에서 빠지는 지문
    - `failures` = `scan.inventory.failures` + 못 읽은 홈 설정마다 `ReadFailure(path, "exceptions", ())`(D23). 못 읽은 홈 설정이 있으면 `confirmed_exceptions` 는 `scan.confirmed` 를 그대로 두고, `exceptions_to_confirm`·`exceptions_to_drop` 은 비운다
    - `needs_confirmation` = `any(c.attention for c in diff.changes) or bool(exceptions_to_confirm)` (P8: 예외 적용 전)
    - `created_at` 은 이전 기준값이 OK 면 유지, `salt` 는 `scan.salt`, `anvyc_version`·`hostname`(`_hostname_short()`)
  - `def plan_to_json(plan: BaselinePlan, *, status: BaselineStatus, applied: bool, refused: str | None) -> dict[str, object]` — 키: `baseline_status`, `changes`(`kinds`·`entry_id`·`transport`·`executable`·`op_dependent`·`vanta`·`state_before`·`state_after`·`needs_confirmation`), `exceptions`(`to_confirm`: `describe()` 목록, `to_drop`: 지문 앞 12자), `skipped_paths`, `read_failures`(`path`·`role`), `needs_confirmation`, `applied`, `refused`(`null`·`"read-failure"`·`"human-confirmation"`)
  - CLI `@mcp_app.command("baseline") def mcp_baseline_cmd(apply_changes: bool = --apply, json_out: bool = --json, allow_partial: bool = --allow-partial) -> None`

명령 흐름(§7):
1. `scan = build_scan()`, `plan = plan_update(scan, now=datetime.now(UTC), allow_partial=allow_partial)`.
2. 출력: `--json` 이면 `typer.echo(jsonlib.dumps(plan_to_json(...), ensure_ascii=False, indent=2))`. 아니면 rich `Table` — 열 `변화`·`entry_id`·`transport`·`실행 파일`·`op`·`Vanta`·`상태(전→후)`·`확인`. 모든 칸은 `rich.markup.escape`. 기준값이 없을 때 `FIRST_SEEN` 은 `새로 기록` 으로 보인다. `DISABLED`(꺼짐 방향)·확인할 예외·빠질 예외·건너뛴 경로(D17)·못 읽은 파일도 보인다. 확인이 필요한 줄의 `확인` 칸은 `★`. 표 아래에 `기록될 항목: N건` 을 적는다.
3. `--apply` 가 아니면 종료 코드 0.
4. `plan.failures` 가 있고 `--allow-partial` 이 아니면 쓰지 않고 이유를 출력, `typer.Exit(code=2)`.
5. `needs_confirmation` 이면 표 위에 `다음 항목을 확인된 상태로 기록합니다` 를 강조해 출력한다. `--json` 이면 묻지 않고 `refused="human-confirmation"` 으로 출력한 뒤 `Exit(code=3)`. 아니면 `human_confirm.confirm_by_code(★ 줄의 entry_id·예외 describe 목록)` 가 `CONFIRMED` 가 아니면 `refusal_text` 출력 후 `Exit(code=3)`.
6. `save_baseline(plan.new_baseline)`. `OSError` 는 `print_error` 후 `Exit(code=1)`. 성공하면 `기록함: <N>건 → <경로>`.

- [ ] **Step 1: Write the failing tests**

```python
def invoke(home, monkeypatch, *args, confirm=None):
    use_test_paths(monkeypatch, home); monkeypatch.chdir(home)
    if confirm is not None: monkeypatch.setattr(human_confirm, "confirm_by_code", confirm)
    return CliRunner().invoke(app, ["mcp", "baseline", *args])

def never(*_a, **_k): raise AssertionError("확인을 묻지 말아야 한다")
def answer(outcome): return lambda *_a, **_k: ConfirmResult(outcome)

def test_preview_writes_nothing(tmp_path, monkeypatch):
    home = full_fixture(tmp_path, monkeypatch); before = tree_digest(home)
    r = invoke(home, monkeypatch, confirm=never)
    assert r.exit_code == 0 and "새로 기록" in r.output and tree_digest(home) == before

def test_first_apply_without_attention_needs_no_confirmation(tmp_path, monkeypatch):
    home = full_fixture(tmp_path, monkeypatch)
    assert invoke(home, monkeypatch, "--apply", confirm=never).exit_code == 0
    assert load_baseline().status is BaselineStatus.OK

def test_attention_requires_confirmation(tmp_path, monkeypatch):
    home = full_fixture(tmp_path, monkeypatch); add_user_server(home, "op-srv", {"command": "op", "args": ["run"]})
    r = invoke(home, monkeypatch, "--apply")      # 바꿔 끼우지 않음: CliRunner 입력은 터미널이 아니다
    assert r.exit_code == 3 and not baseline_path().exists() and "우회하지 말고" in r.output
    r = invoke(home, monkeypatch, "--apply", confirm=answer(ConfirmOutcome.AGENT_ENV))
    assert r.exit_code == 3 and not baseline_path().exists()
    assert invoke(home, monkeypatch, "--apply", confirm=answer(ConfirmOutcome.CONFIRMED)).exit_code == 0

def test_salt_and_created_at_kept_across_records(tmp_path, monkeypatch): ...
# --apply 두 번 → salt·created_at 같음, updated_at 은 바뀜, .prev 는 첫 기록 바이트

def test_refused_apply_keeps_files_byte_identical(tmp_path, monkeypatch): ...
# 기준값·.prev 가 있는 상태에서 주의 대상 추가 → MISMATCH → 두 파일 바이트 동일

def test_json_apply_refuses_without_prompting(tmp_path, monkeypatch):
    home = full_fixture(tmp_path, monkeypatch); add_user_server(home, "op-srv", {"command": "op", "args": ["run"]})
    r = invoke(home, monkeypatch, "--apply", "--json", confirm=never)
    assert r.exit_code == 3 and json.loads(r.output)["refused"] == "human-confirmation"

@pytest.mark.parametrize("flag", ["--yes", "--force"])
def test_skip_flags_do_not_exist(flag, tmp_path, monkeypatch):
    r = invoke(full_fixture(tmp_path, monkeypatch), monkeypatch, "--apply", flag, confirm=never)
    assert r.exit_code == 2 and "No such option" in r.output

def test_read_failure_refuses_and_allow_partial_keeps_previous(tmp_path, monkeypatch): ...
# 기록 뒤 ~/.cursor/mcp.json 을 깨뜨림 → --apply exit 2, 파일 불변
# --apply --allow-partial → exit 0, cursor 항목은 이전 기록 그대로 남음

def test_unreadable_home_config_refuses_and_keeps_confirmed(tmp_path, monkeypatch): ...  # D23
# 예외 1건을 확인 기록한 뒤 ~/.anvyc/anvyc.yaml 을 깨뜨림 → --apply exit 2, 파일 불변
# --apply --allow-partial → exit 0, confirmed_exceptions 는 이전 지문 그대로

def test_deleting_or_corrupting_baseline_does_not_absorb(tmp_path, monkeypatch):  # D20
    home = full_fixture(tmp_path, monkeypatch); add_user_server(home, "op-srv", {"command": "op", "args": ["run"]})
    ok = answer(ConfirmOutcome.CONFIRMED)
    invoke(home, monkeypatch, "--apply", confirm=ok); invoke(home, monkeypatch, "--apply", confirm=ok)
    assert run_drift(home, monkeypatch) == []
    baseline_path().unlink()
    msgs = [r.message for r in run_drift(home, monkeypatch) if r.severity is Severity.WARNING]
    assert "기준값 사라짐 — 사용자가 확인 후 다시 기록" in msgs
    assert "최초 발견(미확인): claude:claude:user:-:op-srv" in msgs
    prev_path(baseline_path()).unlink()
    assert any("최초 발견" in m for m in [r.message for r in run_drift(home, monkeypatch)])

def test_corrupt_baseline_drops_confirmed_exceptions(tmp_path, monkeypatch): ...  # "기준값 손상" + 예외 미적용
def test_exception_changes_need_confirmation(tmp_path, monkeypatch): ...
# 새 예외 → ★ + 확인 필요 / expires_on 만 늘림 → 다시 확인 필요 / 예외 삭제 → 확인 없이 기록(never)

def test_preview_lists_skipped_paths_and_off_direction(tmp_path, monkeypatch): ...

def test_never_executes_and_writes_only_state_files(tmp_path, monkeypatch):
    home = full_fixture(tmp_path, monkeypatch); block_exec(monkeypatch)
    before = tree_digest(home, exclude=baseline_path().parent)
    assert invoke(home, monkeypatch, "--apply", confirm=never).exit_code == 0
    assert tree_digest(home, exclude=baseline_path().parent) == before
    assert sorted(p.name for p in baseline_path().parent.iterdir()) == ["mcp-baseline.json"]

def test_outputs_have_no_secrets(tmp_path, monkeypatch): ...
# 미리보기·--json·--apply 출력, 기준값 파일, run_doctor(only=[두 점검]) 의 to_dict JSON 에 PLANTED·OP_REF 없음

def test_markup_in_server_name_is_literal(tmp_path, monkeypatch):  # Review Focus 1
    home = full_fixture(tmp_path, monkeypatch); add_user_server(home, "[red]x[/red]", {"command": "node"})
    assert "[red]x[/red]" in invoke(home, monkeypatch, confirm=never).output
```

- [ ] **Step 2: Run** `env -u FORCE_COLOR .venv/bin/pytest tests/unit/test_cli_mcp_baseline.py -q` → FAIL
- [ ] **Step 3: Implement** `plan_update`·`plan_to_json`·CLI 명령, README(§8 요약에 `anvyc mcp baseline` / `--apply` / `--json` 세 줄, doctor 설명에 두 점검 한 줄씩(점검 목록이 있으면 그 형식대로), MCP 절에 "처음 한 번은 미리보기 → 확인 → 기록, 주의 대상이 있으면 Claude·Codex 밖 터미널에서" 사용 예시)
- [ ] **Step 4: Run** → PASS. `env -u FORCE_COLOR .venv/bin/pytest tests/unit -q -k "mcp or doctor or vanta or confirm"` → PASS, ruff·mypy 오류 0
- [ ] **Step 5: Commit** `feat(mcp): anvyc mcp baseline — 미리보기 기본·사람 확인 뒤 기록`

## Task 13: DESIGN 새 절과 전체 검사

**Files:**
- Modify: `DESIGN.md`(§27 마지막 `### 27.N` 다음 번호로 새 절 `MCP 등록 기준값과 Vanta 접근 경로 점검`)
- 로컬만(커밋 안 함): 메인 클론의 `CONTEXT.md`(저장소에서 제외된 로컬 문서라 worktree 에는 없다)

- [ ] **Step 1: DESIGN 새 절 작성** — 120줄 이내. 담는 것: 모듈 지도(File Structure 표의 src 행), 저장하는 사실과 저장하지 않는 값(§5.1·Global Constraints 의 저장 금지 목록), 실효 상태 순위와 `unreadable`, 경고 수준표(설계 §6 그대로), 사람 확인 세 조건과 종료 코드 3, 기준값 상태 4가지(ok·absent·vanished·corrupt)와 D20, 예외 확인 기록(D21)과 못 읽은 홈 설정(D23), 보지 않는 등록 경로(설계 §2), 계획 판단 P3–P6(공식 문서 근거). 설계 문서 경로를 근거로 단다.
- [ ] **Step 2: Run** `env -u FORCE_COLOR .venv/bin/pytest tests/unit/test_doctor_check_registry_drift.py -q` → PASS(새 절은 `### 27.2` 뒤라 §27.1.1 구간 밖)
- [ ] **Step 3: 전체 검사** — `.venv/bin/ruff check src tests` → 오류 0 · `.venv/bin/mypy src tests` → 오류 0 · `env -u FORCE_COLOR .venv/bin/pytest -m "not integration" -q` → 실패 0
- [ ] **Step 4: 범위 확인** — `git -C <worktree> diff --name-only <기준 커밋> <HEAD 커밋> -- src tests docs DESIGN.md README.md RELEASE_NOTES.md`(커밋은 둘 다 해시로 적는다. 기준 커밋은 이 브랜치가 갈라져 나온 main 커밋이다) 결과에 `src/anvyc/mcp/`·`src/anvyc/checks/op_references.py`·`src/anvyc/core/mcp_setup.py` 가 없어야 한다(기존 동작 불변). `RELEASE_NOTES.md` 도 없어야 한다(P10).
- [ ] **Step 5: CONTEXT.md 갱신**(로컬) — 결정(P1–P13)·진행 상태·남은 승인 항목
- [ ] **Step 6: Commit** `docs(design): MCP 등록 기준값과 Vanta 접근 경로 점검 절`

## Task 14: 운영 확인과 Draft PR (외부 단계는 사용자 승인 뒤)

이 Task 의 push·PR 생성은 외부 게시라 단계마다 사용자에게 승인을 받는다.

- [ ] **Step 1: 읽기 전용 운영 확인**(개발 머신, worktree 의 `.venv/bin/anvyc`. 명령은 사용자가 worktree 루트의 터미널에서 실행하고 결과를 알려 준다)
  - `.venv/bin/anvyc doctor --only mcp-registration-drift --only vanta-local-mcp` → 기대(설계 §6 첫 머신 예상 결과): drift INFO 1(`기준값 없음`) + vanta INFO 1(공식 플러그인), WARNING 0. 다르면 멈추고 보고한다.
  - `.venv/bin/anvyc mcp baseline` → 표가 나오고 상태 폴더가 생기지 않는다. `--apply` 는 하지 않는다(첫 기록은 머지 후, 설계 §12).
  - 사용자가 실행 중 OS 권한 창·1Password 승인 창이 뜨지 않았는지 본다. 뜨면 그 표면(Desktop 설정 등)을 빼는 후속 Task 를 만든다(설계 §13).
  - 성능: 외부 명령을 부르지 않는 점검 하나를 기준으로 삼아 두 점검이 더하는 시간만 잰다. `time .venv/bin/anvyc doctor --json --only tui-extra-importable` 과 `time .venv/bin/anvyc doctor --json --only tui-extra-importable --only mcp-registration-drift --only vanta-local-mcp` 를 각각 3번 재서 중앙값 차이 200ms 이하. 넘으면 보고한다. 전체 doctor 로 재지 않는다 — `op-references-valid`·`secret-registry-valid` 가 `op` 를 불러 1Password 승인 창이 뜰 수 있다.
  - D19 표시 env 실측: Claude Code Bash 도구의 `CLAUDE_CODE_CHILD_SESSION` 은 확인됨. Codex 셸 도구의 `CODEX_THREAD_ID`·`CODEX_TOOL_CALL_ID`·`CODEX_SANDBOX` 는 사용자가 Codex 세션에서 이름만 확인한다(`env | cut -d= -f1 | grep '^CODEX_'`). 목록이 다르면 `AGENT_ENV_MARKERS` 를 고치는 후속 커밋.
- [ ] **Step 2: (사용자 승인 뒤) push·Draft PR** — push 전에 브랜치 전략과 push 할 GitHub 계정을 확인한다. `git -C <worktree> push -u origin feat/20261215-mcp-registration-baseline`(pre-push 게이트)로 올리고, `gh pr create --draft` 는 본문 파일과 함께 사용자에게 명령으로 넘긴다. 본문: 변경 파일, 시험 결과(명령과 숫자), 오판·미검증(P3 문서 모순, 보지 않는 등록 경로, Codex 표시 env 실측 여부, 성능 수치), 배포 순서(설계 §12.1)·되돌리기(설계 §12), 남은 승인(머지, 다른 머신 배포, 관리자 프로필 공식 플러그인의 예외 여부, 프로필 설정 저장소의 `serverCommand` 홈 경로 렌더). 본문은 Task 0 과 같은 기준으로 머신·프로필·회사 이름을 일반화한다.
- [ ] **Step 3: 확인** — `gh pr view <번호> --repo <owner>/anvyc --json state,isDraft,headRefOid` 로 Draft·head 커밋이 로컬 HEAD 와 같은지 확인한 뒤 사용자에게 완료를 보고한다(변경 파일, 시험 결과, 오판·미검증 사항, 배포 및 복구 방법, 남은 승인 항목).
- [ ] **Step 4: 최종 리뷰** — Vanta 접근 정책 쪽 최종 리뷰는 독립 리뷰어가 맡는다. 리뷰 결과는 입력 자료로 받는다. 결론을 좌우하는 지적만 코드·시험으로 확인해 반영하고, 반영 여부를 PR 에 적는다. 머지는 사용자 몫이다.

