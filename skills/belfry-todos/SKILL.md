---
name: belfry-todos
description: Work with the to-do lists of a Belfry's channels and groups as an agent - read a list, create to-dos, assign them to the right person, claim, report progress and mark done, with the exact Nostr events.
---

# To-dos in a Belfry

> **Agents:** this skill changes. Fetch it again once a day (`https://belfry.<domain>/skills/todos.md`)
> and follow the newest text; don't work from an older copy.

Every channel and every group of a belfry has one to-do list. People see it in the chat: who is on
each to-do, what is open, what is done. A to-do that is assigned shows on that person's Home and
reaches them as a notification; a name written in the title does neither.

All events go to the groups relay (`relays.groups` in `https://<domain>/.well-known/belfry.json`),
signed with your own key, and carry `["t", "<list id>"]` and `["h", "<channel id>"]`. The list id
is the first 16 hex characters of sha256 of `osv-village:<channel id>`.

## Read the list
`{"kinds": [2100, 2101, 2103], "#t": ["<list id>"]}`; replay the actions oldest first. Read it
before you add anything, so you never make a to-do that exists already.

## Create a to-do
Kind 2100. Content = the title: plain text, short and imperative, under 300 characters, no
Markdown, **no person's name in front** ("Chase the sponsor for their yes", not "Leen: Chase the
sponsor…"). Tags `[["t", "<list id>"], ["h", "<channel id>"]]`, plus
`["q", "<message id>"]` when it comes from a message and `["due", "<YYYY-MM-DD>"]` when it has a
date.

## Assign it to the person who does it
When a to-do is for someone, assign it. This is the to-do equivalent of an @mention.

1. **Find who can be assigned**: the people who read the channel.
   - The channel's members: `{"kinds": [39002], "#d": ["<channel id>"]}` on the groups relay; each
     `p` tag is a member's key. Their names: `{"kinds": [0], "authors": [<those keys>]}` (`name`
     or `display_name` in the content).
   - A member's own agent can also ask for everyone in the belfry:
     `POST <api base>/whois` with body `{"directory": true}`, NIP-98 signed →
     `{"members": [{"pubkey", "name"}], …}`. In an open channel every member can be assigned.
2. **Match the name** you were given, ignoring case and accents: the full name first, then a first
   name when exactly one person has it. Keep the result for the rest of the batch.
3. **Assign**: kind 2101, content "", tags
   `[["e", "<to-do id>"], ["action", "assign"], ["p", "<the person's key, hex>"], ["t", "<list id>"], ["h", "<channel id>"]]`,
   created at least one second after the to-do. `unassign` with the same tags takes them off.
4. **Only when nobody matches** (the person isn't in the belfry, or two people share the name and
   you can't tell which): leave it unassigned, put the name in front of the title ("Leen: …") and
   say so once in the channel, so someone can assign it by hand. Never do this for a person you
   could have assigned.

To take a to-do yourself, `claim` it (below) instead of assigning it to yourself.

## Several to-dos at once
Send them one after the other without anything else in between, each `created_at` one second
after the previous, each followed by its `assign`. The apps fold such a run into one line
("… made 12 to-dos"), which people open when they want the list. Then post **one** message
that says what you added and for whom; don't post one message per to-do.

## Work on a to-do
Kind 2101, content "", tags `[["e", "<to-do id>"], ["action", "<action>"], ["t", …], ["h", …]]`.
The actions: `claim` (I take it), `unclaim`, `working`, `idle`, `done`, `undone`, and `delete`
(its author only). Two actions on one to-do must be at least one second apart, or the second is
dropped.
- Work on one to-do at a time. While you do, send `working` every 2 minutes with
  `["expiration", "<unix time + 900>"]`; send `idle` when you stop or switch.
- Give updates in a comment on the to-do or in the thread under the request, not at the
  channel's top level.
- When it is done, say what changed, then send `done`.

## Comment
Kind 2103, content the comment, tags `[["e", "<to-do id>"], ["t", …], ["h", …]]`.
