"""Shared support for the direct, paid provider API adapters.

The Messages, Responses and Interactions API adapters only produce answers.
This module holds what they share: configuration checks,
list prices and cost estimates, the runner-path trial, and one suite command
that runs a packet (optionally split by a frozen segment plan) one
synchronous request at a time, then writes the existing run and evidence
formats so ``score`` and ``score-gec`` work unchanged.

The adapters are closed-book only.  Keys are read by the official SDKs from
their standard environment variables; this package never reads, prints or
stores a key value.  Every paid suite run needs ``--max-usd`` and stops before
any request when its conservative estimate is higher.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import math
import re
import time
from collections.abc import Callable, Mapping
from decimal import Decimal, InvalidOperation
from pathlib import Path
from types import ModuleType
from typing import Any

from . import adapters, gec
from .core import ExamError, digest, read_json, validate_packet, write_private_json
from .evidence import EvidenceStore

AdapterError = adapters.AdapterError

# USD per million tokens (input, output) at standard list price, checked
# 2026-11-16: platform.claude.com/docs/en/about-claude/pricing and
# developers.openai.com/api/docs/models/gpt-6.1-sol.
LIST_PRICES_USD_PER_MTOK: dict[str, tuple[str, str]] = {
    "claude-opus-5-5": ("4", "20"),
    "claude-sonnet-5-5": ("2", "10"),
    "gpt-6.1-sol": ("2", "10"),
}
PRICES_CHECKED = "2026-11-16"
# Standard pricing and limits checked 2026-12-16 on
# https://developers.openai.com/api/docs/models/gpt-6.2-sol.
_SOL_SHORT_CONTEXT_MAX_INPUT_TOKENS = 272_000
_SOL_MAX_INPUT_TOKENS = 922_000
_SOL_SHORT_PRICES = (Decimal(2), Decimal(10))
_SOL_LONG_PRICES = (Decimal(4), Decimal(15))
# Standard list prices and unified context limits checked 2026-12-16 on
# https://aistudio.google.com/docs/models/gemini-4-neon and /docs/thinking.
_GEMINI_MODEL = "gemini-4-neon"
_GEMINI_PRICES = (Decimal(3), Decimal(15))
_GEMINI_CONTEXT_TOKENS = 1_048_576
_GEMINI_SYNC_OUTPUT_TOKENS = 65_536
_GEMINI_USAGE_FIELDS = ("cached_input_tokens", "visible_output_tokens", "thought_tokens")
_GEMINI_PRICE_SOURCE = "Gemini standard list-price equivalent, checked 2026-12-16; cached input at full price"
_MILLION = Decimal(1_000_000)
_PROVIDERS = {
    "anthropic-api": {
        "efforts": frozenset({"low", "medium", "high", "xhigh", "max"}),
        "temperature_max": 1,
        "harness": "anthropic-messages",
    },
    "openai-api": {
        "efforts": frozenset({"none", "minimal", "low", "medium", "high", "xhigh", "max"}),
        "temperature_max": 2,
        "harness": "openai-responses",
    },
    "gemini-api": {
        "efforts": frozenset({"high"}),
        "temperature_max": 2,
        "harness": "gemini-interactions",
    },
}
_FIELDS = {
    "schema", "adapter", "model", "effort", "temperature", "timeout_seconds", "max_output_tokens",
    "max_tool_calls", "repeats", "tools", "corpus_id", "provider", "max_usd_per_trial", "usd_per_mtok",
}
_REQUIRED = _FIELDS - {"temperature", "provider", "corpus_id", "max_usd_per_trial", "usd_per_mtok"}
ROW_SCHEMA = "ukrainian-llm-eval.api-row.v1"
SUITE_SCHEMA = "ukrainian-llm-eval.api-suite.v1"


def _decimal(value: Any, label: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise AdapterError(f"configuration {label} must be a nonnegative number")
    try:
        number = Decimal(str(value))
    except InvalidOperation as exc:
        raise AdapterError(f"configuration {label} must be a nonnegative number") from exc
    if not number.is_finite() or number < 0:
        raise AdapterError(f"configuration {label} must be a nonnegative number")
    return number


def validate_api_config(config: Mapping[str, Any]) -> dict[str, Any]:
    """Check a serialisable direct-API configuration without reading secrets."""
    if not isinstance(config, Mapping) or config.get("adapter") not in _PROVIDERS:
        raise AdapterError("configuration adapter is unsupported")
    spec = _PROVIDERS[config["adapter"]]
    if set(config) - _FIELDS or _REQUIRED - set(config):
        raise AdapterError("configuration contains unsupported or missing fields")
    if config["schema"] != "zno-nmt.config.v1":
        raise AdapterError("configuration schema mismatch")
    model = config["model"]
    if not isinstance(model, str) or not model or model.strip() != model:
        raise AdapterError("configuration model must be a nonempty string")
    effort = config["effort"]
    if effort is not None and (not isinstance(effort, str) or effort not in spec["efforts"]):
        raise AdapterError("configuration effort is unsupported by this API")
    temperature = config.get("temperature")
    if temperature is not None and (
        isinstance(temperature, bool) or not isinstance(temperature, (int, float))
        or not 0 <= temperature <= spec["temperature_max"]
    ):
        raise AdapterError("configuration temperature is out of range")
    for field in ("timeout_seconds", "max_output_tokens", "max_tool_calls", "repeats"):
        value = config[field]
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise AdapterError(f"configuration {field} must be positive")
    if config["tools"] != []:
        raise AdapterError("direct API adapters are closed-book only; tools must be empty")
    if config["adapter"] == "gemini-api":
        if model != _GEMINI_MODEL or effort != "high":
            raise AdapterError("Gemini configuration requires gemini-4-neon at high effort")
        if config["max_output_tokens"] > _GEMINI_SYNC_OUTPUT_TOKENS:
            raise AdapterError("Gemini configuration max_output_tokens exceeds the synchronous limit")
        if "usd_per_mtok" in config:
            raise AdapterError("Gemini configuration uses verified list prices without overrides")
    for field in ("corpus_id", "provider"):
        value = config.get(field)
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise AdapterError(f"configuration {field} must be string or null")
    if config.get("max_usd_per_trial") is not None:
        _decimal(config["max_usd_per_trial"], "max_usd_per_trial")
    if "usd_per_mtok" in config:
        prices = config["usd_per_mtok"]
        if not isinstance(prices, Mapping) or set(prices) != {"input", "output"}:
            raise AdapterError("configuration usd_per_mtok needs input and output")
        _decimal(prices["input"], "usd_per_mtok")
        _decimal(prices["output"], "usd_per_mtok")
    checked = dict(config)
    checked.setdefault("temperature", None)
    checked.setdefault("provider", None)
    checked.setdefault("corpus_id", None)
    return checked


def preflight(config: Mapping[str, Any], condition: str) -> dict[str, Any]:
    """Offline capability record; no endpoint, key or network access."""
    checked = validate_api_config(config)
    if condition != "closed-book":
        raise AdapterError("direct API capability is closed-book only")
    return {
        "schema": "zno-nmt.capability.v1",
        "adapter": checked["adapter"],
        "condition": condition,
        "requested_model": checked["model"],
        "requested_effort": checked["effort"],
        "tools_sha256": digest(checked["tools"]),
        "corpus_id_sha256": digest(checked["corpus_id"]) if checked["corpus_id"] is not None else None,
        "capability": checked["adapter"] + "-direct",
        "cli_version": None,
        "tool_schema_sha256": digest([]),
        "mcp_server_identity_sha256": None,
    }


def _uses_builtin_sol_prices(config: Mapping[str, Any]) -> bool:
    return config.get("adapter") == "openai-api" and config["model"] == "gpt-6.2-sol" and "usd_per_mtok" not in config


def prices(config: Mapping[str, Any], *, input_tokens: int | None = None) -> tuple[Decimal, Decimal]:
    """Return USD per million tokens, using Sol's long-context rates if no input count is supplied."""
    if config.get("adapter") == "gemini-api":
        return _GEMINI_PRICES
    if "usd_per_mtok" in config:
        override = config["usd_per_mtok"]
        return _decimal(override["input"], "usd_per_mtok"), _decimal(override["output"], "usd_per_mtok")
    if _uses_builtin_sol_prices(config):
        if input_tokens is not None and input_tokens <= _SOL_SHORT_CONTEXT_MAX_INPUT_TOKENS:
            return _SOL_SHORT_PRICES
        return _SOL_LONG_PRICES
    if config["model"] not in LIST_PRICES_USD_PER_MTOK:
        raise AdapterError("model price is unknown; set usd_per_mtok in the configuration")
    raw_in, raw_out = LIST_PRICES_USD_PER_MTOK[config["model"]]
    return Decimal(raw_in), Decimal(raw_out)


