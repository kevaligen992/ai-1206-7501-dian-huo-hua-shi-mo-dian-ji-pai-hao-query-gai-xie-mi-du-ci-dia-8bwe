"""Post-gate recommendation decision for EDM electrode grade rewrites.

The compatibility gate already removes coarse/medium grades for ``MIRROR_EDM``
and ``FINE_FINISHING``. The survivors are easy to over-trust: once the blocked
candidates are dropped, a lone compliant grade receives Softmax confidence 1.0,
and folding the blocked candidates' high logits back into the denominator would
instead let unrelated words ride along on their coat-tails. Neither shortcut is
allowed here.

Instead, the decision is derived from the rewrite branches that actually
produced the *surviving* grades only:

* ``RECOMMEND``            - the leading survivor has strong, leading evidence.
* ``REJECT_SINGLE_WEAK``   - only one compliant grade remains and its evidence is thin.
* ``REJECT_WEAK_EVIDENCE`` - several survivors remain but none has solid evidence.
* ``REJECT_AMBIGUOUS``     - several survivors are tied within the margin.
* ``REJECT_ALL_BLOCKED``   - every candidate was blocked, or none was found.
* ``REJECT_OOD``           - calibration already rejected the query as out of distribution.

Blocked candidates' logits are never folded back into the evidence score, and a
surviving grade with no rewrite branch explaining it is treated as unevidenced.
"""

from __future__ import annotations

from dataclasses import dataclass

RECOMMEND = "RECOMMEND"
REJECT_SINGLE_WEAK = "REJECT_SINGLE_WEAK"
REJECT_WEAK_EVIDENCE = "REJECT_WEAK_EVIDENCE"
REJECT_AMBIGUOUS = "REJECT_AMBIGUOUS"
REJECT_ALL_BLOCKED = "REJECT_ALL_BLOCKED"
REJECT_OOD = "REJECT_OOD"

# Relations that are structurally weak: the dictionary records these as dirty
# cross-tier hops rather than genuine synonymy. (``CANONICAL_FOLD`` is *not*
# weak: it only means a real synonym SCC was folded to its representative.)
_WEAK_RELATIONS = frozenset({"DIRTY_CROSS_TIER"})


@dataclass(frozen=True)
class RecommendationDecision:
    """Outcome of the post-gate recommendation judgement."""

    action: str
    recommended_grade: str | None
    allowed_count: int
    evidence_score: float | None
    runner_up_grade: str | None
    runner_up_score: float | None
    margin: float | None
    reason_codes: tuple[str, ...]

    @property
    def accepted(self) -> bool:
        return self.action == RECOMMEND

    def to_dict(self) -> dict[str, object]:
        return {
            "action": self.action,
            "recommended_grade": self.recommended_grade,
            "allowed_count": self.allowed_count,
            "evidence_score": self.evidence_score,
            "runner_up_grade": self.runner_up_grade,
            "runner_up_score": self.runner_up_score,
            "margin": self.margin,
            "reason_codes": list(self.reason_codes),
        }


def _branch_evidence(branch: object) -> tuple[float, bool]:
    """Return ``(length_normalized_score, is_strong)`` for one rewrite branch."""
    score = float(getattr(branch, "length_norm_score", 0.0))
    relations = set(getattr(branch, "relations", ()) or ())
    return score, not (relations & _WEAK_RELATIONS)


def _rank_allowed_branches(
    branches: tuple[object, ...] | list[object],
    allowed_set: set[str],
) -> list[tuple[float, bool, str]]:
    """Keep the best branch per allowed grade, ordered by descending evidence."""
    best: dict[str, tuple[float, bool]] = {}
    for branch in branches:
        grade = str(getattr(branch, "target_grade", ""))
        if grade not in allowed_set:
            continue
        score, strong = _branch_evidence(branch)
        prev = best.get(grade)
        if prev is None or score > prev[0]:
            best[grade] = (score, strong)
    ranked = [(score, strong, grade) for grade, (score, strong) in best.items()]
    ranked.sort(key=lambda item: (-item[0], item[2]))
    return ranked


