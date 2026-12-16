# Plan: a Pi web UI as a sysbridge app

Status: proposed 2026-10-14, not started. Read `BUILDING-APPS.md` first; this
plan adds one bridge subsystem and one store app on top of those rules.

## What it is

A single-file app, `store/pi/index.html` ("Pi", served at `http://pi.localhost/`),
that is a full browser front end for the Pi coding agent: pick a project, start
or resume a session, prompt, watch the stream (text, thinking, tool calls with
live output), steer or abort, answer the dialogs extensions raise (pi-cli-safe's
Allow/Block among them), switch model and thinking level, see tokens and cost.

## The one fact that shapes the design

Pi has a headless **RPC mode**: `pi --mode rpc` speaks JSON lines over
stdin/stdout — commands in, events out, plus an `extension_ui_request` /
`extension_ui_response` sub-protocol for dialogs. `ctx.hasUI` is true in that
mode, so pi-cli-safe's layer-3 question reaches the client as a `select`
request. Everything the TUI can do except theme and custom components is
available. (Pi docs: `docs/rpc.md` in the installed package.)

The bridge itself **cannot host Pi**: `sysbridge-http.service` runs with
`ProtectSystem=strict`, `ProtectHome=read-only`, `MemoryMax=512M`, and serves
untrusted uploaded apps. Pi edits your projects. So Pi processes live in a
second, opt-in user unit, and the bridge only proxies to it over a unix socket.

```
browser (pi.localhost)  ──HTTP/SSE──▶  sysbridge-http  ──unix socket──▶  sysbridge-pi (host)
                                       (sandboxed)      $XDG_RUNTIME_DIR/      ├─ pi --mode rpc  (session A, cwd X)
                                                        sysbridge/pi.sock      └─ pi --mode rpc  (session B, cwd Y)
```

## Security model (decide before building)

Driving Pi is driving a process that runs commands as you. That is the WTERM
blast radius, so the same posture:

* **Off by default.** `sysbridge-pi.service` is installed only by
  `install.sh --with-pi` and the bridge answers 503 on `/v1/pi/*` while the
  socket is absent.
* **Origin pin, not just token.** `/v1/pi/*` accepts only the app's own origin
  (`http://pi.localhost`, plus `--pi-origins`). Every installed app holds the
  same injected token, so the token alone must not be enough here.
* **Project roots.** A session's `cwd` must resolve under a root listed in
  `~/.config/sysbridge/pi.json` (default: your home), same containment code as
  the filesystem API.
* **Command whitelist.** The bridge forwards only these RPC commands: `prompt`,
  `steer`, `follow_up`, `abort`, `clear_queue`, `get_state`, `get_messages`,
  `get_entries`, `get_tree`, `get_session_stats`, `get_available_models`,
  `set_model`, `set_thinking_level`, `get_available_thinking_levels`,
  `set_session_name`, `new_session`, `switch_session`, `fork`,
  `get_fork_messages`, `clone`, `compact`, `get_commands`,
  `extension_ui_response`. **Not `bash`**: the RPC `bash` command runs a shell
  command without a tool call, so pi-cli-safe never sees it. It stays off
  unless `--pi-allow-bash` is passed, and then it is logged like an action.
