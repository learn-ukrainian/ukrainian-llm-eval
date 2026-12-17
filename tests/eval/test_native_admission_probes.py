"""Synthetic status inputs only; no credentials or live provider calls."""
import copy
import importlib
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from ukrainian_llm_eval.admission import validate_admission_result

PROBES = Path(__file__).resolve().parents[2] / "tools" / "admission"
sys.path.insert(0, str(PROBES))
common = importlib.import_module("probe_common")
codex = importlib.import_module("codex_status")
subscriptions = importlib.import_module("subscription_status")
probe = importlib.import_module("native_probe")
agy = importlib.import_module("native_agy_status")


@pytest.mark.parametrize("value", [-1, -0.01])
def test_negative_usage_is_unknown(value):
    with pytest.raises(common.ProbeError, match="^quota_unknown$"):
        common.available_percent(value)


@pytest.mark.parametrize("value", [100, 101])
def test_usage_at_or_above_limit_is_exhausted(value):
    with pytest.raises(common.ProbeError, match="^quota_exhausted$"):
        common.available_percent(value)


def request():
    value = {"schema": "ukrainian-llm-eval.admission-request.v1", "nonce": "a" * 32,
             "requested_at": common.utcnow(), "route_sha256": "b" * 64, "model": "gpt-6-astra",
             "effort": "medium", "condition": "closed_book", "composite_sha256": "c" * 64,
             "requirements": {"input_utf8_bytes": 100, "max_total_input_tokens": 1000,
                 "max_total_output_tokens": 300, "max_output_tokens": 300, "max_tool_calls": 2,
                 "timeout_seconds": 30, "tool_policy_sha256": "d" * 64}}
    value["request_sha256"] = common.digest(value)
    return value


def rehash(value):
    value["request_sha256"] = common.digest({k: v for k, v in value.items() if k != "request_sha256"})


def config():
    route = "b" * 64
    return {"provider": "codex", "model": "gpt-6-astra", "effort": "medium",
        "pricing": {"route_sha256": route, "currency": "USD", "input_micro_usd_per_million_tokens": 0,
                    "output_micro_usd_per_million_tokens": 0, "tool_round_micro_usd": 0},
        "entitlement": {"route_sha256": route, "account_sha256": "e" * 64,
                        "billing_kind": "verified_subscription", "zero_incremental": True,
                        "valid_until": None, "verification": "live_subscription"},
        "capability": {"route_sha256": route, "model": "gpt-6-astra", "effort": "medium",
                       "context_input_tokens": 1200, "max_output_tokens": 400, "max_tool_calls": 3,
                       "timeout_seconds": 40, "tool_policy_sha256": "d" * 64}}


def support():
    return {"conditions": ["closed_book", "sources"], "framing_tokens": 50, "initial_history_tokens": 200,
            "initial_history_verified": True, "input_capacity_basis": "combined_window", "context_window_tokens": 1600,
            "output_headroom_tokens": 400, "output_headroom_verified": True}


def observation():
    return {"account_sha256": "e" * 64, "status_observed_at": common.utcnow()}


def codex_values():
    return ({"account": {"type": "chatgpt", "planType": "pro"}},
        {"accountId": "synthetic-account", "ordinaryUsageAllowed": True, "rateLimitsByLimitId": {
            "codex": {"planType": "pro", "credits": {"hasCredits": False, "unlimited": False},
                      "primary": {"usedPercent": 20}, "secondary": {"usedPercent": 30}}}},
        {"data": [{"model": "gpt-6-astra", "hidden": False,
                   "supportedReasoningEfforts": [{"reasoningEffort": e} for e in ("low", "medium", "high")]}]})


def claude_values():
    return ({"loggedIn": True, "authMethod": "claude.ai", "subscriptionType": "max",
             "orgId": "synthetic-org", "email": "synthetic@example.invalid"},
        {"account": {"uuid": "synthetic-account", "email": "synthetic@example.invalid"},
         "organization": {"uuid": "synthetic-org", "subscription_status": "active",
                          "billing_type": "stripe_subscription", "rate_limit_tier": "default_claude_max_5x"}},
        {"extra_usage": {"is_enabled": False}, "five_hour": {"utilization": 20},
         "seven_day": {"utilization": 30},
         "limits": [{"scope": {"model": {"id": None, "display_name": "Fable"}, "surface": None},
                     "percent": 83, "is_active": True}]})


def agy_values():
    return ({"sub": "synthetic-subject", "email": "synthetic@example.invalid", "email_verified": True},
        {"userStatus": {"email": "synthetic@example.invalid", "userTier": {"id": "g1-ultra-lite-tier"},
            "planStatus": {"planInfo": {"planName": "Pro"}},
            "cascadeModelConfigData": {"clientModelConfigs": [
                {"modelOrAlias": {"model": enum}, "label": label, "quotaInfo": {"remainingFraction": 0.17}}
                for _, enum, label in subscriptions.AGY_MODELS.values()]}}},
        {"response": {"groups": [{"displayName": "Gemini Models", "buckets": [
            {"bucketId": "gemini-weekly", "remainingFraction": 0.9},
            {"bucketId": "gemini-5h", "remainingFraction": 0.17}]}]}})


@pytest.mark.parametrize("effort", ["low", "medium", "high"])
def test_codex_current_account_and_model(effort):
    account = codex.normalize(*codex_values(), "gpt-6-astra", effort, "codex")
    assert account == common.digest({"provider": "openai-chatgpt", "account_id": "synthetic-account"})


@pytest.mark.parametrize("field,value", [("ordinaryUsageAllowed", None), ("ordinaryUsageAllowed", False),
                                          ("accountId", None), ("accountId", "")])
def test_codex_unknown_status_and_identity(field, value):
    values = codex_values()
    values[1][field] = value
    with pytest.raises(common.ProbeError):
        codex.normalize(*values, "gpt-6-astra", "medium", "codex")


@pytest.mark.parametrize("value", [True, None, 0, "false"])
@pytest.mark.parametrize("field", ["hasCredits", "unlimited"])
def test_codex_requires_explicit_no_credit_fallback(field, value):
    values = codex_values()
    values[1]["rateLimitsByLimitId"]["codex"]["credits"][field] = value
    with pytest.raises(common.ProbeError, match="paid_fallback_unknown"):
        codex.normalize(*values, "gpt-6-astra", "medium", "codex")


def test_codex_does_not_substitute_model_or_effort():
    with pytest.raises(common.ProbeError, match="model_unavailable"):
        codex.normalize(*codex_values(), "other-model", "medium", "codex")
    with pytest.raises(common.ProbeError, match="effort_unsupported"):
        codex.normalize(*codex_values(), "gpt-6-astra", "ultra", "codex")


OPUS = "claude-opus-5-5"


def opus_values():
    auth, profile, usage = claude_values()
    auth["orgId"] = profile["organization"]["uuid"] = "00000000-0000-4000-8000-000000000001"
    profile["account"]["uuid"] = "00000000-0000-4000-8000-000000000002"
    return auth, profile, usage


@pytest.mark.parametrize("placeholder", ["display-name", "00000000-0000-0000-0000-000000000000"])
def test_opus_matching_labels_cannot_replace_immutable_organization_uuid(placeholder):
    auth, profile, usage = opus_values()
    auth["orgId"] = profile["organization"]["uuid"] = placeholder
    with pytest.raises(common.ProbeError, match="identity_mismatch"):
        subscriptions.normalize_claude(auth, profile, usage, OPUS)


def opus_stream():
    return [
        {"type": "system", "subtype": "init", "model": OPUS, "apiKeySource": "none",
         "tools": [], "mcp_servers": []},
        {"type": "assistant", "parent_tool_use_id": None, "message": {"role": "assistant", "model": OPUS,
         "content": [{"type": "text", "text": "synthetic-private " + OPUS}]}},
        {"type": "result", "subtype": "success", "is_error": False, "num_turns": 1,
         "result": "synthetic-private " + OPUS, "total_cost_usd": 123.45,
         "usage": {"output_tokens": 1, "input_tokens": 42, "cache_read_input_tokens": 60000,
                   "cache_creation_input_tokens": 3958},
         "modelUsage": {OPUS: {"canonicalModel": OPUS, "outputTokens": 1, "provider": "firstParty"}}},
    ]


