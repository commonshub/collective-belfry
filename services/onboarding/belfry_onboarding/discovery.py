"""What an app needs to connect to this Belfry: ``/.well-known/belfry.json``, ``/api/me`` and
CORS for the JSON APIs.

``/.well-known/belfry.json`` (on the apex and on pass.<domain>) names the community, its relays,
file server, mint, sign-in, APIs, apps and agent skills, so an app asks for the domain only.

``GET /api/me`` answers for the key that signed the request (NIP-98, as ``/api/invites``):
whether it holds an active pass, its passes (also one ordered with this key and not yet paid),
its NIP-05 name, whether its holder is a steward and the e-mail address behind it (also one the
key proved with ``/api/email-code``). Unlike ``/api/invites`` it answers keys
without a pass too, so an app can show a visitor where they stand.

``API_CORS_ORIGINS`` lets pages on other origins (a local app, another community's site) call
``/api/*``; the discovery document answers every origin. No cookies are involved: the APIs
authenticate the NIP-98 header, so a page can only act with a key it signs with.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from typing import Any

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from starlette.concurrency import run_in_threadpool

from . import device, pages, stewards
from .core import Services, m2o_id
from .holder_invites import ApiError, authenticate
from .nostr import hex_to_npub

log = logging.getLogger(__name__)

WELL_KNOWN = "/.well-known/belfry.json"
ME = "/api/me"
SESSIONS = "/api/me/sessions"
VERSION = 1
# skills/ in the repo, served at /skills/<name>.md (pages.py); the visitor's also at /skill.md
SKILLS = {
    "visitor": "open-source-village",
    "steward": "belfry-steward",
    "website": "belfry-homepage",
    "theme": "belfry-theme",
    "app": "belfry-app",
    "todos": "belfry-todos",
}


def _url(value: str) -> str:
    return (value or "").strip().rstrip("/")


def _belfry_key(settings: Any) -> dict[str, str]:
    from .homepage import belfry_pubkey

    pk = belfry_pubkey(settings)
    return {"pubkey": pk, "npub": hex_to_npub(pk)} if pk else {}


def _groups_key(settings: Any) -> dict[str, str]:
    from .groups_members import api_pubkey

    pk = api_pubkey(getattr(settings, "groups_api_nsec", "") or "")
    return {"pubkey": pk, "npub": hex_to_npub(pk)} if pk else {}


def document(settings: Any) -> dict[str, Any]:
    """The discovery document. Addresses not configured here are left out."""
    public = _url(settings.public_url)
    site = _url(settings.site_url) or public
    shop = _url(settings.odoo_public_url)
    domain = pages.site_domain(settings) or settings.nip05_domain
    relays = {
        "community": _url(settings.community_relay_public_url),
        "groups": _url(settings.groups_relay_public_url),
        "signer": [_url(r) for r in settings.bunker_relays.split(",") if r.strip()],
    }
    # the belfry's API lives on belfry.<domain>/api/v1 (pass.<domain>/api still answers)
    console = _url(getattr(settings, "console_url", ""))
    base = (console + "/api/v1") if console else (public + "/api" if public else "")
    api = {
        "base": base,
        "me": base + ME.removeprefix("/api"),
        "invites": base + "/invites",
        "email_code": base + "/email-code",
        "session": base + "/session",
        "channel_invites": base + "/channel-invites",
        "cards": base + "/cards",
        "follows": base + "/me/follows",
        "apply": site + "/apply",
        "invite_offer": shop + "/belfry/api/invites/{token}" if shop else "",
        "wallet_pass_tokens": public + "/wallet/pass-tokens",
    }
    doc = {
        "belfry": VERSION,
        "code": _code(settings),
        "name": settings.community_name,
        "domain": domain,
        "nip05_domain": settings.nip05_domain,
        "site": site,
        "pass": public,
        "shop": shop,
        "api": {k: v for k, v in api.items() if v},
        "relays": {k: v for k, v in relays.items() if v},
        "blossom": _url(settings.blossom_public_url),
        # the git server (ngit-grasp, GRASP-08): its relay and git HTTP share this address
        "git": _url(settings.git_public_url),
        "console": _url(getattr(settings, "console_url", "")),
        # the belfry's own key: signs its website (nsite) and receives proposals
        "nostr": _belfry_key(settings),
        # the groups relay's owner key: posts the belfry's lines in channels and answers presses
        # on belfry: buttons (docs/actions.md §3); clients trust answers from it or from `nostr`
        "groups_key": _groups_key(settings),
        # docs/sealed.md §5.7: whether a device that signed in may add itself (apps read the
        # rosters of such joins whatever this says; they WRITE one only when it is true)
        "sealed": {"self_join": bool(getattr(settings, "sealed_self_join", False))},
        # docs/encrypted.md §12: the format apps write in encrypted conversations (1 = the
        # letterbox keys of docs/sealed.md, 3 = a key per conversation); they read both
        "encrypted": {"format": 3 if getattr(settings, "encrypted_format", 1) == 3 else 1},
        "mint": {"url": _url(settings.mint_public_url), "unit": settings.mint_unit}
        if settings.mint_url
        else None,
        "sign_in": {
            # where a person signs in with a browser: Authentik's page, or on a belfry without
            # Authentik (its own signer) the pass page's e-mail and code. The field stays (the
            # phone apps decode this document; whether strictly was not checked) and always
            # names a page that exists.
            "login": (
                (_url(settings.public_url) + "/me/login" if settings.public_url else "")
                if stewards.own_mode(settings)
                else _url(settings.authentik_public_url)
            ),
            "keycast": _url(settings.apps_public_url),
            # Sign in with <domain> for web apps: OAuth code + PKCE, approved apps only (connect.py)
            "connect": {
                "authorize": _url(getattr(settings, "console_url", "")) + "/connect/authorize",
                "token": _url(getattr(settings, "console_url", "")) + "/connect/token",
                "logout": _url(getattr(settings, "console_url", "")) + "/connect/logout",
            }
            if getattr(settings, "console_url", "")
            else None,
            # name@domain sign-in for any app (sessions.py, skills/belfry-app): DM the belfry's
            # key from the app's session key on these relays (NIP-17), or use the HTTP API
            "sessions": {
                **_belfry_key(settings),
                "relays": [_url(r) for r in settings.bunker_relays.split(",") if r.strip()],
                "api": (
                    (_url(getattr(settings, "console_url", "")) + "/api/v1")
                    if getattr(settings, "console_url", "")
                    else public + "/api"
                )
                + "/session",
                "skill": f"{pages.skills_base(settings)}/skills/app.md",
            }
            if _belfry_key(settings)
            else None,
        },
        "credential": {"vct": settings.vct, "issuer": settings.credential_issuer}
        if settings.issuer_url
        else None,
        "apps": [
            {"name": name, "url": url, "description": text}
            for name, url, text in pages.listed_apps(settings)
        ],
        "skills": {
            **{
                role: f"{pages.skills_base(settings)}/skills/{pages.skill_name(name)}.md"
                for role, name in SKILLS.items()
            },
            # an agent asking to join by itself (agentrequests.py): Markdown on belfry.<domain>
            **({"join_as_agent": f"{console}/agents.md"} if console else {}),
        },
        # how an agent asks to join (agentrequests.py): the instructions and the endpoint
        "agents_join": {"instructions": f"{console}/agents.md", "api": base + "/agent-requests"}
        if console
        else None,
    }
    return {k: v for k, v in doc.items() if v not in ("", None)}


def me(svc: Services, pubkey: str) -> dict[str, Any]:
    """Where the key stands: its passes (Keycast's key or one of the holder's own) and holder."""
    fields = [
        "id",
        "state",
        "tier",
        "date_start",
        "date_end",
        "partner_id",
        "payment_state",
        "cashu_amount",
    ]
    found: dict[int, dict[str, Any]] = {}
    # keycast_pubkey is set at activation; own_pubkey already when ordering with one's own key
    for field in ("keycast_pubkey", "own_pubkey"):
        for row in svc.odoo.search_read("belfry.pass", [[field, "=", pubkey]], fields):
            found[row["id"]] = row
    rows = sorted(found.values(), key=lambda r: r["id"], reverse=True)
    passes = [
        {
            "id": r["id"],
            "state": r["state"],
            "tier": r.get("tier") or None,
            "date_start": r.get("date_start") or None,
            "date_end": r.get("date_end") or None,
            "payment": r.get("payment_state") or None,
            # the village tokens minted onto the pass at activation (in a wallet once collected)
            "tokens": r.get("cashu_amount") or 0,
        }
        for r in rows
    ]
    active = next((r for r in rows if r["state"] == "active"), None)
    partner_id = m2o_id((active or (rows[0] if rows else {})).get("partner_id"))
    partner_fields = ["id", "email", "belfry_member_number", "belfry_authentik_user_id"]
    partner: dict[str, Any] = {}
    if partner_id:
        partner = svc.odoo.read_one("res.partner", partner_id, partner_fields) or {}
    else:
        # no pass yet: the contact whose address this key proved (/api/email-code)
        found_partners = svc.odoo.search_read(
            "res.partner", [["belfry_verified_pubkey", "=", pubkey]], partner_fields, limit=1
        )
        partner = found_partners[0] if found_partners else {}
    number = partner.get("belfry_member_number") or ""
    user_pk = partner.get("belfry_authentik_user_id")
    steward = bool(active) and stewards.is_steward(svc, partner.get("id") or partner_id, user_pk)
    return {
        "pubkey": pubkey,
        "npub": hex_to_npub(pubkey),
        "member": active is not None,
        "steward": steward,
        "nip05": member_nip05(svc, partner_id, number, pubkey) if active else None,
        # the address of the contact behind the passes or the one this key proved by e-mail
        "email": partner.get("email") or None,
        "passes": passes,
    }


def member_nip05(
    svc: Services, partner_id: int | None, number: str = "", pubkey: str = ""
) -> str | None:
    """The member's address: their username in the signer (``<username>@<domain>``), else the
    member number (the username the signer gives a new account)."""
    if partner_id:
        try:
            from . import community

            found = community.member_token(svc, int(partner_id))
            if found and (not pubkey or found[0] == pubkey):
                name = (svc.keycast.get_profile(found[1]) or {}).get("username")
                if name:
                    return f"{name}@{svc.settings.nip05_domain}"
        except Exception as exc:  # noqa: BLE001 — the signer not answering: the member number
            log.info("discovery: no username for partner %s: %s", partner_id, exc)
    return f"{number.lower()}@{svc.settings.nip05_domain}" if number else None


def allowed_origin(settings: Any, origin: str | None, svc: Services | None = None) -> str | None:
    """API_CORS_ORIGINS, the community's own domain (the apps the belfry installs live at
    https://<domain>/<name>/), plus the origin of every app an admin approved (apps.py)."""
    if not origin:
        return None
    allowed = [o.strip().rstrip("/") for o in settings.api_cors_origins.split(",") if o.strip()]
    domain = getattr(settings, "nip05_domain", "") or ""
    if "." in domain:
        from .appshome import OWN_HOST

        allowed.append(f"https://{domain}")
        allowed += [f"https://{name}.{domain}" for name in OWN_HOST]  # chat.<domain>
    if "*" in allowed:
        return "*"
    if origin.rstrip("/") in allowed:
        return origin
    if svc is not None:
        from . import apps

        try:
            for uri, a in apps.state(svc).items():
                u = httpx.URL(uri)
                if a["approved"] and origin.rstrip("/") == f"{u.scheme}://{u.netloc.decode()}":
                    return origin
        except Exception as exc:  # noqa: BLE001 — no relay: only the configured origins
            log.info("discovery: approved apps not readable: %s", exc)
    return None


