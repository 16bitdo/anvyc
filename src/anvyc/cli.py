"""anvyc CLI entrypoint (Typer).

MVP 단계에서는 명령어 시그니처와 흐름만 정의하고, 실제 동작은 core/adapters 구현 후 연결한다.
"""

from __future__ import annotations

import contextlib
import json as jsonlib
import os
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

import typer
import typer._click as click  # vendored Click — TyperGroup.get_command 시그니처가 typer._click 타입 (mypy override 호환)
from rich.console import Console
from rich.markup import escape
from rich.measure import Measurement
from rich.table import Table
from rich.text import Text
from typer.core import TyperGroup

from anvyc import __version__, build_commit
from anvyc.checks.base import CheckResult, Severity
from anvyc.core.activity import collect_sessions
from anvyc.core.apply import ApplyBlockedError, ApplyReport, run_apply
from anvyc.core.backup import BackupBlockedError, run_backup
from anvyc.core.creds import (
    DEFAULT_WARN_THRESHOLD_DAYS,
    ROTATE_KINDS,
    STATUS_EXPIRED,
    STATUS_EXPIRING,
    STATUS_UNKNOWN,
    STATUS_VALID,
    RotateError,
    collect_credentials,
    plan_rotate,
    resolve_kind_warn_days,
    rotate_credential,
)
from anvyc.core.diff import compute_diff
from anvyc.core.doctor import CheckRun, DoctorReport, run_doctor
from anvyc.core.extras import (
    collect_extras_status,
    install_hint,
    install_hint_for_extras,
    is_available,
)
from anvyc.core.list import list_backups
from anvyc.core.restore import run_restore
from anvyc.core.snapshot import (
    SnapshotDiffError,
    SnapshotNotFoundError,
    SnapshotRestoreError,
    create_snapshot,
    diff_snapshot,
    list_snapshots,
    plan_restore,
    restore_snapshot,
)
from anvyc.core.status import compute_status
from anvyc.core.sync import (
    ALL_KEEP_CHOICES,
    STATUS_DIFF,
    STATUS_LOCAL_ONLY,
    STATUS_REMOTE_ONLY,
    STATUS_SAME,
    SyncConflictError,
    SyncError,
    compute_sync_status,
    list_conflicts,
    load_remote_manifest,
    pull_to_local,
    push_to_remote,
    resolve_conflict,
    scan_local_manifest,
)
from anvyc.core.tools_select import ToolChoice
from anvyc.core.workctx import (
    DEFAULT_TTL_SEC as WORKCTX_DEFAULT_TTL_SEC,
)
from anvyc.core.workctx import (
    EXPLICIT_KIND as WORKCTX_EXPLICIT_KIND,
)
from anvyc.core.workctx import (
    clear as workctx_clear,
)
from anvyc.core.workctx import (
    resolve_cache_path as workctx_resolve_cache_path,
)
from anvyc.core.workctx import (
    status as workctx_status,
)
from anvyc.core.workctx import (
    switch as workctx_switch,
)
from anvyc.templates import DEFAULT_ANVYC_YAML
from anvyc.utils.errors import print_error, safe_msg

if TYPE_CHECKING:
    # 타입 힌트 전용 — 런타임 import 는 각 명령이 lazy 로 수행.
    from collections.abc import Callable

    from anvyc.core.aws_config_edit import ProfileEditResult
    from anvyc.core.mcp_scan import BaselinePlan, McpScan
    from anvyc.core.project_doctor import ProjectDoctorReport
    from anvyc.core.project_roots_edit import ProjectsEditResult


class HelpAliasGroup(TyperGroup):
    """그룹 경로 끝의 `help` 토큰을 `--help` 와 동일하게 처리한다.

    동명의 실제 명령이 있으면 그쪽이 우선(super 먼저). 그 외 미존재 명령은
    기존 'No such command' 에러를 유지한다. 리프 Command 는 비대상.
    """

    def get_command(self, ctx: click.Context, cmd_name: str) -> click.Command | None:
        cmd = super().get_command(ctx, cmd_name)
        # `help` 단어를 --help 로 처리. resilient_parsing(shell completion) 중에는
        # 발동 금지 — 완성 후보 스트림에 help 텍스트가 섞이는 것을 막는다.
        if cmd is None and cmd_name == "help" and not ctx.resilient_parsing:
            click.echo(ctx.get_help())
            ctx.exit()
        return cmd


def _typer(**kwargs: Any) -> typer.Typer:
    """anvyc 표준 Typer 앱 — HelpAliasGroup + no-args 도움말을 기본 강제.

    `no_args_is_help=True` 를 모든 그룹의 기본값으로 주입해, 인자 없이 그룹을
    호출했을 때 루트(`anvyc`)와 동일하게 도움말을 출력한다(서브그룹이 `Missing
    command` 에러를 내던 불일치 해소; #175 help 단어 별칭의 후속). 개별 호출이
    명시로 끄려면 `no_args_is_help=False` 를 넘기면 setdefault 가 존중한다.
    """
    kwargs.setdefault("cls", HelpAliasGroup)
    kwargs.setdefault("no_args_is_help", True)
    return typer.Typer(**kwargs)


app = _typer(
    name="anvyc",
    help="여러 장치에서 개발 도구 설정을 안전하게 백업/비교/복원/동기화한다.",
)

# --- panel 그룹 상수 (v0.16.0+) ---
PANEL_CORE = "Core (backup/apply/restore)"
PANEL_PROJECT = "Project view"
PANEL_CONTROL = "Control plane (audit / snapshot / creds / sync / workctx / cost)"
PANEL_MCP = "MCP / serve"
PANEL_EXTERNAL = "External tools"

git_app = _typer(name="git", help=".anvyc 영역에 대한 Git 작업 wrapper.")
app.add_typer(git_app, name="git", rich_help_panel=PANEL_EXTERNAL)

sops_app = _typer(name="sops", help="SOPS 단독 명령 (encrypt/decrypt/rotate-keys).")
app.add_typer(sops_app, name="sops", rich_help_panel=PANEL_EXTERNAL)

config_app = _typer(name="config", help="anvyc.yaml 편집/조회.")
app.add_typer(config_app, name="config", rich_help_panel=PANEL_PROJECT)

roots_app = _typer(
    name="roots", help="프로젝트 컨테이너 root 조회/관리 (anvyc.yaml project_roots)."
)
config_app.add_typer(roots_app, name="roots")

projects_app = _typer(
    name="projects", help="개별 프로젝트 포함/제외 관리 (anvyc.yaml projects/exclude_projects)."
)
config_app.add_typer(projects_app, name="projects")

tools_app = _typer(name="tools", help="anvyc 가 관리하는 도구 조회/관리.")
app.add_typer(tools_app, name="tools", rich_help_panel=PANEL_PROJECT)

project_app = _typer(name="project", help="cwd 의 connection 정보 조회 (v0.8.0+).")
app.add_typer(project_app, name="project", rich_help_panel=PANEL_PROJECT)

worktree_app = _typer(
    name="worktree", help="룰이 따라오는 git worktree 관리 (v0.9.0+)."
)
app.add_typer(worktree_app, name="worktree", rich_help_panel=PANEL_PROJECT)

aws_app = _typer(name="aws", help="AWS profile 조회/관리 (~/.aws/config).")
app.add_typer(aws_app, name="aws", rich_help_panel=PANEL_PROJECT)

aws_profile_app = _typer(name="profile", help="AWS profile 조회/관리 (인증 방식·연결 상태).")
aws_app.add_typer(aws_profile_app, name="profile")

github_app = _typer(name="github", help="GitHub 계정 통합 뷰/라우팅 (~/.config/gh*).")
app.add_typer(github_app, name="github", rich_help_panel=PANEL_PROJECT)

github_account_app = _typer(name="account", help="GitHub 계정 조회 (인벤토리·로그인·만료·라우팅).")
github_app.add_typer(github_account_app, name="account")

snapshot_app = _typer(
    name="snapshot",
    help="작업 회복 — git stash + meta 묶음 snapshot (v0.14.0+).",
)
app.add_typer(snapshot_app, name="snapshot", rich_help_panel=PANEL_CONTROL)

creds_app = _typer(
    name="creds",
    help="자격 lifecycle — AWS SSO / GitHub / Claude OAuth 만료 상태 (v0.14.0+).",
)
app.add_typer(creds_app, name="creds", rich_help_panel=PANEL_CONTROL)

sync_app = _typer(
    name="sync",
    help="cross-machine state sync — control plane 자산 (health / snapshot meta) 머신 간 동기화 (v0.14.x+).",
)
app.add_typer(sync_app, name="sync", rich_help_panel=PANEL_CONTROL)

sync_conflict_app = _typer(
    name="conflict",
    help="conflict resolution — sha256 불일치 entry 의 수동 해결.",
)
sync_app.add_typer(sync_conflict_app, name="conflict")

workctx_app = _typer(
    name="workctx",
    help="work-cwd context — explicit override (Bash cd 불가 시) + statusline / cache 컨텍스트 전환 (v0.15.0+).",
)
app.add_typer(workctx_app, name="workctx", rich_help_panel=PANEL_CONTROL)

cost_app = _typer(
    name="cost",
    help="cost observability — Anthropic / AWS Cost Explorer / GitHub Billing 통합 합산 (v0.16.0+).",
)
app.add_typer(cost_app, name="cost", rich_help_panel=PANEL_CONTROL)

runs_app = _typer(
    name="runs",
    help="run ledger — anvyx (L4) 실행 엔진 run-record 집계/조회 (read-only, CP-14).",
)
app.add_typer(runs_app, name="runs", rich_help_panel=PANEL_CONTROL)

secret_app = _typer(
    name="secret",
    help="secret broker — reference 레지스트리 조회/검증 (값 미보유, CP-15 Phase 1).",
)
app.add_typer(secret_app, name="secret", rich_help_panel=PANEL_CONTROL)

mcp_app = _typer(
    name="mcp",
    help="MCP server 설정 자동 등록 — Claude Code / Cursor 의 mcp.json 편집을 대신 (v0.16.0+).",
)
app.add_typer(mcp_app, name="mcp", rich_help_panel=PANEL_MCP)

guard_app = _typer(
    name="guard",
    help="~/dev 프로젝트 branch 정책 강제 — 로컬 pre-push hook 설치 / 서버 ruleset 적용.",
)
app.add_typer(guard_app, name="guard", rich_help_panel=PANEL_CONTROL)

console = Console()


def _version_callback(value: bool) -> None:
    if value:
        # 릴리스가 아닌 빌드에서만 커밋을 병기한다 — 릴리스는 version 이 곧 식별자다.
        # 소스 트리 실행이면 런타임 git 이 권위 소스다 (`build_commit()` 이 판단).
        # git 조회 비용은 이 경로에서만 낸다 — 모듈 로드는 여전히 subprocess 0회.
        commit = build_commit()
        suffix = f" ({commit})" if commit else ""
        console.print(f"anvyc v{__version__}{suffix}")
        raise typer.Exit()


@app.callback()
def main(
    version: bool = typer.Option(
        False,
        "--version",
        callback=_version_callback,
        is_eager=True,
        help="버전 출력 후 종료.",
    ),
) -> None:
    """anvyc 전역 옵션."""


@app.command(rich_help_panel=PANEL_CORE)
def init(
    root: Path = typer.Option(Path.cwd(), "--root", help="anvyc 프로젝트 루트."),
    force: bool = typer.Option(False, "--force", help="기존 anvyc.yaml 이 있어도 덮어쓴다."),
    from_git: str | None = typer.Option(
        None,
        "--from-git",
        help="git URL 에서 .anvyc/ 를 clone (apply 는 수동 실행 권장).",
    ),
    interactive: bool = typer.Option(
        False,
        "--interactive",
        "-i",
        help="대화형 wizard 로 anvyc.yaml 생성 (도구별 enable/path 입력).",
    ),
) -> None:
    """`.anvyc/` 와 `anvyc.yaml` 초기화.

    `--from-git <url>` 사용 시 기존 `.anvyc/` 에 clone 하지 않고 fail-fast.
    clone 후 `.anvyc/anvyc.yaml` 검증, next-step (doctor + apply --dry-run) 안내.

    `--interactive` 사용 시 10개 도구에 대해 enable 여부와 path 를 prompt.
    `--from-git` 과 함께 사용 불가 (의미 충돌).
    """
    if interactive and from_git:
        console.print(
            "[red]error[/] --interactive 와 --from-git 은 동시 사용 불가 "
            "(의미 충돌 — wizard 로 생성 또는 git 에서 clone 중 하나만)"
        )
        raise typer.Exit(code=1)

    anvyc_dir = root / ".anvyc"

    if interactive:
        _run_init_wizard(anvyc_dir, force=force)
        return

    if from_git:
        if anvyc_dir.exists():
            console.print(f"[red]error[/] {anvyc_dir} 이미 존재 — 다른 --root 사용 또는 수동 제거")
            raise typer.Exit(code=1)
        try:
            proc = subprocess.run(
                ["git", "clone", from_git, str(anvyc_dir)],
                capture_output=True,
                text=True,
            )
        except FileNotFoundError:
            console.print(f"[red]error[/] git binary 미설치 — {install_hint('git')}")
            raise typer.Exit(code=1) from None
        if proc.returncode != 0:
            print_error(f"git clone 실패\n{proc.stderr.strip()}")
            raise typer.Exit(code=1)
        config_path = anvyc_dir / "anvyc.yaml"
        if not config_path.is_file():
            console.print(
                f"[red]error[/] clone 된 repo 에 anvyc.yaml 부재: {config_path}\n"
                f"  ({anvyc_dir} 는 그대로 두니 직접 검증 후 제거하세요)"
            )
            raise typer.Exit(code=1)
        console.print(f"[green]cloned[/] {from_git} → {anvyc_dir}")
        _print_init_next_steps()
        return

    config_path = anvyc_dir / "anvyc.yaml"
    for sub in ("backups", "local-backups", "reports"):
        (anvyc_dir / sub).mkdir(parents=True, exist_ok=True)
    if config_path.exists() and not force:
        console.print(f"[yellow]exists[/] {config_path} (use --force to overwrite)")
    else:
        config_path.write_text(DEFAULT_ANVYC_YAML)
        console.print(f"[green]wrote[/] {config_path}")
    console.print(f"[green]ready[/] {anvyc_dir}")
    _print_init_next_steps()


def _print_init_next_steps() -> None:
    """init 끝에서 통일된 next-step 안내 (v0.16.0+)."""
    console.print("\n[bold]next[/]")
    console.print("  1. [cyan]anvyc doctor[/]          # 환경 정합성 점검 (24 check)")
    console.print("  2. [cyan]anvyc backup[/]          # 첫 백업 생성")
    console.print(
        "  3. [cyan]anvyc apply[/]           "
        "# 다른 머신에서 — default dry-run plan, --apply 시 실 적용"
    )
    console.print(
        "[dim]  AI agent 통합: [cyan]anvyc mcp install[/]   "
        "(Claude Code / Cursor 의 mcp.json 자동 등록)[/]"
    )
    console.print(
        "[dim]  shell completion: [cyan]anvyc --install-completion[/]   "
        "(zsh/bash/fish 자동 완성)[/]"
    )


# wizard 의 도구 prompt 순서 — file-based 그룹을 먼저(파일 경로 입력을 묶음), 이후 구조형.
# 이 순서는 wizard UX 전용이라 ADAPTERS 레지스트리 순서와 다르므로 명시 유지한다.
# 누락 방지: test_wizard_sot 가 이 튜플이 ADAPTERS 전체를 정확히 덮는지 강제한다.
# 도구별 enable 기본값 / 기본 포함 파일 / dev_env patterns 는 AdapterMeta SoT 에서
# 가져온다 (PR5 — 과거 _WIZARD_FILE_DEFAULTS / _WIZARD_DEV_ENV_DEFAULTS 중복 제거).
_WIZARD_TOOLS_ORDER = (
    "shell",
    "shell_prompt",
    "git",
    "aws",
    "gh",
    "pulumi",
    "cursor",
    "claude",
    "iterm2",
    "dev_env",
)
# dev_env project_roots 의 wizard 제안 default — adapter 의 broad scan 기본
# (DEFAULT_PROJECT_ROOTS, 7 루트) 과 달리 사용자가 편집하기 쉬운 단일 루트 제안.
_WIZARD_DEV_ENV_PROJECT_ROOTS = ["~/dev"]


def _parse_csv(answer: str, default: list[str]) -> list[str]:
    """comma-separated 입력을 list 로. 빈 입력 → default."""
    a = answer.strip()
    if not a:
        return default
    return [p.strip() for p in a.split(",") if p.strip()]


def _confirm(prompt: str, *, default: bool) -> bool:
    """typer.confirm wrapper — prompt 에 'Enter=Yes/No' 힌트를 명시.

    Why: [Y/n] 의 대소문자만으로 default 를 전달하면 비숙련 사용자가
    Enter 시 적용 값을 즉시 알기 어렵다.
    """
    hint = "Enter=Yes" if default else "Enter=No"
    return typer.confirm(f"{prompt} ({hint})", default=default)


def _run_init_wizard(anvyc_dir: Path, *, force: bool) -> None:
    """대화형 wizard — 10 도구의 enable/path 를 prompt 한 후 yaml 작성.

    enable 기본값 / 기본 포함 파일 / dev_env patterns 는 AdapterMeta SoT 에서 가져온다
    (PR5 — _WIZARD_FILE_DEFAULTS / _WIZARD_DEV_ENV_DEFAULTS 중복 제거).
    """
    import yaml as _yaml
    from rich.syntax import Syntax

    from anvyc.core.backup import ADAPTERS

    config_path = anvyc_dir / "anvyc.yaml"
    if config_path.exists() and not force:
        console.print(f"[red]error[/] {config_path} 이미 존재 — 다른 --root 사용 또는 --force")
        raise typer.Exit(code=1)

    console.print("[bold]anvyc init wizard[/] — 10개 도구 설정\n")

    tools_cfg: dict[str, dict[str, Any]] = {}
    for tool in _WIZARD_TOOLS_ORDER:
        meta = ADAPTERS[tool].meta
        enabled = _confirm(f"Enable {tool}?", default=meta.default_enabled)
        entry: dict[str, Any] = {"enabled": enabled}
        if not enabled:
            tools_cfg[tool] = entry
            continue
        if meta.config_kind == "files":
            default_files = list(meta.includes)
            answer = typer.prompt(
                f"  files for {tool}",
                default=", ".join(default_files),
            )
            entry["files"] = _parse_csv(answer, default_files)
        elif tool == "cursor":
            # Cursor 3-layer (DESIGN §15.1) 의 핵심 토글만 노출 — 나머지는 adapter defaults.
            mask = _confirm(
                "  Layer A: mask MCP tokens (mcp.json 의 token 자동 마스킹, v0.2+)?",
                default=False,
            )
            gsa_ans = typer.prompt(
                "  Layer B: globalStorage allowlist csv (Enter=skip)",
                default="",
            )
            gsa = _parse_csv(gsa_ans, [])
            proj_enabled = _confirm(
                "  Layer C: enable project-local cursor configs (~/<root>/.cursor)?",
                default=False,
            )
            proj_cfg: dict[str, Any] = {"enabled": proj_enabled, "roots": []}
            if proj_enabled:
                proj_roots_ans = typer.prompt(
                    "    project_roots",
                    default="~/dev",
                )
                proj_cfg["roots"] = _parse_csv(proj_roots_ans, ["~/dev"])
            entry["global"] = {"mask_mcp_tokens": mask}
            entry["ide"] = {"global_storage_allowlist": gsa}
            entry["projects"] = proj_cfg
        elif tool == "claude":
            console.print(
                "  [dim]advanced (include/exclude) 는 yaml 직접 편집 권장 — adapter defaults 사용[/]"
            )
        elif tool == "iterm2":
            # mode 는 'safe' 단일 (DESIGN §14.2). 추가 prompt 불요 — adapter default 가 채움.
            pass
        elif tool == "dev_env":
            roots_default = _WIZARD_DEV_ENV_PROJECT_ROOTS
            roots_ans = typer.prompt(
                "  project_roots",
                default=", ".join(roots_default),
            )
            entry["project_roots"] = _parse_csv(roots_ans, roots_default)
            patterns_default = list(meta.includes)  # dev_env meta.includes == DEFAULT_PATTERNS
            patterns_ans = typer.prompt(
                "  patterns",
                default=", ".join(patterns_default),
            )
            entry["patterns"] = _parse_csv(patterns_ans, patterns_default)
        tools_cfg[tool] = entry

    yaml_dict = {
        "version": 1,
        "storage": {"root": ".anvyc", "keep_backups": 5, "keep_local_backups": 5},
        "security": {
            "secret_scan": True,
            "block_on_secret": True,
            "allow_encrypted_secrets": True,
        },
        "tools": tools_cfg,
    }
    yaml_text = _yaml.safe_dump(yaml_dict, sort_keys=False, allow_unicode=True)

    console.print("\n[bold]preview:[/]")
    console.print(Syntax(yaml_text, "yaml", line_numbers=False))

    confirm_write = _confirm(f"\nWrite to {config_path}?", default=True)
    if not confirm_write:
        console.print("[yellow]aborted — nothing written[/]")
        raise typer.Exit(code=0)

    for sub in ("backups", "local-backups", "reports"):
        (anvyc_dir / sub).mkdir(parents=True, exist_ok=True)
    config_path.write_text(yaml_text)
    console.print(f"[green]wrote[/] {config_path}")
    console.print(f"[green]ready[/] {anvyc_dir}")
    _print_init_next_steps()


@app.command(rich_help_panel=PANEL_CORE)
def doctor(
    verbose: bool = typer.Option(False, "--verbose", "-v", help="모든 finding 나열."),
    strict: bool = typer.Option(False, "--strict", help="warning 이상 발견 시 exit 1."),
    json_out: bool = typer.Option(False, "--json", help="기계 가독 JSON 출력."),
    only: list[str] | None = typer.Option(None, "--only", help="실행할 check 이름 (반복 가능)."),
    skip: list[str] | None = typer.Option(None, "--skip", help="건너뛸 check 이름 (반복 가능)."),
    config: Path | None = typer.Option(None, "--config", help="명시 anvyc.yaml 경로."),
) -> None:
    """환경을 read-only 로 진단한다. DESIGN.md §27 참고."""
    report = run_doctor(config_path=config, only=only or None, skip=skip or None)

    if json_out:
        combined = report.extras_install()
        payload = {
            "results": [r.to_dict() for r in report.results],
            "summary": _summary_counts(report),
            # check 별 extras suggestion 을 차례로 실행하면 서로를 지운다 — 합친 명령 하나(없으면 null)
            "extras_install": combined.to_dict() if combined else None,
        }
        typer.echo(jsonlib.dumps(payload, ensure_ascii=False, indent=2))
    elif verbose:
        _print_verbose(report)
    else:
        _print_summary(report)

    if strict and report.has_blocking():
        raise typer.Exit(code=1)


def _summary_counts(report: DoctorReport) -> dict[str, int]:
    buckets = report.by_severity()
    return {s.value: len(buckets[s]) for s in Severity}


def _severity_rank(s: Severity) -> int:
    """정렬용 순위 — 클수록 심각 (Severity 정의 순서: info … critical)."""
    return list(Severity).index(s)


# ── doctor 출력 (claude doctor 스타일) ──────────────────────────────────────
# 설계 원칙(DESIGN.md §27.3.5): 상태 글리프 + check 단위 그룹핑 + 한 줄 verdict.
# 박스/Panel 은 쓰지 않는다 — 비-TTY(파이프/캡처)에서 Rich 가 폭 80 fallback 으로
# 테두리를 그려 내용이 깨지기 때문. 색은 Rich 가 비-TTY 에서 자동 strip 한다.
_OK_GLYPH = "✓"
# 그룹당 기본 출력 finding 수 (요약). 초과분은 "+N more" 로 접어 noise 를 줄인다.
_SUMMARY_GROUP_CAP = 3


def _severity_glyph(s: Severity) -> str:
    """severity → 상태 글리프 (색은 _severity_style 과 짝)."""
    return {
        Severity.INFO: "ℹ",
        Severity.INFO_ALIASED: "ℹ",
        Severity.WARNING: "⚠",
        Severity.WARNING_FOREIGN: "⚠",
        Severity.WARNING_DANGLING: "⚠",
        Severity.CRITICAL: "✗",
    }[s]


def _doctor_buckets(results: list[CheckResult]) -> tuple[int, int, int]:
    """(critical, warning, info) 3-bucket 카운트. warning/info 변종을 합산한다."""
    warn_kinds = (Severity.WARNING, Severity.WARNING_FOREIGN, Severity.WARNING_DANGLING)
    info_kinds = (Severity.INFO, Severity.INFO_ALIASED)
    crit = sum(1 for r in results if r.severity is Severity.CRITICAL)
    warn = sum(1 for r in results if r.severity in warn_kinds)
    info = sum(1 for r in results if r.severity in info_kinds)
    return crit, warn, info


