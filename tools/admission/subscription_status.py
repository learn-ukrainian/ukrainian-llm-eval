"""Authenticated Claude and Antigravity status, without refresh or onboarding."""
import math
import os
import uuid

import native_agy_status
from probe_common import (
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
    utcnow,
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
    profile = status_read("profile", CLAUDE + "profile", token, diagnostics)
    usage = status_read("usage", CLAUDE + "usage", token, diagnostics, headers={"anthropic-beta": "oauth-2025-04-20"})
    # Steady cadence across separate admission processes; avoid OAuth bursts.
    provider_pace_after_admission()
    return auth, profile, usage, utcnow()


def verify_claude(config):
    env = _claude_env(config)
    auth, profile, usage, observed = _claude_status(config, env)
    identity = normalize_claude(auth, profile, usage, config["model"])
    if config["model"] == OPUS:
        entitlement = config.get("entitlement", {})
        if (identity != entitlement.get("account_sha256") or entitlement.get("zero_incremental") is not True
                or entitlement.get("billing_kind") != "verified_subscription"
                or entitlement.get("verification") != "live_subscription"):
            fail("entitlement_state_mismatch")
        if auth.get("apiProvider") != "firstParty" or "apiKeySource" in auth:
            fail("subscription_auth_required")
        _probe_opus(config, auth, env)
    return {"account_sha256": identity, "status_observed_at": observed}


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


def _check_result(event):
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
    if (type(output) is not int or not 0 < output <= OPUS_PROBE_OUTPUT_TOKENS
            or type(row.get("outputTokens")) is not int or row["outputTokens"] != output
            or not isinstance(tools, dict) or any(tools.values()) or row.get("webSearchRequests", 0) != 0):
        fail("native_protocol_failed")


def _check_model(events, session):
    initialized = assistant = terminal = False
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
            _check_result(event)
            terminal = True
        else:
            fail("native_protocol_failed")
    if not terminal:
        fail("model_identity_unverified")


def _probe_opus(config, auth, env):
    """One fresh, tool-free turn. Never take model evidence from a saved receipt."""
    if config.get("effort") not in ("low", "medium", "high"):
        fail("unsupported_effort")
    session = str(uuid.uuid4())
    settings = {"disableAllHooks": True, "claudeMdExcludes": ["**"],
                "switchModelsOnFlag": False, "availableModels": [OPUS]}
    argv = [config["binary"], "-p", "--restricted", "--max-turns", "1", "--tools", "",
            "--disable-slash-commands", "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
            "--setting-sources", "", "--settings", canonical(settings).decode(), "--permission-mode", "dontAsk",
            "--no-session-persistence", "--session-id", session, "--model", OPUS, "--effort", config["effort"],
            "--input-format", "stream-json", "--output-format", "stream-json", "--verbose"]
    process = Process(argv, env=env, timeout=30)
    try:
        events = _events(process)
        request_id = str(uuid.uuid4())
        process.send({"type": "control_request", "request_id": request_id, "request": {"subtype": "initialize"}})
        _check_login(next(events, {}), request_id, auth)
        process.send({"type": "user", "session_id": session, "parent_tool_use_id": None,
                      "message": {"role": "user", "content": "Reply only OK."}})
        process.process.stdin.close()
        _check_model(events, session)
        if process.process.wait(timeout=1):
            fail("native_status_failed")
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
