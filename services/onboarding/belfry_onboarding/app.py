"""HTTP endpoints (see the contract table in docs/slice-1-onboarding.md)."""

from __future__ import annotations

import hmac
import json
import logging
import mimetypes
import os
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.exception_handlers import (
    http_exception_handler,
    request_validation_exception_handler,
)
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import (
    accounting,
    actions,
    admins,
    agentrequests,
    agents,
    apply,
    applyverified,
    apps,
    appshome,
    appsignin,
    avatar,
    blossom,
    branding,
    bridge,
    cards,
    cardsconsole,
    charter,
    checkin,
    claim,
    cohost,
    community,
    connect,
    console,
    core,
    dbcheck,
    devices,
    discovery,
    drops,
    email_code,
    eudi,
    eventchat,
    eventdetails,
    events,
    feedback,
    followers,
    gitview,
    groups_members,
    guests,
    holder_invites,
    homepage,
    invite,
    linkpreview,
    mail,
    mailalias,
    mailfaces,
    mailforward,
    meetingguests,
    membership,
    mentions,
    moderation,
    mypass,
    pages,
    passkeys,
    passlogin,
    places,
    plugins,
    programme,
    push,
    remoteapps,
    reports,
    roles,
    sales,
    salesconsole,
    salespay,
    salesstripe,
    sessions,
    setup,
    signerguard,
    signin,
    sitenotify,
    sitesessions,
    steward,
    stewards,
    theme,
    usernames,
    villagers,
    volunteer,
    vouches,
    wallet_tokens,
    webrequests,
    website,
    webthreads,
    welcome,
    whois,
)
from .clients.authentik import AuthentikClient
from .clients.issuer import IssuerClient
from .clients.keycast import KeycastClient
from .clients.mint import MintClient
from .clients.odoo import OdooClient, OdooError
from .clients.signer import SignerClient
from .clients.verifier import VerifierClient
from .core import Services
from .git_members import GitMembers
from .groups_members import GroupsMembers
from .register import Register
from .relay import RelayPublisher
from .relay_whitelist import RelayWhitelist
from .settings import Settings, uses_register
from .stripe_sig import StripeSignatureError, verify_signature

log = logging.getLogger(__name__)

ISSUER_STATE_REQUIRED = {
    "error": "invalid_request",
    "error_description": "issuer_state is required: scan the sign-in code on your claim page",
}


def configure_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )


def _load_json(path: str) -> Any:
    return json.loads(Path(path).read_text()) if path else None


def build_signer(settings: Settings) -> KeycastClient | SignerClient:
    """The client of the signer that holds the members' keys, by ``SIGNER``: Keycast (the
    default) or Belfry's own (``services/signer``). Both have the same interface; the rest of
    the service knows it as ``services.keycast``."""
    which = (settings.signer or "keycast").strip().lower()
    if which == "keycast":
        return KeycastClient(
            settings.keycast_url,
            settings.keycast_admin_token,
            settings.keycast_service_token,
            tenant_domain=settings.keycast_tenant_domain,
        )
    if which == "belfry":
        if len(settings.signer_token) < 16:
            raise ValueError("SIGNER=belfry needs SIGNER_TOKEN (the secret signer_token)")
        return SignerClient(
            settings.signer_url, settings.signer_token, domain=settings.nip05_domain
        )
    raise ValueError(f"SIGNER must be keycast or belfry, not {settings.signer!r}")


def build_services(settings: Settings) -> Services:
    made = _build_services(settings)
    # the own signer makes a new account only with the key the register has for the person
    signerguard.install(made)
    # every session made or ended updates the account's device list (devices.py)
    devices.install(made)
    return made


def _build_services(settings: Settings) -> Services:
    stewards.check_settings(settings)
    registry = eudi.load(settings.eudi_dir)
    return Services(
        issuer=IssuerClient(settings.issuer_url) if settings.issuer_url else None,
        verifier=(
            VerifierClient(
                settings.verifier_url,
                verifier_info=eudi.registration_info(registry.wrprc) if registry else None,
            )
            if settings.verifier_url
            else None
        ),
        eudi=registry,
        issuer_jwk=_load_json(settings.issuer_jwk_path) or {},
        issuer_x5c=_load_json(settings.issuer_x5c_path) or [],
        bridge_jwk=_load_json(settings.bridge_jwk_path) or {},
        mint=(
            MintClient(settings.mint_url, settings.mint_public_url, settings.mint_unit)
            if settings.mint_url
            else None
        ),
        odoo=(
            Register(settings.register_path, settings)
            if uses_register(settings)
            else OdooClient(
                settings.odoo_url, settings.odoo_db, settings.odoo_user, settings.odoo_api_key
            )
        ),
        # a belfry on its own signer has no Authentik: admins live in the register (stewards.py)
        authentik=(
            stewards.NoAuthentik()  # type: ignore[arg-type]
            if stewards.own_mode(settings)
            else AuthentikClient(settings.authentik_url, settings.authentik_token)
        ),
        keycast=build_signer(settings),
        settings=settings,
        relay=RelayPublisher(settings.relay_url) if settings.relay_url else None,
        whitelist=(
            RelayWhitelist(
                settings.relay_config_template,
                settings.relay_config_path,
                ",".join(
                    k
                    for k in (
                        settings.relay_extra_pubkeys,
                        programme.programme_pubkey(settings),
                        homepage.belfry_pubkey(settings),
                        settings.polls_pubkey,
                        groups_members.api_pubkey(settings.groups_api_nsec),
                    )
                    if k
                ),
                community=settings.community_name or "",
                # the belfry's key reads every private-kinds event (it sends their pushes)
                readers=homepage.belfry_pubkey(settings),
            )
            if settings.relay_config_path
            else None
        ),
        groups=_groups_members(settings),
        git=GitMembers(settings.git_members_path) if settings.git_members_path else None,
        accounting=accounting.from_settings(settings),
    )