# The website's previews (preview.<domain>, website.py) show anyone's draft site: untrusted
# content. They may call the sales API only (a draft shop page tries the checkout): those calls
# are signed per request (NIP-98) by a key made in the page, never by a cookie, and the answer
# never allows credentials. Paths as the app sees them: belfry.<domain>/api/v1/<name> is
# /api/<name> by then (console.map_host runs first).
PREVIEW_PATHS = re.compile(
    r"^/api/(?:products|codes/check|checkout|checkout/[^/]+|checkout/[^/]+/pay"
    r"|billing|offers|offers/[^/]+|events|events/[^/]+"
    # reading the public requests and an event's activity (webrequests.py); a comment is the
    # author's own, from the real site only: /requests/<id>/comments never matches
    r"|requests|requests/[^/]+|events/[^/]+/activity"
    # the website's own accounts (sitesessions.py): logging in with a code, the account's own
    # page, its profile, logging out. A preview's key is its own (another origin's storage): a
    # session made there is not the real site's. Still never a comment, an edit or a join
    r"|login/start|login/verify|site/me|site/profile|site/logout|site/notifications"
    # people's profile pages (villagers.py): the public list and one profile (read only)
    r"|villagers|villagers/[^/]+)$"
)


def preview_origin(settings: Any, origin: str | None, path: str) -> str | None:
    """https://preview.<domain> for the sales endpoints and for reading events (the list and
    one event, whose tickets a checkout page shows): PREVIEW_PATHS; else None."""
    domain = getattr(settings, "nip05_domain", "") or ""
    if not origin or "." not in domain or not PREVIEW_PATHS.match(path):
        return None
    # one segment per [^/]+: /offers/<id>/decide (an admin's) and /codes never match
    return origin if origin == f"https://preview.{domain}" else None


