"""MCP 점검과 기록 명령이 함께 쓰는 스캔, 그리고 그 스캔을 기록하는 계획.

doctor 한 번에 기준값·현재 목록·예외를 한 번만 읽는다. 이 모듈은 파일을 쓰지 않는다.
"""
from __future__ import annotations

import secrets
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from datetime import UTC, date, datetime
from pathlib import Path

from anvyc import __version__
from anvyc.checks.base import CheckContext, CheckResult, Severity
from anvyc.core.config import _hostname_short
from anvyc.core.mcp_baseline import (
    Baseline,
    BaselineLoad,
    BaselineStatus,
    ChangeKind,
    EntryChange,
    InventoryDiff,
    diff_inventory,
    load_baseline,
)
from anvyc.core.mcp_exceptions import (
    ExceptionsLoad,
    McpException,
    is_vanta_exception,
    load_exceptions,
)
from anvyc.core.mcp_inventory import InventoryPaths, collect
from anvyc.core.mcp_model import Inventory, McpEntry, ReadFailure, State, printable

SUGGEST_RECORD = "사용자가 `anvyc mcp baseline` 미리보기로 확인한 뒤 터미널에서 `--apply`"

_MEMO_KEY = "mcp_scan"


@dataclass(frozen=True)
class McpScan:
    """한 번의 doctor 실행이 보는 MCP 상태."""

    load: BaselineLoad
    salt: str
    inventory: Inventory
    exceptions: ExceptionsLoad
    today: date

    @property
    def confirmed(self) -> frozenset[str]:
        """확인된 예외 지문. 기준값을 못 읽으면 하나도 없는 것으로 본다(D20·D21)."""
        if self.load.status is not BaselineStatus.OK or self.load.baseline is None:
            return frozenset()
        return self.load.baseline.confirmed_exceptions


def _today() -> date:
    """만료 판정에 쓰는 로컬 날짜. 시험이 바꿔 끼운다."""
    return date.today()


def utc_now() -> datetime:
    """기록 시각. 시험이 바꿔 끼운다."""
    return datetime.now(UTC)


