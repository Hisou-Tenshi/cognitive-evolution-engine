"""Private reading survey. Keep one current answer per article, independent of quiz scores."""

from collections import Counter
from collections.abc import Iterable
from pathlib import Path
from statistics import mean
from typing import Any

from cognitive_engine.schemas.learner import LearnerContext
from cognitive_engine.schemas.survey import CHANGES, ISSUES, SurveyRecord
from cognitive_engine.utils.jsonio import read_json

WINDOW = 30


def load_surveys(root: Path) -> list[SurveyRecord]:
    records = [
        SurveyRecord.model_validate(read_json(path))
        for path in (root / "feedback/surveys").glob("*.json")
    ]
    return sorted(records, key=lambda r: (r.received_at, r.article_id), reverse=True)


def survey_summary(context: LearnerContext | None, disciplines: Iterable[str]) -> dict[str, Any]:
    """Aggregate relevant articles once each, never project individual answers or IDs."""
    if not context or not context._surveys:
        return {}
    domains = set(disciplines)
    recent = context._surveys[:WINDOW]
    related = [r for r in context._surveys if domains.intersection(r.weights)][:WINDOW]
    # Generalize only repeated issues seen across articles in disjoint disciplines.
    global_issues = []
    for key, label in ISSUES.items():
        samples = [set(r.weights) for r in recent if key in r.survey.issues]
        if samples and not set.intersection(*samples):
            global_issues.append(label)
    if not related:
        return {"scope": "overall", "teaching_focus": global_issues} if global_issues else {}

    weights = [
        sum(w for d, w in r.weights.items() if d in domains) for r in related
    ]
    scores = {
        key: round(
            sum(getattr(r.survey, key) * w for r, w in zip(related, weights, strict=True))
            / sum(weights),
            2,
        )
        for key in ("knowledge", "language", "understanding", "gain", "depth", "curiosity")
    }
    familiarity = {}
    for d in sorted(domains):
        values = [r.survey.familiarity[d] for r in related if d in r.survey.familiarity]
        if values:
            familiarity[d] = {"mean": round(mean(values), 2), "samples": len(values)}

    def common(records: list[SurveyRecord], key: str, labels: dict, minimum: int) -> list[str]:
        counts = Counter(x for r in records for x in getattr(r.survey, key) if x != "none")
        return [labels[x] for x, n in counts.most_common() if n >= minimum]

    local = common(related, "issues", ISSUES, 1 if len(related) < 5 else 2)
    for key in ("accuracy", "evidence", "overclaim"):
        if any(key in r.survey.issues for r in related[:3]):
            local.append(ISSUES[key])
    guidance = list(dict.fromkeys(local + global_issues))
    if len(related) >= 3 and sum(
        r.survey.changes in (["facts"], ["none"]) for r in related
    ) >= len(related) * 0.6:
        guidance.append("从孤立事实走向机制，补一个跨情境迁移的例子。")
    if scores["gain"] < 3:
        guidance.append(
            "深入尚未讲透的机制，用新情境联系旧知识。"
            if scores["curiosity"] >= 3
            else "换一个有反差的切口，减少已知事实的复述。"
        )
    elif scores["curiosity"] < 3:
        guidance.append("从可观察的反常现象引出问题，结尾留一个具体追问。")
    else:
        guidance.append("把新原理迁移到另一种情境，提出可继续探索的问题。")
    return {
        "scope": "discipline",
        "samples": len(related),
        "familiarity": familiarity,
        "scores": scores,
        "teaching_focus": guidance,
        "reported_changes": common(related, "changes", CHANGES, 1),
        "meaning": (
            "自评只作参考，样本少时轻调。熟悉度按领域独立判断。"
            "depth 高于 3 希望深入，低于 3 希望简化。knowledge、language 越高越难。"
            "understanding、gain、curiosity 越高表示理解、收获与追问意愿越强。"
            "针对反馈改善讲法，保留已有收获。理解困难时补支撑，不自动降低深度。"
            "正文不提及问卷、画像或评分。"
        ),
    }
