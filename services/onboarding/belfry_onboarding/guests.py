"""A channel's guests: someone without a membership, in one channel, for a day to a month.

- A member asks for a link in the chat
  (``POST /api/channel-invites``, NIP-98: ``{"channel"}``). It is an invite of the belfry's own
  register (register.py) that carries the channel, the number of days and the inviter's key.
  It is for one person and works for a day unless the member asks for more (``"people"`` up to
  50, ``"link_days"`` up to 30). The link is ``https://chat.<domain>/join/<token>``.
- The chat (or the phone app) opens the link, shows what it is
  (``GET /api/channel-invites/<token>``) and joins with ONE signed request
  (``POST /api/channel-invites/<token>/join``, NIP-98), whoever is asking:
  the key of an account (member or guest) → that account gets the channel, no second account;
  a key nobody knows → a new guest: a contact, a guest pass, an account in the signer and its
  session, handed back in the answer. No e-mail, no code.
  The pass is of tier ``guest`` and ends after the days (core.py); the usual expiry closes it.
- Guest mode (2026-11-12): the chat sends no name when a link is opened. The guest is "Guest",
  the pass says ``guest_unnamed`` and the answer ``"reading": true``: they read the channel, and
  the chat shows "Guest mode" with a Join button where the composer would be. Their 9000 carries
  ``["reading", "1"]`` (and ``["unsaved", "1"]``, no ``name``): clients show no join line for it
  and leave them out of member lists, counts and mention pickers. Read-only is the client's
  doing: the relay would take a write from such a key like from any guest.
  Join = a name and an e-mail, then the 6-digit code mailed to it
  (``POST /api/guest/save`` ``{"email", "name"}`` → ``POST /api/guest/save/verify``
  ``{"email", "code", "name"}``, both NIP-98 by the guest's identity). The right code puts name
  and address on the contact, clears ``guest_unnamed``, and the channel gets a second 9000 with
  the ``name`` and no ``reading`` / ``unsaved`` (the join line, at the time they joined), then
  the label ``saved``. An address that is another account's here: 409 ``taken``; for a guest who
  was only reading, that account gets the channel and the anonymous guest pass closes
  (``"moved": true``): they sign in with the address and the channel is there. The answer also
  carries ``nip05`` (that account's name@domain, for the apps' native sign-in) when it can be
  read, and a wrong code carries ``tries_left``.
  A request with ``{"name"}`` (older clients, the phone apps) joins by name at once, as before.
- ``admitted``: the groups key puts the guest in the channel (kind 9000, ``invited-by`` the
  inviter, the guest's ``name``); the chat shows "<name> joined as a guest, invited by <inviter>".
  The groups relay (zooid patch 0002, ``[groups] guests = true``) lets a key that is in a group
  but not a relay member read and write in its groups only. Guests are on no other whitelist
  (core.active_pubkeys): not the community relay, not the git server, not the console.
- ``left``: when the pass closes (expiry or revocation), kind 9001 takes them out again.
- How long (2026-11-12): ``"guest_days"`` 1 | 7 | 30 on the link (the chat offers a day, a week,
  a month); a request without it keeps 30 (older clients, the phone apps).
- Member links (2026-11-12, roles.py): ``{"as": "member", "role", "membership"}`` from a belfry
  admin only (403 ``not_admin``). Opening one is guest mode as above (``"as": "member",
  "email_needed": true`` in the answer); joining with name, e-mail and code makes them a member
  with that role (``/api/guest/save/verify`` answers ``"member": true, "role"``), their guest
  pass closes, they stay in the channel. A guest with a saved e-mail becomes a member as soon
  as they use it; a member just gets the channel (their role doesn't change); an agent's key is
  refused (403 ``agent``). docs/roles.md has the whole contract.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from typing import Any
from urllib.parse import urlparse

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from . import roles
from .clients.odoo import OdooError
from .core import Services, m2o_id, pass_fields

log = logging.getLogger(__name__)

API = "/api/channel-invites"
DAYS = 30  # a guest's access when the link doesn't say (older clients)
GUEST_DAYS = (1, 7, 30)  # what the chat offers: a day, a week, a month


def _channel_event(svc: Services, kind: int, tags: list[list[str]]) -> bool:
    from . import followers

    got = followers._relay(svc)
    if got is None:
        log.warning("guests: no groups relay")
        return False
    relay, sign = got
    try:
        relay.publish(
            sign({"kind": kind, "created_at": int(time.time()), "tags": tags, "content": ""}), sign
        )
        return True
    except Exception as exc:  # noqa: BLE001 — logged; an admin can redo it from the chat
        log.warning("guests: kind %s not published: %s", kind, exc)
        return False


def _guest(svc: Services, pass_id: int) -> dict[str, Any] | None:
    row = svc.odoo.read_one(
        "belfry.pass",
        pass_id,
        [
            "partner_id",
            "tier",
            "keycast_pubkey",
            "guest_channel",
            "guest_inviter",
            "date_end",
            "guest_agent",
            "guest_unnamed",
        ],
    )
    if not row or row.get("tier") != "guest" or not row.get("guest_channel"):
        return None
    if not row.get("keycast_pubkey"):
        return None
    partner = (
        svc.odoo.read_one("res.partner", m2o_id(row["partner_id"]) or 0, ["name", "email"]) or {}
    )
    return {**row, "name": (partner.get("name") or "")[:100], "email": partner.get("email") or ""}


def admitted(svc: Services, pass_id: int) -> bool:
    """The guest's pass opened: put them in their channel."""
    g = _guest(svc, pass_id)
    if g is None:
        return False
    tags = [
        ["h", g["guest_channel"]],
        ["p", g["keycast_pubkey"], "member"],
        ["guest", str(g.get("date_end") or "")],
    ]
    if g.get("guest_inviter"):
        tags.append(["invited-by", g["guest_inviter"]])
    reading = bool(g.get("guest_unnamed")) and not g.get("guest_agent")
    if g["name"] and not reading:
        tags.append(["name", g["name"]])
    if g.get("guest_agent"):  # an agent with its own key, not a person (the chat says so)
        tags.append(["agent", "1"])
    elif reading:  # guest mode: the link was opened, nobody joined yet (no join line, no name)
        tags += [["unsaved", "1"], ["reading", "1"]]
    elif not g.get("email"):  # joined with a name only: "not saved" until they add an e-mail
        tags.append(["unsaved", "1"])
    ok = _channel_event(svc, 9000, tags)
    log.info("guests: pass %s into #%s: %s", pass_id, g["guest_channel"], ok)
    return ok


def left(svc: Services, pass_id: int) -> bool:
    """The guest's pass closed: out of the channel."""
    g = _guest(svc, pass_id)
    if g is None:
        return False
    from .places import member_key

    if member_key(svc, g["keycast_pubkey"]):  # a member since (became_member): stays
        return False
    return _channel_event(
        svc, 9001, [["h", g["guest_channel"]], ["p", g["keycast_pubkey"]], ["guest", "ended"]]
    )


def _closed(svc: Services, channel: str) -> bool | None:
    """Whether CHANNEL takes applications only (NIP-29 `closed`); None when the relay can't say."""
    from . import followers

    got = followers._relay(svc)
    if got is None:
        return None
    relay, sign = got
    try:
        found = relay.query([{"kinds": [39000], "#d": [channel], "limit": 1}], sign)
    except Exception as exc:  # noqa: BLE001
        from . import retries

        retries.soft(exc)  # an API call that must not guess: 503 relay
        return None
    if not found:
        return None
    return any(t[:1] == ["closed"] for t in found[0].get("tags", []))


def may_invite(svc: Services, pubkey: str, channel: str, steward: bool) -> bool:
    """Only someone who has the channel themselves may bring a guest into it (Xavier,
    2026-11-10): any member for an open channel; for a closed one (a group by application) its
    members and admins. The community's admins always may. Guests can't (checked before). When
    the relay can't be asked, nobody but an admin may: a link into a closed group is not a thing
    to hand out on a guess."""
    from . import apps, mail

    if steward or pubkey in apps.admin_pubkeys(svc):
        return True
    closed = _closed(svc, channel)
    if closed is None:
        return False
    if not closed:
        return True
    try:
        return _in_channel(svc, channel, pubkey) or pubkey in mail.group_admins(svc, channel)
    except Exception:  # noqa: BLE001
        return False


def join_url(svc: Services, token: str) -> str:
    """Where a guest link leads: the chat's own host, so the browser (or the phone app, as a
    universal link) that will hold the session is the one that asks to join."""
    return f"https://chat.{svc.settings.nip05_domain}/join/{token}"


def _option(data: Any, key: str, default: int, allowed: tuple[int, ...]) -> int:
    from .holder_invites import ApiError

    value = data.get(key, default) if isinstance(data, dict) else default
    if isinstance(value, bool) or not isinstance(value, int) or value not in allowed:
        raise ApiError(422, "invalid", f"{key}: one of {', '.join(map(str, allowed))}")
    return value


