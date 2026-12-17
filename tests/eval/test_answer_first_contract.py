"""Answer-first wire contract and flat compatibility (#69); synthetic, credential-free."""
from __future__ import annotations

import copy
import hashlib
import inspect
import json

import pytest
from answer_first_fixtures import wire_responses
from test_native_agy import call_receipts, hook_receipts, serialize
from test_native_agy import config as agy_config
from test_native_agy import events as agy_events
from test_native_agy import packet as agy_packet
from test_native_codex import _packet as codex_packet
from test_native_cursor import _packet as cursor_packet
from test_native_cursor import _stream_events
from test_physical_json_framing import TASKS, task_fixture

from ukrainian_llm_eval import adapters, api_suite, core, gec_scoring, native_agy, native_cursor

# Digests of the flat prompt and schema, computed from an export of 48a5a2d.
FLAT_BASELINE = {
    "nmt": ("613dba52d979afd5c2f94ad1e37479839371f5a1bc58619b10f634cd5e9c4ac7",
        "a665dbbc480c75833a0798ada1018559ec429a7a44607da0e525c01b38b6d352",
        "d451f7f905fcdaac4f6951b27fb6ecb0e3114f3cb6ee8d1ad5661e57906f4beb"),
    "ulp": ("b423c62cf6ba5028409f07dd24c341a8b154135c8edcd96a143fe6f3c990a68f",
        "9f0934ad9b5d84bca6c646ab23a2bb408ccbfae0993b975ff38cd40a0918b2ac",
        "e02fba1e220761e6c8a3adcef4d6de47494bd0640ec3baafd2dc7030102e9032"),
    "ua-gec": ("b2f69fc80a765b9fd7c494e1ca0d527834c7648f9189121e77051bca084b61cb",
        "bb221f5d39a09a38b616c28c1666dba43f4f9126d273dda3cfaf5388206b8c95",
        "1a6b736877ccd49121e6b7861220f0b544eb3190c7110934a4063539530a1048"),
}
EXTRACT_RESPONSES_SHA256 = "5bd0c82d72272408b676c0d65cb473d7ffaf36d690cbc764c15390d7272d7351"


@pytest.fixture(params=TASKS)
def branch(request):
    return task_fixture(request.param)


def test_flat_adapters_keep_baseline_prompt_schema_and_parser_bytes():
    """Catches the envelope leaking into direct API or saved-run contracts."""
    for task in TASKS:
        packet, _key, answers, _score = task_fixture(task)
        prompts = [adapters.build_prompt(packet, condition, max_tool_calls=20) for condition in ("closed-book", "sources")]
        observed = [hashlib.sha256(prompt.encode()).hexdigest() for prompt in prompts]
        assert (*observed, adapters.digest(adapters.response_schema(packet))) == FLAT_BASELINE[task]
        for adapter in ("chat-http", "responses-http", "opencode", "kimi", "anthropic-api", "openai-api", "gemini-api"):
            config = {"adapter": adapter, "max_tool_calls": 20, "tools": ["verify_word"]}
            assert adapters.submission_prompt(packet, config, "closed-book") == prompts[0]
            assert adapters.submission_prompt(packet, config, "sources") == prompts[1]
            with pytest.raises(adapters.AdapterError, match="native study adapter"):
                adapters.submission_prompt(packet, config, "sources", preflight_checklist=True)
        with pytest.raises(adapters.AdapterError):
            adapters._extract_responses(wire_responses(answers), packet)
        assert "explanation" not in json.dumps(api_suite.api_schema(packet))
    source = inspect.getsource(adapters._extract_responses)
    assert hashlib.sha256(source.encode()).hexdigest() == EXTRACT_RESPONSES_SHA256


def test_exact_envelope_schema_keeps_answer_types(branch):
    packet, _key, answers, _score = branch
    explanation = "  Перше.\nДруге: інша відповідь.  "
    parsed = adapters.extract_enveloped_responses(json.dumps(wire_responses(answers, explanation)), packet)
    assert parsed == (answers, dict.fromkeys(answers, explanation))
    nulls = dict.fromkeys(answers)
    assert adapters.extract_enveloped_responses(wire_responses(nulls), packet)[0] == nulls
    flat = adapters.response_schema(packet)["properties"]["responses"]["properties"]
    enveloped = adapters.response_schema(packet, answer_first=True)["properties"]["responses"]["properties"]
    for item_id, schema in enveloped.items():
        assert schema["required"] == list(schema["properties"]) == ["answer", "explanation"]
        assert schema["additionalProperties"] is False
        assert schema["properties"]["answer"] == flat[item_id]


def test_contradicting_explanation_never_changes_score_or_prediction_bytes(branch):
    packet, key, answers, expected = branch
    for explanation in ("ordinary", "Ні, правильна відповідь інша.", "x" * 10000):
        flat = adapters.extract_enveloped_responses(wire_responses(answers, explanation), packet)[0]
        run = {"schema": "ua-gec.run.v1" if packet["schema"] == adapters.GEC_PACKET_SCHEMA else "zno-nmt.run.v1",
               "packet_sha256": packet["packet_sha256"], "condition": "closed-book", "status": "ok", "responses": flat,
               "identity": {"model": "synthetic", "harness": "synthetic"}, "comparison": {}, "metrics": {}}
        if packet["schema"] == adapters.GEC_PACKET_SCHEMA:
            assert gec_scoring.scoring_inputs(packet, key, run)[0].encode() == expected
        else:
            assert core.score_run(packet, key, run)["raw_points"] == expected