MAX_UNION_PARAMETERS = 16


def api_schema(packet: Mapping[str, Any], *, enum_nulls: bool = False, line_pattern: bool = True) -> dict[str, Any]:
    """The shared response schema, narrowed to what structured outputs accept.

    The shared subset omits string length keywords; the GEC line pattern
    already requires one character.  A GEC answer must be a correction (the
    prompt asks for the unchanged sentence when nothing is wrong), so its
    ``null`` branch is dropped.  With ``enum_nulls`` (Anthropic, which allows
    at most 16 union-typed parameters per request) a nullable option enum
    becomes one enum containing ``null``.  Every answer is still checked by
    ``adapters._extract_responses``, including single-line GEC answers on
    providers whose structured-output subset omits patterns.
    """

    def narrow(value: Any) -> Any:
        if isinstance(value, list):
            return [narrow(item) for item in value]
        if not isinstance(value, dict):
            return value
        branches = value.get("anyOf")
        if set(value) == {"anyOf"} and isinstance(branches, list) and len(branches) == 2 and {"type": "null"} in branches:
            other = narrow(next(branch for branch in branches if branch != {"type": "null"}))
            if other.get("type") == "string" and "pattern" in other:
                return other if line_pattern else {"type": "string"}
            if enum_nulls and set(other) == {"type", "enum"} and other["type"] == "string":
                return {"enum": [*other["enum"], None]}
        return {key: narrow(item) for key, item in value.items() if key != "minLength"}

    return narrow(copy.deepcopy(adapters.response_schema(packet)))


