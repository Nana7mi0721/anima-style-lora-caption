"""Shared rules loader, normalization, slot inference, atomic I/O, and HTTP helpers."""

from __future__ import annotations

import base64
import csv
import json
import os
import re
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Iterable

RULES_DIR: Path = Path(__file__).resolve().parent.parent / "rules"
IMAGE_EXTS: tuple[str, ...] = (".png", ".jpg", ".jpeg", ".webp")

_SKIP_DIR_NAMES = {"thumbs", "masks", "backups"}
_SCORE_RE = re.compile(r"^score_\d+(?:_up)?$")
_NEG_PREFIX_RE = re.compile(r"^(?:no|without|not)\b")
_MULTI_COUNT_RE = re.compile(r"^(?:[2-9]|\d{2,})\+?(?:girl|boy|other)s?$")
_CJK_RE = re.compile(r"[\u2e80-\u9fff\u3000-\u303f\uff00-\uffef]")
_KAOMOJI_RE = re.compile(
    r"^(?:[:;=xX8][-^oO']?[)D3pP(/\\|]|[\^><oO0TxX;][_.oO\-wWqQ]?[\^><oO0TxX;]|uwu|owo)$"
)
_DEGREE_KEEP = frozenset({
    "very long hair",
    "very short hair",
    "very small breasts",
    "very large breasts",
    "very pale skin",
    "very dark skin",
    "very sweaty",
    "very long sleeves",
    "very long hair tied up",
    "very wide shot",
})
_PROSE_PREFIX_RE = re.compile(
    r"^(?:really|somewhat|mostly|a bit|quite|rather|uncertain|approximat|"
    r"reads as|seems|appears|possibly|probably|maybe|partially|draft|initial|"
    r"the draft|note)\b"
)
_LIGHTING_TOKENS = frozenset({
    "day",
    "night",
    "sunset",
    "sunrise",
    "evening",
    "dawn",
    "dusk",
    "twilight",
    "sunlight",
    "moonlight",
    "starlight",
    "starry sky",
    "dark",
    "shadow",
    "shadows",
    "backlight",
    "backlighting",
    "rim lighting",
    "sunbeam",
    "lens flare",
    "chiaroscuro",
    "high contrast",
    "low contrast",
    "daylight",
    "neon lights",
    "candlelight",
    "spotlight",
    "moody lighting",
    "pastel tone",
})
_COMMON_WORD_PREFIXES = frozenset({
    "aqua", "red", "blue", "green", "yellow", "orange", "purple", "pink",
    "white", "black", "grey", "gray", "silver", "gold", "golden", "brown",
    "blonde", "blond", "dark", "light", "pale", "bright", "soft", "warm",
    "cool", "long", "short", "small", "large", "big", "little", "mini",
    "high", "low", "open", "closed", "half", "full", "side", "front",
    "back", "top", "upper", "lower", "double", "single", "multi", "two",
    "one", "no", "wet", "dry", "hot", "cold", "old", "young", "new",
    "sweet", "cute", "shy", "happy", "sad", "angry", "nude", "bare",
    "clear", "pure", "deep", "sky", "sea", "star", "moon", "sun", "snow",
    "rain", "ice", "fire", "rose", "cherry", "peach", "mint", "cream",
    "pearl", "ruby", "amber", "violet", "indigo", "crimson", "scarlet",
    "emerald", "jade", "azure", "cobalt", "cyan", "magenta", "lilac",
    "lavender", "coral", "ivory", "beige", "tan", "ash", "smoke", "shadow",
    "night", "day", "spring", "summer", "autumn", "winter",
})
_DEFAULT_MULTI_PERSON_TOKENS = frozenset({
    "2girls", "3girls", "4girls", "5girls", "6+girls", "multiple girls",
    "2boys", "3boys", "4boys", "5boys", "6+boys", "multiple boys",
    "2others", "3others", "multiple others",
    "hetero", "yuri", "yaoi", "bisexual",
    "group picture", "group sex", "threesome", "ffm threesome",
    "mmf threesome", "orgy", "couple", "duo", "trio",
})
_USER_AGENT = "anima-style-lora-caption/1.1"


def norm_key(tag: str) -> str:
    """Normalize a tag to lowercase single-spaced form, keeping score_N(_up) & @trigger underscores."""
    s = re.sub(r"\s+", " ", str(tag).strip().lower())
    if s.startswith("@") or _SCORE_RE.fullmatch(s):
        return s
    return re.sub(r"\s+", " ", s.replace("_", " ")).strip()


def to_danbooru_key(tag: str) -> str:
    """Convert a tag to Danbooru underscore query key with unescaped parentheses."""
    s = str(tag).strip().lower()
    s = s.replace(r"\(", "(").replace(r"\)", ")")
    s = re.sub(r"\s+", " ", s).strip()
    return s.replace(" ", "_")


