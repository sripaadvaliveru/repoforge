"""RepoForge AI command line interface.

Commands
--------
doctor   Check that every prerequisite (tools, .env, clone, baseline) holds.
status   Show the current pipeline stage, artifacts and stale stages.
analyze  Phase 3 - repository analyzer          -> stage "analyzed"
discover Phase 4 - feature candidates           -> stage "discovered"
review   Phase 4 - novelty/diversity + approval -> stage "reviewed"
generate Phase 5 - task packages (draft)        -> stage "generated"
validate Phase 6 - Harbor NOP/Oracle gate       -> stage "validated"
report   Phase 7 - quality + submission report  -> stage "reported"
run-all  Run every pending stage in order, stopping on first failure.

Stage-producing modules are imported lazily: until their phase lands, the CLI
reports which phase implements them instead of pretending to succeed.

Contract for stage modules: expose a function named after the command with
signature ``fn(settings, state, options) -> dict[str, str] | None``:
returning artifact paths advances the stage machine; returning ``None`` is a
deliberate no-op (e.g. ``review`` listing the pool without approving), so a
human gate can never be skipped by accident.
"""

from __future__ import annotations

import argparse
import importlib
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Callable

from repoforge import __version__
from repoforge.config import (
    DATA_DIR,
    HARBOR_ENV,
    HARBOR_REQUIRED_SPEC,
    PROJECT_ROOT,
    Settings,
    clone_dir,
    load_settings,
)
from repoforge.schemas import STAGE_COMMAND, STAGE_ORDER, Stage
from repoforge.state import DEFAULT_STATE_PATH, PipelineStageError, StateMachine

# (command, required stage, stage it produces, implementing phase, module)
PIPELINE_COMMANDS: list[tuple[str, Stage, Stage, str, str]] = [
    ("analyze", Stage.CREATED, Stage.ANALYZED, "Phase 3", "repoforge.analyzer"),
    ("discover", Stage.ANALYZED, Stage.DISCOVERED, "Phase 4", "repoforge.discovery"),
    ("review", Stage.DISCOVERED, Stage.REVIEWED, "Phase 4", "repoforge.discovery"),
    ("generate", Stage.REVIEWED, Stage.GENERATED, "Phase 5", "repoforge.generator"),
    ("validate", Stage.GENERATED, Stage.VALIDATED, "Phase 6", "repoforge.harbor"),
    ("report", Stage.VALIDATED, Stage.REPORTED, "Phase 7", "repoforge.reporting"),
]


# --- small helpers -----------------------------------------------------------


def _run(cmd: list[str], *, cwd: Path | None = None, timeout: int = 90) -> tuple[bool, str]:
    exe = shutil.which(cmd[0])
    if exe is None:
        return False, f"{cmd[0]} not found on PATH"
    try:
        proc = subprocess.run(
            [exe, *cmd[1:]],
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env={**os.environ, **HARBOR_ENV},
        )
    except subprocess.TimeoutExpired:
        return False, "timed out"
    except OSError as e:
        return False, str(e)
    out = (proc.stdout or "").strip() or (proc.stderr or "").strip()
    last = out.splitlines()[-1] if out else ""
    return proc.returncode == 0, last


def _harbor_exe() -> str | None:
    found = shutil.which("harbor")
    if found:
        return found
    for name in ("harbor.exe", "harbor.cmd", "harbor"):
        candidate = PROJECT_ROOT / ".venv" / "Scripts" / name
        if candidate.is_file():
            return str(candidate)
    return None


def _clone_path(settings: Settings) -> Path:
    return clone_dir(settings)


# --- doctor ------------------------------------------------------------------

CheckResult = tuple[str, str, str]  # (level, label, detail)


