"""Phase 5 tests: static site rendering, gates, atomic publish, CLI and local server."""

from __future__ import annotations

import json
import re
import threading
from hashlib import sha256
from html import unescape
from pathlib import Path

import httpx
import pytest
from tests.factories import make_article, make_concept, make_source

from cognitive_engine.cli import main as cli_main
from cognitive_engine.core.config import Settings, load_disciplines, load_settings
from cognitive_engine.knowledge.articles import ArticleStore
from cognitive_engine.knowledge.store import KnowledgeStore
from cognitive_engine.publishing.atomic import SWAP_UNITS, AtomicPublisher, recover_if_needed
from cognitive_engine.publishing.linkcheck import check_site_links
from cognitive_engine.publishing.markdown_render import render_markdown_with_citations
from cognitive_engine.publishing.privacy_scan import scan_public_tree
from cognitive_engine.publishing.renderer import SiteRenderer, _issue_covers
from cognitive_engine.schemas.common import ExplorationMode
from cognitive_engine.schemas.knowledge import (
    ConceptRegistry,
    Keyword,
    KeywordRegistry,
    Theory,
    TheoryRegistry,
    make_concept_id,
    make_keyword_id,
    make_theory_id,
)
from cognitive_engine.selection.taxonomy import Taxonomy
from cognitive_engine.utils.jsonio import atomic_write_json
from cognitive_engine.utils.time import utc_now_iso


@pytest.fixture
def taxonomy() -> Taxonomy:
    return Taxonomy(load_disciplines())


def seed_site_public(public_repo_dir: Path, settings: Settings) -> Path:
    """Create two consistent test articles + knowledge registries under public data dir."""
    data_dir = public_repo_dir / "data"
    art1 = make_article(
        article_id="20261220-first-article",
        publish_date="2026-12-20",
        title="第一篇测试文章：信息熵与不确定性",
        slug="first-article",
        discipline_ids=["math_natural_sciences", "engineering_technology_information"],
        keywords=["信息熵", "不确定性", "统计力学"],
    )
    cid1 = make_concept_id("信息熵")
    cid2 = make_concept_id("自由能")
    art2_base = make_article(
        article_id="20261222-second-article",
        publish_date="2026-12-22",
        title="第二篇测试文章：酶别构与能量景观",
        slug="second-article",
        discipline_ids=["medicine_health", "math_natural_sciences"],
        exploration_mode=ExplorationMode.INTERDISCIPLINARY,
        keywords=["酶别构", "能量景观", "自由能"],
    )
    art2 = type(art2_base).model_validate({**art2_base.model_dump(), "concept_ids": [cid2]})
    store = ArticleStore(data_dir)
    store.write_articles_and_index([art1, art2])

    now = utc_now_iso()
    c1 = make_concept("信息熵", 0).model_copy(
        update={"article_ids": [art1.article_id], "discipline_ids": ["math_natural_sciences"]}
    )
    c2 = make_concept("自由能", 1).model_copy(
        update={"article_ids": [art2.article_id], "discipline_ids": ["medicine_health"]}
    )
    concepts = ConceptRegistry(updated_at=now, concepts={c1.concept_id: c1, c2.concept_id: c2})
    thy_canon = "统计力学"
    theory = Theory(
        theory_id=make_theory_id(thy_canon),
        name="统计力学",
        canonical_name=thy_canon,
        description="用微观状态统计解释宏观热力学量的理论框架。",
        related_concept_ids=[cid1, cid2],
        article_ids=[art1.article_id, art2.article_id],
        discipline_ids=["math_natural_sciences"],
        created_at=now,
        updated_at=now,
    )
    theories = TheoryRegistry(updated_at=now, theories={theory.theory_id: theory})
    kw = Keyword(
        keyword_id=make_keyword_id("信息熵"),
        canonical="信息熵",
        aliases=["香农熵"],
        created_from_article_id=art1.article_id,
        article_ids=[art1.article_id],
    )
    keywords = KeywordRegistry(updated_at=now, keywords={kw.canonical: kw})
    KnowledgeStore(data_dir).save_all(concepts, theories, keywords)
    return data_dir


