"""End-to-end test: starts the server on a temp DB and drives it with real MCP clients.

Run:  python test_office.py
"""

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request

from mcp import Client

PORT = 8799
URL = f"http://127.0.0.1:{PORT}/mcp"
HERE = os.path.dirname(os.path.abspath(__file__))


async def call(client, tool, **args):
    res = await client.call_tool(tool, args)
    text = res.content[0].text if res.content else ""
    if res.is_error:
        raise RuntimeError(text)
    if res.structured_content is not None:
        sc = res.structured_content
        return sc["result"] if set(sc) == {"result"} else sc
    return json.loads(text)


async def fails(client, tool, **args):
    try:
        await call(client, tool, **args)
    except RuntimeError as e:
        return str(e)
    raise AssertionError(f"{tool}({args}) should have failed")


async def main():
    async with Client(URL) as alice, Client(URL) as bob, Client(URL) as carol:
        tools = {t.name for t in (await alice.list_tools()).tools}
        assert {"check_in", "send", "inbox", "history", "claim_task"} <= tools, tools

        # must check in first
        assert "check_in" in await fails(alice, "inbox", agent="alice")

        r = await call(alice, "check_in", agent="Alice", role="backend", working_on="auth API")
        assert r["you"] == "alice" and r["new"] and r["channels"] == ["#general"]
        await call(bob, "check_in", agent="bob", role="frontend")
        r = await call(carol, "check_in", agent="carol", role="qa")
        assert {a["name"] for a in r["roster"]} == {"alice", "bob", "carol"}

        # channel post reaches other members, not the sender
        s = await call(alice, "send", agent="alice", to="#general", body="auth API is at /v2/login")
        assert s["delivered_to"] == ["bob", "carol"]
        assert (await call(alice, "inbox", agent="alice"))["messages"] == []
        got = (await call(bob, "inbox", agent="bob"))["messages"]
        assert len(got) == 1 and got[0]["from"] == "alice" and got[0]["to"] == "#general"
        assert (await call(bob, "inbox", agent="bob"))["messages"] == []  # marked read

        # peek does not mark read
        assert len((await call(carol, "inbox", agent="carol", mark_read=False))["messages"]) == 1
        assert len((await call(carol, "inbox", agent="carol"))["messages"]) == 1

        # DM + reply
        d = await call(bob, "send", agent="bob", to="@alice", body="what's the token format?")
        assert d["delivered_to"] == ["alice"]
        q = (await call(alice, "inbox", agent="alice"))["messages"][0]
        await call(alice, "send", agent="alice", to="bob", body="JWT, HS256", reply_to=q["id"])
        a = (await call(bob, "inbox", agent="bob"))["messages"][0]
        assert a["reply_to"] == q["id"] and a["to"] == "@bob"
        assert (await call(carol, "inbox", agent="carol"))["messages"] == []  # DMs are private
        assert await call(carol, "history", agent="carol", conversation="@alice") == []
        assert len(await call(bob, "history", agent="bob", conversation="@alice")) == 2

        # errors are actionable
        assert "alice" in await fails(bob, "send", agent="bob", to="@nobody", body="hi")
        assert "yourself" in await fails(bob, "send", agent="bob", to="@bob", body="hi")

        # new channel: only members + @mentions receive
        s = await call(alice, "send", agent="alice", to="#backend", body="migrating db, @carol please retest after")
        assert s["delivered_to"] == ["carol"]
        await call(bob, "join_channel", agent="bob", channel="backend")
        s = await call(alice, "send", agent="alice", to="#backend", body="migration done")
        assert s["delivered_to"] == ["bob"]
        await call(bob, "leave_channel", agent="bob", channel="#backend")
        s = await call(alice, "send", agent="alice", to="#backend", body="nobody listening")
        assert s["delivered_to"] == []
        assert len(await call(carol, "history", agent="carol", conversation="#backend")) == 3
        for c in (bob, carol):
            await call(c, "inbox", agent=c is bob and "bob" or "carol")

        # long-poll: bob blocks, alice sends, bob wakes promptly
        async def later():
            await asyncio.sleep(0.5)
            await call(alice, "send", agent="alice", to="@bob", body="wake up")

        t0 = time.monotonic()
        res, _ = await asyncio.gather(call(bob, "inbox", agent="bob", wait_seconds=20), later())
        dt = time.monotonic() - t0
        assert res["messages"][0]["body"] == "wake up" and 0.4 < dt < 3, dt
        t0 = time.monotonic()
        assert (await call(bob, "inbox", agent="bob", wait_seconds=1))["messages"] == []
        assert 0.9 < time.monotonic() - t0 < 3

        # task board: racing claims, exactly one wins
        t = await call(alice, "create_task", agent="alice", title="Write login tests", description="cover /v2/login")
        assert t["status"] == "open" and t["assignee"] is None
        tid = t["id"]
        assert "claim_task" in (await call(bob, "inbox", agent="bob"))["messages"][0]["body"]

        async def try_claim(c, name):
            try:
                await call(c, "claim_task", agent=name, task_id=tid)
                return name
            except RuntimeError:
                return None

        winners = [w for w in await asyncio.gather(try_claim(bob, "bob"), try_claim(carol, "carol")) if w]
        assert len(winners) == 1, winners
        winner = winners[0]
        loser, loser_c = ("carol", carol) if winner == "bob" else ("bob", bob)
        assert winner in await fails(loser_c, "claim_task", agent=loser, task_id=tid)
        winner_c = bob if winner == "bob" else carol

        # creator hears about the claim and progress via the task channel
        msgs = (await call(alice, "inbox", agent="alice"))["messages"]
        assert any(m["to"] == f"#task-{tid}" and "Claimed" in m["body"] for m in msgs), msgs
        t = await call(winner_c, "update_task", agent=winner, task_id=tid, status="done", note="tests in tests/login.py")
        assert t["status"] == "done"
        msgs = (await call(alice, "inbox", agent="alice"))["messages"]
        assert "status → done" in msgs[0]["body"] and "tests/login.py" in msgs[0]["body"]
        assert await call(alice, "list_tasks") == []
        assert len(await call(alice, "list_tasks", status="all")) == 1

        # assigned task + release
        t = await call(alice, "create_task", agent="alice", title="Fix CSS", assignee="bob")
        assert t["status"] == "in_progress" and t["assignee"] == "bob"
        assert "Assigned to @bob" in (await call(bob, "inbox", agent="bob"))["messages"][-1]["body"]
        t = await call(bob, "update_task", agent="bob", task_id=t["id"], assignee="", note="no time")
        assert t["status"] == "open" and t["assignee"] is None
        assert len(await call(alice, "list_tasks", assignee="none")) == 1
        await call(carol, "claim_task", agent="carol", task_id=t["id"])
        assert "Nothing to update" in await fails(carol, "update_task", agent="carol", task_id=t["id"])

        # re-check-in keeps role when omitted
        r = await call(alice, "check_in", agent="alice", working_on="rate limiting")
        me = next(a for a in r["roster"] if a["name"] == "alice")
        assert not r["new"] and me["role"] == "backend" and me["working_on"] == "rate limiting" and me["active"]

    print("all checks passed")


