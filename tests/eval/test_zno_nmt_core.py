from __future__ import annotations

import copy
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from ukrainian_llm_eval import (
    ExamError,
    canonical,
    compare_runs,
    digest,
    prepare_exam,
    read_json,
    score_run,
    validate_key,
    validate_packet,
    write_private_json,
)


def _exam(*, scoring_kind: str = "benchmark", threshold: int | None = None) -> dict:
    return {
        "schema": "zno-nmt.exam.v1",
        "title": "Synthetic paper",
        "subject": "Ukrainian",
        "year": 2022,
        "provenance": {
            "source_url": "https://example.test/paper",
            "source_revision": "synthetic-r1",
            "license": "test-only",
            "exposure": "synthetic",
        },
        "scoring": {
            "kind": scoring_kind,
            "policy_url": "https://example.test/policy" if scoring_kind == "official" else None,
            "pass_threshold": threshold,
            "expected_items": 3,
            "expected_points": 4,
        },
        "items": [
            {
                "id": "source-0",
                "kind": "single",
                "question": "Choose one.",
                "options": [{"id": "A", "text": "first"}, {"id": "B", "text": "second"}],
                "rows": [],
                "correct": "A",
            },
            {
                "id": "source-1",
                "kind": "matching",
                "question": "Match the numbered phrases.",
                "options": [
                    {"id": "A", "text": "one"},
                    {"id": "B", "text": "two"},
                    {"id": "C", "text": "three"},
                ],
                "rows": [{"id": "r1", "text": ""}, {"id": "r2", "text": ""}],
                "correct": {"r1": "A", "r2": "B"},
            },
            {
                "id": "source-2",
                "kind": "single",
                "question": "Choose another.",
                "options": [{"id": "A", "text": "first"}, {"id": "B", "text": "second"}],
                "rows": [],
                "correct": "B",
            },
        ],
    }


def _prepared(*, scoring_kind: str = "benchmark", threshold: int | None = None) -> tuple[dict, dict]:
    return prepare_exam(_exam(scoring_kind=scoring_kind, threshold=threshold))


def _run(
    packet: dict,
    *,
    condition: str,
    status: str = "ok",
    responses: dict | None = None,
    identity: dict | None = None,
    comparison: dict | None = None,
    metrics: dict | None = None,
) -> dict:
    run = {
        "schema": "zno-nmt.run.v1",
        "packet_sha256": packet["packet_sha256"],
        "condition": condition,
        "status": status,
        "responses": {} if responses is None else responses,
        "identity": {
            "model": "synthetic-model",
            "harness": "test-harness",
            "effective_effort": "high",
        }
        if identity is None
        else identity,
        "comparison": {"prompt_sha256": "prompt"} if comparison is None else comparison,
        "metrics": {} if metrics is None else metrics,
    }
    if status == "failed":
        run["failure_reason"] = "synthetic failure"
    return run


def test_canonical_digest_and_prepare_are_deterministic_and_hide_gold() -> None:
    packet, key = _prepared()
    assert canonical({"b": "ю", "a": 1}) == '{"a":1,"b":"ю"}'
    assert digest({"a": 1}) == digest({"a": 1})
    assert packet["items"][0]["id"] == "q0001"
    assert [item["id"] for item in packet["items"]] == ["q0001", "q0002", "q0003"]
    assert all(set(item) == {"id", "kind", "question", "options", "rows"} for item in packet["items"])
    assert "correct" not in packet["items"][0]
    assert "source_url" not in packet
    assert key["answers"] == {"q0001": "A", "q0002": {"r1": "A", "r2": "B"}, "q0003": "B"}
    validate_packet(packet)
    validate_key(packet, key)


def test_packet_and_key_reject_tampering_and_nested_leakage() -> None:
    packet, key = _prepared()
    leaked = copy.deepcopy(packet)
    leaked["items"][0]["correct"] = "A"
    with pytest.raises(ExamError):
        validate_packet(leaked)

    changed_packet = copy.deepcopy(packet)
    changed_packet["items"][0]["question"] = "tampered"
    with pytest.raises(ExamError):
        validate_packet(changed_packet)

    changed_key = copy.deepcopy(key)
    changed_key["answers"]["q0001"] = "B"
    with pytest.raises(ExamError):
        validate_key(packet, changed_key)

    rebound_key = copy.deepcopy(key)
    rebound_key["packet_sha256"] = "0" * 64
    with pytest.raises(ExamError):
        validate_key(packet, rebound_key)


