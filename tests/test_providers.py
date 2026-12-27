from __future__ import annotations

import json
import math
import traceback

import httpx
import pytest
from pydantic import BaseModel, ConfigDict, ValidationError, model_validator

from cognitive_engine.core.budget import BudgetGuard, BudgetLimits
from cognitive_engine.core.config import EmbeddingSettings, LLMSettings, load_settings
from cognitive_engine.core.errors import (
    BudgetExceededError,
    ConfigError,
    FatalError,
    ModelRefusalError,
    RetryableError,
    SchemaValidationError,
)
from cognitive_engine.providers.mock import HashingMockEmbedding, ScriptedMockLLM
from cognitive_engine.providers.openai_compatible import (
    OpenAICompatibleEmbeddingProvider,
    OpenAICompatibleLLMProvider,
    _summarize_validation_error,
)


class SampleSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str
    score: float


def test_validation_summary_keeps_constraint_without_echoing_rejected_value() -> None:
    class LengthChecked(BaseModel):
        objective: str

        @model_validator(mode="after")
        def objective_limit(self) -> LengthChecked:
            if len(self.objective) > 120:
                raise ValueError(f"objective item length must be 5..120: {self.objective!r}")
            return self

    private_sentinel = "PRIVATE_MODEL_TEXT_" * 12
    with pytest.raises(ValidationError) as caught:
        LengthChecked.model_validate({"objective": private_sentinel})

    summary = _summarize_validation_error(caught.value)
    assert summary == "<model>:value_error:objective item length must be 5..120"
    assert private_sentinel not in summary


def test_validation_repair_hint_names_the_violated_length_limit() -> None:
    class LengthChecked(BaseModel):
        objective: str

        @model_validator(mode="after")
        def objective_limit(self) -> LengthChecked:
            if len(self.objective) > 120:
                raise ValueError(f"objective item length must be 5..120: {self.objective!r}")
            return self

    requests: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        oversized = "过长的学习目标" * 20
        return httpx.Response(200, json=_chat_payload(json.dumps({"objective": oversized})))

    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = OpenAICompatibleLLMProvider(
        _llm_settings(schema_parse_retries=1), http_client=client
    )
    with pytest.raises(SchemaValidationError, match="objective item length must be 5..120"):
        provider.complete_structured(
            [{"role": "user", "content": "Return one concise objective."}],
            LengthChecked,
            stage="learning_plan",
        )

    assert len(requests) == 2
    repair_hint = requests[1]["messages"][-1]["content"]
    assert "<model>:value_error:objective item length must be 5..120" in repair_hint
    assert "过长的学习目标过长的学习目标" not in repair_hint


def _chat_payload(content: str, include_usage: bool = True) -> dict:
    body = {
        "model": "gateway-model",
        "choices": [{"message": {"role": "assistant", "content": content}}],
    }
    if include_usage:
        body["usage"] = {"prompt_tokens": 50, "completion_tokens": 20, "total_tokens": 70}
    return body


def _llm_settings(**kwargs) -> LLMSettings:
    base = {
        "model": "test-model",
        "base_url": "https://llm.test/v1",
        "max_retries": 2,
        "schema_parse_retries": 1,
        "supports_json_schema": True,
        "temperature": 0.4,
        "max_output_tokens": 500,
    }
    base.update(kwargs)
    return LLMSettings.model_validate(base)


def _budget() -> BudgetGuard:
    return BudgetGuard(
        BudgetLimits(
            max_total_llm_calls=20,
            max_total_tokens=100000,
            max_cost_usd=5.0,
            per_stage_max_calls={"writer": 10},
        )
    )


