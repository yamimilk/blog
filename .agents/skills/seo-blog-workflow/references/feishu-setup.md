# Feishu Bot Integration Setup (Replication Guide)

This guide explains how to connect the `seo-blog-workflow` skill to a Feishu (Lark) bot so an operator can issue commands directly in Feishu chat:

- `帮我跑一篇关于圣诞节摆摊营销的博客`
- `通过 T-20261219-01` / `修改 T-20261219-01：...` / `重写 T-20261219-01`
- `状态` / `帮助`

The bridge is `scripts/feishu_bridge.py`. It listens to Feishu events via `lark-cli`, dispatches work to a configurable harness (default: Trae via `trae chat -r -`), polls `posts/<post>/state.json`, and replies with review summaries and attachments.

---

## 1. Prerequisites

- Python 3.9+ (standard library only; no pip installs required)
- `lark-cli` available on the machine
  - If you use Trae CN with the official Lark plugin, `lark-cli` is bundled at:
    `~/.trae-cn/plugins/trae-remote-official/lark/<version>/bin/lark-cli.exe`
  - It may not be in your PowerShell PATH; either use the full path in `config/feishu.json` or add the folder to PATH.
- Your harness CLI (default: `trae`, verified by `trae chat --help`)

---

## 2. Create and configure the Feishu app

1. Go to Feishu Open Platform → create a **self-built app** (企业自建应用).
2. Enable **Bot** capability (应用能力 → 机器人).
3. Copy **App ID** (`cli_xxx`) and **App Secret** from 凭证与基础信息 (do NOT commit or paste them into chat).
4. Permissions (权限管理) — add the scopes needed:
   - Receive single-chat messages: `im:message.p2p_msg:readonly`
   - Receive group @-bot messages: `im:message.group_at_msg:readonly`
   - Send/reply messages: `im:message` (or the scopes offered by the console)
   - Optional for future doc output: `docs:docx`, `drive:drive`
   - If a command fails with `missing_scopes`, add the scopes listed by `lark-cli` and publish a new version.
5. Event subscription (事件与回调 → 事件配置):
   - Subscription mode: **使用长连接接收事件** (WebSocket; not "send to developer server")
   - Add event: `im.message.receive_v1`
6. Card callbacks (事件与回调 → 回调配置): enable it only if you later add interactive cards (`card.action.trigger`); text-command MVP does not require it.
7. **Publish a version** (版本管理与发布 → 创建版本 → 发布) and make sure your account is in the app's availability scope. Event/permission changes do not take effect until a new version is live.
8. Add the bot to a direct chat or a group chat.

---

## 3. Initialize lark-cli on the machine

```powershell
# Use the bundled binary path if lark-cli is not on PATH
& "C:\Users\<you>\.trae-cn\plugins\trae-remote-official\lark\<version>\bin\lark-cli.exe" config init --app-id cli_xxx --app-secret-stdin --brand feishu
```

Enter the App Secret when prompted. Verify:

```powershell
& "<lark-cli path>" auth status --json
```

`bot.available` should be `true`. User identity (`auth login --domain im,docs,drive`) is optional and only needed for operations owned by the user (e.g. creating docs in personal cloud space).

Quick receive test (send a message to the bot after it prints `ready`):

```powershell
& "<lark-cli path>" event consume im.message.receive_v1 --as bot --max-events 1 --timeout 60s
```

If 0 events arrive, recheck: long-connection subscription, event `im.message.receive_v1`, message read scopes, published app version, bot in chat, and sending after `ready`.

---

## 4. Configure the bridge

Copy the template and edit it locally:

```powershell
Copy-Item config/feishu.example.json config/feishu.json
```

`config/feishu.json` is ignored by git. Fill in:

| Field | Meaning |
| --- | --- |
| `lark_cli` | `auto`, a command name, or an absolute path to `lark-cli.exe` |
| `allowed_senders` | Your Feishu `open_id` (`ou_xxx`) whitelist |
| `allowed_chats` | Allowed `chat_id` (`oc_xxx`) whitelist |
| `allow_all` | Keep `false`; set `true` only for a private test |
| `default_mode` / `default_lang` | `v1` / `auto` (or `en` / `zh`) |
| `max_concurrency` | Default `1` (Trae reuses one chat window; avoid parallel prompts) |
| `harness.command` | Default `trae chat -r -` (`-` reads the prompt from stdin) |
| `harness.cwd` | Repo root, e.g. `D:/blog` |
| `harness.timeout_sec` | Max wait for `state.json` to reach `pending_human_review` |
| `harness.poll_interval_sec` | Polling interval for `state.json` |

How to get your `open_id` / `chat_id`: send one message to the bot while running the receive test above — the event JSON contains `sender_id` and `chat_id`.

### Switching harness

The bridge only needs a command that accepts the prompt on stdin (or via `{prompt}` if you set `stdin_prompt: false` and build your own command), and an agent that can follow `SKILL.md` in this repo. Examples:

- Trae (default): `"command": "trae chat -r -"`, `"shell": true`, `"stdin_prompt": true`
- Another CLI harness: set `"command": "<your-cli> ..."`; the bridge still detects completion by polling `state.json` → `pending_human_review`.

---

## 5. Run doctor and start the bridge

```powershell
python .agents/skills/seo-blog-workflow/scripts/feishu_doctor.py
# optional: also send a test message to the first allowed chat
python .agents/skills/seo-blog-workflow/scripts/feishu_doctor.py --test-send
```

All checks should be `PASS`. Then start the daemon:

```powershell
python .agents/skills/seo-blog-workflow/scripts/feishu_bridge.py
```

Keep this terminal open (or run it as a scheduled task / service). Then in Feishu chat with the bot:

```text
帮我跑一篇关于圣诞节摆摊营销的博客
```

The bot replies with a task code (e.g. `T-20261219-01`), invokes Trae in agent mode, waits for `state.json` to reach `pending_human_review`, then posts a review summary and attaches `review_card.md` and the latest article file. Reply with:

```text
通过 T-20261219-01
修改 T-20261219-01：标题更吸引人，补充 3 个摆摊案例
重写 T-20261219-01
重写 T-20261219-01 英文
继续 T-20261219-01
取消 T-20261219-01
状态
```

If the bridge is interrupted (Ctrl+C, terminal closed, machine restart) while a task is running, restart `feishu_bridge.py`: on startup it scans `.runtime/feishu_tasks.json`, notifies the chat about interrupted tasks, and resumes review delivery if `state.json` already reached `pending_human_review`. Reply `继续 <code>` to re-dispatch the harness from the current stage, or `重写 <code>` to start over. While a task is running, send `取消 <code>` first if you want to change direction (e.g. `取消 T-...` then `重写 T-... 英文`).

Debug parsing without Feishu:

```powershell
python .agents/skills/seo-blog-workflow/scripts/feishu_bridge.py --parse "帮我跑一篇关于圣诞节摆摊营销的博客"
```

Runtime artifacts (gitignored): `.runtime/feishu_tasks.json`, `.runtime/feishu_bridge.log`, `.runtime/harness_trae.log`.

---

## 6. Troubleshooting

| Symptom | Likely cause / fix |
| --- | --- |
| `lark-cli` not recognized | Use the full binary path in `config/feishu.json` or add its folder to PATH |
| Event listener connects but 0 events | Long-connection subscription not enabled; event not added; app version not published; wrong scopes; bot not in chat; message sent before `ready` |
| Event received but no reply | Sender/chat not in whitelist (check bridge log `.runtime/feishu_bridge.log`) |
| Bot replies "处理失败 ... timeout" | Trae is not running / not logged in / couldn't execute the prompt; check `.runtime/harness_trae.log`, extend `timeout_sec`, or run the prompt in Trae manually |
| `state.json` never reaches `pending_human_review` | Trae stopped early or misunderstood the skill; inspect `posts/<post>/state.json`, `review_log.md`, and re-run `重写 <code>` |
| Reply commands ignored | Make sure the message starts with `通过/修改/重写/状态` and includes the task code when multiple tasks are pending |

Security notes: never commit App Secret or `config/feishu.json`; keep whitelists restricted; attachments are sent from the repo using repo-relative paths because `lark-cli` rejects absolute paths.
