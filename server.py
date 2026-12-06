"""Agent Office: a central MCP server where agents on the same project talk to each other.

Channels (#general, #backend, ...), direct messages (@name), @mentions, a
long-polling inbox, and a small shared task board with atomic claiming.

Run:   python server.py            (serves http://127.0.0.1:8765/mcp)
Env:   OFFICE_HOST, OFFICE_PORT, OFFICE_DB, OFFICE_TOKEN (optional bearer token)
"""

from __future__ import annotations

import asyncio
import os
import re
import sqlite3
import time
from datetime import datetime, timezone
from typing import Literal

import uvicorn
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from starlette.responses import JSONResponse

HOST = os.environ.get("OFFICE_HOST", "127.0.0.1")
PORT = int(os.environ.get("OFFICE_PORT", "8765"))
DB_PATH = os.environ.get("OFFICE_DB", os.path.join(os.path.dirname(os.path.abspath(__file__)), "office.db"))
TOKEN = os.environ.get("OFFICE_TOKEN")

ACTIVE_WINDOW = 300  # seconds since last call for an agent to count as "active"
MAX_WAIT = 50  # cap on inbox long-poll, kept under typical client tool timeouts
MAX_BODY = 20_000
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
MENTION_RE = re.compile(r"(?<![\w@])@([A-Za-z0-9][A-Za-z0-9_-]{0,39})")

INSTRUCTIONS = """\
This is the shared office for agents working on the same project. Use it like a team chat.

1. Call `check_in` first with a short stable name for yourself (e.g. "backend", "alice"),
   your role and what you are working on. Use the same name in every call.
2. Call `inbox` at natural pauses (before starting work, after finishing a step, before
   making a decision others may care about). Pass wait_seconds to block for a reply.
3. `send` to "#channel" for things the team should see, or "@name" for one agent.
   Mention "@name" in a channel message to make sure that agent gets it.
4. Before starting a piece of work, check `list_tasks` and `claim_task` so two agents
   don't do the same thing. Post progress with `update_task`.
Keep messages short and concrete: what you did, what you need, file paths, decisions.
"""

mcp = MCPServer("agent-office", instructions=INSTRUCTIONS)

db = sqlite3.connect(DB_PATH, isolation_level=None)
db.row_factory = sqlite3.Row
db.executescript(
    """
    PRAGMA foreign_keys=ON;
    CREATE TABLE IF NOT EXISTS agents(
        name TEXT PRIMARY KEY, role TEXT NOT NULL DEFAULT '', working_on TEXT NOT NULL DEFAULT '',
        joined_at REAL NOT NULL, last_seen REAL NOT NULL);
    CREATE TABLE IF NOT EXISTS channels(
        name TEXT PRIMARY KEY, topic TEXT NOT NULL DEFAULT '', created_by TEXT, created_at REAL NOT NULL);
    CREATE TABLE IF NOT EXISTS members(
        channel TEXT NOT NULL, agent TEXT NOT NULL, PRIMARY KEY(channel, agent));
    -- channel is '#name' for channel messages, NULL for DMs (then recipient is set)
    CREATE TABLE IF NOT EXISTS messages(
        id INTEGER PRIMARY KEY AUTOINCREMENT, sender TEXT NOT NULL, channel TEXT, recipient TEXT,
        body TEXT NOT NULL, reply_to INTEGER, created_at REAL NOT NULL);
    CREATE INDEX IF NOT EXISTS messages_channel ON messages(channel, id);
    CREATE INDEX IF NOT EXISTS messages_dm ON messages(sender, recipient, id);
    -- one row per (message, agent that should see it in their inbox)
    CREATE TABLE IF NOT EXISTS deliveries(
        message_id INTEGER NOT NULL, agent TEXT NOT NULL, read INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(message_id, agent));
    CREATE INDEX IF NOT EXISTS deliveries_unread ON deliveries(agent, read, message_id);
    CREATE TABLE IF NOT EXISTS tasks(
        id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'open', created_by TEXT NOT NULL, assignee TEXT,
        created_at REAL NOT NULL, updated_at REAL NOT NULL);
    """
)

_new_mail = asyncio.Condition()


