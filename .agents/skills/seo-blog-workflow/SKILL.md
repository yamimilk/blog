---
name: seo-blog-workflow
description: >-
  End-to-end SEO blog production workflow for independent e-commerce or SaaS sites.
  Use when the user provides a blog topic/keyword to draft, write, self-verify (up to 3 rounds),
  and submit for human review—or requests V2 multi-assistant mode (3 AI assistants independently
  drafting, blind cross-reviewing to pick the winner, primary agent writing the full article,
  and 2 assistants reviewing the draft). Also use to resume, revise, or approve an existing post
  in posts/. Includes an optional Feishu bot bridge: operators can order posts, interrupt
  running tasks, and review drafts in natural language directly in Feishu chat, and the
  bridge dispatches a configured headless harness (default: Gemini CLI or Antigravity LS)
  and pushes review results back.
---

# Independent Site SEO Blog Workflow (`seo-blog-workflow`)

This skill orchestrates a structured, multi-model SEO blog production pipeline in `d:\blog`:
- **Default Multi-Model Pipeline (Gemini → Self-Score ≥ 80 → Codex + DeepSeek Cross-Review Avg ≥ 85 → Feishu Editable Cloud Doc)**:
  1. Main Model (**Gemini**) drafts the SEO outline (`draft.md`) and initial article (`article_v1.md`).
  2. **Gate A (Gemini Self-Check, max 3 rounds)**: Runs `seo_lint.py` (0 blockers) + self-scores against `seo-rubric.md` until **self-score ≥ 80**.
  3. **Gate B (Codex + DeepSeek Cross-Review Panel, max 3 rounds)**: Calls `scripts/panel_review.py` to invoke **Codex** and **DeepSeek** in parallel. Revises based on both judges' concrete critiques until **average judge score `(codex + deepseek) / 2 ≥ 85`**.
  4. **Feishu Human Review Delivery**: Creates an **editable Feishu Cloud Doc (`docx`)**, grants edit permission to the operator, and pushes the clickable doc link (plus inline Markdown fallback if doc scopes are pending) directly in Feishu chat.
- **V2 Draft Competition Add-on**: Optional 3-assistant blind draft competition before writing the article.

All scripts live in `./scripts/` and all rubrics/prompts live in `./references/`. Run commands from the repository root (`d:\blog`).

---

## Before Starting

1. **Read brand profile**: Load [brand-voice.md](./references/brand-voice.md). If the user has not customized it yet, proceed sensibly based on the topic (inferring language `en` or `zh` from the prompt) and note that they can fill in `brand-voice.md` for tighter brand alignment.
2. **Determine mode**:
   - Use **V2** if the user mentions `v2`, `三个助手`, `三助手`, `多模型`, `互评`, or `精品模式`.
   - Otherwise default to **V1**.
