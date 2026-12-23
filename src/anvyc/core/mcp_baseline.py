"""MCP 등록 기준값 — 머신 로컬 읽기·원자적 기록과, 현재 목록과의 비교.

못 믿을 파일은 `CORRUPT` 로 돌린다. 그러면 비교 쪽이 빈 기준값과 비교해 경고가 줄지 않는다.
"""
from __future__ import annotations

import contextlib
import json
import os
import stat
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from anvyc.core.mcp_model import OFF_STATES, Inventory, McpEntry, State, state_rank

SCHEMA = 1


class BaselineStatus(StrEnum):
    """기준값 파일을 읽은 결과."""

    OK = "ok"
    ABSENT = "absent"
    VANISHED = "vanished"
    CORRUPT = "corrupt"


@dataclass(frozen=True)
class Baseline:
    """사람이 확인해 기록한 등록 목록과 예외 지문."""

    salt: str
    created_at: str
    updated_at: str
    anvyc_version: str
    hostname: str
    entries: Mapping[str, McpEntry]
    confirmed_exceptions: frozenset[str]

    def to_json(self) -> dict[str, object]:
        return {
            "schema": SCHEMA,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "anvyc_version": self.anvyc_version,
            "hostname": self.hostname,
            "salt": self.salt,
            "entries": {key: value.to_dict() for key, value in self.entries.items()},
            "confirmed_exceptions": sorted(self.confirmed_exceptions),
        }


@dataclass(frozen=True)
class BaselineLoad:
    """baseline 은 status 가 OK 일 때만 있다."""

    status: BaselineStatus
    baseline: Baseline | None
    path: Path


def state_dir() -> Path:
    base = os.environ.get("ANVYC_STATE_DIR")
    return Path(base) if base else Path.home() / ".config" / "anvyc" / "state"


def baseline_path() -> Path:
    return state_dir() / "mcp-baseline.json"


def prev_path(path: Path) -> Path:
    return path.with_name(path.name + ".prev")


def load_baseline(path: Path | None = None) -> BaselineLoad:
    """기준값을 읽는다. 예외를 내지 않는다 — 내면 doctor 전체가 멈춘다."""
    target = baseline_path() if path is None else path
    try:
        try:
            mode = os.stat(target).st_mode
        except FileNotFoundError:
            # 끊긴 링크는 없는 것이 아니라 그 자리에 못 읽을 것이 있는 것이다
            if os.path.lexists(target):
                return BaselineLoad(BaselineStatus.CORRUPT, None, target)
            gone = os.path.lexists(prev_path(target))
            status = BaselineStatus.VANISHED if gone else BaselineStatus.ABSENT
            return BaselineLoad(status, None, target)
        # FIFO 는 여는 것만으로 멈추므로 일반 파일만 연다
        if not stat.S_ISREG(mode):
            return BaselineLoad(BaselineStatus.CORRUPT, None, target)
        baseline = _parse(json.loads(target.read_text(encoding="utf-8")))
    except (OSError, ValueError, RecursionError):
        return BaselineLoad(BaselineStatus.CORRUPT, None, target)
    return BaselineLoad(BaselineStatus.OK, baseline, target)


def save_baseline(baseline: Baseline, path: Path | None = None) -> None:
    """기준값을 바꿔 쓰고 이전 파일은 `.prev` 로 남긴다. 실패하면 기존 파일이 그대로다."""
    target = baseline_path() if path is None else path
    # ensure_ascii 는 경로의 짝 없는 서로게이트 때문에 UTF-8 저장이 멈추지 않게 한다
    text = json.dumps(baseline.to_json(), ensure_ascii=True, indent=2, sort_keys=True) + "\n"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.parent.chmod(0o700)
    temps: list[str] = []
    try:
        new = _write_temp(target, text.encode("utf-8"), temps)
        # 일반 파일이 아니면 남길 내용이 없고, FIFO 는 읽으면 멈춘다
        if target.is_file():
            os.replace(_write_temp(target, target.read_bytes(), temps), prev_path(target))
        os.replace(new, target)
        target.chmod(0o600)
    finally:
        # 자리를 옮긴 임시 파일은 이미 없다
        for temp in temps:
            with contextlib.suppress(OSError):
                os.unlink(temp)