def _print_doctor_header(
    title: str,
    results: list[CheckResult],
    *,
    runs: list[CheckRun] | None = None,
    subtitle: str | None = None,
) -> None:
    """제목 + 한 줄 verdict (severity 글리프 카운트 + 통과 check 롤업).

    top-level `anvyc doctor` 와 `anvyc project doctor` 공용. title/subtitle 은
    데이터(project path 등)일 수 있어 escape. runs 가 주어지면 '통과 check 수/전체'
    롤업을 덧붙인다(project doctor 는 runs 없음 → 생략). subtitle(path)은 길 수 있어
    title 줄도 soft_wrap.
    """
    crit, warn, info = _doctor_buckets(results)
    segs = [
        f"[red bold]✗ {crit} critical[/]" if crit else "[green]✓[/] [dim]0 critical[/]",
        f"[yellow]⚠ {warn} warning[/]" if warn else "[green]✓[/] [dim]0 warning[/]",
        f"[cyan]ℹ {info} info[/]" if info else "[dim]ℹ 0 info[/]",
    ]
    tail = ""
    if runs:
        passed = sum(1 for r in runs if r.passed)
        tail = f"     [dim]·[/]  [green]✓ {passed}[/][dim]/{len(runs)} checks clean[/]"
    head = f"[bold]{escape(title)}[/]"
    if subtitle:
        head += f"  [dim]{escape(subtitle)}[/]"
    console.print(head, soft_wrap=True)
    console.print("  " + "    ".join(segs) + tail, soft_wrap=True)


def _group_findings(
    results: list[CheckResult],
) -> list[tuple[str, list[CheckResult], Severity]]:
    """finding 을 check_name 으로 그룹핑 → (name, results, max_severity) 목록.

    정렬: max_severity 내림차순 → 건수 내림차순 → 이름. 심각/대량 그룹이 위로.
    """
    groups: dict[str, list[CheckResult]] = {}
    for r in results:
        groups.setdefault(r.check_name, []).append(r)
    out: list[tuple[str, list[CheckResult], Severity]] = []
    for name, rs in groups.items():
        max_sev = max((r.severity for r in rs), key=lambda s: s.rank)
        out.append((name, rs, max_sev))
    out.sort(key=lambda g: (-g[2].rank, -len(g[1]), g[0]))
    return out


def _render_finding_group(
    name: str, rs: list[CheckResult], max_sev: Severity, *, cap: int | None
) -> None:
    """단일 check 그룹 출력 — 헤더(글리프+이름+건수) + finding 줄 + remediation.

    escape(): message/suggestion/location 은 데이터(예: `'anvyc[cost-aws] @ https://…'`)
    이므로 Rich markup 으로 먹히면 안 된다 — `[cost-aws]` 가 태그로 해석돼 깨지면 사용자가
    복붙해 실패한다. 의도된 style 태그(severity 색/[dim])만 escape 밖에 둔다.
    soft_wrap=True: 비-TTY 80열 fallback 의 강제 개행을 차단(개행은 터미널/pager 에 위임).
    """
    console.print(
        f"  [{_severity_style(max_sev)}]{_severity_glyph(max_sev)}[/] "
        f"[bold]{escape(name)}[/] [dim]({len(rs)})[/]"
    )
    # 자르기 전에 심각한 것을 앞에 둔다. 안정 정렬이라 같은 수준은 check 가 낸 순서다
    ordered = sorted(rs, key=lambda r: -r.severity.rank)
    shown = ordered if cap is None else ordered[:cap]
    for r in shown:
        loc = _short_path(r.location)
        line = f":{r.line}" if r.line else ""
        prefix = f"{escape(loc)}{line} — " if loc else ""
        console.print(
            f"      [{_severity_style(r.severity)}]·[/] {prefix}{escape(r.message)}",
            soft_wrap=True,
        )
        # blocking(warning↑) 만 remediation 을 노출 — info noise 에 조치법이 묻히지 않게.
        if r.severity.is_blocking and r.suggestion:
            console.print(f"        [dim]→ {escape(r.suggestion)}[/]", soft_wrap=True)
    if cap is not None and len(rs) > cap:
        console.print(f"      [dim]… +{len(rs) - cap} more[/]", soft_wrap=True)


def _print_findings(results: list[CheckResult], *, cap: int | None) -> None:
    """finding 을 '조치 필요'(blocking) / '정보'(info) 두 섹션으로 그룹 출력."""
    groups = _group_findings(results)
    attention = [g for g in groups if g[2].is_blocking]
    info_groups = [g for g in groups if not g[2].is_blocking]
    if attention:
        console.print("\n[bold]조치 필요[/]")
        for name, rs, sev in attention:
            _render_finding_group(name, rs, sev, cap=cap)
    if info_groups:
        console.print("\n[bold]정보[/]")
        for name, rs, sev in info_groups:
            _render_finding_group(name, rs, sev, cap=cap)


def _print_check_list(runs: list[CheckRun]) -> None:
    """실행된 check 전체를 ✓/글리프 체크리스트로 출력 (--verbose, runs 필요)."""
    if not runs:
        return
    console.print("\n[bold]검사 항목[/]")
    width = max((len(r.name) for r in runs), default=0)
    for run in runs:
        sev = run.max_severity
        if run.passed or sev is None:
            console.print(f"  [green]{_OK_GLYPH}[/] [dim]{escape(run.name)}[/]")
            continue
        noun = "finding" if run.count == 1 else "findings"
        console.print(
            f"  [{_severity_style(sev)}]{_severity_glyph(sev)}[/] "
            f"{escape(run.name).ljust(width)}  [dim]{run.count} {noun}[/]",
            soft_wrap=True,
        )


def _print_summary(report: DoctorReport) -> None:
    if not report.results:
        n = len(report.runs)
        suffix = f" — 검사 {n}건, finding 없음" if n else " — finding 없음"
        console.print(f"[green]{_OK_GLYPH} doctor: clean{suffix}[/]")
        return
    _print_doctor_header("anvyc doctor", report.results, runs=report.runs)
    _print_findings(report.results, cap=_SUMMARY_GROUP_CAP)
    _print_extras_footer(report)
    console.print(
        "\n[dim]전체 finding: [/][cyan]anvyc doctor --verbose[/]"
        "   [dim]· 기계 출력: [/][cyan]anvyc doctor --json[/]",
        soft_wrap=True,
    )


def _print_verbose(report: DoctorReport) -> None:
    if not report.results and not report.runs:
        console.print(f"[green]{_OK_GLYPH} doctor: clean — finding 없음[/]")
        return
    _print_doctor_header("anvyc doctor", report.results, runs=report.runs)
    _print_check_list(report.runs)
    if report.results:
        _print_findings(report.results, cap=None)
        _print_extras_footer(report)


def _print_extras_footer(report: DoctorReport) -> None:
    """화면에 나간 extras 설치 안내가 2건 이상이면 합산 명령을 한 줄 더 낸다.

    행별 안내는 표시 시점 상태로 계산돼 서로를 모른다 — 재설치형 설치(uv tool·pipx·install.sh)
    에서 차례로 실행하면 뒤 명령이 앞 extra 를 지운다(2026-10-07 리뷰 실측). 모으는 규칙은
    `--json` 의 `extras_install` 과 같다(DoctorReport.extras_install) — 1건이면 그 안내가 곧
    합친 명령이라 화면에는 2건부터 낸다.
    """
    combined = report.extras_install()
    if combined is None or len(combined.extras) < 2:
        return
    console.print(
        f"\n[yellow]extras 설치 안내 {len(combined.extras)}건[/] — 하나씩 실행하면 서로를 지운다"
        "(uv tool·pipx·install.sh 설치본). 한 번에:",
        soft_wrap=True,
    )
    console.print(f"  {escape(combined.command)}", soft_wrap=True)


def _render_project_doctor(report: ProjectDoctorReport) -> None:
    """`anvyc project doctor` 사람용 출력 — top-level doctor 와 동일 스타일.

    명령에서 분리해 테스트 가능하게 한다(escape 생존 단언 등). project doctor 는
    runs 추적이 없어 verdict 롤업은 생략하고, finding 은 cap 없이 전부 노출한다.
    통과 check 도 INFO result 로 발행되므로 '정보' 섹션에 확인으로 표시된다.
    """
    if not report.results:
        console.print(
            f"[bold]project doctor[/]  [dim]{escape(str(report.path))}[/]", soft_wrap=True
        )
        console.print(
            "  [dim]적용 가능한 check 없음 — .envrc / .git / Pulumi.yaml / tool_versions 부재[/]"
        )
        return
    _print_doctor_header("project doctor", report.results, subtitle=str(report.path))
    _print_findings(report.results, cap=None)


@app.command(
    rich_help_panel=PANEL_EXTERNAL,
    context_settings={"allow_extra_args": True, "ignore_unknown_options": True},
)
def gh(ctx: typer.Context) -> None:
    """cwd repo 의 origin account 로 `gh` 실행 (race-immune 토큰 주입).

    예: `anvyc gh pr create --title X`. account 는 origin remote 의 SSH alias
    (github.com-<account>) 에서 도출 — 전역 active account 를 건드리지 않는다.
    """
    from anvyc.core.gh_route import GhRouteError, resolve_account, run_gh

    account = resolve_account(Path.cwd())
    if account is None:
        console.print(
            "[red]anvyc gh: cwd 의 origin remote 에서 account 를 도출할 수 없습니다 "
            "(SSH alias 'github.com-<account>' remote 필요). bare gh 를 쓰거나 account 를 확인하세요.[/red]"
        )
        raise typer.Exit(code=2)
    try:
        code = run_gh(account, list(ctx.args))
    except GhRouteError as e:
        console.print(f"[red]anvyc gh: {escape(str(e))}[/red]")
        raise typer.Exit(code=2) from e
    raise typer.Exit(code=code)


@app.command(rich_help_panel=PANEL_EXTERNAL)
def extras(
    json_out: bool = typer.Option(False, "--json", help="기계 가독 JSON 출력."),
    check: bool = typer.Option(
        False, "--check", help="필수(required) 도구 누락 시 exit 1 (CI 게이트)."
    ),
    missing: bool = typer.Option(False, "--missing", help="미설치 항목만 표시."),
) -> None:
    """동반 도구(외부 CLI + Python extras)의 설치 상태·잠금 기능·설치법.

    anvyc 코어는 이들 없이도 동작하며, 각 도구는 특정 기능을 잠금 해제한다
    (sops/age→secret_files, boto3→AWS cost, mcp→MCP server 등). 미설치 항목은
    '설치' 열의 ✗ 와 '설치 명령' 으로 필요한 것만 골라 추가하면 된다.
    """
    rows = collect_extras_status()
    visible = [r for r in rows if r["relevant"]]
    if missing:
        visible = [r for r in visible if not r["installed"]]

    if json_out:
        typer.echo(jsonlib.dumps(rows, ensure_ascii=False, indent=2))
    else:
        table = Table(title="동반 도구 (companion tools)", show_header=True, header_style="bold")
        table.add_column("도구")
        table.add_column("종류")
        table.add_column("설치", justify="center")
        table.add_column("잠금 해제 기능")
        table.add_column("설치 명령", overflow="fold")
        for r in visible:
            if r["installed"]:
                ver = f" {r['version']}" if r["version"] else ""
                status = f"[green]✓[/]{ver}"
            else:
                status = "[red]✗[/]"
            kind = "CLI" if r["kind"] == "binary" else "pip extra"
            # install_cmd 등 동적 값은 'anvyc[mcp]' 처럼 대괄호를 포함 — rich 가 마크업
            # 태그로 오해해 삼키지 않도록 escape (status 는 의도된 마크업이라 제외).
            table.add_row(
                escape(r["label"]),
                kind,
                status,
                escape(r["purpose"]),
                escape(r["install_cmd"]),
            )
        console.print(table)
        absent = [r for r in rows if r["relevant"] and not r["installed"]]
        if absent:
            console.print(
                f"\n[yellow]{len(absent)}개 미설치[/] — 필요한 기능의 명령을 실행하세요(현재 설치 "
                "방식 기준, 이미 설치된 extras 유지). 행별 명령은 서로를 대체하니 여러 개면 맨 아래 "
                "합산 명령을 쓰세요:",
                soft_wrap=True,
            )
            # 표 칸은 긴 명령을 접는다 — 복붙용 전문은 여기서 한 줄로(soft_wrap).
            for r in absent:
                console.print(f"  [dim]# {escape(r['label'])}[/]")
                console.print(f"  {escape(r['install_cmd'])}", soft_wrap=True)
            # 행별 명령은 표시 시점 상태로 계산돼 서로를 모른다 — 재설치형 설치(uv tool·pipx·
            # install.sh)에서 차례로 실행하면 뒤 명령이 앞 extra 를 지운다(리뷰 실측).
            keys = [str(r["pip_extra"]) for r in absent if r["kind"] == "pyextra" and r["pip_extra"]]
            if len(keys) >= 2:
                console.print("  [dim]# 여러 개를 한 번에[/]")
                console.print(f"  {escape(install_hint_for_extras(keys))}", soft_wrap=True)
        else:
            console.print("\n[green]모든 동반 도구 설치됨[/]")

    if check:
        missing_required = [
            r for r in rows if r["required"] and r["relevant"] and not r["installed"]
        ]
        if missing_required:
            names = ", ".join(r["name"] for r in missing_required)
            print_error(f"필수 도구 미설치: {names}")
            raise typer.Exit(code=1)


def _severity_style(s: Severity) -> str:
    return {
        Severity.INFO: "dim",
        Severity.INFO_ALIASED: "cyan",
        Severity.WARNING: "yellow",
        Severity.WARNING_FOREIGN: "yellow",
        Severity.WARNING_DANGLING: "yellow",
        Severity.CRITICAL: "red bold",
    }[s]


def _short_path(p: Path | None) -> str:
    if p is None:
        return ""
    home = str(Path.home())
    s = str(p)
    return s.replace(home, "~", 1) if s.startswith(home) else s


@app.command(rich_help_panel=PANEL_CORE)
def backup(
    root: Path | None = typer.Option(None, "--root", help=".anvyc 디렉터리 경로."),
    config: Path | None = typer.Option(None, "--config", help="명시 anvyc.yaml 경로."),
    only: list[str] | None = typer.Option(None, "--only", help="특정 도구만 백업 (반복 가능)."),
    force: bool = typer.Option(False, "--force", help="medium 위험까지 허용하고 진행."),
) -> None:
    """enabled adapter 들의 설정 파일을 `.anvyc/backups/<ts>/`에 백업한다."""
    try:
        result = run_backup(root=root, config_path=config, only=only or None, force=force)
    except BackupBlockedError as e:
        from anvyc.utils.errors import print_blocked_error

        print_blocked_error(
            "backup",
            e.reasons,
            next_steps=e.next_steps,
            allow_force=e.allow_force,
            console=console,
        )
        raise typer.Exit(code=2) from e

    console.print(f"[green]backup[/] {_short_path(result.backup_dir)}")
    table = Table(show_header=True, header_style="bold")
    table.add_column("tool")
    table.add_column("file")
    table.add_column("sha256")
    for mf in result.inventory.files:
        table.add_row(
            mf.tool,
            _short_path(mf.target_path),
            (mf.sha256 or "")[:12],
        )
    console.print(table)
    # SOPS 로 암호화된 secret_files 도 metadata 에서 표시
    import json as _jl

    meta_path = result.backup_dir / "metadata.json"
    if meta_path.is_file():
        try:
            meta = _jl.loads(meta_path.read_text())
            encrypted = [f for f in meta.get("files", []) if f.get("encryption")]
            if encrypted:
                console.print(f"\n[cyan]🔒 SOPS-encrypted ({len(encrypted)}):[/]")
                for f in encrypted:
                    marker = "[red]FAILED[/]" if "FAILED" in f["encryption"] else "[cyan]ok[/]"
                    console.print(f"  {marker}  {f['targetPath']}  ({f['encryption']})")
        except (OSError, ValueError):
            pass
    if result.secret_findings:
        console.print(
            f"[yellow]경고[/]: secret scan 에서 {len(result.secret_findings)}건 발견 "
            "(force 옵션으로 진행됨 또는 medium 이하)"
        )


@app.command(rich_help_panel=PANEL_CORE)
def status(
    root: Path = typer.Option(Path(".anvyc"), "--root", help=".anvyc 디렉터리."),
    backup_id: str | None = typer.Option(
        None, "--backup-id", help="비교 대상 backup. 미지정 시 current 또는 최신."
    ),
) -> None:
    """current(target) vs backup 의 drift 를 요약한다."""
    try:
        report = compute_status(root, backup_id=backup_id)
    except FileNotFoundError as e:
        print_error(e)
        raise typer.Exit(code=1) from e

    counts = report.counts()
    console.print(f"[bold]backup[/] {_short_path(report.backup_dir)}")
    console.print(
        f"  unchanged={counts.get('unchanged', 0)}  "
        f"[yellow]modified={counts.get('modified', 0)}[/]  "
        f"[red]missing={counts.get('missing', 0)}[/]"
    )
    if not report.entries:
        return
    table = Table(show_header=True, header_style="bold")
    table.add_column("state")
    table.add_column("tool")
    table.add_column("target")
    table.add_column("sha256 (target)")
    for entry in report.entries:
        style = {"unchanged": "dim", "modified": "yellow", "missing": "red"}[entry.state]
        table.add_row(
            f"[{style}]{entry.state}[/]",
            entry.tool,
            _short_path(entry.target_path),
            (entry.actual_sha256 or "—")[:12],
        )
    console.print(table)


@app.command(rich_help_panel=PANEL_CORE)
def diff(
    root: Path = typer.Option(Path(".anvyc"), "--root", help=".anvyc 디렉터리."),
    backup_id: str | None = typer.Option(
        None, "--backup-id", help="비교 대상 backup. 미지정 시 current/최신."
    ),
    only_changed: bool = typer.Option(True, "--only-changed/--all", help="변경된 파일만 출력."),
) -> None:
    """backup → 현재 target unified diff 를 출력한다."""
    try:
        report = compute_status(root, backup_id=backup_id)
    except FileNotFoundError as e:
        print_error(e)
        raise typer.Exit(code=1) from e

    printed = 0
    for entry in report.entries:
        if only_changed and entry.state == "unchanged":
            continue
        target = entry.target_resolved
        d = compute_diff(
            entry.source_path,
            target,
            label_source=f"backup:{entry.source_path.name}",
            label_target=f"target:{_short_path(entry.target_path)}",
        )
        console.print(f"\n[bold]── {_short_path(entry.target_path)} ({entry.state})[/]")
        if not d.unified:
            console.print("  (no diff)")
            continue
        for line in d.unified.splitlines():
            # diff line 본문은 Rich markup 으로 오해될 수 있는 `[xxx]` 를 포함할
            # 수 있어 escape — 색상 태그만 Rich 가 해석.
            if line.startswith("+") and not line.startswith("+++"):
                console.print(f"[green]{safe_msg(line)}[/]")
            elif line.startswith("-") and not line.startswith("---"):
                console.print(f"[red]{safe_msg(line)}[/]")
            elif line.startswith("@@"):
                console.print(f"[cyan]{safe_msg(line)}[/]")
            else:
                console.print(line)
        printed += 1
    if printed == 0:
        console.print("[green]no differences[/]")


@app.command(rich_help_panel=PANEL_CORE)
def apply(
    root: Path = typer.Option(Path(".anvyc"), "--root", help=".anvyc 디렉터리."),
    config: Path | None = typer.Option(None, "--config", help="명시 anvyc.yaml 경로."),
    backup_id: str | None = typer.Option(
        None, "--backup-id", help="적용할 backup id. 미지정 시 current/최신."
    ),
    only: list[str] | None = typer.Option(None, "--only", help="특정 도구만 (반복 가능)."),
    apply_changes: bool = typer.Option(
        False, "--apply", help="실제 적용 (기본 dry-run — 계획만 출력)."
    ),
    force: bool = typer.Option(False, "--force", help="medium 위험까지 허용하고 진행."),
) -> None:
    """backup 의 설정을 현재 target 에 적용 (default dry-run, v0.16.0+).

    안전 표준 — `snapshot restore` / `creds rotate` / `cost gc` / `sync push/pull`
    과 동일:
    - 기본: 계획만 출력 (target 무변경)
    - `--apply` 명시 시 실 적용 (적용 전 local-backup 자동 생성)

    예) anvyc apply                # 계획 출력 (dry-run)
        anvyc apply --apply        # 실제 적용
        anvyc apply --only shell   # 특정 도구의 계획만
    """
    dry_run = not apply_changes
    try:
        report = run_apply(
            root=root,
            config_path=config,
            backup_id=backup_id,
            only=only or None,
            dry_run=dry_run,
            force=force,
        )
    except ApplyBlockedError as e:
        from anvyc.utils.errors import print_blocked_error

        print_blocked_error(
            "apply",
            e.reasons,
            next_steps=e.next_steps,
            allow_force=e.allow_force,
            console=console,
        )
        raise typer.Exit(code=2) from e
    except FileNotFoundError as e:
        print_error(e)
        raise typer.Exit(code=1) from e

    _print_apply_report(report)
    if dry_run:
        console.print(
            "\n[yellow]note[/yellow] v0.15.x 와 동작이 다릅니다 — "
            "`anvyc apply` 는 이제 dry-run 입니다."
        )
        console.print("  실제 적용: [bold]anvyc apply --apply[/bold]")
    if not dry_run and report.has_error():
        raise typer.Exit(code=3)


def _print_apply_report(report: ApplyReport, label: str = "apply") -> None:
    color = "yellow" if report.dry_run else "green"
    mode = f"{label} dry-run" if report.dry_run else label
    console.print(f"[{color}]{mode}[/] backup={_short_path(report.backup_dir)}")
    if report.local_backup_dir is not None:
        console.print(f"  local-backup → {_short_path(report.local_backup_dir)}")

    counts = report.counts()
    parts = []
    for state in ("applied", "skipped", "would_apply", "would_skip", "error"):
        if counts.get(state, 0):
            color = {"applied": "green", "error": "red bold"}.get(state, "dim")
            parts.append(f"[{color}]{state}={counts[state]}[/]")
    if parts:
        console.print("  " + "  ".join(parts))

    table = Table(show_header=True, header_style="bold")
    table.add_column("state")
    table.add_column("tool")
    table.add_column("target")
    table.add_column("before → after")
    for e in report.entries:
        style = {
            "applied": "green",
            "skipped": "dim",
            "would_apply": "yellow",
            "would_skip": "dim",
            "error": "red bold",
        }.get(e.state_after, "white")
        msg = e.error or f"{e.state_before} → {e.state_after}"
        table.add_row(
            f"[{style}]{e.state_after}[/]",
            e.tool,
            _short_path(e.target_path),
            msg,
        )
    console.print(table)


@app.command(rich_help_panel=PANEL_CORE)
def restore(
    backup_id: str = typer.Argument(..., help="복원할 backup id (예: 20260518-130000)."),
    root: Path = typer.Option(Path(".anvyc"), "--root", help=".anvyc 디렉터리."),
    config: Path | None = typer.Option(None, "--config", help="명시 anvyc.yaml 경로."),
    only: list[str] | None = typer.Option(None, "--only", help="특정 도구만 (반복 가능)."),
    dry_run: bool = typer.Option(False, "--dry-run", help="실제 변경 없이 시나리오만 출력."),
    force: bool = typer.Option(False, "--force", help="medium 위험까지 허용."),
) -> None:
    """특정 backup 으로 target 을 복원한다. apply 와 동일하나 backup_id 가 필수.

    backup_id 는 `anvyc list` 에서 확인 가능. 예시:
        anvyc restore 20260518-130000
        anvyc restore 20260518-130000 --dry-run
    """
    try:
        report = run_restore(
            root=root,
            backup_id=backup_id,
            config_path=config,
            only=only or None,
            dry_run=dry_run,
            force=force,
        )
    except ApplyBlockedError as e:
        from anvyc.utils.errors import print_blocked_error

        print_blocked_error(
            "restore",
            e.reasons,
            next_steps=e.next_steps,
            allow_force=e.allow_force,
            console=console,
        )
        raise typer.Exit(code=2) from e
    except FileNotFoundError as e:
        print_error(e)
        raise typer.Exit(code=1) from e

    _print_apply_report(report, label="restore")
    if not dry_run and report.has_error():
        raise typer.Exit(code=3)


@app.command(name="list", rich_help_panel=PANEL_CORE)
def list_(
    root: Path = typer.Option(Path(".anvyc"), "--root", help=".anvyc 디렉터리."),
) -> None:
    """보관 중인 backup 목록을 출력한다."""
    backups = list_backups(root)
    if not backups:
        console.print(f"[yellow]no backups under {_short_path(root)}/backups[/]")
        return
    table = Table(show_header=True, header_style="bold")
    table.add_column("current")
    table.add_column("backup_id")
    table.add_column("generated_utc")
    table.add_column("host")
    table.add_column("os/arch")
    table.add_column("tools")
    table.add_column("files", justify="right")
    for b in backups:
        table.add_row(
            "[green]●[/]" if b.is_current else "",
            b.backup_id,
            b.generated_at_utc,
            b.hostname,
            f"{b.os}/{b.arch}" if b.os else "",
            ",".join(b.included_tools),
            str(b.file_count),
        )
    console.print(table)


