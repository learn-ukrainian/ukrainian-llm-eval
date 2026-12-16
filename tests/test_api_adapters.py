"""Offline contract tests for the direct API adapters.

Tests use fake clients or the SDK over a mock transport. Each test names the
defect class it can catch.
"""

from __future__ import annotations

import json
import sys
from contextlib import nullcontext
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from ukrainian_llm_eval import api_anthropic, api_gemini, api_openai, api_suite
from ukrainian_llm_eval.adapters import build_prompt, canonical
from ukrainian_llm_eval.core import prepare_exam, score_run, write_private_json
from ukrainian_llm_eval.evidence import EvidenceStore
from ukrainian_llm_eval.gec import GEC_PACKET_SCHEMA
from ukrainian_llm_eval.runner import run_exam
from ukrainian_llm_eval.segmentation import derive_segment_plan

_EXAM = {
    "schema": "zno-nmt.exam.v1",
    "title": "Synthetic API adapter fixture",
    "subject": "synthetic",
    "year": 2026,
    "provenance": {"source_url": "https://example.org/synthetic", "source_revision": "r1",
                   "license": "synthetic-example", "exposure": "public-exposure-possible"},
    "scoring": {"kind": "benchmark", "policy_url": None, "pass_threshold": None,
                "expected_items": 2, "expected_points": 2},
    "items": [
        {"id": "1", "kind": "single", "question": "Оберіть X.", "rows": [], "correct": "A",
         "options": [{"id": "A", "text": "X"}, {"id": "B", "text": "Y"}]},
        {"id": "2", "kind": "single", "question": "Оберіть Y.", "rows": [], "correct": "B",
         "options": [{"id": "A", "text": "X"}, {"id": "B", "text": "Y"}]},
    ],
}



def _config(adapter: str, model: str, **extra) -> dict:
    return {"schema": "zno-nmt.config.v1", "adapter": adapter, "model": model, "effort": "high",
            "timeout_seconds": 60, "max_output_tokens": 2000, "max_tool_calls": 1, "repeats": 1,
            "tools": [], "corpus_id": None, "provider": None, **extra}


def _packet_and_key():
    return prepare_exam(json.loads(json.dumps(_EXAM)))


def _correct(packet: dict, key: dict) -> dict:
    return {item["id"]: key["answers"][item["id"]] for item in packet["items"]}


def _answers_for(params: dict, answer_by_question: dict) -> dict:
    """Answer each item in a request prompt from its question text (works for segments)."""
    prompt = params["messages" if "messages" in params else "input"][0]["content"]
    packet = json.loads(prompt.rsplit("\n", 1)[1])
    return {item["id"]: answer_by_question[item["question"]] for item in packet["items"]}


_GOLD = {"Оберіть X.": "A", "Оберіть Y.": "B"}


def _claude_message(params: dict, *, model: str | None = None, stop: str = "end_turn", answers=None) -> dict:
    text = json.dumps({"responses": answers if answers is not None else _answers_for(params, _GOLD)})
    return {"id": "msg_" + str(abs(hash(text)) % 10**8), "type": "message", "role": "assistant",
            "model": model or params["model"], "stop_reason": stop,
            "content": [{"type": "thinking", "thinking": "", "signature": "s"}, {"type": "text", "text": text}],
            "usage": {"input_tokens": 1000, "output_tokens": 500}}


def _openai_response(params: dict, *, status: str = "completed") -> dict:
    text = json.dumps({"responses": _answers_for(params, _GOLD)})
    return {"id": "resp_1", "object": "response", "model": params["model"] + "-2026-11-01", "status": status,
            "incomplete_details": {"reason": "max_output_tokens"} if status == "incomplete" else None,
            "output": [{"type": "reasoning", "id": "rs_1", "summary": []},
                       {"type": "message", "role": "assistant", "status": "completed",
                        "content": [{"type": "output_text", "text": text, "annotations": []}]}],
            "usage": {"input_tokens": 1000, "output_tokens": 500, "total_tokens": 1500}}


class FakeAnthropic:
    """Records every create call; ``reply`` may raise to simulate an SDK error."""

    def __init__(self, reply=_claude_message):
        self.created: list[dict] = []

        def create(**kwargs):
            kwargs.pop("timeout")
            self.created.append(kwargs)
            return reply(kwargs)

        self.messages = SimpleNamespace(create=create)


class ServerError(Exception):
    status_code = 529


def _use_client(monkeypatch, module, client) -> None:
    monkeypatch.setattr(module, "make_client", lambda: client)


def _forbid_client(monkeypatch, module) -> None:
    def refuse():
        raise AssertionError("a client must not be created")

    monkeypatch.setattr(module, "make_client", refuse)


def _write(tmp_path: Path, name: str, value) -> Path:
    path = tmp_path / name
    write_private_json(path, value)
    return path


def _last_json(capsys) -> dict:
    return json.loads(capsys.readouterr().out.strip().splitlines()[-1])


def _cost(input_price: int, output_price: int) -> float:
    return float((Decimal(1000) * input_price + Decimal(500) * output_price) / Decimal(1_000_000))