def _write_temp(target: Path, data: bytes, temps: list[str]) -> str:
    """target 옆에 0600 임시 파일을 쓴다. 지울 수 있게 이름을 먼저 temps 에 남긴다."""
    fd, name = tempfile.mkstemp(prefix=target.name + ".", dir=target.parent)
    temps.append(name)
    with os.fdopen(fd, "wb") as fh:
        os.fchmod(fd, 0o600)
        fh.write(data)
        fh.flush()
        os.fsync(fd)
    return name


def _parse(data: object) -> Baseline:
    """저장된 문서를 되살린다. 형식이 다르면 ValueError."""
    if not isinstance(data, dict):
        raise ValueError("기준값이 매핑이 아니다")
    schema = data.get("schema")
    # True == 1, 1.0 == 1 이라 형까지 본다
    if type(schema) is not int or schema != SCHEMA:
        raise ValueError("schema: 모르는 값")
    salt = _text(data, "salt")
    if not salt:
        raise ValueError("salt: 비어 있다")
    # 해시할 때 인코딩이 멈추지 않게 한다. 우리가 만드는 솔트는 hex 다
    if not salt.isascii():
        raise ValueError("salt: ASCII 가 아니다")
    entries = data.get("entries")
    if not isinstance(entries, dict):
        raise ValueError("entries: 매핑이 아니다")
    confirmed = data.get("confirmed_exceptions")
    if not isinstance(confirmed, list) or not all(isinstance(v, str) for v in confirmed):
        raise ValueError("confirmed_exceptions: 문자열 목록이 아니다")
    return Baseline(
        salt=salt,
        created_at=_text(data, "created_at"),
        updated_at=_text(data, "updated_at"),
        anvyc_version=_text(data, "anvyc_version"),
        hostname=_text(data, "hostname"),
        entries={key: McpEntry.from_dict(key, value) for key, value in entries.items()},
        confirmed_exceptions=frozenset(confirmed),
    )


def _text(data: Mapping[str, object], key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str):
        raise ValueError(f"{key}: 문자열이 아니다")
    return value


class ChangeKind(StrEnum):
    """기준값과 달라진 종류. 한 항목의 결과는 이 정의 순서로 담는다."""

    FIRST_SEEN = "first-seen"
    NEW = "new"
    ENABLED = "enabled"
    LAUNCH_CHANGED = "launch-changed"
    OP_ADDED = "op-added"
    BLOCK_REDUCED = "block-reduced"
    KEYS_CHANGED = "keys-changed"
    REMOVED = "removed"
    DISABLED = "disabled"


CHANGE_LABEL: Mapping[ChangeKind, str] = {
    ChangeKind.FIRST_SEEN: "최초 발견(미확인)",
    ChangeKind.NEW: "새 등록",
    ChangeKind.ENABLED: "켜짐 방향 변화",
    ChangeKind.LAUNCH_CHANGED: "실행 정보 변경",
    ChangeKind.OP_ADDED: "op 의존 추가",
    ChangeKind.BLOCK_REDUCED: "차단 겹 줄어듦",
    ChangeKind.KEYS_CHANGED: "env·헤더 키 변경",
    ChangeKind.REMOVED: "사라짐",
    ChangeKind.DISABLED: "꺼짐 방향 변화",
}

# 주의 대상에 생기면 사람이 확인해야 하는 종류
WARNING_KINDS: frozenset[ChangeKind] = frozenset({
    ChangeKind.FIRST_SEEN,
    ChangeKind.NEW,
    ChangeKind.ENABLED,
    ChangeKind.LAUNCH_CHANGED,
    ChangeKind.OP_ADDED,
})


def is_attention(e: McpEntry) -> bool:
    """Vanta 관련이거나 op 에 기대면서 꺼져 있지 않은 등록."""
    off = e.state in OFF_STATES or e.state is State.UNREADABLE
    return (e.vanta_related or e.op_dependent) and not off


