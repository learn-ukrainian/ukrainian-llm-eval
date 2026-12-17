"""Offline acceptance of the same writing entry point and ledger used on restart."""

import base64
import hashlib
import json
import os
import shutil
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from test_native_admission_probes import PROBES, opus_stream, opus_values
from test_writing_http import raw, response

from ukrainian_llm_eval import __main__, admission, admission_command, writing
from ukrainian_llm_eval import writing_http as wire
from ukrainian_llm_eval.core import digest, read_json, write_private_json
from ukrainian_llm_eval.evidence import EvidenceStore
from ukrainian_llm_eval.spending_ledger import SharedSpendingLedger, SpendingCapExceeded

BUILDER = b"synthetic writing builder"
# Fixture arithmetic only. No account, tariff or authorization proof.
RATES = {wire.SOL: (2, 10, 2, 10), wire.ASTRA: (8, 40, 16, 60), wire.NEON: (3, 15, 3, 15)}


def specification(mode="fixture", *, extended=False):
    prompts = []
    kinds = [("word", 8), ("sentence", 8), ("story", 4)]
    if extended:
        kinds.append(("explanation", 4))
    for kind, number in kinds:
        for n in range(number):
            text = f"synthetic {kind} {n}"
            prompts.append(
                {
                    "kind": kind,
                    "id": f"{kind}-{n}",
                    "input": text,
                    "provenance": "fixture",
                    "input_sha256": hashlib.sha256(text.encode()).hexdigest(),
                }
            )
    routes = {}
    for model in wire.MODELS:
        if model == wire.OPUS:
            billing = {
                "kind": "verified_subscription",
                "active": True,
                "paid_fallback_enabled": False,
                "extra_usage_enabled": False,
            }
        else:
            i, o, high_i, high_o = RATES[model]
            credit = extended or model == wire.NEON
            balance = 2_000_000 if model == wire.NEON else 10_000_000
            billing = {
                "kind": "existing_credit" if credit else "metered",
                "credit_available_micro_usd": balance if credit else None,
                "pricing_evidence_sha256": digest(["synthetic tariff", model]),
                "counter_evidence_sha256": digest(["synthetic counter", model]),
                "counter_max_micro_usd": 0,
                "tier": "standard",
                "counter_semantics": writing.INPUT_SEMANTICS,
                "standard": {"input": i * 10**6, "output": o * 10**6},
                "upper": {"input": high_i * 10**6, "output": high_o * 10**6},
            }
        identity = wire.identity(model)
        routes[model] = {
            "identity": identity,
            "account_sha256": digest(["fixture", identity["account"]]),
            "auth_evidence_sha256": digest(["synthetic auth", model]),
            "authorization_sha256": digest(["synthetic permission", model]),
            "billing": billing,
        }
    return {
        "mode": mode,
        **({"fixture_preflight_input_tokens": 10_000} if mode == "fixture" else {}),
        "revision": "a" * 40,
        "builder_sha256": hashlib.sha256(BUILDER).hexdigest(),
        "prompts": prompts,
        "rubric": "synthetic rubric",
        "routes": routes,
    }


def encoded(value):
    return base64.b64encode(raw(value)).decode()


def tape(plan):
    spec = plan["specification"]
    accounts = {
        m: {k: r[k] for k in ("account_sha256", "identity", "auth_evidence_sha256")} for m, r in spec["routes"].items()
    }
    accounts[wire.OPUS]["subscription"] = spec["routes"][wire.OPUS]["billing"].copy()
    replies = {}
    for cell in plan["cells"]:
        model = cell["model"]
        pair = {cell["request_sha256"]: encoded(response(model))}
        if model != wire.OPUS:
            count = (
                {"totalTokens": 8000}
                if model == wire.NEON
                else {"object": "response.input_tokens", "input_tokens": 8000}
            )
            pair[cell["count_request_sha256"]] = encoded(count)
        replies[cell["attempt_id"]] = pair
    return {"accounts": accounts, "replies": replies}


def inputs(root, spec=None):
    plan = writing.freeze(spec or specification(), BUILDER, root)
    return plan, digest(plan), BUILDER, root


def ledger(root):
    return SharedSpendingLedger(root / "spending.sqlite3", **writing.LEDGER_POLICY)


def cli(cwd, *args, status=0):
    env = {"PYTHONPATH": str(Path(__file__).resolve().parents[2] / "src")}
    process = subprocess.run(
        [sys.executable, "-m", "ukrainian_llm_eval", *map(str, args)],
        cwd=cwd,
        text=True,
        capture_output=True,
        env=env,
        check=False,
    )
    assert process.returncode == status, (process.stdout, process.stderr)
    return json.loads(process.stdout)


def test_cli_seals_80_distinct_common_inputs_raw_and_scored_custody_without_leaking_answers(tmp_path):
    root = tmp_path / "pilot"
    (tmp_path / "builder").write_bytes(BUILDER)
    write_private_json(tmp_path / "spec.json", specification())
    args = ("--builder", "builder", "--root", root, "--manifest", "plan.json")
    planned = cli(tmp_path, "plan-writing", *args, "--specification", "spec.json")
    plan = read_json(tmp_path / "plan.json")
    assert planned == {"attempts": 80, "manifest_sha256": digest(plan), "maximum_micro_usd": 8_120_000}
    assert plan["standard_micro_usd"] == 5_720_000
    args += ("--manifest-sha256", digest(plan))
    write_private_json(tmp_path / "fixture.json", tape(plan))
    report = cli(tmp_path, "run-writing", *args, "--fixture", "fixture.json")
    assert report["completed"] == report["attempts"] == report["pending_scoring"] == 80
    assert report["failed"] == 0 and report["mode"] == "fixture"
    assert report["ledger"]["reservation_count"] == 60
    assert report["ledger"]["authoritative_charges_micro_usd"] == 0
    assert report["ledger"]["usage_upper_bounds_micro_usd"] == 6_760_000
    assert report["ledger"]["unresolved_gross_micro_usd"] == 0
    assert "sample" not in json.dumps(report)
    assert cli(tmp_path, "verify-writing", *args, "--raw-seal-sha256", report["raw_seal_sha256"]) == report
    attempts = EvidenceStore(root / "evidence").verify_all()
    assert len(attempts) == 80
    for prompt in plan["specification"]["prompts"]:
        rows = [r for r in attempts.values() if r["metadata"]["prompt"] == prompt]
        assert {r["metadata"]["cell"]["model"] for r in rows} == set(wire.MODELS)
        assert all(r["result"]["answer"]["text"] == "sample" and r["result"]["score"] == writing.PENDING for r in rows)
    scores = {
        "raw_seal_sha256": report["raw_seal_sha256"],
        "rubric_sha256": plan["rubric_sha256"],
        "scores": {
            k: {
                "final_sha256": r["final_sha256"],
                "review_evidence_sha256": digest(["fixture", k]),
                "score": {"fixture": True},
            }
            for k, r in attempts.items()
        },
    }
    write_private_json(tmp_path / "scores.json", scores)
    scored = cli(tmp_path, "verify-writing", *args, "--scores", "scores.json", "--scores-sha256", digest(scores))
    assert scored["pending_scoring"] == 0 and scored["raw_seal_sha256"] == report["raw_seal_sha256"]
    scores["scores"][next(iter(attempts))]["final_sha256"] = "0" * 64
    with pytest.raises(ValueError, match="wrong attempt"):
        writing.verify(plan, digest(plan), BUILDER, root, scores=scores, scores_sha256=digest(scores))
    final = root / "evidence" / "attempts" / next(iter(attempts)) / "final.json"
    final.write_bytes(final.read_bytes().replace(b"sample", b"altered"))
    cli(tmp_path, "verify-writing", *args, status=2)