def test_markdown_render_citations_math_and_sanitization():
    src1 = make_source(1)
    src2 = make_source(2)
    md = (
        f"## 核心机制\n\n正文含公式 $E = mc^2$ 与引用[^{src1.source_id}]。\n\n"
        f"$$\n\\int_0^1 x^2 dx = \\frac{{1}}{{3}}\n$$\n\n"
        "第二处引用[^src_ffffffffffff]不在来源白名单。\n\n"
        '<script>alert("x")</script>\n'
        '<a href="https://example.org" onclick="evil()">外链</a>\n'
        '<a href="javascript:alert(1)">坏链</a>\n'
        "<table><tr><th>指标</th><td>数值</td></tr></table>\n"
    )
    html = render_markdown_with_citations(md, [src1, src2])
    assert '<sup class="cite"><a href="#source-' + src1.source_id in html
    assert ">[1]</a></sup>" in html
    assert "arithmatex" in html and "E = mc^2" in html
    assert "\\frac{1}{3}" in html
    assert "[^src_ffffffffffff]" in html  # unknown citation left untouched
    assert "<script" not in html and "onclick" not in html and "javascript:" not in html
    assert 'rel="noopener noreferrer"' in html
    assert "<table>" in html


def test_site_build_all_pages_quiz_and_mobile_reading_invariants(
    settings: Settings, taxonomy: Taxonomy, public_repo_dir: Path, tmp_path: Path
):
    data_dir = seed_site_public(public_repo_dir, settings)
    credited = data_dir / "articles/20261222-second-article.json"
    article_doc = json.loads(credited.read_text("utf-8"))
    article_doc["credits"] = {
        "author": "first-writer-model",
        "editors": ["editor-model"],
        "planners": ["explorer-model", "planner-model"],
    }
    credited.write_text(json.dumps(article_doc, ensure_ascii=False), "utf-8")
    site_dir = tmp_path / "site-out"
    result = SiteRenderer(settings, taxonomy).render(data_dir, site_dir)
    assert result.article_count == 2
    assert result.broken_links == []

    # 5 page types + 404 + local assets.
    for rel in [
        "index.html",
        "articles/index.html",
        "articles/20261220-first-article/index.html",
        "articles/20261222-second-article/index.html",
        "disciplines/index.html",
        "disciplines/math_natural_sciences/index.html",
        "disciplines/medicine_health/index.html",
        "knowledge/index.html",
        "about/index.html",
        "404.html",
        "static/css/style.css",
        "static/js/site.js",
        "static/vendor/katex/katex.min.css",
        "static/vendor/katex/katex.min.js",
        "static/vendor/katex/contrib/auto-render.min.js",
        "static/vendor/katex/LICENSE",
    ]:
        assert (site_dir / rel).is_file(), rel
    assert any((site_dir / "static/vendor/katex/fonts").glob("*.woff2"))

    index_html = (site_dir / "index.html").read_text("utf-8")
    assert "第二篇测试文章：酶别构与能量景观" in index_html  # latest first
    assert "第一篇测试文章：信息熵与不确定性" in index_html
    assert "最近文章" in index_html and "学科覆盖概览" in index_html
    recent = index_html.split('class="past-issues"', 1)[1].split("</ol>", 1)[0]
    assert "数学与自然科学" in recent and "工程、技术与信息" in recent
    assert 'name="viewport"' in index_html
    assert "articles/20261222-second-article/" in index_html

    art_html = (site_dir / "articles/20261222-second-article/index.html").read_text("utf-8")
    assert "第二篇测试文章：酶别构与能量景观" in art_html
    assert 'id="source-src_' in art_html and "https://doi.org/" in art_html
    assert "基础来源" in art_html and "证据来源" in art_html
    assert "核心概念" in art_html and 'id="concept-' not in art_html  # link target is knowledge
    assert "作者 first-writer-model" in art_html
    assert "编辑 editor-model" in art_html
    assert "策划 explorer-model、planner-model" in art_html
    assert "/knowledge/#concept-" + make_concept_id("自由能") in art_html
    assert 'id="quiz-root"' in art_html
    assert 'data-article-id="20261222-second-article"' in art_html
    assert 'class="quiz-item" data-question-id="q1"' in art_html
    assert 'type="radio" name="answer-q1"' in art_html
    assert 'type="checkbox" name="answer-q2"' in art_html
    for state in ("sure", "guessing", "unknown_unreadable", "unknown_unsolvable"):
        assert f'value="{state}" data-role="confidence"' in art_html
    assert 'value="sure" data-role="confidence" checked' in art_html
    # Answers/explanations are in the DOM only behind hidden containers and are
    # revealed by the local check button; there is no always-open <details>.
    assert '<details class="answer-analysis">' not in art_html
    assert 'class="answer-analysis" data-role="analysis" hidden' in art_html
    assert 'data-role="correct-letters"' in art_html
    assert 'data-correct="true"' in art_html and 'data-correct="false"' in art_html
    assert 'data-role="item-result" hidden' in art_html
    assert 'id="check-answers"' in art_html and 'id="check-result"' in art_html
    assert "仅在本页判卷" in art_html and "不会提交或写入任何仓库" in art_html
    assert "正确答案：" in art_html and "整题解析：" in art_html
    # Two opening difficulty scales, each with all five anchors and a shared
    # payload dimension. One radio is selected at a time by name.
    assert 'data-role="difficulty-ratings"' in art_html
    for dimension, question in (
        ("knowledge", "本文章的选题知识点难度如何？"),
        ("language", "本文章的讲解语言难度如何？"),
    ):
        assert question in art_html
        for value in range(1, 6):
            assert (
                f'name="difficulty-{dimension}" value="{value}" '
                f'data-role="difficulty-rating" data-dimension="{dimension}"'
            ) in art_html
    assert 'id="difficulty-status"' in art_html
    assert 'id="export-feedback"' in art_html and 'id="copy-feedback"' in art_html
    assert "difficulty_ratings" in art_html
    assert "cognitive-engine feedback submit --file" in art_html
    assert "20261220-first-article" in art_html  # prev article link

    articles_html = (site_dir / "articles/index.html").read_text("utf-8")
    assert "2026 年" in articles_html and 'id="filter-keyword"' in articles_html
    assert 'id="filter-discipline"' in articles_html and "data-article-card" in articles_html

    disc_html = (site_dir / "disciplines/index.html").read_text("utf-8")
    assert "医学与健康" in disc_html or "medicine_health" in disc_html
    assert "缓冲区与新兴" in disc_html and "兜底缓冲" in disc_html and "不占选题配重" in disc_html
    phys_html = (site_dir / "disciplines/math_natural_sciences/index.html").read_text("utf-8")
    assert "覆盖统计" in phys_html and "二级基础标签" in phys_html
    assert "下属小类" not in phys_html
    assert "待人工审核" not in phys_html
    buffer_html = (site_dir / "disciplines/buffer_emerging/index.html").read_text("utf-8")
    assert "兜底区" in buffer_html and "不分配目标配重" in buffer_html
    assert "待人工审核" in buffer_html
    assert "第一篇测试文章" in phys_html

    know_html = (site_dir / "knowledge/index.html").read_text("utf-8")
    assert 'id="concept-' + make_concept_id("自由能") + '"' in know_html
    assert 'id="theory-' in know_html and "关键词索引" in know_html
    assert "第一篇测试文章" in know_html

    # CSS mobile / reading experience invariants.
    css = (site_dir / "static/css/style.css").read_text("utf-8")
    assert "--content-width: 44rem" in css
    assert ".feature .cover" in css and ".article-intro" in css
    assert ".issue-link" in css and ".entry-cover" in css
    assert "--page-width: 78rem" in css and "--rail-width: 13.5rem" in css
    assert "line-height: 1.8" in css
    assert "@media (max-width: 640px)" in css
    assert "prefers-color-scheme: dark" in css
    assert "min-height: 44px" in css
    assert "overflow-x: auto" in css

    # JS must be local-only (no network APIs).
    js = (site_dir / "static/js/site.js").read_text("utf-8")
    assert "fetch(" not in js and "XMLHttpRequest" not in js
    assert "confidence_state" in js and "Blob" in js and "download" in js
    # Browser-side Fisher-Yates shuffle, local check bridge, and rating fields.
    assert "Math.random()" in js and "shuffleItemOptions" in js
    assert "checkAnswers" in js and "hideCheckedView" in js
    assert "getDifficultyRatings" in js and "knowledge_difficulty" in js
    assert "language_difficulty" in js and "partialRatingNote" in js
    assert "details" not in js  # no dependency on native disclosure for answer gating
    assert check_site_links(site_dir, base_path=settings.site.base_path) == []
    # Every page lives under the /horizons/ project-page subpath.
    assert re.search(r'href="/horizons/static/css/style\.css\?v=[0-9a-f]{8}"', index_html)
    assert re.search(r'src="/horizons/static/js/site\.js\?v=[0-9a-f]{8}"', index_html)
    assert "/horizons/articles/20261222-second-article/" in index_html
    # Masthead brand is split at the divider: the main-site mark goes to the root domain,
    # while the Horizons mark returns to the Horizons home page.
    assert 'class="brand-origin" href="https://hisoutenshi.uk/"' in index_html
    assert 'class="brand-current" href="/horizons/"' in index_html
    assert '<a class="brand"' not in index_html
    assert '<time datetime="2026-12-22">2026.12.22</time>' in index_html
    assert 'href="/horizons/articles/20261222-second-article/#quiz-root"' in index_html
    assert 'aria-label="第二篇测试文章：酶别构与能量景观"' in index_html
    assert index_html.count('class="issue-link"') == 1
    cover_pattern = r"/horizons/static/img/horizons/[a-z]+\.webp\?v=[0-9a-f]{8}"
    covers = re.findall(cover_pattern, index_html)
    assert len(covers) == len(set(covers)) == 2
    assert re.findall(cover_pattern, art_html) == covers[:1]
    assert re.findall(cover_pattern, articles_html) == covers
    assert art_html.index('id="article-body"') < art_html.index('id="quiz-root"')
    about = (site_dir / "about/index.html").read_text("utf-8")
    seal = about.split('class="hero-seal"', 1)[1].split("</p>", 1)[0]
    assert re.findall(r"<span>(.)</span>", seal) == list("探索日新")
    assert "日出与正午" in about and "正午太阳高度角" in about
    assert 'data-solar-plate="shanghai"' in about and "js-solar-line" in about
    assert ">N</text>" in about and ">S</text>" in about
    assert 'class="js-shadow"' in about and "solarNoonAltitude" in js


