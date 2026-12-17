"""Authenticated Claude and Antigravity status, without refresh or onboarding."""
import math
import os
import sys
import uuid
from pathlib import Path

import native_agy_status
import probe_common
from probe_common import (
    MAX_BYTES,
    Process,
    available_percent,
    canonical,
    child_env,
    digest,
    fail,
    native_json,
    parse,
    provider_json,
    provider_pace_after_admission,
    text,
    timestamp,
    utcnow,
    verified_runtime,
)

CLAUDE = "https://api.anthropic.com/api/oauth/"
USERINFO = "https://openidconnect.googleapis.com/v1/userinfo"
OPUS = "claude-opus-5-5"
OPUS_PROBE_OUTPUT_TOKENS = 64

# Max-subscription Claude Code model ids → provider family quota display_name.
# Never map these to Anthropic API keys; admission is subscription-native only.
CLAUDE_SUBSCRIPTION_MODELS = {
    "claude-fable-5-1": "Fable",
    "claude-sonnet-5": "Sonnet",
    "claude-opus-5": "Opus",
    OPUS: "Opus",
}


def bearer():
    value = os.environ.get("ADMISSION_BEARER_TOKEN")
    if not value:
        fail("auth_missing")
    return text(value)


def status_read(stage, url, token, diagnostics, **kwargs):
    if diagnostics is not None:
        diagnostics.append({"stage": stage, "state": "started"})
    result = provider_json(url, token, **kwargs)
    if diagnostics is not None:
        diagnostics.append({"stage": stage, "state": "completed"})
    return result


def _claude_env(config):
    if any(key in os.environ for key in ("ANTHROPIC_API_KEY", "CLAUDE_API_KEY", "ANTHROPIC_AUTH_TOKEN")):
        fail("api_credentials_configured")
    if config.get("model") != OPUS:
        return child_env()
    # Both invocations must use the same selected native login. Never pass
    # the status bearer or let an ambient provider override select a route.
    env = {k: v for k, v in os.environ.items()
           if k in {"HOME", "USER", "PATH", "LANG", "LC_ALL", "TMPDIR", "CLAUDE_CONFIG_DIR"}}
    env.update(CLAUDE_CODE_DISABLE_AUTO_MEMORY="1", CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1",
               CLAUDE_CODE_DISABLE_REFUSAL_FALLBACK="1", CLAUDE_CODE_MAX_OUTPUT_TOKENS=str(OPUS_PROBE_OUTPUT_TOKENS),
               ANTHROPIC_MAX_RETRIES="0")
    return env


def collect_claude(config, diagnostics=None):
    return _claude_status(config, _claude_env(config), diagnostics)


def _claude_status(config, env, diagnostics=None):
    token = bearer()
    auth = native_json([config["binary"], "auth", "status", "--json"], env)
    if config.get("model") == OPUS and (
        not isinstance(auth, dict) or auth.get("apiProvider") != "firstParty" or "apiKeySource" in auth
    ):
        fail("subscription_auth_required")
    profile = status_read("profile", CLAUDE + "profile", token, diagnostics)
    usage = status_read("usage", CLAUDE + "usage", token, diagnostics, headers={"anthropic-beta": "oauth-2025-04-20"})
    # Steady cadence across separate admission processes; avoid OAuth bursts.
    provider_pace_after_admission()
    return auth, profile, usage, utcnow()


def _verified_login(config):
    env = _claude_env(config)
    auth, profile, usage, observed = _claude_status(config, env)
    identity = normalize_claude(auth, profile, usage, config["model"])
    if config["model"] == OPUS:
        entitlement = config.get("entitlement", {})
        if (identity != entitlement.get("account_sha256") or entitlement.get("zero_incremental") is not True
                or entitlement.get("billing_kind") != "verified_subscription"
                or entitlement.get("verification") != "live_subscription"):
            fail("entitlement_state_mismatch")
    return auth, env, {"account_sha256": identity, "status_observed_at": observed}


def verify_claude(config):
    auth, env, observation = _verified_login(config)
    if config["model"] == OPUS:
        observation["preflight_input_tokens"] = _probe_opus(config, auth, env)
    return observation