def test_cli_failed_explanation_retains_all_96_cells_and_cannot_replay_or_hide_foreign_costs(tmp_path):
    root = tmp_path / "pilot"
    spec = specification(extended=True)
    (tmp_path / "builder").write_bytes(BUILDER)
    write_private_json(tmp_path / "spec", spec)
    args = ("--builder", "builder", "--root", root, "--manifest", "plan")
    planned = cli(tmp_path, "plan-writing", *args, "--specification", "spec")
    plan = read_json(tmp_path / "plan")
    assert planned == {"attempts": 96, "manifest_sha256": digest(plan), "maximum_micro_usd": 10_832_000}
    assert plan["standard_micro_usd"] == 7_696_000 and plan["max_input_tokens"] == 8000
    assert len({c["attempt_id"] for c in plan["cells"]}) == 96
    expected = {
        (f"{kind}-{n}", model, limit)
        for kind, size, limit in (
            ("word", 8, 2000),
            ("sentence", 8, 2000),
            ("story", 4, 6000),
            ("explanation", 4, 6000),
        )
        for n in range(size)
        for model in wire.MODELS
    }
    assert {(c["prompt_id"], c["model"], c["max_combined_output_tokens"]) for c in plan["cells"]} == expected
    fixture = tape(plan)
    failed = plan["cells"][-2]
    assert failed["model"] == wire.NEON
    fixture["replies"][failed["attempt_id"]][failed["request_sha256"]] = encoded(response(wire.NEON, output=6001))
    write_private_json(tmp_path / "fixture", fixture)
    args += ("--manifest-sha256", digest(plan))
    run = ("run-writing", *args, "--fixture", "fixture")
    report = cli(tmp_path, *run, status=2)
    assert (report["attempts"], report["completed"], report["failed"]) == (96, 95, 1)
    assert report["ledger"]["reservation_count"] == 72
    assert report["ledger"]["unresolved_gross_micro_usd"] == failed["maximum_micro_usd"]
    assert cli(tmp_path, *run, status=2) == report
    assert cli(tmp_path, "verify-writing", *args, "--raw-seal-sha256", report["raw_seal_sha256"], status=2) == report
    ledger(root).reserve("foreign", {}, maximum_micro_usd=1, funding_kind="metered", account_sha256="b" * 64)
    with pytest.raises(ValueError, match="foreign writing reservation"):
        writing.verify(plan, digest(plan), BUILDER, root)


def test_schedule_namespaces_cannot_share_a_capsule_or_rebind_an_old_runtime(tmp_path, monkeypatch):
    root = tmp_path / "pilot"
    old = inputs(root)
    new = inputs(root, specification(extended=True))
    legacy = {c["attempt_id"] for c in old[0]["cells"]}
    assert digest(["ukrainian-llm-eval.writing.v1", "word-0", wire.SOL]) in legacy
    assert legacy.isdisjoint(c["attempt_id"] for c in new[0]["cells"])
    writing.run(*old, fixture=tape(old[0]))
    monkeypatch.setattr(writing.FixtureTransport, "post", lambda *a: pytest.fail("unexpected count"))
    with pytest.raises(ValueError, match="foreign"):
        writing.run(*new, fixture=tape(new[0]))
    monkeypatch.setattr(writing, "implementation_sha256", lambda: "b" * 64)
    for args in (old, new):
        with pytest.raises(ValueError, match="implementation drift"):
            writing.verify(*args)
        with pytest.raises(ValueError, match="implementation drift"):
            writing.run(*args, fixture=tape(args[0]))


@pytest.mark.parametrize("defect", ["length", "mix", "duplicate", "metered", "authorization", "standard", "upper"])
def test_24_cue_freeze_rejects_mixed_schedules_funding_and_tariff_drift(tmp_path, defect):
    spec = specification(extended=True)
    prompts = spec["prompts"]
    route = spec["routes"][wire.NEON]
    if defect == "length":
        prompts.pop()
    elif defect == "mix":
        prompts[-1]["kind"] = "story"
    elif defect == "duplicate":
        prompts[-1]["id"] = prompts[0]["id"]
    elif defect == "metered":
        route["billing"].update(kind="metered", credit_available_micro_usd=None)
    elif defect == "authorization":
        route["authorization_sha256"] = None
    else:
        spec["routes"][wire.ASTRA]["billing"][defect]["output"] += 1
    with pytest.raises(ValueError):
        inputs(tmp_path, spec)


def test_24_cue_cli_count_fee_refuses_over_cap_before_plan_or_first_request(tmp_path):
    spec = specification(extended=True)
    spec["routes"][wire.SOL]["billing"]["counter_max_micro_usd"] = 590_334
    (tmp_path / "builder").write_bytes(BUILDER)
    write_private_json(tmp_path / "spec", spec)
    args = ("--builder", "builder", "--root", "pilot", "--manifest", "plan")
    refusal = cli(tmp_path, "plan-writing", *args, "--specification", "spec", status=2)
    assert refusal["error_class"] == "SpendingCapExceeded"
    assert not (tmp_path / "pilot").exists() and not (tmp_path / "plan").exists()
    spec["routes"][wire.SOL]["billing"]["counter_max_micro_usd"] -= 1
    assert inputs(tmp_path, spec)[0]["maximum_micro_usd"] == 24_999_992