3. **Check if resuming an existing post**: If the user refers to an existing folder in `posts/` (e.g., giving human review feedback: "通过" / "修改意见：..."), read its `state.json` first and jump straight to [Step 5: Human Review & Revision Loop](#step-5-human-review--revision-loop).

---

## Step 1: Initialize Post Workspace

Run the initializer script to create `posts/YYYY-MM-DD-<slug>/` with `brief.md` and `state.json`:

```powershell
python .agents/skills/seo-blog-workflow/scripts/init_post.py --topic "<topic>" --keyword "<primary_keyword>" --lang <en|zh> --mode <v1|v2>
```

Optional flags: `--slug <custom-slug>`, `--secondary "<kw1,kw2>"`, `--audience "<target audience>"`, `--product "<product or CTA url>"`.
Record the returned post directory path (`<post_dir>`) for all subsequent steps.

---

## Mode V1: Single-Assistant Pipeline

Read [seo-rubric.md](./references/seo-rubric.md) and [prompts-v1.md](./references/prompts-v1.md) before drafting.

### Step V1-2: Generate SEO Draft (`draft.md`)
1. Check `state.json`'s `primary_keyword`. If it came from a raw conversational request (e.g., a full sentence or generic phrase like `"圣诞节选题"`), refine it into a concise, searchable SEO primary keyword (e.g., `"高端定制圣诞帐篷"` or `"luxury custom Christmas tent"`) and persist it before linting:
   ```powershell
   python .agents/skills/seo-blog-workflow/scripts/state_tool.py set-meta --post-dir "<post_dir>" --keyword "<refined_primary_keyword>" --secondary "<kw1,kw2,kw3>"
   ```
2. Write `<post_dir>/draft.md` following the **SEO Draft Template** in [prompts-v1.md](./references/prompts-v1.md):
   - Search intent analysis & target reader persona
   - Primary + secondary/LSI keywords
   - Proposed URL slug, Meta Title, Meta Description
   - Complete H1 / H2 / H3 outline with key arguments, data/example hooks, and natural product/internal-link placements
   - Information Gain angle (what makes this post better than generic SERP articles)
3. Update state:
   ```powershell
   python .agents/skills/seo-blog-workflow/scripts/state_tool.py transition --post-dir "<post_dir>" --stage draft_ready
   ```

### Step V1-3: Write First Version Article (`article_v1.md`)
1. Expand `draft.md` into `<post_dir>/article_v1.md` with YAML frontmatter (`title`, `slug`, `meta_title`, `meta_description`, `primary_keyword`, `secondary_keywords`, `lang`).
2. Strictly obey [brand-voice.md](./references/brand-voice.md) and the anti-AI-cliché rules in [seo-rubric.md](./references/seo-rubric.md).
3. Update state to `self_checking`.

### Step V1-4: Gate A — Gemini Self-Verification Loop (Target: ≥ 80, MAX 3 ROUNDS)
Loop for `round = 1, 2, 3` on `article_v{round}.md`:

1. **Run deterministic linter** (required every round):
   ```powershell
   python .agents/skills/seo-blog-workflow/scripts/seo_lint.py --article "<post_dir>/article_v1.md" --keyword "<primary_keyword>" --lang <en|zh> --json-out "<post_dir>/lint_r1.json"
   ```
2. **Perform strict Rubric Self-Check** against [seo-rubric.md](./references/seo-rubric.md):
   - Score 4 dimensions (0–25 each, total 100): `seo_intent`, `eeat_info_gain`, `readability_human`, `conversion_cta`.
   - Do **not** rubber-stamp your own draft; cite concrete lines/sections for every deduction.
3. **Gate A Pass condition**:
   - `seo_lint.py` reports `blockers == 0` **AND** `self_score >= 80`.
4. **Log the round** (`--stage-type self` keeps stage at `panel_reviewing` when passed, so Feishu does NOT deliver prematurely):
   - Append the lint summary, dimension scores, verdict, and concrete fix list to `<post_dir>/review_log.md`.
   - Record in `state.json`:
     ```powershell
     python .agents/skills/seo-blog-workflow/scripts/state_tool.py record-check --post-dir "<post_dir>" --stage-type self --round <1|2|3> --article "article_v<n>.md" --score <total> --lint-blockers <count> --passed <true|false> --summary "<one-line summary>"
     ```
5. **Branching rule**:
   - If `passed == true` (`>= 80` and `0 blockers`): **exit Gate A immediately** and proceed to **Step V1-5 (Codex + DeepSeek Panel Review)**.
   - If `passed == false` and `round < 3`: revise into `<post_dir>/article_v{round+1}.md` and repeat.
   - If `round == 3`: proceed to **Step V1-5**.

### Step V1-5: Gate B — Codex + DeepSeek Cross-Review Panel (Target: Avg ≥ 85, MAX 3 ROUNDS)
Once Gemini self-score ≥ 80, submit the latest article to the two independent external judges (**Codex** + **DeepSeek**) configured in `config/judges.json`:

Loop for `panel_round = 1, 2, 3`:
1. Run the parallel panel orchestrator:
   ```powershell
   python .agents/skills/seo-blog-workflow/scripts/panel_review.py --post-dir "<post_dir>" --article "<latest_article>" --round <1|2|3> --lint-json "<latest_lint_json>"
   ```
   *(If `panel_review.py` needs network/Codex access outside the terminal sandbox, run it with `BypassSandbox: true`.)*
2. Inspect the returned JSON (`codex` score, `deepseek` score, `avg_score`, and itemized `issues`).
   - `panel_review.py` automatically appends the cross-review table to `review_log.md` and updates `state.json`.
3. **Gate B Pass condition**:
   - Both judges succeed **AND** `lint_blockers == 0` **AND** `avg_score = (codex_score + deepseek_score) / 2 >= 85`.
4. **Branching rule**:
   - If `next_action == "proceed_to_human_review"` (`avg_score >= 85`): **exit Gate B** and proceed to **Step 5 (Feishu Editable Cloud Doc Delivery)**.
   - If `next_action == "revise_and_repanel"` (`avg_score < 85` and `panel_round < 3`): address every high/medium issue from **both Codex and DeepSeek** in `<post_dir>/article_panel_r{panel_round+1}.md`, re-run `seo_lint.py`, and call `panel_review.py` for the next round.
   - If `panel_round == 3`: stop retrying and proceed to **Step 5** with both judges' unresolved notes.
   - If `next_action == "judge_error"` (e.g., DeepSeek API key missing): **never fabricate a score** — log the error in `review_log.md` / `review_card.md` and set `stage = pending_human_review` so the operator is notified.

---

## Mode V2: Three-Assistant Collaborative Pipeline

Read [seo-rubric.md](./references/seo-rubric.md) and [prompts-v2.md](./references/prompts-v2.md) before starting.

### Assistant Runner Options
- **Default (Native Parallel Subagents)**: Use `invoke_subagent` (`TypeName: "self"`, `Workspace: "inherit"`) to launch independent, isolated subagents for **Assistant B** (`Role: "Industry Deep-Dive Writer"`) and **Assistant C** (`Role: "Conversion Copywriter"`), while you act as **Main Agent / Assistant A** (`SEO Growth Strategist`).
- **Optional Cross-Model Mode**: If the user explicitly requests different foundation models (e.g., Gemini + Claude + GPT) and has initialized `agent-cast`, invoke the external models via `agent-cast` for Assistant B and Assistant C using the exact same prompt templates and file contracts.

### Step V2-1: Blind Independent Drafting (3 Assistants)
Produce 3 isolated drafts in `<post_dir>/v2_candidates/` (no assistant may read another assistant's draft):
- **Assistant A (Main Agent)**: write `v2_candidates/draft_a.md` (SEO structure & search intent focus).
- **Assistant B (Subagent / External Model)**: write `v2_candidates/draft_b.md` (deep domain insight, practical workflows & E-E-A-T focus).
- **Assistant C (Subagent / External Model)**: write `v2_candidates/draft_c.md` (reader empathy, hook clarity & natural commercial conversion focus).

Wait for all 3 drafts to complete.

### Step V2-2: Anonymous Cross-Review & Winner Selection
1. **Anonymize drafts** (prevents self-bias):
   ```powershell
   python .agents/skills/seo-blog-workflow/scripts/score_reviews.py anonymize --post-dir "<post_dir>"
   ```
   This generates anonymized files `Draft-1.md`, `Draft-2.md`, `Draft-3.md` and prints which two anonymous IDs each assistant (`a`, `b`, `c`) is allowed to evaluate (strictly excluding their own draft).
2. **Parallel Blind Evaluation**:
   - Each assistant (`a`, `b`, `c`) reviews **only its 2 assigned anonymous drafts** using the Draft Evaluation Rubric in [prompts-v2.md](./references/prompts-v2.md), writing structured JSON ballots to:
     - `v2_candidates/ballot_a.json`
     - `v2_candidates/ballot_b.json`
     - `v2_candidates/ballot_c.json`
3. **Tally & Reveal Winner**:
   ```powershell
   python .agents/skills/seo-blog-workflow/scripts/score_reviews.py tally --post-dir "<post_dir>"
   ```
   This de-anonymizes results, writes `v2_candidates/peer_review.json` and `v2_candidates/peer_review_summary.md`, and prints the winning draft (`draft_a.md`, `draft_b.md`, or `draft_c.md`).
4. **Finalize `draft.md`**:
   - Copy the winning draft to `<post_dir>/draft.md`.
   - Optionally merge up to 2–3 high-value strengths noted by reviewers from the runner-up drafts (documenting any merged points at the top of `draft.md`).
   - Transition state to `draft_ready`.

### Step V2-3: Main Agent Writes Full Article
1. Based on `<post_dir>/draft.md` and [brand-voice.md](./references/brand-voice.md), the Main Agent writes `<post_dir>/article_v1.md`.
2. Run `seo_lint.py` before handing off for review. Transition state to `self_checking`.

### Step V2-4: Dual-Assistant Final Review Loop (STRICT MAX 3 ROUNDS)
For `round = 1, 2, 3` on `article_v{round}.md`:
1. Run `seo_lint.py` to generate `lint_r{round}.json`.
2. In parallel, send `article_v{round}.md`, `draft.md`, and `lint_r{round}.json` to the **other two assistants**:
   - **Assistant B (SEO & Fact/E-E-A-T Reviewer)**: evaluates search intent match, keyword coverage, structural depth, factual rigor, and information gain.
   - **Assistant C (Readability & Conversion Reviewer)**: evaluates hook, flow, anti-AI-cliché naturalness, brand tone, and CTA/product integration.
   - Both return structured reviews using the Final Review format in [prompts-v2.md](./references/prompts-v2.md).
3. Append both reviewers' reports and lint results to `<post_dir>/review_log.md` and record the round via `state_tool.py record-check`.
4. **Pass condition**:
   - `lint_blockers == 0` **AND** **both** Assistant B and Assistant C return `passed: true` (each score ≥ 85).
5. **Branching rule**:
   - If PASS → exit loop immediately and proceed to **Step 5**.
   - If FAIL and `round < 3` → Main Agent synthesizes both reviewers' edits (resolving any conflicting suggestions explicitly), produces `article_v{round+1}.md`, and repeats.
   - If FAIL and `round == 3` → **STOP revising** and proceed to **Step 5** with both reviewers' unresolved notes.

---

## Step 5: Human Review & Revision Loop

1. Update state to `pending_human_review`:
   ```powershell
   python .agents/skills/seo-blog-workflow/scripts/state_tool.py transition --post-dir "<post_dir>" --stage pending_human_review --latest-article "<article_filename>"
   ```
2. Write `<post_dir>/review_card.md` (designed to match the future Phase 2 Feishu Card payload) containing:
   - Article Title, Slug, Meta Title / Description, Primary Keyword
   - Workflow Mode (`V1` or `V2`) & Rounds Used (`X / 3`)
   - Final `seo_lint.py` Status & Rubric / Reviewer Scores
   - V2 Peer-Review Winner Note (if V2)
   - Key Outline & Product/CTA Placements
   - Remaining Risks / Human Attention Points (if any)
   - Clickable link to the latest article file
3. Present the review card concisely to the user in chat and ask for their decision:
   - **通过 (Approve)** → Copy the approved article to `<post_dir>/final.md` (ensuring clean CMS-ready YAML frontmatter), run:
     ```powershell
     python .agents/skills/seo-blog-workflow/scripts/state_tool.py approve --post-dir "<post_dir>" --final-file "final.md"
     ```
     and confirm completion.
   - **修改 (Revise + Feedback)** → Record feedback:
     ```powershell
     python .agents/skills/seo-blog-workflow/scripts/state_tool.py add-feedback --post-dir "<post_dir>" --decision revise --comment "<user feedback>"
     ```
     Produce a revised version (`article_human_r{n}.md`) addressing every point without breaking passing sections, re-run `seo_lint.py`, update `review_log.md` and `review_card.md`, and re-submit for human approval.
   - **重写 / 废弃 (Reject)** → Record decision (`--decision reject`), then either archive (`state = archived`) or restart from `draft.md` per user instruction.

---

## Feishu Bot Mode (Optional, Implemented)

An operator can drive this entire workflow from Feishu chat through `scripts/feishu_bridge.py`:

```
Feishu message (lark-cli event consume im.message.receive_v1)
  -> nlu_router.py (hybrid rules + context-aware NLU + optional LLM fallback)
  -> supports mid-task interrupts (kills running subprocess tree immediately & pivots)
  -> init_post.py or state_tool.py
  -> dispatch configured headless harness (default: `gemini -p "" --skip-trust --approval-mode yolo` or `antigravity_ls`)
  -> poll posts/<post>/state.json until stage == pending_human_review
  -> reply summary + attach review_card.md and the latest article file
```

### Natural-Language Commands & Interrupts in Feishu

Operators do **not** have to memorize rigid commands or task codes when there is one active/pending task:

| Scenario | Natural-Language Examples | Behavior |
| --- | --- | --- |
| **Order new blog** | `帮我写一篇圣诞帐篷定制的英文博客，突出高端品质` / `用V2三个助手跑一篇关于...` | Create workspace (`init_post.py`), auto-detect `en`/`zh` and `v1`/`v2`, dispatch headless harness |
| **Mid-task interrupt & pivot** | `打断一下，英文文章` / `停一下，用 V2 跑，顺便加上欧美防风认证` | **Immediately kills running harness process tree**, updates `state.json` & `brief.md`, restarts with adjusted direction in one step |
| **Mid-task stop** | `先停掉` / `别写了` / `取消` | Immediately kills running harness process tree and marks task `cancelled` |
| **Approve draft** | `通过` / `没问题，就这版吧` / `OK` / `LGTM` | Finalize `final.md`, mark `done`, upload final attachment (guarded so `"不错，但是..."` never falsely approves) |
| **Natural revision** | `不错，但是标题再高级一点，补充 6061 铝合金参数` / `第二段太长` | Record feedback and re-dispatch revision loop |
| **Rewrite** | `改成英文版重写` / `换个角度用三助手重来` | Reset to `drafting`, apply language/mode changes, re-dispatch |
| **Check progress / Resume** | `进度怎么样` / `好了没` / `继续` | Show live `state.json` stage or resume interrupted task |

### Setup & run

- One-time setup (Feishu app, scopes, long-connection event subscription, `lark-cli config init`, config file): see [feishu-setup.md](./references/feishu-setup.md).
- Config template: `config/feishu.example.json` → copy to `config/feishu.json` (gitignored) with `allowed_senders` / `allowed_chats` and harness settings.
- Scripts:
  - `scripts/feishu_bridge.py` — daemon (events → commands → harness → polling → reply/attachments)
  - `scripts/feishu_client.py` — `lark-cli` wrapper (send/reply markdown & files, auth status)
  - `scripts/feishu_doctor.py` — environment self-check (`--test-send` optional)
- Start: `python .agents/skills/seo-blog-workflow/scripts/feishu_doctor.py` then `python .agents/skills/seo-blog-workflow/scripts/feishu_bridge.py`.
- Prompting is unchanged: the bridge sends the harness a self-contained prompt telling it to follow this SKILL.md through Step 5 and stop at `pending_human_review`; human review is performed via the Feishu text commands above.
