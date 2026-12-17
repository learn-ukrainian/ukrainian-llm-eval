import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from test_research_scheduling import inputs
from test_research_scoring import sealed


def invoke(*args, cwd):
    source = Path(__file__).resolve().parents[2] / "src"
    environment = os.environ.copy()
    environment["PYTHONPATH"] = os.pathsep.join(
        item for item in (str(source), environment.get("PYTHONPATH", "")) if item
    )
    return subprocess.run([sys.executable, "-m", "ukrainian_llm_eval", *map(str, args)],
                          cwd=cwd, env=environment, text=True, capture_output=True, check=False)


def write(path, value):
    path.write_text(json.dumps(value), encoding="utf-8")
    return path


def test_cli_preparation_creates_gold_free_plan_and_preserves_existing_output(tmp_path):
    packets, plans, *_ = inputs()
    questions = write(tmp_path / "questions.json", packets["ulp"])
    denominator = write(tmp_path / "denominator.json", {"items": 2, "points": 2})
    output = tmp_path / "segments.json"
    argv = ("prepare-segments", "--questions", questions, "--denominator", denominator,
            "--suite", "ulp", "--protocol-sha256", "a" * 64, "--output", output)
    result = invoke(*argv, cwd=tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(output.read_text()) == plans["ulp"]
    before = output.read_bytes()
    assert "Виберіть" not in output.read_text() and "correct" not in output.read_text()
    assert invoke(*argv, cwd=tmp_path).returncode == 2
    assert output.read_bytes() == before


def test_cli_research_plan_checks_entire_cap_before_outputs_and_does_not_admit_execution(tmp_path):
    _, _, manifest, plan, _ = inputs(metered=True)
    spec = {name: manifest[name] for name in ("protocol_sha256", "suites", "routes", "scorer_sha256",
                                             "tool_policy_sha256", "repeats", "new_spend_cap_micro_usd")}
    source = write(tmp_path / "specification.json", spec)
    out_manifest, out_plan = tmp_path / "manifest.json", tmp_path / "plan.json"
    argv = ("plan-research", "--specification", source, "--manifest", out_manifest, "--execution-plan", out_plan)
    result = invoke(*argv, cwd=tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(result.stdout)["execution_admitted"] is False
    assert json.loads(out_manifest.read_text()) == manifest
    assert json.loads(out_plan.read_text()) == plan
    assert not (tmp_path / "evidence").exists()
    spec["new_spend_cap_micro_usd"] = plan["reservation_total_micro_usd"] - 1
    write(source, spec)
    rejected_manifest, rejected_plan = tmp_path / "rejected-manifest.json", tmp_path / "rejected-plan.json"
    result = invoke("plan-research", "--specification", source, "--manifest", rejected_manifest,
                    "--execution-plan", rejected_plan, cwd=tmp_path)
    assert result.returncode == 2
    assert not rejected_manifest.exists() and not rejected_plan.exists()


def test_cli_offline_research_scoring_uses_relative_custodian_paths(monkeypatch, tmp_path):
    args, bindings, execution_root = sealed(monkeypatch, tmp_path)
    packets, segments, keys, manifest, plan, configs, _ = args
    maps = {"schema": "ukrainian-llm-eval.research-scoring-inputs.v1"}
    for field, values in (("packets", packets), ("segment_plans", segments), ("keys", keys), ("configs", configs)):
        maps[field] = {}
        for identifier, value in values.items():
            path = write(tmp_path / (field + "-" + identifier + ".json"), value)
            maps[field][identifier] = path.name
    input_path = write(tmp_path / "scoring-inputs.json", maps)
    manifest_path = write(tmp_path / "manifest.json", manifest)
    plan_path = write(tmp_path / "plan.json", plan)
    bindings_path = write(tmp_path / "bindings.json", bindings)
    output = tmp_path / "report.json"
    argv = ("score-research", "--inputs", input_path, "--manifest", manifest_path, "--execution-plan", plan_path,
            "--execution-root", execution_root, "--scorer-bindings", bindings_path, "--output", output)
    result = invoke(*argv, cwd=tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(result.stdout) == {"cells": 6, "cells_scored": 6, "complete_triples": 2, "complete_pairs": 1}
    assert len(json.loads(output.read_text())["cells"]) == 6
    before = output.read_bytes()
    assert invoke(*argv, cwd=tmp_path).returncode == 2
    assert output.read_bytes() == before


def test_cli_sequential_plan_preserves_matrix_over_shared_cap(tmp_path):
    _, _, manifest, plan, _ = inputs(metered=True)
    spec = {name: manifest[name] for name in ("protocol_sha256", "suites", "routes", "scorer_sha256",
                                             "tool_policy_sha256", "repeats")}
    spec["new_spend_cap_micro_usd"] = 11
    spec["spending_policy"] = {
        "schema": "ukrainian-llm-eval.spending-policy.v1", "mode": "sequential_shared_cap",
        "ledger_id": "cli-shared-cap", "authorized_cap_micro_usd": 11,
        "reservation_scope": "whole_segment_before_first_request",
        "settlement": "authoritative_final_account_charge_only", "cap_stop": "not_executed_budget",
    }
    source = write(tmp_path / "spec.json", spec)
    output, schedule = tmp_path / "manifest.json", tmp_path / "plan.json"
    result = invoke("plan-research", "--specification", source, "--manifest", output,
                    "--execution-plan", schedule, cwd=tmp_path)
    assert result.returncode == 0, result.stderr
    frozen = json.loads(schedule.read_text())
    assert frozen["schema"] == "ukrainian-llm-eval.execution-plan.v2"
    assert frozen["reservation_total_micro_usd"] > 11
    # Only reservations gain the sequential experiment namespace; the full
    # candidate matrix and its denominators remain unchanged.
    comparable_cells = json.loads(json.dumps(frozen["cells"]))
    for current, legacy in zip(comparable_cells, plan["cells"], strict=True):
        for current_segment, legacy_segment in zip(current["segments"], legacy["segments"], strict=True):
            assert current_segment["reservation_id"] != legacy_segment["reservation_id"]
            current_segment["reservation_id"] = legacy_segment["reservation_id"]
    assert comparable_cells == plan["cells"]
    assert json.loads(output.read_text())["spending_policy"] == spec["spending_policy"]


def test_cli_rejects_relative_shared_ledger_before_loading_inputs(tmp_path):
    result = invoke("run-research", "--inputs", "absent.json", "--manifest", "absent.json",
                    "--execution-plan", "absent.json", "--execution-root", "run",
                    "--admission-specs", "absent.json", "--operator-authorizations", "absent.json",
                    "--shared-spending-ledger", "budget.sqlite", cwd=tmp_path)
    assert result.returncode == 2
    assert json.loads(result.stdout) == {"status": "failed", "error_class": "ExamError"}
    assert not (tmp_path / "run").exists()


def test_cli_research_runtime_map_resolves_relative_files_and_rejects_keys(tmp_path):
    packets, plans, _manifest, _plan, configs = inputs()
    write(tmp_path / "packet.json", packets["ulp"])
    write(tmp_path / "segments.json", plans["ulp"])
    write(tmp_path / "config.json", configs["fixture"])
    runtime = {
        "schema": "ukrainian-llm-eval.research-runtime-inputs.v1",
        "packets": {"ulp": "packet.json"},
        "segment_plans": {"ulp": "segments.json"},
        "configs": {"fixture": "config.json"},
    }
    from ukrainian_llm_eval.__main__ import _research_runtime_inputs

    loaded = _research_runtime_inputs(write(tmp_path / "runtime.json", runtime))
    assert loaded["packets"]["ulp"] == packets["ulp"]
    assert loaded["segment_plans"]["ulp"] == plans["ulp"]
    assert loaded["configs"]["fixture"] == configs["fixture"]

    runtime["keys"] = {"ulp": "key.json"}
    with pytest.raises(ValueError, match="runtime input map"):
        _research_runtime_inputs(write(tmp_path / "runtime-with-key.json", runtime))


def test_cli_research_rejects_frozen_admission_command_before_creating_candidate_root(tmp_path):
    packets, plans, manifest, plan, configs = inputs()
    for name, value in (("packet.json", packets["ulp"]), ("segments.json", plans["ulp"]),
                        ("config.json", configs["fixture"]), ("manifest.json", manifest), ("plan.json", plan)):
        write(tmp_path / name, value)
    runtime = write(tmp_path / "runtime.json", {
        "schema": "ukrainian-llm-eval.research-runtime-inputs.v1",
        "packets": {"ulp": "packet.json"},
        "segment_plans": {"ulp": "segments.json"},
        "configs": {"fixture": "config.json"},
    })
    # The command file is separate from candidate-visible benchmark inputs.
    write(tmp_path / "bad-command.json", {})
    write(tmp_path / "authorization.json", {})
    specs = write(tmp_path / "admission-specs.json", {
        "schema": "ukrainian-llm-eval.research-admission-specs.v1",
        "routes": {"fixture": "bad-command.json"},
    })
    authorizations = write(tmp_path / "authorizations.json", {
        "schema": "ukrainian-llm-eval.research-operator-authorizations.v1",
        "routes": {"fixture": "authorization.json"},
    })
    root = tmp_path / "candidate-evidence"
    result = invoke("run-research", "--inputs", runtime, "--manifest", tmp_path / "manifest.json",
                    "--execution-plan", tmp_path / "plan.json", "--execution-root", root,
                    "--admission-specs", specs, "--operator-authorizations", authorizations,
                    cwd=tmp_path)
    assert result.returncode == 2
    assert not root.exists()
    assert "candidate-evidence" not in result.stdout + result.stderr


def test_cli_native_output_default_is_frozen_and_read_by_run_research(monkeypatch, tmp_path):
    """Catches a research command that drops or cannot read the native policy (#67)."""
    import ukrainian_llm_eval.__main__ as cli
    from ukrainian_llm_eval import scheduling

    packets, plans, manifest, _plan, configs = inputs()
    spec = {name: manifest[name] for name in ("protocol_sha256", "suites", "routes", "scorer_sha256",
                                             "tool_policy_sha256", "repeats", "new_spend_cap_micro_usd")}
    out_manifest, out_plan = tmp_path / "manifest.json", tmp_path / "plan.json"
    argv = ("plan-research", "--specification", tmp_path / "specification.json",
            "--manifest", out_manifest, "--execution-plan", out_plan)
    del spec["suites"][0]["limits"]["max_output_tokens"]
    write(tmp_path / "specification.json", spec)
    assert invoke(*argv, cwd=tmp_path).returncode == 2
    assert not out_manifest.exists() and not out_plan.exists()
    spec["suites"][0]["limits"]["max_output_tokens"] = "native-default"
    write(tmp_path / "specification.json", spec)
    result = invoke(*argv, cwd=tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr

    for name, value in (("packet.json", packets["ulp"]), ("segments.json", plans["ulp"]),
                        ("config.json", configs["fixture"]), ("spec.json", {}), ("authorization.json", {})):
        write(tmp_path / name, value)
    runtime = write(tmp_path / "runtime.json", {
        "schema": "ukrainian-llm-eval.research-runtime-inputs.v1", "packets": {"ulp": "packet.json"},
        "segment_plans": {"ulp": "segments.json"}, "configs": {"fixture": "config.json"}})
    specs = write(tmp_path / "specs.json", {
        "schema": "ukrainian-llm-eval.research-admission-specs.v1", "routes": {"fixture": "spec.json"}})
    authorizations = write(tmp_path / "authorizations.json", {
        "schema": "ukrainian-llm-eval.research-operator-authorizations.v1", "routes": {"fixture": "authorization.json"}})
    seen = []

    def run_research(_packets, _plans, frozen, plan, configs, *_args, **_kwargs):
        seen.append((frozen, scheduling._research_config(configs["fixture"], frozen["suites"][0], frozen["repeats"])))
        return iter(())

    monkeypatch.setattr(cli, "run_research", run_research)
    cli.execute(cli.parser().parse_args([
        "run-research", "--inputs", str(runtime), "--manifest", str(out_manifest), "--execution-plan", str(out_plan),
        "--execution-root", str(tmp_path / "root"), "--admission-specs", str(specs),
        "--operator-authorizations", str(authorizations)]))
    frozen, effective = seen[0]
    assert frozen["suites"][0]["limits"]["max_output_tokens"] == "native-default"
    assert effective["max_output_tokens"] == "native-default"