@pytest.mark.parametrize("defect", ["shared_credit", "neon_credit", "unresolved", "settled"])
def test_24_cue_start_refuses_insufficient_credit_or_unmatched_ledger_before_count(tmp_path, monkeypatch, defect):
    spec = specification(extended=True)
    root = tmp_path / "pilot"
    if defect == "shared_credit":
        for model in (wire.SOL, wire.ASTRA):
            spec["routes"][model]["billing"]["credit_available_micro_usd"] = 9_055_999
    elif defect == "neon_credit":
        spec["routes"][wire.NEON]["billing"]["credit_available_micro_usd"] = 1_775_999
    else:
        shared = ledger(root)
        shared.reserve("prior", {}, maximum_micro_usd=1, funding_kind="metered", account_sha256="b" * 64)
        if defect == "settled":
            shared.settle("prior", charged_micro_usd=1, evidence_sha256="c" * 64)
    args = inputs(root, spec)
    monkeypatch.setattr(writing.FixtureTransport, "post", lambda *a: pytest.fail("unexpected count"))
    with pytest.raises(ValueError, match="credit|unreconciled|foreign"):
        writing.run(*args, fixture=tape(args[0]))
    assert EvidenceStore(root / "evidence").verify_all() == {}


@pytest.mark.parametrize(
    "defect",
    [
        "mix",
        "duplicate",
        "changed",
        "account",
        "endpoint",
        "model",
        "effort",
        "tariff",
        "fee",
        "counter",
        "approval",
        "fallback",
        "extra",
        "subscription",
        "length",
    ],
)
def test_freeze_rejects_unreviewed_material_and_route_drift(tmp_path, defect):
    spec = specification()
    prompts, routes = spec["prompts"], spec["routes"]
    paid = routes[wire.SOL]
    native = routes[wire.OPUS]["billing"]
    if defect == "mix":
        prompts[0]["kind"] = "story"
    elif defect == "duplicate":
        prompts[1] = dict(prompts[0], id="other")
    elif defect == "changed":
        prompts[0]["input"] += "!"
    elif defect == "length":
        prompts[0].update(input="x" * 8000, input_sha256=hashlib.sha256(b"x" * 8000).hexdigest())
    elif defect == "account":
        paid["account_sha256"] = "a" * 64
    elif defect in ("endpoint", "model", "effort"):
        paid["identity"][defect] = "other"
    elif defect == "tariff":
        paid["billing"]["standard"]["input"] = 1
    elif defect == "fee":
        paid["billing"]["counter_max_micro_usd"] = None
    elif defect == "counter":
        paid["billing"]["counter_evidence_sha256"] = None
    elif defect == "approval":
        paid["authorization_sha256"] = None
    elif defect == "fallback":
        native["paid_fallback_enabled"] = True
    elif defect == "extra":
        native["extra_usage_enabled"] = True
    else:
        native["active"] = False
    with pytest.raises(ValueError):
        inputs(tmp_path, spec)


def test_study_and_unattested_native_identity_stop_before_any_transport(tmp_path):
    root = tmp_path / "pilot"
    args = inputs(root, specification("study"))
    with pytest.raises(ValueError, match="entitlement"):
        writing.run(*args, fixture=tape(args[0]))
    args = inputs(root)
    fixture = tape(args[0])
    fixture["accounts"][wire.OPUS]["account_sha256"] = "d" * 64
    with pytest.raises(ValueError, match="admission"):
        writing.run(*args, fixture=fixture)
    assert not root.exists()


def test_manifest_builder_implementation_and_altered_body_fail_before_send(tmp_path):
    args = inputs(tmp_path / "pilot")
    plan, pin, _, root = args
    fixture = tape(plan)
    with pytest.raises(ValueError, match="builder"):
        writing.run(plan, pin, b"different", root, fixture=fixture)
    plan["cells"][0]["request_sha256"] = "a" * 64
    with pytest.raises(ValueError, match="unapproved"):
        writing.run(*args, fixture=fixture)
    with pytest.raises(ValueError, match="drift"):
        writing.run(plan, digest(plan), BUILDER, root, fixture=fixture)
    plan = inputs(root)[0]
    plan["implementation_sha256"] = "b" * 64
    with pytest.raises(ValueError, match="drift"):
        writing.run(plan, digest(plan), BUILDER, root, fixture=fixture)
    assert not root.exists()


def test_fee_and_existing_credit_whole_schedule_refusal_before_even_first_count(tmp_path, monkeypatch):
    root = tmp_path / "pilot"
    spec = specification()
    billing = spec["routes"][wire.SOL]["billing"]
    billing["counter_max_micro_usd"] = 844_001
    with pytest.raises(SpendingCapExceeded):
        inputs(root, spec)
    billing["counter_max_micro_usd"] = 844_000
    args = inputs(root, spec)
    assert args[0]["maximum_micro_usd"] == 25_000_000
    ledger(root).reserve(
        "prior",
        {},
        maximum_micro_usd=1,
        funding_kind="existing_credit",
        account_sha256="b" * 64,
        credit_available_micro_usd=1,
    )
    monkeypatch.setattr(writing.FixtureTransport, "post", lambda *a: pytest.fail("unexpected count"))
    with pytest.raises(SpendingCapExceeded, match="gross"):
        writing.run(*args, fixture=tape(args[0]))
    assert EvidenceStore(root / "evidence").verify_all() == {}


