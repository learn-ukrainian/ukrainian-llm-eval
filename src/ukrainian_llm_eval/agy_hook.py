"""Native AGY PreToolUse gate; invoked as a file in an isolated child home."""
from __future__ import annotations

import fcntl
import json
import math
import sys
import time
from pathlib import Path
from typing import Any


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _finite_number(text: str) -> float:
    number = float(text)
    if not math.isfinite(number):
        raise ValueError("nonfinite number")
    return number


def decide(call: Any, controls: dict[str, Any], count: int) -> tuple[bool, bool]:
    """Return (allowed, reference) without executing a candidate tool."""
    if not isinstance(call, dict) or time.monotonic() >= controls["deadline"]:
        return False, False
    name, args = call.get("name"), call.get("args", {})
    if not isinstance(args, dict):
        return False, False
    if name == "finish":
        return True, False
    reference = (name == "call_mcp_tool" and args.get("ServerName") == "sources"
                 and args.get("ToolName") in controls["tools"] and isinstance(args.get("Arguments"), dict))
    return reference and count < controls["max_tool_calls"], reference


def main() -> int:
    try:
        path = Path(sys.argv[1])
        controls = json.loads(path.read_text())
        raw = sys.stdin.buffer.read(2_000_001)
        if len(raw) > 2_000_000:
            raise ValueError("input exceeds limit")
        payload = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object,
                             parse_float=_finite_number, parse_constant=_finite_number)
        # Reject unpaired Unicode escapes before updating the counter or journal.
        json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
        call = payload.get("toolCall")
        with path.with_suffix(".state").open("a+", encoding="utf-8") as state:
            fcntl.flock(state, fcntl.LOCK_EX)
            state.seek(0)
            count = int(state.read() or "0")
            allowed, reference = decide(call, controls, count)
            if allowed and reference:
                state.seek(0)
                state.truncate()
                state.write(str(count + 1))
                state.flush()
            receipt = {"call": call, "decision": "allow" if allowed else "deny", "count_before": count}
            with path.with_suffix(".jsonl").open("a", encoding="utf-8") as log:
                log.write(json.dumps(receipt, ensure_ascii=False, allow_nan=False) + "\n")
            print(json.dumps({"decision": receipt["decision"], "reason": "Evaluator reference allowlist and call cap"}))
        return 0
    except Exception:  # noqa: BLE001 -- malformed input must never grant permission
        print('{"decision":"deny","reason":"Evaluator gate failed"}')
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
