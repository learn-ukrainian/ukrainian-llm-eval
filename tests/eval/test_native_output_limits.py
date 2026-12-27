"""The explicit native output default across run, pair and frozen research (#67).

Every binary, credential probe and Sources listing is an offline fixture. These
tests prove what the evaluator sends and records, never a provider's real limit.
"""
from __future__ import annotations

import copy
import json
import sys

import pytest
from test_admission import inputs as admission_inputs
from test_answer_first_routes import ROUTES, config, fake_binary, mock_probes
from test_physical_json_framing import task_fixture
from test_research_scheduling import admit, fixture_budgets
from test_research_scheduling import inputs as research_inputs

from ukrainian_llm_eval import __main__ as cli
from ukrainian_llm_eval import adapters, execution, native_agy, native_codex, native_cursor, scheduling
from ukrainian_llm_eval.admission import build_admission_request, validate_admission_result
from ukrainian_llm_eval.benchmark_manifest import (
    build_execution_plan,
    build_experiment_manifest,
    validate_execution_plan,
)
from ukrainian_llm_eval.core import ExamError, digest

NATIVE = "native-default"
OVERRIDE = "CLAUDE_CODE_MAX_OUTPUT_TOKENS"


def validate(value):
    reader = {"codex": native_codex.validate_config, "cursor": native_cursor.validate_config,
              "agy": native_agy.validate_config}.get(value["adapter"], adapters.validate_config)
    return reader(value)


def expected_identity(adapter, selection):
    numeric = selection != NATIVE
    return {"max_output_tokens_configured": selection,
            "max_output_tokens_requested": selection if numeric and adapter == "claude" else None,
            "max_output_tokens_mechanism": "runtime-default" if not numeric else
                "environment-requested" if adapter == "claude" else "numeric-metadata-not-forwarded",
            "max_output_tokens_effective": "unknown"}


def output_fields(identity):
    return {key: value for key, value in identity.items() if key.startswith("max_output_tokens_")}


def spy_child(monkeypatch):
    """Record the argv and environment of each real child process."""
    seen = []
    for owner, name in ((adapters, "run_native_process"), (native_codex, "_run_process")):
        real = getattr(owner, name)

        def run(argv, *, _real=real, **kwargs):
            seen.append((list(argv), dict(kwargs["env"])))
            return _real(argv, **kwargs)

        monkeypatch.setattr(owner, name, run)
    return seen


@pytest.mark.parametrize("adapter,model", ROUTES)
@pytest.mark.parametrize("command,condition", [("run", "closed-book"), ("run", "sources"), ("pair", "both")])
@pytest.mark.parametrize("selection", [NATIVE, 8192])
def test_cli_run_and_pair_send_and_record_the_selected_policy(adapter, model, command, condition, selection,
                                                              tmp_path, monkeypatch):
    """Catches an evaluator override surviving under native, or an unknown limit reported as known."""
    packet, _key, answers, _score = task_fixture("ulp")
    binary, *_ = fake_binary(tmp_path, adapter, model, answers)
    mock_probes(monkeypatch, tmp_path, binary)
    monkeypatch.setenv(OVERRIDE, "77777")
    seen = spy_child(monkeypatch)
    questions, settings = tmp_path / "questions.json", tmp_path / "config.json"
    questions.write_text(json.dumps(packet))
    settings.write_text(json.dumps({**config(adapter, model, binary), "max_output_tokens": selection}))
    argv = ["ukrainian-llm-eval", command, "--questions", str(questions), "--config", str(settings)]
    if command == "run":
        argv += ["--condition", condition, "--output", str(tmp_path / "result.json")]
    else:
        argv += ["--out-dir", str(tmp_path / "pair")]
    if condition != "closed-book":
        monkeypatch.setenv("SOURCES_MCP_URL", "https://reference.invalid/mcp")
    monkeypatch.setattr(sys, "argv", argv)
    assert not cli.execute(cli.parser().parse_args())
    paths = [tmp_path / "result.json"] if command == "run" else sorted((tmp_path / "pair").glob("*.json"))
    results = [value for value in (json.loads(path.read_text()) for path in paths)
               if value.get("schema") == "zno-nmt.run.v1"]
    assert len(results) == len(seen) == (1 if command == "run" else 2)
    for result in results:
        assert result["status"] == "ok", result
        assert output_fields(result["identity"]) == expected_identity(adapter, selection)
    for argv, env in seen:
        assert env.get(OVERRIDE) == (str(selection) if adapter == "claude" and selection != NATIVE else None)
        assert not any(NATIVE in arg or "max_output" in arg for arg in argv)