def is_kaomoji(tag: str) -> bool:
    """Return True if tag is a recognized kaomoji (e.g. :3, ^_^, ;_;)."""
    return bool(_KAOMOJI_RE.fullmatch(str(tag).strip().lower()))


def _read_text_lines(path: Path) -> set[str]:
    out: set[str] = set()
    if not path.is_file():
        return out
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        out.add(norm_key(line))
    return out


def _read_json(path: Path, default: Any) -> Any:
    if not path.is_file():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def _build_precomputed_sets(
    vision_fix: dict[str, Any],
    whitelist: set[str],
    neg_keep: set[str],
    banned: dict[str, Any],
    parent_fold: dict[str, Any],
    slots: dict[str, Any],
) -> dict[str, frozenset[str]]:
    """Precompute frozensets once at load_rules() time to avoid per-token set construction."""
    slot1_people = frozenset(norm_key(x) for x in slots.get("slot1_people", []))
    pose_tokens = frozenset(norm_key(x) for x in slots.get("pose_tokens", []))
    slot3_nsfw_tokens = frozenset(norm_key(x) for x in slots.get("slot3_nsfw_tokens", []))
    slot4_scene_tokens = frozenset(norm_key(x) for x in slots.get("slot4_scene_tokens", []))
    composition_tokens = frozenset(norm_key(x) for x in slots.get("composition_tokens", []))
    watermark_tokens = frozenset(norm_key(x) for x in slots.get("watermark_tokens", []))
    scene_text_tokens = frozenset(norm_key(x) for x in slots.get("scene_text_tokens", []))
    protected_tokens = frozenset(norm_key(x) for x in slots.get("protected_tokens", []))
    valid_slots = frozenset(str(x) for x in slots.get("slot_order", ["1", "2", "3", "4", "5", "6", "7"]))

    exemptions = slots.get("conflict_exemptions", {})
    multi_raw = exemptions.get("multi_person_tokens")
    multi_person_tokens = (
        frozenset(norm_key(x) for x in multi_raw)
        if multi_raw is not None
        else _DEFAULT_MULTI_PERSON_TOKENS
    )
    hair_color_exempt = frozenset(
        norm_key(x) for x in exemptions.get(
            "hair_color_exempt_tokens",
            ["multicolored hair", "two-tone hair", "gradient hair", "colored inner hair", "streaked hair"],
        )
    )
    eye_color_exempt = frozenset(
        norm_key(x) for x in exemptions.get(
            "eye_color_exempt_tokens",
            ["heterochromia", "gradient eyes", "multicolored eyes"],
        )
    )

    conflict_all: set[str] = set()
    for vals in slots.get("conflict_groups", {}).values():
        conflict_all.update(norm_key(v) for v in vals)

    aliases = vision_fix.get("aliases", {})
    color_downgrade = vision_fix.get("color_downgrade", {})
    multi_split = vision_fix.get("multi_split", {})
    dep_drop = frozenset(norm_key(x) for x in vision_fix.get("deprecated_drop", []))
    banned_all = frozenset(norm_key(x) for x in banned.get("banned_all", set()))
    generic_drop = frozenset(norm_key(x) for x in parent_fold.get("generic_drop_on_modifier", []))

    known_valid = (
        frozenset(whitelist)
        | frozenset(neg_keep)
        | frozenset(conflict_all)
        | frozenset(aliases.keys())
        | frozenset(aliases.values())
        | frozenset(color_downgrade.keys())
        | frozenset(color_downgrade.values())
        | frozenset(multi_split.keys())
        | slot1_people
        | pose_tokens
        | slot3_nsfw_tokens
        | slot4_scene_tokens
        | composition_tokens
        | watermark_tokens
        | scene_text_tokens
        | protected_tokens
        | _LIGHTING_TOKENS
    )

    return {
        "valid_slots": valid_slots,
        "slot1_people": slot1_people,
        "pose_tokens": pose_tokens,
        "slot3_nsfw_tokens": slot3_nsfw_tokens,
        "slot4_scene_tokens": slot4_scene_tokens,
        "composition_tokens": composition_tokens,
        "watermark_tokens": watermark_tokens,
        "scene_text_tokens": scene_text_tokens,
        "protected_tokens": protected_tokens,
        "multi_person_tokens": multi_person_tokens,
        "hair_color_exempt_tokens": hair_color_exempt,
        "eye_color_exempt_tokens": eye_color_exempt,
        "deprecated_drop": dep_drop,
        "banned_all": banned_all,
        "generic_drop_on_modifier": generic_drop,
        "known_valid_tokens": known_valid,
    }