@app.command(name="scan-secrets", rich_help_panel=PANEL_CORE)
def scan_secrets(
    paths: list[Path] | None = typer.Argument(
        None, help="스캔할 파일/디렉터리. 지정 안 하면 --staged 필요."
    ),
    staged: bool = typer.Option(
        False, "--staged", help="현재 cwd 의 git 저장소에서 staged 파일만 스캔."
    ),
    root: Path | None = typer.Option(None, "--root", help="--staged 의 git repo 경로 override."),
    json_out: bool = typer.Option(False, "--json", help="기계 가독 JSON 출력."),
    quiet: bool = typer.Option(
        False, "--quiet", help="발견 시에도 메시지 최소화 (pre-commit hook 용)."
    ),
    force: bool = typer.Option(False, "--force", help="medium 까지 허용 (비-block)."),
) -> None:
    """secret 패턴을 스캔한다.

    exit code:
      0 — clean / 또는 force 로 medium 허용
      1 — block (critical/high/medium 발견)
    """
    import subprocess as _sp

    from anvyc.security.policy import evaluate
    from anvyc.security.scanner import scan_paths

    targets: list[Path] = []
    if staged:
        repo_root = (root or Path.cwd()).resolve()
        try:
            out = _sp.run(
                ["git", "diff", "--cached", "--name-only", "--diff-filter=ACMR"],
                cwd=str(repo_root),
                capture_output=True,
                text=True,
                check=True,
            ).stdout
        except _sp.CalledProcessError as e:
            print_error(f"git diff --cached 실패: {e.stderr}")
            raise typer.Exit(code=2) from e
        for rel in out.splitlines():
            rel = rel.strip()
            if not rel:
                continue
            targets.append(repo_root / rel)
    elif paths:
        targets = list(paths)
    else:
        console.print("[red]paths 또는 --staged 중 하나를 지정해야 합니다[/]")
        raise typer.Exit(code=2)

    findings = scan_paths([t for t in targets if t.exists()])
    decision = evaluate(findings, force=force)

    if json_out:
        payload = {
            "findings": [
                {
                    "path": str(f.path),
                    "line": f.line_number,
                    "pattern": f.pattern,
                    "severity": f.severity,
                    "excerpt": f.excerpt,
                }
                for f in findings
            ],
            "block": decision.block,
            "reasons": decision.reasons,
        }
        typer.echo(jsonlib.dumps(payload, ensure_ascii=False, indent=2))
    elif not quiet:
        if not findings:
            console.print("[green]scan-secrets: clean[/]")
        else:
            table = Table(show_header=True, header_style="bold")
            table.add_column("severity")
            table.add_column("pattern")
            table.add_column("location")
            table.add_column("line", justify="right")
            for f in findings:
                style = {
                    "critical": "red bold",
                    "high": "red",
                    "medium": "yellow",
                    "low": "dim",
                }.get(f.severity, "white")
                table.add_row(
                    f"[{style}]{f.severity}[/]",
                    f.pattern,
                    _short_path(f.path),
                    str(f.line_number),
                )
            console.print(table)
            if decision.block:
                console.print("\n[red bold]차단됨 — reasons:[/]")
                for r in decision.reasons[:5]:
                    console.print(f"  • {r}")

    raise typer.Exit(code=1 if decision.block else 0)


@git_app.command("init")
def git_init(
    root: Path = typer.Option(Path(".anvyc"), "--root", help=".anvyc 디렉터리."),
) -> None:
    """.anvyc 영역을 Git 저장소로 초기화. .gitignore + pre-commit hook 자동 설치."""
    from anvyc.storage.git import GitError, init_repo

    try:
        init_repo(root.resolve())
    except GitError as e:
        print_error(e)
        raise typer.Exit(code=1) from e
    console.print(f"[green]git init OK[/] {_short_path(root.resolve())}")
    console.print("  [dim]pre-commit hook 설치됨 — push 전 secret scan 자동 실행[/]")


@git_app.command("status")
def git_status(
    root: Path = typer.Option(Path(".anvyc"), "--root", help=".anvyc 디렉터리."),
) -> None:
    """.anvyc 영역의 git status (--short)."""
    from anvyc.storage.git import GitError, status

    try:
        out = status(root.resolve())
    except GitError as e:
        print_error(e)
        raise typer.Exit(code=1) from e
    if out.strip():
        typer.echo(out, nl=False)
    else:
        console.print("[green]clean[/]")


@git_app.command("commit")
def git_commit(
    message: str = typer.Option(..., "-m", "--message", help="커밋 메시지."),
    root: Path = typer.Option(Path(".anvyc"), "--root", help=".anvyc 디렉터리."),
) -> None:
    """.anvyc 영역의 git commit. pre-commit hook 이 secret scan 강제."""
    from anvyc.storage.git import GitError, commit

    try:
        out = commit(root.resolve(), message)
    except GitError as e:
        print_error(f"commit failed: {e}")
        raise typer.Exit(code=1) from e
    if out:
        typer.echo(out, nl=False)


@git_app.command("push")
def git_push(
    remote: str = typer.Option("origin", "--remote"),
    branch: str | None = typer.Option(None, "--branch"),
    root: Path = typer.Option(Path(".anvyc"), "--root", help=".anvyc 디렉터리."),
) -> None:
    """.anvyc 영역의 git push."""
    from anvyc.storage.git import GitError, push

    try:
        out = push(root.resolve(), remote=remote, branch=branch)
    except GitError as e:
        print_error(f"push failed: {e}")
        raise typer.Exit(code=1) from e
    if out:
        typer.echo(out, nl=False)


@sops_app.command("encrypt")
def sops_encrypt(
    src: Path = typer.Argument(..., help="암호화할 파일 (평문)."),
    output: Path | None = typer.Option(None, "-o", "--output", help="출력 경로. 미지정 시 자동."),
    mode: str | None = typer.Option(
        None, "--mode", help="binary | inplace. 미지정 시 yaml 의 format."
    ),
    config: Path | None = typer.Option(None, "--config", help="anvyc.yaml 위치."),
) -> None:
    """파일을 SOPS 로 암호화. anvyc.yaml security.sops 의 recipients 사용."""
    from anvyc.core.config import load_anvyc_config
    from anvyc.core.sops import SopsError
    from anvyc.core.sops import encrypt as sops_encrypt_fn

    cfg = load_anvyc_config(config)
    recipients = cfg.security.sops.age_recipients
    if not recipients:
        console.print("[red]anvyc.yaml security.sops.age_recipients 가 비어 있습니다.[/]")
        raise typer.Exit(code=2)
    used_mode = mode or cfg.security.sops.format or "binary"
    if output is None:
        if used_mode == "inplace":
            output = src.with_suffix(src.suffix + ".sops")
        else:
            output = src.with_suffix(src.suffix + ".sops.json")
    try:
        sops_encrypt_fn(src, output, recipients, mode=used_mode)
    except SopsError as e:
        print_error(f"encrypt 실패: {e}")
        raise typer.Exit(code=1) from e
    console.print(f"[green]encrypted[/] {_short_path(src)} → {_short_path(output)}  ({used_mode})")


@sops_app.command("decrypt")
def sops_decrypt(
    src: Path = typer.Argument(..., help="SOPS 암호화 파일."),
    output: Path | None = typer.Option(
        None, "-o", "--output", help="평문 출력 경로. 미지정 시 stdout."
    ),
    config: Path | None = typer.Option(None, "--config", help="anvyc.yaml 위치."),
) -> None:
    """SOPS 파일을 복호화. anvyc.yaml security.sops.age_identity_file 사용.

    src 의 파일명에 .sops.json 이 있으면 binary 모드, 아니면 inplace 모드로 자동 판정.
    """
    import tempfile

    from anvyc.core.config import load_anvyc_config
    from anvyc.core.sops import SopsError
    from anvyc.core.sops import decrypt as sops_decrypt_fn

    cfg = load_anvyc_config(config)
    identity = Path(cfg.security.sops.age_identity_file).expanduser()
    identity_arg: Path | None = identity if identity.is_file() else None

    name = src.name.lower()
    mode = "binary" if ".sops.json" in name else "inplace"

    # output 미지정 시 stdout — temp 로 일단 받아서 출력
    if output is None or str(output) == "-":
        with tempfile.NamedTemporaryFile(delete=False) as tf:
            tmp = Path(tf.name)
        try:
            sops_decrypt_fn(src, tmp, identity_file=identity_arg, mode=mode, key_cmd=cfg.security.sops.age_key_cmd)
            typer.echo(tmp.read_text(), nl=False)
        except SopsError as e:
            print_error(f"decrypt 실패: {e}")
            raise typer.Exit(code=1) from e
        finally:
            with contextlib.suppress(OSError):
                tmp.unlink()
        return

    try:
        sops_decrypt_fn(src, output, identity_file=identity_arg, mode=mode, key_cmd=cfg.security.sops.age_key_cmd)
    except SopsError as e:
        print_error(f"decrypt 실패: {e}")
        raise typer.Exit(code=1) from e
    console.print(f"[green]decrypted[/] {_short_path(src)} → {_short_path(output)}  ({mode})")


@sops_app.command("rotate-keys")
def sops_rotate_keys(
    root: Path = typer.Option(Path(".anvyc"), "--root", help=".anvyc 디렉터리."),
    backup_id: str | None = typer.Option(
        None, "--backup-id", help="특정 backup 만. 미지정 시 모든 backup."
    ),
    dry_run: bool = typer.Option(False, "--dry-run", help="변경 없이 처리 대상만 출력."),
    strict: bool = typer.Option(
        False, "--strict", help="1건 실패 시 즉시 exit 1 (default: continue)."
    ),
    config: Path | None = typer.Option(None, "--config", help="anvyc.yaml 위치."),
) -> None:
    """모든 backup 의 SOPS 파일을 anvyc.yaml 의 현재 age_recipients 로 재암호화."""
    import json as _jl

    from anvyc.core.config import load_anvyc_config
    from anvyc.core.sops import SopsError, rotate_recipients

    cfg = load_anvyc_config(config)
    recipients = cfg.security.sops.age_recipients
    if not recipients:
        console.print("[red]anvyc.yaml security.sops.age_recipients 가 비어 있습니다.[/]")
        raise typer.Exit(code=2)
    identity = Path(cfg.security.sops.age_identity_file).expanduser()
    identity_arg: Path | None = identity if identity.is_file() else None

    backups_root = root / "backups"
    if not backups_root.is_dir():
        console.print(f"[yellow]no backups under {_short_path(root)}/backups[/]")
        raise typer.Exit(code=0)

    if backup_id:
        target_backups = [backups_root / backup_id]
        if not target_backups[0].is_dir():
            console.print(f"[red]backup not found: {backup_id}[/]")
            raise typer.Exit(code=1)
    else:
        target_backups = sorted([d for d in backups_root.iterdir() if d.is_dir()])

    rotated: list[Path] = []
    skipped: list[Path] = []
    failed: list[tuple[Path, str]] = []

    for backup_dir in target_backups:
        meta_path = backup_dir / "metadata.json"
        if not meta_path.is_file():
            continue
        try:
            meta = _jl.loads(meta_path.read_text())
        except (OSError, ValueError):
            continue
        for entry in meta.get("files") or []:
            enc = entry.get("encryption", "")
            if not enc.startswith("sops/"):
                continue
            mode = "inplace" if enc.endswith("/inplace") else "binary"
            sops_file = backup_dir / str(entry.get("sourcePath", ""))
            if not sops_file.is_file():
                skipped.append(sops_file)
                continue
            if dry_run:
                rotated.append(sops_file)
                continue
            try:
                rotate_recipients(sops_file, recipients, identity_file=identity_arg, mode=mode, key_cmd=cfg.security.sops.age_key_cmd)
                rotated.append(sops_file)
            except SopsError as e:
                failed.append((sops_file, str(e)))
                if strict:
                    console.print(f"[red bold]strict mode — abort: {sops_file} ({e})[/]")
                    raise typer.Exit(code=1) from e

    # 보고
    label = "would-rotate" if dry_run else "rotated"
    console.print(f"[green]{label}[/] {len(rotated)} files")
    if skipped:
        console.print(f"[dim]skipped (missing): {len(skipped)}[/]")
    if failed:
        console.print(f"[red]failed: {len(failed)}[/]")
        for f, err in failed[:5]:
            console.print(f"  • {_short_path(f)}: {err}")
        if len(failed) > 5:
            console.print(f"  ... and {len(failed) - 5} more")
        if not strict:
            raise typer.Exit(code=3)


# ============================================================================
# config / tools subcommands (v0.6.3 — W3)
# ============================================================================


def _resolve_anvyc_yaml(explicit: Path | None) -> Path:
    """anvyc.yaml 경로 결정. config.py 와 동일한 후보 순서."""
    candidates: list[Path] = []
    if explicit is not None:
        candidates.append(explicit)
    candidates.extend(
        [
            Path.cwd() / "anvyc.yaml",
            Path.cwd() / ".anvyc" / "anvyc.yaml",
            Path("~/.anvyc/anvyc.yaml").expanduser(),
        ]
    )
    for c in candidates:
        if c.is_file():
            return c
    return candidates[0]


def _resolve_roots_target(config: Path | None, local: bool) -> Path:
    """roots 명령 대상 파일. 기본 전역 ~/.anvyc/anvyc.yaml, --local 은 cwd-우선."""
    if config is not None:
        return config
    if local:
        return _resolve_anvyc_yaml(None)
    return Path("~/.anvyc/anvyc.yaml").expanduser()


@config_app.command("edit")
def config_edit(
    config: Path | None = typer.Option(None, "--config", help="명시 anvyc.yaml 경로."),
) -> None:
    """`$EDITOR` 로 `anvyc.yaml` 을 편집 후 schema 검증.

    편집 전 자동으로 `.bak.<ts>` 백업 생성. invalid yaml 또는 schema 위반 시
    원본 복구 + exit 1.
    """
    import os
    import shlex
    import shutil
    import time

    yaml_path = _resolve_anvyc_yaml(config)
    if not yaml_path.is_file():
        console.print(
            f"[red]error[/] anvyc.yaml 부재: {yaml_path}\n"
            f"  → anvyc init 으로 생성 후 다시 시도하세요."
        )
        raise typer.Exit(code=1)

    ts = time.strftime("%Y%m%d-%H%M%S")
    bak_path = yaml_path.with_suffix(yaml_path.suffix + f".bak.{ts}")
    shutil.copy2(yaml_path, bak_path)

    editor = os.environ.get("EDITOR") or "vi"
    try:
        editor_argv = shlex.split(editor)
    except ValueError as e:
        print_error(f"EDITOR 파싱 실패: {e}")
        bak_path.unlink(missing_ok=True)
        raise typer.Exit(code=1) from e
    try:
        proc = subprocess.run([*editor_argv, str(yaml_path)])
    except FileNotFoundError:
        console.print(f"[red]error[/] EDITOR 실행 실패: {editor}")
        bak_path.unlink(missing_ok=True)
        raise typer.Exit(code=1) from None
    if proc.returncode != 0:
        console.print(f"[yellow]editor exit {proc.returncode} — 변경 폐기[/]")
        shutil.copy2(bak_path, yaml_path)
        bak_path.unlink(missing_ok=True)
        raise typer.Exit(code=proc.returncode)

    # schema 검증
    try:
        import yaml as _yaml

        with yaml_path.open("r", encoding="utf-8") as f:
            _yaml.safe_load(f)
        from anvyc.core.config import load_anvyc_config

        load_anvyc_config(yaml_path)
    except Exception as e:
        print_error(f"schema 검증 실패: {e}")
        console.print(f"[dim]원본 복구: {bak_path} → {yaml_path}[/]")
        shutil.copy2(bak_path, yaml_path)
        raise typer.Exit(code=1) from e

    console.print(f"[green]ok[/] schema 검증 통과 ({yaml_path})")
    console.print(f"[dim]backup: {bak_path}[/]")


@config_app.command("show")
def config_show(
    effective: bool = typer.Option(
        False,
        "--effective",
        help="default 값까지 채워진 effective view (default: raw).",
    ),
    json_out: bool = typer.Option(
        False, "--json", help="기계 가독 JSON 출력 (--effective 와 함께 권장)."
    ),
    config: Path | None = typer.Option(None, "--config"),
) -> None:
    """`anvyc.yaml` 을 raw 또는 effective view 로 출력 (yaml / json).

    조합:
      (no flag)               → raw yaml
      --effective             → effective yaml (default 채워짐)
      --json                  → raw → 무의미, --effective 와 함께 사용
      --effective --json      → effective dict JSON
    """
    yaml_path = _resolve_anvyc_yaml(config)
    if not yaml_path.is_file():
        console.print(f"[red]error[/] anvyc.yaml 부재: {yaml_path}")
        raise typer.Exit(code=1)

    if not effective:
        if json_out:
            console.print(
                "[yellow]warning[/] --json 은 --effective 와 함께 사용 권장 (raw yaml 그대로 출력)"
            )
        typer.echo(yaml_path.read_text(encoding="utf-8"))
        return

    import dataclasses

    import yaml as _yaml

    from anvyc.core.config import load_anvyc_config

    cfg = load_anvyc_config(yaml_path)
    payload = dataclasses.asdict(cfg)
    payload.pop("source", None)
    payload.pop("overlay_source", None)

    if json_out:
        typer.echo(jsonlib.dumps(payload, ensure_ascii=False, indent=2, default=str))
    else:
        typer.echo(_yaml.safe_dump(payload, sort_keys=False, allow_unicode=True))


# ============================================================================
# config roots subcommands
# ============================================================================


@roots_app.command("list")
def roots_list(
    config: Path | None = typer.Option(None, "--config", help="명시 anvyc.yaml 경로."),
    local: bool = typer.Option(False, "--local", help="cwd-우선 해석(기본: 전역)."),
    json_out: bool = typer.Option(False, "--json", help="기계 가독 JSON 출력."),
) -> None:
    """등록된 컨테이너 root 를 출처/존재/프로젝트 수와 함께 출력."""
    import json as _json

    from rich.markup import escape

    from anvyc.core.project_roots_edit import load_roots_model

    target = _resolve_roots_target(config, local)
    model = load_roots_model(target)
    if json_out:
        payload = {
            "config": str(target),
            "explicit": model.explicit,
            "roots": [
                {"path": e.path, "source": e.source, "exists": e.exists, "projects": e.projects}
                for e in model.entries
            ],
        }
        typer.echo(_json.dumps(payload, ensure_ascii=False))
        return
    console.print(
        f"[dim]config: {escape(str(target))} ({'explicit' if model.explicit else 'default'})[/]"
    )
    for e in model.entries:
        mark = "✓" if e.exists else "✗"
        console.print(
            f"  {escape(e.path):24} [dim]({e.source})[/]  {mark}  [dim]{e.projects} projects[/]",
            soft_wrap=True,
        )


@roots_app.command("add")
def roots_add(
    paths: list[str] = typer.Argument(..., help="추가할 컨테이너 root(다수 가능)."),
    config: Path | None = typer.Option(None, "--config", help="명시 anvyc.yaml 경로."),
    local: bool = typer.Option(False, "--local", help="cwd-우선 해석(기본: 전역)."),
) -> None:
    """컨테이너 root 를 추가한다(첫 추가 시 defaults 를 명시 리스트로 구체화)."""
    from rich.markup import escape

    from anvyc.core.project_roots_edit import add_roots

    target = _resolve_roots_target(config, local)
    res = add_roots(target, paths)
    for w in res.warnings:
        console.print(f"[yellow]warning[/] {escape(w)}")
    if res.materialized and res.written:
        console.print("[dim]defaults 를 명시 리스트로 구체화함[/]")
    for p in res.added:
        console.print(f"[green]added[/] {escape(p)}")
    for p in res.skipped:
        console.print(f"[dim]skip[/] {escape(p)} (이미 등록됨)")
    if res.written:
        console.print(f"[dim]→ {escape(str(target))}[/]")
    else:
        console.print("[dim]변경 없음[/]")


@roots_app.command("rm")
def roots_rm(
    paths: list[str] = typer.Argument(..., help="제거할 컨테이너 root(다수 가능)."),
    config: Path | None = typer.Option(None, "--config", help="명시 anvyc.yaml 경로."),
    local: bool = typer.Option(False, "--local", help="cwd-우선 해석(기본: 전역)."),
) -> None:
    """컨테이너 root 를 제거한다(결과가 비면 defaults 로 복귀)."""
    from rich.markup import escape

    from anvyc.core.project_roots_edit import remove_roots

    target = _resolve_roots_target(config, local)
    res = remove_roots(target, paths)
    for p in res.removed:
        console.print(f"[green]removed[/] {escape(p)}")
    for p in res.skipped:
        console.print(f"[yellow]warning[/] {escape(p)} (목록에 없음)")
    if res.cleared_to_default:
        console.print("[dim]명시 리스트 비어 default 로 복귀[/]")
    if res.written:
        console.print(f"[dim]→ {escape(str(target))}[/]")
    elif not res.removed:
        console.print("[dim]변경 없음[/]")


@roots_app.command("clear")
def roots_clear(
    config: Path | None = typer.Option(None, "--config", help="명시 anvyc.yaml 경로."),
    local: bool = typer.Option(False, "--local", help="cwd-우선 해석(기본: 전역)."),
) -> None:
    """명시 project_roots 를 모두 제거하고 내장 defaults 로 복귀한다."""
    from rich.markup import escape

    from anvyc.core.project_roots_edit import clear_roots

    target = _resolve_roots_target(config, local)
    res = clear_roots(target)
    if not res.written:
        console.print("[dim]이미 default 사용 중 — 변경 없음[/]")
        return
    console.print(f"[green]cleared[/] {len(res.removed)} explicit root(s)")
    console.print("[dim]default 복귀: " + escape(", ".join(res.effective_after)) + "[/]")
    console.print(f"[dim]→ {escape(str(target))}[/]")


@projects_app.command("list")
def projects_list(
    config: Path | None = typer.Option(None, "--config", help="명시 anvyc.yaml 경로."),
    local: bool = typer.Option(False, "--local", help="cwd-우선 해석(기본: 전역)."),
    json_out: bool = typer.Option(False, "--json", help="기계 가독 JSON 출력."),
) -> None:
    """개별 포함(projects) + 제외(exclude_projects) 를 존재/마커와 함께 출력."""
    import json as _json

    from rich.markup import escape

    from anvyc.core.project_roots_edit import load_projects_model

    target = _resolve_roots_target(config, local)
    model = load_projects_model(target)
    if json_out:
        payload = {
            "config": str(target),
            "includes": [
                {"path": e.path, "exists": e.exists, "has_marker": e.has_marker}
                for e in model.includes
            ],
            "excludes": [{"path": e.path, "exists": e.exists} for e in model.excludes],
        }
        typer.echo(_json.dumps(payload, ensure_ascii=False))
        return
    if not model.includes and not model.excludes:
        console.print("[dim]등록된 개별 프로젝트 없음 (config roots 의 컨테이너만 사용 중)[/]")
        return
    console.print(f"[dim]config: {escape(str(target))}[/]")
    for e in model.includes:
        mark = "✓" if e.exists else "✗"
        warn = "" if e.has_marker else " [yellow](마커 없음)[/]"
        console.print(f"  [green]+[/] {escape(e.path):28} {mark}{warn}", soft_wrap=True)
    for e in model.excludes:
        mark = "✓" if e.exists else "✗"
        console.print(f"  [red]-[/] {escape(e.path):28} {mark} [dim](exclude)[/]", soft_wrap=True)


def _print_projects_result(res: ProjectsEditResult, target: Path) -> None:
    from rich.markup import escape

    for w in res.warnings:
        console.print(f"[yellow]warning[/] {escape(w)}")
    for p in res.added:
        console.print(f"[green]added[/] {escape(p)}")
    for p in res.removed:
        console.print(f"[green]removed[/] {escape(p)}")
    for p in res.skipped:
        console.print(f"[dim]skip[/] {escape(p)}")
    if res.written:
        console.print(f"[dim]→ {escape(str(target))}[/]")
    else:
        console.print("[dim]변경 없음[/]")


@projects_app.command("add")
def projects_add(
    paths: list[str] = typer.Argument(..., help="추가할 개별 프로젝트(다수 가능)."),
    config: Path | None = typer.Option(None, "--config", help="명시 anvyc.yaml 경로."),
    local: bool = typer.Option(False, "--local", help="cwd-우선 해석(기본: 전역)."),
) -> None:
    """개별 프로젝트를 포함 목록에 추가한다(마커 없으면 경고)."""
    from anvyc.core.project_roots_edit import add_projects

    target = _resolve_roots_target(config, local)
    _print_projects_result(add_projects(target, paths), target)