@pytest.mark.parametrize("adapter,model", ROUTES)
@pytest.mark.parametrize("bad", [None, 0, -1, True, False, 1.5, "", "8192", "native", "Native-Default", [NATIVE]])
def test_invalid_or_missing_selection_is_refused(adapter, model, bad, tmp_path):
    value = config(adapter, model, tmp_path / "unused")
    assert validate({**value, "max_output_tokens": NATIVE})["max_output_tokens"] == NATIVE
    with pytest.raises(adapters.AdapterError):
        validate({**value, "max_output_tokens": bad})
    del value["max_output_tokens"]
    with pytest.raises(adapters.AdapterError):
        validate(value)


def research(selection, *, metered=False):
    """Freeze the scheduling fixture under one output selection; missing means absent."""
    packets, plans, manifest, _plan, configs = research_inputs(metered=metered)
    suites, routes = copy.deepcopy(manifest["suites"]), copy.deepcopy(manifest["routes"])
    if selection is None:
        del suites[0]["limits"]["max_output_tokens"]
    else:
        suites[0]["limits"]["max_output_tokens"] = selection
    if selection == NATIVE:
        for route in routes:
            route["config"] = configs[route["route_id"]]
    manifest = build_experiment_manifest(manifest["protocol_sha256"], suites, routes,
                                         scorer_sha256=manifest["scorer_sha256"],
                                         tool_policy_sha256=manifest["tool_policy_sha256"])
    return packets, plans, manifest, build_execution_plan(manifest), configs


def test_frozen_plan_binds_native_policy_and_old_integer_plans_stay_readable():
    """Catches a plan that hides the policy, or a schema change that strands old plans."""
    _, _, native, native_plan, _ = research(NATIVE)
    _, _, integer, integer_plan, _ = research(100)
    _, _, original, original_plan, _ = research_inputs()
    assert (integer, integer_plan) == (original, original_plan)
    assert native["suites"][0]["limits"]["max_output_tokens"] == NATIVE
    assert validate_execution_plan(native, native_plan) == native_plan
    with pytest.raises(ExamError):
        validate_execution_plan(native, integer_plan)
    for bad in (None, 0, True, "8192", "native"):
        with pytest.raises(ExamError):
            research(bad)
    with pytest.raises(ExamError, match="native output default requires"):
        research(NATIVE, metered=True)


@pytest.mark.parametrize("selection", [NATIVE, 100])
def test_research_execution_receives_the_frozen_policy(selection, monkeypatch, tmp_path):
    args = research(selection)
    seen, requests = [], []

    def execute(packet, value, condition, **_kwargs):
        seen.append(value["max_output_tokens"])
        return {"schema": "zno-nmt.run.v1", "packet_sha256": packet["packet_sha256"], "status": "ok",
                "responses": {item["id"]: "A" for item in packet["items"]},
                "identity": {"model": value["model"], "effective_effort": "unknown", "session_id": f"s{len(seen)}"},
                "metrics": {"tool_calls": 0, "cost_usd": None}}

    def probe(*probe_args, request, **kwargs):
        requests.append(request["requirements"]["max_output_tokens"])
        return admit(*probe_args, request=request, **kwargs)

    probe.prepare = admit.prepare
    monkeypatch.setattr(execution, "run_exam", execute)
    progress = list(scheduling.run_research(*args, tmp_path / "research", admission_probe=probe,
                                            request_budget_controller=fixture_budgets))
    assert all(item["status"] == "ok" for item in progress)
    assert seen == requests == [selection] * 12


def test_admission_native_policy_needs_the_same_explicit_capability_claim():
    """Catches an integer capability admitted for native, or native admitted for an integer plan."""
    _, request, route, settings, kwargs = admission_inputs("verified_subscription")
    result = admission_inputs("verified_subscription")[0]

    def check(required, claimed):
        value = {**settings, "max_output_tokens": required}
        frozen, claim = copy.deepcopy(route), copy.deepcopy(result)
        claim["capability"]["state"]["max_output_tokens"] = claimed
        state = digest(claim["capability"]["state"])
        frozen["capability_evidence_sha256"] = claim["capability"]["state_sha256"] = state
        needs = request["requirements"]
        fresh = build_admission_request(frozen, value, request["condition"], input_utf8_bytes=needs["input_utf8_bytes"],
                                        tool_policy_sha256=needs["tool_policy_sha256"],
                                        composite_sha256=request["composite_sha256"], now=kwargs["now"])
        assert fresh["requirements"]["max_output_tokens"] == required
        claim.update(nonce=fresh["nonce"], request_sha256=fresh["request_sha256"], observed_at=kwargs["now"].isoformat())
        return validate_admission_result(claim, fresh, frozen, value, **kwargs)

    assert check(NATIVE, NATIVE)
    assert check(100, 100)
    for required, claimed in ((NATIVE, 100), (100, NATIVE), (NATIVE, None), (NATIVE, [NATIVE]), (100, 99)):
        with pytest.raises(ExamError):
            check(required, claimed)