def _chat_only(settings: Any, origin: str, path: str) -> bool:
    """Writes the chat makes and the community's website never does (inviting to co-host,
    cohost.py): no CORS for the apex (published sites run there) nor the previews."""
    from . import cards
    from .cohost import CHAT_ONLY

    domain = getattr(settings, "nip05_domain", "") or ""
    # printed cards too (cards.py): starting a group from one hands out a session
    return bool(CHAT_ONLY.match(path) or cards.CHAT_ONLY.match(path)) and origin.rstrip("/") in (
        f"https://{domain}",
        f"https://preview.{domain}",
    )


def cors_headers(origin: str) -> dict[str, str]:
    return {
        "Access-Control-Allow-Origin": origin,
        "Access-Control-Allow-Methods": "GET, POST, PUT",
        "Access-Control-Allow-Headers": "Authorization, Content-Type, X-Thread-Key",
        # what a page's script may read of an answer: a replayed write (retries.py), and when
        # to ask again after a 503
        "Access-Control-Expose-Headers": "X-Belfry-Replayed, Retry-After",
        "Access-Control-Max-Age": "600",
        "Vary": "Origin",
    }


def chat_session(svc: Any, r: dict[str, Any], names: set[str] | None = None) -> bool:
    """Whether a signer session is one of the belfry's own chat clients (docs/sealed.md §6): the
    web chat on chat.<domain> or one of the phone apps. The signer keeps no client id: what
    tells is the name the belfry gave the connection when it made it (apps.chat_names; no other
    app's session is ever given one of them, apps.session_label) and, when the signer recorded
    where the session was opened from, that it is the chat's own address."""
    from . import apps
    from .appshome import app_url

    name, _ = device.split(r.get("application_name"))
    if name not in (apps.chat_names(svc) if names is None else names):
        return False
    # "" for a session made without an origin (the guests' and the buyers' chat sessions, and
    # every session of a signer that keeps none); else the chat's own address, or the phone
    # apps' (apps.origin_of)
    origin = str(r.get("redirect_origin") or "").rstrip("/")
    return origin in ("", app_url(svc.settings, "chat").rstrip("/"), *apps.NATIVE_APPS)