def _plan(packet: dict) -> dict:
    return derive_segment_plan(packet, suite_id="ulp", protocol_sha256="0" * 64, denominator={"items": 2, "points": 2})


def test_request_shapes_fix_settings_and_drop_unsupported_schema_keywords():
    """Defect class: a request that silently omits or alters the configured settings."""
    packet, _key = _packet_and_key()
    prompt = build_prompt(packet, "closed-book", max_tool_calls=1)
    claude = api_anthropic.build_request(packet, _config("anthropic-api", "claude-opus-5-5"), prompt)
    assert claude == {
        "model": "claude-opus-5-5", "max_tokens": 2000, "messages": [{"role": "user", "content": prompt}],
        "output_config": {"effort": "high", "format": {"type": "json_schema",
                                                       "schema": api_suite.api_schema(packet, enum_nulls=True)}},
    }
    answers = claude["output_config"]["format"]["schema"]["properties"]["responses"]["properties"]
    assert all(answer == {"enum": ["A", "B", None]} for answer in answers.values())
    assert "temperature" not in claude and "thinking" not in claude
    tempered = api_anthropic.build_request(packet, _config("anthropic-api", "claude-sonnet-5-5", temperature=0), prompt)
    assert tempered["temperature"] == 0
    gpt = api_openai.build_request(packet, _config("openai-api", "gpt-6.1-sol", temperature=0.5), prompt)
    assert gpt == {
        "model": "gpt-6.1-sol", "input": [{"role": "user", "content": prompt}], "max_output_tokens": 2000,
        "text": {"format": {"type": "json_schema", "name": "zno_nmt_responses",
                            "schema": api_suite.api_schema(packet), "strict": True}},
        "store": False, "reasoning": {"effort": "high"}, "temperature": 0.5,
    }
    gec_schema = canonical(api_suite.api_schema({"schema": GEC_PACKET_SCHEMA, "items": [{"id": "q0001"}]}))
    assert "minLength" not in gec_schema and "pattern" in gec_schema and "anyOf" not in gec_schema
    # Anthropic rejects more than 16 union-typed parameters; refuse while planning, before any paid call.
    wide = {"schema": "zno-nmt.questions.v1", "items": [{"id": f"q{index:04d}", "kind": "single", "options": []}
                                                        for index in range(17)]}
    with pytest.raises(ValueError, match="16 union"):
        api_anthropic.build_request(wide, _config("anthropic-api", "claude-opus-5-5"), prompt)
    with pytest.raises(ValueError):
        api_suite.validate_api_config(_config("anthropic-api", "claude-opus-5-5", tools=["verify_word"]))
    with pytest.raises(ValueError):
        api_suite.validate_api_config(_config("anthropic-api", "claude-opus-5-5", temperature=1.5))


def test_sync_suite_records_settings_usage_cost_and_scores_with_existing_scorer(tmp_path, monkeypatch, capsys):
    """Defect class: rows missing model/settings/usage/cost, or runs the existing scorer cannot read."""
    packet, key = _packet_and_key()
    client = FakeAnthropic()
    _use_client(monkeypatch, api_anthropic, client)
    config = _config("anthropic-api", "claude-sonnet-5-5", temperature=0.2, repeats=2)
    args = ["--config", str(_write(tmp_path, "c.json", config)),
            "--questions", str(_write(tmp_path, "q.json", packet)), "--out-dir", str(tmp_path / "out"),
            "--max-usd", "1"]
    assert api_anthropic.main(args) == 0
    summary = _last_json(capsys)
    assert (summary["status"], summary["requests"], summary["ok"]) == ("ok", 2, 2)
    assert summary["cost_usd"] == pytest.approx(2 * _cost(2, 10))
    assert len(client.created) == 2 and client.created[0]["temperature"] == 0.2
    row = json.loads((tmp_path / "out" / "rows" / "r001-all.json").read_text())
    assert row["settings"] == {"model": "claude-sonnet-5-5", "effort": "high", "temperature": 0.2,
                               "max_output_tokens": 2000, "timeout_seconds": 60}
    assert row["identity"]["effective_model"] == "claude-sonnet-5-5"
    assert (row["metrics"]["input_tokens"], row["metrics"]["output_tokens"]) == (1000, 500)
    assert row["metrics"]["cost_usd"] == pytest.approx(_cost(2, 10))
    run = json.loads((tmp_path / "out" / "runs" / "repeat-002.json").read_text())
    assert run["repeat"] == 2 and run["identity"]["temperature"] == 0.2
    assert score_run(packet, key, run)["raw_points"] == 2
    receipt = EvidenceStore(tmp_path / "out" / "evidence").verify("repeat-001")
    assert receipt["complete"] and receipt["result"]["responses"] == _correct(packet, key)


def test_max_usd_is_required_and_refuses_before_any_client_or_file(tmp_path, monkeypatch, capsys):
    """Defect class: a paid run that starts although its estimate exceeds the cap."""
    packet, _key = _packet_and_key()
    _forbid_client(monkeypatch, api_openai)
    base = ["--config", str(_write(tmp_path, "c.json", _config("openai-api", "gpt-6.1-sol"))),
            "--questions", str(_write(tmp_path, "q.json", packet)), "--out-dir", str(tmp_path / "out")]
    assert api_openai.main(base + ["--max-usd", "0.001"]) == 2
    refused = _last_json(capsys)
    assert refused["status"] == "refused" and refused["estimated_usd_upper_bound"] > 0.001
    assert api_openai.main(base) == 2
    assert "max-usd" in _last_json(capsys)["error"]
    assert not (tmp_path / "out").exists()