def test_cover_rotation_is_stable_and_complete_across_cycles():
    ids = [f"issue-{n}" for n in range(96)]
    sequence = list(_issue_covers(ids).values())
    assets = Path(__file__).resolve().parents[1] / "static/img/horizons"
    names = {p.stem for p in assets.glob("*.webp")}
    assert len(names) == 24
    for start in range(0, len(ids), 24):
        assert set(sequence[start : start + 24]) == names
    for start in range(len(ids) - 3):
        assert len(set(sequence[start : start + 4])) == 4
    assert list(_issue_covers(ids[:53]).values()) == sequence[:53]
    assert list(_issue_covers(ids[::-1]).values()) != sequence


def test_empty_public_data_builds_gracefully(
    settings: Settings, taxonomy: Taxonomy, tmp_path: Path
):
    data_dir = tmp_path / "empty-data"
    # Reuse the repository's initial empty public data files.
    repo_data = Path(__file__).resolve().parents[1] / "data"
    for rel in [
        "articles/index.json",
        "knowledge/concepts.json",
        "knowledge/theories.json",
        "knowledge/keywords.json",
        "exploration/state.json",
        "exploration/candidates.json",
    ]:
        src = repo_data / rel
        dst = data_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(src.read_bytes())
    out = tmp_path / "empty-site"
    result = SiteRenderer(settings, taxonomy).render(data_dir, out)
    assert result.article_count == 0
    index_html = (out / "index.html").read_text("utf-8")
    assert "还没有已发布文章" in index_html
    assert 'class="edition"' not in index_html and "/img/horizons/" not in index_html
    assert (out / "disciplines/index.html").is_file()
    assert (out / "knowledge/index.html").is_file()
    assert check_site_links(out, base_path=settings.site.base_path) == []


