#!/usr/bin/env python3
"""Feishu bot bridge for the SEO blog workflow.

Flow:
  Feishu message (lark-cli event consume) -> parse text command
    -> create/resume post workspace (init_post.py / state_tool.py)
    -> invoke configured harness (default: `trae chat -r -`) with a prompt
    -> poll posts/<post>/state.json until stage == pending_human_review
    -> reply summary + attach review_card.md / latest article
  Human replies `通过/修改/重写 T-...` to approve or loop back.

Standard library only.
"""

from __future__ import annotations

import argparse
import ctypes
import datetime as dt
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from feishu_client import (  # noqa: E402
    auth_status,
    create_doc_markdown,
    fetch_doc_markdown,
    get_repo_root,
    grant_doc_edit_permission,
    reply_file,
    reply_markdown,
    resolve_lark_cli,
    send_file,
    send_markdown,
)
from nlu_router import (  # noqa: E402
    extract_modifiers,
    parse_new_task as nlu_parse_new_task,
    route_intent,
)

DEFAULT_CONFIG = {
    "lark_cli": "auto",
    "allowed_senders": [],
    "allowed_chats": [],
    "allow_all": False,
    "default_mode": "v1",
    "default_lang": "auto",
    "max_concurrency": 1,
    "harness": {
        "name": "gemini",
        "type": "cli",
        "command": 'gemini -p "" --skip-trust --approval-mode yolo',
        "shell": True,
        "stdin_prompt": True,
        "cwd": "",
        "env": {},
        "model": "pro",
        "timeout_sec": 1800,
        "startup_grace_sec": 120,
        "poll_interval_sec": 3,
    },
    "nlu": {
        "enabled": False,
        "command": 'gemini -p "" --skip-trust --approval-mode plan',
        "shell": True,
        "timeout_sec": 20,
        "env": {},
    },
    "paths": {
        "tasks_file": ".runtime/feishu_tasks.json",
        "log_file": ".runtime/feishu_bridge.log",
        "lock_file": ".runtime/feishu_bridge.lock",
    },
}

HELP_TEXT = "\n".join(
    [
        "**SEO 博客机器人使用说明（支持自然语言 & 随时打断）**",
        "- 下达选题：直接说即可，例如 `帮我写一篇关于圣诞帐篷高端定制的英文博客`（加 `v2` / `三个助手` 走多助手互评）",
        "- **中途打断调整**：任务运行中随时直接发，例如 `打断一下，改成英文文章`、`停一下，用 V2 跑，顺便加上欧美防风认证`、`先停掉`",
        "- **自然语言审稿**（无需死记格式）：",
        "  - 通过：`通过` / `没问题，就这版吧` / `OK`",
        "  - 修改：直接说意见，例如 `不错，但是标题再高级一点，补充 6061 铝合金参数`",
        "  - 重写：`重写` / `改成英文版重写` / `用三个助手重新来一遍`",
        "- 查进度/恢复：`状态` / `好了没` / `继续`",
    ]
)

MODE_V2_RE = re.compile(r"(v2|Ｖ2|三个助手|三助手|多模型|互评|精品模式)", re.I)
APPROVE_RE = re.compile(r"^(?:通过|同意|approve)\s*(T-\d{8}-\d{2})?\s*$", re.I)
REWRITE_RE = re.compile(r"^(?:重写|重新生成|rewrite|redo)\s*(T-\d{8}-\d{2})?\s*[：:\-]?\s*(.*)$", re.I | re.S)
REVISE_RE = re.compile(r"^(?:修改|revise)\s*[：:\s]*(T-\d{8}-\d{2})?\s*[：:\-]?\s*(.*)$", re.I | re.S)
CONTINUE_RE = re.compile(r"^(?:继续|恢复|continue|resume)\s*(T-\d{8}-\d{2})?\s*$", re.I)
CANCEL_RE = re.compile(r"^(?:取消|停止|cancel|stop)\s*(T-\d{8}-\d{2})?\s*$", re.I)
STATUS_RE = re.compile(r"^(?:状态|任务|任务列表|列表|status|list)\s*$", re.I)
HELP_RE = re.compile(r"^(?:帮助|help|\?|？)\s*$", re.I)
ACTIVE_TASK_STATES = {"queued", "running", "revising", "rewriting"}


def is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return exit_code.value == STILL_ACTIVE
            return True
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


class SingleInstanceLock:
    def __init__(self, lock_path: Path):
        self.lock_path = lock_path
        self.acquired = False

    def acquire(self) -> None:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        if self.lock_path.exists():
            try:
                old = json.loads(self.lock_path.read_text(encoding="utf-8"))
                old_pid = int(old.get("pid", 0))
            except Exception:
                old_pid = 0
            if old_pid and old_pid != os.getpid() and is_pid_alive(old_pid):
                raise RuntimeError(
                    f"Another feishu_bridge.py instance is already running (pid={old_pid}, lock={self.lock_path}). "
                    "Stop the existing process before starting a new one."
                )
        payload = {"pid": os.getpid(), "started_at": now_iso()}
        self.lock_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.acquired = True

    def release(self) -> None:
        if not self.acquired:
            return
        try:
            if self.lock_path.exists():
                cur = json.loads(self.lock_path.read_text(encoding="utf-8"))
                if int(cur.get("pid", 0)) == os.getpid():
                    self.lock_path.unlink(missing_ok=True)
        except Exception:
            pass
        self.acquired = False


def now_iso() -> str:
    return dt.datetime.now().isoformat(timespec="seconds")


def deep_merge(base: dict, override: dict) -> dict:
    result = dict(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = deep_merge(result[key], value)
        else:
            result[key] = value
    return result


def load_config(config_path: Path) -> dict:
    if not config_path.exists():
        raise FileNotFoundError(
            f"Config not found: {config_path}. Copy config/feishu.example.json to config/feishu.json."
        )
    raw = json.loads(config_path.read_text(encoding="utf-8"))
    return deep_merge(DEFAULT_CONFIG, raw)


def split_frontmatter(text: str) -> tuple[dict[str, str], str]:
    """Strip YAML frontmatter and extract simple scalar fields (title, meta_title, meta_description, primary_keyword)."""
    if not text.startswith("---"):
        return {}, text
    m = re.match(r"^---\s*\r?\n(.*?)\r?\n---\s*(?:\r?\n|$)", text, flags=re.DOTALL)
    if not m:
        return {}, text
    meta: dict[str, str] = {}
    for line in m.group(1).splitlines():
        kv = re.match(r"^([a-zA-Z0-9_-]+)\s*:\s*(.+?)\s*$", line)
        if kv:
            meta[kv.group(1).strip()] = kv.group(2).strip().strip('"').strip("'")
    return meta, text[m.end() :].lstrip()


def chunk_markdown_for_chat(markdown_body: str, max_chars: int = 3400) -> list[str]:
    """Split long Markdown article cleanly by H2 headings / paragraphs for direct reading in Feishu chat."""
    text = markdown_body.strip()
    if len(text) <= max_chars:
        return [text]
    sections = re.split(r"(?=\n##\s+)", text)
    chunks: list[str] = []
    buf = ""
    for sec in sections:
        sec = sec.strip()
        if not sec:
            continue
        if len(buf) + len(sec) + 2 <= max_chars:
            buf = f"{buf}\n\n{sec}" if buf else sec
        else:
            if buf:
                chunks.append(buf)
            if len(sec) <= max_chars:
                buf = sec
            else:
                # Split oversized section by paragraph
                for para in re.split(r"\n\s*\n", sec):
                    para = para.strip()
                    if not para:
                        continue
                    if len(buf) + len(para) + 2 <= max_chars:
                        buf = f"{buf}\n\n{para}" if buf else para
                    else:
                        if buf:
                            chunks.append(buf)
                        buf = para[:max_chars]
    if buf:
        chunks.append(buf)
    return chunks


def read_state(post_dir: Path) -> dict:
    state_path = post_dir / "state.json"
    if not state_path.exists():
        return {}
    try:
        return json.loads(state_path.read_text(encoding="utf-8"))
    except Exception:
        return {}


class Logger:
    def __init__(self, log_file: Path):
        self.log_file = log_file
        self.log_file.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def _write(self, level: str, message: str) -> None:
        line = f"[{now_iso()}] [{level}] {message}"
        with self._lock:
            print(line, flush=True)
            try:
                with self.log_file.open("a", encoding="utf-8") as fh:
                    fh.write(line + "\n")
            except Exception:
                pass

    def info(self, message: str) -> None:
        self._write("INFO", message)

    def warning(self, message: str) -> None:
        self._write("WARN", message)

    def error(self, message: str) -> None:
        self._write("ERROR", message)


class TaskStore:
    def __init__(self, path: Path):
        self.path = path
        self.lock = threading.RLock()
        self.data = self._load()

    def _load(self) -> dict:
        if self.path.exists():
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and isinstance(data.get("tasks"), dict):
                    return data
            except Exception:
                pass
        return {"tasks": {}}

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, self.path)

    def all(self) -> list[dict]:
        with self.lock:
            return [dict(task) for task in self.data["tasks"].values()]

    def get(self, code: str) -> dict | None:
        with self.lock:
            task = self.data["tasks"].get(code)
            return dict(task) if task else None

    def add(self, task: dict) -> None:
        with self.lock:
            self.data["tasks"][task["code"]] = task
            self._save()

    def update(self, code: str, **fields) -> dict | None:
        with self.lock:
            task = self.data["tasks"].get(code)
            if not task:
                return None
            task.update(fields)
            task["updated_at"] = now_iso()
            self._save()
            return dict(task)

    def next_code(self) -> str:
        date_part = dt.datetime.now().strftime("%Y%m%d")
        prefix = f"T-{date_part}-"
        with self.lock:
            seqs = []
            for code in self.data["tasks"]:
                if code.startswith(prefix):
                    try:
                        seqs.append(int(code.rsplit("-", 1)[-1]))
                    except ValueError:
                        pass
            nxt = (max(seqs) if seqs else 0) + 1
        return f"{prefix}{nxt:02d}"