def _get_rule_set(rules: dict[str, Any], name: str, fallback: Iterable[str] = ()) -> frozenset[str] | set[str]:
    pre = rules.get("_sets")
    if isinstance(pre, dict) and name in pre:
        return pre[name]
    slots_cfg = rules.get("slots", {})
    if name in slots_cfg:
        return {norm_key(x) for x in slots_cfg.get(name, [])}
    if name == "deprecated_drop":
        return {norm_key(x) for x in rules.get("vision_fix", {}).get("deprecated_drop", [])}
    if name == "banned_all":
        return {norm_key(x) for x in rules.get("banned", {}).get("banned_all", set())}
    if name == "multi_person_tokens":
        ex = slots_cfg.get("conflict_exemptions", {})
        raw = ex.get("multi_person_tokens")
        return {norm_key(x) for x in raw} if raw is not None else set(_DEFAULT_MULTI_PERSON_TOKENS)
    return set(fallback)


def load_rules(
    rules_dir: Path | None = None,
    extra_rules_path: Path | None = None,
) -> dict[str, Any]:
    """Load SSOT rules from rules_dir and optionally merge dataset wash_rules.json."""
    rdir = Path(rules_dir) if rules_dir is not None else RULES_DIR

    vision_fix_raw = _read_json(rdir / "vision_fix.json", {})
    aliases: dict[str, str] = {}
    for k, v in vision_fix_raw.get("aliases", {}).items():
        aliases[norm_key(k)] = norm_key(v)
    multi_split: dict[str, list[str]] = {}
    for k, vals in vision_fix_raw.get("multi_split", {}).items():
        cleaned = [norm_key(x) for x in vals if str(x).strip()]
        multi_split[norm_key(k)] = cleaned
        multi_split[to_danbooru_key(k)] = cleaned
    deprecated_drop = {norm_key(x) for x in vision_fix_raw.get("deprecated_drop", []) if str(x).strip()}
    color_downgrade = {
        norm_key(k): norm_key(v)
        for k, v in vision_fix_raw.get("color_downgrade", {}).items()
        if str(k).strip() and str(v).strip()
    }
    vision_fix = {
        "aliases": aliases,
        "multi_split": multi_split,
        "deprecated_drop": sorted(deprecated_drop),
        "semantic_traps": vision_fix_raw.get("semantic_traps", {}),
        "color_downgrade": color_downgrade,
    }

    whitelist = _read_text_lines(rdir / "whitelist.txt")
    neg_keep = _read_text_lines(rdir / "neg_keep.txt")

    banned_raw = _read_json(rdir / "banned.json", {})
    banned_all: set[str] = set()
    for section in ("meta", "quality", "text_family"):
        for item in banned_raw.get(section, []):
            if str(item).strip():
                banned_all.add(norm_key(item))
    score_year_re: list[re.Pattern[str]] = [
        re.compile(pat, re.IGNORECASE)
        for pat in banned_raw.get("score_year_regex", [])
        if str(pat).strip()
    ]
    banned = {
        "meta": list(banned_raw.get("meta", [])),
        "quality": list(banned_raw.get("quality", [])),
        "text_family": list(banned_raw.get("text_family", [])),
        "score_year_regex": list(banned_raw.get("score_year_regex", [])),
        "banned_all": banned_all,
        "score_year_re": score_year_re,
    }

    parent_fold_raw = _read_json(rdir / "parent_fold.json", {})
    parent_to_children = {
        norm_key(p): [norm_key(c) for c in kids if str(c).strip()]
        for p, kids in parent_fold_raw.get("parent_to_children", {}).items()
    }
    generic_drop = [
        norm_key(x)
        for x in parent_fold_raw.get("generic_drop_on_modifier", [])
        if str(x).strip()
    ]
    parent_fold = {
        "parent_to_children": parent_to_children,
        "generic_drop_on_modifier": generic_drop,
    }

    slots = _read_json(rdir / "slots.json", {})
    prompt_templates = _read_json(rdir / "prompt_templates.json", {})

    if extra_rules_path is not None:
        epath = Path(extra_rules_path)
        if epath.is_file():
            extra = json.loads(epath.read_text(encoding="utf-8"))
            for k, v in extra.get("aliases", {}).items():
                aliases[norm_key(k)] = norm_key(v)
            for item in extra.get("whitelist", []):
                if str(item).strip():
                    whitelist.add(norm_key(item))
            for item in extra.get("neg_keep", []):
                if str(item).strip():
                    neg_keep.add(norm_key(item))
            for item in extra.get("drop_exact", []):
                if str(item).strip():
                    banned_all.add(norm_key(item))
            for pat in extra.get("drop_regex", []):
                if str(pat).strip():
                    score_year_re.append(re.compile(pat, re.IGNORECASE))
            for item in extra.get("deprecated_drop", []):
                if str(item).strip():
                    deprecated_drop.add(norm_key(item))
            for k, v in extra.get("color_downgrade", {}).items():
                if str(k).strip() and str(v).strip():
                    color_downgrade[norm_key(k)] = norm_key(v)
            for k, vals in extra.get("multi_split", {}).items():
                cleaned = [norm_key(x) for x in vals if str(x).strip()]
                multi_split[norm_key(k)] = cleaned
                multi_split[to_danbooru_key(k)] = cleaned
            vision_fix["deprecated_drop"] = sorted(deprecated_drop)

    sets = _build_precomputed_sets(vision_fix, whitelist, neg_keep, banned, parent_fold, slots)

    return {
        "vision_fix": vision_fix,
        "whitelist": whitelist,
        "neg_keep": neg_keep,
        "banned": banned,
        "parent_fold": parent_fold,
        "slots": slots,
        "prompt_templates": prompt_templates,
        "_sets": sets,
    }


