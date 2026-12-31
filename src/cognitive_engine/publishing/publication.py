"""Publication orchestration: build staging data/site, run hard gates, atomic swap, preview."""

from __future__ import annotations

import re
import shutil
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from markupsafe import escape

from cognitive_engine.core.config import Settings
from cognitive_engine.core.errors import EngineError
from cognitive_engine.knowledge.articles import ArticleStore
from cognitive_engine.knowledge.store import KnowledgeStore
from cognitive_engine.publishing.atomic import AtomicPublisher
from cognitive_engine.publishing.gates import check_draft_hard_gates  # noqa: F401  (re-export)
from cognitive_engine.publishing.linkcheck import assert_no_broken_links
from cognitive_engine.publishing.privacy_scan import assert_public_tree_clean
from cognitive_engine.publishing.renderer import SiteRenderer
from cognitive_engine.retrieval.service import RetrievalService
from cognitive_engine.retrieval.store import EmbeddingIndex
from cognitive_engine.schemas.article import Article
from cognitive_engine.schemas.common import AbilityDimension, QuestionType
from cognitive_engine.schemas.exploration import TopicCandidatePool
from cognitive_engine.schemas.knowledge import (
    ConceptRegistry,
    KeywordRegistry,
    KnowledgeDeltaArchive,
    TheoryRegistry,
)
from cognitive_engine.schemas.visuals import prose_length
from cognitive_engine.selection.coverage import compute_coverage
from cognitive_engine.selection.taxonomy import Taxonomy
from cognitive_engine.utils.jsonio import atomic_write_json, read_json
from cognitive_engine.utils.text import normalize_keyword
from cognitive_engine.utils.time import utc_now_iso

_PLACEHOLDER_MARKERS = ("PLACEHOLDER", "TODO:", "[待补充]", "LOREM IPSUM")
# An unresolved template token such as {{title}}, never a bare brace pair.
# LaTeX legitimately contains runs like `\underbrace{...}_{n\text{ 个}}` and
# `\frac{{a}}{{b}}`; rejecting every `{{`/`}}` makes valid mathematics
# unpublishable.  Match only a single mustache token whose interior is an
# identifier (optionally a dotted path or a simple filter expression).
_TEMPLATE_TOKEN_RE = re.compile(
    r"\{\{\s*(?:[A-Za-z_][A-Za-z0-9_.-]*|[\u4e00-\u9fff][\u4e00-\u9fffA-Za-z0-9_.-]*)"
    r"(?:\s*\|[^{}\n]*)?\s*\}\}"
)
_MATH_SPAN_RE = re.compile(r"\$\$.*?\$\$|\$[^$]*?\$|\\\(.*?\\\)|\\\[.*?\\\]", re.DOTALL)
_COPY_IGNORE = shutil.ignore_patterns(
    ".articles.lock", ".knowledge.lock", ".embeddings.lock", "*.lock", "*.tmp", "*-wal", "*-shm"
)


class PublicationGateError(EngineError):
    """Publication hard gates failed; nothing was swapped into public directories."""


def find_placeholder_marker(text: str) -> str | None:
    """Return the first unresolved placeholder in public prose, if any."""
    for marker in _PLACEHOLDER_MARKERS:
        if marker in text:
            return marker
    math_spans = [(m.start(), m.end()) for m in _MATH_SPAN_RE.finditer(text)]
    for match in _TEMPLATE_TOKEN_RE.finditer(text):
        # LaTeX grouped arguments (`\frac{{a}}{{b}}`, nested `\text{}` in
        # `\underbrace`, braced sets) can spell `{{identifier}}` inside math.
        # Those are mathematical grouping, not template interpolation.
        if any(start <= match.start() and match.end() <= end for start, end in math_spans):
            continue
        return match.group(0)
    return None


def _citation_ids(body_markdown: str) -> set[str]:
    return set(re.findall(r"\[\^(src_[0-9a-f]{12})\]", body_markdown))


