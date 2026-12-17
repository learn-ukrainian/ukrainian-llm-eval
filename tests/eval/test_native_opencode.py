"""Native OpenCode controls using fake provider streams, never paid inference."""

import copy
import http.client
import io
import json
import time
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from ukrainian_llm_eval import adapters
from ukrainian_llm_eval import native_opencode as native
from ukrainian_llm_eval.mcp_proxy import decode_response
from ukrainian_llm_eval.opencode_gateway import OpenCodeGateway, decode_stream


def config(reasoning=False):
    return {"schema": "zno-nmt.config.v1", "adapter": "opencode", "model": "google/gemma-4-31b-it",
            "effort": None, "timeout_seconds": 15, "max_output_tokens": 4096, "max_tool_calls": 1,
            "repeats": 1, "tools": ["verify_word"], "corpus_id": "fixture", "provider": "openrouter",
            "endpoint_env": "EVAL_TEST_ENDPOINT", "key_env": "EVAL_TEST_KEY", "opencode_bin": "fixture",
            "openrouter": {"provider_endpoint": "venice/bf16", "expected_provider_name": "Venice",
                           "reasoning_enabled": reasoning}}


def packet():
    return {"schema": "zno-nmt.questions.v1", "packet_sha256": "a" * 64,
            "items": [{"id": "q1", "kind": "single", "question": "Fixture", "options": [{"id": "A", "text": "A"}], "rows": []}]}


def payload(gateway):
    body = {"model": gateway.config["model"], "max_tokens": 4096, "stream": True,
            "messages": [{"role": "user", "content": "fixture"}],
            "reasoning": {"enabled": gateway.config["openrouter"]["reasoning_enabled"]},
            "provider": {"only": ["venice/bf16"], "allow_fallbacks": False, "require_parameters": True}}
    if True:
        body["tools"] = [{"type": "function", "function": {"name": name, "parameters": {"type": "object"}}}
                         for name in sorted(gateway.allowed | {"StructuredOutput"})]
    body["tool_choice"] = "required"
    return body


