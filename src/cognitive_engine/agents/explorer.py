"""Explorer Agent: proposes hints and candidates (NEVER reads DomainProfile / feedback)."""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path

from pydantic import BaseModel

from cognitive_engine.agents.base import AgentStage, ClientFactory
from cognitive_engine.core.budget import BudgetGuard
from cognitive_engine.core.config import Settings
from cognitive_engine.core.context import ContextAssembler
from cognitive_engine.core.errors import SchemaValidationError
from cognitive_engine.schemas.article import ArticleSummary
from cognitive_engine.schemas.common import CandidateStatus, ExplorationMode
from cognitive_engine.schemas.exploration import TopicCandidate
from cognitive_engine.schemas.knowledge import Concept
from cognitive_engine.schemas.workflow import (
    CandidateBatch,
    ExplorationHints,
    RawCandidateItem,
)
from cognitive_engine.selection.coverage import CoverageSnapshot
from cognitive_engine.selection.keywords import canonicalize_keywords
from cognitive_engine.selection.taxonomy import Taxonomy
from cognitive_engine.utils.ids import clean_slug, sha256_text
from cognitive_engine.utils.text import normalize_keyword
from cognitive_engine.utils.time import utc_now_iso

INSTRUCTION_HINTS = (
    "请基于给定的学科覆盖统计、探索模式赤字与近期文章摘要，提出下一批选题的探索方向建议。"
    "方向建议的 discipline_id 仅为切入点，angle 可涉及多门学科；"
    "只使用 discipline_coverage 中的 ID；不要重复近期文章标题或主题。"
)
INSTRUCTION_CANDIDATES = (
    "请提出多样化、机制清晰且适合写成长文的主题候选。严格使用受控 discipline_ids；"
    "根据核心机制完整标注 1~4 个一级学科及对应二级标签，区分实质解释和背景提及。"
    "独立选择探索模式，deepening、adjacent、frontier 均可单选或多选，"
    "仅 interdisciplinary 必须给至少 2 个 discipline_ids；slug_hint 用英文小写字母与连字符；"
    "keywords 给 3~8 个互不重复的中文或英文关键词；topic_description 不少于 30 字且聚焦机制问题。"
)