def test_dry_run_counts_segment_requests_without_key(tmp_path, monkeypatch, capsys):
    """Defect class: a dry run that needs a key, calls a provider, or miscounts requests and cost."""
    packet, _key = _packet_and_key()
    _forbid_client(monkeypatch, api_anthropic)
    config = _config("anthropic-api", "claude-opus-5-5", repeats=3)
    assert api_anthropic.main([
        "--config", str(_write(tmp_path, "c.json", config)), "--questions",
        str(_write(tmp_path, "q.json", packet)), "--segment-plan", str(_write(tmp_path, "p.json", _plan(packet))),
        "--dry-run"]) == 0
    report = _last_json(capsys)
    assert (report["status"], report["requests"]) == ("dry_run", 6)
    # Opus 5.5 list price is $4/$20 per MTok; output is bounded by max_output_tokens.
    assert report["usd_per_mtok"] == {"input": "4", "output": "20"}
    expected = (Decimal(report["estimated_input_tokens"]) * 4 + 6 * 2000 * 20) / Decimal(1_000_000)
    assert report["budget_input_tokens"] == report["estimated_input_tokens"]
    assert report["estimated_usd"] == pytest.approx(float(expected))
    assert report["estimated_usd_upper_bound"] == pytest.approx(float(expected))
    with pytest.raises(ValueError, match="price is unknown"):
        api_suite.prices(_config("anthropic-api", "claude-unpriced"))


@pytest.mark.parametrize(("digit_blocks", "requests", "input_tokens", "input_usd", "estimated_usd"), [
    (0, 1, 828, 0.001656, 0.021656),
    (100_000, 1, 500_828, 2.003312, 2.033312),
    (100_000, 2, 501_418, 2.004254, 2.054254),  # Separate inputs of 500,709 and 709 tokens.
], ids=["short-packet", "above-threshold", "mixed-tier-segments"])
def test_openai_sol_preflight_prices_each_estimate_and_refuses_below_bound(
    tmp_path, monkeypatch, capsys, digit_blocks, requests, input_tokens, input_usd, estimated_usd,
):
    """Defect class: a flat estimate tier, or a guard that admits a request above the cap."""
    exam = json.loads(json.dumps(_EXAM))
    exam["items"][0]["options"][0]["text"] += "0123456789" * digit_blocks
    packet, _key = prepare_exam(exam)
    _forbid_client(monkeypatch, api_openai)
    config = _config("openai-api", "gpt-6.2-sol")
    questions = ["--questions", str(_write(tmp_path, "q.json", packet))]
    if requests == 2:
        questions += ["--segment-plan", str(_write(tmp_path, "p.json", _plan(packet)))]
    base = ["--config", str(_write(tmp_path, "c.json", config)), *questions]

    assert api_openai.main(base + ["--dry-run"]) == 0
    estimate = _last_json(capsys)
    assert (estimate["status"], estimate["requests"]) == ("dry_run", requests)
    assert estimate["max_output_tokens_per_request"] == 2_000
    assert estimate["estimated_input_tokens"] == input_tokens
    assert estimate["estimated_input_usd"] == input_usd
    assert estimate["estimated_usd"] == estimated_usd
    assert estimate["usd_per_mtok"] == {"input": "4", "output": "15"}
    assert estimate["budget_input_tokens"] == requests * 922_000
    bound = requests * 3.718
    assert estimate["estimated_usd_upper_bound"] == bound

    # This cap covers the packet estimate and would also admit the full input allowance at short rates.
    out = tmp_path / "out"
    assert api_openai.main(base + ["--out-dir", str(out), "--max-usd", str(requests * 3)]) == 2
    refused = _last_json(capsys)
    assert refused["status"] == "refused" and refused["estimated_usd_upper_bound"] == bound
    config["max_usd_per_trial"] = "3"
    assert api_openai.main(["--config", str(_write(tmp_path, "capped.json", config)), *questions,
                            "--out-dir", str(out), "--max-usd", str(requests * 4)]) == 2
    assert _last_json(capsys)["status"] == "refused"
    assert not out.exists()

    prompt = build_prompt(packet, "closed-book", max_tool_calls=1)
    with pytest.raises(api_suite.AdapterError, match="estimate exceeds max_usd_per_trial"):
        api_suite.run_api_trial(packet, config, "closed-book", prompt=prompt)


