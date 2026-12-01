"""Phase 7 - weighted quality scoring for the five generated tasks.

Blueprint 17: an internal QA score (not an official judging formula):

    criterion                       weight
    novelty                           25%
    instruction clarity               20%
    test quality                      25%
    reference implementation correct. 20%
    task independence and diversity   10%

The model judges each criterion 0-100 with a rationale; the weights and the
80/100 human-review gate are fixed here (structural, not task data). Local
evidence (Phase 4 novelty probe, mutation score, Harbor rewards, pairwise
title similarity) is fed to the model so scores are grounded in measurements.
A quality score never overrides Harbor validation (blueprint 17.3).
"""

from __future__ import annotations

from repoforge.llm import LLMClient, LLMError
from repoforge.schemas import FeatureCandidate, TaskSpec

WEIGHTS: dict[str, float] = {
    "novelty": 0.25,
    "instruction_clarity": 0.20,
    "test_quality": 0.25,
    "implementation_correctness": 0.20,
    "independence_diversity": 0.10,
}
QUALITY_GATE = 80.0  # scores below this are flagged for human review

_SYSTEM = (
    "You are a strict reviewer scoring Harbor feature-development tasks. "
    "Score each criterion from 0 to 100 with a one-sentence rationale grounded "
    "in the supplied evidence. Answer with ONLY a JSON object of the form "
    '{"novelty": {"score": N, "rationale": "..."}, "instruction_clarity": {...}, '
    '"test_quality": {...}, "implementation_correctness": {...}, '
    '"independence_diversity": {...}} - no prose, no fences.'
)


def _token_set(text: str) -> set[str]:
    return {t for t in "".join(c.lower() if c.isalnum() else " " for c in text).split() if len(t) >= 3}


def local_similarity(a: str, b: str) -> float:
    """Jaccard similarity of two titles - the local diversity signal."""
    ta, tb = _token_set(a), _token_set(b)
    if not ta or not tb:
        return 0.0
    return round(len(ta & tb) / len(ta | tb), 4)


def score_messages(
    spec: TaskSpec,
    candidate: FeatureCandidate,
    instruction: str,
    patch: str,
    feature_tests: str,
    sibling_titles: list[str],
    *,
    mutation_score: float | None,
    mutation_counts: str,
    validation_facts: str,
) -> list[dict[str, str]]:
    pairs = ", ".join(f"{t!r}" for t in sibling_titles) or "(none)"
    similarity = max(
        (local_similarity(spec.title, t) for t in sibling_titles), default=0.0
    )
    novelty_evidence = candidate.novelty_evidence or candidate.novelty.value
    user = f"""Score this feature-development task.

Candidate (approved by human review):
- title: {spec.title}
- summary: {candidate.summary}
- motivation: {candidate.motivation}
- novelty verdict from the source probe: {candidate.novelty.value} ({novelty_evidence})

Local, measured evidence:
- mutation score of the feature tests: {mutation_score if mutation_score is not None else "not measured"} ({mutation_counts})
- Harbor validation: {validation_facts}
- max title similarity to a sibling task: {similarity} (lower = more independent)
- sibling task titles: {pairs}

Criterion definitions:
- novelty: is the feature genuinely absent upstream and new behaviour?
- instruction_clarity: could an agent implement it with no external clarification; are acceptance criteria complete?
- test_quality: do tests cover normal/boundary/invalid cases and catch wrong implementations (use the mutation score)?
- implementation_correctness: does the patch satisfy the instruction and preserve existing behaviour (use the Harbor results)?
- independence_diversity: is the task independent of its siblings and a different behaviour/interaction?

instruction.md:
{instruction}

Reference patch:
{patch}

Feature tests:
{feature_tests}
"""
    return [
        {"role": "system", "content": _SYSTEM},
        {"role": "user", "content": user},
    ]


def _validate_scores(payload: object) -> dict[str, dict]:
    if not isinstance(payload, dict):
        raise LLMError(f"quality score JSON is not an object: {payload!r}")
    cleaned: dict[str, dict] = {}
    for key in WEIGHTS:
        entry = payload.get(key)
        if not isinstance(entry, dict) or "score" not in entry:
            raise LLMError(f"quality score JSON missing criterion {key!r}")
        try:
            score = float(entry["score"])
        except (TypeError, ValueError) as e:
            raise LLMError(f"criterion {key} score is not numeric: {entry!r}") from e
        if not 0 <= score <= 100:
            raise LLMError(f"criterion {key} score out of range 0-100: {score}")
        cleaned[key] = {
            "score": round(score, 1),
            "rationale": str(entry.get("rationale", "")).strip(),
        }
    return cleaned


def weighted_score(criteria: dict[str, dict]) -> float:
    return round(sum(criteria[k]["score"] * w for k, w in WEIGHTS.items()), 1)


# Only these are worth one corrective retry: the model returned something we
# could not parse. Quota/transport/HTTP errors must fail fast (blueprint: a
# quota failure never heals on retry).
_PARSE_ERROR_MARKERS = ("no JSON found", "invalid JSON", "quality score JSON", "criterion ")


def _is_parse_error(error: LLMError) -> bool:
    message = str(error)
    return any(marker in message for marker in _PARSE_ERROR_MARKERS)


def score_task(
    client: LLMClient,
    spec: TaskSpec,
    candidate: FeatureCandidate,
    *,
    instruction: str,
    patch: str,
    feature_tests: str,
    sibling_titles: list[str],
    mutation_score: float | None,
    mutation_counts: str,
    validation_facts: str,
) -> dict:
    messages = score_messages(
        spec,
        candidate,
        instruction,
        patch,
        feature_tests,
        sibling_titles,
        mutation_score=mutation_score,
        mutation_counts=mutation_counts,
        validation_facts=validation_facts,
    )
    purpose = f"quality-{spec.id}"
    criteria: dict[str, dict] | None = None
    last_error: LLMError | None = None
    for attempt in (1, 2):
        current = messages
        if last_error is not None:
            current = messages + [
                {"role": "assistant", "content": str(last_error)},
                {
                    "role": "user",
                    "content": (
                        f"Your previous reply was invalid ({last_error}). "
                        "Return ONLY the JSON object described in the system prompt."
                    ),
                },
            ]
        try:
            payload = client.chat_json(purpose, current)
            criteria = _validate_scores(payload)
            break
        except LLMError as e:
            last_error = e
            if attempt == 2 or not _is_parse_error(e):
                raise
    if criteria is None:  # pragma: no cover - loop always sets or raises
        raise last_error or LLMError("quality scoring produced no criteria")

    total = weighted_score(criteria)
    return {
        "task_id": spec.id,
        "title": spec.title,
        "criteria": criteria,
        "weights": dict(WEIGHTS),
        "weighted_score": total,
        "below_gate": total < QUALITY_GATE,
        "gate": QUALITY_GATE,
    }
