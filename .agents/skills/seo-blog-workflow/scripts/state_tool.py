#!/usr/bin/env python3
"""Manage state.json transitions, check round logging, and human review feedback."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

VALID_STAGES = {
    "initialized",
    "drafting",
    "v2_peer_review",
    "draft_ready",
    "writing",
    "self_checking",
    "panel_reviewing",
    "pending_human_review",
    "revising_from_human",
    "done",
    "archived",
}


def load_state(post_dir: Path) -> dict:
    state_path = post_dir / "state.json"
    if not state_path.exists():
        raise FileNotFoundError(f"state.json not found in {post_dir}")
    return json.loads(state_path.read_text(encoding="utf-8"))


def save_state(post_dir: Path, state: dict) -> None:
    state["updated_at"] = dt.datetime.now().isoformat(timespec="seconds")
    (post_dir / "state.json").write_text(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def parse_bool(val: str) -> bool:
    lowered = val.strip().lower()
    if lowered in {"true", "1", "yes", "pass", "passed"}:
        return True
    if lowered in {"false", "0", "no", "fail", "failed"}:
        return False
    raise argparse.ArgumentTypeError(f"Invalid boolean value: {val}")


def cmd_show(args: argparse.Namespace) -> int:
    state = load_state(Path(args.post_dir))
    print(json.dumps(state, ensure_ascii=False, indent=2))
    return 0


def cmd_transition(args: argparse.Namespace) -> int:
    post_dir = Path(args.post_dir)
    state = load_state(post_dir)
    if args.stage not in VALID_STAGES:
        raise ValueError(f"Invalid stage '{args.stage}'. Valid: {sorted(VALID_STAGES)}")
    state["stage"] = args.stage
    if args.latest_article:
        state["latest_article"] = args.latest_article
    if args.v2_winner:
        state["v2_winner"] = args.v2_winner
    save_state(post_dir, state)
    print(json.dumps({"status": "ok", "stage": state["stage"], "latest_article": state["latest_article"]}, ensure_ascii=False))
    return 0


def cmd_set_meta(args: argparse.Namespace) -> int:
    post_dir = Path(args.post_dir)
    state = load_state(post_dir)
    if args.keyword:
        state["primary_keyword"] = args.keyword.strip()
    if args.secondary:
        state["secondary_keywords"] = [k.strip() for k in args.secondary.split(",") if k.strip()]
    if args.lang:
        state["lang"] = args.lang
    if args.slug:
        state["slug"] = args.slug.strip()
    save_state(post_dir, state)
    print(
        json.dumps(
            {
                "status": "ok",
                "primary_keyword": state.get("primary_keyword"),
                "secondary_keywords": state.get("secondary_keywords"),
                "lang": state.get("lang"),
                "slug": state.get("slug"),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def cmd_record_check(args: argparse.Namespace) -> int:
    post_dir = Path(args.post_dir)
    state = load_state(post_dir)
    max_rounds = int(state.get("max_check_rounds", 3))
    if args.round > max_rounds:
        print(
            json.dumps(
                {
                    "status": "warning",
                    "message": f"Round {args.round} exceeds max_check_rounds ({max_rounds}). Stop retrying and push to human review.",
                },
                ensure_ascii=False,
            )
        )

    entry = {
        "round": args.round,
        "stage_type": args.stage_type,
        "article": args.article,
        "score": args.score,
        "lint_blockers": args.lint_blockers,
        "passed": args.passed,
        "summary": args.summary,
        "timestamp": dt.datetime.now().isoformat(timespec="seconds"),
    }
    state.setdefault("check_rounds", []).append(entry)
    state["latest_article"] = args.article
    if args.stage_type == "self":
        state["self_score"] = args.score
        state["stage"] = "panel_reviewing" if (args.passed or args.round >= max_rounds) else "self_checking"
        next_action = (
            "proceed_to_panel_review"
            if args.passed
            else ("max_self_rounds_reached_proceed_to_panel_review" if args.round >= max_rounds else "revise_and_recheck")
        )
    else:
        state["stage"] = "pending_human_review" if (args.passed or args.round >= max_rounds) else "self_checking"
        next_action = (
            "proceed_to_human_review"
            if args.passed
            else ("max_rounds_reached_proceed_to_human_review" if args.round >= max_rounds else "revise_and_recheck")
        )
    save_state(post_dir, state)
    print(
        json.dumps(
            {
                "status": "ok",
                "round": args.round,
                "max_rounds": max_rounds,
                "passed": args.passed,
                "next_action": next_action,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def cmd_add_feedback(args: argparse.Namespace) -> int:
    post_dir = Path(args.post_dir)
    state = load_state(post_dir)
    fb = {
        "index": len(state.get("human_feedback", [])) + 1,
        "decision": args.decision,
        "comment": args.comment,
        "timestamp": dt.datetime.now().isoformat(timespec="seconds"),
    }
    state.setdefault("human_feedback", []).append(fb)
    if args.decision == "revise":
        state["stage"] = "revising_from_human"
    elif args.decision == "reject":
        state["stage"] = "archived"
    elif args.decision == "approve":
        state["stage"] = "done"
    save_state(post_dir, state)
    print(json.dumps({"status": "ok", "stage": state["stage"], "feedback": fb}, ensure_ascii=False, indent=2))
    return 0


def cmd_approve(args: argparse.Namespace) -> int:
    post_dir = Path(args.post_dir)
    state = load_state(post_dir)
    state["final_file"] = args.final_file
    state["stage"] = "done"
    state.setdefault("human_feedback", []).append(
        {
            "index": len(state.get("human_feedback", [])) + 1,
            "decision": "approve",
            "comment": args.comment or "Approved by human reviewer.",
            "timestamp": dt.datetime.now().isoformat(timespec="seconds"),
        }
    )
    save_state(post_dir, state)
    print(json.dumps({"status": "ok", "stage": "done", "final_file": args.final_file}, ensure_ascii=False, indent=2))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Manage blog post workflow state.json")
    sub = parser.add_subparsers(dest="command", required=True)

    p_show = sub.add_parser("show")
    p_show.add_argument("--post-dir", required=True)
    p_show.set_defaults(func=cmd_show)

    p_tr = sub.add_parser("transition")
    p_tr.add_argument("--post-dir", required=True)
    p_tr.add_argument("--stage", required=True)
    p_tr.add_argument("--latest-article", default="")
    p_tr.add_argument("--v2-winner", default="")
    p_tr.set_defaults(func=cmd_transition)

    p_sm = sub.add_parser("set-meta")
    p_sm.add_argument("--post-dir", required=True)
    p_sm.add_argument("--keyword", default="")
    p_sm.add_argument("--secondary", default="")
    p_sm.add_argument("--lang", choices=["en", "zh"], default="")
    p_sm.add_argument("--slug", default="")
    p_sm.set_defaults(func=cmd_set_meta)

    p_rc = sub.add_parser("record-check")
    p_rc.add_argument("--post-dir", required=True)
    p_rc.add_argument("--round", type=int, required=True)
    p_rc.add_argument("--article", required=True)
    p_rc.add_argument("--score", type=float, required=True)
    p_rc.add_argument("--lint-blockers", type=int, required=True)
    p_rc.add_argument("--passed", type=parse_bool, required=True)
    p_rc.add_argument("--summary", required=True)
    p_rc.add_argument("--stage-type", choices=["self", "final"], default="self")
    p_rc.set_defaults(func=cmd_record_check)

    p_fb = sub.add_parser("add-feedback")
    p_fb.add_argument("--post-dir", required=True)
    p_fb.add_argument("--decision", choices=["approve", "revise", "reject"], required=True)
    p_fb.add_argument("--comment", default="")
    p_fb.set_defaults(func=cmd_add_feedback)

    p_ap = sub.add_parser("approve")
    p_ap.add_argument("--post-dir", required=True)
    p_ap.add_argument("--final-file", default="final.md")
    p_ap.add_argument("--comment", default="")
    p_ap.set_defaults(func=cmd_approve)

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
