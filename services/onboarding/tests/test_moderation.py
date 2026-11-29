"""Deleting what is in a channel (moderation.py, docs/moderation.md; MSG-24)."""
# ruff: noqa: F811 — the fixtures come from test_events / test_checkin

from __future__ import annotations

import datetime as dt
import json
import time

import pytest
from coincurve import PrivateKey
from fastapi.testclient import TestClient

from belfry_onboarding import events, followers, mentions, moderation, webthreads
from belfry_onboarding.app import create_app

from .test_checkin import cw  # noqa: F401 — fixtures
from .test_events import HOST, World, member, pk, rsvc, world  # noqa: F401 — fixtures
from .test_holder_invites import nip98

CH = "garden"
POD = "pod-roof"
EV = "ev-20261201-abcd"
URL = "https://belfry.belfry.test/api/v1/message-delete"


@pytest.fixture
def mw(cw: World, monkeypatch) -> World:
    """The groups relay does what a 9005 says (zooid drops the events it names), unless
    ``mw.lazy``: then it keeps them and only the 9005 tells."""
    cw.lazy = False  # type: ignore[attr-defined]
    cw.fail = False  # type: ignore[attr-defined]

    def publish(svc, kind, tags, content=""):
        if cw.fail:
            return False
        cw.put(cw.gkey, kind, tags, content)
        if kind == 9005 and not cw.lazy:
            gone = {t[1] for t in tags if t[0] == "e"}
            cw.grp.events = [e for e in cw.grp.events if e["id"] not in gone]
        return True

    monkeypatch.setattr(events, "publish", publish)
    moderation.PER_CALLER.__init__(1000, 60)
    return cw


def post(c, key, data):
    body = json.dumps(data).encode()
    time.sleep(1.05)
    return c.post(
        "/api/v1/message-delete",
        content=body,
        headers={**HOST, "Authorization": nip98(key, URL, "POST", body)},
    )


def channel(w: World, creator: PrivateKey, group: str = CH) -> None:
    w.put(creator, 9007, [["h", group]])
    w.put(w.gkey, 39000, [["d", group], ["name", "Garden"]])


def say(w: World, key: PrivateKey, text: str, group: str = CH, tags=(), kind: int = 9):
    return w.put(key, kind, [["h", group], *tags], text)


def reply(w: World, key: PrivateKey, root: dict, text: str, parent: dict | None = None):
    group = events.tag(root, "h")
    p = parent or root
    tags = [
        ["h", group],
        ["E", root["id"], "", root["pubkey"]],
        ["K", str(root["kind"])],
        ["e", p["id"], "", p["pubkey"]],
        ["k", str(p["kind"])],
    ]
    return w.put(key, 1111, tags, text)


def ids(w: World) -> set[str]:
    return {e["id"] for e in w.grp.events}


def last_9005(w: World) -> dict:
    return [e for e in w.grp.events if e["kind"] == 9005][-1]


def guest(rsvc, group: str = CH) -> PrivateKey:
    key = PrivateKey()
    pid = rsvc.odoo.create("res.partner", {"name": "Gus", "email": "gus@example.org"})
    today = dt.datetime.now(dt.UTC).date()
    rsvc.odoo.create(
        "belfry.pass",
        {
            "partner_id": pid,
            "tier": "guest",
            "guest_channel": group,
            "guest_days": 30,
            "keycast_pubkey": pk(key),
            "state": "active",
            "date_start": today.isoformat(),
            "date_end": (today + dt.timedelta(days=30)).isoformat(),
        },
    )
    return key


