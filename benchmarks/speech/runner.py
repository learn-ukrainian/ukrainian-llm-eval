"""Scoring runner for the Ukrainian speech and lexical-stress benchmark.

Scores a directory of audio clips named by benchmark item ID against:
1. Automatic Ukrainian speech recognition (ASR) exact word/phrase match.
2. Lexical stress judgment against ULIF-verified accepted stress positions.
3. Optional native-listener blind sample (naturalness, clarity, stress).

Standard-library only; requires no external Python packages.
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime
import hashlib
import json
import pathlib
import re
import shlex
import subprocess
import sys
import unicodedata
from typing import Any

MANIFEST_SCHEMA = "ukrainian-llm-eval.speech-benchmark-manifest.v1"
SPLIT_SCHEMA = "ukrainian-llm-eval.speech-benchmark-split.v1"
REPORT_SCHEMA = "ukrainian-llm-eval.speech-benchmark-report.v1"

ACUTE_ACCENT = "\u0301"
GRAVE_ACCENT = "\u0300"
UKRAINIAN_VOWELS = frozenset("аеєиіїоуюя")
RUSSIAN_ONLY_LETTERS = frozenset("ыэёъ")
APOSTROPHE_RE = re.compile(r"[’ʼ`']")
EDGE_PUNCT_RE = re.compile(r"^[\s.,!?;:«»\"()—–\-]+|[\s.,!?;:«»\"()—–\-]+$")
WHITESPACE_RE = re.compile(r"\s+")


class SpeechBenchmarkError(Exception):
    """Typed fail-closed error raised on invalid inputs or integrity failures."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def sha256_file(path: pathlib.Path) -> str:
    """Return the hex SHA-256 digest of a file."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _require_bool(value: Any, field: str) -> bool:
    if not isinstance(value, bool):
        raise SpeechBenchmarkError("invalid_schema", f"Field {field!r} must be a boolean.")
    return value


def _require_str(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise SpeechBenchmarkError("invalid_schema", f"Field {field!r} must be a non-empty string.")
    return value


def _require_rate(value: Any, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SpeechBenchmarkError("invalid_schema", f"Field {field!r} must be a number in [0, 1].")
    rate = float(value)
    if not (0.0 <= rate <= 1.0):
        raise SpeechBenchmarkError("invalid_schema", f"Field {field!r} must be between 0.0 and 1.0.")
    return rate


def normalize_ukrainian_text(text: str, *, keep_acute: bool = False) -> str:
    """Normalize Ukrainian text for deterministic comparison.

    Applies Unicode NFC normalization, casefolding, apostrophe normalization,
    edge-punctuation stripping, and whitespace collapsing. Strips combining
    acute/grave marks unless keep_acute=True (which keeps U+0301 only).
    """
    normalized = unicodedata.normalize("NFC", text).casefold()
    normalized = APOSTROPHE_RE.sub("'", normalized)
    if keep_acute:
        normalized = normalized.replace(GRAVE_ACCENT, "")
    else:
        normalized = normalized.replace(ACUTE_ACCENT, "").replace(GRAVE_ACCENT, "")
    tokens = []
    for raw_token in WHITESPACE_RE.split(normalized.strip()):
        cleaned = EDGE_PUNCT_RE.sub("", raw_token)
        if cleaned:
            tokens.append(cleaned)
    return " ".join(tokens)


def contains_russian_letters(text: str) -> bool:
    """Return True if text contains letters absent from the Ukrainian alphabet."""
    folded = unicodedata.normalize("NFC", text).casefold()
    return any(ch in RUSSIAN_ONLY_LETTERS for ch in folded)


def extract_stress_indices(stressed_word: str) -> tuple[str, list[int], bool]:
    """Return (bare_word, stressed_char_indices, has_invalid_mark_position).

    Inspects a single NFC-normalized word token. Each U+0301 combining acute
    accent binds to the immediately preceding base character; indices are
    0-based character positions in the unstressed bare word.
    """
    nfc = unicodedata.normalize("NFC", stressed_word)
    bare_chars: list[str] = []
    indices: list[int] = []
    invalid_position = False
    for ch in nfc:
        if ch == ACUTE_ACCENT:
            if not bare_chars:
                invalid_position = True
                continue
            idx = len(bare_chars) - 1
            base_char = bare_chars[idx].casefold()
            if base_char not in UKRAINIAN_VOWELS:
                invalid_position = True
            indices.append(idx)
        elif ch == GRAVE_ACCENT:
            invalid_position = True
        else:
            bare_chars.append(ch)
    return "".join(bare_chars), indices, invalid_position


def load_manifest(manifest_path: pathlib.Path) -> dict[str, Any]:
    """Load and validate a speech benchmark manifest."""
    if not manifest_path.is_file():
        raise SpeechBenchmarkError("manifest_not_found", f"Manifest not found: {manifest_path}")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SpeechBenchmarkError("manifest_invalid_json", f"Failed to parse manifest: {exc}") from exc

    if not isinstance(manifest, dict) or manifest.get("schema") != MANIFEST_SCHEMA:
        raise SpeechBenchmarkError("manifest_invalid_schema", f"Expected manifest schema {MANIFEST_SCHEMA!r}.")
    _require_str(manifest.get("benchmark_id"), "benchmark_id")
    _require_str(manifest.get("version"), "version")

    splits = manifest.get("splits")
    if (
        not isinstance(splits, dict)
        or not isinstance(splits.get("dev"), dict)
        or not isinstance(splits.get("held_out"), dict)
    ):
        raise SpeechBenchmarkError(
            "manifest_invalid_schema",
            "Manifest must define 'dev' and 'held_out' split objects.",
        )

    policy = manifest.get("scoring_policy")
    if not isinstance(policy, dict):
        raise SpeechBenchmarkError("manifest_invalid_schema", "Manifest must define 'scoring_policy'.")
    extensions = policy.get("supported_audio_extensions")
    if (
        not isinstance(extensions, list)
        or not extensions
        or not all(isinstance(ext, str) and ext.startswith(".") for ext in extensions)
    ):
        raise SpeechBenchmarkError(
            "manifest_invalid_schema",
            "scoring_policy.supported_audio_extensions must be a non-empty list of '.ext' strings.",
        )
    _require_str(policy.get("required_asr_language"), "scoring_policy.required_asr_language")
    _require_bool(policy.get("require_stress_judgment_for_pass"), "scoring_policy.require_stress_judgment_for_pass")
    _require_bool(policy.get("native_failure_overrides_item_pass"), "scoring_policy.native_failure_overrides_item_pass")

    gate = policy.get("adoption_gate")
    if not isinstance(gate, dict):
        raise SpeechBenchmarkError("manifest_invalid_schema", "Manifest must define 'scoring_policy.adoption_gate'.")
    required_split = _require_str(gate.get("required_split"), "adoption_gate.required_split")
    if required_split != "held_out":
        raise SpeechBenchmarkError(
            "manifest_invalid_schema",
            f"adoption_gate.required_split must be 'held_out', got {required_split!r}.",
        )
    _require_bool(gate.get("require_full_coverage"), "adoption_gate.require_full_coverage")
    _require_bool(gate.get("require_asr_language_verified"), "adoption_gate.require_asr_language_verified")
    _require_rate(gate.get("min_asr_word_match_rate"), "adoption_gate.min_asr_word_match_rate")
    _require_rate(gate.get("min_stress_accuracy"), "adoption_gate.min_stress_accuracy")
    _require_rate(gate.get("min_homograph_accuracy"), "adoption_gate.min_homograph_accuracy")
    min_native = gate.get("min_native_sample_size")
    if isinstance(min_native, bool) or not isinstance(min_native, int) or min_native < 0:
        raise SpeechBenchmarkError(
            "manifest_invalid_schema",
            "adoption_gate.min_native_sample_size must be a non-negative integer.",
        )
    _require_rate(gate.get("min_native_natural_ukrainian_rate"), "adoption_gate.min_native_natural_ukrainian_rate")
    _require_rate(gate.get("min_native_word_clear_rate"), "adoption_gate.min_native_word_clear_rate")
    _require_rate(gate.get("min_native_stress_rate"), "adoption_gate.min_native_stress_rate")
    return manifest


def _load_single_split(
    manifest_dir: pathlib.Path,
    split_name: str,
    split_meta: dict[str, Any],
) -> tuple[list[dict[str, Any]], str]:
    rel_path = _require_str(split_meta.get("path"), f"splits.{split_name}.path")
    expected_sha = _require_str(split_meta.get("sha256"), f"splits.{split_name}.sha256")
    try:
        resolved_manifest_dir = manifest_dir.resolve()
        split_path = (resolved_manifest_dir / rel_path).resolve()
    except (OSError, RuntimeError) as exc:
        raise SpeechBenchmarkError(
            "split_path_unresolvable",
            f"Split {split_name!r} path could not be resolved: {exc}",
        ) from exc
    try:
        split_path.relative_to(resolved_manifest_dir)
    except ValueError as exc:
        raise SpeechBenchmarkError(
            "split_path_outside_manifest_dir",
            f"Split {split_name!r} resolves outside manifest directory: {rel_path}",
        ) from exc

    if not split_path.is_file():
        raise SpeechBenchmarkError("split_not_found", f"Split file not found: {split_path}")

    try:
        actual_sha = sha256_file(split_path)
    except OSError as exc:
        raise SpeechBenchmarkError("split_read_error", f"Failed to read split {split_name!r}: {exc}") from exc
    if actual_sha != expected_sha:
        raise SpeechBenchmarkError(
            "split_sha256_mismatch",
            f"Split {split_name!r} SHA-256 mismatch: expected {expected_sha}, got {actual_sha}.",
        )

    try:
        payload = json.loads(split_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SpeechBenchmarkError("split_invalid_json", f"Failed to parse split {split_name!r}: {exc}") from exc

    if not isinstance(payload, dict) or payload.get("schema") != SPLIT_SCHEMA:
        raise SpeechBenchmarkError("split_invalid_schema", f"Split {split_name!r} has wrong schema.")
    if payload.get("split") != split_name:
        raise SpeechBenchmarkError("split_name_mismatch", f"Split file declares {payload.get('split')!r} != {split_name!r}.")

    items = payload.get("items")
    if not isinstance(items, list) or not items:
        raise SpeechBenchmarkError("split_empty", f"Split {split_name!r} contains no items.")
    expected_count = split_meta.get("items")
    if expected_count is not None and len(items) != expected_count:
        raise SpeechBenchmarkError(
            "split_count_mismatch",
            f"Split {split_name!r} expected {expected_count} items, found {len(items)}.",
        )
    for item in items:
        _validate_item(item, split_name)
    return items, actual_sha


def _validate_item(item: Any, expected_split: str) -> None:
    if not isinstance(item, dict):
        raise SpeechBenchmarkError("invalid_item", "Benchmark item must be an object.")
    item_id = _require_str(item.get("id"), "item.id")
    if item.get("split") != expected_split:
        raise SpeechBenchmarkError("invalid_item", f"Item {item_id!r} split mismatch.")
    if item.get("kind") not in ("word", "homograph", "phrase"):
        raise SpeechBenchmarkError("invalid_item", f"Item {item_id!r} has unsupported kind {item.get('kind')!r}.")
    text = _require_str(item.get("text"), f"{item_id}.text")
    _require_str(item.get("stressed_text"), f"{item_id}.stressed_text")
    pair_id = item.get("homograph_pair_id")
    if pair_id is not None and (not isinstance(pair_id, str) or not pair_id.strip()):
        raise SpeechBenchmarkError("invalid_item", f"Item {item_id!r} homograph_pair_id must be string or null.")
    words = item.get("words")
    if not isinstance(words, list) or not words:
        raise SpeechBenchmarkError("invalid_item", f"Item {item_id!r} must define a non-empty 'words' list.")
    if not all(isinstance(w, dict) for w in words):
        raise SpeechBenchmarkError("invalid_item", f"Item {item_id!r} words entries must all be JSON objects.")
    expected_tokens = normalize_ukrainian_text(text).split()
    actual_tokens = [normalize_ukrainian_text(_require_str(w.get("word"), f"{item_id}.words[].word")) for w in words]
    if expected_tokens != actual_tokens:
        raise SpeechBenchmarkError(
            "invalid_item",
            f"Item {item_id!r} words {actual_tokens!r} do not match text tokens {expected_tokens!r}.",
        )
    for word_spec in words:
        req = _require_bool(word_spec.get("requires_stress"), f"{item_id}.words[].requires_stress")
        indices = word_spec.get("accepted_vowel_indices")
        if not isinstance(indices, list) or not all(
            not isinstance(i, bool) and isinstance(i, int) and i >= 0 for i in indices
        ):
            raise SpeechBenchmarkError(
                "invalid_item",
                f"Item {item_id!r} accepted_vowel_indices must be a list of non-negative ints.",
            )
        if req and not indices:
            raise SpeechBenchmarkError(
                "invalid_item",
                f"Item {item_id!r} requires stress for {word_spec['word']!r} but has empty accepted_vowel_indices.",
            )


def load_benchmark_splits(
    manifest_path: pathlib.Path,
    requested_split: str,
) -> tuple[dict[str, Any], list[dict[str, Any]], set[str], dict[str, str]]:
    """Load and verify all splits in the manifest; return selected split items."""
    if requested_split not in ("dev", "held_out", "all"):
        raise SpeechBenchmarkError(
            "invalid_split",
            f"Unsupported split {requested_split!r}; expected 'dev', 'held_out', or 'all'.",
        )
    manifest = load_manifest(manifest_path)
    try:
        manifest_sha = sha256_file(manifest_path)
    except OSError as exc:
        raise SpeechBenchmarkError("manifest_read_error", f"Failed to hash manifest: {exc}") from exc
    try:
        manifest_dir = manifest_path.resolve().parent
    except (OSError, RuntimeError) as exc:
        raise SpeechBenchmarkError("manifest_path_unresolvable", f"Manifest path could not be resolved: {exc}") from exc

    all_items_by_split: dict[str, list[dict[str, Any]]] = {}
    verified_shas: dict[str, str] = {"manifest": manifest_sha}
    all_item_ids: set[str] = set()

    for split_name in ("dev", "held_out"):
        items, sha = _load_single_split(manifest_dir, split_name, manifest["splits"][split_name])
        for item in items:
            if item["id"] in all_item_ids:
                raise SpeechBenchmarkError("duplicate_item_id", f"Duplicate item ID across splits: {item['id']!r}")
            all_item_ids.add(item["id"])
        all_items_by_split[split_name] = items
        verified_shas[split_name] = sha

    if requested_split == "all":
        selected = all_items_by_split["dev"] + all_items_by_split["held_out"]
    else:
        selected = all_items_by_split[requested_split]
    return manifest, selected, all_item_ids, verified_shas


def discover_clips(
    clips_dir: pathlib.Path,
    item_ids: list[str],
    supported_extensions: list[str],
) -> tuple[dict[str, list[pathlib.Path]], list[str]]:
    """Scan clips_dir for clips named `<item_id>.<ext>`."""
    if not clips_dir.is_dir():
        raise SpeechBenchmarkError("clips_dir_not_found", f"Clips directory does not exist: {clips_dir}")

    allowed_exts = {ext.lower() for ext in supported_extensions}
    expected_set = set(item_ids)
    matched: dict[str, list[pathlib.Path]] = {item_id: [] for item_id in item_ids}
    extra_clips: list[str] = []

    for entry in sorted(clips_dir.iterdir(), key=lambda p: p.name):
        if entry.is_dir():
            continue
        if entry.suffix.lower() not in allowed_exts:
            continue
        stem = entry.stem
        if stem in expected_set:
            matched[stem].append(entry)
        else:
            extra_clips.append(entry.name)
    return matched, extra_clips


def _validate_clip_entry(clips_dir: pathlib.Path, paths: list[pathlib.Path]) -> tuple[bool, str | None, dict[str, Any]]:
    if not paths:
        return False, "clip_missing", {"path": None, "bytes": 0, "sha256": None}
    if len(paths) > 1:
        names = [p.name for p in paths]
        return False, "clip_ambiguous", {"paths": names, "bytes": 0, "sha256": None}

    clip = paths[0]
    try:
        resolved_dir = clips_dir.resolve()
        resolved_clip = clip.resolve()
    except (OSError, RuntimeError):
        return False, "clip_unresolvable", {"path": clip.name, "bytes": 0, "sha256": None}
    try:
        resolved_clip.relative_to(resolved_dir)
    except ValueError:
        return False, "clip_outside_directory", {"path": clip.name, "bytes": 0, "sha256": None}

    if not resolved_clip.is_file():
        return False, "clip_not_regular_file", {"path": clip.name, "bytes": 0, "sha256": None}

    try:
        size = resolved_clip.stat().st_size
        if size <= 0:
            return False, "clip_empty", {"path": clip.name, "bytes": 0, "sha256": None}
        digest = sha256_file(resolved_clip)
    except OSError:
        return False, "clip_read_error", {"path": clip.name, "bytes": 0, "sha256": None}

    return True, None, {"path": clip.name, "bytes": size, "sha256": digest}


def load_json_mapping(
    path: pathlib.Path,
    *,
    wrapper_key: str,
    known_ids: set[str],
    label: str,
) -> dict[str, Any]:
    """Load an external annotation JSON file mapping item_id -> record."""
    if not path.is_file():
        raise SpeechBenchmarkError(f"{label}_not_found", f"{label} file not found: {path}")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SpeechBenchmarkError(f"{label}_invalid_json", f"Failed to parse {label}: {exc}") from exc

    if not isinstance(raw, dict):
        raise SpeechBenchmarkError(f"{label}_invalid_schema", f"{label} root must be a JSON object.")

    mapping = raw.get(wrapper_key, raw)
    if not isinstance(mapping, dict):
        raise SpeechBenchmarkError(f"{label}_invalid_schema", f"{label}.{wrapper_key} must be a JSON object.")

    unknown = sorted(set(mapping.keys()) - known_ids)
    if unknown:
        raise SpeechBenchmarkError(
            "unknown_item_id",
            f"{label} contains unknown item ID(s) not in benchmark manifest: {', '.join(unknown)}",
        )
    return mapping


def run_asr_command(
    command_template: str,
    clip_path: pathlib.Path,
    timeout_seconds: int,
) -> dict[str, Any]:
    """Invoke an external ASR command for a single clip without shell=True."""
    try:
        tokens = shlex.split(command_template)
    except ValueError as exc:
        raise SpeechBenchmarkError("invalid_asr_command", f"Failed to parse ASR command template: {exc}") from exc
    if not tokens:
        raise SpeechBenchmarkError("invalid_asr_command", "ASR command template is empty.")

    try:
        clip_str = str(clip_path.resolve())
    except (OSError, RuntimeError):
        return {"_error": "asr_clip_unresolvable", "transcript": None, "language": None}
    if any("{clip}" in token for token in tokens):
        argv = [token.replace("{clip}", clip_str) for token in tokens]
    else:
        argv = [*tokens, clip_str]

    try:
        proc = subprocess.run(
            argv,
            shell=False,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {"_error": "asr_command_timeout", "transcript": None, "language": None}
    except OSError as exc:
        return {"_error": f"asr_command_exec_error:{exc.strerror or exc}", "transcript": None, "language": None}

    if proc.returncode != 0:
        return {
            "_error": f"asr_command_failed_exit_{proc.returncode}",
            "transcript": None,
            "language": None,
            "stderr_excerpt": proc.stderr.strip()[:240],
        }

    stdout = proc.stdout.strip()
    if stdout.startswith("{"):
        try:
            parsed = json.loads(stdout)
        except json.JSONDecodeError:
            return {"_error": "asr_command_invalid_json", "transcript": None, "language": None}
        if not isinstance(parsed, dict):
            return {"_error": "asr_command_invalid_json", "transcript": None, "language": None}
        return parsed
    return {"transcript": stdout}


def _language_matches(observed: str, required: str) -> bool:
    obs = observed.strip().lower().replace("_", "-")
    req = required.strip().lower().replace("_", "-")
    return obs == req or obs.startswith(f"{req}-")


def score_asr(
    item: dict[str, Any],
    record: Any,
    *,
    required_language: str,
) -> dict[str, Any]:
    """Score Ukrainian ASR word/phrase match for a single item."""
    if record is None:
        return {
            "passed": False,
            "reason": "asr_missing",
            "transcript": None,
            "normalized_transcript": None,
            "expected_normalized": normalize_ukrainian_text(item["text"]),
            "language": None,
            "language_verified": False,
        }

    if isinstance(record, str):
        record_obj: dict[str, Any] = {"transcript": record}
    elif isinstance(record, dict):
        record_obj = record
    else:
        return {
            "passed": False,
            "reason": "asr_invalid_record",
            "transcript": None,
            "normalized_transcript": None,
            "expected_normalized": normalize_ukrainian_text(item["text"]),
            "language": None,
            "language_verified": False,
        }

    if "_error" in record_obj:
        return {
            "passed": False,
            "reason": str(record_obj["_error"]),
            "transcript": None,
            "normalized_transcript": None,
            "expected_normalized": normalize_ukrainian_text(item["text"]),
            "language": None,
            "language_verified": False,
        }

    raw_status = record_obj.get("status")
    if raw_status is not None and raw_status != "ok":
        reason = f"asr_{raw_status}" if isinstance(raw_status, str) and raw_status.strip() else "asr_invalid_status"
        return {
            "passed": False,
            "reason": reason,
            "transcript": record_obj.get("transcript"),
            "normalized_transcript": None,
            "expected_normalized": normalize_ukrainian_text(item["text"]),
            "language": record_obj.get("language"),
            "language_verified": False,
        }

    raw_lang = record_obj.get("language")
    if raw_lang is not None and (
        not isinstance(raw_lang, str) or not raw_lang.strip() or not _language_matches(raw_lang, required_language)
    ):
        return {
            "passed": False,
            "reason": "asr_wrong_language",
            "transcript": record_obj.get("transcript"),
            "normalized_transcript": None,
            "expected_normalized": normalize_ukrainian_text(item["text"]),
            "language": raw_lang,
            "language_verified": False,
        }

    language_verified = raw_lang is not None
    transcript = record_obj.get("transcript")
    expected_norm = normalize_ukrainian_text(item["text"])
    if not isinstance(transcript, str) or not transcript.strip():
        return {
            "passed": False,
            "reason": "asr_empty",
            "transcript": transcript,
            "normalized_transcript": "",
            "expected_normalized": expected_norm,
            "language": raw_lang,
            "language_verified": language_verified,
        }

    if contains_russian_letters(transcript):
        return {
            "passed": False,
            "reason": "asr_non_ukrainian_script",
            "transcript": transcript,
            "normalized_transcript": normalize_ukrainian_text(transcript),
            "expected_normalized": expected_norm,
            "language": raw_lang,
            "language_verified": False,
        }

    observed_norm = normalize_ukrainian_text(transcript)
    if observed_norm != expected_norm:
        return {
            "passed": False,
            "reason": "asr_word_mismatch",
            "transcript": transcript,
            "normalized_transcript": observed_norm,
            "expected_normalized": expected_norm,
            "language": raw_lang,
            "language_verified": language_verified,
        }

    return {
        "passed": True,
        "reason": "ok",
        "transcript": transcript,
        "normalized_transcript": observed_norm,
        "expected_normalized": expected_norm,
        "language": raw_lang,
        "language_verified": language_verified,
    }


def score_stress(item: dict[str, Any], record: Any) -> dict[str, Any]:
    """Score lexical stress against ULIF-verified accepted vowel indices."""
    if record is None:
        return {
            "passed": False,
            "reason": "stress_missing",
            "heard_stressed_text": None,
            "judge": None,
            "word_results": [],
        }

    if isinstance(record, str):
        record_obj: dict[str, Any] = {"heard_stressed_text": record}
    elif isinstance(record, dict):
        record_obj = record
    else:
        return {
            "passed": False,
            "reason": "stress_invalid_record",
            "heard_stressed_text": None,
            "judge": None,
            "word_results": [],
        }

    judge = record_obj.get("judge")
    status = record_obj.get("status")
    if status is not None and status != "ok":
        reason = f"stress_{status}" if isinstance(status, str) and status.strip() else "stress_invalid_status"
        return {
            "passed": False,
            "reason": reason,
            "heard_stressed_text": record_obj.get("heard_stressed_text"),
            "judge": judge,
            "word_results": [],
        }

    heard = record_obj.get("heard_stressed_text")
    if not isinstance(heard, str) or not heard.strip():
        return {
            "passed": False,
            "reason": "stress_empty",
            "heard_stressed_text": heard,
            "judge": judge,
            "word_results": [],
        }

    if contains_russian_letters(heard):
        return {
            "passed": False,
            "reason": "stress_non_ukrainian_script",
            "heard_stressed_text": heard,
            "judge": judge,
            "word_results": [],
        }

    if GRAVE_ACCENT in unicodedata.normalize("NFC", heard):
        return {
            "passed": False,
            "reason": "stress_invalid_mark",
            "heard_stressed_text": heard,
            "judge": judge,
            "word_results": [],
        }

    normalized_heard = normalize_ukrainian_text(heard, keep_acute=True)
    heard_tokens = normalized_heard.split()
    expected_words = item["words"]
    if len(heard_tokens) != len(expected_words):
        return {
            "passed": False,
            "reason": "stress_word_mismatch",
            "heard_stressed_text": heard,
            "judge": judge,
            "word_results": [],
        }

    word_results: list[dict[str, Any]] = []
    first_failure_reason: str | None = None

    for token, word_spec in zip(heard_tokens, expected_words, strict=True):
        expected_bare = normalize_ukrainian_text(word_spec["word"])
        bare, indices, invalid_pos = extract_stress_indices(token)

        if bare != expected_bare:
            reason = "stress_word_mismatch"
            word_passed = False
        elif invalid_pos:
            reason = "stress_invalid_mark"
            word_passed = False
        elif not word_spec["requires_stress"]:
            if len(indices) > 1:
                reason = "stress_multiple_marks"
                word_passed = False
            else:
                reason = "ok"
                word_passed = True
        else:
            if len(indices) == 0:
                reason = "stress_unmarked"
                word_passed = False
            elif len(indices) > 1:
                reason = "stress_multiple_marks"
                word_passed = False
            elif indices[0] not in word_spec["accepted_vowel_indices"]:
                reason = "stress_wrong_position"
                word_passed = False
            else:
                reason = "ok"
                word_passed = True

        if not word_passed and first_failure_reason is None:
            first_failure_reason = reason

        word_results.append(
            {
                "expected_word": word_spec["word"],
                "heard_token": token,
                "observed_vowel_indices": indices,
                "accepted_vowel_indices": word_spec["accepted_vowel_indices"],
                "requires_stress": word_spec["requires_stress"],
                "passed": word_passed,
                "reason": reason,
            }
        )

    return {
        "passed": first_failure_reason is None,
        "reason": "ok" if first_failure_reason is None else first_failure_reason,
        "heard_stressed_text": heard,
        "judge": judge,
        "word_results": word_results,
    }


def _normalize_native_entries(item_id: str, raw_entry: Any) -> list[dict[str, Any]]:
    entries = raw_entry if isinstance(raw_entry, list) else [raw_entry]
    if not entries:
        raise SpeechBenchmarkError("native_reviews_invalid_schema", f"Native review list for {item_id!r} is empty.")
    validated: list[dict[str, Any]] = []
    for idx, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise SpeechBenchmarkError(
                "native_reviews_invalid_schema",
                f"Native review {item_id}[{idx}] must be an object.",
            )
        validated.append(
            {
                "reviewer": _require_str(entry.get("reviewer"), f"{item_id}[{idx}].reviewer"),
                "natural_ukrainian": _require_bool(
                    entry.get("natural_ukrainian"), f"{item_id}[{idx}].natural_ukrainian"
                ),
                "intended_word_clear": _require_bool(
                    entry.get("intended_word_clear"), f"{item_id}[{idx}].intended_word_clear"
                ),
                "stress_correct": _require_bool(entry.get("stress_correct"), f"{item_id}[{idx}].stress_correct"),
                "notes": entry.get("notes"),
            }
        )
    return validated


def score_native_review(item_id: str, raw_entry: Any) -> dict[str, Any]:
    """Score optional native-listener review entries for a single item."""
    if raw_entry is None:
        return {
            "reviewed": False,
            "passed": None,
            "natural_ukrainian": None,
            "intended_word_clear": None,
            "stress_correct": None,
            "review_count": 0,
            "reviews": [],
        }

    entries = _normalize_native_entries(item_id, raw_entry)
    natural_ok = all(e["natural_ukrainian"] for e in entries)
    word_ok = all(e["intended_word_clear"] for e in entries)
    stress_ok = all(e["stress_correct"] for e in entries)
    return {
        "reviewed": True,
        "passed": natural_ok and word_ok and stress_ok,
        "natural_ukrainian": natural_ok,
        "intended_word_clear": word_ok,
        "stress_correct": stress_ok,
        "review_count": len(entries),
        "reviews": entries,
    }


@dataclasses.dataclass(frozen=True)
class RunConfig:
    """Configuration for one speech benchmark scoring run."""

    manifest_path: pathlib.Path
    split: str
    clips_dir: pathlib.Path
    model_id: str
    asr_transcripts_path: pathlib.Path | None = None
    asr_command: str | None = None
    asr_timeout_seconds: int = 60
    stress_judgments_path: pathlib.Path | None = None
    native_reviews_path: pathlib.Path | None = None


def evaluate_benchmark(config: RunConfig) -> dict[str, Any]:
    """Run the full scoring pipeline and return the structured report dict."""
    if (config.asr_transcripts_path is None) == (config.asr_command is None):
        raise SpeechBenchmarkError(
            "invalid_asr_source",
            "Specify exactly one of --asr-transcripts or --asr-command.",
        )
    if config.asr_timeout_seconds <= 0:
        raise SpeechBenchmarkError("invalid_timeout", "--asr-timeout must be a positive integer.")

    manifest, items, all_item_ids, verified_shas = load_benchmark_splits(config.manifest_path, config.split)
    policy = manifest["scoring_policy"]
    gate_policy = policy["adoption_gate"]

    item_ids = [item["id"] for item in items]
    matched_clips, extra_clips = discover_clips(
        config.clips_dir,
        item_ids,
        policy["supported_audio_extensions"],
    )

    asr_map: dict[str, Any] = {}
    if config.asr_transcripts_path is not None:
        asr_map = load_json_mapping(
            config.asr_transcripts_path,
            wrapper_key="transcripts",
            known_ids=all_item_ids,
            label="asr_transcripts",
        )

    stress_map: dict[str, Any] = {}
    if config.stress_judgments_path is not None:
        stress_map = load_json_mapping(
            config.stress_judgments_path,
            wrapper_key="judgments",
            known_ids=all_item_ids,
            label="stress_judgments",
        )

    native_map: dict[str, Any] = {}
    if config.native_reviews_path is not None:
        native_map = load_json_mapping(
            config.native_reviews_path,
            wrapper_key="reviews",
            known_ids=all_item_ids,
            label="native_reviews",
        )

    item_reports: list[dict[str, Any]] = []
    for item in items:
        item_id = item["id"]
        clip_ok, clip_reason, clip_meta = _validate_clip_entry(config.clips_dir, matched_clips[item_id])

        if not clip_ok:
            asr_result = {
                "passed": False,
                "reason": clip_reason,
                "transcript": None,
                "normalized_transcript": None,
                "expected_normalized": normalize_ukrainian_text(item["text"]),
                "language": None,
                "language_verified": False,
            }
            stress_result = {
                "passed": False,
                "reason": clip_reason,
                "heard_stressed_text": None,
                "judge": None,
                "word_results": [],
            }
            native_result = score_native_review(item_id, native_map.get(item_id))
        else:
            if config.asr_command is not None:
                asr_record = run_asr_command(
                    config.asr_command,
                    matched_clips[item_id][0],
                    config.asr_timeout_seconds,
                )
            else:
                asr_record = asr_map.get(item_id)

            asr_result = score_asr(
                item,
                asr_record,
                required_language=policy["required_asr_language"],
            )
            stress_result = score_stress(item, stress_map.get(item_id))
            native_result = score_native_review(item_id, native_map.get(item_id))

        failure_reasons: list[str] = []
        if not clip_ok and clip_reason:
            failure_reasons.append(clip_reason)
        else:
            if not asr_result["passed"]:
                failure_reasons.append(asr_result["reason"])
            if policy["require_stress_judgment_for_pass"] and not stress_result["passed"]:
                failure_reasons.append(stress_result["reason"])
            if policy["native_failure_overrides_item_pass"] and native_result["passed"] is False:
                failure_reasons.append("native_review_failed")

        item_passed = len(failure_reasons) == 0
        item_reports.append(
            {
                "id": item_id,
                "split": item["split"],
                "kind": item["kind"],
                "text": item["text"],
                "stressed_text": item["stressed_text"],
                "homograph_pair_id": item["homograph_pair_id"],
                "clip": {"ok": clip_ok, "reason": clip_reason or "ok", **clip_meta},
                "asr": asr_result,
                "stress": stress_result,
                "native_review": native_result,
                "passed": item_passed,
                "failure_reasons": failure_reasons,
            }
        )

    total = len(item_reports)
    clips_ok_count = sum(1 for r in item_reports if r["clip"]["ok"])
    asr_scored_count = sum(1 for r in item_reports if r["clip"]["ok"] and r["asr"]["reason"] != "asr_missing")
    asr_pass_count = sum(1 for r in item_reports if r["asr"]["passed"])
    asr_lang_verified_count = sum(1 for r in item_reports if r["asr"].get("language_verified") is True)
    stress_scored_count = sum(
        1 for r in item_reports if r["clip"]["ok"] and r["stress"]["reason"] != "stress_missing"
    )
    both_scored_count = sum(
        1
        for r in item_reports
        if r["clip"]["ok"] and r["asr"]["reason"] != "asr_missing" and r["stress"]["reason"] != "stress_missing"
    )
    stress_pass_count = sum(1 for r in item_reports if r["stress"]["passed"])
    overall_pass_count = sum(1 for r in item_reports if r["passed"])

    homographs = [r for r in item_reports if r["kind"] == "homograph"]
    homograph_pass_count = sum(1 for r in homographs if r["passed"])
    homograph_rate = (homograph_pass_count / len(homographs)) if homographs else 1.0

    native_reviewed = [r for r in item_reports if r["native_review"]["reviewed"]]
    native_count = len(native_reviewed)
    native_natural_pass = sum(1 for r in native_reviewed if r["native_review"]["natural_ukrainian"])
    native_word_pass = sum(1 for r in native_reviewed if r["native_review"]["intended_word_clear"])
    native_stress_pass = sum(1 for r in native_reviewed if r["native_review"]["stress_correct"])

    asr_rate = asr_pass_count / total if total else 0.0
    stress_rate = stress_pass_count / total if total else 0.0
    overall_rate = overall_pass_count / total if total else 0.0
    native_natural_rate = (native_natural_pass / native_count) if native_count else None
    native_word_rate = (native_word_pass / native_count) if native_count else None
    native_stress_rate = (native_stress_pass / native_count) if native_count else None

    gate_reasons: list[str] = []
    if config.split != gate_policy["required_split"]:
        gate_reasons.append(f"adoption_gate_requires_{gate_policy['required_split']}_split")
    if gate_policy["require_full_coverage"]:
        if clips_ok_count != total:
            gate_reasons.append(f"incomplete_clip_coverage:{clips_ok_count}/{total}")
        if asr_scored_count != total:
            gate_reasons.append(f"incomplete_asr_coverage:{asr_scored_count}/{total}")
        if stress_scored_count != total:
            gate_reasons.append(f"incomplete_stress_coverage:{stress_scored_count}/{total}")
    if gate_policy["require_asr_language_verified"] and asr_lang_verified_count != total:
        gate_reasons.append(f"asr_language_unverified:{asr_lang_verified_count}/{total}")
    if asr_rate < gate_policy["min_asr_word_match_rate"]:
        gate_reasons.append(
            f"asr_rate_below_threshold:{asr_rate:.4f}<{gate_policy['min_asr_word_match_rate']:.4f}"
        )
    if stress_rate < gate_policy["min_stress_accuracy"]:
        gate_reasons.append(
            f"stress_rate_below_threshold:{stress_rate:.4f}<{gate_policy['min_stress_accuracy']:.4f}"
        )
    if homographs and homograph_rate < gate_policy["min_homograph_accuracy"]:
        gate_reasons.append(
            f"homograph_rate_below_threshold:{homograph_rate:.4f}<{gate_policy['min_homograph_accuracy']:.4f}"
        )
    if native_count < gate_policy["min_native_sample_size"]:
        gate_reasons.append(f"native_sample_too_small:{native_count}<{gate_policy['min_native_sample_size']}")
    else:
        assert native_natural_rate is not None
        assert native_word_rate is not None
        assert native_stress_rate is not None
        if native_natural_rate < gate_policy["min_native_natural_ukrainian_rate"]:
            gate_reasons.append(
                f"native_natural_below_threshold:{native_natural_rate:.4f}"
                f"<{gate_policy['min_native_natural_ukrainian_rate']:.4f}"
            )
        if native_word_rate < gate_policy["min_native_word_clear_rate"]:
            gate_reasons.append(
                f"native_word_clear_below_threshold:{native_word_rate:.4f}"
                f"<{gate_policy['min_native_word_clear_rate']:.4f}"
            )
        if native_stress_rate < gate_policy["min_native_stress_rate"]:
            gate_reasons.append(
                f"native_stress_below_threshold:{native_stress_rate:.4f}"
                f"<{gate_policy['min_native_stress_rate']:.4f}"
            )

    split_shas = {k: v for k, v in verified_shas.items() if k != "manifest"}
    return {
        "schema": REPORT_SCHEMA,
        "benchmark_id": manifest["benchmark_id"],
        "benchmark_version": manifest["version"],
        "status": "scored",
        "recorded_at": datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "candidate_voice": config.model_id,
        "split": config.split,
        "manifest_sha256": verified_shas["manifest"],
        "split_sha256": split_shas,
        "denominator": total,
        "scored_items": both_scored_count,
        "extra_clips": extra_clips,
        "summary": {
            "clips_ok": clips_ok_count,
            "asr_scored": asr_scored_count,
            "asr_passed": asr_pass_count,
            "asr_language_verified": asr_lang_verified_count,
            "asr_word_match_rate": round(asr_rate, 6),
            "stress_scored": stress_scored_count,
            "stress_passed": stress_pass_count,
            "stress_accuracy": round(stress_rate, 6),
            "homograph_total": len(homographs),
            "homograph_passed": homograph_pass_count,
            "homograph_accuracy": round(homograph_rate, 6),
            "overall_passed": overall_pass_count,
            "overall_pass_rate": round(overall_rate, 6),
            "native_review": {
                "status": "complete" if native_count >= gate_policy["min_native_sample_size"] else (
                    "partial" if native_count > 0 else "pending"
                ),
                "sample_size": native_count,
                "required_sample_size": gate_policy["min_native_sample_size"],
                "natural_ukrainian_passed": native_natural_pass,
                "natural_ukrainian_rate": round(native_natural_rate, 6) if native_natural_rate is not None else None,
                "intended_word_clear_passed": native_word_pass,
                "intended_word_clear_rate": round(native_word_rate, 6) if native_word_rate is not None else None,
                "stress_correct_passed": native_stress_pass,
                "stress_correct_rate": round(native_stress_rate, 6) if native_stress_rate is not None else None,
            },
        },
        "adoption_gate": {
            "evaluated": True,
            "passed": len(gate_reasons) == 0,
            "reasons": gate_reasons,
            "policy": gate_policy,
        },
        "items": item_reports,
    }


def write_report(report: dict[str, Any], output_path: pathlib.Path, *, overwrite: bool = False) -> None:
    """Write report JSON (write-once unless overwrite=True)."""
    if output_path.exists() and not overwrite:
        raise SpeechBenchmarkError(
            "output_exists",
            f"Refusing to overwrite existing report (pass --overwrite to replace): {output_path}",
        )
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def format_console_summary(report: dict[str, Any]) -> str:
    """Format a compact per-item and aggregate stdout summary."""
    summary = report["summary"]
    gate = report["adoption_gate"]
    lines = [
        (
            f"Benchmark: {report['benchmark_id']} v{report['benchmark_version']} "
            f"(split={report['split']}, voice={report['candidate_voice']})"
        ),
        (
            f"Overall: {summary['overall_passed']}/{report['denominator']} "
            f"(ASR {summary['asr_passed']}/{report['denominator']}, "
            f"Stress {summary['stress_passed']}/{report['denominator']}, "
            f"Homographs {summary['homograph_passed']}/{summary['homograph_total']}, "
            f"Native sample {summary['native_review']['sample_size']}/"
            f"{summary['native_review']['required_sample_size']})"
        ),
        (
            f"Adoption gate: {'PASS' if gate['passed'] else 'FAIL'}"
            + ("" if gate["passed"] else f" ({', '.join(gate['reasons'])})")
        ),
        "",
    ]
    for item in report["items"]:
        status = "PASS" if item["passed"] else f"FAIL ({', '.join(item['failure_reasons'])})"
        lines.append(f"  [{status}] {item['id']} | {item['stressed_text']}")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    default_manifest = pathlib.Path(__file__).resolve().parent / "v1" / "manifest.json"
    parser = argparse.ArgumentParser(
        description="Score a folder of Ukrainian speech clips against the stress-verified benchmark.",
    )
    parser.add_argument(
        "--manifest",
        type=pathlib.Path,
        default=default_manifest,
        help="Path to the versioned benchmark manifest.json.",
    )
    parser.add_argument(
        "--split",
        required=True,
        choices=["dev", "held_out", "all"],
        help="Benchmark split to evaluate ('held_out' is required for voice adoption).",
    )
    parser.add_argument(
        "--clips-dir",
        required=True,
        type=pathlib.Path,
        help="Directory containing audio clips named `<item_id>.<ext>`.",
    )
    parser.add_argument(
        "--model-id",
        required=True,
        help="Identifier of the candidate speech model / voice under test.",
    )
    parser.add_argument(
        "--asr-transcripts",
        type=pathlib.Path,
        default=None,
        help="JSON file mapping item_id to ASR transcript records.",
    )
    parser.add_argument(
        "--asr-command",
        type=str,
        default=None,
        help="External Ukrainian ASR command (no shell; supports {clip} placeholder).",
    )
    parser.add_argument(
        "--asr-timeout",
        type=int,
        default=60,
        help="Per-clip timeout in seconds for --asr-command (default: 60).",
    )
    parser.add_argument(
        "--stress-judgments",
        type=pathlib.Path,
        default=None,
        help="JSON file mapping item_id to stress judgment records.",
    )
    parser.add_argument(
        "--native-reviews",
        type=pathlib.Path,
        default=None,
        help="Optional JSON file mapping item_id to native-listener review records.",
    )
    parser.add_argument(
        "--output",
        required=True,
        type=pathlib.Path,
        help="Destination path for the JSON score report (write-once unless --overwrite).",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Allow replacing an existing --output report file.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    config = RunConfig(
        manifest_path=args.manifest,
        split=args.split,
        clips_dir=args.clips_dir,
        model_id=args.model_id,
        asr_transcripts_path=args.asr_transcripts,
        asr_command=args.asr_command,
        asr_timeout_seconds=args.asr_timeout,
        stress_judgments_path=args.stress_judgments,
        native_reviews_path=args.native_reviews,
    )
    try:
        report = evaluate_benchmark(config)
        write_report(report, args.output, overwrite=args.overwrite)
    except SpeechBenchmarkError as exc:
        print(f"ERROR [{exc.code}]: {exc.message}", file=sys.stderr)
        return 2

    print(format_console_summary(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
