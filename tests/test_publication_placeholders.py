"""Regression tests for the publication placeholder gate."""

from __future__ import annotations

import pytest

from cognitive_engine.publishing.publication import find_placeholder_marker


@pytest.mark.parametrize(
    "text",
    [
        r"因此 $\underbrace{2 \times 2 \times \cdots \times 2}_{n\text{ 个}}=2^n$ 种串。",
        r"$\frac{{a+b}}{{c}}$",
        r"$\left\{\left\{x\right\}\right\}$",
    ],
)
def test_latex_braces_are_not_placeholder_markers(text: str) -> None:
    assert find_placeholder_marker(text) is None


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("# {{title}}", "{{title}}"),
        ("摘要：{{ article_summary }}", "{{ article_summary }}"),
        ("{{文章标题}}", "{{文章标题}}"),
        ("{{page.body|safe}}", "{{page.body|safe}}"),
        ("TODO: finish this paragraph", "TODO:"),
        ("PLACEHOLDER remains", "PLACEHOLDER"),
        ("[待补充]", "[待补充]"),
        ("Lorem ipsum dolor", None),
        ("LOREM IPSUM dolor", "LOREM IPSUM"),
    ],
)
def test_template_tokens_and_editor_placeholders_are_detected(
    text: str, expected: str | None
) -> None:
    assert find_placeholder_marker(text) == expected
