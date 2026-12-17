"""Private, sequential writing pilot. Offline replay or externally released study."""

from __future__ import annotations

import base64
import hashlib
import os
import re
import unicodedata
from collections import Counter
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path

from . import admission, admission_command
from . import writing_http as wire
from .adapters import _strict_json_loads
from .benchmark_manifest import USAGE_BOUND_SPENDING_POLICY_SCHEMA
from .core import ExamError, canonical, digest
from .evidence import EvidenceStore, _check_dir, _read_private_file
from .request_budget import INPUT_SEMANTICS, SERIALIZER, _ceil_cost, _positive, _positive_or_zero, _sha
from .scheduling import _lock
from .spending_ledger import SharedSpendingLedger, SpendingCapExceeded

SCHEMA = "ukrainian-llm-eval.writing.v1"
EXTENDED_SCHEMA = "ukrainian-llm-eval.writing.v2"
CAP = 25_000_000
LEDGER_POLICY = {"ledger_id": "writing-pilot", "cap_micro_usd": CAP, "gross_cap_micro_usd": CAP}
SPENDING_POLICY = {
    "schema": USAGE_BOUND_SPENDING_POLICY_SCHEMA,
    "mode": "sequential_shared_cap",
    "ledger_id": LEDGER_POLICY["ledger_id"],
    "authorized_cap_micro_usd": CAP,
    "reservation_scope": "whole_segment_before_first_request",
    "settlement": "authoritative_account_charge_or_conservative_final_usage_upper_bound",
    "cap_stop": "not_executed_budget",
}
MIX = {"word": 8, "sentence": 8, "story": 4}
# Each schedule pins its own attempt namespace and full-limit tariffs before count fees.
SCHEDULES = {
    20: (SCHEMA, MIX, (5_720_000, 8_120_000)),
    24: (EXTENDED_SCHEMA, {**MIX, "explanation": 4}, (7_696_000, 10_832_000)),
}
PENDING = "pending_independent_blind_scoring"


def _require(condition, message):
    if not condition:
        raise ExamError(message)


def _fields(value, names):
    _require(isinstance(value, dict) and set(value) == set(names.split()), "invalid writing record fields")


def _text(value):
    _require(isinstance(value, str) and value.strip(), "missing writing text")
    return value


def _hash(raw):
    return hashlib.sha256(raw).hexdigest()


def implementation_sha256():
    """Hash the installed evaluator sources, including imported accounting and custody code."""
    return digest({p.name: _hash(p.read_bytes()) for p in sorted(Path(__file__).parent.glob("*.py"))})


def _route(model, route):
    _fields(route, "identity account_sha256 authorization_sha256 auth_evidence_sha256 billing")
    _require(canonical(route["identity"]) == canonical(wire.identity(model)), "writing route drift")
    for field in ("account_sha256", "authorization_sha256", "auth_evidence_sha256"):
        _sha(route[field], field)
    billing = route["billing"]
    if model == wire.OPUS:
        expected = {
            "kind": "verified_subscription",
            "active": True,
            "extra_usage_enabled": False,
            "paid_fallback_enabled": False,
        }
        _require(digest(billing) == digest(expected), "native subscription or fallback not attested")
        return
    _fields(
        billing,
        "kind credit_available_micro_usd pricing_evidence_sha256 counter_evidence_sha256 "
        "counter_max_micro_usd standard upper tier counter_semantics",
    )
    _require(
        billing["tier"] == "standard" and billing["counter_semantics"] == INPUT_SEMANTICS,
        "missing standard tariff or exact counter",
    )
    _sha(billing["pricing_evidence_sha256"], "pricing")
    _sha(billing["counter_evidence_sha256"], "counter")
    _positive_or_zero(billing["counter_max_micro_usd"], "counter maximum")
    if billing["kind"] == "existing_credit":
        _positive_or_zero(billing["credit_available_micro_usd"], "credit")
    else:
        _require(
            billing["kind"] == "metered" and billing["credit_available_micro_usd"] is None, "invalid writing funding"
        )
    for key in ("standard", "upper"):
        _fields(billing[key], "input output")
        for rate in billing[key].values():
            _positive(rate, "micro-USD per million tokens")
    for field in ("input", "output"):
        _require(billing["upper"][field] >= billing["standard"][field], "understated upper tariff")
    if model == wire.SOL:
        _require(
            billing["standard"] == {"input": 2_000_000, "output": 10_000_000}, "Sol standard short-context tariff drift"
        )


def _price(rates, inputs, outputs):
    return _ceil_cost(rates["input"], inputs) + _ceil_cost(rates["output"], outputs)