@pytest.fixture
def opus_native(monkeypatch, tmp_path):
    """Only this fake executable receives argv/stdin. No provider or real home."""
    auth, profile, usage = opus_values()
    auth.update(apiProvider="firstParty", orgName="synthetic-name")
    identity = subscriptions.normalize_claude(auth, profile, usage, "claude-opus-5")
    cfg = config()
    cfg.update(provider="claude", model=OPUS, effort="high")
    cfg["capability"].update(model=OPUS, effort="high")
    cfg["entitlement"]["account_sha256"] = identity
    account = {"email": auth["email"], "organization": auth["orgId"], "subscriptionType": "Claude Max",
               "apiProvider": "firstParty"}
    fixture = {"auth": auth, "account": account, "events": opus_stream(), "exit": 0}
    monkeypatch.setattr(common.os, "environ", {
        "HOME": str(tmp_path), "USER": "synthetic", "CLAUDE_CONFIG_DIR": str(tmp_path / "selected"),
        "ADMISSION_BEARER_TOKEN": "synthetic-secret", "HTTPS_PROXY": "synthetic-secret",
        "ANTHROPIC_BASE_URL": "synthetic-secret", "CLAUDE_CODE_USE_BEDROCK": "1",
    })
    calls = []

    def status(url, token, **kwargs):
        assert token == "synthetic-secret"
        calls.append(url)
        return {subscriptions.CLAUDE + "profile": profile, subscriptions.CLAUDE + "usage": usage}[url]

    monkeypatch.setattr(subscriptions, "provider_json", status)
    monkeypatch.setattr(subscriptions, "provider_pace_after_admission", lambda: calls.append("pace"))
    native = tmp_path / "synthetic-claude"
    log = tmp_path / "calls"

    def prepare():
        fixture["exact"] = cfg["model"] == OPUS
        native.write_text(f"#!{sys.executable}\nfixture={fixture!r}\n" + '''
import json, os, sys
from pathlib import Path
root = Path(__file__).parent
def record(stage):
    with (root / "calls").open("a") as out:
        print(stage, file=out)
args = sys.argv[1:]
assert os.environ["HOME"] == str(root)
if fixture["exact"]:
    assert os.environ["CLAUDE_CONFIG_DIR"] == str(root / "selected")
assert not {"ANTHROPIC_API_KEY","ANTHROPIC_BASE_URL","ADMISSION_BEARER_TOKEN","CLAUDE_CODE_USE_BEDROCK",
            "HTTPS_PROXY","CLAUDE_CODE_OAUTH_TOKEN"} & os.environ.keys()
if args == ["auth","status","--json"]:
    record("auth")
    print(json.dumps(fixture["auth"]))
    sys.exit(0)
record("child")
assert args[0] == "-p" and "--fallback-model" not in args
def value(flag):
    assert args.count(flag) == 1
    return args[args.index(flag)+1]
assert value("--model") == "claude-opus-5-5" and value("--effort") == "high"
assert value("--input-format") == value("--output-format") == "stream-json"
assert value("--max-turns") == "1" and value("--tools") == value("--setting-sources") == ""
assert {"--restricted","--strict-mcp-config","--disable-slash-commands","--no-session-persistence"} <= set(args)
assert json.loads(value("--mcp-config")) == {"mcpServers":{}}
settings = json.loads(value("--settings"))
assert settings["availableModels"] == ["claude-opus-5-5"] and settings["switchModelsOnFlag"] is False
assert settings["disableAllHooks"] is True
assert os.environ["ANTHROPIC_MAX_RETRIES"] == "0" and os.environ["CLAUDE_CODE_DISABLE_REFUSAL_FALLBACK"] == "1"
assert os.environ["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] == "64"
print("synthetic-secret",file=sys.stderr)
init = json.loads(input())
assert init["type"] == "control_request" and init["request"]["subtype"] == "initialize"
print(json.dumps({"type":"control_response","response":{"subtype":"success",
    "request_id":fixture.get("request_id",init["request_id"]),"response":{"account":fixture["account"]}}}), flush=True)
for line in sys.stdin:
    record("prompt")
    msg = json.loads(line)
    assert msg["type"] == "user" and msg["session_id"] == value("--session-id")
    for event in fixture["events"]:
        print(json.dumps({"session_id":value("--session-id"), **event}) if isinstance(event,dict) else event)
sys.exit(fixture["exit"])
''')
        native.chmod(0o700)
        cfg.update(binary=str(native), runtime_files=[{"path": str(native), "byte_sha256": common.file_hash(native)}])
        path = tmp_path / "config.json"
        path.write_bytes(common.canonical(cfg))
        monkeypatch.setattr(sys, "argv", ["native_probe.py", str(path), "--inspect-claude-model"])
        return cfg

    def stages():
        return log.read_text().splitlines() if log.exists() else []

    return SimpleNamespace(prepare=prepare, stages=stages, fixture=fixture, profile=profile,
                           usage=usage, cfg=cfg, calls=calls)


def test_status_only_diagnostic_cannot_consume_a_model_turn(opus_native, capsys):
    opus_native.prepare()
    sys.argv[-1] = "--inspect-subscription"
    assert probe.main() == 0
    summary = common.parse(capsys.readouterr().out)
    assert summary["admission"] is False and "verified_model" not in summary
    assert opus_native.stages() == ["auth"]


def test_model_canary_rejects_another_route_before_status(opus_native, capsys):
    opus_native.cfg["model"] = "claude-opus-5"
    opus_native.prepare()
    assert probe.main() == 1
    assert common.parse(capsys.readouterr().err)["failure"] == "provider_unsupported"
    assert not opus_native.stages() and not opus_native.calls