def parse_new_task(text: str) -> dict | None:
    """Parse free-form blog request into topic/keyword/mode/lang."""
    raw = (text or "").strip()
    if not raw:
        return None

    mode = "v2" if MODE_V2_RE.search(raw) else "v1"
    keyword = ""
    lang = "auto"
    work = raw

    m = re.search(r"(?:关键词|keyword)\s*[:：]\s*([^\n]+)", work, re.I)
    if m:
        # Keyword may contain spaces (e.g. "holiday stall marketing");
        # stop before a trailing explicit language marker if present.
        keyword = re.split(r"\s+(?:语言|lang)\s*[:：]", m.group(1), maxsplit=1, flags=re.I)[0]
        keyword = keyword.strip().strip("\"'“”‘’")
        end_pos = m.start(1) + len(keyword)
        work = (work[: m.start()] + " " + work[end_pos:]).strip()

    m = re.search(r"(?:语言|lang)\s*[:：]\s*(en|zh|中文|英文)", work, re.I)
    if m:
        val = m.group(1).strip()
        lang_map = {"中文": "zh", "英文": "en", "zh": "zh", "en": "en"}
        lang = lang_map.get(val.lower() if val.isascii() else val, "auto")
        work = (work[: m.start()] + " " + work[m.end() :]).strip()
    elif re.search(r"(?:用)?(?:英文|英语)(?:写|版|文章|博客)?", work):
        lang = "en"
        work = re.sub(r"(?:用)?(?:英文|英语)(?:版)?", "", work).strip()
    elif re.search(r"(?:用)?(?:中文|汉语)(?:写|版|文章|博客)?", work):
        lang = "zh"
        work = re.sub(r"(?:用)?(?:中文|汉语)(?:版)?", "", work).strip()

    work = MODE_V2_RE.sub(" ", work).strip()

    patterns = [
        r"^(?:请|麻烦)?\s*(?:帮我)?\s*(?:跑|写|生成|来|做|创作)\s*(?:一篇|一个|1\s*篇)?\s*(?:关于)?\s*(.+?)\s*(?:的)?\s*(?:博客|文章|blog|post)(?:文章)?\s*(?:[，,。;；:：]\s*(.+))?$",
        r"^(?:请|麻烦)?\s*(?:帮我)?\s*(?:跑|写|生成|来|做|创作)\s*(?:一篇|一个|1\s*篇)?\s*(.+?)\s*[。.!！?？]?$",
        r"^(?:please\s+|help\s+me\s+)?(?:write|draft|create|generate|produce|run)\s+(?:a\s+|an\s+)?(?:seo\s+)?(?:blog\s+post|blog|article)\s+(?:about|on|for)\s+(.+?)\s*[.!?]?$",
    ]
    for idx, pattern in enumerate(patterns):
        match = re.match(pattern, work, re.I | re.S)
        if not match:
            continue
        topic = match.group(1).strip().strip("\"'“”‘’《》").strip()
        topic = re.sub(r"^(?:关于|about|on)\s+", "", topic, flags=re.I).strip()
        topic = re.sub(r"的$", "", topic).strip()
        notes = ""
        if idx == 0 and match.lastindex and match.lastindex >= 2 and match.group(2):
            notes = match.group(2).strip().strip("。.!！?？ ")
        if topic:
            return {
                "topic": topic,
                "keyword": keyword or topic,
                "mode": mode,
                "lang": lang,
                "notes": notes,
            }
    return None


def kill_process_tree(proc: subprocess.Popen | None) -> None:
    """Terminate a running harness process and all its child processes cleanly."""
    if proc is None or proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=3,
                check=False,
            )
            if proc.poll() is None:
                proc.kill()
        else:
            proc.terminate()
        try:
            proc.wait(timeout=3)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


class HarnessDispatcher:
    def __init__(self, config: dict, repo_root: Path, logger: Logger):
        self.cfg = config.get("harness") or {}
        self.repo_root = repo_root
        self.logger = logger
        self._proc_lock = threading.Lock()
        self._procs: dict[str, subprocess.Popen] = {}
        self._ag_conv_ids: dict[str, str] = {}

    def abort(self, task_code: str) -> bool:
        """Immediately kill any running CLI process tree or archive Antigravity conversation for task_code."""
        aborted = False
        with self._proc_lock:
            proc = self._procs.pop(task_code, None)
            conv_id = self._ag_conv_ids.pop(task_code, None)
        if proc is not None and proc.poll() is None:
            self.logger.info(f"[{task_code}] killing harness process tree pid={proc.pid}")
            kill_process_tree(proc)
            aborted = True
        if conv_id:
            try:
                self._ag_call(
                    "UpdateConversation",
                    {"conversationId": conv_id, "annotations": {"archived": True}},
                )
                self.logger.info(f"[{task_code}] archived interrupted Antigravity conversation {conv_id}")
                aborted = True
            except Exception as exc:  # noqa: BLE001
                self.logger.warning(f"[{task_code}] archive Antigravity conversation failed: {exc}")
        return aborted

    def _ag_call(self, method: str, payload: dict) -> dict:
        addr = (self.cfg.get("ls_address") or os.environ.get("ANTIGRAVITY_LS_ADDRESS") or "").strip()
        token = (self.cfg.get("csrf_token") or os.environ.get("ANTIGRAVITY_CSRF_TOKEN") or "").strip()
        if not addr or not token:
            raise RuntimeError(
                "ANTIGRAVITY_LS_ADDRESS / ANTIGRAVITY_CSRF_TOKEN not set; start feishu_bridge.py from Antigravity or switch harness.type to 'cli'."
            )
        url = f"http://{addr}/product.v1.ConversationService/{method}"
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Connect-Protocol-Version": "1",
                "x-antigravity-csrf-token": token,
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))

    def _stage_reached(self, current: str | None, target_stage: str | set[str] | tuple[str, ...]) -> bool:
        if isinstance(target_stage, (set, tuple, list)):
            return current in target_stage
        return current == target_stage

    def _dispatch_antigravity_ls(
        self,
        prompt: str,
        post_dir: Path,
        target_stage: str | tuple[str, ...],
        task_code: str,
        should_stop=None,
    ) -> tuple[bool, dict]:
        timeout = float(self.cfg.get("timeout_sec", 1800))
        poll_interval = float(self.cfg.get("poll_interval_sec", 3))
        idle_grace = float(self.cfg.get("idle_grace_sec", 600))
        model = str(self.cfg.get("model") or "pro")
        project_id = (self.cfg.get("project_id") or os.environ.get("ANTIGRAVITY_PROJECT_ID") or "").strip()

        req_body: dict = {
            "title": f"Feishu SEO Blog {task_code}",
            "model": model,
            "tags": ["feishu-blog", task_code],
            "prompt": [{"text": prompt}],
        }
        if project_id:
            req_body["projectId"] = project_id

        self.logger.info(f"[{task_code}] dispatch harness=antigravity_ls model={model} project={project_id or '-'}")
        try:
            res = self._ag_call("CreateConversation", req_body)
            conv_id = str((res.get("conversation") or {}).get("id") or "")
        except Exception as exc:  # noqa: BLE001
            return False, {"error": f"Antigravity CreateConversation failed: {exc}"}

        if conv_id:
            with self._proc_lock:
                self._ag_conv_ids[task_code] = conv_id

        deadline = time.time() + timeout
        last_state: dict = {}
        idle_since: float | None = None
        last_updated_seen = read_state(post_dir).get("updated_at")
        try:
            while time.time() < deadline:
                if should_stop is not None:
                    try:
                        if should_stop():
                            self.abort(task_code)
                            return False, {"cancelled": True, "error": "cancelled by user"}
                    except Exception:  # noqa: BLE001
                        pass
                last_state = read_state(post_dir)
                if self._stage_reached(last_state.get("stage"), target_stage):
                    reached = last_state.get("stage")
                    self.logger.info(f"[{task_code}] reached stage={reached}")
                    return True, {"stage": reached, "state": last_state, "conversation_id": conv_id}
                if last_state.get("updated_at") != last_updated_seen:
                    last_updated_seen = last_state.get("updated_at")
                    idle_since = None
                if conv_id:
                    try:
                        info = self._ag_call("GetConversation", {"conversationId": conv_id})
                        run_state = ((info.get("state") or {}).get("runState") or "")
                        if run_state == "RUN_STATE_IDLE":
                            if idle_since is None:
                                idle_since = time.time()
                                self.logger.info(
                                    f"[{task_code}] conversation {conv_id} is IDLE (may be awaiting sandbox approval); waiting up to {int(idle_grace)}s"
                                )
                            elif (time.time() - idle_since) >= idle_grace:
                                last_state = read_state(post_dir)
                                if self._stage_reached(last_state.get("stage"), target_stage):
                                    return True, {"stage": last_state.get("stage"), "state": last_state, "conversation_id": conv_id}
                                return False, {
                                    "error": f"Antigravity conversation {conv_id} stayed IDLE for {int(idle_grace)}s before reaching {target_stage}",
                                    "last_state": last_state,
                                }
                        else:
                            idle_since = None
                    except Exception:
                        pass
                time.sleep(poll_interval)
        finally:
            with self._proc_lock:
                if self._ag_conv_ids.get(task_code) == conv_id:
                    self._ag_conv_ids.pop(task_code, None)

        return False, {
            "error": f"timeout after {int(timeout)}s waiting for stage={target_stage}",
            "last_state": last_state,
        }

    def dispatch(
        self,
        prompt: str,
        post_dir: Path,
        target_stage: str | tuple[str, ...],
        task_code: str,
        should_stop=None,
    ) -> tuple[bool, dict]:
        if (self.cfg.get("type") or "cli").strip().lower() == "antigravity_ls":
            return self._dispatch_antigravity_ls(prompt, post_dir, target_stage, task_code, should_stop=should_stop)

        command = self.cfg.get("command") or 'gemini -p "" --skip-trust --approval-mode yolo'
        shell = bool(self.cfg.get("shell", isinstance(command, str)))
        cwd = self.cfg.get("cwd") or str(self.repo_root)
        stdin_prompt = bool(self.cfg.get("stdin_prompt", True))
        timeout = float(self.cfg.get("timeout_sec", 1800))
        startup_grace = float(self.cfg.get("startup_grace_sec", 120))
        poll_interval = float(self.cfg.get("poll_interval_sec", 3))
        name = self.cfg.get("name", "gemini")

        env = os.environ.copy()
        for k, v in (self.cfg.get("env") or {}).items():
            if v is not None and str(v).strip():
                env[str(k)] = str(v)

        prompt_file = post_dir / ".harness_prompt.txt"
        prompt_file.write_text(prompt, encoding="utf-8")

        def _fmt_cmd_part(part: str) -> str:
            return part.replace("{prompt_file}", str(prompt_file)).replace("{post_dir}", str(post_dir))

        if isinstance(command, list):
            parts = [_fmt_cmd_part(str(p)) for p in command]
            cmd = parts if not shell else " ".join(parts)
        else:
            cmd = _fmt_cmd_part(str(command))

        log_path = self.repo_root / ".runtime" / f"harness_{name}.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)

        initial_state = read_state(post_dir)
        initial_updated = initial_state.get("updated_at")
        initial_files = {p.name for p in post_dir.iterdir() if p.name != ".harness_prompt.txt"}

        self.logger.info(f"[{task_code}] dispatch harness={name} cmd={cmd!r} cwd={cwd}")
        try:
            with log_path.open("a", encoding="utf-8") as harness_log:
                harness_log.write(f"\n=== [{now_iso()}] task={task_code} cmd={cmd} ===\n")
                harness_log.flush()
                if stdin_prompt:
                    proc = subprocess.Popen(
                        cmd,
                        shell=shell,
                        cwd=cwd,
                        env=env,
                        stdin=subprocess.PIPE,
                        stdout=harness_log,
                        stderr=harness_log,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                    )
                    try:
                        assert proc.stdin is not None
                        proc.stdin.write(prompt)
                        proc.stdin.close()
                    except Exception as exc:  # noqa: BLE001
                        self.logger.warning(f"[{task_code}] writing prompt to stdin failed: {exc}")
                else:
                    proc = subprocess.Popen(
                        cmd,
                        shell=shell,
                        cwd=cwd,
                        env=env,
                        stdout=harness_log,
                        stderr=harness_log,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                    )
        except FileNotFoundError as exc:
            return False, {"error": f"harness command not found: {exc}"}
        except Exception as exc:  # noqa: BLE001
            return False, {"error": f"failed to start harness: {exc}"}

        with self._proc_lock:
            self._procs[task_code] = proc

        start_ts = time.time()
        deadline = start_ts + timeout
        last_state: dict = {}
        rc_logged = False
        exit_ts: float | None = None
        try:
            while time.time() < deadline:
                if should_stop is not None:
                    try:
                        if should_stop():
                            self.logger.info(f"[{task_code}] interrupted/cancelled while waiting; killing process")
                            kill_process_tree(proc)
                            return False, {"cancelled": True, "error": "cancelled by user"}
                    except Exception:  # noqa: BLE001
                        pass
                last_state = read_state(post_dir)
                if self._stage_reached(last_state.get("stage"), target_stage):
                    reached = last_state.get("stage")
                    self.logger.info(f"[{task_code}] reached stage={reached}")
                    return True, {"stage": reached, "state": last_state}
                current_files = {p.name for p in post_dir.iterdir() if p.name != ".harness_prompt.txt"}
                has_progress = (last_state.get("updated_at") != initial_updated) or (current_files != initial_files)
                rc = proc.poll()
                if rc is not None:
                    if should_stop is not None:
                        try:
                            if should_stop():
                                return False, {"cancelled": True, "error": "cancelled by user"}
                        except Exception:
                            pass
                    if not rc_logged:
                        exit_ts = time.time()
                        self.logger.info(f"[{task_code}] harness process exited rc={rc}; keep polling state.json")
                        rc_logged = True
                    if rc != 0:
                        tail = ""
                        try:
                            tail = log_path.read_text(encoding="utf-8", errors="replace")[-800:]
                        except Exception:
                            pass
                        return False, {
                            "error": f"harness exited with code {rc}",
                            "detail": tail,
                            "last_state": last_state,
                        }
                    if (not has_progress) and exit_ts is not None and (time.time() - exit_ts) >= startup_grace:
                        tail = ""
                        try:
                            tail = log_path.read_text(encoding="utf-8", errors="replace")[-600:]
                        except Exception:
                            pass
                        return False, {
                            "error": (
                                f"harness ({name}) exited with rc=0 and produced no progress in {int(startup_grace)}s; "
                                "check harness log and auth"
                            ),
                            "detail": tail,
                            "last_state": last_state,
                        }
                time.sleep(poll_interval)
        finally:
            with self._proc_lock:
                if self._procs.get(task_code) is proc:
                    self._procs.pop(task_code, None)

        kill_process_tree(proc)
        return False, {
            "error": f"timeout after {int(timeout)}s waiting for stage={target_stage}",
            "last_state": last_state,
        }