@dataclass(frozen=True)
class EntryChange:
    """등록 하나의 변화. 새로 생겼으면 before 가, 사라졌으면 after 가 없다."""

    entry_id: str
    kinds: tuple[ChangeKind, ...]
    before: McpEntry | None
    after: McpEntry | None
    # `/mcp` 끔이 풀린 프로젝트 경로(정렬). state 는 전후가 같아 여기에만 드러난다
    enabled_in: tuple[str, ...] = ()

    @property
    def attention(self) -> bool:
        if self.after is None or not is_attention(self.after):
            return False
        return not WARNING_KINDS.isdisjoint(self.kinds)


@dataclass(frozen=True)
class InventoryDiff:
    """비교 결과. changes 는 entry_id 순이다."""

    changes: tuple[EntryChange, ...]
    first_seen: bool


def diff_inventory(baseline: Baseline | None, inv: Inventory) -> InventoryDiff:
    """현재 목록을 기준값과 비교한다. 기준값이 없으면 전부 최초 발견이다."""
    before = {} if baseline is None else baseline.entries
    added = ChangeKind.FIRST_SEEN if baseline is None else ChangeKind.NEW
    changes: list[EntryChange] = []
    for new in inv.entries:
        # 판정을 보류한 항목은 비교하지 않는다(D11)
        if new.state is State.UNREADABLE:
            continue
        old = before.get(new.entry_id)
        if old is None:
            changes.append(EntryChange(new.entry_id, (added,), None, new))
            continue
        known = inv.claude_project_paths.get(new.profile, frozenset())
        # 경로가 통째로 사라진 것은 정리이지 다시 켠 것이 아니다(D24)
        toggled_on = (set(old.disabled_in) - set(new.disabled_in)) & known
        kinds = _changed_kinds(old, new, toggled_on=bool(toggled_on))
        if kinds:
            changes.append(EntryChange(new.entry_id, kinds, old, new, tuple(sorted(toggled_on))))

    present = {e.entry_id for e in inv.entries}
    unread = tuple(prefix for failure in inv.failures for prefix in failure.entry_prefixes)
    for entry_id, old in before.items():
        if entry_id not in present and not entry_id.startswith(unread):
            changes.append(EntryChange(entry_id, (ChangeKind.REMOVED,), old, None))
    changes.sort(key=lambda c: c.entry_id)
    return InventoryDiff(tuple(changes), baseline is None)


def _changed_kinds(old: McpEntry, new: McpEntry, *, toggled_on: bool) -> tuple[ChangeKind, ...]:
    """양쪽에 다 있는 등록의 변화. toggled_on 은 `/mcp` 끔이 풀린 프로젝트가 있는지다."""
    # 저장된 unreadable 은 순위가 없다. 꺼짐으로 봐야 경고가 줄지 않는다
    old_rank = state_rank(old.state) or 0
    new_rank = state_rank(new.state) or 0
    both_off = old.state in OFF_STATES and new.state in OFF_STATES
    found = (
        (ChangeKind.ENABLED, new_rank > old_rank or toggled_on),
        # 지문이 빠지기만 한 것은 worktree 삭제 등이라 보지 않는다
        (ChangeKind.LAUNCH_CHANGED, bool(set(new.launch_fps) - set(old.launch_fps))),
        (ChangeKind.OP_ADDED, new.op_dependent and not old.op_dependent),
        (ChangeKind.BLOCK_REDUCED, both_off and bool(set(old.blocked_by) - set(new.blocked_by))),
        (
            ChangeKind.KEYS_CHANGED,
            (old.env_keys, old.env_passthrough, old.header_keys)
            != (new.env_keys, new.env_passthrough, new.header_keys),
        ),
        (
            ChangeKind.DISABLED,
            new_rank < old_rank or bool(set(new.disabled_in) - set(old.disabled_in)),
        ),
    )
    return tuple(kind for kind, hit in found if hit)