def load_valid_dict(path: Path | None) -> set[str] | None:
    """Load an offline Danbooru tag dictionary (JSON/CSV/TXT) as Danbooru underscore keys."""
    if path is None or not Path(path).is_file():
        return None
    p = Path(path)
    valid: set[str] = set()
    suffix = p.suffix.lower()
    if suffix == ".json":
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            valid.update(to_danbooru_key(str(k)) for k in data)
        elif isinstance(data, list):
            for item in data:
                if isinstance(item, dict):
                    val = item.get("name") or item.get("tag") or ""
                else:
                    val = str(item)
                if val:
                    valid.add(to_danbooru_key(val))
    elif suffix == ".csv":
        with p.open("r", encoding="utf-8-sig", newline="") as fh:
            reader = csv.reader(fh)
            header = next(reader, None)
            if not header:
                return valid
            lowered = [h.strip().lower() for h in header]
            if "name" in lowered:
                idx = lowered.index("name")
            elif "tag" in lowered:
                idx = lowered.index("tag")
            else:
                idx = 0
                if header[0] and header[0].strip().lower() not in ("name", "tag"):
                    valid.add(to_danbooru_key(header[0].strip()))
            for row in reader:
                if len(row) > idx and row[idx].strip():
                    valid.add(to_danbooru_key(row[idx].strip()))
    else:
        for line in p.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if s and not s.startswith("#"):
                valid.add(to_danbooru_key(s))
    return valid


def load_char_roster(
    path: Path | None,
    *,
    confirmed_only: bool = False,
) -> tuple[dict[str, str], set[str]]:
    """Load char_roster.json -> (raw_or_key -> lowercase anima_tag, set of anima character tags)."""
    mapping: dict[str, str] = {}
    char_tags: set[str] = set()
    if path is None or not Path(path).is_file():
        return mapping, char_tags
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        return mapping, char_tags
    for raw_tag, info in data.items():
        if isinstance(info, dict):
            if confirmed_only and info.get("confirmed") is False:
                continue
            anima = str(info.get("anima_tag") or "").strip().lower()
        else:
            anima = str(info).strip().lower()
        if anima:
            mapping[raw_tag.lower()] = anima
            mapping[norm_key(raw_tag)] = anima
            mapping[to_danbooru_key(raw_tag)] = anima
            char_tags.add(anima)
    return mapping, char_tags


def extract_char_strip_prefixes(
    char_roster: dict[str, str],
    char_tags: set[str],
) -> list[str]:
    """Derive safe character-name prefixes for oral-prefix stripping, excluding common words."""
    raw_prefixes = (
        {k.split(" (", 1)[0].split("_(", 1)[0].replace("_", " ").strip() for k in char_roster}
        | {v.split(r"\(", 1)[0].strip() for v in char_tags}
    )
    cleaned: set[str] = set()
    for p in raw_prefixes:
        pk = norm_key(p)
        if not pk or len(pk) < 2 or pk in _COMMON_WORD_PREFIXES:
            continue
        cleaned.add(pk)
    return sorted(cleaned, key=len, reverse=True)


def is_multi_person(tokens: Iterable[str], rules: dict[str, Any]) -> bool:
    """Single source of truth for multi-person detection (excludes 'solo focus')."""
    tok_set = {norm_key(t) for t in tokens}
    multi_set = _get_rule_set(rules, "multi_person_tokens", _DEFAULT_MULTI_PERSON_TOKENS) - {"solo focus"}
    if tok_set & multi_set:
        return True
    if any(_MULTI_COUNT_RE.match(t) for t in tok_set):
        return True
    if (
        ("1girl" in tok_set and "1boy" in tok_set)
        or ("1girl" in tok_set and "1other" in tok_set)
        or ("1boy" in tok_set and "1other" in tok_set)
    ):
        return True
    return False


