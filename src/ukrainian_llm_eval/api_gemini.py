"""Direct Gemini Interactions API adapter (closed-book, synchronous)."""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping
from typing import Any

from . import adapters, api_suite

ADAPTER = "gemini-api"
AdapterError = adapters.AdapterError


def make_client() -> Any:
    """Use the official SDK's Gemini Developer API authentication."""
    # This SDK debug logger includes raw request headers and bodies.
    if os.getenv("GOOGLE_GENAI_DEBUG", "").strip().lower() in {"true", "1", "yes", "on"}:
        raise AdapterError("API configuration requires GOOGLE_GENAI_DEBUG to be disabled")
    if "GOOGLE_API_KEY" in os.environ and "GEMINI_API_KEY" in os.environ:
        raise AdapterError("API configuration is ambiguous. Set only one of GOOGLE_API_KEY or GEMINI_API_KEY.")
    try:
        from google import genai
        from google.genai import types
        from google.genai.client import DebugConfig
    except ImportError as exc:
        raise AdapterError("API SDK unavailable; install ukrainian-llm-eval[api]") from exc
    try:
        return genai.Client(
            vertexai=False,
            debug_config=DebugConfig(client_mode=None, replays_directory=None, replay_id=None),
            http_options=types.HttpOptions(
                base_url="https://generativelanguage.googleapis.com",
                api_version="v1",
                retry_options=types.HttpRetryOptions(attempts=1),
                client_args={"follow_redirects": False, "trust_env": False},
            ),
        )
    except Exception as exc:
        raise AdapterError("API authentication unavailable") from exc


def build_request(packet: Mapping[str, Any], config: Mapping[str, Any], prompt: str) -> dict[str, Any]:
    checked = api_suite.validate_api_config(config)
    if checked["adapter"] != ADAPTER:
        raise AdapterError(f"configuration adapter must be {ADAPTER}")
    generation = {
        "thinking_level": checked["effort"],
        "thinking_summaries": "none",
        "max_output_tokens": checked["max_output_tokens"],
        "tool_choice": "none",
    }
    if checked["temperature"] is not None:
        generation["temperature"] = checked["temperature"]
    return {
        "model": checked["model"],
        "input": prompt,
        "generation_config": generation,
        "response_format": {
            "type": "text", "mime_type": "application/json", "schema": api_suite.api_schema(packet, line_pattern=False),
        },
        "tools": [],
        "cache_control": {"mode": "off"},
        "store": False,
        "background": False,
        "stream": False,
    }


def call(client: Any, params: Mapping[str, Any], timeout: int) -> dict[str, Any]:
    # Inspect the raw wire object so the SDK cannot hide an unknown output step.
    body = dict(params)
    # The pinned SDK predates this documented request field.
    cache_control = body.pop("cache_control")
    with client.interactions.with_raw_response.create(
        **body, extra_body={"cache_control": cache_control}, timeout=timeout, automatic_continuation=False,
    ) as response:
        if response.status_code != 200:
            raise AdapterError("API response HTTP status is not 200")
        raw = adapters._strict_json_loads(response.read().decode("utf-8"))
    if not isinstance(raw, dict):
        raise AdapterError("API response envelope is invalid")
    return api_suite.as_dict(raw)


def read_usage(raw: Mapping[str, Any]) -> dict[str, int | None]:
    usage = raw.get("usage")
    if not isinstance(usage, Mapping):
        raise AdapterError("API response usage is missing")
    count = api_suite.token_count
    input_tokens = count(usage.get("total_input_tokens"))
    visible = count(usage.get("total_output_tokens"))
    thought = count(usage.get("total_thought_tokens"))
    output = count(visible + thought)
    total = count(usage.get("total_tokens"))
    cached = count(usage["total_cached_tokens"]) if "total_cached_tokens" in usage else None
    if (cached is not None and cached > input_tokens) or total < input_tokens + output:
        raise AdapterError("API response usage is inconsistent")
    return {
        "input_tokens": input_tokens,
        "cached_input_tokens": cached,
        "output_tokens": output,
        "visible_output_tokens": visible,
        "thought_tokens": thought,
        "total_tokens": total,
    }


def read_answers(raw: Mapping[str, Any], packet: Mapping[str, Any], config: Mapping[str, Any]) -> dict[str, Any]:
    if raw.get("error") is not None or raw.get("object") != "interaction":
        raise AdapterError("API response envelope is invalid")
    model = raw.get("model")
    if model != config["model"]:
        raise AdapterError("API model drift")
    if raw.get("status") != "completed" or raw.get("continuation_token"):
        raise AdapterError("API output incomplete or unsuccessful")
    if raw.get("tools") or raw.get("agent") or raw.get("previous_interaction_id"):
        raise AdapterError("tool_policy_error")
    usage = raw.get("usage")
    if isinstance(usage, Mapping) and (usage.get("total_tool_use_tokens") or usage.get("grounding_tool_count")):
        raise AdapterError("tool_policy_error")
    if isinstance(usage, Mapping):
        output = api_suite.token_count(usage.get("total_output_tokens"))
        thought = api_suite.token_count(usage.get("total_thought_tokens"))
        if output + thought > config["max_output_tokens"]:
            raise AdapterError("API output exceeds the configured token limit")
    steps = raw.get("steps")
    if not isinstance(steps, list) or not steps:
        raise AdapterError("API response output is missing")
    for step in steps:
        kind = step.get("type") if isinstance(step, Mapping) else None
        if kind == "refusal":
            raise AdapterError("API response refusal")
        if kind not in ("thought", "model_output"):
            raise AdapterError("tool_policy_error")
    if steps[-1]["type"] != "model_output" or any(step["type"] != "thought" for step in steps[:-1]):
        raise AdapterError("API response must have a single final model output")
    content = steps[-1].get("content")
    if not isinstance(content, list) or not content:
        raise AdapterError("API response output is missing")
    texts = []
    for part in content:
        if not isinstance(part, Mapping) or part.get("type") != "text" or not isinstance(part.get("text"), str):
            raise AdapterError("API response output is invalid")
        if part.get("annotations"):
            raise AdapterError("tool_policy_error")
        texts.append(part["text"])
    try:
        responses = adapters._extract_responses(adapters._strict_json_loads("".join(texts)), packet)
    except AdapterError as exc:
        raise AdapterError("API response schema mismatch") from exc
    response_id = raw.get("id")
    return {"responses": responses, "model": model, "id": response_id if isinstance(response_id, str) else None}


def main(argv: list[str] | None = None) -> int:
    return api_suite.main(sys.modules[__name__], argv)


if __name__ == "__main__":
    raise SystemExit(main())
