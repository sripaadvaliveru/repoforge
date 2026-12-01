"""Phase 6 tests: template packaging, manifest parsing, runner wiring and the
validate orchestration (Docker and harbor are faked except in one marked
integration test that exercises real in-image collection)."""

from __future__ import annotations

import json
import os
import shlex
from pathlib import Path
from types import SimpleNamespace

import pytest
import tomllib

from repoforge.analyzer import KNOWLEDGE_BASE
from repoforge.config import BASELINE_RECORD, load_settings
from repoforge.harbor import manifests, package_builder, runner, validate
from repoforge.schemas import (
    ApprovedSpecs,
    FeatureCandidate,
    NoveltyVerdict,
    Stage,
    TaskSet,
    TaskSpec,
)
from repoforge.state import StateMachine

COMMIT = "cf19179e8e2fd54c601378cec9e0d21bb12b6fb1"


def candidate(cid: str = "alpha_thing") -> FeatureCandidate:
    return FeatureCandidate(
        id=cid,
        title='Add "alternative" names\nfor subcommands',
        summary='Adds aliases\nwith "quotes" to groups',
        motivation="motivation",
        api_surface=["add_subcommand_alias"],
        files_affected=["src/click/core.py"],
        novelty=NoveltyVerdict.ABSENT,
        novelty_evidence="no definition or mention found",
    )


def make_task(tmp_path: Path, task_id: str = "task_01", cid: str = "alpha_thing") -> TaskSpec:
    task_dir = tmp_path / "generated_tasks" / task_id
    instruction = task_dir / "instruction.md"
    patch = task_dir / "solution" / f"{cid}.patch"
    feature = task_dir / "tests" / f"test_feature_{cid}.py"
    for path, content in (
        (instruction, "# Add aliases\n\nFully specified.\n"),
        (patch, "diff --git a/src/click/core.py b/src/click/core.py\n+x\n"),
        (feature, "def test_it():\n    assert True\n"),
    ):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return TaskSpec(
        id=task_id,
        title=candidate(cid).title,
        repository="pallets/click",
        repository_url="https://github.com/pallets/click.git",
        base_commit=COMMIT,
        candidate_id=cid,
        task_dir=str(task_dir),
        instruction_path=str(instruction),
        solution_patch=str(patch),
        feature_tests=[str(feature)],
        fail_to_pass=[f"tests/test_feature_{cid}.py::test_it"],
        pass_to_pass=[],
        status="generated",
    )


def _write_approved(tmp_path: Path, settings, cids: list[str]) -> Path:
    approved = ApprovedSpecs(
        repository=settings.repo_name,
        base_commit=COMMIT,
        specs=[candidate(cid) for cid in cids],
    )
    path = tmp_path / "approved.json"
    path.write_text(approved.model_dump_json(indent=2), encoding="utf-8")
    return path


def _write_task_set(tmp_path: Path, specs: list[TaskSpec]) -> Path:
    task_set = TaskSet(repository="pallets/click", base_commit=COMMIT, tasks=specs)
    path = tmp_path / "task_set.json"
    path.write_text(task_set.model_dump_json(indent=2), encoding="utf-8")
    return path


def _state(tmp_path: Path, approved_path: Path, task_set_path: Path | None) -> StateMachine:
    state = StateMachine(tmp_path / "state.json")
    state.advance(Stage.ANALYZED, artifacts={"knowledge_base": str(KNOWLEDGE_BASE)})
    state.advance(Stage.DISCOVERED)
    state.advance(Stage.REVIEWED, artifacts={"approved_specs": str(approved_path)})
    artifacts = {"task_set": str(task_set_path)} if task_set_path else {}
    state.advance(Stage.GENERATED, artifacts=artifacts)
    return state


def _fake_run_agent(rewards: dict[tuple[str, str], float]):
    def run(task_dir, agent, out_root, settings):
        expected = (
            settings.expected_nop_reward if agent == "nop" else settings.expected_oracle_reward
        )
        reward = rewards[(Path(task_dir).name, agent)]
        return {
            "agent": agent,
            "reward": reward,
            "expected": expected,
            "passed": reward == expected,
            "feature_ok": True,
            "regression_ok": True,
            "job_dir": str(Path(out_root) / agent / "trial_x"),
            "runtime": 12.5,
        }

    return run