def _pair(route, prompt):
    return wire.requests_for(
        route["identity"]["model"], route["account_sha256"], prompt["input"], wire.LIMITS[prompt["kind"]]
    )


def _cell(schema, route, prompt):
    count, generation = _pair(route, prompt)
    limit = wire.LIMITS[prompt["kind"]]
    standard = upper = fee = 0
    if count is not None:
        billing = route["billing"]
        standard = _price(billing["standard"], wire.MAX_INPUT, limit)
        upper = _price(billing["upper"], wire.MAX_INPUT, limit)
        fee = billing["counter_max_micro_usd"]
    return {
        "attempt_id": digest([schema, prompt["id"], generation.model]),
        "model": generation.model,
        "prompt_id": prompt["id"],
        "route_sha256": digest(route),
        "prompt_sha256": digest(prompt),
        "max_combined_output_tokens": limit,
        "request_sha256": generation.sha256,
        "count_request_sha256": count.sha256 if count else None,
        "native_controls_sha256": digest(wire.native_controls(limit)) if count is None else None,
        "standard_micro_usd": standard,
        "counter_max_micro_usd": fee,
        "maximum_micro_usd": upper + fee,
    }


def freeze(specification, builder: bytes, root: Path):
    """Freeze one complete four-model schedule with its installed implementation."""
    spec = deepcopy(specification)
    fields = "mode revision builder_sha256 prompts rubric routes"
    if isinstance(spec, dict) and spec.get("mode") == "fixture":
        fields += " fixture_preflight_input_tokens"
    _fields(spec, fields)
    _require(spec["mode"] in ("fixture", "study"), "unknown writing mode")
    if spec["mode"] == "fixture":
        admission._preflight_input_tokens(spec["fixture_preflight_input_tokens"])
    _require(re.fullmatch("[0-9a-f]{40}", _text(spec["revision"])), "invalid revision")
    _require(builder and _hash(builder) == spec["builder_sha256"], "builder artifact drift")
    _text(spec["rubric"])
    prompts = spec["prompts"]
    _require(isinstance(prompts, list) and len(prompts) in SCHEDULES, "expected 20 or 24 writing prompts")
    schema, mix, tariffs = SCHEDULES[len(prompts)]
    ids, inputs = set(), set()
    for prompt in prompts:
        _fields(prompt, "id kind input input_sha256 provenance")
        ids.add(_text(prompt["id"]).strip())
        _text(prompt["provenance"])
        raw = _text(prompt["input"]).encode("utf-8")
        _require(
            len(raw) < wire.MAX_INPUT and _hash(raw) == prompt["input_sha256"], "supplied input too large or altered"
        )
        inputs.add(unicodedata.normalize("NFC", prompt["input"].strip()))
    _require(
        len(ids) == len(inputs) == len(prompts) and Counter(_text(p["kind"]) for p in prompts) == mix,
        "writing prompt mix or uniqueness mismatch",
    )
    routes = spec["routes"]
    _require(isinstance(routes, dict) and set(routes) == set(wire.MODELS), "wrong writing models")
    for model in wire.MODELS:
        _route(model, routes[model])
        if schema == EXTENDED_SCHEMA and model != wire.OPUS:
            _require(routes[model]["billing"]["kind"] == "existing_credit", "24 prompts require existing credit")
    sol, astra = routes[wire.SOL], routes[wire.ASTRA]
    _require(
        sol["account_sha256"] == astra["account_sha256"] and len({r["account_sha256"] for r in routes.values()}) == 3,
        "writing account mismatch",
    )
    for key in ("kind", "credit_available_micro_usd"):
        _require(sol["billing"][key] == astra["billing"][key], "Codex B funding drift")
    cells = [_cell(schema, routes[m], p) for p in prompts for m in wire.MODELS]
    fees = sum(c["counter_max_micro_usd"] for c in cells)
    maximum = sum(c["maximum_micro_usd"] for c in cells)
    standard = sum(c["standard_micro_usd"] for c in cells)
    _require((standard, maximum - fees) == tariffs, "pilot tariff totals drift")
    if maximum > CAP:
        raise SpendingCapExceeded("writing schedule including count fees exceeds gross cap")
    return {
        "schema": schema,
        "specification": spec,
        "implementation_sha256": implementation_sha256(),
        "root_sha256": digest(str(root.resolve())),
        "rubric_sha256": digest(spec["rubric"]),
        "serializer": SERIALIZER,
        "max_input_tokens": wire.MAX_INPUT,
        "ledger": dict(LEDGER_POLICY),
        **({"spending_policy": dict(SPENDING_POLICY)} if spec["mode"] == "study" else {}),
        "standard_micro_usd": standard,
        "counter_max_micro_usd": fees,
        "maximum_micro_usd": maximum,
        "cells": cells,
    }