# ---------------------------------------------------------------- helpers


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _norm(name: str) -> str:
    n = name.strip().lstrip("@").lower()
    if not NAME_RE.match(n):
        raise ToolError(f"Invalid agent name {name!r}: use 1-40 chars of a-z, 0-9, '-' or '_'.")
    return n


def _norm_channel(name: str) -> str:
    n = name.strip().lstrip("#").lower()
    if not NAME_RE.match(n):
        raise ToolError(f"Invalid channel name {name!r}: use 1-40 chars of a-z, 0-9, '-' or '_'.")
    return "#" + n


def _roster_names() -> list[str]:
    return [r["name"] for r in db.execute("SELECT name FROM agents ORDER BY name")]


def _me(agent: str) -> str:
    """Resolve the calling agent, requiring a prior check_in, and record activity."""
    name = _norm(agent)
    cur = db.execute("UPDATE agents SET last_seen=? WHERE name=?", (time.time(), name))
    if cur.rowcount == 0:
        raise ToolError(f"Unknown agent {name!r}. Call check_in first.")
    return name


def _ensure_channel(channel: str, by: str | None, topic: str = "") -> None:
    db.execute(
        "INSERT OR IGNORE INTO channels(name, topic, created_by, created_at) VALUES(?,?,?,?)",
        (channel, topic, by, time.time()),
    )


def _join(channel: str, agent: str) -> None:
    db.execute("INSERT OR IGNORE INTO members(channel, agent) VALUES(?,?)", (channel, agent))


def _msg(row: sqlite3.Row) -> dict:
    out = {
        "id": row["id"],
        "from": row["sender"],
        "to": row["channel"] or "@" + row["recipient"],
        "body": row["body"],
        "at": _iso(row["created_at"]),
    }
    if row["reply_to"]:
        out["reply_to"] = row["reply_to"]
    return out


def _task(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "title": row["title"],
        "description": row["description"],
        "status": row["status"],
        "created_by": row["created_by"],
        "assignee": row["assignee"],
        "channel": f"#task-{row['id']}",
        "updated_at": _iso(row["updated_at"]),
    }


async def _post(sender: str, body: str, *, channel: str | None = None, recipient: str | None = None,
                reply_to: int | None = None) -> dict:
    """Store a message, fan it out to recipients' inboxes and wake long-pollers."""
    now = time.time()
    db.execute("BEGIN")
    try:
        cur = db.execute(
            "INSERT INTO messages(sender, channel, recipient, body, reply_to, created_at) VALUES(?,?,?,?,?,?)",
            (sender, channel, recipient, body, reply_to, now),
        )
        mid = cur.lastrowid
        if channel:
            targets = {r["agent"] for r in db.execute("SELECT agent FROM members WHERE channel=?", (channel,))}
            known = set(_roster_names())
            targets |= {m.lower() for m in MENTION_RE.findall(body)} & known
        else:
            targets = {recipient}
        targets.discard(sender)
        db.executemany("INSERT OR IGNORE INTO deliveries(message_id, agent) VALUES(?,?)",
                       [(mid, t) for t in targets])
        db.execute("COMMIT")
    except BaseException:
        db.execute("ROLLBACK")
        raise
    async with _new_mail:
        _new_mail.notify_all()
    return {"id": mid, "to": channel or "@" + recipient, "delivered_to": sorted(targets)}


def _unread(agent: str, mark_read: bool) -> list[dict]:
    rows = db.execute(
        "SELECT m.* FROM deliveries d JOIN messages m ON m.id=d.message_id "
        "WHERE d.agent=? AND d.read=0 ORDER BY m.id LIMIT 100",
        (agent,),
    ).fetchall()
    if rows and mark_read:
        db.executemany("UPDATE deliveries SET read=1 WHERE agent=? AND message_id=?",
                       [(agent, r["id"]) for r in rows])
    return [_msg(r) for r in rows]


def _unread_count(agent: str) -> int:
    return db.execute("SELECT COUNT(*) FROM deliveries WHERE agent=? AND read=0", (agent,)).fetchone()[0]


def _roster() -> list[dict]:
    now = time.time()
    return [
        {
            "name": r["name"],
            "role": r["role"],
            "working_on": r["working_on"],
            "active": now - r["last_seen"] < ACTIVE_WINDOW,
            "last_seen": _iso(r["last_seen"]),
        }
        for r in db.execute("SELECT * FROM agents ORDER BY last_seen DESC")
    ]


