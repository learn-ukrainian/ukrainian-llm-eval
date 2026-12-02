# Ukrainian speech and lexical-stress benchmark (`uk-speech-stress` v1.0.0)

Versioned benchmark for scoring candidate Ukrainian text-to-speech (TTS) and speech-generation models before adopting any voice for Ukrainian lesson audio or spoken translation.

## Why this benchmark exists

Open and commercial speech models frequently misplace Ukrainian lexical stress, pronounce homographs with the wrong sense, or drift toward non-Ukrainian (especially Russian-accented) phonetics even when an English or multilingual demo sounds fluent. A fixed, dictionary-verified benchmark with an untouched held-out split ensures every candidate voice is scored on the same items under the same rules.

## Versioned layout and held-out custody

All v1 artifacts live under `benchmarks/speech/`:

| File | Role |
| --- | --- |
| `benchmarks/speech/v1/manifest.json` | Version (`1.0.0`), SHA-256 digests for both splits, Sources dictionary provenance, scoring thresholds, and adoption gate settings. |
| `benchmarks/speech/v1/dev.json` | Development split: **20 items** (13 single words, 2 homograph pairs = 4 items, 3 short phrases). |
| `benchmarks/speech/v1/held_out.json` | Held-out evaluation split: **20 items** (13 single words, 2 homograph pairs = 4 items, 3 short phrases). |
| `benchmarks/speech/runner.py` | Self-contained standard-library scoring runner. |
| `benchmarks/speech/baseline_report.json` | Baseline status record (no open-voice audio clips exist in this repository as of 2026-12-02). |
| `tests/test_speech_benchmark.py` | Runner and dataset integrity tests (collected by CI). |

**Held-out custody rule:** `held_out.json` is never shown to a model under test during prompt iteration, voice-cloning reference selection, pronunciation lexicon tuning, or fine-tuning. Use `--split dev` during development; voice adoption requires a blind run on `--split held_out`.

## Scoring rules

Every item in the evaluated split is scored across three independent checks. All thresholds live in `benchmarks/speech/v1/manifest.json` (`scoring_policy`) rather than hardcoded constants.

### 1. Automatic Ukrainian speech recognition (`asr`)