def test_llm_success_and_budget_accounting() -> None:
    seen_bodies = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen_bodies.append(body)
        return httpx.Response(
            200,
            json=_chat_payload('{"title": "信息熵", "score": 0.9}'),
            headers={"x-request-id": "req-1"},
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    budget = _budget()
    provider = OpenAICompatibleLLMProvider(_llm_settings(), budget=budget, http_client=client)
    result = provider.complete_structured(
        [{"role": "user", "content": "生成 JSON"}], SampleSchema, stage="writer"
    )
    assert result.data.title == "信息熵"
    assert result.data.score == pytest.approx(0.9)
    assert result.response_format_mode == "json_schema"
    assert seen_bodies[0]["response_format"]["type"] == "json_schema"
    assert seen_bodies[0]["temperature"] == pytest.approx(0.4)
    assert budget.ledger.total_llm_calls == 1
    assert budget.ledger.total_tokens == 70


def test_llm_temperature_none_and_api_key_header_behavior() -> None:
    seen_headers = []
    seen_bodies = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append(dict(request.headers))
        seen_bodies.append(json.loads(request.content))
        return httpx.Response(200, json=_chat_payload('{"title":"a","score":1}'))

    client = httpx.Client(transport=httpx.MockTransport(handler))
    no_key = OpenAICompatibleLLMProvider(
        _llm_settings(temperature=None, api_key=None), http_client=client
    )
    no_key.complete_structured([{"role": "user", "content": "hi"}], SampleSchema, stage="s")
    assert "temperature" not in seen_bodies[0]
    assert "authorization" not in seen_headers[0]

    from pydantic import SecretStr

    with_key = OpenAICompatibleLLMProvider(
        _llm_settings(api_key=SecretStr("secret-abc-123")), http_client=client
    )
    with_key.complete_structured([{"role": "user", "content": "hi"}], SampleSchema, stage="s")
    assert seen_headers[1]["authorization"] == "Bearer secret-abc-123"


def test_llm_response_format_fallback_chain() -> None:
    modes_seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        rf = body.get("response_format")
        rf_type = rf["type"] if rf else "none"
        modes_seen.append(rf_type)
        if rf_type in {"json_schema", "json_object"}:
            return httpx.Response(400, json={"error": {"message": "response_format unsupported"}})
        # Prompt-only mode: assert schema was injected into a system message.
        assert body["messages"][0]["role"] == "system"
        assert "JSON Schema" in body["messages"][0]["content"]
        return httpx.Response(200, json=_chat_payload('{"title":"fallback","score":0.5}'))

    client = httpx.Client(transport=httpx.MockTransport(handler))
    budget = _budget()
    provider = OpenAICompatibleLLMProvider(_llm_settings(), budget=budget, http_client=client)
    result = provider.complete_structured(
        [{"role": "user", "content": "x"}], SampleSchema, stage="writer"
    )
    assert modes_seen == ["json_schema", "json_object", "none"]
    assert result.response_format_mode == "prompt"
    assert result.data.title == "fallback"
    # HTTP 400 rejections are not billable completions; only the HTTP 200 is recorded.
    assert budget.ledger.total_llm_calls == 1


def test_llm_non_schema_400_does_not_trigger_format_fallback() -> None:
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(json.loads(request.content))
        return httpx.Response(400, json={"error": {"message": "context length exceeded"}})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = OpenAICompatibleLLMProvider(_llm_settings(), http_client=client)
    with pytest.raises(FatalError, match="HTTP 400") as exc_info:
        provider.complete_structured([{"role": "user", "content": "x"}], SampleSchema, stage="s")
    assert len(calls) == 1
    assert "context length exceeded" not in str(exc_info.value)


def test_llm_structured_tolerates_control_chars_and_fails_fast_on_length_truncation() -> None:
    # Raw newline inside a JSON string is invalid strict JSON but common from real models.
    raw = '{"title":"line1\nline2","score":0.5}'.replace("\\n", "\n")

    def ok_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_chat_payload(raw))

    ok_client = httpx.Client(transport=httpx.MockTransport(ok_handler))
    provider = OpenAICompatibleLLMProvider(_llm_settings(), http_client=ok_client)
    res = provider.complete_structured(
        [{"role": "user", "content": "x"}], SampleSchema, stage="writer"
    )
    assert "line1" in res.data.title and "line2" in res.data.title

    # finish_reason=length with truncated/empty content -> FatalError (no wasteful repair retry).
    calls = []

    def trunc_handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        payload = _chat_payload("")
        payload["choices"][0]["finish_reason"] = "length"
        return httpx.Response(200, json=payload)

    trunc_client = httpx.Client(transport=httpx.MockTransport(trunc_handler))
    trunc_provider = OpenAICompatibleLLMProvider(_llm_settings(), http_client=trunc_client)
    with pytest.raises(FatalError, match="max_output_tokens"):
        trunc_provider.complete_structured(
            [{"role": "user", "content": "x"}], SampleSchema, stage="writer"
        )
    assert len(calls) == 1


def test_llm_structured_salvages_unescaped_quotes_inside_prose() -> None:
    # Observed from a real model: literal ASCII quotes inside a Chinese string value.
    raw = '{"title":"读者弄懂"粮食自燃"这件事","score":0.8}'
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(200, json=_chat_payload(raw))

    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = OpenAICompatibleLLMProvider(_llm_settings(), http_client=client)
    result = provider.complete_structured(
        [{"role": "user", "content": "x"}], SampleSchema, stage="writer"
    )
    assert result.data.title == '读者弄懂"粮食自燃"这件事'
    assert result.data.score == 0.8
    assert len(calls) == 1


def test_llm_structured_strips_extra_forbidden_keys_from_real_models() -> None:
    from pydantic import BaseModel, ConfigDict

    class _Item(BaseModel):
        model_config = ConfigDict(extra="forbid")
        name: str

    class _Outer(BaseModel):
        model_config = ConfigDict(extra="forbid")
        items: list[_Item]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=_chat_payload(
                '{"items":[{"name":"a","extra_item":1}],"extra_top":2,"candidates":[]}'
            ),
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = OpenAICompatibleLLMProvider(_llm_settings(), http_client=client)
    res = provider.complete_structured(
        [{"role": "user", "content": "x"}], _Outer, stage="explorer_hints"
    )
    assert [i.name for i in res.data.items] == ["a"]

    # Non-extra validation errors are still rejected (never masked).
    def bad_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_chat_payload('{"items":[{"wrong":1}]}'))

    bad_client = httpx.Client(transport=httpx.MockTransport(bad_handler))
    bad_provider = OpenAICompatibleLLMProvider(_llm_settings(), http_client=bad_client)
    with pytest.raises(SchemaValidationError):
        bad_provider.complete_structured(
            [{"role": "user", "content": "x"}], _Outer, stage="explorer_hints"
        )

    # Extraneous keys mixed with another error: drop only extras, then let the genuine
    # missing/type error surface. A valid payload with surplus extras succeeds.
    def mixed_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json=_chat_payload('{"items":[{"name":"a","extra":1}],"extra_top":2}')
        )

    mixed_client = httpx.Client(transport=httpx.MockTransport(mixed_handler))
    mixed_provider = OpenAICompatibleLLMProvider(_llm_settings(), http_client=mixed_client)
    assert [
        i.name
        for i in mixed_provider.complete_structured(
            [{"role": "user", "content": "x"}], _Outer, stage="explorer_hints"
        ).data.items
    ] == ["a"]