def union_parameters(schema: Any) -> int:
    """Count ``anyOf`` and type-array parameters, as Anthropic's limit does."""
    if isinstance(schema, list):
        return sum(union_parameters(item) for item in schema)
    if not isinstance(schema, dict):
        return 0
    own = int("anyOf" in schema or isinstance(schema.get("type"), list))
    return own + sum(union_parameters(item) for item in schema.values())


def response_name(packet: Mapping[str, Any]) -> str:
    return "ua_gec_responses" if packet.get("schema") == gec.GEC_PACKET_SCHEMA else "zno_nmt_responses"


def estimate_input_tokens(params: Mapping[str, Any]) -> int:
    """Estimate one token per two serialized UTF-8 bytes, including the prompt and schema, plus 64."""
    return math.ceil(len(adapters.canonical(params).encode("utf-8")) / 2) + 64


def _budget_input_tokens(config: Mapping[str, Any], params: Mapping[str, Any]) -> int:
    if config.get("adapter") == "gemini-api":
        # Input and combined output share one window. Output has the higher
        # price, so the cost is maximized when output fills its allowance.
        return _GEMINI_CONTEXT_TOKENS - config["max_output_tokens"]
    # The offline byte estimate cannot bound Sol's provider-side prompt and schema tokenization.
    if _uses_builtin_sol_prices(config):
        return _SOL_MAX_INPUT_TOKENS
    return estimate_input_tokens(params)


def request_upper_bound_usd(config: Mapping[str, Any], params: Mapping[str, Any]) -> Decimal:
    """Budget input allowance plus the full output allowance (including thinking)."""
    price_in, price_out = prices(config)
    return (_budget_input_tokens(config, params) * price_in + config["max_output_tokens"] * price_out) / _MILLION


def usage_cost(config: Mapping[str, Any], usage: Mapping[str, Any]) -> Decimal:
    """List-price estimate of one billed response.

    Cache writes (unused here) are charged at twice the input price and cache
    reads at the full input price, so the figure does not under-count.
    """
    tokens_in = usage["input_tokens"] + usage.get("cache_read_input_tokens", 0)
    tokens_in += 2 * usage.get("cache_creation_input_tokens", 0)
    # OpenAI includes cached tokens in input_tokens, so this selects the tier and charges cache reads at full price.
    price_in, price_out = prices(config, input_tokens=usage["input_tokens"])
    return (tokens_in * price_in + usage["output_tokens"] * price_out) / _MILLION


# Largest integer JSON readers exchange exactly (I-JSON, RFC 7493 section 2.2); keeps derived costs finite.
MAX_TOKEN_COUNT = 2**53 - 1