@pytest.mark.parametrize("mutation", ["missing", "blank", "not-string", "extra-field", "extra-id", "missing-id",
                                      "order", "bad-answer", "flat", "outer-field"])
def test_malformed_envelope_is_rejected_without_repair(branch, mutation):
    packet, _key, answers, _score = branch
    value = wire_responses(answers)
    envelope = value["responses"]["q0001"]
    if mutation == "missing":
        del envelope["explanation"]
    elif mutation == "blank":
        envelope["explanation"] = " \t\n"
    elif mutation == "not-string":
        envelope["explanation"] = 1
    elif mutation == "extra-field":
        envelope["source"] = "extra"
    elif mutation == "extra-id":
        value["responses"]["extra"] = copy.deepcopy(envelope)
    elif mutation == "missing-id":
        del value["responses"]["q0001"]
    elif mutation == "order":
        value["responses"]["q0001"] = dict(reversed(envelope.items()))
    elif mutation == "bad-answer":
        envelope["answer"] = "two\nlines"
    elif mutation == "flat":
        value["responses"]["q0001"] = envelope["answer"]
    else:
        value["note"] = "extra"
    with pytest.raises(adapters.AdapterError):
        adapters.extract_enveloped_responses(json.dumps(value), packet)


@pytest.mark.parametrize("raw", [
    '{"responses":{"q0001":{"answer":"A","answer":"B","explanation":"why"}}}',
    '{"responses":{"q0001":{"answer":"A","explanation":"why","explanation":"other"}}}',
    '{"responses":{},"responses":{}}', '{"responses":'])
def test_duplicate_keys_and_truncated_json_are_rejected(raw):
    with pytest.raises(adapters.AdapterError):
        adapters.extract_enveloped_responses(raw, task_fixture("ulp")[0])


def _claude_events(submitted, result):
    return [{"type": "system", "subtype": "init", "tools": ["StructuredOutput"]},
            *[{"type": "tool_use", "name": "StructuredOutput", "input": value} for value in submitted],
            *[{"type": "result", "structured_output": value} for value in result]]


@pytest.mark.parametrize("submitted,result", [(0, 1), (2, 1), (1, 0), (1, 2)])
def test_claude_requires_one_submission_and_one_result(submitted, result):
    value = wire_responses({"opaque-1": "A"})
    with pytest.raises(adapters.AdapterError):
        adapters._parse_stream_json(serialize(_claude_events([value] * submitted, [value] * result)),
                                    codex_packet(), set(), 20, answer_first=True)


@pytest.mark.parametrize("shape", ["error-result", "bare-result", "late-event", "conflicting-text", "nontext-result"])
def test_claude_rejects_incoherent_terminal_evidence(shape):
    value = wire_responses({"opaque-1": "A"})
    events = _claude_events([value], [value])
    terminal = events[-1]
    terminal.update(subtype="success", is_error=False, result=json.dumps(value))
    assert adapters._parse_stream_json(serialize(events), codex_packet(), set(), 20, answer_first=True)[0] == {
        "opaque-1": "A"
    }
    if shape == "error-result":
        terminal["subtype"] = "error_during_execution"
    elif shape == "bare-result":
        events.insert(-1, {"type": "result"})
    elif shape == "late-event":
        events.append({"type": "assistant", "message": {"content": []}})
    elif shape == "conflicting-text":
        terminal["result"] = json.dumps(wire_responses({"opaque-1": "A"}, "Different evidence."))
    else:
        terminal["result"] = []
    with pytest.raises(adapters.AdapterError, match="terminal|disagree"):
        adapters._parse_stream_json(serialize(events), codex_packet(), set(), 20, answer_first=True)


@pytest.mark.parametrize("route", ["claude", "agy", "cursor"])
def test_disagreeing_native_sources_fail_closed(route):
    """Catches scoring one native copy of an answer while evidence holds another."""
    item_id = "q1" if route == "agy" else "opaque-1"
    value, other = wire_responses({item_id: "A"}), wire_responses({item_id: "A"}, "Different evidence.")
    with pytest.raises(adapters.AdapterError, match="disagree|mismatch"):
        if route == "claude":
            adapters._parse_stream_json(serialize(_claude_events([other], [value])), codex_packet(), set(), 20,
                                        answer_first=True)
        elif route == "agy":
            hooks = hook_receipts()
            hooks[-1]["call"]["args"] = other
            native_agy.parse_events(serialize(agy_events()), agy_packet(), agy_config(), hooks, call_receipts())
        else:
            events = _stream_events()
            events[1]["message"]["content"][0]["text"] = json.dumps(other)
            events[-1]["result"] = json.dumps(value)
            native_cursor._parse_stream_envelope(serialize(events), cursor_packet(), set(), 20)


def test_reference_catalog_is_exact_ordered_and_complete():
    tools = [{"name": name, "inputSchema": {"type": "object"}, "description": "unused"}
             for name in ("verify_stress", "extra", "verify_words")]
    configured = ["verify_words", "verify_stress"]
    assert adapters.reference_catalog(tools, configured) == [
        {"name": name, "inputSchema": {"type": "object"}} for name in configured]
    for listing, message in ((None, "listing"), (tools + tools[:1], "duplicated"), (tools[:1], "configured")):
        with pytest.raises(adapters.AdapterError, match=message):
            adapters.reference_catalog(listing, configured)
