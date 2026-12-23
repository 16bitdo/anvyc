"""MCP 점검들이 함께 쓰는 스캔 — 기준값·현재 목록·예외를 doctor 한 번에 한 번 읽는다."""
from __future__ import annotations

import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from anvyc.checks.base import CheckContext, CheckResult, Severity
from anvyc.core.mcp_baseline import BaselineLoad, BaselineStatus, load_baseline
from anvyc.core.mcp_exceptions import ExceptionsLoad, is_vanta_exception, load_exceptions
from anvyc.core.mcp_inventory import InventoryPaths, collect
from anvyc.core.mcp_model import Inventory, printable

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
