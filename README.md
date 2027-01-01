# Agentic Agency Hermes plugin

`agentic_agency` is the Hermes Agent plugin of the Agentic Agency Chat iOS app. It runs inside
Hermes next to the Agentic Agency BFF (binaries: https://github.com/FlorianCP/Agentic-Agency-Chat-App-BFF)
and does these things for the app:

- forwards the served provider and model of each main-loop model call (`post_api_request` hook),
  so the app can show which model answered (the Hermes API no longer reports it since v0.22.3);
- forwards live reasoning deltas (`on_stream_delta` hook, opt-in), so the app can show the
  assistant thinking while it works;
- since 0.2.0, registers an `agentic_agency` messaging platform so Hermes scheduled jobs (cron)
  and the agent itself can deliver messages into app chats. A job created from an app chat
  delivers into that chat; `deliver: agentic_agency` targets the user's "Assistant" inbox chat,
  which the plugin creates on first use. The agent gets an `agentic_agency_notify` tool to reach
  the user proactively. Deliveries are spooled durably, written into the chat's Hermes transcript
  (so the agent knows what it sent), and reported to the BFF, which sends the push. Requires
  Hermes v0.22.5 or newer; on older hosts this part stays inert and the rest keeps working.
  Since 0.2.4 it also works on Hermes v0.23.6, which moved the completion-note and resume-lineage
  calls from `hermes_state.SessionDB` to the storage interface (`persistence_assembly`).
  Only cron results and the notify tool reach the app: Hermes' own host notices (gateway
  online/restart pings, warnings) sent to the inbox home channel are dropped (since 0.2.1).
  Every delivery step (target rewrite, spool, transcript write, BFF receipt, retries, drops) is
  logged as one content-free JSON line keyed by `delivery_id` in Hermes' `gateway.log`, so a
  delivery can be traced end to end together with the BFF and app logs (since 0.2.2).
- since 0.2.3, asks the agent (API sessions such as app chats only) to explain a step that may need approval in one or two
  plain sentences, in the user's language, before it runs: what it will do, why it helps, and any
  loss or interruption. Hermes still decides when approval is needed and runs the approve/deny flow.
- since 0.4.0, gives the agent tools for data on the user's iPhone: Health, location, place alerts,
  calendar, reminders, contacts and alarms. A tool exists only when the user switched on that ability
  in the app. The user picks "Ask each time" or "Always allow" for each ability. The phone checks this
  choice again before it answers. The plugin does not log the data. Needs Hermes v1.1.1 or newer and
  BFF 0.31.0.
- since 0.5.0, gives the agent the tool `secret_key`: it calls a web API with a key that the agent cannot read.
  The key service of BFF v0.32.0 or newer (macOS only, optional) keeps the keys under its own macOS user and
  sends the request. The user enters each key in the app and decides if changes need a question. Without the key
  service Hermes does not see this tool.
- since 0.4.0, asks the user before Hermes fills a saved login into a website. "Always" is stored for
  one login on its own websites. A scheduled task can use a login only after "Always". The plugin never
  reads the password.
- since 0.6.0, tells the BFF which Hermes profile a message comes from. The app shows each profile as an assistant of
  its own. Install the plugin in each profile that the app shows. Needs BFF 0.34.0 for more than one assistant.

Events go to the BFF on localhost (`POST /v1/plugin/events`, `/v1/plugin/deliveries`,
`/v1/plugin/media`) with a dedicated secret that is separate from the app's pairing token. A hook
never blocks or fails a turn, and nothing is logged with message content or the secret. Python
3.11+ standard library only; no third-party dependencies. Telemetry works with Hermes v0.22.2 and
v0.22.5.

This repository contains release builds only. Every commit is one release, tagged
`v<version>`; the head of `main` is the latest release. The source and the authoritative
runbooks live in the app repository (`hermes-plugin/`, `bff/PLUGIN.md`, `bff/SETUP.md`).

## Install (per Hermes profile)

Install pinned to the full release commit, never a moving branch:

```sh
export HERMES_HOME=/path/to/the/profile/home
hermes plugins install FlorianCP/Agentic-Agency-Chat-App-Hermes-Plugin --ref <full-40-char-commit> --no-enable
```

Then create `$HERMES_HOME/agentic_agency/plugin.json` with mode 0600 (directory 0700):

```json
{"bff_url":"http://127.0.0.1:8643","secret":"<the plugin secret also set as plugin.secret in the BFF config>"}
```

and merge into that profile's `config.yaml`:

```yaml
plugins:
  enabled:
    - agentic_agency
  stream_reasoning_deltas: true
```

Then load the plugin in this profile. The Hermes gateway needs no restart:

```sh
hermes plugins disable agentic_agency
hermes plugins enable agentic_agency
```

If the Hermes dashboard runs as its own service, restart it, because it loads the plugin too. Then confirm in the BFF capabilities that the plugin reports `connected: true` with the expected
version, and that `plugin.profiles` lists each profile. A missing or wrongly permissioned
config file leaves the plugin inert with a single warning. Scheduled delivery needs no extra
configuration; if the profile restricts `platform_toolsets`, add `agentic_agency` to the relevant
lists and keep `cronjob` for `api_server`.

## Update and removal

- Update: `hermes plugins install FlorianCP/Agentic-Agency-Chat-App-Hermes-Plugin --force --ref <new-full-commit>`
  in each profile, then "disable" and "enable" as above.
- Disable: `hermes plugins disable agentic_agency`. Remove: `hermes plugins remove agentic_agency`,
  then delete `$HERMES_HOME/agentic_agency/` (config, delivery spool and state) and remove
  `plugin.secret` from the BFF config.