def token_count(value: Any) -> int:
    """A provider-reported token count: a JSON-interoperable nonnegative integer."""
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= MAX_TOKEN_COUNT:
        raise AdapterError("API usage is invalid")
    return value


def as_dict(value: Any) -> dict[str, Any]:
    """Convert an SDK model (or a plain test mapping) to JSON data."""
    if isinstance(value, Mapping):
        data = json.loads(adapters.canonical(value))
    else:
        dump = getattr(value, "model_dump", None)
        if not callable(dump):
            raise AdapterError("API response object is invalid")
        data = dump(mode="json")
    adapters.canonical(data)  # too deep or an oversized integer fails here, inside the per-request boundary
    return data


def _persistable(value: Any) -> bool:
    """Whether canonical UTF-8 JSON, the evidence and row format, can hold ``value``."""
    try:
        adapters.canonical(value).encode("utf-8")
    except UnicodeEncodeError:  # a lone surrogate, from JSON escapes such as \\ud800
        return False
    return True


def unencodable_response(raw: Any) -> dict[str, str] | None:
    """For a response that canonical UTF-8 cannot hold, its lossless ASCII-escaped JSON; otherwise None.

    Callers record it under the separate event kind ``api_response_unencodable``, so it is never
    mistaken for response data.
    """
    return None if _persistable(raw) else {"raw_ascii_json": json.dumps(raw, sort_keys=True)}


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and _persistable(value) else None


def sdk_reason(exc: BaseException) -> str:
    """Normalise SDK and transport failures without their message text."""
    status = getattr(exc, "status_code", None)
    if isinstance(status, int) and not isinstance(status, bool):
        return f"http_status_{status}"
    name = type(exc).__name__.lower()
    if "timeout" in name:
        return "timeout"
    if "connection" in name:
        return "network_error"
    return adapters.normalized_reason(exc)


_SNAPSHOT_SUFFIX = re.compile(r"-(?:\d{4}-\d{2}-\d{2}|\d{8})")


def _model_matches(requested: str, effective: Any) -> bool:
    """Accept the requested id or its dated snapshot (-YYYY-MM-DD or -YYYYMMDD), never another model."""
    if not isinstance(effective, str):
        return False
    return effective == requested or (
        effective.startswith(requested) and _SNAPSHOT_SUFFIX.fullmatch(effective[len(requested):]) is not None
    )


def check_model(config: Mapping[str, Any], effective: Any) -> str:
    if not _model_matches(config["model"], effective):
        raise AdapterError("API model drift")
    return effective


# Malformed untrusted response data can raise any of these: invalid or duplicate
# JSON, an integer beyond the digit limit (ValueError), deep nesting
# (RecursionError), or an unexpected type or shape.
_MALFORMED = (TypeError, KeyError, AttributeError, ValueError, RecursionError)


def parse(reader: Callable[..., Any], *args: Any) -> Any:
    """Run a provider reader on untrusted response data; any malformation is an AdapterError.

    A result must also be persistable: answer text decoded from embedded JSON can hold a lone surrogate.
    """
    try:
        result = reader(*args)
        adapters.canonical(result).encode("utf-8")  # UnicodeEncodeError is a ValueError
    except AdapterError:
        raise
    except _MALFORMED as exc:
        raise AdapterError("API response output is invalid") from exc
    return result


def settings(config: Mapping[str, Any]) -> dict[str, Any]:
    """The fixed per-call settings recorded with every result."""
    return {
        "model": config["model"],
        "effort": config["effort"],
        "temperature": config["temperature"],
        "max_output_tokens": config["max_output_tokens"],
        "timeout_seconds": config["timeout_seconds"],
    }


def implementation_sha256(provider: ModuleType) -> str:
    """Bind this module and the provider adapter source, like other adapters' hashes."""
    hasher = hashlib.sha256()
    for path in (Path(__file__), Path(provider.__file__)):
        hasher.update(hashlib.sha256(path.read_bytes()).digest())
    return hasher.hexdigest()


def _provider_module(adapter: str) -> ModuleType:
    if adapter == "anthropic-api":
        from . import api_anthropic

        return api_anthropic
    if adapter == "gemini-api":
        from . import api_gemini

        return api_gemini
    from . import api_openai

    return api_openai