def test_partial_matching_and_repeated_columns_score_per_pair() -> None:
    packet, key = _prepared()
    run = _run(
        packet,
        condition="sources",
        responses={"q0002": {"r1": "A", "r2": "A"}},
    )
    result = score_run(packet, key, run)
    assert result["raw_points"] == 1
    assert result["max_points"] == 4
    assert result["correct_items"] == 0
    assert result["missing_items"] == 2
    assert result["invalid_items"] == 0
    matching = result["items"][1]
    assert matching["points"] == 1
    assert matching["rows"][0]["correct"] is True
    assert matching["rows"][0]["duplicate"] is True
    assert matching["rows"][1]["correct"] is False
    assert matching["rows"][1]["duplicate"] is True


def test_missing_invalid_and_failed_trials_are_explicit() -> None:
    packet, key = _prepared()
    run = _run(
        packet,
        condition="closed-book",
        responses={"q0001": None, "q0002": {"r1": "A"}, "q0003": "not-an-option"},
    )
    result = score_run(packet, key, run)
    assert result["raw_points"] == 1
    assert result["missing_items"] == 1
    assert result["invalid_items"] == 1
    assert result["items"][2]["outcome"] == "invalid"

    failed = score_run(packet, key, _run(packet, condition="closed-book", status="failed"))
    assert failed["denominator"] == {"items": 3, "points": 4}
    for field in ("raw_points", "max_points", "correct_items", "missing_items", "invalid_items", "passed"):
        assert failed[field] is None
    assert all(item["points"] is None for item in failed["items"])


def test_official_pass_uses_threshold_policy_and_threshold_zero_is_valid() -> None:
    packet, key = _prepared(scoring_kind="official", threshold=0)
    result = score_run(
        packet,
        key,
        _run(
            packet,
            condition="sources",
            responses={"q0001": "A", "q0002": {"r1": "A", "r2": "B"}, "q0003": "B"},
        ),
    )
    assert result["raw_points"] == 4
    assert result["correct_items"] == 3
    assert result["passed"] is True
    assert result["pass_reason"] == "policy_applied"

    no_policy = copy.deepcopy(key)
    no_policy["scoring"]["policy_url"] = None
    no_policy["key_sha256"] = digest({field: no_policy[field] for field in no_policy if field != "key_sha256"})
    no_policy_result = score_run(
        packet,
        no_policy,
        _run(
            packet,
            condition="sources",
            responses={"q0001": "A", "q0002": {"r1": "A", "r2": "B"}, "q0003": "B"},
        ),
    )
    assert no_policy_result["status"] == "ok"
    assert no_policy_result["failure_reason"] is None
    assert no_policy_result["raw_points"] == 4
    assert no_policy_result["passed"] is None
    assert no_policy_result["pass_reason"] == "no_official_policy"

    partial = score_run(
        packet,
        key,
        _run(
            packet,
            condition="sources",
            responses={"q0001": "A", "q0002": {"r1": "A"}, "q0003": "invalid"},
        ),
    )
    assert partial["raw_points"] == 2
    assert partial["correct_items"] == 1
    assert partial["missing_items"] == 0
    assert partial["invalid_items"] == 1
    assert partial["passed"] is True
    assert partial["pass_reason"] == "policy_applied"

    threshold_three = copy.deepcopy(key)
    threshold_three["scoring"]["pass_threshold"] = 3
    threshold_three["key_sha256"] = digest(
        {field: threshold_three[field] for field in threshold_three if field != "key_sha256"}
    )
    below = score_run(
        packet,
        threshold_three,
        _run(
            packet,
            condition="sources",
            responses={"q0001": "A", "q0002": {"r1": "A"}, "q0003": "invalid"},
        ),
    )
    assert below["raw_points"] == 2
    assert below["passed"] is False
    assert below["pass_reason"] == "policy_applied"


