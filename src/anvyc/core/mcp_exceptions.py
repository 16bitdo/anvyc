"""MCP 승인 예외 — 홈 설정에서만 읽어 검증·지문·일치를 판정한다.

예외는 경고를 낮추는 장치라서 애매하면 적용하지 않는다.
결과의 화면용 글자에는 `reason` 과 그 밖의 설정 값을 되풀이하지 않는다.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from dataclasses import asdict, dataclass
from datetime import date, datetime
from pathlib import Path

import yaml

from anvyc.core.config import (
    YAML_LOAD_ERRORS,
    _deep_merge,
    _overlay_path,
    _resolve_overlay,
)
from anvyc.core.mcp_facts import is_vanta
from anvyc.core.mcp_model import Inventory, McpEntry, PluginFact, printable

_SCOPES = ("user", "local", "project", "managed")
# 등록이 실제로 갖는 범위. 여기 없는 범위를 적은 예외는 아무것에도 맞지 않는다
_CLIENT_SCOPES = {
    "claude": _SCOPES,
    "codex": ("user", "project"),
    "cursor": ("user", "project"),
    "claude-desktop": ("user",),
}
_PLUGIN_SCOPES = ("user", "project", "managed")
_OPTIONAL = ("profile", "scope", "project", "name", "plugin")
_KEYS = frozenset({"client", "reason", "approved_on", "expires_on", *_OPTIONAL})
_DATE_SHAPE = re.compile(r"\d{4}-\d{2}-\d{2}", re.ASCII)


@dataclass(frozen=True)
class McpException:
    """검증을 통과한 예외 하나. 확인 기록이 있어야 효력이 있다."""

    index: int
    client: str
    profile: str | None
    scope: str | None
    project: str | None
    name: str | None
    plugin: str | None
    reason: str
    approved_on: date
    expires_on: date

    @property
    def fingerprint(self) -> str:
        data = {
            key: value.isoformat() if isinstance(value, date) else value
            for key, value in asdict(self).items()
            if key != "index" and value is not None
        }
        text = json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        # 짝 없는 서로게이트가 든 YAML 에도 멈추지 않는다
        return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()

    def is_expired(self, today: date) -> bool:
        return today > self.expires_on

    def matches_entry(self, e: McpEntry) -> bool:
        # plugin 예외는 name 이 None 이라 여기서 걸러진다
        return (
            self.name == e.name
            and self.client == e.client
            and self.profile in (None, e.profile)
            and self.scope in (None, e.scope)
            and (
                self.project is None
                or self.project == e.project_key
                or self.project in e.project_paths
            )
        )

    def matches_plugin(self, f: PluginFact) -> bool:
        return (
            self.plugin == f.plugin_id
            and self.client == f.client
            and self.profile in (None, f.profile)
            and self.scope in (None, f.scope)
            and self.project in (None, f.project)
        )

    def describe(self) -> str:
        """대상과 만료일. 사유는 넣지 않는다."""
        parts = [self.client]
        for key in ("name", "plugin", "profile", "scope", "project"):
            value = getattr(self, key)
            if value is not None:
                parts.append(f"{key}={printable(value)}")
        return f"{' '.join(parts)} (만료 {self.expires_on.isoformat()})"


@dataclass(frozen=True)
class ExceptionError:
    """적용하지 않은 예외 항목. index 0 은 목록 자체의 오류다."""

    index: int
    problem: str
    target: str
    vanta: bool


@dataclass(frozen=True)
class ExceptionsLoad:
    valid: tuple[McpException, ...]
    errors: tuple[ExceptionError, ...]
    ignored_files: tuple[str, ...]
    unreadable_files: tuple[str, ...]


class _InvalidError(Exception):
    """항목 검증 실패. 메시지에는 설정 값을 담지 않는다."""


def _read_config(path: Path) -> dict[str, object] | None:
    """없으면 빈 매핑, 있는데 못 읽으면 None."""
    try:
        # 일반 파일이 아니면 열지 않는다. FIFO 는 여는 것만으로 멈춘다
        if not stat.S_ISREG(path.stat().st_mode):
            return None
        with path.open(encoding="utf-8") as handle:
            data = yaml.safe_load(handle)
    except (FileNotFoundError, NotADirectoryError):
        # 끊긴 링크는 없는 파일이 아니다. overlay 라면 기본 목록을 대체했어야 한다
        return None if path.is_symlink() else {}
    except (OSError,) + YAML_LOAD_ERRORS:
        return None
    if data is None:
        return {}
    return data if isinstance(data, dict) else None


def _listed(config: dict[str, object]) -> object:
    doctor = config.get("doctor")
    return doctor.get("mcp_exceptions") if isinstance(doctor, dict) else None


def _text(item: dict[object, object], key: str) -> str:
    value = item.get(key)
    if not isinstance(value, str) or not value.strip():
        raise _InvalidError(f"{key}: 비지 않은 문자열이어야 한다")
    return value


def _date(item: dict[object, object], key: str) -> date:
    value = item.get(key)
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    # fromisoformat 만 쓰면 3.11 부터 20261215·2026-W51-2 도 통과한다
    if isinstance(value, str) and _DATE_SHAPE.fullmatch(value):
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    raise _InvalidError(f"{key}: YYYY-MM-DD 날짜여야 한다")


def _parse(index: int, item: dict[object, object]) -> McpException:
    for key in item:
        if not isinstance(key, str):
            raise _InvalidError("문자열이 아닌 키")
        if key not in _KEYS:
            # `reason:사유` 처럼 콜론 뒤 공백을 빠뜨리면 값까지 키가 된다
            head = key.partition(":")[0]
            # 따옴표 없는 사유의 쉼표 뒤 글자는 값 없는 키가 된다. 사유는 화면에 내지 않는다
            if item[key] is None and head not in _KEYS:
                raise _InvalidError(
                    "값이 없는 모르는 키가 있다(사유에 쉼표가 있으면 따옴표로 감싼다)"
                )
            raise _InvalidError(f"알 수 없는 키: {printable(head)}")
    client = _text(item, "client")
    if client not in _CLIENT_SCOPES:
        raise _InvalidError(f"client: {'·'.join(_CLIENT_SCOPES)} 중 하나여야 한다")
    # 값이 빈 키를 없는 것으로 보면 예외가 넓어지므로, 키가 있으면 값을 요구한다
    given = {key: _text(item, key) for key in _OPTIONAL if key in item}
    if ("name" in given) == ("plugin" in given):
        raise _InvalidError("name·plugin: 둘 중 정확히 하나가 필요하다")
    if "plugin" in given and client != "claude":
        raise _InvalidError("plugin: client 가 claude 일 때만 쓴다")
    if "scope" in given and given["scope"] not in _SCOPES:
        raise _InvalidError(f"scope: {'·'.join(_SCOPES)} 중 하나여야 한다")
    scope = given.get("scope")
    allowed = _PLUGIN_SCOPES if "plugin" in given else _CLIENT_SCOPES[client]
    if scope is not None and scope not in allowed:
        raise _InvalidError(f"scope: 이 대상에는 {'·'.join(allowed)} 만 있다")
    if "project" in given:
        if not given["project"].startswith("/"):
            raise _InvalidError("project: 절대경로여야 한다")
        if scope in ("user", "managed") or client == "claude-desktop":
            raise _InvalidError("project: scope 가 local·project 인 등록에만 쓴다")
    # 프로필 구분이 없는 등록은 `-` 로 저장된다
    unprofiled = client in ("cursor", "claude-desktop") or scope == "managed"
    if unprofiled and given.get("profile", "-") != "-":
        raise _InvalidError("profile: 이 대상에는 프로필이 없다")
    reason = _text(item, "reason")
    approved_on = _date(item, "approved_on")
    expires_on = _date(item, "expires_on")
    if expires_on < approved_on:
        raise _InvalidError("expires_on: approved_on 보다 앞설 수 없다")
    return McpException(
        index=index,
        client=client,
        profile=given.get("profile"),
        scope=given.get("scope"),
        project=given.get("project"),
        name=given.get("name"),
        plugin=given.get("plugin"),
        reason=reason,
        approved_on=approved_on,
        expires_on=expires_on,
    )


def _error(index: int, item: object, problem: str) -> ExceptionError:
    if not isinstance(item, dict):
        return ExceptionError(index, problem, "-", False)
    name = item.get("name")
    # 문자열이 아닌 값은 글자로 바꾸지 않는다. 아주 큰 정수는 str() 이 ValueError 를 낸다
    target = next(
        (v for v in (name, item.get("plugin")) if isinstance(v, str) and v), None
    )
    return ExceptionError(
        index=index,
        problem=problem,
        target="-" if target is None else printable(target),
        vanta="plugin" in item or (isinstance(name, str) and is_vanta(name)),
    )


def _validate(listed: object) -> tuple[list[McpException], list[ExceptionError]]:
    valid: list[McpException] = []
    errors: list[ExceptionError] = []
    if listed is None:
        return valid, errors
    if not isinstance(listed, list):
        return valid, [ExceptionError(0, "doctor.mcp_exceptions: 목록이어야 한다", "-", False)]
    for index, item in enumerate(listed, start=1):
        if not isinstance(item, dict):
            errors.append(_error(index, item, "항목이 매핑이 아니다"))
            continue
        try:
            valid.append(_parse(index, item))
        except _InvalidError as exc:
            errors.append(_error(index, item, str(exc)))
    return valid, errors


def _home_files(home: Path) -> tuple[Path, Path]:
    base = home / ".anvyc" / "anvyc.yaml"
    # _resolve_overlay 는 폴더·끊긴 링크를 없는 것으로 넘기므로 이름만 같게 만든다
    return base, _overlay_path(base)


def _cwd_files(cwd: Path | None) -> list[Path]:
    try:
        folder = Path.cwd() if cwd is None else cwd
    except OSError:  # 장기 실행 프로세스의 작업 폴더가 지워진 경우
        return []
    files: list[Path] = []
    for base in (folder / "anvyc.yaml", folder / ".anvyc" / "anvyc.yaml"):
        files.append(base)
        try:
            overlay = _resolve_overlay(base)
        except OSError:
            continue
        if overlay is not None:
            files.append(overlay)
    return files


def load_exceptions(*, home: Path | None = None, cwd: Path | None = None) -> ExceptionsLoad:
    """홈 설정의 예외를 읽는다. 작업 폴더 쪽 예외는 파일 이름만 알린다 (D13)."""
    home_files = _home_files(Path.home() if home is None else home)
    base, overlay = (_read_config(path) for path in home_files)
    unreadable = [
        path for path, data in zip(home_files, (base, overlay), strict=True) if data is None
    ]
    valid: list[McpException] = []
    errors: list[ExceptionError] = []
    if base is not None and overlay is not None:
        try:
            merged = _deep_merge(base, overlay)
        except RecursionError:  # 두 파일에 자기를 가리키는 매핑이 같은 키로 있다
            unreadable = list(home_files)
        else:
            valid, errors = _validate(_listed(merged))

    # realpath 는 resolve() 와 달리 3.11·3.12 의 링크 고리에서도 예외를 내지 않는다
    own = {os.path.realpath(path) for path in home_files}
    ignored = [
        path
        for path in _cwd_files(cwd)
        if os.path.realpath(path) not in own and _listed(_read_config(path) or {})
    ]
    return ExceptionsLoad(
        valid=tuple(valid),
        errors=tuple(errors),
        ignored_files=tuple(printable(str(path)) for path in ignored),
        unreadable_files=tuple(printable(str(path)) for path in unreadable),
    )


def applicable_exception(
    target: McpEntry | PluginFact,
    load: ExceptionsLoad,
    *,
    confirmed: frozenset[str],
    today: date,
) -> McpException | None:
    """확인됐고 만료되지 않았고 일치하는 첫 예외."""
    for exc in load.valid:
        if exc.fingerprint not in confirmed or exc.is_expired(today):
            continue
        if isinstance(target, McpEntry):
            matched = exc.matches_entry(target)
        else:
            matched = exc.matches_plugin(target)
        if matched:
            return exc
    return None


def is_vanta_exception(exc: McpException, inv: Inventory) -> bool:
    """이 예외의 안내를 Vanta 점검이 맡는지."""
    if exc.plugin is not None or (exc.name is not None and is_vanta(exc.name)):
        return True
    return any(e.vanta_related and exc.matches_entry(e) for e in inv.entries)
