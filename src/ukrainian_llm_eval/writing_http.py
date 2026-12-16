"""One-turn writing wire contracts. No SDK defaults, environment lookups or retries."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass

from .adapters import _strict_json_loads
from .core import ExamError, canonical
from .request_budget import _positive, _positive_or_zero, _serialize

SOL = "gpt-6.2-sol"
ASTRA = "gpt-6.3-astra"
NEON = "gemini-4-neon"
OPUS = "claude-opus-5-5"
MODELS = (SOL, ASTRA, NEON, OPUS)
OPENAI = "https://api.openai.com/v1/responses"
GOOGLE = "https://generativelanguage.googleapis.com/v1beta/models/" + NEON
MAX_INPUT = 8_000
LIMITS = {"word": 2_000, "sentence": 2_000, "story": 6_000}


def identity(model):
    """Fixed routes. The two Responses models share the same billing account."""
    if model in (SOL, ASTRA):
        account, generation, counter = "codex-b", OPENAI, OPENAI + "/input_tokens"
    elif model == NEON:
        account, generation, counter = "google-developer-a", GOOGLE + ":generateContent", GOOGLE + ":countTokens"
    elif model == OPUS:
        account, generation, counter = "claude-b", "native-claude", None
    else:
        raise ExamError("unsupported writing model")
    return {
        "model": model,
        "account": account,
        "endpoint": generation,
        "counter_endpoint": counter,
        "effort": "high",
        "tools": [],
        "retries": 0,
        "turns": 1,
    }


@dataclass(frozen=True)
class Request:
    model: str
    account_sha256: str
    endpoint: str
    body: bytes

    @property
    def sha256(self):
        return hashlib.sha256(self.body).hexdigest()


def requests_for(model, account_sha256, text, limit):
    """Derive both wire requests from the same complete plain-text input."""
    route = identity(model)
    if limit not in LIMITS.values() or type(limit) is not int:
        raise ExamError("unsupported writing output limit")
    if model == OPUS:
        return None, Request(model, account_sha256, route["endpoint"], text.encode("utf-8"))
    if model == NEON:
        generation = {
            "contents": [{"role": "user", "parts": [{"text": text}]}],
            "generationConfig": {"maxOutputTokens": limit, "thinkingConfig": {"thinkingLevel": "HIGH"}},
        }
        # The path-bound model is a required field in the nested REST request.
        count = {"generateContentRequest": {"model": "models/" + model, **generation}}
    else:
        # input_tokens accepts the input-affecting fields, not max_output_tokens,
        # service_tier or store. The generation digest binds those as well.
        count = {"model": model, "input": text, "reasoning": {"effort": route["effort"]}}
        generation = {**count, "service_tier": "default", "store": False, "max_output_tokens": limit}
    return (
        Request(model, account_sha256, route["counter_endpoint"], _serialize(count)),
        Request(model, account_sha256, route["endpoint"], _serialize(generation)),
    )


def native_controls(limit):
    """Explicit allowlist for the synthetic subprocess. No inherited environment."""
    argv = (
        "-p",
        "--restricted",
        "--max-turns",
        "1",
        "--tools",
        "",
        "--disable-slash-commands",
        "--strict-mcp-config",
        "--mcp-config",
        '{"mcpServers":{}}',
        "--setting-sources",
        "",
        "--settings",
        canonical(
            {
                "disableAllHooks": True,
                "claudeMdExcludes": ["**"],
                "switchModelsOnFlag": False,
                "availableModels": [OPUS],
            }
        ),
        "--no-session-persistence",
        "--model",
        OPUS,
        "--effort",
        "high",
        "--output-format",
        "json",
    )
    env = {
        "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "CLAUDE_CODE_DISABLE_REFUSAL_FALLBACK": "1",
        "CLAUDE_CODE_MAX_OUTPUT_TOKENS": str(limit),
        "ANTHROPIC_MAX_RETRIES": "0",
    }
    return argv, env


def _object(raw):
    value = _strict_json_loads(raw.decode("utf-8"))
    if not isinstance(value, dict) or value.get("error") is not None:
        raise ExamError("invalid writing reply")
    return value


def input_count(model, raw):
    reply = _object(raw)
    if reply.get("model", model) != model:
        raise ExamError("count model drift")
    if model in (SOL, ASTRA) and reply.get("object") == "response.input_tokens":
        return _positive(reply.get("input_tokens"), "native input count")
    if model == NEON:
        return _positive(reply.get("totalTokens"), "native input count")
    raise ExamError("no exact writing counter")


def _responses(reply, model):
    if (
        reply["object"] != "response"
        or reply["model"] != model
        or reply["status"] != "completed"
        or reply["service_tier"] != "default"
        or reply.get("tools")
    ):
        raise ExamError("Responses identity, service tier or completion mismatch")
    texts = []
    for item in reply["output"]:
        if item["type"] == "reasoning":
            continue
        if item["type"] != "message" or item["role"] != "assistant":
            raise ExamError("unexpected Responses output")
        for part in item["content"]:
            if part["type"] != "output_text":
                raise ExamError("expected plain Responses text")
            texts.append(part["text"])
    usage = reply["usage"]
    combined = _positive(usage["output_tokens"], "combined output")
    thoughts = _positive_or_zero(usage["output_tokens_details"]["reasoning_tokens"], "reasoning")
    if thoughts >= combined:
        raise ExamError("inconsistent Responses reasoning usage")
    return "".join(texts), usage["input_tokens"], combined, usage["total_tokens"]


def _gemini(reply):
    if reply["modelVersion"] != NEON or len(reply["candidates"]) != 1:
        raise ExamError("Gemini identity or candidate mismatch")
    candidate = reply["candidates"][0]
    if candidate["finishReason"] != "STOP" or candidate["content"]["role"] != "model":
        raise ExamError("incomplete Gemini candidate")
    texts = []
    for part in candidate["content"]["parts"]:
        if set(part) - {"text", "thought", "thoughtSignature"} or "text" not in part:
            raise ExamError("expected plain Gemini text")
        if not part.get("thought"):
            texts.append(part["text"])
    usage = reply["usageMetadata"]
    combined = _positive(usage["candidatesTokenCount"], "visible output") + _positive_or_zero(
        usage["thoughtsTokenCount"], "thoughts"
    )
    return "".join(texts), usage["promptTokenCount"], combined, usage["totalTokenCount"]


def _native(reply):
    if (
        reply["type"] != "result"
        or reply["subtype"] != "success"
        or reply["is_error"] is not False
        or _positive(reply["num_turns"], "turns") != 1
        or set(reply["modelUsage"]) != {OPUS}
    ):
        raise ExamError("native subscription identity or turn mismatch")
    usage = reply["usage"]
    inputs = sum(
        _positive_or_zero(usage[key], key)
        for key in (
            "input_tokens",
            "cache_read_input_tokens",
            "cache_creation_input_tokens",
        )
    )
    combined = _positive(usage["output_tokens"], "native output")
    if _positive(reply["modelUsage"][OPUS]["outputTokens"], "per-model output") != combined or any(
        usage.get("server_tool_use", {}).values()
    ):
        raise ExamError("native output usage mismatch or tool use")
    return reply["result"], inputs, combined, inputs + combined


def answer(model, raw, counted, limit):
    """Validate identities and token arithmetic before accepting any text."""
    try:
        reply = _object(raw)
        if model == NEON:
            parsed = _gemini(reply)
        elif model == OPUS:
            parsed = _native(reply)
        elif model in (SOL, ASTRA):
            parsed = _responses(reply, model)
        else:
            raise ExamError("unsupported writing model")
        text, inputs, combined, total = parsed
        if not isinstance(text, str) or not text.strip():
            raise ExamError("empty writing answer")
        text.encode("utf-8")
        if _positive(total, "total") != _positive(inputs, "input") + combined or combined > limit:
            raise ExamError("inconsistent or excessive usage")
        if model != OPUS and (inputs != counted or inputs > MAX_INPUT):
            raise ExamError("count and generation usage differ")
        return {
            "text": text,
            "input_tokens": inputs,
            "combined_output_tokens": combined,
            "model": model,
            "effective_effort": "unknown",
        }
    except (AttributeError, IndexError, KeyError, TypeError) as exc:
        raise ExamError("incomplete writing response or usage") from exc