def test_the_author_deletes_their_own_and_a_member_nobody_elses(rsvc, mw):
    ada = member(rsvc, "ada@belfry.test", "Ada")
    bea = member(rsvc, "bea@belfry.test", "Bea")
    cy = member(rsvc, "cy@belfry.test", "Cy")
    channel(mw, ada)
    mine = say(mw, cy, "Oops")
    theirs = say(mw, bea, "Stays")
    with TestClient(create_app(rsvc)) as c:
        for body in (
            {"channel": CH},
            {"channel": CH, "id": "xyz"},
            {"channel": "Not a group", "id": mine["id"]},
            {"channel": CH, "id": mine["id"], "thread": "yes"},
            {"channel": CH, "id": mine["id"], "also": ["nope"]},
        ):
            r = post(c, cy, body)
            assert r.status_code == 422 and r.json()["error"] == "invalid", body
        # a plain member: not somebody else's
        r = post(c, cy, {"channel": CH, "id": theirs["id"]})
        assert r.status_code == 403 and r.json()["error"] == "not_allowed"
        # a key with no pass here (a website session's key, a stranger)
        r = post(c, PrivateKey(), {"channel": CH, "id": theirs["id"]})
        assert r.status_code == 403 and r.json()["error"] == "not_allowed"
        assert not any(e["kind"] == 9005 for e in mw.grp.events)
        # their own
        r = post(c, cy, {"channel": CH, "id": mine["id"]})
        assert r.status_code == 200, r.text
        assert r.json() == {"deleted": 1, "ids": [mine["id"]]}
        e = last_9005(mw)
        assert e["pubkey"] == pk(mw.gkey) and e["content"] == ""
        assert e["tags"] == [
            ["h", CH],
            ["e", mine["id"]],
            ["by", pk(cy)],
            ["p", pk(cy)],
            ["k", "9"],
        ]
        assert mine["id"] not in ids(mw) and theirs["id"] in ids(mw)
        # again: gone already, nothing published
        n = len(mw.grp.events)
        r = post(c, cy, {"channel": CH, "id": mine["id"]})
        assert r.status_code == 200 and r.json() == {"deleted": 0, "ids": [], "already": True}
        assert len(mw.grp.events) == n
        # never there; and a message of another channel
        r = post(c, cy, {"channel": CH, "id": "0" * 64})
        assert r.status_code == 404 and r.json()["error"] == "not_found"
        channel(mw, ada, "kitchen")
        r = post(c, bea, {"channel": "kitchen", "id": theirs["id"]})
        assert r.status_code == 404 and r.json()["error"] == "not_found"
        assert theirs["id"] in ids(mw)


def test_the_channels_stewards_delete_anyones(rsvc, mw):
    ada = member(rsvc, "ada@belfry.test", "Ada")  # the creator
    bea = member(rsvc, "bea@belfry.test", "Bea")  # an admin by role
    cy = member(rsvc, "cy@belfry.test", "Cy")
    dan = member(rsvc, "dan@belfry.test", "Dan")  # on the relay's list
    eve = member(rsvc, "eve@belfry.test", "Eve")  # an admin of the belfry
    channel(mw, ada)
    mw.put(mw.gkey, 9000, [["h", CH], ["p", pk(bea), "admin"]])
    mw.admins(CH, [pk(dan)])
    mw.belfry_admins = {pk(eve)}
    with TestClient(create_app(rsvc)) as c:
        for who in (ada, bea, dan, eve):
            m = say(mw, cy, "Spam")
            r = post(c, who, {"channel": CH, "id": m["id"]})
            assert r.status_code == 200, r.text
            assert r.json() == {"deleted": 1, "ids": [m["id"]]}
            e = last_9005(mw)
            # who deleted whose message; never its text
            assert ["by", pk(who)] in e["tags"] and ["p", pk(cy)] in e["tags"]
            assert e["content"] == "" and "Spam" not in json.dumps(e)
            assert m["id"] not in ids(mw)
        # an e-mail card (the groups key's) and a to-do with what hangs off it
        card = mw.put(mw.gkey, 9, [["h", CH], ["mail", "in"]], "From a stranger")
        r = post(c, cy, {"channel": CH, "id": card["id"]})
        assert r.status_code == 403
        r = post(c, bea, {"channel": CH, "id": card["id"]})
        assert r.status_code == 200 and ["p", pk(mw.gkey)] in last_9005(mw)["tags"]
        todo = say(mw, cy, "Water the plants", kind=2100)
        claim = mw.put(dan, 2101, [["h", CH], ["e", todo["id"]], ["action", "claim"]])
        note = mw.put(dan, 2103, [["h", CH], ["e", todo["id"]]], "On it")
        other = say(mw, cy, "Other to-do", kind=2100)
        kept = mw.put(dan, 2101, [["h", CH], ["e", other["id"]], ["action", "claim"]])
        r = post(c, bea, {"channel": CH, "id": todo["id"]})
        assert r.status_code == 200, r.text
        assert set(r.json()["ids"]) == {todo["id"], claim["id"], note["id"]}
        assert r.json()["ids"][0] == todo["id"]
        assert ["k", "2100"] in last_9005(mw)["tags"]
        assert {other["id"], kept["id"]} <= ids(mw)
        # the group's own events are not deleted here
        made = next(e for e in mw.grp.events if e["kind"] == 9007)
        r = post(c, ada, {"channel": CH, "id": made["id"]})
        assert r.status_code == 422 and r.json()["error"] == "not_deletable"