def _validate(manifest, pin, builder, root, *, offline_copy=False):
    _require(isinstance(manifest, dict) and digest(manifest) == pin, "unapproved writing manifest")
    expected = freeze(manifest.get("specification"), builder, root)
    if offline_copy:
        # A custodian can inspect a relocated copy but cannot run from a different root.
        expected["root_sha256"] = _sha(manifest.get("root_sha256"), "original root")
    _require(digest(expected) == pin, "writing manifest, root or implementation drift")
    return expected


def _auth_evidence(route, command_sha256, state_hashes):
    evidence = {name + "_evidence_sha256": value for name, value in state_hashes.items()}
    evidence["admission_command_sha256"] = command_sha256
    _require(digest(evidence) == route["auth_evidence_sha256"], "unapproved admission source or state")
    return evidence


def admission_parameters(plan, model, command, credential_sha256, authorization, states):
    """Build the existing controller arguments for one independently authorized preflight.

    This does no I/O with providers. The private controller owns invoking the
    preflight and pinning its final seal. Study execution never repeats it.
    """
    _require(plan["specification"]["mode"] == "study", "fixture cannot authorize admission")
    frozen = plan["specification"]["routes"][model]
    account = frozen["account_sha256"]
    route_id = digest([wire.identity(model), account, _sha(credential_sha256, "credential")])
    command_id = admission_command.command_identity_sha256(command)
    _require(
        wire.KEYS[model] in command["env_names"] and _hash(wire.credential(model).encode()) == credential_sha256,
        "credential not bound to admission",
    )
    if model == wire.OPUS:
        wire._native_command(command)
    _fields(states, "pricing entitlement capability")
    evidence = _auth_evidence(frozen, command_id, {name: digest(state) for name, state in states.items()})
    _require(states["entitlement"]["account_sha256"] == account, "admission account mismatch")
    billing = frozen["billing"]
    rates = billing.get("upper", {"input": 0, "output": 0})
    if model != wire.OPUS:
        _require(evidence["pricing_evidence_sha256"] == billing["pricing_evidence_sha256"], "tariff drift")
        _require(
            any(
                f["role"] in ("dependency", "runtime_lock") and f["byte_sha256"] == billing["counter_evidence_sha256"]
                for f in command["declared_files"]
            ),
            "missing reviewed counter and fee evidence",
        )
    route = {
        **evidence,
        "route_sha256": route_id,
        "conditions": ["closed-book"],
        "operator_authorization_sha256": frozen["authorization_sha256"],
        "billing": {
            "kind": billing["kind"],
            "max_total_input_tokens": wire.MAX_INPUT,
            "max_total_output_tokens": max(wire.LIMITS.values()),
            "tool_round_micro_usd": 0,
            "input_micro_usd_per_million_tokens": rates["input"],
            "output_micro_usd_per_million_tokens": rates["output"],
        },
    }
    schema, ceiling = admission._operator_authorization(authorization, route)
    _require(digest(authorization) == route["operator_authorization_sha256"], "unapproved operator authorization")
    costs = [cell["maximum_micro_usd"] for cell in plan["cells"] if cell["model"] == model]
    metered = billing["kind"] == "metered"
    amount = sum(costs)
    if schema == admission.SEQUENTIAL_OPERATOR_AUTHORIZATION_SCHEMA:
        _require(authorization["spending_policy_sha256"] == digest(plan["spending_policy"]), "wrong spending policy")
        amount = max(costs)
    _require(
        authorization["allow_paid"] is metered
        and (authorization[ceiling] >= amount if metered else authorization[ceiling] == 0),
        "insufficient or incompatible operator authorization",
    )
    config = {
        "model": model,
        "effort": "high",
        "max_output_tokens": max(wire.LIMITS.values()),
        "max_tool_calls": 0,
        "timeout_seconds": wire.TIMEOUT,
    }
    pin = digest(plan)
    request = admission.build_admission_request(
        route,
        config,
        "closed-book",
        composite_sha256=pin,
        tool_policy_sha256=digest(wire.identity(model)),
        input_utf8_bytes=max(len(p["input"].encode()) for p in plan["specification"]["prompts"]),
    )
    return {
        "spec": command,
        "request": request,
        "route": route,
        "config": config,
        "execution_binding": {"manifest_sha256": pin, "model": model},
        "reserved_micro_usd": max(costs),
        "remaining_ceiling_micro_usd": CAP,
        "operator_authorization": authorization,
        "max_age_seconds": 300,
    }


