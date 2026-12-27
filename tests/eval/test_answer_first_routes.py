"""Captured stdin from fake native binaries on the six historical route labels (#69).

The labels are the offline compatibility fixtures recorded in #9178; they do
not authorize a live route. Only credential and control probes are replaced.
"""
from __future__ import annotations

import base64
import hashlib
import json
import sys

import pytest
from answer_first_fixtures import wire_responses
from test_native_codex import _probe
from test_physical_json_framing import TASKS, task_fixture

from ukrainian_llm_eval import adapters, codex_reference, native_agy, native_codex, native_cursor, runner
from ukrainian_llm_eval.evidence import EvidenceStore
from ukrainian_llm_eval.execution import execute_attempt

ROUTES = [("codex", "gpt-6.1-sol"), ("codex", "gpt-6-luna"), ("agy", "gemini-3.8-flash-high"),
          ("cursor", "grok-4.7"), ("claude", "claude-sonnet-5-5"), ("claude", "claude-opus-5-5")]
# A frozen synthetic five-tool catalog; no live Sources discovery is involved.
TOOLS = ["verify_words", "verify_stress", "query_pravopys", "search_style_guide", "search_text"]
LISTING = [{"name": name, "inputSchema": {"type": "object"}, "description": "Synthetic reference " + name}
           for name in reversed(TOOLS)] + [{"name": "not_configured", "inputSchema": {"type": "object"}}]