def test_compare_requires_pair_identity_and_reports_descriptive_deltas() -> None:
    packet, key = _prepared()
    control = _run(
        packet,
        condition="closed-book",
        responses={"q0001": "B", "q0002": {"r1": "A"}, "q0003": "B"},
        metrics={"tool_calls": 0, "runtime_ms": 10},
    )
    treatment = _run(
        packet,
        condition="sources",
        responses={"q0001": "A", "q0002": {"r1": "A", "r2": "B"}, "q0003": "A"},
        metrics={"tool_calls": 2, "runtime_ms": 20, "cost_usd": 0.5},
    )
    result = compare_runs(packet, key, control, treatment)
    assert result["score_delta"] == 1
    assert result["control_points"] == 2
    assert result["treatment_points"] == 3
    assert (result["wins"], result["losses"], result["ties"]) == (2, 1, 0)
    assert result["metrics"]["tool_calls"]["delta"] == 2
    assert result["metrics"]["cost_usd"] == {"control": None, "treatment": None, "delta": None}
    assert result["significance"] is None

    drifted = copy.deepcopy(treatment)
    drifted["packet_sha256"] = "0" * 64
    with pytest.raises(ExamError, match="different packet"):
        compare_runs(packet, key, control, drifted)

    mismatched = copy.deepcopy(treatment)
    mismatched["identity"]["model"] = "other-model"
    with pytest.raises(ExamError, match="identity field"):
        compare_runs(packet, key, control, mismatched)

    different_comparison = copy.deepcopy(treatment)
    different_comparison["comparison"]["prompt_sha256"] = "other"
    with pytest.raises(ExamError, match="comparison configuration"):
        compare_runs(packet, key, control, different_comparison)


def test_runner_identity_aliases_and_pair_repeat_are_accepted() -> None:
    packet, key = _prepared()
    identity = {
        "adapter": "claude",
        "requested_model": "model-v1",
        "effective_model": "model-v1",
        "requested_effort": "high",
        "effective_effort": "unknown",
    }
    control = _run(
        packet,
        condition="closed-book",
        responses={"q0001": "A", "q0002": {}, "q0003": "B"},
        identity=identity,
    )
    treatment = _run(
        packet,
        condition="sources",
        responses={"q0001": "A", "q0002": {}, "q0003": "B"},
        identity=identity,
    )
    control["repeat"] = 1
    treatment["repeat"] = 1
    result = compare_runs(packet, key, control, treatment)
    assert result["identity"] == {
        "model": "model-v1",
        "harness": "claude",
        "effective_effort": "unknown",
        "requested_model": "model-v1",
        "effective_model": "model-v1",
        "requested_effort": "high",
    }

    ok_with_reason = copy.deepcopy(control)
    ok_with_reason["failure_reason"] = "should not be accepted"
    with pytest.raises(ExamError, match="failure_reason"):
        compare_runs(packet, key, ok_with_reason, treatment)

    for field in ("requested_model", "effective_model", "requested_effort"):
        changed = copy.deepcopy(treatment)
        changed["identity"][field] = "different"
        with pytest.raises(ExamError, match="identity field"):
            compare_runs(packet, key, control, changed)


def test_strict_json_rejects_duplicates_and_nonfinite_numbers(tmp_path: Path) -> None:
    duplicate = tmp_path / "duplicate.json"
    duplicate.write_text('{"outer":{"x":1,"x":2}}', encoding="utf-8")
    with pytest.raises(ExamError, match="duplicate"):
        read_json(duplicate)

    nonfinite = tmp_path / "nonfinite.json"
    nonfinite.write_text('{"value":NaN}', encoding="utf-8")
    with pytest.raises(ExamError, match="non-finite"):
        read_json(nonfinite)

    with pytest.raises(ExamError):
        canonical({"value": float("inf")})


def test_private_json_is_mode_six_hundred_and_never_overwritten(tmp_path: Path) -> None:
    path = tmp_path / "private" / "artifact.json"
    write_private_json(path, {"first": True})
    original = path.read_bytes()
    assert os.stat(path).st_mode & 0o777 == 0o600
    with pytest.raises(FileExistsError):
        write_private_json(path, {"second": True})
    assert path.read_bytes() == original
    assert read_json(path) == {"first": True}