def normalize_claude(auth, profile, usage, model):
    """Validate subscription and applicable quota only, never model execution."""
    if not all(isinstance(value, dict) for value in (auth, profile, usage)):
        fail("subscription_unknown")
    if auth.get("loggedIn") is not True or auth.get("authMethod") != "claude.ai":
        fail("subscription_auth_required")
    if auth.get("subscriptionType") != "max":
        fail("subscription_unknown")
    account = profile.get("account") or {}
    organization = profile.get("organization") or {}
    if not isinstance(account, dict) or not isinstance(organization, dict):
        fail("subscription_unknown")
    if (organization.get("subscription_status") != "active"
            or organization.get("billing_type") != "stripe_subscription"
            or organization.get("rate_limit_tier") != "default_claude_max_5x"):
        fail("subscription_unknown")
    family_name = CLAUDE_SUBSCRIPTION_MODELS.get(model)
    if family_name is None:
        fail("model_quota_unknown")
    account_id = text(account.get("uuid"))
    org_id = text(organization.get("uuid"))
    if model == OPUS:
        for value in (account_id, org_id):
            try:
                identifier = uuid.UUID(value)
            except ValueError:
                fail("subscription_identity_mismatch")
            if not identifier.int or str(identifier) != value.lower():
                fail("subscription_identity_mismatch")
    # Exact same-account correlation, never a token digest or guessed identity.
    if auth.get("orgId") != org_id or auth.get("email") != account.get("email"):
        fail("subscription_identity_mismatch")
    text(account.get("email"))
    extra_usage = usage.get("extra_usage")
    if not isinstance(extra_usage, dict) or extra_usage.get("is_enabled") is not False:
        fail("paid_fallback_unknown")
    windows = [usage.get("five_hour"), usage.get("seven_day")]
    if not all(isinstance(window, dict) for window in windows):
        fail("quota_unknown")
    for window in windows:
        available_percent(window.get("utilization"))
    # Provider scope display_name denotes a family allowance when present.
    # Fable has an explicit Max family pool and must appear. Sonnet/Opus share
    # the non-Fable Max capacity: if a matching family window is advertised,
    # enforce it; if absent, globals already checked above are sufficient.
    # Other known Max families may appear and must be excluded. Unknown
    # families/surfaces still fail closed.
    limits = usage.get("limits")
    if not isinstance(limits, list) or not limits:
        fail("model_quota_unknown")
    known_families = set(CLAUDE_SUBSCRIPTION_MODELS.values())
    known_ids = set(CLAUDE_SUBSCRIPTION_MODELS)
    # Fable is the only Max family that always requires its own scoped window.
    require_family = family_name == "Fable"
    family_found = False
    for limit in limits:
        if not isinstance(limit, dict):
            fail("model_quota_unknown")
        scope = limit.get("scope")
        if scope is None or scope == {}:
            available_percent(limit.get("percent"))
            continue
        if not isinstance(scope, dict) or set(scope) - {"model", "surface"}:
            fail("model_quota_unknown")
        scoped_model = scope.get("model")
        if scope.get("surface") is not None or not isinstance(scoped_model, dict):
            fail("model_quota_unknown")
        if "id" not in scoped_model or set(scoped_model) - {"id", "display_name"}:
            fail("model_quota_unknown")
        scoped_id = scoped_model.get("id")
        name = scoped_model.get("display_name")
        if scoped_id == model:
            if name not in (None, family_name):
                fail("model_quota_unknown")
            family_found = True
            available_percent(limit.get("percent"))
            continue
        if scoped_id is None and name == family_name:
            family_found = True
            # is_active is a UI flag, not an exemption from a quota window.
            available_percent(limit.get("percent"))
            continue
        if name in known_families and name != family_name:
            continue
        if scoped_id in known_ids and scoped_id != model:
            expected = CLAUDE_SUBSCRIPTION_MODELS[scoped_id]
            if name not in (None, expected):
                fail("model_quota_unknown")
            continue
        fail("model_quota_unknown")
    if require_family and not family_found:
        fail("model_quota_unknown")
    return digest({"provider": "anthropic-claude", "account_id": account_id, "organization_id": org_id})