def fake_binary(tmp_path, adapter, model, answers, *, wire=None):
    capture = tmp_path / "stdin.bin"
    schema_capture = tmp_path / "schema.json"
    binary = tmp_path / "candidate-fixture"
    script = '''
import hashlib, json, os, shlex, sys
from pathlib import Path
stdin = sys.stdin.buffer.read()
Path(CAPTURE).write_bytes(stdin)
argv = sys.argv[1:]
# A pair refuses to reuse one native session.
SESSION = 'fixture-' + str(os.getpid())
# Capture the actual child Sources configuration while its workspace exists.
if ADAPTER == 'claude':
    sources = json.loads(Path(argv[argv.index('--mcp-config')+1]).read_text())['mcpServers']
elif ADAPTER == 'agy':
    path = Path(os.environ['HOME'])/'.gemini/config/mcp_config.json'
    sources = json.loads(path.read_text())['mcpServers'] if path.exists() else {}
elif ADAPTER == 'cursor':
    path = Path.cwd()/'.cursor/mcp.json'
    sources = json.loads(path.read_text())['mcpServers'] if path.exists() else {}
else:
    sources = {'sources': True} if any(arg.startswith('mcp_servers.sources.args=') for arg in argv) else {}
Path(CAPTURE).with_suffix('.sources.json').write_text(json.dumps(sources))
def emit(value):
    print(json.dumps(value, ensure_ascii=False))
schema = None
if '--json-schema' in argv:
    val = argv[argv.index('--json-schema') + 1]
    schema = json.loads(val) if ADAPTER == 'claude' else json.loads(Path(val).read_text())
elif '--output-schema' in argv:
    schema = json.loads(Path(argv[argv.index('--output-schema') + 1]).read_text())
if schema is not None:
    Path(SCHEMA_CAPTURE).write_text(json.dumps(schema))
raw = json.dumps(WIRE, ensure_ascii=False)
if ADAPTER == 'claude':
    prompt = stdin.decode()
    emit({'type':'system','subtype':'init','model':MODEL,'session_id':SESSION,
          'tools':['StructuredOutput'] + (['mcp__sources__'+name for name in TOOLS] if 'TRUSTED REFERENCE CATALOG' in prompt else [])})
    emit({'type':'assistant','session_id':SESSION,'message':{'model':MODEL,'content':[
          {'type':'tool_use','name':'StructuredOutput','input':WIRE}]}})
    emit({'type':'result','session_id':SESSION,'structured_output':WIRE,'is_error':False})
elif ADAPTER == 'agy':
    hooks=json.loads((Path(os.environ['HOME'])/'.gemini/config/hooks.json').read_text())
    command=hooks['evaluator-gate']['PreToolUse'][0]['hooks'][0]['command']
    gate=Path(shlex.split(command)[-1])
    gate.with_suffix('.jsonl').write_text(json.dumps({'call':{'name':'finish','args':WIRE},'decision':'allow','count_before':0},ensure_ascii=False)+'\\n')
    emit({'event':'init','init':{'model':MODEL,'agent':'ukrainian-eval-reference-only','json_schema':schema}})
    for i,kind in enumerate(('user_input','finish')):
        emit({'event':'step_update','step_update':{'conversation_id':SESSION,'step_index':i,'state':'DONE','step_type':kind}})
    emit({'event':'result','result':{'conversation_id':SESSION,'num_turns':1,'status':'SUCCESS',
          'structured_output':WIRE,'json_schema':schema,'usage':{'input_tokens':1,'output_tokens':1,'total_tokens':2}}})
elif ADAPTER == 'codex':
    Path(argv[argv.index('--output-last-message')+1]).write_text(raw)
    for arg in argv:
        if arg.startswith('mcp_servers.sources.args='):
            config=json.loads(Path(json.loads(arg.split('=',1)[1])[-1]).read_text())
            canonical=json.dumps(config['schemas'],ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()
            Path(config['journal']).write_text(json.dumps({'event':'ready','tools_sha256':hashlib.sha256(canonical).hexdigest(),
                'server_sha256':config['server_sha256'],'note':'a\u0085b\u2028c\u2029d'},ensure_ascii=False)+'\\n')
    emit({'type':'thread.started','thread_id':SESSION})
    emit({'type':'turn.started'})
    emit({'type':'item.completed','item':{'type':'agent_message','text':raw}})
    emit({'type':'turn.completed','usage':{'input_tokens':1,'output_tokens':1}})
else:
    emit({'type':'system','subtype':'init','apiKeySource':'login','session_id':SESSION,'model':MODEL})
    emit({'type':'assistant','session_id':SESSION,'message':{'role':'assistant','content':[{'type':'text','text':raw}]}})
    emit({'type':'result','subtype':'success','is_error':False,'session_id':SESSION,'result':raw})
'''
    # Test constants are injected, not a prompt builder's return value.
    value = wire_responses(answers) if wire is None else wire
    header = (f"ADAPTER={adapter!r}\nMODEL={model!r}\nWIRE={value!r}\n"
              f"TOOLS={TOOLS!r}\n"
              f"CAPTURE={str(capture)!r}\nSCHEMA_CAPTURE={str(schema_capture)!r}\n")
    script = script.replace("'ukrainian-eval-reference-only'", repr(native_agy.PROFILE_NAME))
    binary.write_text("#!" + sys.executable + "\n" + header + script)
    binary.chmod(0o700)
    return binary, capture, schema_capture


def config(adapter, model, binary):
    value = {"schema": "zno-nmt.config.v1", "adapter": adapter, "model": model, "effort": "high",
             "timeout_seconds": 15, "max_output_tokens": 8192, "max_tool_calls": 20, "repeats": 1,
             "tools": TOOLS, "corpus_id": "synthetic"}
    if adapter == "codex":
        value.update(codex_bin=str(binary), codex_tool_policy="reference-only", provider=native_codex.CODEX_PROVIDER)
    elif adapter == "agy":
        value.update(agy_bin=str(binary), provider=native_agy.PROVIDER)
    elif adapter == "cursor":
        value.update(cursor_bin=str(binary), provider=native_cursor.CURSOR_PROVIDER)
    else:
        value.update(claude_bin=str(binary))
    return value