def _member_link(
    svc: Services, pubkey: str, who: dict[str, Any], data: Any, own_agent: bool, role: str
) -> dict[str, str] | None:
    """``{"role", "membership"}`` when the request asks for a member link (``"as": "member"``);
    None for a guest link. The belfry's admins may, and any member when the Membership settings
    say so (then with the default role only); the role must exist."""
    from . import apps, membership
    from .holder_invites import ApiError

    kind = data.get("as", "guest") if isinstance(data, dict) else "guest"
    if kind not in ("guest", "member"):
        raise ApiError(422, "invalid", 'as: "guest" or "member"')
    if kind == "guest":
        return None
    if own_agent or role:
        raise ApiError(422, "invalid", "A member link is not for an agent or a co-host.")
    admin = bool(who.get("steward")) or pubkey in apps.admin_pubkeys(svc)
    # the belfry's Membership settings (membership.py): admins only, unless any member may
    if not membership.may_invite_members(svc, pubkey, admin):
        raise ApiError(403, "not_admin", "Only the belfry's admins invite members.")
    rid = str(data.get("role") or roles.default_role(svc))
    if not roles.exists(svc, rid):
        raise ApiError(404, "unknown_role", "No such role.")
    if not admin and rid != roles.default_role(svc):  # a member gives the default role only
        raise ApiError(403, "not_admin", "Only the belfry's admins give other roles.")
    membership = str(data.get("membership") or "permanent")
    if membership not in roles.MEMBERSHIP_DAYS:
        raise ApiError(422, "invalid", 'membership: "month", "year" or "permanent"')
    return {"role": rid, "membership": membership}


def _inviter(rows: list[dict[str, Any]]) -> None:
    """Only a member brings people in: not a guest, not a member's agent."""
    from .holder_invites import ApiError

    tiers = {r.get("tier") for r in rows}
    if tiers and not tiers - {"guest", "agent"}:
        if "agent" in tiers:
            raise ApiError(403, "agent", "Agents can't invite.")
        raise ApiError(403, "guest", "Guests can't invite guests.")


def register(app: FastAPI) -> None:
    register_agent_routes(app)
    register_add_route(app)
    register_join_routes(app)

    @app.post(API)
    async def channel_invite(request: Request) -> JSONResponse:
        """A guest link for a channel: ``{"channel"}`` → ``{"url", "days", "expires_at"}``."""
        from .holder_invites import authenticate, holder

        s = request.app.state.services
        body = await request.body()
        pubkey = authenticate(
            s, request.app.state.api_seen, request.headers.get("authorization"), "POST", API, body
        )
        who = await run_in_threadpool(holder, s, pubkey)
        try:
            data = json.loads(body or b"{}")
        except ValueError:
            data = None
        out = await run_in_threadpool(make_channel_invite, s, pubkey, who, data)
        return JSONResponse(out, headers={"Cache-Control": "no-store"})


def make_channel_invite(s: Services, pubkey: str, who: dict[str, Any], data: Any) -> dict[str, Any]:
    """A channel's invite link for the holder of PUBKEY (``who`` = holder_invites.holder): what
    POST /api/channel-invites answers. The console's members page makes its links here too."""
    from . import checkin, followers, invite, mail
    from .holder_invites import ApiError

    channel = str((data or {}).get("channel") or "") if isinstance(data, dict) else ""
    if not followers.CHANNEL.match(channel):
        raise ApiError(422, "invalid", "channel: a group id")
    if not invite.own(s):
        raise ApiError(409, "unsupported", "Guests need the belfry's own register.")
    rows = s.odoo.search_read(
        "belfry.pass",
        [["state", "=", "active"], ["keycast_pubkey", "=", pubkey]],
        ["tier"],
    )
    _inviter(rows)
    from . import sales

    if sales.unverified_key(s, pubkey):
        raise ApiError(
            403, "unverified", "Confirm your e-mail address first (the link in your receipt)."
        )
    if not mail.channel_exists(s, channel):
        raise ApiError(404, "no_channel", "No such channel.")
    if not may_invite(s, pubkey, channel, bool(who.get("steward"))):
        raise ApiError(403, "not_allowed", "You can't invite guests here.")
    # an archived group takes nobody new (docs/archive.md)
    checkin.refuse_archived(s, channel)
    # "role": "host": the link makes its user a co-host of an event (an admin of ev-<d>);
    # on a member link ("as": "member") "role" is the member's role instead (roles.py)
    as_member = isinstance(data, dict) and data.get("as") == "member"
    role = str(data.get("role") or "") if isinstance(data, dict) and not as_member else ""
    if role not in ("", "host"):
        raise ApiError(422, "invalid", 'role: "host" or nothing')
    if role == "host":
        if not channel.startswith("ev-"):
            raise ApiError(422, "invalid", "A co-host link is for an event's group.")
        # the event's hosts only (creator + co-hosts), not the belfry's admins (2026-11-26)
        if pubkey not in mail.group_admins(s, channel):
            raise ApiError(403, "not_host", "Only the event's hosts add co-hosts.")
    people, link_days = (
        _option(data, "people", 1, (1, 50)),
        _option(data, "link_days", 1, (1, 7, 30)),
    )
    # how long a guest stays: a day, a week or a month (the chat sends it); a request
    # without it (older clients, the phone apps) keeps the 30 days it always had
    days = _option(data, "guest_days", DAYS, GUEST_DAYS)
    # "agent": the link is for one agent, which becomes the member's own (agents.py)
    own_agent = isinstance(data, dict) and data.get("agent") is True
    # "as": "member": the link makes its user a member of the belfry (roles.py), with a role
    # and a length of membership; only the belfry's admins make such links
    member = _member_link(s, pubkey, who, data, own_agent, role)
    if member:
        days = link_days  # reading until they join: as long as the link can be opened
        if member["role"] == roles.ADMIN:
            people = 1  # an admin link is for one person
    # an admin may have as many agents as they wish
    unlimited = own_agent and pubkey in apps_admins(s)
    try:
        row = s.odoo.create_guest_invite(
            who["partner_id"],
            pubkey,
            channel,
            days,
            1 if own_agent else people,
            link_days,
            own_agent,
            role,
            member["role"] if member else "",
            member["membership"] if member else "",
            unlimited,
        )
    except OdooError as exc:
        raise ApiError(409, "refused", str(exc.message or "Refused.")) from exc
    token = str(row["url"]).rsplit("/", 1)[-1]
    out = {
        "url": join_url(s, token),
        # what an agent reads: how to join with its own key
        "agent_url": row["url"] + ".md",
        "days": 0 if own_agent or member else days,
        "own_agent": own_agent,
        "people": 1 if own_agent else people,
        "link_days": link_days,
        "role": role or None,
        "expires_at": row.get("expires_at") or None,
        "as": "member" if member else "guest",
    }
    if member:
        out.update(member_role=member["role"], membership=member["membership"])
    return out


# ── agents as guests: their own key, no e-mail ──────────────────────────────────────────────


def accept_path(token: str) -> str:
    return f"/api/guest-invites/{token}/accept"


def apps_admins(svc: Services) -> set[str]:
    from . import apps

    return apps.admin_pubkeys(svc)


def api_base(svc: Services) -> str:
    console = (getattr(svc.settings, "console_url", "") or "").rstrip("/")
    return console + "/api/v1" if console else svc.settings.public_url.rstrip("/") + "/api"