class ExplorerAgent(AgentStage):
    def __init__(
        self,
        settings: Settings,
        budget: BudgetGuard,
        *,
        taxonomy: Taxonomy,
        client_factory: ClientFactory | None = None,
        prompts_dir: str | Path | None = None,
        sleep=None,
    ) -> None:
        super().__init__(
            settings,
            budget,
            client_factory=client_factory,
            prompts_dir=prompts_dir,
            **({"sleep": sleep} if sleep is not None else {}),
        )
        self.taxonomy = taxonomy
        self.context = ContextAssembler(settings)

    def propose_exploration_hints(
        self,
        *,
        coverage: CoverageSnapshot,
        recent_articles: Sequence[ArticleSummary],
        anchor_concepts: Sequence[Concept] = (),
        target_count: int | None = None,
    ) -> ExplorationHints:
        ctx = self.context.explorer_context(
            coverage=coverage,
            taxonomy=self.taxonomy,
            recent_articles=recent_articles,
            anchor_concepts=anchor_concepts,
            target_count=target_count,
        )
        valid_modes = set(self.settings.selection.mode_targets)

        def _clean(hints: BaseModel) -> ExplorationHints:
            assert isinstance(hints, ExplorationHints)
            dirs = []
            seen: set[tuple[str, str]] = set()
            for d in hints.direction_suggestions:
                if not self.taxonomy.has_discipline(d.discipline_id):
                    continue
                key = (d.discipline_id, d.angle.strip())
                if key in seen:
                    continue
                seen.add(key)
                dirs.append(d.model_copy(update={"angle": d.angle.strip()}))
            modes = {k: v for k, v in hints.mode_hints.items() if k in valid_modes}
            return ExplorationHints(
                direction_suggestions=dirs[:12],
                mode_hints=modes,
                avoid_directions=hints.avoid_directions[:8],
            )

        return self.run_structured(
            "explorer_hints",
            "explorer",
            INSTRUCTION_HINTS,
            ExplorationHints,
            ctx,
            post_validator=_clean,
        )

    def _to_candidate(
        self,
        item: RawCandidateItem,
        *,
        run_id: str,
        coverage: CoverageSnapshot,
        now_iso: str,
    ) -> TopicCandidate | None:
        discipline_ids = list(dict.fromkeys(d.strip() for d in item.discipline_ids))
        sub_ids = list(dict.fromkeys(s.strip() for s in item.subdiscipline_ids))
        mode = item.exploration_mode
        try:
            self.taxonomy.validate_tags(discipline_ids, sub_ids, mode)
        except ValueError:
            return None
        keywords = canonicalize_keywords(item.keywords)
        if not (3 <= len(keywords) <= 8):
            return None

        # Code guardrail: "frontier" reserved for cold formal disciplines; buffer or
        # non-cold disciplines are demoted to adjacent.
        primary = discipline_ids[0]
        if (
            mode == ExplorationMode.FRONTIER
            and (
                self.taxonomy.accepts_unlisted_tags(primary)
                or coverage.long_term_shares.get(primary, 0.0)
                >= self.settings.selection.cold_discipline_threshold
            )
        ):
            mode = ExplorationMode.ADJACENT

        cand_id = "cand_" + sha256_text(f"{normalize_keyword(item.title)}|{run_id}|{primary}")[:12]
        slug = clean_slug(item.slug_hint) or clean_slug(item.title) or sha256_text(item.title)[:10]
        return TopicCandidate(
            candidate_id=cand_id,
            run_id=run_id,
            created_at=now_iso,
            title=item.title.strip(),
            topic_description=item.topic_description.strip(),
            discipline_ids=discipline_ids,
            subdiscipline_ids=sub_ids,
            primary_discipline_id=primary,
            keywords=keywords,
            slug_hint=slug,
            exploration_mode=mode,
            status=CandidateStatus.PROPOSED,
        )

    def generate_candidates(
        self,
        *,
        run_id: str,
        coverage: CoverageSnapshot,
        recent_articles: Sequence[ArticleSummary],
        anchor_concepts: Sequence[Concept] = (),
        hints: ExplorationHints | None = None,
        avoid_titles: Sequence[str] = (),
        allow_supplement: bool = True,
        target_count: int | None = None,
        min_valid_count: int | None = None,
    ) -> list[TopicCandidate]:
        """Generate validated candidates with <=3 calls initially (or 1 call on replan).

        Combined run ceiling for stage ``explorer_candidates`` is 4 in BudgetGuard.
        Raises SchemaValidationError if fewer than ``min_valid_count`` unique valid candidates
        are obtained.
        """
        target = target_count or self.settings.candidates.target_count
        min_valid = min_valid_count or self.settings.candidates.min_valid_count
        max_calls = 3 if allow_supplement else 1
        avoid_norms = {normalize_keyword(t) for t in avoid_titles if t.strip()}
        collected: dict[str, TopicCandidate] = {}
        now_iso = utc_now_iso()

        hints_text = (
            json.dumps(hints.model_dump(mode="json"), ensure_ascii=False, indent=2)
            if hints is not None
            else None
        )

        for call_idx in range(max_calls):
            existing_titles = list(
                dict.fromkeys([t for t in avoid_titles] + [c.title for c in collected.values()])
            )
            need = max(min_valid - len(collected), min(target, 20) if call_idx == 0 else min_valid)
            ctx = self.context.explorer_context(
                coverage=coverage,
                taxonomy=self.taxonomy,
                recent_articles=recent_articles,
                anchor_concepts=anchor_concepts,
                hints_text=hints_text,
                avoid_titles=existing_titles,
                target_count=max(need, min(target, 20)) if call_idx == 0 else max(min_valid, need),
            )
            # Hard contract: never repeat titles in context's avoid_titles list.
            seen_in_batch: set[str] = set()

            def _convert(
                batch: BaseModel, seen_in_batch: set[str] = seen_in_batch
            ) -> list[TopicCandidate]:
                assert isinstance(batch, CandidateBatch)
                out: list[TopicCandidate] = []
                for item in batch.candidates:
                    key = normalize_keyword(item.title)
                    if not key or key in seen_in_batch:
                        continue
                    tc = self._to_candidate(item, run_id=run_id, coverage=coverage, now_iso=now_iso)
                    if tc is None:
                        continue
                    seen_in_batch.add(key)
                    out.append(tc)
                if not out:
                    raise ValueError(
                        "none of the proposed candidates passed controlled tag validation"
                    )
                return out

            instruction = INSTRUCTION_CANDIDATES
            if call_idx > 0:
                instruction += (
                    f"（补充调用 {call_idx + 1}：上次有效候选不足，"
                    f"请换全新角度再提至少 {max(need, 2)} 个，"
                    "绝对不要与 avoid_titles 中已有标题重复。）"
                )
            batch_items = self.run_structured(
                "explorer_candidates",
                "explorer",
                instruction,
                CandidateBatch,
                ctx,
                post_validator=_convert,
            )
            for tc in batch_items:
                key = normalize_keyword(tc.title)
                if key in avoid_norms or key in collected:
                    continue
                collected[key] = tc
            if len(collected) >= min_valid:
                break

        result = list(collected.values())
        if len(result) < min_valid:
            raise SchemaValidationError(
                f"Explorer produced {len(result)} valid unique candidates, "
                f"fewer than min_valid_count={min_valid}"
            )
        return result[: max(target, min_valid)]