@projects_app.command("rm")
def projects_rm(
    paths: list[str] = typer.Argument(..., help="포함 목록에서 제거할 프로젝트(다수 가능)."),
    config: Path | None = typer.Option(None, "--config", help="명시 anvyc.yaml 경로."),
    local: bool = typer.Option(False, "--local", help="cwd-우선 해석(기본: 전역)."),
) -> None:
    """개별 프로젝트를 포함 목록에서 제거한다."""
    from anvyc.core.project_roots_edit import remove_projects

    target = _resolve_roots_target(config, local)
    _print_projects_result(remove_projects(target, paths), target)


@projects_app.command("exclude")
def projects_exclude(
    paths: list[str] = typer.Argument(..., help="모든 스캔에서 제외할 프로젝트(다수 가능)."),
    config: Path | None = typer.Option(None, "--config", help="명시 anvyc.yaml 경로."),
    local: bool = typer.Option(False, "--local", help="cwd-우선 해석(기본: 전역)."),
) -> None:
    """개별 프로젝트를 제외 목록(exclude_projects)에 추가한다."""
    from anvyc.core.project_roots_edit import exclude_project

    target = _resolve_roots_target(config, local)
    _print_projects_result(exclude_project(target, paths), target)


@projects_app.command("unexclude")
def projects_unexclude(
    paths: list[str] = typer.Argument(..., help="제외 목록에서 해제할 프로젝트(다수 가능)."),
    config: Path | None = typer.Option(None, "--config", help="명시 anvyc.yaml 경로."),
    local: bool = typer.Option(False, "--local", help="cwd-우선 해석(기본: 전역)."),
) -> None:
    """개별 프로젝트를 제외 목록에서 해제한다."""
    from anvyc.core.project_roots_edit import unexclude_project

    target = _resolve_roots_target(config, local)
    _print_projects_result(unexclude_project(target, paths), target)


def _collect_tools_rows(config: Path | None) -> list[dict[str, Any]]:
    """tools list / MCP tools_list 의 row 데이터 (core SoT 위임, PR3).

    실제 빌드는 `core.tools_select.collect_tool_rows` 가 담당한다 (configure 와 단일
    소스 공유). MCP server 의 `from anvyc.cli import _collect_tools_rows` 호환을 위해
    이름/시그니처는 유지한다.
    """
    from anvyc.core.tools_select import collect_tool_rows

    return collect_tool_rows(config)


@tools_app.command("list")
def tools_list(
    config: Path | None = typer.Option(None, "--config"),
    json_out: bool = typer.Option(False, "--json", help="기계 가독 JSON 출력."),
) -> None:
    """anvyc 가 관리하는 도구들의 메타데이터 + 상태 표시.

    컬럼: tool · category · enabled · detected · files · secrets · 설명(summary).
    정확한 기본 포함/제외 목록 등 전체 메타는 `--json` 으로 확인한다.
    """
    from anvyc.adapters.base import PLANNED_ADAPTERS

    rows = _collect_tools_rows(config)

    if json_out:
        typer.echo(jsonlib.dumps(rows, ensure_ascii=False, indent=2))
        return

    table = Table(show_header=True, header_style="bold")
    table.add_column("tool")
    table.add_column("category", style="cyan", no_wrap=True)
    table.add_column("enabled", justify="center")
    table.add_column("detected", justify="center")
    table.add_column("files", justify="right")
    table.add_column("secrets", justify="right")
    # summary 는 wrap 허용 — 넓은 터미널에선 도구당 1행, 좁으면 status 컬럼을
    # 보존한 채 설명만 여러 줄로 접힌다(전체 텍스트는 --json 에도 존재).
    table.add_column("설명", style="dim")

    for r in rows:
        table.add_row(
            r["tool"],
            r["category"],
            "[green]✓[/]" if r["enabled"] else "[dim]✗[/]",
            "[green]✓[/]" if r["detected"] else "[yellow]✗[/]",
            str(r["files"]),
            str(r["secrets"]),
            r["summary"],
        )

    console.print(table)
    if PLANNED_ADAPTERS:
        console.print(
            f"[dim]미지원 (향후 adapter 후보): {', '.join(PLANNED_ADAPTERS)} — "
            "docs/improvement-plan-tools-selection.md 참조[/]"
        )
    console.print("[dim]정확한 기본 포함/제외 목록은 [cyan]--json[/] 출력 참조.[/]")
    console.print("[dim]도구 enable/disable 변경: [cyan]anvyc tools configure[/][/]")


def _parse_toggle_indices(answer: str, count: int) -> list[int]:
    """'3,5,7' 같은 입력을 1..count 범위의 유효 1-based 번호 리스트로. 무효 토큰은 무시."""
    out: list[int] = []
    for tok in answer.replace(" ", "").split(","):
        if not tok:
            continue
        try:
            i = int(tok)
        except ValueError:
            continue
        if 1 <= i <= count and i not in out:
            out.append(i)
    return out


def _textual_available() -> bool:
    """`[tui]` extra(textual) 설치 여부 — import 없이 find_spec 로 확인."""
    import importlib.util

    return importlib.util.find_spec("textual") is not None


def _numbered_tool_select(choices: list[ToolChoice], *, fell_back: bool) -> dict[str, bool]:
    """번호 토글 메뉴 (TUI 폴백/명시) — 표 출력 + 번호 입력 → name→enabled 맵."""
    from anvyc.core.tools_select import apply_toggles

    if fell_back:
        console.print("[dim]([tui] extra 미설치 또는 비-TTY — 번호 토글 메뉴 사용)[/]")
    table = Table(show_header=True, header_style="bold")
    table.add_column("#", justify="right")
    table.add_column("tool")
    table.add_column("category", style="cyan", no_wrap=True)
    table.add_column("state", justify="center")
    table.add_column("detected", justify="center")
    table.add_column("설명", style="dim")
    for i, c in enumerate(choices, start=1):
        table.add_row(
            str(i),
            c.name,
            c.category,
            "[green]✓ on[/]" if c.enabled else "[dim]✗ off[/]",
            "[green]✓[/]" if c.detected else "[yellow]✗[/]",
            c.summary,
        )
    console.print(table)
    answer = typer.prompt(
        "토글할 번호 (쉼표 구분, 빈 입력=변경 없음)", default="", show_default=False
    )
    indices = _parse_toggle_indices(answer, len(choices))
    return apply_toggles(choices, indices)


@tools_app.command("configure")
def tools_configure(
    config: Path | None = typer.Option(None, "--config", help="명시 anvyc.yaml 경로."),
    no_tui: bool = typer.Option(
        False,
        "--no-tui",
        help="체크박스 TUI 대신 번호 토글 메뉴 사용 (비-TTY / [tui] 미설치 시 자동).",
    ),
    yes: bool = typer.Option(
        False, "--yes", "-y", help="변경 미리보기 후 확인 프롬프트 없이 저장."
    ),
) -> None:
    """도구 enable/disable 를 선택해 anvyc.yaml 에 반영 (재실행 가능).

    `[tui]` extra(textual) 가 있고 TTY 면 체크박스 TUI, 아니면 번호 토글 메뉴를 쓴다.
    선택 → 변경 미리보기 → 확인 후 저장한다. 저장 전 원본을 `.bak` 으로 백업하며,
    각 도구의 다른 설정(files/include/exclude/extra)과 다른 섹션
    (security/storage/secrets/cost)은 보존한다. (안전: secret 값 미접촉)
    """
    from anvyc.core.tools_select import apply_enabled, collect_choices, plan_changes

    yaml_path = _resolve_anvyc_yaml(config)
    if not yaml_path.is_file():
        print_error(
            f"anvyc.yaml 부재: {yaml_path}\n"
            "  먼저 [cyan]anvyc init[/] (또는 [cyan]anvyc init --interactive[/]) 로 설정을 생성하세요."
        )
        raise typer.Exit(code=1)

    choices: list[ToolChoice] = collect_choices(yaml_path)
    console.print(f"[bold]anvyc tools configure[/] — {yaml_path}")

    if (not no_tui) and sys.stdout.isatty() and _textual_available():
        from anvyc.ui.tui import run_tui_selection

        targets = run_tui_selection(choices)
        if targets is None:
            console.print("[yellow]aborted — nothing written[/]")
            raise typer.Exit(code=0)
    else:
        targets = _numbered_tool_select(choices, fell_back=not no_tui)

    changes = plan_changes(choices, targets)
    if not changes:
        console.print("[yellow]변경 없음 — 종료[/]")
        raise typer.Exit(code=0)

    console.print("\n[bold]변경 미리보기[/]")
    for ch in changes:
        before = "on" if ch.before else "off"
        after = "[green]on[/]" if ch.after else "[red]off[/]"
        console.print(f"  • {ch.name}: {before} → {after}")

    if not yes and not _confirm(f"\n{yaml_path} 에 저장할까요? (원본은 .bak 백업)", default=True):
        console.print("[yellow]aborted — nothing written[/]")
        raise typer.Exit(code=0)

    try:
        result = apply_enabled(yaml_path, targets)
    except Exception as exc:  # CLI 경계 — 파싱/IO 오류를 사용자 친화 메시지로 변환
        print_error(f"저장 실패: {exc}")
        raise typer.Exit(code=1) from exc

    console.print(f"[green]wrote[/] {result.config_path}")
    if result.backup_path is not None:
        console.print(f"[dim]backup[/] {result.backup_path}")
    console.print("[dim]확인: [cyan]anvyc tools list[/] · [cyan]anvyc doctor[/][/]")


# ============================================================================
# project subcommand (v0.8.0 — W7.3)
# ============================================================================


@project_app.command("show")
def project_show(
    path: Path = typer.Option(Path.cwd(), "--path", help="대상 project root (default: cwd)."),
    json_out: bool = typer.Option(False, "--json", help="기계 가독 JSON 출력."),
    reveal_secrets: bool = typer.Option(
        False,
        "--reveal-secrets",
        help="dev_env 의 secret 패턴 매칭 값을 raw 로 노출 (default: ***REDACTED***).",
    ),
) -> None:
    """cwd (또는 --path) 의 AWS / GitHub / Pulumi / dev_env 통합 view.

    D11c: dev_env 의 값에 anvyc secret PATTERNS 매칭 시 자동 ***REDACTED***.
    op:// 1Password reference 는 placeholder 이므로 redaction 면제.
    `--reveal-secrets` 지정 시 raw 값 출력 (위험 — agent/log 에 노출 주의).
    """
    if not path.exists():
        console.print(f"[red]error[/] path not found: {path}")
        raise typer.Exit(code=1)
    from anvyc.core.project_info import collect_project_info, ruleset_freshness, to_dict

    info = collect_project_info(path, redact_secrets=not reveal_secrets)
    payload = to_dict(info)
    if payload.get("ruleset") is not None:
        payload["ruleset"]["fresh"] = ruleset_freshness(path)  # 단일 조회에서만 (rbr 스크립트 1회)

    if json_out:
        typer.echo(jsonlib.dumps(payload, ensure_ascii=False, indent=2))
        return

    # human rendering
    console.print(f"[bold]path[/] {payload['path']}")
    console.print(f"[bold]aws_profile[/] {payload['aws_profile'] or '[dim](unset)[/]'}")
    console.print(f"[bold]gh_account[/] {payload['gh_account'] or '[dim](unset)[/]'}")
    # ownership — manifest 선언(L1 account-routing.yaml). gh_account 는 .envrc 라벨이라
    # 실체(정책상 이 저장소를 실제로 소유하는 계정)와 다를 수 있다 — 이 줄이 정책 SoT.
    # _origin_repo_slug 는 project_doctor 의 동일 로직을 그대로 재사용한다(worktree 등
    # caveat 를 문서 한 곳에서만 관리하기 위해 재구현하지 않음). cli.py 는 이미
    # `project doctor` 커맨드에서 project_doctor 를 지연 import 하므로 신규 계층 의존이
    # 아니고, private helper 재사용도 checks/account_identity.py 에 이미 전례가 있다.
    # 실체 조회(identity_probe)는 절대 호출하지 않는다 — project show 는 오프라인이어야
    # 한다(네트워크 대조는 project doctor 의 몫).
    from anvyc.core import account_manifest
    from anvyc.core.project_doctor import _origin_repo_slug

    _repo_slug = _origin_repo_slug(info)
    _resolved = account_manifest.resolve(_repo_slug) if _repo_slug else None
    if _resolved is not None:
        console.print(f"[bold]ownership[/] {_resolved.ownership_id}")
        if _resolved.commit_email:
            console.print(f"  • commit_email: {_resolved.commit_email}")
    elif _repo_slug:
        console.print(f"[bold]ownership[/] [yellow](미선언)[/] — {_repo_slug}")
    console.print(f"[bold]claude_account[/] {payload['claude_account'] or '[dim](unset)[/]'}")
    gh = payload.get("github") or []
    if gh:
        console.print("[bold]github[/]")
        for r in gh:
            console.print(
                f"  • {r['name']}: {r['owner']}/{r['repo']}"
                + (f"  (ssh alias: {r['ssh_alias']})" if r["ssh_alias"] else "")
                + f"  [{r['protocol']}]"
            )
    else:
        console.print("[bold]github[/] [dim](no remote)[/]")
    pul = payload.get("pulumi")
    if pul:
        stacks = ", ".join(pul["stacks"]) or "[dim](no stack)[/]"
        console.print(
            f"[bold]pulumi[/] {pul['project_name']} "
            f"(runtime={pul['runtime'] or '-'}, "
            f"backend={pul.get('backend') or '-'}, stacks={stacks})"
        )
    else:
        console.print("[bold]pulumi[/] [dim](no Pulumi.yaml)[/]")
    de = payload.get("dev_env") or {}
    if de:
        console.print(f"[bold]dev_env[/] ({len(de)} export(s))")
        for k, v in de.items():
            console.print(f"  {k}={v}")
    else:
        console.print("[bold]dev_env[/] [dim](no .envrc)[/]")
    tv = payload.get("tool_versions") or {}
    if tv:
        console.print(f"[bold]tool_versions[/] {tv}")


@app.command(rich_help_panel=PANEL_MCP)
def serve(
    mcp: bool = typer.Option(
        False, "--mcp", help="MCP server (stdio) 실행 — Claude Code/Cursor 호출 가능 (v0.9.0+)."
    ),
) -> None:
    """외부 도구를 위한 server mode (v0.9.0+).

    현재 지원: `--mcp` (stdio Model Context Protocol).
    Claude Code / Cursor 등이 mcp.json 으로 anvyc 의 5 read-only tool 호출.

    requires: `[mcp]` extra — 설치 방식별 명령은 `anvyc extras` (README §5.7).
    상세: docs/mcp-integration.md
    """
    if not mcp:
        console.print("[red]error[/] --mcp 옵션 필요 (현재 지원 transport).")
        raise typer.Exit(code=1)
    try:
        from anvyc.mcp.server import run as mcp_run
    except SystemExit as e:
        # mcp 미설치 시 mcp/server.py 가 SystemExit 던짐 — print_error 가
        # message 본문을 Rich escape 해 "[mcp]" 같은 pip extra 표기를 그대로
        # 노출 (PR #71 회귀 방지).
        print_error(e)
        raise typer.Exit(code=1) from e
    mcp_run()


@app.command(rich_help_panel=PANEL_PROJECT)
def prompt(
    path: Path = typer.Option(Path.cwd(), "--path", help="대상 디렉터리 (default: cwd)."),
    json_out: bool = typer.Option(False, "--json", help="기계 가독 JSON 출력 (key→value 매핑)."),
) -> None:
    """현재 디렉터리의 계정 라우팅을 shell prompt 용 한 줄로 출력 (v0.13.0+).

    설정된 필드만 공백 구분 `key:value` 로 출력하고, 없으면 빈 출력.
    starship custom command / powerlevel10k 세그먼트 연동 — docs/shell-prompt.md.
    prompt 컨텍스트라 어떤 오류도 셸을 깨지 않도록 조용히 빈 출력 + exit 0 한다.
    """
    segments: list[tuple[str, str]] = []
    try:
        if path.is_dir():
            from anvyc.core.project_info import collect_project_info

            # prompt 출력은 파생 계정 필드만 쓰므로 dev_env redaction 불필요.
            info = collect_project_info(path, redact_secrets=False)
            for label, value in (
                ("aws", info.aws_profile),
                ("gh", info.gh_account),
                ("claude", info.claude_account),
                ("pulumi", info.pulumi.get("backend") if info.pulumi else None),
            ):
                if value:
                    segments.append((label, str(value)))
    except Exception:
        # prompt 컨텍스트 — 어떤 실패도 셸 prompt 를 깨지 않도록 빈 출력으로 흡수.
        segments = []

    if json_out:
        typer.echo(jsonlib.dumps(dict(segments), ensure_ascii=False))
    elif segments:
        typer.echo(" ".join(f"{key}:{value}" for key, value in segments))


@project_app.command("doctor")
def project_doctor(
    path: Path = typer.Option(Path.cwd(), "--path", help="대상 project root (default: cwd)."),
    json_out: bool = typer.Option(False, "--json", help="기계 가독 JSON 출력."),
    strict: bool = typer.Option(False, "--strict", help="warning 이상 발견 시 exit 1."),
) -> None:
    """cwd (또는 --path) 의 connection 정합성 14 check.

     1. aws_profile_defined        .envrc AWS_PROFILE ↔ ~/.aws/config
     2. aws_account_status         인증 방식별 연결 상태 (SSO/static/assume-role/process)
     3. github_remote_parseable    origin URL parse
     4. gh_account_routing         origin ssh alias ↔ .envrc GH_CONFIG_DIR
     5. gh_identity_actual         gh 프로필 토큰의 실체 ↔ manifest ownership (CRITICAL)
     6. claude_account_dir_exists  .envrc CLAUDE_CONFIG_DIR → config 디렉터리 존재
     7. pulumi_stacks_valid        stack 이름 형식
     8. pulumi_backend_routing     Pulumi.yaml backend ↔ .envrc PULUMI_BACKEND_URL
     9. dev_env_secret_safety      raw secret 없이 op:// 사용 여부 (CRITICAL)
    10. tool_versions_installed    python/node binary PATH 존재
    11. ownership_declared         origin 있는 저장소의 manifest 선언 누락
    12. commit_identity_actual     manifest 선언 커밋 이메일 ↔ 실제 커밋 신원 (CRITICAL)
    13. public_repo_email_exposure 공개 저장소 커밋의 개인 이메일 노출
    14. worktree_rule_links       linked worktree 의 룰 자산(.cursor/·CLAUDE.md) 연결
    """
    if not path.exists():
        console.print(f"[red]error[/] path not found: {path}")
        raise typer.Exit(code=1)
    from anvyc.core.project_doctor import run_project_doctor

    report = run_project_doctor(path)

    if json_out:
        typer.echo(jsonlib.dumps(report.to_payload(), ensure_ascii=False, indent=2))
    else:
        _render_project_doctor(report)

    if strict and report.has_blocking():
        raise typer.Exit(code=1)


@project_app.command("list")
def project_list(
    roots: list[str] | None = typer.Option(
        None,
        "--root",
        help="scan root (반복 가능, 미지정 시 anvyc.yaml project_roots 또는 표준 루트).",
    ),
    json_out: bool = typer.Option(False, "--json", help="기계 가독 JSON 출력."),
    reveal_secrets: bool = typer.Option(
        False,
        "--reveal-secrets",
        help="dev_env secret 패턴 매칭 값을 raw 노출 (default: ***REDACTED***).",
    ),
) -> None:
    """입력 root(들) 의 모든 project 의 connection matrix.

    각 entry 는 `anvyc project show` 와 동일 schema (DESIGN §32).
    D11c redaction 동일 적용 — `--reveal-secrets` 명시 시 raw 값.
    """
    from anvyc.core.project_discovery import PROJECT_MARKERS, discover_projects
    from anvyc.core.project_info import collect_project_info, to_dict
    from anvyc.core.project_roots import resolve_project_roots
    from anvyc.core.project_scope import iter_project_dirs

    if roots:
        roots_arg = list(roots)
        projects = discover_projects(roots_arg)  # 명시 --root: 개별/제외 미적용(명시 override)
    else:
        roots_arg = list(resolve_project_roots())
        projects = iter_project_dirs(
            markers=PROJECT_MARKERS, max_depth=2
        )  # 무인자: projects/excludes honoring
    infos = [collect_project_info(p, redact_secrets=not reveal_secrets) for p in projects]
    payload = [to_dict(i) for i in infos]

    if json_out:
        typer.echo(jsonlib.dumps(payload, ensure_ascii=False, indent=2))
        return

    if not payload:
        console.print(f"[dim]no projects found under: {', '.join(roots_arg)}[/]")
        return

    console.print(f"[bold]{len(payload)} project(s) found[/]")
    table = Table(show_header=True, header_style="bold")
    table.add_column("path", style="cyan")
    table.add_column("aws_profile")
    table.add_column("gh_account")
    table.add_column("claude_account")
    table.add_column("github")
    table.add_column("pulumi")
    table.add_column("dev_env", justify="right")
    for entry in payload:
        gh_summary = "—"
        if entry["github"]:
            owners = sorted({r["owner"] for r in entry["github"]})
            gh_summary = ", ".join(owners)
        pul_summary = "—"
        if entry["pulumi"]:
            stacks = ",".join(entry["pulumi"]["stacks"]) or "(no stack)"
            pul_summary = f"{entry['pulumi']['project_name']} [{stacks}]"
        table.add_row(
            _short_path(Path(entry["path"])),
            entry["aws_profile"] or "—",
            entry["gh_account"] or "—",
            entry["claude_account"] or "—",
            gh_summary,
            pul_summary,
            str(len(entry["dev_env"])),
        )
    console.print(table)


@project_app.command("init")
def project_init(
    path: Path = typer.Option(Path.cwd(), "--path", help="대상 project root (default: cwd)."),
    account: str | None = typer.Option(
        None, "--account", "-a", help="gh account 직접 지정 (프롬프트 skip)."
    ),
    yes: bool = typer.Option(
        False, "--yes", "-y", help="비대화 — 도출값/기본 동작 자동 수락."
    ),
    no_allow: bool = typer.Option(False, "--no-allow", help="direnv allow 실행 안 함."),
    config: Path | None = typer.Option(
        None, "--config", help="anvyc.yaml 경로 (owner→account 매핑)."
    ),
) -> None:
    """origin 기준 gh 계정 라우팅 `.envrc` 스캐폴딩 (project doctor #3 의 교정 측면)."""
    import shutil

    from anvyc.core.config import load_anvyc_config
    from anvyc.core.project_init import (
        ensure_gitignore_entry,
        gh_account_logged_in,
        resolve_routing_account,
        write_envrc_gh_routing,
    )

    root = path.resolve()
    if not (root / ".git").exists():
        console.print(f"[red]error[/] git repo 아님 (.git 없음): {root}")
        raise typer.Exit(code=1)

    acct: str
    if account:
        acct = account
    else:
        owner_accounts = load_anvyc_config(config).doctor.gh_owner_accounts
        derived, _source = resolve_routing_account(root, owner_accounts)
        if yes:
            if not derived:
                console.print(
                    "[red]error[/] origin 에서 gh 계정 도출 불가 — --account 로 지정하세요."
                )
                raise typer.Exit(code=1)
            acct = derived
        elif derived:
            acct = typer.prompt("gh account", default=derived)
        else:
            acct = typer.prompt("gh account (예: 16bitdo)")

    if not gh_account_logged_in(acct):
        console.print(
            f"[yellow]warning[/] 계정 '{acct}' 미인증 "
            f"(~/.config/gh-{acct}/hosts.yml 없음). "
            f"`GH_CONFIG_DIR=~/.config/gh-{acct} gh auth login -h github.com` 로 로그인 권장."
        )
        if not yes and not _confirm("그래도 .envrc 를 작성할까요?", default=True):
            raise typer.Exit(code=0)

    envrc_status = write_envrc_gh_routing(root / ".envrc", acct)
    gi_changed = ensure_gitignore_entry(root / ".gitignore", ".envrc")

    if no_allow:
        allow_msg, allow_ok = "direnv allow skip (--no-allow) — 수동: direnv allow", True
    elif shutil.which("direnv"):
        rc = subprocess.run(["direnv", "allow", str(root)]).returncode
        allow_ok = rc == 0
        allow_msg = (
            "direnv allow 완료"
            if allow_ok
            else f"direnv allow 실패 (exit {rc}) — 수동: direnv allow"
        )
    else:
        allow_msg, allow_ok = "direnv 미설치 — 설치 후 `direnv allow` 필요", False

    console.print(f"[green]✓[/] .envrc GH_CONFIG_DIR → gh-{acct} ({envrc_status})")
    console.print(
        f"[green]✓[/] .gitignore .envrc 등록 ({'추가' if gi_changed else '이미 있음'})"
    )
    console.print(f"{'[green]✓[/]' if allow_ok else '[yellow]![/]'} {allow_msg}")
    console.print(
        f"[dim]statusline 은 해당 디렉터리에서 다음 Claude Code 재시작 후 🔑 {acct} 로 전환[/]"
    )


