"""MCP 수집 대상 프로젝트의 경로 판정 — 파일 시스템에 닿지 않는다."""
from __future__ import annotations

import os
from pathlib import Path

# 접근하면 OS 권한 창이 뜨는 홈 아래 폴더
_PROTECTED_UNDER_HOME = (
    ("Desktop",),
    ("Documents",),
    ("Downloads",),
    ("Library", "Mobile Documents"),
)


def _parts(path: str | Path) -> tuple[str, ...]:
    # `..` 를 글자로만 접는다. 그대로 두면 dev/../Documents 가 보호 판정을 빠져나간다
    return Path(os.path.normpath(path)).parts


def _under_home(parts: tuple[str, ...], home: Path) -> tuple[str, ...] | None:
    base = _parts(home)
    return parts[len(base) :] if parts[: len(base)] == base else None


def is_protected_path(path: str, home: Path) -> bool:
    parts = _parts(path)
    if parts[:2] == ("/", "Volumes"):
        return True
    rest = _under_home(parts, home)
    if rest is None:
        return False
    return any(rest[: len(p)] == p for p in _PROTECTED_UNDER_HOME)


def is_skipped_project(path: str, home: Path) -> bool:
    """홈 밖이거나 보호 폴더 아래면 stat 도 하지 않는다."""
    return _under_home(_parts(path), home) is None or is_protected_path(path, home)