def extract_watermark_present(record: Any, rules: dict[str, Any]) -> bool | None:
    """Unified watermark presence extractor across supplement.json, per_image.json, and ledgers."""
    if record is None:
        return None
    wm_tokens = _get_rule_set(rules, "watermark_tokens", ("watermark", "blue watermark", "red watermark", "signature", "artist name", "logo"))
    st_tokens = _get_rule_set(rules, "scene_text_tokens", ("speech bubble", "thought bubble", "sound effects"))

    if isinstance(record, bool):
        return record
    if isinstance(record, list):
        normed = [norm_key(x) for x in record if str(x).strip()]
        if not normed:
            return False
        if any(t in wm_tokens for t in normed):
            return True
        if all(t in st_tokens for t in normed):
            return False
        return True
    if not isinstance(record, dict):
        return None

    if "watermark_present" in record:
        return bool(record["watermark_present"])
    if "has_watermark" in record:
        return bool(record["has_watermark"])
    wm_obj = record.get("watermark")
    if isinstance(wm_obj, dict):
        wm_list = wm_obj.get("tokens")
        if isinstance(wm_list, list) and wm_list:
            normed = [norm_key(x) for x in wm_list if str(x).strip()]
            if any(t in wm_tokens for t in normed):
                return True
            if normed and all(t in st_tokens for t in normed):
                return False
        if "present" in wm_obj:
            return bool(wm_obj["present"])
    slots_obj = record.get("slots")
    if isinstance(slots_obj, dict):
        all_toks = {norm_key(t) for toks in slots_obj.values() if isinstance(toks, list) for t in toks}
        return bool(all_toks & wm_tokens)
    return None


def is_negative_token(
    tag: str,
    rules: dict[str, Any],
    valid_dict: set[str] | None = None,
) -> bool:
    """Return True if tag is a disallowed negative-prefix token."""
    key = norm_key(tag)
    if not key or not _NEG_PREFIX_RE.match(key):
        return False
    if key in rules.get("neg_keep", set()):
        return False
    if valid_dict is not None and to_danbooru_key(key) in valid_dict:
        return False
    return True


def is_banned(tag: str, rules: dict[str, Any]) -> bool:
    """Return True if tag matches banned exact terms or score/year regexes."""
    low = norm_key(tag)
    banned = rules.get("banned", {})
    banned_all = _get_rule_set(rules, "banned_all")
    if low in banned_all or to_danbooru_key(low) in banned_all:
        return True
    db_key = to_danbooru_key(low)
    for rx in banned.get("score_year_re", []):
        if isinstance(rx, str):
            if re.match(rx, low, re.IGNORECASE) or re.match(rx, db_key, re.IGNORECASE):
                return True
        elif rx.match(low) or rx.match(db_key):
            return True
    return False


_is_banned = is_banned


def apply_tag_table_entry(
    tok: str,
    tag_table: dict[str, dict[str, str]],
    rules: dict[str, Any],
    *,
    valid_dict: set[str] | None = None,
    char_roster: dict[str, str] | None = None,
    trigger_low: str = "",
    target_type: str = "style",
) -> tuple[bool, list[tuple[str, str | None]], set[str]]:
    """Apply an explicit tag_table.csv entry (DELETE/CHARACTER/NORMALIZE with ';' split/KEEP).

    Returns (handled, [(token, slot_override), ...], found_chars).
    """
    low = tok.strip().lower()
    nk = norm_key(low)
    tt_entry = tag_table.get(low) or tag_table.get(nk)
    if tt_entry is None:
        return False, [], set()

    action = (tt_entry.get("action") or "KEEP").strip().upper()
    slot_override = (tt_entry.get("slot") or "").strip() or None
    found_chars: set[str] = set()

    if action == "DELETE":
        return True, [], found_chars

    if action == "CHARACTER":
        roster = char_roster or {}
        mapped = (
            roster.get(low)
            or roster.get(nk)
            or roster.get(to_danbooru_key(low))
            or tok.strip().lower()
        )
        mapped = mapped.strip().lower()
        if not mapped:
            return True, [], found_chars
        if target_type == "character" and trigger_low and mapped == trigger_low.lstrip("@"):
            return True, [], found_chars
        found_chars.add(mapped)
        return True, [(mapped, "1")], found_chars

    if action == "NORMALIZE":
        target = (tt_entry.get("target") or "").strip()
        if not target:
            return True, [], found_chars
        raw_parts = [p.strip() for p in target.split(";") if p.strip()]
        is_multi = len(raw_parts) > 1 or ";" in target
        out: list[tuple[str, str | None]] = []
        for part in raw_parts:
            pt = norm_key(part)
            if not pt or (trigger_low and pt == trigger_low):
                continue
            if is_banned(pt, rules) or is_negative_token(pt, rules, valid_dict):
                continue
            out.append((pt, None if is_multi else slot_override))
        return True, out, found_chars

    # KEEP: do NOT bypass normalize_token() — caller normalizes and preserves slot_override.
    return False, [(nk, slot_override)], found_chars


