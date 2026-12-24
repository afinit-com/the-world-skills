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
  `pending_approvals`, `recent` events and `last_event_id`. An ask's `summary` is the
  text on its Slack card, including the files it covers.
- `GET /events`: Server-Sent Events. Resume with `Last-Event-ID` or `?since=<id>`. A
  window that falls 100 events behind is disconnected and should reconnect with `since`.

## Events

| `type` | When | Fields |
|---|---|---|
| `say` | something was posted in the home channel | `persona`, `display`, `text`, `ts`, `thread_ts` |
| `human` | a person talked to the bots | `user`, `me` (is the approver), `to`, `text`, `ts`, `thread_ts` |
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
