"""Phase 6 - image build and in-image manifest regeneration.

The authoritative fail_to_pass / pass_to_pass lists are collected inside the
task image itself, so host/platform differences (parametrization, plugins,
interpreter) can never skew the manifests the verifier actually runs.
"""

from __future__ import annotations

import json
from pathlib import Path

from repoforge.generator.worktree import parse_counts, run_cmd
from repoforge.schemas import TaskSpec

BUILD_TIMEOUT = 900
RUN_TIMEOUT = 600


def docker_available() -> bool:
    try:
        proc = run_cmd(["docker", "info"], timeout=30)
    except Exception:  # noqa: BLE001 - docker missing/daemon down counts as unavailable
        return False
    return proc.returncode == 0


def build_image(task_dir: Path, image_tag: str) -> None:
    proc = run_cmd(
        ["docker", "build", "-t", image_tag, str(task_dir / "environment")],
        timeout=BUILD_TIMEOUT,
    )
    if proc.returncode != 0:
        tail = "\n".join(((proc.stdout or "") + (proc.stderr or "")).strip().splitlines()[-25:])
        raise RuntimeError(f"docker build failed for {image_tag}:\n{tail}")


def collect_ids(output: str) -> list[str]:
    """Node ids from pytest ``--collect-only -q`` output (pytest 8 prints one
    id per line plus a summary line without ``::``)."""
    ids: list[str] = []
    for line in output.splitlines():
        line = line.strip()
        if "::" in line and line not in ids:
            ids.append(line)
    return ids


def _run_in_image(
    image_tag: str,
    args: list[str],
    *,
    stdin_text: str | None = None,
    timeout: int = RUN_TIMEOUT,
):
    cmd = ["docker", "run", "--rm"]
    if stdin_text is not None:
        cmd.append("-i")
    cmd += [image_tag, *args]
    return run_cmd(cmd, timeout=timeout, input=stdin_text)


def _tail(proc) -> str:
    return "\n".join(((proc.stdout or "") + (proc.stderr or "")).strip().splitlines()[-25:])


def regenerate_manifests(
    task_dir: Path,
    image_tag: str,
    spec: TaskSpec,
    *,
    baseline_count: int = 0,
) -> tuple[list[str], list[str]]:
    """Collect (fail_to_pass, pass_to_pass) node ids inside the task image.

    Order matters: the regression ids are collected first, from the pristine
    image, before the feature test file is staged in.
    """
    # 1) regression ids: full suite on the untouched base checkout
    proc = _run_in_image(image_tag, ["python", "-m", "pytest", "--collect-only", "-q"])
    p2p = collect_ids(proc.stdout or "")
    if proc.returncode != 0 or not p2p:
        raise RuntimeError(
            f"{spec.id}: pass_to_pass collection failed in image:\n{_tail(proc)}"
        )
    if baseline_count and len(p2p) != baseline_count:
        print(
            f"  warning: image collected {len(p2p)} regression tests, "
            f"baseline recorded {baseline_count}"
        )

    # 2) stage + collect + run in ONE container: each `docker run --rm` is a
    #    fresh container, so the staged file would not survive across runs.
    #    stdin feeds `cat`; the marker separates the two pytest outputs.
    feature_src = Path(spec.feature_tests[0])
    basename = feature_src.name
    feature_text = feature_src.read_text(encoding="utf-8")
    marker = "===REPOFORGE_FEATURE_RUN==="
    script = (
        f"cat > /app/tests/{basename} && "
        f"python -m pytest --collect-only -q /app/tests/{basename} && "
        f"echo {marker} && "
        f"python -m pytest -q --tb=no /app/tests/{basename}"
    )
    proc = _run_in_image(
        image_tag, ["bash", "-c", script], stdin_text=feature_text
    )
    output = proc.stdout or ""
    if marker not in output:
        raise RuntimeError(
            f"{spec.id}: staging or collection of the feature tests failed "
            f"(exit {proc.returncode}):\n{_tail(proc)}"
        )
    collect_part, run_part = output.split(marker, 1)

    # 3) feature ids: collected on the untouched base
    f2p = collect_ids(collect_part)
    if not f2p:
        raise RuntimeError(
            f"{spec.id}: feature tests did not collect on the base image - they must "
            f"import only base-existing symbols at module level (access the new API "
            f"inside test functions):\n{_tail(proc)}"
        )

    # 4) every feature test must FAIL on the base (else NOP could score 1.0).
    #    pytest exits 1 here by design; the counts are authoritative.
    counts = parse_counts(run_part)
    if counts["failed"] != len(f2p) or counts["passed"] or counts["errors"]:
        raise RuntimeError(
            f"{spec.id}: expected all {len(f2p)} feature tests to fail on the untouched "
            f"base, got {counts}:\n{_tail(proc)}"
        )
    return f2p, p2p


def write_manifests(task_dir: Path, f2p: list[str], p2p: list[str]) -> None:
    tests = task_dir / "tests"
    tests.mkdir(parents=True, exist_ok=True)
    (tests / "fail_to_pass.json").write_text(
        json.dumps(f2p, indent=2) + "\n", encoding="utf-8", newline="\n"
    )
    (tests / "pass_to_pass.json").write_text(
        json.dumps(p2p, indent=2) + "\n", encoding="utf-8", newline="\n"
    )
