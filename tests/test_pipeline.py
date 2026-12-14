#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Comprehensive pipeline tests (compatible with both pytest and python -m unittest)."""
from __future__ import annotations

import csv
import io
import json
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from PIL import Image

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
RULES_DIR = REPO_ROOT / "rules"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import apply_captions  # noqa: E402
import build_tag_table  # noqa: E402
import common  # noqa: E402
import lookup_chars  # noqa: E402
import make_thumbs  # noqa: E402
import merge_captions  # noqa: E402
import parse_descriptions  # noqa: E402
import validate_captions  # noqa: E402


def _reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    out: dict[str, object] = {}
    for k, v in pairs:
        if k in out:
            raise AssertionError(f"Duplicate JSON key detected: {k!r}")
        out[k] = v
    return out


def _make_filler_tags(n: int) -> list[str]:
    base = [
        "1girl", "solo", "blonde hair", "long hair", "blue eyes", "smile",
        "looking at viewer", "blush", "open mouth", "small breasts",
        "white dress", "frills", "ribbon", "shoes", "standing", "arms up",
        "indoors", "window", "curtains", "day", "soft lighting", "warm tone",
        "upper body", "cowboy shot", "straight-on", "thighhighs", "collarbone",
        "navel", "bare shoulders", "sidelocks", "ahoge", "hairclip", "choker",
        "bracelet", "earrings", "table", "chair", "bed", "pillow", "sunlight",
        "bokeh", "depth of field", "blurry background", "simple background",
        "pleated skirt", "necktie", "cardigan", "loafers", "socks",
    ]
    return base[:n]


class TestRulesIntegrity(unittest.TestCase):
    def test_all_json_rules_valid_and_no_duplicate_keys(self) -> None:
        json_files = sorted(RULES_DIR.glob("*.json"))
        self.assertGreaterEqual(len(json_files), 5)
        for jf in json_files:
            raw = jf.read_text(encoding="utf-8")
            data = json.loads(raw, object_pairs_hook=_reject_duplicate_keys)
            self.assertIsInstance(data, dict, f"{jf.name} should be a JSON object")

    def test_neg_keep_no_duplicates_and_no_typos(self) -> None:
        raw_lines = [
            ln.strip()
            for ln in (RULES_DIR / "neg_keep.txt").read_text(encoding="utf-8").splitlines()
            if ln.strip() and not ln.strip().startswith("#")
        ]
        self.assertEqual(len(raw_lines), len(set(raw_lines)), "Duplicate entries in neg_keep.txt")
        self.assertIn("no panties", raw_lines)
        self.assertIn("no bra", raw_lines)
        self.assertIn("no humans", raw_lines)

    def test_load_rules_contract(self) -> None:
        rules = common.load_rules()
        for key in ("vision_fix", "whitelist", "neg_keep", "banned", "parent_fold", "slots", "prompt_templates"):
            self.assertIn(key, rules)
        self.assertIn("banned_all", rules["banned"])
        self.assertIn("score_year_re", rules["banned"])


class TestMakeThumbs(unittest.TestCase):
    def test_large_resize_rgba_flatten_and_skip_existing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "src"
            dst = root / "thumbs"
            src.mkdir()

            large = Image.new("RGB", (3000, 1500), (120, 40, 200))
            large.save(src / "0001.png")

            rgba = Image.new("RGBA", (800, 600), (255, 0, 0, 128))
            rgba.save(src / "0002.png")

            stats1 = make_thumbs.run_make_thumbs(src, dst, long_edge=1536, max_mb=2.0)
            self.assertEqual(stats1["created"], 2)
            self.assertEqual(stats1["skipped"], 0)
            self.assertEqual(stats1["failed"], 0)

            with Image.open(dst / "0001.jpg") as im1:
                self.assertEqual(im1.mode, "RGB")
                self.assertLessEqual(max(im1.size), 1536)
            with Image.open(dst / "0002.jpg") as im2:
                self.assertEqual(im2.mode, "RGB")

            # Re-run skips existing
            stats2 = make_thumbs.run_make_thumbs(src, dst, long_edge=1536, max_mb=2.0)
            self.assertEqual(stats2["created"], 0)
            self.assertEqual(stats2["skipped"], 2)