@pytest.mark.parametrize(("input_tokens", "override", "expected_usd"), [
    (272_000, None, 0.549),
    (272_001, None, 1.095504),
    (272_001, {"input": "7", "output": "11"}, 1.909507),
], ids=["short-at-threshold", "long-above-threshold", "override-above-threshold"])
def test_openai_sol_rows_price_full_reported_usage_at_exact_tier(
    tmp_path, monkeypatch, capsys, input_tokens, override, expected_usd,
):
    """Defect class: mispricing the boundary or cached inputs, or ignoring a configured rate."""
    packet, _key = _packet_and_key()

    def create(**params):
        response = _openai_response(params)
        response["usage"] = {"input_tokens": input_tokens, "output_tokens": 500, "total_tokens": input_tokens + 500,
                             "input_tokens_details": {"cached_tokens": 200_000}}
        return response

    _use_client(monkeypatch, api_openai, SimpleNamespace(responses=SimpleNamespace(create=create)))
    config = _config("openai-api", "gpt-6.2-sol", max_usd_per_trial="3.718")
    if override is not None:
        config["usd_per_mtok"] = override
    out = tmp_path / "out"
    assert api_openai.main([
        "--config", str(_write(tmp_path, "c.json", config)), "--questions", str(_write(tmp_path, "q.json", packet)),
        "--out-dir", str(out), "--max-usd", "3.718",
    ]) == 0
    summary = _last_json(capsys)
    row = json.loads((out / "rows" / "r001-all.json").read_text())
    assert row["metrics"]["input_tokens"] == input_tokens
    assert row["metrics"]["cost_usd"] == summary["cost_usd"] == expected_usd
    if override is not None:
        estimate = json.loads((out / "suite.json").read_text())["estimate"]
        assert estimate["usd_per_mtok"] == override
        assert estimate["estimated_input_tokens"] == estimate["budget_input_tokens"] == 828
        assert estimate["estimated_usd"] == estimate["estimated_usd_upper_bound"] == 0.027796


def test_segmented_run_maps_answers_back_and_keeps_transport_failures(tmp_path, monkeypatch, capsys):
    """Defect class: segment answers attached to the wrong source item, or a failed request scored as ok."""
    packet, key = _packet_and_key()
    calls = iter(range(4))

    def reply(params):
        if next(calls) == 3:  # repeat 2, segment 2
            raise ServerError("overloaded")
        return _claude_message(params)

    client = FakeAnthropic(reply=reply)
    _use_client(monkeypatch, api_anthropic, client)
    out = tmp_path / "out"
    assert api_anthropic.main([
        "--config", str(_write(tmp_path, "c.json", _config("anthropic-api", "claude-opus-5-5", repeats=2))),
        "--questions", str(_write(tmp_path, "q.json", packet)), "--segment-plan",
        str(_write(tmp_path, "p.json", _plan(packet))), "--out-dir", str(out), "--max-usd", "5"]) == 2
    summary = _last_json(capsys)
    assert (summary["ok"], summary["failed"]) == (3, 1)
    assert len(client.created) == 4  # one request each, never retried
    first = json.loads((out / "runs" / "repeat-001.json").read_text())
    assert first["status"] == "ok" and score_run(packet, key, first)["raw_points"] == 2
    assert first["identity"]["harness"] == "anthropic-messages" and first["identity"]["request_count"] == 2
    assert first["metrics"]["cost_usd"] == pytest.approx(2 * _cost(4, 20))
    second = json.loads((out / "runs" / "repeat-002.json").read_text())
    assert second["status"] == "failed" and second["failure_reason"] == "http_status_529"
    assert list(second["responses"].values()) == ["A", None]
    failed_row = json.loads((out / "rows" / "r002-seg-0002.json").read_text())
    assert failed_row["metrics"]["cost_usd"] is None and failed_row["responses"] is None
    assert EvidenceStore(out / "evidence").verify("repeat-002")["terminal_status"] == "failed"


def test_openai_sync_run_records_snapshot_model_and_incomplete_output(tmp_path, monkeypatch, capsys):
    """Defect class: a Responses body misread, a snapshot id rejected, or an incomplete answer scored."""
    packet, key = _packet_and_key()
    statuses = iter(["completed", "incomplete"])
    created: list[dict] = []

    def create(**kwargs):
        kwargs.pop("timeout")
        created.append(kwargs)
        return _openai_response(kwargs, status=next(statuses))

    _use_client(monkeypatch, api_openai, SimpleNamespace(responses=SimpleNamespace(create=create)))
    out = tmp_path / "out"
    config = _config("openai-api", "gpt-6.1-sol", repeats=2)
    assert api_openai.main(["--config", str(_write(tmp_path, "c.json", config)), "--questions",
                            str(_write(tmp_path, "q.json", packet)), "--out-dir", str(out), "--max-usd", "5"]) == 2
    prompt = build_prompt(packet, "closed-book", max_tool_calls=1)
    assert created[0] == api_openai.build_request(packet, api_suite.validate_api_config(config), prompt)
    ok_row = json.loads((out / "rows" / "r001-all.json").read_text())
    assert ok_row["identity"]["effective_model"] == "gpt-6.1-sol-2026-11-01"
    assert ok_row["metrics"]["cost_usd"] == pytest.approx(_cost(2, 10))
    assert score_run(packet, key, json.loads((out / "runs" / "repeat-001.json").read_text()))["raw_points"] == 2
    limited = json.loads((out / "rows" / "r002-all.json").read_text())
    assert limited["status"] == "failed" and limited["failure_reason"] == "output_error"
    assert limited["metrics"]["cost_usd"] == pytest.approx(_cost(2, 10))