def test_opus_fresh_one_turn_result_passes_strict_controller_without_private_fields(opus_native):
    opus_native.fixture["events"].insert(1, {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed"}})
    opus_native.usage["limits"].append({"scope": {"model": {"id": OPUS, "display_name": "Opus"}}, "percent": 5})
    cfg = opus_native.prepare()
    req = request()
    req.update(model=OPUS, effort="high")
    rehash(req)
    result = probe.build_result(req, cfg, probe.collect(cfg, req["requested_at"]), support())
    assert_controller_accepts(result, req, cfg)
    assert result["capability"]["state"]["model"] == OPUS
    assert result["capability"]["observed"]["preflight_input_tokens"] == 64000
    assert b"synthetic" not in common.canonical(result)
    assert opus_native.stages() == ["auth", "child", "prompt"]
    assert opus_native.calls == [subscriptions.CLAUDE + "profile", subscriptions.CLAUDE + "usage", "pace"]


def test_opus_controller_refuses_cache_inclusive_preflight_above_ceiling(opus_native):
    opus_native.fixture["events"][-1]["usage"]["cache_creation_input_tokens"] += 1
    cfg = opus_native.prepare()
    req = request()
    req.update(model=OPUS, effort="high")
    rehash(req)
    result = probe.build_result(req, cfg, probe.collect(cfg, req["requested_at"]), support())
    with pytest.raises(ValueError, match="native preflight input"):
        assert_controller_accepts(result, req, cfg)


@pytest.mark.parametrize("defect", ["success", "exit", "junk", "duplicate_key", "stale", "echo", "conflict", "route"])
def test_opus_diagnostic_never_leaks_or_retries_untrusted_result(opus_native, capsys, defect):
    events = opus_native.fixture["events"]
    if defect == "exit":
        opus_native.fixture["exit"] = 1
    if defect == "junk":
        events.insert(1, "synthetic-secret")
    if defect == "duplicate_key":
        events.insert(1, '{"type":"assistant","type":"rate_limit_event"}')
    if defect == "stale":
        events[1]["session_id"] = "previous"
    if defect == "route":
        events[0]["apiProvider"] = "bedrock"
    if defect == "echo":
        events[1]["message"].pop("model")
    if defect == "conflict":
        events.insert(1, copy.deepcopy(events[1]))
        events[1]["message"]["model"] = "claude-opus-5"
    opus_native.prepare()
    status = probe.main()
    out, err = capsys.readouterr()
    assert opus_native.stages() == ["auth", "child", "prompt"]
    assert all(value not in out + err for value in ("synthetic", "total_cost", "123.45", "modelUsage", "session_id"))
    if defect == "success":
        assert status == 0 and not err
        summary = common.parse(out)
        assert common.timestamp(summary.pop("observed_at"))
        assert summary == {"admission": False, "same_account": True, "extra_usage_explicitly_disabled": True,
                           "verified_model": OPUS}
    else:
        assert status == 1 and not out and common.parse(err)["failure"]


@pytest.mark.parametrize("key", ["ANTHROPIC_API_KEY", "CLAUDE_API_KEY", "ANTHROPIC_AUTH_TOKEN"])
def test_opus_key_refuses_before_any_native_or_status_call(opus_native, monkeypatch, key):
    monkeypatch.setenv(key, "synthetic-secret")
    with pytest.raises(common.ProbeError, match="^api_credentials_configured$"):
        probe.collect(opus_native.prepare())
    assert not opus_native.stages() and not opus_native.calls


@pytest.mark.parametrize("defect", ["enabled", "unknown", "zero", "missing", "inactive", "auth", "key", "provider",
                                    "pinned", "metered", "quota", "family", "exact", "ambiguous"])
def test_opus_unverified_subscription_never_starts_model_child(opus_native, defect):
    if defect in ("enabled", "unknown", "zero", "missing"):
        opus_native.usage["extra_usage"] = {
            "enabled": {"is_enabled": True}, "unknown": {"is_enabled": None},
            "zero": {"is_enabled": 0}, "missing": {},
        }[defect]
    elif defect == "inactive":
        opus_native.profile["organization"]["subscription_status"] = "inactive"
    elif defect == "auth":
        opus_native.fixture["auth"]["email"] = "other"
    elif defect == "key":
        opus_native.fixture["auth"]["apiKeySource"] = "apiKeyHelper"
    elif defect == "provider":
        opus_native.fixture["auth"]["apiProvider"] = "bedrock"
    elif defect == "pinned":
        opus_native.cfg["entitlement"]["account_sha256"] = "0" * 64
    elif defect == "metered":
        opus_native.cfg["entitlement"]["zero_incremental"] = False
    elif defect == "quota":
        opus_native.usage["five_hour"]["utilization"] = 100
    else:
        scoped = {"id": None if defect == "family" else OPUS,
                  "display_name": "Sonnet" if defect == "ambiguous" else "Opus"}
        opus_native.usage["limits"].append({"scope": {"model": scoped}, "percent": 100, "is_active": False})
    with pytest.raises(common.ProbeError):
        probe.collect(opus_native.prepare())
    assert opus_native.stages() == ["auth"]


@pytest.mark.parametrize("field,value", [("organization", None), ("organization", "synthetic-name"),
    ("email", "wrong"), ("apiProvider", "bedrock"), ("tokenSource", "env"), ("apiKeySource", "user"),
    ("subscriptionType", "pro"), ("request_id", "stale")])
def test_opus_child_must_bind_login_before_prompt(opus_native, field, value):
    target = opus_native.fixture if field == "request_id" else opus_native.fixture["account"]
    target[field] = value
    with pytest.raises(common.ProbeError):
        probe.collect(opus_native.prepare())
    assert opus_native.stages() == ["auth", "child"]


@pytest.mark.parametrize("model", ["Opus", "claude-opus-5", OPUS + "[1m]", "prefix-" + OPUS, "<synthetic>", None, {}])
def test_opus_no_alias_substring_or_synthetic_model_proof(model):
    events = opus_stream()
    events[1]["message"]["model"] = model
    with pytest.raises(common.ProbeError):
        subscriptions._check_model((dict(e, session_id="test") for e in events), "test")


@pytest.mark.parametrize("defect", [
    lambda e: e.pop(1), lambda e: e.pop(), lambda e: e.append(e[-1]), lambda e: e.append(e[1]),
    lambda e: e[0].update(apiKeySource="user"), lambda e: e[0].update(tools=["Bash"]),
    lambda e: e[1].pop("parent_tool_use_id"), lambda e: e[1].update(parent_tool_use_id="subagent"),
    lambda e: e[1].update(type="user"), lambda e: e[1]["message"].update(content=[{"type": "tool_use"}]),
    lambda e: e[1]["message"].update(content=[{"type": "text"}]), lambda e: e[-1].pop("result"),
    lambda e: e[-1].update(is_error=True), lambda e: e[-1].update(subtype="error"),
    lambda e: e[-1].update(num_turns=2), lambda e: e[-1].pop("modelUsage"),
    lambda e: e[-1]["modelUsage"].update(other={}), lambda e: e[-1]["modelUsage"].update({OPUS: None}),
    lambda e: e[-1]["modelUsage"][OPUS].update(canonicalModel="other"),
    lambda e: e[-1]["modelUsage"][OPUS].update(provider="bedrock"),
    lambda e: e[-1]["usage"].update(output_tokens=2),
    lambda e: e[-1]["usage"].update(server_tool_use={"web_search_requests": 1}),
    lambda e: e.insert(1, {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "isUsingOverage": True}}),
])
def test_opus_rejects_missing_forged_or_conflicting_stream_evidence(defect):
    events = opus_stream()
    defect(events)
    with pytest.raises(common.ProbeError):
        subscriptions._check_model((dict(e, session_id="test") for e in events), "test")


@pytest.mark.parametrize("model", ["claude-sonnet-5", "claude-opus-5", "claude-fable-5-1"])
def test_preexisting_claude_routes_still_only_read_status(opus_native, model):
    opus_native.cfg["model"] = model
    opus_native.usage["limits"].append({"scope": {"model": {"id": OPUS}}, "percent": 100})
    assert probe.collect(opus_native.prepare())["account_sha256"] == opus_native.cfg["entitlement"]["account_sha256"]
    assert opus_native.stages() == ["auth"]


def test_claude_same_account_binding():
    result = subscriptions.normalize_claude(*claude_values(), "claude-fable-5-1")
    assert result == common.digest({"provider": "anthropic-claude", "account_id": "synthetic-account",
                                    "organization_id": "synthetic-org"})
    values = claude_values()
    values[0]["orgId"] = "other-org"
    with pytest.raises(common.ProbeError, match="identity_mismatch"):
        subscriptions.normalize_claude(*values, "claude-fable-5-1")


@pytest.mark.parametrize("extra", [{}, None, {"is_enabled": None}, {"is_enabled": True},
                                    {"is_enabled": 0}, {"is_enabled": "false"}])
def test_claude_missing_null_extra_usage_not_false(extra):
    values = claude_values()
    values[2]["extra_usage"] = extra
    with pytest.raises(common.ProbeError, match="paid_fallback_unknown"):
        subscriptions.normalize_claude(*values, "claude-fable-5-1")


@pytest.mark.parametrize("plan", [None, "unknown", "free", ""])
def test_claude_auth_plus_quota_does_not_prove_paid_subscription(plan):
    values = claude_values()
    values[0]["subscriptionType"] = plan
    with pytest.raises(common.ProbeError, match="subscription_unknown"):
        subscriptions.normalize_claude(*values, "claude-fable-5-1")


@pytest.mark.parametrize("field,value", [
    ("subscription_status", "cancelled"), ("subscription_status", None),
    ("billing_type", "invoice"), ("billing_type", None),
    ("rate_limit_tier", "unknown"), ("rate_limit_tier", "default_claude_max_20x"),
])
def test_claude_requires_current_supported_personal_max_profile(field, value):
    values = claude_values()
    values[1]["organization"][field] = value
    with pytest.raises(common.ProbeError, match="subscription_unknown"):
        subscriptions.normalize_claude(*values, "claude-fable-5-1")


@pytest.mark.parametrize("limits", [None, [], {}, [None], [{"scope": {}, "percent": 20}],
    [{"scope": {"model": {"id": None, "display_name": "Unknown"}}, "percent": 20}],
    [{"scope": {"model": {"id": "other-model", "display_name": "Fable"}}, "percent": 20}],
    [{"scope": {"model": {"id": "claude-fable-5-1", "display_name": "Other"}}, "percent": 20}],
    [{"scope": {"model": "Fable"}, "percent": 20}],
    [{"scope": {"model": {"display_name": "Fable"}}, "percent": 20}],
    [{"scope": {"model": {"id": None, "display_name": "Fable"}, "surface": "unknown"}, "percent": 20}],
])
def test_claude_requires_unambiguous_family_quota(limits):
    values = claude_values()
    values[2]["limits"] = limits
    with pytest.raises(common.ProbeError, match="model_quota_unknown"):
        subscriptions.normalize_claude(*values, "claude-fable-5-1")


@pytest.mark.parametrize("active", [True, False, None])
@pytest.mark.parametrize("percent", [100, 101, -1, None, True, "83"])
def test_claude_every_family_window_must_have_quota(active, percent):
    values = claude_values()
    values[2]["limits"].append({"scope": {"model": {"id": None, "display_name": "Fable"}, "surface": None},
                                "percent": percent, "is_active": active})
    with pytest.raises(common.ProbeError):
        subscriptions.normalize_claude(*values, "claude-fable-5-1")


@pytest.mark.parametrize("window", ["five_hour", "seven_day"])
def test_claude_family_allowance_does_not_override_exhausted_global_window(window):
    values = claude_values()
    values[2][window]["utilization"] = 100
    with pytest.raises(common.ProbeError):
        subscriptions.normalize_claude(*values, "claude-fable-5-1")


@pytest.mark.parametrize("model,family", [
    ("claude-fable-5-1", "Fable"),
    ("claude-sonnet-5", "Sonnet"),
    ("claude-opus-5", "Opus"),
])
def test_claude_subscription_families_bind(model, family):
    values = claude_values()
    values[2]["limits"] = [{"scope": {"model": {"id": None, "display_name": family}, "surface": None},
                            "percent": 40, "is_active": True}]
    assert subscriptions.normalize_claude(*values, model)
    with pytest.raises(common.ProbeError, match="model_quota_unknown"):
        subscriptions.normalize_claude(*values, "claude-haiku-5")


def test_claude_does_not_cross_substitute_families():
    values = claude_values()  # Fable family limit + globals
    # Sonnet/Opus share non-Fable Max capacity: Fable scope is skipped, globals admit.
    assert subscriptions.normalize_claude(*values, "claude-sonnet-5")
    assert subscriptions.normalize_claude(*values, "claude-opus-5")
    # Fable still requires its own family window.
    values[2]["limits"] = [{"scope": {}, "percent": 10, "is_active": True}]
    with pytest.raises(common.ProbeError, match="model_quota_unknown"):
        subscriptions.normalize_claude(*values, "claude-fable-5-1")


def test_claude_sonnet_enforces_family_window_when_advertised():
    values = claude_values()
    values[2]["limits"] = [
        {"scope": {}, "percent": 10, "is_active": True},
        {"scope": {"model": {"id": None, "display_name": "Fable"}, "surface": None},
         "percent": 90, "is_active": True},
        {"scope": {"model": {"id": None, "display_name": "Sonnet"}, "surface": None},
         "percent": 100, "is_active": True},
    ]
    with pytest.raises(common.ProbeError, match="quota_exhausted"):
        subscriptions.normalize_claude(*values, "claude-sonnet-5")


def test_claude_known_other_family_windows_can_be_excluded():
    values = claude_values()
    values[2]["limits"] = [
        {"scope": {}, "percent": 10, "is_active": True},
        {"scope": {"model": {"id": None, "display_name": "Fable"}, "surface": None},
         "percent": 90, "is_active": True},
        {"scope": {"model": {"id": "claude-sonnet-5", "display_name": "Sonnet"}, "surface": None},
         "percent": 40, "is_active": True},
        {"scope": {"model": {"id": "claude-opus-5", "display_name": "Opus"}, "surface": None},
         "percent": 100, "is_active": True},
    ]
    assert subscriptions.normalize_claude(*values, "claude-sonnet-5")
    with pytest.raises(common.ProbeError, match="quota_exhausted"):
        subscriptions.normalize_claude(*values, "claude-opus-5")
    # Ambiguous other-id with wrong display name still fails closed.
    values[2]["limits"][2]["scope"]["model"]["display_name"] = "Fable"
    with pytest.raises(common.ProbeError, match="model_quota_unknown"):
        subscriptions.normalize_claude(*values, "claude-sonnet-5")


def test_claude_observed_global_and_family_shape_with_inactive_windows():
    values = claude_values()
    values[2]["limits"][:0] = [{"scope": {}, "percent": 52, "is_active": False},
                              {"scope": {}, "percent": 57, "is_active": False}]
    values[2]["limits"][-1]["is_active"] = False
    assert subscriptions.normalize_claude(*values, "claude-fable-5-1")
    with pytest.raises(common.ProbeError, match="model_quota_unknown"):
        subscriptions.normalize_claude(*values, "claude-fable-5")


@pytest.mark.parametrize("effort", ["low", "medium", "high"])
def test_agy_same_verified_principal_and_exact_fresh_model(effort):
    result = subscriptions.normalize_agy(*agy_values(), "gemini-3.8-flash-" + effort, effort)
    assert result == common.digest({"provider": "google-antigravity", "issuer": "https://accounts.google.com",
                                   "subject": "synthetic-subject"})


@pytest.mark.parametrize("field,value", [("sub", None), ("email_verified", False), ("email", "other@example.invalid")])
def test_agy_identity_cannot_be_inferred(field, value):
    values = agy_values()
    values[0][field] = value
    with pytest.raises(common.ProbeError):
        subscriptions.normalize_agy(*values, "gemini-3.8-flash-low", "low")


@pytest.mark.parametrize("tier", [{}, {"id": "free-tier"}, {"id": "unknown"}])
def test_agy_legacy_plan_never_establishes_current_subscription(tier):
    values = agy_values()
    values[1]["userStatus"]["userTier"] = tier
    with pytest.raises(common.ProbeError, match="subscription_unknown"):
        subscriptions.normalize_agy(*values, "gemini-3.8-flash-low", "low")


@pytest.mark.parametrize("fraction", [None, False, 0, -1, 1.1, float("nan")])
@pytest.mark.parametrize("window", [0, 1])
def test_agy_all_group_windows_require_quota(fraction, window):
    values = agy_values()
    values[2]["response"]["groups"][0]["buckets"][window]["remainingFraction"] = fraction
    with pytest.raises(common.ProbeError, match="model_quota_unknown"):
        subscriptions.normalize_agy(*values, "gemini-3.8-flash-low", "low")


@pytest.mark.parametrize("mutation", [
    lambda v: v[1]["userStatus"]["cascadeModelConfigData"]["clientModelConfigs"][0]["modelOrAlias"].update(model="wrong"),
    lambda v: v[1]["userStatus"]["cascadeModelConfigData"]["clientModelConfigs"][0]["quotaInfo"].update(remainingFraction=0),
    lambda v: v[2]["response"]["groups"][0].update(buckets=[]),
])
def test_agy_unknown_mapping_or_model_quota_fails(mutation):
    values = agy_values()
    mutation(values)
    with pytest.raises(common.ProbeError):
        subscriptions.normalize_agy(*values, "gemini-3.8-flash-low", "low")


def test_v2_output_is_accepted_by_existing_strict_controller():
    req, cfg = request(), config()
    result = probe.build_result(req, cfg, observation(), support())
    assert result["capability"]["observed"]["required_input_tokens"] == 350
    assert_controller_accepts(result, req, cfg)


def assert_controller_accepts(result, req, cfg):
    auth = {"schema": "ukrainian-llm-eval.operator-authorization.v1", "route_sha256": "b" * 64,
            "allow_paid": False, "max_new_spend_micro_usd": 0}
    route = {"route_sha256": "b" * 64, "conditions": ["closed_book", "sources"],
             "billing": {"kind": "verified_subscription", **{k: cfg["pricing"][k] for k in (
                 "input_micro_usd_per_million_tokens", "output_micro_usd_per_million_tokens", "tool_round_micro_usd")}},
             "operator_authorization_sha256": common.digest(auth)}
    for key in ("pricing", "entitlement", "capability"):
        route[key + "_evidence_sha256"] = common.digest(cfg[key])
    receipt = validate_admission_result(result, req, route, cfg, reserved_micro_usd=0,
        remaining_ceiling_micro_usd=0, operator_authorization=auth, max_age_seconds=10)
    assert receipt["incremental_segment_cost_micro_usd"] == 0


@pytest.mark.parametrize("mutation,reason", [
    (lambda r: r.update(nonce="wrong"), "invalid_nonce"),
    (lambda r: r.update(requested_at=(datetime.now(UTC) - timedelta(minutes=6)).isoformat()), "stale_request"),
    (lambda r: r.update(requested_at=(datetime.now(UTC) + timedelta(minutes=1)).isoformat()), "stale_request"),
    (lambda r: r.update(effort="ultra"), "unsupported_effort"),
])
def test_bad_request_before_status(mutation, reason):
    req = request()
    mutation(req)
    rehash(req)
    with pytest.raises(common.ProbeError, match=reason):
        common.validate_request(req)


def test_tampered_request_hash():
    req = request()
    req["requirements"]["input_utf8_bytes"] += 1
    with pytest.raises(common.ProbeError, match="request_hash_mismatch"):
        common.validate_request(req)


def test_old_observation_cannot_be_rebound_to_fresh_nonce():
    req = request()
    obs = observation()
    obs["status_observed_at"] = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    with pytest.raises(common.ProbeError, match="status_not_fresh"):
        probe.build_result(req, config(), obs, support())


@pytest.mark.parametrize("field", ["max_output_tokens", "max_tool_calls", "timeout_seconds"])
def test_supported_capacity_not_requested_capacity(field):
    req, cfg = request(), config()
    cfg["capability"][field] = req["requirements"][field] - 1
    with pytest.raises(common.ProbeError, match="capacity_insufficient"):
        probe.build_result(req, cfg, observation(), support())


def test_initial_fit_includes_framing_and_history():
    req, cfg = request(), config()
    cfg["capability"]["context_input_tokens"] = 101  # packet alone fits; full input does not
    with pytest.raises(common.ProbeError, match="input_does_not_fit"):
        probe.build_result(req, cfg, observation(), support())


@pytest.mark.parametrize("framing,history,expected", [(50, 200, 350), (250, 0, 350), (50, 0, 150)])
def test_initial_input_sum_and_no_double_output_subtraction(framing, history, expected):
    req, cfg, supp = request(), config(), support()
    supp.update(framing_tokens=framing, initial_history_tokens=history)
    cfg["capability"]["context_input_tokens"] = expected
    supp["context_window_tokens"] = expected + supp["output_headroom_tokens"]
    result = probe.build_result(req, cfg, observation(), supp)
    assert result["capability"]["observed"]["required_input_tokens"] == expected
    assert result["capability"]["observed"]["input_fits"] is True


@pytest.mark.parametrize("field", ["framing_tokens", "initial_history_tokens"])
def test_initial_framing_or_history_overflow(field):
    req, cfg, supp = request(), config(), support()
    supp[field] = 1000
    with pytest.raises(common.ProbeError, match="input_does_not_fit"):
        probe.build_result(req, cfg, observation(), supp)


@pytest.mark.parametrize("field", ["initial_history_verified", "output_headroom_verified"])
@pytest.mark.parametrize("value", [None, False, 1])
def test_zero_initial_history_and_output_headroom_need_explicit_review(field, value):
    req, cfg, supp = request(), config(), support()
    supp.update(initial_history_tokens=0)
    supp[field] = value
    with pytest.raises(common.ProbeError, match="support_proof_unavailable"):
        probe.build_result(req, cfg, observation(), supp)


@pytest.mark.parametrize("window,headroom", [(1600, 399), (1200, 400), (400, 400), (300, 400)])
def test_output_headroom_must_leave_verified_net_input(window, headroom):
    req, cfg, supp = request(), config(), support()
    supp.update(context_window_tokens=window, output_headroom_tokens=headroom)
    with pytest.raises(common.ProbeError, match="output_headroom_invalid"):
        probe.build_result(req, cfg, observation(), supp)


@pytest.mark.parametrize("field", ["context_window_tokens", "output_headroom_tokens", "initial_history_tokens"])
def test_initial_capacity_rejects_missing_source_bound(field):
    supp = support()
    del supp[field]
    with pytest.raises(common.ProbeError):
        probe.build_result(request(), config(), observation(), supp)


def test_old_future_history_contract_cannot_silently_be_reinterpreted():
    supp = support()
    supp["permitted_history_tokens"] = supp.pop("initial_history_tokens")
    with pytest.raises(common.ProbeError, match="legacy_history_bound_rejected"):
        probe.build_result(request(), config(), observation(), supp)


def test_no_fabricated_expiry_or_wrong_account():
    cfg = config()
    cfg["entitlement"]["valid_until"] = "2099-01-01T00:00:00Z"
    with pytest.raises(common.ProbeError, match="expiry_unverified"):
        probe.build_result(request(), cfg, observation(), support())
    req = request()
    obs = observation()
    obs["account_sha256"] = "f" * 64
    with pytest.raises(common.ProbeError, match="entitlement_state_mismatch"):
        probe.build_result(req, config(), obs, support())


@pytest.mark.parametrize("url", ["https://example.invalid/", "http://api.anthropic.com/api/oauth/usage",
    "https://api.anthropic.com/api/oauth/usage?token=secret", "https://api.anthropic.com/api/oauth/usage/",
    "https://cloudcode-pa.googleapis.com/v1internal:onboardUser", "https://oauth2.googleapis.com/token"])
def test_allowlist_rejects_arbitrary_redirect_or_mutation_endpoint(url):
    with pytest.raises(common.ProbeError, match="provider_endpoint_rejected"):
        common.provider_json(url, "synthetic-secret")


def test_redirect_handler_never_forwards_credentials():
    with pytest.raises(common.ProbeError, match="provider_redirect_rejected"):
        common.NoRedirect().redirect_request(None, None, 302, "", {}, "https://example.invalid/")


def test_missing_auth_and_secret_free_error(monkeypatch):
    monkeypatch.delenv("ADMISSION_BEARER_TOKEN", raising=False)
    with pytest.raises(common.ProbeError, match="auth_missing"):
        subscriptions.bearer()
    monkeypatch.setattr(common.urllib.request.OpenerDirector, "open",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("synthetic-secret")))
    with pytest.raises(common.ProbeError, match="^provider_status_unavailable$") as caught:
        common.provider_json(subscriptions.USERINFO, "synthetic-secret")
    assert "synthetic-secret" not in str(caught.value)


