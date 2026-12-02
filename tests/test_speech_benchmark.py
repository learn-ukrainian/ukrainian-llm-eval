"""Tests for the Ukrainian speech benchmark runner and v1 dataset integrity.

Primary CTO-approved defect class:
  A clip for the wrong word or wrong stress scores as a pass.
"""

from __future__ import annotations

import importlib.util
import json
import pathlib
import sys
from typing import Any

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SPEECH_DIR = REPO_ROOT / "benchmarks" / "speech"
MANIFEST_PATH = SPEECH_DIR / "v1" / "manifest.json"


def _load_speech_runner() -> Any:
    spec = importlib.util.spec_from_file_location("speech_benchmark_runner", SPEECH_DIR / "runner.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


runner = _load_speech_runner()


def _make_passing_inputs(
    tmp_path: pathlib.Path,
    split: str = "held_out",
) -> tuple[pathlib.Path, pathlib.Path, pathlib.Path, pathlib.Path, list[dict[str, Any]]]:
    """Build synthetic clips, ASR transcripts, stress judgments, and native reviews in tmp_path."""
    _, items, _, _ = runner.load_benchmark_splits(MANIFEST_PATH, split)
    clips_dir = tmp_path / "clips"
    clips_dir.mkdir()
    transcripts: dict[str, Any] = {}
    judgments: dict[str, Any] = {}
    reviews: dict[str, Any] = {}

    for idx, item in enumerate(items):
        (clips_dir / f"{item['id']}.wav").write_bytes(b"RIFF\x00\x00\x00\x00WAVEfmt ")
        transcripts[item["id"]] = {"transcript": item["text"], "language": "uk", "model": "fake-asr"}
        judgments[item["id"]] = {
            "heard_stressed_text": item["accepted_stressed_forms"][0],
            "judge": "fake-stress-judge",
        }
        if idx < 10:
            reviews[item["id"]] = {
                "reviewer": "native-1",
                "natural_ukrainian": True,
                "intended_word_clear": True,
                "stress_correct": True,
            }

    asr_path = tmp_path / "asr.json"
    stress_path = tmp_path / "stress.json"
    native_path = tmp_path / "native.json"
    asr_path.write_text(json.dumps({"transcripts": transcripts}, ensure_ascii=False), encoding="utf-8")
    stress_path.write_text(json.dumps({"judgments": judgments}, ensure_ascii=False), encoding="utf-8")
    native_path.write_text(json.dumps({"reviews": reviews}, ensure_ascii=False), encoding="utf-8")
    return clips_dir, asr_path, stress_path, native_path, items


def test_v1_dataset_integrity_and_seed_coverage() -> None:
    """Defect class: corrupted split SHA, missing dictionary source, wrong vowel index, or missing seed item."""
    manifest, items, all_ids, _ = runner.load_benchmark_splits(MANIFEST_PATH, "all")
    assert manifest["denominator"]["total_items"] == 40
    assert len(items) == 40
    assert len(all_ids) == 40

    dev_items = [item for item in items if item["split"] == "dev"]
    held_out_items = [item for item in items if item["split"] == "held_out"]
    assert len(dev_items) == 20
    assert len(held_out_items) == 20
    assert {i["id"] for i in dev_items}.isdisjoint({i["id"] for i in held_out_items})

    expected_seed_words = {
        "привіт",
        "дякую",
        "мама",
        "вода",
        "книга",
        "паляниця",
        "Укрзалізниця",
        "кілометр",
        "помилка",
        "випадок",
        "завдання",
        "чорнослив",
        "фартух",
        "дочка",
        "одинадцять",
        "черговий",
        "разом",
        "ознака",
        "олень",
        "сантиметр",
        "запитання",
        "предмет",
        "новий",
        "вимова",
        "читання",
        "український",
    }
    actual_single_words = {item["text"] for item in items if item["kind"] == "word"}
    assert actual_single_words == expected_seed_words

    homograph_stressed = {item["stressed_text"] for item in items if item["kind"] == "homograph"}
    assert homograph_stressed == {
        "доро́га",
        "дорога́",
        "за́мок",
        "замо́к",
        "а́тлас",
        "атла́с",
        "вида́ння",
        "видання́",
    }

    for item in items:
        assert item["sense_uk"].strip()
        assert item["sense_source"]["dictionary"].strip()
        assert item["sense_source"]["url"].startswith("https://")
        assert item["accepted_stressed_forms"]
        for word_spec in item["words"]:
            assert word_spec["stress_source"]["authority"].strip()
            assert word_spec["stress_source"]["verified_date"] == "2026-12-02"
            if word_spec["requires_stress"]:
                for variant in word_spec["accepted_stressed_variants"]:
                    bare, indices, invalid = runner.extract_stress_indices(variant)
                    assert not invalid
                    assert bare.casefold() == word_spec["word"].casefold()
                    assert len(indices) == 1
                    assert indices[0] in word_spec["accepted_vowel_indices"]


def test_wrong_word_clip_fails_even_if_stress_judgment_matches(tmp_path: pathlib.Path) -> None:
    """Defect class: a clip for the wrong word scores as a pass."""
    clips_dir, asr_path, stress_path, native_path, _ = _make_passing_inputs(tmp_path, split="dev")
    asr_data = json.loads(asr_path.read_text(encoding="utf-8"))
    asr_data["transcripts"]["w05_knyha"]["transcript"] = "вода"
    asr_path.write_text(json.dumps(asr_data, ensure_ascii=False), encoding="utf-8")

    report = runner.evaluate_benchmark(
        runner.RunConfig(
            manifest_path=MANIFEST_PATH,
            split="dev",
            clips_dir=clips_dir,
            model_id="fake-voice",
            asr_transcripts_path=asr_path,
            stress_judgments_path=stress_path,
            native_reviews_path=native_path,
        )
    )
    by_id = {item["id"]: item for item in report["items"]}
    assert by_id["w05_knyha"]["asr"]["passed"] is False
    assert by_id["w05_knyha"]["asr"]["reason"] == "asr_word_mismatch"
    assert by_id["w05_knyha"]["passed"] is False
    assert "asr_word_mismatch" in by_id["w05_knyha"]["failure_reasons"]


def test_wrong_stress_clip_fails_even_when_asr_matches(tmp_path: pathlib.Path) -> None:
    """Defect class: a clip with wrong lexical stress scores as a pass."""
    clips_dir, asr_path, stress_path, native_path, _ = _make_passing_inputs(tmp_path, split="held_out")
    stress_data = json.loads(stress_path.read_text(encoding="utf-8"))
    # Wrong stress on чорнослив (чорносли́в instead of чорно́слив) and swapped homograph замок.
    stress_data["judgments"]["w15_chornoslyv"]["heard_stressed_text"] = "чорносли́в"
    stress_data["judgments"]["h03a_zamok_castle"]["heard_stressed_text"] = "замо́к"
    stress_data["judgments"]["p05_staryi_zamok"]["heard_stressed_text"] = "стари́й замо́к"
    stress_path.write_text(json.dumps(stress_data, ensure_ascii=False), encoding="utf-8")

    report = runner.evaluate_benchmark(
        runner.RunConfig(
            manifest_path=MANIFEST_PATH,
            split="held_out",
            clips_dir=clips_dir,
            model_id="fake-voice",
            asr_transcripts_path=asr_path,
            stress_judgments_path=stress_path,
            native_reviews_path=native_path,
        )
    )
    by_id = {item["id"]: item for item in report["items"]}
    for bad_id in ("w15_chornoslyv", "h03a_zamok_castle", "p05_staryi_zamok"):
        assert by_id[bad_id]["asr"]["passed"] is True
        assert by_id[bad_id]["stress"]["passed"] is False
        assert by_id[bad_id]["stress"]["reason"] == "stress_wrong_position"
        assert by_id[bad_id]["passed"] is False

    assert report["adoption_gate"]["passed"] is False
    assert any(r.startswith("homograph_rate_below_threshold") for r in report["adoption_gate"]["reasons"])


def test_dual_stress_pomylka_accepts_both_normative_variants_and_rejects_wrong_or_double(
    tmp_path: pathlib.Path,
) -> None:
    """Defect class: dual-stress word rejects a valid variant or passes an invalid/double-stressed realization."""
    clips_dir, asr_path, stress_path, native_path, _ = _make_passing_inputs(tmp_path, split="dev")

    for variant, expected_pass, expected_reason in (
        ("по́милка", True, "ok"),
        ("поми́лка", True, "ok"),
        ("помилка́", False, "stress_wrong_position"),
        ("по́ми́лка", False, "stress_multiple_marks"),
        ("помилка", False, "stress_unmarked"),
    ):
        stress_data = json.loads(stress_path.read_text(encoding="utf-8"))
        stress_data["judgments"]["w08_pomylka"]["heard_stressed_text"] = variant
        stress_path.write_text(json.dumps(stress_data, ensure_ascii=False), encoding="utf-8")

        report = runner.evaluate_benchmark(
            runner.RunConfig(
                manifest_path=MANIFEST_PATH,
                split="dev",
                clips_dir=clips_dir,
                model_id="fake-voice",
                asr_transcripts_path=asr_path,
                stress_judgments_path=stress_path,
                native_reviews_path=native_path,
            )
        )
        item = next(i for i in report["items"] if i["id"] == "w08_pomylka")
        assert item["stress"]["passed"] is expected_pass
        assert item["stress"]["reason"] == expected_reason
        assert item["passed"] is expected_pass


def test_fail_closed_on_missing_stress_russian_script_wrong_language_and_native_veto(
    tmp_path: pathlib.Path,
) -> None:
    """Defect class: missing stress judgment, Russian script/language, or native rejection scores as pass."""
    clips_dir, asr_path, stress_path, native_path, _ = _make_passing_inputs(tmp_path, split="held_out")

    asr_data = json.loads(asr_path.read_text(encoding="utf-8"))
    asr_data["transcripts"]["w16_fartukh"]["transcript"] = "фартухъ"
    asr_data["transcripts"]["w17_odynadtsiat"]["language"] = "ru"
    asr_data["transcripts"]["w22_zapytannia"]["status"] = "error"
    asr_path.write_text(json.dumps(asr_data, ensure_ascii=False), encoding="utf-8")

    stress_data = json.loads(stress_path.read_text(encoding="utf-8"))
    del stress_data["judgments"]["w18_cherhovyi"]
    stress_data["judgments"]["w23_predmet"]["status"] = "unintelligible"
    stress_path.write_text(json.dumps(stress_data, ensure_ascii=False), encoding="utf-8")

    native_data = json.loads(native_path.read_text(encoding="utf-8"))
    native_data["reviews"]["w14_ukrzaliznytsia"]["natural_ukrainian"] = False
    native_path.write_text(json.dumps(native_data, ensure_ascii=False), encoding="utf-8")

    report = runner.evaluate_benchmark(
        runner.RunConfig(
            manifest_path=MANIFEST_PATH,
            split="held_out",
            clips_dir=clips_dir,
            model_id="fake-voice",
            asr_transcripts_path=asr_path,
            stress_judgments_path=stress_path,
            native_reviews_path=native_path,
        )
    )
    by_id = {item["id"]: item for item in report["items"]}

    assert by_id["w16_fartukh"]["passed"] is False
    assert by_id["w16_fartukh"]["asr"]["reason"] == "asr_non_ukrainian_script"

    assert by_id["w17_odynadtsiat"]["passed"] is False
    assert by_id["w17_odynadtsiat"]["asr"]["reason"] == "asr_wrong_language"

    assert by_id["w18_cherhovyi"]["passed"] is False
    assert by_id["w18_cherhovyi"]["stress"]["reason"] == "stress_missing"

    assert by_id["w22_zapytannia"]["passed"] is False
    assert by_id["w22_zapytannia"]["asr"]["reason"] == "asr_error"

    assert by_id["w23_predmet"]["passed"] is False
    assert by_id["w23_predmet"]["stress"]["reason"] == "stress_unintelligible"

    assert by_id["w14_ukrzaliznytsia"]["asr"]["passed"] is True
    assert by_id["w14_ukrzaliznytsia"]["stress"]["passed"] is True
    assert by_id["w14_ukrzaliznytsia"]["passed"] is False
    assert "native_review_failed" in by_id["w14_ukrzaliznytsia"]["failure_reasons"]
    assert report["adoption_gate"]["passed"] is False


def test_clip_errors_empty_missing_and_ambiguous_fail_closed(tmp_path: pathlib.Path) -> None:
    """Defect class: missing, empty, or duplicate clips score as pass."""
    clips_dir, asr_path, stress_path, native_path, _ = _make_passing_inputs(tmp_path, split="held_out")
    (clips_dir / "w19_oznaka.wav").unlink()
    (clips_dir / "w20_olen.wav").write_bytes(b"")
    (clips_dir / "w21_santymetr.mp3").write_bytes(b"ID3fake")

    report = runner.evaluate_benchmark(
        runner.RunConfig(
            manifest_path=MANIFEST_PATH,
            split="held_out",
            clips_dir=clips_dir,
            model_id="fake-voice",
            asr_transcripts_path=asr_path,
            stress_judgments_path=stress_path,
            native_reviews_path=native_path,
        )
    )
    by_id = {item["id"]: item for item in report["items"]}
    assert by_id["w19_oznaka"]["clip"]["reason"] == "clip_missing"
    assert by_id["w19_oznaka"]["passed"] is False
    assert by_id["w20_olen"]["clip"]["reason"] == "clip_empty"
    assert by_id["w20_olen"]["passed"] is False
    assert by_id["w21_santymetr"]["clip"]["reason"] == "clip_ambiguous"
    assert by_id["w21_santymetr"]["passed"] is False


def test_clean_held_out_run_passes_adoption_gate_and_dev_cannot_pass_gate(tmp_path: pathlib.Path) -> None:
    """Defect class: valid held-out run rejected or dev split mistakenly satisfies held-out adoption gate."""
    held_dir = tmp_path / "held"
    held_dir.mkdir()
    clips_h, asr_h, stress_h, native_h, _ = _make_passing_inputs(held_dir, split="held_out")
    report_h = runner.evaluate_benchmark(
        runner.RunConfig(
            manifest_path=MANIFEST_PATH,
            split="held_out",
            clips_dir=clips_h,
            model_id="clean-voice",
            asr_transcripts_path=asr_h,
            stress_judgments_path=stress_h,
            native_reviews_path=native_h,
        )
    )
    assert report_h["summary"]["overall_passed"] == 20
    assert report_h["adoption_gate"]["passed"] is True
    assert report_h["adoption_gate"]["reasons"] == []

    dev_dir = tmp_path / "dev"
    dev_dir.mkdir()
    clips_d, asr_d, stress_d, native_d, _ = _make_passing_inputs(dev_dir, split="dev")
    report_d = runner.evaluate_benchmark(
        runner.RunConfig(
            manifest_path=MANIFEST_PATH,
            split="dev",
            clips_dir=clips_d,
            model_id="clean-voice",
            asr_transcripts_path=asr_d,
            stress_judgments_path=stress_d,
            native_reviews_path=native_d,
        )
    )
    assert report_d["summary"]["overall_passed"] == 20
    assert report_d["adoption_gate"]["passed"] is False
    assert "adoption_gate_requires_held_out_split" in report_d["adoption_gate"]["reasons"]


def test_asr_command_cli_and_write_once_output(tmp_path: pathlib.Path) -> None:
    """Defect class: external ASR command transport or write-once output protection fails."""
    clips_dir, _, stress_path, native_path, items = _make_passing_inputs(tmp_path, split="held_out")
    expected_by_id = {item["id"]: item["text"] for item in items}
    lookup_path = tmp_path / "lookup.json"
    lookup_path.write_text(json.dumps(expected_by_id, ensure_ascii=False), encoding="utf-8")

    fake_asr = tmp_path / "fake_asr.py"
    fake_asr.write_text(
        "import json, pathlib, sys\n"
        "lookup = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding='utf-8'))\n"
        "stem = pathlib.Path(sys.argv[2]).stem\n"
        "print(json.dumps({'transcript': lookup[stem], 'language': 'uk'}, ensure_ascii=False))\n",
        encoding="utf-8",
    )

    out_path = tmp_path / "report.json"
    cmd = f'"{sys.executable}" "{fake_asr}" "{lookup_path}" {{clip}}'
    rc = runner.main(
        [
            "--manifest",
            str(MANIFEST_PATH),
            "--split",
            "held_out",
            "--clips-dir",
            str(clips_dir),
            "--model-id",
            "cli-voice",
            "--asr-command",
            cmd,
            "--stress-judgments",
            str(stress_path),
            "--native-reviews",
            str(native_path),
            "--output",
            str(out_path),
        ]
    )
    assert rc == 0
    written = json.loads(out_path.read_text(encoding="utf-8"))
    assert written["summary"]["overall_passed"] == 20
    assert written["adoption_gate"]["passed"] is True

    # Write-once guard refuses second run without --overwrite.
    rc_second = runner.main(
        [
            "--manifest",
            str(MANIFEST_PATH),
            "--split",
            "held_out",
            "--clips-dir",
            str(clips_dir),
            "--model-id",
            "cli-voice",
            "--asr-command",
            cmd,
            "--stress-judgments",
            str(stress_path),
            "--output",
            str(out_path),
        ]
    )
    assert rc_second == 2


def test_tampered_split_file_fails_closed(tmp_path: pathlib.Path) -> None:
    """Defect class: modified benchmark split bypasses manifest SHA-256 verification."""
    v1_copy = tmp_path / "v1"
    v1_copy.mkdir()
    for name in ("manifest.json", "dev.json", "held_out.json"):
        (v1_copy / name).write_bytes((SPEECH_DIR / "v1" / name).read_bytes())

    held_path = v1_copy / "held_out.json"
    held_path.write_text(held_path.read_text(encoding="utf-8") + "\n", encoding="utf-8")

    with pytest.raises(runner.SpeechBenchmarkError) as exc_info:
        runner.load_benchmark_splits(v1_copy / "manifest.json", "held_out")
    assert exc_info.value.code == "split_sha256_mismatch"


def test_unknown_item_id_in_annotations_fails_closed(tmp_path: pathlib.Path) -> None:
    """Defect class: misspelled item ID in transcripts/judgments silently ignored."""
    clips_dir, asr_path, stress_path, _, _ = _make_passing_inputs(tmp_path, split="dev")
    asr_data = json.loads(asr_path.read_text(encoding="utf-8"))
    asr_data["transcripts"]["w99_typo_item"] = {"transcript": "привіт", "language": "uk"}
    asr_path.write_text(json.dumps(asr_data, ensure_ascii=False), encoding="utf-8")

    with pytest.raises(runner.SpeechBenchmarkError) as exc_info:
        runner.evaluate_benchmark(
            runner.RunConfig(
                manifest_path=MANIFEST_PATH,
                split="dev",
                clips_dir=clips_dir,
                model_id="fake-voice",
                asr_transcripts_path=asr_path,
                stress_judgments_path=stress_path,
            )
        )
    assert exc_info.value.code == "unknown_item_id"


def test_symlink_loop_and_malformed_manifest_types_fail_closed(tmp_path: pathlib.Path) -> None:
    """Defect class: symlink loop (OSError on Python 3.13+/RuntimeError on 3.12) or malformed JSON crashes runner."""
    clips_dir, asr_path, stress_path, _, _ = _make_passing_inputs(tmp_path, split="held_out")
    loop_clip = clips_dir / "w14_ukrzaliznytsia.wav"
    loop_clip.unlink()
    loop_clip.symlink_to(loop_clip)

    report = runner.evaluate_benchmark(
        runner.RunConfig(
            manifest_path=MANIFEST_PATH,
            split="held_out",
            clips_dir=clips_dir,
            model_id="fake-voice",
            asr_transcripts_path=asr_path,
            stress_judgments_path=stress_path,
        )
    )
    by_id = {item["id"]: item for item in report["items"]}
    assert by_id["w14_ukrzaliznytsia"]["clip"]["ok"] is False
    assert by_id["w14_ukrzaliznytsia"]["clip"]["reason"] in ("clip_unresolvable", "clip_not_regular_file")
    assert by_id["w14_ukrzaliznytsia"]["passed"] is False

    bad_manifest = tmp_path / "bad_manifest.json"
    bad_manifest.write_text(
        json.dumps(
            {
                "schema": runner.MANIFEST_SCHEMA,
                "benchmark_id": "uk-speech-stress",
                "version": "1.0.0",
                "splits": {"dev": "not-a-dict", "held_out": {}},
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(runner.SpeechBenchmarkError) as exc_info:
        runner.load_manifest(bad_manifest)
    assert exc_info.value.code == "manifest_invalid_schema"


def test_custom_manifest_weakening_required_split_and_unverified_asr_language_fail_closed(
    tmp_path: pathlib.Path,
) -> None:
    """Defect class: custom manifest sets required_split='dev' or omits ASR language on held_out adoption gate."""
    bad_gate_manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    bad_gate_manifest["scoring_policy"]["adoption_gate"]["required_split"] = "dev"
    bad_manifest_path = tmp_path / "weak_manifest.json"
    bad_manifest_path.write_text(json.dumps(bad_gate_manifest, ensure_ascii=False), encoding="utf-8")

    with pytest.raises(runner.SpeechBenchmarkError) as exc_info:
        runner.load_manifest(bad_manifest_path)
    assert exc_info.value.code == "manifest_invalid_schema"

    clips_dir, asr_path, stress_path, native_path, _ = _make_passing_inputs(tmp_path, split="held_out")
    asr_data = json.loads(asr_path.read_text(encoding="utf-8"))
    del asr_data["transcripts"]["w14_ukrzaliznytsia"]["language"]
    asr_path.write_text(json.dumps(asr_data, ensure_ascii=False), encoding="utf-8")

    report = runner.evaluate_benchmark(
        runner.RunConfig(
            manifest_path=MANIFEST_PATH,
            split="held_out",
            clips_dir=clips_dir,
            model_id="unverified-lang-voice",
            asr_transcripts_path=asr_path,
            stress_judgments_path=stress_path,
            native_reviews_path=native_path,
        )
    )
    assert report["manifest_sha256"] == runner.sha256_file(MANIFEST_PATH)
    assert report["summary"]["asr_language_verified"] == 19
    assert report["adoption_gate"]["passed"] is False
    assert "asr_language_unverified:19/20" in report["adoption_gate"]["reasons"]
