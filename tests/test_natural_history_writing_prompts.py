"""Regression checks for the natural-history (not literature-review) writing direction."""

from __future__ import annotations

from pathlib import Path

from cognitive_engine.agents.planner import INSTRUCTION_LEARNING_PLAN
from cognitive_engine.agents.writer import (
    INSTRUCTION_RECALIBRATE_PLAN,
    INSTRUCTION_REVISE,
    INSTRUCTION_WRITE,
)

PROMPT_FILES = (
    "explorer.md",
    "planner.md",
    "zpd_assessor.md",
    "researcher.md",
    "writer.md",
    "reviewer.md",
    "knowledge_updater.md",
)


def test_all_agent_prompts_share_natural_history_goal(repo_root: Path) -> None:
    for filename in PROMPT_FILES:
        text = (repo_root / "config" / "prompts" / filename).read_text(encoding="utf-8")
        assert "博物科普" in text, filename
    positioned = (
        "explorer.md",
        "planner.md",
        "zpd_assessor.md",
        "researcher.md",
        "knowledge_updater.md",
    )
    for filename in positioned:
        text = (repo_root / "config" / "prompts" / filename).read_text(encoding="utf-8")
        assert "## 你在流水线中的位置" in text, filename
    assert "## 你要写的是什么" in (repo_root / "config" / "prompts" / "writer.md").read_text(
        encoding="utf-8"
    )
    assert "## 审校目标" in (repo_root / "config" / "prompts" / "reviewer.md").read_text(
        encoding="utf-8"
    )


def test_writer_prompt_positive_style_and_data_rules(repo_root: Path) -> None:
    writer = (repo_root / "config" / "prompts" / "writer.md").read_text(encoding="utf-8")
    assert writer.startswith("# Writer — 博物科普写作与出题")
    for phrase in (
        "读者聪明、好奇，但不是同行",
        "主角是事物本身",
        "来源用于保证你说得对，不用于向读者展示你查过",
        "样本量、实验分组、统计指标一般不写",
        "用平实的话把机制讲准",
    ):
        assert phrase in writer
    assert "肤浅科普" not in writer
    # The hard-coded per-call instruction must not pull the Writer back to academic prose.
    assert "中文博物科普" in INSTRUCTION_WRITE
    assert "不考实验数值、样本量、统计指标" in INSTRUCTION_WRITE
    assert "严禁写成文献综述或低配论文" in INSTRUCTION_WRITE
    assert "外科手术式" in INSTRUCTION_REVISE
    assert "保留下来的段落尽量维持原文" in INSTRUCTION_REVISE
    assert "所有修改必须联动标题" in INSTRUCTION_REVISE
    assert "不得只在文末加免责声明" in INSTRUCTION_REVISE


def test_planner_instruction_describes_story_order_without_new_schema_fields(
    repo_root: Path,
) -> None:
    planner = (repo_root / "config" / "prompts" / "planner.md").read_text(encoding="utf-8")
    assert "即讲述顺序" in planner
    assert "第一个问题应落在一个看得见、遇得到的具体对象或反常现象上" in planner
    assert "core_thesis 用一句话写读者想解开的谜和它的答案" in INSTRUCTION_LEARNING_PLAN
    assert "causal_chain_sketch 即讲述顺序" in INSTRUCTION_LEARNING_PLAN


def test_reviewer_and_researcher_address_both_paper_slips(repo_root: Path) -> None:
    reviewer = (repo_root / "config" / "prompts" / "reviewer.md").read_text(encoding="utf-8")
    researcher = (repo_root / "config" / "prompts" / "researcher.md").read_text(encoding="utf-8")
    assert "**讲错了**" in reviewer and "**讲成了论文**" in reviewer
    assert "严禁以“需要更多引用”“引用密度应更高”为由判不通过" in reviewer
    assert "样本量、显著性指标、实验分组等研究细节" in researcher
    assert "不要原样堆砌论文摘要、实验设计或数据表" in (
        repo_root / "config" / "prompts" / "writer.md"
    ).read_text(encoding="utf-8")


def test_spec_conflict_lets_writer_replace_misleading_teaching_items(
    repo_root: Path,
) -> None:
    writer = (repo_root / "config" / "prompts" / "writer.md").read_text(encoding="utf-8")
    reviewer = (repo_root / "config" / "prompts" / "reviewer.md").read_text(encoding="utf-8")
    # The review must be permitted to delete or qualify a misleading anchor instead
    # of obeying a stale TeachingSpec literally while also being blamed for it.
    assert "教学建议，不是必须逐条保留的证据或证明义务" in writer
    assert "以证据边界为准" in writer
    assert "修订时必须在 `revised_teaching_spec` 输出完整修正版" in writer
    assert "把相关性、排除单一替代因素、个别实验误当成因果或普遍证明" in writer
    assert "不要为了凑数量保留" in INSTRUCTION_RECALIBRATE_PLAN
    assert "current_draft 不是证据" in INSTRUCTION_RECALIBRATE_PLAN
    # Recalibration repeatedly returned substantive but overlong objectives; make the
    # per-item character budget explicit instead of relying on schema field names alone.
    assert "每条含标点不超过 120 字符" in INSTRUCTION_RECALIBRATE_PLAN
    assert "目标 60~110 字符" in INSTRUCTION_RECALIBRATE_PLAN
    assert "输出前逐条数长度" in INSTRUCTION_RECALIBRATE_PLAN
    assert "证据、因果准确性和常识优先于 `teaching_spec`" in reviewer
    assert "不是必须逐条保留或证明的清单" in reviewer
    assert "由 Writer 在 `revised_teaching_spec` 中删除、弱化或修正该条" in reviewer
    assert "把相关性、排除单一替代因素、个别实验误当成因果或普遍证明" in reviewer
    assert "清楚标注为待检验假说、几何思想实验或候选解释" in reviewer
    assert "不要求文章证明它" in reviewer