def _groups_members(settings: Settings) -> GroupsMembers | None:
    try:
        key = groups_members.api_key(settings.groups_api_nsec)
    except groups_members.GroupsMembersError as exc:
        log.warning("%s; the groups relay's members are not synced", exc)
        return None
    if not settings.groups_api_url or key is None:
        return None
    return GroupsMembers(settings.groups_api_url, key)


def make_homepage(settings: Settings) -> homepage.Homepage | None:
    """The apex homepage (HOMEPAGE); a broken setting keeps the start page and says why."""
    try:
        config = homepage.parse_config(settings)
    except homepage.HomepageError as exc:
        log.error("homepage: %s; showing the start page", exc)
        return None
    if config.mode != "start":
        log.info("homepage: %s %s", config.mode, config.proxy_url or config.pubkey)
    return homepage.Homepage(settings, config)


def create_app(services: Services | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if services is None:
            settings = Settings()
            configure_logging(settings.log_level)
            app.state.services = build_services(settings)
        else:
            app.state.services = services
        claim.TEST_NOTICE = app.state.services.settings.test_run_notice
        theme.CURRENT = theme.load(app.state.services.settings)
        app.state.homepage = make_homepage(app.state.services.settings)
        app.state.gitview = gitview.make(app.state.services.settings)
        if services is None:
            # a belfry on its own signer whose signer does not hold its members' keys does
            # not start (signerguard.py: never a new key for somebody who has one)
            await run_in_threadpool(signerguard.check_start, app.state.services)
            # the SQLite files next to the register: checked, then the stores opened before any
            # background thread starts (dbcheck.py: a store opened later took a just-freed fd)
            await run_in_threadpool(dbcheck.check, app.state.services)
            await run_in_threadpool(dbcheck.open_early, app.state.services)
        # Bring the relay whitelist and the Authentik participants group up to date with Odoo
        # on every start (best effort).
        await run_in_threadpool(core.sync_relay_whitelist, app.state.services)
        await run_in_threadpool(core.sync_participants, app.state.services)
        app.state.sessions = sessions.Sessions(app.state.services)
        if services is None:
            # the first read of the events after a start is slow (relay connections, names,
            # the store): do it now, aside, so the first visitor doesn't wait for it
            def warm(svc: Services = app.state.services) -> None:
                try:  # once: edits by the former hosts keep counting (checkin.py)
                    checkin.migrate_event_hosts(svc)
                except Exception as exc:  # noqa: BLE001 — tried again at the next start
                    logging.getLogger(__name__).warning("events: hosts migration: %s", exc)
                try:  # once: guests who came by a members' card become members (cards.py)
                    cards.migrate_card_guests(svc)
                except Exception as exc:  # noqa: BLE001 — tried again at the next start
                    logging.getLogger(__name__).warning("cards: members migration: %s", exc)
                try:
                    n = len(events.listing(svc, int(time.time()) - 86400))
                    logging.getLogger(__name__).info("events: %d upcoming read at start", n)
                except Exception as exc:  # noqa: BLE001 — the first visitor reads them then
                    logging.getLogger(__name__).info("events: not read at start: %s", exc)

            threading.Thread(target=warm, name="warm-events", daemon=True).start()
        async with (
            sessions.running(app),  # name@domain sign-in by DM (sessions.py)
            followers.running(app),  # the announcements channel and its digests (followers.py)
            mentions.running(app),  # @mentions by e-mail, daily or weekly (mentions.py)
            mail.running(app),  # members' outgoing mail, gift-wrapped to the belfry (mail.py)
            push.running(app),  # push notifications to the phone apps (push.py)
            webthreads.running(app),  # members' replies mailed to web threads' authors
            website.running(app),  # a website proposal that passed goes live (website.py)
            actions.running(app),  # buttons on messages: the belfry answers belfry: presses
            agents.running(app),  # members' agents follow their member into channels (agents.py)
            remoteapps.running(app),  # the remote signer of members' other Nostr apps
            devices.running(app),  # device lists, kind 8570 (docs/encrypted.md §3)
            dbcheck.running(app),  # the SQLite files checked every hour (dbcheck.py)
        ):
            yield

    app = FastAPI(title="Belfry onboarding", version="0.2.0", lifespan=lifespan)
    app.state.bridge = bridge.BridgeStore()
    app.state.homepage = None
    app.state.gitview = None
    theme.register(app)  # /theme/*: the base theme and the community's own files (theme.py)
    sessions.register(app)  # /api/session: sign in to an app as name@domain (sessions.py)
    setup.register(app)  # belfry.<domain>/setup: settings over HTTPS (setup.py)
    connect.register(app)  # belfry.<domain>/connect: Sign in with <domain> for apps (connect.py)
    followers.register(app)  # <domain>/follow: the announcements by e-mail (followers.py)
    passlogin.register(app)  # pass.<domain>/me/login: e-mail + code (passlogin.py)
    drops.register(app)  # <domain>/drop/<token>: drop box links to a channel (drops.py)
    invite.register(app)  # /invite/<token>: joining with the belfry's own register (invite.py)
    events.register(app)  # <domain>/events/<link> and /api/events: Belfry events (events.py)
    sales.register(app)  # /api/products, /checkout, /codes, /offers: selling passes (sales.py)
    webrequests.register(app)  # /api/requests, /api/events/<link>/activity (webrequests.py)
    sales.register_pages(app)  # belfry.<domain>/sales/confirm/<token>, /sales/thanks
    salespay.register(app)  # belfry.<domain>/pay: bank transfers with an EPC QR (salespay.py)
    salesstripe.register(app)  # belfry.<domain>/hooks/stripe: card payments (salesstripe.py)
    salesconsole.register(app)  # belfry.<domain>/sales: the admins' settings (salesconsole.py)
    plugins.register(app)  # belfry.<domain>/plugins: Stripe, Odoo, e-mail (plugins.py)
    checkin.register(app)  # /api/group-roles, /api/events/<d>/attendees|checkin (checkin.py)
    moderation.register(app)  # /api/message-delete: stewards delete in a channel (moderation.py)
    cohost.register(app)  # /api/events/<d>/cohost-invites(/answer|/withdraw) (cohost.py)
    guests.register(app)  # /api/channel-invites: a channel's guests for 30 days (guests.py)
    cards.register(app)  # /api/cards: printed cards that start a group (cards.py)
    cardsconsole.register(app)  # belfry.<domain>/cards: making and printing them
    mentions.register(app)  # /mentions/<token>: daily, weekly or no mention e-mails (mentions.py)
    places.register(app)  # /api/places: cities for profiles, and ones members add (places.py)
    admins.register(app)  # /api/admins: admins give the admin role from the chat (admins.py)
    branding.register(app)  # /api/branding: logo, cover, colours (branding.py)
    agents.register(app)  # /api/agents: a member's own agents (agents.py)
    agentrequests.register(app)  # /api/agent-requests, belfry.<domain>/agents(.md): agents ask
    push.register(app)  # /api/push/devices, /api/notifications: the phone apps' push (push.py)
    roles.register(app)  # /api/roles, /api/member-roles: members' roles (roles.py)
    whois.register(app)  # /api/whois: member, agent or guest, per key (whois.py)
    passkeys.register(app)  # /api/passkeys: members' passkeys (passkeys.py)
    membership.register(app)  # /api/membership, /api/applications (membership.py)
    charter.register(app)  # /api/charter: the belfry's agreements, for guests (charter.py)
    vouches.register(app)  # /api/group-requests/check: groups accept by vouches (vouches.py)
    usernames.register(app)  # /api/username: a member changes their address (usernames.py)
    welcome.register(app)  # /api/welcome: a new member's name and username (welcome.py)
    website.register(app)  # /api/website/publish: an admin makes a shared preview the website
    mail.register(app)  # /internal/mail/*: mail for name@ and channel@<domain> (mail.py)
    mailforward.register(app)  # /api/mail-forward, /mail-forward/<token> (mailforward.py)
    mailalias.register(app)  # /api/mail-alias: a channel's address, by an admin (mailalias.py)
    mailfaces.register(app)  # /api/avatar/<hash>: e-mail correspondents' faces (mailfaces.py)
    linkpreview.register(app)  # /api/link-preview: outside links' previews (linkpreview.py)
    eventdetails.register(app)  # /api/event-details: an event's website read (eventdetails.py)
    apps.register(app)  # belfry.<domain>/apps: approved apps, as Nostr events (apps.py)
    gitview.register(app)  # /git: the community's code from ngit (gitview.py)
    steward.register(app)  # /steward: the steward pages (steward.py)
    mypass.register(app)  # /me and /check: the pass on the phone without a wallet (mypass.py)
    appsignin.register(app)  # apps.<domain>/api/oauth/*: Keycast's sign-in, without Keycast
    appshome.register(app)  # apps.<domain>/: the installed apps (appshome.py)
    community.register(app)  # /monitor, /changelog (community.py)
    console.register(app)  # belfry.<domain>: overview, status, members, website (console.py)
    pages.register(app)  # /privacy, /terms, /refunds, /rules, /help (pages.py, texts in content/)
    reports.register(app)  # /admin/reports, /admin/moderation/hidden (reports.py)
    avatar.register(app)  # /avatar/<pubkey>.png|.svg: default avatars (avatar.py)
    feedback.register(app)  # /feedback: participants' and testers' feedback (feedback.py)
    signin.register(app)  # /signin, /welcome: one-time sign-in links, the page after paying
    apply.register(app)  # /apply: applications to join (apply.py)
    applyverified.register(app)  # /api/apply/*, /api/login/*: the chat's own form and log-in
    villagers.register(app)  # /api/villagers: a profile page per person (villagers.py)
    sitesessions.register(app)  # /api/site/*: the website's own accounts (sitesessions.py)
    devices.register(app)  # /api/sessions/removed (docs/encrypted.md §16.6; devices.py)
    remoteapps.register(app)  # /api/remote-apps: sign in to other Nostr apps (remoteapps.py)
    eventchat.register(app)  # /api/events/<link>/chat, photos, links, participants
    sitenotify.register(app)  # /api/site/notifications, /notifications/<token> (sitenotify.py)
    volunteer.register(app)  # /shifts, /admin/shifts: volunteers' shifts (volunteer.py)
    wallet_tokens.register(app)  # /wallet/pass-tokens: the pass's tokens for the wallet
    holder_invites.register(app)  # /api/invites: invites by e-mail, signed with the holder's key
    discovery.register(app)  # /.well-known/belfry.json, /api/me, CORS of /api/* (discovery.py)
    email_code.register(app)  # /api/email-code: an app's own key proves an e-mail address
    meetingguests.register(app)  # /api/meeting-guests: people a meeting's host adds by name
    # The repo's brand/ folder (Open Source Village logos, Geist fonts, tokens.css) at /brand:
    # read by the pages here, authentik's brand blueprint, the issuer metadata and wallets.
    # BRAND_DIR in Compose (../brand mounted at /brand); a local checkout finds the folder itself.
    brand_dir = Path(os.environ.get("BRAND_DIR") or Path(__file__).resolve().parents[3] / "brand")
    # the setup page's browser library (nostr-tools), served from here: no third-party script
    app.mount(
        "/static", StaticFiles(directory=str(Path(__file__).parent / "static")), name="static"
    )
    if brand_dir.is_dir():
        mimetypes.add_type("font/woff2", ".woff2")  # python-slim knows no woff2
        app.mount("/brand", StaticFiles(directory=str(brand_dir)), name="brand")

    @app.middleware("http")
    async def brand_cors(request: Request, call_next):
        """Authentik (login.<domain>) and Odoo (shop.<domain>) load the fonts from here; font
        files are CORS-checked, so /brand answers every origin and may be cached for a day."""
        response = await call_next(request)
        if request.url.path.startswith("/brand/"):
            response.headers["Access-Control-Allow-Origin"] = "*"
            response.headers.setdefault("Cache-Control", "public, max-age=86400")
        return response

    def svc(request: Request) -> Services:
        return request.app.state.services

    def check_token(request: Request, token: str | None) -> None:
        expected = svc(request).settings.hook_token
        if not token or not expected or not hmac.compare_digest(token, expected):
            raise HTTPException(status_code=401, detail="invalid token")

    async def read_record_id(request: Request) -> int | None:
        try:
            payload = await request.json()
        except (json.JSONDecodeError, ValueError):
            log.error("odoo hook: body is not JSON")
            return None
        if not isinstance(payload, dict):
            return None
        rec_id = payload.get("_id", payload.get("id"))
        try:
            return int(rec_id)
        except (TypeError, ValueError):
            log.error("odoo hook: payload has no usable _id: %r", payload)
            return None

    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    async def home(request: Request) -> Response:
        """The start page. With SITE_URL it lives there (the apex): other hosts forward. With a
        homepage (HOMEPAGE, homepage.py) the apex shows it and the start page stays here."""
        settings = svc(request).settings
        site = httpx.URL(settings.site_url) if settings.site_url else None
        on_apex = (
            site is not None and request.headers.get("host", "").lower() == site.netloc.decode()
        )
        hp = app.state.homepage
        if hp is not None and hp.enabled:
            if on_apex:
                return await hp.serve(request)
            return HTMLResponse(claim.home_page(settings))
        if site is not None and not on_apex:
            return RedirectResponse(str(site), status_code=302)
        return HTMLResponse(claim.home_page(settings))

    @app.middleware("http")
    async def request_memo(request: Request, call_next):
        """Answers kept for one request only (signerguard.own_key_person_once)."""
        from . import signerguard

        token = signerguard.begin_request()
        try:
            return await call_next(request)
        finally:
            signerguard.end_request(token)

    @app.middleware("http")
    async def preview_host(request: Request, call_next):
        """preview.<domain>: a proposed version of the website (website.py)."""
        settings = svc(request).settings
        if request.headers.get("host", "").lower() == f"preview.{settings.nip05_domain}":
            return await website.preview(request, svc(request))
        return await call_next(request)

    @app.middleware("http")
    async def console_host(request: Request, call_next):
        """belfry.<domain> answers under /console (console.py)."""
        moved = console.map_host(request)
        return moved if moved is not None else await call_next(request)

    @app.middleware("http")
    async def apex_homepage(request: Request, call_next):
        """With a homepage, the apex answers Belfry's discovery files (/.well-known/*) itself,
        sends its other onboarding pages to PUBLIC_URL (pass.<domain>) and gives every other path
        to the homepage."""
        hp = getattr(request.app.state, "homepage", None)
        settings = svc(request).settings
        if hp is None or not hp.enabled or not settings.site_url:
            return await call_next(request)
        if request.headers.get("host", "").lower() != httpx.URL(settings.site_url).netloc.decode():
            return await call_next(request)
        path = request.url.path
        if path == "/" or path.startswith(("/.well-known/", "/theme/", "/follow", "/events")):
            return await call_next(request)
        if (path == "/git" or path.startswith("/git/")) and request.app.state.gitview is not None:
            return await call_next(request)  # the website's /git is the community's code
        from starlette.routing import Match

        matched = any(
            route.matches(request.scope)[0] != Match.NONE
            for route in request.app.router.routes
            if getattr(route, "path", "/") != "/"
        )
        if not matched:
            return await hp.serve(request)
        if request.method in ("GET", "HEAD"):
            target = settings.public_url.rstrip("/") + path
            if request.url.query:
                target += "?" + request.url.query
            return RedirectResponse(target, status_code=302)
        return await call_next(request)

    # a channel's public page (<domain>/<slug>, webthreads.py): before the homepage takes the path
    webthreads.install(app)

    def wants_html(request: Request) -> bool:
        return "text/html" in request.headers.get("accept", "")

    def is_page(request: Request) -> bool:
        """A browser opening a page; POSTs (hooks, the API) keep their JSON errors."""
        return request.method in ("GET", "HEAD") and wants_html(request)

    @app.exception_handler(StarletteHTTPException)
    async def html_errors(request: Request, exc: StarletteHTTPException):
        """Browsers get a page for unknown addresses (as 404) and for errors of the pages they
        open; API clients keep FastAPI's JSON errors."""
        status = exc.status_code
        if (status in (404, 405) and wants_html(request)) or (status >= 400 and is_page(request)):
            status = 404 if status == 405 else status
            return HTMLResponse(claim.error_page(status), status_code=status, headers=exc.headers)
        return await http_exception_handler(request, exc)

    @app.exception_handler(RequestValidationError)
    async def html_validation_error(request: Request, exc: RequestValidationError):
        """A link with missing or malformed parameters (a cut-off callback URL, say)."""
        if is_page(request):
            return HTMLResponse(claim.error_page(400), status_code=400)
        return await request_validation_exception_handler(request, exc)

    async def relay_busy(request: Request, exc: Exception):
        """A relay did not answer in time. Handled here (not by the catch-all below, which runs
        outside every middleware) so that an API answer keeps its CORS headers: a browser on
        the website then sees "try again", not a blocked request."""
        log.warning("relay not answering for %s: %r", request.url.path, exc)
        if is_page(request):
            return HTMLResponse(claim.error_page(500), status_code=503)
        return JSONResponse(
            {"error": "unavailable", "message": "Try again in a moment."},
            status_code=503,
            headers={"Retry-After": "2", "Cache-Control": "no-store"},
        )

    from .relay import RelayError

    app.add_exception_handler(TimeoutError, relay_busy)
    app.add_exception_handler(RelayError, relay_busy)

    @app.exception_handler(Exception)
    async def html_server_error(request: Request, exc: Exception):
        """Unhandled errors (Starlette re-raises them afterwards, so the traceback is still logged):
        browsers get the page, others FastAPI's JSON 500."""
        if is_page(request):
            return HTMLResponse(claim.error_page(500), status_code=500)
        return JSONResponse({"detail": "Internal Server Error"}, status_code=500)

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/hooks/odoo/invoice-paid")
    async def invoice_paid(
        request: Request, token: str | None = Query(default=None)
    ) -> dict[str, Any]:
        check_token(request, token)
        invoice_id = await read_record_id(request)
        if invoice_id is None:
            return {"result": "ignored", "error": "missing _id"}
        try:
            result = await run_in_threadpool(core.activate_pass, svc(request), invoice_id)
        except Exception as exc:  # Odoo does not retry: log, answer 200, reconcile picks it up
            log.exception("invoice-paid hook failed for invoice %s", invoice_id)
            return {"result": "error", "invoice_id": invoice_id, "error": str(exc)}
        if result in ("activated", "already_active"):
            await run_in_threadpool(
                accounting.after, svc(request), "payment", accounting.book_invoice_id, invoice_id
            )
        return {"result": result, "invoice_id": invoice_id}

    @app.post("/hooks/keycast/key-changed")
    async def keycast_key_changed(
        request: Request, token: str | None = Query(default=None)
    ) -> dict[str, Any]:
        """Keycast patch 0012: a participant took custody of their key or moved to their own."""
        check_token(request, token)
        body = await request.json()
        try:
            result = await run_in_threadpool(
                core.key_changed,
                svc(request),
                str(body.get("vine_id") or ""),
                str(body.get("old_pubkey") or ""),
                str(body.get("new_pubkey") or ""),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"result": result}

    @app.post("/hooks/odoo/refund")
    async def refund(request: Request, token: str | None = Query(default=None)) -> dict[str, Any]:
        check_token(request, token)
        transaction_id = await read_record_id(request)
        if transaction_id is None:
            return {"result": "ignored", "error": "missing _id"}
        try:
            result = await run_in_threadpool(core.revoke_for_refund, svc(request), transaction_id)
        except Exception as exc:
            log.exception("refund hook failed for transaction %s", transaction_id)
            return {"result": "error", "transaction_id": transaction_id, "error": str(exc)}
        await run_in_threadpool(
            accounting.after, svc(request), "refund", accounting.refund_transaction, transaction_id
        )
        return {"result": result, "transaction_id": transaction_id}

    @app.post("/hooks/odoo/chargeback")
    async def chargeback(
        request: Request, token: str | None = Query(default=None)
    ) -> dict[str, Any]:
        """Odoo's automation "chargeback": a provider (Mollie) opened or reversed a chargeback."""
        check_token(request, token)
        transaction_id = await read_record_id(request)
        if transaction_id is None:
            return {"result": "ignored", "error": "missing _id"}
        try:
            result = await run_in_threadpool(core.handle_chargeback, svc(request), transaction_id)
        except Exception as exc:  # reconcile revokes open chargebacks it finds
            log.exception("chargeback hook failed for transaction %s", transaction_id)
            return {"result": "error", "transaction_id": transaction_id, "error": str(exc)}
        return {"result": result, "transaction_id": transaction_id}

    @app.post("/admin/reconcile")
    async def admin_reconcile(
        request: Request, token: str | None = Query(default=None)
    ) -> dict[str, Any]:
        check_token(request, token)
        return await run_in_threadpool(core.reconcile, svc(request))

    @app.post("/admin/sync-relay")
    async def admin_sync_relay(
        request: Request, token: str | None = Query(default=None)
    ) -> dict[str, Any]:
        check_token(request, token)
        if svc(request).whitelist is None:
            return {"result": "disabled"}
        result = await run_in_threadpool(core.sync_relay_whitelist, svc(request), [], True)
        return {"result": "synced", **result}

    @app.post("/admin/passes/{pass_id}/login-link")
    async def admin_login_link(
        pass_id: int, request: Request, token: str | None = Query(default=None)
    ) -> dict[str, Any]:
        """A new one-time sign-in link for an active pass (Odoo's "Send new login link" button).
        Odoo mails it when the pass is written. Errors from Authentik or Odoo are 500."""
        check_token(request, token)
        result = await run_in_threadpool(core.send_login_link, svc(request), pass_id)
        return {"result": result, "pass_id": pass_id}

    @app.post("/admin/passes/{pass_id}/revoke")
    async def admin_revoke(
        pass_id: int, request: Request, token: str | None = Query(default=None)
    ) -> dict[str, Any]:
        """Steward decision (Odoo's "Revoke pass" button): relay, signer, Authentik group and
        the status list bit (served live from Odoo's state) all follow."""
        check_token(request, token)
        result = await run_in_threadpool(core.revoke_pass, svc(request), pass_id, "steward")
        return {"result": result, "pass_id": pass_id}

    def require_pass_info_token(request: Request) -> None:
        """Read-only pass endpoints for the community apps take PASS_INFO_TOKEN as bearer token
        (server to server), not the hook token."""
        expected = svc(request).settings.pass_info_token
        if not expected:
            raise HTTPException(status_code=503, detail="pass info not configured")
        given = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
        if not given or not hmac.compare_digest(given, expected):
            raise HTTPException(status_code=401, detail="invalid token")

    @app.get("/admin/partners/{partner_id}/pass")
    async def admin_partner_pass(partner_id: int, request: Request) -> dict[str, Any]:
        """The partner's pass for the community apps (Keycast's "Your pass" card)."""
        require_pass_info_token(request)
        info = await run_in_threadpool(claim.pass_info, svc(request), partner_id)
        if info is None:
            raise HTTPException(status_code=404, detail="no pass")
        return info

    @app.get("/admin/active-passes")
    async def admin_active_passes(request: Request) -> dict[str, Any]:
        """Every active pass with its Nostr key, for the vote service: one anonymous vote per
        active pass, keyed on the pass id (stable when the participant changes keys)."""
        require_pass_info_token(request)
        return {"passes": await run_in_threadpool(core.active_passes, svc(request))}

    # -- Phase 3: claim page, status list, type metadata, door ------------------------------------

    def claim_error(exc: claim.ClaimError) -> HTMLResponse:
        body = (
            f'<div class="card"><h1>Pass not available</h1><p class="bad">{exc.message}</p></div>'
        )
        return HTMLResponse(claim.page("Pass not available", body), status_code=exc.status)

    @app.get("/claim/{token}", response_class=HTMLResponse)
    async def claim_page(token: str, request: Request, signin: bool = False):
        """The participant's claim page: a fresh credential offer as QR code and link;
        ``?signin=1`` for the authorization-code variant (wallets that sign in, DIDroom)."""
        services = svc(request)
        try:
            pass_row, partner = await run_in_threadpool(claim.pass_for_claim, services, token)
            offer = await run_in_threadpool(
                claim.create_claim_offer, services, pass_row, partner, signin
            )
        except claim.ClaimError as exc:
            return claim_error(exc)
        return HTMLResponse(claim.claim_page(services, pass_row, partner, offer))

    @app.get("/tokens/{token}", response_class=HTMLResponse)
    async def tokens_page(token: str, request: Request):
        """The pass's village tokens (claim token as the secret, like the claim page)."""
        try:
            pass_row, _ = await run_in_threadpool(claim.pass_for_claim, svc(request), token)
            body = await run_in_threadpool(claim.tokens_page, svc(request), pass_row)
        except claim.ClaimError as exc:
            return claim_error(exc)
        return HTMLResponse(
            body, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
        )

    @app.get("/claim/{token}/offer")
    async def claim_offer(token: str, request: Request, signin: bool = False) -> JSONResponse:
        """The same offer as JSON (for wallets and the smoke test)."""
        services = svc(request)
        try:
            pass_row, partner = await run_in_threadpool(claim.pass_for_claim, services, token)
            offer = await run_in_threadpool(
                claim.create_claim_offer, services, pass_row, partner, signin
            )
        except claim.ClaimError as exc:
            return JSONResponse({"error": exc.message}, status_code=exc.status)
        return JSONResponse(
            {
                "credential_offer": offer["credentialOffer"],
                "offer_id": offer.get("offerId"),
                "expires_at": offer.get("expiresAt"),
                "pass_id": offer["pass_id"],
                "tier": offer["tier"],
                "date_start": offer["date_start"],
                "date_end": offer["date_end"],
            }
        )

    @app.get("/status/1")
    async def status_list(request: Request) -> Response:
        """Token Status List of every pass certificate (bit = pass id): 0 only for active
        passes, 1 for every other index (revoked, expired, unknown). Derived from Odoo on every
        request, cacheable for a few minutes."""
        services = svc(request)
        try:
            token = await run_in_threadpool(claim.status_list_jwt, services)
        except claim.ClaimError as exc:
            return JSONResponse({"error": exc.message}, status_code=exc.status)
        return Response(
            token,
            media_type="application/statuslist+jwt",
            headers={"Cache-Control": f"max-age={services.settings.status_list_ttl}"},
        )

    @app.get("/issuer-metadata")
    async def issuer_metadata(request: Request) -> Response:
        """Issuer2's credential issuer metadata plus authorization_servers and, with the EUDI
        registrar's certificates, issuer_info. The proxy serves this for both metadata paths on
        issuer.<domain> (infra/proxy/Caddyfile). A client that accepts application/jwt (the
        EUDI reference wallet requires it) gets the metadata signed: with the registrar's
        access certificate when there is one, else with Belfry's issuer key (eudi.py)."""
        services = svc(request)
        issuer = services.issuer
        if issuer is None:
            raise HTTPException(status_code=404, detail="no issuer configured")
        try:
            doc = await run_in_threadpool(issuer.credential_issuer_metadata)
        except httpx.HTTPError as exc:
            log.warning("issuer metadata: %s", exc)
            raise HTTPException(status_code=502, detail="issuer unavailable") from exc
        doc = eudi.with_issuer_info(doc, services.eudi)
        headers = {"Vary": "Accept"}
        if eudi.wants_jwt(request.headers.get("accept")):
            if services.eudi:
                jwk, x5c = services.eudi.jwk, services.eudi.x5c
            else:
                jwk, x5c = services.issuer_jwk, services.issuer_x5c
            if jwk and x5c:
                token = eudi.sign_metadata(doc, jwk, x5c)
                return Response(token, media_type="application/jwt", headers=headers)
        return JSONResponse(doc, headers=headers)

    @app.post("/issuer-shim/token")
    async def issuer_token(request: Request) -> Response:
        """Issuer2's token endpoint with c_nonce added (draft-13 wallets, clients/issuer.py)."""
        issuer = svc(request).issuer
        if issuer is None:
            raise HTTPException(status_code=404, detail="no issuer configured")
        form = {k: str(v) for k, v in (await request.form()).items()}
        r = await run_in_threadpool(issuer.token, form)
        return Response(r.content, status_code=r.status_code, media_type="application/json")

    @app.post("/issuer-shim/ak-token")
    async def issuer_ak_token(request: Request) -> Response:
        """Relay of Issuer2's token call to Authentik (its external login): Issuer2 sends
        "Upgrade: h2c" over plain HTTP, which makes Authentik lose the form body. Internal only
        (the proxy does not route /issuer-shim/* on pass.<domain>)."""
        body = await request.body()
        headers = {
            k: v
            for k, v in request.headers.items()
            if k.lower() in ("content-type", "authorization", "accept")
        }
        url = svc(request).settings.authentik_url.rstrip("/") + "/application/o/token/"
        async with httpx.AsyncClient(timeout=30) as client:
            r = await client.post(url, content=body, headers=headers)
        return Response(
            r.content,
            status_code=r.status_code,
            media_type=r.headers.get("content-type", "application/json"),
        )

    @app.post("/issuer-shim/par")
    async def issuer_par(request: Request) -> Response:
        """Issuer2's pushed authorization endpoint, only for requests with issuer_state: without
        it Issuer2 starts a session from the profile, whose data are placeholders. Every
        legitimate authorization-code flow starts from a claim page offer, which carries it."""
        issuer = svc(request).issuer
        if issuer is None:
            raise HTTPException(status_code=404, detail="no issuer configured")
        form = {k: str(v) for k, v in (await request.form()).items()}
        if not form.get("issuer_state"):
            return JSONResponse(ISSUER_STATE_REQUIRED, status_code=400)
        r = await run_in_threadpool(issuer.par, form)
        return Response(r.content, status_code=r.status_code, media_type="application/json")

    @app.get("/issuer-shim/authorize")
    async def issuer_authorize(request: Request) -> Response:
        """Issuer2's authorize endpoint, gated like PAR: a request_uri (from a gated PAR) or an
        issuer_state is required. Issuer2 answers with redirects, passed on as they are."""
        issuer = svc(request).issuer
        if issuer is None:
            raise HTTPException(status_code=404, detail="no issuer configured")
        query = request.url.query
        params = request.query_params
        if not params.get("issuer_state") and not params.get("request_uri"):
            return JSONResponse(ISSUER_STATE_REQUIRED, status_code=400)
        r = await run_in_threadpool(issuer.authorize, query)
        headers = {k: v for k, v in r.headers.items() if k.lower() in ("location", "content-type")}
        return Response(r.content, status_code=r.status_code, headers=headers)

    @app.post("/issuer-shim/credential")
    async def issuer_credential(request: Request) -> Response:
        """Issuer2's credential endpoint, draft-13 requests translated (clients/issuer.py)."""
        issuer = svc(request).issuer
        if issuer is None:
            raise HTTPException(status_code=404, detail="no issuer configured")
        try:
            body = await request.json()
        except (json.JSONDecodeError, ValueError):
            body = None
        if not isinstance(body, dict):
            return JSONResponse({"error": "invalid_credential_request"}, status_code=400)
        auth = request.headers.get("authorization", "")
        r = await run_in_threadpool(issuer.credential, body, auth)
        return Response(r.content, status_code=r.status_code, media_type="application/json")

    @app.get("/vct/village-pass/v1")
    # walt.id's wallet looks the type up at <authority>/.well-known/vct<path of the vct>
    # (an earlier SD-JWT VC draft), not at the vct URL itself.
    @app.get("/.well-known/vct/vct/village-pass/v1")
    async def vct(request: Request) -> JSONResponse:
        return JSONResponse(claim.type_metadata(svc(request)))

    @app.get("/door", response_class=HTMLResponse)
    async def door(request: Request):
        try:
            session = await run_in_threadpool(claim.door_session, svc(request))
        except claim.ClaimError as exc:
            return claim_error(exc)
        return HTMLResponse(claim.door_page(session))

    @app.post("/door/sessions")
    async def door_create(request: Request) -> JSONResponse:
        try:
            return JSONResponse(await run_in_threadpool(claim.door_session, svc(request)))
        except claim.ClaimError as exc:
            return JSONResponse({"error": exc.message}, status_code=exc.status)

    @app.get("/door/sessions/{session_id}")
    async def door_poll(session_id: str, request: Request) -> JSONResponse:
        try:
            return JSONResponse(
                await run_in_threadpool(claim.door_result, svc(request), session_id)
            )
        except claim.ClaimError as exc:
            return JSONResponse({"error": exc.message}, status_code=exc.status)

    # -- Phase 3: OpenID4VP-to-OIDC bridge for Authentik ------------------------------------------

    def store(request: Request) -> bridge.BridgeStore:
        return request.app.state.bridge

    def bridge_json_error(exc: bridge.BridgeError) -> JSONResponse:
        return JSONResponse(
            {"error": exc.error, "error_description": exc.description}, status_code=exc.status
        )

    @app.get("/bridge/.well-known/openid-configuration")
    async def bridge_discovery(request: Request) -> JSONResponse:
        return JSONResponse(bridge.discovery(svc(request).settings.public_url))

    @app.get("/bridge/jwks")
    async def bridge_jwks(request: Request) -> JSONResponse:
        key = svc(request).bridge_jwk
        return JSONResponse({"keys": [bridge.public_jwk(key)] if key else []})

    @app.get("/bridge/authorize", response_class=HTMLResponse)
    async def bridge_authorize(request: Request):
        params = dict(request.query_params)
        try:
            auth = await run_in_threadpool(
                bridge.start_authorization, svc(request), store(request), params
            )
        except bridge.BridgeError as exc:
            if exc.error in ("invalid_client", "invalid_request") or not params.get("redirect_uri"):
                return HTMLResponse(bridge.error_page(exc), status_code=exc.status)
            sep = "&" if "?" in params["redirect_uri"] else "?"
            return RedirectResponse(
                f"{params['redirect_uri']}{sep}error={exc.error}"
                + (f"&state={params['state']}" if params.get("state") else ""),
                status_code=302,
            )
        return HTMLResponse(bridge.authorize_page(auth))

    @app.get("/bridge/poll/{sid}")
    async def bridge_poll(sid: str, request: Request) -> JSONResponse:
        try:
            return JSONResponse(
                await run_in_threadpool(bridge.poll, svc(request), store(request), sid)
            )
        except bridge.BridgeError as exc:
            return bridge_json_error(exc)

    @app.post("/bridge/token")
    async def bridge_token(request: Request) -> JSONResponse:
        form = {k: str(v) for k, v in (await request.form()).items()}
        try:
            tokens = await run_in_threadpool(
                bridge.exchange_code,
                svc(request),
                store(request),
                form,
                request.headers.get("authorization"),
            )
        except bridge.BridgeError as exc:
            return bridge_json_error(exc)
        return JSONResponse(tokens, headers={"Cache-Control": "no-store"})

    @app.get("/bridge/userinfo")
    async def bridge_userinfo(request: Request) -> JSONResponse:
        try:
            return JSONResponse(
                bridge.userinfo(store(request), request.headers.get("authorization"))
            )
        except bridge.BridgeError as exc:
            return bridge_json_error(exc)

    @app.api_route("/blossom/auth", methods=["GET", "HEAD", "PUT", "DELETE"])
    async def blossom_auth(request: Request) -> Response:
        """Forward-auth target of the Blossom gate: 200 when the Authorization: Nostr event is a
        valid BUD-11 token for the original method and its pubkey holds an active pass."""
        method = request.headers.get("x-forwarded-method", request.method)
        length = request.headers.get("x-upload-length", "").strip()
        try:
            pubkey = await run_in_threadpool(
                blossom.authorize,
                svc(request),
                request.headers.get("authorization"),
                method,
                int(length) if length.isdigit() else None,
            )
        except blossom.BlossomAuthError as exc:
            # the gate hands this answer to the browser as it is: readable from any origin,
            # like blossom-server's own (BUD-01: the reason in X-Reason)
            return JSONResponse(
                {"error": exc.reason, "code": exc.code},
                status_code=exc.status,
                headers={
                    "X-Reason": exc.reason,
                    "X-Belfry-Code": exc.code,
                    "Access-Control-Allow-Origin": "*",
                    "Access-Control-Expose-Headers": "X-Reason, X-Belfry-Code",
                },
            )
        return Response(status_code=200, headers={"X-Belfry-Pubkey": pubkey})

    @app.post("/hooks/stripe")
    async def stripe_hook(request: Request) -> dict[str, Any]:
        services = svc(request)
        body = await request.body()
        try:
            verify_signature(
                body,
                request.headers.get("stripe-signature"),
                services.settings.stripe_webhook_secret,
            )
        except StripeSignatureError as exc:
            log.warning("stripe hook: %s", exc)
            raise HTTPException(status_code=400, detail=f"invalid signature: {exc}") from exc
        try:
            event = json.loads(body)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="body is not JSON") from exc
        event_id = event.get("id")
        if not isinstance(event, dict) or not event_id:
            raise HTTPException(status_code=400, detail="not a Stripe event")
        return await run_in_threadpool(handle_stripe_event, services, event)

    return app