def test_a_guest_deletes_only_their_own(rsvc, mw):
    ada = member(rsvc, "ada@belfry.test", "Ada")
    gus = guest(rsvc)
    channel(mw, ada)
    mw.put(mw.gkey, 9000, [["h", CH], ["p", pk(gus)]])
    theirs = say(mw, ada, "Welcome")
    mine = say(mw, gus, "Hello")
    with TestClient(create_app(rsvc)) as c:
        r = post(c, gus, {"channel": CH, "id": theirs["id"]})
        assert r.status_code == 403 and r.json()["error"] == "not_allowed"
        r = post(c, gus, {"channel": CH, "id": mine["id"]})
        assert r.status_code == 200 and r.json()["ids"] == [mine["id"]]
        assert theirs["id"] in ids(mw)


def test_an_events_hosts_and_the_belfrys_admins(rsvc, mw):
    ada = member(rsvc, "ada@belfry.test", "Ada")  # made the event
    bea = member(rsvc, "bea@belfry.test", "Bea")  # co-host
    cy = member(rsvc, "cy@belfry.test", "Cy")
    dan = member(rsvc, "dan@belfry.test", "Dan")  # on the relay's list only: no host (EV-14)
    eve = member(rsvc, "eve@belfry.test", "Eve")  # an admin of the belfry, no host
    fay = member(rsvc, "fay@belfry.test", "Fay")  # at the door (an event's steward role)
    channel(mw, ada, EV)
    mw.put(mw.gkey, 9000, [["h", EV], ["p", pk(bea), "admin"]])
    mw.admins(EV, [pk(dan)])
    mw.put(
        mw.gkey,
        1985,
        [
            ["L", "belfry/group-role"],
            ["l", "steward", "belfry/group-role"],
            ["p", pk(fay)],
            ["h", EV],
        ],
    )
    mw.belfry_admins = {pk(eve)}
    with TestClient(create_app(rsvc)) as c:
        m = say(mw, cy, "Spam", EV)
        for who in (dan, fay):
            r = post(c, who, {"channel": EV, "id": m["id"]})
            assert r.status_code == 403 and r.json()["error"] == "not_allowed"
        for who in (ada, bea, eve):
            m = say(mw, cy, "Spam", EV)
            r = post(c, who, {"channel": EV, "id": m["id"]})
            assert r.status_code == 200, r.text
            assert ["by", pk(who)] in last_9005(mw)["tags"]


def test_a_whole_thread(rsvc, mw):
    ada = member(rsvc, "ada@belfry.test", "Ada")
    bea = member(rsvc, "bea@belfry.test", "Bea")
    cy = member(rsvc, "cy@belfry.test", "Cy")
    channel(mw, ada)

    def thread():
        root = say(mw, cy, "Who waters?")
        r1 = reply(mw, bea, root, "Me")
        r2 = reply(mw, cy, root, "Thanks")
        r3 = reply(mw, bea, root, "On Monday", parent=r2)  # a reply to a reply
        edit = mw.put(bea, 1010, [["h", CH], ["e", r1["id"]], ["k", "1111"]], "Me!")
        heart = mw.put(ada, 7, [["h", CH], ["e", r1["id"]], ["p", pk(bea)], ["k", "1111"]], "+")
        star = mw.put(ada, 7, [["h", CH], ["e", root["id"]], ["p", pk(cy)], ["k", "9"]], "+")
        pin = mw.put(
            ada,
            1985,
            [["h", CH], ["L", "belfry/pin"], ["l", "pinned", "belfry/pin"], ["e", root["id"]]],
        )
        return root, r1, r2, r3, edit, heart, star, pin

    aside = say(mw, bea, "Something else")
    aside_heart = mw.put(ada, 7, [["h", CH], ["e", aside["id"]]], "+")
    with TestClient(create_app(rsvc)) as c:
        # its author: the first message, their own replies, and what hangs off those
        root, r1, r2, r3, edit, heart, star, pin = thread()
        r = post(c, cy, {"channel": CH, "id": root["id"], "thread": True})
        assert r.status_code == 200, r.text
        out = r.json()
        assert set(out["ids"]) == {root["id"], r2["id"], star["id"], pin["id"]}
        assert out["deleted"] == 4 and out["remaining"] == 2
        assert {r1["id"], r3["id"], edit["id"], heart["id"]} <= ids(mw)
        e = last_9005(mw)
        assert e["tags"][1] == ["e", root["id"]] and ["thread", "1"] in e["tags"]
        # a steward: everything
        root, r1, r2, r3, edit, heart, star, pin = thread()
        r = post(c, ada, {"channel": CH, "id": root["id"], "thread": True})
        assert r.status_code == 200, r.text
        out = r.json()
        everything = {x["id"] for x in (root, r1, r2, r3, edit, heart, star, pin)}
        assert set(out["ids"]) == everything and out["remaining"] == 0
        assert out["ids"][0] == root["id"]
        assert not everything & ids(mw)
        e = last_9005(mw)
        assert ["by", pk(ada)] in e["tags"] and ["p", pk(cy)] in e["tags"]
        # without "thread": the message and what hangs off it; its replies stay
        root, r1, r2, r3, edit, heart, star, pin = thread()
        r = post(c, ada, {"channel": CH, "id": root["id"]})
        assert set(r.json()["ids"]) == {root["id"], star["id"], pin["id"]}
        assert "remaining" not in r.json()
        assert {r1["id"], r2["id"], r3["id"]} <= ids(mw)
        # one reply of a thread, with the replies to it
        r = post(c, ada, {"channel": CH, "id": r2["id"], "thread": True})
        assert set(r.json()["ids"]) == {r2["id"], r3["id"]}
        assert {aside["id"], aside_heart["id"], r1["id"]} <= ids(mw)