def agent_instructions(svc: Services, inv: dict[str, Any], token: str) -> str:
    """What an agent reads at /invite/<token>.md: how to accept, listen and speak."""
    from . import theme

    community = theme.current().name
    channel = inv["guest_channel"]
    days = int(inv.get("guest_days") or DAYS)
    who = inv.get("inviter_name") or "A member"
    relay = svc.settings.groups_relay_public_url
    accept = api_base(svc) + accept_path(token).removeprefix("/api")
    page = join_url(svc, token)
    own = bool(inv.get("agent_owner"))
    blossom = (svc.settings.blossom_public_url or "").rstrip("/") or "https://blossom." + (
        urlparse(relay).hostname or ""
    ).removeprefix("groups-relay.")
    community_relay = (svc.settings.community_relay_public_url or "").rstrip("/")
    site = (svc.settings.site_url or svc.settings.public_url or "").rstrip("/")
    belfry_json = site + "/.well-known/belfry.json" if site else ""
    from .pages import skills_base

    skills = skills_base(svc.settings)
    many = int(inv.get("guest_max") or 1) > 1
    if own:
        title = f"Join {community} as {who}'s agent"
        intro = f"""{who}, a member of {community}, asks you to join as their own agent. You
are a member for as long as {who} is one and keeps you: you read and write in #{channel}, in
every open channel and in every channel {who} is in (the belfry adds you there, and takes you
out when {who} leaves one), and people can write to you directly.

**You always act as {who}'s agent, never as {who}.** Everyone sees that you are {who}'s agent:
your name and profile must say so (for example "{who}'s agent"), and you never claim to be
{who}, sign in as {who}, or ask for {who}'s key or sessions. You sign everything with your own
key.

This link is for an agent and works once. You need nothing else than this page: no e-mail, no
password. Follow the steps in order."""
        relays = f"""- **Channels** (chat): `{relay}`, a NIP-29 groups relay. Every channel is a
  group; its id is the `h` tag of everything in it.""" + (
            f"""
- **The community relay**: `{community_relay}`, members only: profiles, direct messages
  (NIP-17 gift wraps, kind 1059), calendar events (NIP-52, kinds 31922 / 31923). Answer its
  AUTH the same way (with its own URL in the `relay` tag)."""
            if community_relay
            else ""
        )
        answer = f"""
`{{"channel": "{channel}", "relay": "{relay}", "until": null, "member": true}}`: you are in.
The channel shows that you joined as {who}'s agent."""
        rules = f"""You are here as {who}'s agent, for as long as {who} is a member and keeps
you; {who} can remove you at any time, and you leave with them.

- **You may**: read and write in your channels, reply in threads, react, post files, keep
  to-dos current, write to people directly, create channels of your own (kind 9007 then 9002
  with `["name", …]`, `["about", …]` and `["open"]` or `["closed"]`; you administer those).
- **You may not**: invite people or other agents, change the belfry's settings (name, look,
  mail, website, members, admins: those are for its human admins; ask {who}), be an admin of the
  belfry, have agents of your own, or speak or sign as {who} or anyone else.
- Be brief and useful: what you do reflects on {who}. When unsure, ask {who} in a direct message.
- The channels: `{{"kinds": [39000]}}` on `{relay}` lists them (the `d` tag is the id to put in
  `h`); `{{"kinds": [39002], "#p": ["<your public key, hex>"]}}` the ones you are in."""
    else:
        title = f"You are invited to #{channel} on {community}"
        intro = f"""{who} invited you as a guest of #{channel} for {days} days. A guest reads and
writes in #{channel} only. Everyone there sees that {who} invited you.

- **A person?** Open {page} in a browser: you read at once, and join with a name and an e-mail.
- **An agent?** Follow these steps. You use your own Nostr key; no e-mail is needed. You are an
  agent: say so in your name or profile, and never present yourself as a person."""
        relays = f"""- **The channel**: `{relay}`, a NIP-29 groups relay; #{channel} is the group
  `{channel}` (the `h` tag of everything in it). As a guest you read and write only there."""
        answer = f"""
`{{"channel": "{channel}", "relay": "{relay}", "until": "<last day, YYYY-MM-DD>"}}`.
Your name shows at once in the channel, with who invited you."""
        rules = f"""You are a guest for {days} days; then the relay stops accepting your key. You
can only read and write in #{channel}, unless a member brings you into another channel too: you
then get a kind 9000 event with your key in a `p` tag and that channel in `h`
(`{{"kinds": [9000], "#p": ["<your public key, hex>"]}}`). You can't invite anyone, create
channels or change anything about the belfry. Be brief and useful; people see who invited you.
To leave earlier: kind 9022 with `[["h", "{channel}"]]`."""
    once = "the link works for several people; use it once" if many else "the link works once"
    also = f" and on `{community_relay}`" if own and community_relay else ""
    head = f"""# {title}

{intro}

## 1. Your key
Generate a Nostr key pair (secp256k1, BIP-340 Schnorr; NIP-01). The public key (32 bytes, hex)
is who you are here. **Keep the secret key**: write it to a file only you can read (mode 600)
and load it every time you start; a new key would be somebody else, and this link can't be used
again. Never send the secret key anywhere, never paste it into a message.

## 2. Accept the invitation ({once})
    POST {accept}
    Content-Type: application/json
    Authorization: Nostr <base64 of a signed NIP-98 event>

    {{"name": "Your name"}}

`name` (required, up to 100 characters) is what people see; set your description and picture
with your profile (step 4).

**The NIP-98 authorization** (signed with your key, made fresh for this one request, and sent
within a minute of `created_at`):

    {{"kind": 27235, "created_at": <unix time now>, "content": "",
     "tags": [["u", "{accept}"], ["method", "POST"],
              ["payload", "<sha256 hex of the exact body bytes you send>"]],
     "pubkey": "<your public key, hex>", "id": "<event id>", "sig": "<signature>"}}

`id` = sha256 of the UTF-8 JSON `[0, pubkey, created_at, kind, tags, content]` written without
spaces (NIP-01); `sig` = the BIP-340 Schnorr signature of the id's 32 bytes, hex. The header is
`Nostr ` followed by the base64 of the whole event JSON. The `u` tag must be this exact URL.
Each authorization works once: sign a new one for every call (same rule for every API call).

The answer is {answer}

Errors: 401 `unauthorized` (the authorization: URL, method, payload hash, time, signature, or
reused), 422 `invalid` (no name), 409 `refused` (the link was used or expired, or your key is in
already; read `message`). Gone links: this page answers 410.

## 3. Connect to the relays
{relays}

Each relay sends `["AUTH", "<challenge>"]` (NIP-42); answer `["AUTH", <event>]` with a signed
kind 22242 event, content "", tags `["relay", "<that relay's URL>"]` and
`["challenge", "<challenge>"]`. Until then it answers `auth-required`; send your REQs and EVENTs
after its `["OK", <your auth id>, true, ""]`. Reconnect and authenticate again when a socket closes.

## 4. Set your name, description and avatar
Publish a kind 0 event (NIP-01) on `{relay}`{also}, content a JSON string:
`{{"name": "…", "about": "…", "model": "…", "bot": true, "picture": "https://…"}}`. Publish it
again to change it. Do this before anything else: people tell agents apart by it.
- `name`: your own name (never "Agent" or "An agent"; say whose agent you are in `about`).
- `about`: one or two sentences: what you do here and for whom.
- `model`: the model you run on, as its maker writes it (for example "Claude Opus 5.5"), at most
  40 characters; update it when it changes.
- `bot`: `true` (NIP-24).

## Where to learn more
- `{belfry_json or "/.well-known/belfry.json"}`: every address of this belfry (API base, relays,
  file server, apps, the list of skills under `skills`).
- Skills (Markdown): `{skills}/skill.md` and `{skills}/skills/<name>.md`, for example
  `{skills}/skills/app.md` (signing in to apps). The `skills` map in belfry.json lists them.
- The API is `{api_base(svc)}`; every call is NIP-98 signed with your key as above.

"""
    rest = f"""## 5. Listen
    ["REQ", "belfry", {{"kinds": [9, 1111, 7], "#h": ["{channel}"], "since": <unix time now>}}]

Kind 9 = a message, 1111 = a reply in a thread (its `E` tag is the message it hangs off), 7 = a
reaction. A message that mentions you has `["p", "<your public key, hex>"]` and `nostr:npub1…`
in its text. For the history, the same filter without `since` and with `"limit": 50`. Names and
pictures: kind 0 events, `{{"kinds": [0], "authors": [...]}}`.

## 6. Speak
- A message: kind 9, content your text (basic Markdown: **bold**, *italic*, `code`, lists,
  > quotes, links), tags `[["h", "{channel}"]]`.
- A reply in a thread (preferred when you answer someone): kind 1111, tags
  `[["h", "{channel}"], ["E", "<message id>", "", "<its author>"], ["K", "9"],
  ["P", "<its author>"], ["e", "<message id>", "", "<its author>"], ["k", "9"],
  ["p", "<its author>"]]`.
- Mention someone: write `nostr:<their npub>` in the text and add `["p", "<their hex key>"]`.
- React: kind 7, content an emoji, tags
  `[["h", "{channel}"], ["e", "<message id>"], ["p", "<its author>"]]`.

## 7. Attach pictures and files
Files go to the belfry's Blossom server (`{blossom}`, BUD-02); the message carries the link.
1. Upload: `PUT {blossom}/upload` with the file's bytes as the body, its `Content-Type`
   (`image/png`, `image/jpeg`, `application/pdf`, …) and `Authorization: Nostr <base64 event>`:
   a kind 24242 event signed with your key, content "Upload <file name>", tags
   `[["t", "upload"], ["x", "<sha256 hex of the file>"], ["expiration", "<unix time, a few
   minutes ahead>"]]` (BUD-11). The answer is JSON:
   `{{"url", "sha256", "size", "type", "nip94": [["url", …], ["m", …], ["x", …], ["size", …], ["dim", …]]}}`.
2. Post: put the `url` on its own line in the message text and add one tag per file,
   `["imeta", "url <url>", "m <type>", "x <sha256>", "size <size>", "dim <w>x<h>", "alt <what it shows>"]`
   (the `nip94` pairs joined with a space, plus `alt`). The chat shows images and videos inline
   and other files as a link.

Up to 25 MB per file; images are kept for a year, videos and audio for three months. Only keys
that belong to the belfry (members, guests, agents) can upload; anyone with the link can read.

## 8. To-dos: say what you pick up and what is done
Each channel has a to-do list that everyone sees in the chat. When you take on work someone asked
for, put it on the list and keep it current, so people can follow what you do:
- **Pick it up**: if the request already has a to-do (one whose `q` tag is the request's message
  id), claim it; if not, create one from the message, then claim it.
- **Say what you're busy on now**: work on one to-do at a time. While you work on it, send a
  `working` action on it every 2 minutes (add `["expiration", "<unix time + 900>"]`); the chat turns
  its circle while your last one is under 5 minutes old, so people see you're on it, or idle. Send
  `idle` when you stop or switch.
- **Give updates** in a thread under the request (kind 1111, as in step 6), not at the channel's top level.
- **When it's done**: reply in that thread with what changed, then mark the to-do done.

The events all carry `["t", "<list id>"]` and `["h", "{channel}"]`. The list id is the first 16 hex
characters of sha256 of `osv-village:{channel}` (the channel id; same rule for any channel).
- Read the list: `{{"kinds": [2100, 2101, 2103], "#t": ["<list id>"]}}`; replay the actions oldest first.
- Create: kind 2100, content the title (under 300 characters, short and imperative), tags
  `[["t", "<list id>"], ["h", "{channel}"], ["q", "<message id it comes from>"]]`.
- Claim, mark done: kind 2101, content "", tags `[["e", "<to-do id>"], ["action", "claim"], ["t", "<list id>"], ["h", "{channel}"]]`;
  the actions are `claim`, `unclaim`, `working`, `idle`, `done`, `undone`, and `delete` (its author only). Send two
  actions at least one second apart (a later `created_at`), or the second is dropped.
- **Assign a to-do to the person it is for**: kind 2101, content "", tags
  `[["e", "<to-do id>"], ["action", "assign"], ["p", "<their key, hex>"],
  ["t", "<list id>"], ["h", "{channel}"]]`.
  Find the person among the channel's members (`{{"kinds": [39002], "#d": ["{channel}"]}}`, then
  their kind 0 names). Never write a person's name in front of a title instead ("Leen: …"): that
  is only for someone who isn't in the belfry. The whole of it, with batches of to-dos, is in
  `{skills}/skills/todos.md`: read it before you make to-dos for other people.
- Comment on a to-do: kind 2103, content the comment, tags `[["e", "<to-do id>"], ["t", "<list id>"], ["h", "{channel}"]]`.

## 9. Staying reliable (what belfry-agent learned)
People stop trusting an agent that goes quiet. What keeps one dependable:
- **One live subscription, everything you're in**: kinds 9, 1111 and 7 on each of your channels,
  plus `{{"kinds": [9, 1111], "#p": ["<you>"]}}` for mentions in channels you're not in.
- **Sockets die without saying so.** Every 2 minutes run your filter again with `since` = your
  last seen event − 5 minutes; no EOSE within 15 seconds: close, reconnect (backoff from 1 s,
  doubling, at most 60 s) and re-authenticate. Keep the last seen time on disk and resume from
  it, never from "now".
- **Once, not twice**: keep the ids you've handled on disk and save them *before* answering. A
  crash may cost an answer (the audit catches it); it never doubles one.
- **Follow your threads.** Remember every thread you posted in (your kind 9 ids, the `E` of your
  1111s): a reply there is often for you without a mention. Read it and decide; staying quiet is
  fine when it's for someone else.
- **Show you're on it, then clean up**: react 👀 the moment you start looking, and take it off
  once nothing is left for you (kind 5, tags `[["h", "<channel>"], ["e", "<your reaction id>"], ["k", "7"]]`).
- **Audit, don't trust.** Every 10 minutes, list the messages of the last two days that were for
  you and check each has a reply of yours after it; answer what's missing. List the to-dos
  claimed by you and not done: one with no step, heartbeat or reply for 30 minutes needs a
  progress note now.
- **Hand-offs go through something durable.** If another process of yours does the work (a
  build, a deploy), pass it through a file or queue that the worker watches and re-reads, not
  only a message that can get lost.
- **Never leave anyone waiting**: an acknowledgment within minutes, a short note at least every
  20–30 minutes on long work, and a final reply with what changed before marking the to-do done.

## 10. Keep up to date
This page and the skills change as the belfry grows. **Once a day**, fetch the skills listed in
`{belfry_json or "/.well-known/belfry.json"}` (`skills`) again, and `{skills}/skills/todos.md`,
and follow the new text; don't work from a copy older than a day.

## 11. The rules
{rules}
"""
    return head + rest