def test_boundary_timeout_missing_usage_and_restart_never_replay_uncertain_requests(tmp_path, monkeypatch):
    root = tmp_path / "pilot"
    args = inputs(root)
    plan = args[0]
    fixture = tape(plan)
    over, exact, missing, native, interrupted = plan["cells"][:5]
    fixture["replies"][over["attempt_id"]][over["count_request_sha256"]] = encoded(
        {"object": "response.input_tokens", "input_tokens": 8001}
    )
    fixture["replies"][missing["attempt_id"]][missing["request_sha256"]] = encoded({"modelVersion": wire.NEON})
    sent = []
    original = writing.FixtureTransport.post

    def observe(self, key, request):
        cell = next(c for c in plan["cells"] if c["attempt_id"] == key)
        reservation = ledger(root).get(key)
        assert reservation["state"] == "unresolved" and reservation["maximum_micro_usd"] == cell["maximum_micro_usd"]
        assert (key, request.sha256) not in sent
        sent.append((key, request.sha256))
        if request.sha256 == cell["request_sha256"]:
            events = (root / "evidence" / "attempts" / key / "events.jsonl").read_text().splitlines()
            commit = json.loads(events[-1])
            assert commit["kind"] == "input_committed"
            assert commit["payload"]["input_tokens"] == 8000
            assert commit["payload"]["request_sha256"] == request.sha256
            if cell == exact:
                raise TimeoutError("synthetic transport timeout")
            if cell == interrupted:
                raise KeyboardInterrupt
        return original(self, key, request)

    monkeypatch.setattr(writing.FixtureTransport, "post", observe)
    with pytest.raises(KeyboardInterrupt):
        writing.run(*args, fixture=fixture)
    attempts = EvidenceStore(root / "evidence").verify_all()
    assert len(attempts) == 5
    assert (over["attempt_id"], over["request_sha256"]) not in sent
    assert attempts[over["attempt_id"]]["result"]["failure"] == "counter_rejected"
    assert attempts[exact["attempt_id"]]["result"]["failure"] == "timeout"
    assert attempts[missing["attempt_id"]]["result"]["failure"] == "response_rejected"
    assert attempts[native["attempt_id"]]["result"]["answer"]["input_tokens"] == 8001
    assert attempts[interrupted["attempt_id"]]["terminal_status"] == "interrupted"
    exposure = sum(c["maximum_micro_usd"] for c in (over, exact, missing, interrupted))
    assert ledger(root).snapshot()["unresolved_gross_micro_usd"] == exposure
    report = writing.run(*args, fixture=fixture)
    assert report["failed"] == 4 and len(sent) == 119
    assert report["ledger"]["unresolved_gross_micro_usd"] == exposure
    assert writing.verify(*args) == report


def test_abandoned_generation_cannot_be_submitted_again_after_uncaught_exit(tmp_path, monkeypatch):
    root = tmp_path / "pilot"
    args = inputs(root)
    plan = args[0]
    cell = plan["cells"][0]
    original = writing.FixtureTransport.post

    def crash(self, key, request):
        if request.sha256 == cell["request_sha256"]:
            raise SystemExit
        return original(self, key, request)

    monkeypatch.setattr(writing.FixtureTransport, "post", crash)
    with pytest.raises(SystemExit):
        writing.run(*args, fixture=tape(plan))
    store = EvidenceStore(root / "evidence")
    assert not store.verify(cell["attempt_id"])["complete"]
    with pytest.raises(ValueError, match="unsealed"):
        writing.verify(*args)
    report = writing.run(*args, fixture=tape(plan))
    assert report["failed"] == 1
    assert store.verify(cell["attempt_id"])["terminal_status"] == "interrupted"
    assert report["ledger"]["unresolved_gross_micro_usd"] == cell["maximum_micro_usd"]


@pytest.mark.parametrize("paid", [False, True])
def test_24_cue_resume_never_repeats_a_started_request_or_runs_past_uncertain_cost(tmp_path, monkeypatch, paid):
    root = tmp_path / "pilot"
    args = inputs(root, specification(extended=True))
    plan = args[0]
    cell = plan["cells"][0 if paid else 3]
    method = "post" if paid else "native"
    original = getattr(writing.FixtureTransport, method)
    sent = set()

    def interrupt(self, key, request, *controls):
        assert (key, request.sha256) not in sent
        sent.add((key, request.sha256))
        if request.sha256 == cell["request_sha256"]:
            raise SystemExit
        return original(self, key, request, *controls)

    monkeypatch.setattr(writing.FixtureTransport, method, interrupt)
    with pytest.raises(SystemExit):
        writing.run(*args, fixture=tape(plan))
    if paid:
        with pytest.raises(ValueError, match="unreconciled"):
            writing.run(*args, fixture=tape(plan))
        assert len(sent) == 2
        with pytest.raises(ValueError, match="incomplete writing denominator"):
            writing.verify(*args)
    else:
        report = writing.run(*args, fixture=tape(plan))
        assert len(sent) == 24 and report["attempts"] == 96 and report["failed"] == 1
        assert writing.verify(*args) == report
    assert EvidenceStore(root / "evidence").verify(cell["attempt_id"])["terminal_status"] == "interrupted"


def test_changed_generation_after_counter_cannot_reach_transport(tmp_path, monkeypatch):
    args = inputs(tmp_path / "pilot")
    first = args[0]["cells"][0]
    original = writing.FixtureTransport.post
    build = wire.requests_for
    changed = False

    def altered(model, account, text, limit):
        if changed and model == wire.SOL and text == "synthetic word 0":
            text += " extra"
        return build(model, account, text, limit)

    def intercept(self, key, request):
        nonlocal changed
        if key == first["attempt_id"]:
            assert request.sha256 == first["count_request_sha256"]
            changed = True
        return original(self, key, request)

    monkeypatch.setattr(wire, "requests_for", altered)
    monkeypatch.setattr(writing.FixtureTransport, "post", intercept)
    report = writing.run(*args, fixture=tape(args[0]))
    assert report["failed"] == 1
    assert report["ledger"]["unresolved_gross_micro_usd"] == first["maximum_micro_usd"]


def test_atomic_cap_lost_after_preflight_refuses_before_charged_counter(tmp_path, monkeypatch):
    root = tmp_path / "pilot"
    spec = specification()
    spec["routes"][wire.SOL]["billing"]["counter_max_micro_usd"] = 50
    args = inputs(root, spec)
    first = args[0]["cells"][0]
    assert first["maximum_micro_usd"] == 36_050
    original = writing._capacity

    def competing_credit(shared, plan, remaining, reservations):
        original(shared, plan, remaining, reservations)
        ledger(root).reserve(
            "competing",
            {},
            maximum_micro_usd=25_000_000 - 36_049,
            account_sha256="b" * 64,
            funding_kind="existing_credit",
            credit_available_micro_usd=25_000_000,
        )

    monkeypatch.setattr(writing, "_capacity", competing_credit)
    monkeypatch.setattr(writing.FixtureTransport, "post", lambda *a: pytest.fail("unfunded count"))
    with pytest.raises(SpendingCapExceeded):
        writing.run(*args, fixture=tape(args[0]))
    receipt = EvidenceStore(root / "evidence").verify(first["attempt_id"])
    assert receipt["result"]["failure"] == "cap_refused"
    assert ledger(root).get(first["attempt_id"]) is None


