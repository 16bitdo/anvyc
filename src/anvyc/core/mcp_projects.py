"""MCP 수집 대상 프로젝트의 경로 판정과 식별자, 경로별 항목 합치기.

경로 판정은 글자만 본다. 식별자 계산은 git 을 실행하지 않고, 건너뛰지 않는 경로의
`.git` 만 읽는다.
"""
from __future__ import annotations

import contextlib
import os
import stat
from collections.abc import Iterable
from dataclasses import replace
from pathlib import Path

from anvyc.core.mcp_model import OFF_STATES, McpEntry, state_rank

# 접근하면 OS 권한 창이 뜨는 홈 아래 폴더
_PROTECTED_UNDER_HOME = (
    ("Desktop",),
    ("Documents",),
    ("Downloads",),
    ("Library", "Mobile Documents"),
)


def _parts(path: str | Path) -> tuple[str, ...]:
    # `..` 를 글자로만 접는다. 그대로 두면 dev/../Documents 가 보호 판정을 빠져나간다
    text = os.path.normpath(path)
    # normpath 는 맨 앞의 `//` 를 남겨 `/Volumes`·홈과의 비교가 빗나간다
    return Path(text[1:] if text.startswith("//") else text).parts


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


def _read_regular(path: Path) -> str:
    # FIFO 는 여는 순간 멈추므로 일반 파일인지 먼저 본다
    if not stat.S_ISREG(os.stat(path).st_mode):
        raise OSError(f"일반 파일이 아니다: {path}")
    return path.read_text(encoding="utf-8")


def _real(path: Path) -> str:
    resolved = path.resolve()
    # 3.13 부터 resolve 는 링크 순환에 예외를 내지 않아 stat 으로 확인한다
    with contextlib.suppress(FileNotFoundError):
        os.stat(resolved)
    return str(resolved)


def _git_common_dir(path: str, home: Path) -> str:
    dot_git = Path(path) / ".git"
    mode = os.stat(dot_git).st_mode
    if stat.S_ISDIR(mode):
        return _real(dot_git)
    content = _read_regular(dot_git).strip()
    target = content.removeprefix("gitdir:").strip()
    # 여러 줄이면 git 도 저장소로 보지 않는다
    if "\n" in content or not content.startswith("gitdir:") or not target:
        return path
    gitdir = Path(path) / target
    if is_skipped_project(str(gitdir), home):
        # 열 수 없으므로 git 의 worktree 배치(<공통>/worktrees/<이름>)를 글자로 푼다
        if Path(os.path.normpath(gitdir)).parent.name == "worktrees":
            return os.path.normpath(gitdir / ".." / "..")
        return os.path.normpath(gitdir)
    try:
        common = _read_regular(gitdir / "commondir").strip()
    except FileNotFoundError:
        return _real(gitdir)
    if not common or "\n" in common:
        return path
    shared = gitdir / common
    if is_skipped_project(str(shared), home):
        return os.path.normpath(shared)
    return _real(shared)


def project_key(path: str, home: Path) -> str:
    """같은 저장소의 worktree 가 함께 쓰는 식별자. 알 수 없으면 경로 그대로."""
    if is_skipped_project(path, home):
        return path
    try:
        return _git_common_dir(path, home)
    # ValueError 는 NUL 문자·깨진 UTF-8, RuntimeError 는 3.11·3.12 의 링크 순환
    except (OSError, ValueError, RuntimeError):
        return path


def _exposure(entry: McpEntry) -> int:
    rank = state_rank(entry.state)
    if rank is None:
        # unreadable 은 꺼짐 계열만 이긴다
        return 1
    return 0 if entry.state in OFF_STATES else rank + 1


def _union(groups: Iterable[tuple[str, ...]]) -> tuple[str, ...]:
    return tuple(sorted({value for group in groups for value in group}))


def _merge(members: list[McpEntry]) -> McpEntry:
    if len(members) == 1:
        return members[0]
    # 마지막 repr 은 앞의 값이 모두 같아도 입력 순서에 기대지 않게 한다
    top = min(
        members,
        key=lambda e: (-_exposure(e), len(e.blocked_by), e.project_paths[:1], repr(e)),
    )
    return replace(
        top,
        project_paths=_union(e.project_paths for e in members),
        launch_fps=_union(e.launch_fps for e in members),
        env_keys=_union(e.env_keys for e in members),
        env_passthrough=_union(e.env_passthrough for e in members),
        header_keys=_union(e.header_keys for e in members),
        disabled_in=_union(e.disabled_in for e in members),
        op_dependent=any(e.op_dependent for e in members),
        vanta_related=any(e.vanta_related for e in members),
    )


def merge_by_project(entries: Iterable[McpEntry]) -> list[McpEntry]:
    """entry_id 가 같은 항목을 가장 열린 것을 대표로 합친다. 처음 나온 순서를 지킨다."""
    groups: dict[str, list[McpEntry]] = {}
    for entry in entries:
        groups.setdefault(entry.entry_id, []).append(entry)
    return [_merge(members) for members in groups.values()]