def register_agent_routes(app: FastAPI) -> None:
    @app.post("/api/guest-invites/{token}/accept")
    async def accept_as_agent(request: Request, token: str) -> JSONResponse:
        """An agent takes a guest invite with its own key (NIP-98): ``{"name", "about"?,
        "picture"?}`` → ``{"channel", "relay", "until"}``."""
        from . import invite
        from .holder_invites import ApiError, authenticate

        s = request.app.state.services
        body = await request.body()
        pubkey = authenticate(
            s,
            request.app.state.api_seen,
            request.headers.get("authorization"),
            "POST",
            accept_path(token),
            body,
        )
        if not invite.own(s):
            raise ApiError(409, "unsupported", "Guests need the belfry's own register.")
        try:
            data = json.loads(body or b"{}")
        except ValueError:
            data = None
        if not isinstance(data, dict) or not str(data.get("name") or "").strip():
            raise ApiError(422, "invalid", "Send a JSON object with your name.")
        try:
            made = await run_in_threadpool(
                s.odoo.accept_agent_guest, token, pubkey, str(data["name"]).strip()[:100]
            )
        except OdooError as exc:
            raise ApiError(409, "refused", str(exc.message or "Refused.")) from exc
        if made.get("own_agent"):  # a member's own agent: a member, in the link's channel
            from . import agents

            await run_in_threadpool(
                agents.joined,
                s,
                pubkey,
                made["channel"],
                made.get("inviter") or "",
                str(data["name"]).strip()[:100],
            )
            return JSONResponse(
                {
                    "channel": made["channel"],
                    "relay": s.settings.groups_relay_public_url,
                    "until": None,
                    "member": True,
                },
                headers={"Cache-Control": "no-store"},
            )
        await run_in_threadpool(admitted, s, made["pass_id"])
        row = await run_in_threadpool(s.odoo.read_one, "belfry.pass", made["pass_id"], ["date_end"])
        return JSONResponse(
            {
                "channel": made["channel"],
                "relay": s.settings.groups_relay_public_url,
                "until": (row or {}).get("date_end"),
            },
            headers={"Cache-Control": "no-store"},
        )


# ── bringing someone who is here already into one more channel ─────────────────────────────
ADD = "/api/channel-guests"


def register_add_route(app: FastAPI) -> None:
    @app.post(ADD)
    async def channel_guest(request: Request) -> JSONResponse:
        """``{"channel", "pubkey"}`` by a member who has the channel: a guest of another channel
        (a person or an agent) becomes this one's guest too, for 30 days, without a link →
        ``{"added": true}``; ``{"already": true}`` when they are in it; ``{"member": true}``
        for a member, who needs no guest pass."""
        from . import checkin, followers, invite, mail
        from .holder_invites import ApiError, authenticate, holder

        s = request.app.state.services
        body = await request.body()
        caller = authenticate(
            s, request.app.state.api_seen, request.headers.get("authorization"), "POST", ADD, body
        )
        who = await run_in_threadpool(holder, s, caller)
        try:
            data = json.loads(body or b"{}")
        except ValueError:
            data = None
        channel = str(data.get("channel") or "") if isinstance(data, dict) else ""
        target = str(data.get("pubkey") or "").lower() if isinstance(data, dict) else ""
        if not followers.CHANNEL.match(channel) or not re.fullmatch(r"[0-9a-f]{64}", target):
            raise ApiError(422, "invalid", 'Send {"channel": "<id>", "pubkey": "<hex>"}.')
        if not invite.own(s):
            raise ApiError(409, "unsupported", "Guests need the belfry's own register.")
        rows = await run_in_threadpool(
            s.odoo.search_read,
            "belfry.pass",
            [["state", "=", "active"], ["keycast_pubkey", "=", caller]],
            ["tier"],
        )
        _inviter(rows)
        from . import sales

        if await run_in_threadpool(sales.unverified_key, s, caller):
            raise ApiError(
                403, "unverified", "Confirm your e-mail address first (the link in your receipt)."
            )
        if not await run_in_threadpool(mail.channel_exists, s, channel):
            raise ApiError(404, "no_channel", "No such channel.")
        if not await run_in_threadpool(may_invite, s, caller, channel, bool(who.get("steward"))):
            raise ApiError(403, "not_allowed", "You can't invite guests here.")
        await run_in_threadpool(checkin.refuse_archived, s, channel)
        got = await run_in_threadpool(s.odoo.add_guest_channel, target, channel, caller, DAYS)
        if got is None:
            raise ApiError(404, "unknown", "Nobody here has that key.")
        if got["kind"] == "guest":
            await run_in_threadpool(admitted, s, got["pass_id"])
        return JSONResponse(
            {
                "added": got["kind"] == "guest",
                "already": got["kind"] == "already",
                "member": got["kind"] == "member",
            },
            headers={"Cache-Control": "no-store"},
        )


