#!/usr/bin/env python3
"""Deterministic SEO and Anti-AI-Slop linter for Markdown blog posts (EN & ZH)."""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

EN_CLICHES = [
    "in today's fast-paced world",
    "in the ever-evolving landscape",
    "delve into",
    "delving into",
    "tapestry",
    "testament to",
    "game-changer",
    "unlock the power of",
    "revolutionize",
    "it is important to note that",
    "without further ado",
    "leverage the power of",
    "elevate your",
    "realm of",
    "navigate the complexities",
]

ZH_CLICHES = [
    "在当今快节奏的时代",
    "随着科技的飞速发展",
    "在数字化浪潮下",
    "总而言之",
    "综上所述",
    "不容忽视的是",
    "毫无疑问",
    "助力您轻松实现",
    "开启全新篇章",
]


def parse_frontmatter(text: str) -> tuple[dict[str, object], str]:
    """Minimal YAML frontmatter parser (scalars and simple lists, zero external deps)."""
    if not text.startswith("---"):
        return {}, text
    match = re.match(r"^---\s*\r?\n(.*?)\r?\n---\s*(?:\r?\n|$)", text, flags=re.DOTALL)
    if not match:
        return {}, text

    raw_yaml = match.group(1)
    body = text[match.end():]
    data: dict[str, object] = {}
    current_list_key: str | None = None

    for line in raw_yaml.splitlines():
        if not line.strip() or line.strip().startswith("#"):
            continue
        list_item = re.match(r"^\s*-\s+(.*)$", line)
        if list_item and current_list_key is not None:
            val = list_item.group(1).strip().strip('"').strip("'")
            cast_list = data.setdefault(current_list_key, [])
            if isinstance(cast_list, list):
                cast_list.append(val)
            continue

        kv = re.match(r"^([a-zA-Z0-9_-]+)\s*:\s*(.*)$", line)
        if kv:
            key = kv.group(1).strip()
            raw_val = kv.group(2).strip()
            if raw_val == "":
                data[key] = []
                current_list_key = key
            elif raw_val.startswith("[") and raw_val.endswith("]"):
                inner = raw_val[1:-1].strip()
                items = [x.strip().strip('"').strip("'") for x in inner.split(",") if x.strip()]
                data[key] = items
                current_list_key = None
            else:
                data[key] = raw_val.strip('"').strip("'")
                current_list_key = None
    return data, body


def detect_lang(text: str) -> str:
    cjk = re.findall(r"[\u4e00-\u9fff]", text)
    return "zh" if len(cjk) >= 80 else "en"


def strip_markdown_syntax(text: str) -> str:
    cleaned = re.sub(r"```.*?```", " ", text, flags=re.DOTALL)
    cleaned = re.sub(r"`[^`]+`", " ", cleaned)
    cleaned = re.sub(r"!\[[^\]]*\]\([^)]+\)", " ", cleaned)
    cleaned = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", cleaned)
    cleaned = re.sub(r"^#{1,6}\s+", "", cleaned, flags=re.MULTILINE)
    return cleaned


def count_length(plain_text: str, lang: str) -> int:
    if lang == "zh":
        # Count CJK characters + alphanumeric words
        cjk_count = len(re.findall(r"[\u4e00-\u9fff]", plain_text))
        en_words = len(re.findall(r"[A-Za-z0-9]+", plain_text))
        return cjk_count + en_words
    return len(re.findall(r"\b[\w'-]+\b", plain_text))


def count_keyword_occurrences(text: str, keyword: str, lang: str) -> int:
    if not keyword.strip():
        return 0
    if lang == "zh":
        return len(re.findall(re.escape(keyword.strip()), text, flags=re.IGNORECASE))
    pattern = r"\b" + re.escape(keyword.strip()) + r"\b"
    matches = re.findall(pattern, text, flags=re.IGNORECASE)
    if matches:
        return len(matches)
    return len(re.findall(re.escape(keyword.strip()), text, flags=re.IGNORECASE))


def extract_headings(body: str) -> list[tuple[int, str]]:
    headings: list[tuple[int, str]] = []
    in_code = False
    for line in body.splitlines():
        if line.strip().startswith("```"):
            in_code = not in_code
            continue
        if in_code:
            continue
        m = re.match(r"^(#{1,6})\s+(.+?)\s*$", line)
        if m:
            headings.append((len(m.group(1)), m.group(2).strip()))
    return headings