def test_share_previews_use_site_logo_and_page_description(
    settings: Settings, taxonomy: Taxonomy, public_repo_dir: Path, tmp_path: Path
):
    settings.site.base_url = "https://preview.example/horizons/"
    settings.site.base_path = "/horizons"
    data_dir = seed_site_public(public_repo_dir, settings)
    article_id = "20261222-second-article"
    article_file = data_dir / "articles" / f"{article_id}.json"
    article = json.loads(article_file.read_text("utf-8"))
    article["summary"] += ' 含有 "引号" 与 < & >。'
    article_file.write_text(json.dumps(article, ensure_ascii=False), "utf-8")
    site_dir = tmp_path / "share-site"
    result = SiteRenderer(settings, taxonomy).render(data_dir, site_dir)

    png = (site_dir / "static/img/share-logo.png").read_bytes()
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    assert (int.from_bytes(png[16:20], "big"), int.from_bytes(png[20:24], "big")) == (512, 512)
    logo_url = f"/horizons/static/img/share-logo.png?v={sha256(png).hexdigest()[:8]}"

    for path in result.pages:
        html = (site_dir / path).read_text("utf-8")
        assert f'rel="apple-touch-icon" href="{logo_url}"' in html
        tags = {
            key: unescape(value)
            for key, value in re.findall(
                r'<meta (?:name|property)="([^"]+)" content="([^"]*)">', html
            )
        }
        if path == "404.html":
            assert "og:image" not in tags
            continue
        assert tags["og:url"] == f"https://preview.example/horizons/{path.removesuffix('index.html')}"
        assert tags["og:image"] == f"https://preview.example{logo_url}"
        assert tags["twitter:card"] == "summary"
        assert tags["og:description"] == tags["description"]
        if path == "index.html":
            assert tags["og:type"] == "website"
            assert tags["og:description"].startswith("每天一篇博物科普")
        elif path == f"articles/{article_id}/index.html":
            assert tags["og:type"] == "article"
            assert tags["og:title"].startswith(article["title"])
            assert tags["og:description"] == article["summary"]