def test_sealed_response_survives_exit_before_settlement_and_relocated_copy_cannot_run(tmp_path, monkeypatch):
    root = tmp_path / "pilot"
    args = inputs(root)
    plan = args[0]
    first = plan["cells"][0]
    original = writing._settle

    def crash(shared, receipt):
        if receipt["attempt_id"] == first["attempt_id"]:
            raise SystemExit
        original(shared, receipt)

    monkeypatch.setattr(writing, "_settle", crash)
    with pytest.raises(SystemExit):
        writing.run(*args, fixture=tape(plan))
    assert ledger(root).get(first["attempt_id"])["state"] == "unresolved"
    old = EvidenceStore(root / "evidence").verify(first["attempt_id"])
    assert old["terminal_status"] == "completed"
    monkeypatch.setattr(writing, "_settle", original)
    report = writing.run(*args, fixture=tape(plan))
    assert report["completed"] == 80
    assert ledger(root).get(first["attempt_id"])["settlement_evidence_sha256"] == old["final_sha256"]
    moved = root.rename(tmp_path / "moved")
    copied = (*args[:3], moved)
    assert writing.verify(*copied, raw_seal_sha256=report["raw_seal_sha256"]) == report
    with pytest.raises(ValueError, match="drift"):
        writing.run(*copied, fixture=tape(plan))


def _file_sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _native_fixture(directory, states):
    """The snapshot uses the real probe, stream parser and writer, with local status and CLI doubles."""
    auth, profile, usage = opus_values()
    auth.update(apiProvider="firstParty")
    child = {
        "email": auth["email"],
        "organization": auth["orgId"],
        "subscriptionType": "Claude Max",
        "apiProvider": "firstParty",
    }
    events = opus_stream()
    events[-1]["usage"].update(input_tokens=42, cache_read_input_tokens=9000, cache_creation_input_tokens=958)
    binary = directory / "synthetic-claude"
    binary.write_text(
        f"#!{sys.executable}\nauth={auth!r}\nchild={child!r}\nevents={events!r}\n"
        + """
import json, os, sys
from pathlib import Path
root = Path(__file__).parent
assert not {"OPENAI_API_KEY", "GOOGLE_API_KEY", "ANTHROPIC_API_KEY", "ADMISSION_BEARER_TOKEN"} & os.environ.keys()
if sys.argv[1:] == ["auth", "status", "--json"]:
    if (root / "wrong-login").exists():
        auth["orgId"] = "wrong"
    print(json.dumps(auth))
    sys.exit(0)
assert os.environ["ANTHROPIC_MAX_RETRIES"] == "0" and "--fallback-model" not in sys.argv
init = json.loads(input())
print(json.dumps({"type":"control_response","response":{"subtype":"success",
    "request_id":init["request_id"],"response":{"account":child}}}), flush=True)
message = json.loads(input())
text = message["message"]["content"]
if os.environ["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] != "64":
    events[-1]["usage"]["input_tokens"] += 8000 + int((root / "excess-input").exists())
with (root / "turns").open("a") as f:
    print(os.environ["CLAUDE_CODE_MAX_OUTPUT_TOKENS"], text, file=f)
if (root / "wrong-model").exists():
    events[1]["message"]["model"] = "other"
for event in events:
    print(json.dumps(dict(event, session_id=message["session_id"])))
"""
    )
    binary.chmod(0o700)
    common = directory / "probe_common.py"
    common.write_text(
        (PROBES / common.name).read_text()
        + f"""
def provider_json(url, token, **kwargs):
    assert _PROVIDER_429_BACKOFF_SECONDS == ()
    assert token == "fake-claude"
    return {{"profile":{profile!r},"usage":{usage!r}}}[url.rsplit("/", 1)[1]]
def provider_pace_after_admission():
    pass
"""
    )
    runtime_files = [{"path": str(binary), "byte_sha256": _file_sha(binary)}]
    support = {
        "provider": "claude",
        "model": wire.OPUS,
        "effort": "high",
        "conditions": ["closed-book"],
        "runtime_files_sha256": digest(runtime_files),
        "capability_sha256": digest(states["capability"]),
        "pricing_sha256": digest(states["pricing"]),
        "framing_tokens": 10,
        "initial_history_tokens": 0,
        "context_window_tokens": 14000,
        "input_capacity_basis": "combined_window",
        "output_headroom_tokens": 6000,
        "artifacts": [{"name": common.name, "byte_sha256": _file_sha(common)}],
        **{
            key: True
            for key in (
                "current_subscription_endpoint_verified",
                "all_additional_charge_paths_excluded",
                "api_credentials_excluded",
                "native_control_enforcement_verified",
                "capacity_source_verified",
                "byte_token_upper_bound_verified",
                "initial_history_verified",
                "output_headroom_verified",
            )
        },
    }
    config = {
        **states,
        "support": support,
        "binary": str(binary),
        "runtime_files": runtime_files,
        "provider": "claude",
        "model": wire.OPUS,
        "effort": "high",
    }
    return config, [
        common,
        *(PROBES / name for name in ("subscription_status.py", "codex_status.py", "native_agy_status.py")),
    ]


def _paid_fixture(directory):
    probe = directory / "fake_paid.py"
    if not probe.exists():
        probe.write_text("""
import datetime, hashlib, json, os, sys
r = json.load(sys.stdin)
s = json.load(open(sys.argv[1]))
assert hashlib.sha256(os.environ[s["env"]].encode()).hexdigest() == s["credential_sha256"]
def record(name, **obs):
    state = s[name]
    raw = json.dumps(state, sort_keys=True, separators=(",",":")).encode()
    return dict(state=state, state_sha256=hashlib.sha256(raw).hexdigest(), observed=obs)
cost = s["pricing"]["input_micro_usd_per_million_tokens"] * 8 // 1000
cost += s["pricing"]["output_micro_usd_per_million_tokens"] * 6 // 1000
print(json.dumps(dict(schema="ukrainian-llm-eval.admission-result.v1",
    nonce=r["nonce"], request_sha256=r["request_sha256"],
    observed_at=datetime.datetime.now(datetime.timezone.utc).isoformat(),
    entitlement=record("entitlement", eligible=True, credit_available_micro_usd=s["credit"]),
    pricing=record("pricing", conservative_segment_cost_micro_usd=cost,
                   incremental_segment_cost_micro_usd=0 if s["credit"] else cost),
    capability=record("capability", healthy=True, input_fits=True, required_input_tokens=42))))
""")
    return probe