def decide_recommendation(
    branches: tuple[object, ...] | list[object],
    allowed_grades: tuple[str, ...] | list[str],
    *,
    rejected_all_blocked: bool = False,
    is_ood: bool = False,
    min_leading_score: float = 0.45,
    min_leading_margin: float = 0.08,
) -> RecommendationDecision:
    """Decide whether surviving compat-allowed grades are safe to recommend."""
    allowed = tuple(dict.fromkeys(allowed_grades))
    ranked = _rank_allowed_branches(branches, set(allowed))

    if not allowed:
        return RecommendationDecision(
            action=REJECT_ALL_BLOCKED,
            recommended_grade=None,
            allowed_count=0,
            evidence_score=None,
            runner_up_grade=None,
            runner_up_score=None,
            margin=None,
            reason_codes=("ALL_CANDIDATES_BLOCKED",) if rejected_all_blocked else ("NO_ALLOWED_GRADE",),
        )

    if is_ood:
        return RecommendationDecision(
            action=REJECT_OOD,
            recommended_grade=None,
            allowed_count=len(allowed),
            evidence_score=None,
            runner_up_grade=None,
            runner_up_score=None,
            margin=None,
            reason_codes=("OOD_REJECTED",),
        )

    if not ranked:
        # A grade survived the physical gate but no rewrite branch explains it:
        # it came from an unrelated or explicitly supplied logit, not the query.
        return RecommendationDecision(
            action=REJECT_SINGLE_WEAK if len(allowed) == 1 else REJECT_WEAK_EVIDENCE,
            recommended_grade=None,
            allowed_count=len(allowed),
            evidence_score=None,
            runner_up_grade=None,
            runner_up_score=None,
            margin=None,
            reason_codes=("NO_REWRITE_EVIDENCE",),
        )

    top_score, top_strong, top_grade = ranked[0]
    runner = ranked[1] if len(ranked) > 1 else None
    margin = round(top_score - runner[0], 6) if runner is not None else None

    reasons: list[str] = []
    if not top_strong:
        reasons.append("WEAK_EVIDENCE_RELATION")
    if top_score < min_leading_score:
        reasons.append("LOW_LEADING_SCORE")
    if margin is not None and margin < min_leading_margin:
        reasons.append("INSUFFICIENT_MARGIN")

    common = dict(
        allowed_count=len(allowed),
        evidence_score=round(top_score, 6),
        runner_up_grade=runner[2] if runner is not None else None,
        runner_up_score=round(runner[0], 6) if runner is not None else None,
        margin=margin,
    )

    if len(allowed) == 1:
        # A single surviving grade is only trustworthy when its evidence is
        # solid; otherwise the query merely had everything else blocked out.
        if not top_strong or top_score < min_leading_score:
            return RecommendationDecision(
                action=REJECT_SINGLE_WEAK,
                recommended_grade=None,
                reason_codes=tuple(reasons) or ("SINGLE_WEAK_CANDIDATE",),
                **common,
            )
        return RecommendationDecision(
            action=RECOMMEND,
            recommended_grade=top_grade,
            reason_codes=(),
            **common,
        )

    if not top_strong or top_score < min_leading_score:
        return RecommendationDecision(
            action=REJECT_WEAK_EVIDENCE,
            recommended_grade=None,
            reason_codes=tuple(reasons),
            **common,
        )

    if margin is not None and margin < min_leading_margin:
        return RecommendationDecision(
            action=REJECT_AMBIGUOUS,
            recommended_grade=None,
            reason_codes=tuple(reasons),
            **common,
        )

    return RecommendationDecision(
        action=RECOMMEND,
        recommended_grade=top_grade,
        reason_codes=(),
        **common,
    )
