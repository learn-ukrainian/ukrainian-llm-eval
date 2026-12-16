"""Offline acceptance of the same writing entry point and ledger used on restart."""

import base64
import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest
from test_writing_http import raw, response

from ukrainian_llm_eval import writing
from ukrainian_llm_eval import writing_http as wire
from ukrainian_llm_eval.core import digest, read_json, write_private_json
from ukrainian_llm_eval.evidence import EvidenceStore
from ukrainian_llm_eval.spending_ledger import SharedSpendingLedger, SpendingCapExceeded

BUILDER = b"synthetic writing builder"
# Fixture arithmetic only. No account, tariff or authorization proof.
RATES = {wire.SOL: (2, 10, 2, 10), wire.ASTRA: (8, 40, 16, 60), wire.NEON: (3, 15, 3, 15)}


def specification():
    prompts = []
    for kind, number in (("word", 8), ("sentence", 8), ("story", 4)):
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
            credit = model == wire.NEON
            billing = {
                "kind": "existing_credit" if credit else "metered",
                "credit_available_micro_usd": 2_000_000 if credit else None,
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
        "mode": "fixture",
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
    args = inputs(root, dict(specification(), mode="study"))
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

    def competing_credit(shared, plan, remaining):
        original(shared, plan, remaining)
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