def stream(*, call=None, text='{"responses":{"q1":"A"}}', model="google/gemma-4-31b-it", provider="Venice"):
    delta = {"content": text}
    if call:
        delta = {"tool_calls": [{"index": 0, "id": "call-1", "type": "function",
                                 "function": {"name": call, "arguments": '{"responses":{"q1":"A"}}' if call == "StructuredOutput" else '{"word":"fixture"}'}}]}
    common = {"id": "fixture", "object": "chat.completion.chunk", "created": 1, "model": model, "provider": provider}
    chunks = [{**common, "choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
              {**common, "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls" if call else "stop"}],
               "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15, "cost": 0.00001}}]
    return ("".join("data: " + json.dumps(chunk) + "\n\n" for chunk in chunks) + "data: [DONE]\n\n").encode()


def gateway(condition="closed-book", reasoning=False, **kwargs):
    return OpenCodeGateway(config(reasoning), condition, endpoint="https://provider.invalid/chat", key="parent-secret",
                           sources_url="http://reference.invalid/mcp" if condition == "sources" else None,
                           evidence=kwargs.get("evidence"), request_budget=kwargs.get("budget"), deadline=time.monotonic() + 15)


def provider(monkeypatch, responses):
    seen = []
    def send(request, **_kwargs):
        seen.append(request)
        return io.BytesIO(responses.pop(0))
    monkeypatch.setattr("urllib.request.build_opener", lambda *_args: SimpleNamespace(open=send))
    return seen


@pytest.mark.parametrize("reasoning", [False, True])
@pytest.mark.parametrize("condition", ["closed-book", "sources"])
def test_native_config_isolates_route_and_tools(condition, reasoning):
    with gateway(condition, reasoning) as g:
        value = native.native_config(config(reasoning), condition, g)
        assert value["enabled_providers"] == ["openrouter"]
        assert value["agent"]["title"]["disable"] and value["agent"]["summary"]["disable"]
        assert value["permission"] == {"*": "deny", "StructuredOutput": "allow", **({"sources_verify_word": "allow"} if condition == "sources" else {})}
        assert "parent-secret" not in json.dumps(value)
        assert ("mcp" in value) == (condition == "sources")


@pytest.mark.parametrize("change", [
    {"model": "other"}, {"max_tokens": 65536}, {"reasoning": {"enabled": True}},
    {"provider": {"order": ["Venice"]}}, {"response_format": {"type": "json_object"}},
    {"tools": [{"type": "function", "function": {"name": "bash"}}]}, {"n": 2}, {"extra_body": {}},
])
def test_bad_requests_never_reach_provider(monkeypatch, change):
    seen = provider(monkeypatch, [])
    with gateway() as g:
        body = payload(g)
        body.update(change)
        with pytest.raises(adapters.AdapterError):
            g.completion(body)
    assert seen == []


def test_response_identity_drift_is_not_released(monkeypatch):
    provider(monkeypatch, [stream(provider="Other")])
    with gateway() as g, pytest.raises(adapters.AdapterError, match="identity drift"):
        g.completion(payload(g))


def test_provider_http_failure_preserves_bounded_private_diagnostic(monkeypatch):
    events = []
    calls = []

    def send(request, **_kwargs):
        calls.append(request)
        raise urllib.error.HTTPError(request.full_url, 429, "provider limit", {}, io.BytesIO(b"x" * 9000))

    monkeypatch.setattr("urllib.request.build_opener", lambda *_args: SimpleNamespace(open=send))
    with (gateway(evidence=lambda kind, value: events.append((kind, value))) as g,
          pytest.raises(adapters.AdapterError, match="provider HTTP request failed") as failure):
        g.completion(payload(g))
    assert len(calls) == 1
    assert events[-1] == ("opencode_provider_http_error", {"status": 429, "body": "x" * 8192})
    assert "parent-secret" not in json.dumps(events)
    assert "provider.invalid" not in str(failure.value)


def test_forbidden_provider_tool_is_not_released(monkeypatch):
    provider(monkeypatch, [stream(call="bash")])
    with gateway() as g, pytest.raises(adapters.AdapterError, match="tool_policy"):
        g.completion(payload(g))


def test_duplicate_request_cannot_spend_again(monkeypatch):
    seen = provider(monkeypatch, [stream()])
    with gateway() as g:
        g.completion(payload(g))
        with pytest.raises(adapters.AdapterError):
            g.completion(payload(g))
    assert len(seen) == 1


def test_unfinished_stream_rejected():
    with pytest.raises(adapters.AdapterError, match="incomplete"):
        decode_stream(stream().replace(b"data: [DONE]\n\n", b""))


def test_openrouter_usage_chunk_can_repeat_finish_metadata():
    events = stream().split(b"\n\n")
    terminal = json.loads(events[1][6:])
    first_terminal = copy.deepcopy(terminal)
    first_terminal.pop("usage")
    raw = events[0] + b"\n\n" + b"data: " + json.dumps(first_terminal).encode() + b"\n\n" + b"\n\n".join(events[1:])
    assert decode_stream(raw)["usage"]["cost"] == 0.00001
    terminal["choices"][0]["delta"]["content"] = "unexpected output"
    bad = events[0] + b"\n\n" + b"data: " + json.dumps(first_terminal).encode() + b"\n\ndata: " + json.dumps(terminal).encode() + b"\n\ndata: [DONE]\n\n"
    with pytest.raises(adapters.AdapterError, match="content after finish"):
        decode_stream(bad)


def test_tool_call_must_match_provider_and_cap(monkeypatch):
    seen = provider(monkeypatch, [stream(call="sources_verify_word"), stream(call="sources_verify_word")])
    with gateway("sources") as g:
        body = payload(g)
        g.completion(body)
        g.bridge.handle = lambda message: {"jsonrpc": "2.0", "id": message["id"], "result": {"content": [{"type": "text", "text": "fixture"}]}}
        with pytest.raises(adapters.AdapterError, match="tool_policy"):
            g.mcp({"id": 1, "method": "tools/call", "params": {"name": "verify_word", "arguments": {"word": "other"}}})
        g.mcp({"id": 2, "method": "tools/call", "params": {"name": "verify_word", "arguments": {"word": "fixture"}}})
        body["messages"].append({"role": "tool", "content": "fixture", "tool_call_id": "call-1"})
        with pytest.raises(adapters.AdapterError, match="tool_limit"):
            g.completion(body)
    assert len(seen) == 2


def test_budget_commits_before_transport_and_observes_before_release(monkeypatch):
    events = []
    class Budget:
        def commit_request(self, body):
            events.append("commit")
            return json.dumps(body).encode(), {}
        def observe(self, usage, *, tool_calls):
            events.append("observe")
            assert usage["cost"] == 0.00001 and tool_calls == 0
            return {}
    def send(request, **_kwargs):
        assert events == ["commit"]
        events.append("transport")
        return io.BytesIO(stream())
    monkeypatch.setattr("urllib.request.build_opener", lambda *_args: SimpleNamespace(open=send))
    with gateway(budget=Budget()) as g:
        g.completion(payload(g))
        assert events == ["commit", "transport", "observe"]


def test_child_environment_cannot_inherit_credentials_or_customizations(monkeypatch, tmp_path):
    for name in ("OPENROUTER_API_KEY", "EVAL_TEST_KEY", "OPENCODE_CONFIG_CONTENT", "OPENCODE_CONFIG_DIR", "PYTHONPATH"):
        monkeypatch.setenv(name, "must-not-inherit")
    env = native.child_env(tmp_path, tmp_path / "config.json")
    assert "must-not-inherit" not in env.values()
    assert env["HOME"] == str(tmp_path)
    assert env["OPENCODE_DISABLE_PROJECT_CONFIG"] == "true"


def messages(answer=None):
    answer = {"responses": {"q1": "A"}} if answer is None else answer
    return [{"info": {"sessionID": "session", "role": "assistant", "structured": answer},
             "parts": [{"type": "tool", "tool": "StructuredOutput",
                        "state": {"status": "completed", "input": answer}}]}]


@pytest.mark.parametrize("answer", ['```json\n{"responses":{"q1":"A"}}\n```', {"responses": {}}])
def test_final_answers_are_not_repaired(answer):
    with pytest.raises(adapters.AdapterError):
        native.parse_messages(messages(answer), packet(), set())


def test_native_failed_reference_prevents_success():
    value = messages()
    value[0]["parts"].insert(0, {"type": "tool", "tool": "sources_verify_word", "state": {"status": "error"}})
    with pytest.raises(adapters.AdapterError, match="tool failed"):
        native.parse_messages(value, packet(), {"sources_verify_word"})


def test_native_terminal_receipt_must_match_answer():
    value = messages()
    value[0]["parts"][0]["state"]["input"] = {"responses": {"q1": None}}
    with pytest.raises(adapters.AdapterError, match="mismatch"):
        native.parse_messages(value, packet(), set())


def test_live_without_budget_stops_before_binary(monkeypatch):
    monkeypatch.setenv("EVAL_TEST_ENDPOINT", "https://openrouter.ai/api/v1/chat/completions")
    monkeypatch.setenv("EVAL_TEST_KEY", "fixture")
    monkeypatch.setattr(native, "_binary", lambda _config: pytest.fail("binary must not launch"))
    with pytest.raises(adapters.AdapterError, match="budget"):
        native.run_opencode(packet(), config(), "closed-book", sources_url=None, prompt="fixture")


def test_runner_preserves_native_route_and_parent_key(monkeypatch):
    monkeypatch.setenv("EVAL_TEST_ENDPOINT", "http://localhost:12345/completion-fixture")
    monkeypatch.setenv("EVAL_TEST_KEY", "parent-secret")
    monkeypatch.setattr(native, "_binary", lambda _config: ("fixture", "1.0", "a" * 64))
    seen = provider(monkeypatch, [stream(call="StructuredOutput")])
    def child(binary, *, cwd, env, prompt, **_kwargs):
        assert prompt == "fixture" and not list(cwd.iterdir())
        assert "parent-secret" not in env.values()
        settings = json.loads(Path(env["OPENCODE_CONFIG"]).read_text())
        options = settings["provider"]["openrouter"]["options"]
        url = urlsplit(options["baseURL"])
        connection = http.client.HTTPConnection(url.hostname, url.port)
        body = {"model": "google/gemma-4-31b-it", "max_tokens": 4096, "stream": True,
                "messages": [{"role": "user", "content": prompt}], "reasoning": {"enabled": False},
                "provider": {"only": ["venice/bf16"], "allow_fallbacks": False, "require_parameters": True},
                "tool_choice": "required", "tools": [{"type": "function", "function": {"name": "StructuredOutput", "parameters": adapters.response_schema(packet())}}]}
        connection.request("POST", "/api/v1/chat/completions", body=json.dumps(body),
                           headers={"Authorization": "Bearer " + options["apiKey"], "Content-Type": "application/json"})
        response = connection.getresponse()
        assert response.status == 200
        response.read()
        connection.close()
        return messages()
    monkeypatch.setattr(native, "_run_native_server", child)
    result = native.run_opencode(packet(), config(), "closed-book", sources_url=None, prompt="fixture")
    assert result["responses"] == {"q1": "A"}
    assert result["identity"]["harness"] == "opencode-cli"
    assert seen[0].get_header("Authorization") == "Bearer parent-secret"
    assert result["metrics"]["cost_usd"] == 0.00001


def test_reasoning_changes_pair_identity():
    from ukrainian_llm_eval.runner import _comparison
    first = config()
    second = copy.deepcopy(first)
    second["openrouter"]["reasoning_enabled"] = True
    assert _comparison(packet(), first) != _comparison(packet(), second)


def test_final_output_does_not_consume_reference_budget(monkeypatch):
    observed = []
    class Budget:
        def commit_request(self, body):
            return json.dumps(body).encode(), {}
        def observe(self, usage, *, tool_calls):
            observed.append(tool_calls)
            return {}
    provider(monkeypatch, [stream(call="StructuredOutput")])
    with gateway(budget=Budget()) as g:
        g.completion(payload(g))
        assert g.structured_output == {"responses": {"q1": "A"}}
        assert g.finished and g.tool_calls == 0 and observed == [0]
        with pytest.raises(adapters.AdapterError):
            g.completion(payload(g))


def test_structured_schema_drift_stops_before_spend(monkeypatch):
    seen = provider(monkeypatch, [])
    with gateway() as g:
        g.packet = packet()
        with pytest.raises(adapters.AdapterError, match="schema drift"):
            g.completion(payload(g))
    assert not seen


def free_config():
    cfg = config()
    cfg['model'] += ':free'
    cfg['openrouter'].update(provider_endpoint='google-ai-studio', expected_provider_name='Google AI Studio',
                             max_price={'prompt': '0', 'completion': '0', 'request': '0'})
    return cfg


def test_native_free_config_pins_provider_zero_prices_and_context():
    cfg = native.validate_config(free_config())
    with gateway() as g:
        value = native.native_config(cfg, 'closed-book', g)
    model = value['provider']['openrouter']['models'][cfg['model']]
    assert value['model'] == 'openrouter/google/gemma-4-31b-it:free'
    assert model['limit'] == {'context': 262144, 'output': 4096}
    assert model['options']['provider'] == {'only': ['google-ai-studio'], 'allow_fallbacks': False,
        'require_parameters': True, 'max_price': {'prompt': '0', 'completion': '0', 'request': '0'}}


@pytest.mark.parametrize('field,value', [('provider_endpoint', 'novita/bf16'),
    ('expected_provider_name', 'Novita'), ('max_price', {'prompt': '0.1', 'completion': '0', 'request': '0'}),
    ('max_price', {'prompt': '0', 'completion': '0.1', 'request': '0'}),
    ('max_price', {'prompt': '0', 'completion': '0', 'request': '0.1'}), ('max_price', None)])
def test_native_free_config_rejects_paid_escape(field, value):
    cfg = free_config()
    if value is None:
        cfg['openrouter'].pop(field)
    else:
        cfg['openrouter'][field] = value
    with pytest.raises(adapters.AdapterError):
        native.validate_config(cfg)


def test_native_free_output_capacity_bound():
    cfg = free_config()
    cfg['max_output_tokens'] = 32769
    with pytest.raises(adapters.AdapterError, match='capacity'):
        native.validate_config(cfg)


@pytest.mark.parametrize('model,provider_name', [('google/gemma-4-31b-it', 'Google AI Studio'),
    ('google/gemma-4-31b-it:free', 'Novita')])
def test_native_free_stream_identity_drift_rejected(monkeypatch, model, provider_name):
    provider(monkeypatch, [stream(model=model, provider=provider_name)])
    cfg = native.validate_config(free_config())
    with OpenCodeGateway(cfg, 'closed-book', endpoint='https://provider.invalid/chat', key='synthetic',
                         sources_url=None, evidence=None, request_budget=None, deadline=time.monotonic() + 15) as g:
        body = payload(g)
        body['provider'].update(only=['google-ai-studio'], max_price=cfg['openrouter']['max_price'])
        with pytest.raises(adapters.AdapterError, match='identity drift'):
            g.completion(body)


SEPARATORS = "до\u0085після\u2028далі\u2029кінець"


@pytest.mark.parametrize("escaped", [False, True])
@pytest.mark.parametrize("end,final", [("\n", True), ("\r\n", True), ("\r", True), ("\n", False)])
def test_sse_decoders_split_only_on_physical_line_ends(end, final, escaped):
    """Catches SSE readers that split a valid JSON value on NEL, LS or PS (#72)."""
    message = {"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": SEPARATORS}]}}
    event = "event: message" + end + "data: " + json.dumps(message, ensure_ascii=escaped)
    raw = (event + (end * 2 if final else "")).encode()
    assert decode_response(raw) == adapters._parse_sse_or_json(raw) == message
    assert decode_response(json.dumps(message, ensure_ascii=escaped).encode()) == message

    chunks = [line[6:] for line in stream(text=SEPARATORS).decode().split("\n\n") if line]
    rows = [chunk if chunk == "[DONE]" else json.dumps(json.loads(chunk), ensure_ascii=escaped) for chunk in chunks]
    body = (end * 2).join("data: " + row for row in rows) + (end * 2 if final else "")
    assert decode_stream(body.encode()) == decode_stream(stream(text=SEPARATORS))


def test_sse_multiple_events_keep_each_decoder_selection_and_strictness():
    first, second = ({"jsonrpc": "2.0", "id": ident, "result": {"text": SEPARATORS}} for ident in (1, 2))
    raw = "".join("data: " + json.dumps(row, ensure_ascii=False) + "\n\n" for row in (first, second)).encode()
    assert decode_response(raw) == first
    assert adapters._parse_sse_or_json(raw) == second
    for bad in ('{"result":{"text":"до\x0bпісля"}}', '{"result":{}} {}', '{"result":{}}\u2028', '\u2028{"result":{}}'):
        with pytest.raises(adapters.AdapterError):
            adapters._parse_sse_or_json(("data: " + bad + "\n\n").encode())
        with pytest.raises(ValueError):
            decode_response(("data: " + bad + "\n\n").encode())