def _stub_docker(monkeypatch, f2p: list[str], p2p: list[str]):
    monkeypatch.setattr("repoforge.harbor.manifests.build_image", lambda *a, **k: None)
    monkeypatch.setattr(
        "repoforge.harbor.manifests.regenerate_manifests",
        lambda task_dir, image_tag, spec, *, baseline_count=0: (list(f2p), list(p2p)),
    )


# --- template rendering -------------------------------------------------------


def test_render_fails_on_unresolved_placeholder():
    with pytest.raises(RuntimeError, match="unresolved placeholders"):
        package_builder.render("solve.sh.tmpl", {})


def test_render_substitutes_every_placeholder():
    text = package_builder.render(
        "solve.sh.tmpl",
        {"TASK_NAME": "repoforge/task_01", "PATCH_FILE": "alpha.patch"},
    )
    assert "{{" not in text
    assert "git apply --check /solution/alpha.patch" in text
    assert "repoforge/task_01" in text


# --- package building ---------------------------------------------------------


def test_build_package_writes_complete_harbor_task(tmp_path):
    settings = load_settings()
    spec = make_task(tmp_path)
    cand = candidate()

    package_builder.build_package(spec, cand, settings, test_dir="tests")

    task_dir = Path(spec.task_dir)
    dockerfile = (task_dir / "environment" / "Dockerfile").read_text(encoding="utf-8")
    assert settings.repo_url in dockerfile
    assert COMMIT in dockerfile
    assert "python:3.12-slim" in dockerfile  # from the recorded container baseline
    assert settings.apt_packages in dockerfile
    assert settings.pip_packages in dockerfile
    assert "{{" not in dockerfile

    toml_data = tomllib.loads((task_dir / "task.toml").read_text(encoding="utf-8"))
    assert toml_data["schema_version"] == "1.4"
    assert toml_data["task"]["name"] == "repoforge/task_01"
    # quotes survive TOML escaping; newlines collapse to spaces
    assert toml_data["task"]["description"] == " ".join(cand.summary.split())
    assert toml_data["task"]["keywords"][0] == "click"  # repo-derived first
    assert toml_data["metadata"]["base_commit"] == COMMIT
    assert toml_data["metadata"]["repository"] == settings.repo_name
    assert toml_data["metadata"]["feature_test_file"] == "tests/test_feature_alpha_thing.py"
    assert toml_data["metadata"]["license"] == "BSD-3-Clause"
    assert toml_data["metadata"]["hackathon"]
    assert toml_data["verifier"]["environment_mode"] == "shared"
    assert toml_data["environment"]["network_mode"] == "public"

    test_sh = (task_dir / "tests" / "test.sh").read_text(encoding="utf-8")
    assert 'FEATURE_FILE="/tests/test_feature_alpha_thing.py"' in test_sh
    assert 'cp "$FEATURE_FILE" "$REPO_DIR/tests/test_feature_alpha_thing.py"' in test_sh
    assert "/tests/fail_to_pass.json" in test_sh
    assert "/tests/pass_to_pass.json" in test_sh
    assert "printf '1\\n'" in test_sh  # reward contract

    solve_sh = (task_dir / "solution" / "solve.sh").read_text(encoding="utf-8")
    assert "git apply --check /solution/alpha_thing.patch" in solve_sh

    assert (task_dir / ".gitignore").is_file()
    # Phase 5 artifacts stay untouched
    assert (task_dir / "instruction.md").read_text(encoding="utf-8").startswith("# Add aliases")


def test_build_package_requires_generated_draft(tmp_path):
    settings = load_settings()
    spec = make_task(tmp_path)
    (Path(spec.task_dir) / "instruction.md").unlink()

    with pytest.raises(RuntimeError, match="instruction.md missing"):
        package_builder.build_package(spec, candidate(), settings)


def test_write_readme_reports_manifest_counts(tmp_path):
    settings = load_settings()
    spec = make_task(tmp_path, task_id="task_02", cid="beta_thing")

    path = package_builder.write_readme(
        spec, candidate("beta_thing"), settings, test_dir="tests",
        f2p_count=11, p2p_count=2459,
    )

    text = path.read_text(encoding="utf-8")
    assert "# repoforge/task_02" in text
    assert "11 feature test node ids" in text
    assert "2459 pre-existing regression node ids" in text
    assert "harbor run -p task_02 -a nop" in text


# --- runtime derivations ------------------------------------------------------


def test_image_python_tag_prefers_recorded_container_python():
    settings = load_settings()
    recorded = {"tooling": {"baseline_python_container": "3.12.16"}}
    assert package_builder.image_python_tag(settings, recorded) == "3.12"
    assert package_builder.image_python_tag(settings, {}) == settings.python_version