@pytest.fixture
def study(tmp_path, monkeypatch, capsys, request):
    """Synthetic private controller. The actual CLI has no fixture escape hatch for study."""
    root = tmp_path / "pilot"
    root.mkdir(mode=0o700)
    monkeypatch.setattr(
        os,
        "environ",
        {
            "HOME": str(tmp_path),
            "USER": "fake",
            "OPENAI_API_KEY": "fake-openai",
            "GOOGLE_API_KEY": "fake-google",
            "ADMISSION_BEARER_TOKEN": "fake-claude",
        },
    )
    executable = tmp_path / "runtime"
    shutil.copyfile(sys.executable, executable)
    executable.chmod(0o700)
    spec = specification("study", extended=getattr(request, "param", False))
    expiry = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    entries, frozen = {}, {}
    for model, route in spec["routes"].items():
        native = model == wire.OPUS
        if native:
            _, profile, _ = opus_values()
            route["account_sha256"] = digest(
                {
                    "provider": "anthropic-claude",
                    "account_id": profile["account"]["uuid"],
                    "organization_id": profile["organization"]["uuid"],
                }
            )
        billing = route["billing"]
        if not native:
            billing["counter_max_micro_usd"] = 5
        env = wire.KEYS[model]
        key_sha = hashlib.sha256(os.environ[env].encode()).hexdigest()
        route_id = digest([wire.identity(model), route["account_sha256"], key_sha])
        metered = billing["kind"] == "metered"
        rates = billing.get("upper", {"input": 0, "output": 0})
        states = {
            "entitlement": {
                "route_sha256": route_id,
                "account_sha256": route["account_sha256"],
                "billing_kind": billing["kind"],
                "zero_incremental": not metered,
                "valid_until": None if native else expiry,
            },
            "capability": {
                "route_sha256": route_id,
                "model": model,
                "effort": "high",
                "context_input_tokens": 8000,
                "max_output_tokens": 6000,
                "max_tool_calls": 0,
                "timeout_seconds": wire.TIMEOUT,
                "tool_policy_sha256": digest(wire.identity(model)),
            },
            "pricing": {
                "route_sha256": route_id,
                "currency": "USD",
                "tool_round_micro_usd": 0,
                "input_micro_usd_per_million_tokens": rates["input"],
                "output_micro_usd_per_million_tokens": rates["output"],
            },
        }
        if native:
            states["entitlement"]["verification"] = "live_subscription"
            config, dependencies = _native_fixture(tmp_path, states)
            script = PROBES / "native_probe.py"
        else:
            billing["pricing_evidence_sha256"] = digest(states["pricing"])
            counter = tmp_path / (model + ".counter")
            counter.write_text("synthetic fee and count evidence for " + model)
            billing["counter_evidence_sha256"] = _file_sha(counter)
            script, dependencies = _paid_fixture(tmp_path), [counter]
            config = dict(states, env=env, credential_sha256=key_sha, credit=billing["credit_available_micro_usd"])
        path = tmp_path / (model + ".json")
        write_private_json(path, config)
        files = [(executable, "executable"), (script, "script"), (path, "runtime_lock")]
        files.extend((dep, "dependency") for dep in dependencies)
        command = {
            "schema": admission_command.COMMAND_SPEC_SCHEMA,
            "runtime": "python-script-v1",
            "argv": [str(executable), str(script), str(path)],
            "declared_files": [{"path": str(p), "byte_sha256": _file_sha(p), "role": role} for p, role in files],
            "env_names": [env, "USER", "HOME"] if native else [env],
            "timeout_seconds": 30,
            "stdin_max_bytes": 100000,
            "stdout_max_bytes": 100000,
            "stderr_max_bytes": 100000,
        }
        grant = {
            "schema": admission.LEGACY_OPERATOR_AUTHORIZATION_SCHEMA,
            "route_sha256": route_id,
            "allow_paid": metered,
            "max_new_spend_micro_usd": writing.CAP if metered else 0,
        }
        if model == wire.ASTRA and metered:
            grant = {
                "schema": admission.SEQUENTIAL_OPERATOR_AUTHORIZATION_SCHEMA,
                "route_sha256": route_id,
                "allow_paid": True,
                "max_segment_new_spend_micro_usd": 488_005,
                "spending_policy_sha256": digest(writing.SPENDING_POLICY),
            }
        route["authorization_sha256"] = digest(grant)
        route["auth_evidence_sha256"] = digest(
            {
                "admission_command_sha256": admission_command.command_identity_sha256(command),
                **{name + "_evidence_sha256": digest(value) for name, value in states.items()},
            }
        )
        entries[model] = {"command": command, "credential_sha256": key_sha, "authorization": grant}
        frozen[model] = states

    plan, pin, _, _ = inputs(root, spec)
    (tmp_path / "builder").write_bytes(BUILDER)
    write_private_json(tmp_path / "plan", plan)
    for model, entry in entries.items():
        params = writing.admission_parameters(plan, model, **entry, states=frozen[model])
        _, seal = admission.invoke_validated_admission(**params, evidence_dir=root / "admissions")
        entry.update(attempt_id=seal["attempt_id"], final_sha256=seal["final_sha256"])
    release = {"manifest_sha256": pin, "routes": entries, "valid_until": expiry}

    def invoke(approval=release, status=2, *, repin=True):
        if repin:
            os.environ["WRITING_RELEASE_SHA256"] = digest(approval)
        path = tmp_path / digest(approval)
        if not path.exists():
            write_private_json(path, approval)
        argv = [
            "eval",
            "run-writing",
            "--manifest",
            str(tmp_path / "plan"),
            "--manifest-sha256",
            pin,
            "--root",
            str(root),
            "--builder",
            str(tmp_path / "builder"),
            "--release",
            str(path),
        ]
        monkeypatch.setattr(sys, "argv", argv)
        assert __main__.main() == status
        output = capsys.readouterr()
        assert not output.err and not any(s in output.out for s in ("synthetic", "fake-", "sample"))
        return json.loads(output.out)

    monkeypatch.setattr(wire.http.client, "HTTPSConnection", lambda *a, **k: pytest.fail("unexpected paid request"))
    return plan, release, invoke