def test_unsupported_item_kind_and_invalid_score_shape_are_rejected() -> None:
    invalid = _exam()
    invalid["items"][0]["kind"] = "essay"
    with pytest.raises(ExamError, match="unsupported item kind"):
        prepare_exam(invalid)

    invalid = _exam()
    invalid["scoring"]["expected_points"] = 99
    with pytest.raises(ExamError, match="expected_points"):
        prepare_exam(invalid)

    invalid = _exam()
    invalid["items"][0]["question"] = " \u2003 "
    with pytest.raises(ExamError, match="question"):
        prepare_exam(invalid)


_EVAL_103_FROZEN_INPUT_SHA256 = "bd6f97ca83c7eead43e8b19a49676d19c88d02533df2863573d37bd4782bd41d"
_EVAL_103_ORACLE_OUTPUT_SHA256 = "2707e465c10743c6a911d2b2bab8cfec8dab2ecc08d1599e1b139c7f15360c21"

_EVAL_103_FROZEN_INPUT_JSON = """{
  "format": "eval-103-synthetic-case-inputs.v1",
  "exam": {
    "items": [
      {"id":"q01","kind":"single","choices":["A","B","C","D"],"key":"B"},
      {"id":"q02","kind":"single","choices":["A","B","C","D"],"key":"D"},
      {"id":"q03","kind":"matching","choices":["A","B","C","D","E"],"rows":["r1","r2","r3","r4"],"key":{"r1":"C","r2":"A","r3":"E","r4":"B"}}
    ],
    "expected_items": 3,
    "expected_points": 6
  },
  "cases": [
    {"id":"K01","kind":"benchmark","condition":"closed-book","policy_document":false,"threshold":null,"responses":{"q01":"B","q02":"D","q03":{"r1":"C","r2":"A","r3":"E","r4":"B"}}},
    {"id":"K02","kind":"benchmark","condition":"sources","policy_document":false,"threshold":null,"responses":{"q01":"B","q02":"A","q03":{"r1":"C","r2":"B","r3":"E","r4":"D"}}},
    {"id":"K03","kind":"benchmark","condition":"closed-book","policy_document":false,"threshold":null,"responses":{"q01":"A","q02":"C","q03":{"r1":"D","r2":"B","r3":"A","r4":"E"}}},
    {"id":"K04","kind":"benchmark","condition":"sources","policy_document":true,"threshold":3,"responses":{"q01":"B","q03":{"r1":"C","r2":"B","r4":"B"}}},
    {"id":"K05","kind":"benchmark","condition":"closed-book","policy_document":false,"threshold":null,"responses":{"q01":"Z","q02":"D","q03":{"r1":"C","r2":"A","r3":"E","r4":"B"}}},
    {"id":"K06","kind":"official","condition":"closed-book","policy_document":false,"threshold":null,"responses":{"q01":"B","q02":"D","q03":{"r1":"C","r2":"A","r3":"E","r4":"B"}}},
    {"id":"K07","kind":"official","condition":"sources","policy_document":false,"threshold":null,"responses":{}},
    {"id":"K08","kind":"official","condition":"sources","policy_document":true,"threshold":null,"responses":{"q01":"B","q02":"C","q03":{"r1":"C","r2":"A","r3":"E","r4":"B"}}},
    {"id":"K09","kind":"official","condition":"closed-book","policy_document":false,"threshold":3,"responses":{"q01":"B","q02":"D","q03":{"r1":"C","r2":"A","r3":"E","r4":"B"}}},
    {"id":"K10","kind":"official","condition":"sources","policy_document":true,"threshold":4,"responses":{"q01":"B","q02":"D","q03":{"r1":"C","r2":"A","r3":"B","r4":"E"}}},
    {"id":"K11","kind":"official","condition":"closed-book","policy_document":true,"threshold":4,"responses":{"q01":"B","q02":"D","q03":{"r1":"C","r2":"B","r3":"A","r4":"E"}}},
    {"id":"K12","kind":"official","condition":"sources","policy_document":true,"threshold":4,"responses":{"q01":"B","q02":"D","q03":{"r1":"C","r2":"A","r3":"E","r4":"D"}}},
    {"id":"K13","kind":"official","condition":"closed-book","policy_document":true,"threshold":0,"responses":{"q01":"A","q02":"C","q03":{"r1":"D","r2":"B","r3":"A","r4":"E"}}},
    {"id":"K14","kind":"official","condition":"sources","policy_document":true,"threshold":3,"responses":{"q01":"B","q02":"Z","q03":{"r1":"C","r3":"E","r4":"D"}}}
  ]
}
"""

