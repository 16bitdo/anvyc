"""MCP 수집이 설정 파일을 읽는 방법.

못 읽은 파일은 없는 것으로 넘기지 않고 ReadFailure 로 모은다.
"""
from __future__ import annotations

import json
import os
import stat
import tomllib
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from anvyc.core.mcp_model import ReadFailure


@dataclass(frozen=True)
class Document:
    """설정 하나. 없는 파일은 빈 설정이고, 못 읽은 파일은 failed 다."""

    path: Path
    data: Mapping[str, object] = field(default_factory=dict)
    failed: bool = False


def _parse_toml(data: bytes) -> object:
    return tomllib.loads(data.decode("utf-8-sig"))


def present(path: Path) -> bool:
    """파일이 없다고 확인되지 않으면 있는 것으로 본다. 못 보는 것은 읽을 때 실패로 남는다."""
    try:
        os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True
    return True


class Files:
    """수집 한 번 동안 파일마다 한 번만 읽고, 읽기 실패를 모은다."""

    def __init__(self, sleep: Callable[[float], None], retry_delay: float) -> None:
        self._sleep = sleep
        self._retry_delay = retry_delay
        self._documents: dict[Path, Document] = {}
        self._failures: dict[tuple[str, str], dict[str, None]] = {}

    def read_json(self, path: Path, role: str, *prefixes: str) -> Document:
        """못 읽으면 id 가 prefixes 로 시작하는 항목의 실패로 남긴다."""
        return self._read(path, json.loads, role, prefixes)

    def read_toml(self, path: Path, role: str, *prefixes: str) -> Document:
        """read_json 과 같은 규칙으로 TOML 을 읽는다."""
        return self._read(path, _parse_toml, role, prefixes)

    def _read(
        self, path: Path, parse: Callable[[bytes], object], role: str, prefixes: Iterable[str]
    ) -> Document:
        if path not in self._documents:
            self._documents[path] = self._load(path, parse)
        document = self._documents[path]
        if document.failed:
            self.fail(path, role, *prefixes)
        return document

    def _load(self, path: Path, parse: Callable[[bytes], object]) -> Document:
        for attempt in range(2):
            if attempt:
                # 다른 프로그램이 고쳐 쓰는 중에 읽었을 수 있다
                self._sleep(self._retry_delay)
            try:
                mode = os.stat(path).st_mode
            except (FileNotFoundError, NotADirectoryError):
                return Document(path)
            except OSError:
                continue
            # FIFO 는 여는 것만으로 멈추거나 비밀 관리 도구의 승인 창을 띄운다
            if not stat.S_ISREG(mode):
                break
            try:
                data = parse(path.read_bytes())
            # ValueError 는 문법·UTF-8 오류, RecursionError 는 깊게 겹친 값
            except (OSError, ValueError, RecursionError):
                continue
            if isinstance(data, dict):
                return Document(path, data)
        return Document(path, failed=True)

    def fail(self, path: str | Path, role: str, *prefixes: str) -> None:
        """실패를 (경로, role) 마다 한 건으로 모은다."""
        self._failures.setdefault((str(path), role), {}).update(dict.fromkeys(prefixes))

    def has_source_failure(self, path: Path) -> bool:
        return (str(path), "source") in self._failures

    def failures(self) -> tuple[ReadFailure, ...]:
        return tuple(
            ReadFailure(path, role, tuple(prefixes))
            for (path, role), prefixes in self._failures.items()
        )
