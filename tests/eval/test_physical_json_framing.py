"""Physical JSON record framing at the real process reader (#72).

The 57-case check replaces the unrecoverable executable named on issue #72. It
runs the real runner, preflight and Claude process reader against a synthetic
subprocess. No model, credential or network route is used.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

from ukrainian_llm_eval import core, gec, gec_scoring, runner, ulp

MODEL = "claude-opus-5-5"
SESSION = "synthetic-session"
TASKS = ("nmt", "ulp", "ua-gec")
PROVENANCE = {"source_url": "https://example.test/synthetic", "source_revision": "synthetic-r1",
              "license": "test-only", "exposure": "synthetic"}
LS = "\u2028"


def _benchmark(points: int, items: int) -> dict[str, Any]:
    return {"kind": "benchmark", "policy_url": None, "pass_threshold": None,
            "expected_items": items, "expected_points": points}


def task_fixture(task: str) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], Any]:
    """Return packet, key, answers and the hand-declared score or prediction bytes."""
    if task == "nmt":
        options = [{"id": "A", "text": "перший"}, {"id": "B", "text": "другий"}]
        packet, key = core.prepare_exam({
            "schema": "zno-nmt.exam.v1", "title": "Synthetic", "subject": "Ukrainian", "year": 2026,
            "provenance": PROVENANCE, "scoring": _benchmark(3, 2), "items": [
                {"id": "1", "kind": "single", "question": "Оберіть варіант.", "options": options, "rows": [],
                 "correct": "A"},
                {"id": "2", "kind": "matching", "question": "Установіть відповідність.", "options": options,
                 "rows": [{"id": "1", "text": "один"}, {"id": "2", "text": "два"}],
                 "correct": {"1": "A", "2": "B"}}]})
        return packet, key, {"q0001": "A", "q0002": {"1": "A", "2": "A"}}, 2
    if task == "ulp":
        exam = ulp.import_ulp(
            [{"question": "Оберіть правильний варіант.", "choices": ["перший", "другий", "третій", "четвертий"],
              "answer": 1, "answer_letter": "Б", "debug_id": "101", "category": "лексика"}],
            {"title": "Synthetic ULP", "subject": "Ukrainian", "year": 2024, "provenance": PROVENANCE,
             "scoring": _benchmark(1, 1)})
        packet, key = core.prepare_exam(exam)
        answer = next(option["id"] for option in packet["items"][0]["options"] if option["text"] == "другий")
        return packet, key, {"q0001": answer}, 1
    noop = "A -1 -1|||noop|||-NONE-|||REQUIRED|||-NONE-|||"
    packet, key = gec.prepare_gec(f"S Це речення .\n{noop}0\n{noop}1\n\n", PROVENANCE)
    return packet, key, {"q0001": "Це речення ."}, "Це речення .\n".encode()


def _event_records(wire: Any) -> list[dict[str, Any]]:
    return [
        {"type": "system", "subtype": "init", "model": MODEL, "tools": ["StructuredOutput"], "session_id": SESSION},
        {"type": "assistant", "session_id": SESSION, "message": {"model": MODEL, "content": [
            {"type": "tool_use", "id": "final", "name": "StructuredOutput", "input": wire}]}},
        {"type": "result", "subtype": "success", "session_id": SESSION, "is_error": False,
         "result": json.dumps(wire, ensure_ascii=False), "structured_output": wire},
    ]


def _frame(records: list[str], separator: str = "\n", final: bool = True) -> bytes:
    return (separator.join(records) + (separator if final else "")).encode("utf-8")


# name: (explanation, escaped, separator, final terminator)
ACCEPTED = {
    "ordinary-LF": ("Звичайне пояснення.", False, "\n", True),
    "ordinary-CRLF": ("Звичайне пояснення.", False, "\r\n", True),
    "ordinary-no-final-LF": ("Звичайне пояснення.", False, "\n", False),
    "contradicting-explanation": ("Ні, правильна відповідь інша.", False, "\n", True),
    "stress-nbsp-and-outer-space": ("  за\u0301мок\u00a0— споруда  ", False, "\n", True),
    "escaped-newlines-in-value": ("рядок\r\nнаступний\nтретій", False, "\n", True),
    "literal-U+2028-LF": (f"до{LS}після", False, "\n", True),
    "literal-U+2028-CRLF": (f"до{LS}після", False, "\r\n", True),
    "literal-U+2028-no-final-LF": (f"до{LS}після", False, "\n", False),
    "escaped-U+2028-LF": (f"до{LS}після", True, "\n", True),
    "escaped-U+2028-CRLF": (f"до{LS}після", True, "\r\n", True),
    "escaped-U+2028-no-final-LF": (f"до{LS}після", True, "\n", False),
    "escaped-U+0085": ("до\u0085після", True, "\n", True),
    "escaped-U+2029": ("до\u2029після", True, "\n", True),
}
REJECTED = ("blank-explanation", "extra-field", "duplicate-key", "truncated-record", "two-records-on-one-line")
CASES = [*ACCEPTED, *REJECTED]


def _wire(answers: dict[str, Any], explanation: str) -> dict[str, Any]:
    return {"responses": {ident: {"answer": answer, "explanation": explanation} for ident, answer in answers.items()}}


def case_stdout(case: str, answers: dict[str, Any]) -> bytes:
    if case in ACCEPTED:
        explanation, escaped, separator, final = ACCEPTED[case]
        return _frame([json.dumps(row, ensure_ascii=escaped) for row in _event_records(_wire(answers, explanation))],
                      separator, final)
    wire = _wire(answers, " \t " if case == "blank-explanation" else "Звичайне пояснення.")
    if case == "extra-field":
        wire["responses"]["q0001"]["source"] = "зайве поле"
    records = [json.dumps(row, ensure_ascii=False) for row in _event_records(wire)]
    if case == "duplicate-key":
        records = [record.replace('"explanation":', '"explanation": "інше", "explanation":', 1) for record in records]
    elif case == "truncated-record":
        records[-1] = records[-1][:-1]
    elif case == "two-records-on-one-line":
        records = [records[0], records[1] + " " + records[2]]
    return _frame(records)


def run_case(tmp_path: Path, packet: dict[str, Any], stdout: bytes) -> tuple[dict[str, Any], list[tuple[str, Any]]]:
    payload, binary = tmp_path / "stdout.bin", tmp_path / "claude"
    payload.write_bytes(stdout)
    flags = " ".join(("--restricted --tools --setting-sources --disable-slash-commands --strict-mcp-config --mcp-config "
                      "--permission-mode --no-session-persistence --output-format --verbose --model --effort "
                      "--json-schema --settings --allowedTools").split())
    binary.write_text(f"""#!{sys.executable}
