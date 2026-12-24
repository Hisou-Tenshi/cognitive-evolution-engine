from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError
from tests.factories import make_article, make_concept, make_draft_question

from cognitive_engine.core.config import load_settings
from cognitive_engine.knowledge.apply import apply_knowledge_delta, merge_keyword_into
from cognitive_engine.knowledge.graph import (
    prerequisite_closure,
    related_subgraph,
    relation_from_proposal,
)
from cognitive_engine.knowledge.question_plan import (
    finalize_draft_question,
    generate_question_plan,
)
from cognitive_engine.knowledge.store import KnowledgeStore
from cognitive_engine.schemas.common import (
    AbilityDimension,
    ProposalRelationType,
    QuestionType,
    RelationType,
)
from cognitive_engine.schemas.knowledge import (
    Concept,
    ConceptMapping,
    ConceptRegistry,
    ConceptRelation,
    Keyword,
    KeywordRegistry,
    KnowledgeDelta,
    NewConceptProposal,
    RelationProposal,
    TheoryProposal,
    TheoryRegistry,
    make_concept_id,
    make_keyword_id,
)


def test_question_plan_determinism_coverage_and_ranges() -> None:
    ass = load_settings(config_dir=None, environ={}).assessment
    for n in range(4, 9):
        plan1 = generate_question_plan("run-seed-1", ass, count=n)
        plan2 = generate_question_plan("run-seed-1", ass, count=n)
        assert plan1 == plan2
        assert len(plan1) == n
        assert [p.question_id for p in plan1] == [f"q{i}" for i in range(1, n + 1)]
        dims = {p.dimension for p in plan1}
        assert dims == {
            AbilityDimension.CONCEPT,
            AbilityDimension.MECHANISM,
            AbilityDimension.TRANSFER,
        }

    # Seeded mixed mode is both reproducible and guaranteed to exercise both
    # interaction patterns; real published articles always include both.
    for n in range(4, 9):
        for seed in range(20):
            plan = generate_question_plan("seed", ass, seed=seed, count=n)
            types = {p.question_type for p in plan}
            assert types == {QuestionType.SINGLE_CHOICE, QuestionType.MULTIPLE_CHOICE}

    plans = {
        tuple((p.question_type, p.dimension) for p in generate_question_plan("seed", ass, seed=s))
        for s in range(20)
    }
    assert len(plans) > 1

    with pytest.raises(ValueError, match="outside configured"):
        generate_question_plan("x", ass, count=9)
    with pytest.raises(ValueError, match="outside configured"):
        generate_question_plan("x", ass, count=3)

    ass_multi = ass.model_copy(update={"multiple_choice_probability": 1.0})
    assert all(
        p.question_type == QuestionType.MULTIPLE_CHOICE
        for p in generate_question_plan("x", ass_multi, count=6)
    )
    ass_single = ass.model_copy(update={"multiple_choice_probability": 0.0})
    assert all(
        p.question_type == QuestionType.SINGLE_CHOICE
        for p in generate_question_plan("x", ass_single, count=6)
    )


def test_finalize_draft_question_normalizes_shuffles_and_gates() -> None:
    ass = load_settings(config_dir=None, environ={}).assessment
    plan = generate_question_plan("run-seed-plan", ass, count=6)
    q0 = plan[0]
    draft = make_draft_question(q0.question_id, q0.question_type, q0.dimension)
    q = finalize_draft_question(draft, q0, article_id="20261224-test", objective_count=3)
    q_repeat = finalize_draft_question(draft, q0, article_id="20261224-test", objective_count=3)
    assert q == q_repeat
    assert {o.option_id for o in q.options} == {"o1", "o2", "o3", "o4"}

    correct_texts = sorted(o.text for o in q.options if o.option_id in q.correct_option_ids)
    original_correct_texts = sorted(
        o.text for o in draft.options if o.option_id in draft.correct_option_ids
    )
    assert correct_texts == original_correct_texts

    other_type = (
        QuestionType.MULTIPLE_CHOICE
        if q0.question_type == QuestionType.SINGLE_CHOICE
        else QuestionType.SINGLE_CHOICE
    )
    bad_draft = draft.model_copy(update={"question_type": other_type})
    with pytest.raises(ValueError, match="question_type"):
        finalize_draft_question(bad_draft, q0, article_id="20261224-test", objective_count=3)

    multi_item = next(p for p in plan if p.question_type == QuestionType.MULTIPLE_CHOICE)
    md = make_draft_question(multi_item.question_id, multi_item.question_type, multi_item.dimension)
    all_correct = md.model_copy(update={"correct_option_ids": [o.option_id for o in md.options]})
    with pytest.raises(ValidationError):
        finalize_draft_question(all_correct, multi_item, article_id="a", objective_count=3)


