#!/usr/bin/env python3
"""Hybrid natural-language intent router for Feishu SEO blog bot.

Combines:
1. Fast deterministic command & conversational patterns (0 ms).
2. Context-aware conversational heuristics (knows running vs pending_human_review tasks).
3. Optional LLM JSON classifier fallback (via configured CLI such as `gemini`) for ambiguous text.

Standard library only.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from typing import Any

TASK_CODE_RE = re.compile(r"\b(T-\d{8}-\d{2})\b", re.I)
MODE_V2_RE = re.compile(r"(v2|Ｖ2|三个助手|三助手|多模型|互评|精品模式)", re.I)
MODE_V1_RE = re.compile(r"(v1|Ｖ1|单助手|快速模式)", re.I)

HELP_RE = re.compile(r"^(?:帮助|怎么用|使用说明|有哪些命令|指令|help|\?|？)\s*$", re.I)
STATUS_RE = re.compile(
    r"^(?:状态|任务|任务列表|列表|进度|进度怎么样|进度如何|好了没|写完了吗|写好了吗|到哪一步了|到哪步了|在干嘛|跑完了吗|status|list)\s*[?？!！。]*$",
    re.I,
)

EXACT_CONTINUE_RE = re.compile(
    r"^(?:继续|恢复|接着跑|接着写|继续跑|继续刚才|continue|resume)\s*(T-\d{8}-\d{2})?\s*[。.!！]*$",
    re.I,
)
EXACT_CANCEL_RE = re.compile(
    r"^(?:取消|停止|停掉|先停掉|先停一下|暂停|别写了|先别写了|算了|算了不要了|不要了|不写了|先停|停|cancel|stop|abort)"
    r"(?:吧|了|呀|啊|哈|一下)?"
    r"\s*(T-\d{8}-\d{2})?\s*[。.!！]*$",
    re.I,
)
EXACT_APPROVE_RE = re.compile(
    r"^(?:通过|同意|定稿|审核通过|approve|approved|lgtm|ok|okay|没问题|可以|挺好的|很好|不错|行|就这版吧|就用这版|发吧|可以发|过|过了|👍|✅)"
    r"(?:[，,。!！\s]*(?:通过|定稿|就这版吧?|就用这版吧?|发吧|可以发|没问题|ok|过了|谢谢|辛苦了?))*"
    r"\s*(T-\d{8}-\d{2})?\s*[。.!！👍✅]*$",
    re.I,
)
APPROVE_BLOCKER_WORDS_RE = re.compile(
    r"(但是|不过|就是|除了|只是|稍微|再|改|加|删|减|换|补|调整|优化|缩短|拉长|重写|重来|英文|英语|中文|太长|太短|太泛|不够|缺点|(?<![没无])问题|意见|建议|but|except|change|add|remove|revise|rewrite)",
    re.I,
)

EXACT_REWRITE_RE = re.compile(
    r"^(?:重写|重新生成|重新写|重来|重新来|换个角度重写|全删了重写|rewrite|redo)\s*(T-\d{8}-\d{2})?\s*[：:\-，,]?\s*(.*)$",
    re.I | re.S,
)
EXACT_REVISE_RE = re.compile(
    r"^(?:修改|调整|改一下|帮我改|微调|润色|优化一下|revise|edit)\s*[：:\s]*(T-\d{8}-\d{2})?\s*[：:\-，,]?\s*(.*)$",
    re.I | re.S,
)

INTERRUPT_PREFIX_RE = re.compile(
    r"^(?:打断一下|打断|先打断|停一下|等一下|等等|先等等|先停一下|先别写|先别跑|先停|暂停一下|换一下|改一下|interrupt|hold on|wait)\s*[，,：:、\s]*(.*)$",
    re.I | re.S,
)
STOP_ONLY_RE = re.compile(
    r"^(?:先停|停掉|停吧|掉吧|停|别写了|不写了|算了|不要了|取消|停止|stop|cancel)?(?:吧|了|呀|啊)?\s*[。.!！]*$",
    re.I,
)

NEW_TASK_PATTERNS = [
    r"^(?:请|麻烦|再)?\s*(?:帮我)?\s*(?:跑|写|生成|来|做|出|创作)\s*(?:一篇|一个|1\s*篇|一份)?\s*(?:新的)?\s*(?:关于)?\s*(.+?)\s*(?:的)?\s*(?:seo\s*)?(?:博客|文章|blog|post)(?:文章)?\s*(?:[，,。;；:：]\s*(.+))?$",
    r"^(?:我想|我要|帮我|麻烦|请|再)?\s*(?:写|出|跑|做|来|生成)\s*(?:一篇|一个|1\s*篇|一份)\s*(.+?)\s*[。.!！?？]?$",
    r"^(?:please\s+|help\s+me\s+)?(?:write|draft|create|generate|produce|run)\s+(?:a\s+|an\s+|another\s+)?(?:seo\s+)?(?:blog\s+post|blog|article)\s+(?:about|on|for)\s+(.+?)\s*[.!?]?$",
]

ACTIVE_STATES = {"queued", "running", "revising", "rewriting"}


def extract_task_code(text: str) -> str | None:
    m = TASK_CODE_RE.search(text or "")
    return m.group(1).upper() if m else None


def extract_modifiers(text: str) -> tuple[str | None, str | None, str]:
    """Extract optional lang ('en'|'zh'), mode ('v1'|'v2'), and remaining cleaned text."""
    work = (text or "").strip()
    lang: str | None = None
    mode: str | None = None

    if MODE_V2_RE.search(work):
        mode = "v2"
        work = MODE_V2_RE.sub(" ", work)
    elif MODE_V1_RE.search(work):
        mode = "v1"
        work = MODE_V1_RE.sub(" ", work)

    m_lang = re.search(r"(?:语言|lang)\s*[:：]\s*(en|zh|中文|英文|英语)", work, re.I)
    if m_lang:
        val = m_lang.group(1).lower()
        lang = "en" if val in {"en", "英文", "英语"} else "zh"
        work = work[: m_lang.start()] + " " + work[m_lang.end() :]
    elif re.search(r"(?:改为|改成|换成|用|写|出|要|来)?\s*(?:英文|英语|english)(?:文章|博客|版|稿)?", work, re.I):
        lang = "en"
        work = re.sub(
            r"(?:改为|改成|换成|用)?\s*(?:全)?(?:英文|英语|english)(?:文章|博客|版本|版|稿)?",
            " ",
            work,
            flags=re.I,
        )
    elif re.search(r"(?:改为|改成|换成|用|写|出|要|来)?\s*(?:中文|汉语|chinese)(?:文章|博客|版|稿)?", work, re.I):
        lang = "zh"
        work = re.sub(
            r"(?:改为|改成|换成|用)?\s*(?:全)?(?:中文|汉语|chinese)(?:文章|博客|版本|版|稿)?",
            " ",
            work,
            flags=re.I,
        )

    work = re.sub(r"\s+", " ", work).strip(" ，,：:。;；-—")
    return lang, mode, work


def parse_new_task(text: str) -> dict[str, Any] | None:
    """Parse free-form blog creation request into topic/keyword/mode/lang/notes."""
    raw = (text or "").strip()
    if not raw:
        return None

    mode = "v2" if MODE_V2_RE.search(raw) else "v1"
    keyword = ""
    lang = "auto"
    work = raw

    m = re.search(r"(?:关键词|keyword)\s*[:：]\s*([^\n]+)", work, re.I)
    if m:
        keyword = re.split(r"\s+(?:语言|lang)\s*[:：]", m.group(1), maxsplit=1, flags=re.I)[0]
        keyword = keyword.strip().strip("\"'“”‘’")
        end_pos = m.start(1) + len(keyword)
        work = (work[: m.start()] + " " + work[end_pos:]).strip()

    m = re.search(r"(?:语言|lang)\s*[:：]\s*(en|zh|中文|英文|英语)", work, re.I)
    if m:
        val = m.group(1).strip()
        lang_map = {"中文": "zh", "英文": "en", "英语": "en", "zh": "zh", "en": "en"}
        lang = lang_map.get(val.lower() if val.isascii() else val, "auto")
        work = (work[: m.start()] + " " + work[m.end() :]).strip()
    elif re.search(r"(?:用)?(?:英文|英语)(?:写|版|文章|博客)?", work):
        lang = "en"
        work = re.sub(r"(?:用)?(?:英文|英语)(?:版)?", "", work).strip()
    elif re.search(r"(?:用)?(?:中文|汉语)(?:写|版|文章|博客)?", work):
        lang = "zh"
        work = re.sub(r"(?:用)?(?:中文|汉语)(?:版)?", "", work).strip()

    work = MODE_V2_RE.sub(" ", work).strip()
    work = MODE_V1_RE.sub(" ", work).strip()
    work = re.sub(r"\s+", " ", work).strip()

    for idx, pattern in enumerate(NEW_TASK_PATTERNS):
        match = re.match(pattern, work, re.I | re.S)
        if not match:
            continue
        topic = match.group(1).strip().strip("\"'“”‘’《》").strip()
        topic = re.sub(r"^(?:关于|about|on)\s+", "", topic, flags=re.I).strip()
        topic = re.sub(r"的$", "", topic).strip()
        notes = ""
        if idx == 0 and match.lastindex and match.lastindex >= 2 and match.group(2):
            notes = match.group(2).strip().strip("。.!！?？ ")
        if topic and len(topic) >= 2:
            # Avoid misclassifying pure short language switches like "写英文" as a new task
            if re.fullmatch(r"(?:英文|中文|文章|博客|一份|一篇)", topic):
                return None
            return {
                "topic": topic,
                "keyword": keyword or topic,
                "mode": mode,
                "lang": lang,
                "notes": notes,
            }
    return None


def _pick_default_code(tasks: list[dict[str, Any]], states: set[str]) -> str | None:
    matched = [t for t in tasks if t.get("state") in states]
    if not matched:
        return None
    matched.sort(key=lambda t: t.get("updated_at") or t.get("created_at") or "", reverse=True)
    return matched[0].get("code")


def classify_with_llm(
    text: str,
    chat_tasks: list[dict[str, Any]],
    nlu_cfg: dict[str, Any],
    repo_root: str,
) -> dict[str, Any] | None:
    """Optional fast LLM JSON intent classifier for genuinely ambiguous messages."""
    if not nlu_cfg.get("enabled"):
        return None
    command = nlu_cfg.get("command") or ""
    if not command:
        return None

    compact_tasks = [
        {
            "code": t.get("code"),
            "topic": t.get("topic"),
            "state": t.get("state"),
            "lang": t.get("lang"),
            "mode": t.get("mode"),
        }
        for t in sorted(chat_tasks, key=lambda x: x.get("updated_at", ""), reverse=True)[:5]
    ]
    prompt = (
        "You are an intent classifier for a Feishu SEO blog bot. "
        "Do NOT call any tools. Output ONLY a single valid JSON object (no markdown fences).\n"
        f"Recent tasks in this chat: {json.dumps(compact_tasks, ensure_ascii=False)}\n"
        f"User message: {json.dumps(text, ensure_ascii=False)}\n"
        "Return JSON with keys:\n"
        '- "intent": one of ["new_task","interrupt_and_pivot","cancel","approve","revise","rewrite","continue","status","help","unknown"]\n'
        '- "task_code": string or null\n'
        '- "topic": string or null (for new_task or topic change)\n'
        '- "keyword": string or null\n'
        '- "lang": "en" | "zh" | null\n'
        '- "mode": "v1" | "v2" | null\n'
        '- "instructions": string (revision feedback, pivot details, or extra notes)\n'
        "Rules: If a task is running/queued and user asks to change language/mode/angle/details, use interrupt_and_pivot. "
        "If a task is pending_human_review and user praises with a 'but/however/change/add', use revise (NEVER approve). "
        "If user clearly wants a brand new blog post on a new topic, use new_task."
    )

    env = os.environ.copy()
    for k, v in (nlu_cfg.get("env") or {}).items():
        if v is not None and str(v).strip():
            env[str(k)] = str(v)

    timeout = float(nlu_cfg.get("timeout_sec", 20))
    shell = bool(nlu_cfg.get("shell", isinstance(command, str)))
    try:
        proc = subprocess.run(
            command,
            input=prompt,
            shell=shell,
            cwd=repo_root,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except Exception:
        return None

    if proc.returncode != 0:
        return None
    raw_out = (proc.stdout or "").strip()
    if not raw_out:
        return None
    m = re.search(r"\{.*\}", raw_out, re.S)
    if not m:
        return None
    try:
        parsed = json.loads(m.group(0))
        if isinstance(parsed, dict) and parsed.get("intent"):
            parsed["source"] = "llm"
            return parsed
    except Exception:
        return None
    return None


def route_intent(
    text: str,
    chat_tasks: list[dict[str, Any]],
    *,
    nlu_cfg: dict[str, Any] | None = None,
    repo_root: str = ".",
) -> dict[str, Any]:
    """Classify a user message into a structured intent with context awareness."""
    raw = (text or "").strip()
    if not raw:
        return {"intent": "empty", "source": "rule"}

    explicit_code = extract_task_code(raw)
    active_code = _pick_default_code(chat_tasks, ACTIVE_STATES)
    review_code = _pick_default_code(chat_tasks, {"pending_human_review"})
    resumable_code = _pick_default_code(chat_tasks, {"interrupted", "error", "cancelled"})
    any_recent_code = _pick_default_code(
        chat_tasks, {"pending_human_review", "interrupted", "error", "cancelled", "done"}
    )

    # 1. Help & Status (always safe, any context)
    if HELP_RE.match(raw):
        return {"intent": "help", "source": "rule"}
    if STATUS_RE.match(raw):
        return {"intent": "status", "source": "rule"}

    # 2. Exact Continue
    m = EXACT_CONTINUE_RE.match(raw)
    if m:
        return {
            "intent": "continue",
            "task_code": (m.group(1) or explicit_code or resumable_code),
            "source": "rule",
        }

    # 3. Exact Cancel (stop only, no pivot)
    m = EXACT_CANCEL_RE.match(raw)
    if m:
        return {
            "intent": "cancel",
            "task_code": (m.group(1) or explicit_code or active_code),
            "source": "rule",
        }

    # 4. Explicit Interrupt ("打断一下，英文文章", "停一下，改成 V2", etc.)
    m = INTERRUPT_PREFIX_RE.match(raw)
    if m:
        rest = (m.group(1) or "").strip()
        target_code = explicit_code or active_code or review_code or any_recent_code
        if not rest or STOP_ONLY_RE.match(rest):
            return {"intent": "cancel", "task_code": explicit_code or active_code, "source": "rule"}
        lang, mode, cleaned = extract_modifiers(TASK_CODE_RE.sub("", rest))
        if active_code or (explicit_code and any(t.get("code") == explicit_code and t.get("state") in ACTIVE_STATES for t in chat_tasks)):
            return {
                "intent": "interrupt_and_pivot",
                "task_code": explicit_code or active_code,
                "lang": lang,
                "mode": mode,
                "instructions": cleaned or rest,
                "raw_instructions": rest,
                "source": "rule",
            }
        # If no task is currently running, treat "打断一下，英文文章" as a rewrite/revise on the latest task!
        if target_code:
            return {
                "intent": "rewrite" if (lang or mode) else "revise",
                "task_code": target_code,
                "lang": lang,
                "mode": mode,
                "instructions": cleaned or rest,
                "raw_instructions": rest,
                "source": "context",
            }

    # 5. Exact Approve (guarded against "不错，但是...")
    if not APPROVE_BLOCKER_WORDS_RE.search(raw):
        m = EXACT_APPROVE_RE.match(raw)
        if m:
            return {
                "intent": "approve",
                "task_code": (m.group(1) or explicit_code or review_code),
                "source": "rule",
            }

    # 6. Explicit Rewrite
    m = EXACT_REWRITE_RE.match(raw)
    if m:
        rest = (m.group(2) or "").strip()
        lang, mode, cleaned = extract_modifiers(rest)
        target = m.group(1) or explicit_code
        if active_code and (not target or target == active_code):
            return {
                "intent": "interrupt_and_pivot",
                "task_code": target or active_code,
                "lang": lang,
                "mode": mode,
                "instructions": cleaned or rest,
                "raw_instructions": rest,
                "source": "rule",
            }
        return {
            "intent": "rewrite",
            "task_code": target or review_code or any_recent_code,
            "lang": lang,
            "mode": mode,
            "instructions": cleaned or rest,
            "raw_instructions": rest,
            "source": "rule",
        }

    # 7. Explicit Revise
    m = EXACT_REVISE_RE.match(raw)
    if m:
        rest = (m.group(2) or "").strip()
        lang, mode, cleaned = extract_modifiers(rest)
        target = m.group(1) or explicit_code
        if active_code and (not target or target == active_code):
            return {
                "intent": "interrupt_and_pivot",
                "task_code": target or active_code,
                "lang": lang,
                "mode": mode,
                "instructions": cleaned or rest,
                "raw_instructions": rest,
                "source": "rule",
            }
        return {
            "intent": "revise",
            "task_code": target or review_code,
            "lang": lang,
            "mode": mode,
            "instructions": rest,
            "source": "rule",
        }

    # 8. Explicit New Blog Task (always checked before free-form feedback so user can start a new post anytime)
    parsed_new = parse_new_task(raw)
    if parsed_new:
        return {
            "intent": "new_task",
            "topic": parsed_new["topic"],
            "keyword": parsed_new["keyword"],
            "mode": parsed_new["mode"],
            "lang": parsed_new["lang"],
            "notes": parsed_new["notes"],
            "source": "rule",
        }

    # 9. Optional LLM classifier for ambiguous natural language
    if nlu_cfg and nlu_cfg.get("enabled"):
        llm_res = classify_with_llm(raw, chat_tasks, nlu_cfg, repo_root)
        if llm_res and llm_res.get("intent") not in {None, "unknown"}:
            return llm_res

    # 10. Context-Aware Conversational Heuristics (non-standard replies!)
    lang, mode, cleaned = extract_modifiers(TASK_CODE_RE.sub("", raw))

    # 10a. While a task is actively running -> natural language adjustments interrupt & pivot it!
    if active_code:
        if lang or mode or re.search(
            r"(改|换|加|不要|别用|重点|突出|强调|方向|语气|风格|目标|受众|客户|市场|欧美|品牌|案例|字数|短一点|长一点|专业|高级)",
            raw,
        ):
            return {
                "intent": "interrupt_and_pivot",
                "task_code": explicit_code or active_code,
                "lang": lang,
                "mode": mode,
                "instructions": cleaned or raw,
                "raw_instructions": raw,
                "source": "context",
            }

    # 10b. While a task is pending_human_review -> natural language critique/language switch!
    if review_code:
        # Pure language/mode switch ("改成英文版", "来个英文版", "用V2重跑") -> rewrite
        if (lang or mode) and len(cleaned) <= 10:
            return {
                "intent": "rewrite",
                "task_code": explicit_code or review_code,
                "lang": lang,
                "mode": mode,
                "instructions": cleaned or raw,
                "raw_instructions": raw,
                "source": "context",
            }
        # Any substantive feedback sentence during human review -> revise!
        if len(raw) >= 4:
            return {
                "intent": "revise",
                "task_code": explicit_code or review_code,
                "lang": lang,
                "mode": mode,
                "instructions": raw,
                "source": "context",
            }

    # 10c. If a task was recently interrupted/errored/done and user says "改成英文" / "用V2"
    if any_recent_code and (lang or mode):
        return {
            "intent": "rewrite",
            "task_code": explicit_code or any_recent_code,
            "lang": lang,
            "mode": mode,
            "instructions": cleaned or raw,
            "raw_instructions": raw,
            "source": "context",
        }

    return {"intent": "unknown", "source": "rule"}