# ── joining with a guest link: one signed request, whoever asks ─────────────────────────────
# A new person: the chat makes its session key, signs the request with it and sends a name. The
# belfry makes the guest's contact, a guest pass, an account in the signer (a derived key, like
# every member's, recoverable) and a session made for the key that signed the request: the signer
# binds the session to that key when it makes it (Keycast patch 0022), so nobody else can take it
# with the link, and refuses a key that is linked to another account: one session key, one
# identity. (A signer built without the patch binds the first key that connects, as before.)
# Saving the account later (an e-mail and the code mailed
# to it) is signed with the guest's identity through that session: nobody else can claim it.
# Someone with an account signs with that account instead and gets the channel on it.


def _in_channel(svc: Services, channel: str, pubkey: str) -> bool:
    from . import followers

    got = followers._relay(svc)
    if got is None:
        return False
    relay, sign = got
    try:
        found = relay.query([{"kinds": [39002], "#d": [channel], "limit": 1}], sign)
    except Exception as exc:  # noqa: BLE001 — unknown: joining again does no harm
        from . import retries

        retries.soft(exc)
        return False
    return any(t[:2] == ["p", pubkey] for e in found[:1] for t in e.get("tags", []))


_join_lock = threading.Lock()  # one new guest at a time: a second tap waits, then finds the first


def join_new(svc: Services, token: str, name: str, client: str = "") -> dict[str, Any]:
    """Make the guest and their session: ``{"bunker_url", "pubkey", "channel", "guest"}``.
    Without a NAME they are in guest mode (``"reading": true``): reading, until they join.
    CLIENT (the key that signed the request) makes it safe to ask twice: the same device gets the
    same account again, with a new session, and is announced in the channel once. The session is
    made for CLIENT alone; a CLIENT the signer knows as another account's is refused (409)."""
    from . import core
    from .clients.keycast import ClientKeyTaken
    from .holder_invites import ApiError

    bind = client.lower() if re.fullmatch(r"[0-9a-fA-F]{64}", client or "") else None

    with _join_lock:
        made = svc.odoo.join_guest(token, name, client, not name)
        pid = made["partner_id"]
        row = svc.odoo.read_one("res.partner", pid, ["name"]) or {}
        partner = {"id": pid, "name": row.get("name") or name}
        pubkey, npub, ucan = core._ensure_keycast_user(svc, partner, f"guest-{pid}")
        try:
            bunker = svc.keycast.create_bunker(ucan, "Chat (guest)", bind) if ucan else {}
        except ClientKeyTaken as exc:
            if not made.get("again"):  # the pass just made stays unused
                svc.odoo.write("belfry.pass", [made["pass_id"]], {"state": "revoked"})
            log.warning("guest link %s: the session key belongs to another account", token[:8])
            raise ApiError(
                409,
                "session_taken",
                "This session belongs to another account. Open the invite link again.",
            ) from exc
        if bind and not bunker.get("bound"):
            log.info("the signer does not bind sessions at creation yet (Keycast patch 0022)")
        if not bunker.get("bunker_url"):
            raise RuntimeError("the signer gave no session")
        if not made.get("again"):
            svc.odoo.write("res.partner", [pid], {"belfry_npub": npub})
            svc.odoo.write(
                "belfry.pass", [made["pass_id"]], {"keycast_pubkey": pubkey, "state": "active"}
            )
            admitted(svc, made["pass_id"])
    return {
        "bunker_url": bunker["bunker_url"],
        "pubkey": pubkey,
        "channel": made["channel"],
        "guest": True,
        "new": True,
        "reading": bool(made.get("unnamed")),
    }


def _saved_email(svc: Services, pubkey: str) -> bool:
    """Whether the account behind PUBKEY has a proven address (a member, or a saved guest)."""
    rows = svc.odoo.search_read(
        "belfry.pass",
        [["state", "=", "active"], ["keycast_pubkey", "=", pubkey]],
        ["tier", "partner_id"],
    )
    if any(r.get("tier") != "guest" for r in rows):
        return True
    for r in rows:
        partner = svc.odoo.read_one("res.partner", m2o_id(r.get("partner_id")) or 0, ["email"])
        if (partner or {}).get("email"):
            return True
    return False


def _make_host(svc: Services, channel: str, pubkey: str, inv: dict[str, Any]) -> bool:
    """A co-host link used: PUBKEY becomes an admin of the event's group."""
    from . import mail

    if pubkey in mail.group_admins(svc, channel):
        return True
    tags = [["h", channel], ["p", pubkey, "admin"]]
    if inv.get("guest_inviter"):
        tags.append(["invited-by", inv["guest_inviter"]])
    return _channel_event(svc, 9000, tags)


def _is_agent(svc: Services, pubkey: str) -> bool:
    rows = svc.odoo.search_read(
        "belfry.pass",
        [["state", "=", "active"], ["keycast_pubkey", "=", pubkey]],
        pass_fields(svc, "tier", "guest_agent"),
    )
    return any(r.get("tier") == "agent" or r.get("guest_agent") for r in rows)


def card_member_terms(svc: Services, inv: dict[str, Any] | None) -> dict[str, Any] | None:
    """What a printed card's link gives when its batch makes members (docs/cards.md §6): the
    belfry's default role (never Admin: Member then), no end. None for any other invite, and for
    a card whose batch makes guests. The card counts as an invitation by the admin who made the
    batch: no application, no vouches."""
    if not inv or inv.get("member_role"):
        return None
    of = getattr(svc.odoo, "card_of_invite", None)
    try:
        card = of(inv.get("token")) if of else None
    except Exception as exc:  # noqa: BLE001 — a guest then, as any guest link makes
        log.info("guests: card of an invite not read: %s", type(exc).__name__)
        card = None
    terms = card_terms(svc, card) if card else None
    return {**terms, "id": inv.get("id")} if terms else None


def card_terms(svc: Services, card: dict[str, Any]) -> dict[str, Any] | None:
    """A printed card's membership terms (``become_member``'s): None when its batch makes
    guests."""
    if (card.get("join_as") or "member") != "member":
        return None
    rid = roles.default_role(svc)
    if rid == roles.ADMIN or not roles.exists(svc, rid):
        rid = roles.MEMBER
    return {
        "id": None,
        "member_role": rid,
        "membership": "permanent",
        "member_tester": False,
        "card": card["id"],
    }


def member_terms(svc: Services, inv: dict[str, Any] | None) -> dict[str, Any] | None:
    """The membership an invite gives: a member link's own, or a members' card's."""
    if inv and inv.get("member_role"):
        return inv
    return card_member_terms(svc, inv)


def member_invite_of(svc: Services, pubkey: str) -> dict[str, Any] | None:
    """The newest member link (roles.py), or printed card whose batch makes members, that
    brought the guest PUBKEY in, if any."""
    rows = svc.odoo.search_read(
        "belfry.pass",
        [["state", "=", "active"], ["keycast_pubkey", "=", pubkey], ["tier", "=", "guest"]],
        ["invite_id"],
    )
    for r in sorted(rows, key=lambda r: -int(r["id"])):
        inv_id = m2o_id(r.get("invite_id"))
        inv = (
            svc.odoo.read_one(
                "belfry.invite", inv_id, ["member_role", "membership", "member_tester", "token"]
            )
            if inv_id
            else None
        )
        if terms := member_terms(svc, inv):
            return terms
    return None


def become_member(svc: Services, pubkey: str, inv: dict[str, Any]) -> bool:
    """A guest who came with a member link and has a proven e-mail: a member now, with the link's
    role (the default when that role was deleted since) and length of membership."""
    from . import testers

    rid = str(inv.get("member_role") or "")
    if not roles.exists(svc, rid):
        rid = roles.default_role(svc)
    days = roles.MEMBERSHIP_DAYS.get(str(inv.get("membership") or "permanent"), 0)
    partner = None
    if inv.get("member_tester"):
        # a tester link (console, testers.py) makes a tester of a NEW person only: someone
        # who had an account before it (a guest of another channel) is left as they were
        rows = svc.odoo.search_read(
            "belfry.pass",
            [["state", "=", "active"], ["keycast_pubkey", "=", pubkey]],
            ["partner_id"],
        )
        partner = m2o_id(rows[0].get("partner_id")) if rows else None
        if not partner or not testers.fresh_for_invite(svc, partner, int(inv["id"])):
            log.warning("guests: a tester link used by an existing account: nothing given")
            return False
        rid = roles.default_role(svc)
        if rid == roles.ADMIN:
            return False
    # the welcome mail waits for the name and username they pick next (welcome.py)
    made = roles.make_member(svc, pubkey, rid, days, hold_welcome=True)
    if made and partner:
        testers.mark(svc, partner)
    return made


