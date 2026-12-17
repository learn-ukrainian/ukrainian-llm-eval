# Writing pilot

The pilot runs 24 common prompts across four models in fixture or study mode.
The original 20-prompt schedule remains available. The prompt mix selects
one of two exact schedules. The totals below exclude count fees.

| Schema | Word | Sentence | Story | Explanation | Attempts | Standard | Conservative |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `writing.v1` | 8 | 8 | 4 | 0 | 80 | $5.72 | $8.12 |
| `writing.v2` | 8 | 8 | 4 | 4 | 96 | $7.696 | $10.832 |

It handles plain text separately from the exam, grading, research and Gemini
Interactions paths. A private capsule contains the ledger and one sealed
EvidenceStore attempt per sample. Keep its manifest, builder, fixture, raw
records and scores out of Git.

The fixture path uses local replies. Study mode requires an externally
pinned private release and four fresh admissions. Only synthetic tests have
run for this integration. They establish no provider behavior, eligibility,
price, entitlement or model quality.

## Freeze and replay

Use the installed evaluator in a private working directory. Pick a new
capsule directory under an existing trusted parent. The command creates
the fixture capsule with mode 0700. Keep the externally reviewed manifest digest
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

Use a fresh capsule, manifest and approvals for each schedule. The schema
separates attempt IDs even for identical prompt IDs and models. Keep the
original installed package with every sealed run. A changed implementation
digest prevents both execution and verification, including after an upgrade.
Verify historical seals with their original runtime. Never rewrite a pin,
copy attempts between schedules or use a new capsule to retry a started run.

### Specification fields

- `mode` is `fixture` or `study`. `revision` is the reviewed 40-character
  lowercase Git SHA supplied by the custodian. The evaluator hashes its
  installed package sources independently. The operator must verify that
  those sources correspond to the declared revision.
- Fixture mode requires `fixture_preflight_input_tokens` to be a whole
  number from 1 to 64,000 inclusive. Study mode rejects this field.
- `builder_sha256` hashes the exact approved builder artifact bytes. The
  evaluator checks the file and never executes it. `rubric` is the nonempty
  reviewed rubric text.
- `prompts` contains eight `word`, eight `sentence` and four `story`
  objects, plus four `explanation` objects for the 24-prompt schedule.
  Each has a distinct `id`, a `kind`, the complete plain `input`,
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

The 24-prompt schedule requires `existing_credit` on all three paid routes.
Sol and Astra draw on one shared credit balance. Neon uses a separate balance.
The original schedule also accepts `metered` funding.
Paid billing records contain `kind`,
`credit_available_micro_usd` (null for metered), `tier` (`standard`),
`pricing_evidence_sha256`, `counter_evidence_sha256`, `counter_semantics`
(`provider-native-full-request-v1`), and a nonnegative integer
`counter_max_micro_usd` for one complete count, including any fees.
`standard` and `upper` each contain positive integer `input` and `output`
rates in micro-USD per million tokens. Use the complete applicable tariff
including reasoning, with no assumed cache discounts. The frozen pilot
arithmetic must reproduce the selected row at full limits before counting
fees. The fixture numbers exercise arithmetic only.
Native billing requires `kind` of `verified_subscription`, `active` true,
`extra_usage_enabled` false and `paid_fallback_enabled` false.

Requested effort is high. Effective effort stays unknown. The manifest binds
all scheduled attempt IDs and body hashes, route and material digests, exact code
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
sentences and 6,000 for stories and explanations. Responses output already includes reasoning.
Google candidate and thought counts are added. Model or usage mismatch
fails the attempt and keeps its raw reply.

Restart resumes only unstarted cells. A missing final seal is recovered as
interrupted. Failed or uncertain transmissions retain their full reservation.
A valid usage receipt can reduce that hold to a conservative upper bound
including the count fee maximum. Authoritative charges, usage bounds and
unresolved reservations are reported separately. Zero recorded authoritative
charges does not prove a provider charged zero.

Execution and verification reject ledger entries without corresponding
attempt evidence. A 24-prompt restart with any unresolved charge stops
before sending another request. Retain the capsule for reconciliation.
An interrupted native turn has no paid reservation and can be sealed as
interrupted while execution continues with the next cell.

## Study release and first authentic preflight

**No live evidence is bundled.** Only the CTO may authorize and run a
preflight or study. The private launch runtime, the reviewed command code and
the externally supplied release pin form the trust boundary. The evaluator
cannot authenticate the owner of an arbitrary shell, establish the honesty
of a probe or infer the account behind a key. Never derive the trusted pin
from an untrusted release at launch. A fixture, model catalog, quota label,
credential fingerprint or diagnostic summary cannot authorize a study.

