"""Offline regressions for Writer slots, Commons metadata and static rendering."""

import json
from urllib.parse import parse_qs

import httpx
import pytest
from jsonschema import Draft202012Validator
from pydantic import ValidationError
from tests.factories import make_article
from tests.test_pipeline_phase4 import DATE, MockRouter, make_pipeline
from tests.workflow_helpers import user_json

from cognitive_engine.core import pipeline
from cognitive_engine.core.config import load_disciplines
from cognitive_engine.publishing.markdown_render import (
    render_markdown_with_citations,
    valid_visual_paragraphs,
)
from cognitive_engine.publishing.renderer import SiteRenderer
from cognitive_engine.research.commons import resolve_visuals
from cognitive_engine.schemas.article import Article
from cognitive_engine.schemas.common import RunStatus
from cognitive_engine.schemas.visuals import (
    CommonsImage,
    Diagram,
    ImageRequest,
    prose_length,
    validate_slots,
)
from cognitive_engine.schemas.workflow import DraftArticle
from cognitive_engine.selection.taxonomy import Taxonomy

ENV = {"WIKIMEDIA_KEY": "client-id-sample", "WIKIMEDIA_SECRET": "client-secret-sample"}
PHOTO = ImageRequest(id="moon", kind="commons", title="月食", query="lunar eclipse")
SLOT = "[[visual:moon]]"
CC = "https://creativecommons.org/licenses/by-sa/4.0/"


def page(**metadata):
    fields = {
        "Artist": '<a href="javascript:void(0)">A &amp; B</a>',
        "Attribution": "© Example Lab",
        "Credit": "Own work",
        "LicenseShortName": "CC BY-SA 4.0",
        "LicenseUrl": CC,
        "Copyrighted": "True",
        **metadata,
    }
    info = {
        "mime": "image/jpeg",
        "descriptionurl": "https://commons.wikimedia.org/wiki/File:Lunar_eclipse.jpg",
        "thumburl": "https://thumb.wikimedia.org/wikipedia/commons/thumb/a/ab/960px-moon.jpg",
        "thumbwidth": 960,
        "thumbheight": 640,
        "extmetadata": {k: {"value": v} for k, v in fields.items()},
    }
    return {"title": "File:Lunar eclipse.jpg", "imageinfo": [info], "index": 1}


def transport(calls, *pages, status=200, error=None):
    def handle(request):
        calls.append(request.method)
        assert "github.com/Hisou-Tenshi" in request.headers["user-agent"]
        if request.method == "POST":
            assert str(request.url) == "https://meta.wikimedia.org/w/rest.php/oauth2/access_token"
            assert parse_qs(request.content.decode()) == {
                "client_id": [ENV["WIKIMEDIA_KEY"]],
                "client_secret": [ENV["WIKIMEDIA_SECRET"]],
                "grant_type": ["client_credentials"],
            }
            return httpx.Response(200, json={"access_token": "private-bearer"})
        assert request.url.host == "commons.wikimedia.org" and request.url.path == "/w/api.php"
        assert request.headers["Authorization"] == "Bearer private-bearer"
        assert request.url.params["gsrnamespace"] == "6"
        assert request.url.params["maxlag"] == "5"
        assert "extmetadata" in request.url.params["iiprop"]
        data = {"error": {"code": error}} if error else {"query": {"pages": pages}}
        return httpx.Response(status, json=data)

    return httpx.MockTransport(handle)


def test_visual_slot_contract_and_sanitizer():
    validate_slots(SLOT, [PHOTO])
    for body, specs in [
        (SLOT, []),
        ("正文" + SLOT, [PHOTO]),
        (SLOT, [PHOTO, PHOTO]),
        (SLOT + "\n\n" + SLOT, [PHOTO]),
        ("[[visual:abc]]", [PHOTO]),
    ]:
        with pytest.raises(ValueError):
            validate_slots(body, specs)
    with pytest.raises(ValidationError):
        ImageRequest(**PHOTO.model_dump(), thumbnail="https://other.test/x")
    with pytest.raises(ValidationError):
        ImageRequest(**{**PHOTO.model_dump(), "query": "https://other.test/x"})
    assert not valid_visual_paragraphs(f"```\n\n{SLOT}\n\n```")
    assert prose_length("正文\n\n" + SLOT) == 2
    assert "<img" not in render_markdown_with_citations("![x](https://other.test/) <img src=x>")


@pytest.mark.parametrize("value", [None, -2, True, "50%", float("nan"), float("inf"), 0])
def test_bars_require_safe_scale(value):
    with pytest.raises(ValidationError):
        Diagram(
            kind="bars",
            id="a",
            title="可比",
            source_id="src_000000000001",
            unit="米",
            items=[{"label": "x", "value": 0}, {"label": "y", "value": value}],
        )


@pytest.mark.parametrize(
    "fields",
    [
        {"LicenseUrl": "https://example.com/"},
        {"LicenseShortName": "CC BY-NC 4.0"},
        {"Artist": ""},
        {"Attribution": "Extra", "Restrictions": "personality rights"},
        {"LicenseShortName": "Public domain", "LicenseUrl": ""},
        {"LicenseUrl": ""},
    ],
)
def test_refuse_ambiguous_metadata(fields):
    body, result = resolve_visuals(
        "正文\n\n" + SLOT, [PHOTO], ENV, transport=transport([], page(**fields))
    )
    assert body == "正文" and result == []


