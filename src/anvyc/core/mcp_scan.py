"""MCP 점검들이 함께 쓰는 스캔 — 기준값·현재 목록·예외를 doctor 한 번에 한 번 읽는다."""
from __future__ import annotations

import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from anvyc.checks.base import CheckContext
from anvyc.core.mcp_baseline import BaselineLoad, BaselineStatus, load_baseline
from anvyc.core.mcp_exceptions import ExceptionsLoad, load_exceptions
from anvyc.core.mcp_inventory import InventoryPaths, collect
from anvyc.core.mcp_model import Inventory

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