def mock_probes(monkeypatch, tmp_path, binary):
    binary_hash = hashlib.sha256(binary.read_bytes()).hexdigest()
    monkeypatch.setattr(adapters, "_mcp_list_tools", lambda *_: (LISTING, "d" * 64))
    monkeypatch.setattr(adapters, "_claude_capabilities", lambda *_a, **_k: (str(binary), "fixture"))
    monkeypatch.setattr(native_agy, "_credential", lambda *_: b"synthetic-test-only")
    monkeypatch.setattr(native_agy, "_binary", lambda *_: (str(binary), binary_hash))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USER", "fixture-user")
    monkeypatch.setattr(native_cursor, "_assert_no_global_mcp", lambda: None)
    monkeypatch.setattr(native_cursor, "_assert_login", lambda *_: None)
    monkeypatch.setattr(native_cursor, "_probe_cli", lambda *_: native_cursor._CliProbe(str(binary), binary, binary_hash, "fixture"))
    monkeypatch.setattr(native_codex, "_sanitized_chatgpt_auth", lambda *_: b'{"auth_mode":"chatgpt"}')
    monkeypatch.setattr(codex_reference, "bridge_command", lambda: binary)
    def prepare(value, condition, *_args):
        schemas = adapters.reference_catalog(LISTING, value["tools"])
        receipt = {"schemas": schemas, "source_server_sha256": "d" * 64}
        return value, tmp_path, _probe(str(binary)), {}, {}, receipt
    monkeypatch.setattr(codex_reference, "prepare", prepare)


def run_route(adapter, model, root, monkeypatch, task, condition, checklist, *, wire=None):
    """Run one real dispatch; return packet, answers, result, events and captured files."""
    packet, _key, answers, _score = task_fixture(task)
    root.mkdir()
    binary, capture, schema = fake_binary(root, adapter, model, answers, wire=wire)
    mock_probes(monkeypatch, root, binary)
    if condition == "closed-book":
        def forbidden(*_args, **_kwargs):
            pytest.fail("closed-book contacted Sources")
        monkeypatch.setattr(adapters, "_mcp_list_tools", forbidden)
        monkeypatch.setattr(adapters, "_mcp_call", forbidden)
    attempt = EvidenceStore(root / "evidence").start({"denominator": len(answers)})
    result = runner.run_exam(packet, config(adapter, model, binary), condition, evidence=attempt.append,
                             sources_url="https://reference.invalid/mcp" if condition == "sources" else None,
                             preflight_checklist=checklist)
    attempt.finalize(result, status="completed" if result["status"] == "ok" else "failed")
    log = (root / "evidence/attempts" / attempt.id / "events.jsonl").read_text(encoding="utf-8")
    events = [json.loads(line) for line in log.rstrip("\n").split("\n")]
    return packet, answers, result, {event["kind"]: event["payload"] for event in events}, capture, schema


def expected_stdin(adapter, prompt):
    if adapter != "agy":
        return prompt.encode()
    # Independently written AGY transport frame; any extra instruction byte fails.
    return ('{"event":"user","message":{"content":' + json.dumps(prompt, ensure_ascii=False) + "}}\n").encode()


