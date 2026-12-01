"""Prompt builders for feature discovery.

Everything the model learns about the repository comes from the knowledge base
produced by Phase 3; these functions only shape it into a prompt. No feature
names, titles or ideas appear in code - the model proposes them.
"""

from __future__ import annotations

import json

from repoforge.schemas import RepoAnalysis

_DISCOVERY_SYSTEM = (
    "You are a senior software engineer proposing NEW feature candidates for an "
    "automated programming-task factory. You propose; you never implement."
)

_MAX_MODULES = 40
_NAMES_PER_MODULE = 12
_MAX_BEHAVIOURS = 40
_MAX_TESTS = 20
_MAX_DEFINITIONS = 120


def knowledge_digest(kb: RepoAnalysis) -> str:
    """Compact, factual summary of the repository for the prompt."""
    modules = []
    for module in kb.modules[:_MAX_MODULES]:
        names = ", ".join(module.public_api[:_NAMES_PER_MODULE])
        modules.append(f"- {module.path}: {names}")

    behaviours = "; ".join(kb.existing_behaviors[:_MAX_BEHAVIOURS])
    tests = ", ".join(kb.test_inventory.files[:_MAX_TESTS])
    definitions = ", ".join(kb.definitions[:_MAX_DEFINITIONS])

    return f"""repository: {kb.repository}
language: {kb.language}
commit: {kb.commit}
source dirs: {', '.join(kb.source_dirs)}
size: {kb.python_files} python files, {kb.lines_of_code} lines, {len(kb.definitions)} definitions
declared dependencies: {', '.join(kb.dependencies) or 'none'}

modules and their public API:
{chr(10).join(modules)}

documented behaviours that already exist (NEVER propose these as new):
{behaviours}

definition inventory (names that already exist - a candidate introducing one of
these exact names is not novel):
{definitions}

test files: {tests} (and {kb.test_inventory.total_tests} tests total)
"""

# Plain string (not an f-string): {n} is filled by str.format below, while the
# doubled braces keep the JSON example intact through both interpolation steps.
_DISCOVERY_RULES = """
Propose exactly {n} DISTINCT feature candidates as a JSON array. Rules:

1. Every candidate is a genuinely NEW user-facing feature. No bug fixes, no
   wording/documentation-only changes, no refactors, no test-only changes, no
   performance work.
2. Each must be implementable as a small, localized change (roughly 5-60
   changed lines) in the existing source files listed by the modules above.
3. Each must be verifiable by new pytest tests that use only the public API
   and behave deterministically on any platform (no filesystem-path
   parametrization, no network, no timing dependence).
4. api_surface must contain the exact new public names the implementation
   would introduce (parameter names, function/class/method names, option
   names). Check them against the definition inventory: if a name already
   exists, the feature is not new.
5. files_affected must come from the module paths listed above.
6. The {n} candidates must be pairwise distinct: different subsystems,
   different user problems. Avoid variants of one idea.
7. Each candidate must be interesting for a strong programmer but completable
   in one focused session.

Return ONLY the JSON array, no prose, in this exact shape:
[{{"id": "lower_snake_slug", "title": "Short title", "summary": "1-2 sentences",
   "motivation": "why a user wants this", "api_surface": ["exact.new_name"],
   "files_affected": ["src/.../file.py"]}}]
"""


def discovery_messages(kb: RepoAnalysis, n: int) -> list[dict[str, str]]:
    return [
        {"role": "system", "content": _DISCOVERY_SYSTEM},
        {
            "role": "user",
            "content": knowledge_digest(kb) + _DISCOVERY_RULES.format(n=n),
        },
    ]


# --- novelty probe (batched, only for candidates the local probe can't decide) ---


def novelty_probe_messages(unclear: list[dict[str, str]]) -> list[dict[str, str]]:
    """``unclear`` items: {id, title, summary, api_surface, evidence}."""
    rows = json.dumps(unclear, ensure_ascii=False, indent=1)
    return [
        {
            "role": "system",
            "content": (
                "You judge whether a proposed feature already exists in a codebase, "
                "based on quoted evidence from its source and documentation."
            ),
        },
        {
            "role": "user",
            "content": (
                "For each item below answer whether the feature ALREADY EXISTS. "
                "It exists only if the evidence shows the behaviour is already "
                "implemented (not merely a similarly named unrelated symbol). "
                "Return ONLY a JSON object mapping each id to "
                '{"exists": true|false, "evidence": "one sentence"}:\n' + rows
            ),
        },
    ]