def test_llm_markdown_fence_and_schema_repair_retry() -> None:
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(json.loads(request.content))
        if len(calls) == 1:
            return httpx.Response(200, json=_chat_payload("this is not valid json"))
        assert any("failed validation" in m["content"] for m in calls[-1]["messages"])
        return httpx.Response(
            200, json=_chat_payload('```json\n{"title": "ok", "score": 0.7}\n```')
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    budget = _budget()
    provider = OpenAICompatibleLLMProvider(_llm_settings(), budget=budget, http_client=client)
    result = provider.complete_structured(
        [{"role": "user", "content": "x"}], SampleSchema, stage="writer"
    )
    assert result.data.title == "ok"
    assert len(calls) == 2
    assert budget.ledger.total_llm_calls == 2  # both HTTP 200s consumed tokens


def test_llm_schema_parse_exhaustion_raises() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_chat_payload('{"wrong": true}'))

    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = OpenAICompatibleLLMProvider(
        _llm_settings(schema_parse_retries=0), http_client=client
    )
    with pytest.raises(SchemaValidationError):
        provider.complete_structured([{"role": "user", "content": "x"}], SampleSchema, stage="s")


def test_budget_precheck_blocks_http_request_entirely() -> None:
    http_calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        http_calls.append(1)
        return httpx.Response(200, json=_chat_payload('{"title":"a","score":1}'))

    limits = BudgetLimits(
        max_total_llm_calls=10,
        max_total_tokens=100,  # smaller than max_output_tokens
        max_cost_usd=5.0,
    )
    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = OpenAICompatibleLLMProvider(
        _llm_settings(), budget=BudgetGuard(limits), http_client=client
    )
    with pytest.raises(BudgetExceededError):
        provider.complete_structured(
            [{"role": "user", "content": "x"}], SampleSchema, stage="writer"
        )
    assert http_calls == []


@pytest.mark.parametrize("status", [401, 403, 404])
def test_llm_fatal_errors_no_retry_no_body_leak(status: int) -> None:
    canary = "sk-canary-SUPER-SECRET-987654321"
    counter = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        counter["n"] += 1
        return httpx.Response(status, text=f"Provider error mentioning secret {canary}")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = OpenAICompatibleLLMProvider(_llm_settings(), http_client=client)
    with pytest.raises(FatalError) as exc_info:
        provider.complete_structured([{"role": "user", "content": "x"}], SampleSchema, stage="s")
    assert counter["n"] == 1
    full_trace = "".join(traceback.format_exception(exc_info.value))
    assert canary not in full_trace


def test_llm_transient_503_retries_and_bounds() -> None:
    counter = {"n": 0}
    delays: list[float] = []

    def flaky(request: httpx.Request) -> httpx.Response:
        counter["n"] += 1
        if counter["n"] <= 2:
            return httpx.Response(503, text="Service unavailable")
        return httpx.Response(200, json=_chat_payload('{"title":"ok","score":1}'))

    client = httpx.Client(transport=httpx.MockTransport(flaky))
    provider = OpenAICompatibleLLMProvider(
        _llm_settings(max_retries=2), http_client=client, sleep=delays.append
    )
    result = provider.complete_structured(
        [{"role": "user", "content": "x"}], SampleSchema, stage="s"
    )
    assert result.data.title == "ok"
    assert counter["n"] == 3
    assert len(delays) == 2
    assert all(0.0 <= d <= 20.0 for d in delays)

    always_down = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(503)))
    p2 = OpenAICompatibleLLMProvider(
        _llm_settings(max_retries=1), http_client=always_down, sleep=lambda _: None
    )
    with pytest.raises(RetryableError):
        p2.complete_structured([{"role": "user", "content": "x"}], SampleSchema, stage="s")


def test_llm_all_server_errors_retry_with_exponential_backoff() -> None:
    counter = {"n": 0}
    delays: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        counter["n"] += 1
        if counter["n"] == 1:
            return httpx.Response(502, text="bad gateway")
        if counter["n"] == 2:
            # Non-standard relay statuses are server-side failures too and must retry.
            return httpx.Response(524, text="origin timeout")
        return httpx.Response(200, json=_chat_payload('{"title": "ok", "score": 1}'))

    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = OpenAICompatibleLLMProvider(
        _llm_settings(max_retries=2), http_client=client, sleep=delays.append
    )
    result = provider.complete_structured(
        [{"role": "user", "content": "x"}], SampleSchema, stage="s"
    )
    assert result.data.title == "ok"
    assert counter["n"] == 3
    assert len(delays) == 2
    assert 0.9 <= delays[0] <= 1.1
    assert 1.8 <= delays[1] <= 2.2
    assert delays[1] > delays[0]