- Each clip is named `<item_id>.<ext>` (`.wav`, `.mp3`, `.ogg`, `.flac`, `.m4a`, or `.opus`) inside `--clips-dir`.
- Missing clips, empty (0-byte) files, symlinks escaping `--clips-dir`, and duplicate extensions for the same `<item_id>` fail closed.
- Supply either pre-computed Ukrainian ASR output (`--asr-transcripts <path.json>`) or an external CLI transcriber (`--asr-command "..."` executed with `shell=False` and `--asr-timeout`).
- Normalization applies Unicode NFC, casefolding, apostrophe normalization (`’`, `ʼ`, `` ` `` -> `'`), edge-punctuation removal, whitespace collapsing, and stress-mark stripping.
- An item passes `asr` only when:
  - the declared ASR language (when present) is Ukrainian (`uk` / `uk-UA`),
  - the transcript contains no Russian-only letters (`ы`, `э`, `ё`, `ъ`), and
  - the normalized transcript exactly equals the item's normalized target text.
- The `held_out` voice adoption gate additionally requires explicit `uk` ASR language verification (`require_asr_language_verified: true`) on every item, and the report records `manifest_sha256` alongside `split_sha256`.

### 2. Lexical stress judgment protocol (`stress`)

Standard Ukrainian ASR outputs unstressed text and cannot detect misplaced stress (`кіло́метр` vs `кіломе́тр`) or swapped homographs (`за́мок` vs `замо́к`). Every item therefore requires a stress judgment record (`--stress-judgments <path.json>`) produced by a stress-annotating listener or verified forced-alignment protocol:

```json
{
  "judgments": {
    "w08_pomylka": {
      "heard_stressed_text": "поми́лка",
      "judge": "native-annotator-1"
    }
  }
}
```

- Every polysyllabic word must carry exactly one combining acute accent (`U+0301`) on one of its ULIF-verified `accepted_vowel_indices`.
- Dual-stress words (`по́ми́лка`) pass on either normative realization (`по́милка` or `поми́лка`), and fail on any other vowel (`помилка́`), unmarked text (`помилка`), or double marking (`по́ми́лка`).
- Monosyllabic words in short phrases (`день`) have no lexical stress contrast (`requires_stress: false`).
- Missing stress judgments, `unintelligible` / `wrong_word` / `non_ukrainian` statuses, grave accents, consonant stress marks, or word mismatches all fail closed (`passed: false`).

### 3. Native-listener blind sample (`native_review`)

- A candidate voice must pass a blind listening review by at least one native Ukrainian speaker on a stratified sample of at least **10 items** from the evaluated split (including homograph pairs and stress-trap words).
- Each reviewed clip records three booleans: `natural_ukrainian` (free of Russian or foreign phonetic transfer), `intended_word_clear`, and `stress_correct`.
- Any native-listener `false` verdict on an item overrides automated checks and marks that item `FAIL` (`native_review_failed`).
- Omitting `--native-reviews` still produces a diagnostic JSON report, but leaves `native_review.status = "pending"` and fails the adoption gate (`native_sample_too_small`).

### Voice adoption gate (`manifest.json`)

A voice passes the adoption gate only when evaluated on `--split held_out` with:

- **100% coverage** of all 20 held-out items (clips, ASR with verified `uk` language field, and stress judgments — zero missing or unscored items),
- **Locked held-out gate:** `load_manifest` rejects any manifest whose `adoption_gate.required_split` is not `"held_out"`, and every report records `manifest_sha256` and `split_sha256`,
- **ASR word match rate >= 95%** (at least 19/20),
- **Lexical stress accuracy >= 95%** (at least 19/20),
- **Homograph pair accuracy == 100%** (4/4 on `held_out`: `за́мок`, `замо́к`, `вида́ння`, `видання́`),
- **Native-listener sample >= 10 items** with **100%** `natural_ukrainian`, **100%** `intended_word_clear`, and **>= 90%** `stress_correct`.

## Running the scorer

```sh
.venv/bin/python benchmarks/speech/runner.py \
  --manifest benchmarks/speech/v1/manifest.json \
  --split held_out \
  --clips-dir runtime/voice-candidate-clips \
  --model-id candidate-voice-v1 \
  --asr-transcripts runtime/voice-candidate-asr.json \
  --stress-judgments runtime/voice-candidate-stress.json \
  --native-reviews runtime/voice-candidate-native.json \
  --output runtime/voice-candidate-report.json
```

Reports are write-once by default; pass `--overwrite` only when intentionally regenerating a diagnostic file.

## Results

| Date | Candidate route | Result |
| --- | --- | --- |
| 2026-12-02 | Gemini 4 Live via the Antigravity CLI (`agy`) 1.5.22 | Route cannot produce saved audio; not scored. |

Evidence (issue #113, probe 2026-12-02, `agy` 1.5.22):

- `agy models` lists 20 text models (`gemini-4-neon`, `gemini-4-carbon`, `gemini-4-hydrogen`, `gemini-pro-orchestrator` variants, `claude-opus-5-5`, `claude-sonnet-5-5`); none is a Live or audio-output model.
- `agy -p "Привіт" --model gemini-4-live` fails with: `model gemini-4-live is not recognized as a known model or custom model in settings`.
- `agy -p "/voice live"` fails with: `/voice is not available in print mode (it dictates from the microphone or holds a voice conversation through the microphone and speakers)`.
- Antigravity documentation, re-read 2026-12-02: [voice mode](https://antigravity.google/docs/voice-mode.md) says the CLI needs a microphone and a speaker, that voice mode "isn't available in print mode or in sessions with a remote agent", and that transcripts (text) are what is saved or shown; [CLI voice commands](https://antigravity.google/docs/cli/commands/voice.md) documents microphone dictation and `/voice live`. Neither page documents any export of the agent's spoken audio.

## Baseline status

`benchmarks/speech/baseline_report.json` records `status: "no_clips_available"`. As of 2026-12-02, no open-voice audio clips exist in `learn-ukrainian/ukrainian-llm-eval` (the earlier manual review rejecting ZONOS3-Mini and OmniVoice did not commit raw clips to this repository). Per issue #109, no synthetic clips were generated and no score is fabricated; the first real baseline report will be generated on the first candidate voice run.

## Dictionary provenance and per-item stress sources

All 40 items (38 distinct Ukrainian word forms) were verified on **2026-12-02** through the Sources MCP tools with zero Russian-language sources and without using СУМ-11 as a normative authority:

- **Morphology (`verify_words`)**: 38/38 word forms attested in VESUM (`vesum_db_sha256: f640772e73b02dfcaf8e219938d22d2d91c9877294291b2f7f4145b3d7b20035`).
- **Russian shadow (`check_russian_shadow`)**: 0/38 matches.
- **Stress (`verify_stress` / `verify_stresses` / `query_ulif`)**: ULIF `ulif-forms-v4` (`source_fingerprint: d1d1a93417fe55ec1be950956138089d98d3604c9a85b22603ff577cc594bf12`).
- **Sense (`query_sum20` / `query_slovnyk_me` ВТС / `query_ulif`)**: Official СУМ-20 (`sum20ua.com`) where ingested (`а́тлас`, `атла́с`, `мо́ва`), explicitly labeled СУМ-20 `slovnyk.me` mirror rows where official СУМ-20 is not yet ingested, live ВТС (`slovnyk.me/dict/vts`) where no СУМ-20 row exists, and ULIF DictUA grammatical metadata for the proper noun `Укрзалізни́ця`.

### Complete per-item table (40 items)

| ID | Split | Kind | Stressed form | Accepted vowel idx | Stress source (ULIF) | Sense source (modern Ukrainian) |
| --- | --- | --- | --- | --- | --- | --- |
| `w01_pryvit` | `dev` | word | приві́т | `[4]` | ULIF `привіт#1` (id 185548) | СУМ-20 mirror (`slovnyk.me/dict/newsum/привіт`) |
| `w02_diakuiu` | `dev` | word | дя́кую | `[1]` | ULIF `дякувати#1` (id 66678) | ВТС (`slovnyk.me/dict/vts/дякувати`, I) |
| `w03_mama` | `dev` | word | ма́ма | `[1]` | ULIF `мама#2` (id 114963) | СУМ-20 mirror (`slovnyk.me/dict/newsum/мама`) |
| `w04_voda` | `dev` | word | вода́ | `[3]` | ULIF `вода#1` (id 45656) | СУМ-20 mirror (`slovnyk.me/dict/newsum/вода`) |
| `w05_knyha` | `dev` | word | кни́га | `[2]` | ULIF `книга#1` (id 85317) | СУМ-20 mirror (`slovnyk.me/dict/newsum/книга`) |
| `w06_palianytsia` | `dev` | word | паляни́ця | `[5]` | ULIF `паляниця#2` (id 153070) | СУМ-20 mirror (`slovnyk.me/dict/newsum/паляниця`) |
| `w07_kilometr` | `dev` | word | кіломе́тр | `[5]` | ULIF `кілометр#1` (id 96659) | СУМ-20 mirror (`slovnyk.me/dict/newsum/кілометр`) |
| `w08_pomylka` | `dev` | word | по́ми́лка (dual: по́милка / поми́лка) | `[1, 3]` | ULIF `помилка#1` (id 176192) | СУМ-20 mirror (`slovnyk.me/dict/newsum/помилка`) |
| `w09_vypadok` | `dev` | word | ви́падок | `[1]` | ULIF `випадок#1` (id 36720) | СУМ-20 mirror (`slovnyk.me/dict/newsum/випадок`) |
| `w10_zavdannia` | `dev` | word | завда́ння | `[4]` | ULIF `завдання#1` (id 72347) | ВТС (`slovnyk.me/dict/vts/завдання`) |
| `w11_dochka` | `dev` | word | дочка́ | `[4]` | ULIF `дочка#1` (id 65112) | ВТС (`slovnyk.me/dict/vts/дочка`) |
| `w12_razom` | `dev` | word | ра́зом | `[1]` | ULIF DictUA `разом#1` (id 12, reg `7625:16`) + `verify_stress` override | СУМ-20 mirror (`slovnyk.me/dict/newsum/разом`) |
| `w13_novyi` | `dev` | word | нови́й | `[3]` | ULIF `новий#2` (id 138231) | СУМ-20 mirror (`slovnyk.me/dict/newsum/новий`) |
| `h01a_doroha_road` | `dev` | homograph | доро́га (road) | `[3]` | ULIF `дорога#1` (id 64389) | ВТС (`slovnyk.me/dict/vts/дорога`) |
| `h01b_doroha_expensive` | `dev` | homograph | дорога́ (expensive, f.) | `[5]` | ULIF `дорогий#1` (id 64400) | ВТС (`slovnyk.me/dict/vts/дорогий`) |
| `h02a_atlas_maps` | `dev` | homograph | а́тлас (map collection) | `[0]` | ULIF `атлас#1` (id 19817) | Official СУМ-20 (`sum20ua.com/?wordid=1824`) |
| `h02b_atlas_satin` | `dev` | homograph | атла́с (satin fabric) | `[3]` | ULIF `атлас#2` (id 19818) | Official СУМ-20 (`sum20ua.com/?wordid=1825`) |
| `p01_dobryi_den` | `dev` | phrase | до́брий день | `[1]`, monosyllabic | ULIF `добрий#1` (id 10); `день` monosyllabic (VESUM) | ВТС (`slovnyk.me/dict/vts/день`) |
| `p02_duzhe_diakuiu` | `dev` | phrase | ду́же дя́кую | `[1]`, `[1]` | ULIF `дуже#1` (id 7); `дякувати#1` (id 66678) | ВТС (`slovnyk.me/dict/vts/дуже`, `дякувати`) |
| `p03_dovha_doroha` | `dev` | phrase | до́вга доро́га | `[1]`, `[3]` | ULIF `довгий#2` (id 62489); `дорога#1` (id 64389) | ВТС (`slovnyk.me/dict/vts/довгий`, `дорога`) |
| `w14_ukrzaliznytsia` | `held_out` | word | Укрзалізни́ця | `[9]` | ULIF `укрзалізниця#1` (id 242049) | ULIF DictUA proper noun (`reg 9425:7`, no СУМ-20/ВТС article) |
| `w15_chornoslyv` | `held_out` | word | чорно́слив | `[4]` | ULIF `чорнослив#1` (id 259299) | СУМ-20 mirror (`slovnyk.me/dict/newsum/чорнослив`) |
| `w16_fartukh` | `held_out` | word | фарту́х | `[4]` | ULIF `фартух#1` (id 246684) | СУМ-20 mirror (`slovnyk.me/dict/newsum/фартух`) |
| `w17_odynadtsiat` | `held_out` | word | одина́дцять | `[4]` | ULIF `одинадцять#1` (id 144458) | СУМ-20 mirror (`slovnyk.me/dict/newsum/одинадцять`) |
| `w18_cherhovyi` | `held_out` | word | чергови́й | `[6]` | ULIF `черговий#1` (id 257509) | СУМ-20 mirror (`slovnyk.me/dict/newsum/черговий`) |
| `w19_oznaka` | `held_out` | word | озна́ка | `[3]` | ULIF `ознака#1` (id 146362) | СУМ-20 mirror (`slovnyk.me/dict/newsum/ознака`) |
| `w20_olen` | `held_out` | word | о́лень | `[0]` | ULIF `олень#2` (id 147230) | СУМ-20 mirror (`slovnyk.me/dict/newsum/олень`) |
| `w21_santymetr` | `held_out` | word | сантиме́тр | `[6]` | ULIF `сантиметр#1` (id 211356) | СУМ-20 mirror (`slovnyk.me/dict/newsum/сантиметр`) |
| `w22_zapytannia` | `held_out` | word | запита́ння | `[5]` | ULIF `запитання#1` (id 77696) | ВТС (`slovnyk.me/dict/vts/запитання`) |
| `w23_predmet` | `held_out` | word | предме́т | `[5]` | ULIF `предмет#1` (id 184775) | СУМ-20 mirror (`slovnyk.me/dict/newsum/предмет`) |
| `w24_vymova` | `held_out` | word | вимо́ва | `[3]` | ULIF `вимова#1` (id 36368) | СУМ-20 mirror (`slovnyk.me/dict/newsum/вимова`) |
| `w25_chytannia` | `held_out` | word | чита́ння | `[3]` | ULIF `читання#1` (id 258653) | СУМ-20 mirror (`slovnyk.me/dict/newsum/читання`) |
| `w26_ukrainskyi` | `held_out` | word | украї́нський | `[4]` | ULIF `український#2` (id 242010) | СУМ-20 mirror (`slovnyk.me/dict/newsum/український`) |
| `h03a_zamok_castle` | `held_out` | homograph | за́мок (castle) | `[1]` | ULIF `замок#2` (id 76792) | ВТС (`slovnyk.me/dict/vts/замок`, I) |
| `h03b_zamok_lock` | `held_out` | homograph | замо́к (lock) | `[3]` | ULIF `замок#3` (id 76793) | ВТС (`slovnyk.me/dict/vts/замок`, II) |
| `h04a_vydannia_edition` | `held_out` | homograph | вида́ння (publication/edition) | `[3]` | ULIF `видання#1` (id 34968) | СУМ-20 mirror (`slovnyk.me/dict/newsum/видання`, ВИДА́ННЯ) |
| `h04b_vydannia_marriage` | `held_out` | homograph | видання́ (giving away in marriage) | `[6]` | ULIF `видання#2` (id 34969) | СУМ-20 mirror (`slovnyk.me/dict/newsum/видання`, ВИДАННЯ́) |
| `p04_ukrainska_mova` | `held_out` | phrase | украї́нська мо́ва | `[4]`, `[1]` | ULIF `український#2` (id 242010); `мова#1` (id 45166) | Official СУМ-20 (`sum20ua.com/?wordid=51912`) + mirror (`український`) |
| `p05_staryi_zamok` | `held_out` | phrase | стари́й за́мок | `[4]`, `[1]` | ULIF `старий#1` (id 225025); `замок#2` (id 76792) | СУМ-20 mirror (`старий`) + ВТС (`замок`, I) |
| `p06_smachna_palianytsia` | `held_out` | phrase | смачна́ паляни́ця | `[5]`, `[5]` | ULIF `смачний#1` (id 219760); `паляниця#2` (id 153070) | СУМ-20 mirror (`смачний`, `паляниця`) |