@app.command(rich_help_panel=PANEL_CONTROL)
def activity(
    json_out: bool = typer.Option(False, "--json", help="기계 가독 JSON 출력."),
    limit: int | None = typer.Option(None, "--limit", help="최대 표시 session 수"),
    agent: str | None = typer.Option(
        None,
        "--agent",
        help=(
            "단일 agent 만 조회 (claude_code / cursor / codex). 미지정 시 모든 "
            "등록 agent 통합 (CP-7). Cursor/Codex 는 현재 stub — 명시 시 "
            "NotImplementedError 메시지 표시."
        ),
    ),
) -> None:
    """AI agent session 활동 요약 (CP-7 멀티 에이전트 지원).

    기본 (--agent 미지정) 은 모든 등록 agent 의 union — 현재는 Claude Code
    transcript (`~/.claude*/projects/*/*.jsonl`) 만 impl 이라 byte-equal.
    Cursor / Codex 는 stub 으로 silent skip 된다 (단일 --agent 명시 시
    명시적 NotImplementedError 메시지).
    """
    try:
        sessions = collect_sessions(agent=agent)
    except KeyError as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(2) from e
    except NotImplementedError as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(2) from e
    if limit is not None:
        sessions = sessions[:limit]

    if json_out:
        payload = [s.to_dict() for s in sessions]
        typer.echo(jsonlib.dumps(payload, ensure_ascii=False, indent=2))
        return

    if not sessions:
        console.print("[dim]no Claude Code session found under ~/.claude*/projects/[/]")
        return

    console.print(f"[bold]{len(sessions)} session(s) found[/]")
    table = Table(show_header=True, header_style="bold")
    table.add_column("session", style="cyan")
    table.add_column("cwd")
    table.add_column("git", style="dim")
    table.add_column("events", justify="right")
    table.add_column("tool calls", justify="right")
    table.add_column("duration (s)", justify="right")
    table.add_column("top tools")
    for s in sessions:
        top_tools = ", ".join(f"{name}={cnt}" for name, cnt in s.tools_used.most_common(3))
        dur = f"{s.duration_seconds:.0f}" if s.duration_seconds is not None else "—"
        cwd_display = _short_path(Path(s.cwd)) if s.cwd else "—"
        table.add_row(
            s.session_id[:8],
            cwd_display,
            s.git_branch or "—",
            str(s.event_count),
            str(s.tool_call_count),
            dur,
            top_tools or "—",
        )
    console.print(table)