def validate_public_data_gates(
    *,
    articles: Iterable[Article],
    concepts: ConceptRegistry,
    theories: TheoryRegistry,
    keywords: KeywordRegistry,
    taxonomy: Taxonomy,
    settings: Settings,
) -> list[str]:
    """Run publication hard gates over the complete public dataset (returns violations)."""
    issues: list[str] = []
    article_list = list(articles)
    by_id: dict[str, Article] = {a.article_id: a for a in article_list}
    if len(by_id) != len(article_list):
        issues.append("duplicate article_id in public articles")
    min_chars = settings.review.min_article_chars
    max_chars = settings.review.max_article_chars
    a_cfg = settings.assessment

    for art in article_list:
        aid = art.article_id
        try:
            Article.model_validate(art.model_dump(mode="json"))
        except Exception as exc:
            issues.append(f"{aid}: Article schema invalid: {exc}")
            continue
        try:
            taxonomy.validate_article_tags(art)
        except ValueError as exc:
            issues.append(f"{aid}: taxonomy gate failed: {exc}")
        if (
            set(art.discipline_weights) != set(art.discipline_ids)
            or abs(sum(art.discipline_weights.values()) - 1.0) > 1e-6
        ):
            issues.append(f"{aid}: discipline_weights must sum to 1 over discipline_ids")
        body_len = prose_length(art.body_markdown)
        if not (min_chars <= body_len <= max_chars):
            issues.append(f"{aid}: body length {body_len} outside [{min_chars}, {max_chars}]")
        for text in (art.body_markdown, art.summary, art.title):
            marker = find_placeholder_marker(text)
            if marker is not None:
                issues.append(f"{aid}: template placeholder marker found: {marker!r}")
                break
        source_ids = {s.source_id for s in art.sources}
        if len(source_ids) != len(art.sources):
            issues.append(f"{aid}: duplicate source_id in sources")
        cited = _citation_ids(art.body_markdown)
        if not cited:
            issues.append(f"{aid}: body_markdown has no source citations")
        unknown_cited = sorted(cited - source_ids)
        if unknown_cited:
            issues.append(f"{aid}: citations outside source whitelist: {unknown_cited[:5]}")
        for src in art.sources:
            if not (src.verified_doi or src.url_reachable):
                issues.append(f"{aid}: unverified source {src.source_id} (no DOI/URL verification)")
        f_ids = set(art.foundational_source_ids)
        e_ids = set(art.evidence_source_ids)
        if f_ids & e_ids:
            issues.append(f"{aid}: foundational/evidence source ids must be disjoint")
        if (f_ids | e_ids) != source_ids:
            issues.append(f"{aid}: foundational/evidence source ids must cover all sources")
        for src in art.sources:
            in_f = src.source_id in f_ids
            in_e = src.source_id in e_ids
            if in_f and src.source_category.value != "foundational":
                issues.append(f"{aid}: {src.source_id} listed foundational but category differs")
            if in_e and src.source_category.value != "evidence":
                issues.append(f"{aid}: {src.source_id} listed evidence but category differs")
        for cid in art.concept_ids:
            if cid not in concepts.concepts:
                issues.append(f"{aid}: concept_id {cid} missing from ConceptRegistry")
            elif aid not in concepts.concepts[cid].article_ids:
                issues.append(f"{aid}: concept {cid} reverse article_ids missing {aid}")
        for tid in art.theory_ids:
            if tid not in theories.theories:
                issues.append(f"{aid}: theory_id {tid} missing from TheoryRegistry")
            elif aid not in theories.theories[tid].article_ids:
                issues.append(f"{aid}: theory {tid} reverse article_ids missing {aid}")

        # Archived quizzes remain readable. New articles use the fixed survey.
        if not art.questions:
            continue
        if not (a_cfg.min_count <= len(art.questions) <= a_cfg.max_count):
            issues.append(
                f"{aid}: question count {len(art.questions)} outside "
                f"[{a_cfg.min_count}, {a_cfg.max_count}]"
            )
        dims = {q.dimension for q in art.questions}
        expected_dims = {
            AbilityDimension.CONCEPT,
            AbilityDimension.MECHANISM,
            AbilityDimension.TRANSFER,
        }
        if dims != expected_dims:
            issues.append(f"{aid}: questions must cover concept/mechanism/transfer")
        qids = [q.question_id for q in art.questions]
        if len(qids) != len(set(qids)):
            issues.append(f"{aid}: duplicate question_id")
        for q in art.questions:
            opt_ids = [o.option_id for o in q.options]
            if len(opt_ids) != len(set(opt_ids)):
                issues.append(f"{aid}/{q.question_id}: duplicate option_id")
            correct = set(q.correct_option_ids)
            if not correct.issubset(set(opt_ids)):
                issues.append(f"{aid}/{q.question_id}: correct_option_ids not subset of options")
            if q.question_type == QuestionType.SINGLE_CHOICE:
                if len(q.options) != 4 or len(correct) != 1:
                    issues.append(f"{aid}/{q.question_id}: single choice needs 4 options/1 correct")
            else:
                if not (4 <= len(q.options) <= 5) or not (2 <= len(correct) <= len(q.options) - 1):
                    issues.append(f"{aid}/{q.question_id}: multiple choice constraints failed")
            norm_texts = [normalize_keyword(o.text) for o in q.options]
            if len(norm_texts) != len(set(norm_texts)):
                issues.append(f"{aid}/{q.question_id}: duplicate option texts")
            for opt in q.options:
                if not opt.note.strip():
                    issues.append(f"{aid}/{q.question_id}/{opt.option_id}: missing option note")
                if opt.option_id not in correct and not (opt.misconception or "").strip():
                    issues.append(
                        f"{aid}/{q.question_id}/{opt.option_id}: distractor missing misconception"
                    )

    # Registry reverse consistency.
    for cid, cpt in concepts.concepts.items():
        for rel in cpt.relations:
            if rel.target_concept_id not in concepts.concepts:
                issues.append(f"concept {cid}: relation target {rel.target_concept_id} missing")
        for aid in cpt.article_ids:
            if aid not in by_id:
                issues.append(f"concept {cid}: article_id {aid} not in articles")
    for tid, thy in theories.theories.items():
        for aid in thy.article_ids:
            if aid not in by_id:
                issues.append(f"theory {tid}: article_id {aid} not in articles")
    for canon, kw in keywords.keywords.items():
        for aid in kw.article_ids:
            if aid not in by_id:
                issues.append(f"keyword {canon}: article_id {aid} not in articles")
    return issues


