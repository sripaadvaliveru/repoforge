"""Phase 5 - task generation with self-healing validation.

For each human-approved feature: generate instruction -> solution patch ->
feature tests, then validate all three gates in an isolated worktree (base
fails, patch passes, regression intact). A failed gate feeds its evidence back
to the responsible generator and retries, up to ``GENERATION_MAX_ATTEMPTS``.
The base commit is never modified and every task uses its own worktree.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

from repoforge.analyzer import KNOWLEDGE_BASE
from repoforge.config import DATA_DIR, REPORTS_DIR, Settings, TASKS_DIR, clone_dir
from repoforge.generator import prompts
from repoforge.generator.validate import TaskValidation, validate_task
from repoforge.generator.worktree import (
    create_worktree,
    install_editable,
    remove_worktree,
    reset_worktree,
    restore_baseline_install,
)
from repoforge.llm import LLMClient
from repoforge.schemas import (
    ApprovedSpecs,
    FeatureCandidate,
    RepoAnalysis,
    TaskSet,
    TaskSpec,
)
from repoforge.state import StateMachine

APPROVED_SPECS = DATA_DIR / "approved_specs.json"
TASK_SET = DATA_DIR / "task_set.json"
GENERATION_EVIDENCE = REPORTS_DIR / "generation"


def _load_approved(state: StateMachine) -> ApprovedSpecs:
    path = Path(state.state.artifacts.get("approved_specs", str(APPROVED_SPECS)))
    if not path.is_file():
        raise RuntimeError("approved specs missing - run 'repoforge review --approve ...' first")
    return ApprovedSpecs.model_validate_json(path.read_text(encoding="utf-8"))


def _load_kb(state: StateMachine) -> RepoAnalysis:
    path = Path(state.state.artifacts.get("knowledge_base", str(KNOWLEDGE_BASE)))
    if not path.is_file():
        raise RuntimeError("knowledge base missing - run 'repoforge analyze' first")
    return RepoAnalysis.model_validate_json(path.read_text(encoding="utf-8"))


def _chat(client: LLMClient, purpose: str, messages: list[dict[str, str]]) -> str:
    return prompts.strip_code_fences(client.chat(purpose, messages))


def _reply_to_patch(root: Path, reply: str) -> str:
    """Build an applicable patch from a model reply.

    The prompt asks for SEARCH/REPLACE blocks (robust for small models); a
    legacy unified diff is still accepted and repaired if returned.
    """
    if reply.lstrip().startswith("diff --git"):
        return prompts.repair_unified_diff(reply)
    return prompts.edits_to_patch(root, reply)


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not content.endswith("\n"):
        content += "\n"
    path.write_text(content, encoding="utf-8", newline="\n")


def _route_failure(stage: str, previous_stage: str | None) -> str:
    """Decide which artifact to regenerate for the next attempt.

    Returns the key of the artifact to invalidate ("patch" or "tests").
    """
    if stage == "apply":
        return "patch"
    if stage == "base_feature":
        return "tests"
    if stage == "patch_feature":
        # Ambiguous: if the previous attempt also failed here, the patch is
        # the suspect (tests were regenerated last time); otherwise regenerate
        # the tests first.
        return "patch" if previous_stage == "patch_feature" else "tests"
    if stage == "regression":
        return "patch"
    return "patch"


def _generate_one(
    settings: Settings,
    client: LLMClient,
    kb: RepoAnalysis,
    spec: FeatureCandidate,
    task_id: str,
) -> tuple[TaskSpec, dict]:
    task_dir = TASKS_DIR / task_id
    if task_dir.exists():
        shutil.rmtree(task_dir)
    slug = spec.id
    instruction_path = task_dir / "instruction.md"
    patch_path = task_dir / "solution" / f"{slug}.patch"
    feature_path = task_dir / "tests" / f"test_feature_{slug}.py"
    test_dir = (kb.test_dirs[0] if kb.test_dirs else "tests").split("/")[0]

    root = clone_dir(settings)
    worktree = create_worktree(settings, task_id)

    instruction: str | None = None
    patch: str | None = None
    tests: str | None = None
    feedback = ""
    previous_stage: str | None = None
    result: TaskValidation | None = None

    try:
        install_editable(settings, worktree)
        for attempt in range(1, settings.generation_max_attempts + 1):
            # validate_task applies the patch to the worktree; start every
            # attempt from the pristine base or a stale patch blocks apply.
            reset_worktree(worktree)
            if instruction is None:
                instruction = _chat(
                    client,
                    f"instruction-{task_id}",
                    prompts.instruction_messages(spec, kb, feedback),
                )
                _write(instruction_path, instruction)
            if patch is None:
                reply = _chat(
                    client,
                    f"solution-{task_id}",
                    prompts.solution_messages(spec, kb, instruction, root, feedback),
                )
                _write(task_dir / "solution" / f"{slug}.reply.txt", reply)
                try:
                    patch = _reply_to_patch(root, reply)
                except prompts.EditError as e:
                    feedback = f"[gate 'edits']\n{e}"
                    print(
                        f"  {task_id} attempt {attempt}: unusable edit reply "
                        f"({str(e).splitlines()[0]}) -> retrying"
                    )
                    continue
                _write(patch_path, patch)
            if tests is None:
                tests = _chat(
                    client,
                    f"tests-{task_id}",
                    prompts.test_messages(spec, kb, instruction, root, feedback),
                )
                _write(feature_path, tests)

            result = validate_task(
                settings, worktree, patch_path, feature_path, test_dir=test_dir
            )
            result.attempts = attempt
            if result.ok:
                break

            feedback = f"[gate '{result.stage}']\n{result.detail}"
            invalidate = _route_failure(result.stage, previous_stage)
            previous_stage = result.stage
            if invalidate == "patch":
                patch = None
            elif invalidate == "tests":
                tests = None
            print(f"  {task_id} attempt {attempt} failed at '{result.stage}' -> regenerating {invalidate}")

        if result is None or not result.ok:
            raise RuntimeError(
                f"{task_id} failed after {settings.generation_max_attempts} attempts "
                f"(last gate: {result.stage if result else 'unknown'}):\n"
                f"{result.detail if result else 'no result'}"
            )
    finally:
        remove_worktree(settings, task_id)

    spec_out = TaskSpec(
        id=task_id,
        title=spec.title,
        repository=settings.repo_name,
        repository_url=settings.repo_url,
        base_commit=kb.commit,
        candidate_id=spec.id,
        task_dir=str(task_dir),
        instruction_path=str(instruction_path),
        solution_patch=str(patch_path),
        feature_tests=[str(feature_path)],
        fail_to_pass=result.f2p_ids,
        pass_to_pass=[],  # filled inside the task image by Phase 6
        status="generated",
    )
    evidence = {
        "task_id": task_id,
        "candidate_id": spec.id,
        "attempts": result.attempts,
        "f2p_count": len(result.f2p_ids),
        "base": result.base_summary,
        "patch": result.patch_summary,
        "regression": result.regression_summary,
    }
    return spec_out, evidence


def generate(settings: Settings, state: StateMachine, options=None) -> dict[str, str]:
    approved = _load_approved(state)
    kb = _load_kb(state)
    if len(approved.specs) != settings.num_tasks:
        raise RuntimeError(
            f"approved {len(approved.specs)} specs but NUM_TASKS={settings.num_tasks}"
        )

    client = LLMClient(settings)
    task_set = TaskSet(repository=settings.repo_name, base_commit=kb.commit)
    evidence_rows: list[dict] = []
    try:
        for index, spec in enumerate(approved.specs, start=1):
            task_id = f"task_{index:02d}"
            print(f"generating {task_id} from candidate '{spec.id}' ...")
            task_spec, evidence = _generate_one(settings, client, kb, spec, task_id)
            task_set.tasks.append(task_spec)
            evidence_rows.append(evidence)
            print(
                f"  {task_id}: ok on attempt {evidence['attempts']} "
                f"({evidence['f2p_count']} feature tests, regression: {evidence['regression']})"
            )
    finally:
        client.close()
        # The baseline venv must end up pointing at the pristine clone again.
        try:
            restore_baseline_install(settings)
        except RuntimeError as e:
            print(f"warning: could not restore baseline install: {e}")

    TASK_SET.parent.mkdir(parents=True, exist_ok=True)
    TASK_SET.write_text(task_set.model_dump_json(indent=2), encoding="utf-8")
    GENERATION_EVIDENCE.mkdir(parents=True, exist_ok=True)
    (GENERATION_EVIDENCE / "summary.json").write_text(
        json.dumps(evidence_rows, indent=2), encoding="utf-8"
    )

    print(f"generated {len(task_set.tasks)} task drafts -> {TASK_SET}")
    return {"task_set": str(TASK_SET)}