def test_many_at_once_go_in_parts_and_the_first_message_last(rsvc, mw, monkeypatch):
    ada = member(rsvc, "ada@belfry.test", "Ada")
    cy = member(rsvc, "cy@belfry.test", "Cy")
    channel(mw, ada)
    monkeypatch.setattr(moderation, "CHUNK", 3)
    monkeypatch.setattr(moderation, "MAX_IDS", 6)
    root = say(mw, cy, "Long thread")
    replies = [reply(mw, cy, root, f"r{i}") for i in range(8)]
    with TestClient(create_app(rsvc)) as c:
        # more than one call takes: the replies first, the message stays for the next call
        r = post(c, ada, {"channel": CH, "id": root["id"], "thread": True})
        out = r.json()
        assert r.status_code == 200 and out["more"] is True and out["deleted"] == 5
        assert root["id"] in ids(mw) and root["id"] not in out["ids"]
        parts = [e for e in mw.grp.events if e["kind"] == 9005]
        assert len(parts) == 2 and all(["part", root["id"]] in e["tags"] for e in parts)
        # the relay fails: nothing more is lost, and the same call finishes later
        mw.fail = True
        r = post(c, ada, {"channel": CH, "id": root["id"], "thread": True})
        assert r.status_code == 503 and r.json()["error"] == "relay"
        mw.fail = False
        r = post(c, ada, {"channel": CH, "id": root["id"], "thread": True})
        out = r.json()
        assert r.status_code == 200 and "more" not in out and out["ids"][0] == root["id"]
        assert not ({root["id"]} | {x["id"] for x in replies}) & ids(mw)
        parts = [e for e in mw.grp.events if e["kind"] == 9005][2:]
        # one of them is the log's line: the one that starts with the message
        lines = [e for e in parts if not any(t[0] == "part" for t in e["tags"])]
        assert len(lines) == 1 and lines[0]["tags"][1] == ["e", root["id"]]
        assert parts[-1] is lines[0]  # published last


def test_an_archived_channel(rsvc, mw):
    ada = member(rsvc, "ada@belfry.test", "Ada")
    cy = member(rsvc, "cy@belfry.test", "Cy")
    channel(mw, ada, POD)
    mine = say(mw, cy, "Old", POD)
    mw.put(ada, 9002, [["h", POD], ["name", "Roof"], ["archived", "1"]])
    with TestClient(create_app(rsvc)) as c:
        # read only for its people; its stewards still moderate it
        r = post(c, cy, {"channel": POD, "id": mine["id"]})
        assert r.status_code == 409 and r.json()["error"] == "archived"
        assert mine["id"] in ids(mw)
        r = post(c, ada, {"channel": POD, "id": mine["id"]})
        assert r.status_code == 200 and r.json()["ids"] == [mine["id"]]