def _copy_public_subdirs(
    public_data_dir: Path, staging_data_dir: Path, *, include_embeddings: bool = True
) -> None:
    names = ["articles", "knowledge", "exploration"]
    if include_embeddings:
        names.append("embeddings")
    for name in names:
        src = public_data_dir / name
        dst = staging_data_dir / name
        if src.is_dir():
            shutil.copytree(src, dst, ignore=_COPY_IGNORE, dirs_exist_ok=True)
        else:
            dst.mkdir(parents=True, exist_ok=True)


def _apply_staged_data(
    *,
    settings: Settings,
    taxonomy: Taxonomy,
    staging_data_dir: Path,
    run_dir: Path,
    embedder: Any = None,
    now_iso: str,
) -> tuple[list[Article], ConceptRegistry, TheoryRegistry, KeywordRegistry]:
    """Merge staged run artifacts into staging data dir; return full public state."""
    staged_article = Article.model_validate(
        read_json(run_dir / "artifacts" / "staged_article.json")
    )
    staged_concepts = ConceptRegistry.model_validate(
        read_json(run_dir / "artifacts" / "staged_concepts.json")
    )
    staged_theories = TheoryRegistry.model_validate(
        read_json(run_dir / "artifacts" / "staged_theories.json")
    )
    staged_keywords = KeywordRegistry.model_validate(
        read_json(run_dir / "artifacts" / "staged_keywords.json")
    )
    delta_path = run_dir / "artifacts" / "delta_archive.json"
    archive = (
        KnowledgeDeltaArchive.model_validate(read_json(delta_path))
        if delta_path.is_file()
        else None
    )

    # 1) Articles + index.
    art_store = ArticleStore(staging_data_dir)
    art_store.write_articles_and_index([staged_article], now_iso=now_iso)
    art_store.verify_index_consistency()
    articles = [art_store.load_article(aid) for aid in art_store.list_article_ids_on_disk()]
    articles.sort(key=lambda a: (a.publish_date, a.article_id))

    # 2) Knowledge registries + delta archive.
    ks = KnowledgeStore(staging_data_dir)
    ks.save_all(staged_concepts, staged_theories, staged_keywords, archive=archive)

    # 3) Exploration state + candidate pool.
    exploration_dir = staging_data_dir / "exploration"
    exploration_dir.mkdir(parents=True, exist_ok=True)
    coverage = compute_coverage(articles, taxonomy, recent_window=settings.runtime.recent_window)
    atomic_write_json(
        exploration_dir / "state.json", coverage.to_exploration_state(now_iso), private=False
    )
    scored_path = run_dir / "artifacts" / "scored_candidates.json"
    pool: TopicCandidatePool
    if scored_path.is_file():
        scored_doc = read_json(scored_path)
        raw_cands = scored_doc.get("candidates", []) if isinstance(scored_doc, dict) else []
        from cognitive_engine.schemas.exploration import TopicCandidate

        pool = TopicCandidatePool(
            updated_at=now_iso,
            candidates=[TopicCandidate.model_validate(c) for c in raw_cands],
        )
    else:
        pool = TopicCandidatePool(updated_at=now_iso, candidates=[])
    atomic_write_json(exploration_dir / "candidates.json", pool, private=False)

    # 4) Embeddings: sync new article + concepts into staging index (network calls happen here,
    # before the publish lock is acquired).
    if embedder is not None:
        emb_dir = staging_data_dir / "embeddings"
        manifest_path = emb_dir / "manifest.json"
        if manifest_path.is_file():
            try:
                old_manifest = read_json(manifest_path)
                mismatch = (
                    old_manifest.get("model") != embedder.model_name
                    or int(old_manifest.get("dim", -1)) != int(embedder.dim)
                    or old_manifest.get("provider") != settings.embedding.provider
                )
            except Exception:
                mismatch = True
            if mismatch:
                shutil.rmtree(emb_dir, ignore_errors=True)
        index = EmbeddingIndex(
            emb_dir,
            model=embedder.model_name,
            dim=embedder.dim,
            provider=settings.embedding.provider,
        )
        try:
            retrieval = RetrievalService(index, embedder, settings=settings.candidates)
            retrieval.sync_articles(articles)
            retrieval.sync_concepts(staged_concepts.concepts.values())
        finally:
            index.close()

    return articles, staged_concepts, staged_theories, staged_keywords


