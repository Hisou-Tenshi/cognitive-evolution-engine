"""Static site renderer: public data -> Jinja2 pages + local assets -> site directory."""

from __future__ import annotations

import hashlib
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from jinja2 import Environment, FileSystemLoader, select_autoescape

from cognitive_engine.core.config import Settings, _default_repo_root
from cognitive_engine.knowledge.articles import ArticleStore
from cognitive_engine.knowledge.store import KnowledgeStore
from cognitive_engine.publishing.linkcheck import assert_no_broken_links, check_site_links
from cognitive_engine.publishing.markdown_render import (
    render_markdown_with_citations,
    render_visuals,
)
from cognitive_engine.schemas.article import Article
from cognitive_engine.selection.coverage import compute_coverage
from cognitive_engine.selection.taxonomy import Taxonomy
from cognitive_engine.utils.time import utc_now_iso

MODE_LABELS = {
    "deepening": "深化",
    "adjacent": "邻近拓展",
    "interdisciplinary": "跨学科",
    "frontier": "前沿探索",
}
DIMENSION_LABELS = {
    "concept": "概念理解",
    "mechanism": "机制理解",
    "transfer": "迁移应用",
}
SOURCE_KIND_LABELS = {
    "textbook_course": "教材/课程",
    "encyclopedia_reference": "百科/工具书",
    "institution_doc": "机构文档",
    "journal_paper": "期刊论文",
    "preprint": "预印本",
    "dataset_report": "数据集/报告",
    "web_article": "网络文章",
}
ACCESS_LABELS = {
    "fulltext": "全文",
    "abstract_and_metadata": "摘要与元数据",
    "landing_page": "落地页",
}
RELATION_LABELS = {
    "requires_prerequisite": "先修",
    "part_of": "属于",
    "related_to": "相关",
    "contrasts_with": "对照",
    "applies_to": "应用于",
}
_LETTERS = "ABCDE"


# Frozen edition of the art collection. File system ordering must not affect past issues.
_COVERS = (
    "airship",
    "arch",
    "aurora",
    "bamboo",
    "beacon",
    "blossom",
    "city",
    "cosmos",
    "dunes",
    "eclipse",
    "falls",
    "grove",
    "islands",
    "lavender",
    "marsh",
    "meadow",
    "mill",
    "pagoda",
    "rocket",
    "summit",
    "tide",
    "train",
    "volcano",
    "whale",
)


def _issue_covers(article_ids: list[str]) -> dict[str, str]:
    """Replay a deterministic draw without replacement, oldest issue first.

    Appending tomorrow's article leaves every previous issue unchanged. Keep the
    last three covers off the front page's next draw even across cycle boundaries.
    """
    chosen: dict[str, str] = {}
    recent: list[str] = []
    remaining: list[str] = []
    for article_id in article_ids:
        if not remaining:
            remaining = list(_COVERS)
        pool = [name for name in remaining if name not in recent]
        seed = int(hashlib.sha256(article_id.encode()).hexdigest(), 16)
        name = pool[seed % len(pool)]
        remaining.remove(name)
        chosen[article_id] = name
        recent = [*recent[-2:], name]
    return chosen


def _reading_minutes(article: Article) -> int:
    text = re.sub(r"\[\^src_[^\]]+\]|\[\[visual:[^\]]+\]\]|\s+", "", article.body_markdown)
    return max(1, round(len(text) / 380))


@dataclass
class SiteBuildResult:
    output_dir: Path
    article_count: int
    pages: list[str] = field(default_factory=list)
    broken_links: list[str] = field(default_factory=list)