def _events(process):
    """Keep the same bounded stdout reader across initialization and inference."""
    buffer = b""
    for chunk in process.chunks():
        buffer += chunk
        while b"\n" in buffer:
            line, buffer = buffer.split(b"\n", 1)
            if not line.strip():
                continue
            event = parse(line)
            if (not isinstance(event, dict) or event.get("error") is not None
                    or event.get("apiProvider", "firstParty") != "firstParty"):
                fail("native_protocol_failed")
            yield event
    if buffer.strip():
        fail("native_protocol_failed")


def _check_login(event, request_id, auth):
    response = event.get("response")
    if (event.get("type") != "control_response" or not isinstance(response, dict)
            or response.get("subtype") != "success" or response.get("request_id") != request_id
            or response.get("error") is not None or not isinstance(response.get("response"), dict)):
        fail("native_protocol_failed")
    account = response["response"].get("account")
    if not isinstance(account, dict) or account.get("email") != auth["email"]:
        fail("subscription_identity_mismatch")
    # AccountInfo.organization is optional. A display name cannot bind the
    # org UUID checked against the OAuth profile, even if it matches orgName.
    if account.get("organization") != auth["orgId"]:
        fail("native_organization_uuid_unverified")
    if (account.get("apiProvider") != "firstParty" or "apiKeySource" in account
            or "tokenSource" in account or account.get("subscriptionType") not in ("max", "Claude Max")):
        fail("subscription_auth_required")


def _check_result(event, limit):
    models = event.get("modelUsage")
    if (event.get("subtype") != "success" or event.get("is_error") is not False
            or not isinstance(event.get("result"), str) or not event["result"].strip()
            or type(event.get("num_turns")) is not int or event["num_turns"] != 1
            or not isinstance(models, dict) or set(models) != {OPUS}):
        fail("model_identity_unverified")
    row = models[OPUS]
    if (not isinstance(row, dict) or row.get("canonicalModel", OPUS) != OPUS
            or row.get("provider", "firstParty") != "firstParty"):
        fail("model_identity_unverified")
    usage = event.get("usage")
    if not isinstance(usage, dict):
        fail("native_protocol_failed")
    output = usage.get("output_tokens")
    tools = usage.get("server_tool_use", {})
    if (type(output) is not int or not 0 < output <= limit
            or type(row.get("outputTokens")) is not int or row["outputTokens"] != output
            or not isinstance(tools, dict) or any(tools.values()) or row.get("webSearchRequests", 0) != 0):
        fail("native_protocol_failed")


def _check_model(events, session, limit=OPUS_PROBE_OUTPUT_TOKENS):
    initialized = assistant = False
    terminal = None
    for event in events:
        if terminal or event.get("session_id") != session or event.get("model", OPUS) != OPUS:
            fail("native_protocol_failed")
        kind = event.get("type")
        if kind == "rate_limit_event":
            info = event.get("rate_limit_info")
            if (not isinstance(info, dict) or info.get("isUsingOverage", False) is not False
                    or info.get("status") not in ("allowed", "allowed_warning")):
                fail("paid_fallback_unknown")
            continue
        if not initialized:
            if (kind != "system" or event.get("subtype") != "init" or event.get("model") != OPUS
                    or event.get("apiKeySource") not in ("none", "oauth")
                    or event.get("tools") != [] or event.get("mcp_servers") != []):
                fail("native_protocol_failed")
            initialized = True
        elif kind == "assistant":
            message = event.get("message")
            if ("parent_tool_use_id" not in event or event["parent_tool_use_id"] is not None
                    or not isinstance(message, dict)
                    or message.get("model") != OPUS or message.get("role") != "assistant"):
                fail("model_identity_unverified")
            blocks = message.get("content")
            if not isinstance(blocks, list) or not blocks or any(
                not isinstance(block, dict) or block.get("type") not in ("text", "thinking", "redacted_thinking")
                for block in blocks
            ):
                fail("native_protocol_failed")
            assistant |= any(block["type"] == "text" and isinstance(block.get("text"), str)
                             and bool(block["text"].strip()) for block in blocks)
        elif kind == "result" and assistant:
            _check_result(event, limit)
            terminal = event
        else:
            fail("native_protocol_failed")
    if not terminal:
        fail("model_identity_unverified")
    return terminal