@pytest.mark.parametrize("task", TASKS)
@pytest.mark.parametrize("condition", ["closed-book", "sources"])
@pytest.mark.parametrize("checklist", [False, True], ids=["study", "preflight"])
def test_72_captured_submissions_share_one_logical_prompt(task, condition, checklist, tmp_path, monkeypatch):
    """12 cells x 6 routes = 72. Catches a hidden route suffix or an unbound mode."""
    assert len(ROUTES) == 6 and len(TASKS) * 2 * 2 * len(ROUTES) == 72
    reference = None
    for index, (adapter, model) in enumerate(ROUTES):
        packet, answers, result, events, capture, schema = run_route(
            adapter, model, tmp_path / str(index), monkeypatch, task, condition, checklist)
        assert result["status"] == "ok", (adapter, result)
        assert result["responses"] == answers
        prompt = events["prompt"]
        stdin = capture.read_bytes()
        assert stdin == expected_stdin(adapter, prompt["text"])
        assert events["candidate_submission"] == {"stdin": stdin.decode(), "sha256": hashlib.sha256(stdin).hexdigest()}
        assert prompt["sha256"] == hashlib.sha256(prompt["text"].encode()).hexdigest()
        assert prompt["response_schema"] == adapters.response_schema(packet, answer_first=True)
        if schema.exists():
            assert json.loads(schema.read_text()) == prompt["response_schema"]
        for record in (events["trial_input"], prompt, result["identity"]):
            assert (record["output_mode"], record["preflight_checklist"]) == ("answer-first", checklist)
        reference = reference or prompt
        assert prompt == reference
        child_sources = json.loads(capture.with_suffix(".sources.json").read_text())
        catalog = adapters.reference_catalog(LISTING, TOOLS) if condition == "sources" else []
        assert bool(child_sources) == (condition == "sources")
        assert prompt["reference_catalog_sha256"] == adapters.digest(catalog)
        assert (adapters.canonical(catalog) in prompt["text"]) or not catalog
        assert "not_configured" not in prompt["text"]
        assert ("This is a tool preflight" in prompt["text"]) == (checklist and condition == "sources")
        if condition == "sources":
            assert "without any reference-tool call fails" in prompt["text"]
            assert "MUST call verify_stress on every listed option word" in prompt["text"]


@pytest.mark.parametrize("adapter,model", ROUTES)
@pytest.mark.parametrize("task", TASKS)
def test_failed_attempt_keeps_raw_explanation_and_never_salvages_answer(adapter, model, task, tmp_path, monkeypatch):
    answers = task_fixture(task)[2]
    wire = wire_responses(answers, "  Лишіть це пояснення.\nПравильна відповідь інша.  ")
    for envelope in wire["responses"].values():
        envelope["answer"] = "invalid\nanswer"
    _packet, _answers, result, events, _capture, _schema = run_route(
        adapter, model, tmp_path / "run", monkeypatch, task, "closed-book", True, wire=wire)
    assert result["status"] == "failed"
    assert result["responses"] == dict.fromkeys(answers)
    assert events["trial_failure"] == result
    assert result["identity"]["output_mode"] == "answer-first" and result["identity"]["preflight_checklist"] is True
    native = [json.loads(line) for line in events["cli_result"]["stdout"].rstrip("\n").split("\n")]
    kept = {"codex": lambda: json.loads(events["cli_final_message"]["text"]),
            "cursor": lambda: json.loads(native[-1]["result"]),
            "claude": lambda: native[-1]["structured_output"],
            "agy": lambda: json.loads(events["agy_hook_receipts_raw"]["text"])["call"]["args"]}[adapter]()
    assert kept == wire


@pytest.mark.parametrize("adapter,model", ROUTES)
@pytest.mark.parametrize("task", TASKS)
def test_every_native_reader_keeps_literal_unicode_separators(adapter, model, task, tmp_path, monkeypatch):
    """Catches a stdout, hook or controller-journal reader that splits a JSON value (#72)."""
    explanation = "  до\u0085після\u2028далі\u2029кінець  "
    answers = task_fixture(task)[2]
    _packet, _answers, result, events, _capture, _schema = run_route(
        adapter, model, tmp_path / "run", monkeypatch, task, "sources", False, wire=wire_responses(answers, explanation))
    assert result["status"] == "ok", result
    assert result["responses"] == answers
    raw = events["cli_result"]["stdout"]
    assert explanation in raw


def test_omitted_checklist_is_the_study_prompt_and_changes_the_comparison(tmp_path):
    packet = task_fixture("nmt")[0]
    value = config("claude", ROUTES[4][1], tmp_path / "unused")
    catalog = adapters.reference_catalog(LISTING, TOOLS)
    study = adapters.submission_prompt(packet, value, "sources", catalog)
    assert study == adapters.submission_prompt(packet, value, "sources", catalog, preflight_checklist=False)
    assert study != adapters.submission_prompt(packet, value, "sources", catalog, preflight_checklist=True)
    assert runner._comparison(packet, value) != runner._comparison(packet, value, preflight_checklist=True)
    with pytest.raises(adapters.AdapterError, match="catalog"):
        adapters.submission_prompt(packet, value, "sources", None)