class SiteRenderer:
    """Renders public articles/knowledge registries into a self-contained static site."""

    def __init__(
        self,
        settings: Settings,
        taxonomy: Taxonomy,
        *,
        templates_dir: str | Path | None = None,
        static_dir: str | Path | None = None,
    ) -> None:
        self.settings = settings
        self.taxonomy = taxonomy
        repo_root = _default_repo_root()
        self.templates_dir = Path(templates_dir or repo_root / "templates").resolve()
        self.static_dir = Path(static_dir or repo_root / "static").resolve()
        self.env = Environment(
            loader=FileSystemLoader(str(self.templates_dir)),
            autoescape=select_autoescape(["html", "xml"]),
            trim_blocks=True,
            lstrip_blocks=True,
        )
        self.env.filters["headline_quotes"] = lambda title: re.sub(r'"([^"]+)"', r"“\1”", title)
        self.discipline_names: dict[str, str] = {
            d.discipline_id: d.name_zh for d in taxonomy.file.disciplines
        }
        self.sub_names: dict[str, str] = {
            sub.subdiscipline_id: sub.name_zh
            for d in taxonomy.file.disciplines
            for sub in d.subdisciplines
        }
        self.root = settings.site.base_path.rstrip("/")

    # ---------------------------------------------------------------- helpers
    def _url(self, path: str) -> str:
        if not path.startswith("/"):
            path = "/" + path
        return f"{self.root}{path}"

    def _asset_url(self, relative_path: str) -> str:
        """Return a subpath-aware, content-addressed URL for a bundled static asset.

        The query string changes whenever the file changes, so a Cloudflare/browser
        cache cannot pin an old script or stylesheet after a Pages deployment.
        """
        asset = (self.static_dir / relative_path).resolve()
        asset.relative_to(self.static_dir)
        digest = hashlib.sha256(asset.read_bytes()).hexdigest()[:8]
        return f"{self._url('/static/' + relative_path.lstrip('/'))}?v={digest}"

    def _site_origin(self) -> str:
        if self.settings.site.base_url:
            parts = urlsplit(self.settings.site.base_url)
            if parts.scheme in ("http", "https") and parts.netloc:
                return f"{parts.scheme}://{parts.netloc}"
        if self.settings.site.domain:
            return f"https://{self.settings.site.domain}"
        return ""

    def _community_context(self) -> dict[str, Any]:
        """OAuth / feedback relay contract consumed by the optional community script.

        The site is static-first: with no relay configured every page remains fully usable,
        while the community panel stays hidden. The relay origin is deliberately separate
        from the Pages origin; no API key or GitHub token is ever rendered into the HTML.
        """
        api_base = self.settings.site.feedback_api_base.rstrip("/")
        return {
            "enabled": bool(api_base),
            "api_base": api_base,
            "oauth_login_url": f"{api_base}/api/auth/login" if api_base else "",
            "site_origin": self._site_origin(),
        }

    def _article_url(self, article: Article) -> str:
        url_path = article.url_path or f"/articles/{article.article_id}/"
        # Pipeline-staged articles already persist the deployment base path in url_path;
        # older fixtures store only the site-relative path. Prefix exactly once.
        if self.root and (url_path == self.root or url_path.startswith(self.root + "/")):
            return url_path
        return self._url(url_path)

    def _card_view(self, article: Article) -> dict[str, Any]:
        return {
            "article_id": article.article_id,
            "title": article.title,
            "summary": article.summary,
            "minutes": _reading_minutes(article),
            "publish_date": article.publish_date,
            "url": self._article_url(article),
            "question_count": len(article.questions),
            "discipline_ids": list(article.discipline_ids),
            "keywords": list(article.keywords),
            "mode_label": MODE_LABELS.get(
                article.exploration_mode.value, article.exploration_mode.value
            ),
        }

    def _source_view(self, src: Any, number: int) -> dict[str, Any]:
        doi = src.doi
        return {
            "source_id": src.source_id,
            "number": number,
            "title": src.title,
            "authors": list(src.authors),
            "published_year": src.published_year,
            "container_title": src.container_title,
            "url": src.url,
            "doi": doi,
            "doi_url": f"https://doi.org/{doi}" if doi else None,
            "kind_label": SOURCE_KIND_LABELS.get(src.source_kind.value, src.source_kind.value),
            "access_label": ACCESS_LABELS.get(src.access_level.value, src.access_level.value),
            "verified_doi": bool(src.verified_doi),
            "url_reachable": bool(src.url_reachable),
            "used_for": src.used_for,
        }

    def _question_view(self, q: Any) -> dict[str, Any]:
        correct_ids = set(q.correct_option_ids)
        options: list[dict[str, Any]] = []
        for idx, opt in enumerate(q.options):
            options.append(
                {
                    "option_id": opt.option_id,
                    "letter": _LETTERS[idx] if idx < len(_LETTERS) else str(idx + 1),
                    "text": opt.text,
                    "is_correct": opt.option_id in correct_ids,
                    "note": opt.note,
                    "misconception": opt.misconception,
                }
            )
        is_multiple = q.question_type.value == "multiple_choice"
        return {
            "question_id": q.question_id,
            "number": int(q.question_id[1:]) if q.question_id[1:].isdigit() else 0,
            "is_multiple": is_multiple,
            "type_label": "多选题（全部选对得分）" if is_multiple else "单选题",
            "dimension_label": DIMENSION_LABELS.get(q.dimension.value, q.dimension.value),
            "question": q.question,
            "options": options,
            "correct_letters": [o["letter"] for o in options if o["is_correct"]],
            "correct_texts": [o["text"] for o in options if o["is_correct"]],
            "explanation": q.explanation,
        }

    def _article_detail_view(
        self,
        article: Article,
        *,
        concepts_by_id: dict[str, Any],
        prev_article: Article | None,
        next_article: Article | None,
    ) -> dict[str, Any]:
        f_ids = set(article.foundational_source_ids)
        e_ids = set(article.evidence_source_ids)
        numbered = list(enumerate(article.sources, start=1))
        foundational = [self._source_view(src, n) for n, src in numbered if src.source_id in f_ids]
        evidence = [self._source_view(src, n) for n, src in numbered if src.source_id in e_ids]
        # Defensive fallback: any source not listed in either id group follows its category.
        listed = f_ids | e_ids
        for n, src in numbered:
            if src.source_id in listed:
                continue
            view = self._source_view(src, n)
            if src.source_category.value == "foundational":
                foundational.append(view)
            else:
                evidence.append(view)
        body_html = render_markdown_with_citations(article.body_markdown, article.sources)
        if article.visuals:
            body_html = render_visuals(
                body_html,
                article.visuals,
                {src.source_id: n for n, src in numbered},
                self.env.get_template("_visual.html"),
            )
        concept_views = []
        for cid in article.concept_ids:
            c = concepts_by_id.get(cid)
            concept_views.append({"concept_id": cid, "name": c.name if c else cid})
        return {
            "article_id": article.article_id,
            "title": article.title,
            "summary": article.summary,
            "minutes": _reading_minutes(article),
            "publish_date": article.publish_date,
            "published_at": article.published_at,
            "mode_label": MODE_LABELS.get(
                article.exploration_mode.value, article.exploration_mode.value
            ),
            "keywords": list(article.keywords),
            "discipline_tags": [
                {"id": d, "name": self.discipline_names.get(d, d)} for d in article.discipline_ids
            ],
            "body_html": body_html,
            "learning_objectives": list(article.learning_objectives),
            "credits": article.credits.model_dump(mode="json"),
            "concepts": concept_views,
            "sources_foundational": foundational,
            "sources_evidence": evidence,
            "questions": [self._question_view(q) for q in article.questions],
            "prev_article": (
                {
                    "title": prev_article.title,
                    "url": self._article_url(prev_article),
                }
                if prev_article is not None
                else None
            ),
            "next_article": (
                {
                    "title": next_article.title,
                    "url": self._article_url(next_article),
                }
                if next_article is not None
                else None
            ),
        }

    def _disciplines_meta(self, coverage: Any) -> list[dict[str, Any]]:
        targets = self.taxonomy.target_shares()
        shares = coverage.long_term_shares
        max_share = max(shares.values()) if shares else 0.0
        meta: list[dict[str, Any]] = []
        for d in self.taxonomy.file.disciplines:
            did = d.discipline_id
            long_share = float(shares.get(did, 0.0))
            bar_width = round(100.0 * long_share / max_share, 1) if max_share > 0 else 0.0
            meta.append(
                {
                    "id": did,
                    "name": d.name_zh,
                    "name_en": d.name_en,
                    "description": d.description,
                    "long_count": float(coverage.long_term_counts.get(did, 0.0)),
                    "long_share": long_share,
                    "recent_count": float(coverage.recent_counts.get(did, 0.0)),
                    "recent_share": float(coverage.recent_shares.get(did, 0.0)),
                    "target_share": float(targets.get(did, 0.0)),
                    "has_target_weight": float(targets.get(did, 0.0)) > 0.0,
                    "subdiscipline_count": len(d.subdisciplines),
                    "accepts_unlisted_tags": d.accepts_unlisted_tags,
                    "bar_width": bar_width,
                }
            )
        return meta

    def _discipline_detail(
        self,
        discipline: Any,
        meta: dict[str, Any],
        coverage: Any,
        articles: list[Article],
    ) -> dict[str, Any]:
        did = discipline.discipline_id
        related = [a for a in articles if did in a.discipline_ids]
        sub_counts = coverage.subdiscipline_counts
        subs = [
            {
                "id": sub.subdiscipline_id,
                "name": sub.name_zh,
                "description": sub.description,
                "count": float(sub_counts.get(sub.subdiscipline_id, 0.0)),
                "is_new": False,
            }
            for sub in discipline.subdisciplines
        ]
        if discipline.accepts_unlisted_tags:
            # Tags coined under the open buffer are not in the fixed taxonomy yet. They are
            # shown as pending human review, ordered by accumulated fractional coverage.
            known_ids = set(self.sub_names)
            dynamic = sorted(
                (
                    (str(sid), float(count))
                    for sid, count in sub_counts.items()
                    if sid not in known_ids and float(count) > 0.0
                ),
                key=lambda item: (-item[1], item[0]),
            )
            subs.extend(
                {
                    "id": sid,
                    "name": sid,
                    "description": (
                        "模型在缓冲区提出的二级新标签，尚未归入固定词表，待人工定期审核和归类。"
                    ),
                    "count": count,
                    "is_new": True,
                }
                for sid, count in dynamic
            )
        return {
            **meta,
            "description": discipline.description,
            "subdisciplines": subs,
            "pending_review_count": sum(1 for sub in subs if sub["is_new"]),
            "articles": [self._card_view(a) for a in reversed(related)],
        }

    # ------------------------------------------------------------------ render
    def render(
        self,
        public_data_dir: str | Path,
        output_dir: str | Path,
        *,
        check_links: bool = True,
    ) -> SiteBuildResult:
        data_dir = Path(public_data_dir).resolve()
        out = Path(output_dir).resolve()
        repo_root = _default_repo_root().resolve()
        forbidden = {
            Path("/"),
            repo_root,
            data_dir,
            data_dir.parent,
            self.templates_dir,
            self.static_dir,
        }
        if out in forbidden:
            raise ValueError(f"Refusing to render site into protected directory: {out}")
        if out.exists():
            shutil.rmtree(out)
        out.mkdir(parents=True, exist_ok=True)

        art_store = ArticleStore(data_dir)
        articles = [art_store.load_article(aid) for aid in art_store.list_article_ids_on_disk()]
        articles.sort(key=lambda a: (a.publish_date, a.article_id))
        ks = KnowledgeStore(data_dir)
        concepts = ks.load_concepts()
        theories = ks.load_theories()
        keywords = ks.load_keywords()
        coverage = compute_coverage(
            articles, self.taxonomy, recent_window=self.settings.runtime.recent_window
        )
        now_iso = utc_now_iso()
        origin = self._site_origin()
        logo_png = self._asset_url("img/share-logo.png")
        site_ctx = {
            "title": self.settings.site.title,
            "description": (
                "围绕原理、机制与因果关系的个人长期认知拓展阅读站点：每天一个新主题，"
                "反馈自愿、难度自适应，选题与难度严格分离。"
            ),
            "root": self.root,
            "logo_png": logo_png,
            "share_image": f"{origin}{logo_png}" if origin else "",
            "base_path": self.settings.site.base_path,
            "generated_at": now_iso,
            "issue_date": articles[-1].publish_date if articles else None,
        }
        cover_names = _issue_covers([a.article_id for a in articles])
        cover_assets = {
            name: self._asset_url(f"img/horizons/{name}.webp")
            for name in sorted(set(cover_names.values()))
        }
        base_ctx: dict[str, Any] = {
            "covers": {aid: cover_assets[name] for aid, name in cover_names.items()},
            "site": site_ctx,
            "taxonomy_names": self.discipline_names,
            "sub_names": self.sub_names,
            "community": self._community_context(),
            "asset_url": self._asset_url,
        }
        pages: list[str] = []

        def _write(rel_path: str, template: str, ctx: dict[str, Any]) -> None:
            target = out / rel_path
            target.parent.mkdir(parents=True, exist_ok=True)
            page_url = (
                origin + self._url(rel_path.removesuffix("index.html"))
                if origin and rel_path.endswith("index.html")
                else ""
            )
            target.write_text(
                self.env.get_template(template).render(**base_ctx, **ctx, page_url=page_url),
                encoding="utf-8",
            )
            pages.append(rel_path)

        # Copy local static assets (CSS/JS/vendored KaTeX).
        shutil.copytree(self.static_dir, out / "static")

        disciplines_meta = self._disciplines_meta(coverage)
        cards_desc = [self._card_view(a) for a in reversed(articles)]
        latest = cards_desc[0] if cards_desc else None
        recent = cards_desc[1:4]

        _write(
            "index.html",
            "index.html",
            {
                "nav_current": "home",
                "latest": latest,
                "recent": recent,
                "total_articles": len(articles),
                "disciplines_meta": disciplines_meta,
            },
        )

        # Articles index grouped by year (descending).
        year_groups: list[dict[str, Any]] = []
        for card in cards_desc:
            year = card["publish_date"][:4]
            if not year_groups or year_groups[-1]["year"] != year:
                year_groups.append({"year": year, "articles": []})
            year_groups[-1]["articles"].append(card)
        _write(
            "articles/index.html",
            "articles_index.html",
            {
                "nav_current": "articles",
                "year_groups": year_groups,
                "disciplines_meta": disciplines_meta,
            },
        )

        # Article detail pages with prev/next navigation in chronological order.
        for idx, article in enumerate(articles):
            prev_article = articles[idx - 1] if idx > 0 else None
            next_article = articles[idx + 1] if idx + 1 < len(articles) else None
            view = self._article_detail_view(
                article,
                concepts_by_id=concepts.concepts,
                prev_article=prev_article,
                next_article=next_article,
            )
            _write(
                f"articles/{article.article_id}/index.html",
                "article.html",
                {"nav_current": "articles", "article": view},
            )

        # Discipline overview and per-discipline detail pages.
        _write(
            "disciplines/index.html",
            "disciplines_index.html",
            {
                "nav_current": "disciplines",
                "disciplines_meta": disciplines_meta,
                "total_articles": len(articles),
            },
        )
        meta_by_id = {m["id"]: m for m in disciplines_meta}
        for disc in self.taxonomy.file.disciplines:
            detail = self._discipline_detail(
                disc, meta_by_id[disc.discipline_id], coverage, articles
            )
            _write(
                f"disciplines/{disc.discipline_id}/index.html",
                "discipline.html",
                {"nav_current": "disciplines", "discipline": detail},
            )

        # Knowledge index (concepts, theories, keywords).
        def _article_links(ids: list[str]) -> list[dict[str, str]]:
            by_id = {a.article_id: a for a in articles}
            return [
                {"title": by_id[aid].title, "url": self._article_url(by_id[aid])}
                for aid in ids
                if aid in by_id
            ]

        concept_views = []
        for cpt in sorted(concepts.concepts.values(), key=lambda c: c.canonical_name):
            rels = []
            for rel in cpt.relations:
                target = concepts.concepts.get(rel.target_concept_id)
                rels.append(
                    {
                        "label": RELATION_LABELS.get(
                            rel.relation_type.value, rel.relation_type.value
                        ),
                        "target_id": target.concept_id if target else None,
                        "target_name": target.name if target else rel.target_concept_id,
                    }
                )
            concept_views.append(
                {
                    "concept_id": cpt.concept_id,
                    "name": cpt.name,
                    "description": cpt.description,
                    "aliases": list(cpt.aliases),
                    "discipline_names": [
                        self.discipline_names.get(d, d) for d in cpt.discipline_ids
                    ],
                    "article_links": _article_links(cpt.article_ids),
                    "relations": rels,
                }
            )
        theory_views = []
        for thy in sorted(theories.theories.values(), key=lambda t: t.canonical_name):
            theory_views.append(
                {
                    "theory_id": thy.theory_id,
                    "name": thy.name,
                    "description": thy.description,
                    "discipline_names": [
                        self.discipline_names.get(d, d) for d in thy.discipline_ids
                    ],
                    "article_links": _article_links(thy.article_ids),
                }
            )
        keyword_views = []
        for kw in sorted(keywords.keywords.values(), key=lambda k: k.canonical):
            keyword_views.append(
                {
                    "canonical": kw.canonical,
                    "aliases": list(kw.aliases),
                    "article_links": _article_links(kw.article_ids),
                }
            )
        _write(
            "knowledge/index.html",
            "knowledge.html",
            {
                "nav_current": "knowledge",
                "concepts": concept_views,
                "theories": theory_views,
                "keywords": keyword_views,
            },
        )

        _write("about/index.html", "about.html", {"nav_current": "about"})
        _write("404.html", "404.html", {"nav_current": ""})

        broken = check_site_links(out, base_path=self.settings.site.base_path)
        if check_links:
            assert_no_broken_links(out, base_path=self.settings.site.base_path)
        return SiteBuildResult(
            output_dir=out,
            article_count=len(articles),
            pages=pages,
            broken_links=broken,
        )
