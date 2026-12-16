"""Synthetic wire receipts, never provider or pricing evidence."""

import json
import subprocess
import sys

import pytest

from ukrainian_llm_eval import writing_http as wire
from ukrainian_llm_eval.core import canonical


def raw(value):
    return canonical(value).encode("utf-8") + b"\n"


def response(model, count=8000, output=2000):
    if model == wire.OPUS:
        return {
            "type": "result",
            "subtype": "success",
            "num_turns": 1,
            "is_error": False,
            "result": "sample",
            "modelUsage": {model: {"outputTokens": output}},
            "usage": {
                "input_tokens": count + 1,
                "cache_read_input_tokens": 0,
                "cache_creation_input_tokens": 0,
                "output_tokens": output,
            },
        }
    if model == wire.NEON:
        return {
            "modelVersion": model,
            "candidates": [{"content": {"role": "model", "parts": [{"text": "sample"}]}, "finishReason": "STOP"}],
            "usageMetadata": {
                "promptTokenCount": count,
                "candidatesTokenCount": 1,
                "thoughtsTokenCount": output - 1,
                "totalTokenCount": count + output,
            },
        }
    return {
        "object": "response",
        "model": model,
        "status": "completed",
        "service_tier": "default",
        "output": [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "sample"}]}],
        "usage": {
            "input_tokens": count,
            "output_tokens": output,
            "total_tokens": count + output,
            "output_tokens_details": {"reasoning_tokens": output - 1},
        },
    }


@pytest.mark.parametrize("model", (wire.SOL, wire.ASTRA))
def test_responses_count_preserves_all_input_fields_and_standard_service(model):
    counter, generation = wire.requests_for(model, "a" * 64, "sample\n", 6000)
    assert counter.endpoint == "https://api.openai.com/v1/responses/input_tokens"
    assert generation.endpoint == "https://api.openai.com/v1/responses"
    assert counter.model == generation.model == model
    assert counter.account_sha256 == generation.account_sha256 == "a" * 64
    shared = {"model": model, "input": "sample\n", "reasoning": {"effort": "high"}}
    assert counter.body == raw(shared)
    assert generation.body == raw(dict(shared, store=False, service_tier="default", max_output_tokens=6000))
    assert wire.input_count(model, raw({"object": "response.input_tokens", "input_tokens": 8000})) == 8000


def test_neon_count_is_the_complete_generate_content_request_with_path_model():
    counter, generation = wire.requests_for(wire.NEON, "b" * 64, "sample", 2000)
    assert counter.endpoint == "https://generativelanguage.googleapis.com/v1beta/models/gemini-4-neon:countTokens"
    assert generation.endpoint == counter.endpoint.replace("countTokens", "generateContent")
    assert counter.account_sha256 == generation.account_sha256 == "b" * 64
    assert generation.body == raw(
        {
            "contents": [{"role": "user", "parts": [{"text": "sample"}]}],
            "generationConfig": {"thinkingConfig": {"thinkingLevel": "HIGH"}, "maxOutputTokens": 2000},
        }
    )
    assert json.loads(counter.body) == {
        "generateContentRequest": {"model": "models/gemini-4-neon", **json.loads(generation.body)}
    }
    assert wire.input_count(wire.NEON, raw({"totalTokens": 8000})) == 8000


@pytest.mark.parametrize("model", wire.MODELS)
@pytest.mark.parametrize("limit", [2000, 6000])
def test_hidden_reasoning_is_not_free_or_double_counted_and_model_must_match(model, limit):
    report = wire.answer(model, raw(response(model, output=limit)), 8000, limit)
    assert report["combined_output_tokens"] == limit
    assert report["effective_effort"] == "unknown"
    with pytest.raises(ValueError):
        wire.answer(model, raw(response(model, output=limit + 1)), 8000, limit)
    bad = response(model)
    if model == wire.OPUS:
        bad["modelUsage"] = {"other": {}}
    elif model == wire.NEON:
        bad["modelVersion"] = "other"
    else:
        bad["model"] = "other"
    with pytest.raises(ValueError):
        wire.answer(model, raw(bad), 8000, limit)