def test_claude_oauth_429_fails_closed_after_backoff(monkeypatch, tmp_path):
    monkeypatch.setattr(common, "_THROTTLE_PATH", str(tmp_path / "throttle"))
    monkeypatch.setattr(common, "_THROTTLE_LOCK_PATH", str(tmp_path / "throttle.lock"))
    monkeypatch.setattr(common, "_PROVIDER_MIN_INTERVAL_SECONDS", 0.0)
    monkeypatch.setattr(common, "_PROVIDER_429_BACKOFF_SECONDS", (0, 0, 0, 0))
    sleeps = []
    monkeypatch.setattr(common.time, "sleep", lambda seconds: sleeps.append(seconds))
    calls = {"n": 0}

    def always_429(*_a, **_k):
        calls["n"] += 1
        raise common.urllib.error.HTTPError(
            "https://api.anthropic.com/api/oauth/usage", 429, "Too Many", {}, None)

    monkeypatch.setattr(common.urllib.request.OpenerDirector, "open", always_429)
    with pytest.raises(common.ProbeError, match="^provider_http_429$"):
        common.provider_json("https://api.anthropic.com/api/oauth/usage", "synthetic-secret")
    assert calls["n"] == 1 + len(common._PROVIDER_429_BACKOFF_SECONDS)
    assert sleeps == list(common._PROVIDER_429_BACKOFF_SECONDS)


