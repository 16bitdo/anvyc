"""MCP 등록 기준값 파일 — 머신 로컬 읽기와 원자적 기록.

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

from anvyc.core.mcp_model import McpEntry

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
