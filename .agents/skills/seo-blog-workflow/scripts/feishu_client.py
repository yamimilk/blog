#!/usr/bin/env python3
"""Thin wrapper around lark-cli for the SEO blog workflow Feishu bridge.

Standard library only. All calls use `--as bot`.
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

SCRIPT_DIR = Path(__file__).resolve().parent
# .../.agents/skills/seo-blog-workflow/scripts -> repo root (D:\blog)
DEFAULT_REPO_ROOT = SCRIPT_DIR.parents[3] if len(SCRIPT_DIR.parents) > 3 else Path.cwd()


def get_repo_root(override: str | None = None) -> Path:
    if override:
        return Path(override).resolve()
    env = os.environ.get("BLOG_REPO_ROOT", "").strip()
    if env:
        return Path(env).resolve()
    return DEFAULT_REPO_ROOT


def _expand(path: str) -> str:
    return os.path.expanduser(os.path.expandvars(path))


def resolve_lark_cli(configured: str | None = None) -> str:
    """Locate lark-cli executable.

    Priority: LARK_CLI_BIN env > config value > PATH > bundled Trae lark plugin.
    """
    candidates: list[str] = []
    env_bin = os.environ.get("LARK_CLI_BIN", "").strip()
    if env_bin:
        candidates.append(env_bin)
    if configured and configured.strip() and configured.strip().lower() != "auto":
        candidates.append(configured.strip())

    for candidate in candidates:
        expanded = _expand(candidate)
        if Path(expanded).is_file():
            return str(Path(expanded).resolve())
        found = shutil.which(expanded)
        if found:
            return found

    found = shutil.which("lark-cli")
    if found:
        return found

    patterns = [
        "~/.trae-cn/plugins/trae-remote-official/lark/*/bin/lark-cli*",
        "~/.trae/plugins/trae-remote-official/lark/*/bin/lark-cli*",
        "~/.trae-cn/plugins/trae-remote-official/lark/*/bin/lark-cli.exe",
    ]
    matches: list[str] = []
    for pattern in patterns:
        matches.extend(glob.glob(_expand(pattern)))
    matches = [m for m in matches if Path(m).is_file()]
    if matches:
        matches.sort()
        return str(Path(matches[-1]).resolve())

    raise FileNotFoundError(
        "lark-cli not found. Install lark-cli, add it to PATH, or set LARK_CLI_BIN / config lark_cli."
    )


def run_lark(
    lark_bin: str,
    args: list[str],
    *,
    input_text: str | None = None,
    cwd: Path | str | None = None,
    timeout: int = 60,
) -> tuple[int, dict | None, str, str]:
    cmd = [lark_bin, *args]
    proc = subprocess.run(
        cmd,
        input=input_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=str(cwd) if cwd else None,
        timeout=timeout,
    )
    stdout = (proc.stdout or "").strip()
    stderr = (proc.stderr or "").strip()
    payload: dict | None = None
    if stdout:
        try:
            parsed = json.loads(stdout)
            if isinstance(parsed, dict):
                payload = parsed
        except json.JSONDecodeError:
            payload = None
    return proc.returncode, payload, stdout, stderr


def _ensure_ok(action: str, rc: int, payload: dict | None, stdout: str, stderr: str) -> dict:
    ok = rc == 0 and (payload is None or payload.get("ok") is not False)
    if not ok:
        raise RuntimeError(
            f"lark-cli {action} failed (exit={rc}): stdout={stdout[:800]} stderr={stderr[:800]}"
        )
    return payload or {}


def auth_status(lark_bin: str) -> dict:
    rc, payload, stdout, stderr = run_lark(lark_bin, ["auth", "status", "--json"])
    if payload is None:
        raise RuntimeError(f"auth status failed: rc={rc} stdout={stdout[:500]} stderr={stderr[:500]}")
    return payload


def send_markdown(lark_bin: str, chat_id: str, markdown: str, *, cwd: Path | str | None = None) -> dict:
    rc, payload, stdout, stderr = run_lark(
        lark_bin,
        ["im", "+messages-send", "--as", "bot", "--chat-id", chat_id, "--markdown", "-"],
        input_text=markdown,
        cwd=cwd,
    )
    return _ensure_ok("send_markdown", rc, payload, stdout, stderr)


def reply_markdown(
    lark_bin: str,
    message_id: str,
    markdown: str,
    *,
    cwd: Path | str | None = None,
    reply_in_thread: bool = False,
) -> dict:
    args = [
        "im",
        "+messages-reply",
        "--as",
        "bot",
        "--message-id",
        message_id,
        "--markdown",
        "-",
    ]
    if reply_in_thread:
        args.append("--reply-in-thread")
    rc, payload, stdout, stderr = run_lark(lark_bin, args, input_text=markdown, cwd=cwd)
    return _ensure_ok("reply_markdown", rc, payload, stdout, stderr)


def send_file(lark_bin: str, chat_id: str, rel_path: str, *, repo_root: Path) -> dict:
    rc, payload, stdout, stderr = run_lark(
        lark_bin,
        ["im", "+messages-send", "--as", "bot", "--chat-id", chat_id, "--file", rel_path],
        cwd=repo_root,
        timeout=120,
    )
    return _ensure_ok("send_file", rc, payload, stdout, stderr)


def reply_file(lark_bin: str, message_id: str, rel_path: str, *, repo_root: Path) -> dict:
    rc, payload, stdout, stderr = run_lark(
        lark_bin,
        ["im", "+messages-reply", "--as", "bot", "--message-id", message_id, "--file", rel_path],
        cwd=repo_root,
        timeout=120,
    )
    return _ensure_ok("reply_file", rc, payload, stdout, stderr)


def _extract_doc_info(payload: dict | None, stdout: str) -> tuple[str, str]:
    """Extract (doc_url, doc_token) from lark-cli docs +create JSON output."""
    url = ""
    token = ""

    def walk(obj) -> None:
        nonlocal url, token
        if isinstance(obj, dict):
            for k, v in obj.items():
                lk = str(k).lower()
                if isinstance(v, str):
                    if not url and ("url" in lk) and v.startswith("http"):
                        url = v
                    if not token and lk in {"document_id", "doc_token", "token", "obj_token"} and v:
                        token = v
                else:
                    walk(v)
        elif isinstance(obj, list):
            for item in obj:
                walk(item)

    if isinstance(payload, dict):
        walk(payload)
    if not url:
        import re as _re

        m = _re.search(r"https://[^\s\"']+/docx/([A-Za-z0-9_-]+)", stdout or "")
        if m:
            url = m.group(0)
            token = token or m.group(1)
    return url, token


def create_doc_markdown(
    lark_bin: str,
    title: str,
    markdown_content: str,
    *,
    cwd: Path | str | None = None,
    parent_token: str = "",
) -> dict:
    """Create a Feishu Cloud Doc (docx) from Markdown content."""
    args = [
        "docs",
        "+create",
        "--as",
        "bot",
        "--doc-format",
        "markdown",
        "--title",
        title,
        "--content",
        "-",
    ]
    if parent_token:
        args.extend(["--parent-token", parent_token])
    rc, payload, stdout, stderr = run_lark(
        lark_bin,
        args,
        input_text=markdown_content,
        cwd=cwd,
        timeout=120,
    )
    data = _ensure_ok("docs +create", rc, payload, stdout, stderr)
    doc_url, doc_token = _extract_doc_info(data, stdout)
    return {
        "ok": True,
        "doc_url": doc_url,
        "doc_token": doc_token,
        "raw": data,
    }


def grant_doc_edit_permission(
    lark_bin: str,
    token_or_url: str,
    member_id: str,
    *,
    member_type: str = "openid",
    doc_type: str = "docx",
    cwd: Path | str | None = None,
) -> dict:
    """Grant edit (or full_access) permission on a Feishu Cloud Doc to a collaborator."""
    last_err: Exception | None = None
    for perm in ("full_access", "edit"):
        args = [
            "drive",
            "+member-add",
            "--as",
            "bot",
            "--token",
            token_or_url,
            "--member-type",
            member_type,
            "--member-id",
            member_id,
            "--perm",
            perm,
            "--yes",
        ]
        if not token_or_url.startswith("http"):
            args.extend(["--type", doc_type])
        rc, payload, stdout, stderr = run_lark(lark_bin, args, cwd=cwd, timeout=60)
        try:
            res = _ensure_ok(f"drive +member-add({perm})", rc, payload, stdout, stderr)
            return {"ok": True, "perm": perm, "raw": res}
        except Exception as exc:  # noqa: BLE001
            last_err = exc
    raise RuntimeError(f"grant_doc_edit_permission failed: {last_err}")


def fetch_doc_markdown(
    lark_bin: str,
    token_or_url: str,
    *,
    cwd: Path | str | None = None,
) -> str:
    """Fetch current Markdown content of a Feishu Cloud Doc (to sync user's online edits)."""
    rc, payload, stdout, stderr = run_lark(
        lark_bin,
        ["docs", "+fetch", "--as", "bot", "--doc", token_or_url],
        cwd=cwd,
        timeout=90,
    )
    if rc != 0:
        raise RuntimeError(f"docs +fetch failed (exit={rc}): {stderr[:400] or stdout[:400]}")
    if isinstance(payload, dict):
        if payload.get("ok") is False:
            raise RuntimeError(f"docs +fetch error: {json.dumps(payload, ensure_ascii=False)[:400]}")
        for key in ("markdown", "content", "text"):
            val = payload.get(key)
            if isinstance(val, str) and val.strip():
                return val
        data = payload.get("data")
        if isinstance(data, dict):
            for key in ("markdown", "content", "text"):
                val = data.get(key)
                if isinstance(val, str) and val.strip():
                    return val
    return stdout


def main() -> int:
    parser = argparse.ArgumentParser(description="Feishu client helper for seo-blog-workflow")
    parser.add_argument("--lark-cli", default="auto", help="lark-cli executable path or 'auto'")
    parser.add_argument("--repo-root", default="", help="Repo root containing posts/ (default: D:\\blog)")
    sub = parser.add_subparsers(dest="command", required=True)

    p_auth = sub.add_parser("test-auth", help="Print lark-cli auth status")
    p_auth.set_defaults(func=lambda _a, lark, root: print(json.dumps(auth_status(lark), ensure_ascii=False, indent=2)) or 0)

    p_send = sub.add_parser("send", help="Send markdown to a chat")
    p_send.add_argument("--chat-id", required=True)
    p_send.add_argument("--markdown", required=True)
    p_send.set_defaults(
        func=lambda a, lark, root: print(
            json.dumps(send_markdown(lark, a.chat_id, a.markdown, cwd=root), ensure_ascii=False, indent=2)
        )
        or 0
    )

    p_reply = sub.add_parser("reply", help="Reply markdown to a message")
    p_reply.add_argument("--message-id", required=True)
    p_reply.add_argument("--markdown", required=True)
    p_reply.set_defaults(
        func=lambda a, lark, root: print(
            json.dumps(reply_markdown(lark, a.message_id, a.markdown, cwd=root), ensure_ascii=False, indent=2)
        )
        or 0
    )

    p_send_file = sub.add_parser("send-file", help="Send a repo-relative file to a chat")
    p_send_file.add_argument("--chat-id", required=True)
    p_send_file.add_argument("--file", required=True, help="Path relative to repo root")
    p_send_file.set_defaults(
        func=lambda a, lark, root: print(
            json.dumps(send_file(lark, a.chat_id, a.file, repo_root=root), ensure_ascii=False, indent=2)
        )
        or 0
    )

    p_reply_file = sub.add_parser("reply-file", help="Reply a repo-relative file to a message")
    p_reply_file.add_argument("--message-id", required=True)
    p_reply_file.add_argument("--file", required=True, help="Path relative to repo root")
    p_reply_file.set_defaults(
        func=lambda a, lark, root: print(
            json.dumps(reply_file(lark, a.message_id, a.file, repo_root=root), ensure_ascii=False, indent=2)
        )
        or 0
    )

    args = parser.parse_args()
    repo_root = get_repo_root(args.repo_root or None)
    lark_bin = resolve_lark_cli(args.lark_cli)
    try:
        return int(args.func(args, lark_bin, repo_root))
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