def test_buffer_emerging_renders_pending_unlisted_tags(
    settings: Settings, taxonomy: Taxonomy, public_repo_dir: Path, tmp_path: Path
):
    from cognitive_engine.knowledge.articles import ArticleStore

    data_dir = seed_site_public(public_repo_dir, settings)
    store = ArticleStore(data_dir)
    existing = [
        store.load_article("20261220-first-article"),
        store.load_article("20261222-second-article"),
    ]
    buffer_article = make_article(
        article_id="20261224-buffer-probe",
        publish_date="2026-12-24",
        title="缓冲区待审标签测试文章",
        slug="buffer-probe",
        discipline_ids=["buffer_emerging"],
        subdiscipline_ids=["ai_governance_emerging"],
        keywords=["人工智能治理", "新兴交叉", "缓冲区"],
    )
    store.write_articles_and_index([*existing, buffer_article])

    site_dir = tmp_path / "site-buffer"
    result = SiteRenderer(settings, taxonomy).render(data_dir, site_dir)
    assert result.article_count == 3 and result.broken_links == []
    buffer_html = (site_dir / "disciplines/buffer_emerging/index.html").read_text("utf-8")
    assert "ai_governance_emerging" in buffer_html
    assert "待人工审核" in buffer_html
    assert "1 个待审新标签" in buffer_html
    assert "缓冲区待审标签测试文章" in buffer_html
    assert "待人工审核" not in (
        site_dir / "disciplines/math_natural_sciences/index.html"
    ).read_text("utf-8")
    assert check_site_links(site_dir, base_path=settings.site.base_path) == []