class FeishuBridge:
    def __init__(self, config: dict, repo_root: Path, config_path: Path):
        self.cfg = config
        self.repo_root = repo_root
        self.config_path = config_path
        self.log_file = repo_root / (config.get("paths", {}).get("log_file") or ".runtime/feishu_bridge.log")
        self.logger = Logger(self.log_file)

        self.lark_bin = resolve_lark_cli(config.get("lark_cli"))
        self.logger.info(f"lark-cli resolved: {self.lark_bin}")

        tasks_path = repo_root / (config.get("paths", {}).get("tasks_file") or ".runtime/feishu_tasks.json")
        self.store = TaskStore(tasks_path)
        self.harness = HarnessDispatcher(config, repo_root, self.logger)
        self._sem = threading.Semaphore(max(1, int(config.get("max_concurrency", 1))))
        self._seen: set[str] = set()
        self._seen_order: deque[str] = deque()
        self._stop = threading.Event()
        self._event_proc: subprocess.Popen | None = None
        self._event_lock = threading.Lock()
        self._gen_lock = threading.Lock()
        self._task_generations: dict[str, int] = {}

    def _bump_generation(self, code: str) -> int:
        with self._gen_lock:
            nxt = self._task_generations.get(code, 0) + 1
            self._task_generations[code] = nxt
            return nxt

    def _get_generation(self, code: str) -> int:
        with self._gen_lock:
            return self._task_generations.get(code, 0)

    # ---------- Feishu helpers ----------

    def is_allowed(self, chat_id: str, sender_id: str) -> bool:
        if self.cfg.get("allow_all"):
            return True
        senders = set(self.cfg.get("allowed_senders") or [])
        chats = set(self.cfg.get("allowed_chats") or [])
        if not senders and not chats:
            return False
        return sender_id in senders or chat_id in chats

    def _log_lark_error(self, action: str, exc: Exception) -> None:
        self.logger.error(f"lark-cli {action} failed: {exc}")

    def reply(self, ev: dict, markdown: str) -> None:
        message_id = ev.get("message_id") or ev.get("id") or ""
        chat_id = ev.get("chat_id") or ""
        try:
            if message_id:
                reply_markdown(self.lark_bin, message_id, markdown, cwd=self.repo_root)
            elif chat_id:
                send_markdown(self.lark_bin, chat_id, markdown)
            else:
                self.logger.warning("reply skipped: no message_id / chat_id")
        except Exception as exc:  # noqa: BLE001
            self._log_lark_error("reply_markdown", exc)

    def notify_task(self, task: dict, markdown: str) -> None:
        root_msg = task.get("message_id") or ""
        chat_id = task.get("chat_id") or ""
        try:
            if root_msg:
                reply_markdown(self.lark_bin, root_msg, markdown, cwd=self.repo_root)
            elif chat_id:
                send_markdown(self.lark_bin, chat_id, markdown)
        except Exception as exc:  # noqa: BLE001
            self._log_lark_error("notify_task", exc)

    def notify_task_file(self, task: dict, rel_path: str) -> None:
        full = self.repo_root / rel_path
        if not full.is_file():
            self.logger.warning(f"attachment missing: {rel_path}")
            return
        root_msg = task.get("message_id") or ""
        chat_id = task.get("chat_id") or ""
        try:
            if root_msg:
                reply_file(self.lark_bin, root_msg, rel_path, repo_root=self.repo_root)
            elif chat_id:
                send_file(self.lark_bin, chat_id, rel_path, repo_root=self.repo_root)
        except Exception as exc:  # noqa: BLE001
            self._log_lark_error(f"notify_task_file({rel_path})", exc)

    # ---------- Event loop ----------

    def handle_event(self, ev: dict) -> None:
        if ev.get("type") != "im.message.receive_v1":
            return
        msg_id = ev.get("message_id") or ev.get("id") or ""
        if not msg_id:
            return
        if msg_id in self._seen:
            return
        self._seen.add(msg_id)
        self._seen_order.append(msg_id)
        while len(self._seen_order) > 1000:
            old = self._seen_order.popleft()
            self._seen.discard(old)

        if ev.get("sender_type") != "user":
            return

        chat_id = ev.get("chat_id") or ""
        sender_id = ev.get("sender_id") or ""
        if not self.is_allowed(chat_id, sender_id):
            self.logger.warning(f"ignored unauthorized message chat={chat_id} sender={sender_id}")
            return

        if ev.get("message_type") != "text":
            self.reply(ev, "目前只支持文本指令，发送「帮助」查看用法。")
            return

        text = (ev.get("content") or "").strip()
        self.logger.info(f"message chat={chat_id} sender={sender_id} text={text[:120]!r}")
        self.route_text(ev, text)

    def route_text(self, ev: dict, text: str) -> None:
        text = text.strip()
        if not text:
            return

        chat_id = ev.get("chat_id") or ""
        chat_tasks = [t for t in self.store.all() if t.get("chat_id") == chat_id]
        routed = route_intent(
            text,
            chat_tasks,
            nlu_cfg=self.cfg.get("nlu") or {},
            repo_root=str(self.repo_root),
        )
        intent = routed.get("intent") or "unknown"
        self.logger.info(
            f"intent={intent} source={routed.get('source', '-')} code={routed.get('task_code')} text={text[:80]!r}"
        )

        if intent == "help":
            self.reply(ev, HELP_TEXT)
            return
        if intent == "status":
            self.show_status(ev)
            return
        if intent == "continue":
            self.handle_continue(ev, routed.get("task_code"))
            return
        if intent == "cancel":
            self.handle_cancel(ev, routed.get("task_code"))
            return
        if intent == "interrupt_and_pivot":
            self.handle_interrupt_pivot(
                ev,
                routed.get("task_code"),
                lang=routed.get("lang"),
                mode=routed.get("mode"),
                instructions=routed.get("instructions") or routed.get("raw_instructions") or text,
            )
            return
        if intent == "approve":
            self.handle_approve(ev, routed.get("task_code"))
            return
        if intent == "rewrite":
            self.handle_rewrite(
                ev,
                routed.get("task_code"),
                routed.get("raw_instructions") or routed.get("instructions") or "",
                lang_override=routed.get("lang"),
                mode_override=routed.get("mode"),
            )
            return
        if intent == "revise":
            self.handle_revise(
                ev,
                routed.get("task_code"),
                routed.get("instructions") or text,
                lang_override=routed.get("lang"),
                mode_override=routed.get("mode"),
            )
            return
        if intent == "new_task":
            parsed = {
                "topic": routed.get("topic") or text,
                "keyword": routed.get("keyword") or routed.get("topic") or text,
                "mode": routed.get("mode") or self.cfg.get("default_mode", "v1"),
                "lang": routed.get("lang") or self.cfg.get("default_lang", "auto"),
                "notes": routed.get("notes") or routed.get("instructions") or "",
            }
            self.handle_new_task(ev, parsed)
            return

        active = [
            t
            for t in chat_tasks
            if t.get("state") in (ACTIVE_TASK_STATES | {"interrupted", "pending_human_review"})
        ]
        if active:
            codes = "、".join(f"`{t['code']}`({t.get('state')})" for t in active[:3])
            self.reply(
                ev,
                "\n".join(
                    [
                        "没太确定你的意思，你可以直接用大白话告诉我：",
                        f"- 当前相关任务：{codes}",
                        "- 运行中想改方向：直接发 `打断一下，改成英文文章` 或 `先停掉`",
                        "- 待审核时：直接发 `没问题，过了` 或直接发修改意见",
                        "- 开新任务：发 `帮我写一篇关于 <选题> 的博客`",
                    ]
                ),
            )
        else:
            self.reply(ev, "没太识别出指令。直接说 `帮我写一篇关于 <选题> 的博客`，或发「帮助」查看示例。")

    # ---------- Commands ----------

    def show_status(self, ev: dict) -> None:
        chat_id = ev.get("chat_id") or ""
        tasks = [t for t in self.store.all() if t.get("chat_id") == chat_id]
        if not tasks:
            self.reply(ev, "当前会话还没有博客任务。")
            return
        tasks.sort(key=lambda t: t.get("created_at", ""), reverse=True)
        lines = ["**任务列表**"]
        for task in tasks[:10]:
            state = read_state(self.repo_root / task["post_dir"])
            stage = state.get("stage", "-")
            lines.append(
                f"- `{task['code']}`｜{task.get('topic')}｜{task.get('mode')}｜{task.get('state')}｜stage: {stage}"
            )
        self.reply(ev, "\n".join(lines))

    def _resolve_task(
        self,
        ev: dict,
        code: str | None,
        candidate_states: tuple[str, ...],
        label: str,
    ) -> dict | None:
        chat_id = ev.get("chat_id") or ""
        if code:
            task = self.store.get(code)
            if not task:
                self.reply(ev, f"找不到任务 `{code}`，发送「状态」查看任务列表。")
                return None
            if task.get("chat_id") != chat_id:
                self.reply(ev, f"任务 `{code}` 不属于当前会话。")
                return None
            return task
        candidates = [
            t
            for t in self.store.all()
            if t.get("chat_id") == chat_id and t.get("state") in candidate_states
        ]
        if len(candidates) == 1:
            return candidates[0]
        if not candidates:
            self.reply(ev, f"当前没有{label}的任务。发送「状态」查看任务列表。")
            return None
        codes = "、".join(f"`{t['code']}`" for t in candidates)
        self.reply(ev, f"有多个{label}的任务，请带上任务编号：{codes}")
        return None

    def _resolve_review_task(self, ev: dict, code: str | None) -> dict | None:
        return self._resolve_task(ev, code, ("pending_human_review",), "待审核")

    def handle_new_task(self, ev: dict, parsed: dict) -> None:
        topic = parsed["topic"]
        keyword = parsed["keyword"]
        mode = parsed["mode"] or self.cfg.get("default_mode", "v1")
        lang = parsed["lang"] or self.cfg.get("default_lang", "auto")
        notes = parsed.get("notes") or ""

        script = self.repo_root / ".agents/skills/seo-blog-workflow/scripts/init_post.py"
        init_args = [
            sys.executable,
            str(script),
            "--topic",
            topic,
            "--keyword",
            keyword,
            "--lang",
            lang,
            "--mode",
            mode,
            "--posts-root",
            "posts",
        ]
        if notes:
            init_args.extend(["--notes", notes])
        try:
            proc = subprocess.run(
                init_args,
                cwd=str(self.repo_root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
            )
        except Exception as exc:  # noqa: BLE001
            self.reply(ev, f"初始化文章目录失败：{exc}")
            return

        if proc.returncode != 0:
            self.reply(ev, f"初始化文章目录失败：{(proc.stderr or proc.stdout or '').strip()[:400]}")
            return

        try:
            result = json.loads(proc.stdout)
            post_rel = result["relative_dir"]
        except Exception:  # noqa: BLE001
            self.reply(ev, f"初始化结果解析失败：{(proc.stdout or '')[:300]}")
            return

        code = self.store.next_code()
        task = {
            "code": code,
            "post_dir": post_rel,
            "topic": topic,
            "keyword": keyword,
            "mode": mode,
            "notes": notes,
            "lang": result.get("lang", lang),
            "chat_id": ev.get("chat_id") or "",
            "chat_type": ev.get("chat_type") or "",
            "sender_id": ev.get("sender_id") or "",
            "message_id": ev.get("message_id") or ev.get("id") or "",
            "thread_id": ev.get("thread_id") or "",
            "state": "queued",
            "last_error": "",
            "created_at": now_iso(),
            "updated_at": now_iso(),
        }
        self.store.add(task)

        busy_tasks = [
            t["code"]
            for t in self.store.all()
            if t["code"] != code and t.get("state") in ACTIVE_TASK_STATES
        ]
        harness_name = self.harness.cfg.get("name", "harness")
        if busy_tasks:
            dispatch_note = f"当前任务 {'、'.join(busy_tasks)} 正在运行，本任务已进入队列等待；完成后将自动调用 {harness_name}。"
        else:
            dispatch_note = f"正在调用 {harness_name} 生成草稿与自检，完成后会在这里推送审核。"

        mode_label = "V2 多助手互评" if mode == "v2" else "V1 单助手"
        self.reply(
            ev,
            "\n".join(
                [
                    f"已收到选题，任务编号 `{code}`",
                    f"- 选题：{topic}",
                    f"- 关键词：{keyword}",
                    f"- 模式：{mode_label}｜语言：{result.get('lang', lang)}",
                    f"- 工作目录：`{post_rel}`",
                    dispatch_note,
                ]
            ),
        )
        self.submit_worker(code, "run")

    def handle_approve(self, ev: dict, code: str | None) -> None:
        task = self._resolve_review_task(ev, code)
        if not task:
            return
        post_abs = self.repo_root / task["post_dir"]
        state = read_state(post_abs)
        if state.get("stage") != "pending_human_review" and task.get("state") != "pending_human_review":
            self.reply(
                ev,
                f"任务 `{task['code']}` 当前 stage 为 `{state.get('stage', '-')}`，不在待审核状态，无法通过。",
            )
            return
        latest = state.get("latest_article") or "article_v1.md"
        src = post_abs / latest
        if not src.is_file():
            self.reply(ev, f"找不到最新稿件 `{latest}`，无法归档。")
            return

        final_path = post_abs / "final.md"
        doc_url = (state.get("feishu") or {}).get("doc_url") or task.get("doc_url") or ""
        synced_from_doc = False
        if doc_url:
            try:
                edited_md = fetch_doc_markdown(self.lark_bin, doc_url, cwd=self.repo_root)
                if edited_md and len(edited_md.strip()) >= 100:
                    final_path.write_text(edited_md.strip() + "\n", encoding="utf-8")
                    synced_from_doc = True
            except Exception as exc:  # noqa: BLE001
                self.logger.warning(f"[{task['code']}] fetch_doc_markdown skipped: {exc}")
        if not synced_from_doc:
            shutil.copyfile(src, final_path)
        try:
            self.run_state_tool(
                "approve",
                "--post-dir",
                str(post_abs),
                "--final-file",
                "final.md",
                "--comment",
                f"Approved via Feishu by {ev.get('sender_id', '')}"
                + (" (synced from Feishu Cloud Doc)" if synced_from_doc else ""),
            )
        except Exception as exc:  # noqa: BLE001
            self.reply(ev, f"归档失败：{exc}")
            return

        self.store.update(task["code"], state="done")
        sync_note = "（已同步你在飞书云文档里的最新编辑内容）" if synced_from_doc else ""
        doc_line = f"- 飞书云文档：{doc_url}" if doc_url else ""
        self.reply(
            ev,
            "\n".join(
                [
                    line
                    for line in [
                        f"**任务完成并已归档**：`{task['code']}`{sync_note}",
                        f"- 选题：{task.get('topic')}",
                        doc_line,
                        f"- 本地终稿：`{task['post_dir']}/final.md`",
                        "如需继续调整，直接发送修改意见即可。",
                    ]
                    if line
                ]
            ),
        )

    def handle_revise(
        self,
        ev: dict,
        code: str | None,
        feedback: str,
        *,
        lang_override: str | None = None,
        mode_override: str | None = None,
    ) -> None:
        task = self._resolve_review_task(ev, code)
        if not task:
            return
        if not feedback:
            self.reply(ev, f"请提供修改意见，例如：`标题更吸引人，并补充 3 个案例`")
            return
        if task.get("state") in ACTIVE_TASK_STATES:
            self.handle_interrupt_pivot(
                ev,
                task["code"],
                lang=lang_override,
                mode=mode_override,
                instructions=feedback,
            )
            return

        post_abs = self.repo_root / task["post_dir"]
        state = read_state(post_abs)
        if state.get("stage") != "pending_human_review":
            self.reply(
                ev,
                f"任务 `{task['code']}` 当前 stage 为 `{state.get('stage', '-')}`，不在待审核状态，无法修改。",
            )
            return

        updates: dict = {"state": "revising"}
        if lang_override:
            updates["lang"] = lang_override
            state["lang"] = lang_override
        if mode_override:
            updates["mode"] = mode_override
            state["mode"] = mode_override
        if lang_override or mode_override:
            state["updated_at"] = now_iso()
            try:
                (post_abs / "state.json").write_text(
                    json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
                )
            except Exception:
                pass

        try:
            self.run_state_tool(
                "add-feedback",
                "--post-dir",
                str(post_abs),
                "--decision",
                "revise",
                "--comment",
                feedback,
            )
        except Exception as exc:  # noqa: BLE001
            self.reply(ev, f"记录修改意见失败：{exc}")
            return

        self.store.update(task["code"], **updates)
        harness_name = self.harness.cfg.get("name", "gemini")
        self.reply(
            ev,
            f"收到 `{task['code']}` 的修改意见，正在让 {harness_name} 修订并重新校验，完成后再次推送审核。",
        )
        self.submit_worker(task["code"], "revise", feedback)

    def handle_rewrite(
        self,
        ev: dict,
        code: str | None,
        instructions: str = "",
        *,
        lang_override: str | None = None,
        mode_override: str | None = None,
    ) -> None:
        task = self._resolve_task(
            ev,
            code,
            ("pending_human_review", "interrupted", "cancelled", "error", "done"),
            "可重写",
        )
        if not task:
            return
        if task.get("state") in ACTIVE_TASK_STATES:
            self.handle_interrupt_pivot(
                ev,
                task["code"],
                lang=lang_override,
                mode=mode_override,
                instructions=instructions,
            )
            return
        post_abs = self.repo_root / task["post_dir"]
        lang = lang_override or task.get("lang") or "auto"
        mode = mode_override or task.get("mode") or "v1"
        notes = task.get("notes") or ""
        instr = (instructions or "").strip()
        det_lang, det_mode, cleaned_instr = extract_modifiers(instr)
        if det_lang and not lang_override:
            lang = det_lang
        if det_mode and not mode_override:
            mode = det_mode
        if cleaned_instr:
            notes = (notes + "\n" + cleaned_instr).strip() if notes else cleaned_instr

        if mode == "v2":
            (post_abs / "v2_candidates").mkdir(parents=True, exist_ok=True)

        state = read_state(post_abs)
        if state:
            state["lang"] = lang
            state["mode"] = mode
            if notes:
                state["notes"] = notes
            state["updated_at"] = now_iso()
            try:
                (post_abs / "state.json").write_text(
                    json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
                )
            except Exception as exc:  # noqa: BLE001
                self.logger.warning(f"[{task['code']}] update state.json failed: {exc}")

        try:
            self.run_state_tool(
                "add-feedback",
                "--post-dir",
                str(post_abs),
                "--decision",
                "reject",
                "--comment",
                f"Rewrite requested via Feishu ({instructions or 'no extra note'})",
            )
            self.run_state_tool("transition", "--post-dir", str(post_abs), "--stage", "drafting")
        except Exception as exc:  # noqa: BLE001
            self.reply(ev, f"重置任务失败：{exc}")
            return

        self.store.update(task["code"], state="rewriting", lang=lang, mode=mode, notes=notes)
        mode_label = "V2 多助手互评" if mode == "v2" else "V1 单助手"
        self.reply(
            ev,
            f"收到重写请求，任务 `{task['code']}` 正在从草稿阶段重新生成（模式：{mode_label}｜语言：{lang}），完成后推送审核。",
        )
        self.submit_worker(task["code"], "rewrite", cleaned_instr or instr or None)

    def handle_interrupt_pivot(
        self,
        ev: dict,
        code: str | None,
        *,
        lang: str | None = None,
        mode: str | None = None,
        instructions: str = "",
    ) -> None:
        """Immediately abort a running task's harness subprocess and re-run with adjusted requirements."""
        task = self._resolve_task(ev, code, tuple(ACTIVE_TASK_STATES), "进行中")
        if not task:
            return
        task_code = task["code"]
        post_abs = self.repo_root / task["post_dir"]

        # 1. Bump generation and immediately kill the running harness process tree
        self._bump_generation(task_code)
        killed = self.harness.abort(task_code)

        # 2. Merge new requirements
        new_lang = lang or task.get("lang") or "auto"
        new_mode = mode or task.get("mode") or "v1"
        notes = task.get("notes") or ""
        instr = (instructions or "").strip()
        det_lang, det_mode, cleaned = extract_modifiers(instr)
        if det_lang and not lang:
            new_lang = det_lang
        if det_mode and not mode:
            new_mode = det_mode
        if cleaned:
            notes = (notes + "\n" + cleaned).strip() if notes else cleaned

        # For antigravity_ls, isolate into a fresh directory so an archived conversation cannot race on state.json
        new_post_rel = task["post_dir"]
        if (self.harness.cfg.get("type") or "cli").strip().lower() == "antigravity_ls":
            base_rel = re.sub(r"-pivot\d+$", "", task["post_dir"])
            idx = 2
            while (self.repo_root / f"{base_rel}-pivot{idx}").exists():
                idx += 1
            new_post_rel = f"{base_rel}-pivot{idx}"
            post_abs = self.repo_root / new_post_rel
            post_abs.mkdir(parents=True, exist_ok=True)
            old_state = read_state(self.repo_root / task["post_dir"])
            new_state = dict(old_state) if old_state else {
                "topic": task.get("topic", ""),
                "slug": Path(new_post_rel).name,
                "primary_keyword": task.get("keyword", ""),
                "secondary_keywords": [],
                "max_check_rounds": 3,
                "check_rounds": [],
                "human_feedback": [],
                "feishu": {"enabled": False, "message_id": None, "doc_url": None},
                "created_at": now_iso(),
            }
            new_state["lang"] = new_lang
            new_state["mode"] = new_mode
            new_state["notes"] = notes
            new_state["stage"] = "drafting"
            new_state["check_rounds"] = []
            new_state["latest_article"] = None
            new_state["updated_at"] = now_iso()
            (post_abs / "state.json").write_text(
                json.dumps(new_state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
            old_brief = self.repo_root / task["post_dir"] / "brief.md"
            if old_brief.exists():
                shutil.copyfile(old_brief, post_abs / "brief.md")
            (post_abs / "review_log.md").write_text(
                f"# Review & Verification Log — {task.get('topic', '')}\n\n"
                f"- **Mode**: `{new_mode}` | **Lang**: `{new_lang}` (Pivoted from `{task['post_dir']}`)\n\n",
                encoding="utf-8",
            )
        else:
            state = read_state(post_abs)
            if state:
                state["lang"] = new_lang
                state["mode"] = new_mode
                if notes:
                    state["notes"] = notes
                state["stage"] = "drafting"
                state["updated_at"] = now_iso()
                try:
                    (post_abs / "state.json").write_text(
                        json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
                    )
                except Exception as exc:  # noqa: BLE001
                    self.logger.warning(f"[{task_code}] update state.json on interrupt failed: {exc}")

        if new_mode == "v2":
            (post_abs / "v2_candidates").mkdir(parents=True, exist_ok=True)

        try:
            brief_path = post_abs / "brief.md"
            if brief_path.exists():
                with brief_path.open("a", encoding="utf-8") as fh:
                    fh.write(
                        f"\n## Operator Interrupt Adjustment ({now_iso()})\n"
                        f"- Language: `{new_lang}` | Mode: `{new_mode}`\n"
                        f"- Instruction: {instr or '(language/mode switch)'}\n"
                    )
        except Exception:
            pass

        self.store.update(
            task_code,
            post_dir=new_post_rel,
            state="rewriting",
            lang=new_lang,
            mode=new_mode,
            notes=notes,
            last_error="",
        )
        changes: list[str] = []
        if new_lang != task.get("lang"):
            changes.append(f"语言 → `{new_lang}`")
        if new_mode != task.get("mode"):
            changes.append(f"模式 → `{new_mode}`")
        if cleaned:
            changes.append(f"补充要求：{cleaned[:120]}")
        change_text = "｜".join(changes) if changes else (instr[:120] or "按最新要求重跑")
        harness_name = self.harness.cfg.get("name", "gemini")
        stop_label = "已立即中止原生成进程" if killed else "已打断排队中的原任务"
        self.reply(
            ev,
            "\n".join(
                [
                    f"收到打断！{stop_label}（`{task_code}`）。",
                    f"- 调整项：{change_text}",
                    f"正在重新调用 {harness_name} 按新要求从草稿生成，完成后推送审核。",
                ]
            ),
        )
        self.submit_worker(task_code, "rewrite", cleaned or instr or None)

    def handle_continue(self, ev: dict, code: str | None) -> None:
        task = self._resolve_task(ev, code, ("interrupted", "error", "cancelled"), "可恢复")
        if not task:
            return
        if task.get("state") in ACTIVE_TASK_STATES:
            self.reply(ev, f"任务 `{task['code']}` 正在处理中，无需恢复。")
            return
        post_abs = self.repo_root / task["post_dir"]
        state = read_state(post_abs)
        if state.get("stage") == "pending_human_review":
            self.store.update(task["code"], state="pending_human_review")
            self.reply(ev, f"任务 `{task['code']}` 已处于待审核状态，正在重新推送审核。")
            self.send_review_message(task, state)
            return
        self.store.update(task["code"], state="running")
        harness_name = self.harness.cfg.get("name", "gemini")
        self.reply(
            ev,
            f"已恢复任务 `{task['code']}`（当前 stage: {state.get('stage', '-')}），继续调用 {harness_name} 生成，完成后推送审核。",
        )
        self.submit_worker(task["code"], "continue")

    def handle_cancel(self, ev: dict, code: str | None) -> None:
        task = self._resolve_task(ev, code, tuple(ACTIVE_TASK_STATES), "进行中")
        if not task:
            return
        if task.get("state") not in ACTIVE_TASK_STATES:
            self.reply(ev, f"任务 `{task['code']}` 当前状态为 `{task.get('state')}`，不在进行中。")
            return
        task_code = task["code"]
        self._bump_generation(task_code)
        self.store.update(task_code, state="cancelled")
        killed = self.harness.abort(task_code)
        stop_note = "已立即中止后台生成进程。" if killed else "已移出队列并停止跟踪。"
        self.reply(
            ev,
            "\n".join(
                [
                    f"已停止任务 `{task_code}`，{stop_note}",
                    f"你可以直接回复新要求（如 `改成英文重写`），或发 `继续` 从当前进度恢复。",
                ]
            ),
        )

    # ---------- Worker ----------

    def submit_worker(self, code: str, action: str, feedback: str | None = None) -> None:
        gen = self._bump_generation(code)

        def runner() -> None:
            with self._sem:
                if self._get_generation(code) != gen:
                    self.logger.info(f"[{code}] skipped superseded queued worker gen={gen}")
                    return
                try:
                    self._worker(code, action, feedback, gen)
                except Exception as exc:  # noqa: BLE001
                    if self._get_generation(code) != gen:
                        return
                    self.logger.error(f"[{code}] worker crashed: {exc}")
                    self.store.update(code, state="error", last_error=str(exc)[:500])
                    task = self.store.get(code)
                    if task:
                        self.notify_task(task, f"任务 `{code}` 处理异常：{exc}")

        threading.Thread(target=runner, daemon=True, name=f"worker-{code}-g{gen}").start()

    def _run_interruptible_cmd(
        self,
        cmd: list[str],
        task_code: str,
        should_stop,
        timeout: float = 360.0,
    ) -> tuple[int, str, str, bool]:
        """Run a subprocess directly in the bridge process while honoring mid-task interrupts."""
        proc = subprocess.Popen(
            cmd,
            cwd=str(self.repo_root),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        with self.harness._proc_lock:
            self.harness._procs[task_code] = proc

        out_chunks: list[str] = []
        err_chunks: list[str] = []

        def _drain(stream, bucket: list[str]) -> None:
            try:
                if stream is not None:
                    bucket.append(stream.read())
            except Exception:
                pass

        t_out = threading.Thread(target=_drain, args=(proc.stdout, out_chunks), daemon=True)
        t_err = threading.Thread(target=_drain, args=(proc.stderr, err_chunks), daemon=True)
        t_out.start()
        t_err.start()

        deadline = time.time() + timeout
        cancelled = False
        try:
            while proc.poll() is None:
                if should_stop():
                    cancelled = True
                    kill_process_tree(proc)
                    break
                if time.time() >= deadline:
                    kill_process_tree(proc)
                    return -1, "".join(out_chunks), f"panel command timed out after {int(timeout)}s", False
                time.sleep(0.5)
        finally:
            with self.harness._proc_lock:
                if self.harness._procs.get(task_code) is proc:
                    self.harness._procs.pop(task_code, None)

        t_out.join(timeout=3)
        t_err.join(timeout=3)
        rc = proc.returncode if proc.returncode is not None else -1
        return rc, "".join(out_chunks), "".join(err_chunks), cancelled

    def _run_seo_lint_for_panel(self, post_abs: Path, article_name: str, state: dict, round_num: int) -> str:
        lint_script = self.repo_root / ".agents/skills/seo-blog-workflow/scripts/seo_lint.py"
        lint_out = post_abs / f"lint_panel_r{round_num}.json"
        kw = str(state.get("primary_keyword") or "")
        lang = str(state.get("lang") or "auto")
        cmd = [
            sys.executable,
            str(lint_script),
            "--article",
            str(post_abs / article_name),
            "--lang",
            lang if lang in {"en", "zh", "auto"} else "auto",
            "--json-out",
            str(lint_out),
        ]
        if kw:
            cmd.extend(["--keyword", kw])
        try:
            subprocess.run(
                cmd,
                cwd=str(self.repo_root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
                check=False,
            )
            if lint_out.is_file():
                return lint_out.name
        except Exception as exc:  # noqa: BLE001
            self.logger.warning(f"seo_lint before panel failed: {exc}")
        return ""

    def _write_review_card(self, task: dict, post_abs: Path, state: dict) -> None:
        check_rounds = state.get("check_rounds") or []
        panel_rounds = state.get("panel_rounds") or []
        last_self = check_rounds[-1] if check_rounds else {}
        last_panel = panel_rounds[-1] if panel_rounds else {}
        latest = state.get("latest_article") or last_panel.get("article") or last_self.get("article") or "article_v1.md"
        article_path = post_abs / latest
        raw_article = article_path.read_text(encoding="utf-8", errors="replace") if article_path.is_file() else ""
        meta, _ = split_frontmatter(raw_article)
        title = meta.get("title") or task.get("topic") or task["code"]
        j_scores = last_panel.get("scores") or {}
        score_detail = ", ".join(f"{k}: {v}" for k, v in j_scores.items()) if j_scores else "-"
        lines = [
            f"# Review Card — {title}",
            "",
            f"- **Task Code**: `{task['code']}`",
            f"- **Latest Article**: `{latest}`",
            f"- **Primary Keyword**: `{meta.get('primary_keyword') or state.get('primary_keyword') or task.get('keyword')}`",
            f"- **Meta Title**: {meta.get('meta_title') or title}",
            f"- **Meta Description**: {meta.get('meta_description') or '-'}",
            f"- **Gemini Self-Score**: {last_self.get('score', '-')} / 100 ({len(check_rounds)} round(s))",
            f"- **Cross-Review Panel**: {score_detail} → **Avg {last_panel.get('avg_score', '-')} / 100** ({len(panel_rounds)} round(s))",
            "",
        ]
        try:
            (post_abs / "review_card.md").write_text("\n".join(lines), encoding="utf-8")
        except Exception:
            pass

    def _fail_task(self, code: str, task: dict, action: str, error: str) -> None:
        self.logger.error(f"[{code}] {action} failed: {error}")
        self.store.update(code, state="error", last_error=error[:500])
        self.notify_task(
            task,
            "\n".join(
                [
                    f"任务 `{code}` 处理失败：{error[:400]}",
                    f"请检查日志 `.runtime/feishu_bridge.log`；修复后直接发 `继续` 或 `重写` 即可重试。",
                ]
            ),
        )

    def _worker(self, code: str, action: str, feedback: str | None = None, gen: int = 0) -> None:
        if self._get_generation(code) != gen:
            return
        task = self.store.get(code)
        if not task or task.get("state") == "cancelled":
            return
        self.store.update(code, state="running", last_error="")
        post_abs = self.repo_root / task["post_dir"]

        def is_superseded() -> bool:
            if self._get_generation(code) != gen:
                return True
            cur = self.store.get(code)
            return bool(cur and cur.get("state") == "cancelled")

        # Stage 1: Gemini (100% sandbox-local, zero approval popups!) -> reaches stage='panel_reviewing'
        state = read_state(post_abs)
        skip_stage1 = (
            action == "continue"
            and state.get("stage") == "panel_reviewing"
            and bool(state.get("latest_article"))
            and (post_abs / str(state.get("latest_article"))).is_file()
        )

        if not skip_stage1:
            if action == "run":
                prompt = build_run_prompt(task)
            elif action == "revise":
                prompt = build_revise_prompt(task, feedback or "")
            elif action == "rewrite":
                # Reset panel_rounds on clean rewrite
                if state:
                    state["panel_rounds"] = []
                    state["updated_at"] = now_iso()
                    try:
                        (post_abs / "state.json").write_text(
                            json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
                        )
                    except Exception:
                        pass
                prompt = build_rewrite_prompt(task, feedback or "")
            elif action == "continue":
                prompt = build_continue_prompt(task, post_abs)
            else:
                raise ValueError(f"unknown action: {action}")

            ok, info = self.harness.dispatch(
                prompt,
                post_abs,
                ("panel_reviewing", "pending_human_review"),
                code,
                should_stop=is_superseded,
            )
            if is_superseded():
                self.logger.info(f"[{code}] worker gen={gen} superseded/cancelled during Stage 1")
                return
            if not ok:
                if isinstance(info, dict) and info.get("cancelled"):
                    return
                err = str(info.get("error") if isinstance(info, dict) else info)
                if isinstance(info, dict) and info.get("detail"):
                    err += f" | {info['detail']}"
                self._fail_task(code, task, action, err)
                return

        # Stage 2: Bridge directly orchestrates Codex + DeepSeek cross-review (outside sandbox, ZERO popups!)
        state = read_state(post_abs)
        existing_panel = state.get("panel_rounds") or []
        max_panel_rounds = 3 if action != "revise" else len(existing_panel) + 2
        start_round = len(existing_panel) + 1
        panel_script = self.repo_root / ".agents/skills/seo-blog-workflow/scripts/panel_review.py"

        if state.get("stage") != "pending_human_review":
            self_score = state.get("self_score")
            self_note = f"（Gemini 自评 {self_score} 分）" if self_score is not None else ""
            self.notify_task(
                task,
                f"✅ `{code}` 初稿已就绪{self_note}，正在由后台自动调用 **Codex + DeepSeek** 进行第 {start_round} 轮交叉评审...",
            )

            for r in range(start_round, max_panel_rounds + 1):
                if is_superseded():
                    return
                state = read_state(post_abs)
                latest_art = str(state.get("latest_article") or "article_v1.md")
                if not (post_abs / latest_art).is_file():
                    self._fail_task(code, task, action, f"latest article missing before panel round {r}: {latest_art}")
                    return

                lint_file = self._run_seo_lint_for_panel(post_abs, latest_art, state, r)
                cmd = [
                    sys.executable,
                    str(panel_script),
                    "--post-dir",
                    str(post_abs),
                    "--article",
                    latest_art,
                    "--round",
                    str(r),
                ]
                if lint_file:
                    cmd.extend(["--lint-json", lint_file])

                self.logger.info(f"[{code}] running bridge-owned panel_review round={r} article={latest_art}")
                rc, stdout, stderr, cancelled = self._run_interruptible_cmd(cmd, code, is_superseded, timeout=360.0)
                if cancelled or is_superseded():
                    self.logger.info(f"[{code}] panel round {r} cancelled by user interrupt")
                    return

                panel_data: dict = {}
                try:
                    panel_data = json.loads(stdout.strip())
                except Exception:
                    pjson = post_abs / f"panel_review_r{r}.json"
                    if pjson.is_file():
                        panel_data = json.loads(pjson.read_text(encoding="utf-8"))

                if not panel_data:
                    self._fail_task(
                        code,
                        task,
                        action,
                        f"panel_review.py round {r} returned invalid output (rc={rc}): {(stderr or stdout)[:350]}",
                    )
                    return

                next_action = panel_data.get("next_action")
                avg_s = panel_data.get("avg_score", 0)
                judges = panel_data.get("judges") or {}
                j_summary = " + ".join(
                    f"{k.capitalize()} {v.get('score') if v.get('ok') else 'ERR'}" for k, v in judges.items()
                )
                self.logger.info(
                    f"[{code}] panel round {r} finished: {j_summary} | avg={avg_s} | next={next_action}"
                )

                if next_action == "judge_error":
                    errs = [f"{k}: {v.get('error')}" for k, v in judges.items() if not v.get("ok")]
                    self._fail_task(code, task, action, f"评委调用失败（{'; '.join(errs)}）")
                    return

                if next_action == "proceed_to_human_review" or r >= max_panel_rounds:
                    break

                # avg < 85 and r < max_panel_rounds -> send concrete feedback back to Gemini (100% sandboxed, zero popups!)
                self.notify_task(
                    task,
                    f"📝 `{code}` 第 {r} 轮交叉评审：{j_summary} → **均分 {avg_s}**（门槛 85），正在让 Gemini 按评委意见自动改稿（进入第 {r + 1} 轮）...",
                )
                next_article = f"article_panel_r{r + 1}.md"
                # Move stage back to 'writing' so waiting for 'panel_reviewing' catches the NEW revision!
                try:
                    self.run_state_tool("transition", "--post-dir", str(post_abs), "--stage", "writing")
                except Exception:
                    pass
                revise_prompt = build_panel_revise_prompt(task, post_abs, r, latest_art, next_article)
                ok, info = self.harness.dispatch(
                    revise_prompt,
                    post_abs,
                    ("panel_reviewing", "pending_human_review"),
                    code,
                    should_stop=is_superseded,
                )
                if is_superseded():
                    return
                if not ok:
                    if isinstance(info, dict) and info.get("cancelled"):
                        return
                    err = str(info.get("error") if isinstance(info, dict) else info)
                    self._fail_task(code, task, f"panel_revise_r{r + 1}", err)
                    return

        if is_superseded():
            return

        # Ensure stage == pending_human_review and review_card.md exists, then deliver Feishu Cloud Doc!
        state = read_state(post_abs)
        if state.get("stage") != "pending_human_review":
            try:
                self.run_state_tool("transition", "--post-dir", str(post_abs), "--stage", "pending_human_review")
            except Exception:
                pass
            state = read_state(post_abs)
        self._write_review_card(task, post_abs, state)
        self.store.update(code, state="pending_human_review", last_error="")
        self.send_review_message(task, state)

    def send_review_message(self, task: dict, state: dict) -> None:
        code = task["code"]
        post_abs = self.repo_root / task["post_dir"]
        check_rounds = state.get("check_rounds") or []
        panel_rounds = state.get("panel_rounds") or []
        last_self = check_rounds[-1] if check_rounds else {}
        last_panel = panel_rounds[-1] if panel_rounds else {}
        latest = state.get("latest_article") or last_panel.get("article") or last_self.get("article") or "article_v1.md"
        article_path = post_abs / latest

        raw_article = article_path.read_text(encoding="utf-8", errors="replace") if article_path.is_file() else ""
        meta, body = split_frontmatter(raw_article)
        doc_title = meta.get("title") or task.get("topic") or f"SEO Blog {code}"

        # Build score summary lines (Gemini self >= 80 -> Codex + DeepSeek avg >= 85)
        score_lines: list[str] = []
        if last_self:
            score_lines.append(
                f"- **Gemini 自评**：{last_self.get('score')} / 100（共 {len(check_rounds)} 轮，lint blockers: {last_self.get('lint_blockers', 0)}）"
            )
        if last_panel:
            j_scores = last_panel.get("scores") or {}
            j_parts = [f"{k.capitalize()} **{v}** 分" for k, v in j_scores.items()]
            avg_s = last_panel.get("avg_score", "-")
            verdict = "达标 ≥85" if last_panel.get("passed") else "已达最大轮次（请人工把关）"
            score_lines.append(
                f"- **跨模型交叉评审**（第 {len(panel_rounds)} 轮）：{' + '.join(j_parts)} → **均分 {avg_s} / 100**（{verdict}）"
            )
        elif not score_lines:
            score_lines.append("- 质检记录：见本地 review_log.md")

        # 1. Create an editable Feishu Cloud Doc (docx) and grant edit permission to the user!
        doc_url = ""
        doc_token = ""
        doc_err = ""
        perm_note = ""
        if raw_article.strip():
            meta_callout_lines = [
                f"> **SEO 元数据（发布用）**",
                f"> - 主关键词：{meta.get('primary_keyword') or state.get('primary_keyword') or task.get('keyword')}",
                f"> - Meta Title：{meta.get('meta_title') or doc_title}",
                f"> - Meta Description：{meta.get('meta_description') or '-'}",
                f"> - URL Slug：`{meta.get('slug') or state.get('slug') or '-'}`",
                "",
            ]
            doc_md = "\n".join(meta_callout_lines) + body
            try:
                doc_res = create_doc_markdown(
                    self.lark_bin,
                    doc_title[:100],
                    doc_md,
                    cwd=self.repo_root,
                )
                doc_url = doc_res.get("doc_url") or ""
                doc_token = doc_res.get("doc_token") or ""
                target_doc = doc_url or doc_token
                if target_doc:
                    sender_id = task.get("sender_id") or ""
                    chat_id = task.get("chat_id") or ""
                    granted: list[str] = []
                    if sender_id:
                        try:
                            g = grant_doc_edit_permission(
                                self.lark_bin,
                                target_doc,
                                sender_id,
                                member_type="openid",
                                cwd=self.repo_root,
                            )
                            granted.append(f"已为你开通编辑权限({g.get('perm')})")
                        except Exception as pexc:  # noqa: BLE001
                            self.logger.warning(f"[{code}] grant user edit permission failed: {pexc}")
                            granted.append(f"开通编辑权限失败（需补 `drive:drive` 权限）")
                    if chat_id and task.get("chat_type") == "group":
                        try:
                            grant_doc_edit_permission(
                                self.lark_bin,
                                target_doc,
                                chat_id,
                                member_type="openchat",
                                cwd=self.repo_root,
                            )
                        except Exception:
                            pass
                    perm_note = "｜".join(granted)
                    # Persist doc_url to state.json & task store
                    state.setdefault("feishu", {})["enabled"] = True
                    state["feishu"]["doc_url"] = doc_url
                    state["feishu"]["doc_token"] = doc_token
                    state["updated_at"] = now_iso()
                    try:
                        (post_abs / "state.json").write_text(
                            json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
                        )
                    except Exception:
                        pass
                    self.store.update(code, doc_url=doc_url, doc_token=doc_token)
            except Exception as exc:  # noqa: BLE001
                doc_err = str(exc)
                self.logger.error(f"[{code}] create_doc_markdown failed: {doc_err}")

        # 2. Send clean summary + clickable Feishu Cloud Doc link directly in chat
        header_lines = [
            f"**初稿已通过多模型交叉评审，请审阅（`{code}`）**",
            f"- 标题：{doc_title}",
            f"- 主关键词：`{meta.get('primary_keyword') or state.get('primary_keyword') or task.get('keyword')}`｜语言：`{state.get('lang') or task.get('lang')}`",
            *score_lines,
        ]
        if doc_url:
            header_lines.extend(
                [
                    "",
                    f"📝 **飞书云文档（可直接打开并在线编辑）**：[{doc_title}]({doc_url})",
                    *([f"   （{perm_note}）"] if perm_note else []),
                ]
            )
        else:
            scope_hint = ""
            m_url = re.search(r"https://open\.feishu\.cn/page/scope-apply[^\s\"']+", doc_err)
            if m_url:
                scope_hint = f"\n   👉 点此一键开通飞书云文档权限并发布新版本：{m_url.group(0)}"
            header_lines.extend(
                [
                    "",
                    f"⚠️ 暂未生成飞书云文档（原因：应用尚未开通 `docx:document` / `docx:document:create` / `drive:drive` 权限），下面已直接把**完整正文**发在聊天里供你阅读：{scope_hint}",
                ]
            )

        header_lines.extend(
            [
                "",
                "**审稿方式（直接说大白话即可）**：",
                "- 满意定稿：`通过` / `没问题，就这版吧`（若你在云文档里直接改过，通过时会自动同步回本地终稿）",
                "- 提修改意见：直接发你的意见，如 `标题再高级一点，补充 6061 铝合金参数`",
                "- 换方向/换语言：`改成英文版重写`",
            ]
        )
        self.notify_task(task, "\n".join(header_lines))

        # 3. If cloud doc wasn't created (or user wants immediate inline readability), send full readable article directly in chat!
        if (not doc_url) and body.strip():
            chunks = chunk_markdown_for_chat(body, max_chars=3400)
            total = len(chunks)
            for idx, chunk in enumerate(chunks, start=1):
                prefix = f"**【正文全文 {idx}/{total}】**\n\n" if total > 1 else "**【正文全文】**\n\n"
                self.notify_task(task, prefix + chunk)

    # ---------- State tool ----------

    def run_state_tool(self, *args: str) -> str:
        script = self.repo_root / ".agents/skills/seo-blog-workflow/scripts/state_tool.py"
        proc = subprocess.run(
            [sys.executable, str(script), *args],
            cwd=str(self.repo_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
        if proc.returncode != 0:
            raise RuntimeError((proc.stderr or proc.stdout or "").strip()[:500])
        return proc.stdout

    # ---------- Event source ----------

    def _terminate_event_proc(self) -> None:
        with self._event_lock:
            proc = self._event_proc
        if proc and proc.poll() is None:
            try:
                if proc.stdin:
                    proc.stdin.close()
            except Exception:
                pass
            try:
                proc.terminate()
            except Exception:
                pass

    def stop(self) -> None:
        self._stop.set()
        self._terminate_event_proc()

    def recover_tasks(self) -> None:
        """Handle tasks left active after a previous bridge interruption."""
        for task in self.store.all():
            if task.get("state") not in ACTIVE_TASK_STATES:
                continue
            code = task["code"]
            post_abs = self.repo_root / task["post_dir"]
            state = read_state(post_abs)
            if state.get("stage") == "pending_human_review":
                self.logger.info(f"[{code}] recovered: already pending_human_review")
                self.store.update(code, state="pending_human_review", last_error="")
                self.send_review_message(task, state)
                continue
            self.logger.warning(
                f"[{code}] recovered interrupted task (stage={state.get('stage', '-')})"
            )
            self.store.update(code, state="interrupted", last_error="bridge interrupted while task was running")
            self.notify_task(
                task,
                "\n".join(
                    [
                        f"检测到任务 `{code}` 在上次运行中断时尚未完成（当前 stage: `{state.get('stage', '-')}`）。",
                        f"- 回复 `继续 {code}` 从中断处继续",
                        f"- 回复 `重写 {code}` 重新生成（可加语言，如 `重写 {code} 英文`）",
                        f"- 回复 `取消 {code}` 放弃该任务",
                    ]
                ),
            )

    def run_forever(self) -> None:
        self.recover_tasks()
        cmd = [self.lark_bin, "event", "consume", "im.message.receive_v1", "--as", "bot"]
        backoff = 2.0
        while not self._stop.is_set():
            self.logger.info("starting event listener: " + " ".join(cmd))
            try:
                proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                )
            except Exception as exc:  # noqa: BLE001
                self.logger.error(f"failed to start event listener: {exc}")
                time.sleep(5)
                continue

            with self._event_lock:
                self._event_proc = proc

            def read_stderr(p=proc) -> None:
                try:
                    assert p.stderr is not None
                    for line in p.stderr:
                        line = line.rstrip()
                        if line:
                            self.logger.info(f"[lark] {line}")
                except Exception:  # noqa: BLE001
                    pass

            threading.Thread(target=read_stderr, daemon=True, name="lark-stderr").start()

            try:
                assert proc.stdout is not None
                for line in proc.stdout:
                    if self._stop.is_set():
                        break
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        ev = json.loads(line)
                    except json.JSONDecodeError:
                        self.logger.warning(f"non-json line from event listener: {line[:200]}")
                        continue
                    if not isinstance(ev, dict):
                        continue
                    try:
                        self.handle_event(ev)
                    except Exception as exc:  # noqa: BLE001
                        self.logger.error(f"handle_event error: {exc}")
            except Exception as exc:  # noqa: BLE001
                self.logger.error(f"event stdout reader error: {exc}")
            finally:
                try:
                    if proc.stdin:
                        proc.stdin.close()
                except Exception:
                    pass
                try:
                    if proc.poll() is None:
                        proc.terminate()
                    proc.wait(timeout=5)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                with self._event_lock:
                    if self._event_proc is proc:
                        self._event_proc = None

            if self._stop.is_set():
                break
            rc = proc.returncode
            self.logger.warning(f"event listener exited rc={rc}; restarting in {backoff:.0f}s")
            time.sleep(backoff)
            backoff = min(backoff * 2, 30.0)


# ---------- Prompts ----------


def build_run_prompt(task: dict) -> str:
    return "\n".join(
        [
            "你正在 D:/blog 仓库中作为主控模型（Gemini）执行 SEO 博客工作流的「阶段 A：起草与自评」，全程只在沙箱内完成（严禁调用 panel_review.py 或访问外网，Codex + DeepSeek 评审将由后台桥接自动接管），中途不要向用户提问。",
            "",
            "1. 先阅读技能与规范：.agents/skills/seo-blog-workflow/SKILL.md、references/brand-voice.md、references/seo-rubric.md、references/prompts-v1.md。",
            "2. 本次任务信息：",
            f"   - 任务编号：{task.get('code')}",
            f"   - 文章目录：{task.get('post_dir')}",
            f"   - 语言：{task.get('lang')}",
            f"   - 选题：{task.get('topic')}",
            f"   - 初始关键词：{task.get('keyword')}",
            *([f"   - 额外要求：{task.get('notes')}"] if task.get("notes") else []),
            "3. **严格执行阶段 A（Gemini 起草与自评，门槛 ≥ 80 分，最多 3 轮）**：",
            "   - 如初始关键词是口语长句，先用 state_tool.py set-meta 提炼成真正可搜索的 SEO 主关键词；",
            "   - 产出 draft.md 与初稿 article_v1.md（带完整 YAML Frontmatter，不要编造未经核实的数据/百分比，缺真实数据用 [DATA_NEEDED: ...] 标出）；",
            "   - 每轮必须跑 seo_lint.py（0 blocker）并按 seo-rubric.md 严格自评，用：",
            "     `python .agents/skills/seo-blog-workflow/scripts/state_tool.py record-check --post-dir <post_dir> --stage-type self --round <r> --article <file> --score <score> --lint-blockers <b_cnt> --passed <true|false> --summary <...>`",
            "   - 直到 **Gemini 自评 ≥ 80 分且 lint blockers == 0**（或满 3 轮）；",
            "4. **交接退出**：",
            "   - **不要运行 panel_review.py**（桥接服务会自动执行 Codex + DeepSeek 评审）；",
            f"   - 确保 {task.get('post_dir')}/state.json 的 stage 为 `panel_reviewing` 且 latest_article 指向最新稿件，然后直接结束。",
        ]
    )


def build_panel_revise_prompt(
    task: dict,
    post_dir: Path,
    panel_round: int,
    prev_article: str,
    next_article: str,
) -> str:
    return "\n".join(
        [
            "你正在 D:/blog 仓库中作为主控模型（Gemini）根据 Codex 与 DeepSeek 双评委的交叉评审意见修改博客稿件，全程只在沙箱内完成（严禁调用 panel_review.py，改完后后台桥接会自动跑下一轮评审），中途不要向用户提问。",
            "",
            f"- 任务编号：{task.get('code')}",
            f"- 文章目录：{task.get('post_dir')}",
            f"- 当前版本：`{prev_article}` → 请产出新版本：`{next_article}`（不要覆盖旧版）",
            f"- 双评委详细评审报告：`{task.get('post_dir')}/panel_review_r{panel_round}.json` 与 `review_log.md`",
            "",
            "请严格执行以下 4 步：",
            f"1. 读取 `{task.get('post_dir')}/panel_review_r{panel_round}.json` 与 `{prev_article}`，逐条消化 Codex 和 DeepSeek 指出的所有 high / medium 问题；",
            f"2. 在保留原稿优点的前提下，产出高质量修订版 `{task.get('post_dir')}/{next_article}`（保留完整 YAML Frontmatter，绝不编造统计百分比或虚假案例）；",
            f"3. 运行 `python .agents/skills/seo-blog-workflow/scripts/seo_lint.py --article \"{task.get('post_dir')}/{next_article}\" --lang {task.get('lang') or 'auto'}` 确保 blockers == 0；",
            f"4. 运行 `python .agents/skills/seo-blog-workflow/scripts/state_tool.py transition --post-dir \"{task.get('post_dir')}\" --stage panel_reviewing --latest-article \"{next_article}\"`，完成后直接结束（不要调用 panel_review.py）。",
        ]
    )


def build_revise_prompt(task: dict, feedback: str) -> str:
    return "\n".join(
        [
            "你正在 D:/blog 仓库中作为主控模型（Gemini）根据用户在飞书提出的人工审核意见修订 SEO 博客，全程只在沙箱内完成（不要调用 panel_review.py，后台桥接会自动复核），中途不要向用户提问。",
            "请阅读 .agents/skills/seo-blog-workflow/SKILL.md 与 references/ 下的品牌与评分规则。",
            "",
            f"- 任务编号：{task.get('code')}",
            f"- 文章目录：{task.get('post_dir')}",
            f"- 语言：{task.get('lang')}｜关键词：{task.get('keyword')}",
            "",
            "用户在飞书提出的修改意见（必须逐条落实）：",
            feedback,
            "",
            "执行步骤：",
            "1. 读取该目录下 state.json、review_log.md 与当前最新稿件；",
            "2. 产出修订稿 article_human_rN.md（N 从 1 递增，不覆盖旧稿），保留已达标内容；",
            "3. 运行 seo_lint.py 确保 blockers == 0，并在 review_log.md 记录本次修改摘要；",
            "4. 用 `state_tool.py transition --post-dir <post_dir> --stage panel_reviewing --latest-article article_human_rN.md` 交接给后台桥接做 Codex+DeepSeek 复核，然后直接结束。",
        ]
    )


def build_rewrite_prompt(task: dict, instructions: str = "") -> str:
    extra_lines = []
    if task.get("notes"):
        extra_lines.append(f"- 额外要求：{task.get('notes')}")
    if instructions:
        extra_lines.append(f"- 本次重写/打断调整要求：{instructions}")
    return "\n".join(
        [
            "你正在 D:/blog 仓库中作为主控模型（Gemini）按新要求重新执行 SEO 博客的「阶段 A：起草与自评」，全程只在沙箱内完成（不要调用 panel_review.py，后台桥接会自动接管 Codex + DeepSeek 评审），中途不要向用户提问。",
            "请阅读并严格执行：.agents/skills/seo-blog-workflow/SKILL.md 及 references/ 下的规则与模板。",
            "",
            f"- 任务编号：{task.get('code')}",
            f"- 文章目录：{task.get('post_dir')}",
            f"- 语言：{task.get('lang')}（必须严格按该语言写作，例如 en 则全篇英文）",
            f"- 选题：{task.get('topic')}",
            f"- 初始关键词：{task.get('keyword')}",
            *extra_lines,
            "",
            "请从草稿阶段重新开始：",
            "1. 提炼对应语言的精准 SEO 主关键词并用 state_tool.py set-meta 保存；",
            "2. 完成 draft.md 与正文初稿，执行 Gemini 自评（`state_tool.py record-check --stage-type self ...`，达 ≥ 80 分且 lint 0 blocker，最多 3 轮）；",
            "3. 确保 state.json 的 stage 为 `panel_reviewing` 且 latest_article 指向最新稿件，然后直接结束（不要调用 panel_review.py）。",
        ]
    )


def build_continue_prompt(task: dict, post_dir: Path) -> str:
    state = read_state(post_dir)
    rounds = state.get("check_rounds") or []
    notes = task.get("notes") or state.get("notes") or ""
    return "\n".join(
        [
            "你正在 D:/blog 仓库中恢复一个被中断的 SEO 博客任务的「阶段 A：起草与自评」，全程只在沙箱内完成（不要调用 panel_review.py，后台桥接会自动接管 Codex + DeepSeek 评审），中途不要向用户提问。",
            "请阅读并严格执行：.agents/skills/seo-blog-workflow/SKILL.md 及 references/ 下的规则与模板。",
            "",
            f"- 任务编号：{task.get('code')}",
            f"- 文章目录：{task.get('post_dir')}",
            f"- 语言：{task.get('lang') or state.get('lang')}｜关键词：{task.get('keyword')}",
            f"- 选题：{task.get('topic')}",
            *([f"- 额外要求：{notes}"] if notes else []),
            f"- 当前 state.json：stage={state.get('stage', '-')}，latest_article={state.get('latest_article')}，"
            f"已完成自检轮次={len(rounds)}",
            "",
            "请先检查该文章目录已有文件，不要重做已完成步骤：",
            "1. 若尚无 draft.md 或正文，补齐草稿与正文；",
            "2. 完成 Gemini 自评（`state_tool.py record-check --stage-type self ...`，达 ≥ 80 分且 lint 0 blocker）；",
            "3. 确保 state.json 的 stage 为 `panel_reviewing` 且 latest_article 指向最新稿件，然后直接结束（不要调用 panel_review.py）。",
        ]
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Feishu bot bridge for seo-blog-workflow")
    parser.add_argument("--config", default="", help="Path to config/feishu.json (default: <repo>/config/feishu.json)")
    parser.add_argument("--repo-root", default="", help="Repo root (default: auto-detect D:\\blog)")
    parser.add_argument("--parse", default="", help="Only parse a text command and print JSON (debug helper)")
    parser.add_argument(
        "--parse-state",
        default="idle",
        choices=["idle", "running", "pending_human_review", "interrupted"],
        help="Simulated chat task state when using --parse",
    )
    args = parser.parse_args()

    repo_root = get_repo_root(args.repo_root or None)
    config_path = Path(args.config) if args.config else repo_root / "config" / "feishu.json"

    if args.parse:
        mock_tasks = []
        if args.parse_state != "idle":
            mock_tasks = [
                {
                    "code": "T-20261219-01",
                    "topic": "圣诞节高端定制帐篷",
                    "state": args.parse_state,
                    "lang": "zh",
                    "mode": "v1",
                    "updated_at": now_iso(),
                }
            ]
        routed = route_intent(args.parse, mock_tasks, repo_root=str(repo_root))
        routed["text"] = args.parse
        routed["simulated_state"] = args.parse_state
        print(json.dumps(routed, ensure_ascii=False, indent=2))
        return 0

    try:
        config = load_config(config_path)
        bridge = FeishuBridge(config, repo_root, config_path)
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1

    try:
        auth = auth_status(bridge.lark_bin)
        identities = auth.get("identities") if isinstance(auth.get("identities"), dict) else {}
        bot_info = identities.get("bot") or auth.get("bot") or {}
        bot_ok = bool(bot_info.get("available")) if isinstance(bot_info, dict) else True
        if not bot_ok:
            bridge.logger.warning(f"bot identity not ready: {json.dumps(auth, ensure_ascii=False)[:300]}")
    except Exception as exc:  # noqa: BLE001
        bridge.logger.warning(f"auth status check failed: {exc}")

    if not (config.get("allow_all") or config.get("allowed_senders") or config.get("allowed_chats")):
        bridge.logger.warning("allowed_senders/allowed_chats is empty; all incoming messages will be ignored.")

    def handle_signal(_signum, _frame) -> None:
        active = [
            t["code"] for t in bridge.store.all() if t.get("state") in ACTIVE_TASK_STATES
        ]
        if active:
            bridge.logger.info(
                f"shutdown signal received; active tasks persisted: {active}. "
                "Restart bridge and send `继续 <code>` to recover."
            )
        else:
            bridge.logger.info("shutdown signal received")
        bridge.stop()

    signal.signal(signal.SIGINT, handle_signal)
    try:
        signal.signal(signal.SIGTERM, handle_signal)
    except Exception:
        pass

    lock_rel = (config.get("paths") or {}).get("lock_file") or ".runtime/feishu_bridge.lock"
    instance_lock = SingleInstanceLock(repo_root / lock_rel)
    try:
        instance_lock.acquire()
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1

    bridge.logger.info(f"bridge started (repo_root={repo_root}, config={config_path}, pid={os.getpid()})")
    try:
        bridge.run_forever()
    except KeyboardInterrupt:
        bridge.stop()
    finally:
        instance_lock.release()
    bridge.logger.info("bridge stopped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
