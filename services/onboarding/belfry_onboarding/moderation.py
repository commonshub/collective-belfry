"""Deleting what is in a channel (docs/moderation.md; MSG-24).

Xavier, 2026-11-29: "allowing stewards of a channel to delete a message or a thread or anything
from the channel"; the author deletes their own; the belfry's admins can too; gone for everyone;
the channel's Activity log says who deleted whose message, never its text.

The groups relay (zooid) has no admins per group: its 39001 lists the relay owner, the belfry's
admins and the group's creator, and it refuses a 9005 from an admin by role (a co-host, a
steward put in with ``POST /group-roles``). So a deletion goes through the belfry, which checks
who asks and publishes the NIP-29 kind 9005 as the groups key (the relay's owner), like every
other thing such admins do (checkin.py).

``POST /api/message-delete`` (belfry.<domain>/api/v1/message-delete), NIP-98 by the caller's
account key: ``{"channel", "id", "thread"?: bool, "also"?: [ids]}``.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from . import checkin, events
from .core import Services

log = logging.getLogger(__name__)

PATH = "/api/message-delete"
HEX = re.compile(r"^[0-9a-f]{64}$")
PIN_NS = "belfry/pin"
ENC_MSG = 8572  # a private group's message (docs/encrypted.md): signed by its author's account
TODO = 2100
# what people put in a channel and can be deleted one by one: messages (cards and e-mail cards
# are kind 9), thread replies, polls, files, to-dos, reactions, edits, a private group's
# messages. Not the group's own events (membership, roles, settings, labels), nor events and
# proposals themselves (they have their own cancel and status; their CARD is a kind 9).
DELETABLE = frozenset({7, 9, 10, 11, 12, 20, 1010, 1063, 1068, 1111, 9802, TODO, ENC_MSG})
MAX_IDS = 500  # events deleted by one call
MAX_ALSO = 100
CHUNK = 50  # ``e`` tags per 9005
PAGE = 300  # the relays cap a filter's ``limit``
MAX_PAGES = 10
IDS_PER_FILTER = 100
DEPTH = 6  # replies to replies
PER_CALLER = events.Limiter(60, 60)


def _error(status: int, code: str, message: str) -> Exception:
    from .holder_invites import ApiError

    return ApiError(status, code, message)


def _relay_down() -> Exception:
    return _error(503, "relay", "The group could not be reached. Try again.")


def _read(svc: Services, filters: list[dict[str, Any]], channel: str) -> list[dict[str, Any]]:
    """Events of CHANNEL matching FILTERS, every page (the relay caps ``limit``); 503 when the
    relay can't be read: nothing is deleted, or called "not found", on a guess."""
    out: dict[str, dict[str, Any]] = {}
    for f in filters:
        until: int | None = None
        for _ in range(MAX_PAGES):
            q = {**f, "limit": PAGE, **({"until": until} if until is not None else {})}
            try:
                page = events.groups(svc, [q])
            except Exception as exc:  # noqa: BLE001 — the relay not answering
                log.warning("moderation: read failed: %s", exc)
                raise _relay_down() from exc
            new = [e for e in page if isinstance(e.get("id"), str) and e["id"] not in out]
            for e in new:
                out[e["id"]] = e
            if len(page) < PAGE or not new:
                break
            until = min(int(e.get("created_at") or 0) for e in page)
    return [e for e in out.values() if events.tag(e, "h") == channel]


def _chunks(ids: list[str], n: int) -> list[list[str]]:
    return [ids[i : i + n] for i in range(0, len(ids), n)]


def _by_ids(svc: Services, channel: str, ids: list[str]) -> list[dict[str, Any]]:
    return _read(svc, [{"ids": part} for part in _chunks(ids, IDS_PER_FILTER)], channel)


