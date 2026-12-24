"""Deterministic test fixtures for Phase 3 Article, Concept, Question and Candidate objects."""

from __future__ import annotations

from cognitive_engine.schemas.article import (
    Article,
    DraftOption,
    DraftQuestion,
    Option,
    Question,
    Source,
    Topic,
)
from cognitive_engine.schemas.common import (
    AbilityDimension,
    AccessLevel,
    ConfidenceBand,
    CredibilityTier,
    ExplorationMode,
    PublishedDedupCategory,
    QuestionType,
    SourceCategory,
    SourceKind,
)
from cognitive_engine.schemas.difficulty import TeachingDimensions, TeachingSpec, ZPDReport
from cognitive_engine.schemas.knowledge import Concept, make_concept_id
from cognitive_engine.utils.ids import make_source_id, sha256_text


def make_source(
    idx: int = 1,
    *,
    category: SourceCategory = SourceCategory.FOUNDATIONAL,
    doi: str | None = None,
    url_reachable: bool = True,
) -> Source:
    url = f"https://example.edu/source-{idx}"
    sid = make_source_id(url, doi)
    return Source(
        source_id=sid,
        title=f"权威测试来源 {idx}",
        url=url,
        doi=doi,
        authors=["测试作者"],
        published_year=2024,
        container_title=None,
        source_category=category,
        source_kind=(
            SourceKind.TEXTBOOK_COURSE
            if category == SourceCategory.FOUNDATIONAL
            else SourceKind.JOURNAL_PAPER
        ),
        access_level=AccessLevel.FULLTEXT,
        verified_doi=doi is not None,
        url_reachable=url_reachable,
        http_status=200,
        credibility_tier=CredibilityTier.HIGH,
        used_for="支撑核心原理与案例事实",
        retrieved_at="2026-12-24T05:00:00Z",
    )


def make_option(
    oid: str, text: str, *, correct: bool = False, misconception: str | None = None
) -> Option:
    return Option(
        option_id=oid,
        text=text,
        note=f"选项 {text} 的出题阶段预生成详细解析说明（为什么对/错）",
        misconception=None if correct else (misconception or f"常见误区：误以为{text[:4]}就是全部"),
    )


def make_question(
    qid: str = "q1",
    *,
    qtype: QuestionType = QuestionType.SINGLE_CHOICE,
    dim: AbilityDimension = AbilityDimension.CONCEPT,
    correct_ids: list[str] | None = None,
) -> Question:
    if qtype == QuestionType.SINGLE_CHOICE:
        cids = correct_ids or ["o2"]
        opts = [
            make_option("o1", f"{qid}-甲选项表述", correct="o1" in cids),
            make_option("o2", f"{qid}-乙选项表述", correct="o2" in cids),
            make_option("o3", f"{qid}-丙选项表述", correct="o3" in cids),
            make_option("o4", f"{qid}-丁选项表述", correct="o4" in cids),
        ]
    else:
        cids = correct_ids or ["o1", "o3"]
        opts = [
            make_option("o1", f"{qid}-甲选项表述", correct="o1" in cids),
            make_option("o2", f"{qid}-乙选项表述", correct="o2" in cids),
            make_option("o3", f"{qid}-丙选项表述", correct="o3" in cids),
            make_option("o4", f"{qid}-丁选项表述", correct="o4" in cids),
        ]
    return Question(
        question_id=qid,
        question_type=qtype,
        dimension=dim,
        question=f"{qid}：以下关于核心原理的表述中，哪一项或哪些是正确的？",
        options=opts,
        correct_option_ids=list(cids),
        explanation=f"{qid} 对应的整题核心原理总结解析：区分表面现象与底层因果机制之间的关系。",
        objective_index=0,
    )


