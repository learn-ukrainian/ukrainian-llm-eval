# Writing pilot

This is an offline acceptance path for 20 common prompts across four models.
It handles plain text separately from the exam, grading, research and Gemini
Interactions paths. A private capsule contains the ledger and one sealed
EvidenceStore attempt per sample. Keep its manifest, builder, fixture, raw
records and scores out of Git.

**Study execution is blocked.** The [native Opus 5.5 canary](admission.md#claude-opus-55-model-canary)
checks the selected account and the exact `claude-opus-5-5` stream separately
from the Opus quota. Only synthetic receipts have been tested. The CTO must
verify that the native process supplies the same organization UUID before it
can receive the probe prompt. A study plan can be frozen. Replay accepts only
fixture plans and local synthetic replies.

Before any study, the coordinator needs authenticated transport integration,
independent review of the final pilot head and a live native check binding the
exact model and account to an active subscription with paid fallback and
extra usage disabled, plus proof of the installed CLI's turn, retry, tool and
output controls. The coordinator must also supply independently verified
account, authorization, exact counter, fee and tariff evidence, the reviewed
builder landing and separate sealed checker receipt. The synthetic checks
cannot establish provider behavior, eligibility, price or model quality.

## Freeze and replay

Use the installed evaluator in a private working directory. Pick a new
capsule directory under an existing trusted parent. The command creates
the capsule with mode 0700. Keep the externally reviewed manifest digest
and returned raw seal separately.

```sh
ukrainian-llm-eval plan-writing --specification spec.json --builder builder.bin \
  --manifest plan.json --root pilot
ukrainian-llm-eval run-writing --manifest plan.json --manifest-sha256 "$PLAN_SHA" \
  --builder builder.bin --root pilot --fixture replies.json
ukrainian-llm-eval verify-writing --manifest plan.json --manifest-sha256 "$PLAN_SHA" \
  --builder builder.bin --root pilot --raw-seal-sha256 "$RAW_SHA"
```

Planning creates a new private manifest once. All three commands report
only summary JSON. Exit 2 means refusal, invalid custody or at least one
failed or interrupted sample. The test `tests/eval/test_writing.py` includes
a complete synthetic specification, reply tape and scored verification.
Use the normal CLI from that test for an offline acceptance run.

### Specification fields

- `mode` is `fixture` or `study`. `revision` is the reviewed 40-character
  lowercase Git SHA supplied by the custodian. The evaluator hashes its
  installed package sources independently. The operator must verify that
  those sources correspond to the declared revision.
- `builder_sha256` hashes the exact approved builder artifact bytes. The
  evaluator checks the file and never executes it. `rubric` is the nonempty
  reviewed rubric text.
- `prompts` contains eight `word`, eight `sentence` and four `story`
  objects. Each has a distinct `id`, a `kind`, the complete plain `input`,
  its raw UTF-8 `input_sha256` and a nonempty `provenance` string. Trimmed
  NFC duplicates are refused. Original bytes are preserved. Each input must
  be under 8,000 UTF-8 bytes for the conservative native subscription check.
  This check covers the supplied input only. It makes no claim about hidden
  native framing.
- `routes` is keyed by the exact model IDs below. Each entry contains
  `identity` from `writing_http.identity(model)`, `account_sha256`,
  `authorization_sha256`, `auth_evidence_sha256` and `billing`. Hashes
  identify retained private evidence. A hash alone cannot authorize spending.

| Model | Account | Count and generation |
| --- | --- | --- |
| `gpt-6.2-sol` | Codex B | Responses input_tokens and Responses, standard service |
| `gpt-6.3-astra` | Same Codex B | Same endpoints, separate model and tariff |
| `gemini-4-neon` | Google Developer API A | countTokens with generateContentRequest and generateContent |
| `claude-opus-5-5` | Claude b | Native subscription, no paid counter |

Paid billing records contain `kind` (`metered` or `existing_credit`),
`credit_available_micro_usd` (null for metered), `tier` (`standard`),
`pricing_evidence_sha256`, `counter_evidence_sha256`, `counter_semantics`
(`provider-native-full-request-v1`), and a nonnegative integer
`counter_max_micro_usd` for one complete count, including any fees.
`standard` and `upper` each contain positive integer `input` and `output`
rates in micro-USD per million tokens. Use the complete applicable tariff
including reasoning, with no assumed cache discounts. The frozen pilot
arithmetic must reproduce $5.72 standard and $8.12 conservative at full
limits before counting fees. The fixture numbers exercise arithmetic only.
Native billing requires `kind` of `verified_subscription`, `active` true,
`extra_usage_enabled` false and `paid_fallback_enabled` false.

Requested effort is high. Effective effort stays unknown. The manifest binds
all 80 attempt IDs and body hashes, route and material digests, exact code
identity, limits and a hash of the execution directory. Changing the directory
cannot reset a run. A complete copy may be verified elsewhere with the same
software, builder and pinned evidence. JSON digests use the evaluator's
canonical UTF-8 representation. HTTP request hashes include the trailing
newline. Native input hashes cover the exact supplied text.

### Wire and ledger checks

The [Responses input counter](https://developers.openai.com/api/docs/guides/token-counting)
receives the same model, input and reasoning as generation. Only generation
adds the output cap, standard service tier and disabled storage. The
[Google counter](https://aistudio.google.com/api-reference/tokens/count-tokens)
receives the complete generation request including the path model and
`thinkingLevel` of `HIGH`. The exact
[Neon](https://aistudio.google.com/docs/models/gemini-4-neon) route uses
one text candidate. The [native controls](https://code.claude.com/docs/en/cli-reference)
are exercised only with a synthetic subprocess and an explicit environment
allowlist. No tools, response schema, fallback model or retry is requested.

The fixture JSON contains `accounts` and `replies`. For each model the
account entry repeats its frozen `account_sha256`, `auth_evidence_sha256`
and `identity`. Claude also repeats its billing object under `subscription`.
Each reply entry maps a frozen attempt ID to an object mapping exact request
SHA-256s to base64-encoded raw provider response bytes. Supply both counter
and generation replies for paid cells and only generation for native cells.

A single lock protects the sequential schedule. The remaining worst case
must fit before the first count. Each paid attempt reserves its entire
counter fee and generation maximum together in `spending.sqlite3`, including
credit-funded work under the same $25 gross cap. Generation requires a
durable exact count of at most 8,000 complete paid input tokens. Combined
visible and reasoning output is limited to 2,000 tokens for words and
sentences and 6,000 for stories. Responses output already includes reasoning.
Google candidate and thought counts are added. Model or usage mismatch
fails the attempt and keeps its raw reply.

Restart resumes only unstarted cells. A missing final seal is recovered as
interrupted. Failed or uncertain transmissions retain their full reservation.
A valid usage receipt can reduce that hold to a conservative upper bound
including the count fee maximum. Authoritative charges, usage bounds and
unresolved reservations are reported separately. Zero recorded authoritative
charges does not prove a provider charged zero.

## Offline scoring custody

Verification checks the exact set of 80 seals, replays counts and responses,
and checks ledger bindings and settlements. Keep the resulting
`raw_seal_sha256` outside the capsule to detect wholesale replacement.
Successful samples remain `pending_independent_blind_scoring`. Failures
remain in the denominator. The evaluator never assigns a quality label.

To verify a separately reviewed score file, add `--scores scores.json` and
`--scores-sha256 "$SCORE_SHA"` to verification. The file contains
`raw_seal_sha256`, `rubric_sha256` and `scores` keyed by exactly the
successful attempt IDs. Each entry has its `final_sha256`,
`review_evidence_sha256` and a nonempty rubric-specific `score` object.
The custodian links blind scores after review. Verification checks the links
and external digest without modifying raw attempts. Independence and rubric
judgment remain with the separate checker and reviewers.