def test_keywords_derive_from_repo_title_and_api():
    settings = load_settings()
    words = package_builder.keywords_for(candidate(), settings)

    assert words[0] == settings.repo_name.rsplit("/", 1)[-1]
    assert all(len(w) >= 3 for w in words)
    assert "for" not in words and "with" not in words  # stopwords filtered
    assert "subcommands" in words and "alternative" in words


# --- manifest parsing ---------------------------------------------------------


def test_collect_ids_keeps_only_node_ids_and_dedupes():
    output = (
        "tests/test_a.py::test_one\n"
        "tests/test_b.py::test_two[x]\n"
        "\n"
        "tests/test_a.py: 2\n"
        "tests/test_a.py::test_one\n"
        "2 tests collected in 0.01s\n"
    )
    assert manifests.collect_ids(output) == [
        "tests/test_a.py::test_one",
        "tests/test_b.py::test_two[x]",
    ]


def test_collect_ids_empty_on_collection_error():
    assert manifests.collect_ids("ERROR collecting tests/test_x.py\n") == []


# --- runner wiring ------------------------------------------------------------


def test_harbor_command_appends_configured_run_args(tmp_path, monkeypatch):
    settings = load_settings()
    monkeypatch.setattr(runner, "find_harbor", lambda: "/x/harbor")

    cmd = runner.harbor_command(tmp_path / "task_01", "nop", tmp_path / "out", settings)

    assert cmd[:6] == ["/x/harbor", "run", "-p", str(tmp_path / "task_01"), "-a", "nop"]
    assert cmd[6:8] == ["-o", str(tmp_path / "out")]
    extra = shlex.split(settings.harbor_run_args, posix=os.name != "nt")
    assert cmd[8:] == extra
    assert "--no-delete" in cmd and "-y" in cmd


class _FakeProc:
    returncode = 0
    stdout = ""
    stderr = ""


def _plant_reward(
    out_root: Path,
    agent: str,
    reward: str,
    *,
    feature: str,
    regression: str,
) -> Path:
    trial = out_root / agent / "2026-12-01__00-00-00" / "task_01__abc"
    verifier = trial / "verifier"
    verifier.mkdir(parents=True)
    (verifier / "reward.txt").write_text(reward + "\n", encoding="utf-8")
    (verifier / "feature_tests.log").write_text(feature, encoding="utf-8")
    (verifier / "regression_tests.log").write_text(regression, encoding="utf-8")
    (trial / "result.json").write_text(
        json.dumps(
            {
                "started_at": "2026-12-01T00:00:00.000000",
                "finished_at": "2026-12-01T00:00:42.500000",
            }
        ),
        encoding="utf-8",
    )
    return trial


def test_run_agent_parses_reward_logs_and_runtime(tmp_path, monkeypatch):
    settings = load_settings()
    out_root = tmp_path / "out"
    _plant_reward(
        out_root, "oracle", "1",
        feature="11 passed in 0.4s\n",
        regression="2459 passed, 24 skipped in 30.0s\n",
    )
    monkeypatch.setattr(runner, "find_harbor", lambda: "/x/harbor")
    monkeypatch.setattr(runner, "subprocess", SimpleNamespace(run=lambda *a, **k: _FakeProc()))

    outcome = runner.run_agent(tmp_path / "task_01", "oracle", out_root, settings)

    assert outcome["reward"] == 1.0
    assert outcome["passed"] is True
    assert outcome["feature_ok"] is True
    assert outcome["regression_ok"] is True
    assert outcome["runtime"] == 42.5
    assert "task_01__abc" in outcome["job_dir"]


def test_run_agent_nop_zero_is_success_and_feature_must_fail(tmp_path, monkeypatch):
    settings = load_settings()
    out_root = tmp_path / "out"
    _plant_reward(
        out_root, "nop", "0",
        feature="11 failed, 2 warnings in 0.5s\n",
        regression="2459 passed in 30.0s\n",
    )
    monkeypatch.setattr(runner, "find_harbor", lambda: "/x/harbor")
    monkeypatch.setattr(runner, "subprocess", SimpleNamespace(run=lambda *a, **k: _FakeProc()))

    outcome = runner.run_agent(tmp_path / "task_01", "nop", out_root, settings)

    assert outcome["reward"] == 0.0
    assert outcome["passed"] is True  # 0.0 is exactly what NOP must score
    assert outcome["feature_ok"] is True  # feature tests failed as designed
    assert outcome["regression_ok"] is True