def test_environment_drops_paid_and_code_loading_paths(monkeypatch):
    for key in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL", "HTTPS_PROXY", "PYTHONPATH"):
        monkeypatch.setenv(key, "synthetic-secret")
    assert all("synthetic-secret" != value for value in common.child_env().values())


def test_codex_initialization_order_and_read_only_methods(monkeypatch):
    events = []
    replies = {1: {}, 2: {}, 3: {}, 4: {}}

    class FakeProcess:
        def __init__(self, argv, **kwargs):
            assert "app-server" in argv
        def send(self, value):
            events.append(value)
        def response(self, value):
            assert events[-1]["id"] == value
            return replies[value]
        def close(self):
            events.append({"method": "closed"})

    monkeypatch.setattr(codex, "Process", FakeProcess)
    monkeypatch.setenv("CODEX_HOME", "/synthetic/private")
    codex.collect({"binary": "/synthetic/codex"})
    assert [event["method"] for event in events] == ["initialize", "initialized", "account/read",
                                                    "account/rateLimits/read", "model/list", "closed"]
    assert events[2]["params"] == {"refreshToken": False}


def test_real_subprocess_handshake_without_provider_or_auth(tmp_path, monkeypatch):
    child = tmp_path / "fake_codex.py"
    child.write_text('''import json, sys
for line in sys.stdin:
    req = json.loads(line)
    if "id" in req:
        print(json.dumps({"id":req["id"], "result":{"ok":True}}), flush=True)
''')
    process = common.Process([sys.executable, str(child)], env={}, timeout=3)
    try:
        for number in (1, 2, 3):
            process.send({"id": number, "method": "initialize", "params": {}})
            assert process.response(number) == {"ok": True}
    finally:
        process.close()
    assert process.process.poll() is not None


