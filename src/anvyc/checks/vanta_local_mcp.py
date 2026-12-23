"""지금 접근 정책이 허용하지 않는 Vanta MCP 경로가 켜져 있는지 본다.

켜진 로컬 Vanta 는 기준값·예외 파일이 어떤 상태여도 WARNING 이다(자동 실행을 멈춘다).
기준값은 예외가 확인됐는지에만 쓴다. 모르면 INFO "미확인", 꺼져 있으면 말하지 않는다.
"""
from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

from anvyc.checks.base import CheckContext, CheckResult, Severity
from anvyc.core.mcp_exceptions import McpException, applicable_exception
from anvyc.core.mcp_model import OFF_STATES, McpEntry, PluginFact, State
from anvyc.core.mcp_projects import merge_by_project
from anvyc.core.mcp_scan import McpScan, exception_notices, scan_for_doctor, scan_result

SUGGEST_BLOCK = (
    "차단 위치: Claude 는 프로필 settings.json 의 deniedMcpServers(serverName·serverCommand "
    "두 항목), Codex 는 config.toml 의 enabled = false. 사용자가 직접 고친다."
)

_POLICY = "Vanta 접근 정책: 접근 경로 아님, 켜려면 예외 승인"
_REMOTE = ("http", "sse")


def _by_reach(registrations: Iterable[McpEntry]) -> list[McpEntry]:
    """Vanta 등록을 로컬과 원격으로 나눠 따로 합친다. entry_id 순이고 같은 id 면 로컬이 먼저다.

    클론·worktree 를 한데 합치면 대표의 transport 만 남아 켜진 로컬이 원격 뒤에 가려진다.
    """
    vanta = [e for e in registrations if e.vanta_related]
    local = merge_by_project(e for e in vanta if e.transport not in _REMOTE)
    remote = merge_by_project(e for e in vanta if e.transport in _REMOTE)
    return sorted([*local, *remote], key=lambda e: e.entry_id)


def _approved(exception: McpException) -> str:
    return f"승인 예외(만료 {exception.expires_on.isoformat()})"


class VantaLocalMcpCheck:
    name = "vanta-local-mcp"

    def run(self, ctx: CheckContext) -> list[CheckResult]:
        scan = scan_for_doctor(ctx)
        vanta = _by_reach(scan.inventory.registrations)
        results = [r for e in vanta if (r := self._entry(scan, e)) is not None]
        results += self._plugins(scan)
        results += self._read_failures(scan, vanta)
        results += [
            self._result(Severity.INFO, text) for text in exception_notices(scan, vanta=True)
        ]
        results += [
            self._result(Severity.INFO, f"작업 폴더 설정의 예외는 무시함: {path}", path)
            for path in scan.exceptions.ignored_files
        ]
        results += [
            self._result(
                Severity.INFO, f"홈 설정을 읽지 못해 예외를 적용하지 않음: {path}", path
            )
            for path in scan.exceptions.unreadable_files
        ]
        return results

    def _result(
        self, severity: Severity, message: str, location: str | Path | None = None
    ) -> CheckResult:
        return scan_result(self.name, severity, message, location, suggestion=SUGGEST_BLOCK)

    def _entry(self, scan: McpScan, entry: McpEntry) -> CheckResult | None:
        if entry.state is State.UNREADABLE:
            return self._result(Severity.INFO, f"미확인: {entry.entry_id}", entry.source)
        local = entry.transport not in _REMOTE
        if entry.state in OFF_STATES:
            # Codex 는 끄는 수단이 enabled 하나뿐이라 겹을 따지지 않는다
            layers = sum(reason.startswith("deny:") for reason in entry.blocked_by)
            if not (local and entry.client == "claude" and entry.state is State.BLOCKED):
                return None
            if layers != 1:
                return None
            message = (
                f"차단이 한 겹만 남음: {entry.entry_id} — "
                "deniedMcpServers 에 serverName·serverCommand 두 항목을 둔다"
            )
            return self._result(Severity.INFO, message, entry.source)
        exception = applicable_exception(
            entry, scan.exceptions, confirmed=scan.confirmed, today=scan.today
        )
        if exception is not None:
            message = f"{_approved(exception)}: {entry.entry_id}"
            return self._result(Severity.INFO, message, entry.source)
        if local:
            message = f"로컬 Vanta MCP 켜짐({entry.state.value}): {entry.entry_id}"
            return self._result(Severity.WARNING, message, entry.source)
        return self._result(Severity.INFO, f"{_POLICY} — {entry.entry_id}", entry.source)

    def _plugins(self, scan: McpScan) -> list[CheckResult]:
        """프로젝트 설정의 플러그인은 프로필 수만큼 나오므로 같은 파일의 같은 판정을 묶는다."""
        profiles: dict[tuple[str, str, str], set[str]] = {}
        for fact in scan.inventory.plugins:
            if fact.enabled:
                key = (fact.plugin_id, fact.source, self._plugin_head(scan, fact))
                profiles.setdefault(key, set()).add(fact.profile)
        return [
            self._result(
                Severity.INFO,
                f"{head}플러그인 {plugin_id} ({', '.join(sorted(names))})",
                source,
            )
            for (plugin_id, source, head), names in sorted(profiles.items())
        ]

    def _plugin_head(self, scan: McpScan, fact: PluginFact) -> str:
        exception = applicable_exception(
            fact, scan.exceptions, confirmed=scan.confirmed, today=scan.today
        )
        return f"{_POLICY} — " if exception is None else f"{_approved(exception)}: "

    def _read_failures(self, scan: McpScan, vanta: list[McpEntry]) -> list[CheckResult]:
        """읽지 못한 파일에 Vanta 등록이 있었는지는 알 수 없다. 파일마다 한 줄이다."""
        unread = [e.entry_id for e in vanta if e.state is State.UNREADABLE]
        paths: dict[str, None] = {}
        for failure in scan.inventory.failures:
            # 상태 파일 실패는 "미확인" 항목이 이미 나왔으면 되풀이하지 않는다.
            # 원본이기도 해서(managedMcpServers·enabledPlugins) 항목이 없으면 알려야 한다
            if failure.role == "state" and any(
                i.startswith(failure.entry_prefixes) for i in unread
            ):
                continue
            paths[failure.path] = None
        message = "미확인: 읽지 못함 — Vanta 등록 여부 판정 불가"
        return [self._result(Severity.INFO, message, path) for path in paths]