@pytest.mark.parametrize(
    ("status", "code"), [(429, None), (503, None), (200, "maxlag"), (200, "ratelimited")]
)
def test_stop_on_backpressure(status, code):
    calls = []
    other = ImageRequest(id="sun", kind="commons", title="太阳", query="sun")
    for env in [{}, ENV]:
        body, result = resolve_visuals(
            SLOT + "\n\n[[visual:sun]]",
            [PHOTO, other],
            env,
            transport=transport(calls, status=status, error=code),
        )
        assert not body and result == []
    assert calls == ["POST", "GET"]


def test_skip_unsafe_candidates_and_support_public_domain():
    bad = page()
    bad["imageinfo"][0]["thumburl"] = "https://thumb.wikimedia.org.attacker.test/test.jpg"
    good = page(LicenseShortName="Public domain", Copyrighted="False", LicenseUrl="")
    unrelated = {**page(), "title": "File:Solar eclipse.jpg"}
    _, images = resolve_visuals(SLOT, [PHOTO], ENV, transport=transport([], bad, unrelated, good))
    assert len(images) == 1 and images[0].license == "Public domain"


def test_diagrams_are_escaped_and_ordered(settings):
    a = make_article()
    specs = []
    for kind in ("bars", "compare", "steps", "explore"):
        items = [
            {"label": "甲", "detail": "<script>evil()</script>"},
            {"label": "乙", "detail": "描述"},
        ]
        if kind == "bars":
            items[0]["value"], items[1]["value"] = 3, 6
        specs.append(
            Diagram(
                id=kind,
                kind=kind,
                title="图解",
                source_id=a.sources[0].source_id,
                items=items,
                unit="米" if kind == "bars" else "",
            )
        )
    with pytest.raises(ValueError, match="source"):
        validate_slots("[[visual:bars]]", specs[:1])
    body = a.body_markdown + "\n\n" + "\n\n".join(f"[[visual:{v.id}]]" for v in specs)
    art = Article.model_validate({**a.model_dump(), "body_markdown": body, "visuals": specs[::-1]})
    renderer = SiteRenderer(settings, Taxonomy(load_disciplines()))
    html = renderer._article_detail_view(
        art, concepts_by_id={}, prev_article=None, next_article=None
    )["body_html"]
    assert html.index("visual-bars") < html.index("visual-compare") < html.index("visual-steps")
    assert 'width="50.0%"' in html and 'type="range"' in html and "来源 [1]" in html
    assert "<script>" not in html and "&lt;script&gt;" in html
    assert "[[visual:" not in html


@pytest.mark.parametrize(
    ("unit", "high", "widths"),
    [
        ("%", 76.8, ["20.8", "76.8"]),
        ("％", 76.8, ["20.8", "76.8"]),
        ("%", 160, ["13.0", "100.0"]),
        ("米", 52, ["40.0", "100.0"]),
    ],
)
def test_bar_scale(settings, unit, high, widths):
    renderer = SiteRenderer(settings, Taxonomy(load_disciplines()))
    chart = Diagram(
        kind="bars",
        id="rates",
        title="比例比较",
        source_id="src_000000000001",
        unit=unit,
        items=[{"label": "甲", "value": 20.8}, {"label": "乙", "value": high}],
    )
    html = renderer.env.get_template("_visual.html").render(v=chart, number=1, source_number=1)
    for width in widths:
        assert f'<rect width="{width}%"' in html


def test_review_to_publication(
    monkeypatch, settings, public_repo_dir, private_state_dir, repo_root
):
    calls = []

    class Router(MockRouter):
        def _handle(self, call_index, stage, messages, response_model):
            result = super()._handle(call_index, stage, messages, response_model)
            if stage == "writer":
                assert user_json(messages)["commons_configured"]
                assert all(value not in str(messages) for value in ENV.values())
                draft = DraftArticle.model_validate(
                    {
                        **result.model_dump(),
                        "body_markdown": result.body_markdown + "\n\n" + SLOT,
                        "visuals": [PHOTO],
                    }
                )
                schema = json.loads((repo_root / "schemas/draft_article.schema.json").read_text())
                Draft202012Validator(schema).validate(draft.model_dump(mode="json"))
                return draft
            if stage == "reviewer":
                assert not calls and user_json(messages)["draft"]["visuals"] == [PHOTO.model_dump()]
            return result

    settings._environ.update(ENV)
    monkeypatch.setattr(
        pipeline,
        "resolve_visuals",
        lambda body, visuals, env: resolve_visuals(
            body, visuals, env, transport=transport(calls, page())
        ),
    )
    pipe = make_pipeline(settings, public_repo_dir, private_state_dir, Router())
    result = pipe.run(target_date=DATE, dry_run=False)
    assert result.status == RunStatus.COMPLETED
    assert calls == ["POST", "GET"]
    aid = result.selected_article_id
    raw = (public_repo_dir / f"data/articles/{aid}.json").read_text()
    art = Article.model_validate_json(raw)
    schema = json.loads((repo_root / "schemas/article.schema.json").read_text())
    Draft202012Validator(schema).validate(json.loads(raw))
    assert isinstance(art.visuals[0], CommonsImage)
    html = (public_repo_dir / f"site/articles/{aid}/index.html").read_text()
    assert 'loading="lazy"' in html and 'referrerpolicy="no-referrer"' in html
    assert "A &amp; B" in html and "© Example Lab" in html and CC in html
    assert SLOT not in html and "javascript:void" not in html
    for secret in [*ENV.values(), "private-bearer", '"query"', "data:image/"]:
        assert secret not in raw + html
    assert not list(public_repo_dir.rglob("*.jpg"))