def test_runtime_and_declared_support_drift(tmp_path):
    runtime = tmp_path / "binary"
    runtime.write_text("synthetic runtime")
    cfg = {"binary": str(runtime), "runtime_files": [{"path": str(runtime),
                                                    "byte_sha256": common.file_hash(runtime)}]}
    assert common.verified_runtime(cfg) == common.digest(cfg["runtime_files"])
    runtime.write_text("changed")
    with pytest.raises(common.ProbeError, match="runtime_identity_mismatch"):
        common.verified_runtime(cfg)


def test_support_must_bind_real_reviewed_artifact_bytes(tmp_path):
    cfg = config()
    cfg["runtime_files"] = [{"path": "/synthetic", "byte_sha256": "f" * 64}]
    artifact = tmp_path / "review.txt"
    artifact.write_text("Synthetic fixture, never actual provider evidence")
    supp = {**support(), "provider": "codex", "model": "gpt-6-astra", "effort": "medium",
            "runtime_files_sha256": common.digest(cfg["runtime_files"]),
            "capability_sha256": common.digest(cfg["capability"]), "pricing_sha256": common.digest(cfg["pricing"]),
            "artifacts": [{"name": artifact.name, "byte_sha256": common.file_hash(artifact)}]}
    for key in ("current_subscription_endpoint_verified", "all_additional_charge_paths_excluded",
                "api_credentials_excluded", "native_control_enforcement_verified",
                "capacity_source_verified", "byte_token_upper_bound_verified"):
        supp[key] = True
    cfg["quota_key"] = "codex"
    supp.update(quota_key="codex", model_quota_mapping_verified=True)
    cfg["support"] = supp
    assert probe.support_for(cfg, tmp_path) == supp
    changed = copy.deepcopy(cfg)
    changed["support"]["all_additional_charge_paths_excluded"] = None
    with pytest.raises(common.ProbeError, match="support_proof_unavailable"):
        probe.support_for(changed, tmp_path)
    artifact.write_text("changed")
    with pytest.raises(common.ProbeError, match="support_evidence_mismatch"):
        probe.support_for(cfg, tmp_path)


def test_complete_probe_from_verified_snapshot(tmp_path, monkeypatch):
    """Actual copied scripts/interpreter + fake native RPC, strict V2 output."""
    import shutil

    from ukrainian_llm_eval.admission_command import invoke_admission

    account, usage, models = codex_values()
    replies = {"initialize": {}, "account/read": account, "account/rateLimits/read": usage, "model/list": models}
    native = tmp_path / "synthetic-codex"
    native.write_text(f"#!{sys.executable}\nimport json,sys\nreplies={replies!r}\n" + '''for line in sys.stdin:
    req=json.loads(line)
    if "id" in req:
        print(json.dumps({"id":req["id"],"result":replies[req["method"]]}),flush=True)
''')
    native.chmod(0o700)
    cfg = config()
    cfg.update(binary=str(native), quota_key="codex",
               runtime_files=[{"path": str(native), "byte_sha256": common.file_hash(native)}])
    cfg["entitlement"]["account_sha256"] = codex.normalize(account, usage, models, cfg["model"], cfg["effort"], "codex")
    artifact = tmp_path / "synthetic-review.txt"
    artifact.write_text("Deterministic fixture only; no provider readiness claimed.")
    cfg["support"] = {**support(), "provider": "codex", "model": cfg["model"], "effort": cfg["effort"],
        "runtime_files_sha256": common.digest(cfg["runtime_files"]),
        "capability_sha256": common.digest(cfg["capability"]), "pricing_sha256": common.digest(cfg["pricing"]),
        "artifacts": [{"name": artifact.name, "byte_sha256": common.file_hash(artifact)}],
        "quota_key": "codex", "model_quota_mapping_verified": True,
        **{key: True for key in ("current_subscription_endpoint_verified", "all_additional_charge_paths_excluded",
          "api_credentials_excluded", "native_control_enforcement_verified", "capacity_source_verified",
          "byte_token_upper_bound_verified")}}
    input_path = tmp_path / "frozen-input.json"
    input_path.write_bytes(common.canonical(cfg))
    executable = tmp_path / "python-runtime"
    shutil.copyfile(sys.executable, executable)
    executable.chmod(0o700)
    files = [(executable, "executable"), (PROBES / "native_probe.py", "script"), (input_path, "runtime_lock"),
             (artifact, "dependency")]
    files.extend((PROBES / name, "dependency") for name in
                 ("probe_common.py", "codex_status.py", "subscription_status.py", "native_agy_status.py"))
    spec = {"schema": "ukrainian-llm-eval.admission-command.v1", "runtime": "python-script-v1",
            "argv": [str(executable), str(PROBES / "native_probe.py"), str(input_path)],
            "declared_files": [{"path": str(path), "byte_sha256": common.file_hash(path), "role": role}
                               for path, role in files],
            "env_names": ["CODEX_HOME"], "timeout_seconds": 10, "stdin_max_bytes": 10000,
            "stdout_max_bytes": 10000, "stderr_max_bytes": 10000}
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "synthetic-home"))
    result = invoke_admission(spec, request())
    assert result["status"] == "success"
    output = common.parse(result["stdout"])
    assert output["schema"] == "ukrainian-llm-eval.admission-result.v2"
    assert output["entitlement"]["state"]["account_sha256"] == cfg["entitlement"]["account_sha256"]
    assert b"synthetic-account" not in result["stdout"]
    assert b"synthetic-review" not in result["stdout"]


def test_http_same_bearer_then_owned_native_status(monkeypatch):
    calls = []
    values = agy_values()
    def fetch(url, token, **kwargs):
        calls.append((url, token))
        return values[0]
    def owned(config, token, reader, requested_at, diagnostics):
        assert token == "synthetic-secret"
        assert common.timestamp(requested_at) <= common.timestamp(common.utcnow())
        return reader(token), values[1], values[2], common.utcnow()
    monkeypatch.setenv("ADMISSION_BEARER_TOKEN", "synthetic-secret")
    monkeypatch.setattr(subscriptions, "provider_json", fetch)
    monkeypatch.setattr(agy, "collect", owned)
    assert subscriptions.collect_agy({})[:3] == values
    assert calls == [(subscriptions.USERINFO, "synthetic-secret")]