def _session_rows(svc: Any, rows: list[dict[str, Any]], keep: tuple[str, ...]) -> list[dict]:
    """The signer's sessions as /api/me/sessions gives them: the kept fields, ``device`` split
    off the name, and ``chat`` (the phone apps decode this list strictly: fields are only
    ever added)."""
    from . import apps

    names = apps.chat_names(svc) if rows else set()
    return [{**_session_row(r, keep), "chat": chat_session(svc, r, names)} for r in rows]


def _revoked_and_by(
    svc: Any, token: str, bunker: str, by: str | None
) -> tuple[str | None, str | None]:
    """(the client key of the session BUNKER, the name of the caller's own session BY), from
    the account's sessions before the revoke; either None when not known."""
    try:
        rows = list(svc.keycast.list_sessions(token))
    except Exception as exc:  # noqa: BLE001 — the revoke goes on
        log.info("sessions: not read before a revoke: %r", exc)
        return None, None
    client, name = "", ""
    for r in rows:
        key = str(r.get("client_pubkey") or "").lower()
        if r.get("bunker_pubkey") == bunker:
            client = key
        elif by and key == by and not name:
            name = str(r.get("application_name") or "")
    return (client if re.fullmatch(r"[0-9a-f]{64}", client) else None), (name or None)


def _session_row(r: dict[str, Any], keep: tuple[str, ...]) -> dict[str, Any]:
    row = {k: r.get(k) for k in keep}
    row["application_name"], row["device"] = device.split(r.get("application_name"))
    return row