@pytest.mark.parametrize("intent", [None, 0, 1, "preflight"])
def test_non_boolean_checklist_is_rejected_before_preflight(intent, tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "preflight", lambda *_: pytest.fail("invalid intent reached preflight"))
    with pytest.raises(runner.ExamError, match="boolean"):
        runner.run_exam(task_fixture("nmt")[0], config("claude", ROUTES[4][1], tmp_path / "unused"), "closed-book",
                        preflight_checklist=intent)


@pytest.mark.parametrize("adapter,model", [ROUTES[2], ROUTES[3], ROUTES[4]])
@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_cut_utf8_finalizes_failed_attempt_with_lossless_private_evidence(
    adapter, model, stream, tmp_path, monkeypatch,
):
    """The real child reader must not discard preceding records or score a valid prefix."""
    packet, _, answers, _ = task_fixture("nmt")
    marker = "private-explanation-only"
    wire = wire_responses(answers, marker)
    binary, _, _ = fake_binary(tmp_path, adapter, model, answers, wire=wire)
    # Append a partial record to the real fixture output, after the complete answer.
    cut = b'{"detail":"\xe2\x82'
    with binary.open("a") as script:
        script.write(f"""
sys.stdout.flush()
sys.stderr.flush()
sys.{stream}.buffer.write({cut!r})
""")
    mock_probes(monkeypatch, tmp_path, binary)
    root = tmp_path / "private"
    result, _ = execute_attempt(packet, config(adapter, model, binary), "closed-book", root, attempt_id="cut")
    receipt = EvidenceStore(root).verify("cut")
    assert receipt["complete"] and receipt["terminal_status"] == "failed"
    assert result == receipt["result"] and result["status"] == "failed"
    assert result["failure_reason"] == "output_error"
    assert result["responses"] == dict.fromkeys(answers)
    assert marker not in json.dumps(result) and "raw_base64" not in json.dumps(result)
    log = root / "attempts/cut/events.jsonl"
    assert log.stat().st_mode & 0o077 == 0
    events = {e["kind"]: e["payload"] for e in map(json.loads, log.read_text().strip().split("\n"))}
    capture = events["cli_invalid_utf8"]
    assert capture["invalid_utf8_streams"] == [stream]
    raw = base64.b64decode(capture[stream + "_raw_base64"], validate=True)
    assert raw.endswith(cut) and stream not in capture
    if stream == "stdout":
        assert marker.encode() in raw
        assert capture["stderr"] == ""
    else:
        assert raw == cut and marker in capture["stdout"]
    if adapter == "agy":
        assert json.loads(events["agy_hook_receipts_raw"]["text"])["call"]["args"] == wire


def test_agy_truncated_hook_journal_is_private_and_never_scored(tmp_path, monkeypatch):
    adapter, model = ROUTES[2]
    packet, _, answers, _ = task_fixture("ulp")
    binary, _, _ = fake_binary(tmp_path, adapter, model, answers)
    with binary.open("a") as script:
        script.write(r"""
with gate.with_suffix('.jsonl').open('ab') as journal:
    journal.write(b'\xf0\x9f')
""")
    mock_probes(monkeypatch, tmp_path, binary)
    root = tmp_path / "attempts"
    result, _ = execute_attempt(packet, config(adapter, model, binary), "closed-book", root, attempt_id="hook")
    assert result["responses"] == dict.fromkeys(answers)
    assert EvidenceStore(root).verify("hook")["terminal_status"] == "failed"
    events = (root / "attempts/hook/events.jsonl").read_text().split("\n")
    raw, = [e["payload"] for e in map(json.loads, filter(None, events)) if e["kind"] == "agy_hook_receipts_raw"]
    assert base64.b64decode(raw["text_raw_base64"], validate=True).endswith(b"\xf0\x9f")
    assert "text_raw_base64" not in json.dumps(result)