def split_paragraphs(body: str) -> list[str]:
    without_code = re.sub(r"```.*?```", "", body, flags=re.DOTALL)
    blocks = re.split(r"\r?\n\s*\r?\n", without_code)
    paras: list[str] = []
    for b in blocks:
        stripped = b.strip()
        if not stripped:
            continue
        if stripped.startswith(("#", "|", "-", "*", ">")) or re.match(r"^\d+\.\s", stripped):
            continue
        paras.append(stripped)
    return paras


def lint_article(article_path: Path, keyword: str, lang_arg: str, min_length: int | None) -> dict:
    raw = article_path.read_text(encoding="utf-8")
    fm, body = parse_frontmatter(raw)
    plain = strip_markdown_syntax(body)
    lang = str(fm.get("lang", "")).lower() if lang_arg == "auto" else lang_arg
    if lang not in {"en", "zh"}:
        lang = detect_lang(plain)

    primary_kw = keyword.strip() or str(fm.get("primary_keyword", "")).strip()
    blockers: list[str] = []
    warnings: list[str] = []
    info: list[str] = []

    # 1. Frontmatter checks
    required_fm = ["title", "slug", "meta_title", "meta_description", "primary_keyword"]
    if not fm:
        blockers.append("Missing YAML frontmatter block (`--- ... ---`).")
    else:
        missing_keys = [k for k in required_fm if not str(fm.get(k, "")).strip()]
        if missing_keys:
            blockers.append(f"Missing required frontmatter fields: {', '.join(missing_keys)}.")

    meta_title = str(fm.get("meta_title", "")).strip()
    meta_desc = str(fm.get("meta_description", "")).strip()

    if meta_title:
        mt_len = len(meta_title)
        lo, hi = (15, 35) if lang == "zh" else (35, 65)
        if mt_len < lo or mt_len > hi:
            warnings.append(f"meta_title length is {mt_len} chars (recommended {lo}-{hi} for {lang}).")

    if meta_desc:
        md_len = len(meta_desc)
        lo, hi = (50, 120) if lang == "zh" else (110, 165)
        if md_len < lo or md_len > hi:
            warnings.append(f"meta_description length is {md_len} chars (recommended {lo}-{hi} for {lang}).")

    # 2. Heading checks
    headings = extract_headings(body)
    h1s = [h for lvl, h in headings if lvl == 1]
    h2s = [h for lvl, h in headings if lvl == 2]

    if len(h1s) == 0:
        blockers.append("Missing H1 heading (`# Title`).")
    elif len(h1s) > 1:
        blockers.append(f"Found {len(h1s)} H1 headings; an SEO article must have exactly 1 H1.")

    if len(h2s) < 2:
        blockers.append(f"Only {len(h2s)} H2 headings found; include at least 2 structured H2 sections.")

    prev_level = 0
    for lvl, text in headings:
        if prev_level and lvl > prev_level + 1:
            blockers.append(f"Heading level skipped: H{prev_level} -> H{lvl} ('{text}').")
        prev_level = lvl

    # 3. Length checks
    length_val = count_length(plain, lang)
    min_len = min_length if min_length is not None else (800 if lang == "zh" else 600)
    unit = "chars" if lang == "zh" else "words"
    if length_val < min_len:
        blockers.append(f"Article length is {length_val} {unit} (minimum required: {min_len} {unit}).")

    # 4. Keyword placement & density
    kw_hits = count_keyword_occurrences(plain, primary_kw, lang)
    kw_density = 0.0
    if primary_kw:
        if h1s and primary_kw.lower() not in h1s[0].lower():
            blockers.append(f"Primary keyword '{primary_kw}' not found in H1 ('{h1s[0]}').")
        if meta_title and primary_kw.lower() not in meta_title.lower():
            blockers.append(f"Primary keyword '{primary_kw}' not found in meta_title.")

        # Intro check (first 120 words EN or first 220 chars ZH)
        if lang == "zh":
            intro_slice = plain[:220]
        else:
            intro_slice = " ".join(plain.split()[:120])
        if primary_kw.lower() not in intro_slice.lower():
            blockers.append(f"Primary keyword '{primary_kw}' does not appear in the opening intro.")

        if h2s and not any(primary_kw.lower() in h.lower() for h in h2s):
            warnings.append(f"Primary keyword '{primary_kw}' does not appear in any H2 heading.")

        if length_val > 0:
            kw_units = count_length(primary_kw, lang) or 1
            kw_density = round((kw_hits * kw_units / length_val) * 100.0, 2)
            max_density = 3.5 if lang == "zh" else 2.8
            if kw_density > max_density:
                warnings.append(f"Keyword density is {kw_density}% (above {max_density}%, risk of keyword stuffing).")
            elif kw_hits < 2:
                warnings.append(f"Primary keyword appears only {kw_hits} time(s) in body; consider reinforcing naturally.")
    else:
        blockers.append("No primary keyword supplied (neither --keyword nor frontmatter primary_keyword).")

    # 5. AI cliché check
    watchlist = ZH_CLICHES if lang == "zh" else EN_CLICHES
    lower_plain = plain.lower()
    cliche_hits = [phrase for phrase in watchlist if phrase.lower() in lower_plain]
    if len(cliche_hits) >= 3:
        blockers.append(f"Excessive AI clichés detected ({len(cliche_hits)}): {', '.join(cliche_hits)}.")
    elif cliche_hits:
        warnings.append(f"AI cliché phrases detected ({len(cliche_hits)}): {', '.join(cliche_hits)}.")

    # 6. Wall-of-text paragraph check
    paras = split_paragraphs(body)
    max_para_len = 260 if lang == "zh" else 120
    long_paras = [i + 1 for i, p in enumerate(paras) if count_length(p, lang) > max_para_len]
    if long_paras:
        warnings.append(
            f"{len(long_paras)} paragraph(s) exceed recommended skimmable length ({max_para_len} {unit}): #{', #'.join(map(str, long_paras[:5]))}."
        )

    # 7. Unresolved placeholders vs intentional operational tags
    bad_placeholders = re.findall(r"\b(?:TODO|TBD|FIXME)\b|\[Fill in[^\]]*\]", body, flags=re.IGNORECASE)
    if bad_placeholders:
        blockers.append(f"Unresolved placeholder(s) found: {', '.join(bad_placeholders[:5])}.")

    internal_links = re.findall(r"\[INTERNAL_LINK:[^\]]+\]|\[[^\]]+\]\(/[^)]+\)", body)
    data_needed = re.findall(r"\[DATA_NEEDED:[^\]]+\]", body)
    if not internal_links:
        warnings.append("No internal links or `[INTERNAL_LINK: ...]` placeholders found.")
    else:
        info.append(f"Internal link hooks/links found: {len(internal_links)}.")
    if data_needed:
        info.append(f"`[DATA_NEEDED]` markers for operator verification: {len(data_needed)}.")

    return {
        "article": str(article_path).replace("\\", "/"),
        "lang": lang,
        "primary_keyword": primary_kw,
        "metrics": {
            "length": length_val,
            "length_unit": unit,
            "h1_count": len(h1s),
            "h2_count": len(h2s),
            "meta_title_len": len(meta_title),
            "meta_description_len": len(meta_desc),
            "keyword_hits": kw_hits,
            "keyword_density_pct": kw_density,
            "cliche_hits": len(cliche_hits),
            "internal_link_count": len(internal_links),
            "data_needed_count": len(data_needed),
        },
        "blockers_count": len(blockers),
        "warnings_count": len(warnings),
        "blockers": blockers,
        "warnings": warnings,
        "info": info,
        "lint_passed": len(blockers) == 0,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Run deterministic SEO & anti-AI-slop lint checks.")
    parser.add_argument("--article", required=True, help="Path to Markdown article")
    parser.add_argument("--keyword", default="", help="Primary keyword (falls back to frontmatter)")
    parser.add_argument("--lang", choices=["en", "zh", "auto"], default="auto")
    parser.add_argument("--min-length", type=int, default=None, help="Override minimum word/char length")
    parser.add_argument("--json-out", default="", help="Optional path to save JSON lint report")
    parser.add_argument("--strict", action="store_true", help="Exit with code 1 if blockers > 0")
    args = parser.parse_args()

    report = lint_article(Path(args.article), args.keyword, args.lang, args.min_length)
    if args.json_out:
        out_path = Path(args.json_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(json.dumps(report, ensure_ascii=False, indent=2))
    if args.strict and report["blockers_count"] > 0:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
