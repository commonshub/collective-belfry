# Deleting what is in a channel

Requirement MSG-24 (Xavier, 2026-11-29): a channel's stewards delete anything in it (a message, a
whole thread, a to-do, an e-mail card, an event or group card); the author deletes their own; the
belfry's admins can too. What is deleted is gone for everyone, and the channel's Activity log
says who deleted whose message, never its text.

Code: `services/onboarding/belfry_onboarding/moderation.py`, tests `tests/test_moderation.py`.

## Why it goes through the belfry

zooid (the groups relay) has no admins per group: its 39001 lists the relay owner, the belfry's
admins and the group's creator, and it refuses a kind 9005 (NIP-29 delete-event) from anyone
else, an admin by role (a steward put in with `POST /group-roles`, a co-host) included
([checkin.md](checkin.md) §1). So the apps ask the belfry, which checks who asks and publishes
the 9005 as the **groups key** (the relay's owner). One endpoint for everyone, authors too: the
apps need not know whether the relay would have taken their own deletion.

Direct messages are not channels: only one's own, as before, by the app itself.

## `POST /api/v1/message-delete`

On `belfry.<domain>`, NIP-98 signed by the caller's **account key** (the chat session's signer),
like `/group-roles`. A website session's key is nobody here (403).

```json
{"channel": "<group id>", "id": "<event id, 64 hex>", "thread": false, "also": ["<event id>", …]}
```

`thread` and `also` are optional.

### Who may

| Caller | May delete |
| --- | --- |
| the event's author (its `pubkey`) | their own, unless the channel is archived |
| a steward of the channel | anything in it |
| an admin of the belfry | anything, in any channel or event |
| anyone else, guests included | only their own |

"Steward of the channel" is the rule the rest of the server uses for that kind of group
(`checkin.GroupState.admins`):

- a channel or a group (`pod-…`), a proposal's channel: the relay's 39001 ∪ its creator ∪ the
  admins by role (latest 9000 for the key carries `["p", key, "admin"]`);
- an event (`ev-…`, `ws-…`): its creator and its co-hosts by role, nothing else (EV-14). An
  event's door role (`steward` label, check-in) does **not** moderate. The relay's 39001 counts
  for nothing there; but a **belfry admin** deletes in an event too: moderating is not hosting.
- A guest who is an admin by role of a group (someone who started it from a printed card) is its
  steward like anyone else. Any other guest: only their own.

The caller must hold an active pass (or be a belfry admin).

**Archived** ([archive.md](archive.md)): the channel is read only for its people, so an author's
own deletion is refused (409 `archived`); its stewards and the belfry's admins still delete
there (an old client can still post in an archived channel; someone has to be able to clean up).

### What can be deleted