def test_linkcheck_and_privacy_scan_detect_problems(tmp_path: Path):
    site = tmp_path / "site"
    (site / "articles" / "a1").mkdir(parents=True)
    (site / "index.html").write_text(
        '<a href="/articles/a1/">ok</a><a href="/missing/">bad</a>'
        '<a href="/articles/a1/#nope">badfrag</a><a href="https://example.org">ext</a>',
        encoding="utf-8",
    )
    (site / "articles/a1/index.html").write_text(
        '<h1 id="top">a</h1><a href="#top">self</a><a href="/">home</a>', encoding="utf-8"
    )
    broken = check_site_links(site)
    assert len(broken) == 2
    assert any("/missing/" in b for b in broken)
    assert any("#nope" in b for b in broken)

    scan_root = tmp_path / "pub"
    (scan_root / "a").mkdir(parents=True)
    (scan_root / "a/index.html").write_text("hello world", encoding="utf-8")
    assert scan_public_tree(scan_root, secrets=["sk-secretvalue1234567890"]) == []
    (scan_root / "a/leak.json").write_text(
        json.dumps({"k": "sk-secretvalue1234567890", "p": "/Users/me/private-state"}),
        encoding="utf-8",
    )
    violations = scan_public_tree(
        scan_root,
        secrets=["sk-secretvalue1234567890"],
        private_paths=["/Users/me/private-state"],
    )
    joined = " | ".join(violations)
    assert "secret value" in joined and "private state path" in joined
    assert "token-like" in joined


def _seed_public_with_units(root: Path, marker: str) -> None:
    for unit in SWAP_UNITS:
        d = root / unit
        d.mkdir(parents=True, exist_ok=True)
        (d / "marker.txt").write_text(marker, encoding="utf-8")


def _seed_staging(root: Path, run_id: str, marker: str) -> Path:
    staging = root / ".staging" / run_id
    for unit in SWAP_UNITS:
        d = staging / unit
        d.mkdir(parents=True, exist_ok=True)
        (d / "marker.txt").write_text(marker, encoding="utf-8")
    return staging


def test_atomic_publisher_success_rollback_and_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    root = tmp_path / "repo"
    root.mkdir()
    _seed_public_with_units(root, "old")
    staging = _seed_staging(root, "run-ok", "new")
    pub = AtomicPublisher(root)
    manifest = pub.publish(staging, "run-ok")
    assert manifest["status"] == "completed"
    for unit in SWAP_UNITS:
        assert (root / unit / "marker.txt").read_text("utf-8") == "new"
    assert not staging.exists()
    assert not pub.backup_dir("run-ok").exists()

    # Rollback on mid-swap failure.
    _seed_public_with_units(root, "old2")
    staging2 = _seed_staging(root, "run-fail", "new2")
    real_rename = __import__("os").rename
    calls = {"n": 0}

    def flaky_rename(src, dst):
        calls["n"] += 1
        # Allow first 2 units (4 renames: backup+install each); fail once on 3rd unit backup.
        if calls["n"] == 5:
            raise OSError("simulated rename failure")
        return real_rename(src, dst)

    monkeypatch.setattr("cognitive_engine.publishing.atomic.os.rename", flaky_rename)
    with pytest.raises(OSError, match="simulated rename failure"):
        AtomicPublisher(root).publish(staging2, "run-fail")
    monkeypatch.undo()
    for unit in SWAP_UNITS:
        assert (root / unit / "marker.txt").read_text("utf-8") == "old2", unit
    bdir = root / ".backup" / "run-fail"
    manifest_fail = json.loads((bdir / "manifest.json").read_text("utf-8"))
    assert manifest_fail["status"] == "rolled_back"
    assert staging2.exists()

    # Crash recovery: simulate leftover committing backup with 2 installed units.
    root2 = tmp_path / "repo2"
    root2.mkdir()
    _seed_public_with_units(root2, "old")
    run_id = "run-crash"
    bdir2 = root2 / ".backup" / run_id
    bdir2.mkdir(parents=True)
    staging3 = root2 / ".staging" / run_id
    for unit in SWAP_UNITS:
        (staging3 / unit).mkdir(parents=True)
        (staging3 / unit / "marker.txt").write_text("new", encoding="utf-8")
    events = []
    for idx, unit in enumerate(SWAP_UNITS):
        events.append({"event": "backup_start", "unit": unit})
        (bdir2 / unit).parent.mkdir(parents=True, exist_ok=True)
        __import__("os").rename(root2 / unit, bdir2 / unit)
        events.append({"event": "backup_done", "unit": unit, "existed": True})
        events.append({"event": "install_start", "unit": unit})
        if idx < 2:
            __import__("os").rename(staging3 / unit, root2 / unit)
            events.append({"event": "install_done", "unit": unit})
    (bdir2 / "journal.jsonl").write_text(
        "\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8"
    )
    atomic_write_json(
        bdir2 / "manifest.json",
        {"run_id": run_id, "status": "committing", "units": list(SWAP_UNITS)},
        private=False,
    )
    recovered = recover_if_needed(root2)
    assert recovered == [run_id]
    for unit in SWAP_UNITS:
        assert (root2 / unit / "marker.txt").read_text("utf-8") == "old", unit
    assert not bdir2.exists()
    assert not staging3.exists()