def test_a_private_groups_messages(rsvc, mw):
    """Kind 8572, signed by the member's account: the outer pubkey is the author. What is inside
    can't be read, so the app names the replies and reactions itself (``also``)."""
    ada = member(rsvc, "ada@belfry.test", "Ada")
    bea = member(rsvc, "bea@belfry.test", "Bea")
    cy = member(rsvc, "cy@belfry.test", "Cy")
    channel(mw, ada, POD)
    k = "ab" * 32
    msg = mw.put(cy, 8572, [["h", POD], ["d", k]], "sealed")
    own = mw.put(cy, 8572, [["h", POD], ["d", k]], "sealed reply")
    beas = mw.put(bea, 8572, [["h", POD], ["d", k]], "sealed reaction")
    channel(mw, ada, "elsewhere")
    far = mw.put(cy, 8572, [["h", "elsewhere"], ["d", k]], "sealed")
    with TestClient(create_app(rsvc)) as c:
        r = post(c, bea, {"channel": POD, "id": msg["id"]})
        assert r.status_code == 403
        # its author: only their own of what the app names, and nothing of another channel
        also = [own["id"], beas["id"], far["id"], "1" * 64]
        r = post(c, cy, {"channel": POD, "id": msg["id"], "thread": True, "also": also})
        assert r.status_code == 200, r.text
        assert r.json()["ids"] == [msg["id"], own["id"]]
        e = last_9005(mw)
        assert ["k", "8572"] in e["tags"] and ["p", pk(cy)] in e["tags"]
        assert {beas["id"], far["id"]} <= ids(mw)
        # a steward: whatever is in the channel
        r = post(c, ada, {"channel": POD, "id": beas["id"], "also": [far["id"]]})
        assert r.status_code == 200 and r.json()["ids"] == [beas["id"]]
        assert far["id"] in ids(mw)


def test_too_many_calls(rsvc, mw):
    ada = member(rsvc, "ada@belfry.test", "Ada")
    channel(mw, ada)
    moderation.PER_CALLER.__init__(1, 60)
    try:
        with TestClient(create_app(rsvc)) as c:
            assert post(c, ada, {"channel": CH, "id": "0" * 64}).status_code == 404
            r = post(c, ada, {"channel": CH, "id": "0" * 64})
            assert r.status_code == 429 and r.json()["error"] == "too_many"
    finally:
        moderation.PER_CALLER.__init__(60, 60)


def test_a_relay_that_cannot_be_read_is_a_503(rsvc, mw, monkeypatch):
    ada = member(rsvc, "ada@belfry.test", "Ada")
    channel(mw, ada)

    def down(svc, filters):
        raise RuntimeError("relay down")

    monkeypatch.setattr(events, "groups", down)
    with TestClient(create_app(rsvc)) as c:
        r = post(c, ada, {"channel": CH, "id": "0" * 64})
        assert r.status_code == 503 and r.json()["error"] == "relay"


def test_what_was_deleted_is_in_no_summary_digest_or_web_thread(rsvc, mw, monkeypatch):
    """Even from a relay that keeps the events a 9005 names: the belfry's own readers leave them
    out, so a deleted text is never mailed or shown later."""
    ada = member(rsvc, "ada@belfry.test", "Ada")
    bea = member(rsvc, "bea@belfry.test", "Bea")
    cy = member(rsvc, "cy@belfry.test", "Cy")
    channel(mw, ada)
    mw.lazy = True
    start = int(time.time()) - 5
    bad = say(mw, cy, "Something rude", tags=[["p", pk(bea)]])
    good = say(mw, cy, "Something kind", tags=[["p", pk(bea)]])
    answer = reply(mw, bea, bad, "Please don't")
    with TestClient(create_app(rsvc)) as c:
        r = post(c, ada, {"channel": CH, "id": bad["id"], "thread": True})
        assert r.status_code == 200 and set(r.json()["ids"]) == {bad["id"], answer["id"]}
    assert bad["id"] in ids(mw)  # this relay kept it
    # the readers ask the relay themselves (only now: with it set earlier, the app's start-up
    # jobs would publish unsigned events into the fake relay)
    monkeypatch.setattr(followers, "_relay", lambda svc: (mw.grp, lambda t: t))
    until = int(time.time()) + 5
    # the weekly / monthly summary of a channel
    texts = [e["content"] for e in followers.channel_messages(rsvc, CH, start, until)]
    assert texts == ["Something kind"]
    # the mentions digest
    got = mentions.collect(rsvc, [{"pubkey": pk(bea)}], start)
    assert [e["id"] for e in got[pk(bea)]] == [good["id"]]
    # a channel's page on the website
    roots, replies, _ = webthreads._read(rsvc, CH)
    assert [e["id"] for e in roots] == [good["id"]] and replies == []