def build_scan(
    *,
    paths: InventoryPaths | None = None,
    cwd: Path | None = None,
    today: date | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> McpScan:
    """읽기만 한다. 기준값이 있으면 그 솔트로 해시해야 비교가 맞는다."""
    where = InventoryPaths.default() if paths is None else paths
    load = load_baseline()
    salt = load.baseline.salt if load.baseline is not None else secrets.token_hex(32)
    return McpScan(
        load=load,
        salt=salt,
        inventory=collect(salt, paths=where, sleep=sleep),
        exceptions=load_exceptions(home=where.home, cwd=cwd),
        today=_today() if today is None else today,
    )


def scan_for_doctor(ctx: CheckContext) -> McpScan:
    """같은 실행의 점검들이 같은 스캔을 본다. 실행 사이에는 남기지 않는다."""
    cached = ctx.memo.get(_MEMO_KEY)
    if isinstance(cached, McpScan):
        return cached
    scan = build_scan()
    ctx.memo[_MEMO_KEY] = scan
    return scan


def scan_result(
    check_name: str,
    severity: Severity,
    message: str,
    location: str | Path | None = None,
    *,
    suggestion: str,
) -> CheckResult:
    """MCP 점검의 결과 한 줄. CLI 가 보여 주지 않는 INFO 의 suggestion 은 비운다."""
    # 이름·경로는 설정과 기준값에서 온 글자라 제어 문자·서로게이트가 있을 수 있다
    return CheckResult(
        check_name=check_name,
        severity=severity,
        message=printable(message),
        location=None if location is None else Path(printable(str(location))),
        suggestion=suggestion if severity is Severity.WARNING else None,
    )


def exception_notices(scan: McpScan, *, vanta: bool) -> list[str]:
    """예외의 안내를 적힌 순서대로 예외마다 한 줄씩. 두 점검이 vanta 로 몫을 나눈다."""
    notices: list[tuple[int, str]] = []
    for exception in scan.exceptions.valid:
        if is_vanta_exception(exception, scan.inventory) is not vanta:
            continue
        if exception.is_expired(scan.today):
            text = f"예외 만료, 설정에서 정리: {exception.describe()}"
        elif exception.fingerprint not in scan.confirmed:
            text = (
                "예외 미확인: `anvyc mcp baseline` 미리보기 뒤 사용자가 터미널에서 "
                f"`--apply` — {exception.describe()}"
            )
        else:
            continue
        notices.append((exception.index, text))
    notices += [
        (error.index, f"예외 형식 오류(#{error.index}): {error.problem}")
        for error in scan.exceptions.errors
        if error.vanta is vanta
    ]
    return [text for _, text in sorted(notices)]


@dataclass(frozen=True)
class ChangeRow:
    """변화 하나를 화면과 JSON 에 보이는 값. 파일에서 온 글자는 printable 을 거쳤다."""

    kinds: tuple[ChangeKind, ...]
    entry_id: str
    transport: str
    executable: str | None
    # 2 이상이면 실행 정보가 다른 등록이 합쳐졌고 executable 은 그중 하나다
    launch_count: int
    op_dependent: bool
    vanta: bool
    state_before: str | None
    state_after: str | None
    # `/mcp` 끔이 풀린 프로젝트 경로
    enabled_in: tuple[str, ...]
    needs_confirmation: bool


@dataclass(frozen=True)
class BaselinePlan:
    """기록하면 저장될 내용과, 그 전에 사람이 봐야 할 것."""

    diff: InventoryDiff
    exceptions_to_confirm: tuple[McpException, ...]
    # 기록하면 확인 기록에서 빠질 지문
    exceptions_to_drop: tuple[str, ...]
    needs_confirmation: bool
    failures: tuple[ReadFailure, ...]
    skipped_paths: tuple[str, ...]
    new_baseline: Baseline

    @property
    def rows(self) -> list[ChangeRow]:
        return [_row(change) for change in self.diff.changes]

    @property
    def confirm_items(self) -> list[str]:
        """사람이 확인할 목록. 화면에 표시가 붙은 것과 같은 글자, 같은 순서다."""
        marked = [row.entry_id for row in self.rows if row.needs_confirmation]
        return marked + [exception.describe() for exception in self.exceptions_to_confirm]

    @property
    def dropped(self) -> list[str]:
        """빠질 예외의 지문 앞부분. 기준값에는 지문만 있어 이름을 보일 수 없다."""
        return [printable(fingerprint[:12]) for fingerprint in self.exceptions_to_drop]


def plan_update(scan: McpScan, *, now: datetime) -> BaselinePlan:
    """스캔을 기록하는 계획. 읽지 못한 것이 있어도 만들고, 기록할지는 부른 쪽이 정한다."""
    previous = scan.load.baseline
    diff = diff_inventory(previous, scan.inventory)
    unreadable = scan.exceptions.unreadable_files
    confirmed = scan.confirmed
    to_confirm: tuple[McpException, ...] = ()
    # 못 읽은 설정에서는 지운 예외와 못 본 예외를 구분할 수 없어 확인 기록을 그대로 둔다(D23)
    if not unreadable:
        live = {e.fingerprint: e for e in scan.exceptions.valid if not e.is_expired(scan.today)}
        to_confirm = tuple(e for key, e in live.items() if key not in confirmed)
        confirmed = frozenset(live)
    stamp = now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return BaselinePlan(
        diff=diff,
        exceptions_to_confirm=to_confirm,
        exceptions_to_drop=tuple(sorted(scan.confirmed - confirmed)),
        needs_confirmation=any(c.attention for c in diff.changes) or bool(to_confirm),
        failures=(
            *scan.inventory.failures,
            *(ReadFailure(path, "exceptions", ()) for path in unreadable),
        ),
        skipped_paths=scan.inventory.skipped_paths,
        new_baseline=Baseline(
            salt=scan.salt,
            created_at=stamp if previous is None else previous.created_at,
            updated_at=stamp,
            anvyc_version=__version__,
            hostname=_hostname_short(),
            entries=_entries_to_record(previous, scan.inventory),
            confirmed_exceptions=confirmed,
        ),
    )


def _entries_to_record(previous: Baseline | None, inv: Inventory) -> dict[str, McpEntry]:
    """지금 읽은 등록과, 읽지 못해 이전 기록을 그대로 두는 등록."""
    before = {} if previous is None else previous.entries
    withheld = {e.entry_id for e in inv.entries if e.state is State.UNREADABLE}
    unread = tuple(prefix for failure in inv.failures for prefix in failure.entry_prefixes)
    entries = {k: old for k, old in before.items() if k in withheld or k.startswith(unread)}
    # 못 읽은 파일 아래라도 지금 읽힌 것은 화면에 보인 값으로 기록한다
    for entry in inv.entries:
        if entry.entry_id in withheld:
            continue
        old = before.get(entry.entry_id)
        # 비교(diff_inventory)와 같은 기준이다. 거기서 모른다고 넘긴 끔 기록을 빼면 다시 켜져도 모른다
        known = inv.claude_project_paths.get(entry.profile, frozenset())
        off = set() if old is None else set(old.disabled_in) - known
        if off:
            entry = replace(entry, disabled_in=tuple(sorted(off.union(entry.disabled_in))))
        entries[entry.entry_id] = entry
    return entries


def plan_to_json(
    plan: BaselinePlan, *, status: BaselineStatus, applied: bool, refused: str | None
) -> dict[str, object]:
    """계획과 그 결과. status 는 기록하기 전의 기준값 상태다."""
    return {
        "baseline_status": status.value,
        "changes": [{**asdict(row), "kinds": [k.value for k in row.kinds]} for row in plan.rows],
        "exceptions": {
            "to_confirm": [exception.describe() for exception in plan.exceptions_to_confirm],
            "to_drop": plan.dropped,
        },
        "skipped_paths": [printable(path) for path in plan.skipped_paths],
        "read_failures": [{"path": printable(f.path), "role": f.role} for f in plan.failures],
        "needs_confirmation": plan.needs_confirmation,
        "applied": applied,
        "refused": refused,
    }


def _row(change: EntryChange) -> ChangeRow:
    entry = change.after or change.before
    # 변화에는 전과 후 중 하나가 반드시 있다
    assert entry is not None
    return ChangeRow(
        kinds=change.kinds,
        entry_id=printable(change.entry_id),
        # 사라진 등록의 값은 기준값 파일에서 와서 수집할 때의 printable 을 거치지 않았다
        transport=printable(entry.transport),
        executable=_executable(entry),
        launch_count=len(entry.launch_fps),
        op_dependent=entry.op_dependent,
        vanta=entry.vanta_related,
        state_before=None if change.before is None else change.before.state.value,
        state_after=None if change.after is None else change.after.state.value,
        enabled_in=tuple(map(printable, change.enabled_in)),
        needs_confirmation=change.attention,
    )


def _executable(entry: McpEntry) -> str | None:
    """실행 파일 이름이나 원격 호스트. 원문을 저장하지 않은 명령은 `(숨김)`."""
    command = "(숨김)" if entry.command_hash is not None else None
    if entry.command is not None:
        command = entry.command.rsplit("/", 1)[-1]
    stdio = entry.transport == "stdio"
    # 종류와 값이 어긋난 등록은 있는 쪽을 보인다
    shown = (command or entry.url_host) if stdio else (entry.url_host or command)
    return printable(shown) if shown else None
