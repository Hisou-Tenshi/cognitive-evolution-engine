"""Single source of truth for the deterministic topic selection scoring formula.

Formula (v1.1, selection/scoring.py):
  S(c) = w_long*U_long + w_recent*U_recent + w_know*V_know + w_inter*V_inter
       + w_nov*(nov_beta*N_llm + (1 - nov_beta)*N_det) + w_mode*B_mode

All weights come from Settings (validated non-negative, sum = 1). Every term is in [0, 1],
so S(c) is guaranteed in [0, 1]. User feedback / DomainProfile NEVER enters this module.
"""

from __future__ import annotations

from collections.abc import Mapping

from pydantic import Field

from cognitive_engine.core.config import MODE_KEYS, SelectionSettings
from cognitive_engine.schemas.base import StrictModel
from cognitive_engine.schemas.exploration import TopicCandidate
from cognitive_engine.selection.coverage import CoverageSnapshot
from cognitive_engine.selection.keywords import keyword_jaccard


def clip01(value: float) -> float:
    return 0.0 if value < 0.0 else (1.0 if value > 1.0 else value)


def _check_unit_interval(value: float, label: str) -> float:
    v = float(value)
    if not (0.0 <= v <= 1.0):
        raise ValueError(f"{label} must be within [0, 1], got {v}")
    return v


def mode_deficit(
    mode_shares: Mapping[str, float] | None,
    mode_targets: Mapping[str, float],
) -> dict[str, float]:
    """D_mode(m) = clip(0.5 + 2*(T_m - P_mode(m)), 0, 1); cold start uses P_m = T_m (D=0.5)."""
    has_history = bool(mode_shares) and sum(mode_shares.values()) > 0.0
    result: dict[str, float] = {}
    for m in MODE_KEYS:
        t_m = float(mode_targets[m])
        p_m = float(mode_shares.get(m, 0.0)) if (mode_shares and has_history) else t_m
        result[m] = clip01(0.5 + 2.0 * (t_m - p_m))
    return result


def discipline_undercoverage(share: float, target_share: float) -> float:
    """Map relative target deviation to [0, 1].

    - target_share <= 0    -> 0.0 (discipline carries no target weight and gets no credit)
    - share == 0           -> 1.0 (uncovered weighted discipline gets maximum positive credit)
    - share == target      -> 0.5 (neutral at target share)
    - share == 1.5 * target -> 0.25 (50% over-covered discipline is penalized below neutral)
    - share >= 2.0 * target -> 0.0
    """
    if float(target_share) <= 0.0:
        return 0.0
    target = float(target_share)
    rel_deficit = (target - float(share)) / target
    clamped_rel = max(-1.0, min(1.0, rel_deficit))
    return clip01((1.0 + clamped_rel) / 2.0)


def candidate_undercoverage(
    discipline_ids: list[str],
    primary_discipline_id: str,
    shares: Mapping[str, float],
    target_shares: Mapping[str, float],
) -> float:
    """0.7 * mean(U_d over candidate disciplines) + 0.3 * U_primary."""
    if not discipline_ids:
        raise ValueError("discipline_ids cannot be empty")
    per_d = [
        discipline_undercoverage(shares.get(d, 0.0), target_shares.get(d, 0.0))
        for d in discipline_ids
    ]
    u_primary = discipline_undercoverage(
        shares.get(primary_discipline_id, 0.0),
        target_shares.get(primary_discipline_id, 0.0),
    )
    return clip01(0.7 * (sum(per_d) / len(per_d)) + 0.3 * u_primary)


def deterministic_novelty(
    semantic_max_similarity: float,
    keyword_jaccard_max: float,
    domain_mean_share: float,
    alpha: Mapping[str, float],
) -> float:
    """N_det = clip(1 - (alpha_sem*S_sem + alpha_kw*J_kw + alpha_dom*S_dom), 0, 1)."""
    s_sem = clip01(semantic_max_similarity)
    j_kw = clip01(keyword_jaccard_max)
    s_dom = clip01(domain_mean_share)
    similarity_term = alpha["sem"] * s_sem + alpha["kw"] * j_kw + alpha["dom"] * s_dom
    return clip01(1.0 - similarity_term)


class ScoreBreakdown(StrictModel):
    u_long: float = Field(ge=0.0, le=1.0)
    u_recent: float = Field(ge=0.0, le=1.0)
    v_know: float = Field(ge=0.0, le=1.0)
    v_inter: float = Field(ge=0.0, le=1.0)
    n_llm: float = Field(ge=0.0, le=1.0)
    n_det: float = Field(ge=0.0, le=1.0)
    novelty_combined: float = Field(ge=0.0, le=1.0)
    s_dom: float = Field(ge=0.0, le=1.0)
    j_kw: float = Field(ge=0.0, le=1.0)
    semantic_max: float = Field(ge=0.0, le=1.0)
    b_mode: float = Field(ge=0.0, le=1.0)
    score: float = Field(ge=0.0, le=1.0)