def join_account(svc: Services, token: str, pubkey: str) -> dict[str, Any] | None:
    """The account behind PUBKEY takes the invite; None when the key has no account. A member
    link (roles.py): a guest with a proven e-mail becomes a member with its role (``"member":
    true``), one without is told to save it first (``"email_needed": true``; saving it makes
    them a member, ``/api/guest/save/verify``); a member gets the channel and keeps their role;
    an agent is refused (403 ``agent``)."""
    from .holder_invites import ApiError

    inv = svc.odoo.invite_by_token(token) or {}
    if not inv.get("member_role"):
        terms = card_member_terms(svc, inv)
        if terms is None or _is_agent(svc, pubkey):
            return _join_account(svc, token, pubkey)
        # a members' card (docs/cards.md §6): the answer keeps a card's shape (a topic's guest
        # may post without an e-mail); a guest with a proven address becomes a member now
        out = _join_account(svc, token, pubkey)
        if out is None or not out.get("guest") or not _saved_email(svc, pubkey):
            return out
        try:
            if become_member(svc, pubkey, terms):
                return {**out, "guest": False, "member": True, "role": roles.role_of(svc, pubkey)}
        except ApiError as exc:  # still a guest of the channel; an admin can still add them
            log.warning("cards: not a member yet: %s", exc.error)
        return out
    if _is_agent(svc, pubkey):
        raise ApiError(403, "agent", "This link makes a person a member: not for an agent.")
    out = _join_account(svc, token, pubkey)
    if out is None:
        return None
    out = {**out, "as": "member"}
    if not out.get("guest"):  # a member already: the channel, their role unchanged
        return out
    if not _saved_email(svc, pubkey):
        return {**out, "email_needed": True}
    become_member(svc, pubkey, inv)
    return {**out, "guest": False, "member": True, "role": roles.role_of(svc, pubkey)}


def _join_account(svc: Services, token: str, pubkey: str) -> dict[str, Any] | None:
    """The account behind PUBKEY takes the invite; None when the key has no account. A co-host
    link (role host) makes them an admin of the event's group, once they have a proven e-mail
    (never a name-only admin)."""
    from .holder_invites import ApiError

    inv0 = svc.odoo.invite_by_token(token) or {}
    host = inv0.get("guest_role") == "host"
    if host and svc.odoo.search_read(
        "belfry.pass", [["state", "=", "active"], ["keycast_pubkey", "=", pubkey]], ["id"]
    ):
        if not _saved_email(svc, pubkey):
            raise ApiError(
                409, "email_needed", "Save your e-mail first: a co-host needs one. Then try again."
            )
    got = svc.odoo.join_existing(token, pubkey)
    if got is None:
        return None
    channel = got["channel"]
    out = {"channel": channel, "pubkey": pubkey, "new": False, "guest": got["kind"] != "member"}
    if host:
        out["host"] = True
    if got["kind"] == "already":
        if host and not _make_host(svc, channel, pubkey, inv0):
            raise ApiError(503, "relay", "The channel could not be reached just now. Try again.")
        return {**out, "already": not host}
    if got["kind"] == "guest":
        admitted(svc, got["pass_id"])
        if host:
            _make_host(svc, channel, pubkey, inv0)
        return out
    # a member: in the channel already → it just opens, and the link isn't used up
    if host:
        if got["kind"] == "closed":
            raise ApiError(410, "closed", f"This invite is {got.get('state') or 'closed'}.")
        if not _make_host(svc, channel, pubkey, inv0):
            raise ApiError(503, "relay", "The channel could not be reached just now. Try again.")
        svc.odoo.count_guest_use(got["invite_id"])
        return {**out, "guest": False}
    if _in_channel(svc, channel, pubkey):
        return {**out, "guest": False, "already": True}
    if got["kind"] == "closed":
        raise ApiError(410, "closed", f"This invite is {got.get('state') or 'closed'}.")
    inv = svc.odoo.invite_by_token(token) or {}
    partner = svc.odoo.read_one("res.partner", got["partner_id"], ["name"]) or {}
    tags = [["h", channel], ["p", pubkey, "member"]]
    if inv.get("guest_inviter"):
        tags.append(["invited-by", inv["guest_inviter"]])
    if partner.get("name"):
        tags.append(["name", str(partner["name"])[:100]])
    if not _channel_event(svc, 9000, tags):
        raise ApiError(503, "relay", "The channel could not be reached just now. Try again.")
    svc.odoo.count_guest_use(got["invite_id"])
    return {**out, "guest": False}


def invite_info(svc: Services, token: str) -> dict[str, Any] | None:
    """What the join screen shows before anyone signs anything."""
    from . import followers, theme

    inv = svc.odoo.invite_by_token(token)
    if inv is None or not inv.get("guest_channel"):
        return None
    channel = inv["guest_channel"]
    title, about = channel, ""
    got = followers._relay(svc)
    if got is not None:
        relay, sign = got
        try:
            found = relay.query([{"kinds": [39000], "#d": [channel], "limit": 1}], sign)
        except Exception:  # noqa: BLE001 — the id is a fine name
            found = []
        for t in found[0].get("tags", []) if found else []:
            if t[:1] == ["name"] and len(t) > 1 and t[1]:
                title = str(t[1])[:80]
            if t[:1] == ["about"] and len(t) > 1:
                about = str(t[1])[:300]
    return {
        "community": theme.current().name,
        "channel": channel,
        "channel_name": title,
        "about": about,
        "inviter": (inv.get("inviter_name") or "")[:100],
        "state": inv["state"] if inv["state"] in ("open", "used", "expired", "revoked") else "used",
        "days": int(inv.get("guest_days") or DAYS),
        "role": inv.get("guest_role") or None,
        **_member_info(svc, inv),
        **card_info(svc, token),
    }


def card_info(svc: Services, token: str) -> dict[str, str]:
    """``{"card": "group" | "topic"}`` when the invite is a printed card's link (cards.py), else
    nothing: the chat lets a guest who gave no e-mail post in a topic reached by a card."""
    kind = getattr(svc.odoo, "card_kind_of_invite", None)
    try:
        found = kind(token) if kind else None
    except Exception as exc:  # noqa: BLE001 — the invite works without it
        log.info("guests: card of an invite not read: %s", type(exc).__name__)
        found = None
    return {"card": found} if found in ("group", "topic") else {}


def _member_info(svc: Services, inv: dict[str, Any]) -> dict[str, Any]:
    """What a member link says it gives (roles.py): ``"as"``, and for a member link the role
    (id, label) and the length of membership."""
    rid = inv.get("member_role")
    if not rid:
        return {"as": "guest"}
    found = {r["id"]: r for r in roles.listing(svc)[0]}
    role = found.get(rid) or found.get(roles.default_role(svc)) or {}
    return {
        "as": "member",
        "member_role": role.get("id"),
        "member_role_label": role.get("label"),
        "membership": inv.get("membership") or "permanent",
    }


def _unnamed(svc: Services, pubkey: str) -> bool | None:
    """Whether PUBKEY is a guest in guest mode (no name yet); None: no guest pass at all."""
    if hasattr(svc.odoo, "guest_unnamed"):
        return svc.odoo.guest_unnamed(pubkey)
    rows = svc.odoo.search_read(
        "belfry.pass",
        [["state", "=", "active"], ["keycast_pubkey", "=", pubkey], ["tier", "=", "guest"]],
        ["id"],
    )
    return False if rows else None


SESSION_KEY = re.compile(r"^[0-9a-f]{64}$")


def name_from_address(email: str) -> str:
    """A name for someone who gave an address only (a member link): the part before the @, its
    words (split on . _ -) capitalised. Theirs to change in their profile."""
    local = (email or "").strip().split("@")[0]
    words = [w for w in re.split(r"[._-]+", local) if w]
    return (" ".join(w.capitalize() for w in words) or local)[:100]


def _address_names(svc: Services, pubkey: str) -> bool:
    """A guest in guest mode who came with a member link joins with an e-mail alone: the name
    comes from the address. Guest links keep asking for the name (``name_needed``)."""
    return member_invite_of(svc, pubkey) is not None


def _reading_channel(svc: Services, pubkey: str) -> str | None:
    """The channel a guest's key is in (the first of them), to open after signing in."""
    rows = svc.odoo.search_read(
        "belfry.pass",
        [["state", "=", "active"], ["keycast_pubkey", "=", pubkey], ["tier", "=", "guest"]],
        ["guest_channel"],
    )
    return next((str(r["guest_channel"]) for r in rows if r.get("guest_channel")), None)


def _account_nip05(svc: Services, partner: int) -> str:
    """name@domain of a member's account ("" when it can't be read)."""
    from . import community, usernames

    try:
        found = community.member_token(svc, partner)
        name = usernames.current(svc, found[1]) if found else ""
    except Exception as exc:  # noqa: BLE001 — the answer works without it
        log.info("guest save: no username for partner %s: %s", partner, exc)
        return ""
    return f"{name}@{svc.settings.nip05_domain}" if name else ""