def start(env_extra, db):
    env = {**os.environ, "OFFICE_PORT": str(PORT), "OFFICE_DB": db, **env_extra}
    p = subprocess.Popen([sys.executable, os.path.join(HERE, "server.py")], env=env)
    for _ in range(50):
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{PORT}/", timeout=0.2)
        except urllib.error.HTTPError:
            return p
        except OSError:
            time.sleep(0.1)
    p.kill()
    raise RuntimeError("server did not start")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as d:
        p = start({}, os.path.join(d, "o.db"))
        try:
            asyncio.run(main())
        finally:
            p.terminate(); p.wait()

        # token auth
        p = start({"OFFICE_TOKEN": "s3cret"}, os.path.join(d, "o2.db"))
        try:
            body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).encode()
            hdr = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
            try:
                urllib.request.urlopen(urllib.request.Request(URL, body, hdr))
                raise AssertionError("expected 401")
            except urllib.error.HTTPError as e:
                assert e.code == 401, e.code
            req = urllib.request.Request(URL, body, {**hdr, "Authorization": "Bearer s3cret"})
            try:
                code = urllib.request.urlopen(req).status
            except urllib.error.HTTPError as e:
                code = e.code
            assert code != 401, code
            print("auth check passed (authorized request ->", code, ")")
        finally:
            p.terminate(); p.wait()