def _preflight(store, link, pin, model, route):
    item = store.verify(link["attempt_id"])
    _require(
        item["complete"]
        and item["terminal_status"] == "completed"
        and item["denominator"] == 0
        and item["final_sha256"] == link["final_sha256"],
        "missing or changed admission receipt",
    )
    _, records, _ = store._read_verified_attempt(link["attempt_id"])
    _require(
        [r["kind"] for r in records[1:]] == ["admission_request", "admission_process", "admission_result"]
        and records[-1]["record_sha256"] == item["last_event_sha256"],
        "unverified admission transcript",
    )
    request, process, result = [record["payload"] for record in records[1:]]
    receipt = item["result"]
    _require(
        process["status"] == "success"
        and process["command_identity_sha256"] == item["metadata"]["command_sha256"]
        and receipt["schema"] == "ukrainian-llm-eval.admission-receipt.v1"
        and receipt["account_sha256"] == route["account_sha256"]
        and receipt["operator_authorization_sha256"] == route["authorization_sha256"]
        and receipt["composite_sha256"] == pin
        and receipt["result_sha256"] == digest(result)
        and request["model"] == model
        and request["composite_sha256"] == pin
        and result["schema"]
        == (admission.LIVE_SUBSCRIPTION_RESULT_SCHEMA if model == wire.OPUS else admission.RESULT_SCHEMA),
        "unbound writing admission",
    )
    state_hashes = {name: receipt.get(name + "_state_sha256") for name in ("pricing", "entitlement", "capability")}
    _auth_evidence(route, item["metadata"]["command_sha256"], state_hashes)
    for name, expected in state_hashes.items():
        _require(
            result[name]["state_sha256"] == digest(result[name]["state"]) == expected,
            "admission state differs from receipt",
        )
    if model == wire.OPUS:
        admission._preflight_input_tokens(result["capability"]["observed"].get("preflight_input_tokens"))
    return item, request, result


def _release(plan, pin, root, path):
    """Validate all four sealed admissions before even starting native status."""
    trusted = _sha(os.environ.get("WRITING_RELEASE_SHA256"), "external release")
    release = _strict_json_loads(_read_private_file(path, "writing release").decode())
    _fields(release, "manifest_sha256 valid_until routes")
    _require(digest(release) == trusted and release["manifest_sha256"] == pin, "unapproved writing release")
    deadline = admission._time(release["valid_until"])
    _require(deadline > datetime.now(UTC), "expired writing release")
    _fields(release["routes"], " ".join(wire.MODELS))
    _check_dir(root / "admissions", "writing admissions")
    store = EvidenceStore(root / "admissions")
    links = {}
    for model, frozen in plan["specification"]["routes"].items():
        entry = release["routes"][model]
        _fields(entry, "command credential_sha256 authorization attempt_id final_sha256")
        item, request, result = _preflight(store, entry, pin, model, frozen)
        states = {field: result[field]["state"] for field in ("pricing", "entitlement", "capability")}
        params = admission_parameters(
            plan, model, entry["command"], entry["credential_sha256"], entry["authorization"], states
        )
        expected = params["request"]
        for field in ("route_sha256", "condition", "requirements", "effort", "model", "composite_sha256"):
            _require(digest(request[field]) == digest(expected[field]), "preflight requirements drift")
        admission.verify_admission_evidence(
            item, params["execution_binding"], params["route"], pin, params["reserved_micro_usd"]
        )
        receipt = admission.validate_admission_result(
            result, request, **{k: v for k, v in params.items() if k not in ("spec", "execution_binding", "request")}
        )
        _require(digest(receipt) == digest(item["result"]), "admission receipt drift")
        if frozen["billing"]["kind"] == "existing_credit":
            _require(
                receipt["credit_available_micro_usd"] >= frozen["billing"]["credit_available_micro_usd"],
                "verified credit below frozen budget",
            )
        expiry = states["entitlement"]["valid_until"]
        if expiry is not None:
            deadline = min(deadline, admission._time(expiry))
        links[model] = {
            "release_sha256": trusted,
            "attempt_id": item["attempt_id"],
            "final_sha256": item["final_sha256"],
        }
        if model == wire.OPUS:
            links[model]["preflight_input_tokens"] = result["capability"]["observed"]["preflight_input_tokens"]
    return wire.StudyTransport(plan, release, deadline), links


