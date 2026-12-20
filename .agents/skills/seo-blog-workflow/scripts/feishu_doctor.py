#!/usr/bin/env python3
"""Environment self-check for the Feishu blog bridge.

Usage:
  python .agents/skills/seo-blog-workflow/scripts/feishu_doctor.py
  python .agents/skills/seo-blog-workflow/scripts/feishu_doctor.py --test-send
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from feishu_bridge import load_config  # noqa: E402
from feishu_client import (  # noqa: E402
    auth_status,
    get_repo_root,
    resolve_lark_cli,
    send_markdown,
)
from panel_review import check_judges_readiness, load_judges_config  # noqa: E402


def check_harness_command(config: dict, repo_root: Path) -> tuple[bool, str]:
    harness = config.get("harness") or {}
    h_type = str(harness.get("type") or "cli").strip().lower()
    if h_type == "antigravity_ls":
        addr = (harness.get("ls_address") or os.environ.get("ANTIGRAVITY_LS_ADDRESS") or "").strip()
        token = (harness.get("csrf_token") or os.environ.get("ANTIGRAVITY_CSRF_TOKEN") or "").strip()
        if not addr or not token:
            return (
                False,
                "antigravity_ls requires ANTIGRAVITY_LS_ADDRESS & ANTIGRAVITY_CSRF_TOKEN (run bridge from Antigravity)",
            )
        return True, f"antigravity_ls ({addr}, model={harness.get('model', 'pro')})"

    command = harness.get("command") or ""
    shell = bool(harness.get("shell", isinstance(command, str)))
    if isinstance(command, list):
        first = str(command[0]) if command else ""
    else:
        parts = shlex.split(str(command), posix=False) if shell else shlex.split(str(command))
        first = parts[0] if parts else ""
    first = first.strip('"').strip("'")
    cwd = harness.get("cwd") or str(repo_root)

    if not first:
        return False, "harness.command is empty"
    path_obj = Path(first)
    found = str(path_obj) if path_obj.is_file() else (shutil.which(first) or "")
    if not found:
        return False, f"harness executable not found: {first}"
    if not Path(cwd).is_dir():
        return False, f"harness cwd does not exist: {cwd}"

    # Check auth hint for gemini CLI
    h_env = harness.get("env") or {}
    if Path(first).stem.lower() == "gemini":
        has_key = bool((h_env.get("GEMINI_API_KEY") or os.environ.get("GEMINI_API_KEY") or "").strip())
        has_gcp = bool(
            (h_env.get("GOOGLE_CLOUD_PROJECT") or os.environ.get("GOOGLE_CLOUD_PROJECT") or "").strip()
            or (h_env.get("GOOGLE_CLOUD_PROJECT_ID") or os.environ.get("GOOGLE_CLOUD_PROJECT_ID") or "").strip()
        )
        if not (has_key or has_gcp):
            return (
                False,
                f"{found} found, but GEMINI_API_KEY / GOOGLE_CLOUD_PROJECT is not set "
                "(personal Gemini Code Assist login is deprecated on gemini-cli; set harness.env.GEMINI_API_KEY or switch to type='antigravity_ls')",
            )
    return True, f"{found} (cwd={cwd}, name={harness.get('name', 'harness')})"


def main() -> int:
    parser = argparse.ArgumentParser(description="Feishu bridge environment doctor")
    parser.add_argument("--config", default="", help="Path to config/feishu.json")
    parser.add_argument("--repo-root", default="")
    parser.add_argument("--test-send", action="store_true", help="Send a test markdown message to the first allowed chat")
    args = parser.parse_args()

    repo_root = get_repo_root(args.repo_root or None)
    config_path = Path(args.config) if args.config else repo_root / "config" / "feishu.json"

    checks: list[dict] = []

    def add(name: str, ok: bool, detail: str = "") -> None:
        checks.append({"check": name, "ok": ok, "detail": detail})

    add("python_version", sys.version_info >= (3, 9), sys.version.split()[0])
    add("repo_root", (repo_root / "posts").is_dir(), str(repo_root))
    add("config_file", config_path.is_file(), str(config_path))

    config: dict = {}
    if config_path.is_file():
        try:
            config = load_config(config_path)
        except Exception as exc:  # noqa: BLE001
            add("config_parse", False, str(exc))

    lark_bin = ""
    try:
        lark_bin = resolve_lark_cli(config.get("lark_cli"))
        add("lark_cli", True, lark_bin)
    except Exception as exc:  # noqa: BLE001
        add("lark_cli", False, str(exc))

    auth_detail = ""
    bot_ready = False
    if lark_bin:
        try:
            auth = auth_status(lark_bin)
            identities = auth.get("identities") if isinstance(auth.get("identities"), dict) else {}
            bot = identities.get("bot") or auth.get("bot") or {}
            user = identities.get("user") or auth.get("user") or {}
            bot_ready = bool(bot.get("available"))
            user_ready = bool(user.get("available"))
            auth_detail = f"bot={bot_ready}, user={user_ready} (user optional)"
            add("lark_auth_bot", bot_ready, auth_detail)
        except Exception as exc:  # noqa: BLE001
            add("lark_auth_bot", False, str(exc))
    else:
        add("lark_auth_bot", False, "lark-cli unavailable")

    allow_all = bool(config.get("allow_all"))
    senders = config.get("allowed_senders") or []
    chats = config.get("allowed_chats") or []
    add(
        "whitelist",
        bool(allow_all or senders or chats),
        f"allow_all={allow_all}, senders={len(senders)}, chats={len(chats)}",
    )

    harness_ok, harness_detail = check_harness_command(config, repo_root)
    add("harness", harness_ok, harness_detail)

    skill_scripts = [
        "init_post.py",
        "state_tool.py",
        "seo_lint.py",
        "score_reviews.py",
        "panel_review.py",
        "feishu_client.py",
        "feishu_bridge.py",
        "nlu_router.py",
    ]
    missing = [s for s in skill_scripts if not (SCRIPT_DIR / s).is_file()]
    add("skill_scripts", not missing, "all present" if not missing else f"missing: {missing}")

    try:
        jcfg = load_judges_config(repo_root)
        jstatus = check_judges_readiness(jcfg)
        for jname, jinfo in (jstatus.get("judges") or {}).items():
            add(f"judge_{jname}", bool(jinfo.get("ok")), str(jinfo.get("detail") or ""))
    except Exception as exc:  # noqa: BLE001
        add("judges_config", False, str(exc))

    if args.test_send and lark_bin and chats:
        try:
            send_markdown(
                lark_bin,
                chats[0],
                "**SEO 博客机器人连接测试成功**\nfeishu_doctor.py 已成功通过 bot 发送此消息。",
                cwd=repo_root,
            )
            add("test_send", True, f"sent to {chats[0]}")
        except Exception as exc:  # noqa: BLE001
            add("test_send", False, str(exc))

    for item in checks:
        flag = "PASS" if item["ok"] else "FAIL"
        print(f"[{flag}] {item['check']}: {item['detail']}")

    # test_send is optional for overall status
    core_ok = all(c["ok"] for c in checks if c["check"] != "test_send")
    print("\n" + json.dumps({"ok": core_ok, "repo_root": str(repo_root), "config": str(config_path)}, ensure_ascii=False))
    return 0 if core_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