def make_draft_question(
    qid: str, qtype: QuestionType, dim: AbilityDimension, objective_index: int = 0
) -> DraftQuestion:
    if qtype == QuestionType.SINGLE_CHOICE:
        cids = ["c1"]
        opts = [
            DraftOption(
                option_id="c1",
                text=f"{qid} 正确机制选项甲",
                note="这是正确选项，因为它直接抓住了因果机制的核心环节",
                misconception=None,
            ),
            DraftOption(
                option_id="c2",
                text=f"{qid} 干扰项乙",
                note="错在把相关关系当成了因果关系",
                misconception="把相关关系当作因果关系",
            ),
            DraftOption(
                option_id="c3",
                text=f"{qid} 干扰项丙",
                note="错在忽略了边界条件",
                misconception="忽略边界条件的绝对化推断",
            ),
            DraftOption(
                option_id="c4",
                text=f"{qid} 干扰项丁",
                note="错在偷换了概念尺度",
                misconception="偷换宏观与微观尺度概念",
            ),
        ]
    else:
        cids = ["c1", "c2"]
        opts = [
            DraftOption(
                option_id="c1",
                text=f"{qid} 正确机制选项甲",
                note="正确项一，符合基本机制推导",
                misconception=None,
            ),
            DraftOption(
                option_id="c2",
                text=f"{qid} 正确机制选项乙",
                note="正确项二，与甲共同构成完整机制",
                misconception=None,
            ),
            DraftOption(
                option_id="c3",
                text=f"{qid} 干扰项丙",
                note="干扰项，只在特定条件下成立",
                misconception="把特例条件外推到一般情形",
            ),
            DraftOption(
                option_id="c4",
                text=f"{qid} 干扰项丁",
                note="干扰项，方向因果相反",
                misconception="颠倒原因与结果的方向",
            ),
        ]
    return DraftQuestion(
        question_id=qid,
        question_type=qtype,
        dimension=dim,
        question=f"{qid}：根据文章讲解的原理，下列哪些表述准确描述了其内在机制？",
        options=opts,
        correct_option_ids=cids,
        explanation="该题综合考察文章第三部分的因果机制链条与适用边界条件，需要区分表象与本质。",
        objective_index=objective_index,
    )


def make_teaching_spec() -> TeachingSpec:
    return TeachingSpec(
        concept_intro_rate=2,
        prereq_explanation_depth=3,
        derivation_depth=2,
        formalism_level=2,
        case_complexity=2,
        interdisciplinary_extension_depth=2,
        prerequisites_to_bridge=[],
        intuition_anchors=["日常测量直觉"],
        misconceptions_to_preempt=["把相关关系当作因果"],
        max_new_concepts=5,
        profile_confidence_band=ConfidenceBand.LOW,
        plain_language_emphasis=False,
    )


def make_zpd_report() -> ZPDReport:
    return ZPDReport(
        in_zpd=True,
        rationale="基于最近发展区的测试评估：现有直觉锚点足以桥接该主题核心机制",
        prerequisites_mastered=["基础逻辑"],
        prerequisites_to_bridge=[],
        intuition_anchors=["用地图比例尺理解尺度缩放"],
        scaffold_suggestions=["先给生活案例再给形式定义"],
        new_concept_budget=5,
        teaching_dimensions=TeachingDimensions(
            concept_intro_rate=5,
            prereq_explanation_depth=3,
            derivation_depth=4,
            formalism_level=5,
            case_complexity=3,
            interdisciplinary_extension_depth=3,
        ),
    )


def make_concept(name: str, idx: int = 0, *, desc_suffix: str = "") -> Concept:
    canon = name.lower().strip()
    cid = make_concept_id(canon)
    desc = (
        f"概念 {name} 的结构化定义与核心机制说明，用于语义向量检索与先修关系锚定测试。{desc_suffix}"
    )
    # Ensure >= 30 chars and deterministic unique description if requested.
    desc = f"{desc}（补充说明编号 {idx}）" if desc_suffix else desc
    return Concept(
        concept_id=cid,
        name=name,
        canonical_name=canon,
        aliases=[],
        description=desc,
        discipline_ids=["math_natural_sciences"],
        article_ids=["20261224-test-topic"],
        relations=[],
        first_seen_at="2026-12-24T05:00:00Z",
        updated_at="2026-12-24T05:00:00Z",
    )