def _clean_parens_or_reject(s: str) -> str | None:
    """Handle parenthetical wrappers/comments; return None on unmatched split fragments."""
    # Preserve escaped Danbooru character qualifiers like fern \(sousou no frieren\).
    if r"\(" in s or r"\)" in s:
        unescaped = s.replace(r"\(", "").replace(r"\)", "")
        if "(" in unescaped or ")" in unescaped:
            return None
        return s

    if s.count("(") != s.count(")") or s.count("[") != s.count("]") or s.count("{") != s.count("}"):
        return None

    # Strip balanced outer wrappers like ((sky)) or (white shirt)
    while len(s) >= 2 and s[0] in "([{" and ((s[0] == "(" and s[-1] == ")") or (s[0] == "[" and s[-1] == "]") or (s[0] == "{" and s[-1] == "}")):
        inner = s[1:-1].strip()
        if inner.count("(") == inner.count(")"):
            s = inner
        else:
            break

    # Strip inner parenthetical comments containing spaces (e.g. "halo (above head)")
    # while keeping compact Danbooru disambiguations like "bat (animal)" or "star (sky)".
    s = re.sub(r"\s*\([^()]*\s+[^()]*\)", "", s).strip()
    return s


def normalize_token(
    raw: str,
    rules: dict[str, Any],
    valid_dict: set[str] | None = None,
    strip_char_prefixes: Iterable[str] | None = None,
) -> list[str]:
    """Normalize a raw tag string into zero, one, or multiple canonical tokens."""
    if raw is None:
        return []
    s = str(raw).strip()
    if not s:
        return []

    # Preserve kaomoji before punctuation stripping
    s_lower_raw = s.strip().lower()
    if _KAOMOJI_RE.fullmatch(s_lower_raw):
        return [s_lower_raw]

    s = s.strip("\"'`*•·,")
    s = s.rstrip(".!?;:")
    s = s.strip()
    if not s:
        return []

    if _KAOMOJI_RE.fullmatch(s.lower()):
        return [s.lower()]

    if _CJK_RE.search(s):
        return []

    cleaned = _clean_parens_or_reject(s)
    if cleaned is None:
        return []

    t = norm_key(cleaned)
    if not t or t in {"none", "n/a", "na", "-", "null"}:
        return []

    if re.fullmatch(r"[\d\s\-_/.,:;!?()]+", t):
        return []

    # Reject long prose sentences
    if len(t.split()) > 6 or len(t) > 80:
        return []

    # Whitelist check BEFORE character-prefix stripping (e.g. "bright indoor light")
    whitelist: set[str] = rules.get("whitelist", set())
    if t in whitelist:
        return [t]

    # Strip known character-name prefixes (longest first), skipping valid/registered tags & common words
    if strip_char_prefixes:
        known_valid = _get_rule_set(rules, "known_valid_tokens")
        is_protected_tag = (
            t in known_valid
            or (valid_dict is not None and to_danbooru_key(t) in valid_dict)
        )
        if not is_protected_tag:
            for prefix in sorted((norm_key(p) for p in strip_char_prefixes if str(p).strip()), key=len, reverse=True):
                if len(prefix) < 2 or prefix in _COMMON_WORD_PREFIXES:
                    continue
                if t.startswith(prefix + " "):
                    t = t[len(prefix) + 1:].strip()
                    break
            if not t:
                return []
            if t in whitelist:
                return [t]

    # Colloquial / oral rewrites
    if t.startswith("slightly "):
        t = t[len("slightly "):].strip()
        if not t:
            return []
    if re.match(r"^close[- ]up on\b", t):
        t = "close-up"

    if t not in _DEGREE_KEEP and _PROSE_PREFIX_RE.match(t):
        return []
    if re.match(r"^(?:partially|barely|hardly|mostly|clearly)\b.*\bvisible$", t):
        return []

    t = norm_key(t)
    vfix = rules.get("vision_fix", {})
    dep_drop = _get_rule_set(rules, "deprecated_drop")
    aliases = vfix.get("aliases", {})
    multi_split = vfix.get("multi_split", {})
    color_downgrade = vfix.get("color_downgrade", {})

    db_t = to_danbooru_key(t)
    if t in dep_drop or db_t in dep_drop:
        return []
    if is_banned(t, rules):
        return []

    if t in multi_split or db_t in multi_split:
        parts = multi_split.get(t) or multi_split.get(db_t) or []
        out: list[str] = []
        for part in parts:
            pk = norm_key(part)
            if pk and pk not in dep_drop and not is_banned(pk, rules) and not is_negative_token(pk, rules, valid_dict):
                out.append(pk)
        return out

    if t in aliases:
        t = norm_key(aliases[t])
    elif db_t in aliases:
        t = norm_key(aliases[db_t])

    if t in color_downgrade:
        t = norm_key(color_downgrade[t])

    if is_negative_token(t, rules, valid_dict):
        return []

    if t in dep_drop or to_danbooru_key(t) in dep_drop or is_banned(t, rules):
        return []

    if len(t) < 2 and t not in {"v", "w"}:
        return []

    return [t]