def _metadata(plan, pin, cell):
    spec = plan["specification"]
    prompt = next(p for p in spec["prompts"] if p["id"] == cell["prompt_id"])
    metadata = {
        "denominator": 1,
        "schema": plan["schema"],
        "mode": spec["mode"],
        "manifest_sha256": pin,
        "cell": cell,
        "prompt": prompt,
        "route": spec["routes"][cell["model"]],
        "revision": spec["revision"],
        "implementation_sha256": plan["implementation_sha256"],
        "builder_sha256": spec["builder_sha256"],
        "rubric_sha256": plan["rubric_sha256"],
    }
    if cell["model"] == wire.OPUS and spec["mode"] == "fixture":
        metadata["preflight_input_tokens"] = spec["fixture_preflight_input_tokens"]
    return metadata


def _commitment(metadata, counter):
    cell = metadata["cell"]
    if cell["model"] == wire.OPUS:
        return {
            "kind": "supplied_utf8_bytes_only",
            "bytes": len(metadata["prompt"]["input"].encode()),
            "request_sha256": cell["request_sha256"],
        }
    raw = base64.b64decode(counter, validate=True)
    counted = wire.input_count(cell["model"], raw)
    _require(counted <= wire.MAX_INPUT, "complete input exceeds 8000 tokens")
    return {
        "kind": INPUT_SEMANTICS,
        "input_tokens": counted,
        "request_sha256": cell["request_sha256"],
        "count_request_sha256": cell["count_request_sha256"],
        "reply_sha256": _hash(raw),
        "route_sha256": cell["route_sha256"],
    }


def _outcome(metadata, events, reason):
    """Derive the result again from the sealed wire evidence during offline verification."""
    cell = metadata["cell"]
    model = cell["model"]
    paid = model != wire.OPUS
    order = (["reserved", "counter_response"] if paid else []) + ["input_committed", "raw_response"]
    _require(list(events) == order[: len(events)], "writing event order drift")
    result = {"failure": reason, "score": None, "answer": None, "usage_upper_bound_micro_usd": None}
    if "input_committed" in events:
        commitment = _commitment(metadata, events.get("counter_response"))
        _require(digest(commitment) == digest(events["input_committed"]), "writing commitment drift")
    if reason == "counter_rejected":
        _require(list(events) == ["reserved", "counter_response"], "missing counter rejection evidence")
        try:
            _commitment(metadata, events["counter_response"])
        except ValueError:
            return result
        raise ExamError("valid counter marked rejected")
    if reason not in (None, "response_rejected"):
        _require(
            reason in {"interrupted", "timeout", "transport", "request_drift", "cap_refused"}, "unknown writing failure"
        )
        if reason == "cap_refused":
            _require(paid and not events, "invalid pre-send refusal")
        return result
    _require(list(events) == order, "missing writing evidence")
    raw = base64.b64decode(events["raw_response"], validate=True)
    try:
        answer = wire.answer(model, raw, commitment.get("input_tokens"), cell["max_combined_output_tokens"])
        if model == wire.OPUS:
            # Native usage includes client framing. The supplied prompt is bounded separately at freeze.
            source = metadata["admission"] if metadata["mode"] == "study" else metadata
            _require(
                answer["input_tokens"] <= source["preflight_input_tokens"] + wire.MAX_INPUT, "excessive native input"
            )
    except ValueError:
        if reason == "response_rejected":
            return result
        raise
    _require(reason is None, "valid response marked rejected")
    if paid:
        rates = metadata["route"]["billing"]["upper"]
        result["usage_upper_bound_micro_usd"] = cell["counter_max_micro_usd"] + _price(
            rates, answer["input_tokens"], answer["combined_output_tokens"]
        )
    return result | {"answer": answer, "score": PENDING}


def _terminal(reason):
    if reason is None:
        return "completed"
    return "interrupted" if reason == "interrupted" else "failed"


def _settle(ledger, receipt):
    bound = receipt["result"]["usage_upper_bound_micro_usd"]
    if bound is not None:
        ledger.settle(
            receipt["attempt_id"],
            charged_micro_usd=bound,
            evidence_sha256=receipt["final_sha256"],
            settlement_kind="conservative_final_usage_upper_bound",
        )