def _secrets_for_scan(
    settings: Settings,
    extra: Iterable[str] = (),
    extra_private_paths: Iterable[str] = (),
) -> tuple[list[str], list[str]]:
    secrets: list[str] = []
    for secret in (settings.llm.api_key, settings.embedding.api_key):
        if secret is not None:
            secrets.append(secret.get_secret_value())
    for key, value in settings._environ.items():
        if value and any(tok in key.upper() for tok in ("KEY", "TOKEN", "SECRET", "PASSWORD")):
            secrets.append(value)
    secrets.extend(extra)
    private_paths = [settings.private_state.dir] if settings.private_state.dir else []
    private_paths.extend(str(p) for p in extra_private_paths if p)
    return secrets, private_paths


def _run_publication_gates(
    *,
    settings: Settings,
    taxonomy: Taxonomy,
    staging_dir: Path,
    staging_data_dir: Path,
    articles: list[Article],
    concepts: ConceptRegistry,
    theories: TheoryRegistry,
    keywords: KeywordRegistry,
    extra_secrets: Iterable[str] = (),
    extra_private_paths: Iterable[str] = (),
) -> None:
    issues = validate_public_data_gates(
        articles=articles,
        concepts=concepts,
        theories=theories,
        keywords=keywords,
        taxonomy=taxonomy,
        settings=settings,
    )
    if issues:
        raise PublicationGateError(
            f"Publication data gates failed ({len(issues)}): " + "; ".join(issues[:6])
        )
    site_dir = staging_dir / "site"
    try:
        assert_no_broken_links(site_dir, base_path=settings.site.base_path)
    except ValueError as exc:
        raise PublicationGateError(str(exc)) from exc
    if articles:
        latest = articles[-1]
        index_html = (site_dir / "index.html").read_text(encoding="utf-8")
        # Match Jinja's autoescape, including numeric entities for quotes.
        if escape(latest.title) not in index_html:
            raise PublicationGateError("Homepage does not contain the latest article title")
    secrets, private_paths = _secrets_for_scan(settings, extra_secrets, extra_private_paths)
    try:
        assert_public_tree_clean(staging_dir, secrets=secrets, private_paths=private_paths)
    except ValueError as exc:
        raise PublicationGateError(str(exc)) from exc