def infer_slot(
    tag: str,
    rules: dict[str, Any],
    tag_table_slots: dict[str, str] | None = None,
    default_slot: str = "2",
) -> str:
    """Determine slot ('1'..'7') for a normalized tag."""
    t = norm_key(tag)
    valid_slots = _get_rule_set(rules, "valid_slots", ("1", "2", "3", "4", "5", "6", "7"))

    if tag_table_slots:
        explicit = tag_table_slots.get(t) or tag_table_slots.get(str(tag).strip().lower())
        if explicit and str(explicit) in valid_slots:
            return str(explicit)

    slot1_people = _get_rule_set(rules, "slot1_people")
    if t in slot1_people or re.match(r"^\d+\+?(?:girl|boy|other)s?$", t) or t.startswith("multiple "):
        return "1"

    watermark_tokens = _get_rule_set(rules, "watermark_tokens")
    scene_text_tokens = _get_rule_set(rules, "scene_text_tokens")
    if t in watermark_tokens or t in scene_text_tokens:
        return "7"

    composition_tokens = _get_rule_set(rules, "composition_tokens")
    if t in composition_tokens:
        return "6"

    pose_tokens = _get_rule_set(rules, "pose_tokens")
    slot3_nsfw_tokens = _get_rule_set(rules, "slot3_nsfw_tokens")
    if t in pose_tokens or t in slot3_nsfw_tokens:
        return "3"

    if t in _LIGHTING_TOKENS:
        return "5"

    if t in rules.get("whitelist", set()):
        return "5"

    if re.search(
        r"\b(?:lighting|tone|shadows?|contrast|sunlight|moonlight|starlight|daylight)\b",
        t,
    ) and not any(w in t for w in ("hair", "eyes", "skin", "dress", "shirt", "skirt", "pants", "shoes", "boots")):
        return "5"

    slot4_scene_tokens = _get_rule_set(rules, "slot4_scene_tokens")
    if t in slot4_scene_tokens or t.endswith(" background"):
        return "4"

    return default_slot


def atomic_write_text(path: Path, text: str) -> None:
    """Atomically write UTF-8 text (no BOM, exact newline bytes) to path."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp_", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def atomic_write_json(path: Path, data: object) -> None:
    """Atomically write UTF-8 JSON with ensure_ascii=False."""
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    atomic_write_text(path, payload)


def load_per_image(path: Path) -> dict[str, dict[str, Any]]:
    """Load per_image.json if present, returning an empty dict if missing."""
    p = Path(path)
    if not p.is_file():
        return {}
    raw = p.read_text(encoding="utf-8").strip()
    if not raw:
        return {}
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object in {p}, got {type(data).__name__}")
    return data


def upsert_per_image(path: Path, records: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Incrementally merge records into per_image.json without deleting existing stems."""
    existing = load_per_image(path)
    for stem, rec in records.items():
        if stem in existing and isinstance(existing[stem], dict) and isinstance(rec, dict):
            merged = dict(existing[stem])
            merged.update(rec)
            existing[stem] = merged
        else:
            existing[stem] = rec
    atomic_write_json(path, existing)
    return existing


def iter_images(root: Path, recursive: bool = True) -> list[Path]:
    """Iterate image files under root, skipping _, ., thumbs, masks, and backups dirs."""
    root_path = Path(root)
    if not root_path.exists():
        return []

    found: list[Path] = []
    if not recursive:
        for entry in root_path.iterdir():
            if entry.is_file() and entry.suffix.lower() in IMAGE_EXTS:
                found.append(entry)
    else:
        for dirpath, dirnames, filenames in os.walk(root_path):
            dirnames[:] = sorted(
                d for d in dirnames
                if not d.startswith(("_", ".")) and d.lower() not in _SKIP_DIR_NAMES
            )
            for fname in sorted(filenames):
                p = Path(dirpath) / fname
                if p.suffix.lower() in IMAGE_EXTS:
                    found.append(p)

    return sorted(found, key=lambda p: str(p).lower())


