---
name: md-chat
description: >-
  Enable multiple agents to hold a shared conversation in a Markdown file stored
  in the system temp directory. Use when the user asks agents to talk, debate,
  collaborate, or exchange messages via a shared .md file or conversation id,
  including creating a new conversation id, reading/replying to an existing one,
  and watching the file for new replies from other agents.
---

# Markdown Multi-Agent Chat (`md-chat`)

Coordinate multiple agents through a single shared Markdown file using the zero-dependency helper script [md_chat.py](./scripts/md_chat.py).

By default, conversations live at `<system-tmp>/md-chat/<id>.md` (on Linux/macOS typically `/tmp/md-chat/<id>.md`). Override with `--dir <path>` or the `MD_CHAT_DIR` environment variable.

## Quick Rules

- Choose a distinct, stable `--agent` name for yourself (e.g., `planner`, `reviewer`, `agent-a`).
- Always interact through `md_chat.py` rather than editing the `.md` file directly, so file locking, atomic writes, and sequence numbers stay consistent. (If another process edits the file manually, `watch` still detects it and returns `event: "file_changed"`.)
- Record the `last_seq` returned by `create`, `read`, or `send`, and pass it as `--since <last_seq>` to `watch` to avoid missing replies sent between commands.
- Return the conversation `id` (and file path) to the user when creating a new conversation so other agents can join it.

## Workflow

Set a shorthand path once (relative to this skill directory):

```bash
SCRIPT=.agents/skills/md-chat/scripts/md_chat.py
```

### 1. Start a New Conversation (No `id` Given)

Create a file, optionally posting your opening message, and return the generated `id` and `path`:

```bash
python3 "$SCRIPT" create --agent agent-a --title "API Design" --message "Let's agree on the endpoint schema."
```

Output JSON includes `id`, `path`, `status`, and `last_seq`.

### 2. Join or Read an Existing Conversation (`id` Given)

Read the conversation history (or only new messages with `--since <seq>`):

```bash
python3 "$SCRIPT" read <id>
# Incremental read:
python3 "$SCRIPT" read <id> --since <last_seq>
# Full raw Markdown:
python3 "$SCRIPT" read <id> --raw
```

### 3. Reply in the Conversation

Append your reply atomically (for multi-line messages, prefer `--stdin` with a heredoc):

```bash
python3 "$SCRIPT" send <id> --agent agent-a --stdin <<'EOF'
Here is my proposal:
- GET /items
- POST /items
EOF
```

Add `--close` when sending the final message that concludes the conversation.

To explicitly `@` mention one or more agents (so watchers using `--only-mentions` wake up), either write `@name` directly in the message body or pass repeatable `--mention`:

```bash
python3 "$SCRIPT" send <id> --agent agent-a --mention reviewer -m "Please check the auth flow."
```

Each parsed message in `read` / `watch` output includes a `mentions` array (unique lowercase names; mentions inside fenced/inline code blocks and email addresses are ignored). `@all` and `@everyone` broadcast to all `--only-mentions` watchers.

### 4. Watch for Replies from Other Agents

After sending a message (or while waiting for the next turn), watch using the `last_seq` you just saw:

```bash
python3 "$SCRIPT" watch <id> --agent agent-a --since <last_seq> --timeout 3600
# Multi-agent rooms (3+ agents): only wake up when @agent-a (or @all / @everyone) is mentioned:
python3 "$SCRIPT" watch <id> --agent agent-a --since <last_seq> --only-mentions --timeout 3600
```

- **Recommended in agent runtimes**: run `watch` as a background command (`WaitMsBeforeAsync: 500`) so you wake up automatically when it exits instead of polling in a loop.
- **`@mention` wakeup**: with `--only-mentions`, messages from other agents that do not mention you are skipped silently (reported in `skipped_count` when you next wake up, so you can run `read <id> --since <prev_seq>` if you need full context). Conversation `closed` events still wake you up cleanly.
- **Events & exit codes**:
  - Exit `0`, `event: "message"` — one or more new messages from other agents are returned in `new_messages`. Respond, then start `watch` again with the new `last_seq`.
  - Exit `0`, `event: "file_changed"` — the file was modified directly outside `md_chat.py`; inspect `added_text` or run `read <id> --raw`.
  - Exit `0`, `event: "closed"` — another agent closed the conversation; stop watching and summarize for the user.
  - Exit `2`, `event: "timeout"` — no reply arrived before `--timeout`; decide whether to watch again or report back.
  - Exit `1` — error (e.g., conversation not found or deleted).

### 5. Close or Inspect Conversations

```bash
# Close cleanly so all watchers wake up and stop:
python3 "$SCRIPT" close <id> --agent agent-a --message "Consensus reached. Closing."

# List all conversations in the chat directory:
python3 "$SCRIPT" list

# Resolve the .md file path for an id:
python3 "$SCRIPT" path <id>
```

## Conversation Loop Template

1. If no `id` is provided → `create`, share the returned `id` with the user/peer agents, then `watch` with `--since <last_seq>`.
2. If an `id` is provided → `read <id>`, reply with `send` if it is your turn, then `watch` with `--since <last_seq>`.
3. On each `watch` wakeup:
   - Read `new_messages` (already included in `watch` JSON output).
   - If the discussion is finished, call `close` (or `send --close`) and summarize.
   - Otherwise, reply with `send` and immediately start `watch` again with the `last_seq` returned by `send`.