def _replies(svc: Services, channel: str, root: str) -> list[dict[str, Any]]:
    """The thread under ROOT: kind 1111 whose root (``E``) or parent (``e``) is ROOT, their own
    replies, and an e-mail answer sent from a card (kind 9, ``e`` = the card, mail.sent_card)."""
    found: dict[str, dict[str, Any]] = {}
    front = [root]
    for _ in range(DEPTH):
        filters: list[dict[str, Any]] = []
        for part in _chunks(front, IDS_PER_FILTER):
            filters.append({"kinds": [1111], "#h": [channel], "#E": part})
            filters.append({"kinds": [1111, 9], "#h": [channel], "#e": part})
        new = []
        for e in _read(svc, filters, channel):
            if e["id"] in found or e["id"] == root:
                continue
            if e.get("kind") == 9 and events.tag(e, "client") != "belfry-mail-out":
                continue  # a message that only quotes this one is not in its thread
            found[e["id"]] = e
            new.append(e["id"])
        if not new or len(found) > MAX_IDS:
            break
        front = new
    return sorted(found.values(), key=lambda e: (e.get("created_at", 0), e["id"]))


def _children(svc: Services, channel: str, parents: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """What hangs off PARENTS and means nothing without them: reactions (7), edits (1010), pin
    labels (1985 ``belfry/pin``), and a to-do's claims, ticks and comments (2101–2103)."""
    ids = [e["id"] for e in parents]
    todos = [e["id"] for e in parents if e.get("kind") == TODO]
    filters: list[dict[str, Any]] = []
    for part in _chunks(ids, IDS_PER_FILTER):
        filters.append({"kinds": [7, 1010], "#h": [channel], "#e": part})
        filters.append({"kinds": [1985], "#h": [channel], "#e": part, "#L": [PIN_NS]})
    for part in _chunks(todos, IDS_PER_FILTER):
        filters.append({"kinds": [2101, 2102, 2103], "#h": [channel], "#e": part})
    if not filters:
        return []
    known = set(ids)
    out = []
    for e in _read(svc, filters, channel):
        if e["id"] in known:
            continue
        if e.get("kind") == 1985 and events.tag(e, "L") != PIN_NS:
            continue
        out.append(e)
    return sorted(out, key=lambda e: (e.get("created_at", 0), e["id"]))


def may_moderate(svc: Services, st: checkin.GroupState, pubkey: str) -> bool:
    """A steward of the channel, by the rule the rest of the belfry uses for that kind of group
    (``GroupState.admins``: a channel's 39001, creator and admins by role; an event's creator and
    co-hosts), or one of the belfry's admins (moderation, not hosting: EV-14 keeps it)."""
    return bool(pubkey) and (pubkey in st.admins or pubkey in checkin._belfry_admins(svc))


def delete(svc: Services, caller: str, data: dict[str, Any]) -> dict[str, Any]:
    from . import whois

    channel = str(data.get("channel") or "").strip()
    target_id = str(data.get("id") or "").strip().lower()
    thread = data.get("thread", False)
    also = data.get("also", [])
    if (
        not checkin.GROUP_RE.match(channel)
        or not HEX.match(target_id)
        or not isinstance(thread, bool)
        or not isinstance(also, list)
        or len(also) > MAX_ALSO
        or not all(isinstance(x, str) and HEX.match(x) for x in also)
    ):
        raise _error(
            422, "invalid", 'Send {"channel", "id", "thread"?: true | false, "also"?: [ids]}.'
        )
    if not PER_CALLER.allow(caller):
        raise _error(429, "too_many", "Too many requests for now. Try again in a minute.")
    belfry_admin = caller in checkin._belfry_admins(svc)
    if not belfry_admin and caller not in whois.kinds(svc):
        # no active pass (a website session's key, a stranger, someone who left)
        raise _error(403, "not_allowed", "Only people of this belfry delete messages.")

    found = [e for e in _by_ids(svc, channel, [target_id]) if e["id"] == target_id]
    if not found:
        gone = [
            e
            for e in _read(svc, [{"kinds": [9005], "#h": [channel], "#e": [target_id]}], channel)
            if any(t[:2] == ["e", target_id] for t in e.get("tags", []))
        ]
        if gone:
            return {"deleted": 0, "ids": [], "already": True}
        raise _error(404, "not_found", "No such message in this channel.")
    target = found[0]
    if target.get("kind") not in DELETABLE:
        raise _error(422, "not_deletable", "This can't be deleted here.")
    author = str(target.get("pubkey") or "")

    try:
        st = checkin.group_state(svc, channel)
    except Exception as exc:  # noqa: BLE001 — the relay not answering
        raise _relay_down() from exc
    steward = belfry_admin or may_moderate(svc, st, caller)
    if not steward and caller != author:
        raise _error(403, "not_allowed", "Only its author and the channel's stewards delete it.")
    if not steward and checkin.archivable(channel) and checkin.is_archived(svc, channel):
        # read only for its people (docs/archive.md); its stewards still moderate it
        raise _error(409, "archived", "This group is archived. Unarchive it first.")

    def mine(e: dict[str, Any]) -> bool:
        return steward or e.get("pubkey") == caller

    # the thread, and what the app names itself (a private group's replies and reactions are
    # encrypted: only the app knows which they are)
    replies: list[dict[str, Any]] = _replies(svc, channel, target_id) if thread else []
    remaining = sum(1 for e in replies if not mine(e))
    replies = [e for e in replies if mine(e)]
    extra_ids = [x.lower() for x in also if x.lower() != target_id]
    extra = (
        [
            e
            for e in _by_ids(svc, channel, extra_ids)
            if e["id"] in extra_ids and e.get("kind") in DELETABLE and mine(e)
        ]
        if extra_ids
        else []
    )
    messages: dict[str, dict[str, Any]] = {target_id: target}
    for e in [*replies, *extra]:
        messages.setdefault(e["id"], e)
    hanging = _children(svc, channel, list(messages.values()))
    rest = [e["id"] for e in [*hanging, *list(messages.values())[1:]]]
    rest = list(dict.fromkeys(i for i in rest if i != target_id))

    # everything else first, the target last: when a call stops half-way (the relay, the limit)
    # the target is still there and the same call finishes the work
    more = len(rest) > MAX_IDS - 1
    if more:
        rest = rest[: MAX_IDS - 1]
    ids = rest if more else [target_id, *rest]
    kind = str(target.get("kind"))
    base = [["by", caller], ["p", author], ["k", kind]]
    parts = _chunks(ids, CHUNK)
    for n, part in reversed(list(enumerate(parts))):
        tags = [["h", channel], *[["e", i] for i in part], *base]
        if more or n > 0:
            tags.append(["part", target_id])  # not a line of its own in the log
        elif thread:
            tags.append(["thread", "1"])
        if not events.publish(svc, 9005, tags):
            raise _relay_down()
    log.info(
        "moderation: %s deleted %d event(s) in %s (%s by %s)",
        caller[:12],
        len(ids),
        channel,
        "own" if caller == author else "as steward",
        author[:12],
    )
    out: dict[str, Any] = {"deleted": len(ids), "ids": ids}
    if thread:
        out["remaining"] = remaining
    if more:
        out["more"] = True
    return out


def gone_ids(found: list[dict[str, Any]]) -> set[str]:
    """The ids a relay's 9005s (accepted by the relay: its admins', the groups key's) name."""
    return {
        str(t[1])
        for e in found
        if e.get("kind") == 9005
        for t in e.get("tags", [])
        if t[:1] == ["e"] and len(t) > 1
    }


def register(app: FastAPI) -> None:
    from .holder_invites import ApiError, authenticate

    @app.post(PATH)
    async def message_delete(request: Request) -> JSONResponse:
        s = request.app.state.services
        body = await request.body()
        caller = authenticate(
            s, request.app.state.api_seen, request.headers.get("authorization"), "POST", PATH, body
        )
        try:
            data: Any = json.loads(body or b"{}")
        except ValueError:
            data = None
        if not isinstance(data, dict):
            raise ApiError(400, "invalid_json", "Send a JSON object.")
        out = await run_in_threadpool(delete, s, caller, data)
        return JSONResponse(out, headers={"Cache-Control": "no-store"})


__all__ = ["register", "delete", "may_moderate", "gone_ids", "DELETABLE"]