def _concept(name: str, prereq_names: list[str] | None = None) -> Concept:
    canon = name.lower()
    cid = make_concept_id(canon)
    rels = [
        ConceptRelation(
            target_concept_id=make_concept_id(p.lower()),
            relation_type=RelationType.REQUIRES_PREREQUISITE,
            created_at="2026-12-24T05:00:00Z",
        )
        for p in (prereq_names or [])
    ]
    return Concept(
        concept_id=cid,
        name=name,
        canonical_name=canon,
        aliases=[],
        description=f"关于 {name} 的完整概念描述，长度超过三十个字以便通过模型约束检查。",
        discipline_ids=["math_natural_sciences"],
        relations=rels,
        first_seen_at="2026-12-24T05:00:00Z",
        updated_at="2026-12-24T05:00:00Z",
    )


def test_prerequisite_direction_closure_and_cycle_guard() -> None:
    c_a = _concept("A", ["b"])
    c_b = _concept("B", ["c"])
    c_c = _concept("C")
    reg = ConceptRegistry(
        updated_at="2026-12-24T05:00:00Z",
        concepts={c.concept_id: c for c in (c_a, c_b, c_c)},
    )
    closure = prerequisite_closure(reg, c_a.concept_id)
    assert closure == {c_b.concept_id: 1, c_c.concept_id: 2}
    sub = related_subgraph(reg, [c_a.concept_id], max_nodes=10)
    assert len(sub) == 3

    cyclic = reg.model_dump(mode="json")
    cyclic["concepts"][c_c.concept_id]["relations"].append(
        {
            "target_concept_id": c_a.concept_id,
            "relation_type": "requires_prerequisite",
            "note": "",
            "source_article_id": None,
            "created_at": "2026-12-24T05:00:00Z",
        }
    )
    with pytest.raises(ValidationError, match="cycle"):
        ConceptRegistry.model_validate(cyclic)

    rp = RelationProposal(
        subject_concept_name="微积分",
        relation_type=ProposalRelationType.PREREQUISITE_OF,
        object_concept_name="统计力学",
    )
    holder, target, rtype = relation_from_proposal(rp)
    assert (holder, target, rtype) == ("统计力学", "微积分", RelationType.REQUIRES_PREREQUISITE)


def _sample_delta() -> KnowledgeDelta:
    return KnowledgeDelta(
        covered_topic_statement="本文建立了信息熵与微观状态数之间的概率对数关系，并推导了玻尔兹曼熵公式。",
        new_concepts=[
            NewConceptProposal(
                name="信息熵",
                description="度量随机变量不确定性大小的对数函数，在统计物理中与系统微观状态数的自然对数成正比关系。",
                discipline_ids=["math_natural_sciences"],
                suggested_prerequisite_names=["对数"],
            ),
            NewConceptProposal(
                name="对数",
                description="幂运算的逆运算，用于把概率连乘的乘积结构转化为对数求和的可加结构，是信息论基础工具。",
                discipline_ids=["engineering_technology_information"],
            ),
        ],
        covered_theories=[
            TheoryProposal(
                name="玻尔兹曼熵公式",
                description="热力学熵等于玻尔兹曼常数乘以微观状态数的自然对数。",
                discipline_ids=["math_natural_sciences"],
                related_concept_names=["信息熵"],
            )
        ],
        new_relations=[
            RelationProposal(
                subject_concept_name="对数",
                relation_type=ProposalRelationType.PREREQUISITE_OF,
                object_concept_name="信息熵",
                rationale="熵定义依赖对数",
            ),
            RelationProposal(
                subject_concept_name="不存在概念XYZ",
                relation_type=ProposalRelationType.RELATED_TO,
                object_concept_name="信息熵",
                rationale="幻觉端点应被代码跳过",
            ),
        ],
        keyword_merges=[{"alias_keyword": "Shannon Entropy", "canonical_keyword": "香农熵"}],
        future_exploration_leads=["统计系综的等价性条件", "最大熵原理的推断视角"],
    )