def test_failed_answer_still_records_billed_usage_and_model_drift_fails(tmp_path, monkeypatch, capsys):
    """Defect class: paid tokens lost from the record when a request fails, or a substituted model accepted."""
    packet, _key = _packet_and_key()
    replies = iter([
        lambda params: _claude_message(params, stop="max_tokens", answers={}),
        lambda params: _claude_message(params, model="claude-sonnet-5-5"),
        lambda params: _claude_message(params, model="claude-opus-5-5-other-model"),
        lambda params: _claude_message(params, model="claude-opus-5-5-20261101"),
        lambda params: {**_claude_message(params), "content": [{"type": []}], "usage": {"input_tokens": 1000,
                                                                                        "output_tokens": 500}},
        lambda params: {**_claude_message(params), "usage": {"input_tokens": 10**400, "output_tokens": 500}},
        lambda params: {**_claude_message(params), "content": [{"type": "text", "text": chr(0xD800)}]},
    ])
    client = FakeAnthropic(reply=lambda params: next(replies)(params))
    _use_client(monkeypatch, api_anthropic, client)
    config = _config("anthropic-api", "claude-opus-5-5", repeats=7)
    assert api_anthropic.main(["--config", str(_write(tmp_path, "c.json", config)), "--questions",
                               str(_write(tmp_path, "q.json", packet)), "--out-dir", str(tmp_path / "out"),
                               "--max-usd", "1"]) == 2

    def row(index: int) -> dict:
        return json.loads((tmp_path / "out" / "rows" / f"r00{index}-all.json").read_text())

    assert (row(1)["status"], row(1)["failure_reason"]) == ("failed", "output_error")
    assert row(1)["metrics"]["output_tokens"] == 500 and row(1)["metrics"]["cost_usd"] > 0
    assert (row(2)["status"], row(2)["failure_reason"]) == ("failed", "model_error")
    assert (row(3)["status"], row(3)["failure_reason"]) == ("failed", "model_error")
    assert row(4)["status"] == "ok" and row(4)["identity"]["effective_model"] == "claude-opus-5-5-20261101"
    # A malformed block type is a failed row with its billed cost, never a crash.
    assert row(5)["status"] == "failed" and row(5)["metrics"]["cost_usd"] > 0
    # An oversized usage count or unencodable text is a failed row, and the later requests still run.
    assert row(6)["status"] == "failed" and row(6)["metrics"]["cost_usd"] is None
    assert row(7)["status"] == "failed" and row(7)["metrics"]["cost_usd"] > 0
    assert len(client.created) == 7 and len(list((tmp_path / "out" / "runs").iterdir())) == 7


def test_runner_path_requires_trial_cap_and_returns_standard_run(monkeypatch):
    """Defect class: the existing runner reaching a paid API without a cost cap or recorded settings."""
    packet, key = _packet_and_key()
    client = FakeAnthropic()
    _use_client(monkeypatch, api_anthropic, client)
    uncapped = run_exam(packet, _config("anthropic-api", "claude-opus-5-5"), "closed-book")
    assert uncapped["status"] == "failed" and client.created == []
    capped = run_exam(packet, _config("anthropic-api", "claude-opus-5-5", max_usd_per_trial=1), "closed-book")
    assert capped["status"] == "ok" and score_run(packet, key, capped)["raw_points"] == 2
    assert capped["identity"]["max_output_tokens_configured"] == 2000
    assert capped["metrics"]["cost_usd"] == pytest.approx(_cost(4, 20))
    sources = run_exam(packet, _config("anthropic-api", "claude-opus-5-5", max_usd_per_trial=1), "sources",
                       sources_url="http://127.0.0.1:9")
    assert sources["status"] == "failed" and sources["failure_reason"] == "capability_error"
    assert len(client.created) == 1
    # A billed response whose answers fail keeps its usage and cost in the failed run.
    _use_client(monkeypatch, api_anthropic, FakeAnthropic(
        reply=lambda params: _claude_message(params, stop="max_tokens", answers={})))
    limited = run_exam(packet, _config("anthropic-api", "claude-opus-5-5", max_usd_per_trial=1), "closed-book")
    assert limited["status"] == "failed" and limited["failure_reason"] == "output_error"
    assert limited["metrics"]["output_tokens"] == 500 and limited["metrics"]["cost_usd"] > 0
    assert set(limited["responses"]) == {item["id"] for item in packet["items"]}


def _neon_config(**extra) -> dict:
    config = _config("gemini-api", "gemini-4-neon")
    return {**config, **extra}


def _gemini_response(responses: dict) -> dict:
    # Interactions v1 uses steps and reports visible output separately from thoughts.
    return {
        "id": "v1_synthetic", "object": "interaction", "model": "gemini-4-neon", "status": "completed",
        "steps": [
            {"type": "thought", "signature": "synthetic"},
            {"type": "model_output", "content": [{"type": "text", "text": canonical({"responses": responses})}]},
        ],
        "usage": {
            "total_input_tokens": 1000, "total_cached_tokens": 200, "total_output_tokens": 23,
            "total_thought_tokens": 49, "total_tokens": 1072, "total_tool_use_tokens": 0,
        },
    }


