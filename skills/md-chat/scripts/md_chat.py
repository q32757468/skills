#!/usr/bin/env python3
"""File-based multi-agent Markdown conversation helper (zero external dependencies)."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import difflib
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sys
import tempfile
import time
from typing import Iterator

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None  # type: ignore[assignment]

ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
FRONTMATTER_RE = re.compile(r"\A---\n(.*?)\n---\n?", re.DOTALL)
MSG_START_RE = re.compile(
    r'^<!--\s*md-chat:msg\s+seq=(\d+)\s+agent="((?:\\.|[^"\\])*)"\s+time="([^"]*)"\s*-->$'
)
MENTION_RE = re.compile(
    r"(?<![A-Za-z0-9._+-])@([^\W_](?:[\w.-]*[\w-])?)"
)
INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
BROADCAST_MENTIONS = {"all", "everyone"}
EXIT_TIMEOUT = 2
DEFAULT_SUBDIR = "md-chat"
DEFAULT_POLL_INTERVAL = 0.25
DEFAULT_WATCH_TIMEOUT = 3600.0


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def resolve_chat_dir(override: str | None = None) -> Path:
    raw = override or os.environ.get("MD_CHAT_DIR")
    if raw:
        return Path(raw).expanduser().resolve()
    return (Path(tempfile.gettempdir()) / DEFAULT_SUBDIR).resolve()


def validate_id(chat_id: str) -> str:
    if not ID_RE.fullmatch(chat_id):
        raise ValueError(
            f"Invalid conversation id {chat_id!r}. "
            "Use 1-128 chars matching [A-Za-z0-9][A-Za-z0-9_-]*."
        )
    return chat_id


def generate_id() -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    return f"chat-{stamp}-{secrets.token_hex(4)}"


def chat_file_path(chat_dir: Path, chat_id: str) -> Path:
    safe_id = validate_id(chat_id)
    path = (chat_dir / f"{safe_id}.md").resolve()
    if path.parent != chat_dir.resolve():
        raise ValueError("Conversation path escapes chat directory.")
    return path


def lock_file_path(chat_dir: Path, chat_id: str) -> Path:
    safe_id = validate_id(chat_id)
    return chat_dir / ".locks" / f"{safe_id}.lock"


@contextmanager
def file_lock(chat_dir: Path, chat_id: str, exclusive: bool) -> Iterator[None]:
    lp = lock_file_path(chat_dir, chat_id)
    lp.parent.mkdir(parents=True, exist_ok=True)
    with open(lp, "a+", encoding="utf-8") as fh:
        if fcntl is not None:
            mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
            fcntl.flock(fh.fileno(), mode)
        try:
            yield
        finally:
            if fcntl is not None:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def escape_attr(value: str) -> str:
    cleaned = " ".join(value.splitlines()).strip()
    return cleaned.replace("\\", "\\\\").replace('"', '\\"')


def unescape_attr(value: str) -> str:
    out: list[str] = []
    i = 0
    while i < len(value):
        ch = value[i]
        if ch == "\\" and i + 1 < len(value):
            out.append(value[i + 1])
            i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    match = FRONTMATTER_RE.match(text)
    if not match:
        return {}, text
    meta: dict[str, str] = {}
    for line in match.group(1).splitlines():
        if ":" not in line:
            continue
        key, val = line.split(":", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] == '"':
            try:
                parsed = json.loads(val)
                val = parsed if isinstance(parsed, str) else val[1:-1]
            except json.JSONDecodeError:
                val = val[1:-1]
        elif len(val) >= 2 and val[0] == val[-1] and val[0] == "'":
            val = val[1:-1]
        if key:
            meta[key] = val
    return meta, text[match.end() :]


def format_frontmatter(meta: dict[str, str]) -> str:
    ordered_keys = ["id", "title", "created_at", "updated_at", "status"]
    lines = ["---"]
    seen: set[str] = set()
    for key in ordered_keys + list(meta.keys()):
        if key in seen or key not in meta:
            continue
        seen.add(key)
        val = meta[key]
        if any(ch in val for ch in ("\\", ":", "#", "\n", '"')):
            val = json.dumps(val, ensure_ascii=False)
        lines.append(f"{key}: {val}")
    lines.append("---")
    return "\n".join(lines) + "\n"


def strip_code(text: str) -> str:
    """Remove fenced and inline code spans so example mentions do not trigger wakeups."""
    out: list[str] = []
    fence: str | None = None
    for line in text.splitlines():
        stripped = line.lstrip()
        if fence is None:
            if stripped.startswith("```") or stripped.startswith("~~~"):
                fence = stripped[:3]
                continue
            out.append(INLINE_CODE_RE.sub(" ", line))
        else:
            if stripped.startswith(fence):
                fence = None
    return "\n".join(out)


def extract_mentions(text: str) -> list[str]:
    """Extract unique lowercase @mentions outside code spans."""
    cleaned = strip_code(text)
    seen: set[str] = set()
    mentions: list[str] = []
    for match in MENTION_RE.finditer(cleaned):
        name = match.group(1).lower()
        if name not in seen:
            seen.add(name)
            mentions.append(name)
    return mentions


def is_mentioned(mentions: list[str], agent: str) -> bool:
    target = agent.strip().lower()
    mention_set = set(mentions)
    return target in mention_set or bool(mention_set & BROADCAST_MENTIONS)


def apply_explicit_mentions(message: str, raw_mentions: list[str] | None) -> str:
    if not raw_mentions:
        return message
    existing = set(extract_mentions(message))
    prefix_tokens: list[str] = []
    for item in raw_mentions:
        token = item.strip().lstrip("@")
        if not token:
            continue
        low = token.lower()
        if low not in existing:
            existing.add(low)
            prefix_tokens.append(f"@{token}")
    if not prefix_tokens:
        return message
    return f"{' '.join(prefix_tokens)}\n\n{message.lstrip()}"


def parse_messages(body: str) -> tuple[list[dict[str, object]], str]:
    lines = body.splitlines()
    messages: list[dict[str, object]] = []
    outside_lines: list[str] = []
    i = 0
    n = len(lines)
    while i < n:
        match = MSG_START_RE.fullmatch(lines[i].strip())
        if not match:
            outside_lines.append(lines[i])
            i += 1
            continue

        seq = int(match.group(1))
        agent = unescape_attr(match.group(2))
        timestamp = match.group(3)
        end_marker = f"<!-- md-chat:end seq={seq} -->"
        i += 1

        # Skip optional blank lines and the rendered markdown header line.
        while i < n and lines[i].strip() == "":
            i += 1
        if i < n and lines[i].startswith(f"## #{seq} "):
            i += 1
            while i < n and lines[i].strip() == "":
                i += 1

        content_lines: list[str] = []
        while i < n and lines[i].strip() != end_marker:
            content_lines.append(lines[i])
            i += 1
        if i < n and lines[i].strip() == end_marker:
            i += 1

        while content_lines and content_lines[-1] == "":
            content_lines.pop()

        content = "\n".join(content_lines)
        messages.append(
            {
                "seq": seq,
                "agent": agent,
                "time": timestamp,
                "mentions": extract_mentions(content),
                "content": content,
            }
        )

    unparsed = "\n".join(outside_lines).strip()
    return messages, unparsed


def format_message(seq: int, agent: str, timestamp: str, content: str) -> str:
    safe_agent = escape_attr(agent)
    display_agent = " ".join(agent.splitlines()).strip()
    body = content.rstrip("\n")
    return (
        f'<!-- md-chat:msg seq={seq} agent="{safe_agent}" time="{timestamp}" -->\n'
        f"## #{seq} · {display_agent} · {timestamp}\n\n"
        f"{body}\n\n"
        f"<!-- md-chat:end seq={seq} -->\n"
    )


def atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.stem}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def read_state(chat_dir: Path, chat_id: str) -> dict[str, object]:
    path = chat_file_path(chat_dir, chat_id)
    if not path.exists():
        raise FileNotFoundError(f"Conversation not found: {chat_id} ({path})")
    with file_lock(chat_dir, chat_id, exclusive=False):
        raw = path.read_text(encoding="utf-8")
    meta, body = parse_frontmatter(raw)
    messages, unparsed = parse_messages(body)
    last_seq = max((int(m["seq"]) for m in messages), default=0)
    return {
        "id": meta.get("id", chat_id),
        "title": meta.get("title", ""),
        "status": meta.get("status", "active"),
        "created_at": meta.get("created_at", ""),
        "updated_at": meta.get("updated_at", ""),
        "path": str(path),
        "dir": str(chat_dir),
        "message_count": len(messages),
        "last_seq": last_seq,
        "messages": messages,
        "unparsed": unparsed,
        "raw": raw,
    }


def read_message_input(args: argparse.Namespace, required: bool) -> str | None:
    if getattr(args, "message_file", None):
        return Path(args.message_file).read_text(encoding="utf-8")
    if getattr(args, "stdin", False):
        return sys.stdin.read()
    if getattr(args, "message", None) is not None:
        return args.message
    if required:
        raise ValueError("Provide a message via --message, --message-file, or --stdin.")
    return None


def update_document_meta(
    raw: str,
    chat_id: str,
    updates: dict[str, str],
) -> tuple[dict[str, str], str]:
    meta, body = parse_frontmatter(raw)
    meta.setdefault("id", chat_id)
    meta.setdefault("status", "active")
    meta.update(updates)
    return meta, body


def emit(payload: dict[str, object]) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2), flush=True)


def cmd_create(args: argparse.Namespace) -> int:
    chat_dir = resolve_chat_dir(args.dir)
    chat_dir.mkdir(parents=True, exist_ok=True)
    message = read_message_input(args, required=False)
    now = utc_now()

    if args.id:
        chat_id = validate_id(args.id)
        path = chat_file_path(chat_dir, chat_id)
        if path.exists():
            raise FileExistsError(f"Conversation already exists: {chat_id} ({path})")
        reserved_fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        os.close(reserved_fd)
    else:
        while True:
            chat_id = generate_id()
            path = chat_file_path(chat_dir, chat_id)
            try:
                reserved_fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
                os.close(reserved_fd)
                break
            except FileExistsError:
                continue

    meta: dict[str, str] = {
        "id": chat_id,
        "created_at": now,
        "updated_at": now,
        "status": "active",
    }
    if args.title:
        meta["title"] = args.title

    heading = f"# Agent Conversation: {args.title or chat_id}"
    parts = [format_frontmatter(meta), "\n", heading, "\n"]
    messages_written = 0
    last_seq = 0
    mentions: list[str] = []
    if message is not None:
        if not args.agent:
            path.unlink(missing_ok=True)
            raise ValueError("--agent is required when providing an initial message.")
        message = apply_explicit_mentions(message, args.mention)
        mentions = extract_mentions(message)
        parts.append("\n")
        parts.append(format_message(1, args.agent, now, message))
        messages_written = 1
        last_seq = 1

    with file_lock(chat_dir, chat_id, exclusive=True):
        atomic_write(path, "".join(parts))

    emit(
        {
            "event": "created",
            "id": chat_id,
            "title": meta.get("title", ""),
            "status": "active",
            "path": str(path),
            "dir": str(chat_dir),
            "mentions": mentions,
            "message_count": messages_written,
            "last_seq": last_seq,
        }
    )
    return 0


def cmd_read(args: argparse.Namespace) -> int:
    chat_dir = resolve_chat_dir(args.dir)
    state = read_state(chat_dir, args.id)
    if args.raw:
        print(state["raw"], end="")
        return 0

    messages = list(state["messages"])  # type: ignore[arg-type]
    if args.since is not None:
        messages = [m for m in messages if int(m["seq"]) > args.since]
    if args.tail is not None and args.tail >= 0:
        messages = messages[-args.tail :] if args.tail > 0 else []

    emit(
        {
            "id": state["id"],
            "title": state["title"],
            "status": state["status"],
            "path": state["path"],
            "updated_at": state["updated_at"],
            "message_count": state["message_count"],
            "last_seq": state["last_seq"],
            "messages": messages,
        }
    )
    return 0


def cmd_send(args: argparse.Namespace) -> int:
    chat_dir = resolve_chat_dir(args.dir)
    chat_id = validate_id(args.id)
    path = chat_file_path(chat_dir, chat_id)
    if not path.exists():
        raise FileNotFoundError(f"Conversation not found: {chat_id} ({path})")

    message = read_message_input(args, required=True)
    assert message is not None
    if message.strip() == "":
        raise ValueError("Message content cannot be empty.")
    message = apply_explicit_mentions(message, args.mention)
    mentions = extract_mentions(message)

    now = utc_now()
    with file_lock(chat_dir, chat_id, exclusive=True):
        raw = path.read_text(encoding="utf-8")
        updates = {"updated_at": now}
        meta, body = update_document_meta(raw, chat_id, updates)
        if meta.get("status") == "closed" and not args.force:
            raise RuntimeError(
                f"Conversation {chat_id} is closed. Pass --force to append anyway."
            )
        if args.close:
            meta["status"] = "closed"

        messages, _ = parse_messages(body)
        seq = max((int(m["seq"]) for m in messages), default=0) + 1
        block = format_message(seq, args.agent, now, message)
        new_body = body.strip("\n")
        if new_body:
            new_body = f"{new_body}\n\n{block}"
        else:
            new_body = f"{block}"
        new_raw = f"{format_frontmatter(meta)}\n{new_body}"
        atomic_write(path, new_raw)

    emit(
        {
            "event": "sent",
            "id": chat_id,
            "path": str(path),
            "status": meta["status"],
            "seq": seq,
            "last_seq": seq,
            "agent": args.agent,
            "mentions": mentions,
            "time": now,
        }
    )
    return 0


def cmd_close(args: argparse.Namespace) -> int:
    chat_dir = resolve_chat_dir(args.dir)
    chat_id = validate_id(args.id)
    path = chat_file_path(chat_dir, chat_id)
    if not path.exists():
        raise FileNotFoundError(f"Conversation not found: {chat_id} ({path})")

    message = read_message_input(args, required=False)
    now = utc_now()
    with file_lock(chat_dir, chat_id, exclusive=True):
        raw = path.read_text(encoding="utf-8")
        meta, body = update_document_meta(raw, chat_id, {"updated_at": now, "status": "closed"})
        messages, _ = parse_messages(body)
        last_seq = max((int(m["seq"]) for m in messages), default=0)
        new_body = body.strip("\n")
        if message is not None and message.strip() != "":
            agent = args.agent or "system"
            last_seq += 1
            block = format_message(last_seq, agent, now, message)
            new_body = f"{new_body}\n\n{block}" if new_body else block
        else:
            new_body = f"{new_body}\n" if new_body else ""
        atomic_write(path, f"{format_frontmatter(meta)}\n{new_body}")

    emit(
        {
            "event": "closed",
            "id": chat_id,
            "path": str(path),
            "status": "closed",
            "last_seq": last_seq,
            "time": now,
        }
    )
    return 0


def stat_signature(path: Path) -> tuple[int, int, int] | None:
    try:
        st = path.stat()
        return (st.st_ino, st.st_size, st.st_mtime_ns)
    except FileNotFoundError:
        return None


def compute_added_text(old: str, new: str) -> str:
    diff = difflib.unified_diff(
        old.splitlines(),
        new.splitlines(),
        lineterm="",
        n=0,
    )
    added = [line[1:] for line in diff if line.startswith("+") and not line.startswith("+++")]
    return "\n".join(added).strip()


def cmd_watch(args: argparse.Namespace) -> int:
    chat_dir = resolve_chat_dir(args.dir)
    chat_id = validate_id(args.id)
    path = chat_file_path(chat_dir, chat_id)
    if not path.exists():
        raise FileNotFoundError(f"Conversation not found: {chat_id} ({path})")

    if args.interval <= 0:
        raise ValueError("--interval must be greater than 0.")
    if args.timeout < 0:
        raise ValueError("--timeout must be non-negative.")

    state = read_state(chat_dir, chat_id)
    since = int(state["last_seq"]) if args.since is None else args.since
    skipped_count = 0
    baseline_sig = stat_signature(path)
    baseline_raw = str(state["raw"])
    baseline_unparsed = str(state["unparsed"])
    baseline_hash = sha256_text(baseline_raw)

    def matches_filter(msg: dict[str, object]) -> bool:
        if not args.include_self and str(msg["agent"]) == args.agent:
            return False
        if args.only_mentions:
            msg_mentions = list(msg.get("mentions", []))  # type: ignore[arg-type]
            return is_mentioned([str(x) for x in msg_mentions], args.agent)
        return True

    def check_state(cur: dict[str, object]) -> dict[str, object] | None:
        nonlocal since, skipped_count, baseline_raw, baseline_unparsed, baseline_hash
        messages = list(cur["messages"])  # type: ignore[arg-type]
        new_msgs = [m for m in messages if int(m["seq"]) > since]
        matching = [m for m in new_msgs if matches_filter(m)]
        if matching:
            return {
                "event": "message",
                "id": chat_id,
                "path": cur["path"],
                "status": cur["status"],
                "since": since,
                "last_seq": cur["last_seq"],
                "only_mentions": args.only_mentions,
                "skipped_count": skipped_count + (len(new_msgs) - len(matching)),
                "new_messages": matching,
            }

        cur_raw = str(cur["raw"])
        cur_unparsed = str(cur["unparsed"])
        cur_hash = sha256_text(cur_raw)

        # Only self-authored or non-mentioning structured messages arrived; advance cursor silently.
        if new_msgs and not matching and cur_unparsed == baseline_unparsed:
            skipped_count += sum(
                1 for m in new_msgs if str(m["agent"]) != args.agent
            )
            since = int(cur["last_seq"])
            baseline_raw = cur_raw
            baseline_hash = cur_hash

        if cur["status"] == "closed":
            return {
                "event": "closed",
                "id": chat_id,
                "path": cur["path"],
                "status": "closed",
                "since": since,
                "last_seq": cur["last_seq"],
                "skipped_count": skipped_count,
                "new_messages": [],
            }

        # Direct manual edit outside structured md-chat markers.
        if cur_hash != baseline_hash and cur_unparsed != baseline_unparsed:
            added_text = compute_added_text(baseline_raw, cur_raw)
            if args.only_mentions and not is_mentioned(extract_mentions(added_text), args.agent):
                baseline_raw = cur_raw
                baseline_unparsed = cur_unparsed
                baseline_hash = cur_hash
                return None
            return {
                "event": "file_changed",
                "id": chat_id,
                "path": cur["path"],
                "status": cur["status"],
                "since": since,
                "last_seq": cur["last_seq"],
                "added_text": added_text,
                "new_messages": [],
            }

        return None

    # Immediate check closes the race window between `send` and starting `watch`.
    immediate = check_state(state)
    if immediate is not None:
        emit(immediate)
        return 0

    deadline = None if args.timeout == 0 else (time.monotonic() + args.timeout)
    last_sig = baseline_sig

    while True:
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                emit(
                    {
                        "event": "timeout",
                        "id": chat_id,
                        "path": str(path),
                        "status": state["status"],
                        "since": since,
                        "last_seq": state["last_seq"],
                        "new_messages": [],
                    }
                )
                return EXIT_TIMEOUT
            time.sleep(min(args.interval, remaining))
        else:
            time.sleep(args.interval)

        sig = stat_signature(path)
        if sig is None:
            emit(
                {
                    "event": "deleted",
                    "id": chat_id,
                    "path": str(path),
                    "since": since,
                }
            )
            return 1
        if sig == last_sig:
            continue
        last_sig = sig

        try:
            state = read_state(chat_dir, chat_id)
        except FileNotFoundError:
            emit(
                {
                    "event": "deleted",
                    "id": chat_id,
                    "path": str(path),
                    "since": since,
                }
            )
            return 1

        event = check_state(state)
        if event is not None:
            emit(event)
            return 0


def cmd_list(args: argparse.Namespace) -> int:
    chat_dir = resolve_chat_dir(args.dir)
    if not chat_dir.exists():
        emit({"dir": str(chat_dir), "conversations": []})
        return 0

    items: list[dict[str, object]] = []
    for entry in sorted(chat_dir.glob("*.md")):
        chat_id = entry.stem
        if not ID_RE.fullmatch(chat_id):
            continue
        try:
            state = read_state(chat_dir, chat_id)
        except OSError:
            continue
        items.append(
            {
                "id": state["id"],
                "title": state["title"],
                "status": state["status"],
                "message_count": state["message_count"],
                "last_seq": state["last_seq"],
                "updated_at": state["updated_at"],
                "path": state["path"],
            }
        )

    items.sort(key=lambda item: str(item.get("updated_at", "")), reverse=True)
    emit({"dir": str(chat_dir), "conversations": items})
    return 0


def cmd_path(args: argparse.Namespace) -> int:
    chat_dir = resolve_chat_dir(args.dir)
    print(chat_file_path(chat_dir, args.id))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Shared Markdown conversation tool for multi-agent communication."
    )
    parser.add_argument(
        "--dir",
        help=f"Override conversation directory (default: $MD_CHAT_DIR or <tmp>/{DEFAULT_SUBDIR}).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_create = sub.add_parser("create", help="Create a new conversation Markdown file.")
    p_create.add_argument("--id", help="Optional custom conversation id.")
    p_create.add_argument("--title", help="Optional conversation topic/title.")
    p_create.add_argument("--agent", help="Sender agent name (required if sending initial message).")
    p_create.add_argument(
        "--mention",
        action="append",
        help="Add @<agent> mention to the initial message (repeatable).",
    )
    msg_group = p_create.add_mutually_exclusive_group()
    msg_group.add_argument("--message", "-m", help="Initial message text.")
    msg_group.add_argument("--message-file", help="Read initial message from file.")
    msg_group.add_argument("--stdin", action="store_true", help="Read initial message from stdin.")
    p_create.set_defaults(func=cmd_create)

    p_read = sub.add_parser("read", help="Read a conversation Markdown file.")
    p_read.add_argument("id", help="Conversation id.")
    p_read.add_argument("--since", type=int, help="Only return messages with seq > SINCE.")
    p_read.add_argument("--tail", type=int, help="Only return the last N messages.")
    p_read.add_argument("--raw", action="store_true", help="Output raw Markdown content.")
    p_read.set_defaults(func=cmd_read)

    p_send = sub.add_parser("send", help="Append a reply to a conversation.")
    p_send.add_argument("id", help="Conversation id.")
    p_send.add_argument("--agent", required=True, help="Sender agent name.")
    p_send.add_argument(
        "--mention",
        action="append",
        help="Add @<agent> mention to the message if not already present (repeatable).",
    )
    p_send.add_argument("--close", action="store_true", help="Mark conversation closed after sending.")
    p_send.add_argument("--force", action="store_true", help="Allow sending to a closed conversation.")
    send_group = p_send.add_mutually_exclusive_group(required=True)
    send_group.add_argument("--message", "-m", help="Message text.")
    send_group.add_argument("--message-file", help="Read message from file.")
    send_group.add_argument("--stdin", action="store_true", help="Read message from stdin.")
    p_send.set_defaults(func=cmd_send)

    p_watch = sub.add_parser("watch", help="Wait for new replies or edits in a conversation.")
    p_watch.add_argument("id", help="Conversation id.")
    p_watch.add_argument("--agent", required=True, help="Current agent name (ignores own replies unless --include-self).")
    p_watch.add_argument("--since", type=int, help="Wait for messages with seq > SINCE (default: current last_seq).")
    p_watch.add_argument(
        "--only-mentions",
        action="store_true",
        help="Only wake up when a new message mentions @<agent> (or @all / @everyone).",
    )
    p_watch.add_argument("--include-self", action="store_true", help="Wake up even for messages authored by --agent.")
    p_watch.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_WATCH_TIMEOUT,
        help=f"Seconds to wait before returning exit code {EXIT_TIMEOUT} (0 = no timeout; default: {int(DEFAULT_WATCH_TIMEOUT)}).",
    )
    p_watch.add_argument(
        "--interval",
        type=float,
        default=DEFAULT_POLL_INTERVAL,
        help=f"Poll interval in seconds (default: {DEFAULT_POLL_INTERVAL}).",
    )
    p_watch.set_defaults(func=cmd_watch)

    p_close = sub.add_parser("close", help="Mark a conversation as closed.")
    p_close.add_argument("id", help="Conversation id.")
    p_close.add_argument("--agent", help="Agent closing the conversation.")
    close_group = p_close.add_mutually_exclusive_group()
    close_group.add_argument("--message", "-m", help="Optional closing message.")
    close_group.add_argument("--message-file", help="Read closing message from file.")
    close_group.add_argument("--stdin", action="store_true", help="Read closing message from stdin.")
    p_close.set_defaults(func=cmd_close)

    p_list = sub.add_parser("list", help="List conversations in the chat directory.")
    p_list.set_defaults(func=cmd_list)

    p_path = sub.add_parser("path", help="Print the full path for a conversation id.")
    p_path.add_argument("id", help="Conversation id.")
    p_path.set_defaults(func=cmd_path)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except Exception as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