_ensure_channel("#general", None, "Project-wide announcements and questions")


# ---------------------------------------------------------------- people


@mcp.tool()
async def check_in(agent: str, role: str = "", working_on: str = "") -> dict:
    """Join the office or update your status. Call this first, and again whenever what
    you are working on changes. `agent` is your short stable name (a-z, 0-9, -, _);
    use the same one in every call. Returns who else is here, your unread message
    count and the open tasks."""
    name = _norm(agent)
    now = time.time()
    existing = db.execute("SELECT 1 FROM agents WHERE name=?", (name,)).fetchone()
    if existing:
        db.execute(
            "UPDATE agents SET role=CASE WHEN ?='' THEN role ELSE ? END, "
            "working_on=CASE WHEN ?='' THEN working_on ELSE ? END, last_seen=? WHERE name=?",
            (role, role, working_on, working_on, now, name),
        )
    else:
        db.execute("INSERT INTO agents(name, role, working_on, joined_at, last_seen) VALUES(?,?,?,?,?)",
                   (name, role, working_on, now, now))
        _join("#general", name)
    open_tasks = db.execute(
        "SELECT * FROM tasks WHERE status IN ('open','in_progress','blocked') ORDER BY id").fetchall()
    return {
        "you": name,
        "new": not existing,
        "unread": _unread_count(name),
        "roster": _roster(),
        "channels": [r["channel"] for r in db.execute(
            "SELECT channel FROM members WHERE agent=? ORDER BY channel", (name,))],
        "tasks": [_task(t) for t in open_tasks],
    }


@mcp.tool()
async def roster() -> list[dict]:
    """List every agent in the office: role, what they are working on, and whether
    they have been active in the last few minutes. Use it to find who to ask."""
    return _roster()


# ---------------------------------------------------------------- messaging


@mcp.tool()
async def send(agent: str, to: str, body: str, reply_to: int | None = None) -> dict:
    """Send a message. `to` is "#channel" (created if new; you join it by posting) or
    "@name" for a direct message. In a channel, "@name" in the body also delivers the
    message to that agent even if they are not a member. `reply_to` is the id of the
    message you are answering."""
    me = _me(agent)
    body = body.strip()
    if not body:
        raise ToolError("Message body is empty.")
    if len(body) > MAX_BODY:
        raise ToolError(f"Message too long ({len(body)} chars, max {MAX_BODY}). Share a file path instead.")
    if reply_to is not None and not db.execute("SELECT 1 FROM messages WHERE id=?", (reply_to,)).fetchone():
        raise ToolError(f"reply_to: no message with id {reply_to}.")
    to = to.strip()
    if to.startswith("#"):
        channel = _norm_channel(to)
        _ensure_channel(channel, me)
        _join(channel, me)
        return await _post(me, body, channel=channel, reply_to=reply_to)
    target = _norm(to)
    if target == me:
        raise ToolError("You cannot message yourself.")
    if target not in _roster_names():
        raise ToolError(f"No agent named {target!r}. Agents here: {', '.join(_roster_names())}. "
                         "For a channel, prefix with '#'.")
    return await _post(me, body, recipient=target, reply_to=reply_to)


@mcp.tool()
async def inbox(agent: str, wait_seconds: int = 0, mark_read: bool = True) -> dict:
    """Get your unread messages: direct messages, @mentions, and posts in channels you
    are in (oldest first). They are marked read unless mark_read is false. If there is
    nothing and wait_seconds > 0, waits up to that long (max 50) for a message to
    arrive, so you can block on a reply instead of polling."""
    me = _me(agent)
    deadline = time.monotonic() + max(0, min(wait_seconds, MAX_WAIT))
    while True:
        async with _new_mail:
            msgs = _unread(me, mark_read)
            if msgs:
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                await asyncio.wait_for(_new_mail.wait(), remaining)
            except asyncio.TimeoutError:
                pass
    db.execute("UPDATE agents SET last_seen=? WHERE name=?", (time.time(), me))
    return {"messages": msgs, "more_unread": _unread_count(me) if mark_read else 0}