import pathlib, sys
if "--help" in sys.argv:
    print({flags!r})
elif "--version" in sys.argv:
    print("synthetic 1.0")
else:
    sys.stdin.buffer.read()
    sys.stdout.buffer.write(pathlib.Path({str(payload)!r}).read_bytes())
""", encoding="utf-8")
    binary.chmod(0o700)
    config = {"schema": "zno-nmt.config.v1", "adapter": "claude", "model": MODEL, "effort": "high",
              "timeout_seconds": 60, "max_output_tokens": 8192, "max_tool_calls": 20, "repeats": 1,
              "tools": [], "corpus_id": None, "provider": "anthropic", "claude_bin": str(binary)}
    records: list[tuple[str, Any]] = []
    result = runner.run_exam(packet, config, "closed-book",
                             evidence=lambda kind, value: records.append((kind, json.loads(json.dumps(value)))))
    return result, records


@pytest.mark.parametrize("case", CASES)
@pytest.mark.parametrize("task", TASKS)
def test_replacement_57_case_reader_check(tmp_path: Path, task: str, case: str) -> None:
    """Catches a reader that splits one valid JSON record on a Unicode line separator."""
    packet, key, answers, expected = task_fixture(task)
    stdout = case_stdout(case, answers)
    result, records = run_case(tmp_path, packet, stdout)
    captured = next(value["stdout"] for kind, value in records if kind == "cli_result")
    assert captured == stdout.decode("utf-8").replace("\r\n", "\n")
    if case in REJECTED:
        assert result["status"] == "failed"
        assert result["responses"] == dict.fromkeys(answers)
        return
    assert result["status"] == "ok", result.get("failure_reason")
    assert result["responses"] == answers
    explanation = ACCEPTED[case][0]
    terminal = json.loads(captured.rstrip("\n").split("\n")[-1])
    assert {item["explanation"] for item in terminal["structured_output"]["responses"].values()} == {explanation}
    if task == "ua-gec":
        assert gec_scoring.scoring_inputs(packet, key, result)[0].encode() == expected
    else:
        assert core.score_run(packet, key, result)["raw_points"] == expected


def test_replacement_check_keeps_its_declared_denominator() -> None:
    """Catches a silent change to the 3 x 19 proof denominator."""
    assert len(CASES) == len(set(CASES)) == 19 and len(TASKS) * len(CASES) == 57
    assert sum(name.startswith("literal-U+2028") for name in CASES) * len(TASKS) == 9
