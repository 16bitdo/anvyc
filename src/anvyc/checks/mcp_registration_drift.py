"""로컬 MCP 등록이 사람이 확인한 기준값에서 달라졌는지 본다.

WARNING 은 자동 실행을 멈추므로 주의 대상의 변화와 못 믿게 된 기준값에만 쓴다.
"""
from __future__ import annotations

from pathlib import Path

from anvyc.checks.base import CheckContext, CheckResult, Severity
from anvyc.core.mcp_baseline import (
    CHANGE_LABEL,
    BaselineStatus,
    ChangeKind,
    EntryChange,
    diff_inventory,
)
from anvyc.core.mcp_exceptions import applicable_exception, is_vanta_exception
from anvyc.core.mcp_model import printable
from anvyc.core.mcp_scan import SUGGEST_RECORD, McpScan, scan_for_doctor

_BASELINE_PROBLEM = {
    BaselineStatus.VANISHED: "기준값 사라짐 — 사용자가 확인 후 다시 기록",
    BaselineStatus.CORRUPT: "기준값 손상",
}


class McpRegistrationDriftCheck:
    name = "mcp-registration-drift"

    def run(self, ctx: CheckContext) -> list[CheckResult]:
        scan = scan_for_doctor(ctx)
        results: list[CheckResult] = []
        problem = _BASELINE_PROBLEM.get(scan.load.status)
        if problem is not None:
            results.append(self._result(Severity.WARNING, problem, scan.load.path))
        results += self._changes(scan)
        results += self._read_failures(scan)
        results += self._exception_notices(scan)
        return results

    def _result(
        self, severity: Severity, message: str, location: str | Path | None = None
    ) -> CheckResult:
        # 이름·경로는 설정과 기준값에서 온 글자라 제어 문자·서로게이트가 있을 수 있다
        return CheckResult(
            check_name=self.name,
            severity=severity,
            message=printable(message),
            location=None if location is None else Path(printable(str(location))),
            suggestion=SUGGEST_RECORD if severity is Severity.WARNING else None,
        )

    def _changes(self, scan: McpScan) -> list[CheckResult]:
        diff = diff_inventory(scan.load.baseline, scan.inventory)
        results: list[CheckResult] = []
        unseen = local = 0
        for change in diff.changes:
            # 기준값이 없으면 주의 대상만 하나씩 알리고 나머지는 수만 센다
            if diff.first_seen and not change.attention:
                unseen += 1
                local += change.after is not None and change.after.transport == "stdio"
                continue
            result = self._change(scan, change)
            if result is not None:
                results.append(result)
        if unseen:
            message = (
                f"기준값 없음: 현재 {unseen}건(로컬 {local}건) 미확인, "
                "`anvyc mcp baseline` 으로 확인 후 `--apply`"
            )
            results.append(self._result(Severity.INFO, message, scan.load.path))
        return results

    def _change(self, scan: McpScan, change: EntryChange) -> CheckResult | None:
        # 꺼짐 방향 변화는 미리보기에만 보인다
        labels = [CHANGE_LABEL[k] for k in change.kinds if k is not ChangeKind.DISABLED]
        entry = change.before if change.after is None else change.after
        if not labels or entry is None:
            return None
        message = f"{' · '.join(labels)}: {change.entry_id}"
        severity = Severity.INFO
        if change.attention:
            exception = applicable_exception(
                entry, scan.exceptions, confirmed=scan.confirmed, today=scan.today
            )
            if exception is not None:
                message += f" — 승인 예외(만료 {exception.expires_on.isoformat()})"
            else:
                severity = Severity.WARNING
                if entry.vanta_related:
                    message += " — vanta-local-mcp 도 확인"
        return self._result(severity, message, entry.source)

    def _read_failures(self, scan: McpScan) -> list[CheckResult]:
        results: list[CheckResult] = []
        for failure in scan.inventory.failures:
            kind = "원본" if failure.role == "source" else "상태 파일"
            message = f"미확인: 읽지 못함({kind})"
            results.append(self._result(Severity.INFO, message, failure.path))
        return results

    def _exception_notices(self, scan: McpScan) -> list[CheckResult]:
        """Vanta 가 아닌 예외의 안내. 적힌 순서대로 예외마다 한 줄이다."""
        notices: list[tuple[int, str]] = []
        for exception in scan.exceptions.valid:
            if is_vanta_exception(exception, scan.inventory):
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
            if not error.vanta
        ]
        return [self._result(Severity.INFO, text) for _, text in sorted(notices)]
