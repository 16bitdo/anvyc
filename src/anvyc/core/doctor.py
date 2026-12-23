"""Doctor orchestrator.

DESIGN.md §27 참고. 등록된 Check 들을 실행하고 결과를 형식화한다.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from anvyc.checks.account_identity import AccountIdentityActualCheck
from anvyc.checks.adapter_validate import AdapterValidationCheck
from anvyc.checks.aws_account_status import AwsAccountStatusCheck
from anvyc.checks.aws_profile_status import AwsProfileStatusCheck
from anvyc.checks.base import Check, CheckContext, CheckResult, Severity
from anvyc.checks.claude_md_freshness import ClaudeMdFreshnessCheck
from anvyc.checks.codex_bundle_drift import CodexBundleDriftCheck
from anvyc.checks.container_runtime import ContainerRuntimeHealthCheck
from anvyc.checks.cost_aws_explorer_iam import CostAwsExplorerIamCheck
from anvyc.checks.cost_github_pat_scope import CostGithubPatScopeCheck
from anvyc.checks.creds_expiry import CredsExpiryCheck
from anvyc.checks.cross_user import CrossUserCheck
from anvyc.checks.cursor_projects_suggest import CursorProjectsSuggestCheck
from anvyc.checks.hook_integrity import HookIntegrityRiskGateCheck
from anvyc.checks.mcp_extra_importable import McpExtraImportableCheck
from anvyc.checks.mcp_registration_drift import McpRegistrationDriftCheck
from anvyc.checks.mcp_tokens import McpTokensWarnCheck
from anvyc.checks.multi_account_detected import MultiAccountDetectedCheck
from anvyc.checks.op_references import OpReferencesCheck
from anvyc.checks.project_aws_profile import ProjectAwsProfileMappingCheck
from anvyc.checks.project_branch_protection import ProjectBranchProtectionCheck
from anvyc.checks.project_claude_account import ProjectClaudeAccountMappingCheck
from anvyc.checks.project_gh_account import ProjectGhAccountMappingCheck
from anvyc.checks.project_pulumi_backend import ProjectPulumiBackendMappingCheck
from anvyc.checks.ruleset_deploy_drift import RulesetDeployDriftCheck
from anvyc.checks.secret_registry import SecretRegistryValidCheck
from anvyc.checks.session_bridge import SessionBridgeCheck
from anvyc.checks.sops_keys import SopsKeysCheck
from anvyc.checks.tui_extra import TuiExtraImportableCheck
from anvyc.checks.unused_aws_profiles import UnusedAwsProfilesCheck
from anvyc.checks.vanta_local_mcp import VantaLocalMcpCheck
from anvyc.checks.venv_hidden import VenvHiddenFlagCheck
from anvyc.checks.work_cwd_track import WorkCwdTrackWiredCheck
from anvyc.checks.worktree_stale_locks import WorktreeStaleLocksCheck
from anvyc.core.config import build_check_context, load_config, tolerate_unloadable_yaml
from anvyc.core.extras import CombinedExtrasInstall, combined_extras_install


@dataclass
class CheckRun:
    """단일 registry check 의 실행 결과 묶음.

    `name` 은 `_REGISTRY` 의 key (canonical check 이름; `--only/--skip` 인자와 동일).
    `result.check_name` 으로 묶지 않는다 — adapter-validate 같은 wrapper check 는
    하위 adapter 이름으로 result 를 발행하므로 registry key 와 어긋난다(오귀속).
    """

    name: str
    results: list[CheckResult] = field(default_factory=list)

    @property
    def count(self) -> int:
        return len(self.results)

    @property
    def passed(self) -> bool:
        """finding 0건 = 통과(✓)."""
        return not self.results

    @property
    def max_severity(self) -> Severity | None:
        """가장 심각한 finding 의 severity (없으면 None)."""
        if not self.results:
            return None
        return max((r.severity for r in self.results), key=lambda s: s.rank)


@dataclass
class DoctorReport:
    results: list[CheckResult] = field(default_factory=list)
    # 실행된 check 별 묶음 (registry 순서 보존). run_doctor 가 채운다.
    # 직접 생성(테스트)·구버전 호출은 비어 있을 수 있다 → 렌더러는 graceful fallback.
    runs: list[CheckRun] = field(default_factory=list)

    def by_severity(self) -> dict[Severity, list[CheckResult]]:
        out: dict[Severity, list[CheckResult]] = {s: [] for s in Severity}
        for r in self.results:
            out[r.severity].append(r)
        return out

    def has_blocking(self) -> bool:
        return any(r.severity.is_blocking for r in self.results)

    def extras_install(self) -> CombinedExtrasInstall | None:
        """blocking 결과의 extras 안내를 합친 명령 — 사람용 꼬리말 · `--json` · MCP 공용.

        선택 항목(INFO — 예: tui-extra-importable)은 합치지 않는다. 사람용 요약도 blocking 만 보인다.
        """
        return combined_extras_install(
            r.suggestion for r in self.results if r.severity.is_blocking and r.suggestion
        )


_REGISTRY: dict[str, Check] = {
    "cross-user": CrossUserCheck(),
    "venv-hidden-flag": VenvHiddenFlagCheck(),
    "op-references-valid": OpReferencesCheck(),
    "adapter-validate": AdapterValidationCheck(),
    "cursor-projects-suggest": CursorProjectsSuggestCheck(),
    "sops-keys-available": SopsKeysCheck(),
    "secret-registry-valid": SecretRegistryValidCheck(),
    "mcp-tokens-warn": McpTokensWarnCheck(),
    "mcp-extra-importable": McpExtraImportableCheck(),
    "tui-extra-importable": TuiExtraImportableCheck(),
    "project-aws-profile-mapping": ProjectAwsProfileMappingCheck(),
    "project-gh-account-mapping": ProjectGhAccountMappingCheck(),
    "project-claude-account-mapping": ProjectClaudeAccountMappingCheck(),
    "project-pulumi-backend-mapping": ProjectPulumiBackendMappingCheck(),
    "aws-profile-status": AwsProfileStatusCheck(),
    "aws-account-status": AwsAccountStatusCheck(),
    "multi-account-detected": MultiAccountDetectedCheck(),
    "unused-aws-profiles": UnusedAwsProfilesCheck(),
    "creds-expiry": CredsExpiryCheck(),
    "cost-aws-explorer-iam": CostAwsExplorerIamCheck(),
    "cost-github-pat-scope": CostGithubPatScopeCheck(),
    "hook-integrity-risk-gate": HookIntegrityRiskGateCheck(),
    "claude-md-freshness": ClaudeMdFreshnessCheck(),
    "ruleset-deploy-drift": RulesetDeployDriftCheck(),
    "codex-bundle-drift": CodexBundleDriftCheck(),
    "work-cwd-track-wired": WorkCwdTrackWiredCheck(),
    "project-branch-protection": ProjectBranchProtectionCheck(),
    "container-runtime-health": ContainerRuntimeHealthCheck(),
    "account-identity-actual": AccountIdentityActualCheck(),
    "session-bridge": SessionBridgeCheck(),
    "worktree-stale-locks": WorktreeStaleLocksCheck(),
    "mcp-registration-drift": McpRegistrationDriftCheck(),
    "vanta-local-mcp": VantaLocalMcpCheck(),
}


@tolerate_unloadable_yaml()
def run_doctor(
    config_path: Path | None = None,
    *,
    only: list[str] | None = None,
    skip: list[str] | None = None,
    ctx: CheckContext | None = None,
) -> DoctorReport:
    """등록된 Check 들을 실행한다."""
    if ctx is None:
        cfg = load_config(config_path)
        ctx = build_check_context(cfg)

    only_set = set(only) if only else None
    skip_set = set(skip) if skip else set()

    report = DoctorReport()
    for name, check in _REGISTRY.items():
        if only_set is not None and name not in only_set:
            continue
        if name in skip_set:
            continue
        results = check.run(ctx)
        report.runs.append(CheckRun(name=name, results=results))
        report.results.extend(results)
    return report