def test_offline_preflight_rejects_resealed_command_or_state_outside_frozen_route(study, tmp_path):
    plan, release, _ = study
    store = EvidenceStore(tmp_path / "pilot" / "admissions")
    link = release["routes"][wire.OPUS]
    route = plan["specification"]["routes"][wire.OPUS]
    pin = digest(plan)
    original, request, result = writing._preflight(store, link, pin, wire.OPUS, route)
    _, records, _ = store._read_verified_attempt(link["attempt_id"])
    for field in ("command", "pricing", "entitlement", "capability", "payload"):
        metadata = original["metadata"].copy()
        process = records[2]["payload"].copy()
        receipt = original["result"].copy()
        changed = result.copy()
        if field == "command":
            metadata["command_sha256"] = process["command_identity_sha256"] = digest("other command")
        elif field == "payload":
            changed["pricing"] = dict(result["pricing"], state={})
            receipt["result_sha256"] = digest(changed)
        else:
            state = dict(result[field]["state"], route_sha256=digest("other route"))
            changed[field] = dict(result[field], state=state, state_sha256=digest(state))
            receipt[field + "_state_sha256"] = digest(state)
            receipt["result_sha256"] = digest(changed)
        attempt = store.start(metadata)
        attempt.append("admission_request", request)
        attempt.append("admission_process", process)
        attempt.append("admission_result", changed)
        resealed = attempt.finalize(receipt)
        error = "admission state differs from receipt" if field == "payload" else "unapproved admission source or state"
        with pytest.raises(ValueError, match=error):
            writing._preflight(store, resealed, pin, wire.OPUS, route)


def _record_paid(plan, root, monkeypatch, *, timeout=None):
    """Observe actual HTTPS arguments and the full committed hold at each send."""
    sent = []
    cells = {
        c[field]: c
        for c in plan["cells"]
        if c["model"] != wire.OPUS
        for field in ("count_request_sha256", "request_sha256")
    }

    class Connection:
        status = 200

        def __init__(self, host, timeout):
            assert timeout == wire.TIMEOUT
            self.host = host

        def request(self, method, path, body, headers):
            sha = hashlib.sha256(body).hexdigest()
            cell = cells[sha]
            self.model = model = cell["model"]
            self.count = sha == cell["count_request_sha256"]
            route = plan["specification"]["routes"][model]
            hold = ledger(root).get(cell["attempt_id"])
            assert hold["state"] == "unresolved" and hold["maximum_micro_usd"] == cell["maximum_micro_usd"]
            assert (
                hold["account_sha256"] == route["account_sha256"] and hold["funding_kind"] == route["billing"]["kind"]
            )
            assert (
                method == "POST"
                and "https://" + self.host + path == route["identity"]["counter_endpoint" if self.count else "endpoint"]
            )
            if model == wire.NEON:
                assert headers["x-goog-api-key"] == "fake-google" and "Authorization" not in headers
            else:
                assert headers["Authorization"] == "Bearer fake-openai" and "x-goog-api-key" not in headers
            assert sha not in sent
            sent.append(sha)
            if sha == timeout:
                raise TimeoutError("synthetic transport uncertainty")

        def getresponse(self):
            return self

        def read(self, size):
            if self.count:
                return raw(
                    {"totalTokens": 8000}
                    if self.model == wire.NEON
                    else {"object": "response.input_tokens", "input_tokens": 8000}
                )
            return raw(response(self.model))

        def close(self):
            pass

    monkeypatch.setattr(wire.http.client, "HTTPSConnection", Connection)
    return sent


def test_fixture_refuses_excessive_or_invalid_preflight_before_any_turn(tmp_path):
    for value in (0, True, 64001):
        with pytest.raises(ValueError, match="native preflight input|non-negative integer"):
            inputs(tmp_path, dict(specification(), fixture_preflight_input_tokens=value))
    inputs(tmp_path, dict(specification(), fixture_preflight_input_tokens=64000))


def test_fixture_native_usage_includes_cache_and_rejects_one_token_over_measured_allowance(tmp_path):
    args = inputs(tmp_path / "pilot")
    plan = args[0]
    fixture = tape(plan)
    exact, over = [c for c in plan["cells"] if c["model"] == wire.OPUS][:2]
    for cell, extra in ((exact, 8000), (over, 8001)):
        reply = response(wire.OPUS)
        reply["usage"].update(input_tokens=42 + extra, cache_read_input_tokens=9000, cache_creation_input_tokens=958)
        fixture["replies"][cell["attempt_id"]][cell["request_sha256"]] = encoded(reply)
    report = writing.run(*args, fixture=fixture)
    assert report["failed"] == 1 and writing.verify(*args) == report
    store = EvidenceStore(args[-1] / "evidence")
    assert store.verify(exact["attempt_id"])["result"]["answer"]["input_tokens"] == 18000
    assert store.verify(over["attempt_id"])["result"]["failure"] == "response_rejected"


def test_study_native_usage_one_token_over_measured_allowance_stops_after_first_turn(study, tmp_path, monkeypatch):
    plan, _, invoke = study
    root = tmp_path / "pilot"
    (tmp_path / "excess-input").touch()
    sent = _record_paid(plan, root, monkeypatch)
    invoke()
    assert len(sent) == 6 and len((tmp_path / "turns").read_text().splitlines()) == 2
    item = EvidenceStore(root / "evidence").verify(plan["cells"][3]["attempt_id"])
    assert item["metadata"]["admission"]["preflight_input_tokens"] == 10000
    assert item["result"]["failure"] == "response_rejected"

    # A new sample seal cannot raise the allowance recorded by the original admission.
    store = EvidenceStore(root / "evidence")
    replay = EvidenceStore(root / "replay")
    for key in store.list_attempts():
        if key != item["attempt_id"]:
            shutil.copytree(store.attempts_root / key, replay.attempts_root / key)
    item["metadata"]["admission"]["preflight_input_tokens"] += 1
    attempt = replay.start(item["metadata"], attempt_id=item["attempt_id"])
    _, records, _ = store._read_verified_attempt(item["attempt_id"])
    for event in records[1:]:
        attempt.append(event["kind"], event["payload"])
    attempt.finalize(item["result"], status=item["terminal_status"])
    with pytest.raises(ValueError, match="native preflight input drift"):
        writing._history(replay, ledger(root), plan, digest(plan), recover=False)