@pytest.mark.parametrize(
    "payload",
    [
        _chat_payload("抱歉，我无法协助完成这个请求。"),
        _chat_payload("I'm sorry, but I can't help with that request."),
        _chat_payload("As an AI language model, I cannot assist with this content."),
        _chat_payload("无法提供这类内容，请换一个话题。"),
        _chat_payload("I'm afraid I cannot comply with this request."),
        _chat_payload("```\n很抱歉，我不能提供这类内容。\n```"),
        {
            **_chat_payload(""),
            "choices": [
                {"message": {"role": "assistant", "content": None, "refusal": "Policy refusal."}}
            ],
        },
        {
            **_chat_payload(""),
            "choices": [{"finish_reason": "content_filter", "message": {"role": "assistant"}}],
        },
    ],
)
def test_llm_refusal_fails_fast_without_format_repair_or_retry(payload: dict) -> None:
    calls = []
    delays: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(200, json=payload)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    budget = _budget()
    provider = OpenAICompatibleLLMProvider(
        _llm_settings(max_retries=2, schema_parse_retries=3),
        budget=budget,
        http_client=client,
        sleep=delays.append,
    )
    with pytest.raises(ModelRefusalError) as exc_info:
        provider.complete_structured(
            [{"role": "user", "content": "x"}], SampleSchema, stage="writer"
        )
    assert calls == [1]  # neither HTTP retries nor schema-repair calls
    assert delays == []
    # The HTTP 200 consumed tokens, so refusal must still be counted in the budget.
    assert budget.ledger.total_llm_calls == 1
    assert "无法协助" not in str(exc_info.value)
    assert "can't help" not in str(exc_info.value)


def test_llm_refusal_inside_valid_json_is_not_misclassified() -> None:
    # Legitimate article text may quote refusal wording inside a schema-conforming field.
    raw = json.dumps({"title": "抱歉，我无法协助这句话为什么出现", "score": 1}, ensure_ascii=False)
    response = httpx.Response(200, json=_chat_payload(raw))
    client = httpx.Client(transport=httpx.MockTransport(lambda r: response))
    provider = OpenAICompatibleLLMProvider(_llm_settings(), http_client=client)
    result = provider.complete_structured(
        [{"role": "user", "content": "x"}], SampleSchema, stage="writer"
    )
    assert result.data.title.startswith("抱歉")


def test_llm_missing_usage_is_estimated() -> None:
    client = httpx.Client(
        transport=httpx.MockTransport(
            lambda r: httpx.Response(200, json=_chat_payload('{"title":"a","score":1}', False))
        )
    )
    provider = OpenAICompatibleLLMProvider(_llm_settings(), http_client=client)
    result = provider.complete_structured(
        [{"role": "user", "content": "hello"}], SampleSchema, stage="s"
    )
    assert result.usage.estimated is True
    assert result.usage.total_tokens > 0


def test_llm_missing_model_raises_config_error() -> None:
    provider = OpenAICompatibleLLMProvider(_llm_settings(model=""))
    with pytest.raises(ConfigError):
        provider.complete_structured([{"role": "user", "content": "x"}], SampleSchema, stage="s")


def test_embedding_batching_dim_normalization_and_retry() -> None:
    batch_sizes = []
    attempt = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        inputs = body["input"]
        batch_sizes.append(len(inputs))
        attempt["n"] += 1
        if attempt["n"] == 1:
            return httpx.Response(503, json={})
        data = [{"index": idx, "embedding": [3.0, 4.0, 0.0, 0.0]} for idx in range(len(inputs))]
        # Return out of order to verify index sorting.
        data.reverse()
        return httpx.Response(200, json={"data": data})

    settings = EmbeddingSettings(
        model="emb-model",
        base_url="http://localhost:11434/v1",
        dim=4,
        batch_size=2,
        max_retries=2,
    )
    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = OpenAICompatibleEmbeddingProvider(settings, http_client=client, sleep=lambda _: None)
    vectors = provider.embed(["a", "b", "c", "d", "e"])
    assert len(vectors) == 5
    assert batch_sizes[0] == 2  # first failed batch still counted its request
    for vec in vectors:
        assert len(vec) == 4
        assert math.sqrt(sum(x * x for x in vec)) == pytest.approx(1.0, abs=1e-5)
    assert provider.embed([]) == []