def handle_stripe_event(services: Services, event: dict[str, Any]) -> dict[str, Any]:
    """Record the event in belfry.stripe.event, then act. Replays answer ``duplicate``."""
    odoo = services.odoo
    event_id = event["id"]
    event_type = event.get("type", "")
    existing = odoo.search_read(
        "belfry.stripe.event", [["event_id", "=", event_id]], ["id", "result"], limit=1
    )
    if existing and not str(existing[0].get("result") or "").startswith("error"):
        return {"result": "duplicate", "event_id": event_id, "previous": existing[0].get("result")}
    if existing:  # a previous delivery failed while handling: Stripe retried, process it again
        record_id = existing[0]["id"]
        odoo.write("belfry.stripe.event", [record_id], {"result": "received"})
    else:
        try:
            record_id = odoo.create(
                "belfry.stripe.event",
                {
                    "event_id": event_id,
                    "type": event_type,
                    "received_at": core.now_utc_str(),
                    "result": "received",
                },
            )
        except OdooError as exc:
            if exc.is_constraint_violation:  # concurrent delivery lost the race
                return {"result": "duplicate", "event_id": event_id}
            raise

    obj = (event.get("data") or {}).get("object") or {}
    pass_id: int | None = None
    try:
        if event_type == "charge.dispute.created":
            result, pass_id = core.handle_dispute_created(services, obj)
        elif event_type == "charge.dispute.closed":
            result, pass_id = core.handle_dispute_closed(services, obj)
        else:
            result = "ignored"
    except Exception as exc:
        log.exception("stripe hook: handling %s %s failed", event_type, event_id)
        result = f"error: {exc}"[:200]
        odoo.write("belfry.stripe.event", [record_id], {"result": result})
        raise HTTPException(status_code=500, detail="event handling failed") from exc

    vals: dict[str, Any] = {"result": result}
    if pass_id is not None:
        vals["pass_id"] = pass_id
    odoo.write("belfry.stripe.event", [record_id], vals)
    return {"result": result, "event_id": event_id, "pass_id": pass_id}


app = create_app()