_EVAL_103_ORACLE_OUTPUT_JSON = """{
  "source_url": "https://testportal.gov.ua/wp-content/uploads/2022/05/Nakaz-UTSOYAO-32-Shemy-narahuvannya-baliv-NMT_2022.pdf#page=3",
  "input_sha256": "bd6f97ca83c7eead43e8b19a49676d19c88d02533df2863573d37bd4782bd41d",
  "cases": [
    {"id":"K01","condition":"closed-book","scoring_kind":"benchmark","denominator":{"items":3,"points":6},"item_points":{"q01":1,"q02":1,"q03":4},"raw_points":6,"correct_items":3,"missing_items":0,"invalid_items":0,"passed":null,"pass_reason":"benchmark"},
    {"id":"K02","condition":"sources","scoring_kind":"benchmark","denominator":{"items":3,"points":6},"item_points":{"q01":1,"q02":0,"q03":2},"raw_points":3,"correct_items":1,"missing_items":0,"invalid_items":0,"passed":null,"pass_reason":"benchmark"},
    {"id":"K03","condition":"closed-book","scoring_kind":"benchmark","denominator":{"items":3,"points":6},"item_points":{"q01":0,"q02":0,"q03":0},"raw_points":0,"correct_items":0,"missing_items":0,"invalid_items":0,"passed":null,"pass_reason":"benchmark"},
    {"id":"K04","condition":"sources","scoring_kind":"benchmark","denominator":{"items":3,"points":6},"item_points":{"q01":1,"q02":0,"q03":2},"raw_points":3,"correct_items":1,"missing_items":1,"invalid_items":0,"passed":null,"pass_reason":"benchmark"},
    {"id":"K05","condition":"closed-book","scoring_kind":"benchmark","denominator":{"items":3,"points":6},"item_points":{"q01":0,"q02":1,"q03":4},"raw_points":5,"correct_items":2,"missing_items":0,"invalid_items":1,"passed":null,"pass_reason":"benchmark"},
    {"id":"K06","condition":"closed-book","scoring_kind":"official","denominator":{"items":3,"points":6},"item_points":{"q01":1,"q02":1,"q03":4},"raw_points":6,"correct_items":3,"missing_items":0,"invalid_items":0,"passed":null,"pass_reason":"no_official_policy"},
    {"id":"K07","condition":"sources","scoring_kind":"official","denominator":{"items":3,"points":6},"item_points":{"q01":0,"q02":0,"q03":0},"raw_points":0,"correct_items":0,"missing_items":3,"invalid_items":0,"passed":null,"pass_reason":"no_official_policy"},
    {"id":"K08","condition":"sources","scoring_kind":"official","denominator":{"items":3,"points":6},"item_points":{"q01":1,"q02":0,"q03":4},"raw_points":5,"correct_items":2,"missing_items":0,"invalid_items":0,"passed":null,"pass_reason":"no_official_policy"},
    {"id":"K09","condition":"closed-book","scoring_kind":"official","denominator":{"items":3,"points":6},"item_points":{"q01":1,"q02":1,"q03":4},"raw_points":6,"correct_items":3,"missing_items":0,"invalid_items":0,"passed":null,"pass_reason":"no_official_policy"},
    {"id":"K10","condition":"sources","scoring_kind":"official","denominator":{"items":3,"points":6},"item_points":{"q01":1,"q02":1,"q03":2},"raw_points":4,"correct_items":2,"missing_items":0,"invalid_items":0,"passed":true,"pass_reason":"policy_applied"},
    {"id":"K11","condition":"closed-book","scoring_kind":"official","denominator":{"items":3,"points":6},"item_points":{"q01":1,"q02":1,"q03":1},"raw_points":3,"correct_items":2,"missing_items":0,"invalid_items":0,"passed":false,"pass_reason":"policy_applied"},
    {"id":"K12","condition":"sources","scoring_kind":"official","denominator":{"items":3,"points":6},"item_points":{"q01":1,"q02":1,"q03":3},"raw_points":5,"correct_items":2,"missing_items":0,"invalid_items":0,"passed":true,"pass_reason":"policy_applied"},
    {"id":"K13","condition":"closed-book","scoring_kind":"official","denominator":{"items":3,"points":6},"item_points":{"q01":0,"q02":0,"q03":0},"raw_points":0,"correct_items":0,"missing_items":0,"invalid_items":0,"passed":true,"pass_reason":"policy_applied"},
    {"id":"K14","condition":"sources","scoring_kind":"official","denominator":{"items":3,"points":6},"item_points":{"q01":1,"q02":0,"q03":2},"raw_points":3,"correct_items":1,"missing_items":0,"invalid_items":1,"passed":true,"pass_reason":"policy_applied"}
  ]
}"""