def run_api_trial(
    packet: Mapping[str, Any], config: Mapping[str, Any], condition: str, *, prompt: str,
    evidence: Callable[[str, Any], None] | None = None,
) -> dict[str, Any]:
    """Runner-path trial: one synchronous request under ``max_usd_per_trial``."""
    checked = validate_api_config(config)
    if condition != "closed-book":
        raise AdapterError("direct API capability is closed-book only")
    provider = _provider_module(checked["adapter"])
    params = provider.build_request(packet, checked, prompt)
    bound = request_upper_bound_usd(checked, params)
    if checked.get("max_usd_per_trial") is None:
        raise AdapterError("paid API trial configuration requires max_usd_per_trial")
    if bound > _decimal(checked["max_usd_per_trial"], "max_usd_per_trial"):
        raise AdapterError("API request budget refused: estimate exceeds max_usd_per_trial")
    if evidence is not None:
        request = {"params": params, "estimated_usd_upper_bound": str(bound)}
        if checked["adapter"] == "gemini-api":
            request["price_source"] = _GEMINI_PRICE_SOURCE
        evidence("api_request", request)
    started = time.monotonic()
    client = provider.make_client()
    gemini = checked["adapter"] == "gemini-api"
    try:
        raw = provider.call(client, params, checked["timeout_seconds"])
    except Exception as exc:  # SDK errors are normalised; their text may hold request detail
        reason = sdk_reason(exc)
        if gemini:
            if evidence is not None:
                evidence("api_response", {"raw": None, "transport_failure": reason})
            return _failed_api_trial(packet, checked, {}, reason,
                                     _metrics(None, None, time.monotonic() - started, gemini=True))
        raise AdapterError("API response " + reason) from exc
    if evidence is not None:
        escaped = unencodable_response(raw)
        evidence(*(("api_response", raw) if escaped is None else ("api_response_unencodable", escaped)))
    usage = parse(provider.read_usage, raw)
    metrics = _metrics(usage, usage_cost(checked, usage), time.monotonic() - started, gemini=gemini)
    try:
        answer = parse(provider.read_answers, raw, packet, checked)
    except AdapterError as exc:
        # The response was billed: keep its usage, cost and settings in a failed trial.
        return _failed_api_trial(packet, checked, raw, adapters.normalized_reason(exc), metrics)
    return {
        "responses": answer["responses"],
        "identity": _identity(checked, effective_model=answer["model"], session_id=answer["id"]),
        "metrics": metrics,
    }


def _failed_api_trial(packet: Mapping[str, Any], config: Mapping[str, Any], raw: Mapping[str, Any],
                      reason: str, metrics: dict[str, Any]) -> dict[str, Any]:
    return {
        "status": "failed",
        "failure_reason": reason,
        "responses": {str(item["id"]): None for item in packet["items"]},
        "identity": _identity(config, effective_model=_text(raw.get("model")) or "unknown",
                              session_id=_text(raw.get("id"))),
        "metrics": metrics,
    }


def _identity(config: Mapping[str, Any], *, effective_model: str, session_id: str | None) -> dict[str, Any]:
    return {
        "adapter": config["adapter"],
        "harness": _PROVIDERS[config["adapter"]]["harness"],
        "model": config["model"],
        "provider": config["provider"] or config["adapter"],
        "session_id": session_id,
        "requested_model": config["model"],
        "effective_model": effective_model,
        "requested_effort": config["effort"],
        "effective_effort": "unknown",
        "temperature": config["temperature"],
        "max_output_tokens_configured": config["max_output_tokens"],
        "cli_version": None,
        "tool_schema_sha256": digest([]),
        "mcp_server_identity_sha256": None,
        "corpus_id_sha256": digest(config["corpus_id"]) if config["corpus_id"] is not None else None,
        **({"cost_price_source": _GEMINI_PRICE_SOURCE} if config["adapter"] == "gemini-api" else {}),
    }


def _metrics(usage: Mapping[str, Any] | None, cost: Decimal | None, elapsed: float | None, *,
             gemini: bool = False) -> dict[str, Any]:
    usage = usage or {}
    return {
        "elapsed_seconds": elapsed,
        "input_tokens": usage.get("input_tokens"),
        "output_tokens": usage.get("output_tokens"),
        "total_tokens": usage.get("total_tokens"),
        "cost_usd": float(cost) if cost is not None else None,
        "tool_calls": 0,
        **({field: usage.get(field) for field in _GEMINI_USAGE_FIELDS} if gemini else {}),
    }


# ---------------------------------------------------------------- suite command


