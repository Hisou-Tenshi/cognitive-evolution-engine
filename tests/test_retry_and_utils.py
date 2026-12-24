from __future__ import annotations

import json
import os
from datetime import UTC, datetime

import pytest

from cognitive_engine.core.errors import FatalError, RetryableError
from cognitive_engine.core.retry import run_with_retries
from cognitive_engine.utils.ids import (
    clean_slug,
    make_article_id,
    make_run_id,
    make_source_id,
)
from cognitive_engine.utils.jsonio import atomic_write_json, hash_object, read_json
from cognitive_engine.utils.text import estimate_tokens, normalize_keyword, truncate_to_token_budget
from cognitive_engine.utils.time import local_date_str, to_iso_z


def test_retry_only_transient_and_bounded_attempts() -> None:
    calls = []
    sleeps = []
    events = []

    def flaky():
        calls.append(1)
        if len(calls) < 3:
            raise RetryableError("temporary")
        return "done"

    result = run_with_retries(
        flaky,
        max_retries=3,
        base_delay_seconds=1.0,
        sleep=sleeps.append,
        on_retry=lambda n, e, d: events.append((n, d)),
    )
    assert result == "done"
    assert len(calls) == 3
    assert len(sleeps) == 2
    assert len(events) == 2

    # Non-retryable errors propagate immediately.
    fatal_calls = []

    def always_fatal():
        fatal_calls.append(1)
        raise FatalError("no")

    with pytest.raises(FatalError):
        run_with_retries(always_fatal, max_retries=5, sleep=sleeps.append)
    assert len(fatal_calls) == 1

    # Hard safety clamp: max_retries=999 never loops forever (<= 11 attempts).
    many = []

    def always_retry():
        many.append(1)
        raise RetryableError("x")

    with pytest.raises(RetryableError):
        run_with_retries(always_retry, max_retries=999, sleep=lambda _: None)
    assert len(many) == 11


def test_keyword_normalization_and_token_budget() -> None:
    assert normalize_keyword("  Ｉｎｆｏｒｍａｔｉｏｎ \n Ｅｎｔｒｏｐｙ ") == "information entropy"
    assert normalize_keyword("信息熵") == "信息熵"
    cjk_est = estimate_tokens("信息熵是度量不确定性的物理量")
    ascii_est = estimate_tokens("abcdefghij")
    assert cjk_est > ascii_est

    long_text = "信息熵" * 500
    cut = truncate_to_token_budget(long_text, 50)
    assert 0 < len(cut) < len(long_text)
    assert estimate_tokens(cut) <= 50
    assert truncate_to_token_budget("short", 100) == "short"
    assert truncate_to_token_budget("short", 0) == ""


def test_ids_slug_collision_and_source_normalization() -> None:
    assert clean_slug("Information Entropy & Physics!!") == "information-entropy-physics"
    assert clean_slug("纯中文标题") == ""
    rid = make_run_id(datetime(2026, 12, 24, 5, 30, tzinfo=UTC))
    assert rid.startswith("20261224T053000Z-") and len(rid) == 23

    aid1 = make_article_id("2026-12-25", "My Topic", existing_ids=[])
    aid2 = make_article_id("2026-12-25", "My Topic", existing_ids=[aid1])
    assert aid1 == "20261225-my-topic"
    assert aid2 == "20261225-my-topic-2"

    fallback = make_article_id("2026-12-25", "中文提示", title="纯中文", existing_ids=[])
    assert fallback.startswith("20261225-")

    s1 = make_source_id("https://doi.org/10.1234/ABCD", doi="https://doi.org/10.1234/abcd")
    s2 = make_source_id("https://example.com/other", doi="10.1234/ABCD")
    assert s1 == s2


def test_atomic_json_write_integrity_and_failure_cleanup(tmp_path, monkeypatch) -> None:
    target = tmp_path / "state.json"
    atomic_write_json(target, {"title": "中文", "n": 1}, private=True)
    assert read_json(target) == {"title": "中文", "n": 1}
    assert target.stat().st_mode & 0o777 == 0o600

    # Simulate crash during os.replace: original file remains intact and tmp files cleaned.
    real_replace = os.replace

    def boom(src, dst):
        raise OSError("simulated crash")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError, match="simulated crash"):
        atomic_write_json(target, {"title": "changed", "n": 2})
    monkeypatch.setattr(os, "replace", real_replace)
    assert read_json(target) == {"title": "中文", "n": 1}
    leftovers = [p for p in tmp_path.iterdir() if p.name.endswith(".tmp")]
    assert leftovers == []
    assert json.loads(target.read_text(encoding="utf-8"))["n"] == 1

    # Unserializable input fails before touching original.
    with pytest.raises(TypeError):
        atomic_write_json(target, {"bad": {1, 2}})
    assert read_json(target)["n"] == 1
    assert hash_object({"b": 2, "a": 1}) == hash_object({"a": 1, "b": 2})


def test_timezone_date_conversion() -> None:
    dt = datetime(2026, 12, 24, 17, 30, tzinfo=UTC)
    assert local_date_str(dt, "UTC") == "2026-12-24"
    assert local_date_str(dt, "Asia/Shanghai") == "2026-12-25"
    assert to_iso_z(dt) == "2026-12-24T17:30:00Z"