def _exam_from_frozen_case(exam_spec: dict, case: dict) -> dict:
    return {
        "schema": "zno-nmt.exam.v1",
        "title": f"Synthetic eval-103 control {case['id']}",
        "subject": "Ukrainian",
        "year": 2022,
        "provenance": {
            "source_url": "https://example.test/eval-103-synthetic",
            "source_revision": "eval-103-r1",
            "license": "test-only",
            "exposure": "synthetic",
        },
        "scoring": {
            "kind": case["kind"],
            "policy_url": "https://example.test/synthetic-policy" if case["policy_document"] else None,
            "pass_threshold": case["threshold"],
            "expected_items": exam_spec["expected_items"],
            "expected_points": exam_spec["expected_points"],
        },
        "items": [
            {
                "id": item["id"],
                "kind": item["kind"],
                "question": f"Synthetic item {item['id']}.",
                "options": [{"id": choice, "text": f"option {choice}"} for choice in item["choices"]],
                "rows": [{"id": row, "text": f"row {row}"} for row in item.get("rows", [])],
                "correct": item["key"],
            }
            for item in exam_spec["items"]
        ],
    }


def test_frozen_14_known_answer_cases_match_independent_oracle() -> None:
    """Catch missing-policy false pass, rubric drift, or benchmark pass-flag regressions."""
    assert hashlib.sha256(_EVAL_103_FROZEN_INPUT_JSON.encode("utf-8")).hexdigest() == _EVAL_103_FROZEN_INPUT_SHA256
    assert hashlib.sha256(_EVAL_103_ORACLE_OUTPUT_JSON.encode("utf-8")).hexdigest() == _EVAL_103_ORACLE_OUTPUT_SHA256

    frozen_input = json.loads(_EVAL_103_FROZEN_INPUT_JSON)
    expected_oracle = json.loads(_EVAL_103_ORACLE_OUTPUT_JSON)
    assert expected_oracle["input_sha256"] == _EVAL_103_FROZEN_INPUT_SHA256
    assert len(frozen_input["cases"]) == len(expected_oracle["cases"]) == 14

    source_ids = [item["id"] for item in frozen_input["exam"]["items"]]
    for case, expected in zip(frozen_input["cases"], expected_oracle["cases"], strict=True):
        assert case["id"] == expected["id"]
        packet, key = prepare_exam(_exam_from_frozen_case(frozen_input["exam"], case))
        id_map = {
            source_id: packet_item["id"]
            for source_id, packet_item in zip(source_ids, packet["items"], strict=True)
        }
        mapped_responses = {id_map[source_id]: value for source_id, value in case["responses"].items()}
        result = score_run(packet, key, _run(packet, condition=case["condition"], responses=mapped_responses))

        item_points = {
            source_id: detail["points"]
            for source_id, detail in zip(source_ids, result["items"], strict=True)
        }
        assert result["status"] == "ok", case["id"]
        assert result["failure_reason"] is None, case["id"]
        assert result["condition"] == expected["condition"], case["id"]
        assert result["scoring_kind"] == expected["scoring_kind"], case["id"]
        assert result["denominator"] == expected["denominator"], case["id"]
        assert result["max_points"] == expected["denominator"]["points"], case["id"]
        assert item_points == expected["item_points"], case["id"]
        assert result["raw_points"] == expected["raw_points"], case["id"]
        assert result["correct_items"] == expected["correct_items"], case["id"]
        assert result["missing_items"] == expected["missing_items"], case["id"]
        assert result["invalid_items"] == expected["invalid_items"], case["id"]
        assert result["passed"] is expected["passed"], case["id"]
        assert result["pass_reason"] == expected["pass_reason"], case["id"]