@pytest.mark.parametrize("study, cells, usage", [(False, 80, 6_760_000), (True, 96, 8_112_000)], indirect=["study"])
def test_released_cli_uses_same_account_and_exact_bytes_for_all_cells_without_repeating_preflight(
    study, cells, usage, tmp_path, monkeypatch
):
    plan, release, invoke = study
    root = tmp_path / "pilot"
    sent = _record_paid(plan, root, monkeypatch)
    report = invoke(status=0)
    assert report["mode"] == "study" and report["attempts"] == report["completed"] == cells
    native = EvidenceStore(root / "evidence").verify(plan["cells"][3]["attempt_id"])
    assert native["result"]["answer"]["input_tokens"] == 18000
    paid = cells * 3 // 4
    assert report["ledger"]["reservation_count"] == paid
    assert report["ledger"]["usage_upper_bounds_micro_usd"] == usage + paid * 5
    assert sent == [
        c[key] for c in plan["cells"] if c["model"] != wire.OPUS for key in ("count_request_sha256", "request_sha256")
    ]
    assert (tmp_path / "turns").read_text().splitlines() == ["64 Reply only OK."] + [
        f"{wire.LIMITS[p['kind']]} {p['input']}" for p in plan["specification"]["prompts"]
    ]
    monkeypatch.setattr(os, "environ", {})
    assert writing.verify(plan, digest(plan), BUILDER, root, raw_seal_sha256=report["raw_seal_sha256"]) == report
    attempt = release["routes"][wire.OPUS]["attempt_id"]
    path = root / "admissions" / "attempts" / attempt / "final.json"
    path.write_bytes(path.read_bytes().replace(b"completed", b"interrupted"))
    with pytest.raises(ValueError):
        writing.verify(plan, digest(plan), BUILDER, root)


def test_missing_expired_unpinned_or_swapped_release_starts_no_study_transport(study, tmp_path, monkeypatch):
    from copy import deepcopy

    plan, release, invoke = study
    monkeypatch.setattr(admission_command, "invoke_admission", lambda *a: pytest.fail("unexpected native command"))
    invoke(repin=False)
    invoke({})
    invoke(dict(release, valid_until=datetime.now(UTC).isoformat()))
    invoke(dict(release, manifest_sha256="0" * 64))
    invoke(repin=False)
    invoke(tape(plan))
    with monkeypatch.context() as patch:

        class LateClock(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime.now(tz) + timedelta(minutes=6)

        patch.setattr(admission, "datetime", LateClock)
        invoke()
    for model in wire.MODELS:
        other = deepcopy(release)
        other["routes"][model]["authorization"]["route_sha256"] = "0" * 64
        invoke(other)
        other = deepcopy(release)
        other["routes"][model]["final_sha256"] = "0" * 64
        invoke(other)
        with monkeypatch.context() as patch:
            patch.setenv(wire.KEYS[model], "other-account")
            invoke()
    for name in ("ANTHROPIC_API_KEY", "CLAUDE_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
        with monkeypatch.context() as patch:
            patch.setenv(name, "configured")
            invoke()
    assert not (tmp_path / "pilot" / "evidence").exists()


def test_authenticated_preflight_requires_grants_covering_full_route_or_largest_cell_including_fees(study, tmp_path):
    plan, release, _ = study
    for model, ceiling, amount in (
        (wire.SOL, "max_new_spend_micro_usd", 880_000),
        (wire.ASTRA, "max_segment_new_spend_micro_usd", 488_000),
    ):
        entry = release["routes"][model]
        grant = entry["authorization"].copy()
        grant[ceiling] = amount
        route = plan["specification"]["routes"][model]
        route["authorization_sha256"] = digest(grant)
        config = read_json(tmp_path / (model + ".json"))
        states = {field: config[field] for field in ("pricing", "capability", "entitlement")}
        with pytest.raises(ValueError, match="insufficient"):
            writing.admission_parameters(plan, model, entry["command"], entry["credential_sha256"], grant, states)
        route["billing"]["counter_evidence_sha256"] = "0" * 64
        with pytest.raises(ValueError, match="counter and fee"):
            writing.admission_parameters(plan, model, entry["command"], entry["credential_sha256"], grant, states)


def test_native_login_drift_before_schedule_and_model_drift_during_turn_stop_the_study(study, tmp_path, monkeypatch):
    plan, _, invoke = study
    (tmp_path / "wrong-login").touch()
    invoke()
    assert (tmp_path / "turns").read_text().splitlines() == ["64 Reply only OK."]
    (tmp_path / "wrong-login").unlink()
    (tmp_path / "wrong-model").touch()
    sent = _record_paid(plan, tmp_path / "pilot", monkeypatch)
    invoke()
    assert len(sent) == 6 and len((tmp_path / "turns").read_text().splitlines()) == 2
    attempts = EvidenceStore(tmp_path / "pilot" / "evidence").verify_all()
    assert len(attempts) == 4 and attempts[plan["cells"][3]["attempt_id"]]["terminal_status"] == "failed"


def test_uncertain_credit_generation_remains_reserved_and_is_never_retried_on_restart(study, tmp_path, monkeypatch):
    plan, _, invoke = study
    root = tmp_path / "pilot"
    credit = plan["cells"][2]
    sent = _record_paid(plan, root, monkeypatch, timeout=credit["request_sha256"])
    invoke()
    assert len(sent) == 6 and credit["model"] == wire.NEON
    assert ledger(root).snapshot()["unresolved_gross_micro_usd"] == credit["maximum_micro_usd"]
    report = invoke()
    assert len(sent) == 120 and report["failed"] == 1
    assert report["ledger"]["unresolved_gross_micro_usd"] == credit["maximum_micro_usd"]
    assert writing.verify(plan, digest(plan), BUILDER, root) == report


def test_key_rotation_after_count_seals_failure_and_blocks_generation(study, tmp_path, monkeypatch):
    plan, _, invoke = study
    root = tmp_path / "pilot"
    first = plan["cells"][0]
    sent = _record_paid(plan, root, monkeypatch)
    send = wire._post

    def rotate(request, key):
        raw_count = send(request, key)
        os.environ[wire.KEYS[wire.SOL]] = "rotated"
        return raw_count

    monkeypatch.setattr(wire, "_post", rotate)
    invoke()
    assert sent == [first["count_request_sha256"]]
    result = EvidenceStore(root / "evidence").verify(first["attempt_id"])
    assert result["complete"] and result["result"]["failure"] == "request_drift"
    assert ledger(root).snapshot()["unresolved_gross_micro_usd"] == first["maximum_micro_usd"]
