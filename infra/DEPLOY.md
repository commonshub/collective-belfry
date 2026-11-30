# Deploying Belfry

Belfry runs on one VM with Docker Compose. The public deployment is the local stack
(`README.md`) plus `docker-compose.prod.yml`, which puts a Caddy reverse proxy with automatic TLS
in front of everything and publishes no other port.

## One command (install.sh)

On a fresh Ubuntu 24.04/26.04 or Debian 12/13 VM (amd64, 8 GB RAM, a 40 GB disk with 30 GB free), with A records
for `<domain>` and `*.<domain>` pointing at it:

```bash
curl -fsSL https://belfry.sh/install.sh | sudo bash
```

It asks for the domain, an e-mail (Let's Encrypt notices, the first steward), the community's
name, a Resend API key for the mails, optionally Stripe keys, another organisation's Odoo for
the accounting, and the stewards' age recipients for the custody seed. It checks the server and
the DNS before changing anything. Then it installs Docker, nginx and ufw (SSH, 80 and 443 in),
creates the user `belfry`, clones this repository into `/opt/belfry`, runs `gen-secrets.sh` and
`prod-env.sh`, writes the settings and secrets, starts the stack with bootstrap and the apps,
and makes the e-mail a steward. `--dry-run` only checks; `--help` lists the options.

For an agent, or any run without questions, the settings go into a file (secrets never go on
the command line):

```bash
install -m 600 /dev/null /root/belfry.env && cat > /root/belfry.env <<'EOF'
BELFRY_DOMAIN=belfry.example.org
BELFRY_EMAIL=ops@example.org
BELFRY_NAME="Example Commons"
BELFRY_RESEND_API_KEY=re_…
BELFRY_MAIL_FROM=belfry@example.org
BELFRY_STRIPE_PUBLISHABLE_KEY=pk_test_…
BELFRY_STRIPE_SECRET_KEY=sk_test_…
EOF
curl -fsSL https://belfry.sh/install.sh | bash -s -- --config /root/belfry.env --yes
```

Every setting is listed at the top of `install.sh` and in `belfry help`. Later changes use the
same names: `belfry config <file>` writes them and applies them (bootstrap again).

**nginx in front of Caddy.** With install.sh, nginx owns ports 80 and 443 on the host, so other
sites can live on the same server. It does not decrypt Belfry's traffic: it routes by name
(SNI, `ssl_preread`) and passes the connection to Belfry's Caddy on `127.0.0.1:8443` with a PROXY
protocol header (`nginx/belfry-stream.conf`). Caddy keeps its certificates and every rule in
`proxy/Caddyfile`, and still sees each visitor's own address for `ADMIN_NETS` and the rate
limits. Port 80 sends Let's Encrypt's challenges to Caddy on `127.0.0.1:8080` and everything else
to HTTPS (`nginx/belfry-http.conf`). The Compose overlay `docker-compose.nginx.yml` moves the
proxy's ports to the loopback, which also keeps Docker from opening ports past ufw. Without
install.sh nothing changes: Caddy binds 80 and 443 itself, as below.

**The custody seed.** With `--custody-recipient age1…` (one per steward, YubiKey recipients
work) the installer creates the seed, writes it encrypted to those recipients as
`infra/secrets/custody-seed.age` (copy it to every steward and the backups) and unlocks it in
memory; after a reboot a steward unlocks it (`custody-seed.sh unlock belfry@<host> …`). Without
recipients the seed stays on the server's disk, as in local development, and `belfry status` says
so; move it under the YubiKeys before real members join ("Custody seed" below).

**Prebuilt images.** GitHub Actions builds the parts that are the same for every community (the
signer, the git server, the proxy, the groups relay and the onboarding service; `.github/workflows/images.yml`)
and publishes them as `ghcr.io/open-belfry/belfry-<name>:tree-<hash>`, where the hash is the git
tree hash of the image's build context. `belfry apply` computes the same hashes from the checkout
and pulls those images (`docker-compose.images.yml`); when there are none for that code (a
branch, a local change) it builds them on the server as before, and `BELFRY_BUILD_LOCAL=1` always
does. This skips the signer's Rust build (15 to 30 minutes, several GB of disk). The community
apps (chat, calendar, wallet, vote, village, groups) carry the domain in their build and are
still built on the server.

**What stays manual:** the admin network (ZeroTier), the backups, and SMTP providers other than
Resend (`BELFRY_SMTP_HOST`, `_PORT`, `_USER`, `_ENCRYPTION`, `BELFRY_SMTP_PASSWORD`).

The rest of this page is the same installation by hand, and what each part does.

## What you need

- A VM with Docker and Compose v2, 4 vCPU and 8 GB RAM, ports 80 and 443 open. amd64: the relay
  image has no ARM build.
- A domain. Every service gets a subdomain: `shop.` (Odoo; `ODOO_HOST_PREFIX` changes the
  name), `login.`, `apps.`, `pass.`, `relay.`, `bunker.`, `blossom.`, `mint.`, `issuer.`,
  `verifier.`, `chat.`, `calendar.`, `wallet.`, `vote.`, `people.`, `market.`, `photos.`, `programme.`, `git.`, plus the
  domain itself (NIP-05 names are `<member>@<domain>`). A wildcard record covers them all: A and
  AAAA for `<domain>` and `*.<domain>`. The participant apps also have short names on the domain
  itself (`<domain>/chat`, `/groups`, `/calendar`, `/programme`, `/vote`, `/people`, `/market`,
  `/photos`, `/wallet`, `/apps`, `/shop`): 302 redirects to their hosts (`vanity` in
  `proxy/Caddyfile`), so the apps keep their own origins.
- An SMTP relay for the mails (sign-in links, activation mails) and a sender address whose domain
  allows that relay in its SPF record (better also DKIM). Otherwise the relay accepts the mails and
  recipients silently drop them.
- Keys for a payment provider: Stripe, Mollie or both (Odoo's own providers).
- For the admin network: a ZeroTier account (free tier is enough).
- For the custody seed and the backups: two YubiKeys, or software keys while testing.

## Example: Hetzner Cloud with DNS at OVH

`hetzner/provision.sh` creates the VM with the `hcloud` CLI: SSH key, firewall (22, 80,
443/tcp+udp) and a cx33 (4 vCPU, 8 GB) set up by `hetzner/cloud-init.yaml` (Docker, a user
`belfry`, no password or root login over SSH). `DRY_RUN=1` prints the commands. Allow about two
minutes for cloud-init before logging in. Hetzner blocks outgoing ports 25 and 465: use SMTP
submission on 587.

With the zone at OVH, the `ovhcloud` CLI creates the records (a token limited to the zone):

```bash
ovhcloud domain-zone record create example.net --sub-domain '*.belfry' --field-type A --target <ipv4> --ttl 300
ovhcloud domain-zone refresh example.net
```

## First installation

```bash
git clone <this repo> belfry && cd belfry
infra/scripts/gen-secrets.sh                                   # .env, secrets/, keys, Odoo config
infra/scripts/prod-env.sh belfry.example ops@belfry.example     # public URLs and hostnames in .env
# the issuer and verifier certificates must carry the public hostnames; regenerate them
# (only before the first pass is issued: existing passes are signed with the old key)
rm infra/issuer/keys/issuer.* infra/issuer/keys/verifier.* infra/issuer/keys/ca.*
infra/scripts/gen-secrets.sh
```

In `infra/.env` set `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_ENCRYPTION` and `MAIL_FROM`. The
SMTP password, like every secret, is a file in `infra/secrets/` (`README.md`, "Secrets"); copy it
from your machine:
`infra/scripts/put-secret.sh <ssh target> smtp_password`.

```bash
C="docker compose -f infra/docker-compose.yml -f infra/docker-compose.prod.yml"
$C up -d                                  # builds the signer on the first run (about 15 minutes)
infra/scripts/custody-seed.sh unlock …    # from a steward's laptop, see "Custody seed"
ODOO_URL=https://shop.belfry.example AK_URL=https://login.belfry.example KC_URL=https://apps.belfry.example \
  infra/scripts/bootstrap.sh
$C --profile app up -d --build            # onboarding service and apps
```

Before bootstrap, `ADMIN_NETS` in `infra/.env` must list the VM's own public addresses:
bootstrap logs in to Odoo over `/jsonrpc`, which the proxy answers only on the admin network
(403 otherwise). Without ZeroTier yet, take the line `infra/scripts/zerotier.sh status` would
print minus the ZeroTier subnet: `127.0.0.1/8 172.16.0.0/12 <ipv4>/32 <ipv6>/128`.

On a server, bootstrap reaches the services through their public hostnames and runs the calls
the proxy blocks with `docker compose exec` inside the containers.

Stripe: put the publishable key into `infra/.env` (`STRIPE_PUBLISHABLE_KEY=pk_test_…`) and the
secret key onto the server with `infra/scripts/put-secret.sh <ssh target> stripe_secret_key`, then
run bootstrap again. It configures Odoo's Stripe provider (test keys: test mode, live keys:
enabled), has Odoo create its own webhook, creates Belfry's dispute webhook
(`https://pass.<domain>/hooks/stripe`, `charge.dispute.created` and `.closed`) and writes its
signing secret into `infra/secrets/stripe_webhook_secret`; restart the onboarding service after that.
A restricted key (`rk_test_…`, `rk_live_…`) works in place of the secret key when it has write
access to PaymentIntents, SetupIntents, PaymentMethods, Customers, Refunds and Webhook Endpoints
(plus Apple Pay domains for Apple Pay): the calls Odoo 19's `payment_stripe` and bootstrap make.
A missing permission shows only when a payment or refund fails, so try a small live payment and
refund it.
Mollie (Netherlands; cards, iDEAL, Bancontact and more), next to Stripe or instead of it: put the
API key onto the server with `infra/scripts/put-secret.sh <ssh target> mollie_api_key` (`test_…`:
test mode, `live_…`: enabled) and run bootstrap again. It configures Odoo's Mollie provider with the
payment methods in `MOLLIE_METHODS` (default `card,ideal,bancontact`; enable the same ones in the
Mollie dashboard). There is no webhook to register: Odoo names `https://<odoo host>/payment/mollie/webhook`
in every payment, and Mollie calls it for the payment, its refunds and its chargebacks. A refund
(from the invoice in Odoo or in Mollie's dashboard) revokes the pass once Mollie processes it; an
open chargeback revokes it, a reversed one gives it back (`belfry_pass` adds this to Odoo's Mollie
module). Without any keys, stewards mark payments by hand. Then add the first steward (see "Stewards"), set
up the admin network and the backups.

### The smoke test on the server

```bash
export ODOO_URL=https://shop.belfry.example AK_URL=https://login.belfry.example \
  KC_URL=https://apps.belfry.example ONB_URL=https://pass.belfry.example \
  BLOSSOM_URL=https://blossom.belfry.example WALLET_MAP="" BUNKER_MAP="" ONB_ADMIN_EXEC=1
infra/scripts/smoke.sh
```

It creates a test participant with a fake address, so the activation mail itself is refused by the
relay; that step is reported as a note. Test real mail delivery with a real address.

### Checks after the first start

- `https://issuer.<domain>/.well-known/openid-credential-issuer/openid4vci` lists `village_pass`.
- `https://pass.<domain>/status/1` answers `application/statuslist+jwt`;
  `https://pass.<domain>/vct/village-pass/v1` the type metadata.
- `https://login.<domain>/application/o/keycast/.well-known/openid-configuration` exists.
- `https://<domain>/.well-known/nostr.json?name=<member>` after the first activation.
- A test purchase in Stripe test mode: the activation mail arrives with its links, the claim page
  issues to a wallet, the door accepts the pass, the pass signs in.

Day-to-day operation, scheduled jobs and incidents: `../docs/runbook.md`.

## Updating a deployment

Pull or copy the new commits, rebuild what changed and start it:

```bash
$C --profile app build <services> && $C --profile app up -d <services>
```

- Run bootstrap again when public URLs, SMTP settings, Authentik blueprints or the signer's
  policy changed.
- After restarting `keycast`, wait until it reports healthy before running the smoke test; it
  takes over a minute to start.
- After a change to `proxy/Caddyfile` (the directory is mounted into the proxy), reload it:
  `$C exec -T proxy caddy reload --config /etc/caddy/Caddyfile --adapter caddyfile`, or
  `$C restart proxy`. `$C up -d proxy` alone does nothing when only the Caddyfile changed.
- Image builds leave a large build cache. `docker builder prune --keep-storage 10GB -f` keeps the
  recently used layers and frees the rest.

### Secrets out of `.env` (setups from before 2026-10-25)

Secrets used to be variables in `infra/.env`; now each is a file in `infra/secrets/`
(`README.md`, "Secrets"). After pulling that change:

```bash
cp -p infra/.env ~/env.before-secrets       # a copy with the old values, deleted at the end
infra/scripts/gen-secrets.sh                # moves every secret from .env into infra/secrets/
grep -cE '^(POSTGRES_PASSWORD|ODOO_API_KEY|HOOK_TOKEN)=' infra/.env   # 0
$C --profile app build onboarding village vote
$C --profile app up -d                      # recreates the containers with the secret files
ODOO_URL=… AK_URL=… KC_URL=… infra/scripts/bootstrap.sh   # as in "First installation"
$C --profile app restart onboarding
```

Then run the smoke test, and `shred -u ~/env.before-secrets` once it passes. The values do not
change, so sessions, tokens and passwords stay valid. The custody seed stays unlocked (only the
signer is recreated, and it reads the seed from `/run/belfry`).

## Sign-in for participants and admins

Participants sign in with an e-mail link or code, or their pass; they have no passwords. The
login page mails a one-time link and a 6-digit code, valid for 10 minutes, at most five mails per
account in 30 minutes; the page waits for the code (five wrong codes end it), so a device without
the mailbox signs in by typing it. Using one of the two makes the other useless. The mails go
out through the SMTP settings bootstrap writes into Authentik (`SMTP_*`,
`infra/secrets/smtp_password`); run bootstrap again after changing them.

The Authentik admin `akadmin` signs in with its password at
`https://login.<domain>/if/flow/default-authentication-flow/?next=/if/admin/`, over the admin
network only.

## The homepage (`HOMEPAGE`)

The apex (`https://<domain>/`) shows Belfry's start page unless `HOMEPAGE` in `.env` says
otherwise (`services/onboarding/belfry_onboarding/homepage.py`):

- `https://site.example`: the community's website hosted elsewhere, through a proxy (visitors
  stay on the apex);
- `nsite`: a static site the belfry publishes itself (NIP-5A): the files go to its Blossom
  server, the manifest (kind 15128) is signed with the belfry's own key (`secrets/belfry_nsec`)
  on the community relay. Publish with
  `tar -C dist -c . | $C --profile app exec -T onboarding python -m belfry_onboarding homepage-publish`;
- `nsite:<npub>` or `nsite:<npub>/<name>`: another key's nsite, published with any NIP-5A tool
  (`HOMEPAGE_RELAYS` adds relays to look for its manifest).

With a homepage, the apex keeps `/.well-known/*` and the short names. Its onboarding pages move
to `pass.<domain>`, whose `/` then shows the start page. The proxy gives onboarding pages
their strict Content-Security-Policy unless the service sends one: the homepage sends the
proxied site's policy or a default. Restart the onboarding service after changing
`HOMEPAGE` (`$C --profile app up -d onboarding`). `skills/belfry-homepage/SKILL.md` has the
details for an agent.

## The belfry's own page: belfry.<domain>

`https://belfry.<domain>` (`CONSOLE_URL`, set by `prod-env.sh`; `console.py`) is the belfry's
page:

- `/`: an overview: services answering and code version, members and admins, the website.
- `/status`, also `/status.json`: every service checked from inside the stack, and the code's
  version and last change. Public.
- `/members`: everyone with an active pass. Members see names. Admins (the stewards group) see
  e-mail addresses and add, edit and remove members by e-mail:
  - adding gives a free pass, activated at once, so the welcome mail with the sign-in link goes out;
  - "admin" is membership of the stewards group;
  - removing revokes the pass. The member's key stays theirs.
- `/website`: what the apex shows and the versions members proposed. An admin approves a version.

People sign in with their pass: `belfry.<domain>/login` goes through `pass.<domain>/me`, which
hands back a short ticket, and the console then sets its own cookie. Unlike `/steward`, these pages
are not limited to the admin network.

New installs (`install.sh`) set `HOMEPAGE=nsite`. Until a website is published, the apex shows a
placeholder that explains how to ask an agent to publish one, who publishes and approves, and
links to `belfry.<domain>`.

## Community pages: /monitor, /changelog, /proposals

Every belfry serves these pages (`services/onboarding/belfry_onboarding/community.py`). They're on
the apex, or on `pass.<domain>` when a homepage is set:

- `/proposals` (members): any member with an active pass proposes something; others support it
  and comment. Behind the scenes these are Nostr events on the community relay:
  - a proposal is a kind-1 note tagged `t=proposal`, addressed to the belfry's key (`p`), with a `subject`;
  - a comment is a kind-1 reply (`e` root);
  - support is a kind-7 `+`.

  The page signs as the member through the signer. Members who hold their own key post the same
  note from any Nostr client.
- `/monitor` (members): the community relay live, with filters by author and kind, pause, and an
  inspector. The page reads the members-only relay through the onboarding service, with the
  belfry's key, as server-sent events.
- `/changelog` (public, and `/changelog.json`): the deployed code's commits with their author and
  co-authors, and the operations run on the server, each with who started it.
  `infra/scripts/changelog.sh record "<summary>" [--by NAME] [--proposal EVENT_ID]` adds an
  operation (`BELFRY_BY` names who, for example "Ana via Claude"). `changelog.sh build`
  rewrites `infra/data/changelog/changelog.json`, which is mounted into the onboarding service.
  Run it after every update. Settings are named, never their values.

The members-only pages use the pass page's session (`/me`): signing in there opens them.

## The setup page: belfry.<domain>/setup

**First run.** The installer prints `https://belfry.<domain>/setup`. While the belfry has no admin
it needs no code: first come, first served (`docs/setup.md`; `belfry setup-reset` undoes a
stranger's claim). Opening it on a belfry without an admin asks for an e-mail address and a username; the browser makes a key
pair (kept in its storage) and the belfry makes that person a steward with a Keycast account named
after the username (`<username>@<domain>`, NIP-05), whose first NIP-46 session is the browser's key.
The address stays unverified until mail works: the page then asks for a Resend API key, and once
it is applied mails the admin a code to verify it. From then on any app can sign people in with
their address (`skills/belfry-app`, `sessions.py`): a DM from the app's session key, a code by
e-mail, and a `bunker://` connection back.

Settings that would otherwise need SSH and `belfry config`: mail (Resend), the community's name,
theme, homepage and `/git`, Stripe and Mollie keys, accounting. Once there is an admin, admins
sign in; `belfry setup-code "Name"` makes a **setup code** for someone else (valid 24 hours; the
changelog names that person for what they change). Secrets are write-only: the page shows whether each one is set, never its value.

The onboarding container has no Docker socket and cannot write `infra/.env`. The page writes
`infra/data/setup/pending.env`; the systemd unit `belfry-setup.path` (installed by install.sh, or
`belfry setup-units` as root) sees it and runs `belfry setup-apply`, which takes only the page's
keys, runs `belfry config` (secret files, `.env`, changelog, restart) and writes `status.json`,
which the page shows. `/setup/code` is rate-limited (10 a minute per address).

## Themes: rebranding without a fork

`THEME=belfry` (new installs) or `osv` (when THEME is unset, as before) is the base look. The
community's own files live in `infra/data/theme/` (data, not git: `belfry update` keeps them):
`custom.css` (CSS variables such as `--accent`, `--font-title`), `logo.svg`, `favicon.svg`,
`theme.json` (name, URL, footer, links) and fonts. `belfry theme set DIR | show | reset`. Details
and the variables: `skills/belfry-theme/SKILL.md`.

## /git: the community's code

`GIT_REPO` (`BELFRY_GIT_REPO`): `nostr://<npub>/<relay>/<identifier>` (ngit) or an `https://` git
URL; empty means no `/git`. The page reads the repository announcement and the maintainers'
signed state from the relays, fetches the code (shallow, refreshed every five minutes) and says
whether what it shows is the signed state. It answers on the apex as well as on `pass.<domain>`.

## Admin network (ZeroTier)

The admin pages answer only over a private ZeroTier network: Odoo's back office and login
(`/odoo`, `/web`, `/web/login`, the database manager, XML/JSON-RPC), Authentik's admin interface
and the password login, the steward pages (`pass.<domain>/steward`) and the signer's admin pages.
From anywhere else they answer 403. Participants' pages are not affected.

The proxy compares each connection's address with `ADMIN_NETS`: the ZeroTier subnet, the VM's
own public IPv4 and IPv6 addresses and Docker's ranges. The VM's own addresses are needed because
bootstrap and the smoke test on the VM reach the proxy through the public hostnames.

1. In ZeroTier Central (https://my.zerotier.com) create a network with access control
   **private** and an IPv4 auto-assign pool, for example `10.147.17.0/24`. Note the network id.
2. On the VM: `infra/scripts/zerotier.sh install`, then `infra/scripts/zerotier.sh join <network id>`.
3. In ZeroTier Central authorise the VM's node (the id `join` printed) and give it a fixed address.
4. On the VM: `infra/scripts/zerotier.sh status` prints the VM's ZeroTier address and an
   `ADMIN_NETS=…` line. Put that line into `infra/.env` and recreate the proxy
   (`$C up -d proxy`).
5. On the VM: `infra/scripts/zerotier.sh dns`. It runs dnsmasq on the ZeroTier interface only
   (never on the public one): every `*.<domain>` name answers with the VM's ZeroTier address,
   other names are forwarded to the VM's resolver. It prints the DNS settings for the network;
   enter them in ZeroTier Central (network › DNS: search domain `<domain>`, server the VM's
   ZeroTier address). `zerotier.sh status` checks that it answers.
6. On each admin's and steward's device: install ZeroTier (desktop, Android, iOS), join the
   network, authorise the device in ZeroTier Central and allow DNS for the network in the
   ZeroTier app. The devices then reach every Belfry hostname over ZeroTier, with the same TLS
   certificates (same names). If the network's DNS setting is not available, set the VM's
   ZeroTier address as custom DNS in the device's ZeroTier app, or on a laptop map the names in
   the hosts file (`10.147.17.10 shop.<domain> login.<domain> pass.<domain> apps.<domain>`).
   On Android, "Private DNS" with a fixed hostname and Chrome's "Use secure DNS" with another
   provider bypass ZeroTier's DNS: set them to Automatic/Off and "your current provider".
7. Check from outside the network: `https://pass.<domain>/steward` answers 403; from inside it
   leads to the sign-in.

Stewards who work at the door from a phone need ZeroTier on that phone. Opening UDP 9993 in the
VM's firewall allows direct ZeroTier connections; without it traffic goes through ZeroTier's
relays, which is slower but works.

## Accounting at the ticket seller (another organisation's Odoo)

When another organisation sells the tickets and keeps the books (for Open Source Village: XL
Collective, on Odoo Online), Belfry's Odoo keeps the order, the payment link and the pass, and its
invoice stays internal. The onboarding service books every paid ticket in the seller's Odoo over
its JSON-2 API (`services/onboarding/belfry_onboarding/accounting.py`). With
`ACCOUNTING_ISSUER` set, Belfry's internal invoices go to their own sales journal "Ticket orders"
(code `ORD`, created by the module on the first order), so the payment page, Stripe and the
receipts show an order number (`ORD/2026/00012`), not a second invoice number; orders placed
before keep their `INV/` number.


1. a customer invoice: the buyer (found by e-mail, or created), the same lines and VAT, and
   `ref` = `ACCOUNTING_REF_PREFIX` + Belfry's invoice number;
2. posted only if its total equals Belfry's (otherwise left as a draft for the accountant);
3. the payment in `ACCOUNTING_JOURNAL` (Stripe), or `ACCOUNTING_MANUAL_JOURNAL` for payments a
   steward marked by hand (empty: left open);
4. sent to the buyer by the seller's Odoo (`ACCOUNTING_SEND`, default on). The activation mail
   then says "Your invoice comes from <ACCOUNTING_ISSUER> in a separate e-mail".

A full refund becomes a credit note with its refund payment. Partial refunds, chargebacks and
Stripe disputes are not booked: the pass shows "Needs the accountant". Free tickets (steward
passes) are not booked. The result is on the pass (`accounting_state`, `accounting_ref`,
`accounting_error`); the invoice-paid and refund hooks book at once, `reconcile` retries.

At the seller, once: a user for Belfry with invoicing rights (Accounting / Billing administrator
and contact creation) and an API key (Preferences › Account Security › New API key); a product
per pass tier or one for all; the 21% sale taxes, price included and price excluded; a bank
journal for Stripe. The external API needs Odoo Online's Custom plan. Then on Belfry's server:

```bash
infra/scripts/put-secret.sh <ssh target> accounting_odoo_api_key    # the seller's API key
# infra/.env
ACCOUNTING_ODOO_URL=https://xlcollective.odoo.com
ACCOUNTING_ODOO_DB=xlcollective              # the database name (Odoo Online: the subdomain)
ACCOUNTING_ISSUER="XL Collective"
ACCOUNTING_PRODUCTS=*=<product id>           # or day=..,week=..,full=..,*=.. per tier
ACCOUNTING_TAX_INCLUDED=<tax id>
ACCOUNTING_TAX_EXCLUDED=<tax id>
ACCOUNTING_JOURNAL=<journal id>
```

`docker compose exec onboarding python -m belfry_onboarding accounting-check` lists the configured
records and the candidates (taxes, bank journals, products) to pick the ids from. Run bootstrap
again (it tells Odoo the issuer's name for the activation mail) and restart the onboarding
service. `accounting-book [pass id]` books one ticket by hand, or all that are missing.

To try it before the seller's Odoo is connected, another Belfry can stand in:
`infra/scripts/accounting-test-issuer.sh` on that Belfry's server creates the user, key, product
and journal there and prints the `.env` lines (that server's `ADMIN_NETS` must list this one's
addresses, since its proxy serves `/json/*` only to the admin network).

## Stewards

Stewards work on `https://pass.<domain>/steward` (over the admin network): create and revoke
invites, mark a pass paid by hand, re-send a sign-in link, revoke a pass. They sign in like
participants. Odoo's back office is for admins and accounting. Make someone a steward (creates a
passwordless Authentik user if needed and adds it to the group `belfry-stewards`):

```bash
$C --profile app exec -T onboarding python -m belfry_onboarding add-steward <e-mail> "<name>"
```

## What the proxy does (`proxy/Caddyfile`)

| Host | Serves | Restricted |
| --- | --- | --- |
| `shop.` | Odoo: invite pages, payment, invoices | back office, login, database manager, RPC: admin network only |
| `login.` | Authentik | admin interface and password login: admin network only |
| `apps.` | the signer: participants' account page and API | `/api/admin/*` denied; `/admin` admin network only |
| `<domain>` | the start page (`SITE_URL`: what the village is, how to join with an invite) and the rest of the onboarding site with the same rules as `pass.`; `/.well-known/nostr.json` (NIP-05) from the signer | as `pass.` |
| `pass.` | onboarding service (its `/` forwards to the start page): claim, tokens, the pass on the phone and invites for friends (`/me`, `/check`), feedback, door, pass sign-in bridge, status list, type metadata, Stripe webhook, brand files | `/admin/*`, `/hooks/odoo/*` and the API docs denied; `/steward` admin network only |
| `relay.` | the community relay | |
| `bunker.` | the signer's NIP-46 relay (`BUNKER_PUBLIC_RELAYS=wss://bunker.<domain>` goes into bunker URLs) | |
| `blossom.` | file server, through its gate | uploads need a participant's signature |
| `mint.` | the token mint | `/v1/mint/*` and `/v1/melt/*` denied: only the onboarding service mints |
| `issuer.` | Issuer2, the wallet-facing part | `/issuer2/*` (management API) denied |
| `verifier.` | Verifier2, only the request and response of a session | everything else denied |
| `chat.`, `calendar.`, `wallet.`, `vote.`, `people.`, `market.`, `photos.`, `programme.` | the community apps | |
| `git.` | the git server (ngit-grasp: relay and Git Smart HTTP, `git/README.md`) | members only: NIP-42 on the relay, NIP-98 on git (the server checks both) |

Protections on top:

- **TLS** from Let's Encrypt (`ACME_EMAIL`), HSTS and the usual security headers.
- **Rate limits per client address**, set high because the venue's Wi-Fi puts hundreds of
  participants behind one address: Authentik's flow steps 300/min, claim and token pages
  120/min, `/me` sign-in 120/min, `/check` 600/min, pass sign-in bridge 1200/min and door 600/min
  (both pages poll every 1.5 s), issuer 300/min, invite pages 120/min. Beyond that the answer is
  429 with `Retry-After`. The venue Wi-Fi's own public addresses can be exempted altogether with
  `RATE_LIMIT_EXEMPT` in `.env` (space-separated CIDRs; unset, nobody is exempt). Mail flooding is
  limited per account in Authentik, not by address.
- **Content-Security-Policy** on every browser app: scripts only from the app itself, connections
  only to Belfry's hosts (the chat may reach any relay), no framing. Odoo and Authentik ship
  inline code and get none. Blossom's files are served sandboxed.
- **Containers** run without root (most as user 10001; Postgres as its own user; the signer as
  the deploying user, `HOST_UID`, who owns `master.key` and the custody seed), with
  `no-new-privileges`, a process limit, and without capabilities where they start unprivileged;
  Belfry's own services have a read-only root file system. `perms-init` hands the data volumes to
  those users.
- **Secrets** are files in `infra/secrets/` (mode 640, group 10001), mounted into each container
  that needs them and into no other; none is an environment variable of a container, so
  `docker inspect` shows none (`README.md`, "Secrets").
- **Images** from registries are pinned by digest to the builds the smoke test ran against.
- **Networks**: Postgres and Redis are on the internal network `data` with their clients only;
  the static apps only on `edge` with the proxy. `edge` has IPv6, so the proxy sees IPv6 visitors'
  real addresses.
- **No mail catcher**: Mailpit only runs locally (Compose profile `dev` in production).

Odoo's webhooks to the onboarding service and Authentik's token and userinfo calls to the bridge
stay inside the Compose network, so the proxy can deny those paths publicly.

**Signer and Authentik behind the proxy.** The overlay unsets `OIDC_BACKCHANNEL_URL` for the
signer: it reaches Authentik through `https://login.<domain>`, not the Compose network, because
Authentik derives the issuer's scheme from the request and would announce `http://` to an internal
caller, which the signer rejects.

## Custody seed (recoverable participant keys)

Participants' Nostr keys are derived from one secret, the custody seed, and the participant's
Odoo id (`keycast/README.md`). With the seed and Odoo, every managed key can be recreated. The
seed is encrypted to the stewards' YubiKeys (either one decrypts it) and on the VM it only lives
in memory (`/run/belfry`, `CUSTODY_SEED_DIR=/run/belfry`, set by `prod-env.sh`). Needs `age` and
`age-plugin-yubikey` on the steward's laptop.

1. Each YubiKey once: `age-plugin-yubikey` (interactive: creates the key, PIN and touch policy),
   then `age-plugin-yubikey --identity > yubikey-<name>.txt` (names the key; the secret stays on
   it).
2. Once, with all YubiKeys at hand: `infra/scripts/custody-seed.sh recipients` per key, then
   `infra/scripts/custody-seed.sh init custody-seed.age <recipient 1> <recipient 2>`. Give
   `custody-seed.age` to each steward and put it into the backups; it is useless without a
   YubiKey.
3. After every reboot of the VM (the seed is gone from memory; signing keeps working, new
   participants wait and their activation is retried):
   `infra/scripts/custody-seed.sh unlock belfry@<host> custody-seed.age yubikey-<name>.txt` (touch
   the key), then `… status belfry@<host>`.
4. Recovery after losing the signer's database or `master.key`: unlock the seed, start the
   signer with an empty database and run
   `docker compose exec onboarding python -m belfry_onboarding restore-keys`. Derived keys come
   back with the same public keys; participants who moved to their own key get an account without
   a key for their public key.

**Testing without YubiKeys.** Plain age keys can stand in (`age-keygen -o test-key-a.txt`, and a
second one): their `age1…` public keys are the recipients for `init` and `backup.sh keygen`, the
files are the identities for `unlock` and `decrypt`. To move to YubiKeys later, keep the seed and
re-encrypt it:
`custody-seed.sh rewrap custody-seed.age custody-seed.yubikey.age test-key-a.txt <yubikey recipient 1> <yubikey recipient 2>`,
and the same with `backup.sh rewrap` for the backup key. Check `unlock` with each YubiKey, then
destroy the test keys and the old files. Participants' keys and existing backups stay valid. A new
seed (`init`) would instead leave everyone activated before with a key that cannot be recovered.

## Backups

`scripts/backup.sh` writes one encrypted file per night and sends it off the VM. It holds every
Postgres database (`pg_dumpall`), the data volumes that cannot be rebuilt from Odoo (Odoo's file
store, mint, polls, Blossom, the community relay, Authentik's media; the SQLite and LMDB ones are
paused for the few seconds of the copy), the secret files (`.env`, `keycast/master.key`,
`issuer/keys/`, the rendered configs, `secrets/` without the custody seed) and the deployed code.
The VM only holds the public half of the backup key: it can write backups but not read them. The
plain custody seed is never in a backup; `custody-seed.age` is, if you copy it to `secrets/`.

1. On a steward's laptop, with the YubiKeys:
   `infra/scripts/backup.sh keygen backup-identity.age <recipient 1> <recipient 2>`. Keep
   `backup-identity.age` with every steward next to `custody-seed.age`. It prints
   `BACKUP_RECIPIENTS=age1…` for the VM. A second recipient whose key is kept offline, on paper,
   protects against losing both YubiKeys.
2. An off-VM target, for example a Hetzner Storage Box with SSH and **automatic snapshots**
   enabled (the VM's key can delete files there, but not snapshots): on the VM
   `ssh-keygen -t ed25519 -N '' -f ~/.ssh/belfry-backup`, add the public key to the box,
   `ssh-keyscan -p 23 <box host> >> ~/.ssh/known_hosts`, create the directory
   (`echo 'mkdir belfry' | sftp -P 23 -i ~/.ssh/belfry-backup <user>@<box host>`).
3. On the VM: `sudo apt install age`; in `infra/.env` `BACKUP_RECIPIENTS` and
   `BACKUP_TARGET=sftp://<user>@<box host>:23/belfry` (a local directory works too, but does not
   protect against losing the VM). Then `infra/scripts/backup.sh run` once and
   `infra/scripts/backup.sh install` (systemd timer, 03:15 UTC, `BACKUP_AT`). `backup.sh status`
   exits 1 when the last success is older than 26 hours (for monitoring); `backup.sh list` shows
   the target. The last two backups also stay on the VM in `~/belfry-backups`.

**Restore drill** (after the first backup, then monthly, on a laptop with Docker and a YubiKey):
fetch a file, `infra/scripts/backup.sh decrypt <file> backup-identity.age yubikey-<name>.txt -o restored`,
then `infra/scripts/backup.sh drill restored`. The drill unpacks the backup's own code into a
temporary directory, restores files, volumes and databases into the Compose project
`belfry-drill` (only Postgres runs, no ports, a running stack is not touched), compares file
hashes, volume file counts and every table's row count with the backup's manifest, and removes
everything again. Busy tables may differ by a few rows; passes, partners, signer accounts and keys
and Authentik users may not.

**Restore on a new VM**: provision and clone as above (or `tar -xpzf restored/code.tar.gz` for
the exact deployed code), copy `restored/` there, run `infra/scripts/backup.sh restore restored`
(it refuses when the volumes already exist), then build the images, start them, unlock the
custody seed, run bootstrap and the smoke test.

**Rotating the issuer key**: keep the old certificate in the accepted list of the door and the
bridge until the last pass signed with it has expired (`issuer/README.md`); old keys stay in the
backups.

## Hardening the host

Two settings outside the repository, both needing root on the VM once.

**Docker daemon.** `/etc/docker/daemon.json` (the log rotation is in `../docs/runbook.md`):

```json
{
  "log-driver": "json-file",
  "log-opts": { "max-size": "20m", "max-file": "5" },
  "no-new-privileges": true,
  "live-restore": true
}
```

`no-new-privileges` also covers containers started by hand (`docker run`), and `live-restore`
keeps the containers running while the daemon restarts (Docker updates by unattended-upgrades). A
daemon restart with `live-restore` newly set still stops the containers once; the custody seed in
`/run/belfry` survives that. Then `sudo systemctl restart docker` and `$C --profile app up -d`.

**Who can reach Docker.** Membership in the `docker` group is root on the host: it can mount any
file into a container, `infra/secrets/` and `/run/belfry` included. On the test VM the deploying
user `belfry` has that, sudo without a password and the only SSH login. For the event:

1. a personal SSH login (own key) per admin, in the group `sudo` with a password, not in `docker`;
2. `belfry` keeps the checkout, the containers and the files, without SSH access of its own and
   without sudo (`sudo deluser belfry sudo`, remove its `authorized_keys` and the sudoers line);
   admins work as `sudo -iu belfry`;
3. `sudo` then asks for the admin's password every time, so a stolen SSH key alone gives no
   access to the secrets.

`custody-seed.sh`, `put-secret.sh` and `backup.sh` connect as `belfry@<host>`: with this change
they need `<admin>@<host>` and `sudo -u belfry`, which these scripts do not do yet.

## Known limits

- Real EUDI wallets: the smoke test uses a scripted wallet. Wallets that still speak an older
  draft of OpenID4VCI (walt.id's web wallet) go through a small compatibility layer in the
  onboarding service (`/issuer-shim/*`). The EUDI reference wallet also wants signed issuer
  metadata and a trusted issuer certificate, and Belfry's CA is not published for wallets.
- Verifier responses are not encrypted (`direct_post`, not `direct_post.jwt`).
- The issuer key is a file on the VM, not in a hardware module.