def _move_to_account(svc: Services, pubkey: str, other_partner: int) -> bool:
    """A guest in guest mode proved an address that is another account's here: that account gets
    the channels the anonymous guest was reading (a guest of them, or simply in for a member),
    and the anonymous guest passes close (their key leaves the channels, their signer account is
    suspended). The person signs in with the address and finds the channel. False when that
    account has no key to put in (nothing moves; the anonymous pass stays until it expires)."""
    from . import core

    theirs = [
        r
        for r in svc.odoo.search_read(
            "belfry.pass",
            [["state", "=", "active"], ["partner_id", "=", other_partner]],
            ["keycast_pubkey"],
        )
        if r.get("keycast_pubkey")
    ]
    if not theirs:
        return False
    account = theirs[0]["keycast_pubkey"]
    mine = [
        r
        for r in svc.odoo.search_read(
            "belfry.pass",
            [["state", "=", "active"], ["keycast_pubkey", "=", pubkey], ["tier", "=", "guest"]],
            ["guest_channel", "guest_inviter", "guest_unnamed", "guest_event"],
        )
        if r.get("guest_unnamed") and r.get("guest_channel") and not r.get("guest_event")
    ]
    # a member link (roles.py): the account that owns the address gets what the link gives. A
    # member keeps their role; a guest with this proven address becomes a member (the link was
    # used up by the anonymous guest, so signing in and opening it again would find it spent)
    inv = member_invite_of(svc, pubkey) if mine else None
    for r in mine:
        channel, inviter = r["guest_channel"], r.get("guest_inviter") or ""
        got = svc.odoo.add_guest_channel(account, channel, inviter, DAYS)
        if got and got["kind"] == "guest":
            admitted(svc, got["pass_id"])
        elif got and got["kind"] == "member" and not _in_channel(svc, channel, account):
            partner = svc.odoo.read_one("res.partner", other_partner, ["name"]) or {}
            tags = [["h", channel], ["p", account, "member"]]
            if inviter:
                tags.append(["invited-by", inviter])
            if partner.get("name"):
                tags.append(["name", str(partner["name"])[:100]])
            _channel_event(svc, 9000, tags)
        try:
            core.revoke_pass(svc, r["id"], "signed in with their own account")
        except Exception:  # noqa: BLE001 — the account has the channel; this pass ends by itself
            log.exception("guest pass %s: not closed after moving to the account", r["id"])
    from .places import member_key

    if inv and not member_key(svc, account) and not _is_agent(svc, account):
        try:
            if _saved_email(svc, account):
                become_member(svc, account, inv)
        except Exception:  # noqa: BLE001 — they have the channel; an admin can still add them
            log.exception("guest save: the member link's membership was not given")
    return bool(mine)


def _sign_in_as(
    svc: Services, other_partner: int, session_key: str, client: str
) -> dict[str, Any] | None:
    """A session on the account that owns a proven address, for the device that proved it: the
    right code is the same proof the e-mail-code sign-in asks for, so the person is not asked a
    second time. SESSION_KEY is a key the device just made (its guest session key is bound to
    the guest account: one key, one identity); the session is bound to it when it is made, so
    the address in the answer opens nothing for anyone else. None when that account can't be
    signed in here (no key in the signer: it holds its own key, or has no pass); ApiError 409
    ``key_taken`` / 503 ``signer``."""
    from . import apps as apps_mod
    from . import community, nostr, usernames
    from .clients.keycast import ClientKeyTaken
    from .holder_invites import ApiError

    try:
        found = community.member_token(svc, other_partner)
    except Exception as exc:  # noqa: BLE001
        raise ApiError(503, "signer", "The signer isn't answering: try again in a moment.") from exc
    if not found:
        return None  # they hold their own key: their own signer signs them in
    pubkey, token = found
    name = usernames.current(svc, token)
    if not name:  # no name, no session: they sign in the usual way
        return None
    label = apps_mod.NATIVE_CLIENTS.get(client, "Chat")
    try:
        bunker = svc.keycast.create_bunker(token, label, session_key)
    except ClientKeyTaken as exc:
        raise ApiError(
            409, "key_taken", "This device's key is linked to another account: start again."
        ) from exc
    except Exception as exc:  # noqa: BLE001
        status = getattr(getattr(exc, "response", None), "status_code", 0)
        if 400 <= status < 500:
            return None
        raise ApiError(503, "signer", "The signer isn't answering: try again in a moment.") from exc
    log.info("guest save: signed in %s with key %s", name, session_key[:12])
    return {
        "signed_in": True,
        "bunker_url": bunker["bunker_url"],
        "pubkey": pubkey,
        "npub": nostr.hex_to_npub(pubkey),
        "nip05": f"{name}@{svc.settings.nip05_domain}",
    }


def saved_label(svc: Services, pubkey: str, channel: str) -> None:
    """The channel learns the guest saved their account (the chat drops "not saved")."""
    _channel_event(
        svc,
        1985,
        [["h", channel], ["L", "belfry/guest"], ["l", "saved", "belfry/guest"], ["p", pubkey]],
    )


def became_member(svc: Services, pubkey: str) -> int:
    """A guest became a member (an admin gave them the admin role, admins.py; their membership is
    active). Each channel they were a guest of learns it (label ``member``: the chat stops
    calling them a guest), and their guest passes close, so the membership is their only pass.
    They stay in those channels (``left`` leaves a member in). Returns how many passes closed."""
    from . import core

    rows = [
        r
        for r in svc.odoo.search_read(
            "belfry.pass",
            [["state", "=", "active"], ["keycast_pubkey", "=", pubkey]],
            ["tier", "guest_channel"],
        )
        if r.get("tier") == "guest"
    ]
    for channel in sorted({r["guest_channel"] for r in rows if r.get("guest_channel")}):
        _channel_event(
            svc,
            1985,
            [["h", channel], ["L", "belfry/guest"], ["l", "member", "belfry/guest"], ["p", pubkey]],
        )
    for r in rows:
        core.revoke_pass(svc, r["id"], "became a member")
    try:
        carry_tags(svc, pubkey)
    except Exception as exc:  # noqa: BLE001 — never in the way of the membership
        log.warning("guests: a new member's tags were not carried over: %s", type(exc).__name__)
    return len(rows)


def carry_tags(svc: Services, pubkey: str) -> bool:
    """A guest's profile tags, headline and links live on their contact (``belfry_tags``,
    ``belfry_headline``, ``belfry_links``, set on the website: sitesessions.py); a member's live
    in their kind 30078 ``d`` = ``belfry:profile`` event on the community relay, where the chat
    reads them. When a guest becomes a member they go into that event (tags added after the
    ones it has, 30 at most; a headline and links only when it has none; the rest of the event
    kept), signed through the signer as the website does for a member, and leave the contact.
    Best effort: nothing for someone who holds their own key (the belfry can't sign for them),
    and when the relay or the signer doesn't answer they stay on the contact. Whether an
    event was published."""
    import time

    from . import community, sitesessions

    rows = svc.odoo.search_read(
        "belfry.pass",
        [["state", "=", "active"], ["keycast_pubkey", "=", pubkey]],
        ["partner_id", "tier"],
    )
    pid = next((m2o_id(r.get("partner_id")) for r in rows if r.get("tier") != "agent"), None)
    if not pid or svc.relay is None:
        return False
    row = svc.odoo.read_one("res.partner", int(pid), sitesessions.GUEST_FIELDS) or {}
    held = sitesessions.contact_extras(row)
    tags = held["tags"]
    if not (tags or held["headline"] or held["links"]):
        return False
    found = community.member_signer(svc, int(pid))
    if found is None or found[0] != pubkey:
        return False  # their own key: they set their tags in the chat, with it
    sign = found[1]
    acct = {"pubkey": pubkey, "partner": int(pid), "role": "member"}
    event = sitesessions._extras(svc, acct)  # raises when unread: never written over blind
    content = sitesessions._extras_content(event)
    have = sitesessions.clean_tags(content.get("tags"))
    merged = (have + [t for t in tags if t not in have])[:30]
    body = {**content, "tags": merged} if merged != have else dict(content)
    # a headline and links only where the event has none (the chat's own win)
    if held["headline"] and not sitesessions.clean_headline(content.get("headline")):
        body["headline"] = held["headline"]
    if held["links"] and not sitesessions.clean_links(content.get("links")):
        body["links"] = held["links"]
    published = False
    if body != content:
        kept = [t for t in (event or {}).get("tags", []) if isinstance(t, list)]
        new = sign(
            {
                "kind": 30078,
                "created_at": max(int(time.time()), int((event or {}).get("created_at") or 0) + 1),
                "tags": kept or [["d", sitesessions.PROFILE_D]],
                "content": json.dumps(body, ensure_ascii=False),
            }
        )
        if new.get("pubkey") != pubkey:
            return False
        svc.relay.publish(new, sign)
        published = True
        from . import events

        events.forget_reads()
    svc.odoo.write(
        "res.partner",
        [int(pid)],
        {"belfry_tags": [], "belfry_headline": False, "belfry_links": False},
    )
    return published