def make_article(
    *,
    article_id: str = "20261224-entropy-test",
    publish_date: str = "2026-12-24",
    title: str = "信息熵为什么不是混乱度",
    slug: str = "entropy-test",
    discipline_ids: list[str] | None = None,
    discipline_weights: dict[str, float] | None = None,
    subdiscipline_ids: list[str] | None = None,
    keywords: list[str] | None = None,
    exploration_mode: ExplorationMode = ExplorationMode.DEEPENING,
    questions: list[Question] | None = None,
    summary_suffix: str = "",
) -> Article:
    d_ids = discipline_ids or ["math_natural_sciences"]
    w = discipline_weights or {d: 1.0 / len(d_ids) for d in d_ids}
    # Make exact sum = 1 for default equal weights.
    if discipline_weights is None and len(d_ids) > 1:
        vals = [round(1.0 / len(d_ids), 12) for d in d_ids[:-1]]
        w = dict(zip(d_ids[:-1], vals, strict=True))
        w[d_ids[-1]] = round(1.0 - sum(vals), 12)

    s1 = make_source(1, category=SourceCategory.FOUNDATIONAL)
    s2 = make_source(2, category=SourceCategory.EVIDENCE, doi="10.1000/test.2024.001")
    summary = (
        f"本文围绕信息熵的统计力学含义展开解释，说明香农信息论中的熵与日常混乱度直觉之间的差异，"
        f"并结合微观状态计数推导热力学熵的对应关系。{summary_suffix}补充说明文字确保长度达标。"
    )
    # Guarantee summary length 80..400.
    while len(summary) < 90:
        summary += "补充说明文字确保长度达标。"
    summary = summary[:380]

    body = (
        f"## 问题引入\n我们从日常直觉出发讨论熵的概念边界。{s1.source_id}\n\n"
        f"核心原理推导引用权威教材来源[^{s1.source_id}]，实验证据引用论文来源[^{s2.source_id}]。\n\n"
    )
    # Real published articles must pass the writer hard gate (>= 2200 chars by default);
    # keep the factory article realistic so publication/site gates exercise the same data shape.
    while len(body) < 2300:
        body += (
            "通过具体可验证的微观机制解释因果链条，区分相关关系与因果关系，"
            "并说明模型适用的边界条件与实验证据。\n"
        )

    qs = questions or [
        make_question("q1", qtype=QuestionType.SINGLE_CHOICE, dim=AbilityDimension.CONCEPT),
        make_question("q2", qtype=QuestionType.MULTIPLE_CHOICE, dim=AbilityDimension.MECHANISM),
        make_question("q3", qtype=QuestionType.SINGLE_CHOICE, dim=AbilityDimension.TRANSFER),
        make_question("q4", qtype=QuestionType.SINGLE_CHOICE, dim=AbilityDimension.CONCEPT),
        make_question("q5", qtype=QuestionType.MULTIPLE_CHOICE, dim=AbilityDimension.MECHANISM),
        make_question("q6", qtype=QuestionType.SINGLE_CHOICE, dim=AbilityDimension.TRANSFER),
    ]

    topic_id = f"cand_{sha256_text(article_id)[:12]}"
    primary = d_ids[0]
    return Article(
        article_id=article_id,
        title=title,
        slug=slug,
        summary=summary,
        published_at=f"{publish_date}T06:00:00Z",
        publish_date=publish_date,
        body_markdown=body,
        topic=Topic(
            topic_id=topic_id,
            title=title,
            topic_description="深入解释信息熵、微观状态数与统计概率分布之间的定量关系及其适用边界条件",
            exploration_mode=exploration_mode,
            primary_discipline_id=primary,
            origin_candidate_id=topic_id,
            selected_run_id="20261224T053000Z-abc123",
            selection_score=0.72,
            dedup_category=PublishedDedupCategory.BRAND_NEW,
            dedup_angle="从统计定义出发澄清日常直觉误区",
        ),
        discipline_ids=d_ids,
        subdiscipline_ids=subdiscipline_ids or [],
        discipline_weights=w,
        keywords=keywords or ["信息熵", "统计力学", "香农熵"],
        concept_ids=[make_concept_id("信息熵")],
        theory_ids=[],
        exploration_mode=exploration_mode,
        sources=[s1, s2],
        foundational_source_ids=[s1.source_id],
        evidence_source_ids=[s2.source_id],
        questions=qs,
        teaching_spec=make_teaching_spec(),
        learning_objectives=["理解熵的统计定义", "区分微观状态与宏观表现", "迁移应用到概率推断"],
        html_path=f"articles/{article_id}/index.html",
        url_path=f"/articles/{article_id}/",
        run_id="20261224T053000Z-abc123",
    )
