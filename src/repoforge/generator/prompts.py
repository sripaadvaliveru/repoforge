"""Generation prompts: instruction, solution patch, feature tests.

All repository facts arrive at runtime from the knowledge base, the approved
candidate spec and the actual source files; nothing here names a feature.
"""

from __future__ import annotations

from pathlib import Path

from repoforge.schemas import FeatureCandidate, RepoAnalysis

_MAX_SOURCE_CHARS = 300_000  # total budget across all excerpted files
_MAX_SINGLE_FILE_CHARS = 120_000  # one file (patch context must stay intact)
_MAX_TEST_EXCERPT_LINES = 120

_INSTRUCTION_SYSTEM = (
    "You are a senior software engineer writing a precise feature specification "
    "for another engineer who sees ONLY the document you produce. The document "
    "must read as a standalone feature request: never mention hidden tests, "
    "patches, an oracle, a factory, or the evaluation process."
)


def _source_excerpt(root: Path, rel_paths: list[str]) -> tuple[str, list[str]]:
    """Full contents of the files the feature is likely to touch."""
    chunks: list[str] = []
    used: list[str] = []
    total = 0
    for rel in rel_paths:
        path = root / rel
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if len(text) > _MAX_SINGLE_FILE_CHARS:
            # Keep the head of the file: the model needs real context lines,
            # an empty "(truncated)" marker would make git apply impossible.
            text = (
                text[:_MAX_SINGLE_FILE_CHARS]
                + f"\n... (truncated at {_MAX_SINGLE_FILE_CHARS} chars) ...\n"
            )
        if total + len(text) > _MAX_SOURCE_CHARS:
            chunks.append(f"\n--- {rel} (omitted: source budget reached) ---\n")
            break
        chunks.append(f"\n--- {rel} ---\n{text}")
        used.append(rel)
        total += len(text)
    return "".join(chunks), used


def _existing_test_excerpt(root: Path, kb: RepoAnalysis) -> str:
    for rel in kb.test_inventory.files:
        path = root / rel
        if not path.is_file():
            continue
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        excerpt = "\n".join(lines[:_MAX_TEST_EXCERPT_LINES])
        return f"--- existing test file {rel} (style reference) ---\n{excerpt}"
    return "(no existing test file available for style reference)"


def strip_code_fences(text: str) -> str:
    """Drop ``` fences the model may add despite instructions.

    Always returns LF-only content ending in exactly one newline: task files
    must be byte-LF (Linux image), even though the factory runs on Windows.
    """
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    stripped = text.strip()
    if not stripped.startswith("```"):
        return stripped + "\n"
    lines = stripped.splitlines()[1:]
    if lines and lines[-1].strip().startswith("```"):
        lines = lines[:-1]
    return "\n".join(lines).strip() + "\n"


# --- instruction --------------------------------------------------------------


def instruction_messages(
    spec: FeatureCandidate, kb: RepoAnalysis, feedback: str = ""
) -> list[dict[str, str]]:
    user = f"""Write the instruction.md for a NEW feature task in {kb.repository}.

Feature candidate (approved by human review):
- title: {spec.title}
- summary: {spec.summary}
- motivation: {spec.motivation}
- public API to introduce: {', '.join(spec.api_surface)}
- files likely touched: {', '.join(spec.files_affected)}
- novelty evidence (the feature does NOT exist yet): {spec.novelty_evidence}

Repository context:
- language: {kb.language}, commit: {kb.commit}, {kb.python_files} files / {kb.lines_of_code} lines
- modules: {', '.join(m.path for m in kb.modules)}
- existing behaviours (must keep working): {'; '.join(kb.existing_behaviors[:25])}

Document requirements (Markdown, these exact sections):
# <title>
## Background   - what the library does today and why this feature is missing
## Objective    - one paragraph: what the engineer must make work
## Requirements - numbered, testable statements of observable behaviour
## Expected behaviour - concrete examples of inputs/outputs the tests will check
## Constraints  - no new third-party dependencies; the full existing test suite
                 must keep passing; do not delete/skip/weaken existing tests;
                 follow the codebase's style; keep the change localized
## Acceptance criteria - numbered checklist a reviewer can verify

Rules:
- The reader sees ONLY this file: fully specify behaviour, names, defaults,
  edge cases and error handling as a standalone specification.
- Specify behaviour observably through the public API; do not dictate internal
  implementation beyond the named public surface.
- Requirements must be precise enough that independent implementations agree.
- Never mention that the change is small or that tests exist elsewhere.
{('Previous attempt failed; fix these problems in the specification: ' + feedback) if feedback else ''}
"""
    return [
        {"role": "system", "content": _INSTRUCTION_SYSTEM},
        {"role": "user", "content": user},
    ]


# --- solution -----------------------------------------------------------------


def solution_messages(
    spec: FeatureCandidate,
    kb: RepoAnalysis,
    instruction: str,
    root: Path,
    feedback: str = "",
) -> list[dict[str, str]]:
    existing = [p for p in spec.files_affected if (root / p).is_file()]
    source, used = _source_excerpt(root, existing or [m.path for m in kb.modules[:6]])
    user = f"""Implement the feature below as a unified diff against
{kb.repository} commit {kb.commit}.

## instruction.md
{instruction}

## candidate API surface
{chr(10).join('- ' + s for s in spec.api_surface)}

## source files{f" ({', '.join(used)})" if used else ''}
{source}

Rules:
- Output ONLY the diff: it must start with "diff --git" and apply cleanly with
  `git apply` on the pristine commit above (context lines must match exactly).
- Touch only the files shown (or the minimal set needed), no unrelated changes,
  no test files, no metadata/version churn.
- Implement every requirement of the instruction, including edge cases.
- No new third-party dependencies.
{('Your previous diff failed validation: ' + feedback) if feedback else ''}
"""
    return [
        {
            "role": "system",
            "content": "You produce minimal, correct unified diffs - nothing else.",
        },
        {"role": "user", "content": user},
    ]


# --- feature tests -------------------------------------------------------------


def test_messages(
    spec: FeatureCandidate,
    kb: RepoAnalysis,
    instruction: str,
    root: Path,
    feedback: str = "",
) -> list[dict[str, str]]:
    user = f"""Write a pytest file that verifies the feature specified below in
{kb.repository}.

## instruction.md
{instruction}

## public API the tests may use
{chr(10).join('- ' + s for s in spec.api_surface)}

## existing test style
{_existing_test_excerpt(root, kb)}

Rules:
- Output ONLY Python source for one file (no fences, no commentary).
- Use only the library's public API and the test helpers shown above.
- Cover EVERY requirement and acceptance criterion in the instruction,
  including edge cases and error cases: aim for 8-15 focused tests.
- Every test MUST fail on the untouched base commit (the feature does not
  exist yet) and pass once the feature is implemented correctly.
- Module-level imports may only reference symbols that EXIST on the base
  commit (import the library module, not the new names). Access the new API
  inside test functions so tests FAIL on base instead of erroring during
  collection.
- Deterministic on any platform: no network, no wall-clock assertions, no
  parametrization over filesystem paths (plain strings/ints only in
  parametrize), no dependence on dict/set ordering or locale.
- Do not import or reference the implementation module's private internals;
  test through the public surface the instruction defines.
{('Your previous test file failed validation: ' + feedback) if feedback else ''}
"""
    return [
        {
            "role": "system",
            "content": "You write rigorous, deterministic pytest files - nothing else.",
        },
        {"role": "user", "content": user},
    ]