@snapshot_app.command("create")
def snapshot_create(
    label: str | None = typer.Option(
        None,
        "--label",
        "-l",
        help="사람 가독 label (선택). 의미 있는 마커 권장 (예: 'before-refactor').",
    ),
    session_id: str | None = typer.Option(
        None,
        "--session-id",
        help="Claude session id 명시 override. 미지정 시 CLAUDE*_SESSION_ID env 추출.",
    ),
    repo: Path = typer.Option(
        Path.cwd(),
        "--repo",
        help="git working tree 루트 (기본 cwd).",
    ),
    anvyc_root: Path | None = typer.Option(
        None,
        "--anvyc-root",
        help="`.anvyc/` 디렉터리 경로 override (기본 <repo>/.anvyc).",
    ),
    json_out: bool = typer.Option(False, "--json", help="기계 가독 JSON 출력."),
) -> None:
    """현재 workspace snapshot 1건 생성 (`git stash create` + meta).

    autopilot 의 reckless 변경 직전 명시적 marker 로 사용. working tree 가
    clean 이어도 시점 anchor 로 생성됨 (`working_clean=true`).

    저장 위치: `<anvyc_root>/snapshots/<id>/meta.json`
    git stash anchor: `refs/anvyc-snapshots/<id>` (GC 방지)

    CP-4 1/3 — list/diff (2/3), restore (3/3) 는 후속 PR.
    """
    anvyc_dir = anvyc_root or (repo / ".anvyc")
    try:
        meta = create_snapshot(repo, anvyc_dir, label=label, session_id=session_id)
    except ValueError as exc:
        typer.secho(f"error: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from exc

    if json_out:
        typer.echo(jsonlib.dumps(meta.to_dict(), ensure_ascii=False, indent=2))
        return

    console.print(f"[bold green]snapshot created[/]  id={meta.id}")
    if meta.label:
        console.print(f"  label:             {meta.label}")
    console.print(f"  branch:            {meta.git_branch or '—'}")
    console.print(f"  claude session:    {meta.claude_session_id or '—'}")
    console.print(f"  uncommitted files: {meta.uncommitted_count}")
    if meta.working_clean:
        console.print("  [dim]working tree clean — anchor marker only[/]")
    else:
        console.print(f"  git stash ref:     {meta.git_stash_ref or '—'}")
        console.print(f"  git stash sha:     {meta.git_stash_sha or '—'}")
    console.print(f"  meta:              {anvyc_dir / 'snapshots' / meta.id / 'meta.json'}")


@snapshot_app.command("list")
def snapshot_list(
    anvyc_root: Path | None = typer.Option(
        None,
        "--anvyc-root",
        help="`.anvyc/` 디렉터리 경로 override (기본 <cwd>/.anvyc).",
    ),
    limit: int | None = typer.Option(None, "--limit", help="최대 표시 snapshot 수."),
    json_out: bool = typer.Option(False, "--json", help="기계 가독 JSON 출력."),
) -> None:
    """`.anvyc/snapshots/` 인덱스를 created_at 내림차순으로 출력.

    CP-4 2/3 — 1/3 의 schema v1 위에 read-only query.
    """
    anvyc_dir = anvyc_root or (Path.cwd() / ".anvyc")
    snapshots = list_snapshots(anvyc_dir)
    if limit is not None:
        snapshots = snapshots[:limit]

    if json_out:
        typer.echo(jsonlib.dumps([m.to_dict() for m in snapshots], ensure_ascii=False, indent=2))
        return

    if not snapshots:
        console.print(f"[dim]no snapshots under {anvyc_dir / 'snapshots'}[/]")
        return

    console.print(f"[bold]{len(snapshots)} snapshot(s)[/]")
    table = Table(show_header=True, header_style="bold")
    table.add_column("id", style="cyan")
    table.add_column("created_at")
    table.add_column("branch", style="dim")
    table.add_column("label")
    table.add_column("files", justify="right")
    table.add_column("state")
    for m in snapshots:
        state = "[dim]clean[/]" if m.working_clean else "[yellow]has-stash[/]"
        table.add_row(
            m.id,
            m.created_at,
            m.git_branch or "—",
            m.label or "—",
            str(m.uncommitted_count),
            state,
        )
    console.print(table)


@snapshot_app.command("diff")
def snapshot_diff(
    snapshot_id: str = typer.Argument(..., help="비교 기준 snapshot id."),
    against: str | None = typer.Option(
        None,
        "--against",
        help="다른 snapshot id (지정 시 두 snapshot 의 stash 간 비교; 미지정 시 현재 working tree 와 비교).",
    ),
    repo: Path = typer.Option(Path.cwd(), "--repo", help="git working tree 루트."),
    anvyc_root: Path | None = typer.Option(
        None,
        "--anvyc-root",
        help="`.anvyc/` 디렉터리 경로 override (기본 <repo>/.anvyc).",
    ),
) -> None:
    """snapshot 의 stash sha 와 비교 대상 (현재 또는 다른 snapshot) 간 unified diff.

    CP-4 2/3 — read-only. working_clean=true 인 snapshot 은 비교 대상 없음
    안내 메시지만 반환.
    """
    anvyc_dir = anvyc_root or (repo / ".anvyc")
    try:
        diff_text = diff_snapshot(repo, anvyc_dir, snapshot_id, against=against)
    except SnapshotNotFoundError as exc:
        typer.secho(f"error: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from exc
    except SnapshotDiffError as exc:
        typer.secho(f"error: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2) from exc

    if diff_text:
        typer.echo(diff_text)
    # 빈 diff 는 silent — git diff 표준 동작과 일치.


@snapshot_app.command("restore")
def snapshot_restore(
    snapshot_id: str = typer.Argument(..., help="복원할 snapshot id."),
    force: bool = typer.Option(
        False,
        "--force",
        help="실제 복원 수행. 미지정 시 dry-run (계획만 출력, working tree 무변경).",
    ),
    yes: bool = typer.Option(
        False,
        "--yes",
        "-y",
        help="--force 시의 confirm prompt 자동 수락 (CI / 자동화용).",
    ),
    repo: Path = typer.Option(Path.cwd(), "--repo", help="git working tree 루트."),
    anvyc_root: Path | None = typer.Option(
        None,
        "--anvyc-root",
        help="`.anvyc/` 디렉터리 경로 override (기본 <repo>/.anvyc).",
    ),
) -> None:
    """snapshot 시점의 working tree 변경분을 현재 위에 apply (**destructive**).

    안전 절차:
    - 기본 dry-run — 변경 계획 + 경고만 출력 (working tree 무변경).
    - `--force` 시 실 실행. confirm prompt 가 한 번 더 요구 (`--yes` 로 자동 수락).
    - 실 실행 직전 **auto pre-restore snapshot** 자동 생성 (label=
      `pre-restore-<target-id>`) — restore 가 실패하거나 사용자가 되돌리고
      싶을 때 회복 채널.
    - `git stash apply` 가 conflict 면 raise — pre-restore snapshot id 안내.

    CP-4 3/3 — axis 완결. paired: rbr rule `18-git-codebase-sync` 갱신.
    """
    anvyc_dir = anvyc_root or (repo / ".anvyc")

    try:
        plan = plan_restore(repo, anvyc_dir, snapshot_id)
    except SnapshotNotFoundError as exc:
        typer.secho(f"error: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from exc

    console.print(f"[bold]restore plan[/]  target={plan.target_id}")
    if plan.target_label:
        console.print(f"  label:                {plan.target_label}")
    console.print(f"  target branch:        {plan.target_branch or '—'}")
    console.print(f"  target stash sha:     {plan.target_stash_sha or '—'}")
    console.print(f"  target working clean: {plan.target_working_clean}")
    console.print(f"  current branch:       {plan.current_branch or '—'}")
    console.print(f"  current uncommitted:  {plan.current_uncommitted_count}")
    pre_msg = (
        f"yes (label=pre-restore-{plan.target_id})"
        if plan.will_create_pre_restore_snapshot
        else "no (target is clean marker)"
    )
    console.print(f"  auto pre-restore:     {pre_msg}")
    if plan.git_apply_command:
        console.print(f"  git apply command:    {' '.join(plan.git_apply_command)}")

    for w in plan.warnings:
        console.print(f"  [yellow]warning:[/] {w}")

    if not force:
        console.print("[dim]\n(dry-run — no changes. add --force to actually restore.)[/]")
        return

    if not yes and not _confirm("\n실제로 restore 를 수행할까요?", default=False):
        console.print("[dim]aborted.[/]")
        raise typer.Exit(code=0)

    try:
        result = restore_snapshot(repo, anvyc_dir, snapshot_id)
    except SnapshotRestoreError as exc:
        typer.secho(f"error: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2) from exc

    if not result.applied:
        console.print(f"[dim]no-op — target snapshot {result.target_id} 은 clean marker.[/]")
        return

    console.print(f"\n[bold green]restored[/]  target={result.target_id}")
    console.print(f"  pre-restore snapshot: {result.pre_restore_snapshot_id}")
    if result.git_apply_stdout:
        console.print(f"  [dim]git stdout:[/]\n{result.git_apply_stdout}")
    if result.git_apply_stderr:
        console.print(f"  [dim]git stderr:[/]\n{result.git_apply_stderr}")


def _fmt_days(days: float) -> str:
    """임계(일 단위 float)를 사람이 읽는 짧은 문자열로. 15분짜리를 '0d' 로 뭉개지 않는다."""
    secs = days * 86400
    if secs < 3600:
        return f"{round(secs / 60)}m"
    if secs < 86400:
        return f"{round(secs / 3600)}h"
    return f"{days:g}d"


@creds_app.command("status")
def creds_status(
    warn_days: int = typer.Option(
        DEFAULT_WARN_THRESHOLD_DAYS,
        "--warn-days",
        help="expiring 분류 threshold (일 단위, 기본 7).",
    ),
    home: Path | None = typer.Option(
        None,
        "--home",
        help="검사 root 디렉터리 override (기본 $HOME). 테스트 / 다른 머신 mount 시.",
    ),
    no_probe: bool = typer.Option(
        False,
        "--no-probe",
        help="GitHub gh CLI probe (만료 헤더 추출) 비활성화 — offline / CI 모드.",
    ),
    json_out: bool = typer.Option(False, "--json", help="기계 가독 JSON 출력."),
) -> None:
    """AWS SSO / GitHub / Claude OAuth credential 발견 + 만료 상태 (read-only).

    CP-5 1/3 — token detection + 만료 계산 + status 분류. 2/3 (doctor check
    통합), 3/3 (rotate) 는 후속 PR.
    """
    # per-kind 임계를 doctor check 와 **같은 함수**로 해석한다. 이걸 안 넘기면
    # --warn-days(전역 7d)가 aws_sso 에도 적용돼, 같은 자격을 이 표는 expiring 으로,
    # statusline/doctor 는 OK 로 분류한다(2026-08-14 실측: 잔여 56분 세션).
    from anvyc.core.config import load_anvyc_config

    thresholds = resolve_kind_warn_days(load_anvyc_config().doctor.creds_warn_thresholds)
    report = collect_credentials(
        home=home,
        warn_threshold_days=warn_days,
        kind_warn_days=thresholds,
        probe_github_expiry=not no_probe,
    )

    if json_out:
        typer.echo(jsonlib.dumps(report.to_dict(), ensure_ascii=False, indent=2))
        return

    creds = report.credentials
    if not creds:
        console.print(f"[dim]no credentials found under {home or Path.home()}[/]")
        return

    expired = sum(1 for c in creds if c.status == STATUS_EXPIRED)
    expiring = sum(1 for c in creds if c.status == STATUS_EXPIRING)
    # 헤더는 **실제 적용된** 임계를 보여준다 — 전역값만 적으면 per-kind 가 있는 kind 에
    # 대해 거짓이 되고, 표를 본 사람이 정책을 오해한다(이 버그의 발견 경위가 그랬다).
    per_kind = ", ".join(
        f"{kind}={_fmt_days(d)}" for kind, d in sorted(thresholds.items())
    )
    console.print(
        f"[bold]{len(creds)} credential(s)[/] — "
        f"expired={expired} expiring={expiring} (threshold={warn_days}d"
        f"{', ' + per_kind if per_kind else ''})"
    )
    table = Table(show_header=True, header_style="bold")
    table.add_column("kind", style="cyan")
    table.add_column("identifier")
    table.add_column("expires_at", style="dim")
    table.add_column("expires_in", justify="right")
    table.add_column("status")
    status_color = {
        STATUS_VALID: "[green]valid[/]",
        STATUS_EXPIRING: "[yellow]expiring[/]",
        STATUS_EXPIRED: "[bold red]expired[/]",
        STATUS_UNKNOWN: "[dim]unknown[/]",
    }
    for c in creds:
        sec = c.expires_in_seconds
        if sec is None:
            in_disp = "—"
        elif sec < 0:
            in_disp = f"{sec // 86400}d (past)"
        else:
            days = sec // 86400
            in_disp = f"{days}d" if days else f"{sec // 3600}h"
        table.add_row(
            c.kind,
            c.identifier,
            c.expires_at or "—",
            in_disp,
            status_color.get(c.status, c.status),
        )
    console.print(table)


@creds_app.command("rotate")
def creds_rotate(
    kind: str = typer.Argument(..., help=f"회전 대상 — {' / '.join(ROTATE_KINDS)}."),
    force: bool = typer.Option(
        False,
        "--force",
        help="실제 회전 수행. 미지정 시 dry-run (계획만 출력).",
    ),
    yes: bool = typer.Option(
        False,
        "--yes",
        "-y",
        help="--force 시의 confirm prompt 자동 수락.",
    ),
    timeout: int = typer.Option(
        300,
        "--timeout",
        help="subprocess timeout (초). browser 인증 사용자 응답 고려 기본 5분.",
    ),
) -> None:
    """자격 회전 — native re-auth 명령 위임 (**destructive**).

    안전 절차 (snapshot restore §35.7 패턴 미러):
    - 기본 dry-run — plan + warnings 만 출력.
    - `--force` 시 confirm prompt (`--yes` 자동 수락).
    - 외부 명령 (`aws sso login` / `gh auth refresh` 등) subprocess 호출.
    - claude_oauth 는 직접 회전 불가 — 사용자 수동 조치 안내만.

    1Password 통합 (`--from-op REF`) 은 후속 polish (browser-based OAuth 가
    PAT 보다 안전한 다수 케이스를 우선).

    CP-5 3/3 — axis 완결. paired: rbr rule `26-secrets-1password` 갱신.
    """
    try:
        plan = plan_rotate(kind)
    except RotateError as exc:
        typer.secho(f"error: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from exc

    console.print(f"[bold]rotate plan[/]  kind={plan.kind}")
    console.print(f"  description:    {plan.description}")
    if plan.command:
        console.print(f"  command:        {' '.join(plan.command)}")
    else:
        console.print("  command:        [dim](사용자 수동 조치 필요)[/]")
    for w in plan.warnings:
        console.print(f"  [yellow]warning:[/] {w}")

    if not force:
        console.print("[dim]\n(dry-run — no changes. add --force to actually rotate.)[/]")
        return

    if not plan.command:
        console.print("\n[dim]claude_oauth — anvyc CLI 가 직접 실행할 수 없음. 위 안내 참조.[/]")
        return

    if not yes and not _confirm("\n실제로 rotation 을 수행할까요?", default=False):
        console.print("[dim]aborted.[/]")
        raise typer.Exit(code=0)

    try:
        result = rotate_credential(kind, timeout_seconds=timeout)
    except RotateError as exc:
        typer.secho(f"error: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2) from exc

    if not result.executed:
        console.print(f"\n[dim]no-op — {result.note}[/]")
        return

    color = typer.colors.GREEN if result.return_code == 0 else typer.colors.RED
    typer.secho(
        f"\nrotation completed  kind={result.kind}  rc={result.return_code}",
        fg=color,
        bold=True,
    )
    if result.stdout_tail:
        console.print(f"  [dim]stdout (tail):[/]\n{result.stdout_tail}")
    if result.stderr_tail:
        console.print(f"  [dim]stderr (tail):[/]\n{result.stderr_tail}")
    if result.return_code != 0:
        raise typer.Exit(code=result.return_code or 1)


@secret_app.command("list")
def secret_list(
    config: Path | None = typer.Option(None, "--config", help="anvyc.yaml 위치."),
    no_probe: bool = typer.Option(
        False, "--no-probe", help="backend CLI resolvability probe 비활성 (offline / CI)."
    ),
    json_out: bool = typer.Option(False, "--json", help="기계 가독 JSON 출력."),
) -> None:
    """secrets: 레지스트리 entry + backend verify 상태 (read-only, 값 미출력).

    CP-15 Phase 1 — reference 레지스트리 조회 + 검증. anvyc 는 secret 평문을
    보유/출력하지 않는다. add/get/inject-wire 는 Phase 2+ (DESIGN §39).
    """
    from anvyc.core.secrets import (
        STATUS_INVALID,
        STATUS_OK,
        STATUS_UNKNOWN,
        STATUS_UNRESOLVED,
        collect_secrets,
    )

    report = collect_secrets(config_path=config, probe=not no_probe)

    if json_out:
        typer.echo(jsonlib.dumps(report.to_dict(), ensure_ascii=False, indent=2))
        return

    entries = report.entries
    if not entries:
        console.print("[dim]no secrets registered — anvyc.yaml 의 secrets.entries 참조[/]")
        return

    cnt = report.counts()
    probe_note = "  [dim](probe off)[/]" if no_probe else ""
    console.print(
        f"[bold]{len(entries)} secret(s)[/] — "
        f"ok={cnt.get(STATUS_OK, 0)} unresolved={cnt.get(STATUS_UNRESOLVED, 0)} "
        f"invalid={cnt.get(STATUS_INVALID, 0)} unknown={cnt.get(STATUS_UNKNOWN, 0)}"
        f"{probe_note}"
    )
    table = Table(show_header=True, header_style="bold")
    table.add_column("name", style="cyan")
    table.add_column("backend")
    table.add_column("reference", style="dim")
    table.add_column("status")
    status_color = {
        STATUS_OK: "[green]ok[/]",
        STATUS_UNRESOLVED: "[yellow]unresolved[/]",
        STATUS_INVALID: "[bold red]invalid[/]",
        STATUS_UNKNOWN: "[dim]unknown[/]",
    }
    for e in entries:
        table.add_row(e.name, e.backend, e.reference, status_color.get(e.status, e.status))
    console.print(table)


@secret_app.command("add")
def secret_add(
    name: str = typer.Argument(..., help="레지스트리 논리 이름 (고유)."),
    backend: str = typer.Option(..., "--backend", "-b", help="op | sops | keychain | aws-vault."),
    generate: bool = typer.Option(
        False,
        "--generate",
        help="op: 난수 password 생성 위임 (op item create --generate-password).",
    ),
    ref: str | None = typer.Option(
        None, "--ref", help="op: 기존 op://<vault>/<item>/<field> 등록."
    ),
    vault: str | None = typer.Option(None, "--vault", help="op --generate 시 대상 vault."),
    title: str | None = typer.Option(
        None, "--title", help="op --generate 시 item title (기본 name)."
    ),
    file: Path | None = typer.Option(None, "--file", help="sops: SOPS 파일 경로."),
    key: str | None = typer.Option(
        None, "--key", help="sops: inplace dotted key (binary 면 생략)."
    ),
    service: str | None = typer.Option(None, "--service", help="keychain: service 이름."),
    account: str | None = typer.Option(None, "--account", help="keychain: account 이름."),
    profile: str | None = typer.Option(None, "--profile", help="aws-vault: profile 이름."),
    apply_changes: bool = typer.Option(False, "--apply", help="실제 수행 (기본 dry-run — 계획만)."),
    yes: bool = typer.Option(False, "--yes", "-y", help="--apply 시 confirm prompt 자동 수락."),
    config: Path | None = typer.Option(None, "--config", help="anvyc.yaml 위치."),
) -> None:
    """secret 핸들 등록 — 값 입력은 backend 네이티브 프롬프트에 위임 (값 미접촉, CP-15 Phase 2/2.5).

    op:       `--generate --vault V` (op 난수 생성) 또는 `--ref op://…` (기존 등록).
    sops:     `--file F [--key K]` → `sops edit` ($EDITOR 보호 버퍼).
    keychain: `--service S --account A` → `security add-generic-password` hidden 프롬프트.
    aws-vault:`--profile P` → `aws-vault add` access key 프롬프트.
    기본 dry-run; `--apply` 로 backend 명령 실행 후 anvyc.yaml 등록(쓰기 전 .bak).
    """
    from anvyc.core.secrets import (
        SecretAddError,
        execute_add,
        plan_add,
        reference_of,
        register_entry,
        verify_entry,
    )

    try:
        plan = plan_add(
            name,
            backend,
            generate=generate,
            ref=ref,
            vault=vault,
            title=title,
            file=str(file) if file else None,
            key=key,
            service=service,
            account=account,
            profile=profile,
        )
    except SecretAddError as exc:
        print_error(str(exc))
        raise typer.Exit(code=2) from exc

    console.print(f"[bold]secret add plan[/]  name={plan.name} backend={plan.backend}")
    console.print(f"  reference:   {reference_of(plan.entry)}")
    console.print(f"  description: {plan.description}")
    if plan.command:
        console.print(f"  command:     {' '.join(plan.command)}")
    else:
        console.print("  command:     [dim](없음 — 기존 reference 등록만)[/]")
    for w in plan.warnings:
        console.print(f"  [yellow]warning:[/] {w}")

    if not apply_changes:
        console.print("[dim]\n(dry-run — no changes. add --apply to register.)[/]")
        return
    if not yes and not _confirm("\n실제로 add 를 수행할까요?", default=False):
        console.print("[dim]aborted.[/]")
        raise typer.Exit(code=0)

    try:
        rc = execute_add(plan.command)
    except SecretAddError as exc:
        print_error(str(exc))
        raise typer.Exit(code=2) from exc
    if rc != 0:
        print_error(f"backend 명령 실패 (rc={rc}) — 등록 중단.")
        raise typer.Exit(code=rc or 1)

    try:
        target = register_entry(plan.entry, config_path=config)
    except SecretAddError as exc:
        print_error(str(exc))
        raise typer.Exit(code=2) from exc

    status = verify_entry(plan.entry, probe=True)
    console.print(f"[green]registered[/] '{plan.name}' → {_short_path(target)}")
    console.print(f"  verify: {status.status} — {status.detail}")


@secret_app.command("get")
def secret_get(
    name: str = typer.Argument(..., help="레지스트리 name."),
    reveal: bool = typer.Option(
        False, "--reveal", help="stdout 에 값 출력 (TTY 한정 + 경고). 기본은 클립보드."
    ),
    config: Path | None = typer.Option(None, "--config", help="anvyc.yaml 위치."),
) -> None:
    """secret 값 조회 — 기본 클립보드 + 자동 만료, 값은 anvyc 미캡처 (CP-15 Phase 2).

    기본: backend resolve stdout → pbcopy 직접 파이프, N초(secrets.get.clipboard_clear_seconds)
    후 자동 클리어. `--reveal`: TTY 한정 stdout 출력(비-TTY 거부).
    """
    import subprocess as _sp
    import sys as _sys

    from anvyc.core.config import load_anvyc_config
    from anvyc.core.secrets import SecretGetError, get_entry_by_name, resolve_command

    cfg = load_anvyc_config(config)
    entry = get_entry_by_name(cfg, name)
    if entry is None:
        print_error(f"등록되지 않은 secret: {name!r} — `anvyc secret list` 로 확인.")
        raise typer.Exit(code=2)
    try:
        cmd = resolve_command(entry)
    except SecretGetError as exc:
        print_error(str(exc))
        raise typer.Exit(code=2) from exc

    if reveal:
        if not _sys.stdout.isatty():
            print_error(
                "--reveal 은 TTY 에서만 허용 (파이프/CI 노출 방지). 기본 클립보드 모드를 쓰세요."
            )
            raise typer.Exit(code=2)
        console.print(f"[yellow]⚠ revealing secret '{name}' to terminal[/]")
        rc = _sp.run(cmd, check=False).returncode  # 값은 stdout→터미널 직접 (anvyc 미캡처)
        if rc != 0:
            print_error("resolve 실패 — reference / backend 인증 확인.")
            raise typer.Exit(code=rc or 1)
        return

    if not is_available("pbcopy"):
        print_error(
            "pbcopy 없음 (macOS 전용) — `--reveal`(TTY) 사용. Linux clipboard 는 polish 대기."
        )
        raise typer.Exit(code=2)
    clear_s = int(cfg.secrets.clipboard_clear_seconds)
    # resolve stdout → pbcopy stdin 직접 파이프 (anvyc Python 미캡처)
    p1 = _sp.Popen(cmd, stdout=_sp.PIPE)
    p2 = _sp.Popen(["pbcopy"], stdin=p1.stdout)
    if p1.stdout:
        p1.stdout.close()
    p2.communicate()
    if p1.wait() != 0 or p2.returncode != 0:
        print_error("resolve / clipboard 실패 — reference / backend 인증 확인.")
        raise typer.Exit(code=1)
    # 자동 클리어 — 분리된 백그라운드 프로세스 (anvyc 종료와 무관하게 N초 후 비움)
    _sp.Popen(  # noqa: S603,S607
        ["sh", "-c", f"sleep {clear_s}; printf '' | pbcopy"], start_new_session=True
    )
    console.print(
        f"[green]copied to clipboard[/] '{name}' — {clear_s}s 후 자동 클리어 (stdout 값 미출력)"
    )


@secret_app.command("inject-wire")
def secret_inject_wire(
    name: str = typer.Argument(..., help="레지스트리 name."),
    target: Path = typer.Option(..., "--target", help="주입 대상 파일 (예: ~/project/.envrc)."),
    env_var: str | None = typer.Option(None, "--env-var", help="export 환경변수 이름 (기본 name)."),
    apply_changes: bool = typer.Option(
        False, "--apply", help="실제 추가 (기본 dry-run — 라인만 출력)."
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="--apply 시 confirm prompt 자동 수락."),
    config: Path | None = typer.Option(None, "--config", help="anvyc.yaml 위치."),
) -> None:
    """JIT 주입 라인 생성 — 값 대신 reference 를 .envrc 에 export (값 미저장, CP-15 Phase 2.5b).

    `export VAR="$(op read …)"` 형태로 shell 로드(direnv) 시 backend 가 resolve — 값은
    파일에 저장되지 않는다. aws-vault 는 exec 주입 모델이라 주석 가이드만 추가.
    기본 dry-run; `--apply` 로 target 에 추가(쓰기 전 .bak).
    """
    from anvyc.core.config import load_anvyc_config
    from anvyc.core.secrets import (
        SecretInjectError,
        append_inject_line,
        get_entry_by_name,
        plan_inject,
    )

    cfg = load_anvyc_config(config)
    entry = get_entry_by_name(cfg, name)
    if entry is None:
        print_error(f"등록되지 않은 secret: {name!r} — `anvyc secret list` 로 확인.")
        raise typer.Exit(code=2)
    try:
        plan = plan_inject(entry, target=str(target), env_var=env_var)
    except SecretInjectError as exc:
        print_error(str(exc))
        raise typer.Exit(code=2) from exc

    console.print(f"[bold]inject-wire plan[/]  name={plan.name} backend={plan.backend}")
    console.print(f"  target: {_short_path(Path(plan.target))}")
    console.print(f"  line:   {plan.line}")
    for w in plan.warnings:
        console.print(f"  [yellow]warning:[/] {w}")

    if not apply_changes:
        console.print("[dim]\n(dry-run — no changes. add --apply to write.)[/]")
        return
    if not yes and not _confirm("\n실제로 target 에 추가할까요?", default=False):
        console.print("[dim]aborted.[/]")
        raise typer.Exit(code=0)
    try:
        written = append_inject_line(plan.target, plan.line)
    except SecretInjectError as exc:
        print_error(str(exc))
        raise typer.Exit(code=2) from exc
    console.print(f"[green]wired[/] '{plan.name}' → {_short_path(written)}")
    if plan.env_var:
        console.print("  [dim]direnv 사용 시 `direnv allow` 후 새 shell 에서 주입됨.[/]")


@sync_app.command("status")
def sync_status(
    target: Path = typer.Option(
        ...,
        "--target",
        help="remote target filesystem path (mount / git clone / sync 폴더 — manifest 와 payload 가 위치).",
    ),
    machine_id: str | None = typer.Option(
        None,
        "--machine-id",
        help="local machine id override (기본: env ANVYC_MACHINE_ID > <user>@<hostname>).",
    ),
    home: Path | None = typer.Option(
        None,
        "--home",
        help="검사 root 디렉터리 override (기본 $HOME). 테스트 / 다른 머신 mount 시.",
    ),
    dev_root: Path | None = typer.Option(
        None,
        "--dev-root",
        help="workspace 루트 override (기본 <home>/dev). CP-4 snapshot meta scan 대상.",
    ),
    json_out: bool = typer.Option(False, "--json", help="기계 가독 JSON 출력."),
) -> None:
    """local control plane state vs remote sync target diff (read-only).

    CP-6 1/3 — schema v1 + drift detection. push/pull (2/3) 는 후속 PR.

    Remote layout: \\<target\\>/anvyc-sync-manifest.json (단일 machine 기준
    1/3 MVP). 부재 시 모든 local item 이 `local_only` 로 표시 — push 후보.
    """
    h = home or Path.home()
    local = scan_local_manifest(home=h, dev_root=dev_root, machine_id=machine_id)
    remote = load_remote_manifest(target) if target.is_dir() else None
    report = compute_sync_status(local, remote, remote_target=target)

    if json_out:
        typer.echo(jsonlib.dumps(report.to_dict(), ensure_ascii=False, indent=2))
        return

    console.print(f"[bold]sync status[/]  machine_id={report.machine_id}")
    console.print(f"  remote target:   {report.remote_target}")
    console.print(f"  checked_at:      {report.checked_at}")

    s = report.summary
    total = sum(s.values())
    if total == 0:
        console.print("  [dim]no items local or remote — nothing to sync.[/]")
        return

    if remote is None:
        console.print(
            f"  [yellow]remote manifest 부재[/] — 모든 {s[STATUS_LOCAL_ONLY]} local item 이 push 후보 (CP-6 2/3)."
        )

    console.print(
        f"  summary:         same={s[STATUS_SAME]}  local_only={s[STATUS_LOCAL_ONLY]}  "
        f"remote_only={s[STATUS_REMOTE_ONLY]}  diff={s[STATUS_DIFF]}"
    )

    actionable = [e for e in report.diff_entries if e.status != STATUS_SAME]
    if not actionable:
        console.print("  [green]✓ in sync[/]")
        return

    table = Table(show_header=True, header_style="bold")
    table.add_column("status", style="cyan")
    table.add_column("relative_path")
    table.add_column("local size", justify="right")
    table.add_column("remote size", justify="right")
    status_color = {
        STATUS_LOCAL_ONLY: "[yellow]local_only[/]",
        STATUS_REMOTE_ONLY: "[magenta]remote_only[/]",
        STATUS_DIFF: "[bold red]diff[/]",
    }
    for e in actionable:
        table.add_row(
            status_color.get(e.status, e.status),
            e.relative_path,
            str(e.local.size) if e.local else "—",
            str(e.remote.size) if e.remote else "—",
        )
    console.print(table)


@sync_app.command("push")
def sync_push(
    target: Path = typer.Option(..., "--target", help="remote target filesystem path."),
    force: bool = typer.Option(
        False,
        "--force",
        help="conflict (sha256 불일치) 발생 시 local 본문으로 overwrite. 미지정 시 skip.",
    ),
    yes: bool = typer.Option(
        False,
        "--yes",
        "-y",
        help="dry-run 출력 후 자동 진행 (confirm prompt skip).",
    ),
    machine_id: str | None = typer.Option(None, "--machine-id"),
    home: Path | None = typer.Option(None, "--home"),
    dev_root: Path | None = typer.Option(None, "--dev-root"),
) -> None:
    """local control plane state 를 remote target 에 mirror (**write**).

    안전 절차 (CP-4 restore §35.7 패턴 미러):
    - dry-run plan 출력 (status entries)
    - confirm prompt (--yes 자동 수락)
    - per-file atomic copy (tempfile + os.replace)
    - manifest atomic write
    - conflict (sha256 불일치) 기본 skip — --force 명시 시 overwrite
    - remote-only items 는 보존 (push 가 삭제 안 함 — destructive 회피)

    CP-6 2/3 — schema v1 위에 write 단. conflict resolution (3/3) 후속.
    """
    h = home or Path.home()
    local = scan_local_manifest(home=h, dev_root=dev_root, machine_id=machine_id)
    remote = load_remote_manifest(target) if target.is_dir() else None
    report = compute_sync_status(local, remote, remote_target=target)

    s = report.summary
    console.print(f"[bold]push plan[/]  target={target}")
    console.print(
        f"  summary: same={s[STATUS_SAME]}  local_only={s[STATUS_LOCAL_ONLY]}  "
        f"remote_only={s[STATUS_REMOTE_ONLY]}  diff={s[STATUS_DIFF]}"
    )
    will_copy = s[STATUS_LOCAL_ONLY] + (s[STATUS_DIFF] if force else 0)
    will_skip_conflict = 0 if force else s[STATUS_DIFF]
    console.print(
        f"  will copy: {will_copy} (local_only + diff*force) | "
        f"skip-conflict: {will_skip_conflict} | preserved remote-only: {s[STATUS_REMOTE_ONLY]}"
    )
    if s[STATUS_DIFF] > 0 and not force:
        console.print("  [yellow]warning:[/] diff entries 가 있음 — --force 없이 skip 됨")

    if will_copy == 0 and s[STATUS_REMOTE_ONLY] == 0:
        console.print("[dim](nothing to do — already in sync)[/]")
        return

    if not yes and not _confirm("\nproceed?", default=False):
        console.print("[dim]aborted.[/]")
        raise typer.Exit(code=0)

    try:
        result = push_to_remote(local, target, home=h, dev_root=dev_root, force=force)
    except SyncError as exc:
        typer.secho(f"error: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2) from exc

    color = typer.colors.GREEN if result.items_failed == 0 else typer.colors.YELLOW
    typer.secho(
        f"\npush done — copied={result.items_copied} "
        f"skipped_same={result.items_skipped_same} "
        f"skipped_conflict={result.items_skipped_conflict} "
        f"failed={result.items_failed} "
        f"manifest_written={result.manifest_written}",
        fg=color,
        bold=True,
    )
    if result.failed_paths:
        console.print("  failed paths:")
        for p in result.failed_paths[:10]:
            console.print(f"    - {p}")


@sync_app.command("pull")
def sync_pull(
    target: Path = typer.Option(..., "--target", help="remote target filesystem path."),
    force: bool = typer.Option(
        False,
        "--force",
        help="conflict (sha256 불일치) 발생 시 remote 본문으로 local overwrite. 미지정 시 skip.",
    ),
    yes: bool = typer.Option(
        False,
        "--yes",
        "-y",
        help="dry-run 출력 후 자동 진행.",
    ),
    machine_id: str | None = typer.Option(None, "--machine-id"),
    home: Path | None = typer.Option(None, "--home"),
    dev_root: Path | None = typer.Option(None, "--dev-root"),
) -> None:
    """remote target 의 state 를 local 에 mirror (**write**).

    안전 절차 (push 와 대칭):
    - dry-run plan 출력
    - confirm prompt (--yes 자동 수락)
    - per-file atomic copy
    - conflict (sha256 불일치) 기본 skip — --force 명시 시 local overwrite
    - local-only items 는 보존 (pull 이 삭제 안 함)

    CP-6 2/3.
    """
    h = home or Path.home()
    local = scan_local_manifest(home=h, dev_root=dev_root, machine_id=machine_id)
    remote = load_remote_manifest(target) if target.is_dir() else None
    if remote is None:
        typer.secho(
            f"error: remote manifest 부재 또는 손상: {target}/anvyc-sync-manifest.json",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(code=1)
    report = compute_sync_status(local, remote, remote_target=target)

    s = report.summary
    console.print(f"[bold]pull plan[/]  target={target}")
    console.print(
        f"  summary: same={s[STATUS_SAME]}  local_only={s[STATUS_LOCAL_ONLY]}  "
        f"remote_only={s[STATUS_REMOTE_ONLY]}  diff={s[STATUS_DIFF]}"
    )
    will_copy = s[STATUS_REMOTE_ONLY] + (s[STATUS_DIFF] if force else 0)
    will_skip_conflict = 0 if force else s[STATUS_DIFF]
    console.print(
        f"  will copy: {will_copy} (remote_only + diff*force) | "
        f"skip-conflict: {will_skip_conflict} | preserved local-only: {s[STATUS_LOCAL_ONLY]}"
    )
    if s[STATUS_DIFF] > 0 and not force:
        console.print("  [yellow]warning:[/] diff entries 가 있음 — --force 없이 skip 됨")

    if will_copy == 0:
        console.print("[dim](nothing to pull)[/]")
        return

    if not yes and not _confirm("\nproceed?", default=False):
        console.print("[dim]aborted.[/]")
        raise typer.Exit(code=0)

    try:
        result = pull_to_local(
            target, home=h, dev_root=dev_root, machine_id=machine_id, force=force
        )
    except SyncError as exc:
        typer.secho(f"error: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2) from exc

    color = typer.colors.GREEN if result.items_failed == 0 else typer.colors.YELLOW
    typer.secho(
        f"\npull done — copied={result.items_copied} "
        f"skipped_same={result.items_skipped_same} "
        f"skipped_conflict={result.items_skipped_conflict} "
        f"failed={result.items_failed}",
        fg=color,
        bold=True,
    )
    if result.failed_paths:
        console.print("  failed paths:")
        for p in result.failed_paths[:10]:
            console.print(f"    - {p}")


@sync_conflict_app.command("list")
def sync_conflict_list(
    target: Path = typer.Option(..., "--target", help="remote target filesystem path."),
    machine_id: str | None = typer.Option(None, "--machine-id"),
    home: Path | None = typer.Option(None, "--home"),
    dev_root: Path | None = typer.Option(None, "--dev-root"),
    json_out: bool = typer.Option(False, "--json", help="기계 가독 JSON 출력."),
) -> None:
    """현재 conflict (sha256 불일치) entries 만 표시 — resolve 후보 인덱스.

    CP-6 3/3 — read-only. auto-resolve 없음; `resolve <path> --keep ...` 로
    entry 별 수동 해결 (rule 27-cross-machine-sync-policy 준수).
    """
    h = home or Path.home()
    try:
        conflicts = list_conflicts(target, home=h, dev_root=dev_root, machine_id=machine_id)
    except SyncError as exc:
        typer.secho(f"error: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from exc

    if json_out:
        typer.echo(jsonlib.dumps([e.to_dict() for e in conflicts], ensure_ascii=False, indent=2))
        return

    if not conflicts:
        console.print("[green]✓ no conflicts[/]")
        return

    console.print(f"[bold]{len(conflicts)} conflict(s)[/]  target={target}")
    table = Table(show_header=True, header_style="bold")
    table.add_column("relative_path")
    table.add_column("local sha", style="cyan")
    table.add_column("remote sha", style="magenta")
    table.add_column("local mtime", style="dim")
    table.add_column("remote mtime", style="dim")
    for e in conflicts:
        loc_sha = e.local.sha256[:12] if e.local else "—"
        rem_sha = e.remote.sha256[:12] if e.remote else "—"
        loc_mt = e.local.mtime if e.local else "—"
        rem_mt = e.remote.mtime if e.remote else "—"
        table.add_row(e.relative_path, loc_sha, rem_sha, loc_mt, rem_mt)
    console.print(table)
    console.print(
        "\n[dim]해결: anvyc sync conflict resolve <relative_path> --target <…> --keep local|remote[/]"
    )


@sync_conflict_app.command("resolve")
def sync_conflict_resolve(
    relative_path: str = typer.Argument(..., help="conflict 의 relative_path."),
    target: Path = typer.Option(..., "--target", help="remote target filesystem path."),
    keep: str = typer.Option(
        ...,
        "--keep",
        help=f"보존 측 — {' / '.join(ALL_KEEP_CHOICES)}. local 이면 remote 가 overwrite; remote 이면 local 이 overwrite.",
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="confirm prompt 자동 수락."),
    machine_id: str | None = typer.Option(None, "--machine-id"),
    home: Path | None = typer.Option(None, "--home"),
    dev_root: Path | None = typer.Option(None, "--dev-root"),
) -> None:
    """단일 conflict 를 명시 해결 (destructive — 반대편 본문 overwrite).

    안전 절차:
    - keep 값 검증 (local|remote 만 허용)
    - relative_path 의 현 conflict 여부 확인 (안 그러면 error)
    - confirm prompt (--yes 자동)
    - atomic copy (push-one 또는 pull-one 분기)

    CP-6 3/3 — axis 완결. paired: rbr rule `27-cross-machine-sync-policy`.
    """
    if keep not in ALL_KEEP_CHOICES:
        typer.secho(
            f"error: --keep must be one of {ALL_KEEP_CHOICES}, got {keep!r}",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(code=1)

    h = home or Path.home()
    console.print(f"[bold]conflict resolve plan[/]  path={relative_path}  keep={keep}")
    if keep == "local":
        console.print("  → local 본문이 remote 를 overwrite (push-one) + remote manifest 갱신")
    else:
        console.print("  → remote 본문이 local 을 overwrite (pull-one); local 측 manifest 없음")

    if not yes and not _confirm("\nproceed?", default=False):
        console.print("[dim]aborted.[/]")
        raise typer.Exit(code=0)

    try:
        result = resolve_conflict(
            target,
            relative_path,
            keep=keep,
            home=h,
            dev_root=dev_root,
            machine_id=machine_id,
        )
    except SyncConflictError as exc:
        typer.secho(f"error: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from exc
    except SyncError as exc:
        typer.secho(f"error: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2) from exc

    typer.secho(
        f"\nresolved — operation={result.operation} manifest_written={result.manifest_written}",
        fg=typer.colors.GREEN,
        bold=True,
    )


# ── workctx (CP-12 PR-12E) ────────────────────────────────────────────────


@workctx_app.command("switch")
def workctx_switch_cmd(
    path: Path = typer.Argument(..., help="Override 할 디렉터리 (절대 또는 상대 경로)."),
    ttl: int = typer.Option(
        WORKCTX_DEFAULT_TTL_SEC,
        "--ttl",
        help=f"TTL (초). 기본 {WORKCTX_DEFAULT_TTL_SEC}s.",
    ),
    profile: str | None = typer.Option(
        None,
        "--profile",
        help="cache profile (예: claude / claude-edward). $WORK_CWD_CACHE env 우선.",
    ),
) -> None:
    """Explicit override 활성화 — statusline / cache 가 즉시 이 경로를 work-cwd 로 인식.

    Bash `cd` 가 불가능한 시나리오 (sandbox, sub-shell 격리, 명시 의도 표현)
    에서 사용. TTL 내 자동 만료 — `workctx clear` 로 즉시 해제 가능.

    캐시 위치 우선순위:
      1. $WORK_CWD_CACHE env (cci `wire-hooks-cwd-changed.py` 가 settings.json 에 주입)
      2. --profile <name> → ~/.<profile>/.work-cwd-cache
      3. ~/.claude/.work-cwd-cache (최종 fallback)
    """
    abs_path = path.expanduser().resolve()
    if not abs_path.exists():
        typer.secho(
            f"warn: {abs_path} 미존재 — 그대로 진행 (statusline 표시는 raw 경로).",
            fg=typer.colors.YELLOW,
            err=True,
        )
    cache = workctx_resolve_cache_path(profile)
    row = workctx_switch(cache, str(abs_path), ttl_sec=ttl)
    typer.secho(
        f"workctx switch → {abs_path} (ttl={ttl}s, expires_at={row.explicit_expires_at})",
        fg=typer.colors.GREEN,
        bold=True,
    )
    typer.echo(f"  cache: {cache}")


@workctx_app.command("clear")
def workctx_clear_cmd(
    profile: str | None = typer.Option(
        None,
        "--profile",
        help="cache profile. $WORK_CWD_CACHE env 우선.",
    ),
) -> None:
    """Explicit override 해제. activity (cwd_changed / file_op) row 는 보존."""
    cache = workctx_resolve_cache_path(profile)
    removed = workctx_clear(cache)
    if removed > 0:
        typer.secho(
            f"workctx clear — {removed} explicit row(s) removed",
            fg=typer.colors.GREEN,
        )
    else:
        typer.echo("workctx clear — (no explicit row to remove)")
    typer.echo(f"  cache: {cache}")


@workctx_app.command("show")
def workctx_show_cmd(
    profile: str | None = typer.Option(
        None,
        "--profile",
        help="cache profile. $WORK_CWD_CACHE env 우선.",
    ),
    json_out: bool = typer.Option(False, "--json", help="기계 가독 JSON 출력."),
) -> None:
    """Current effective work-cwd + cache state.

    Priority (statusline resolver 와 동일):
      1. Latest non-expired explicit row.
      2. Latest activity (cwd_changed | file_op), stale flag if age > 60s.
      3. None.
    """
    cache = workctx_resolve_cache_path(profile)
    state = workctx_status(cache)

    if json_out:
        eff = None
        if state.effective is not None:
            eff = {
                "kind": state.effective_kind,
                "path": state.effective.path,
                "ts": state.effective.ts,
            }
            if state.effective_kind == WORKCTX_EXPLICIT_KIND:
                eff["expires_at"] = state.effective.explicit_expires_at
                eff["remaining_sec"] = state.effective_remaining_sec
            else:
                eff["age_sec"] = state.effective_age_sec
                eff["stale"] = state.effective_stale
        out = {
            "cache": str(state.cache_path),
            "rows": len(state.rows),
            "effective": eff,
        }
        typer.echo(jsonlib.dumps(out, indent=2))
        return

    typer.echo(f"cache : {state.cache_path}")
    typer.echo(f"rows  : {len(state.rows)}")
    if state.effective is None:
        typer.echo("effective: (none — fall back to launch cwd)")
        return

    table = Table(show_header=False, box=None)
    table.add_row("kind", state.effective_kind)
    table.add_row("path", state.effective.path)
    if state.effective_kind == WORKCTX_EXPLICIT_KIND:
        table.add_row("expires_at", str(state.effective.explicit_expires_at))
        table.add_row("remaining_sec", f"{state.effective_remaining_sec}s")
    else:
        table.add_row("age_sec", f"{state.effective_age_sec}s")
        table.add_row("stale", "yes" if state.effective_stale else "no")
    console.print(table)


# ---------- cost (CP-13 PR-13B1) -----------------------------------------


@cost_app.command("collect")
def cost_collect(
    source: str | None = typer.Option(
        None,
        "--source",
        "-s",
        help="source 필터: anthropic | aws | github (미지정 시 전체). "
        "aws/github 는 cost-aws/cost-github extra 필요.",
    ),
    period: str = typer.Option(
        "mtd",
        "--period",
        "-p",
        help="mtd | YYYY-MM (default: mtd, UTC store).",
    ),
    json_out: bool = typer.Option(False, "--json", help="기계 가독 JSON 출력."),
) -> None:
    """어댑터 직접 호출 + 캐시 저장 + 합산 출력 (refresh)."""
    from anvyc.core.cost.api import summary_json, summary_text

    if json_out:
        console.print(summary_json(source=source, period_spec=period, refresh=True))
    else:
        console.print(summary_text(source=source, period_spec=period, refresh=True))


@runs_app.command("summary")
def runs_summary(
    agent: str | None = typer.Option(
        None, "--agent", help="agent 필터 (claude_code 등). 미지정 시 전체."
    ),
    repo: str | None = typer.Option(
        None, "--repo", help="repo(owner/name) scope 필터. 미지정 시 전체. (CP-16)"
    ),
    json_out: bool = typer.Option(False, "--json", help="기계 가독 JSON 출력."),
) -> None:
    """anvyx run-record (~/.config/anvyx/runs/) 통합 통계 (CP-14 원장 흡수)."""
    from anvyc.core.runs import aggregate_runs, collect_runs

    summary = aggregate_runs(collect_runs(agent=agent, repo=repo))
    if json_out:
        typer.echo(jsonlib.dumps(summary, ensure_ascii=False, indent=2))
        return
    if summary["total_runs"] == 0:
        console.print("[dim]no anvyx run-record under ~/.config/anvyx/runs/[/]")
        return

    def _kv(mapping: dict[str, int]) -> str:
        return ", ".join(f"{k}={v}" for k, v in mapping.items()) or "—"

    table = Table(show_header=True, header_style="bold")
    table.add_column("metric")
    table.add_column("value", justify="right")
    table.add_row("total runs", str(summary["total_runs"]))
    table.add_row("by status", _kv(summary["by_status"]))
    table.add_row("by exit_reason", _kv(summary["by_exit_reason"]))
    table.add_row("by agent", _kv(summary["by_agent"]))
    table.add_row("by self_status", _kv(summary["by_self_status"]))
    table.add_row("by completion status", _kv(summary["by_completion_status"]))
    table.add_row("by reasoning effort", _kv(summary["by_reasoning_effort"]))
    table.add_row("blocked count", str(summary["blocked_count"]))
    table.add_row("p95 duration (s)", str(summary["p95_duration_s"] or "—"))
    table.add_row("p95 cost (USD)", str(summary["p95_cost_usd"] or "—"))
    cost_label = f"{summary['total_cost_usd']:.4f}" if summary["cost_observed_runs"] else "unknown"
    table.add_row("total cost (USD, observed)", cost_label)
    table.add_row("unknown cost runs", str(summary["cost_unknown_runs"]))
    table.add_row("unknown / partial usage runs", f"{summary['usage_unknown_runs']} / {summary['usage_partial_runs']}")
    table.add_row("total tokens", str(summary["total_tokens"]))
    table.add_row("total tool calls", str(summary["total_tool_calls"]))
    table.add_row("oldest run", summary["oldest_run_started_at"] or "—")
    table.add_row("newest run", summary["newest_run_started_at"] or "—")
    console.print(table)


@runs_app.command("list")
def runs_list(
    limit: int = typer.Option(20, "--limit", help="최근 N 건 (started_at 내림차순)."),
    agent: str | None = typer.Option(None, "--agent", help="agent 필터."),
    json_out: bool = typer.Option(False, "--json", help="기계 가독 JSON 출력."),
) -> None:
    """최근 anvyx run 목록."""
    from anvyc.core.runs import collect_runs

    runs = list(reversed(collect_runs(agent=agent)))[:limit]
    if json_out:
        typer.echo(jsonlib.dumps([r.to_dict() for r in runs], ensure_ascii=False, indent=2))
        return
    if not runs:
        console.print("[dim]no anvyx run-record under ~/.config/anvyx/runs/[/]")
        return
    table = Table(show_header=True, header_style="bold")
    table.add_column("run", style="cyan")
    table.add_column("status")
    table.add_column("agent", style="dim")
    table.add_column("model", style="dim")
    table.add_column("cost ($)", justify="right")
    table.add_column("tokens", justify="right")
    table.add_column("dur (s)", justify="right")
    table.add_column("started")
    for r in runs:
        dur = f"{r.duration_s:.0f}" if r.duration_s is not None else "—"
        table.add_row(
            r.run_id[:8],
            r.status,
            r.agent or "—",
            r.model or "—",
            f"{r.cost_usd:.4f}" if r.cost_available else "unknown",
            str(r.tokens_total),
            dur,
            r.started_at or "—",
        )
    console.print(table)


@cost_app.command("summary")
def cost_summary(
    source: str | None = typer.Option(
        None,
        "--source",
        "-s",
        help="source 필터: anthropic | aws | github (미지정 시 전체). "
        "aws/github 는 cost-aws/cost-github extra 필요.",
    ),
    period: str = typer.Option("mtd", "--period", "-p", help="mtd | YYYY-MM."),
    json_out: bool = typer.Option(False, "--json", help="기계 가독 JSON 출력."),
) -> None:
    """캐시 read + 합산 (캐시 비어있으면 즉시 collect)."""
    from anvyc.core.cost.api import summary_json, summary_text

    if json_out:
        console.print(summary_json(source=source, period_spec=period))
    else:
        console.print(summary_text(source=source, period_spec=period))


@cost_app.command("ledger")
def cost_ledger(
    source: str | None = typer.Option(
        None,
        "--source",
        "-s",
        help="source 필터: anthropic | aws | github (미지정 시 전체). "
        "aws/github 는 cost-aws/cost-github extra 필요.",
    ),
    account: str | None = typer.Option(None, "--account", "-a", help="account 필터."),
    period: str | None = typer.Option(
        None,
        "--period",
        "-p",
        help="mtd | YYYY-MM (미지정 시 모든 cache row).",
    ),
    include_meta: bool = typer.Option(
        False, "--meta", help="measurement_cost / org_id / collected_at 추가."
    ),
    json_out: bool = typer.Option(False, "--json", help="기계 가독 JSON 출력."),
) -> None:
    """period 의 cache rows 표 출력 (CP-13 PR-13B2)."""
    import json as _json

    from rich.table import Table

    from anvyc.core.cost.api import ledger_rows, resolve_period

    period_obj = resolve_period(period) if period else None
    rows = ledger_rows(
        period=period_obj,
        source=source,
        account=account,
        include_meta=include_meta,
    )

    if json_out:
        console.print(_json.dumps(rows, ensure_ascii=False, indent=2))
        return

    table = Table(title=f"cost ledger ({len(rows)} rows)")
    cols = [
        "cache_date",
        "source",
        "account",
        "amount_usd",
        "models",
        "pricing_v",
    ]
    if include_meta:
        cols += ["measurement_cost", "org_id", "collected_at"]
    for c in cols:
        table.add_column(c)
    for r in rows:
        row_vals = [
            str(r["cache_date"]),
            str(r["source"]),
            str(r["account"]),
            f"${r['amount_usd']:.4f}",
            str(r["model_breakdown_count"]),
            str(r["pricing_version"]) if r["pricing_version"] is not None else "-",
        ]
        if include_meta:
            row_vals += [
                f"${r.get('measurement_cost_usd', 0):.4f}",
                str(r.get("org_id") or "-"),
                str(r.get("collected_at") or "-"),
            ]
        table.add_row(*row_vals)
    console.print(table)


@cost_app.command("cleanup")
def cost_cleanup(
    keep_days: int = typer.Option(
        90,
        "--keep-days",
        help="raw daily cache retention (default 90d, DESIGN §38.5).",
    ),
    apply_changes: bool = typer.Option(
        False,
        "--apply",
        help="기본 dry-run. --apply 시 실 삭제 (확인 prompt 없이).",
    ),
    json_out: bool = typer.Option(False, "--json", help="기계 가독 JSON 출력."),
) -> None:
    """raw daily cache retention 정리 — cache GC (alias: `gc`, PR-13B2)."""
    import json as _json

    from anvyc.core.cost.api import gc_raw_daily

    result = gc_raw_daily(keep_days=keep_days, dry_run=not apply_changes)

    if json_out:
        console.print(_json.dumps(result, ensure_ascii=False, indent=2))
        return

    if result["dry_run"]:
        console.print("[yellow]dry-run[/yellow] — --apply 로 실 삭제. 아래는 예정 동작.")
    console.print(
        f"today: {result['today']}, cutoff: {result['cutoff']} (keep {result['keep_days']}d)"
    )
    action = "would remove" if result["dry_run"] else "removed"
    console.print(
        f"{action}: [red]{result['removed_count']}[/red] files, "
        f"kept: [green]{result['kept_count']}[/green] files"
    )


@cost_app.command("gc")
def cost_gc(
    keep_days: int = typer.Option(
        90,
        "--keep-days",
        help="raw daily cache retention (default 90d, DESIGN §38.5).",
    ),
    apply_changes: bool = typer.Option(
        False,
        "--apply",
        help="기본 dry-run. --apply 시 실 삭제 (확인 prompt 없이).",
    ),
    json_out: bool = typer.Option(False, "--json", help="기계 가독 JSON 출력."),
) -> None:
    """Alias of `anvyc cost cleanup` — cache GC (raw daily cache retention)."""
    cost_cleanup(keep_days=keep_days, apply_changes=apply_changes, json_out=json_out)


# ---------- mcp (PR A — anvyc mcp install/uninstall/status) ----------------


def _short_home(path: Path) -> str:
    """`~/...` 단축 표기 — 출력 가독성 (--json 출력 영향 없음)."""
    try:
        home = Path.home()
        return f"~/{path.relative_to(home)}"
    except ValueError:
        return str(path)


def _print_install_plans(plans: list[Any], *, action: str) -> None:
    """action = 'install' 또는 'uninstall' — plan 표 출력."""
    from rich.table import Table

    table = Table(title=f"mcp {action} plan")
    table.add_column("ide")
    table.add_column("scope")
    table.add_column("path")
    table.add_column("current")
    if action == "install":
        table.add_column("new file?")
        table.add_column("backup")
    else:
        table.add_column("remaining")
    table.add_column("other servers")

    for plan in plans:
        row = [
            plan.ide,
            plan.scope,
            _short_home(plan.target_path),
            plan.current_state,
        ]
        if action == "install":
            row.append("yes" if plan.will_write_new_file else "no")
            row.append(_short_home(plan.backup_path) if plan.backup_path else "—")
        else:
            row.append(", ".join(plan.remaining_servers) or "—")
        row.append(
            ", ".join(plan.existing_servers)
            if action == "install"
            else ", ".join(plan.remaining_servers)
        )
        # `other servers` 컬럼이 install 의 existing_servers / uninstall 의 remaining_servers
        # 와 의미 중복이지만 표 친화 위해 동일 처리.
        table.add_row(*row[: len(table.columns)])

    console.print(table)


@mcp_app.command("install")
def mcp_install(
    ide: str = typer.Option(
        "auto",
        "--ide",
        help="claude | cursor | both | auto. auto = 감지된 IDE 모두.",
    ),
    scope: str = typer.Option(
        "user",
        "--scope",
        help="user (~/.claude/mcp.json 또는 ~/.cursor/mcp.json) | project (<cwd>/.mcp.json or <cwd>/.cursor/mcp.json).",
    ),
    apply_changes: bool = typer.Option(
        False,
        "--apply",
        help="기본 dry-run. --apply 시 atomic write 로 실제 mcp.json 작성.",
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="--apply 시의 confirm prompt 자동 수락."),
    absolute_path: bool = typer.Option(
        False,
        "--absolute-path",
        help="entry 의 command 를 `shutil.which('anvyc')` 절대 경로로 박음 (PATH 의존 회피, dev-install / multi-account 환경에서 robust).",
    ),
    claude_config_dirs: str = typer.Option(
        "",
        "--claude-config-dirs",
        help="multi-account 일괄 등록 — csv 로 여러 CLAUDE_CONFIG_DIR 지정 (예: `~/.claude,~/.claude-edward`). 단일 `CLAUDE_CONFIG_DIR` env 와 `--ide claude` 의 claude 항목을 override.",
    ),
) -> None:
    """anvyc 를 Claude Code / Cursor 의 mcp.json 에 자동 등록.

    안전 절차 (CP-4/CP-5/cost cleanup 의 destructive 패턴 미러):
    - 기본 dry-run — plan 표 출력만 (파일 무변경).
    - --apply 시 atomic write (tempfile + os.replace).
    - 기존 mcpServers 의 다른 entry 는 항상 보존.
    - 기존 anvyc entry 가 다른 command 면 .bak 자동 생성 후 표준값으로 overwrite.

    --absolute-path: dev wrapper (`~/.local/bin/anvyc`) 또는 IDE 가 다른 PATH 에서
    spawn 하는 환경에서 `anvyc` not-found 회피.

    --claude-config-dirs: multi-account 일괄 등록. 각 dir 마다 `<dir>/mcp.json` 에
    entry 작성. 예: `--claude-config-dirs ~/.claude,~/.claude-edward`.
    """
    import shutil

    from anvyc.core.mcp_setup import apply_install, plan_install, resolve_ides

    command_path: str | None = None
    if absolute_path:
        resolved = shutil.which("anvyc")
        if resolved is None:
            print_error(
                "anvyc binary 가 PATH 에 없습니다 — --absolute-path 사용 불가. "
                "anvyc 를 먼저 설치하거나 PATH 를 확인하세요."
            )
            raise typer.Exit(code=2)
        command_path = resolved
        console.print(f"[dim]absolute-path: {_short_home(Path(command_path))}[/dim]")

    claude_dirs_list = _parse_csv(claude_config_dirs, [])

    try:
        ides = resolve_ides(
            ide,
            home=None,
            claude_config_dir=os.environ.get("CLAUDE_CONFIG_DIR"),
        )
    except ValueError as e:
        print_error(e)
        raise typer.Exit(code=2) from e

    if not ides:
        console.print(
            "[yellow]no IDE detected[/yellow] — `~/.claude` / `~/.cursor` 둘 다 부재. "
            "`--ide claude` 또는 `--ide cursor` 로 명시하면 신규 작성됩니다."
        )
        raise typer.Exit(code=0)

    plans = plan_install(
        ides,
        scope=scope,
        claude_config_dir=os.environ.get("CLAUDE_CONFIG_DIR"),
        claude_config_dirs=claude_dirs_list or None,
        command_path=command_path,
    )
    _print_install_plans(plans, action="install")

    if not apply_changes:
        console.print(
            "\n[yellow]dry-run[/yellow] — 변경 없음. 실제 적용: "
            "[bold]anvyc mcp install --apply[/bold]"
        )
        return

    if not yes and not _confirm("\n적용하시겠습니까?", default=False):
        console.print("취소.")
        raise typer.Exit(code=1)

    results = apply_install(plans)
    for r in results:
        if not r.written:
            console.print(
                f"[dim]skip[/dim] {r.plan.ide}: 이미 동일 등록 ({_short_home(r.plan.target_path)})"
            )
            continue
        backup_msg = (
            f" (.bak={_short_home(r.plan.backup_path)})"
            if r.backup_written and r.plan.backup_path
            else ""
        )
        console.print(
            f"[green]wrote[/green] {r.plan.ide}: {_short_home(r.plan.target_path)}{backup_msg}"
        )

    console.print(
        "\n[bold]next[/bold] IDE 재시작 필요 — Cmd+Q 후 재실행 "
        '(또는 Claude Code: "Developer: Reload Window").'
    )


@mcp_app.command("uninstall")
def mcp_uninstall(
    ide: str = typer.Option(
        "auto",
        "--ide",
        help="claude | cursor | both | auto.",
    ),
    scope: str = typer.Option("user", "--scope"),
    apply_changes: bool = typer.Option(False, "--apply"),
    yes: bool = typer.Option(False, "--yes", "-y"),
) -> None:
    """mcp.json 에서 anvyc entry 만 제거 — 다른 server 는 보존."""
    from anvyc.core.mcp_setup import apply_uninstall, plan_uninstall, resolve_ides

    try:
        ides = resolve_ides(
            ide,
            home=None,
            claude_config_dir=os.environ.get("CLAUDE_CONFIG_DIR"),
        )
    except ValueError as e:
        print_error(e)
        raise typer.Exit(code=2) from e

    if not ides:
        console.print("[yellow]no IDE detected[/yellow].")
        raise typer.Exit(code=0)

    plans = plan_uninstall(
        ides,
        scope=scope,
        claude_config_dir=os.environ.get("CLAUDE_CONFIG_DIR"),
    )
    _print_install_plans(plans, action="uninstall")

    if not apply_changes:
        console.print(
            "\n[yellow]dry-run[/yellow] — 변경 없음. 실제 적용: "
            "[bold]anvyc mcp uninstall --apply[/bold]"
        )
        return

    if not yes and not _confirm("\n적용하시겠습니까?", default=False):
        console.print("취소.")
        raise typer.Exit(code=1)

    results = apply_uninstall(plans)
    for r in results:
        if not r.removed:
            console.print(
                f"[dim]skip[/dim] {r.plan.ide}: anvyc 등록 없음 ({_short_home(r.plan.target_path)})"
            )
            continue
        console.print(f"[green]removed[/green] {r.plan.ide}: {_short_home(r.plan.target_path)}")

    console.print("\n[bold]next[/bold] IDE 재시작 시점에 anvyc tool 이 사라집니다.")


@mcp_app.command("status")
def mcp_status(
    json_out: bool = typer.Option(False, "--json", help="기계 가독 JSON 출력."),
) -> None:
    """양쪽 IDE 의 mcp.json 에 anvyc 등록 상태 표 출력 (read-only)."""
    from rich.table import Table

    from anvyc.core.mcp_setup import collect_status

    rows = collect_status(
        claude_config_dir=os.environ.get("CLAUDE_CONFIG_DIR"),
    )

    if json_out:
        payload = [
            {
                "ide": r.ide,
                "scope": r.scope,
                "path": str(r.path),
                "exists": r.exists,
                "has_anvyc": r.has_anvyc,
                "anvyc_command": r.anvyc_command,
                "anvyc_args": r.anvyc_args,
                "other_servers": r.other_servers,
            }
            for r in rows
        ]
        typer.echo(jsonlib.dumps(payload, ensure_ascii=False, indent=2))
        return

    table = Table(title="mcp.json 등록 상태")
    table.add_column("ide")
    table.add_column("scope")
    table.add_column("path")
    table.add_column("anvyc")
    table.add_column("command")
    table.add_column("다른 server")

    for r in rows:
        anvyc_cell = (
            "[green]✓ yes[/green]"
            if r.has_anvyc
            else ("[dim]— no[/dim]" if r.exists else "[dim]missing[/dim]")
        )
        command_cell = r.anvyc_command or "—"
        others = ", ".join(r.other_servers) or "—"
        table.add_row(r.ide, r.scope, _short_home(r.path), anvyc_cell, command_cell, others)

    console.print(table)


def _print_literal(text: str, style: str = "") -> None:
    """파일에서 온 글자가 섞인 한 줄을 적힌 그대로 보인다.

    문자열로 넘기면 rich 가 `[red]` 같은 마크업과 `:key:` 같은 그림 문자 이름을 바꾸고, `escape` 는
    마크업만 막는다. 그래서 Text 로 넘긴다. 좁은 터미널에서도 줄을 나누지 않는다.
    """
    from anvyc.core.mcp_model import printable

    console.print(Text(printable(text), style=style), soft_wrap=True)


def _print_baseline_plan(scan: McpScan, plan: BaselinePlan, *, confirming: bool) -> None:
    """기준값과의 차이와 기록될 내용을 보인다. 사람은 여기에 보인 것만 확인할 수 있다."""
    from anvyc.core.mcp_baseline import CHANGE_LABEL, BaselineStatus, ChangeKind

    missing = {
        BaselineStatus.ABSENT: "기준값 없음",
        BaselineStatus.VANISHED: "기준값 사라짐",
        BaselineStatus.CORRUPT: "기준값 손상",
    }.get(scan.load.status)
    if missing is not None:
        _print_literal(f"{missing}: 이전 기록과 확인된 예외 없이 비교합니다.")
    if confirming:
        _print_literal("다음 항목을 확인된 상태로 기록합니다", "bold yellow")

    table = Table()
    for header in ("변화", "entry_id", "transport", "실행 파일", "op", "Vanta", "상태(전→후)", "확인"):
        table.add_column(header, no_wrap=True)
    labels = {**CHANGE_LABEL, ChangeKind.FIRST_SEEN: "새로 기록"}
    rows = plan.rows
    for row in rows:
        executable = row.executable or "-"
        if row.launch_count > 1:
            executable += f" (외 {row.launch_count - 1}개)"
        cells = (
            " · ".join(labels[kind] for kind in row.kinds),
            row.entry_id,
            row.transport,
            executable,
            "예" if row.op_dependent else "-",
            "예" if row.vanta else "-",
            f"{row.state_before or '-'} → {row.state_after or '-'}",
            "★" if row.needs_confirmation else "",
        )
        table.add_row(*map(Text, cells))
    if table.row_count:
        # 확인할 대상이 `…` 로 잘리지 않게, 폭을 터미널이 아니라 내용에 맞춘다
        unlimited = console.options.update(width=sys.maxsize)
        table.width = Measurement.get(console, unlimited, table).maximum
        console.print(table, soft_wrap=True)
    else:
        _print_literal("기준값과 달라진 등록이 없습니다.")

    # `/mcp` 끔을 푼 변화는 상태가 전후로 같아, 경로가 없으면 무엇을 확인하는지 알 수 없다
    for row in rows:
        for path in row.enabled_in:
            _print_literal(f"다시 켜진 프로젝트: {row.entry_id} — {path}")
    for exception in plan.exceptions_to_confirm:
        _print_literal(f"★ 새로 확인할 예외: {exception.describe()}")
    for fingerprint in plan.dropped:
        _print_literal(f"빠질 예외(지문): {fingerprint}")
    for path in plan.skipped_paths:
        _print_literal(f"건너뛴 경로(열지 않음): {path}")
    roles = {"source": "원본", "state": "상태 파일", "exceptions": "홈 설정"}
    for failure in plan.failures:
        _print_literal(f"읽지 못한 파일({roles[failure.role]}): {failure.path}")
    _print_literal(f"기록될 항목: {len(plan.new_baseline.entries)}건")


@mcp_app.command("baseline")
def mcp_baseline_cmd(
    apply_changes: bool = typer.Option(
        False,
        "--apply",
        help="기본 미리보기. --apply 시 지금 등록을 기준값으로 기록한다. "
        "★ 항목이 있으면 터미널에서 사람의 확인을 받는다.",
    ),
    json_out: bool = typer.Option(False, "--json", help="기계 가독 JSON 출력."),
    allow_partial: bool = typer.Option(
        False,
        "--allow-partial",
        help="읽지 못한 파일이 있어도 기록한다. 그 파일의 등록은 이전 기록을 그대로 둔다.",
    ),
) -> None:
    """이 머신의 MCP 등록을 기준값과 비교하고, --apply 시 기준값으로 기록한다.

    종료 코드: 0 정상, 1 저장 실패 등, 2 읽지 못한 파일이 있어 기록하지 않음,
    3 사람의 확인을 받지 못해 기록하지 않음.
    """
    from anvyc.core import human_confirm, mcp_scan
    from anvyc.core.mcp_baseline import save_baseline

    scan = mcp_scan.build_scan()
    plan = mcp_scan.plan_update(scan, now=mcp_scan.utc_now())
    incomplete = bool(plan.failures) and not allow_partial

    def report(*, applied: bool = False, refused: str | None = None) -> None:
        """--json 의 문서. 표준 출력에 하나만 나가도록 끝나는 길마다 한 번 부른다."""
        if json_out:
            document = mcp_scan.plan_to_json(
                plan, status=scan.load.status, applied=applied, refused=refused
            )
            typer.echo(jsonlib.dumps(document, ensure_ascii=False, indent=2))

    if not json_out:
        confirming = apply_changes and not incomplete and plan.needs_confirmation
        _print_baseline_plan(scan, plan, confirming=confirming)

    if not apply_changes:
        report()
        if not json_out:
            if incomplete:
                how = "읽지 못한 파일이 있어 이대로는 기록하지 않습니다."
            elif plan.needs_confirmation:
                how = (
                    "★ 는 사람이 확인해야 기록합니다: "
                    "사용자가 Claude·Codex 밖의 터미널에서 `--apply` 를 붙여 실행해야 합니다."
                )
            else:
                how = "기록하려면 `--apply` 를 붙여 실행하세요."
            _print_literal(f"미리보기라 파일을 쓰지 않았습니다. {how}")
        return

    if incomplete:
        report(refused="read-failure")
        if not json_out:
            print_error(
                "읽지 못한 파일이 있어 기록하지 않았습니다. "
                "위에 적은 파일을 읽을 수 있게 고친 뒤 다시 실행하세요."
            )
        raise typer.Exit(code=2)

    if plan.needs_confirmation:
        if json_out:
            # 기계 출력에는 사람이 답할 수 없다
            report(refused="human-confirmation")
            raise typer.Exit(code=3)
        result = human_confirm.confirm_by_code(plan.confirm_items)
        if result.outcome is not human_confirm.ConfirmOutcome.CONFIRMED:
            for line in human_confirm.refusal_text(result).splitlines():
                _print_literal(line)
            raise typer.Exit(code=3)

    try:
        # 다시 읽지 않고 화면에 보인 계획을 저장한다. 그 사이의 변화는 다음 doctor 가 알린다
        save_baseline(plan.new_baseline, scan.load.path)
    except OSError as e:
        report()
        print_error(
            f"기준값을 저장하지 못했습니다: {e}", console=Console(stderr=True) if json_out else None
        )
        raise typer.Exit(code=1) from e
    report(applied=True)
    if not json_out:
        _print_literal(f"기록함: {len(plan.new_baseline.entries)}건 → {scan.load.path}")


@guard_app.command("install")
def guard_install(
    project: list[Path] | None = typer.Option(
        None, "--project", help="대상 repo 경로 (반복 가능). 생략 시 등록된 roots 전체."
    ),
    root: Path | None = typer.Option(
        None, "--root", help="스캔할 상위 디렉터리 (기본: 등록 roots)."
    ),
    force: bool = typer.Option(
        False,
        "--force",
        help="기존 비-anvyc pre-push 에 가드를 삽입한다 (백업 후 병합 — 본문 보존).",
    ),
    dry_run: bool = typer.Option(False, "--dry-run", help="설치하지 않고 대상/정책만 출력."),
) -> None:
    """대상 repo 에 pre-push 가드(보호 브랜치 직접 push 차단)를 설치한다."""
    from anvyc.core.branch_policy import resolve_policy
    from anvyc.core.git_guards import install_pre_push_guard
    from anvyc.core.guard_targets import resolve_guard_targets

    targets = resolve_guard_targets(project, root)
    if not targets:
        console.print("[yellow]대상 repo 없음[/] (등록 roots/--project 확인)")
        raise typer.Exit(code=0)

    for repo in targets:
        policy = resolve_policy(repo)
        if dry_run:
            console.print(
                f"[dim]would install[/] {_short_path(repo)} "
                f"(protected={list(policy.protected_branches)}, "
                f"allow_main={policy.push_to_main_allowed}, src={policy.source})"
            )
            continue
        res = install_pre_push_guard(repo, policy, force=force)
        color = {"installed": "green", "updated": "green"}.get(res.status, "yellow")
        # detail 은 "요약\n안내(여러 줄)" 형태일 수 있다. 안내는 markup=False 로 낸다 —
        # `[ -t 0 ]` 같은 셸 조각을 rich 가 스타일 태그로 삼키면 안내가 조용히 훼손된다.
        head, _, remedy = res.detail.partition("\n")
        console.print(f"[{color}]{res.status}[/] {_short_path(repo)} {head}")
        if remedy:
            console.print(remedy, markup=False, highlight=False)


def _print_ruleset_diff(target: str, lines: list[str], *, applying: bool) -> None:
    """guard protect — 기존 ruleset 을 덮어쓸 때 바뀌는 것을 경고와 함께 보여 준다."""
    if applying:
        console.print(f"[yellow]⚠ {target}: 기존 ruleset 을 덮어쓴다 — 아래 내용이 바뀐다[/]")
    else:
        console.print("  [yellow]⚠ --apply 하면 기존 ruleset 의 아래 내용이 바뀐다[/]")
    # 값이 JSON 이라 `[...]` 가 rich markup 으로 먹히지 않게 그대로 내고, 긴 줄도 자르지 않는다.
    for line in lines:
        console.print(f"    - {line}", markup=False, highlight=False, soft_wrap=True)


@guard_app.command("protect")
def guard_protect(
    project: list[Path] | None = typer.Option(
        None, "--project", help="대상 repo 경로 (반복 가능)."
    ),
    root: Path | None = typer.Option(None, "--root", help="스캔 상위 디렉터리."),
    apply: bool = typer.Option(False, "--apply", help="실제 적용 (기본: dry-run)."),
) -> None:
    """대상 repo 에 GitHub repository ruleset(PR 필수)을 적용한다. 기본 dry-run.

    이미 있는 ruleset 은 payload 로 통째로 덮어쓴다. 그 전에 바뀌는 것(손으로 더한 규칙 ·
    우회 권한자 · enforcement 등)을 경고와 함께 보여 준다 — dry-run 은 would-update 로.
    """
    from functools import partial

    from anvyc.core.branch_policy import enforced_merge_strategy, resolve_policy
    from anvyc.core.git_protect import apply_ruleset, repo_admin, repo_archived
    from anvyc.core.guard_targets import resolve_guard_targets
    from anvyc.utils.git_remote import origin_owner_repo

    targets = resolve_guard_targets(project, root)
    if not targets:
        console.print("[yellow]대상 repo 없음[/]")
        raise typer.Exit(code=0)

    for repo in targets:
        owner_repo = origin_owner_repo(repo)
        if owner_repo is None:
            console.print(f"[yellow]skip[/] {_short_path(repo)} (origin 없음)")
            continue
        owner, name = owner_repo
        policy = resolve_policy(repo)
        if policy.push_to_main_allowed:
            console.print(f"[dim]skip[/] {owner}/{name} (정책상 main push 허용)")
            continue
        if not repo_admin(owner, name):
            console.print(f"[dim]skip[/] {owner}/{name} (admin 권한 없음 — enforce 불가)")
            continue
        # archived 는 admin 권한이 있어도 쓰기가 403 이라 위 게이트로 안 걸러진다. 시도하면
        # 매번 error 줄만 남고 영원히 해소되지 않는다(2026-08-16 실측: 16bitdo/cc-inspect
        # "Repository was archived so is read-only. (HTTP 403)").
        if repo_archived(owner, name):
            console.print(f"[dim]skip[/] {owner}/{name} (archived — read-only, ruleset 설정 불가)")
            continue
        res = apply_ruleset(
            owner,
            name,
            required_reviews=policy.pr_reviewers_min,
            merge_strategy=enforced_merge_strategy(policy),
            dry_run=not apply,
            on_overwrite=partial(_print_ruleset_diff, f"{owner}/{name}", applying=True),
        )
        color = {"created": "green", "updated": "green", "exists": "dim", "no-access": "dim"}.get(
            res.action, "yellow"
        )
        console.print(f"[{color}]{res.action}[/] {owner}/{name} {res.detail}")
        if not apply and res.diff:
            _print_ruleset_diff(f"{owner}/{name}", res.diff, applying=False)


@aws_profile_app.command("list")
def aws_profile_list(
    json_out: bool = typer.Option(False, "--json", help="기계 가독 JSON 출력."),
    status: bool = typer.Option(True, "--status/--no-status", help="연결 상태 판정(오프라인)."),
    probe: bool = typer.Option(
        False, "--probe", help="네트워크 liveness (aws sts get-caller-identity)."
    ),
) -> None:
    """~/.aws/config 의 profile 목록 + 인증 방식 + (기본) 오프라인 연결 상태."""
    import json as _json
    from pathlib import Path

    from rich.markup import escape

    from anvyc.core.aws_profile_state import evaluate_profile_state
    from anvyc.utils.aws_config import load_aws_profile_names

    # HOME-기준 경로로 통일 — DEFAULT_AWS_CONFIG(import 시점 고정)을 우회해
    # 테스트의 HOME monkeypatch 및 실행 시점 HOME 변경을 일관되게 반영.
    home = Path.home()
    names = sorted(load_aws_profile_names(home / ".aws" / "config"))
    rows: list[dict[str, object]] = []
    for name in names:
        row: dict[str, object] = {
            "name": name,
            "auth_method": None,
            "status": None,
            "sso_session": None,
            "expires_at": None,
            "probe": None,
        }
        if status:
            st = evaluate_profile_state(name, home=home)
            row["auth_method"] = st.auth_method
            row["status"] = st.status
            row["sso_session"] = st.sso_session
            row["expires_at"] = st.expires_at
        if probe:
            from anvyc.core.aws_probe import probe_caller_identity

            pr = probe_caller_identity(name)
            row["probe"] = {"ok": pr.ok, "account": pr.account, "arn": pr.arn, "error": pr.error}
        rows.append(row)

    if json_out:
        typer.echo(_json.dumps({"profiles": rows}, ensure_ascii=False))
        return
    if not rows:
        typer.echo("AWS profile 없음 (~/.aws/config).")
        return
    for row in rows:
        line = f"{row['name']}"
        if row.get("auth_method"):
            line += f"  [{row['auth_method']}] {row.get('status')}"
        probe_out = row.get("probe")
        if isinstance(probe_out, dict):
            line += f"  probe: {'ok ' + str(probe_out['account']) if probe_out['ok'] else 'fail ' + str(probe_out['error'])}"
        console.print(escape(line), soft_wrap=True)


@aws_profile_app.command("show")
def aws_profile_show(
    name: str = typer.Argument(..., help="profile 이름."),
    json_out: bool = typer.Option(False, "--json", help="기계 가독 JSON 출력."),
    probe: bool = typer.Option(
        False, "--probe", help="네트워크 liveness (aws sts get-caller-identity)."
    ),
) -> None:
    """단일 profile 의 해석 키 + 인증 방식 + 연결 상태 (+--probe 시 라이브 verdict)."""
    import json as _json
    from pathlib import Path

    from rich.markup import escape

    from anvyc.core.aws_profile_state import evaluate_profile_state
    from anvyc.utils.aws_config import load_profile_config

    home = Path.home()  # HOME-기준 통일 (DEFAULT_AWS_CONFIG import-고정 우회)
    keys = load_profile_config(name, home / ".aws" / "config")
    if keys is None:
        typer.echo(f"profile '{name}' 가 ~/.aws/config 에 없음.")
        raise typer.Exit(code=1)

    st = evaluate_profile_state(name, home=home)
    out: dict[str, object] = {
        "name": name,
        "auth_method": st.auth_method,
        "status": st.status,
        "sso_session": st.sso_session,
        "expires_at": st.expires_at,
        "source_profile": st.source_profile,
        "keys": keys,
        "probe": None,
    }
    if probe:
        from anvyc.core.aws_probe import probe_caller_identity

        pr = probe_caller_identity(name)
        out["probe"] = {"ok": pr.ok, "account": pr.account, "arn": pr.arn, "error": pr.error}

    if json_out:
        typer.echo(_json.dumps(out, ensure_ascii=False))
        return
    console.print(escape(f"{name}  [{st.auth_method}] {st.status}"), soft_wrap=True)
    for k, v in keys.items():
        console.print(escape(f"  {k} = {v}"), soft_wrap=True)
    pr_out = out["probe"]
    if isinstance(pr_out, dict):
        console.print(
            escape(
                f"  probe: {'ok ' + str(pr_out['account']) if pr_out['ok'] else 'fail ' + str(pr_out['error'])}"
            ),
            soft_wrap=True,
        )


def _apply_aws_edit(
    result: ProfileEditResult,
    *,
    dry_run: bool,
    yes: bool,
    commit_fn: Callable[[], ProfileEditResult],
) -> None:
    """ProfileEditResult 미리보기(write=False) → diff/경고 출력 → dry-run/확인 → commit."""
    if not result.changed:
        console.print("변경 없음.", soft_wrap=True)
        return
    console.print(escape(result.diff), soft_wrap=True)
    for w in result.warnings:
        console.print(escape(f"경고: {w}"), soft_wrap=True)
    if dry_run:
        console.print("(dry-run — 쓰기 안 함)", soft_wrap=True)
        return
    if not yes and not typer.confirm("위 변경을 적용할까요?"):
        console.print("취소됨.", soft_wrap=True)
        return
    final = commit_fn()
    console.print(escape(f"적용됨: {final.action} '{final.profile}'"), soft_wrap=True)
    if final.backup_path:
        console.print(escape(f"백업: {final.backup_path}"), soft_wrap=True)


@aws_profile_app.command("create")
def aws_profile_create(
    name: str = typer.Argument(..., help="profile 이름."),
    sso_session: str | None = typer.Option(None, "--sso-session", help="SSO 세션 이름."),
    start_url: str | None = typer.Option(
        None, "--start-url", help="신규 sso-session 의 start URL."
    ),
    sso_region: str | None = typer.Option(None, "--sso-region", help="신규 sso-session 의 region."),
    account_id: str | None = typer.Option(None, "--account-id", help="sso_account_id."),
    role_name: str | None = typer.Option(None, "--role-name", help="sso_role_name."),
    region: str | None = typer.Option(None, "--region", help="region."),
    output: str | None = typer.Option(None, "--output", help="output 형식."),
    dry_run: bool = typer.Option(False, "--dry-run", help="변경 미리보기만(쓰기 안 함)."),
    yes: bool = typer.Option(False, "--yes", "-y", help="확인 프롬프트 생략."),
) -> None:
    """SSO 우선 profile 생성 (~/.aws/config 에 append). diff 미리보기 + .bak."""
    from pathlib import Path

    from anvyc.core.aws_config_edit import AwsConfigEditError, create_profile

    config_path = Path.home() / ".aws" / "config"
    try:
        preview = create_profile(
            config_path,
            name,
            write=False,
            sso_session=sso_session,
            start_url=start_url,
            sso_region=sso_region,
            account_id=account_id,
            role_name=role_name,
            region=region,
            output=output,
        )
    except AwsConfigEditError as e:
        console.print(escape(f"오류: {e}"), soft_wrap=True)
        raise typer.Exit(code=1) from None
    _apply_aws_edit(
        preview,
        dry_run=dry_run,
        yes=yes,
        commit_fn=lambda: create_profile(
            config_path,
            name,
            write=True,
            sso_session=sso_session,
            start_url=start_url,
            sso_region=sso_region,
            account_id=account_id,
            role_name=role_name,
            region=region,
            output=output,
        ),
    )


@aws_profile_app.command("edit")
def aws_profile_edit(
    name: str = typer.Argument(..., help="profile 이름."),
    set_: list[str] | None = typer.Option(
        None, "--set", help="key=value (반복 가능). 정적 자격 키는 거부.", metavar="KEY=VALUE"
    ),
    region: str | None = typer.Option(None, "--region", help="region 단축."),
    output: str | None = typer.Option(None, "--output", help="output 단축."),
    sso_session: str | None = typer.Option(None, "--sso-session", help="sso_session 단축."),
    dry_run: bool = typer.Option(False, "--dry-run", help="변경 미리보기만."),
    yes: bool = typer.Option(False, "--yes", "-y", help="확인 프롬프트 생략."),
) -> None:
    """profile 키 수정 (in-place, 주석 보존). ~/.aws/credentials 정적 키는 거부."""
    from pathlib import Path

    from anvyc.core.aws_config_edit import AwsConfigEditError, edit_profile

    sets: dict[str, str] = {}
    for item in set_ or []:
        if "=" not in item:
            console.print(
                escape(f"오류: --set 는 key=value 형식이어야 합니다: {item}"), soft_wrap=True
            )
            raise typer.Exit(code=1) from None
        k, v = item.split("=", 1)
        sets[k.strip()] = v.strip()
    # 단축 옵션(--region/--output/--sso-session)은 동일 키의 --set 값보다 우선한다.
    if region is not None:
        sets["region"] = region
    if output is not None:
        sets["output"] = output
    if sso_session is not None:
        sets["sso_session"] = sso_session
    if not sets:
        console.print(
            "수정할 키가 없습니다 (--set / --region / --output / --sso-session).", soft_wrap=True
        )
        raise typer.Exit(code=1) from None

    config_path = Path.home() / ".aws" / "config"
    try:
        preview = edit_profile(config_path, name, sets=sets, write=False)
    except AwsConfigEditError as e:
        console.print(escape(f"오류: {e}"), soft_wrap=True)
        raise typer.Exit(code=1) from None
    _apply_aws_edit(
        preview,
        dry_run=dry_run,
        yes=yes,
        commit_fn=lambda: edit_profile(config_path, name, sets=sets, write=True),
    )


@aws_profile_app.command("rm")
def aws_profile_rm(
    name: str = typer.Argument(..., help="삭제할 profile 이름."),
    dry_run: bool = typer.Option(False, "--dry-run", help="변경 미리보기만."),
    yes: bool = typer.Option(False, "--yes", "-y", help="확인 프롬프트 생략."),
) -> None:
    """profile 삭제 (~/.aws/config). 고아 sso-session 은 경고만(자동 삭제 안 함)."""
    from pathlib import Path

    from anvyc.core.aws_config_edit import AwsConfigEditError, remove_profile

    config_path = Path.home() / ".aws" / "config"
    try:
        preview = remove_profile(config_path, name, write=False)
    except AwsConfigEditError as e:
        console.print(escape(f"오류: {e}"), soft_wrap=True)
        raise typer.Exit(code=1) from None
    _apply_aws_edit(
        preview,
        dry_run=dry_run,
        yes=yes,
        commit_fn=lambda: remove_profile(config_path, name, write=True),
    )


@github_account_app.command("list")
def github_account_list(
    json_out: bool = typer.Option(False, "--json", help="기계 가독 JSON 출력."),
    probe: bool = typer.Option(
        False, "--probe", help="네트워크 liveness (gh api — 토큰 만료 헤더 조회)."
    ),
) -> None:
    """~/.config/gh* 의 GitHub 계정 목록 + 로그인·만료·라우팅 상태."""
    import dataclasses
    import json as _json
    from pathlib import Path

    from rich.markup import escape
    from rich.table import Table

    from anvyc.core.config import load_anvyc_config
    from anvyc.core.gh_account_view import collect_accounts

    # HOME-isolation: Path.home() 를 호출 시점에 평가 (import 시점 고정 우회)
    config_home = Path.home() / ".config"
    cwd = Path.cwd()
    owner_accounts = load_anvyc_config(None).doctor.gh_owner_accounts

    if probe:
        from anvyc.core.gh_probe import GhProbeResult, probe_token_expiry

        # 1단계: 오프라인 뷰 조립 → 로그인 계정 목록 확보
        views_offline = collect_accounts(
            config_home=config_home,
            owner_accounts=owner_accounts,
            cwd=cwd,
            probe_results=None,
        )
        # 2단계: 로그인 계정만 probe
        probe_results: dict[tuple[str, str], GhProbeResult] = {}
        for v in views_offline:
            if v.logged_in and v.config_dir is not None:
                probe_results[(v.host, v.account)] = probe_token_expiry(
                    Path(v.config_dir), v.host, v.account
                )
        # 3단계: probe_results 반영해 재조립
        views = collect_accounts(
            config_home=config_home,
            owner_accounts=owner_accounts,
            cwd=cwd,
            probe_results=probe_results,
        )
    else:
        views = collect_accounts(
            config_home=config_home,
            owner_accounts=owner_accounts,
            cwd=cwd,
            probe_results=None,
        )

    if json_out:
        typer.echo(
            _json.dumps(
                {"accounts": [dataclasses.asdict(v) for v in views]},
                ensure_ascii=False,
            )
        )
        return

    if not views:
        typer.echo("발견된 gh 계정 없음 — `gh auth login` 으로 추가")
        return

    table = Table(show_header=True, header_style="bold")
    table.add_column("account")
    table.add_column("host")
    table.add_column("logged_in")
    table.add_column("expiry")
    table.add_column("routed")

    for v in views:
        logged_str = "✓" if v.logged_in else "✗"
        expiry_str = escape(v.expiry_status) if v.expiry_status != "unknown" else "—"
        routed_parts = [escape(o) for o in v.routed_owners]
        if v.cwd_routed:
            routed_parts.append("✓cwd")
        routed_str = " ".join(routed_parts) if routed_parts else ""
        table.add_row(
            escape(v.account),
            escape(v.host),
            logged_str,
            expiry_str,
            routed_str,
        )

    console.print(table)


@github_account_app.command("show")
def github_account_show(
    account: str = typer.Argument(..., help="GitHub 계정 이름."),
    json_out: bool = typer.Option(False, "--json", help="기계 가독 JSON 출력."),
    probe: bool = typer.Option(
        False, "--probe", help="네트워크 liveness (gh api — 토큰 만료 헤더 조회)."
    ),
) -> None:
    """단일 GitHub 계정 상세 뷰 (로그인·만료·라우팅)."""
    import dataclasses
    import json as _json
    from pathlib import Path

    from rich.markup import escape

    from anvyc.core.config import load_anvyc_config
    from anvyc.core.gh_account_view import collect_accounts

    config_home = Path.home() / ".config"
    cwd = Path.cwd()
    owner_accounts = load_anvyc_config(None).doctor.gh_owner_accounts

    if probe:
        from anvyc.core.gh_probe import GhProbeResult, probe_token_expiry

        views_offline = collect_accounts(
            config_home=config_home,
            owner_accounts=owner_accounts,
            cwd=cwd,
            probe_results=None,
        )
        probe_results: dict[tuple[str, str], GhProbeResult] = {}
        for v in views_offline:
            if v.account == account and v.logged_in and v.config_dir is not None:
                probe_results[(v.host, v.account)] = probe_token_expiry(
                    Path(v.config_dir), v.host, v.account
                )
        views = collect_accounts(
            config_home=config_home,
            owner_accounts=owner_accounts,
            cwd=cwd,
            probe_results=probe_results,
        )
    else:
        views = collect_accounts(
            config_home=config_home,
            owner_accounts=owner_accounts,
            cwd=cwd,
            probe_results=None,
        )

    matched = next((v for v in views if v.account == account), None)
    if matched is None:
        typer.echo(f"account '{account}' 가 발견되지 않았습니다.")
        raise typer.Exit(code=1)

    if json_out:
        typer.echo(_json.dumps(dataclasses.asdict(matched), ensure_ascii=False))
        return

    console.print(escape(f"account:     {matched.account}"), soft_wrap=True)
    console.print(escape(f"host:        {matched.host}"), soft_wrap=True)
    console.print(escape(f"config_dir:  {matched.config_dir}"), soft_wrap=True)
    console.print(escape(f"logged_in:   {'✓' if matched.logged_in else '✗'}"), soft_wrap=True)
    expiry_str = matched.expiry_status if matched.expiry_status != "unknown" else "—"
    console.print(escape(f"expiry:      {expiry_str}"), soft_wrap=True)
    if matched.expires_at:
        console.print(escape(f"expires_at:  {matched.expires_at}"), soft_wrap=True)
    routed_str = ", ".join(matched.routed_owners) if matched.routed_owners else "(없음)"
    console.print(escape(f"routed_owners: {routed_str}"), soft_wrap=True)
    console.print(escape(f"cwd_routed:  {'✓' if matched.cwd_routed else '✗'}"), soft_wrap=True)


@worktree_app.command("add")
def worktree_add(
    path: Path = typer.Argument(..., help="새 worktree 경로."),
    branch: str | None = typer.Option(None, "-b", "--branch", help="새로 만들 브랜치 이름."),
    ref: str | None = typer.Argument(None, help="기준 ref (default: 현재 HEAD)."),
    origin: Path = typer.Option(Path.cwd(), "--origin", help="원본 저장소 (default: cwd)."),
) -> None:
    """worktree 를 만들고 **룰 자산을 symlink 로 연결**한다.

    `git worktree add` 만으로는 `CLAUDE.md`·`.cursor/` 가 따라오지 않는다 — 대개
    gitignore 대상이라 체크아웃되지 않기 때문이다. 그 상태로 작업하면 에이전트가
    룰 없이 굴러간다.

    복사가 아니라 symlink 다. 복사본은 만든 순간부터 stale 해진다 — 룰은 격리
    대상이 아니고 항상 원본과 같아야 한다.

    `.venv`·`.direnv` 는 안에 절대경로가 박혀 있어 링크하지 않는다. 원본에 있으면
    이 worktree 에서 다시 만드는 방법을 `note` 로 알린다 — `.venv` 가 없으면 첫
    커밋이 pre-commit 훅의 `.venv/bin/*` 에서 막힌다.
    """
    from anvyc.core.worktree import link_rules

    origin = origin.expanduser().resolve()
    argv = ["git", "-C", str(origin), "worktree", "add"]
    if branch:
        argv += ["-b", branch]
    argv.append(str(path))
    if ref:
        argv.append(ref)

    proc = subprocess.run(argv, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        console.print(f"[red]error[/] git worktree add 실패\n{escape(proc.stderr.strip())}")
        raise typer.Exit(code=proc.returncode)
    if proc.stdout.strip():
        console.print(escape(proc.stdout.strip()), soft_wrap=True)

    wt = path.expanduser().resolve()
    console.print(f"[green]worktree[/] {wt}")
    for r in link_rules(origin, wt):
        tag = {
            "linked": "[green]link[/]",
            "exists": "[yellow]keep[/]",
            "absent": "[dim]none[/]",
            "notice": "[yellow]note[/]",
            "failed": "[red]fail[/]",
        }.get(r.status, r.status)
        console.print(escape(f"  {r.name}: ") + tag + escape(f" {r.detail}"), soft_wrap=True)


if __name__ == "__main__":
    app()