Kinds 9 (messages; event, group and proposal **cards** and **e-mail cards** are kind 9), 10, 11,
12, 20, 1063, 1068, 1111 (thread replies), 9802, 2100 (a to-do), 7, 1010, and 8572 (a private
group's message). Anything else is 422 `not_deletable`: the group's own events (9000–9022,
39000–39003, labels, settings) and events / proposals themselves (they have their own cancel and
status; deleting their card does not cancel them).

An e-mail card, the belfry's own lines and anything else signed by the groups key have no
author among the people: stewards and belfry admins only.

### What else goes with it

So nothing dangles, the same call also deletes, for the target and for every reply it deletes:

- reactions (kind 7 with `e` = the message),
- edits (kind 1010 with `e` = the message),
- pin labels (kind 1985, `L` = `belfry/pin`, `e` = the message),
- for a to-do: its claims, ticks, assignments and comments (kinds 2101–2103 with `e` = the to-do).

Whoever may delete the message deletes these with it, whoever signed them. Not removed: a to-do
someone made **from** the message (it stands on its own), messages that only quote it, and the
**files** of the message: they stay on Blossom (known limit; the link is gone with the message).

### `thread: true`

Also deletes the thread under the target: every kind 1111 in the channel whose root (`E`) or
parent (`e`) is the target, the replies to those (six levels), and an e-mail answer sent from a
card (kind 9, `e` = the card, `client` = `belfry-mail-out`).

- By a steward or a belfry admin: all of it.
- By the author who is not a steward: the first message and **only their own replies** (with
  what hangs off them). Other people's replies stay; the answer's `remaining` says how many.
  The apps then show those as replies to a deleted message.

Without `thread`, replies stay (the apps show "deleted message" above them).

### `also` (private groups)

In a private group everything is a kind 8572 signed by the author's account
([encrypted.md](encrypted.md) §16.9): the outer `pubkey` is the author, so the rule above holds,
but the belfry cannot see which 8572s are replies, reactions or edits of the target. The app,
which can, names them: `also` = up to 100 event ids of the same channel. Each is deleted under
the same rule (a steward: any; anyone else: only their own); ids that are not in this channel,
not deletable or not the caller's to delete are skipped silently. `thread: true` adds nothing
by itself in a private group. `also` works in any channel, but in a clear channel the server
finds everything itself.

### The 9005

Kind 9005 by the groups key, no content:

```json
["h", "<channel>"],
["e", "<target id>"], ["e", "<another deleted id>"], …,
["by", "<caller's pubkey>"],
["p", "<the target's author>"],
["k", "<the target's kind>"],
["thread", "1"]
```

- `thread` only when the call said `thread: true`.
- At most 50 `e` tags per 9005. With more, several 9005s are published; the one whose **first**
  `e` is the target is the deletion itself, the others carry `["part", "<target id>"]` (same
  `by`, `p`, `k`).
- Order: the parts first, the 9005 with the target **last**. At most 500 events per call; when
  there are more, the target is left in place, every 9005 is a `part`, the answer says
  `"more": true` and the app calls again with the same body until it doesn't. A call that fails
  half-way (503) leaves the target too: the same call finishes it.

### The Activity log

Nothing is rendered by the server: the apps build the log from the channel's events. A deletion
is one line per 9005 **without** a `part` tag by the groups key:

> ‹`by`› deleted a message by ‹`p`›

(`k` = 2100: "a to-do"; `thread`: "a thread"; `p` = the groups key: "an e-mail" / the belfry's
own line; `by` = `p`: "‹by› deleted their message".) Names from profiles, never a key. The 9005
never holds the text, and the text is gone from the relay. A 9005 by the groups key **without**
`by` is the belfry's own housekeeping (a drop-box upload posted again under a name) and is no
log line. A 9005 signed by a person (a relay admin's own, older clients) reads "‹pubkey›
deleted a message".

### Answers

- `200 {"deleted": n, "ids": [...]}`; with `thread`: `"remaining": n` (replies by others left
  in place); `"more": true` when the app must call again.
- `200 {"deleted": 0, "ids": [], "already": true}`: the event is not on the relay and a 9005
  names it. Deleting twice is not an error.
- `404 not_found`: no such event in this channel (also an event of another channel), and no
  9005 for it.
- `403 not_allowed`, `409 archived`, `422 invalid`, `422 not_deletable`, `429 too_many` (60
  calls a minute per caller), `401` (NIP-98), `503 relay` (the groups relay could not be read
  or refused: nothing is concluded on a guess; try again).

## Elsewhere in the belfry

Whatever a 9005 names is left out by the belfry's own readers, even if the relay were slow to
drop it: the weekly / monthly channel summaries and announcements (`followers.py`), the mentions
digest (`mentions.py`), the website's threads and requests (`webthreads.py`), an event's
conversation on the website (`eventchat.py`).

Push and "as soon as possible" mails: a push notification leaves the moment the message
arrives and cannot be called back (the phone shows it until opened; the message is then gone).
Announcement mails leave five minutes after the post and skip a message deleted in between.

## Not verified on a live relay

- that zooid applies a 9005 by the groups key to every kind above (8572, 2100–2103, 1985, 7,
  1010) and to several `e` tags in one event;
- that it stores and serves the 9005 afterwards (the Activity log and `already` need it; if it
  does not, a second call answers 404 and the log has no line);
- that it indexes the uppercase `E` tag for the thread read (the lowercase `e` read covers
  direct replies either way).