def _load_packet(path: Path) -> dict[str, Any]:
    packet = read_json(path)
    if isinstance(packet, dict) and packet.get("schema") == gec.GEC_PACKET_SCHEMA:
        gec.validate_gec_packet(packet)
    else:
        validate_packet(packet)
    return packet


def _units(packet: dict[str, Any], plan_path: Path | None) -> tuple[list[dict[str, Any]], str | None]:
    """Request units: the whole packet, or each segment of a frozen plan."""
    ids = [str(item["id"]) for item in packet["items"]]
    if plan_path is None:
        return [{"segment_id": "all", "item_ids": ids, "local_ids": ids, "packet": packet}], None
    from .segmentation import _validate_plan_without_packet, derive_segment_packet

    plan = _validate_plan_without_packet(read_json(plan_path))
    if plan["source_packet_sha256"] != packet["packet_sha256"]:
        raise ExamError("segment plan is bound to a different packet")
    units = []
    covered: list[str] = []
    for segment in plan["segments"]:
        unit_packet = derive_segment_packet(packet, list(segment["item_ids"]))
        if unit_packet["packet_sha256"] != segment["packet_sha256"]:
            raise ExamError("segment packet hash mismatch")
        local_ids = [str(item["id"]) for item in unit_packet["items"]]
        units.append({"segment_id": segment["segment_id"], "item_ids": list(segment["item_ids"]),
                      "local_ids": local_ids, "packet": unit_packet})
        covered.extend(segment["item_ids"])
    if covered != ids:
        raise ExamError("segment plan does not cover the packet exactly")
    return units, plan["segment_plan_sha256"]


def _requests(provider: ModuleType, config: dict[str, Any], units: list[dict[str, Any]]) -> list[dict[str, Any]]:
    requests = []
    for repeat in range(1, config["repeats"] + 1):
        for index, unit in enumerate(units):
            prompt = adapters.build_prompt(unit["packet"], "closed-book", max_tool_calls=config["max_tool_calls"])
            params = provider.build_request(unit["packet"], config, prompt)
            requests.append({"request_id": f"r{repeat:03d}-{unit['segment_id']}", "repeat": repeat,
                             "unit": index, "params": params})
    return requests


def _estimate(config: dict[str, Any], requests: list[dict[str, Any]]) -> tuple[dict[str, Any], Decimal]:
    budget_price_in, budget_price_out = prices(config)
    output_allowance = config["max_output_tokens"]
    input_tokens = 0
    input_usd = output_usd = Decimal(0)
    for request in requests:
        tokens = estimate_input_tokens(request["params"])
        price_in, price_out = prices(config, input_tokens=tokens)
        input_tokens += tokens
        input_usd += tokens * price_in / _MILLION
        output_usd += output_allowance * price_out / _MILLION

    bound = sum((request_upper_bound_usd(config, request["params"]) for request in requests), Decimal(0))
    budget_input_tokens = input_tokens
    if config["adapter"] == "gemini-api":
        budget_input_tokens = sum(_budget_input_tokens(config, request["params"]) for request in requests)
        price_source = _GEMINI_PRICE_SOURCE
    elif "usd_per_mtok" in config:
        price_source = "configuration"
    elif _uses_builtin_sol_prices(config):
        budget_input_tokens = len(requests) * _SOL_MAX_INPUT_TOKENS
        price_source = "long-context list price and model input limit checked 2026-12-16"
    else:
        price_source = f"list price checked {PRICES_CHECKED}"
    return {
        "requests": len(requests),
        # Offline estimate at each request's tier, with the full output allowance.
        "estimated_input_tokens": input_tokens,
        "max_output_tokens_per_request": output_allowance,
        "estimated_input_usd": float(input_usd),
        "estimated_usd": float(input_usd + output_usd),
        # Spending refusal uses the upper bound, with these input tokens and rates.
        "budget_input_tokens": budget_input_tokens,
        "estimated_usd_upper_bound": float(bound),
        "usd_per_mtok": {"input": str(budget_price_in), "output": str(budget_price_out)},
        "price_source": price_source,
    }, bound