* **Optional strict mode.** `--pi-strict` requires the sensitive token (pasted
  once in the app's Settings, never served), for machines where the app store
  is shared.
* **Loopback only**, like everything else. No remote exposure is planned.
* pi-cli-safe keeps working unchanged: its Allow/Block dialog is rendered by
  the app from the `select` request and answered through the socket.

## Phases

### 0. Spike (half a day, no code in the repo)

A 60-line Python script that spawns `pi --mode rpc --no-session` in a scratch
directory, sends a prompt, prints events, and triggers a pi-cli-safe ask (ask
it to `rm -rf ~/Pictures`) to confirm the `extension_ui_request` arrives and a
response unblocks it. Also confirm: `--session <path>` resumes a file from
`~/.pi/agent/sessions/--<cwd>--/`; `get_entries` with `since` works as a
reconnect cursor; the mise-installed `pi` path the host must use.

### 1. The host: `bridge/pihost.py` + `systemd/sysbridge-pi.service`

Stdlib Python, one process, one thread per Pi child.

* Session = `{id, cwd, session_file, pid, started, last_activity, state}`.
  Spawn `pi --mode rpc --session <file>` (or `--session-id` for new) with
  `cwd`, strict `\n` JSONL framing (never `readline` on Unicode separators).
* Per session: an append-only event log in memory (ring of the last N events
  plus a monotonic sequence number) so a reconnecting page can ask for
  `?since=<seq>`; full history always available through `get_entries`.
* Socket protocol over `$XDG_RUNTIME_DIR/sysbridge/pi.sock` (0600, JSON lines):
  `list`, `open {cwd, session?, model?, name?}`, `close {id}`,
  `send {id, cmd}`, `subscribe {id, since}` (streams events until the
  connection drops). Max 4 live sessions; idle sessions are kept alive for
  resumption and reaped after 6 hours of inactivity; `close` sends `abort`
  then SIGTERM.
* Unit: `NoNewPrivileges`, `PrivateTmp`, `MemoryMax=8G` (Pi plus tools), no
  `ProtectHome` (Pi must write your projects), `Nice=5`, `Restart=on-failure`,
  `WantedBy=default.target` but only enabled by `install.sh --with-pi`.
* Tests with a fake `pi`: a tiny script that replays canned RPC events, so the
  host is tested without a model.

### 2. Bridge routes (`bridge/server.py`, `bridge/pi.py`)

| Method | Path | Does |
|---|---|---|
| GET | `/v1/pi` | host reachable?, live sessions, roots, whether bash is allowed |
| GET | `/v1/pi/history?cwd=…` | session files for that project, newest first: id, name (from the header line), mtime, size |
| POST | `/v1/pi/sessions` | open: `{cwd, session?, model?, name?}` → `{id, state}` |
| GET | `/v1/pi/sessions/{id}/events?since=N` | SSE: every host event as `data:` lines; heartbeat every 15 s; reuses the existing stream slot accounting |
| POST | `/v1/pi/sessions/{id}/cmd` | one whitelisted RPC command; the response is Pi's `response` object |
| DELETE | `/v1/pi/sessions/{id}` | close |

All of it behind the origin pin and the token; 503 with a clear message while
the host socket is absent. `GET /v1/health` gains `pi: "off" | "down" | "up"`.

### 3. The app: `store/pi/index.html`

Store rules apply: one file, inline only, `location.origin` for the bridge,
token from localStorage at call time, under 4 MiB, no external fetches, passes
`tests/test_store.py`. Layout:

* **Left rail.** Recent projects (from history), sessions of the chosen
  project with name/time, "New session" with a cwd field (autocomplete from
  the roots via the filesystem API), model picker, session name.
* **Transcript.** Assembled from `message_start`/`message_update`/`message_end`
  by `contentIndex`: text (small hand-written Markdown renderer: headings,
  lists, code fences with copy), thinking collapsed by default, tool calls as
  cards (name, args summary, live `partialResult`, final result, error state),
  `bashExecution` blocks, compaction and retry markers, queued steering /
  follow-up shown pinned at the bottom until delivered.
* **Composer.** Prompt box; while streaming it offers Steer and Follow-up
  instead of Send, plus Abort (which does `clear_queue` then `abort` and
  restores the returned text, like the TUI's Esc). Image paste → base64
  attachment. `/` opens the `get_commands` list. Ctrl+Enter sends.
* **Dialogs.** `extension_ui_request` → modal for `select` / `confirm` /
  `input` / `editor`; `notify` → toast; `setStatus` and `setWidget` → footer
  entries; `set_editor_text` → composer. A pi-cli-safe ask is styled as the
  safety prompt it is, with the command shown verbatim.
* **Footer.** Model, thinking level (click to cycle through
  `get_available_thinking_levels`), context %, tokens, cost from
  `get_session_stats`, refreshed on `agent_settled`.
* **Reconnect.** The page keeps the last `seq`; on reload or network blip it
  reopens the SSE with `since` and replays, so a stream is never lost.
* **Home tab** is injected by the bridge as for every app; nothing to add.

### 4. Install, docs, memory

`install.sh --with-pi` writes the unit and the default `pi.json`; README gets
a "Pi" section under Apps with the security posture in full; `BUILDING-APPS.md`
lists the new endpoints; the skill mentions the app. Memory records the
opt-in nature and the bash decision.

## Effort

Spike half a day; host and routes one and a half days; app two days; tests,
docs, install half a day. Phases 1 and 2 are useful on their own (an agent can
drive Pi through the bridge with curl) before the app exists.

## Open questions for the owner

1. Is the origin pin plus token enough, or should strict mode be the default?
2. Keep RPC `bash` off? (Recommended: yes, it bypasses pi-cli-safe.)
3. Idle reap after 6 hours, or keep sessions until closed?
4. Should the app also expose `export_html` (writes a file in the project)?

## Prior art

* Pi RPC docs: installed package `docs/rpc.md`; https://github.com/earendil-works/pi/blob/main/packages/coding-agent/docs/rpc.md
* A web frontend already driving `pi --mode rpc` as a child process:
  https://github.com/Micheleww/dsh-pi-agent
