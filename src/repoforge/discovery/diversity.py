"""Diversity checker: rule-based pairwise similarity and selection.

Similarity is Jaccard over the content words of title + summary + api_surface.
It is deliberately local and deterministic: the diversity gate must not depend
on a model call, and its numbers must be explainable in the submission report.
"""

from __future__ import annotations

import re

from repoforge.schemas import FeatureCandidate

_WORD = re.compile(r"[a-z0-9]+")


def content_tokens(candidate: FeatureCandidate) -> set[str]:
    text = " ".join(
        [candidate.title, candidate.summary, *candidate.api_surface]
    ).lower()
    return set(_WORD.findall(text))


def similarity(a: FeatureCandidate, b: FeatureCandidate) -> float:
    ta, tb = content_tokens(a), content_tokens(b)
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / len(ta | tb)


def pairwise(candidates: list[FeatureCandidate]) -> dict[str, dict[str, float]]:
    """Full symmetric matrix (diagonal excluded)."""
    matrix: dict[str, dict[str, float]] = {c.id: {} for c in candidates}
    for i, a in enumerate(candidates):
        for b in candidates[i + 1 :]:
            score = round(similarity(a, b), 4)
            matrix[a.id][b.id] = score
            matrix[b.id][a.id] = score
    return matrix


def max_similarity(candidate: FeatureCandidate, others: list[FeatureCandidate]) -> float:
    if not others:
        return 0.0
    return max(similarity(candidate, o) for o in others)


def select_diverse(
    candidates: list[FeatureCandidate],
    limit: int,
    threshold: float,
) -> tuple[list[FeatureCandidate], list[str]]:
    """Greedy selection preserving the model's ranking.

    Walks candidates in proposal order and keeps a candidate only when it is
    less similar than *threshold* to everything already selected; a second
    pass fills any remaining slots (closest ideas survive only if there is
    nothing better). Returns (selected, notes).
    """
    notes: list[str] = []
    selected: list[FeatureCandidate] = []

    for candidate in candidates:
        if len(selected) >= limit:
            break
        worst = max_similarity(candidate, selected)
        if worst < threshold:
            selected.append(candidate)
        else:
            notes.append(
                f"held back '{candidate.id}' (max similarity {worst:.2f} >= {threshold})"
            )

    if len(selected) < limit:
        for candidate in candidates:
            if len(selected) >= limit:
                break
            if candidate in selected:
                continue
            worst = max_similarity(candidate, selected)
            if worst < threshold:
                selected.append(candidate)
                notes.append(
                    f"added '{candidate.id}' in fill pass (max similarity {worst:.2f})"
                )
            else:
                notes.append(
                    f"no slot for '{candidate.id}' (max similarity {worst:.2f} >= {threshold})"
                )

    return selected, notes


def violates_threshold(
    approved: list[FeatureCandidate], threshold: float
) -> list[str]:
    """Pairs of approved specs that are too similar (review gate)."""
    offenders: list[str] = []
    for i, a in enumerate(approved):
        for b in approved[i + 1 :]:
            score = similarity(a, b)
            if score >= threshold:
                offenders.append(f"{a.id} ~ {b.id}: {score:.2f} >= {threshold}")
    return offenders