def test_cli_offline_dry_run_preview_build_site_and_local_server(
    tmp_path: Path, config_dir: Path, capsys: pytest.CaptureFixture[str]
):
    public_root = tmp_path / "public-repo"
    public_root.mkdir()
    # Initial empty public data files (copied from repo data/).
    repo_data = Path(__file__).resolve().parents[1] / "data"
    for rel in [
        "articles/index.json",
        "knowledge/concepts.json",
        "knowledge/theories.json",
        "knowledge/keywords.json",
        "exploration/state.json",
        "exploration/candidates.json",
    ]:
        dst = public_root / "data" / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes((repo_data / rel).read_bytes())
    private_dir = tmp_path / "private-state"
    private_dir.mkdir()

    rc = cli_main(
        [
            "run",
            "--dry-run",
            "--config-dir",
            str(config_dir),
            "--public-repo-root",
            str(public_root),
            "--private-state-dir",
            str(private_dir),
            "--target-date",
            "2026-12-24",
        ]
    )
    out = capsys.readouterr().out
    payload = json.loads(out)
    assert rc == 0, out
    assert payload["status"] == "completed"
    assert payload["dry_run"] is True and payload["published"] is False
    assert payload["mode"] == "offline_mock_dry_run"
    assert payload["preview_site_relpath"].endswith("dry_run_preview/site")
    preview_site = private_dir / payload["preview_site_relpath"]
    assert (preview_site / "index.html").is_file()
    article_id = payload["selected_article_id"]
    assert (preview_site / "articles" / article_id / "index.html").is_file()
    # Public repo must remain untouched by offline dry-run (no site/, no new articles).
    assert not (public_root / "site").exists()
    assert not ArticleStore(public_root / "data").list_article_ids_on_disk()

    # build-site on a seeded temp public data dir.
    site_public = tmp_path / "site-public"
    site_public.mkdir()
    settings = load_settings(config_dir=config_dir, environ={})
    data_dir = seed_site_public(site_public, settings)
    site_out = tmp_path / "built-site"
    rc2 = cli_main(
        [
            "build-site",
            "--config-dir",
            str(config_dir),
            "--public-data-dir",
            str(data_dir),
            "--output-dir",
            str(site_out),
        ]
    )
    payload2 = json.loads(capsys.readouterr().out)
    assert rc2 == 0 and payload2["ok"] is True and payload2["article_count"] == 2
    assert (site_out / "index.html").is_file()

    # Local read-only server (127.0.0.1 only; GET ok, POST rejected).
    from cognitive_engine.publishing.server import make_server

    with pytest.raises(ValueError):
        make_server(site_out, host="0.0.0.0", port=0)
    server = make_server(site_out, port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        r = httpx.get(f"http://127.0.0.1:{port}/", timeout=5)
        assert r.status_code == 200 and "第二篇测试文章" in r.text
        r2 = httpx.get(f"http://127.0.0.1:{port}/articles/20261220-first-article/", timeout=5)
        assert r2.status_code == 200 and "第一篇测试文章" in r2.text
        r3 = httpx.get(f"http://127.0.0.1:{port}/static/vendor/katex/katex.min.css", timeout=5)
        assert r3.status_code == 200
        r4 = httpx.post(f"http://127.0.0.1:{port}/", content=b"x", timeout=5)
        assert r4.status_code == 405
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def test_feedback_cli_submit_list_review_and_idempotent(
    tmp_path: Path,
    config_dir: Path,
    capsys: pytest.CaptureFixture[str],
):
    public_root = tmp_path / "public-repo"
    public_root.mkdir()
    data_dir = seed_site_public(public_root, load_settings(config_dir=config_dir, environ={}))
    private_dir = tmp_path / "private-state"
    private_dir.mkdir()
    article = ArticleStore(data_dir).load_article("20261220-first-article")
    q1, q2, q3 = article.questions[0], article.questions[1], article.questions[2]
    # q1 single choice wrong (sure), q2 multiple guessing (zero weight), q3 unknown_unreadable
    wrong_opt = next(o.option_id for o in q1.options if o.option_id not in q1.correct_option_ids)
    submission = {
        "format_version": 1,
        "article_id": article.article_id,
        "exported_at": "2026-12-24T08:00:00Z",
        "responses": [
            {
                "question_id": q1.question_id,
                "confidence_state": "sure",
                "selected_option_ids": [wrong_opt],
            },
            {
                "question_id": q2.question_id,
                "confidence_state": "guessing",
                "selected_option_ids": list(q2.correct_option_ids),
            },
            {
                "question_id": q3.question_id,
                "confidence_state": "unknown_unreadable",
                "selected_option_ids": [],
            },
        ],
    }
    sub_path = tmp_path / "feedback.json"
    sub_path.write_text(json.dumps(submission, ensure_ascii=False), encoding="utf-8")
    common = [
        "--config-dir",
        str(config_dir),
        "--public-repo-root",
        str(public_root),
        "--public-data-dir",
        str(data_dir),
        "--private-state-dir",
        str(private_dir),
    ]
    rc = cli_main(["feedback", "submit", "--file", str(sub_path), *common])
    payload = json.loads(capsys.readouterr().out)
    assert rc == 0 and payload["ok"] is True
    assert payload["applied_new"] is True and payload["profile_updated"] is True
    by_q = {r["question_id"]: r for r in payload["results"]}
    assert by_q["q1"]["is_correct"] is False and by_q["q1"]["applied_to_profile"] is True
    assert by_q["q2"]["is_correct"] is True and by_q["q2"]["weight_applied"] == 0.0
    assert by_q["q3"]["is_correct"] is None
    assert by_q["q3"]["weight_applied"] == 0.0
    assert len(payload["review"]) == 3  # only answered questions

    # Duplicate submission -> idempotent, no profile rewrite.
    rc_dup = cli_main(["feedback", "submit", "--file", str(sub_path), *common])
    payload_dup = json.loads(capsys.readouterr().out)
    assert rc_dup == 0 and payload_dup["applied_new"] is False
    assert payload_dup["feedback_id"] == payload["feedback_id"]

    rc_list = cli_main(["feedback", "list", *common])
    listed = json.loads(capsys.readouterr().out)
    assert rc_list == 0 and listed["count"] == 1
    assert listed["feedback_ids"] == [payload["feedback_id"]]

    rc_rev = cli_main(["feedback", "review", "--article-id", article.article_id, *common])
    reviewed = json.loads(capsys.readouterr().out)
    assert rc_rev == 0 and len(reviewed["review"]) == len(article.questions)
    assert reviewed["review"][0]["explanation_source"] == "pre_generated_at_question_time"
