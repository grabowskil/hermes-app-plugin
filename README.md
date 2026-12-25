# hermes_app

Gateway plugin for the Hermes iOS app. It turns gateway and cron notices into Inbox entries,
serves them to the app together with attachment upload, message search, voice (speech in and out
through Hermes's own tools), the agent's todo list, and pairs the app with your host through a QR code. Requires Hermes 0.22.2 or newer and the
API server (`API_SERVER_KEY`).

## About this repository

This is the published source of the `hermes_app` plugin and the repository the Hermes plugin
catalog points at. It is a read-only mirror, pushed automatically from a private development
repository on every merge; pull requests here are overwritten by the next mirror push, so report
problems as issues instead. The companion iOS app, **Petasos: Agent Command**, is distributed
through the App Store only. Its source is not published and it cannot be built from this
repository; the plugin here is everything the app needs on the gateway side. Companion app: Petasos,
privacy policy at https://grabowskil.github.io/petasos-site/privacy.html.

Install from this repository and restart the gateway:

```sh
hermes plugins install https://github.com/grabowskil/hermes-app-plugin.git
hermes gateway restart
```

## Routes

All routes live on the API server's own port (default 8642) and need the same
`Authorization: Bearer $API_SERVER_KEY` as the rest of the API server. Without it they return `401`.

- `GET /app/v1/capabilities`: `{"plugin": "hermes_app", "version": "2.17.0", "min_app": "1.0", "features": ["notices", "devices", "upload", "search", "todos", "sites", "site_manage", "activity", "site_providers", "stats", "files", "share_actions", "model_options", "board", "agents", "timezone"]}`, plus `voice_stt` and/or `voice_tts` when the Hermes side can serve them (see Voice). `min_app` is the oldest client contract level the plugin serves (the app's `AppInfo.clientVersion`, not its App Store version). The app calls this first; a `404` means the plugin is not installed and the app hides the features above.
- `GET /app/v1/sites/providers`: `{"providers": [{"id", "name", "kind", "help", "flows", "fields"}]}`, the OAuth providers the host knows (`google`, `ebay`); `fields[]` is `{key, label, secret?, required?, default?}`. The server-only endpoints and switches are never served. Announced by the `site_providers` feature.
- `POST /app/v1/sites`: add or update a site. For OAuth, `provider` (`google`, `ebay`) fills the endpoints and defaults; `preset: "google"` is the old name and stays an alias. With a provider only its `fields` keys (`client_id`, `client_secret`, `scopes`, `redirect_uri`, `redirect_param`) are read from the body. A site with `redirect_param` (eBay RuName) signs in with Safari only; host login answers `400 {"error": "sign in with Safari for this site"}`.
- `GET /app/v1/notices?limit=100`: `{"notices": [...]}`, newest first. A cron notice carries the `session_id` of its run.
- `GET /app/v1/board`: `{"board": Board|null}`, the Playground board Hermes last published with the `app_board_publish` tool (skill `hermes_app:board`; contract `docs/contract/board.md`).
- `POST /app/v1/devices`: `{token, environment?, kind?}`. `environment` is `production` (default) or `sandbox`; `kind: "widget"` stores the token in `widget_devices.json`, apart from the alert devices. The plugin only stores tokens; it sends no push.
- `POST /app/v1/upload`: raw file body with `Content-Type` and `X-Filename` (percent-encoded), up to 10 MB (the API server's body limit; `413` above). Stores `~/.hermes/uploads/<YYYY-MM-DD>/<8 hex>-<name>` and returns `201 {"path", "name", "size", "mime"}`. `path` is absolute and goes into the run input for the vision or file tools.
- `GET /app/v1/search?q=&limit=30`: full-text match over user and assistant messages, limit at most 50. Returns `{"hits": [{"session_id", "session_title", "message_id", "role", "snippet", "timestamp"}]}`. The snippet marks matches with `**`. Queries under 2 characters give `{"hits": []}`.
- `GET /app/v1/stats`: `{"sessions_7d", "messages_7d", "tool_calls_7d", "sessions_total"}`, all integers, read from `state.db` (zeros when it is missing). Tool calls are the tool result rows. Announced by `stats`.
- `GET /app/v1/files?session=<id>&path=<absolute path>`: an artefact file. The agent hands a file over by writing `MEDIA:<absolute path>` in a reply (Hermes stores the text unchanged). The file is served only when that exact tag occurs in an assistant message of the session: `403` otherwise, `400` for a relative path, `404` when it is not a regular file. `200` streams the file with a guessed `Content-Type` and `Content-Disposition: attachment; filename="<name>"`. Announced by `files`.
- `GET /app/v1/share/actions`: `{"decide_prompt": string|null, "actions": [{"id", "label", "prompt", "match"}]}` for the app's share chooser, read from `<HERMES_HOME>/hermes_app/share_actions.yaml` (see Share actions). Announced by `share_actions`.
- `POST /app/v1/voice/transcribe`: raw audio body, `Content-Type` `audio/mp4`, `audio/x-m4a`, `audio/wav`, `audio/mpeg`, `audio/ogg` or `audio/x-caf`, up to 10 MB (`413` above, `400` for an empty body or another type). `200 {"transcript", "provider"}`; silence and filtered hallucinations give `""`. `502 {"error"}` when the speech-to-text provider fails. Announced by `voice_stt`.
- `POST /app/v1/voice/speak`: `{"text"}`, at most 4000 characters after trimming (`400` otherwise). `200` with the audio, `Content-Type` `audio/mpeg` or `audio/ogg`; `502 {"error"}` when synthesis fails. Announced by `voice_tts`.
- `GET /app/v1/todos?session_id=`: the agent's latest todo list for a session, kept in memory by the `post_tool_call` hook (lost on restart). `200 {"session_id", "todos"}`, `404 {"error": "no plan"}`, `400` without `session_id`.
- `GET /app/v1/sessions/{id}/activity`: what the agent is doing in a session, fed by agent hooks (lost on restart). `{"active", "kind": "run"|"background"|null, "run_id", "api_calls", "tool_calls", "tokens_in", "tokens_out", "started_at", "updated_at", "mode"}`; times are epoch seconds and counters cover the current or last turn. `active` is false after the turn ends or 90 s without a hook, unless a `/v1/runs` run of the session is still live. `kind` is `run` with that run's `run_id`, else `background` (for example the memory review that runs after a turn).
- `GET /app/v1/sessions/{id}/messages?after_id=0&limit=100`: `{"data": [message], "last_id"}`, oldest first, limit at most 200. Same fields as the API server's `GET /api/sessions/{id}/messages`; tool output is cut to 1,500 characters and flagged `"truncated": true`.
- `GET /app/v1/timezone`: `{"timezone"}`, the zone of Hermes (`timezone` in `config.yaml`); `""` means server-local. `PUT /app/v1/timezone` with `{"timezone": "Australia/Perth"}`: returns `{"timezone", "changed", "jobs"}`, `400` for an unknown zone. A new zone is written to `config.yaml` (comments kept), applied to the running gateway, and recurring cron jobs that are not yet due are re-anchored (`jobs` counts them), so a 7:00 job stays at 7:00 local; one-shot and interval jobs keep their instant. Open chats get one line naming the new zone on their next turn. The same zone again changes nothing.
- `PUT /app/v1/sessions/{id}/mode` with `{"mode": "quick"|"deep"|"unlimited"}`: returns `{"mode"}`, `400` for any other value. Kept in memory; the default is `quick`.
- `GET /app/v1/profiles/sessions`: `{"label", "session_ids": [...]}`, the sessions whose response-profile loadout is enabled, with the catalog label. `{"label": null, "session_ids": []}` when no profile catalog is installed.

## Agent sessions (Claude Code)

Under `/app/v1/agents` (feature `agents`) the plugin lists, follows, continues and starts local agent sessions of other
tools on the host. Stage 1 provider: `claude_code` (needs the `claude` CLI; runs use its subscription login, so API-key
variables are removed from the child process). Sessions held by another process (for example a Remote Control
session) are read-only: a run is refused with `409 {"error":"live_elsewhere","open_url"}`; fork the session instead.

| Route | Purpose |
| --- | --- |
| `GET /agents` | Providers with models, efforts, permission modes, capabilities and defaults. |
| `GET /agents/{p}/environments` | Host folders a session can start in. |
| `GET /agents/{p}/sessions?limit=` | Sessions (`live`, `busy`, `open_url`, `options`). |
| `POST /agents/{p}/sessions` | `{environment_id, options}`: a draft session; nothing runs until the first message. |
| `GET` / `PATCH /agents/{p}/sessions/{id}` | Read a session, or set `{options}` for the next runs. |
| `POST /agents/{p}/sessions/{id}/fork` | A draft that forks the session on its first run. |
| `GET /agents/{p}/sessions/{id}/messages` | `?limit=&offset=` or `?after_id=&limit=` (returns `last_id`). |
| `GET /agents/{p}/sessions/{id}/activity` | Run activity (`run_id` when the plugin runs it). |
| `POST /agents/{p}/sessions/{id}/runs` | `{input}` returns `{run_id, session_id}`. `409` when live elsewhere or already running. |
| `GET /agents/{p}/runs/{run}/events` | SSE run events (`message.delta`, `tool.started`, `tool.completed`, `run.completed`, `run.failed`, `run.cancelled`). |
| `GET /agents/{p}/runs/{run}` | `{status, output}`. |
| `POST /agents/{p}/runs/{run}/stop` | Interrupt the run. |

Shapes: `docs/contract/agents-*.json` and `agents-run-events.sse`.

## Host display

Under `/app/v1/display` (feature `display`, announced only when enabled) the app shows and controls the screen of
the Mac that runs Hermes: the whole display, one app, or one window. Off unless the host sets
`HERMES_APP_DISPLAY=1` (macOS only). The helper is `plugin/display/helper/main.swift`, compiled with `swiftc -O`
on first use (or at startup) into `<HERMES_APP_DATA_DIR>/display/`; it needs the Xcode Command Line Tools.

Permissions: grant **Screen Recording** and **Accessibility** to the program that starts the gateway (macOS
attributes both to the process that launched it, not to the helper). Without Screen Recording the frames are blank;
without Accessibility no input is delivered.

| Route | Purpose |
| --- | --- |
| `GET /display/targets` | `{"permissions", "locked", "displays", "apps"}`: displays, running apps and their windows, sizes in points. `404 {"error":"display disabled"}` when off, `503 {"error"}` when the helper is missing, failed or timed out. |
| `GET /display/stream?target=<id>&max=<px>` | WebSocket. `target` is `display:<n>`, `window:<n>` or `app:<bundle id>`; `max` is the long edge in pixels (default 1920, clamped to 640 to 3840). Binary messages are JPEG frames, text messages are `state`, `error` and helper messages. The app acks each frame and sends input (`move`, `click`, `down`, `drag`, `up`, `scroll`, `text`, `key`) as JSON text. A bad `target` or `max` is `400` before the upgrade. |

Only one viewer at a time: a new stream closes the previous one with `{"type":"error","message":"Opened on another device"}`.
The plugin relays messages without reading them; the helper's wire format and the input messages are in
`docs/contract/display-targets.json` and the plan (`docs/plans/0025-host-display.md`).

The app also sends `{"t":"max","px":n}` as text to set the new long edge for the running stream (the card and dock ask for 1280, full screen 1920). Hosts that do not know it ignore it.

Deep links for Hermes to hand over: `hermes://display`, `hermes://display?app=<name>`, `hermes://display?target=<id>`.
A link on its own line in a reply shows as a live card in the chat.

Security: anyone holding the gateway's API key can see and control the desktop, including clicks and typed text. That is
why the feature is off by default. Enable it only where that is acceptable.

## Share actions

Optional `<HERMES_HOME>/hermes_app/share_actions.yaml`; without it the chooser has no host actions and the app
uses its own decide prompt. Entries without `id`, `label` or `prompt`, or with another `match`, are dropped.

```yaml
decide_prompt: "I shared this. Decide what to do with it: {item}"   # optional
actions:
  - id: summarize
    label: Summarize
    prompt: "Summarize this for me: {item}"
    match: url        # url, text, image or any (default)
```

The app replaces `{item}` with the shared item (title and URL, or the text) and appends the user's
instructions, if any, after a blank line.

## Accounts (vault, browser, confirmations)

Off unless `HERMES_APP_ACCOUNTS=1`. The agent can sign in to websites: it fills passwords from a Bitwarden vault (a second account that sees one shared collection), keeps a persistent browser profile signed in, and asks before it spends money. Needs the Bitwarden CLI (`brew install bitwarden-cli`). Routes live under `/app/v1/vault`, and the `app_confirm` tool asks for approval. No route returns a secret. Setup and limits: `docs/plugin.md`, Accounts.

## Voice

The voice routes wrap two Hermes tools, `tools.voice_mode.transcribe_recording` and `tools.tts_tool.text_to_speech_tool`.
The plugin adds no provider of its own: the host chooses providers in the Hermes config.

- Speech to text: run `hermes tools` and enable speech-to-text. The plugin announces `voice_stt` only when
  `stt.enabled: true` is set in `<HERMES_HOME>/config.yaml` and the Hermes voice module imports.
  `stt.language` is the Whisper language hint (default `en`); set `""` to auto-detect.
- Text to speech: `tts.provider` (default `edge`). The plugin announces `voice_tts` when Hermes reports the
  TTS requirements as met (checked at most every 60 s).
- Edge TTS pin: Hermes pins `edge-tts==7.2.7`, which Microsoft's service rejects with `403`. Install `edge-tts==7.3.1`
  into the Hermes environment (`~/.hermes/hermes-agent/venv/bin/pip install edge-tts==7.3.1`) until Hermes updates its pin.
- Audio is converted with `ffmpeg`, so it must be on the host's `PATH`.
- The temp files of both directions are deleted after each request.

## Run budget

The plugin caps tool calls per turn in API server sessions (`api_` session ids). Quick mode allows 12 calls
before each tool result carries a note to answer now, and blocks at 25; deep mode 30 and 60. Web and browser
tools are capped at 4 (quick) or 12 (deep). Override the numbers in `<HERMES_HOME>/hermes_app/budget.json`.
Unlimited mode (`"unlimited"`) switches the guard off: nothing is counted, blocked or noted.

## Site providers (CLI)

```sh
hermes app sites providers                       # ids and names
hermes app sites add ebay --name eBay --provider ebay --client-id APP_ID --redirect-param RUNAME
```

`--provider` replaces `--preset`, which still works. `--redirect-param` is the value sent as
`redirect_uri` when a provider registers a name instead of a URL (eBay RuName); the address you paste
back is matched against `--redirect-uri`. The client secret is asked on the terminal.

## Events for push providers

After storing a notice the plugin emits the plugin event `hermes_app:notice` with the notice dict as
payload (`id`, `kind`, `title`, `body`, `job_id`, `created_at`). Another plugin subscribes with
`ctx.subscribe("hermes_app:notice", callback)` and can send a push. This plugin sends none. Device
tokens registered through `POST /app/v1/devices` are in `~/.hermes/hermes_app/devices.json`.

## Pairing

```sh
hermes app pair [--url URL] [--name NAME]
```

Prints a QR code and the link `hermes://pair?u=<base url>&k=<api key>&n=<name>`. The app scans the
code or opens the link. The base URL is `--url`, else `http://<API_SERVER_HOST or hostname>:<API_SERVER_PORT or 8642>`.
The key is the API server key, read through Hermes's secret routes. Treat the code like a password.

## Install

1. Install the plugin into `~/.hermes/plugins/hermes_app/` and enable it (`hermes plugins enable hermes_app`).
2. Set `HERMES_APP_HOME_CHANNEL` (any non-empty value, for example `app`) in your Hermes env to enable the
   platform and use it as the delivery target for cron jobs and gateway notices (`deliver: hermes_app`).
3. Restart the gateway: `hermes gateway restart`.

## Disclosures

What a user should know before installing (Hermes catalog rule 13):

- Serves the routes above on the API server's port. It opens no listener of its own.
- Reads `~/.hermes/state.db` for search. Writes one ended `cron` session to it for each delivery of a
  `no_agent` cron job (the script's output as the reply), so the run can be answered in the app. Sets a
  `cron` session's `source` to the replying platform (e.g. `api_server`) when you send a message in it,
  so the app lists it as yours.
- Writes uploads to `~/.hermes/uploads/`. Voice requests write audio to the system temp folder for the length of one request.
- Stores notices and device tokens in `~/.hermes/hermes_app/` (`notices.jsonl`, `devices.json`, `widget_devices.json`; override the folder with `HERMES_APP_DATA_DIR`).
- Keeps the agent's todo lists in memory.
- Accounts (off unless `HERMES_APP_ACCOUNTS=1`): runs the Bitwarden CLI (`bw`) and a Chrome profile with DevTools on loopback (`HERMES_APP_BROWSER_PORT`, default 9333). Keeps the API key and the Hermes master password in a 0600 file under `HERMES_APP_DATA_DIR`. Makes network calls only to the Bitwarden server you set and to the sites the agent opens.
- Host display (off unless `HERMES_APP_DISPLAY=1`): starts a local helper that captures the screen and posts clicks and keys. It compiles the helper with `swiftc` and makes no network calls for it.
- The plugin itself makes no network calls, runs no shell commands, starts no background processes, sends no telemetry.
  Voice requests run Hermes's speech tools, which call the speech-to-text and text-to-speech providers you configure
  (edge TTS reaches Microsoft's speech service; a cloud STT provider receives the audio).
- `hermes app pair` reads `API_SERVER_KEY` through `agent.secret_scope` and prints it inside the link. The plugin stores no credentials of its own and reads no `.env` or key files.
- Third-party services: only the speech providers Hermes is configured to use for voice. The app talks to your API server on your own network.
- `tests/`, `.github/` and this README are part of the mirror and are installed with the plugin; they do nothing at runtime.

## Files

- `plugin.yaml`: manifest.
- `__init__.py`: exports `register(ctx)`.
- `adapter.py`: platform adapter (`send()`), event emit, `register(ctx)`.
- `routes.py`: the `/app/v1` routes and their auth wrapper.
- `sites.py`, `site_oauth.py`, `site_providers.py`: site logins, the OAuth flow, the provider table.
- `pair.py`: `hermes app pair`.
- `store.py`: notice classifier, JSONL notice store, device lists.
- `cron_sessions.py`: a chat session for each `no_agent` cron delivery.
- `upload.py`, `search.py`, `todos.py`: upload storage, search query, todo list hook.
- `stats.py`, `files.py`, `share.py`: usage counters, artefact path check, share actions file.
- `voice.py`: speech-to-text and text-to-speech through Hermes's tools, feature check.
- `activity.py`, `transcript.py`, `budget.py`: live activity per session, incremental message reads, run budget.
- `tests/`: pytest tests.

## Tests

```sh
~/.hermes/hermes-agent/venv/bin/python -m pytest -q tests
```

From any directory: the tests find the plugin through `tests/conftest.py`, and `tests/pytest.ini` keeps
pytest from collecting the plugin package itself.