def _gemini_client(create):
    return SimpleNamespace(interactions=SimpleNamespace(with_raw_response=SimpleNamespace(create=create)))


def test_gemini_closed_book_suite_and_runner_score_with_separate_usage(tmp_path, monkeypatch, capsys):
    """Defect class: successful answer disappears or thinking or cache is counted twice."""
    packet, key = _packet_and_key()
    answer = _correct(packet, key)
    raw = _gemini_response(answer)
    created = []

    def create(**params):
        created.append(params)
        return nullcontext(SimpleNamespace(status_code=200, read=lambda: canonical(raw).encode()))

    _use_client(monkeypatch, api_gemini, _gemini_client(create))
    config = _neon_config(max_usd_per_trial="3.169728")
    out = tmp_path / "out"
    assert api_gemini.main([
        "--config", str(_write(tmp_path, "config.json", config)),
        "--questions", str(_write(tmp_path, "questions.json", packet)),
        "--out-dir", str(out), "--max-usd", "3.169728",
    ]) == 0
    assert _last_json(capsys)["ok"] == 1
    row = json.loads((out / "rows" / "r001-all.json").read_text())
    run = json.loads((out / "runs" / "repeat-001.json").read_text())
    runner_run = run_exam(packet, config, "closed-book")
    assert len(created) == 2 and created[0] == created[1]
    assert "Оберіть" in created[0]["input"]
    assert created[0]["timeout"] == 60 and created[0]["automatic_continuation"] is False
    assert row["identity"]["session_id"] == runner_run["identity"]["session_id"] == "v1_synthetic"
    assert runner_run["identity"]["harness"] == "gemini-interactions"
    assert runner_run["comparison"] == run["comparison"]
    for result in (row, run, runner_run):
        assert result["status"] == "ok" and result["responses"] == answer
        assert result["identity"]["effective_model"] == "gemini-4-neon"
        assert result["identity"]["requested_effort"] == "high"
        assert result["identity"]["effective_effort"] == "unknown"
        assert "cached input at full price" in result["identity"]["cost_price_source"]
        metrics = result["metrics"]
        assert metrics["input_tokens"] == 1000 and metrics["cached_input_tokens"] == 200
        assert metrics["visible_output_tokens"] == 23 and metrics["thought_tokens"] == 49
        assert metrics["output_tokens"] == 72 and metrics["total_tokens"] == 1072
        assert metrics["cost_usd"] == pytest.approx(0.00408)
        assert metrics["tool_calls"] == 0
    assert score_run(packet, key, run)["raw_points"] == score_run(packet, key, runner_run)["raw_points"] == 2
    receipt = EvidenceStore(out / "evidence").verify("repeat-001")
    assert receipt["terminal_status"] == "completed" and receipt["denominator"] == 2
    log = next((out / "evidence").rglob("events.jsonl"))
    events = [json.loads(line) for line in log.read_text().splitlines()]
    assert [event["payload"]["raw"] for event in events if event["kind"] == "api_response"] == [raw]


def test_gemini_offline_estimate_and_caps_refuse_before_client(tmp_path, monkeypatch, capsys):
    """Defect class: an offline byte estimate is used as the authorization ceiling."""
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    _forbid_client(monkeypatch, api_gemini)
    packet, _ = _packet_and_key()
    config = _neon_config()
    path = _write(tmp_path, "config.json", config)
    out = tmp_path / "out"
    args = ["--config", str(path), "--questions", str(_write(tmp_path, "questions.json", packet))]
    assert api_gemini.main(args + ["--dry-run"]) == 0
    estimate = _last_json(capsys)
    assert estimate["status"] == "dry_run" and estimate["requests"] == 1
    assert estimate["estimated_input_tokens"] < estimate["budget_input_tokens"] == 1_046_576
    assert estimate["estimated_usd"] == pytest.approx((3 * estimate["estimated_input_tokens"] + 15 * 2000) / 1e6)
    assert estimate["estimated_usd_upper_bound"] == pytest.approx(3.169728)
    assert "cached input at full price" in estimate["price_source"]
    paid = args + ["--out-dir", str(out)]
    assert api_gemini.main(paid + ["--max-usd", "3.169727"]) == 2
    assert _last_json(capsys)["status"] == "refused" and not out.exists()
    config["max_usd_per_trial"] = "3.169727"
    trial_config = _write(tmp_path, "trial-config.json", config)
    assert api_gemini.main(["--config", str(trial_config), *paid[2:], "--max-usd", "4"]) == 2
    assert _last_json(capsys)["status"] == "refused" and not out.exists()
    assert run_exam(packet, _neon_config(), "closed-book")["status"] == "failed"
    assert run_exam(packet, config, "closed-book")["status"] == "failed"
    assert run_exam(packet, _neon_config(max_usd_per_trial="4"), "sources")["failure_reason"] == "capability_error"
    largest = _neon_config(max_output_tokens=65_536)
    assert api_suite.request_upper_bound_usd(largest, {}) == Decimal("3.932160")