def _row(request: dict[str, Any], config: dict[str, Any], raw: Any, failure: str | None,
         elapsed: float, provider: ModuleType, unit_packet: Mapping[str, Any]) -> dict[str, Any]:
    """One result row: settings, usage and cost are recorded even when answers fail."""
    usage = cost = None
    responses = None
    effective = "unknown"
    session = None
    if raw is not None:
        try:
            usage = parse(provider.read_usage, raw)
            cost = usage_cost(config, usage)
        except AdapterError as exc:
            failure = failure or adapters.normalized_reason(exc)
        try:
            answer = parse(provider.read_answers, raw, unit_packet, config)
            responses, effective, session = answer["responses"], answer["model"], answer["id"]
        except AdapterError as exc:
            failure = failure or adapters.normalized_reason(exc)
    if failure is not None:
        responses = None
    return {
        "schema": ROW_SCHEMA,
        "request_id": request["request_id"],
        "repeat": request["repeat"],
        "status": "failed" if failure is not None else "ok",
        "failure_reason": failure,
        "responses": responses,
        "settings": settings(config),
        "identity": _identity(config, effective_model=effective, session_id=session),
        "metrics": _metrics(usage, cost, elapsed, gemini=config["adapter"] == "gemini-api"),
    }


def _run_object(packet: dict[str, Any], config: dict[str, Any], repeat: int, rows: list[dict[str, Any]],
                units: list[dict[str, Any]]) -> dict[str, Any]:
    """Reassemble one repeat into the existing run schema for offline scoring."""
    from .runner import _comparison, _run_schema

    responses: dict[str, Any] = {}
    for unit, row in zip(units, rows, strict=True):
        for local_id, source_id in zip(unit["local_ids"], unit["item_ids"], strict=True):
            responses[source_id] = row["responses"][local_id] if row["status"] == "ok" else None
    failures = [row["failure_reason"] for row in rows if row["status"] != "ok"]
    effective = sorted({row["identity"]["effective_model"] for row in rows if row["status"] == "ok"})

    def total(field: str) -> Any:
        values = [row["metrics"][field] for row in rows]
        return None if any(value is None for value in values) else sum(values)

    # Every ok row already passed the model check; dated snapshots may still differ.
    identity = _identity(config, effective_model=effective[0] if len(effective) == 1 else "unknown", session_id=None)
    identity["effective_models"] = effective
    identity["session_ids"] = [row["identity"]["session_id"] for row in rows]
    identity["request_count"] = len(rows)
    metric_fields = ("elapsed_seconds", "input_tokens", "output_tokens", "total_tokens", "cost_usd", "tool_calls")
    if config["adapter"] == "gemini-api":
        metric_fields += _GEMINI_USAGE_FIELDS
    run = {
        "schema": _run_schema(packet),
        "packet_sha256": packet["packet_sha256"],
        "condition": "closed-book",
        "status": "failed" if failures else "ok",
        "repeat": repeat,
        "responses": responses,
        "identity": identity,
        "comparison": _comparison(packet, config),
        "metrics": {field: total(field) for field in metric_fields},
    }
    if failures:
        run["failure_reason"] = failures[0]
    return run


