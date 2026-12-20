#!/usr/bin/env python3
"""Initialize a new SEO blog post workspace directory, brief.md, and state.json."""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import re
import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def slugify(text: str) -> str:
    """Create a filesystem-safe kebab-case slug from English or Chinese text."""
    ascii_part = re.sub(r"[^a-zA-Z0-9]+", "-", text.lower()).strip("-")
    if len(ascii_part) >= 3:
        return ascii_part[:60].strip("-")
    # Fallback for Chinese/non-ASCII titles: keep safe CJK/word chars + short hash
    cleaned = re.sub(r"[^\w\u4e00-\u9fff]+", "-", text.strip()).strip("-")
    short_hash = hashlib.md5(text.encode("utf-8")).hexdigest()[:6]
    if cleaned:
        return f"{cleaned[:30].strip('-')}-{short_hash}"
    return f"post-{short_hash}"


def detect_lang(text: str) -> str:
    cjk_chars = re.findall(r"[\u4e00-\u9fff]", text)
    return "zh" if len(cjk_chars) >= max(2, len(text) * 0.15) else "en"


def main() -> int:
    parser = argparse.ArgumentParser(description="Initialize a blog post directory.")
    parser.add_argument("--topic", required=True, help="Blog topic or working title")
    parser.add_argument("--keyword", required=True, help="Primary target SEO keyword")
    parser.add_argument("--lang", choices=["en", "zh", "auto"], default="auto", help="Article language")
    parser.add_argument("--mode", choices=["v1", "v2"], default="v1", help="Workflow mode (v1 or v2)")
    parser.add_argument("--slug", default="", help="Optional custom URL/folder slug")
    parser.add_argument("--secondary", default="", help="Comma-separated secondary keywords")
    parser.add_argument("--audience", default="", help="Target audience description")
    parser.add_argument("--product", default="", help="Product or CTA URL to weave in")
    parser.add_argument("--notes", default="", help="Extra operator requirements/notes for the brief")
    parser.add_argument("--posts-root", default="posts", help="Base posts directory (default: posts)")
    parser.add_argument("--date", default="", help="Optional YYYY-MM-DD override")
    args = parser.parse_args()

    lang = detect_lang(f"{args.topic} {args.keyword}") if args.lang == "auto" else args.lang
    slug = slugify(args.slug) if args.slug else slugify(args.keyword or args.topic)
    date_str = args.date or dt.date.today().isoformat()

    posts_root = Path(args.posts_root)
    base_name = f"{date_str}-{slug}"
    post_dir = posts_root / base_name
    idx = 2
    while post_dir.exists() and any(post_dir.iterdir()):
        post_dir = posts_root / f"{base_name}-{idx}"
        idx += 1
    post_dir.mkdir(parents=True, exist_ok=True)

    if args.mode == "v2":
        (post_dir / "v2_candidates").mkdir(parents=True, exist_ok=True)

    secondary_list = [k.strip() for k in args.secondary.split(",") if k.strip()]
    now_iso = dt.datetime.now().isoformat(timespec="seconds")

    brief_content = f"""# Blog Topic Brief

- **Created At**: {now_iso}
- **Mode**: `{args.mode}`
- **Language**: `{lang}`
- **Topic**: {args.topic}
- **Primary Keyword**: {args.keyword}
- **Secondary Keywords**: {", ".join(secondary_list) if secondary_list else "(to be expanded in draft)"}
- **Suggested Slug**: `{slug}`
- **Target Audience**: {args.audience or "(see brand-voice.md)"}
- **Product / CTA Reference**: {args.product or "(see brand-voice.md)"}
- **Extra Requirements**: {args.notes or "(none)"}

## Notes & Angle Requirements
- Prioritize search intent alignment and concrete information gain over generic summaries.
- Follow any Extra Requirements above when relevant (e.g. language override, angle, selling points).
- Follow `.agents/skills/seo-blog-workflow/references/brand-voice.md` and `seo-rubric.md`.
"""
    (post_dir / "brief.md").write_text(brief_content, encoding="utf-8")

    review_log_path = post_dir / "review_log.md"
    if not review_log_path.exists():
        review_log_path.write_text(
            f"# Review & Verification Log — {args.topic}\n\n"
            f"- **Mode**: `{args.mode}` | **Primary Keyword**: `{args.keyword}` | **Lang**: `{lang}`\n\n",
            encoding="utf-8",
        )

    state = {
        "topic": args.topic,
        "slug": slug,
        "primary_keyword": args.keyword,
        "secondary_keywords": secondary_list,
        "notes": args.notes,
        "lang": lang,
        "mode": args.mode,
        "stage": "initialized",
        "max_check_rounds": 3,
        "check_rounds": [],
        "latest_article": None,
        "final_file": None,
        "v2_winner": None,
        "human_feedback": [],
        "feishu": {
            "enabled": False,
            "message_id": None,
            "doc_url": None,
        },
        "created_at": now_iso,
        "updated_at": now_iso,
    }
    (post_dir / "state.json").write_text(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    result = {
        "status": "ok",
        "post_dir": str(post_dir.resolve()),
        "relative_dir": str(post_dir).replace("\\", "/"),
        "slug": slug,
        "lang": lang,
        "mode": args.mode,
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