def _execute(store, ledger, metadata, transport):
    cell, route = metadata["cell"], metadata["route"]
    attempt_id = cell["attempt_id"]
    attempt = store.start(metadata, attempt_id=attempt_id)
    events = {}

    def record(kind, payload):
        attempt.append(kind, payload)
        events[kind] = payload

    def finish(reason):
        receipt = attempt.finalize(_outcome(metadata, events, reason), status=_terminal(reason))
        _settle(ledger, receipt)
        return reason

    # A single indivisible hold covers both the count and the maximum generation.
    # No counter, including a nominally free counter, runs before it commits.
    count, generation = _pair(route, metadata["prompt"])
    if count is not None:
        billing = route["billing"]
        try:
            reservation = ledger.reserve(
                attempt_id,
                metadata,
                maximum_micro_usd=cell["maximum_micro_usd"],
                funding_kind=billing["kind"],
                account_sha256=route["account_sha256"],
                credit_available_micro_usd=billing["credit_available_micro_usd"],
            )
        except SpendingCapExceeded:
            finish("cap_refused")
            raise
        _require(not reservation["replayed"], "refusing to repeat a writing reservation")
        record("reserved", reservation["binding_sha256"])
    try:
        if (
            generation.sha256 != cell["request_sha256"]
            or (count.sha256 if count else None) != cell["count_request_sha256"]
            or (count, generation) != _pair(route, metadata["prompt"])
        ):
            return finish("request_drift")
        if count is not None:
            raw = transport.post(attempt_id, count)
            record("counter_response", base64.b64encode(raw).decode("ascii"))
        try:
            commitment = _commitment(metadata, events.get("counter_response"))
        except ValueError:
            return finish("counter_rejected")
        record("input_committed", commitment)
        if generation.sha256 != commitment["request_sha256"] or (count, generation) != _pair(route, metadata["prompt"]):
            return finish("request_drift")
        if count is None:
            argv, env = wire.native_controls(cell["max_combined_output_tokens"])
            raw = transport.native(attempt_id, generation, argv, env)
        else:
            current = ledger.get(attempt_id)
            _require(
                current and current["reservation_sha256"] == reservation["reservation_sha256"],
                "reservation changed during count",
            )
            raw = transport.post(attempt_id, generation)
        record("raw_response", base64.b64encode(raw).decode("ascii"))
    except KeyboardInterrupt:
        finish("interrupted")
        raise
    except TimeoutError:
        return finish("timeout")
    except OSError:
        return finish("transport")
    except ExamError:
        if metadata["mode"] != "study":
            raise
        # A release or credential can change after counting. Preserve the hold.
        return finish("request_drift")
    try:
        result = _outcome(metadata, events, None)
    except ValueError:
        return finish("response_rejected")
    _settle(ledger, attempt.finalize(result))


def _history(store, ledger, plan, pin, *, recover):
    attempts = store.verify_all()
    cells = plan["cells"]
    _require(
        set(attempts) == {c["attempt_id"] for c in cells[: len(attempts)]},
        "missing, foreign or out-of-sequence writing attempt",
    )
    admissions = {}
    reservations = 0
    for cell in cells[: len(attempts)]:
        key = cell["attempt_id"]
        item = attempts[key]
        metadata = _metadata(plan, pin, cell)
        if metadata["mode"] == "study":
            link = item["metadata"].get("admission")
            model = cell["model"]
            fields = "attempt_id final_sha256 release_sha256"
            _fields(link, fields + (" preflight_input_tokens" if model == wire.OPUS else ""))
            _sha(link["release_sha256"], "release")
            link_sha256 = digest(link)
            if admissions.get(model) != link_sha256:
                directory = store.root.parent / "admissions"
                _check_dir(directory, "writing admissions")
                _, _, result = _preflight(EvidenceStore(directory), link, pin, model, metadata["route"])
                if model == wire.OPUS:
                    _require(
                        admission._preflight_input_tokens(link["preflight_input_tokens"])
                        == result["capability"]["observed"]["preflight_input_tokens"],
                        "native preflight input drift",
                    )
                admissions[model] = link_sha256
            metadata["admission"] = link
        _require(
            digest(item["metadata"]) == digest(metadata) and item["denominator"] == 1, "writing attempt custody drift"
        )
        # EvidenceStore has no public event iterator. Read through its locked chain verifier.
        _, records, _ = store._read_verified_attempt(key)
        events = {event["kind"]: event["payload"] for event in records[1:]}
        _require(
            len(events) == len(records) - 1 and records[-1]["record_sha256"] == item["last_event_sha256"],
            "duplicate or changed writing events",
        )
        if not item["complete"]:
            _require(recover, "unsealed writing attempt")
            item = attempts[key] = store.finalize(key, _outcome(metadata, events, "interrupted"), status="interrupted")
        result = item["result"]
        reason = result.get("failure")
        _require(
            _terminal(reason) == item["terminal_status"]
            and digest(_outcome(metadata, events, reason)) == digest(result),
            "writing result drift",
        )
        reservation = ledger.get(key)
        if cell["model"] == wire.OPUS:
            _require(reservation is None, "unexpected subscription charge")
            continue
        if reason in ("interrupted", "cap_refused") and not events and reservation is None:
            continue  # crash or refusal before reserve, before any provider I/O
        route = metadata["route"]
        _require(
            reservation
            and reservation["binding_sha256"] == digest(metadata)
            and reservation["maximum_micro_usd"] == cell["maximum_micro_usd"]
            and reservation["account_sha256"] == route["account_sha256"]
            and reservation["funding_kind"] == route["billing"]["kind"]
            and (events.get("reserved") == digest(metadata) or (not events and reason == "interrupted")),
            "missing or mismatched writing reservation",
        )
        if reason is not None:
            _require(reservation["state"] == "unresolved", "failed request lost its exposure")
        else:
            if reservation["state"] == "unresolved" and recover:
                _settle(ledger, item)
                reservation = ledger.get(key)
            _require(
                reservation.get("settlement_kind") == "conservative_final_usage_upper_bound"
                and reservation["settlement_evidence_sha256"] == item["final_sha256"]
                and reservation["settled_micro_usd"] == result["usage_upper_bound_micro_usd"],
                "writing settlement drift",
            )
        reservations += 1
    return attempts, reservations