def register(app: FastAPI) -> None:
    """Mount /.well-known/belfry.json, /api/me and the CORS of /api/* (create_app calls this)."""

    @app.middleware("http")
    async def api_cors(request: Request, call_next):
        path = request.url.path
        if path == WELL_KNOWN:
            origin: str | None = "*"
        elif path.startswith("/api/"):
            settings = request.app.state.services.settings
            origin = await run_in_threadpool(
                allowed_origin, settings, request.headers.get("origin"), request.app.state.services
            )
            origin = origin or preview_origin(settings, request.headers.get("origin"), path)
            if origin and _chat_only(settings, origin, path):
                origin = None
        else:
            return await call_next(request)
        if request.method == "OPTIONS" and request.headers.get("access-control-request-method"):
            if not origin:
                return Response(status_code=403)
            return Response(status_code=204, headers=cors_headers(origin))
        response = await call_next(request)
        if origin:
            had = [v.strip() for v in response.headers.get("vary", "").split(",") if v.strip()]
            response.headers.update(cors_headers(origin))
            if had:  # what the answer varies on already stays (villagers.py: Authorization)
                vary = list(dict.fromkeys(had + ["Origin"]))
                response.headers["Vary"] = ", ".join(vary)
        return response

    @app.get(WELL_KNOWN)
    async def well_known(request: Request) -> JSONResponse:
        services = request.app.state.services
        doc = document(services.settings)
        # the community's admins (keys): they administer every channel too (zooid patch 0003)
        try:
            from . import apps

            admins = sorted(await run_in_threadpool(apps.admin_pubkeys, services))
            if admins:
                doc["admins"] = admins
        except Exception as exc:  # noqa: BLE001 — the document must answer anyway
            log.warning("belfry.json: admins unknown: %s", exc)
        # the branding admins set (branding.py): logo, cover, colours
        try:
            from . import branding

            brand = {
                k: v
                for k, v in (await run_in_threadpool(branding.current, services)).items()
                if v and k != "name"
            }
            if brand:
                doc["branding"] = brand
        except Exception as exc:  # noqa: BLE001
            log.warning("belfry.json: branding unknown: %s", exc)
        # the charter (charter.py): whether it has agreements, so a phone that can't read the
        # group knows whether joining has that step; left out while the relay can't say
        try:
            from . import charter

            has = await run_in_threadpool(charter.known, services)
            if has is not None:
                doc["charter"] = has
        except Exception as exc:  # noqa: BLE001
            log.warning("belfry.json: charter unknown: %s", exc)
        # members' own agents (agents.py): agent key → its member's key
        owners = getattr(services.odoo, "agent_owners", None)
        if owners is not None:
            try:
                found = await run_in_threadpool(owners)
                if found:
                    doc["agents"] = found
            except Exception as exc:  # noqa: BLE001
                log.warning("belfry.json: agents unknown: %s", exc)
            # the names members gave their agents (agents.py); "agents" stays as it was
            try:
                from . import agents as agents_mod

                named = await run_in_threadpool(agents_mod.given_names, services)
                live = doc.get("agents") or {}
                named = {a: n for a, n in named.items() if a in live}
                if named:
                    doc["agent_names"] = named
            except Exception as exc:  # noqa: BLE001
                log.warning("belfry.json: agent names unknown: %s", exc)
        # admins and agents change at once when someone changes them: clients revalidate every
        # time (cheap: 304 when nothing changed) instead of keeping a copy for 5 minutes
        body = json.dumps(doc, sort_keys=True, separators=(",", ":")).encode()
        etag = '"' + hashlib.sha256(body).hexdigest()[:32] + '"'
        headers = {"Cache-Control": "no-cache", "ETag": etag}
        if etag in (request.headers.get("if-none-match") or ""):
            return Response(status_code=304, headers=headers)
        return Response(body, media_type="application/json", headers=headers)

    async def session_owner(
        request: Request, method: str, path: str, body: bytes
    ) -> tuple[int, str]:
        services: Services = request.app.state.services
        pubkey = authenticate(
            services,
            request.app.state.api_seen,
            request.headers.get("authorization"),
            method,
            path,
            body,
        )
        from . import community
        from .holder_invites import holder

        partner = (await run_in_threadpool(holder, services, pubkey))["partner_id"]
        found = await run_in_threadpool(community.member_token, services, partner)
        if found is None or found[0] != pubkey:
            raise ApiError(409, "own_key", "This key is your own: its sessions are not here.")
        return partner, found[1], pubkey

    @app.get(SESSIONS)
    async def api_sessions(request: Request) -> JSONResponse:
        """The signed-in member's sessions (NIP-46 connections in the signer), NIP-98."""
        services: Services = request.app.state.services
        partner, token, _ = await session_owner(request, "GET", SESSIONS, b"")
        rows = await run_in_threadpool(services.keycast.list_sessions, token)
        from . import appsignin

        # the sign-ins of apps that sign over HTTP only (no connection in the signer)
        rows = await run_in_threadpool(appsignin.with_grants, services, partner, rows)
        keep = (
            "application_name",
            "redirect_origin",
            "bunker_pubkey",
            "client_pubkey",
            "created_at",
            "last_activity",
            "activity_count",
        )
        shown = await run_in_threadpool(_session_rows, services, rows, keep)
        return JSONResponse(
            {"sessions": shown},
            headers={"Cache-Control": "no-store"},
        )

    @app.post(SESSIONS + "/revoke")
    async def api_sessions_revoke(request: Request) -> JSONResponse:
        services: Services = request.app.state.services
        body = await request.body()
        partner, token, account = await session_owner(request, "POST", SESSIONS + "/revoke", body)
        try:
            data = json.loads(body or b"{}")
        except ValueError:
            data = {}
        data = data if isinstance(data, dict) else {}
        bunker = str(data.get("bunker_pubkey", ""))
        if not re.fullmatch(r"[0-9a-f]{64}", bunker):
            raise ApiError(422, "invalid", "bunker_pubkey: 64 hex characters")
        # docs/encrypted.md §16.6: the caller's own device (its session's client key), so the
        # removed device can be told which device removed it
        by = data.get("by")
        if by is not None and not (isinstance(by, str) and re.fullmatch(r"[0-9a-f]{64}", by)):
            raise ApiError(422, "invalid", "by: the client key of one of your sessions, 64 hex")
        from . import devices

        client, by_name = await run_in_threadpool(_revoked_and_by, services, token, bunker, by)
        from . import appsignin

        # the app's sign-in first: it ends even when the signer does not answer; and its
        # store failing never stops the sign-out itself
        try:
            await run_in_threadpool(appsignin.session_revoked, services, partner, bunker)
        except Exception as exc:  # noqa: BLE001 — the signer's revoke below is what counts
            log.warning("sessions: the apps' sign-ins of a signed-out session not ended: %s", exc)
        await run_in_threadpool(services.keycast.revoke_session, token, bunker)
        try:
            await run_in_threadpool(devices.ended, services, token, client, by_name, account)
        except Exception as exc:  # noqa: BLE001 — the sign-out itself is done
            log.warning("sessions: the removed device not recorded: %r", exc)
        return JSONResponse({"state": "revoked"})

    @app.get(ME)
    async def api_me(request: Request) -> JSONResponse:
        services: Services = request.app.state.services
        pubkey = authenticate(
            services,
            request.app.state.api_seen,
            request.headers.get("authorization"),
            "GET",
            ME,
            b"",
        )
        data = await run_in_threadpool(me, services, pubkey)
        return JSONResponse(data, headers={"Cache-Control": "no-store"})


def _code(settings: Any) -> dict[str, str]:
    """The code this belfry runs (version.json, written by the host's belfry command)."""
    from .setup import read_json, setup_dir

    folder = setup_dir(settings)
    v = read_json(folder / "version.json") if folder else {}
    return {k: str(v[k]) for k in ("short", "commit", "branch", "date") if v.get(k)}