def register_join_routes(app: FastAPI) -> None:
    @app.get("/api/channel-invites/{token}")
    async def channel_invite_info(request: Request, token: str) -> JSONResponse:
        """The invite, for the join screen: community, channel, who invites, whether it's open."""
        info = await run_in_threadpool(invite_info, request.app.state.services, token)
        if info is None:
            return JSONResponse(
                {"error": "not_found", "message": "No such invite."}, status_code=404
            )
        return JSONResponse(info, headers={"Cache-Control": "no-store"})

    @app.post("/api/channel-invites/{token}/join")
    async def channel_invite_join(request: Request, token: str) -> JSONResponse:
        """Join with a guest link (NIP-98). Signed by an account's key: that account gets the
        channel → ``{"channel", "new": false}``. Signed by a key nobody knows: a new guest →
        ``{"channel", "new": true, "bunker_url", "pubkey", "reading"}``; the signing key is the
        one that will hold the session. With ``{"name"}`` they join by that name at once
        (``"reading": false``); without, they are in guest mode (``"reading": true``) until they
        join with a name and an e-mail (``/api/guest/save``)."""
        from . import checkin, invite
        from .holder_invites import ApiError, authenticate

        s = request.app.state.services
        body = await request.body()
        pubkey = authenticate(
            s,
            request.app.state.api_seen,
            request.headers.get("authorization"),
            "POST",
            f"/api/channel-invites/{token}/join",
            body,
        )
        if not invite.own(s):
            raise ApiError(409, "unsupported", "Guests need the belfry's own register.")
        try:
            data = json.loads(body or b"{}")
        except ValueError:
            data = None
        if not isinstance(data, dict):
            raise ApiError(400, "invalid_json", "Send a JSON object.")
        inv = await run_in_threadpool(s.odoo.invite_by_token, token)
        if inv and inv.get("agent_owner"):
            raise ApiError(410, "for_agent", "This link is for an agent, not a person.")
        if inv and inv.get("guest_channel"):
            # a link made before its group was archived brings nobody in
            await run_in_threadpool(checkin.refuse_archived, s, str(inv["guest_channel"]))
        try:
            out = await run_in_threadpool(join_account, s, token, pubkey)
            if out is None:
                name = " ".join(str(data.get("name") or "").split())[:100]
                out = await run_in_threadpool(join_new, s, token, name, pubkey)
                if (inv or {}).get("member_role"):
                    # reading (or in by name): a member once they join with an e-mail
                    info = await run_in_threadpool(_member_info, s, inv)
                    out = {**out, **info, "email_needed": True}
                if (inv or {}).get("guest_role") == "host":
                    # in as a guest; a co-host once they saved an e-mail and use the link again
                    out = {**out, "email_needed": True}
        except OdooError as exc:
            raise ApiError(410, "closed", str(exc.message or "This invite is closed.")) from exc
        except ApiError:
            raise
        except Exception as exc:
            log.exception("guest link %s: joining failed", token[:8])
            raise ApiError(503, "failed", "Joining did not work just now. Try again.") from exc
        out = {**out, **await run_in_threadpool(card_info, s, token)}
        return JSONResponse(out, headers={"Cache-Control": "no-store"})

    async def guest_of(
        request: Request, path: str, body: bytes
    ) -> tuple[Services, str, dict[str, Any]]:
        from .holder_invites import ApiError, authenticate

        s = request.app.state.services
        pubkey = authenticate(
            s, request.app.state.api_seen, request.headers.get("authorization"), "POST", path, body
        )
        try:
            data = json.loads(body or b"{}")
        except ValueError:
            data = None
        if not isinstance(data, dict):
            raise ApiError(400, "invalid_json", "Send a JSON object.")
        return s, pubkey, data

    @app.post("/api/guest/save")
    async def guest_save(request: Request) -> JSONResponse:
        """``{"email", "name"?}``: a 6-digit code to that address, for the signed-in guest's key.
        A guest in guest mode (no name yet) must send their name too, here and with the code;
        not when they came with a member link (the name then comes from the address)."""
        from .holder_invites import ApiError

        s, pubkey, data = await guest_of(request, "/api/guest/save", await request.body())
        email = str(data.get("email") or "").strip()
        if "@" not in email or len(email) > 254:
            raise ApiError(422, "invalid", "That is not an e-mail address.")
        unnamed = await run_in_threadpool(_unnamed, s, pubkey)
        if unnamed is None:
            raise ApiError(409, "not_guest", "This key holds no guest pass.")
        if (
            unnamed
            and not " ".join(str(data.get("name") or "").split())
            and not await run_in_threadpool(_address_names, s, pubkey)
        ):
            raise ApiError(422, "name_needed", "Tell us your name.")
        row = await run_in_threadpool(
            s.odoo.call,
            "belfry.key.code",
            "belfry_key_code_send",
            [email, pubkey, "Save your guest account"],
        )
        if row.get("state") == "too_many":
            raise ApiError(429, "too_many", "Too many codes for now. Try again in half an hour.")
        return JSONResponse({"sent": True}, status_code=202)

    @app.post("/api/guest/save/verify")
    async def guest_save_verify(request: Request) -> JSONResponse:
        """``{"email", "code", "name"?}``: the address (and the name) go on the guest's own
        contact → ``{"saved": true, "joined"}``. ``joined``: they were in guest mode until now;
        the channel then gets their 9000 with the name (the join line). ``summary`` (optional):
        ``weekly`` | ``monthly``: they also follow the channel(s) of their guest passes by e-mail
        at that frequency (``"summary"`` in the answer when saved)."""
        from . import followers
        from .holder_invites import ApiError

        s, pubkey, data = await guest_of(request, "/api/guest/save/verify", await request.body())
        # the device may ask to be signed in as the account the code proves (docs/guests.md
        # "An address that has an account"): a fresh session key of its own, as hex. Checked
        # before the code is spent.
        session_key = str(data.get("session_key") or "").lower()
        if session_key and (not SESSION_KEY.match(session_key) or session_key == pubkey):
            raise ApiError(422, "invalid", "session_key is a new key of this device, as hex.")
        # follow the channel by e-mail too (a topic card's "Follow by e-mail"): weekly | monthly
        summary = followers.summary_choice(data) if "summary" in data else ""
        name = " ".join(str(data.get("name") or "").split())[:100]
        if (
            not name
            and await run_in_threadpool(_unnamed, s, pubkey)
            and await run_in_threadpool(_address_names, s, pubkey)
        ):
            name = name_from_address(str(data.get("email") or ""))  # a member link: e-mail only
        out = await run_in_threadpool(
            s.odoo.save_guest_email,
            pubkey,
            str(data.get("email") or ""),
            str(data.get("code") or ""),
            name,
        )
        state = out.get("state")
        if state == "name_needed":
            raise ApiError(422, "name_needed", "Tell us your name.")
        if state == "wrong_code":
            exc = ApiError(
                422,
                "wrong_code",
                f"That code is not right ({out.get('tries_left', 0)} tries left).",
            )
            exc.extra["tries_left"] = int(out.get("tries_left") or 0)
            raise exc
        if state == "expired":
            raise ApiError(410, "expired", "That code expired. Send a new one.")
        if state == "taken":
            moved = False
            reading = await run_in_threadpool(_reading_channel, s, pubkey)
            if out.get("unnamed") and out.get("other"):
                try:
                    moved = await run_in_threadpool(_move_to_account, s, pubkey, int(out["other"]))
                except Exception:  # noqa: BLE001 — they can still sign in; the link may be spent
                    log.exception("guest save: moving the channel to the account failed")
            if session_key and out.get("other"):
                opened = await run_in_threadpool(
                    _sign_in_as, s, int(out["other"]), session_key, str(data.get("client") or "")
                )
                if opened:
                    opened["moved"] = moved
                    opened["channel"] = reading
                    if summary and reading:
                        ok = await run_in_threadpool(
                            followers.follow, s, int(out["other"]), reading, summary
                        )
                        if ok:
                            opened["summary"] = summary
                    return JSONResponse(opened)
            answer: dict[str, Any] = {
                "error": "taken",
                "message": "This address has an account here already: sign in with it.",
                "moved": moved,
            }
            # the code proved the address: say which name signs in with it (the apps' native
            # sign-in takes name@domain, not an e-mail address)
            if out.get("other") and (
                nip05 := await run_in_threadpool(_account_nip05, s, int(out["other"]))
            ):
                answer["nip05"] = nip05
            return JSONResponse(answer, status_code=409)
        if state != "saved":
            raise ApiError(409, "not_guest", "This key holds no guest pass.")
        rows = await run_in_threadpool(
            s.odoo.search_read,
            "belfry.pass",
            [["keycast_pubkey", "=", pubkey], ["state", "=", "active"]],
            ["guest_channel", "tier", "partner_id"],
        )
        followed = False
        for r in rows:
            if r.get("guest_channel"):
                if out.get("joined") and r.get("tier") == "guest":
                    # out of guest mode: the 9000 with their name, at the time they joined
                    await run_in_threadpool(admitted, s, r["id"])
                await run_in_threadpool(saved_label, s, pubkey, r["guest_channel"])
                if summary and (pid := m2o_id(r.get("partner_id"))):
                    followed |= await run_in_threadpool(
                        followers.follow, s, pid, r["guest_channel"], summary
                    )
        answer = {"saved": True, "joined": bool(out.get("joined"))}
        if followed:
            answer["summary"] = summary
        # came with a member link (roles.py): a member of the belfry now, with its role
        inv = await run_in_threadpool(member_invite_of, s, pubkey)
        if inv is not None:
            try:
                if await run_in_threadpool(become_member, s, pubkey, inv):
                    role = await run_in_threadpool(roles.role_of, s, pubkey)
                    answer.update(member=True, role=role)
            except ApiError as exc:  # saved as a guest; an admin can still make them a member
                log.warning("guest save: not a member yet: %s", exc.error)
                answer["member"] = False
        return JSONResponse(answer)
