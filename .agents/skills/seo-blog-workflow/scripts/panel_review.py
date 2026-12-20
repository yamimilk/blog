#!/usr/bin/env python3
"""Multi-model cross-review orchestrator (Codex + DeepSeek) for seo-blog-workflow.

Workflow Gate B:
  After Gemini (main author) self-scores >= 80, invoke Codex and DeepSeek in parallel
  to independently evaluate and score the draft (0-100 each).
  Target: average score of both judges >= 85 (up to 3 rounds).

Standard library only.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_REPO_ROOT = SCRIPT_DIR.parents[3] if len(SCRIPT_DIR.parents) > 3 else Path.cwd()

DIM_KEYS = ["seo_intent", "eeat_info_gain", "readability_human", "conversion_cta"]


def now_iso() -> str:
    return dt.datetime.now().isoformat(timespec="seconds")


def load_judges_config(repo_root: Path, override_path: str = "") -> dict[str, Any]:
    cfg_path = Path(override_path) if override_path else repo_root / "config" / "judges.json"
    if not cfg_path.is_file():
        cfg_path = repo_root / "config" / "judges.example.json"
    if not cfg_path.is_file():
        raise FileNotFoundError(f"Judges config not found at {repo_root / 'config' / 'judges.json'}")
    return json.loads(cfg_path.read_text(encoding="utf-8"))


def resolve_codex_binary(configured: str | None = None) -> str:
    if configured and configured.strip() and configured.strip().lower() != "auto":
        p = Path(os.path.expanduser(os.path.expandvars(configured.strip())))
        if p.is_file():
            return str(p.resolve())
        found = shutil.which(configured.strip())
        if found:
            return found

    found = shutil.which("codex")
    if found:
        return found

    patterns = [
        "~/AppData/Local/OpenAI/Codex/bin/*/codex.exe",
        "~/AppData/Local/Microsoft/WindowsApps/codex.exe",
    ]
    matches: list[str] = []
    for pat in patterns:
        matches.extend(glob.glob(os.path.expanduser(pat)))
    matches = [m for m in matches if Path(m).is_file()]
    if matches:
        matches.sort()
        return str(Path(matches[-1]).resolve())
    return ""


def resolve_api_key(jcfg: dict[str, Any]) -> str:
    direct = str(jcfg.get("api_key") or "").strip()
    if direct:
        return direct
    env_name = str(jcfg.get("api_key_env") or "").strip()
    if env_name:
        return str(os.environ.get(env_name) or "").strip()
    return ""


def extract_json_object(raw: str) -> dict[str, Any]:
    text = (raw or "").strip()
    # Strip markdown fences if present
    text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.I)
    text = re.sub(r"\s*```$", "", text)
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except Exception:
        pass
    # Find the outermost balanced JSON object
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        parsed = json.loads(text[start : end + 1])
        if isinstance(parsed, dict):
            return parsed
    raise ValueError(f"Could not extract valid JSON object from judge output: {raw[:400]}")


def normalize_judge_result(judge_name: str, parsed: dict[str, Any]) -> dict[str, Any]:
    dims = parsed.get("dimensions") or {}
    norm_dims: dict[str, float] = {}
    dim_sum = 0.0
    has_all_dims = True
    for k in DIM_KEYS:
        if k in dims and dims[k] is not None:
            val = max(0.0, min(25.0, float(dims[k])))
            norm_dims[k] = round(val, 1)
            dim_sum += val
        else:
            has_all_dims = False
            norm_dims[k] = 0.0

    raw_score = parsed.get("score")
    if raw_score is not None:
        score = max(0.0, min(100.0, float(raw_score)))
    elif has_all_dims:
        score = dim_sum
    else:
        raise ValueError(f"Judge '{judge_name}' returned neither 'score' nor complete 'dimensions'.")

    # If dimensions are all provided and differ wildly from score, trust sum of dimensions
    if has_all_dims and abs(dim_sum - score) > 2.0:
        score = dim_sum

    issues = parsed.get("issues") or []
    if not isinstance(issues, list):
        issues = [str(issues)]
    strengths = parsed.get("strengths") or []
    if not isinstance(strengths, list):
        strengths = [str(strengths)]

    return {
        "judge": judge_name,
        "ok": True,
        "score": round(score, 1),
        "dimensions": norm_dims,
        "strengths": strengths,
        "issues": issues,
        "summary": str(parsed.get("summary") or "").strip(),
    }


def build_judge_prompt(
    judge_name: str,
    role: str,
    article_text: str,
    brief_text: str,
    lint_summary: str,
    prior_feedback: str,
) -> str:
    return (
        f"You are an independent, strict editorial judge ({judge_name}) reviewing an SEO blog post drafted by Gemini.\n"
        f"Your primary review focus: {role}\n\n"
        "Score the article honestly on a 0-100 scale (4 dimensions, 0-25 each):\n"
        "1. seo_intent (0-25): search intent match, H1/H2/H3 structure, keyword placement, meta title/description click appeal.\n"
        "2. eeat_info_gain (0-25): concrete depth, original frameworks/tables/examples, zero fabricated stats, E-E-A-T credibility.\n"
        "3. readability_human (0-25): crisp hook, scannable rhythm, natural human voice, zero AI clichés.\n"
        "4. conversion_cta (0-25): natural product/brand value integration, internal link hooks, frictionless CTA.\n\n"
        "Be strict and constructive—do NOT inflate scores. Give concrete, actionable revision edits citing specific sections.\n"
        "Output ONLY a single valid JSON object (no markdown fences, no extra text) matching this exact schema:\n"
        "{\n"
        '  "score": 84,\n'
        '  "dimensions": {"seo_intent": 22, "eeat_info_gain": 21, "readability_human": 21, "conversion_cta": 20},\n'
        '  "strengths": ["specific strength 1", "specific strength 2"],\n'
        '  "issues": [\n'
        '    {"severity": "high|medium|low", "location": "section or heading", "problem": "what is weak", "fix": "exact actionable edit"}\n'
        "  ],\n"
        '  "summary": "1-2 sentence overall verdict in the same language as the article (or Chinese)."\n'
        "}\n\n"
        f"=== TOPIC BRIEF ===\n{brief_text[:2000]}\n\n"
        f"=== DETERMINISTIC SEO LINT ===\n{lint_summary}\n\n"
        + (f"=== PREVIOUS PANEL FEEDBACK (check if fixed) ===\n{prior_feedback[:2000]}\n\n" if prior_feedback else "")
        + f"=== ARTICLE DRAFT TO EVALUATE ===\n{article_text}\n"
    )


def run_codex_judge(
    judge_name: str,
    jcfg: dict[str, Any],
    prompt: str,
    repo_root: Path,
) -> dict[str, Any]:
    binary = resolve_codex_binary(jcfg.get("binary"))
    if not binary:
        return {
            "judge": judge_name,
            "ok": False,
            "error": "codex executable not found; install Codex or set config/judges.json judges.codex.binary",
        }

    timeout = float(jcfg.get("timeout_sec", 240))
    model = str(jcfg.get("model") or "").strip()

    with tempfile.NamedTemporaryFile(prefix="codex_judge_", suffix=".txt", delete=False) as tf:
        out_path = Path(tf.name)

    cmd = [
        binary,
        "exec",
        "--sandbox",
        "read-only",
        "--skip-git-repo-check",
        "--ephemeral",
        "-C",
        str(repo_root),
        "-o",
        str(out_path),
    ]
    if model:
        cmd.extend(["-m", model])
    cmd.append("-")

    try:
        proc = subprocess.run(
            cmd,
            input=prompt,
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        raw_last = out_path.read_text(encoding="utf-8", errors="replace").strip() if out_path.exists() else ""
        if proc.returncode != 0 and not raw_last:
            return {
                "judge": judge_name,
                "ok": False,
                "error": f"codex exec failed (exit={proc.returncode}): {(proc.stderr or proc.stdout or '')[:500]}",
            }
        parsed = extract_json_object(raw_last or proc.stdout)
        return normalize_judge_result(judge_name, parsed)
    except Exception as exc:  # noqa: BLE001
        return {"judge": judge_name, "ok": False, "error": f"codex judge exception: {exc}"}
    finally:
        out_path.unlink(missing_ok=True)


def run_openai_compatible_judge(
    judge_name: str,
    jcfg: dict[str, Any],
    prompt: str,
) -> dict[str, Any]:
    api_key = resolve_api_key(jcfg)
    if not api_key:
        env_name = jcfg.get("api_key_env") or "DEEPSEEK_API_KEY"
        return {
            "judge": judge_name,
            "ok": False,
            "unconfigured": True,
            "error": f"{judge_name} API key missing; set {env_name} or config/judges.json -> judges.{judge_name}.api_key",
        }

    base_url = str(jcfg.get("base_url") or "https://api.deepseek.com/v1").rstrip("/")
    url = base_url if base_url.endswith("/chat/completions") else f"{base_url}/chat/completions"
    model = str(jcfg.get("model") or "deepseek-chat").strip()
    timeout = float(jcfg.get("timeout_sec", 120))

    body: dict[str, Any] = {
        "model": model,
        "messages": [
            {
                "role": "system",
                "content": "You are a strict SEO blog editorial judge. Output ONLY valid JSON without markdown fences.",
            },
            {"role": "user", "content": prompt},
        ],
        "temperature": 0.2,
    }
    if "reasoner" not in model.lower():
        body["response_format"] = {"type": "json_object"}

    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            resp_json = json.loads(resp.read().decode("utf-8", errors="replace"))
        content = (((resp_json.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
        if not content:
            return {"judge": judge_name, "ok": False, "error": f"{judge_name} returned empty content"}
        parsed = extract_json_object(content)
        return normalize_judge_result(judge_name, parsed)
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", errors="replace")[:400]
        except Exception:
            pass
        return {"judge": judge_name, "ok": False, "error": f"{judge_name} HTTP {exc.code}: {detail}"}
    except Exception as exc:  # noqa: BLE001
        return {"judge": judge_name, "ok": False, "error": f"{judge_name} request error: {exc}"}


def run_cli_judge(
    judge_name: str,
    jcfg: dict[str, Any],
    prompt: str,
    repo_root: Path,
) -> dict[str, Any]:
    command = jcfg.get("command") or ""
    if not command:
        return {"judge": judge_name, "ok": False, "error": f"{judge_name} cli command is empty"}
    timeout = float(jcfg.get("timeout_sec", 180))
    shell = bool(jcfg.get("shell", isinstance(command, str)))
    try:
        proc = subprocess.run(
            command,
            input=prompt,
            shell=shell,
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        if proc.returncode != 0 and not proc.stdout.strip():
            return {"judge": judge_name, "ok": False, "error": f"{judge_name} exited {proc.returncode}: {proc.stderr[:400]}"}
        parsed = extract_json_object(proc.stdout)
        return normalize_judge_result(judge_name, parsed)
    except Exception as exc:  # noqa: BLE001
        return {"judge": judge_name, "ok": False, "error": f"{judge_name} cli error: {exc}"}


def check_judges_readiness(cfg: dict[str, Any]) -> dict[str, Any]:
    results: dict[str, Any] = {}
    all_ok = True
    for name, jcfg in (cfg.get("judges") or {}).items():
        if not jcfg.get("enabled", True):
            results[name] = {"enabled": False, "ok": True, "detail": "disabled"}
            continue
        jtype = str(jcfg.get("type") or "").lower()
        if jtype == "codex_cli":
            b = resolve_codex_binary(jcfg.get("binary"))
            ok = bool(b)
            results[name] = {"enabled": True, "ok": ok, "detail": b or "codex binary not found"}
        elif jtype == "openai_compatible":
            key = resolve_api_key(jcfg)
            ok = bool(key)
            env_name = jcfg.get("api_key_env") or "DEEPSEEK_API_KEY"
            results[name] = {
                "enabled": True,
                "ok": ok,
                "detail": f"{jcfg.get('base_url')} model={jcfg.get('model')} (key configured)"
                if ok
                else f"missing API key (set {env_name} or config/judges.json -> judges.{name}.api_key)",
            }
        else:
            ok = bool(jcfg.get("command"))
            results[name] = {"enabled": True, "ok": ok, "detail": str(jcfg.get("command") or "empty command")}
        if not ok:
            all_ok = False
    return {"ok": all_ok, "judges": results}


def append_review_log(post_dir: Path, round_num: int, article_name: str, summary_data: dict[str, Any]) -> None:
    log_path = post_dir / "review_log.md"
    lines = [
        f"\n## Multi-Model Panel Review Round {round_num} (`{article_name}`)",
        f"- **Timestamp**: {now_iso()}",
        f"- **Panel Average Score**: **{summary_data.get('avg_score')} / 100** (Threshold: ≥ {summary_data.get('threshold')})",
        f"- **Verdict**: **{'PASS' if summary_data.get('passed') else 'REVISE'}**",
        "",
        "| Judge | Score (/100) | SEO/Intent | E-E-A-T | Readability | CTA | Summary |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :--- |",
    ]
    for name, res in (summary_data.get("judges") or {}).items():
        if res.get("ok"):
            d = res.get("dimensions") or {}
            lines.append(
                f"| **{name}** | **{res['score']}** | {d.get('seo_intent','-')} | {d.get('eeat_info_gain','-')} | "
                f"{d.get('readability_human','-')} | {d.get('conversion_cta','-')} | {res.get('summary','')} |"
            )
        else:
            lines.append(f"| **{name}** | ERROR | - | - | - | - | {res.get('error','')} |")

    lines.append("")
    lines.append("### Actionable Revision Feedback from Judges")
    for name, res in (summary_data.get("judges") or {}).items():
        if not res.get("ok"):
            continue
        lines.append(f"#### {name} ({res['score']}/100)")
        for issue in res.get("issues") or []:
            if isinstance(issue, dict):
                lines.append(
                    f"- [{issue.get('severity', 'medium')}] **{issue.get('location', 'General')}**: "
                    f"{issue.get('problem', '')} → **Fix**: {issue.get('fix', '')}"
                )
            else:
                lines.append(f"- {issue}")
    lines.append("")
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write("\n".join(lines))


def update_state_with_panel(post_dir: Path, round_num: int, article_name: str, summary_data: dict[str, Any]) -> None:
    state_path = post_dir / "state.json"
    if not state_path.exists():
        return
    state = json.loads(state_path.read_text(encoding="utf-8"))
    judges = summary_data.get("judges") or {}
    entry = {
        "round": round_num,
        "article": article_name,
        "scores": {k: v.get("score") for k, v in judges.items() if v.get("ok")},
        "avg_score": summary_data.get("avg_score"),
        "lint_blockers": summary_data.get("lint_blockers", 0),
        "passed": summary_data.get("passed", False),
        "timestamp": now_iso(),
    }
    state.setdefault("panel_rounds", []).append(entry)
    state["latest_article"] = article_name
    state["panel_avg_score"] = summary_data.get("avg_score")
    state["panel_scores"] = entry["scores"]
    max_rounds = int(summary_data.get("max_rounds", 3))
    if summary_data.get("passed") or (summary_data.get("all_ok") and round_num >= max_rounds):
        state["stage"] = "pending_human_review"
    else:
        state["stage"] = "panel_reviewing"
    state["updated_at"] = now_iso()
    state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="Run Codex + DeepSeek cross-review panel on a blog draft.")
    parser.add_argument("--check", action="store_true", help="Only check whether Codex & DeepSeek judges are configured")
    parser.add_argument("--post-dir", default="", help="Post directory (e.g., posts/2026-12-19-...)")
    parser.add_argument("--article", default="", help="Article filename or path to review")
    parser.add_argument("--round", type=int, default=1, help="Panel review round number (1-3)")
    parser.add_argument("--lint-json", default="", help="Optional seo_lint.py JSON output path")
    parser.add_argument("--config", default="", help="Optional path to judges.json")
    parser.add_argument("--repo-root", default="", help="Repo root (default: auto-detect)")
    args = parser.parse_args()

    repo_root = Path(args.repo_root).resolve() if args.repo_root else DEFAULT_REPO_ROOT
    cfg = load_judges_config(repo_root, args.config)

    if args.check:
        status = check_judges_readiness(cfg)
        print(json.dumps(status, ensure_ascii=False, indent=2))
        return 0 if status["ok"] else 1

    if not args.post_dir or not args.article:
        parser.error("--post-dir and --article are required unless --check is set")

    post_dir = Path(args.post_dir)
    if not post_dir.is_absolute():
        post_dir = (repo_root / post_dir).resolve()
    article_path = Path(args.article)
    if not article_path.is_absolute():
        article_path = post_dir / args.article if (post_dir / args.article).is_file() else (repo_root / args.article).resolve()
    if not article_path.is_file():
        raise FileNotFoundError(f"Article not found: {article_path}")

    article_text = article_path.read_text(encoding="utf-8")
    brief_path = post_dir / "brief.md"
    brief_text = brief_path.read_text(encoding="utf-8") if brief_path.is_file() else ""

    lint_blockers = 0
    lint_summary = "(not supplied)"
    if args.lint_json:
        lp = Path(args.lint_json)
        if not lp.is_absolute():
            lp = post_dir / args.lint_json if (post_dir / args.lint_json).is_file() else (repo_root / args.lint_json)
        if lp.is_file():
            ldata = json.loads(lp.read_text(encoding="utf-8"))
            lint_blockers = int(ldata.get("blockers_count", 0))
            lint_summary = json.dumps(
                {
                    "blockers": ldata.get("blockers", []),
                    "warnings": ldata.get("warnings", []),
                    "metrics": ldata.get("metrics", {}),
                },
                ensure_ascii=False,
            )

    prior_feedback = ""
    if args.round > 1:
        prev_file = post_dir / f"panel_review_r{args.round - 1}.json"
        if prev_file.is_file():
            prior_feedback = prev_file.read_text(encoding="utf-8")

    enabled_judges = {
        name: jcfg for name, jcfg in (cfg.get("judges") or {}).items() if jcfg.get("enabled", True)
    }
    if not enabled_judges:
        raise RuntimeError("No enabled judges configured in config/judges.json")

    def invoke_one(name: str, jcfg: dict[str, Any]) -> dict[str, Any]:
        prompt = build_judge_prompt(
            name,
            str(jcfg.get("role") or "SEO & Editorial Quality Judge"),
            article_text,
            brief_text,
            lint_summary,
            prior_feedback,
        )
        jtype = str(jcfg.get("type") or "").lower()
        if jtype == "codex_cli":
            return run_codex_judge(name, jcfg, prompt, repo_root)
        if jtype == "openai_compatible":
            return run_openai_compatible_judge(name, jcfg, prompt)
        return run_cli_judge(name, jcfg, prompt, repo_root)

    judge_results: dict[str, dict[str, Any]] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(enabled_judges)) as pool:
        futs = {pool.submit(invoke_one, name, jcfg): name for name, jcfg in enabled_judges.items()}
        for fut in concurrent.futures.as_completed(futs):
            name = futs[fut]
            try:
                judge_results[name] = fut.result()
            except Exception as exc:  # noqa: BLE001
                judge_results[name] = {"judge": name, "ok": False, "error": str(exc)}

    ok_scores = [float(r["score"]) for r in judge_results.values() if r.get("ok")]
    all_ok = len(ok_scores) == len(enabled_judges) and len(ok_scores) > 0
    avg_score = round(sum(ok_scores) / len(ok_scores), 2) if ok_scores else 0.0
    threshold = float(cfg.get("panel_avg_threshold", 85))
    max_rounds = int(cfg.get("max_panel_rounds", 3))
    passed = all_ok and (lint_blockers == 0) and (avg_score >= threshold)

    if not all_ok:
        next_action = "judge_error"
    elif passed:
        next_action = "proceed_to_human_review"
    elif args.round >= max_rounds:
        next_action = "max_panel_rounds_reached_proceed_to_human_review"
    else:
        next_action = "revise_and_repanel"

    summary_data = {
        "round": args.round,
        "max_rounds": max_rounds,
        "article": article_path.name,
        "threshold": threshold,
        "lint_blockers": lint_blockers,
        "all_ok": all_ok,
        "avg_score": avg_score,
        "passed": passed,
        "next_action": next_action,
        "judges": judge_results,
        "timestamp": now_iso(),
    }

    out_json = post_dir / f"panel_review_r{args.round}.json"
    out_json.write_text(json.dumps(summary_data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    append_review_log(post_dir, args.round, article_path.name, summary_data)
    if all_ok:
        update_state_with_panel(post_dir, args.round, article_path.name, summary_data)

    print(json.dumps(summary_data, ensure_ascii=False, indent=2))
    return 0 if all_ok else 2


if __name__ == "__main__":
    raise SystemExit(main())