def _capacity(ledger, plan, remaining, reservations):
    snapshot = ledger.inspect_readiness(ledger.path, **LEDGER_POLICY)
    if sum(c["maximum_micro_usd"] for c in remaining) > snapshot["remaining_gross_micro_usd"]:
        raise SpendingCapExceeded("remaining writing schedule exceeds gross cap")
    if remaining and plan["schema"] == EXTENDED_SCHEMA:
        _require(snapshot["unresolved_gross_micro_usd"] == 0, "unreconciled writing costs")
    _require(snapshot["reservation_count"] == reservations, "foreign writing reservation")
    credit = Counter(snapshot["credit_commitments_micro_usd"])
    for cell in remaining:
        _require(ledger.get(cell["attempt_id"]) is None, "reservation without writing evidence")
        route = plan["specification"]["routes"][cell["model"]]
        if route["billing"]["kind"] == "existing_credit":
            account = route["account_sha256"]
            credit[account] += cell["maximum_micro_usd"]
            if credit[account] > route["billing"]["credit_available_micro_usd"]:
                raise SpendingCapExceeded("remaining writing schedule exceeds existing credit")


class FixtureTransport:
    """A private offline tape. It cannot select credentials, URLs, commands or models."""

    def __init__(self, plan, tape):
        _fields(tape, "accounts replies")
        spec = plan["specification"]
        expected = {
            model: {key: route[key] for key in ("account_sha256", "auth_evidence_sha256", "identity")}
            for model, route in spec["routes"].items()
        }
        expected[wire.OPUS]["subscription"] = spec["routes"][wire.OPUS]["billing"]
        _require(digest(tape["accounts"]) == digest(expected), "fixture admission mismatch")
        replies = tape["replies"]
        _require(
            isinstance(replies, dict) and set(replies) == {c["attempt_id"] for c in plan["cells"]},
            "incomplete fixture tape",
        )
        self.replies = {}
        self.requests = {}
        self.controls = {}
        for cell in plan["cells"]:
            key = cell["attempt_id"]
            pair = replies[key]
            _require(isinstance(pair, dict), "invalid fixture reply")
            hashes = {cell["request_sha256"]}
            if cell["count_request_sha256"]:
                hashes.add(cell["count_request_sha256"])
            else:
                self.controls[key] = cell["native_controls_sha256"]
            _require(set(pair) == hashes, "fixture wire request drift")
            route = spec["routes"][cell["model"]]
            prompt = next(p for p in spec["prompts"] if p["id"] == cell["prompt_id"])
            self.requests[key] = {r.sha256: r for r in _pair(route, prompt) if r is not None}
            self.replies[key] = {sha: base64.b64decode(_text(raw), validate=True) for sha, raw in pair.items()}

    def post(self, attempt_id, request):
        _require(
            request.model != wire.OPUS and self.requests[attempt_id].get(request.sha256) == request,
            "HTTP account, endpoint or body mismatch",
        )
        return self.replies[attempt_id].pop(request.sha256)

    def native(self, attempt_id, request, argv, env):
        _require(
            request.model == wire.OPUS
            and self.requests[attempt_id].get(request.sha256) == request
            and digest((argv, env)) == self.controls[attempt_id],
            "native invocation drift",
        )
        return self.replies[attempt_id].pop(request.sha256)