def compute_candidate_score(
    *,
    u_long: float,
    u_recent: float,
    knowledge_value: float,
    interdisciplinary_value: float,
    novelty_llm: float,
    n_det: float,
    mode_bonus: float,
    s_dom: float,
    j_kw: float,
    semantic_max: float,
    weights: Mapping[str, float],
    nov_beta: float,
) -> ScoreBreakdown:
    """Pure weighted sum combining code-computed coverage and LLM-proposed [0, 1] values."""
    required_w = ("w_long", "w_recent", "w_know", "w_inter", "w_nov", "w_mode")
    if any(w not in weights for w in required_w):
        raise ValueError(f"weights must contain {required_w}")
    w_values = [float(weights[k]) for k in required_w]
    if any(w < 0.0 for w in w_values) or abs(sum(w_values) - 1.0) > 1e-6:
        raise ValueError("selection weights must be non-negative and sum to 1.0")
    if not (0.0 <= nov_beta <= 1.0):
        raise ValueError("nov_beta must be in [0, 1]")

    u_long = _check_unit_interval(u_long, "u_long")
    u_recent = _check_unit_interval(u_recent, "u_recent")
    v_know = _check_unit_interval(knowledge_value, "knowledge_value")
    v_inter = _check_unit_interval(interdisciplinary_value, "interdisciplinary_value")
    n_llm = _check_unit_interval(novelty_llm, "novelty_llm")
    n_det_v = _check_unit_interval(n_det, "n_det")
    b_mode = _check_unit_interval(mode_bonus, "mode_bonus")

    nov_combined = nov_beta * n_llm + (1.0 - nov_beta) * n_det_v
    score = (
        weights["w_long"] * u_long
        + weights["w_recent"] * u_recent
        + weights["w_know"] * v_know
        + weights["w_inter"] * v_inter
        + weights["w_nov"] * nov_combined
        + weights["w_mode"] * b_mode
    )
    return ScoreBreakdown(
        u_long=u_long,
        u_recent=u_recent,
        v_know=v_know,
        v_inter=v_inter,
        n_llm=n_llm,
        n_det=n_det_v,
        novelty_combined=clip01(nov_combined),
        s_dom=_check_unit_interval(s_dom, "s_dom"),
        j_kw=_check_unit_interval(j_kw, "j_kw"),
        semantic_max=_check_unit_interval(semantic_max, "semantic_max"),
        b_mode=b_mode,
        score=round(clip01(score), 12),
    )


def score_candidate(
    candidate: TopicCandidate,
    coverage: CoverageSnapshot,
    target_shares: Mapping[str, float],
    *,
    semantic_max_similarity: float = 0.0,
    settings: SelectionSettings,
) -> ScoreBreakdown:
    """Score a candidate from public coverage + LLM value scores (never user profile)."""
    if candidate.llm_scores is None:
        raise ValueError(f"Candidate {candidate.candidate_id} is missing llm_scores")
    u_long = candidate_undercoverage(
        candidate.discipline_ids,
        candidate.primary_discipline_id,
        coverage.long_term_shares,
        target_shares,
    )
    u_recent = candidate_undercoverage(
        candidate.discipline_ids,
        candidate.primary_discipline_id,
        coverage.recent_shares,
        target_shares,
    )
    j_kw = max(
        (keyword_jaccard(candidate.keywords, kws) for kws in coverage.article_keyword_sets),
        default=0.0,
    )
    s_dom = sum(coverage.long_term_shares.get(d, 0.0) for d in candidate.discipline_ids) / len(
        candidate.discipline_ids
    )
    n_det = deterministic_novelty(semantic_max_similarity, j_kw, s_dom, settings.det_novelty_alpha)
    m_shares = coverage.mode_shares if coverage.total_articles > 0 else None
    b_mode = mode_deficit(m_shares, settings.mode_targets).get(
        candidate.exploration_mode.value, 0.5
    )
    return compute_candidate_score(
        u_long=u_long,
        u_recent=u_recent,
        knowledge_value=candidate.llm_scores.knowledge_value,
        interdisciplinary_value=candidate.llm_scores.interdisciplinary_value,
        novelty_llm=candidate.llm_scores.novelty_value,
        n_det=n_det,
        mode_bonus=b_mode,
        s_dom=s_dom,
        j_kw=j_kw,
        semantic_max=max(0.0, min(1.0, semantic_max_similarity)),
        weights=settings.weights,
        nov_beta=settings.nov_beta,
    )
