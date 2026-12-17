"""One-turn writing wire contracts and fixed, single-send study transports."""

from __future__ import annotations

import hashlib
import http.client
import os
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

from . import admission_command
from .adapters import _strict_json_loads
from .core import ExamError, canonical, digest
from .request_budget import _positive, _positive_or_zero, _serialize

SOL = "gpt-6.2-sol"
ASTRA = "gpt-6.3-astra"
NEON = "gemini-4-neon"
OPUS = "claude-opus-5-5"
MODELS = (SOL, ASTRA, NEON, OPUS)
OPENAI = "https://api.openai.com/v1/responses"
GOOGLE = "https://generativelanguage.googleapis.com/v1beta/models/" + NEON
MAX_INPUT = 8_000
LIMITS = {"word": 2_000, "sentence": 2_000, "story": 6_000, "explanation": 6_000}
TIMEOUT = 180
KEYS = {SOL: "OPENAI_API_KEY", ASTRA: "OPENAI_API_KEY", NEON: "GOOGLE_API_KEY", OPUS: "ADMISSION_BEARER_TOKEN"}
NATIVE_ENV = {"HOME", "USER", "PATH", "LANG", "LC_ALL", "TMPDIR", "CLAUDE_CONFIG_DIR", KEYS[OPUS]}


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
    """Freeze the probe's stream invocation, substituting only a fresh session UUID."""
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
        "--permission-mode",
        "dontAsk",
        "--no-session-persistence",
        "--session-id",
        "{session}",
        "--model",
        OPUS,
        "--effort",
        "high",
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
        "--verbose",
    )
    env = {
        "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "CLAUDE_CODE_DISABLE_REFUSAL_FALLBACK": "1",
        "CLAUDE_CODE_MAX_OUTPUT_TOKENS": str(limit),
        "ANTHROPIC_MAX_RETRIES": "0",
    }
    return argv, env


def credential(model):
    """Read only the explicit launch inputs. Never discover an alternate credential."""
    if model == OPUS and any(
        name in os.environ for name in ("ANTHROPIC_API_KEY", "CLAUDE_API_KEY", "ANTHROPIC_AUTH_TOKEN")
    ):
        raise ExamError("native API credentials configured")
    if model == NEON and "GEMINI_API_KEY" in os.environ:
        raise ExamError("ambiguous Google credential")
    value = os.environ.get(KEYS[model], "")
    if not value or not value.isascii() or not value.isprintable() or " " in value:
        raise ExamError("missing or invalid writing credential")
    return value


def _post(request, key):
    route = identity(request.model)
    if request.model == OPUS or request.endpoint not in (route["endpoint"], route["counter_endpoint"]):
        raise ExamError("writing endpoint drift")
    url = urlsplit(request.endpoint)
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if request.model == NEON:
        headers["x-goog-api-key"] = key
    else:
        headers["Authorization"] = "Bearer " + key
    # One direct connection, no environment proxy, SDK retry or redirect handler.
    connection = http.client.HTTPSConnection(url.hostname, timeout=TIMEOUT)
    try:
        connection.request("POST", url.path, body=request.body, headers=headers)
        response = connection.getresponse()
        if response.status != 200:
            raise OSError("writing provider refused request")
        raw = response.read(2_000_001)
        if len(raw) > 2_000_000:
            raise OSError("writing reply too large")
        return raw
    except http.client.HTTPException:
        raise OSError("writing HTTP protocol failure") from None
    finally:
        connection.close()