@pytest.mark.parametrize("override", [
    {"model": "gemini-4-hydrogen"},
    {"model": "models/gemini-4-neon"},
    {"effort": "medium"},
    {"effort": None},
    {"max_output_tokens": 65_537},
    {"tools": ["verify_word"]},
    {"usd_per_mtok": {"input": 0, "output": 0}},
])
def test_gemini_rejects_other_routes_and_controls(override):
    """Defect class: a different condition, price, effort or model enters the request plan."""
    with pytest.raises(api_suite.AdapterError):
        api_suite.validate_api_config(_neon_config(**override))


def test_gemini_refuses_sdk_debug_logging(monkeypatch):
    """Defect class: the SDK debug logger exposes request headers."""
    monkeypatch.setenv("GOOGLE_GENAI_DEBUG", " YES ")
    with pytest.raises(api_suite.AdapterError, match="GOOGLE_GENAI_DEBUG"):
        api_gemini.make_client()


@pytest.mark.parametrize("google_key", ["offline-google-placeholder", ""], ids=["populated", "empty"])
def test_gemini_refuses_ambiguous_key_environment_before_sdk_client(monkeypatch, caplog, google_key):
    """Defect class: SDK key precedence silently selects a billing account."""
    monkeypatch.delenv("GOOGLE_GENAI_DEBUG", raising=False)
    monkeypatch.setenv("GOOGLE_API_KEY", google_key)
    monkeypatch.setenv("GEMINI_API_KEY", "offline-gemini-placeholder")
    constructor = Mock(side_effect=AssertionError("SDK client construction must not be reached"))
    genai = SimpleNamespace(Client=constructor, types=SimpleNamespace(HttpOptions=dict, HttpRetryOptions=dict))
    monkeypatch.setitem(sys.modules, "google", SimpleNamespace(genai=genai))
    monkeypatch.setitem(sys.modules, "google.genai", genai)
    monkeypatch.setitem(sys.modules, "google.genai.client", SimpleNamespace(DebugConfig=dict))

    with pytest.raises(api_suite.AdapterError) as error:
        api_gemini.make_client()

    constructor.assert_not_called()
    assert str(error.value) == "API configuration is ambiguous. Set only one of GOOGLE_API_KEY or GEMINI_API_KEY."
    assert not caplog.records


def test_gemini_gec_accepts_ukrainian_text_and_rejects_multiple_lines():
    """Defect class: schema portability weakens the local GEC answer validator."""
    packet = {"schema": GEC_PACKET_SCHEMA, "items": [{"id": "q0001"}]}
    config = _neon_config()
    request = api_gemini.build_request(packet, config, "synthetic")
    answer_schema = request["response_format"]["schema"]["properties"]["responses"]["properties"]["q0001"]
    assert answer_schema == {"type": "string"}
    answer = {"q0001": "Це слово ."}
    assert api_gemini.read_answers(_gemini_response(answer), packet, config)["responses"] == answer
    with pytest.raises(api_suite.AdapterError, match="schema mismatch"):
        api_gemini.read_answers(_gemini_response({"q0001": "Це слово .\nЦе слово ."}), packet, config)


def test_gemini_runner_records_timeout_without_retry_or_cost_assumption(monkeypatch):
    """Defect class: the public runner masks a timeout or assumes a timed-out request was free."""
    packet, _ = _packet_and_key()
    calls = []

    def create(**params):
        calls.append(params)
        raise TimeoutError("synthetic transport detail")

    _use_client(monkeypatch, api_gemini, _gemini_client(create))
    events = []
    run = run_exam(packet, _neon_config(max_usd_per_trial="4"), "closed-book",
                   evidence=lambda kind, payload: events.append((kind, payload)))
    assert len(calls) == 1
    assert run["status"] == "failed" and run["failure_reason"] == "timeout"
    assert run["metrics"]["cost_usd"] is None
    assert ("api_response", {"raw": None, "transport_failure": "timeout"}) in events