def _probe_opus(config, auth, env):
    """One fresh, tool-free turn. Never take model evidence from a saved receipt."""
    terminal = _opus_turn(config, auth, env, "Reply only OK.", OPUS_PROBE_OUTPUT_TOKENS)
    return sum(probe_common.integer(terminal["usage"].get(key)) for key in (
        "input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))


def _opus_turn(config, auth, env, prompt, limit, *, controls_sha256=None, deadline=None):
    if config.get("effort") not in ("low", "medium", "high"):
        fail("unsupported_effort")
    settings = {"disableAllHooks": True, "claudeMdExcludes": ["**"],
                "switchModelsOnFlag": False, "availableModels": [OPUS]}
    argv = [config["binary"], "-p", "--restricted", "--max-turns", "1", "--tools", "",
            "--disable-slash-commands", "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
            "--setting-sources", "", "--settings", canonical(settings).decode(), "--permission-mode", "dontAsk",
            "--no-session-persistence", "--session-id", "{session}", "--model", OPUS, "--effort", config["effort"],
            "--input-format", "stream-json", "--output-format", "stream-json", "--verbose"]
    env["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] = str(limit)
    if controls_sha256 is not None:
        controls = {k: v for k, v in env.items() if k.startswith(("CLAUDE_CODE_", "ANTHROPIC_"))}
        if digest([argv[1:], controls]) != controls_sha256:
            fail("native_control_mismatch")
    session = str(uuid.uuid4())
    argv[argv.index("{session}")] = session
    process = Process(argv, env=env, timeout=30 if deadline is None else 180)
    try:
        events = _events(process)
        request_id = str(uuid.uuid4())
        process.send({"type": "control_request", "request_id": request_id, "request": {"subtype": "initialize"}})
        _check_login(next(events, {}), request_id, auth)
        if deadline is not None and timestamp(utcnow()) >= deadline:
            fail("release_expired")
        process.send({"type": "user", "session_id": session, "parent_tool_use_id": None,
                      "message": {"role": "user", "content": prompt}})
        process.process.stdin.close()
        terminal = _check_model(events, session, limit)
        if process.process.wait(timeout=1):
            fail("native_status_failed")
        return terminal
    finally:
        process.close()


def collect_agy(config, diagnostics=None, *, requested_at=None):
    token = bearer()
    return native_agy_status.collect(config, token,
        lambda selected: status_read("identity", USERINFO, selected, diagnostics),
        requested_at or utcnow(), diagnostics)


AGY_MODELS = {
    "low": ("gemini-3.8-flash-low", "MODEL_PLACEHOLDER_M320", "Gemini 3.8 Flash (Low)"),
    "medium": ("gemini-3.8-flash-medium", "MODEL_PLACEHOLDER_M319", "Gemini 3.8 Flash (Medium)"),
    "high": ("gemini-3.8-flash-high", "MODEL_PLACEHOLDER_M318", "Gemini 3.8 Flash (High)"),
}


def remaining_fraction(value):
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not math.isfinite(value) or not 0 < value <= 1):
        fail("model_quota_unknown")


def normalize_agy(identity, status, quota, model, effort):
    if not all(isinstance(value, dict) for value in (identity, status, quota)):
        fail("subscription_unknown")
    subject = text(identity.get("sub"))
    email = text(identity.get("email"))
    user = status.get("userStatus")
    if not isinstance(user, dict) or identity.get("email_verified") is not True or user.get("email") != email:
        fail("subscription_identity_mismatch")
    # userTier is authoritative; legacy planInfo Pro and onboarding choices are not.
    if not isinstance(user.get("userTier"), dict) or user["userTier"].get("id") != "g1-ultra-lite-tier":
        fail("subscription_unknown")
    selected = AGY_MODELS.get(effort)
    if selected is None or model != selected[0]:
        fail("model_unavailable")
    model_data = user.get("cascadeModelConfigData")
    models = model_data.get("clientModelConfigs") if isinstance(model_data, dict) else None
    if not isinstance(models, list):
        fail("model_unavailable")
    matches = []
    for row in models:
        if not isinstance(row, dict) or not isinstance(row.get("modelOrAlias"), dict):
            fail("model_unavailable")
        enum = row["modelOrAlias"].get("model")
        if enum == selected[1] or row.get("label") == selected[2]:
            if enum != selected[1] or row.get("label") != selected[2]:
                fail("model_unavailable")
            matches.append(row)
    if len(matches) != 1 or not isinstance(matches[0].get("quotaInfo"), dict):
        fail("model_quota_unknown")
    remaining_fraction(matches[0]["quotaInfo"].get("remainingFraction"))
    response = quota.get("response")
    groups = response.get("groups") if isinstance(response, dict) else None
    if not isinstance(groups, list) or any(not isinstance(group, dict) for group in groups):
        fail("model_quota_unknown")
    matching = [group for group in groups if group.get("displayName") == "Gemini Models"]
    if len(matching) != 1 or not isinstance(matching[0].get("buckets"), list):
        fail("model_quota_unknown")
    found = set()
    for bucket in matching[0]["buckets"]:
        if not isinstance(bucket, dict) or bucket.get("bucketId") not in {"gemini-weekly", "gemini-5h"}:
            fail("model_quota_unknown")
        remaining_fraction(bucket.get("remainingFraction"))
        found.add(bucket["bucketId"])
    if found != {"gemini-weekly", "gemini-5h"}:
        fail("model_quota_unknown")
    return digest({"provider": "google-antigravity", "issuer": "https://accounts.google.com", "subject": subject})


def writing_turn(config, request):
    """Separate writer entry point. Never send a sample to the admission script."""
    if (set(request) != {"account_sha256", "valid_until", "sample"}
            or config["provider"] != "claude" or config["model"] != OPUS or config["effort"] != "high"
            or config["entitlement"]["account_sha256"] != request["account_sha256"]):
        fail("writing_route_mismatch")
    deadline = timestamp(request["valid_until"])
    if timestamp(utcnow()) >= deadline:
        fail("release_expired")
    identity = verified_runtime(config)
    auth, env, observation = _verified_login(config)
    if verified_runtime(config) != identity or timestamp(utcnow()) >= deadline:
        fail("writing_context_changed")
    sample = request["sample"]
    if sample is None:
        return {"account_sha256": observation["account_sha256"], "model": OPUS}
    if (set(sample) != {"input", "limit", "controls_sha256"} or type(sample["limit"]) is not int
            or sample["limit"] not in (2000, 6000) or not isinstance(sample["input"], str)
            or not sample["input"].strip() or len(sample["input"].encode()) >= 8000
            or not isinstance(sample["controls_sha256"], str)):
        fail("writing_sample_invalid")
    terminal = _opus_turn(config, auth, env, sample["input"], sample["limit"],
                          controls_sha256=sample["controls_sha256"], deadline=deadline)
    if verified_runtime(config) != identity:
        fail("runtime_identity_mismatch")
    # Keep only answer and validated usage, never the control response or profile.
    result = {k: terminal[k] for k in ("type", "subtype", "is_error", "num_turns", "result")}
    result["modelUsage"] = {OPUS: {"outputTokens": terminal["modelUsage"][OPUS]["outputTokens"]}}
    result["usage"] = {k: terminal["usage"][k] for k in (
        "input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens")}
    return result


if __name__ == "__main__":
    # This isolated writer process makes one attempt even for a status 429.
    probe_common._PROVIDER_429_BACKOFF_SECONDS = ()
    try:
        config = parse(Path(sys.argv[1]).read_bytes())
        request = parse(sys.stdin.buffer.read(MAX_BYTES + 1))
        sys.stdout.buffer.write(canonical(writing_turn(config, request)) + b"\n")
    except (Exception, KeyboardInterrupt):  # noqa: BLE001 -- never surface native errors or launch data
        raise SystemExit(1) from None