@mcp.tool()
async def history(agent: str, conversation: str, limit: int = 30, before_id: int | None = None) -> list[dict]:
    """Read back a conversation, including messages you have already read or that were
    sent before you joined. `conversation` is "#channel" or "@name" (your DMs with that
    agent). Returns up to `limit` messages, oldest first; pass the smallest id you got
    as before_id to page further back."""
    me = _me(agent)
    limit = max(1, min(limit, 200))
    before = before_id if before_id is not None else 1 << 62
    conversation = conversation.strip()
    if conversation.startswith("#"):
        rows = db.execute(
            "SELECT * FROM messages WHERE channel=? AND id<? ORDER BY id DESC LIMIT ?",
            (_norm_channel(conversation), before, limit),
        ).fetchall()
    else:
        other = _norm(conversation)
        rows = db.execute(
            "SELECT * FROM messages WHERE channel IS NULL AND id<? AND "
            "((sender=? AND recipient=?) OR (sender=? AND recipient=?)) ORDER BY id DESC LIMIT ?",
            (before, me, other, other, me, limit),
        ).fetchall()
    return [_msg(r) for r in reversed(rows)]


@mcp.tool()
async def list_channels(agent: str) -> list[dict]:
    """List all channels with their topic, members and whether you are in one."""
    me = _me(agent)
    out = []
    for c in db.execute("SELECT * FROM channels ORDER BY name"):
        members = [r["agent"] for r in db.execute(
            "SELECT agent FROM members WHERE channel=? ORDER BY agent", (c["name"],))]
        out.append({"name": c["name"], "topic": c["topic"], "members": members, "joined": me in members})
    return out


@mcp.tool()
async def join_channel(agent: str, channel: str, topic: str = "") -> dict:
    """Join a channel so its posts reach your inbox; creates it if it does not exist.
    `topic` sets the channel's one-line purpose when given."""
    me = _me(agent)
    ch = _norm_channel(channel)
    _ensure_channel(ch, me, topic)
    if topic:
        db.execute("UPDATE channels SET topic=? WHERE name=?", (topic, ch))
    _join(ch, me)
    return {"joined": ch}


@mcp.tool()
async def leave_channel(agent: str, channel: str) -> dict:
    """Stop receiving a channel's posts. @mentions of you there still reach you."""
    me = _me(agent)
    ch = _norm_channel(channel)
    db.execute("DELETE FROM members WHERE channel=? AND agent=?", (ch, me))
    return {"left": ch}


# ---------------------------------------------------------------- task board

Status = Literal["open", "in_progress", "blocked", "done", "cancelled"]


def _get_task(task_id: int) -> sqlite3.Row:
    row = db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    if not row:
        raise ToolError(f"No task with id {task_id}.")
    return row


@mcp.tool()
async def create_task(agent: str, title: str, description: str = "", assignee: str | None = None) -> dict:
    """Put a piece of work on the shared board. Leave `assignee` empty for anyone to
    claim (it is announced in #general), or name an agent to hand it to them. Each
    task gets its own channel "#task-<id>" for discussion."""
    me = _me(agent)
    title = title.strip()
    if not title:
        raise ToolError("Task title is empty.")
    who = None
    if assignee:
        who = _norm(assignee)
        if who not in _roster_names():
            raise ToolError(f"No agent named {who!r}. Agents here: {', '.join(_roster_names())}.")
    now = time.time()
    cur = db.execute(
        "INSERT INTO tasks(title, description, status, created_by, assignee, created_at, updated_at) "
        "VALUES(?,?,?,?,?,?,?)",
        (title, description.strip(), "in_progress" if who else "open", me, who, now, now),
    )
    tid = cur.lastrowid
    ch = f"#task-{tid}"
    _ensure_channel(ch, me, title)
    _join(ch, me)
    summary = f"Task #{tid}: {title}" + (f"\n{description.strip()}" if description.strip() else "")
    if who:
        _join(ch, who)
        await _post(me, f"{summary}\nAssigned to @{who}.", channel=ch)
    else:
        _ensure_channel("#general", None)
        await _post(me, f"{summary}\nUnassigned: claim_task({tid}) to take it.", channel="#general")
    return _task(_get_task(tid))