def test_apply_knowledge_delta_atomicity_and_store(tmp_path: Path) -> None:
    article = make_article()
    empty_c = ConceptRegistry(updated_at="2026-12-24T05:00:00Z", concepts={})
    empty_t = TheoryRegistry(updated_at="2026-12-24T05:00:00Z", theories={})
    empty_k = KeywordRegistry(updated_at="2026-12-24T05:00:00Z", keywords={})
    delta = _sample_delta()

    nc, nt, nk, archive = apply_knowledge_delta(
        concepts=empty_c,
        theories=empty_t,
        keywords=empty_k,
        article=article,
        delta=delta,
        now_iso="2026-12-24T06:00:00Z",
    )
    for c in nc.concepts.values():
        for r in c.relations:
            assert r.target_concept_id in nc.concepts
    assert len(nt.theories) == 1

    ks = KnowledgeStore(tmp_path / "data")
    ks.save_all(nc, nt, nk, archive)
    assert ks.load_concepts() == nc
    assert ks.load_theories() == nt
    assert ks.load_keywords() == nk
    assert ks.load_delta_archive(article.article_id) == archive

    # Dangling mapping raises and leaves persisted files untouched.
    before = (ks.knowledge_dir / "concepts.json").read_bytes()
    bad_delta = delta.model_copy(
        update={
            "concept_mappings": [
                ConceptMapping(mentioned_name="幽灵概念", existing_concept_id="cpt_000000000000")
            ]
        }
    )
    with pytest.raises(ValueError, match="unknown existing_concept_id"):
        apply_knowledge_delta(
            concepts=ks.load_concepts(),
            theories=ks.load_theories(),
            keywords=ks.load_keywords(),
            article=article,
            delta=bad_delta,
        )
    assert (ks.knowledge_dir / "concepts.json").read_bytes() == before

    # Prerequisite cycle in delta rejected without mutating input registry.
    cycle_delta = delta.model_copy(
        update={
            "new_relations": [
                RelationProposal(
                    subject_concept_name="信息熵",
                    relation_type=ProposalRelationType.PREREQUISITE_OF,
                    object_concept_name="对数",
                ),
                RelationProposal(
                    subject_concept_name="对数",
                    relation_type=ProposalRelationType.PREREQUISITE_OF,
                    object_concept_name="信息熵",
                ),
            ]
        }
    )
    with pytest.raises(ValidationError, match="cycle"):
        apply_knowledge_delta(
            concepts=nc,
            theories=nt,
            keywords=nk,
            article=article,
            delta=cycle_delta,
        )
    assert ks.load_concepts() == nc


def test_merge_keyword_into_conflict_checks() -> None:
    r1 = KeywordRegistry(
        updated_at="2026-12-24T05:00:00Z",
        keywords={
            "信息熵": Keyword(
                keyword_id=make_keyword_id("信息熵"),
                canonical="信息熵",
                article_ids=["20261224-a"],
            ),
            "shannon entropy": Keyword(
                keyword_id=make_keyword_id("shannon entropy"),
                canonical="shannon entropy",
                article_ids=["20261224-b"],
            ),
        },
    )
    merged = merge_keyword_into(r1, "Shannon Entropy", "信息熵", now_iso="2026-12-24T07:00:00Z")
    assert "shannon entropy" not in merged.keywords
    assert "shannon entropy" in merged.keywords["信息熵"].aliases
    assert merged.keywords["信息熵"].article_ids == ["20261224-a", "20261224-b"]
    assert "shannon entropy" in r1.keywords  # original untouched


