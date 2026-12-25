"""Regression tests for Reviewer's ban on defensive wording and defensive review requests."""

from __future__ import annotations

from pathlib import Path

from tests.workflow_helpers import (
    make_dossier,
    make_draft,
    make_learning_plan,
    make_review_report,
    make_teaching_spec,
)

from cognitive_engine.agents.reviewer import INSTRUCTION_REVIEW, ReviewerAgent
from cognitive_engine.core.budget import BudgetGuard, BudgetLimits
from cognitive_engine.core.config import Settings
from cognitive_engine.knowledge.question_plan import generate_question_plan
from cognitive_engine.providers.mock import ScriptedMockLLM


def test_reviewer_prompt_has_explicit_no_defensive_hard_constraint(repo_root: Path) -> None:
    reviewer = (repo_root / "config" / "prompts" / "reviewer.md").read_text(encoding="utf-8")
    assert "## 严禁防御性措辞与防御性审稿" in reviewer
    assert "**你自己的输出严禁任何防御性措辞**" in reviewer
    assert "**严禁提出任何要求增加防御性表达的审稿意见**" in reviewer
    assert "**不模拟假想审稿人挑刺**" in reviewer
    assert "限定语多 ≠ 更严谨" in reviewer
    # Concrete defensive patterns defined so the model cannot equate them with rigor.
    for pattern in (
        "这并不意味着",
        "不能排除其他因素",
        "仍需更多研究验证",
        "可能、或许、一定程度上",
    ):
        assert pattern in reviewer
    # Own output fields covered, not just writer suggestions.
    for field in ("`summary`", "`description`", "`suggestion`", "`questions_alignment.comment`"):
        assert field in reviewer


def test_reviewer_prompt_legacy_defensive_triggers_removed(repo_root: Path) -> None:
    reviewer = (repo_root / "config" / "prompts" / "reviewer.md").read_text(encoding="utf-8")
    for legacy_trigger in (
        "机制被讲歪、边界缺失",
        "也没有把“可能”说成“就是”",
        "说明了机制/结论的适用边界或前提条件；",
        "以及是否交代了证据边界",
        "且不会暗示未证实机制的范围才可作为讲解要求",
    ):
        assert legacy_trigger not in reviewer
    assert "`boundary_conditions_included`：默认判 `true`" in reviewer
    assert "证据支持的判断就该直接说透" in reviewer


def test_reviewer_instruction_and_assembled_system_prompt(
    settings: Settings, repo_root: Path
) -> None:
    assert "严禁任何防御性措辞" in INSTRUCTION_REVIEW
    assert "严禁提出任何要求正文增加防御性表达的建议" in INSTRUCTION_REVIEW

    question_plan = generate_question_plan("no-defensive-test", settings.assessment, count=6)
    source_ids = ["src_000000000001", "src_000000000002"]
    dossier = make_dossier(source_ids)
    draft = make_draft(question_plan, source_ids)
    qids = [q.question_id for q in question_plan]
    report = make_review_report("pass", qids)
    allowed_sources = [
        {
            "source_id": sid,
            "title": f"Source {sid}",
            "url": f"https://example.org/{sid}",
            "doi": None,
            "source_category": "foundational",
            "source_kind": "paper",
            "access_level": "open",
            "published_year": 2020,
            "excerpt": "verified excerpt",
        }
        for sid in source_ids
    ]
    mock = ScriptedMockLLM([report])
    budget = BudgetGuard(BudgetLimits.from_settings(settings))
    agent = ReviewerAgent(
        settings,
        budget,
        client_factory=lambda cfg, stage_key: mock,
        prompts_dir=repo_root / "config" / "prompts",
    )
    result = agent.review(
        draft,
        learning_plan=make_learning_plan(),
        teaching_spec=make_teaching_spec(),
        question_plan=question_plan,
        dossier=dossier,
        allowed_sources=allowed_sources,
        review_round=1,
        max_review_rounds=3,
    )
    assert result.verdict == "pass"
    assert len(mock.calls) == 1
    system_content = mock.calls[0].messages[0]["content"]
    assert "## 严禁防御性措辞与防御性审稿" in system_content
    assert "严禁任何防御性措辞" in system_content
    assert "本次是第1/3次审稿" in system_content
    assert "一次都不用、直接定稿也完全可以" in system_content