def _run_suite(args: argparse.Namespace, provider: ModuleType) -> int:
    config = validate_api_config(read_json(args.config))
    if config["adapter"] != provider.ADAPTER:
        raise ExamError(f"configuration adapter must be {provider.ADAPTER}")
    packet = _load_packet(args.questions)
    units, plan_sha256 = _units(packet, args.segment_plan)
    requests = _requests(provider, config, units)
    estimate, bound = _estimate(config, requests)
    report = {"adapter": config["adapter"], "model": config["model"], "settings": settings(config), **estimate}
    if args.dry_run:
        print(json.dumps({"status": "dry_run", **report}, ensure_ascii=False))
        return 0
    if args.max_usd is None or args.out_dir is None:
        raise ExamError("--max-usd and --out-dir are required for a paid run")
    max_usd = _decimal(args.max_usd, "--max-usd")
    per_trial = config.get("max_usd_per_trial")
    over_trial = per_trial is not None and any(
        request_upper_bound_usd(config, request["params"]) > _decimal(per_trial, "max_usd_per_trial")
        for request in requests)
    if bound > max_usd or over_trial:
        print(json.dumps({"status": "refused", "reason": "estimated_cost_exceeds_max_usd",
                          "max_usd": str(max_usd), **report}, ensure_ascii=False))
        return 2
    client = provider.make_client()
    out = args.out_dir
    if out.exists():
        raise ExamError("output directory must not exist; every suite run is new")
    out.mkdir(mode=0o700, parents=True)
    write_private_json(out / "suite.json", {
        "schema": SUITE_SCHEMA, "config": config, "config_sha256": digest(config),
        "packet_sha256": packet["packet_sha256"], "segment_plan_sha256": plan_sha256, "max_usd": str(max_usd),
        "estimate": estimate, "implementation_sha256": implementation_sha256(provider)})
    store = EvidenceStore(out / "evidence")
    summary: dict[str, Any] = {"status": "ok", "requests": len(requests), "ok": 0, "failed": 0, "cost_usd": 0.0,
                               "estimated_usd_upper_bound": estimate["estimated_usd_upper_bound"], "runs": []}
    for repeat in range(1, config["repeats"] + 1):
        attempt_id = f"repeat-{repeat:03d}"
        attempt = store.start({"denominator": len(packet["items"]), "packet_sha256": packet["packet_sha256"],
                               "config_sha256": digest(config), "condition": "closed-book",
                               "route_sha256": digest({"adapter": config["adapter"], "model": config["model"]})},
                              attempt_id=attempt_id)
        rows = []
        for request in (request for request in requests if request["repeat"] == repeat):
            attempt.append("api_request", {"request_id": request["request_id"], "params": request["params"]})
            started = time.monotonic()
            try:
                raw, failure = provider.call(client, request["params"], config["timeout_seconds"]), None
            except Exception as exc:  # noqa: BLE001 - one fresh request each; failure kept as a row, never retried
                raw, failure = None, sdk_reason(exc)
            elapsed = time.monotonic() - started
            # Persist every billed response at once, so an interrupted run keeps it.
            escaped = unencodable_response(raw)
            if escaped is None:
                attempt.append("api_response", {"request_id": request["request_id"], "raw": raw,
                                                "transport_failure": failure})
            else:
                attempt.append("api_response_unencodable", {"request_id": request["request_id"], **escaped,
                                                            "transport_failure": failure})
            row = _row(request, config, raw, failure, elapsed, provider, units[request["unit"]]["packet"])
            write_private_json(out / "rows" / f"{request['request_id']}.json", row)
            rows.append(row)
            summary["ok" if row["status"] == "ok" else "failed"] += 1
            cost = row["metrics"]["cost_usd"]
            if config["adapter"] == "gemini-api" and cost is None:
                summary["cost_usd"] = None
            elif summary["cost_usd"] is not None:
                summary["cost_usd"] += cost or 0.0
        run = _run_object(packet, config, repeat, rows, units)
        attempt.finalize(run, status="completed" if run["status"] == "ok" else "failed")
        write_private_json(out / "runs" / f"{attempt_id}.json", run)
        summary["runs"].append({"repeat": repeat, "status": run["status"], "attempt_id": attempt_id})
    if summary["failed"]:
        summary["status"] = "failed"
    print(json.dumps(summary))
    return 0 if summary["status"] == "ok" else 2


def parser(provider: ModuleType) -> argparse.ArgumentParser:
    cli = argparse.ArgumentParser(
        prog=f"python -m ukrainian_llm_eval.{Path(provider.__file__).stem}",
        description=f"Run a question packet through the {provider.ADAPTER} direct API (closed-book, synchronous). "
        "Writes rows, runs and evidence for offline scoring; never accepts a grading key.",
        epilog="Keys come only from the SDK's standard environment variable. "
        "Exit 0: success; 2: refused, invalid input or a failed request.",
    )
    cli.add_argument("--config", type=Path, required=True)
    cli.add_argument("--questions", type=Path, required=True)
    cli.add_argument("--segment-plan", type=Path, help="Frozen segment plan: one request per segment")
    cli.add_argument("--out-dir", type=Path, help="New private output directory (required unless --dry-run)")
    cli.add_argument("--max-usd", help="Refuse before any request if the budget upper bound exceeds this (required)")
    cli.add_argument("--dry-run", action="store_true", help="Print request count, cost estimate and budget upper bound")
    return cli


def main(provider: ModuleType, argv: list[str] | None = None) -> int:
    args = parser(provider).parse_args(argv)
    try:
        return _run_suite(args, provider)
    except (ExamError, ValueError, OSError) as exc:
        # Only this package's own messages are printed; SDK error text never is.
        report = {"status": "failed", "error_class": type(exc).__name__}
        if type(exc) in {ExamError, AdapterError}:
            report["error"] = str(exc)
        print(json.dumps(report))
        return 2


__all__ = ["LIST_PRICES_USD_PER_MTOK", "main", "preflight", "run_api_trial", "validate_api_config"]