def _report(plan, pin, history, ledger, scores=None, scores_sha256=None):
    attempts, reservations = history
    _require(len(attempts) == len(plan["cells"]), "incomplete writing denominator")
    finals = {key: row["final_sha256"] for key, row in attempts.items()}
    successful = {key for key, row in attempts.items() if row["terminal_status"] == "completed"}
    snapshot = ledger.inspect_readiness(ledger.path, **LEDGER_POLICY)
    _require(snapshot["reservation_count"] == reservations, "foreign writing reservation")
    snapshot.pop("credit_commitments_micro_usd")  # keep per-account identities off stdout
    raw_seal = digest({"manifest_sha256": pin, "finals": finals, "ledger": snapshot})
    if scores is not None or scores_sha256 is not None:
        _require(scores is not None and digest(scores) == scores_sha256, "unapproved score file")
        _fields(scores, "raw_seal_sha256 rubric_sha256 scores")
        rows = scores["scores"]
        _require(
            scores["raw_seal_sha256"] == raw_seal
            and scores["rubric_sha256"] == plan["rubric_sha256"]
            and isinstance(rows, dict)
            and set(rows) == successful,
            "score coverage or custody drift",
        )
        for key, row in rows.items():
            _fields(row, "final_sha256 review_evidence_sha256 score")
            _require(row["final_sha256"] == finals[key], "score attached to wrong attempt")
            _sha(row["review_evidence_sha256"], "blind review")
            _require(isinstance(row["score"], dict) and row["score"], "missing rubric score")
    return {
        "mode": plan["specification"]["mode"],
        "manifest_sha256": pin,
        "raw_seal_sha256": raw_seal,
        "scores_sha256": scores_sha256,
        "attempts": len(attempts),
        "completed": len(successful),
        "failed": len(attempts) - len(successful),
        "pending_scoring": len(successful) if scores is None else 0,
        "ledger": snapshot,
    }


def run(manifest, pin, builder, root, *, fixture=None, release=None):
    """Run or resume exactly the unstarted suffix of the frozen pilot."""
    plan = _validate(manifest, pin, builder, root)
    study = plan["specification"]["mode"] == "study"
    if study:
        _require(fixture is None and release is not None, "study requires private authorization and entitlement")
    else:
        _require(fixture is not None and release is None, "offline fixture required")
        transport = FixtureTransport(plan, fixture)
        root.mkdir(mode=0o700, exist_ok=True)
    _check_dir(root, "writing capsule")
    with _lock(root):
        if study:
            try:
                transport, links = _release(plan, pin, root, release)
            except (KeyError, TypeError, AttributeError, IndexError, OverflowError) as exc:
                raise ExamError("invalid private writing release") from exc
        store = EvidenceStore(root / "evidence")
        path = root.resolve() / "spending.sqlite3"
        if store.list_attempts():
            SharedSpendingLedger.inspect_readiness(path, **LEDGER_POLICY)
        ledger = SharedSpendingLedger(path, **LEDGER_POLICY)
        attempts, reservations = _history(store, ledger, plan, pin, recover=True)
        remaining = plan["cells"][len(attempts) :]
        _capacity(ledger, plan, remaining, reservations)
        if study and remaining:
            transport.check_native()
        for cell in remaining:
            metadata = _metadata(plan, pin, cell)
            if study:
                transport.check()
                metadata["admission"] = links[cell["model"]]
            failure = _execute(store, ledger, metadata, transport)
            if study and failure:
                raise ExamError("writing study stopped after failed attempt")
        return _report(plan, pin, _history(store, ledger, plan, pin, recover=False), ledger)


def verify(manifest, pin, builder, root, *, raw_seal_sha256=None, scores=None, scores_sha256=None):
    """Verify every scheduled raw seal, commitment and optional independently pinned score."""
    plan = _validate(manifest, pin, builder, root, offline_copy=True)
    _check_dir(root, "writing capsule")
    _check_dir(root / "evidence", "writing evidence")
    _check_dir(root / "evidence" / "attempts", "writing attempts")
    with _lock(root):
        path = root.resolve() / "spending.sqlite3"
        SharedSpendingLedger.inspect_readiness(path, **LEDGER_POLICY)
        ledger = SharedSpendingLedger(path, **LEDGER_POLICY)
        store = EvidenceStore(root / "evidence")
        history = _history(store, ledger, plan, pin, recover=False)
        report = _report(plan, pin, history, ledger, scores, scores_sha256)
        if raw_seal_sha256 is not None:
            _require(report["raw_seal_sha256"] == raw_seal_sha256, "raw evidence seal drift")
        return report