@pytest.mark.parametrize("model", (wire.SOL, wire.NEON))
def test_invalid_count_and_usage_drift_and_tool_outputs_are_not_accepted(model):
    for bad in (
        b'{"totalTokens":true}',
        b'{"object":"response.input_tokens","input_tokens":0}',
        b'{"totalTokens":20,"totalTokens":21}',
        b'{"model":"other","totalTokens":1}',
    ):
        with pytest.raises(ValueError):
            wire.input_count(model, bad)
    with pytest.raises(ValueError):
        wire.answer(model, raw(response(model, count=7999)), 8000, 2000)
    bad = response(model)
    if model == wire.NEON:
        bad["candidates"][0]["content"]["parts"].append({"functionCall": {}})
    else:
        bad["output"].append({"type": "function_call"})
    with pytest.raises(ValueError):
        wire.answer(model, raw(bad), 8000, 2000)


def test_native_fixture_subprocess_inherits_no_keys_fallback_or_tool_access(tmp_path, monkeypatch):
    for name in (
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "OPENAI_API_KEY",
        "GOOGLE_API_KEY",
        "CLAUDE_CODE_USE_BEDROCK",
    ):
        monkeypatch.setenv(name, "fixture-only")
    argv, env = wire.native_controls(6000)
    program = "import json,os,sys; print(json.dumps([sys.argv[1:], sorted(os.environ), sys.stdin.read()]))"
    result = subprocess.run(
        [sys.executable, "-I", "-c", program, *argv],
        env=env,
        cwd=tmp_path,
        check=True,
        input="sample",
        text=True,
        capture_output=True,
    )
    args, names, text = json.loads(result.stdout)
    assert set(names) <= set(env) | {"LC_CTYPE"}
    assert not any("KEY" in name or "AUTH" in name or "BEDROCK" in name for name in names)
    assert args[args.index("--tools") + 1] == ""
    assert args[args.index("--max-turns") + 1] == "1"
    assert args[args.index("--model") + 1] == "claude-opus-5-5"
    assert "--fallback-model" not in args and "--json-schema" not in args
    assert env["ANTHROPIC_MAX_RETRIES"] == "0"
    assert env["CLAUDE_CODE_DISABLE_REFUSAL_FALLBACK"] == "1"
    assert text == "sample"


@pytest.mark.parametrize("model", (wire.SOL, wire.ASTRA, wire.NEON))
@pytest.mark.parametrize("failure", [307, 429, 500, "protocol", "oversize"])
def test_failed_https_exchange_cannot_follow_redirect_retry_or_leak_provider_text(monkeypatch, model, failure):
    calls = []

    class Connection:
        status = failure if isinstance(failure, int) else 200

        def __init__(self, host, timeout):
            assert host in {"api.openai.com", "generativelanguage.googleapis.com"}

        def request(self, method, path, body, headers):
            calls.append(method)

        def getresponse(self):
            if failure == "protocol":
                raise wire.http.client.BadStatusLine("private")
            return self

        def read(self, size):
            assert failure == "oversize"
            return b"x" * size

        def close(self):
            calls.append("closed")

    monkeypatch.setattr(wire.http.client, "HTTPSConnection", Connection)
    count, _ = wire.requests_for(model, "a" * 64, "private", 6000)
    with pytest.raises(OSError) as exc:
        wire._post(count, "fake")
    assert calls == ["POST", "closed"]
    assert "private" not in str(exc.value) and "fake" not in str(exc.value)


@pytest.mark.parametrize(
    "change",
    [
        {"store": True},
        {"previous_response_id": "foreign"},
        {"conversation": {}},
        {"max_output_tokens": 6000},
        {"reasoning": {"effort": "low"}},
    ],
)
def test_responses_rejects_reported_setting_drift_even_with_matching_usage(change):
    with pytest.raises(ValueError):
        wire.answer(wire.SOL, raw(response(wire.SOL) | change), 8000, 2000)