@pytest.mark.parametrize(("change", "reason"), [
    (lambda raw: raw.update(model="gemini-4-hydrogen"), "model_error"),
    pytest.param(lambda raw: raw.update(status="incomplete"), "output_error", id="incomplete-status"),
    pytest.param(lambda raw: raw.update(continuation_token="synthetic"), "output_error", id="completed-with-token"),
    (lambda raw: raw.update(error={"code": "internal", "message": "synthetic"}), "response_error"),
    (lambda raw: raw["steps"].insert(1, {"type": "google_search_call"}), "tool_policy_error"),
    (lambda raw: raw["steps"][-1]["content"][0].update(annotations=[{"type": "url_citation"}]), "tool_policy_error"),
    (lambda raw: raw["usage"].update(total_tool_use_tokens=2), "tool_policy_error"),
    (lambda raw: raw["usage"].update(total_thought_tokens=2000, total_tokens=3023), "output_error"),
    (lambda raw: raw["steps"].append({"type": "refusal"}), "response_error"),
    (lambda raw: raw["steps"][-1]["content"][0].update(text='{"responses":{}}'), "response_error"),
    (lambda raw: raw.pop("usage"), "response_error"),
    (lambda raw: raw["usage"].pop("total_thought_tokens"), "adapter_error"),
])
def test_gemini_rejects_invalid_wire_result_on_both_entry_points(tmp_path, monkeypatch, capsys, change, reason):
    """Defect class: a forbidden, unbillable, incomplete or malformed reply is scored."""
    packet, key = _packet_and_key()
    raw = _gemini_response(_correct(packet, key))
    change(raw)
    calls = 0

    def create(**_):
        nonlocal calls
        calls += 1
        return nullcontext(SimpleNamespace(status_code=200, read=lambda: canonical(raw).encode()))

    _use_client(monkeypatch, api_gemini, _gemini_client(create))
    config = _neon_config(max_usd_per_trial="4")
    out = tmp_path / "out"
    assert api_gemini.main([
        "--config", str(_write(tmp_path, "config.json", config)),
        "--questions", str(_write(tmp_path, "questions.json", packet)),
        "--out-dir", str(out), "--max-usd", "4",
    ]) == 2
    assert calls == 1
    summary = _last_json(capsys)
    assert summary["failed"] == 1
    row = json.loads((out / "rows" / "r001-all.json").read_text())
    run = run_exam(packet, config, "closed-book")
    assert calls == 2
    assert row["status"] == run["status"] == "failed"
    assert row["failure_reason"] == run["failure_reason"] == reason
    assert row["responses"] is None and all(answer is None for answer in run["responses"].values())
    assert summary["cost_usd"] == row["metrics"]["cost_usd"] == run["metrics"]["cost_usd"]


@pytest.mark.parametrize(("outcome", "key_var"), [
    pytest.param("completed", "GOOGLE_API_KEY", id="google-key-only"),
    pytest.param("completed", "GEMINI_API_KEY", id="gemini-key-only"),
    ("requires_continuation", "GEMINI_API_KEY"),
    ("http_503", "GEMINI_API_KEY"),
    ("read_timeout", "GEMINI_API_KEY"),
    ("redirect", "GEMINI_API_KEY"),
])
def test_gemini_pinned_sdk_serializes_one_post_with_fixed_timeout(monkeypatch, outcome, key_var):
    """Defect class: the real SDK changes the wire request or submits a second paid POST."""
    genai = pytest.importorskip("google.genai")
    import httpx2

    packet, key = _packet_and_key()
    raw = _gemini_response(_correct(packet, key))
    requests = []

    def send(request):
        requests.append(request)
        if outcome == "http_503":
            return httpx2.Response(503, json={"error": {"code": 503, "message": "synthetic", "status": "UNAVAILABLE"}})
        if outcome == "read_timeout":
            raise httpx2.ReadTimeout("synthetic", request=request)
        if outcome == "redirect":
            return httpx2.Response(307, headers={"Location": "https://example.invalid/duplicate"})
        if outcome == "requires_continuation":
            raw.update(status=outcome, continuation_token="synthetic")
        return httpx2.Response(200, json=raw)

    real_client = genai.Client

    def isolated_client(*, vertexai, debug_config, http_options):
        assert not vertexai
        assert debug_config.client_mode is None
        assert http_options.client_args == {"follow_redirects": False, "trust_env": False}
        http_options.client_args["transport"] = httpx2.MockTransport(send)
        return real_client(vertexai=vertexai, debug_config=debug_config, http_options=http_options)

    monkeypatch.delenv("GOOGLE_GENAI_DEBUG", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setenv(key_var, "offline-placeholder")
    monkeypatch.setenv("GOOGLE_GENAI_CLIENT_MODE", "record")
    monkeypatch.setenv("GOOGLE_GEMINI_BASE_URL", "https://example.invalid/unexpected-route")
    monkeypatch.setattr(genai, "Client", isolated_client)
    config = _neon_config(timeout_seconds=13, temperature=0.25)
    prompt = build_prompt(packet, "closed-book", max_tool_calls=1)
    params = api_gemini.build_request(packet, config, prompt)
    with api_gemini.make_client() as client:
        if outcome in {"http_503", "read_timeout", "redirect"}:
            with pytest.raises(Exception) as err:
                api_gemini.call(client, params, config["timeout_seconds"])
            assert api_suite.sdk_reason(err.value) == {
                "http_503": "http_status_503", "read_timeout": "timeout", "redirect": "response_error",
            }[outcome]
        else:
            assert api_gemini.call(client, params, config["timeout_seconds"]) == raw
    request, = requests
    assert request.method == "POST"
    assert str(request.url) == "https://generativelanguage.googleapis.com/v1/interactions"
    assert request.extensions["timeout"] == dict.fromkeys(("connect", "read", "write", "pool"), 13)
    assert json.loads(request.content) == {
        "model": "gemini-4-neon", "input": prompt,
        "generation_config": {
            "max_output_tokens": 2000, "thinking_level": "high", "thinking_summaries": "none",
            "tool_choice": "none", "temperature": 0.25,
        },
        "response_format": {"type": "text", "mime_type": "application/json", "schema": api_suite.api_schema(packet)},
        "background": False, "cache_control": {"mode": "off"}, "store": False, "stream": False, "tools": [],
    }