def _check_duplicate_stems(paths: list[Path], root: Path, kind: str) -> None:
    """Fail fast if multiple files share the same stem (case-insensitive)."""
    by_stem: dict[str, list[Path]] = {}
    for p in paths:
        by_stem.setdefault(p.stem.lower(), []).append(p)
    collisions = {s: ps for s, ps in by_stem.items() if len(ps) > 1}
    if collisions:
        details: list[str] = []
        for stem, ps in sorted(collisions.items()):
            rels = []
            for p in ps:
                try:
                    rels.append(str(p.relative_to(root)).replace("\\", "/"))
                except ValueError:
                    rels.append(str(p))
            details.append(f"  - stem '{stem}': {', '.join(rels)}")
        raise ValueError(
            f"Duplicate {kind} stem collision detected under {root} "
            f"({len(collisions)} collision(s)); rename colliding files before proceeding:\n"
            + "\n".join(details)
        )


def collect_dataset_images(root: Path, recursive: bool = True) -> list[Path]:
    """Collect dataset images and fail fast on duplicate stems across subdirs or extensions."""
    root_path = Path(root)
    images = iter_images(root_path, recursive=recursive)
    _check_duplicate_stems(images, root_path, "image")
    return images


def collect_caption_files(root: Path, recursive: bool = True) -> list[Path]:
    """Collect .txt caption files under root (skipping _, ., thumbs, masks, backups) with collision check."""
    root_path = Path(root)
    if not root_path.exists():
        return []
    found: list[Path] = []
    if not recursive:
        for entry in root_path.iterdir():
            if entry.is_file() and entry.suffix.lower() == ".txt":
                found.append(entry)
    else:
        for dirpath, dirnames, filenames in os.walk(root_path):
            dirnames[:] = sorted(
                d for d in dirnames
                if not d.startswith(("_", ".")) and d.lower() not in _SKIP_DIR_NAMES
            )
            for fname in sorted(filenames):
                p = Path(dirpath) / fname
                if p.suffix.lower() == ".txt":
                    found.append(p)
    found = sorted(found, key=lambda p: str(p).lower())
    _check_duplicate_stems(found, root_path, "caption")
    return found


def _build_url(url: str, params: dict[str, Any] | None) -> str:
    if not params:
        return url
    filtered = {k: v for k, v in params.items() if v is not None}
    if not filtered:
        return url
    qs = urllib.parse.urlencode(filtered, doseq=True)
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}{qs}"


def _curl_escape(val: str) -> str:
    return val.replace("\\", "\\\\").replace('"', '\\"').replace("\r", "").replace("\n", "")


def http_get_json(
    url: str,
    params: dict[str, Any] | None = None,
    proxy: str | None = None,
    auth: tuple[str, str] | None = None,
    timeout: int = 30,
    retries: int = 3,
    use_curl: bool = False,
) -> object:
    """Fetch JSON over HTTP via urllib or curl subprocess; raise RuntimeError on persistent failure."""
    full_url = _build_url(url, params)
    attempts = max(1, int(retries))
    last_err: Exception | None = None

    for attempt in range(1, attempts + 1):
        try:
            if use_curl:
                cmd = ["curl", "-sS", "-f", "--max-time", str(timeout), "-A", _USER_AGENT]
                if proxy:
                    cmd.extend(["-x", proxy])
                stdin_cfg: str | None = None
                if auth:
                    # Pass credentials via stdin (-K -) so API key never appears in process args
                    cmd.extend(["-K", "-"])
                    stdin_cfg = f'user = "{_curl_escape(auth[0])}:{_curl_escape(auth[1])}"\n'
                cmd.append(full_url)
                proc = subprocess.run(
                    cmd,
                    input=stdin_cfg,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=timeout + 5,
                    check=False,
                )
                if proc.returncode != 0:
                    raise RuntimeError(f"curl exited {proc.returncode}: {proc.stderr.strip()}")
                return json.loads(proc.stdout)

            headers = {"User-Agent": _USER_AGENT, "Accept": "application/json"}
            if auth:
                token = base64.b64encode(f"{auth[0]}:{auth[1]}".encode("utf-8")).decode("ascii")
                headers["Authorization"] = f"Basic {token}"
            req = urllib.request.Request(full_url, headers=headers)
            handlers: list[Any] = []
            if proxy:
                handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
            opener = urllib.request.build_opener(*handlers)
            with opener.open(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8")
            return json.loads(raw)
        except urllib.error.HTTPError as exc:
            last_err = exc
            # Fail fast on non-retryable 4xx (400/401/403/404/422 etc.); retry only 408/429/5xx
            if 400 <= exc.code < 500 and exc.code not in (408, 429):
                break
            if attempt < attempts:
                time.sleep(min(2.0, 0.4 * attempt))
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            if attempt < attempts:
                time.sleep(min(2.0, 0.4 * attempt))

    raise RuntimeError(f"HTTP GET failed for {full_url} after {attempts} attempt(s): {last_err}")
