# Desktop companion (server side)

`Harness(desktop=DesktopConfig())` starts a loopback HTTP server next to the Slack
listener. A desktop app (a floating character window) reads what the personas say from it.
This page is the contract that app builds on.

It is off by default. Install the kit with `install-kit.py --desktop on`, then pass
`desktop=DesktopConfig()` to `Harness(...)`; without both, no port is opened. It follows
the Slack listener only: with Discord, or with Slack off, a window connects and stays
empty.

## Finding the server

On start the harness writes `.the-world/desktop.json` (owner-only, removed on stop):

```json
{"url": "http://127.0.0.1:63419", "token": "…", "harness": "my-world", "pid": 4242}
```

The port is picked by the OS unless `DesktopConfig(port=…)` sets one. The token is new
every start unless the env var `WORLD_DESKTOP_TOKEN` pins it.

## Requests

Every request needs `Authorization: Bearer <token>`, or `?token=` for an `EventSource`,
which cannot set headers. The Host must be `127.0.0.1` or `localhost`. CORS answers only
`DesktopConfig.allowed_origins` (Tauri's webview origins by default).

- `GET /snapshot`: `personas` (key, display, main, portrait as a URL or data URI),
  `pending_approvals`, `recent` events, `last_event_id`, and `slack`: `{"team",
  "channel"}` for linking to the home channel, or `null` until Slack has connected.
  An ask's `summary` is the text on its Slack card, including the files it covers.
- `POST /say` `{"text", "thread_ts"?, "to"?}`: talk to the bots. Returns `202`
  `{"ts", "thread_ts", "to"}` at once; the answer arrives as a `say` event. `to` is a
  persona key (default: the thread's owner, else the main persona); omit `thread_ts` to
  start a new thread. An error is `{"error"}`: `400` names what to fix (a thread in a guest
  channel included), `502` means Slack did not take the message, `503` that Slack is not
  connected.
- `POST /approvals/<msg_ts>` `{"decision": "approve" | "deny"}`: decide an open ask
  (`msg_ts` from `pending_approvals`) as the approver. Returns `202`; the `approvals`
  event confirms it left the list. `409` means it is no longer open (decided here or in
  Slack), `403` that `APPROVER_SLACK_ID` names no one who may approve, `400` a malformed
  request, `503` that Slack is not connected.
- `GET /events`: Server-Sent Events. Resume with `Last-Event-ID` or `?since=<id>`. A
  window that falls 100 events behind is disconnected and should reconnect with `since`.

## Events

| `type` | When | Fields |
|---|---|---|
| `say` | something was posted in the home channel | `persona`, `display`, `text`, `ts`, `thread_ts` |
| `human` | a person talked to the bots | `user`, `me` (is the approver), `to`, `text`, `ts`, `thread_ts`, `via` (`desktop` when typed in the window) |
| `working` | a persona's turn used a tool | `persona`, `tool`, `count`, `thread_ts` |
| `idle` | that turn ended | `persona`, `ok`, `thread_ts` |
| `approvals` | an ask was added or answered | `pending` (the whole list; replace, don't patch) |

Every event also has `id` and `at` (epoch seconds).

`text` is Slack mrkdwn: mentions are `<@U…>`, links are `<url|label>`, and `&`, `<` and
`>` are escaped. A `say` carries the whole post as people read it in Slack, taken from its
blocks, even when Slack needed several messages for it. Three things are left out: button
labels, the grey run footer, and the tool trail, which `working` and `idle` stand for.
Editing a message sends no event. `persona` is `main` for a post in the app's own name, and
`display` is then the harness name.

Guest and relay channels belong to other people, so what is said there is not sent to the
window. An ask raised in a guest channel is in `pending_approvals`, since it waits for the
same approver.

## Who the window speaks as

The primary approver (`APPROVER_SLACK_ID`): only the user account running the harness can
read the token in `desktop.json`, and that ID is the person the harness knows. A message from the
window follows the same rules as that person's mention in the home channel. It resets the
thread's bot-hop budget, and with `escalate_human_mentions` on it is passed to the
co-approver bot. It never counts as the driver or a guest bot. With no approver set, or one
that is also listed as the driver or a guest bot, the message is answered and attributed to
nobody (`user` is empty, `me` is false).

The message is posted to the home channel as a copy, under `DesktopConfig.mirror_name` (a
bot token cannot post as the person), and the harness answers it directly. The copy is
Slack-escaped, so a typed `<@U…>` or `<!here>` stays text, and it carries
`world_desktop_mirror` metadata. Slack's own delivery of the copy is therefore never
answered a second time, even when it names another persona.

"승인" or "approve" typed as a message decides nothing.

## Approving from the window

A decision runs the same code as the Slack button, from claiming the ask onwards: the grant
and the files it is pinned to, the ledger line, the answer in the thread and the resumed
turn are the same. Two things name the way it was made. The `ledger.jsonl` line has
`"kind": "desktop"`, and the Slack card, which loses its buttons, ends with
`DesktopConfig.mirror_name`.

An ask is decided once, whichever of the window and Slack comes first. `403` also covers an
`APPROVER_SLACK_ID` that is listed as the driver or a guest bot, and a harness that has only
a co-approver or `approvers_env`: neither says who is sitting at the window.

## Never together with `allow_bash`

`desktop.json` keeps other users of the computer out, but not programs running as you. An
agent with Bash could read the token and approve its own request, so a harness has either
the window or such an agent. With `desktop=` set and any agent on `allow_bash=True`:

- `Harness.register()` raises and names the agent, so `harness.py` stops before it starts;
- starting checks again, `--once` and `--dry-run` included, in case either setting was
  changed after registering;
- a run is refused as `blocked` if an agent gains Bash while the harness is running.

To fix it, give the agent scoped tools instead of Bash, or remove `desktop=`. Installing
with `--desktop on` changes nothing for an agent with Bash until `desktop=` is added.

What this does not cover is anything else that runs as you: a tool that can read
`.the-world/`, a plugin given to an agent with `allow_plugins=True`, or an agent with Bash
in another harness on the same computer. The same goes for this harness started a second
time with other settings while the first still serves the window, so stop it before changing
`harness.py`. Keep all of these away from a harness whose approvals matter.