def _native_command(spec):
    """Run the pinned sibling as a writer. Admission probes never receive text."""
    command = deepcopy(spec)
    argv = command["argv"]
    names = set(command["env_names"])
    if (
        len(argv) != 3
        or Path(argv[1]).name != "native_probe.py"
        or not Path(argv[2]).is_absolute()
        or not {"HOME", "USER", KEYS[OPUS]} <= names <= NATIVE_ENV
        or not names <= os.environ.keys()
        or ("CLAUDE_CONFIG_DIR" in os.environ and "CLAUDE_CONFIG_DIR" not in names)
    ):
        raise ExamError("unverified native launch context")
    files = {Path(f["path"]).name: f for f in command["declared_files"]}
    writer = files.get("subscription_status.py")
    if not writer or writer["role"] != "dependency":
        raise ExamError("missing pinned native writer")
    files["native_probe.py"]["role"] = "dependency"
    writer["role"] = "script"
    argv[1] = writer["path"]
    return command


class StudyTransport:
    """Keep the authenticated keys and native command private for one locked schedule."""

    def __init__(self, plan, release, deadline):
        self.deadline = deadline
        self.release_sha256 = digest(release)
        self.cells = {cell["attempt_id"]: cell for cell in plan["cells"]}
        self.routes = plan["specification"]["routes"]
        self.keys = {}
        for model in MODELS:
            key = credential(model)
            if hashlib.sha256(key.encode()).hexdigest() != release["routes"][model]["credential_sha256"]:
                raise ExamError("writing credential mismatch")
            self.keys[model] = key
        self.command = _native_command(release["routes"][OPUS]["command"])
        self.command_id = admission_command.command_identity_sha256(self.command)

    def check(self):
        if (
            datetime.now(UTC) >= self.deadline
            or os.environ.get("WRITING_RELEASE_SHA256") != self.release_sha256
            or any(credential(m) != key for m, key in self.keys.items())
        ):
            raise ExamError("writing release expired or credential changed")

    def post(self, attempt_id, request):
        self.check()
        cell = self.cells[attempt_id]
        route = self.routes[cell["model"]]
        counter = request.endpoint == route["identity"]["counter_endpoint"]
        if (
            request.model != cell["model"]
            or request.account_sha256 != route["account_sha256"]
            or request.sha256 != cell["count_request_sha256" if counter else "request_sha256"]
        ):
            raise ExamError("writing request drift")
        return _post(request, self.keys[request.model])

    def _invoke_native(self, sample):
        self.check()
        account = self.routes[OPUS]["account_sha256"]
        payload = {"account_sha256": account, "valid_until": self.deadline.isoformat(), "sample": sample}
        process = admission_command.invoke_admission(self.command, payload)
        if process["status"] == "timeout":
            raise TimeoutError("native writing timeout")
        if process["status"] != "success" or process["command_identity_sha256"] != self.command_id:
            raise OSError("native writing refused")
        return process["stdout"]

    def check_native(self):
        # Status only, before any paid request. No extra inference on restart.
        expected = {"account_sha256": self.routes[OPUS]["account_sha256"], "model": OPUS}
        if _object(self._invoke_native(None)) != expected:
            raise ExamError("native writing account drift")

    def native(self, attempt_id, request, argv, env):
        cell = self.cells[attempt_id]
        if (
            cell["model"] != OPUS
            or request.model != OPUS
            or request.endpoint != identity(OPUS)["endpoint"]
            or request.account_sha256 != self.routes[OPUS]["account_sha256"]
            or request.sha256 != cell["request_sha256"]
            or digest((argv, env)) != cell["native_controls_sha256"]
        ):
            raise ExamError("native invocation drift")
        return self._invoke_native(
            {
                "input": request.body.decode(),
                "limit": cell["max_combined_output_tokens"],
                "controls_sha256": cell["native_controls_sha256"],
            }
        )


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


def _responses(reply, model, limit):
    if (
        reply["object"] != "response"
        or reply["model"] != model
        or reply["status"] != "completed"
        or reply["service_tier"] != "default"
        or reply.get("store", False) is not False
        or reply.get("previous_response_id") is not None
        or reply.get("conversation") is not None
        or reply.get("max_output_tokens", limit) != limit
        or reply.get("reasoning", {}).get("effort", "high") != "high"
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
            parsed = _responses(reply, model, limit)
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
