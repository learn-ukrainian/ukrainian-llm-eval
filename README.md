# Ukrainian LLM Eval

Reproducible evaluation of **Ukrainian language** models and agents, with optional reference tools.

This project is under development toward its first release. It does not yet publish a complete model leaderboard. Track the [results TL;DR, leaderboards and training-data lessons](docs/results.md). Follow the [release epic](https://github.com/learn-ukrainian/ukrainian-llm-eval/issues/1).

The engine supports ZNO/NMT multiple-choice and matching questions, ULP proficiency questions, and UA-GEC correction with separate reference custody, preserved execution evidence, native Claude, Kimi, AGY Gemini, controlled Codex execution, Cursor Agent subscription routes, Gemma through native OpenCode/OpenRouter, plus compatible chat-completions endpoints. UA-GEC scoring uses a separately built offline Docker runtime. Additional native adapters and the public evaluation remain tracked work. No other exam subjects are planned.

The [first-study preparation](docs/first-study.md) records the selected model matrix,
complete source denominators, concrete per-suite limits and remaining launch checks.

## Development installation

Requires Python 3.11 or newer and `uv`. Validation targets Linux and macOS; Windows behavior is unverified. From a clean clone:

```sh
uv sync --locked --no-install-project --extra dev
uv sync --locked --no-build-isolation --offline --extra dev
.venv/bin/python -m ukrainian_llm_eval --help
.venv/bin/python -m pytest
.venv/bin/python -m ruff check src tests
.venv/bin/python -m build --no-isolation
```

Provider runs require your own authorized CLI subscription or endpoint credentials. Running tests does not invoke paid models. Do not commit credentials, grading keys, raw provider logs or retrievals.

The [AGY runbook](docs/native-agy.md) covers subscription-only Gemini execution
at low, medium and high effort, with or without Sources MCP, including native
tool restrictions and the unverified effective output-token cap.

The [Cursor runbook](docs/native-cursor.md) covers headless `cursor-agent`
subscription runs (including `cursor-grok-4.6-high`), workspace isolation
limits, and Sources MCP mirroring.

The [Kimi runbook](docs/native-kimi.md) explains private subscription provisioning
and execution with or without Sources MCP. Kimi results identify the requested
subscription route; its CLI does not attest the underlying backend model.
The [OpenCode runbook](docs/native-opencode.md) explains the restricted Gemma/OpenRouter route and its request-level spending gate.

The [Codex runbook](docs/native-codex.md) covers the paired reference-only and legacy closed-book native
routes, local control receipts and private runtime provisioning. Live admission
and backend-model attestation remain separate gates.
The [Responses API runbook](docs/responses-http.md) covers DeepSeek's stateless
HTTP route, including complete tool history and reasoning-inclusive output caps.

## Paid direct API runs (Anthropic, Gemini, OpenAI)

`api_anthropic` (Messages API), `api_gemini` (Gemini Developer Interactions API) and `api_openai` (Responses API) are closed-book adapters with fixed per-call settings, one synchronous request at a time. Install their locked SDKs with `uv sync --locked --no-install-project --extra dev --extra api && uv sync --locked --no-build-isolation --offline --extra dev --extra api`. The SDKs read their standard environment variables (`ANTHROPIC_API_KEY`, `GEMINI_API_KEY` or `GOOGLE_API_KEY`, and `OPENAI_API_KEY`). Key handling stays inside the SDK.

A configuration uses the usual `zno-nmt.config.v1` fields with `"adapter": "anthropic-api"`, `"gemini-api"` or `"openai-api"`, `"tools": []`, and optional `"temperature"`. For Claude Opus 5.5, omit `temperature` to record a null value. `max_output_tokens` also bounds thinking or reasoning. Example `.runtime/api/opus.json`:

```json
{"schema": "zno-nmt.config.v1", "adapter": "anthropic-api", "model": "claude-opus-5-5", "effort": "high",
 "max_output_tokens": 4096, "timeout_seconds": 300, "max_tool_calls": 20, "repeats": 1,
 "tools": [], "corpus_id": null, "provider": null}
```

Add `--dry-run` to print the request count, offline cost estimate (`estimated_usd`) and spending ceiling (`estimated_usd_upper_bound`) without a key or a call. The estimate uses about one token per two UTF-8 bytes of each request and its full `max_output_tokens` allowance. A paid run refuses before any request if the ceiling exceeds `--max-usd`. With built-in `gpt-6.2-sol` pricing, each request's estimate uses short rates through 272,000 estimated input tokens and long rates above that. The ceiling uses 922,000 input tokens per request and long rates ($4 input and $15 output per million tokens), shown in `budget_input_tokens` (total across requests) and `usd_per_mtok`. The adapters also include list prices for `claude-opus-5-5`, `claude-sonnet-5-5` and `gpt-6.1-sol`. Other models need `"usd_per_mtok": {"input": …, "output": …}`. One command per provider runs a segmented suite:

```sh
.venv/bin/python -m ukrainian_llm_eval.api_anthropic --config .runtime/api/opus.json \
  --questions .runtime/ulp/questions.json --segment-plan .runtime/ulp/segments.json \
  --out-dir .runtime/api/ulp-opus-r1 --max-usd 30
.venv/bin/python -m ukrainian_llm_eval.api_openai --config .runtime/api/sol.json \
  --questions .runtime/ulp/questions.json --segment-plan .runtime/ulp/segments.json \
  --out-dir .runtime/api/ulp-sol-r1 --max-usd 15
```

Use a segment plan. Anthropic structured output allows at most 16 union-typed answers per request, and a request over that limit is refused before any call. Every request gets a row in `rows/` with the model, settings, token usage and estimated cost, even when its answer fails. Malformed response data fails only its own row: a token count above 2^53 − 1 is invalid usage, and a response that UTF-8 JSON cannot hold (a lone surrogate) is kept losslessly as ASCII-escaped JSON in an `api_response_unencodable` evidence event. Each repeat is reassembled into `runs/repeat-NNN.json` and an evidence attempt in `evidence/`. Score them as usual with `score --run` or `score-gec --run-evidence-dir DIR/evidence --attempt-id repeat-001`. The `run` and `pair` commands also accept these configurations, but only with a per-trial cap, `"max_usd_per_trial"`. Requests are never retried: the SDK retry is off, so a retry cannot create a second paid request.

### Gemini 4 Neon

Use the configuration above with `"adapter": "gemini-api"`, `"model": "gemini-4-neon"` and `"effort": "high"`. The adapter uses `google-genai==3.8.0` for one stateless `POST /v1/interactions` with schema-constrained JSON. Automatic continuation, retries, redirects, cache writes and tools are disabled. Google can still read implicit cache entries. `timeout_seconds` sets the SDK transport timeout for connection, pool, write and read operations. The adapter refuses SDK debug mode because it logs request headers. [Interactions v1 reference](https://aistudio.google.com/api-reference/interactions-api?api-version=v1) · [Structured output](https://aistudio.google.com/docs/structured-output) · [Long decode and continuation](https://aistudio.google.com/docs/long-decode)

```sh
.venv/bin/python -m ukrainian_llm_eval.api_gemini --config .runtime/api/neon.json \
  --questions .runtime/ulp/questions.json --segment-plan .runtime/ulp/segments.json --dry-run
```

The dry run prices its UTF-8 byte-based input estimate and full combined output allowance at $3 and $15 per million tokens, respectively. Budget checks use a separate ceiling. Given a configured output limit of `O` tokens, the most expensive allocation of the 1,048,576-token shared context is `O` thinking plus visible output tokens and `1,048,576 - O` input tokens. The maximum synchronous limit of 65,536 gives a ceiling of $3.932160 per request at standard list prices. The configured limit of 4,096 in the example gives $3.194880. The suite sums the ceiling across all segments and repeats and checks `--max-usd` and any `max_usd_per_trial` before client creation. [Neon limits and standard rates](https://aistudio.google.com/docs/models/gemini-4-neon) · [Combined thinking and output limit](https://aistudio.google.com/docs/thinking#token-limits)

The receipt reports a conservative list-price equivalent, with cached input included once at full input price. Its `input_tokens` includes the `cached_input_tokens` subset. Its `output_tokens` sums `visible_output_tokens` and `thought_tokens` once each. The provider-reported `total_tokens` is retained separately. The ceiling applies to tokens at documented rates. Actual invoices and live model behavior require production evidence.

## Evaluation boundaries

A candidate receives questions, while the separate scorer receives the answer key. Hiding a key does not prove public questions were unseen during training. Live Sources MCP is optional; changing reference content limits exact reproducibility. The evaluator does not host, back up or publish that service.

Scores concern the selected tasks and datasets. They do not certify overall fluency or a CEFR level. Requested effort and verified effective effort are distinct, and unsupported tool access is recorded rather than simulated.

See [benchmark preparation and scoring](docs/benchmarks.md), [running an exam](docs/running.md), [segmented research execution](docs/research-scheduling.md), [the delivery plan](docs/delivery-plan.md), [contributing](CONTRIBUTING.md), [security](SECURITY.md) and [release procedure](docs/releasing.md). Code is MIT licensed; datasets and reference material retain their own rights.