def _doctor_checks() -> list[CheckResult]:
    results: list[CheckResult] = []

    # 1. Python (Harbor 0.25.x needs >= 3.12)
    py = sys.version_info
    results.append(
        (
            "ok" if py >= (3, 12) else "fail",
            "python",
            f"{py.major}.{py.minor}.{py.micro}",
        )
    )

    # 2. git
    ok, out = _run(["git", "--version"])
    results.append(("ok" if ok else "fail", "git", out or "unavailable"))

    # 3. Docker daemon
    ok, out = _run(["docker", "info", "--format", "{{.ServerVersion}}"])
    results.append(
        ("ok" if ok else "fail", "docker daemon", out or "not running - start Docker Desktop")
    )

    # 4. Harbor CLI version
    exe = _harbor_exe()
    if exe is None:
        results.append(("fail", "harbor", "not found (install with: uv pip install harbor==0.25.*)"))
    else:
        ok, out = _run([exe, "--version"])
        expected = HARBOR_REQUIRED_SPEC.replace("*", "")
        matches = ok and out.startswith(expected.rstrip("."))
        results.append(("ok" if matches else "fail", "harbor", out or "unreadable version"))

    # 5. .env present
    env_file = PROJECT_ROOT / ".env"
    results.append(("ok" if env_file.is_file() else "fail", ".env", str(env_file)))

    # 6. settings load + validate
    try:
        settings = load_settings()
        detail = f"{settings.repo_name} @ {settings.base_commit or ('tag ' + settings.repo_tag)}"
        results.append(("ok", "settings", detail))
    except (RuntimeError, ValueError) as e:
        results.append(("fail", "settings", str(e)))
        return results  # nothing below can run without settings

    # 7. clone exists and is pinned at the configured commit
    clone = _clone_path(settings)
    if not clone.is_dir():
        results.append(("fail", "repository clone", f"missing: {clone}"))
    else:
        ok, head = _run(["git", "rev-parse", "HEAD"], cwd=clone)
        if not ok:
            results.append(("fail", "repository clone", "not a git checkout"))
        elif settings.base_commit and head != settings.base_commit:
            results.append(
                ("fail", "repository clone", f"HEAD {head[:12]} != BASE_COMMIT {settings.base_commit[:12]}")
            )
        else:
            results.append(("ok", "repository clone", f"{clone.name} @ {head[:12]}"))
            status_ok, porcelain = _run(["git", "status", "--porcelain"], cwd=clone)
            if not status_ok:
                results.append(("fail", "working tree", f"git status failed: {porcelain}"))
            else:
                dirty = bool(porcelain)
                results.append(
                    (
                        "fail" if dirty else "ok",
                        "working tree",
                        "dirty - tasks must start clean" if dirty else "clean",
                    )
                )

    # 8. baseline record
    record = DATA_DIR / "repository_baseline.json"
    if record.is_file():
        import json

        try:
            data = json.loads(record.read_text(encoding="utf-8"))
            match = data.get("base_commit") == settings.base_commit
            results.append(
                ("ok" if match else "fail", "baseline record", data.get("baseline_status", "unknown"))
            )
        except (OSError, json.JSONDecodeError) as e:
            results.append(("fail", "baseline record", str(e)))
    else:
        results.append(("fail", "baseline record", f"missing: {record}"))

    # 9. LLM access (warn only - not needed until Phase 4)
    llm_ok = bool(settings.llm_api_key and settings.llm_model and settings.llm_base_url)
    results.append(
        (
            "ok" if llm_ok else "warn",
            "llm access",
            f"model={settings.llm_model or 'unset'}" if llm_ok else "OPENAI_API_KEY/MODEL_NAME missing (needed from Phase 4)",
        )
    )

    return results


def cmd_doctor(args: argparse.Namespace) -> int:
    results = _doctor_checks()
    width = max(len(label) for _, label, _ in results)
    fails = warns = 0
    print("RepoForge doctor")
    for level, label, detail in results:
        mark = {"ok": "[ok]  ", "warn": "[warn]", "fail": "[FAIL]"}[level]
        print(f"  {mark} {label:<{width}}  {detail}")
        fails += level == "fail"
        warns += level == "warn"
    print(f"\n{len(results)} checks: {fails} failed, {warns} warnings")
    return 1 if fails else 0


# --- status ------------------------------------------------------------------


def cmd_status(args: argparse.Namespace) -> int:
    state = StateMachine(args.state_file).state
    print(f"stage      : {state.stage.value}")
    print(f"updated_at : {state.updated_at.isoformat()}")
    print(f"stale      : {', '.join(state.stale) if state.stale else '-'}")
    if state.artifacts:
        print("artifacts  :")
        for key, value in sorted(state.artifacts.items()):
            print(f"  {key} = {value}")
    nxt = None
    idx = STAGE_ORDER.index(state.stage)
    if idx + 1 < len(STAGE_ORDER):
        nxt = STAGE_COMMAND[STAGE_ORDER[idx + 1]]
    print(f"next       : repoforge {nxt}" if nxt else "next       : pipeline complete")
    return 0