def test_run_agent_fails_when_reward_missing(tmp_path, monkeypatch):
    settings = load_settings()
    monkeypatch.setattr(runner, "find_harbor", lambda: "/x/harbor")
    monkeypatch.setattr(runner, "subprocess", SimpleNamespace(run=lambda *a, **k: _FakeProc()))

    with pytest.raises(RuntimeError, match="no reward.txt"):
        runner.run_agent(tmp_path / "task_01", "oracle", tmp_path / "empty", settings)


# --- validate orchestration ---------------------------------------------------


def _setup_validate(tmp_path, monkeypatch, specs: list[TaskSpec]):
    settings = load_settings()
    approved_path = _write_approved(
        tmp_path, settings, [s.candidate_id for s in specs]
    )
    task_set_path = _write_task_set(tmp_path, specs)
    state = _state(tmp_path, approved_path, task_set_path)
    monkeypatch.setattr(
        "repoforge.harbor.VALIDATION_SUMMARY", tmp_path / "validation_summary.json"
    )
    monkeypatch.setattr("repoforge.harbor.REPORTS_DIR", tmp_path / "reports")
    return settings, state


def test_validate_builds_manifests_and_runs_both_agents(tmp_path, monkeypatch):
    spec1 = make_task(tmp_path, "task_01", "alpha_thing")
    spec2 = make_task(tmp_path, "task_02", "beta_thing")
    settings, state = _setup_validate(tmp_path, monkeypatch, [spec1, spec2])
    _stub_docker(
        monkeypatch,
        f2p=["tests/test_feature_alpha_thing.py::test_it"],
        p2p=["tests/test_abort_interrupt.py::test_x", "tests/test_other.py::test_y"],
    )
    rewards = {
        ("task_01", "nop"): 0.0,
        ("task_01", "oracle"): 1.0,
        ("task_02", "nop"): 0.0,
        ("task_02", "oracle"): 1.0,
    }
    monkeypatch.setattr("repoforge.harbor.runner.run_agent", _fake_run_agent(rewards))

    artifacts = validate(settings, state, SimpleNamespace(only=""))

    summary = json.loads((tmp_path / "validation_summary.json").read_text(encoding="utf-8"))
    assert summary["schema"] == "repoforge.validation.v2"
    assert summary["all_passed"] is True
    assert summary["tasks_accepted"] == 2
    assert [r["task_id"] for r in summary["reports"]] == ["task_01", "task_02"]
    assert all(r["accepted"] for r in summary["reports"])
    assert [run["agent"] for run in summary["reports"][0]["runs"]] == ["nop", "oracle"]
    assert summary["reports"][0]["runs"][0]["reward"] == 0.0
    assert summary["reports"][0]["runs"][1]["reward"] == 1.0

    updated = json.loads(Path(artifacts["task_set"]).read_text(encoding="utf-8"))
    assert all(t["pass_to_pass"] for t in updated["tasks"])  # in-image p2p persisted
    assert all(t["fail_to_pass"] for t in updated["tasks"])

    for tid in ("task_01", "task_02"):
        task_dir = tmp_path / "generated_tasks" / tid
        f2p = json.loads((task_dir / "tests" / "fail_to_pass.json").read_text(encoding="utf-8"))
        p2p = json.loads((task_dir / "tests" / "pass_to_pass.json").read_text(encoding="utf-8"))
        assert f2p and p2p
        readme = (task_dir / "README.md").read_text(encoding="utf-8")
        assert f"{len(p2p)} pre-existing regression node ids" in readme
        assert (task_dir / "task.toml").is_file()


def test_validate_fails_when_oracle_reward_wrong(tmp_path, monkeypatch):
    spec = make_task(tmp_path, "task_01", "alpha_thing")
    settings, state = _setup_validate(tmp_path, monkeypatch, [spec])
    _stub_docker(monkeypatch, f2p=["tests/x.py::test_x"], p2p=["tests/y.py::test_y"])
    rewards = {("task_01", "nop"): 0.0, ("task_01", "oracle"): 0.0}  # oracle must be 1.0
    monkeypatch.setattr("repoforge.harbor.runner.run_agent", _fake_run_agent(rewards))

    with pytest.raises(RuntimeError, match="task_01: oracle=0.0"):
        validate(settings, state, SimpleNamespace(only=""))

    summary = json.loads((tmp_path / "validation_summary.json").read_text(encoding="utf-8"))
    assert summary["all_passed"] is False
    assert summary["reports"][0]["accepted"] is False
    assert summary["reports"][0]["runs"][1]["reward"] == 0.0  # evidence kept