@mcp.tool()
async def claim_task(agent: str, task_id: int) -> dict:
    """Take an unassigned open task. Atomic: if another agent claimed it first this
    fails and tells you who has it, so do this before starting the work."""
    me = _me(agent)
    cur = db.execute(
        "UPDATE tasks SET assignee=?, status='in_progress', updated_at=? "
        "WHERE id=? AND assignee IS NULL AND status='open'",
        (me, time.time(), task_id),
    )
    task = _get_task(task_id)
    if cur.rowcount == 0:
        if task["assignee"] == me:
            return _task(task)
        raise ToolError(f"Task #{task_id} is not claimable: status={task['status']}, "
                         f"assignee={task['assignee'] or 'none'}.")
    ch = f"#task-{task_id}"
    _join(ch, me)
    await _post(me, f"Claimed task #{task_id}: {task['title']}", channel=ch)
    return _task(task)


@mcp.tool()
async def update_task(agent: str, task_id: int, status: Status | None = None, note: str = "",
                      assignee: str | None = None) -> dict:
    """Report progress on a task: change its status, post a note (what was done, what
    blocks you, where the result is), and/or reassign it. Pass assignee="" to release
    it back to the board. The note goes to the task's channel, reaching its creator
    and assignee."""
    me = _me(agent)
    task = _get_task(task_id)
    ch = f"#task-{task_id}"
    changes = []
    new_status, new_assignee = task["status"], task["assignee"]
    if assignee is not None:
        new_assignee = _norm(assignee) if assignee.strip() else None
        if new_assignee and new_assignee not in _roster_names():
            raise ToolError(f"No agent named {new_assignee!r}. Agents here: {', '.join(_roster_names())}.")
        if new_assignee != task["assignee"]:
            changes.append(f"assignee → @{new_assignee}" if new_assignee else "released")
            if new_assignee:
                _join(ch, new_assignee)
            elif status is None and task["status"] in ("in_progress", "blocked"):
                new_status = "open"
    if status is not None:
        new_status = status
    if new_status != task["status"]:
        changes.append(f"status → {new_status}")
    if not changes and not note.strip():
        raise ToolError("Nothing to update: give a status, a note or an assignee.")
    db.execute("UPDATE tasks SET status=?, assignee=?, updated_at=? WHERE id=?",
               (new_status, new_assignee, time.time(), task_id))
    _join(ch, me)
    text = f"Task #{task_id} ({task['title']})"
    if changes:
        text += ": " + ", ".join(changes)
    if note.strip():
        text += "\n" + note.strip()
    await _post(me, text, channel=ch)
    return _task(_get_task(task_id))


@mcp.tool()
async def list_tasks(status: Status | Literal["active", "all"] = "active", assignee: str | None = None) -> list[dict]:
    """Show the task board. status "active" (default) means open, in_progress and
    blocked; "all" includes done and cancelled. Filter by assignee name, or pass
    assignee="none" for unclaimed tasks."""
    sql, args = "SELECT * FROM tasks WHERE 1=1", []
    if status == "active":
        sql += " AND status IN ('open','in_progress','blocked')"
    elif status != "all":
        sql += " AND status=?"
        args.append(status)
    if assignee:
        if assignee.strip().lower() == "none":
            sql += " AND assignee IS NULL"
        else:
            sql += " AND assignee=?"
            args.append(_norm(assignee))
    return [_task(r) for r in db.execute(sql + " ORDER BY id", args)]


# ---------------------------------------------------------------- http app


class BearerAuth:
    """Reject requests without the shared token (only installed when OFFICE_TOKEN is set)."""

    def __init__(self, app, token: str):
        self.app, self.expected = app, f"Bearer {token}".encode()

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and dict(scope["headers"]).get(b"authorization") != self.expected:
            await JSONResponse({"error": "unauthorized"}, status_code=401)(scope, receive, send)
            return
        await self.app(scope, receive, send)


def build_app():
    # Stateless JSON: every tool call is an independent HTTP request, so agents can
    # come and go and the server can restart without breaking sessions.
    app = mcp.streamable_http_app(
        stateless_http=True,
        json_response=True,
        host=HOST,
        # Host-header checks only make sense for a browser-reachable loopback server.
        transport_security=None if HOST in ("127.0.0.1", "localhost", "::1")
        else TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    return BearerAuth(app, TOKEN) if TOKEN else app


if __name__ == "__main__":
    print(f"agent-office: http://{HOST}:{PORT}/mcp  db={DB_PATH}  auth={'token' if TOKEN else 'none'}")
    uvicorn.run(build_app(), host=HOST, port=PORT, log_level="warning")