def build_staging_publication(
    *,
    settings: Settings,
    taxonomy: Taxonomy,
    public_repo_root: str | Path,
    run_dir: str | Path,
    run_id: str,
    embedder: Any = None,
    extra_secrets: Iterable[str] = (),
    extra_private_paths: Iterable[str] = (),
    now_iso: str | None = None,
) -> Path:
    """Build ``.staging/<run_id>/`` with all 5 swap units and run all publication gates."""
    public_root = Path(public_repo_root).resolve()
    public_data_dir = public_root / "data"
    run_path = Path(run_dir).resolve()
    ts = now_iso or utc_now_iso()
    publisher = AtomicPublisher(public_root)
    staging = publisher.staging_dir(run_id)
    if staging.exists():
        shutil.rmtree(staging)
    staging_data = staging / "data"
    staging_data.mkdir(parents=True, exist_ok=True)
    _copy_public_subdirs(public_data_dir, staging_data, include_embeddings=True)

    articles, concepts, theories, keywords = _apply_staged_data(
        settings=settings,
        taxonomy=taxonomy,
        staging_data_dir=staging_data,
        run_dir=run_path,
        embedder=embedder,
        now_iso=ts,
    )

    SiteRenderer(settings, taxonomy).render(staging_data, staging / "site")

    _run_publication_gates(
        settings=settings,
        taxonomy=taxonomy,
        staging_dir=staging,
        staging_data_dir=staging_data,
        articles=articles,
        concepts=concepts,
        theories=theories,
        keywords=keywords,
        extra_secrets=extra_secrets,
        extra_private_paths=extra_private_paths,
    )
    return staging


def publish_run(
    *,
    settings: Settings,
    taxonomy: Taxonomy,
    public_repo_root: str | Path,
    run_dir: str | Path,
    run_id: str,
    embedder: Any = None,
    extra_secrets: Iterable[str] = (),
    extra_private_paths: Iterable[str] = (),
    now_iso: str | None = None,
) -> dict[str, Any]:
    """Build staging + gates + atomic 5-directory swap. Returns publish receipt."""
    public_root = Path(public_repo_root).resolve()
    staging = build_staging_publication(
        settings=settings,
        taxonomy=taxonomy,
        public_repo_root=public_root,
        run_dir=run_dir,
        run_id=run_id,
        embedder=embedder,
        extra_secrets=extra_secrets,
        extra_private_paths=extra_private_paths,
        now_iso=now_iso,
    )
    manifest = AtomicPublisher(public_root).publish(staging, run_id)
    return {
        "run_id": run_id,
        "status": manifest.get("status"),
        "units": manifest.get("units"),
        "published_at": manifest.get("finished_at"),
        "staging_cleaned": not staging.exists(),
    }


def build_dry_run_preview(
    *,
    settings: Settings,
    taxonomy: Taxonomy,
    public_repo_root: str | Path,
    run_dir: str | Path,
    run_id: str,
    extra_secrets: Iterable[str] = (),
    extra_private_paths: Iterable[str] = (),
    now_iso: str | None = None,
) -> dict[str, Any]:
    """Render isolated preview under private ``<run_dir>/dry_run_preview/``; no public writes."""
    public_root = Path(public_repo_root).resolve()
    public_data_dir = public_root / "data"
    run_path = Path(run_dir).resolve()
    ts = now_iso or utc_now_iso()
    preview_root = run_path / "dry_run_preview"
    if preview_root.exists():
        shutil.rmtree(preview_root)
    preview_data = preview_root / "data"
    preview_data.mkdir(parents=True, exist_ok=True)
    _copy_public_subdirs(public_data_dir, preview_data, include_embeddings=False)

    articles, concepts, theories, keywords = _apply_staged_data(
        settings=settings,
        taxonomy=taxonomy,
        staging_data_dir=preview_data,
        run_dir=run_path,
        embedder=None,
        now_iso=ts,
    )
    result = SiteRenderer(settings, taxonomy).render(preview_data, preview_root / "site")
    _run_publication_gates(
        settings=settings,
        taxonomy=taxonomy,
        staging_dir=preview_root,
        staging_data_dir=preview_data,
        articles=articles,
        concepts=concepts,
        theories=theories,
        keywords=keywords,
        extra_secrets=extra_secrets,
        extra_private_paths=extra_private_paths,
    )
    manifest = {
        "run_id": run_id,
        "dry_run": True,
        "publication_executed": False,
        "article_id": articles[-1].article_id if articles else None,
        "article_count": result.article_count,
        "pages_written": len(result.pages),
        "site_dir": "dry_run_preview/site",
        "rendered_at": ts,
    }
    atomic_write_json(preview_root / "preview_manifest.json", manifest, private=True)
    return manifest