def test_validate_only_partial_run_blocks_stage_advance(tmp_path, monkeypatch):
    spec1 = make_task(tmp_path, "task_01", "alpha_thing")
    spec2 = make_task(tmp_path, "task_02", "beta_thing")
    settings, state = _setup_validate(tmp_path, monkeypatch, [spec1, spec2])
    _stub_docker(monkeypatch, f2p=["tests/x.py::test_x"], p2p=["tests/y.py::test_y"])
    rewards = {("task_01", "nop"): 0.0, ("task_01", "oracle"): 1.0}
    monkeypatch.setattr("repoforge.harbor.runner.run_agent", _fake_run_agent(rewards))

    with pytest.raises(RuntimeError, match="task_02: no passing validation"):
        validate(settings, state, SimpleNamespace(only="task_01"))

    summary = json.loads((tmp_path / "validation_summary.json").read_text(encoding="utf-8"))
    assert summary["all_passed"] is False
    assert [r["task_id"] for r in summary["reports"]] == ["task_01"]


def test_validate_rejects_unknown_only_id(tmp_path, monkeypatch):
    spec = make_task(tmp_path, "task_01", "alpha_thing")
    settings, state = _setup_validate(tmp_path, monkeypatch, [spec])

    with pytest.raises(RuntimeError, match="unknown task ids"):
        validate(settings, state, SimpleNamespace(only="task_99"))


def test_validate_requires_generated_task_set(tmp_path):
    settings = load_settings()
    approved_path = _write_approved(tmp_path, settings, ["alpha_thing"])
    state = _state(tmp_path, approved_path, task_set_path=None)

    with pytest.raises(RuntimeError, match="run 'repoforge generate'"):
        validate(settings, state, SimpleNamespace(only=""))


def test_summary_preserves_phase1_reference_evidence(tmp_path, monkeypatch):
    # Phase 1's report exists; a v2 rewrite must embed it, not drop it.
    (tmp_path / "validation_summary.json").write_text(
        json.dumps({"schema": "repoforge.validation.v1", "note": "phase 1 reference"}),
        encoding="utf-8",
    )
    spec = make_task(tmp_path, "task_01", "alpha_thing")
    settings, state = _setup_validate(tmp_path, monkeypatch, [spec])
    _stub_docker(monkeypatch, f2p=["tests/x.py::test_x"], p2p=["tests/y.py::test_y"])
    rewards = {("task_01", "nop"): 0.0, ("task_01", "oracle"): 1.0}
    monkeypatch.setattr("repoforge.harbor.runner.run_agent", _fake_run_agent(rewards))

    validate(settings, state, SimpleNamespace(only=""))

    summary = json.loads((tmp_path / "validation_summary.json").read_text(encoding="utf-8"))
    assert summary["all_passed"] is True
    assert summary["phase1_reference"]["note"] == "phase 1 reference"


# --- CLI wiring ---------------------------------------------------------------


def test_validate_accepts_only_flag():
    from repoforge.cli import build_parser

    args = build_parser().parse_args(["validate", "--only", "task_01,task_02"])
    assert args.only == "task_01,task_02"
    assert build_parser().parse_args(["validate"]).only == ""


# --- real Docker integration (skipped when the daemon is down) ----------------


@pytest.mark.skipif(not manifests.docker_available(), reason="docker daemon not running")
def test_manifests_collected_inside_real_image(tmp_path):
    settings = load_settings()
    baseline = json.loads(BASELINE_RECORD.read_text(encoding="utf-8"))
    baseline_count = int(baseline.get("collected_test_count", 0))

    spec = make_task(tmp_path, "task_img", "never_fail")
    # Deterministically fails on the untouched base, no imports involved.
    Path(spec.feature_tests[0]).write_text(
        "def test_never():\n    assert False\n", encoding="utf-8"
    )
    package_builder.build_package(spec, candidate("never_fail"), settings, test_dir="tests")

    tag = "repoforge/test_manifests"
    manifests.build_image(Path(spec.task_dir), tag)
    f2p, p2p = manifests.regenerate_manifests(
        Path(spec.task_dir), tag, spec, baseline_count=baseline_count
    )

    assert f2p == ["tests/test_feature_never_fail.py::test_never"]
    assert len(p2p) == baseline_count  # full base suite, collected in-image
    assert all("::" in node for node in p2p)