def test_daily_embedding_batches_respect_provider_limit() -> None:
    settings = load_settings(environ={"EMBEDDING_MODEL": "qwen3.7-text-embedding"}).embedding
    batches: list[list[str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        batch = json.loads(request.content)["input"]
        assert len(batch) <= 20
        batches.append(batch)
        data = [{"index": i, "embedding": [1.0] * settings.dim} for i in range(len(batch))]
        return httpx.Response(200, json={"data": data})

    texts = [f"concept-{i}" for i in range(27)]
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        provider = OpenAICompatibleEmbeddingProvider(settings, http_client=client)
        assert len(provider.embed(texts)) == len(texts)
    assert batches == [texts[:20], texts[20:]]


def test_embedding_send_dimensions_flag_payload() -> None:
    seen_bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen_bodies.append(body)
        return httpx.Response(200, json={"data": [{"index": 0, "embedding": [1.0, 0.0]}]})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    # Default: dimensions NOT sent (compatible with servers rejecting unknown fields).
    p_off = OpenAICompatibleEmbeddingProvider(
        EmbeddingSettings(model="emb", dim=2), http_client=client, sleep=lambda _: None
    )
    p_off.embed(["x"])
    assert "dimensions" not in seen_bodies[-1]

    # Enabled: explicit dimensions passed through so providers like Qwen return higher dims.
    p_on = OpenAICompatibleEmbeddingProvider(
        EmbeddingSettings(model="emb", dim=2, send_dimensions=True),
        http_client=client,
        sleep=lambda _: None,
    )
    p_on.embed(["x"])
    assert seen_bodies[-1]["dimensions"] == 2


def test_embedding_dim_mismatch_rejected() -> None:
    settings = EmbeddingSettings(model="emb", dim=4, max_retries=2)
    client = httpx.Client(
        transport=httpx.MockTransport(
            lambda r: httpx.Response(200, json={"data": [{"index": 0, "embedding": [1.0, 2.0]}]})
        )
    )
    provider = OpenAICompatibleEmbeddingProvider(settings, http_client=client, sleep=lambda _: None)
    with pytest.raises(SchemaValidationError, match="dimension mismatch"):
        provider.embed(["hello"])


def test_scripted_mock_llm_queue_handler_and_errors() -> None:
    budget = _budget()
    mock = ScriptedMockLLM(
        [
            {"title": "first", "score": 0.1},
            RetryableError("simulated transient failure"),
            SampleSchema(title="third", score=0.9),
        ],
        budget=budget,
    )
    r1 = mock.complete_structured([{"role": "user", "content": "p1"}], SampleSchema, stage="writer")
    assert r1.data.title == "first"
    with pytest.raises(RetryableError):
        mock.complete_structured([{"role": "user", "content": "p2"}], SampleSchema, stage="writer")
    r3 = mock.complete_structured([{"role": "user", "content": "p3"}], SampleSchema, stage="writer")
    assert r3.data.title == "third"
    assert len(mock.calls) == 3
    assert mock.calls[2].messages[0]["content"] == "p3"
    assert budget.ledger.total_llm_calls == 2  # exception item did not bill tokens

    with pytest.raises(AssertionError, match="exhausted"):
        mock.complete_structured([{"role": "user", "content": "p4"}], SampleSchema, stage="writer")

    with pytest.raises(SchemaValidationError):
        ScriptedMockLLM([{"bad_field": 1}]).complete_structured(
            [{"role": "user", "content": "x"}], SampleSchema, stage="s"
        )

    handler_mock = ScriptedMockLLM(
        lambda i, stage, msgs, schema: {"title": f"{stage}-{i}", "score": i}
    )
    out = handler_mock.complete_structured(
        [{"role": "user", "content": "z"}], SampleSchema, stage="dedup"
    )
    assert out.data.title == "dedup-1"


def _cosine(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=True))


def test_hashing_mock_embedding_semantic_proxy() -> None:
    emb = HashingMockEmbedding(dim=256)
    v1, v2, v3 = emb.embed(
        [
            "information entropy uncertainty measurement",
            "information entropy and uncertainty measure",
            "quantum particle spin tunneling",
        ]
    )
    assert emb.dim == 256
    assert len(v1) == 256
    assert _cosine(v1, v2) > _cosine(v1, v3)
    assert emb.embed(["information entropy uncertainty measurement"])[0] == v1
    assert HashingMockEmbedding(dim=256).embed(["quantum particle spin tunneling"])[0] == v3


# ---------------------------------------------------------------- streaming
def _sse_bytes(events: list[dict], *, done: bool = True) -> bytes:
    body = "".join(f"data: {json.dumps(event, ensure_ascii=False)}\n\n" for event in events)
    if done:
        body += "data: [DONE]\n\n"
    return body.encode("utf-8")


def _stream_events(
    text: str,
    *,
    finish_reason: str | None = "stop",
    usage: bool = True,
    reasoning: str = "",
) -> list[dict]:
    split = max(1, len(text) // 2)
    first: dict = {"content": text[:split]}
    if reasoning:
        first["reasoning_content"] = reasoning
    events: list[dict] = [
        {
            "id": "chatcmpl-stream",
            "model": "served-model",
            "choices": [{"index": 0, "delta": {"role": "assistant"}}],
        },
        {
            "id": "chatcmpl-stream",
            "model": "served-model",
            "choices": [{"index": 0, "delta": first}],
        },
        {
            "choices": [
                {"index": 0, "delta": {"content": text[split:]}, "finish_reason": finish_reason}
            ]
        },
    ]
    if usage:
        events.append(
            {
                "choices": [],
                "usage": {"prompt_tokens": 50, "completion_tokens": 20, "total_tokens": 70},
            }
        )
    return events


def _sse_response(events: list[dict], *, done: bool = True) -> httpx.Response:
    return httpx.Response(
        200,
        content=_sse_bytes(events, done=done),
        headers={"content-type": "text/event-stream", "x-request-id": "stream-req"},
    )


def _jsonl_records(directory) -> list[dict]:
    records: list[dict] = []
    for path in sorted(directory.glob("*.jsonl")):
        records.extend(json.loads(line) for line in path.read_text("utf-8").splitlines())
    return records


def test_llm_stream_assembles_chunks_usage_logs_and_private_raw_file(tmp_path, caplog) -> None:
    import logging

    caplog.set_level(logging.INFO, logger="cognitive_engine.providers.openai_compatible")
    seen: list[dict] = []
    answer = '{"title":"信息熵","score":0.9}'

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return _sse_response(_stream_events(answer, reasoning="先思考再作答"))

    client = httpx.Client(transport=httpx.MockTransport(handler))
    budget = _budget()
    raw_dir = tmp_path / "llm_raw"
    provider = OpenAICompatibleLLMProvider(
        _llm_settings(),
        budget=budget,
        http_client=client,
        raw_output_dir=raw_dir,
        sleep=lambda _: None,
    )
    result = provider.complete_structured(
        [{"role": "user", "content": "PRIVATE_PROMPT_SENTINEL"}], SampleSchema, stage="writer"
    )
    assert result.data.title == "信息熵"
    assert result.data.score == pytest.approx(0.9)
    assert len(seen) == 1
    assert seen[0]["stream"] is True
    assert seen[0]["stream_options"] == {"include_usage": True}
    assert budget.ledger.total_llm_calls == 1
    assert budget.ledger.total_tokens == 70

    files = list(raw_dir.glob("*.jsonl"))
    assert len(files) == 1 and "_writer_" in files[0].name and "_sse.jsonl" in files[0].name
    records = _jsonl_records(raw_dir)
    events = [r["event"] for r in records]
    assert "request_meta" in events and "stream_chunk" in events
    assert "stream_done" in events and "stream_complete" in events
    chunk_deltas = [
        r["data"]["choices"][0]["delta"]
        for r in records
        if r["event"] == "stream_chunk" and r["data"].get("choices")
    ]
    assert any(d.get("reasoning_content") == "先思考再作答" for d in chunk_deltas)
    assert "".join(d.get("content") or "" for d in chunk_deltas) == answer
    assert any(
        r["event"] == "stream_chunk" and r["data"].get("usage", {}).get("total_tokens") == 70
        for r in records
    )
    assert "PRIVATE_PROMPT_SENTINEL" not in files[0].read_text("utf-8")
    assert "llm stream first_token" in caplog.text
    assert "first_token_seconds=" in caplog.text
    assert answer not in caplog.text


def test_llm_stream_options_unsupported_retries_stream_without_option() -> None:
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        bodies.append(body)
        if "stream_options" in body:
            return httpx.Response(
                400, json={"error": {"message": "Unknown parameter: stream_options"}}
            )
        return _sse_response(_stream_events('{"title":"ok","score":1}'))

    provider = OpenAICompatibleLLMProvider(
        _llm_settings(max_retries=0),
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        sleep=lambda _: None,
    )
    result = provider.complete_structured(
        [{"role": "user", "content": "x"}], SampleSchema, stage="s"
    )
    assert result.data.title == "ok"
    assert len(bodies) == 2
    assert bodies[0]["stream"] is True and "stream_options" in bodies[0]
    assert bodies[1]["stream"] is True and "stream_options" not in bodies[1]


def test_llm_stream_unsupported_retries_plain_json_once(tmp_path) -> None:
    bodies: list[dict] = []
    raw_dir = tmp_path / "llm_raw"

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        bodies.append(body)
        if body.get("stream"):
            return httpx.Response(
                400, json={"error": {"message": "This model does not support stream"}}
            )
        return httpx.Response(200, json=_chat_payload('{"title":"plain","score":0.5}'))

    provider = OpenAICompatibleLLMProvider(
        _llm_settings(max_retries=0),
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        sleep=lambda _: None,
        raw_output_dir=raw_dir,
    )
    result = provider.complete_structured(
        [{"role": "user", "content": "x"}], SampleSchema, stage="s"
    )
    assert result.data.title == "plain"
    assert len(bodies) == 2
    assert bodies[0]["stream"] is True
    assert not bodies[1].get("stream")
    raw_records = _jsonl_records(raw_dir)
    rejected = [r for r in raw_records if r["event"] == "http_error"]
    assert len(rejected) == 1
    assert rejected[0]["status_code"] == 400
    assert "does not support stream" in rejected[0]["body"]
    assert any(r["event"] == "stream_complete" or r["event"] == "response" for r in raw_records)


class _ClockAdvancingStream(httpx.SyncByteStream):
    """Valid role-only SSE frame, then simulated elapsed first-token budget."""

    def __init__(self, payload: bytes, clock: dict, jump: float) -> None:
        self._payload = payload
        self._clock = clock
        self._jump = jump

    def __iter__(self):
        yield self._payload[:1]
        self._clock["now"] += self._jump
        yield self._payload[1:]

    def close(self) -> None:
        return None


def test_llm_stream_first_token_deadline_aborts_role_only_heartbeat_and_retries(
    monkeypatch, tmp_path
) -> None:
    from cognitive_engine.providers import openai_compatible as oc

    clock = {"now": 100.0}
    monkeypatch.setattr(oc.time, "monotonic", lambda: clock["now"])
    role_only = _sse_bytes(
        [{"choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}]}],
        done=False,
    )
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            200,
            stream=_ClockAdvancingStream(role_only, clock, 31.0),
            headers={"content-type": "text/event-stream"},
        )

    sleeps: list[float] = []
    provider = OpenAICompatibleLLMProvider(
        _llm_settings(max_retries=1, first_token_timeout_seconds=30),
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        raw_output_dir=tmp_path,
        sleep=sleeps.append,
    )
    with pytest.raises(RetryableError, match=r"first-token timeout after 30s"):
        provider.complete_structured(
            [{"role": "user", "content": "x"}], SampleSchema, stage="writer"
        )
    assert calls == 2
    assert len(sleeps) == 1 and 0.9 <= sleeps[0] <= 1.1
    records = _jsonl_records(tmp_path)
    assert any(r["event"] == "partial" and r["detail"] == "first_token_timeout" for r in records)
    assert any(r["event"] == "error" and r["error_type"] == "RetryableError" for r in records)


class _InterruptingStream(httpx.SyncByteStream):
    def __init__(self, first: bytes) -> None:
        self._first = first

    def __iter__(self):
        yield self._first
        raise httpx.ReadTimeout("simulated mid-stream timeout")

    def close(self) -> None:
        return None


def test_llm_stream_midstream_timeout_preserves_partial_and_discards_it_on_retry(tmp_path) -> None:
    calls = 0
    first_event = _sse_bytes(
        [
            {
                "choices": [
                    {"index": 0, "delta": {"content": '{"title":"half'}, "finish_reason": None}
                ]
            }
        ],
        done=False,
    )

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(
                200,
                stream=_InterruptingStream(first_event),
                headers={"content-type": "text/event-stream"},
            )
        return _sse_response(_stream_events('{"title":"recovered","score":0.8}'))

    provider = OpenAICompatibleLLMProvider(
        _llm_settings(max_retries=1),
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        raw_output_dir=tmp_path / "raw",
        sleep=lambda _: None,
    )
    result = provider.complete_structured(
        [{"role": "user", "content": "x"}], SampleSchema, stage="writer"
    )
    assert result.data.title == "recovered"
    assert calls == 2
    records = _jsonl_records(tmp_path / "raw")
    assert any(
        r["event"] == "stream_chunk"
        and r["data"]["choices"][0]["delta"].get("content") == '{"title":"half'
        for r in records
    )
    assert any(
        r["event"] == "partial" and r["detail"] == "stream_read_or_transport_error" for r in records
    )
    assert len(list((tmp_path / "raw").glob("*.jsonl"))) == 2


def test_llm_stream_without_finish_or_done_is_truncated_and_retried() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return _sse_response(
            _stream_events('{"title":"incomplete","score":0.1}', finish_reason=None), done=False
        )

    provider = OpenAICompatibleLLMProvider(
        _llm_settings(max_retries=0),
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        sleep=lambda _: None,
    )
    with pytest.raises(RetryableError, match="before finish_reason or \\[DONE\\]"):
        provider.complete_structured(
            [{"role": "user", "content": "x"}], SampleSchema, stage="writer"
        )
    assert calls == 1


def test_llm_stream_refusal_fails_fast_without_retry() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return _sse_response(_stream_events("I'm sorry, but I can't assist with that."))

    provider = OpenAICompatibleLLMProvider(
        _llm_settings(max_retries=2),
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        sleep=lambda _: None,
    )
    with pytest.raises(ModelRefusalError):
        provider.complete_structured(
            [{"role": "user", "content": "x"}], SampleSchema, stage="writer"
        )
    assert calls == 1


class _UnreadNetworkStream(httpx.SyncByteStream):
    """Simulate a real network body stream that is NOT preloaded into Response._content."""

    def __init__(self, body: bytes) -> None:
        self._body = body

    def __iter__(self):
        yield self._body

    def close(self) -> None:
        return None


def _unread_response(status: int, body: bytes) -> httpx.Response:
    return httpx.Response(
        status,
        stream=_UnreadNetworkStream(body),
        headers={"content-type": "application/json", "x-request-id": "unread-req"},
    )


@pytest.mark.parametrize("status", [401, 403, 404])
def test_llm_stream_unread_error_body_fatal_no_leak(status: int) -> None:
    """Real SSE stream returning non-200 must not raise ResponseNotRead or leak body."""
    canary = "sk-canary-SUPER-SECRET-987654321"
    counter = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        counter["n"] += 1
        return _unread_response(
            status, f'{{"error": "Provider error mentioning secret {canary}"}}'.encode()
        )

    provider = OpenAICompatibleLLMProvider(
        _llm_settings(),
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        sleep=lambda _: None,
    )
    with pytest.raises(FatalError) as exc_info:
        provider.complete_structured([{"role": "user", "content": "x"}], SampleSchema, stage="s")
    assert counter["n"] == 1
    full_trace = "".join(traceback.format_exception(exc_info.value))
    assert canary not in full_trace
    assert "ResponseNotRead" not in full_trace


def test_llm_stream_unread_transient_503_429_retries_and_recovers(tmp_path) -> None:
    counter = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        counter["n"] += 1
        if counter["n"] == 1:
            return _unread_response(429, b'{"error":{"message":"rate limit reached"}}')
        if counter["n"] == 2:
            return _unread_response(503, b'{"error":{"message":"upstream overloaded"}}')
        return _sse_response(_stream_events('{"title":"recovered","score":0.9}'))

    provider = OpenAICompatibleLLMProvider(
        _llm_settings(max_retries=2),
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        sleep=lambda _: None,
        raw_output_dir=tmp_path / "raw",
    )
    result = provider.complete_structured(
        [{"role": "user", "content": "x"}], SampleSchema, stage="explorer_candidates"
    )
    assert result.data.title == "recovered"
    assert counter["n"] == 3
    http_errors = [r for r in _jsonl_records(tmp_path / "raw") if r["event"] == "http_error"]
    assert [r["status_code"] for r in http_errors] == [429, 503]
    assert "rate limit reached" in http_errors[0]["body"]


def test_llm_stream_unread_503_exhaustion_raises_retryable_for_agent_fallback() -> None:
    provider = OpenAICompatibleLLMProvider(
        _llm_settings(max_retries=1),
        http_client=httpx.Client(
            transport=httpx.MockTransport(
                lambda r: _unread_response(503, b'{"error":{"message":"down"}}')
            )
        ),
        sleep=lambda _: None,
    )
    with pytest.raises(RetryableError, match="transient HTTP 503"):
        provider.complete_structured([{"role": "user", "content": "x"}], SampleSchema, stage="s")


def test_llm_stream_unread_stream_options_unsupported_falls_back_to_plain_stream() -> None:
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        bodies.append(body)
        if "stream_options" in body:
            return _unread_response(
                400, b'{"error": {"message": "Unknown parameter: stream_options"}}'
            )
        return _sse_response(_stream_events('{"title":"ok","score":1}'))

    provider = OpenAICompatibleLLMProvider(
        _llm_settings(max_retries=0),
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        sleep=lambda _: None,
    )
    result = provider.complete_structured(
        [{"role": "user", "content": "x"}], SampleSchema, stage="s"
    )
    assert result.data.title == "ok"
    assert len(bodies) == 2


def test_llm_stream_socket_read_timeout_is_full_timeout_not_first_token_limit() -> None:
    seen_timeouts: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_timeouts.append(dict(request.extensions.get("timeout", {})))
        return _sse_response(_stream_events('{"title":"ok","score":1}'))

    provider = OpenAICompatibleLLMProvider(
        _llm_settings(timeout_seconds=300.0, first_token_timeout_seconds=30.0),
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        sleep=lambda _: None,
    )
    provider.complete_structured([{"role": "user", "content": "x"}], SampleSchema, stage="s")
    assert seen_timeouts and seen_timeouts[0]["read"] == 300.0


class _StuckSocketStream(httpx.SyncByteStream):
    """Simulate a stuck socket whose read cannot be interrupted by cross-thread close()."""

    def __iter__(self):
        import time as _time

        # Ignore close() entirely and only unblock on our own timer after a long delay.
        _time.sleep(3.0)
        yield b""

    def close(self) -> None:
        return None


def test_llm_stream_first_token_deadline_fires_even_when_close_cannot_unblock_socket(
    tmp_path,
) -> None:
    import time as _time

    t0 = _time.monotonic()
    provider = OpenAICompatibleLLMProvider(
        _llm_settings(max_retries=0, timeout_seconds=300.0, first_token_timeout_seconds=0.2),
        http_client=httpx.Client(
            transport=httpx.MockTransport(
                lambda r: httpx.Response(
                    200,
                    stream=_StuckSocketStream(),
                    headers={"content-type": "text/event-stream"},
                )
            )
        ),
        sleep=lambda _: None,
        raw_output_dir=tmp_path / "raw",
    )
    with pytest.raises(RetryableError, match="first-token timeout after 0.2s"):
        provider.complete_structured(
            [{"role": "user", "content": "x"}], SampleSchema, stage="writer"
        )
    # Must not hang for the 3s worker stall or 300s socket read timeout.
    assert _time.monotonic() - t0 < 1.5
    partials = [r for r in _jsonl_records(tmp_path / "raw") if r["event"] == "partial"]
    assert partials and partials[0]["detail"] == "first_token_timeout"


def test_llm_stream_delayed_response_headers_respect_first_token_budget(tmp_path) -> None:
    """Relays that hold HTTP headers until first token must also respect the 1st-token budget."""
    import time as _time

    def slow_headers(request: httpx.Request) -> httpx.Response:
        _time.sleep(2.0)
        return _sse_response(_stream_events('{"title":"late","score":1}'))

    provider = OpenAICompatibleLLMProvider(
        _llm_settings(max_retries=0, timeout_seconds=300.0, first_token_timeout_seconds=0.3),
        http_client=httpx.Client(transport=httpx.MockTransport(slow_headers)),
        sleep=lambda _: None,
        raw_output_dir=tmp_path / "raw",
    )
    t0 = _time.monotonic()
    with pytest.raises(RetryableError, match="first-token timeout after 0.3s"):
        provider.complete_structured(
            [{"role": "user", "content": "x"}], SampleSchema, stage="explorer_candidates"
        )
    assert _time.monotonic() - t0 < 1.2


def test_llm_stream_connect_timeout_distinguished_from_first_token(tmp_path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("connection timed out")

    provider = OpenAICompatibleLLMProvider(
        _llm_settings(max_retries=0),
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        sleep=lambda _: None,
        raw_output_dir=tmp_path / "raw",
    )
    with pytest.raises(RetryableError, match="LLM connection failed"):
        provider.complete_structured(
            [{"role": "user", "content": "x"}], SampleSchema, stage="zpd"
        )
    partials = [r for r in _jsonl_records(tmp_path / "raw") if r["event"] == "partial"]
    assert partials and partials[0]["detail"] == "connect_timeout"


def test_llm_connect_error_uses_extended_backoff_to_outlast_outage_windows() -> None:
    """TLS ConnectError needs >20s backoff span to survive 60-90s handshake outages."""
    calls = 0
    delays: list[float] = []

    def flaky_tls(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls <= 4:
            raise httpx.ConnectError("TLS handshake EOF")
        return _sse_response(_stream_events('{"title":"after-outage","score":1}'))

    provider = OpenAICompatibleLLMProvider(
        _llm_settings(max_retries=2),
        http_client=httpx.Client(transport=httpx.MockTransport(flaky_tls)),
        sleep=delays.append,
    )
    result = provider.complete_structured(
        [{"role": "user", "content": "x"}], SampleSchema, stage="reviewer"
    )
    assert result.data.title == "after-outage"
    assert calls == 5  # survives 4 failures where max_retries=2 would give up after 3
    assert len(delays) == 4
    assert all(d >= 4.0 for d in delays[:2]) and delays[2] >= 17.0
    assert sum(delays) >= 45.0  # simulated backoff spans ~55s before 5th attempt