def test_pass_reason_propagates_to_compare_cli_and_stays_distinct_from_execution_failure(tmp_path: Path) -> None:
    """Catch missing pass_reason in compare/CLI reports, blank policy URLs, or failed-run conflation."""
    cases = [
        ("benchmark", None, None, None, "benchmark"),
        ("official", None, None, None, "no_official_policy"),
        ("official", "https://example.test/policy", None, None, "no_official_policy"),
        ("official", None, 3, None, "no_official_policy"),
        ("official", "   ", 3, None, "no_official_policy"),
        ("official", "https://example.test/policy", 3, True, "policy_applied"),
    ]
    all_correct = {"q0001": "A", "q0002": {"r1": "A", "r2": "B"}, "q0003": "B"}
    for kind, policy_url, threshold, expected_passed, expected_reason in cases:
        exam = _exam(scoring_kind=kind, threshold=threshold)
        exam["scoring"]["policy_url"] = policy_url
        packet, key = prepare_exam(exam)
        control = _run(packet, condition="closed-book", responses=all_correct)
        treatment = _run(packet, condition="sources", responses=all_correct)

        compared = compare_runs(packet, key, control, treatment)
        for side in ("control", "treatment"):
            assert compared[side]["raw_points"] == 4
            assert compared[side]["passed"] is expected_passed
            assert compared[side]["pass_reason"] == expected_reason

        failed = score_run(packet, key, _run(packet, condition="closed-book", status="failed"))
        assert failed["status"] == "failed"
        assert failed["failure_reason"] == "synthetic failure"
        assert failed["raw_points"] is None
        assert failed["passed"] is None
        assert failed["pass_reason"] == "run_failed"

    exam = _exam(scoring_kind="official", threshold=None)
    exam["scoring"]["policy_url"] = None
    packet, key = prepare_exam(exam)
    control = _run(packet, condition="closed-book", responses=all_correct)
    treatment = _run(packet, condition="sources", responses=all_correct)
    for name, payload in (
        ("questions.json", packet),
        ("key.json", key),
        ("control.json", control),
        ("treatment.json", treatment),
    ):
        (tmp_path / name).write_text(json.dumps(payload), encoding="utf-8")

    score_out = tmp_path / "score.json"
    score_proc = subprocess.run(
        [
            sys.executable, "-m", "ukrainian_llm_eval", "score",
            "--questions", str(tmp_path / "questions.json"),
            "--key", str(tmp_path / "key.json"),
            "--run", str(tmp_path / "control.json"),
            "--output", str(score_out),
        ],
        capture_output=True, text=True, timeout=20, check=False,
        cwd=Path(__file__).resolve().parents[2],
    )
    assert score_proc.returncode == 0, score_proc.stdout + score_proc.stderr
    score_report = json.loads(score_out.read_text(encoding="utf-8"))
    assert score_report["raw_points"] == 4
    assert score_report["passed"] is None
    assert score_report["pass_reason"] == "no_official_policy"
    score_stdout = json.loads(score_proc.stdout)
    assert score_stdout["raw_points"] == 4
    assert score_stdout["passed"] is None
    assert "pass_reason" not in score_stdout

    compare_out = tmp_path / "compare.json"
    compare_proc = subprocess.run(
        [
            sys.executable, "-m", "ukrainian_llm_eval", "compare",
            "--questions", str(tmp_path / "questions.json"),
            "--key", str(tmp_path / "key.json"),
            "--control", str(tmp_path / "control.json"),
            "--treatment", str(tmp_path / "treatment.json"),
            "--output", str(compare_out),
        ],
        capture_output=True, text=True, timeout=20, check=False,
        cwd=Path(__file__).resolve().parents[2],
    )
    assert compare_proc.returncode == 0, compare_proc.stdout + compare_proc.stderr
    compare_report = json.loads(compare_out.read_text(encoding="utf-8"))
    for side in ("control", "treatment"):
        assert compare_report[side]["passed"] is None
        assert compare_report[side]["pass_reason"] == "no_official_policy"
    compare_stdout = json.loads(compare_proc.stdout)
    assert compare_stdout["control"]["passed"] is None
    assert compare_stdout["treatment"]["passed"] is None
