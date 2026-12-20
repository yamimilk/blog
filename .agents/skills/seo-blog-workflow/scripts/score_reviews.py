#!/usr/bin/env python3
"""V2 Blind Cross-Review anonymizer and ballot tally aggregator."""

from __future__ import annotations

import argparse
import json
import random
import re
import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

AGENTS = ["a", "b", "c"]
ANON_IDS = ["Draft-1", "Draft-2", "Draft-3"]
SCORE_KEYS = ["seo_potential", "information_gain", "structure_clarity", "conversion_fit"]


def strip_author_markers(text: str) -> str:
    """Remove accidental top-line author metadata so drafts stay blind."""
    lines = text.splitlines()
    cleaned = [
        line
        for line in lines
        if not re.match(r"^\s*[-*]?\s*\*\*(?:Author|Assistant|Agent)\*\*:", line, flags=re.IGNORECASE)
    ]
    return "\n".join(cleaned) + "\n"


def cmd_anonymize(args: argparse.Namespace) -> int:
    cand_dir = Path(args.post_dir) / "v2_candidates"
    if not cand_dir.exists():
        raise FileNotFoundError(f"v2_candidates directory not found at {cand_dir}")

    missing = [f"draft_{ag}.md" for ag in AGENTS if not (cand_dir / f"draft_{ag}.md").exists()]
    if missing:
        raise FileNotFoundError(f"Missing candidate drafts: {', '.join(missing)}")

    rng = random.Random(args.seed) if args.seed is not None else random.Random()
    shuffled_agents = AGENTS.copy()
    rng.shuffle(shuffled_agents)

    anon_to_agent = dict(zip(ANON_IDS, shuffled_agents))
    agent_to_anon = {ag: anon for anon, ag in anon_to_agent.items()}

    for anon_id, ag in anon_to_agent.items():
        raw = (cand_dir / f"draft_{ag}.md").read_text(encoding="utf-8")
        (cand_dir / f"{anon_id}.md").write_text(strip_author_markers(raw), encoding="utf-8")

    # Each agent evaluates ONLY the 2 drafts that are NOT their own
    assignments = {
        ag: [aid for aid in ANON_IDS if anon_to_agent[aid] != ag]
        for ag in AGENTS
    }

    blind_map = {
        "anon_to_agent": anon_to_agent,
        "agent_to_anon": agent_to_anon,
        "assignments": assignments,
    }
    (cand_dir / "blind_map.json").write_text(
        json.dumps(blind_map, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    # Print ONLY assignments (do not leak mapping to stdout so main agent stays blind too!)
    print(
        json.dumps(
            {
                "status": "ok",
                "anonymized_files": [f"v2_candidates/{aid}.md" for aid in ANON_IDS],
                "assignments": assignments,
                "note": "Each reviewer must score ONLY their 2 assigned Draft-* files and write ballot_<a|b|c>.json.",
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def cmd_tally(args: argparse.Namespace) -> int:
    cand_dir = Path(args.post_dir) / "v2_candidates"
    blind_map_path = cand_dir / "blind_map.json"
    if not blind_map_path.exists():
        raise FileNotFoundError(f"blind_map.json not found in {cand_dir}. Run anonymize first.")

    blind_map = json.loads(blind_map_path.read_text(encoding="utf-8"))
    anon_to_agent: dict[str, str] = blind_map["anon_to_agent"]
    agent_to_anon: dict[str, str] = blind_map["agent_to_anon"]

    stats: dict[str, dict] = {
        ag: {
            "agent": ag,
            "draft_file": f"draft_{ag}.md",
            "anonymous_id": agent_to_anon[ag],
            "review_count": 0,
            "total_score_sum": 0.0,
            "dimension_sums": {k: 0.0 for k in SCORE_KEYS},
            "preferred_votes": 0,
            "strengths": [],
            "weaknesses": [],
            "borrowable_ideas": [],
            "reviews_received": [],
        }
        for ag in AGENTS
    }

    for reviewer in AGENTS:
        ballot_path = cand_dir / f"ballot_{reviewer}.json"
        if not ballot_path.exists():
            raise FileNotFoundError(f"Missing ballot file: {ballot_path}")
        ballot = json.loads(ballot_path.read_text(encoding="utf-8"))

        evals = ballot.get("evaluations", [])
        if len(evals) != 2:
            raise ValueError(f"ballot_{reviewer}.json must contain exactly 2 evaluations, found {len(evals)}.")

        seen_targets: set[str] = set()
        for ev in evals:
            anon_id = ev["anonymous_id"]
            if anon_id not in anon_to_agent:
                raise ValueError(f"Unknown anonymous_id '{anon_id}' in ballot_{reviewer}.json.")
            target_agent = anon_to_agent[anon_id]
            if target_agent == reviewer:
                raise ValueError(f"Self-scoring detected! Reviewer '{reviewer}' scored their own draft ({anon_id}).")
            if target_agent in seen_targets:
                raise ValueError(f"Duplicate evaluation for {anon_id} in ballot_{reviewer}.json.")
            seen_targets.add(target_agent)

            scores = ev["scores"]
            ev_total = 0.0
            for k in SCORE_KEYS:
                val = float(scores[k])
                if val < 0 or val > 25:
                    raise ValueError(f"Score '{k}' out of range [0,25] in ballot_{reviewer}.json: {val}")
                stats[target_agent]["dimension_sums"][k] += val
                ev_total += val

            stats[target_agent]["review_count"] += 1
            stats[target_agent]["total_score_sum"] += ev_total
            stats[target_agent]["strengths"].extend(ev.get("strengths", []))
            stats[target_agent]["weaknesses"].extend(ev.get("weaknesses", []))
            stats[target_agent]["borrowable_ideas"].extend(ev.get("borrowable_ideas", []))
            stats[target_agent]["reviews_received"].append(
                {
                    "reviewer": reviewer,
                    "scores": scores,
                    "total": ev_total,
                }
            )

        pref_anon = ballot.get("preferred_id", "")
        if pref_anon in anon_to_agent:
            pref_agent = anon_to_agent[pref_anon]
            if pref_agent == reviewer:
                raise ValueError(f"Self-voting detected! Reviewer '{reviewer}' preferred their own draft.")
            stats[pref_agent]["preferred_votes"] += 1

    ranking = []
    for ag in AGENTS:
        st = stats[ag]
        rc = max(1, st["review_count"])
        avg_total = round(st["total_score_sum"] / rc, 2)
        avg_dims = {k: round(v / rc, 2) for k, v in st["dimension_sums"].items()}
        ranking.append(
            {
                "agent": ag,
                "draft_file": st["draft_file"],
                "anonymous_id": st["anonymous_id"],
                "avg_score": avg_total,
                "avg_dimensions": avg_dims,
                "preferred_votes": st["preferred_votes"],
                "strengths": st["strengths"],
                "weaknesses": st["weaknesses"],
                "borrowable_ideas": st["borrowable_ideas"],
                "reviews_received": st["reviews_received"],
            }
        )

    # Sort: avg_score desc -> preferred_votes desc -> information_gain desc -> seo_potential desc
    ranking.sort(
        key=lambda x: (
            x["avg_score"],
            x["preferred_votes"],
            x["avg_dimensions"]["information_gain"],
            x["avg_dimensions"]["seo_potential"],
        ),
        reverse=True,
    )

    winner = ranking[0]
    output = {
        "winner": {
            "agent": winner["agent"],
            "draft_file": winner["draft_file"],
            "anonymous_id": winner["anonymous_id"],
            "avg_score": winner["avg_score"],
            "preferred_votes": winner["preferred_votes"],
        },
        "ranking": ranking,
    }
    (cand_dir / "peer_review.json").write_text(
        json.dumps(output, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    # Generate human-readable Markdown summary
    md_lines = [
        "# V2 Blind Cross-Review Summary",
        "",
        f"**Winner**: `v2_candidates/{winner['draft_file']}` (Assistant `{winner['agent'].upper()}`, blinded as `{winner['anonymous_id']}`) — Avg Score **{winner['avg_score']} / 100**, Preferred Votes: **{winner['preferred_votes']}**",
        "",
        "| Rank | Draft | Blind ID | Avg Score | Votes | SEO | Info Gain | Structure | Conversion |",
        "| :---: | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for idx, item in enumerate(ranking, start=1):
        d = item["avg_dimensions"]
        md_lines.append(
            f"| {idx} | `{item['draft_file']}` | {item['anonymous_id']} | **{item['avg_score']}** | {item['preferred_votes']} | "
            f"{d['seo_potential']} | {d['information_gain']} | {d['structure_clarity']} | {d['conversion_fit']} |"
        )

    md_lines.append("")
    md_lines.append("## Borrowable Highlights from Runner-Up Drafts")
    runner_ideas = []
    for item in ranking[1:]:
        for idea in item["borrowable_ideas"]:
            runner_ideas.append(f"- (From `{item['draft_file']}`) {idea}")
    md_lines.extend(runner_ideas or ["- None noted."])
    md_lines.append("")

    (cand_dir / "peer_review_summary.md").write_text("\n".join(md_lines), encoding="utf-8")
    print(json.dumps(output["winner"], ensure_ascii=False, indent=2))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="V2 anonymous cross-review helper")
    sub = parser.add_subparsers(dest="command", required=True)

    p_anon = sub.add_parser("anonymize")
    p_anon.add_argument("--post-dir", required=True)
    p_anon.add_argument("--seed", type=int, default=None, help="Optional RNG seed for reproducible tests")
    p_anon.set_defaults(func=cmd_anonymize)

    p_tally = sub.add_parser("tally")
    p_tally.add_argument("--post-dir", required=True)
    p_tally.set_defaults(func=cmd_tally)

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