def test_delta_deepen_mapping_merge_and_attach_scores() -> None:
    from cognitive_engine.schemas.knowledge import DeepenedConcept
    from cognitive_engine.selection.policy import attach_scores
    from cognitive_engine.selection.scoring import ScoreBreakdown

    existing = make_concept("对数")
    c_reg = ConceptRegistry(
        updated_at="2026-12-24T05:00:00Z", concepts={existing.concept_id: existing}
    )
    article = make_article()
    delta = KnowledgeDelta(
        covered_topic_statement="本文系统梳理了对数运算与信息熵之间的数学关系，并给出严格的形式化定义与推导过程。",
        new_concepts=[
            NewConceptProposal(
                name="对数",
                description="对数运算的深入回顾与定义描述，长度充分满足三十个字符以上的模式约束要求。",
                discipline_ids=["engineering_technology_information"],
                aliases=["Logarithm"],
            ),
            NewConceptProposal(
                name="信息熵",
                description="信息熵的统计定义与微观状态计数之间的定量关系，长度充分满足三十字符约束。",
                discipline_ids=["math_natural_sciences"],
                suggested_prerequisite_names=["对数"],
            ),
        ],
        concept_mappings=[
            ConceptMapping(mentioned_name="对数运算", existing_concept_id=existing.concept_id)
        ],
        deepened_concepts=[
            DeepenedConcept(concept_id=existing.concept_id, note="补充自然对数换底公式推导")
        ],
        covered_theories=[
            TheoryProposal(
                name="玻尔兹曼熵公式",
                description="热力学熵等于玻尔兹曼常数乘以微观状态数的自然对数。",
                discipline_ids=["math_natural_sciences"],
                related_concept_names=["对数", "信息熵"],
            ),
            TheoryProposal(
                name="玻尔兹曼熵公式",
                description="热力学熵的统计力学表达式。",
                discipline_ids=["engineering_technology_information"],
                related_concept_names=["信息熵"],
            ),
        ],
        keyword_merges=[],
        future_exploration_leads=["交叉熵与相对熵", "最大熵原理"],
    )
    nc, nt, nk, archive = apply_knowledge_delta(
        concepts=c_reg,
        theories=TheoryRegistry(updated_at="2026-12-24T05:00:00Z", theories={}),
        keywords=KeywordRegistry(updated_at="2026-12-24T05:00:00Z", keywords={}),
        article=article,
        delta=delta,
        now_iso="2026-12-24T06:00:00Z",
    )
    log_c = nc.concepts[existing.concept_id]
    assert "对数运算" in log_c.aliases and "logarithm" in log_c.aliases
    assert len(log_c.deepening_notes) == 1
    assert len(nt.theories) == 1  # same canonical theory merged, not duplicated
    t_only = next(iter(nt.theories.values()))
    assert len(t_only.related_concept_ids) == 2
    assert set(archive.applied_concept_ids) >= {existing.concept_id}

    # Dangling deepened_concepts rejected atomically.
    bad_deep = delta.model_copy(
        update={
            "deepened_concepts": [
                DeepenedConcept(concept_id="cpt_ffffffffffff", note="不存在的概念深化笔记内容")
            ]
        }
    )
    with pytest.raises(ValueError, match="deepened_concepts"):
        apply_knowledge_delta(
            concepts=nc,
            theories=nt,
            keywords=nk,
            article=article,
            delta=bad_deep,
            now_iso="2026-12-24T07:00:00Z",
        )

    # attach_scores sets exploration_score and scoring_features without mutating originals.
    c1 = _candidate_for_policy("001")
    c2 = _candidate_for_policy("002")
    bd = ScoreBreakdown(
        u_long=0.5,
        u_recent=0.5,
        v_know=0.8,
        v_inter=0.6,
        n_llm=0.7,
        n_det=0.6,
        novelty_combined=0.66,
        s_dom=0.1,
        j_kw=0.2,
        semantic_max=0.3,
        b_mode=0.5,
        score=0.61,
    )
    out = attach_scores([c1, c2], {c1.candidate_id: bd})
    assert out[0].exploration_score == 0.61 and out[0].scoring_features["v_know"] == 0.8
    assert out[1].exploration_score is None
    assert c1.exploration_score is None


def _candidate_for_policy(cid_hex: str):
    from cognitive_engine.schemas.exploration import TopicCandidate

    return TopicCandidate(
        candidate_id=f"cand_{cid_hex.zfill(12)[:12]}",
        run_id="20261224T053000Z-abc123",
        created_at="2026-12-24T05:30:00Z",
        title="测试候选主题",
        topic_description="这是一个用于测试分数绑定策略的候选主题描述文本，长度满足三十个字符约束。",
        discipline_ids=["math_natural_sciences"],
        primary_discipline_id="math_natural_sciences",
        keywords=["熵", "概率", "统计"],
        slug_hint="policy-test",
        exploration_mode="deepening",
    )