# --- pipeline dispatch -------------------------------------------------------


def _dispatch(
    command: str,
    *,
    required: Stage,
    produces: Stage,
    phase: str,
    module: str,
    state: StateMachine,
    settings: Settings,
    options: argparse.Namespace,
) -> int:
    try:
        state.require(required)
        state.require_not_stale(required)
    except PipelineStageError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1

    try:
        mod = importlib.import_module(module)
    except ImportError:
        print(f"'{command}' is not implemented yet - it arrives with {phase}.")
        return 2

    handler: Callable[..., dict[str, str] | None] | None = getattr(mod, command, None)
    if handler is None:
        print(f"'{command}' is not implemented yet - it arrives with {phase}.")
        return 2

    try:
        artifacts = handler(settings, state, options)
    except Exception as e:  # noqa: BLE001 - surface stage failures to the CLI
        print(f"error: {command} failed: {type(e).__name__}: {e}", file=sys.stderr)
        return 1

    if artifacts is None:
        print(f"[info] {command}: no stage change (action required before advancing)")
        return 0

    state.advance(produces, artifacts=artifacts, note=f"{command}")
    print(f"[ok] {command} -> stage '{produces.value}'")
    return 0


def cmd_run_all(args: argparse.Namespace) -> int:
    try:
        settings = load_settings()
    except (RuntimeError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1

    state = StateMachine(args.state_file)
    for command, required, produces, phase, module in PIPELINE_COMMANDS:
        idx_produced = STAGE_ORDER.index(produces)
        idx_current = STAGE_ORDER.index(state.state.stage)
        already_done = idx_produced <= idx_current and produces.value not in state.state.stale
        if already_done:
            print(f"[skip] {command} (stage '{produces.value}' already produced)")
            continue
        rc = _dispatch(
            command,
            required=required,
            produces=produces,
            phase=phase,
            module=module,
            state=state,
            settings=settings,
            options=args,
        )
        if rc != 0:
            print(f"[stop] run-all halted at '{command}' (exit {rc})")
            return rc
    print("[done] run-all finished")
    return 0


# --- parser ------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="repoforge",
        description="RepoForge AI - autonomous Harbor task factory",
    )
    parser.add_argument("--version", action="version", version=f"repoforge {__version__}")
    parser.add_argument(
        "--state-file",
        type=Path,
        default=DEFAULT_STATE_PATH,
        help=f"pipeline state file (default: {DEFAULT_STATE_PATH})",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("doctor", help="check all prerequisites").set_defaults(func=cmd_doctor)
    sub.add_parser("status", help="show pipeline stage and artifacts").set_defaults(func=cmd_status)
    sub.add_parser("run-all", help="run every pending stage in order").set_defaults(func=cmd_run_all)

    for command, required, produces, phase, module in PIPELINE_COMMANDS:
        p = sub.add_parser(command, help=f"{phase}: produce stage '{produces.value}'")
        if command == "review":
            p.add_argument(
                "--approve",
                metavar="IDS",
                default="",
                help="comma-separated candidate ids to approve (must equal NUM_TASKS); "
                "without it the command lists the pool and exits",
            )
        if command == "validate":
            p.add_argument(
                "--only",
                metavar="IDS",
                default="",
                help="comma-separated task ids to (re)validate; the stage only "
                "advances once every task in the task set has a passing report",
            )
        if command == "report":
            p.add_argument(
                "--revalidate",
                action="store_true",
                help="force a fresh NOP/Oracle validation before scoring, even "
                "if the summary is newer than VALIDATION_MAX_AGE_MIN",
            )
        p.set_defaults(
            func=lambda ns, c=command, r=required, pr=produces, ph=phase, m=module: _dispatch_pipeline(
                ns, c, r, pr, ph, m
            )
        )
    return parser


def _dispatch_pipeline(
    ns: argparse.Namespace,
    command: str,
    required: Stage,
    produces: Stage,
    phase: str,
    module: str,
) -> int:
    try:
        settings = load_settings()
    except (RuntimeError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    state = StateMachine(ns.state_file)
    return _dispatch(
        command,
        required=required,
        produces=produces,
        phase=phase,
        module=module,
        state=state,
        settings=settings,
        options=ns,
    )


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