class TestBuildTagTable(unittest.TestCase):
    def test_gap_matrix_char_freq_and_incremental_per_image(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ds = root / "dataset"
            ds.mkdir()
            for i in range(1, 5):
                Image.new("RGB", (64, 64)).save(ds / f"000{i}.jpg")
                (ds / f"000{i}.txt").write_text(
                    ", @myart, 1girl, solo, katou_megumi_(saekano), blue_eyes, soft lighting",
                    encoding="utf-8",
                )

            per_img = root / "per_image.json"
            common.atomic_write_json(per_img, {"legacy_stem": {"tags_a": ["1boy"], "custom_note": "keep"}})

            out_table = root / "tag_table.csv"
            out_todo = root / "review_todo.csv"
            out_chars = root / "char_freq.csv"

            stats = build_tag_table.run_build_tag_table(
                dataset=ds,
                out_table=out_table,
                out_todo=out_todo,
                out_chars=out_chars,
                per_image_path=per_img,
                min_char_freq=4,
                trigger="@myart",
            )
            self.assertEqual(stats["images"], 4)

            with out_todo.open("r", encoding="utf-8-sig") as fh:
                todo_rows = list(csv.DictReader(fh))
            self.assertEqual(len(todo_rows), 4)
            self.assertIn("missing_slots", todo_rows[0])
            self.assertIn("preset", todo_rows[0])

            with out_chars.open("r", encoding="utf-8-sig") as fh:
                char_rows = list(csv.DictReader(fh))
            self.assertEqual(len(char_rows), 1)
            self.assertEqual(char_rows[0]["count"], "4")
            self.assertEqual(char_rows[0]["meets_threshold"], "true")

            per_data = common.load_per_image(per_img)
            self.assertIn("legacy_stem", per_data, "Incremental upsert must not truncate pre-existing stems")
            self.assertIn("0001", per_data)


class TestParseDescriptions(unittest.TestCase):
    def test_json_and_legacy_parsing_defenses_and_crop_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            desc = root / "desc"
            desc.mkdir()
            crops = root / "crops"
            (crops / "agent_a").mkdir(parents=True)
            (crops / "agent_a" / "0001_crop.jpg").write_bytes(b"jpg")

            # 1. Strict JSON with misplaced pose in COMPOSITION and bright indoor light whitelist
            (desc / "0001.json").write_text(
                json.dumps({
                    "PEOPLE": ["1girl", "solo"],
                    "HAIR": ["blonde hair"],
                    "EYES": ["blue eyes"],
                    "POSE": ["sitting"],
                    "COMPOSITION": ["standing", "cowboy shot"],
                    "LIGHTING": ["bright indoor light"],
                    "WATERMARK": ["none"],
                }),
                encoding="utf-8",
            )

            # 2. Legacy KEY: val with parenthetical comment, kaomoji :3, and no cum negative
            (desc / "0002.txt").write_text(
                "\n".join([
                    "PEOPLE: 1girl, solo",
                    "EXPRESSION: smile (slightly parted), :3",
                    "COMPOSITION: kneeling, upper body",
                    "FLUIDS: no cum",
                    "WATERMARK: none",
                ]),
                encoding="utf-8",
            )

            # 3. Refused -> failure ledger without fallback
            (desc / "0003.txt").write_text("Sorry, I cannot process this image.", encoding="utf-8")

            out_json = root / "supplement.json"
            out_failed = root / "failed.txt"
            out_review = root / "review.txt"
            stats = parse_descriptions.run_parse_descriptions(
                desc_dir=desc,
                out_json=out_json,
                out_failed=out_failed,
                out_review=out_review,
                crop_root=crops,
            )
            self.assertEqual(stats["parsed"], 2)
            self.assertEqual(stats["failed"], 1)
            self.assertEqual(stats["cleaned_crops"], 1)
            self.assertFalse((crops / "agent_a").exists())

            sup = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertIn("standing", sup["0001"]["slots"]["3"])
            self.assertIn("sitting", sup["0001"]["slots"]["3"])
            self.assertIn("bright indoor light", sup["0001"]["slots"]["5"])
            self.assertIn(":3", sup["0002"]["slots"]["2"])
            self.assertIn("kneeling", sup["0002"]["slots"]["3"])
            self.assertNotIn("no cum", [t for v in sup["0002"]["slots"].values() for t in v])

            failed_text = out_failed.read_text(encoding="utf-8")
            self.assertIn("0003\trefused", failed_text)
            self.assertNotIn("0003", sup)

    def test_whitelist_preserved_before_char_prefix_strip(self) -> None:
        rules = common.load_rules()
        res = common.normalize_token(
            "bright indoor light",
            rules,
            strip_char_prefixes={"bright"},
        )
        self.assertEqual(res, ["bright indoor light"])


class TestLookupChars(unittest.TestCase):
    def test_animadex_resolution_and_offline_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            freq_csv = root / "char_freq.csv"
            freq_csv.write_text("tag,count\nkatou_megumi_(saekano),10\nlow_freq,2\n", encoding="utf-8")
            out_json = root / "char_roster.json"
            cache_path = root / "char_cache.jsonl"

            fake_resp = {
                "results": [
                    {
                        "slug": "katou_megumi_(saekano)",
                        "name": "katou megumi",
                        "trigger": "katou megumi, saenai heroine no sodatekata",
                        "copyright": "saenai heroine no sodatekata",
                    }
                ]
            }
            with mock.patch("common.http_get_json", return_value=fake_resp):
                rc = lookup_chars.main([
                    "--char-freq", str(freq_csv),
                    "--min-freq", "4",
                    "--out", str(out_json),
                    "--cache", str(cache_path),
                ])
            self.assertEqual(rc, 0)
            roster = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertIn("katou_megumi_(saekano)", roster)
            self.assertNotIn("low_freq", roster)
            self.assertEqual(roster["katou_megumi_(saekano)"]["anima_tag"], "katou megumi")
            self.assertTrue(roster["katou_megumi_(saekano)"]["confirmed"])

            # Offline fallback via local dict
            local_dict = root / "dict.csv"
            local_dict.write_text("name,post_count\nfrieren,10000\n", encoding="utf-8")
            out_off = root / "char_offline.json"
            rc_off = lookup_chars.main([
                "--tags", "frieren",
                "--out", str(out_off),
                "--local-dict", str(local_dict),
                "--offline",
            ])
            self.assertEqual(rc_off, 0)
            off_roster = json.loads(out_off.read_text(encoding="utf-8"))
            self.assertEqual(off_roster["frieren"]["source"], "local_dict")
            self.assertFalse(off_roster["frieren"]["confirmed"])


class TestMergeCaptions(unittest.TestCase):
    def test_three_modes_folding_overrides_and_tiered_trim(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ds = root / "dataset"
            ds.mkdir()
            for stem in ("0001", "0002", "0003"):
                Image.new("RGB", (64, 64)).save(ds / f"{stem}.png")

            per_img = root / "per_image.json"
            common.atomic_write_json(per_img, {
                "0001": {"tags_a": ["1girl", "cat ears", "animal ears", "white dress", "dress", "watermark"]},
            })
            sup = root / "supplement.json"
            common.atomic_write_json(sup, {
                "0001": {
                    "slots": {
                        "1": ["1girl", "solo"],
                        "2": ["blue hair", "red hair", "blue eyes", "smile"],
                        "3": ["sitting"],
                        "4": ["indoors"],
                        "5": ["day", "soft lighting"],
                        "6": ["upper body"],
                    },
                    "watermark": {"present": False, "tokens": []},
                },
                "0002": {
                    "slots": {
                        "1": ["1girl", "solo"],
                        "2": ["black hair", "long hair", "green eyes", "blush", "sweat", "saliva", "jewelry", "earrings", "ribbon", "frills"],
                        "3": ["standing"],
                        "4": ["window", "curtains", "pillow", "couch", "bed", "chair", "table", "wall", "floor", "indoors", "simple background"],
                        "5": ["soft shadows", "low contrast", "warm tone", "cool tone", "backlighting", "rim lighting", "side lighting", "bokeh", "depth of field", "blurry background"],
                        "6": ["upper body", "cowboy shot"],
                    },
                    "watermark": {"present": False, "tokens": []},
                },
                "0003": {
                    "slots": {"1": ["1girl", "solo"], "2": ["pink hair"], "6": ["portrait"]},
                    "watermark": {"present": False, "tokens": []},
                },
            })
            drafts = root / "drafts"
            drafts.mkdir()
            (drafts / "0001.txt").write_text(", @myart, 1girl, red eyes, uncensored", encoding="utf-8")
            (drafts / "0002.txt").write_text(", @myart, 1girl, solo", encoding="utf-8")
            (drafts / "0003.txt").write_text(", @myart, 1girl, solo", encoding="utf-8")

            overrides = root / "overrides.json"
            common.atomic_write_json(overrides, {
                "0001": {"add": ["ahoge"], "remove": ["smile"]},
                "0002": {"add": ["soft shadows"], "remove": []},
                "0003": {"lock": True, "caption": "@myart, 1girl, solo, custom locked token"},
            })

            # 1. Three-source check (0001 folds animal ears & dress, detects multicolored hair, omits watermark)
            out3 = root / "out3"
            rc = merge_captions.main([
                "--mode", "three-source",
                "--trigger", "@myart",
                "--dataset", str(ds),
                "--out-dir", str(out3),
                "--supplement", str(sup),
                "--per-image", str(per_img),
                "--overrides", str(overrides),
                "--max-tags", "25",
                "--trim-mode", "auto",
            ])
            self.assertEqual(rc, 0)
            raw1 = (out3 / "0001.txt").read_bytes()
            self.assertFalse(raw1.endswith(b"\n"))
            cap1 = raw1.decode("utf-8")
            toks1 = [t.strip() for t in cap1.split(",")]
            self.assertEqual(toks1[0], "@myart")
            self.assertIn("cat ears", toks1)
            self.assertNotIn("animal ears", toks1)
            self.assertIn("white dress", toks1)
            self.assertNotIn("dress", toks1)
            self.assertIn("multicolored hair", toks1)
            self.assertNotIn("watermark", toks1)
            self.assertIn("ahoge", toks1)
            self.assertNotIn("smile", toks1)

            # Locked 0003 preserved verbatim
            self.assertEqual((out3 / "0003.txt").read_text(encoding="utf-8"), "@myart, 1girl, solo, custom locked token")

            # Auto-trim respects protected tokens + overrides.add (`soft shadows`) on 0002
            toks2 = [t.strip() for t in (out3 / "0002.txt").read_text(encoding="utf-8").split(",")]
            self.assertLessEqual(len(toks2) - 1, 25)
            self.assertIn("1girl", toks2)
            self.assertIn("solo", toks2)
            self.assertIn("soft shadows", toks2)

            # Idempotency: re-run produces identical output
            out3_b = root / "out3_b"
            merge_captions.main([
                "--mode", "three-source",
                "--trigger", "@myart",
                "--dataset", str(ds),
                "--out-dir", str(out3_b),
                "--supplement", str(sup),
                "--per-image", str(per_img),
                "--overrides", str(overrides),
                "--max-tags", "25",
                "--trim-mode", "auto",
            ])
            self.assertEqual((out3 / "0001.txt").read_bytes(), (out3_b / "0001.txt").read_bytes())

            # 2. Two-source: C cross-checks without overwriting B's blue eyes with red eyes
            out2 = root / "out2"
            merge_captions.main([
                "--mode", "two-source",
                "--trigger", "@myart",
                "--dataset", str(ds),
                "--out-dir", str(out2),
                "--supplement", str(sup),
                "--drafts-dir", str(drafts),
            ])
            cap2_1 = (out2 / "0001.txt").read_text(encoding="utf-8")
            self.assertIn("blue eyes", cap2_1)
            self.assertNotIn("red eyes", cap2_1)
            self.assertNotIn("uncensored", cap2_1)

            # 3. Vision-only ignores A and C
            outv = root / "outv"
            merge_captions.main([
                "--mode", "vision-only",
                "--trigger", "@myart",
                "--dataset", str(ds),
                "--out-dir", str(outv),
                "--supplement", str(sup),
                "--per-image", str(per_img),
                "--drafts-dir", str(drafts),
            ])
            capv_1 = (outv / "0001.txt").read_text(encoding="utf-8")
            self.assertNotIn("cat ears", capv_1)
            self.assertNotIn("red eyes", capv_1)

    def test_underscore_per_image_with_tag_table_normalizes_and_validates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ds = root / "ds"
            ds.mkdir()
            Image.new("RGB", (64, 64)).save(ds / "0001.png")

            per_img = root / "per_image.json"
            common.atomic_write_json(per_img, {
                "0001": {
                    "tags_a": [
                        "no_humans", "white_shirt", "pleated_skirt",
                        "outdoors", "blue_sky", "cloud", "tree", "grass",
                        "day", "sunlight", "wide_shot", "scenery",
                        "building", "window", "bench", "path", "flower",
                        "sunbeam", "shadows", "warm_tone",
                    ],
                },
            })
            tag_table = root / "tag_table.csv"
            build_tag_table.run_build_tag_table(
                dataset=ds,
                out_table=tag_table,
                out_todo=root / "review_todo.csv",
                out_chars=root / "char_freq.csv",
                per_image_path=per_img,
                trigger="@myart",
            )
            sup = root / "supplement.json"
            common.atomic_write_json(sup, {
                "0001": {
                    "slots": {
                        "1": ["no humans"],
                        "2": ["white shirt", "pleated skirt"],
                        "4": ["outdoors"],
                        "5": ["day", "warm tone"],
                        "6": ["wide shot"],
                    },
                    "watermark": {"present": False, "tokens": []},
                },
            })
            overrides = root / "overrides.json"
            common.atomic_write_json(overrides, {
                "0001": {"add": ["soft_lighting"], "remove": []},
            })

            out_dir = root / "staged"
            rc_m = merge_captions.main([
                "--mode", "three-source",
                "--trigger", "@myart",
                "--dataset", str(ds),
                "--out-dir", str(out_dir),
                "--tag-table", str(tag_table),
                "--per-image", str(per_img),
                "--supplement", str(sup),
                "--overrides", str(overrides),
            ])
            self.assertEqual(rc_m, 0)
            cap = (out_dir / "0001.txt").read_text(encoding="utf-8")
            toks = [t.strip() for t in cap.split(",")]
            self.assertIn("white shirt", toks)
            self.assertIn("no humans", toks)
            self.assertIn("soft lighting", toks)
            self.assertNotIn("white_shirt", toks)
            self.assertNotIn("no_humans", toks)
            self.assertNotIn("soft_lighting", toks)
            self.assertEqual(len(toks), len(set(toks)))

            rc_v = validate_captions.main([
                "--captions-dir", str(out_dir),
                "--dataset", str(ds),
                "--trigger", "@myart",
                "--min-tags", "15",
            ])
            self.assertEqual(rc_v, 0)


class TestValidateCaptions(unittest.TestCase):
    def test_gate1_counts_format_neg_keep_and_conflict_exemptions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ds = root / "ds"
            caps = root / "caps"
            ds.mkdir()
            caps.mkdir()

            filler = _make_filler_tags(20)
            # 0001: exactly 20 tags excl @myart (21 total incl trigger), includes no humans & no panties & no bra -> PASS
            Image.new("RGB", (32, 32)).save(ds / "0001.png")
            t20 = filler[:17] + ["no humans", "no panties", "no bra"]
            (caps / "0001.txt").write_bytes(("@myart, " + ", ".join(t20)).encode("utf-8"))

            # 0002: multi-person exemption + multicolored hair exemption + heterochromia exemption -> PASS
            Image.new("RGB", (32, 32)).save(ds / "0002.png")
            t_exempt = [
                "2girls", "yuri", "blonde hair", "blue hair", "multicolored hair",
                "blue eyes", "red eyes", "heterochromia",
            ] + filler[5:18]
            (caps / "0002.txt").write_bytes(("@myart, " + ", ".join(t_exempt)).encode("utf-8"))

            report_ok = root / "report_ok.json"
            rc = validate_captions.main([
                "--captions-dir", str(caps),
                "--dataset", str(ds),
                "--trigger", "@myart",
                "--min-tags", "20",
                "--max-tags", "45",
                "--out-report", str(report_ok),
            ])
            self.assertEqual(rc, 0)
            rep = json.loads(report_ok.read_text(encoding="utf-8"))
            self.assertEqual(rep["summary"]["total_offline_errors"], 0)
            self.assertEqual(rep["summary"]["total_warnings"], 0)
            self.assertEqual(rep["summary"]["tag_count_min"], 20)

            # 0003: BOM + trailing newline + leading comma + no cum + hair conflict + solo contradiction -> FAIL
            Image.new("RGB", (32, 32)).save(ds / "0003.png")
            (caps / "0003.txt").write_bytes(
                b"\xef\xbb\xbf, @myart, 1girl, solo, solo focus, blue hair, red hair, no cum, uncensored\n"
            )
            report_bad = root / "report_bad.json"
            rc_bad = validate_captions.main([
                "--captions-dir", str(caps),
                "--dataset", str(ds),
                "--trigger", "@myart",
                "--out-report", str(report_bad),
            ])
            self.assertEqual(rc_bad, 1)
            rep_bad = json.loads(report_bad.read_text(encoding="utf-8"))
            errs = rep_bad["errors"]
            self.assertIn("bom", errs)
            self.assertIn("trailing_newline", errs)
            self.assertIn("leading_comma", errs)
            self.assertIn("invalid_negative_tokens", errs)
            self.assertIn("banned_tokens", errs)
            self.assertIn("conflict_groups", errs)
            self.assertIn("people_contradiction", errs)

    def test_gate2_online_3state_cache_and_cowgirl_trap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            caps = root / "caps"
            caps.mkdir()
            (caps / "0001.txt").write_bytes(b"@myart, 1girl, solo, cowgirl, soft lighting")
            cache_db = root / "danbooru.sqlite"

            # 1. Network failure -> UNVERIFIED (not INVALID/ABSENT); --strict exits 1
            with mock.patch("common.http_get_json", side_effect=RuntimeError("proxy down")):
                rep_net = root / "rep_net.json"
                rc_strict = validate_captions.main([
                    "--captions-dir", str(caps),
                    "--trigger", "@myart",
                    "--online",
                    "--cache", str(cache_db),
                    "--strict",
                    "--out-report", str(rep_net),
                ])
            self.assertEqual(rc_strict, 1)
            d_net = json.loads(rep_net.read_text(encoding="utf-8"))
            self.assertEqual(d_net["summary"]["online_unverified"], 3)
            self.assertEqual(d_net["summary"]["online_invalid"], 0)
            self.assertEqual(d_net["online"]["results"]["1girl"]["status"], "UNVERIFIED")

            # 2. Online success + cowgirl semantic trap + SQLite cache hit on second run
            def fake_http(url: str, params: dict | None = None, **kwargs: object) -> object:
                if "tags.json" in url:
                    return [
                        {"name": "1girl", "category": 0, "post_count": 5000000, "is_deprecated": False},
                        {"name": "solo", "category": 0, "post_count": 4000000, "is_deprecated": False},
                        {"name": "cowgirl", "category": 0, "post_count": 0, "is_deprecated": False},
                    ]
                if "tag_aliases.json" in url:
                    return [{"antecedent_name": "cowgirl", "consequent_name": "cow_girl", "status": "active"}]
                return []

            rep_ok = root / "rep_online.json"
            with mock.patch("common.http_get_json", side_effect=fake_http) as mocked:
                rc_on = validate_captions.main([
                    "--captions-dir", str(caps),
                    "--trigger", "@myart",
                    "--min-tags", "1",
                    "--online",
                    "--cache", str(cache_db),
                    "--suggest-aliases",
                    "--out-report", str(rep_ok),
                ])
                first_calls = mocked.call_count
            self.assertEqual(rc_on, 1)  # cowgirl has post_count=0 -> INVALID
            self.assertGreaterEqual(first_calls, 1)
            d_on = json.loads(rep_ok.read_text(encoding="utf-8"))
            self.assertEqual(d_on["summary"]["online_valid"], 2)
            self.assertEqual(d_on["summary"]["online_invalid"], 1)
            self.assertTrue(d_on["online"]["alias_suggestions"]["cowgirl"]["semantic_trap"])

            # Second run should hit SQLite cache for tags.json (0 tags.json HTTP calls!)
            with mock.patch("common.http_get_json", side_effect=fake_http) as mocked2:
                validate_captions.main([
                    "--captions-dir", str(caps),
                    "--trigger", "@myart",
                    "--min-tags", "1",
                    "--online",
                    "--cache", str(cache_db),
                ])
                self.assertEqual(mocked2.call_count, 0, "Cached tags must skip network calls")


class TestApplyCaptionsAndEndToEnd(unittest.TestCase):
    def test_dry_run_backup_atomic_writeback_and_e2e(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ds = root / "my_style_ds"
            ds.mkdir()
            thumbs = root / "thumbs"
            desc = root / "desc"
            desc.mkdir()
            staged = root / "staged"
            backup_root = root / "backups"

            # Create 2 synthetic images + original drafts
            Image.new("RGBA", (2000, 1200), (10, 20, 30, 255)).save(ds / "0001.png")
            Image.new("RGB", (600, 600), (200, 100, 50)).save(ds / "0002.jpg")
            orig_draft_bytes = b", @myart, 1girl, original draft text\n"
            (ds / "0001.txt").write_bytes(orig_draft_bytes)
            (ds / "0002.txt").write_bytes(b", @myart, 1girl, draft two")

            # Stage 1: thumbs
            t_stats = make_thumbs.run_make_thumbs(ds, thumbs)
            self.assertEqual(t_stats["created"], 2)

            # Stage 1.5: tag table
            build_tag_table.run_build_tag_table(
                dataset=ds,
                out_table=root / "tag_table.csv",
                out_todo=root / "review_todo.csv",
                out_chars=root / "char_freq.csv",
                per_image_path=root / "per_image.json",
                trigger="@myart",
            )

            # Stage 2.5: parse descriptions
            filler = _make_filler_tags(22)
            for stem in ("0001", "0002"):
                (desc / f"{stem}.json").write_text(
                    json.dumps({
                        "PEOPLE": ["1girl", "solo"],
                        "HAIR": ["blonde hair", "long hair"],
                        "EYES": ["blue eyes"],
                        "EXPRESSION": ["smile", "looking at viewer", "blush"],
                        "BODY": ["small breasts", "bare shoulders"],
                        "CLOTHING": ["white dress", "frills", "ribbon", "shoes", "thighhighs"],
                        "POSE": ["standing", "arms up"],
                        "SCENE": ["indoors", "window", "curtains"],
                        "LIGHTING": ["day", "soft lighting", "warm tone"],
                        "COMPOSITION": ["upper body", "cowboy shot"],
                        "WATERMARK": ["none"],
                    }),
                    encoding="utf-8",
                )
            parse_descriptions.run_parse_descriptions(
                desc_dir=desc,
                out_json=root / "supplement.json",
                out_failed=root / "failed.txt",
                out_review=root / "review.txt",
                dataset=ds,
                thumbs_dir=thumbs,
            )

            # Stage 3: merge
            rc_m = merge_captions.main([
                "--mode", "two-source",
                "--trigger", "@myart",
                "--dataset", str(ds),
                "--out-dir", str(staged),
                "--supplement", str(root / "supplement.json"),
                "--tag-table", str(root / "tag_table.csv"),
            ])
            self.assertEqual(rc_m, 0)

            # Stage 4: validate
            val_report = root / "validation_report.json"
            rc_v = validate_captions.main([
                "--captions-dir", str(staged),
                "--dataset", str(ds),
                "--trigger", "@myart",
                "--watermark-ledger", str(root / "supplement.json"),
                "--out-report", str(val_report),
            ])
            self.assertEqual(rc_v, 0)

            # Stage 5a: Dry-run must NOT modify dataset or create backup
            summary_path = root / "caption_summary.json"
            rc_dry = apply_captions.main([
                "--staged-dir", str(staged),
                "--dataset", str(ds),
                "--backup-dir", str(backup_root),
                "--trigger", "@myart",
                "--validation-report", str(val_report),
                "--out-summary", str(summary_path),
            ])
            self.assertEqual(rc_dry, 0)
            self.assertEqual((ds / "0001.txt").read_bytes(), orig_draft_bytes)
            self.assertFalse(backup_root.exists())
            self.assertFalse(summary_path.exists())

            # Stage 5b: Blocked when online_unverified > 0 without --force-unverified
            unverified_rep = root / "unverified_report.json"
            rep_data = json.loads(val_report.read_text(encoding="utf-8"))
            rep_data["summary"]["online_unverified"] = 2
            unverified_rep.write_text(json.dumps(rep_data), encoding="utf-8")
            rc_block = apply_captions.main([
                "--staged-dir", str(staged),
                "--dataset", str(ds),
                "--backup-dir", str(backup_root),
                "--trigger", "@myart",
                "--validation-report", str(unverified_rep),
                "--out-summary", str(summary_path),
                "--apply",
            ])
            self.assertEqual(rc_block, 1)
            self.assertEqual((ds / "0001.txt").read_bytes(), orig_draft_bytes)

            # Stage 5c: Real --apply with valid report
            rc_app = apply_captions.main([
                "--staged-dir", str(staged),
                "--dataset", str(ds),
                "--backup-dir", str(backup_root),
                "--trigger", "@myart",
                "--target-type", "style",
                "--validation-report", str(val_report),
                "--out-summary", str(summary_path),
                "--apply",
            ])
            self.assertEqual(rc_app, 0)
            self.assertTrue(summary_path.is_file())
            summary = json.loads(summary_path.read_text(encoding="utf-8"))
            self.assertEqual(summary["trigger"], "@myart")
            self.assertEqual(summary["caption_count"], 2)
            self.assertTrue(summary["post_write_verified"])

            # Verify snapshot backup preserved exact pre-existing draft bytes
            bdir = Path(summary["backup_path"])
            self.assertEqual((bdir / "0001.txt").read_bytes(), orig_draft_bytes)

            # Verify written caption format (UTF-8 no BOM, no trailing newline)
            written = (ds / "0001.txt").read_bytes()
            self.assertFalse(written.startswith(b"\xef\xbb\xbf"))
            self.assertFalse(written.endswith(b"\n"))
            self.assertTrue(written.decode("utf-8").startswith("@myart, "))

    def test_14_scene_text_decoupling_onomatopoeia_and_trigger_space(self) -> None:
        rules = common.load_rules()
        # 1) onomatopoeia normalizes to sound effects & both map to slot 7
        self.assertEqual(common.normalize_token("onomatopoeia", rules), ["sound effects"])
        self.assertEqual(common.infer_slot("speech bubble", rules), "7")
        self.assertEqual(common.infer_slot("sound effects", rules), "7")
        self.assertNotIn("speech bubble", rules["slots"]["watermark_tokens"])
        self.assertNotIn("sound effects", rules["slots"]["watermark_tokens"])
        self.assertIn("speech bubble", rules["slots"]["scene_text_tokens"])
        self.assertIn("sound effects", rules["slots"]["scene_text_tokens"])

        # 2) watermark_present=False drops watermark/signature but preserves speech bubble & sound effects
        cap, _ = merge_captions.merge_single_image(
            "0001",
            mode="three-source",
            trigger="@myart",
            target_type="style",
            rules=rules,
            tag_table={},
            tag_table_slots={},
            char_roster={},
            char_tags=set(),
            per_rec={
                "watermark_present": False,
                "tags": ["1girl", "solo", "watermark", "signature", "speech_bubble", "onomatopoeia"],
            },
            sup_rec={"slots": {"7": ["speech bubble", "sound effects"]}},
            draft_text=None,
            override=None,
            max_tags=45,
            trim_mode="warn",
        )
        self.assertIn("speech bubble", cap)
        self.assertIn("sound effects", cap)
        self.assertNotIn("watermark", cap)
        self.assertNotIn("signature", cap)

        # 3) validate_offline flags trigger with spaces as hard error, and does not mismatch scene_text with watermark ledger
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            (cdir / "0001.txt").write_text(
                "@mignon doujin, 1girl, solo, speech bubble, sound effects",
                encoding="utf-8",
            )
            ledger_path = cdir / "ledger.json"
            ledger_path.write_text(json.dumps({"0001": False}), encoding="utf-8")
            errs, _warns, _counts, _freq = validate_captions.validate_offline(
                cdir,
                dataset_dir=None,
                trigger="@mignon doujin",
                rules=rules,
                min_tags=1,
                max_tags=45,
                watermark_ledger_path=ledger_path,
            )
            self.assertIn("trigger_has_space", errs)
            self.assertNotIn("watermark_mismatch", errs)


class TestFullReviewRegressions(unittest.TestCase):
    def test_p0_1_slot3_slot4_presets_and_tag_table_protection(self) -> None:
        rules = common.load_rules()
        self.assertEqual(common.infer_slot("indoors", rules), "4")
        self.assertEqual(common.infer_slot("bedroom", rules), "4")
        self.assertEqual(common.infer_slot("white background", rules), "4")
        self.assertEqual(common.infer_slot("pastel floral background", rules), "4")
        self.assertEqual(common.infer_slot("sex", rules), "3")
        self.assertEqual(common.infer_slot("cum", rules), "3")
        self.assertEqual(common.infer_slot("pussy", rules), "3")
        self.assertEqual(common.infer_slot("no humans", rules), "1")
        self.assertEqual(common.infer_slot("faceless female", rules), "1")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ds = root / "ds"
            ds.mkdir()
            for stem in ("0001", "0002", "0003"):
                Image.new("RGB", (32, 32)).save(ds / f"{stem}.png")

            per_img = root / "per_image.json"
            base_slot2 = [
                "blonde hair", "long hair", "blue eyes", "smile", "blush",
                "looking at viewer", "small breasts", "white dress", "frills",
                "ribbon", "thighhighs", "shoes", "ahoge", "sidelocks",
                "hairclip", "choker", "earrings", "bracelet",
            ]
            common.atomic_write_json(per_img, {
                # 0001: slots 1, 2, 3, 4 present (missing 5, 6) -> composition_only
                "0001": {"tags_a": ["1girl", "solo", "sex", "cum", "indoors", "bedroom"] + base_slot2},
                # 0002: slots 2, 3, 4 present (missing 1, 5, 6) -> people_and_composition
                "0002": {"tags_a": ["sitting", "indoors", "window"] + base_slot2},
                # 0003: all 1..6 present -> priority skip
                "0003": {"tags_a": ["1girl", "solo", "standing", "indoors", "day", "cowboy shot"] + base_slot2},
            })

            out_table = root / "tag_table.csv"
            out_todo = root / "review_todo.csv"
            build_tag_table.run_build_tag_table(
                dataset=ds,
                out_table=out_table,
                out_todo=out_todo,
                out_chars=root / "char_freq.csv",
                per_image_path=per_img,
                min_tags=20,
            )
            with out_todo.open("r", encoding="utf-8-sig") as fh:
                by_stem = {r["stem"]: r for r in csv.DictReader(fh)}
            self.assertEqual(by_stem["0001"]["preset"], "composition_only")
            self.assertNotIn("3", by_stem["0001"]["missing_slots"])
            self.assertNotIn("4", by_stem["0001"]["missing_slots"])
            self.assertEqual(by_stem["0002"]["preset"], "people_and_composition")
            self.assertEqual(by_stem["0003"]["priority"], "skip")

            # Deliberately poison tag_table with slot=2 for indoors & sex; parse_descriptions must keep SCENE=4 & ACTS=3
            poisoned_table = root / "poisoned_table.csv"
            poisoned_table.write_text(
                "tag,count,action,target,slot,note\nindoors,1,KEEP,,2,wrong\nsex,1,KEEP,,2,wrong\n",
                encoding="utf-8",
            )
            desc = root / "desc"
            desc.mkdir()
            (desc / "0001.json").write_text(
                json.dumps({"PEOPLE": ["1girl"], "ACTS": ["sex"], "FLUIDS": ["cum"], "SCENE": ["indoors"]}),
                encoding="utf-8",
            )
            out_sup = root / "sup.json"
            parse_descriptions.run_parse_descriptions(
                desc_dir=desc,
                out_json=out_sup,
                out_failed=root / "failed.txt",
                out_review=root / "review.txt",
                tag_table_path=poisoned_table,
            )
            sup = json.loads(out_sup.read_text(encoding="utf-8"))
            self.assertIn("indoors", sup["0001"]["slots"]["4"])
            self.assertIn("sex", sup["0001"]["slots"]["3"])
            self.assertIn("cum", sup["0001"]["slots"]["3"])

    def test_p0_2_e2e_scene_text_without_watermark(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ds = root / "ds"
            desc = root / "desc"
            staged = root / "staged"
            ds.mkdir()
            desc.mkdir()
            Image.new("RGB", (32, 32)).save(ds / "0001.png")

            per_img = root / "per_image.json"
            common.atomic_write_json(per_img, {
                "0001": {"tags_a": ["1girl", "solo", "watermark", "signature", "blonde hair", "blue eyes"]},
            })
            (desc / "0001.json").write_text(
                json.dumps({
                    "PEOPLE": ["1girl", "solo"],
                    "WATERMARK": [],
                    "TEXT": ["speech bubble", "sound effects"],
                }),
                encoding="utf-8",
            )
            sup_path = root / "supplement.json"
            parse_descriptions.run_parse_descriptions(
                desc_dir=desc,
                out_json=sup_path,
                out_failed=root / "failed.txt",
                out_review=root / "review.txt",
                dataset=ds,
            )
            sup = json.loads(sup_path.read_text(encoding="utf-8"))
            self.assertFalse(sup["0001"]["watermark"]["present"])
            self.assertEqual(sup["0001"]["watermark"]["tokens"], [])
            self.assertEqual(sup["0001"]["scene_text"], ["speech bubble", "sound effects"])

            rc_m = merge_captions.main([
                "--mode", "three-source",
                "--trigger", "@myart",
                "--dataset", str(ds),
                "--out-dir", str(staged),
                "--per-image", str(per_img),
                "--supplement", str(sup_path),
            ])
            self.assertEqual(rc_m, 0)
            cap = (staged / "0001.txt").read_text(encoding="utf-8")
            self.assertIn("speech bubble", cap)
            self.assertIn("sound effects", cap)
            self.assertNotIn("watermark", cap)
            self.assertNotIn("signature", cap)

            rep_path = root / "val.json"
            rc_v = validate_captions.main([
                "--captions-dir", str(staged),
                "--dataset", str(ds),
                "--trigger", "@myart",
                "--min-tags", "1",
                "--watermark-ledger", str(sup_path),
                "--out-report", str(rep_path),
            ])
            self.assertEqual(rc_v, 0)
            rep = json.loads(rep_path.read_text(encoding="utf-8"))
            self.assertNotIn("watermark_mismatch", rep["errors"])

    def test_p0_3_e2e_animadex_char_roster_online_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ds = root / "ds"
            staged = root / "staged"
            ds.mkdir()
            Image.new("RGB", (32, 32)).save(ds / "0001.png")

            freq_csv = root / "char_freq.csv"
            freq_csv.write_text("tag,count\nkatou_megumi_(saekano),6\n", encoding="utf-8")
            roster_path = root / "char_roster.json"
            fake_animadex = {
                "results": [{
                    "slug": "katou_megumi_(saekano)",
                    "name": "katou megumi",
                    "trigger": "katou megumi, saekano",
                }]
            }
            with mock.patch("common.http_get_json", return_value=fake_animadex):
                self.assertEqual(lookup_chars.main([
                    "--char-freq", str(freq_csv),
                    "--min-freq", "4",
                    "--out", str(roster_path),
                ]), 0)

            # Add an unconfirmed entry as well to ensure confirmed_only=True doesn't exempt unconfirmed guesses
            roster_data = json.loads(roster_path.read_text(encoding="utf-8"))
            roster_data["unconfirmed_char"] = {"anima_tag": "bogus guest", "confirmed": False, "source": "fallback"}
            common.atomic_write_json(roster_path, roster_data)

            per_img = root / "per_image.json"
            common.atomic_write_json(per_img, {
                "0001": {"characters_a": ["katou_megumi_(saekano)"], "tags_a": ["1girl", "solo"]},
            })
            self.assertEqual(merge_captions.main([
                "--mode", "three-source",
                "--trigger", "@myart",
                "--dataset", str(ds),
                "--out-dir", str(staged),
                "--per-image", str(per_img),
                "--char-roster", str(roster_path),
            ]), 0)
            self.assertIn("katou megumi", (staged / "0001.txt").read_text(encoding="utf-8"))

            def fake_danbooru(url: str, params: dict | None = None, **kwargs: object) -> object:
                # Danbooru does NOT have `katou_megumi` (it only has katou_megumi_(saekano))
                return [
                    {"name": "1girl", "category": 0, "post_count": 5000000, "is_deprecated": False},
                    {"name": "solo", "category": 0, "post_count": 4000000, "is_deprecated": False},
                ]

            rep_path = root / "val_online.json"
            with mock.patch("common.http_get_json", side_effect=fake_danbooru):
                rc_v = validate_captions.main([
                    "--captions-dir", str(staged),
                    "--dataset", str(ds),
                    "--trigger", "@myart",
                    "--min-tags", "1",
                    "--char-roster", str(roster_path),
                    "--online",
                    "--out-report", str(rep_path),
                ])
            self.assertEqual(rc_v, 0)
            rep = json.loads(rep_path.read_text(encoding="utf-8"))
            self.assertEqual(rep["summary"]["online_invalid"], 0)
            self.assertIn("katou megumi", rep["online"]["skipped_roster_chars"])

    def test_p0_4_dirty_draft_cleaning_tag_table_keep_and_semicolon_split(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ds = root / "ds"
            ds.mkdir()
            Image.new("RGB", (32, 32)).save(ds / "0001.png")
            (ds / "0001.txt").write_text(
                ", @myart, 1girl, solo, (white shirt), slightly smile, smile., 中文噪声",
                encoding="utf-8",
            )
            out_table = root / "tag_table.csv"
            out_chars = root / "char_freq.csv"
            build_tag_table.run_build_tag_table(
                dataset=ds,
                out_table=out_table,
                out_todo=root / "todo.csv",
                out_chars=out_chars,
                trigger="@myart",
            )
            with out_chars.open("r", encoding="utf-8-sig") as fh:
                self.assertEqual(list(csv.DictReader(fh)), [], "(white shirt) must NOT be classified as character")
            with out_table.open("r", encoding="utf-8-sig") as fh:
                rows = {r["tag"]: r for r in csv.DictReader(fh)}
            self.assertEqual(rows["(white shirt)"]["action"], "NORMALIZE")
            self.assertEqual(rows["(white shirt)"]["target"], "white shirt")
            self.assertEqual(rows["slightly smile"]["action"], "NORMALIZE")
            self.assertEqual(rows["slightly smile"]["target"], "smile")
            self.assertEqual(rows["smile."]["action"], "NORMALIZE")
            self.assertEqual(rows["smile."]["target"], "smile")
            self.assertEqual(rows["中文噪声"]["action"], "DELETE")

            # Even if a legacy tag_table marks dirty tokens KEEP, merge_captions must NOT bypass normalize_token
            legacy_table = root / "legacy_table.csv"
            legacy_table.write_text(
                "\n".join([
                    "tag,count,action,target,slot,note",
                    "(white shirt),1,KEEP,,2,legacy",
                    "中文噪声,1,KEEP,,2,legacy",
                    "custom combo,1,NORMALIZE,ribbon;frills,2,multi split",
                ]) + "\n",
                encoding="utf-8",
            )
            desc = root / "desc"
            desc.mkdir()
            (desc / "0001.json").write_text(
                json.dumps({"PEOPLE": ["1girl", "solo"], "CLOTHING": ["custom combo"]}),
                encoding="utf-8",
            )
            sup_path = root / "sup.json"
            parse_descriptions.run_parse_descriptions(
                desc_dir=desc,
                out_json=sup_path,
                out_failed=root / "failed.txt",
                out_review=root / "review.txt",
                tag_table_path=legacy_table,
            )
            sup = json.loads(sup_path.read_text(encoding="utf-8"))
            self.assertIn("ribbon", sup["0001"]["slots"]["2"])
            self.assertIn("frills", sup["0001"]["slots"]["2"])
            self.assertNotIn("ribbon;frills", sup["0001"]["slots"]["2"])

            staged = root / "staged"
            self.assertEqual(merge_captions.main([
                "--mode", "two-source",
                "--trigger", "@myart",
                "--dataset", str(ds),
                "--out-dir", str(staged),
                "--supplement", str(sup_path),
                "--tag-table", str(legacy_table),
            ]), 0)
            toks = [t.strip() for t in (staged / "0001.txt").read_text(encoding="utf-8").split(",")]
            self.assertIn("white shirt", toks)
            self.assertIn("smile", toks)
            self.assertIn("ribbon", toks)
            self.assertIn("frills", toks)
            for bad in ("(white shirt)", "slightly smile", "smile.", "中文噪声", "ribbon;frills"):
                self.assertNotIn(bad, toks)

    def test_p0_5_duplicate_stem_collision_fail_fast(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ds = root / "ds"
            (ds / "10_artist").mkdir(parents=True)
            (ds / "2_bonus").mkdir(parents=True)
            Image.new("RGB", (32, 32)).save(ds / "10_artist" / "0001.png")
            Image.new("RGB", (32, 32)).save(ds / "2_bonus" / "0001.png")

            with self.assertRaises(ValueError):
                common.collect_dataset_images(ds, recursive=True)
            with self.assertRaises(ValueError):
                make_thumbs.run_make_thumbs(ds, root / "thumbs", recursive=True)
            with self.assertRaises(ValueError):
                build_tag_table.run_build_tag_table(
                    dataset=ds,
                    out_table=root / "t.csv",
                    out_todo=root / "todo.csv",
                    out_chars=root / "c.csv",
                )
            with self.assertRaises(ValueError):
                parse_descriptions.run_parse_descriptions(
                    desc_dir=root / "desc",
                    out_json=root / "sup.json",
                    out_failed=root / "f.txt",
                    out_review=root / "r.txt",
                    dataset=ds,
                )
            with self.assertRaises(ValueError):
                merge_captions.main([
                    "--mode", "vision-only",
                    "--trigger", "@myart",
                    "--dataset", str(ds),
                    "--out-dir", str(root / "staged"),
                ])
            with self.assertRaises(ValueError):
                apply_captions.main([
                    "--staged-dir", str(ds),
                    "--dataset", str(ds),
                ])

            # Multi-subdir dataset with UNIQUE stems works cleanly in recursive validate_captions
            ds_ok = root / "ds_ok"
            (ds_ok / "diff1").mkdir(parents=True)
            (ds_ok / "diff2").mkdir(parents=True)
            Image.new("RGB", (32, 32)).save(ds_ok / "diff1" / "0001.png")
            Image.new("RGB", (32, 32)).save(ds_ok / "diff2" / "0002.png")
            (ds_ok / "diff1" / "0001.txt").write_bytes(b"@myart, 1girl, solo")
            (ds_ok / "diff2" / "0002.txt").write_bytes(b"@myart, 1boy, solo")
            self.assertEqual(validate_captions.main([
                "--captions-dir", str(ds_ok),
                "--dataset", str(ds_ok),
                "--trigger", "@myart",
                "--min-tags", "1",
            ]), 0)

    def test_p1_fixes_multi_person_bare_trigger_two_source_prefix_unknown_valid_dict_apply_gate(self) -> None:
        rules = common.load_rules()

        # P1-1: hetero/yuri/yaoi/bisexual reconciled consistently & 1girl+1boy exempted in build_tag_table
        cap_hetero, _ = merge_captions.merge_single_image(
            "0001",
            mode="three-source",
            trigger="@myart",
            target_type="style",
            rules=rules,
            tag_table={},
            tag_table_slots={},
            char_roster={},
            char_tags=set(),
            per_rec={"tags_a": ["1girl", "solo", "hetero"]},
            sup_rec=None,
            draft_text=None,
            override=None,
            max_tags=45,
            trim_mode="warn",
        )
        self.assertNotIn("solo", [t.strip() for t in cap_hetero.split(",")])
        self.assertEqual(
            build_tag_table._detect_conflicts(["1girl", "1boy", "blonde hair", "black hair"], rules),
            [],
        )

        # P1-2: Bare trigger without '@' must NOT trigger stray_at_symbol
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            caps = root / "caps"
            caps.mkdir()
            (caps / "0001.txt").write_bytes(b"mychar, 1girl, solo, smile")
            errs, _, _, _ = validate_captions.validate_offline(
                caps, dataset_dir=None, trigger="mychar", rules=rules, min_tags=1, max_tags=45,
            )
            self.assertEqual(errs, {})

            # P1-3: two-source C-source hallucinated hetero & open mouth must NOT overwrite B's solo & closed mouth
            cap_2s, _ = merge_captions.merge_single_image(
                "0001",
                mode="two-source",
                trigger="@myart",
                target_type="style",
                rules=rules,
                tag_table={},
                tag_table_slots={},
                char_roster={},
                char_tags=set(),
                per_rec=None,
                sup_rec={"slots": {"1": ["1girl", "solo"], "2": ["closed mouth"]}},
                draft_text="1girl, hetero, open mouth, ribbon",
                override=None,
                max_tags=45,
                trim_mode="warn",
            )
            toks_2s = [t.strip() for t in cap_2s.split(",")]
            self.assertIn("solo", toks_2s)
            self.assertIn("closed mouth", toks_2s)
            self.assertIn("ribbon", toks_2s)
            self.assertNotIn("hetero", toks_2s)
            self.assertNotIn("open mouth", toks_2s)

            # P1-4: aqua_(konosuba) must NOT corrupt aqua hair/eyes, while kanne brown eyes strips cleanly in B/C (not A)
            roster = {"aqua_(konosuba)": "aqua", "kanne_(sousou_no_frieren)": "kanne"}
            char_tags = {"aqua", "kanne"}
            prefixes = common.extract_char_strip_prefixes(roster, char_tags)
            self.assertNotIn("aqua", prefixes)
            self.assertIn("kanne", prefixes)
            self.assertEqual(common.normalize_token("aqua hair", rules, strip_char_prefixes={"aqua"}), ["aqua hair"])
            self.assertEqual(common.normalize_token("kanne brown eyes", rules, strip_char_prefixes=prefixes), ["brown eyes"])

            cap_a, _ = merge_captions.merge_single_image(
                "0001",
                mode="three-source",
                trigger="@myart",
                target_type="style",
                rules=rules,
                tag_table={},
                tag_table_slots={},
                char_roster=roster,
                char_tags=char_tags,
                per_rec={"tags_a": ["1girl", "solo", "aqua hair", "aqua eyes", "kanne custom coat"]},
                sup_rec={"slots": {"2": ["kanne brown eyes"]}},
                draft_text=None,
                override=None,
                max_tags=45,
                trim_mode="warn",
            )
            toks_a = [t.strip() for t in cap_a.split(",")]
            self.assertIn("aqua hair", toks_a)
            self.assertIn("aqua eyes", toks_a)
            self.assertIn("kanne custom coat", toks_a)  # Source A not stripped
            self.assertIn("brown eyes", toks_a)         # Source B stripped

            # P1-5: CHARACTER: ["unknown"] filtered out by parse_descriptions
            desc = root / "desc"
            desc.mkdir()
            (desc / "0001.json").write_text(
                json.dumps({"PEOPLE": ["1girl", "solo"], "CHARACTER": ["unknown", "none"]}),
                encoding="utf-8",
            )
            entry, reason, _ = parse_descriptions.parse_single_stem("0001", desc / "0001.json", rules, {}, None)
            self.assertIsNone(reason)
            assert entry is not None
            self.assertNotIn("unknown", entry["slots"].get("1", []))
            self.assertEqual(entry["character"], "")

            # P1-6: --valid-dict preserves valid Danbooru `no *` tags across merge & validate
            vdict = root / "valid_dict.txt"
            vdict.write_text("no_hat\n", encoding="utf-8")
            ds = root / "ds"
            staged = root / "staged"
            ds.mkdir()
            Image.new("RGB", (32, 32)).save(ds / "0001.png")
            sup_p = root / "sup_vdict.json"
            common.atomic_write_json(sup_p, {"0001": {"slots": {"1": ["1girl", "solo"], "2": ["no hat"]}}})
            self.assertEqual(merge_captions.main([
                "--mode", "vision-only",
                "--trigger", "@myart",
                "--dataset", str(ds),
                "--out-dir", str(staged),
                "--supplement", str(sup_p),
                "--valid-dict", str(vdict),
            ]), 0)
            self.assertIn("no hat", (staged / "0001.txt").read_text(encoding="utf-8"))
            self.assertEqual(validate_captions.main([
                "--captions-dir", str(staged),
                "--dataset", str(ds),
                "--trigger", "@myart",
                "--min-tags", "1",
                "--valid-dict", str(vdict),
            ]), 0)

            # P1-6: apply_captions --apply without --validation-report is BLOCKED unless --skip-validation-gate
            rc_no_rep = apply_captions.main([
                "--staged-dir", str(staged),
                "--dataset", str(ds),
                "--backup-dir", str(root / "bak"),
                "--trigger", "@myart",
                "--out-summary", str(root / "sum.json"),
                "--apply",
            ])
            self.assertEqual(rc_no_rep, 1)
            self.assertFalse((ds / "0001.txt").exists())

            rc_skip = apply_captions.main([
                "--staged-dir", str(staged),
                "--dataset", str(ds),
                "--backup-dir", str(root / "bak"),
                "--trigger", "@myart",
                "--out-summary", str(root / "sum.json"),
                "--skip-validation-gate",
                "--apply",
            ])
            self.assertEqual(rc_skip, 0)
            self.assertTrue((ds / "0001.txt").is_file())

    def test_p2_hygiene_caching_http_kaomoji_and_preflight(self) -> None:
        rules = common.load_rules()

        # P2-1: watermark + logo coexist without silent MARK_EXCLUSIVE drop
        cap_wm, _ = merge_captions.merge_single_image(
            "0001",
            mode="vision-only",
            trigger="@myart",
            target_type="style",
            rules=rules,
            tag_table={},
            tag_table_slots={},
            char_roster={},
            char_tags=set(),
            per_rec=None,
            sup_rec={"slots": {"1": ["1girl", "solo"], "7": ["watermark", "signature", "logo"]}},
            draft_text=None,
            override=None,
            max_tags=45,
            trim_mode="warn",
        )
        self.assertIn("watermark", cap_wm)
        self.assertIn("logo", cap_wm)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # P2-3: trailing kaomoji `;_;` must NOT raise trailing_punctuation or underscore_form
            caps = root / "caps_km"
            caps.mkdir()
            (caps / "0001.txt").write_bytes(b"@myart, 1girl, solo, ;_;")
            errs, _, _, _ = validate_captions.validate_offline(
                caps, dataset_dir=None, trigger="@myart", rules=rules, min_tags=1, max_tags=45,
            )
            self.assertNotIn("trailing_punctuation", errs)
            self.assertNotIn("underscore_form", errs)

            # P2-2: SQLite IN chunking (>1000 keys) + batched/cached alias suggestions
            cache_db = root / "cache.sqlite"
            cache = validate_captions.DanbooruTagCache(cache_db)
            big_keys = [f"tag_{i}" for i in range(1100)]
            cache.put_many({k: {"status": "VALID", "post_count": 10, "is_deprecated": False} for k in big_keys})
            got = cache.get_many(big_keys)
            self.assertEqual(len(got), 1100)

            alias_calls: list[dict[str, Any]] = []
            def fake_batch_http(url: str, params: dict | None = None, **kwargs: object) -> object:
                if "tags.json" in url:
                    return []
                if "tag_aliases.json" in url:
                    alias_calls.append(dict(params or {}))
                    return [
                        {"antecedent_name": "bad_one", "consequent_name": "good_one"},
                        {"antecedent_name": "bad_two", "consequent_name": "good_two"},
                    ]
                return []

            with mock.patch("common.http_get_json", side_effect=fake_batch_http):
                res1 = validate_captions.validate_online(
                    {"bad one", "bad two"},
                    rules=rules,
                    cache_path=cache_db,
                    batch_size=120,
                    proxy=None,
                    use_curl=False,
                    auth=None,
                    suggest_aliases=True,
                )
            self.assertEqual(len(alias_calls), 1, "Multiple invalid tags should query tag_aliases in a single batch")
            self.assertEqual(res1["alias_suggestions"]["bad one"]["consequent"], "good one")
            self.assertEqual(res1["alias_suggestions"]["bad two"]["consequent"], "good two")

            # Second run should hit SQLite alias cache (0 HTTP calls)
            with mock.patch("common.http_get_json", side_effect=fake_batch_http) as m2:
                res2 = validate_captions.validate_online(
                    {"bad one", "bad two"},
                    rules=rules,
                    cache_path=cache_db,
                    batch_size=120,
                    proxy=None,
                    use_curl=False,
                    auth=None,
                    suggest_aliases=True,
                )
                self.assertEqual(m2.call_count, 0)
            self.assertEqual(res2["alias_suggestions"]["bad one"]["consequent"], "good one")

            # P2-2: RosterCache skips unconfirmed fuzzy hits and lowercases anima_tag
            rcache_path = root / "roster_cache.jsonl"
            rcache = lookup_chars.RosterCache(rcache_path)
            fuzzy_resp = {"results": [{"slug": "other_slug", "name": "Some Other", "trigger": "Some Other"}]}
            with mock.patch("common.http_get_json", return_value=fuzzy_resp):
                entry_fuzzy = lookup_chars.resolve_character("mystery_girl", 5, rcache, set())
            self.assertFalse(entry_fuzzy["confirmed"])
            self.assertEqual(entry_fuzzy["anima_tag"], "some other")
            self.assertIsNone(rcache.get("mystery_girl"), "Unconfirmed fuzzy match must NOT be persisted to cache")

            # P2-2: http_get_json fails fast on HTTP 404 (no retries) and passes curl auth via stdin (-K -)
            http404 = urllib.error.HTTPError("https://example.com", 404, "Not Found", {}, io.BytesIO(b""))
            fake_opener = mock.MagicMock()
            fake_opener.open.side_effect = http404
            with mock.patch("urllib.request.build_opener", return_value=fake_opener):
                with self.assertRaises(RuntimeError):
                    common.http_get_json("https://example.com/x", retries=3)
            self.assertEqual(fake_opener.open.call_count, 1, "404 must fail fast without retrying")

            fake_proc = mock.MagicMock(returncode=0, stdout="{}", stderr="")
            with mock.patch("subprocess.run", return_value=fake_proc) as m_sub:
                common.http_get_json("https://example.com/x", auth=("alice", "secret_key"), use_curl=True)
            called_cmd = m_sub.call_args.args[0]
            self.assertNotIn("-u", called_cmd)
            self.assertNotIn("secret_key", " ".join(called_cmd))
            self.assertIn("-K", called_cmd)
            self.assertIn("alice:secret_key", m_sub.call_args.kwargs.get("input", ""))

            # P2-3: apply_captions preflight aborts BEFORE modifying any dataset file; backup avoids same-second collision
            ds_pf = root / "ds_pf"
            st_pf = root / "st_pf"
            bak_pf = root / "bak_pf"
            ds_pf.mkdir()
            st_pf.mkdir()
            Image.new("RGB", (32, 32)).save(ds_pf / "0001.png")
            Image.new("RGB", (32, 32)).save(ds_pf / "0002.png")
            (ds_pf / "0001.txt").write_bytes(b"orig_1")
            (ds_pf / "0002.txt").write_bytes(b"orig_2")
            (st_pf / "0001.txt").write_bytes(b"@myart, 1girl, solo")
            (st_pf / "0002.txt").write_bytes(b"@wrong, 1girl\nline2")
            rc_pf = apply_captions.main([
                "--staged-dir", str(st_pf),
                "--dataset", str(ds_pf),
                "--backup-dir", str(bak_pf),
                "--trigger", "@myart",
                "--skip-validation-gate",
                "--apply",
            ])
            self.assertEqual(rc_pf, 1)
            self.assertEqual((ds_pf / "0001.txt").read_bytes(), b"orig_1", "Preflight failure must leave 0001 untouched")

            b1, _ = apply_captions._snapshot_backup(ds_pf, bak_pf)
            b2, _ = apply_captions._snapshot_backup(ds_pf, bak_pf)
            self.assertNotEqual(b1, b2, "Backups taken in the same second must not overwrite each other")


if __name__ == "__main__":
    unittest.main()
