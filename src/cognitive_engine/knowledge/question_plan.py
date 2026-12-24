"""Seeded objective-question plan generation and deterministic option finalization."""

from __future__ import annotations

import random

from cognitive_engine.core.config import AssessmentSettings
from cognitive_engine.schemas.article import DraftQuestion, Option, Question, QuestionPlanItem
from cognitive_engine.schemas.common import AbilityDimension, QuestionType
from cognitive_engine.utils.ids import sha256_text


def generate_question_plan(
    run_id: str | None,
    settings: AssessmentSettings,
    *,
    seed: str | int | None = None,
    count: int | None = None,
) -> list[QuestionPlanItem]:
    """Deterministic question plan covering concept/mechanism/transfer + random types.

    Seeded RNG from ``seed`` (or run_id) so tests and replays reproduce exact plans.
    """
    n = count if count is not None else settings.target_count
    if not (settings.min_count <= n <= settings.max_count):
        raise ValueError(
            f"question count {n} outside configured [{settings.min_count}, {settings.max_count}]"
        )
    material = str(seed) if seed is not None else (run_id or "default-plan-seed")
    seed_int = int(sha256_text(material)[:16], 16)
    rng = random.Random(seed_int)

    base_dims = [
        AbilityDimension.CONCEPT,
        AbilityDimension.MECHANISM,
        AbilityDimension.TRANSFER,
    ]
    extra_dims = [
        AbilityDimension(d)
        for d in rng.choices(
            ["concept", "mechanism", "transfer"],
            weights=[
                settings.dimension_weights["concept"],
                settings.dimension_weights["mechanism"],
                settings.dimension_weights["transfer"],
            ],
            k=n - 3,
        )
    ]
    dims = base_dims + extra_dims
    rng.shuffle(dims)

    plan: list[QuestionPlanItem] = []
    for idx, dim in enumerate(dims, start=1):
        is_multi = rng.random() < settings.multiple_choice_probability
        qtype = QuestionType.MULTIPLE_CHOICE if is_multi else QuestionType.SINGLE_CHOICE
        plan.append(QuestionPlanItem(question_id=f"q{idx}", question_type=qtype, dimension=dim))

    # Mixed-assessment mode should exercise both interaction patterns in every real
    # article instead of occasionally producing an all-single or all-multiple set.
    # Pure 0.0 / 1.0 probability settings are explicit test or authoring overrides.
    probability = settings.multiple_choice_probability
    if n >= 4 and 0.0 < probability < 1.0:
        types = {item.question_type for item in plan}
        if len(types) == 1:
            flip_idx = rng.randrange(n)
            current = plan[flip_idx]
            flipped = (
                QuestionType.SINGLE_CHOICE
                if current.question_type == QuestionType.MULTIPLE_CHOICE
                else QuestionType.MULTIPLE_CHOICE
            )
            plan[flip_idx] = current.model_copy(update={"question_type": flipped})
    return plan


def option_shuffle_seed(article_id: str, question_id: str) -> int:
    digest = sha256_text(f"{article_id}:{question_id}")
    return int.from_bytes(bytes.fromhex(digest[:16]), "big")


def finalize_draft_question(
    draft: DraftQuestion,
    plan_item: QuestionPlanItem,
    *,
    article_id: str,
    objective_count: int,
) -> Question:
    """Validate DraftQuestion against question_plan, normalize option IDs, then shuffle.

    Shuffling only permutes the ``options`` array; ``option_id`` values and
    ``correct_option_ids`` are unchanged by permutation, eliminating position bugs.
    """
    if draft.question_id != plan_item.question_id:
        raise ValueError(f"Draft question_id {draft.question_id} != plan {plan_item.question_id}")
    if draft.question_type != plan_item.question_type:
        raise ValueError(
            f"{draft.question_id} question_type {draft.question_type} "
            f"!= plan {plan_item.question_type}"
        )
    if draft.dimension != plan_item.dimension:
        raise ValueError(
            f"{draft.question_id} dimension {draft.dimension} != plan {plan_item.dimension}"
        )
    if draft.objective_index >= objective_count:
        raise ValueError(
            f"{draft.question_id} objective_index {draft.objective_index} >= "
            f"learning_objectives count {objective_count}"
        )

    original_ids = [o.option_id for o in draft.options]
    if len(original_ids) != len(set(original_ids)):
        raise ValueError(f"{draft.question_id} duplicate original option_id in draft")
    id_map = {orig: f"o{i}" for i, orig in enumerate(original_ids, start=1)}
    for cid in draft.correct_option_ids:
        if cid not in id_map:
            raise ValueError(f"{draft.question_id} correct_option_id '{cid}' not found in options")
    mapped_correct = list(dict.fromkeys(id_map[c] for c in draft.correct_option_ids))

    options = [
        Option(
            option_id=id_map[o.option_id],
            text=o.text,
            note=o.note,
            misconception=o.misconception,
        )
        for o in draft.options
    ]
    # Pre-validate structure with Question invariants (counts, misconceptions, texts).
    validated = Question(
        question_id=draft.question_id,
        question_type=draft.question_type,
        dimension=draft.dimension,
        question=draft.question,
        options=options,
        correct_option_ids=mapped_correct,
        explanation=draft.explanation,
        objective_index=draft.objective_index,
    )

    shuffled_options = list(validated.options)
    rng = random.Random(option_shuffle_seed(article_id, validated.question_id))
    rng.shuffle(shuffled_options)
    return validated.model_copy(update={"options": shuffled_options})