The first authentic check is the [Claude account and exact model
check](admission.md#claude-opus-55-model-canary) through **normal V2
admission**. Obtain separate permission for one minimal subscription turn
before doing this. First establish the selected account and organization UUIDs
independently, verify the installed runtime and its control evidence, and
exclude configured API keys and extra usage. A status-only inspection can
establish prerequisites. The model diagnostic itself consumes a turn and
cannot substitute for V2 admission. Do not run both under a one-turn grant.

The restricted process must report the selected first-party Max login and
the same organization UUID at initialization, before it receives any prompt.
An absent UUID or display name alone stops execution. The profile, native
login, usage and exact model stream must agree. The fixed 64-token
entitlement turn has denominator zero. The study never issues it, including
on restart. If the installed CLI cannot attest the UUID or enforce the
controls, keep this route closed. There is no substitute route.

### Private inputs

1. Obtain independent review of the final code, the builder landing and
   separate sealed checker receipt. Retain the approved prompt bytes, rubric
   and provenance. Assemble the four trusted [admission command
   specs](admission.md#command-contract) privately. Pin the reviewed scripts,
   runtime files, locks, evidence and support files. For Claude declare the
   normal three-element native probe command, including the reviewed
   configuration, with `subscription_status.py` as a dependency. Allow time
   for paced status reads and the restricted child within the command limit.
2. Use the same private launch credentials for preflight and execution.
   Both Responses models use `OPENAI_API_KEY`, Google uses `GOOGLE_API_KEY`
   with no second Gemini key, and the native probe uses the selected login
   and explicit `ADMISSION_BEARER_TOKEN` for status. Declare the corresponding
   name in each command. For Claude include `HOME`, `USER` and the selected
   `CLAUDE_CONFIG_DIR` if configured. Only the allowlisted native context and
   fixed controls reach the CLI. Keep values out of files, arguments and logs.
3. Paid probes must obtain authenticated, immutable provider account
   identity for **that exact credential**, current entitlement and credit,
   pricing and capability. The package supplies no private paid-account
   collector. If the trusted source cannot correlate the credential to the
   approved account, stop before authorization. Use admission V1 for paid
   routes and V2 for Claude. Use the frozen upper tariff for the pricing
   state, zero tool cost, and zero incremental subscription rates. Include
   the reviewed complete-counter and maximum-fee evidence file as a declared
   dependency or runtime lock matching `counter_evidence_sha256`.
4. The route identifier is `digest([identity, account_sha256, credential_sha256])`.
   Use the raw SHA-256 of the launch credential bytes for the last field.
   The [operator record](admission.md#fresh-claims-and-authorization) binds
   that route. V1 must cover the entire metered schedule for the model. V2
   binds `digest(plan["spending_policy"])` and covers its largest cell.
   Both include count fees. Credit and subscription grants forbid new spend
   with a zero ceiling. Freeze `authorization_sha256` as the record digest.
5. Freeze `auth_evidence_sha256` as the digest of an object containing
   `admission_command_sha256` from `command_identity_sha256(command)` and
   `pricing_evidence_sha256`, `entitlement_evidence_sha256` and
   `capability_evidence_sha256` from the canonical admission states. Paid
   billing repeats the pricing state digest. Capability uses high effort,
   closed-book, `digest(identity)` as the tool policy, no tools, 8,000 input,
   6,000 maximum output and a 180-second generation timeout. Native support
   must cover the largest supplied input plus framing and initial history.
6. Freeze the study with `plan-writing` and retain its independent pin.
   Create its private capsule with mode 0700. For each explicitly approved
   preflight the private controller uses the existing admission API as below.
   The states map holds `pricing`, `entitlement` and `capability`. Preserve
   all attempts, including refusals. Stop on any mismatch.

```python
params = writing.admission_parameters(
    plan, model, command, credential_sha256, authorization, states
)
receipt, seal = admission.invoke_validated_admission(
    **params, evidence_dir=root / "admissions"
)
```

### Launch and verification

After reviewing the four successful seals, the CTO supplies a private 0600
release JSON with exactly `manifest_sha256`, a timezone-aware ISO
`valid_until` and `routes`. Each exact model maps to its `command`,
`credential_sha256`, `authorization`, and the admission seal's `attempt_id`
and `final_sha256`. The trusted launch runtime independently pins the
canonical release digest in `WRITING_RELEASE_SHA256`. Keep the release and
command files outside the public package. Use only the study command for
this mode.

```sh
ukrainian-llm-eval run-writing --manifest plan.json --manifest-sha256 "$PLAN_SHA" \
  --builder builder.bin --root pilot --release release.json
```

Launch and resume require all four sealed, nonce-bound observations within
300 seconds of their requests. The earliest release or entitlement expiry
limits every send. Expired proof requires CTO disposition. Never retry a
canary or sample automatically. The writer checks subscription status before
the first count and again for each turn. The pinned writer sibling uses
the same isolated command snapshot and restricted stream as the probe.
Only the writer receives sample text. HTTP uses one direct HTTPS POST per
frozen body with no redirect or retry. A failed study attempt stops the
invocation. A fresh authorized restart can continue with the unstarted suffix
only when the ledger and credit checks pass.
Keep the admission store with the capsule for offline verification. Each
sample seal links its release and admission. No secrets or network access
are needed for `verify-writing`.

## Offline scoring custody

Verification checks the exact set of 80 or 96 seals, replays counts and responses,
and checks ledger bindings and settlements. Keep the resulting
`raw_seal_sha256` outside the capsule to detect wholesale replacement.
Successful samples remain `pending_independent_blind_scoring`. Failures
remain in the denominator, even when only successful answers have scores.
An incomplete set of seals fails verification. A failed or interrupted
attempt keeps the CLI exit status at 2. Neither result supports a complete
ranking. The evaluator never assigns a quality label.

To verify a separately reviewed score file, add `--scores scores.json` and
`--scores-sha256 "$SCORE_SHA"` to verification. The file contains
`raw_seal_sha256`, `rubric_sha256` and `scores` keyed by exactly the
successful attempt IDs. Each entry has its `final_sha256`,
`review_evidence_sha256` and a nonempty rubric-specific `score` object.
The custodian links blind scores after review. Verification checks the links
and external digest without modifying raw attempts. Independence and rubric
judgment remain with the separate checker and reviewers.