def test_native_diagnostic_redacts_error_text_and_unknown_method():
    process = object.__new__(common.Process)
    process.diagnostics = []
    process.diagnostic("received", {"id": 3, "method": "synthetic-secret", "error": {
        "code": -32001, "message": "synthetic-secret", "data": {"token": "synthetic-secret"}}})
    assert process.diagnostics == [{"direction": "received", "method": "unrecognized", "id": 3,
                                    "error_code": -32001, "has_result": False}]


def test_failed_status_cli_does_not_emit_secret(tmp_path):
    import subprocess

    malformed = tmp_path / "secret-input.json"
    malformed.write_text('{"secret": "synthetic-secret"}')
    result = subprocess.run([sys.executable, str(PROBES / "native_probe.py"), str(malformed)],
                            input=b"", capture_output=True, timeout=5, check=False)
    assert result.returncode == 1
    assert result.stdout == b""
    assert result.stderr == b"probe_failed\n"


def test_native_user_principal_preserved_without_api_credentials(monkeypatch):
    monkeypatch.setenv("USER", "synthetic-principal")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "synthetic-secret")
    env = common.child_env()
    assert env["USER"] == "synthetic-principal"
    assert "ANTHROPIC_API_KEY" not in env


def test_status_stage_survives_failure_without_endpoint_or_secret(monkeypatch):
    diagnostics = []
    monkeypatch.setenv("ADMISSION_BEARER_TOKEN", "synthetic-secret")
    monkeypatch.setattr(subscriptions, "provider_json", lambda *a, **k: common.fail("provider_http_401"))
    with pytest.raises(common.ProbeError, match="provider_http_401"):
        subscriptions.status_read("identity", subscriptions.USERINFO, "synthetic-secret", diagnostics)
    assert diagnostics == [{"stage": "identity", "state": "started"}]



def agy_provision_fixture(tmp_path):
    home = tmp_path / "provisioned"
    home.mkdir(mode=0o700)
    (home / ".gemini").mkdir(mode=0o700)
    path = home / agy.AUTH_PATH
    path.parent.mkdir(mode=0o700)
    path.write_bytes(common.canonical({"auth_method": "consumer", "token": {
        "access_token": "synthetic-access", "refresh_token": "synthetic-refresh",
        "expiry": (datetime.now(UTC) + timedelta(hours=1)).isoformat(), "token_type": "Bearer"}}))
    path.chmod(0o600)
    binary = tmp_path / "native"
    binary.write_text("synthetic-runtime")
    return {"native_home": str(home), "binary": str(binary)}, path


def test_agy_provision_strips_refresh_and_preserves_original(tmp_path, monkeypatch):
    cfg, source = agy_provision_fixture(tmp_path)
    original = source.read_bytes()
    target_home = tmp_path / "isolated"
    target_home.mkdir()
    _, _, target, _ = agy.provision(cfg, "synthetic-access", target_home)
    assert "refresh_token" not in common.parse(target.read_bytes())["token"]
    assert source.read_bytes() == original
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", "ambient")
    monkeypatch.setenv("ADMISSION_BEARER_TOKEN", "synthetic-access")
    monkeypatch.setenv("HTTPS_PROXY", "ambient")
    env = agy.environment(target_home)
    assert env["HOME"] == str(target_home)
    assert not {"GOOGLE_APPLICATION_CREDENTIALS", "ADMISSION_BEARER_TOKEN", "HTTPS_PROXY"} & env.keys()


@pytest.mark.parametrize("mutation", [
    lambda v: v["token"].update(access_token="other"),
    lambda v: v["token"].update(expiry="2000-01-01T00:00:00Z"),
    lambda v: v["token"].update(expiry=None),
    lambda v: v["token"].update(unknown_auth="unknown"),
    lambda v: v.update(auth_method="unknown"),
])
def test_agy_provision_rejects_stale_or_unsupported_credentials(tmp_path, mutation):
    cfg, source = agy_provision_fixture(tmp_path)
    value = common.parse(source.read_bytes())
    mutation(value)
    source.write_bytes(common.canonical(value))
    with pytest.raises(common.ProbeError):
        agy.provision(cfg, "synthetic-access", tmp_path / "isolated")


@pytest.mark.parametrize("drift", [None, "credential", "runtime", "timeout"])
def test_agy_owned_collection_reaps_and_rejects_drift(tmp_path, monkeypatch, drift):
    cfg, _source = agy_provision_fixture(tmp_path)
    values = agy_values()
    state = {"closed": False, "calls": []}
    class Child:
        def __init__(self, binary, home, workspace, deadline):
            state["home"] = home
            assert set(common.parse((home / agy.AUTH_PATH).read_bytes())["token"]) == {"access_token", "expiry", "token_type"}
        def remaining(self):
            if drift == "timeout":
                common.fail("native_timeout")
        def owned(self): pass
        def drain(self, wait=0): pass
        def ports(self): return {("127.0.0.1", 12345)}
        def rpc(self, endpoint, method, body):
            state["calls"].append((method, body))
            if method == "RetrieveUserQuotaSummary": return values[2]
            if drift == "credential": (state["home"] / agy.AUTH_PATH).write_text("changed")
            if drift == "runtime": Path(cfg["binary"]).write_text("changed")
            return values[1]
        def close(self): state["closed"] = True
    monkeypatch.setattr(agy, "OwnedNative", Child)
    if drift:
        with pytest.raises(common.ProbeError):
            agy.collect(cfg, "synthetic-access", lambda _: values[0], common.utcnow())
    else:
        result = agy.collect(cfg, "synthetic-access", lambda _: values[0], common.utcnow())
        assert result[:3] == values
        assert state["calls"][0] == ("RetrieveUserQuotaSummary", {"forceRefresh": True})
        assert state["calls"][1][0] == "GetUserStatus"
    assert state["closed"]
    assert not state["home"].exists()


def test_agy_real_child_timeout_is_reaped(tmp_path):
    import time
    child_script = tmp_path / "sleep-native"
    child_script.write_text(f"#!{sys.executable}\nimport time\ntime.sleep(30)\n")
    child_script.chmod(0o700)
    child = agy.OwnedNative(str(child_script), tmp_path, tmp_path, time.monotonic() - 1)
    try:
        with pytest.raises(common.ProbeError, match="native_timeout"):
            child.remaining()
    finally:
        child.close()
    assert child.process.poll() is not None


def test_agy_ports_only_owned_loopback_and_correct_ipv6(monkeypatch):
    import io
    from types import SimpleNamespace
    child = object.__new__(agy.OwnedNative)
    child.process = SimpleNamespace(pid=123)
    child.env = {}
    child.owned = lambda: None
    child.remaining = lambda: 5
    class Listing:
        def __init__(self, argv, **kwargs):
            assert argv[argv.index("-p") + 1] == "123"
            self.process = SimpleNamespace(stdin=io.BytesIO())
        def chunks(self): return [b"p123\nn127.0.0.1:12\nn[::1]:13\nn*:14\nn192.0.2.1:15\n"]
        def close(self): pass
    monkeypatch.setattr(agy, "Process", Listing)
    assert child.ports() == {("127.0.0.1", 12), ("[::1]", 13)}


def test_agy_rpc_requires_current_owned_endpoint_and_allowlisted_method():
    child = object.__new__(agy.OwnedNative)
    child.ports = lambda: {("127.0.0.1", 12)}
    for endpoint, method in [(("127.0.0.1", 13), "GetUserStatus"), (("127.0.0.1", 12), "RefreshToken")]:
        with pytest.raises(common.ProbeError, match="native_endpoint_rejected"):
            child.rpc(endpoint, method, {})


def test_agy_rpc_disables_proxy_and_rejects_redirect_response(monkeypatch):
    import io
    import urllib.request
    child = object.__new__(agy.OwnedNative)
    child.ports = lambda: {("[::1]", 12)}
    child.owned = lambda: None
    child.drain = lambda: None
    child.remaining = lambda: 5
    class Response(io.BytesIO):
        status = 200
        def __init__(self, body):
            super().__init__(body)
            self.headers = {}
        def geturl(self): return "https://example.invalid/redirect"
    class Opener:
        def open(self, request, **kwargs):
            assert request.full_url.startswith("https://[::1]:12/")
            assert request.get_header("Connect-protocol-version") == "1"
            assert request.get_header("Authorization") is None
            return Response(b"{}")
    def opener(*handlers):
        assert any(isinstance(h, urllib.request.ProxyHandler) and h.proxies == {} for h in handlers)
        assert any(isinstance(h, common.NoRedirect) for h in handlers)
        return Opener()
    monkeypatch.setattr(agy.urllib.request, "build_opener", opener)
    with pytest.raises(common.ProbeError, match="native_response_rejected"):
        child.rpc(("[::1]", 12), "GetUserStatus", {})



def native_input_support():
    supp = support()
    del supp["output_headroom_tokens"]
    del supp["output_headroom_verified"]
    supp.update(input_capacity_basis="native_usable_input", context_window_tokens=272000,
                effective_context_window_percent=95, native_usable_input_verified=True)
    return supp


def test_native_usable_input_exact_source_derivation_without_double_subtraction():
    cfg, supp = config(), native_input_support()
    cfg["capability"]["context_input_tokens"] = 258400
    cfg["capability"]["max_output_tokens"] = 1000000  # Independent supported-output semantics.
    assert probe.initial_capacity(cfg["capability"], supp) == (50, 200, 258400)
    cfg["capability"]["context_input_tokens"] += 1
    with pytest.raises(common.ProbeError, match="native_input_capacity_invalid"):
        probe.initial_capacity(cfg["capability"], supp)


@pytest.mark.parametrize("percent", [None, 0, 101, True, 95.0])
def test_native_usable_input_rejects_unknown_or_invalid_percent(percent):
    supp = native_input_support()
    supp["effective_context_window_percent"] = percent
    with pytest.raises(common.ProbeError):
        probe.initial_capacity(config()["capability"], supp)


@pytest.mark.parametrize("field,value", [("output_headroom_tokens", 400), ("output_headroom_verified", True)])
def test_native_input_cannot_mix_combined_window_fields(field, value):
    supp = native_input_support()
    supp[field] = value
    with pytest.raises(common.ProbeError, match="input_capacity_basis_conflict"):
        probe.initial_capacity(config()["capability"], supp)


def test_native_input_semantics_need_reviewed_source_and_explicit_basis():
    supp = native_input_support()
    supp["native_usable_input_verified"] = False
    with pytest.raises(common.ProbeError, match="support_proof_unavailable"):
        probe.initial_capacity(config()["capability"], supp)
    for basis in (None, "unknown"):
        supp["input_capacity_basis"] = basis
        with pytest.raises(common.ProbeError, match="input_capacity_basis_unknown"):
            probe.initial_capacity(config()["capability"], supp)
    supp = support()
    supp["effective_context_window_percent"] = 95
    with pytest.raises(common.ProbeError, match="input_capacity_basis_conflict"):
        probe.initial_capacity(config()["capability"], supp)



@pytest.mark.parametrize("name", ["gpt-6-astra", "GPT-6-ASTRA", "GPT-6-Astra display"])
def test_codex_all_matching_model_limits_apply(name):
    values = codex_values()
    values[2]["data"][0]["displayName"] = "GPT-6-Astra display"
    extra = copy.deepcopy(values[1]["rateLimitsByLimitId"]["codex"])
    extra.update(limitName=name, primary={"usedPercent": 100})
    values[1]["rateLimitsByLimitId"]["extra"] = extra
    with pytest.raises(common.ProbeError, match="quota_exhausted"):
        codex.normalize(*values, "gpt-6-astra", "medium", "codex")


def test_codex_ordinary_quota_cannot_be_replaced_by_selected_extra():
    values = codex_values()
    values[1]["rateLimitsByLimitId"]["extra"] = copy.deepcopy(values[1]["rateLimitsByLimitId"]["codex"])
    with pytest.raises(common.ProbeError, match="model_quota_unknown"):
        codex.normalize(*values, "gpt-6-astra", "medium", "extra")


def test_codex_known_other_catalog_bindings_can_exclude_other_model_limits():
    values = codex_values()
    values[2]["data"].extend([{"model": "gpt-5.3-codex-spark", "displayName": "GPT-5.3-Codex-Spark"},
                               {"model": "gpt-5.6-luna", "displayName": "GPT-5.6-Luna"}])
    for key, name, slug in [("spark", "GPT-5.3-Codex-Spark", None), ("reserve", "gpt-reserve", "gpt-5.6-luna")]:
        values[1]["rateLimitsByLimitId"][key] = {"limitName": name, "normalModelSlug": slug,
                                               "primary": {"usedPercent": 100}}
    assert codex.normalize(*values, "gpt-6-astra", "medium", "codex")
    values[1]["rateLimitsByLimitId"]["reserve"]["normalModelSlug"] = "gpt-6-astra"
    values[1]["rateLimitsByLimitId"]["reserve"]["planType"] = "pro"
    values[1]["rateLimitsByLimitId"]["reserve"]["credits"] = {"hasCredits": False, "unlimited": False}
    with pytest.raises(common.ProbeError, match="quota_exhausted"):
        codex.normalize(*values, "gpt-6-astra", "medium", "codex")


@pytest.mark.parametrize("extra", [
    {}, {"limitName": "unknown"}, {"normalModelSlug": "unknown", "limitName": "gpt-6-astra"},
    {"normalModelSlug": "gpt-6-astra", "limitName": "other-model"},
])
def test_codex_ambiguous_extra_limits_fail_closed(extra):
    values = codex_values()
    values[2]["data"].append({"model": "other-model"})
    values[1]["rateLimitsByLimitId"]["extra"] = extra
    with pytest.raises(common.ProbeError, match="model_quota_unknown"):
        codex.normalize(*values, "gpt-6-astra", "medium", "codex")



def test_codex_positive_extra_does_not_override_ordinary_exhaustion():
    values = codex_values()
    extra = copy.deepcopy(values[1]["rateLimitsByLimitId"]["codex"])
    extra["limitName"] = "gpt-6-astra"
    values[1]["rateLimitsByLimitId"]["extra"] = extra
    assert codex.normalize(*values, "gpt-6-astra", "medium", "codex")
    values[1]["rateLimitsByLimitId"]["codex"]["primary"]["usedPercent"] = 100
    with pytest.raises(common.ProbeError, match="quota_exhausted"):
        codex.normalize(*values, "gpt-6-astra", "medium", "codex")



@pytest.mark.parametrize("field", ["hasCredits", "unlimited"])
@pytest.mark.parametrize("value", ["missing", None, True, 0, 1, "false", "true", {}, []])
def test_codex_selected_extra_requires_explicit_false_credit_flags(field, value):
    values = codex_values()
    extra = copy.deepcopy(values[1]["rateLimitsByLimitId"]["codex"])
    extra["limitName"] = "gpt-6-astra"
    if value == "missing":
        del extra["credits"][field]
    else:
        extra["credits"][field] = value
    values[1]["rateLimitsByLimitId"]["extra"] = extra
    with pytest.raises(common.ProbeError, match="paid_fallback_unknown"):
        codex.normalize(*values, "gpt-6-astra", "medium", "codex")


@pytest.mark.parametrize("credits", [None, {}, True, False, []])
def test_codex_selected_extra_rejects_unknown_credit_record(credits):
    values = codex_values()
    extra = copy.deepcopy(values[1]["rateLimitsByLimitId"]["codex"])
    extra.update(limitName="gpt-6-astra", credits=credits)
    values[1]["rateLimitsByLimitId"]["extra"] = extra
    with pytest.raises(common.ProbeError, match="paid_fallback_unknown"):
        codex.normalize(*values, "gpt-6-astra", "medium", "codex")


def test_codex_selected_extra_accepts_both_explicit_false_credit_flags():
    values = codex_values()
    extra = copy.deepcopy(values[1]["rateLimitsByLimitId"]["codex"])
    extra.update(limitName="gpt-6-astra", credits={"hasCredits": False, "unlimited": False})
    values[1]["rateLimitsByLimitId"]["extra"] = extra
    assert codex.normalize(*values, "gpt-6-astra", "medium", "codex") == common.digest(
        {"provider": "openai-chatgpt", "account_id": "synthetic-account"})
