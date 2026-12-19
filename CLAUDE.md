# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with
code in this repository.

## What this is

A small, local, read-only CLI that reports the status of Home Connect
appliances (currently just a Bosch dishwasher) on demand — "what is it doing,
does it need anything?" — with no write path. Alongside the on-demand CLI, a
recorder (`homeconnect-recorder`) can run in the background, holding the
vendor's event stream open and appending observed state transitions to
`data/events.jsonl`, so that questions like "how often does it run" have an
answer the on-demand API cannot give. See `README.md` for user-facing setup
and usage, and
`docs/superpowers/specs/2026-08-26-home-connect-status-cli-design.md` for the
full design record, including the live-probe findings that shaped it.

## Hard rules (global constraints — do not relax without an explicit, separate decision)

- **Read-only, enforced twice.** The OAuth token requested in `auth.py` is
  `IdentifyAppliance Monitor` and nothing else — both scopes are read-only.
  On top of that, `api.py` exposes only `get()`; there is no `post`, `put` or
  `delete` method anywhere in the codebase, so a write cannot be issued even
  by accident. Do not add one without a separate, explicitly approved change.
- **Never request the `Settings` scope.** There is no read-only settings
  scope in the Home Connect API — `Settings` grants read *and* modify
  together — so it is never requested, and things like `PowerState` or
  `ChildLock` are out of reach by design, not oversight.
- **No live API calls in the test suite.** Tests run only against recorded
  JSON fixtures under `tests/fixtures/`. Never verify behaviour, fix a bug,
  or check anything by invoking the real API or the real CLI or recorder — a
  live run reads a 1Password named pipe (a blocking read), can rotate the
  stored refresh token in the Keychain, and spends real, limited daily quota.
  Do not run `launchd/install.sh`, `launchd/uninstall.sh`, `launchctl load`,
  or `homeconnect-recorder` as a way of checking this codebase; the recorder
  is exercised only through its unit tests.
- **Coverage honesty is load-bearing.** An uneventful hour and an unwatched
  hour must never be allowed to look the same, in the log or in what
  `homeconnect history` prints. Where `coverage_gap` records exist, `report.py`
  declares every alert count a floor, because an alert that fired whilst
  nothing was listening was never seen. Do not "fix" a gap-heavy report by
  loosening this.
- **Alerts are arrivals, never a state.** The API sends no all-clear: salt
  reports that it is low and nothing is ever sent to say it was refilled. So
  `report.alerts()` records *when* each alert fired and nothing else, and
  `homeconnect history` never prints `ok` for a consumable — an earlier
  version derived one from the absence of "Present", which is a claim the API
  cannot support. The full arrival record, and the intervals between
  arrivals, are what `history -x` exists to show; this is also why the event
  log is never pruned.
- **Some keys can only ever arrive on the stream.** `store.EVENT_ONLY_KEYS`
  names them: every alert event the API defines for these appliances (not
  only those heard so far), `ProgramFinished`/`ProgramAborted`, and
  `SelectedProgramme`. A new alert key must be added there. A poll cannot
  read any of them, so `daemon.observe()` carries them forward from
  last-known state instead of rebuilding them. Removing that carry-forward
  reintroduces the worst bug this codebase has had — an hourly poll writing
  `SaltNearlyEmpty: "Present" -> null`, an arrival the appliance never sent
  and the report cannot tell from a real one.
- **One concept, one name in the log.** The poll writes `Programme`; the
  stream says `ActiveProgram`. `daemon._STREAM_KEY_ALIASES` folds stream keys
  onto the poll's namespace as events are applied. Anything added to one
  source's vocabulary must be reconciled with the other's.
- **Gap lengths are measured on the wall clock, never `time.monotonic()`.**
  On macOS the monotonic clock is `CLOCK_UPTIME_RAW` and does not advance
  while the machine sleeps, so it measures an overnight sleep as seconds —
  and this recorder runs on a laptop that sleeps. See
  `store.elapsed_seconds`.
- **The event log is unrebuildable and never auto-deleted.**
  `data/events.jsonl` has no source of truth to rebuild from — the vendor
  API exposes no history. Nothing in this codebase, including
  `launchd/uninstall.sh`, deletes it.
- **`data/recorder.log` and `data/recorder.err` are not rotated.** The
  LaunchAgent points `StandardOutPath`/`StandardErrorPath` straight at these
  files with no size or age limit, and this is meant to run for months. No
  rotation mechanism has been built — that would be disproportionate for a
  single-process background tool — so if the recorder ever enters a restart
  loop these files will grow quickly. They are the first place to look when
  something is wrong.
- **Terminal output is designed, never dumped.** Every change touching what
  a person reads in the terminal must leave it looking better: headings,
  sections, aligned columns, colour with meaning, widths measured before
  styling. See the workspace rule in `../CLAUDE.md`; `report.py` (history)
  and `present._render_verbose` are the reference examples. `--json` stays
  plain.
- **British English** throughout — code comments, variable and function
  names, CLI output, commit messages, documentation.
- **Never commit directly to `main`.** Always work on a feature branch.
- **No credentials, and no personal identifiers, in anything committed.**
  This repository is intended to become public. That means no client IDs or
  secrets, no real email addresses, no hostnames, no developer-portal user
  IDs, no appliance identifiers (serial, FD, Z or E-numbers, `haId`s), and
  no absolute `/Users/<name>/...` paths in any tracked file. Identifiers
  live only in the untracked `data/appliances.json`. The household's
  appliance labels (the `ha` values in the log, such as those in
  `tests/test_report.py`) are not identifying and may be committed.

## Module map

```
src/homeconnect/
  auth.py         OAuth2 device flow; refresh token held in the macOS Keychain
  api.py          GET-only HTTP client; maps API error keys to typed exceptions
  appliances.py   enumerate appliances, fetch per-appliance status + programme
  present.py      renderers keyed by appliance type, with a generic fallback
  cli.py          Click entry point (bare command, `--verbose`, `--json`,
                  `-a/--appliance`, `auth`, and `history`)
  stream.py       SSE line parsing and reconnection-backoff timing; opens no
                  connection itself
  store.py        append-only `events.jsonl`, `state.json`, and the advisory
                  single-instance lock, all under `data/` — anchored to the
                  repository root, or `HOMECONNECT_DATA_DIR` if set; also
                  reads the hand-written, never-committed `appliances.json`
                  of identifiers the API does not give (serial, FD, Z,
                  versions), shown by `--verbose` and `--json`
  daemon.py       the recorder loop: seed, listen, reconcile, mark gaps;
                  the `homeconnect-recorder` console-script entry point
  report.py       turns the event log into answers (`homeconnect history`,
                  and `-x` for the full record of cycles and alerts with the
                  intervals between them), honest about what a coverage gap
                  leaves unseen
launchd/
  com.homeconnect.recorder.plist   tracked template; __REPO__ placeholder,
                                    no real path
  install.sh, uninstall.sh         substitute the real repo path and
                                    (un)install the per-user LaunchAgent
```

- **`auth.py`** — one-off device-flow consent. Client ID/secret come from a
  1Password-mounted `.env` at the repository root (never committed). That file
  is a **FIFO**, not a regular file: it yields its contents only once 1Password
  attaches as a writer, which needs the app unlocked. `load_dotenv()` opens it
  *blocking*, so with 1Password locked it hangs indefinitely — and since
  `load_credentials()` is the first thing `daemon.main()` does, that hang used
  to happen at boot, before the recorder logged anything, with `KeepAlive`
  powerless because the process never exited. `load_dotenv_bounded()` now reads
  it under `ENV_READ_TIMEOUT` (O_NONBLOCK plus a poll for the writer) and
  raises `CredentialsUnavailable` (a `MissingCredentials`) naming 1Password.
  The recorder's `wait_for_credentials()` waits that out in-process, logging
  once when it starts waiting and once when it gets in; a plain
  `MissingCredentials` — the read worked but the ID is absent — still exits.
  The credentials are then held in memory for the life of the process, which
  is why the recorder must not exit to recover from an outage: a fresh process
  has to read the `.env` again, and 1Password is usually locked by then (see
  `COVERAGE_ESCALATION_SECONDS`). The refresh token is stored in the Keychain and rotates on every use; the
  rotated value is always written back, since Home Connect invalidates the
  previous one.
- **`api.py`** — thin wrapper over `https://api.home-connect.com/api`.
  Exposes `get(path)` only. Distinguishes `NoProgrammeActive` (the ordinary
  idle state — the API returns `404` here, not the documented `409`) from
  genuine errors like `NotAuthorised`, `QuotaExceeded` and `ApplianceOffline`.
- **`appliances.py`** — `GET /homeappliances`, then per-appliance `GET
  /status` and `GET /programs/active`. Returns plain dataclasses
  (`Appliance`, `Programme`, `ApplianceState`); knows nothing about display
  formatting. An offline appliance is reported without further calls.
- **`present.py`** — a registry of renderers keyed on appliance `type`
  (`Dishwasher` is the only one implemented). An unrecognised type falls back
  to a generic renderer showing only the shared `BSH.Common.*` fields, so a
  future oven or other appliance degrades to a useful summary rather than
  crashing. Uses a `display_width()` helper rather than `len()` for column
  alignment, since warning glyphs are double-width.
- **`cli.py`** — Click entry point. Routes every exception that can come from
  the API or the credential store through one `_run()` helper, so failures
  turn into a guidance message (e.g. "run `homeconnect auth`") rather than a
  traceback.

## Registered application state

The Home Connect developer-portal application backing this tool stays in
*development* state, which binds it to the single Home Connect account used
to run `homeconnect auth`. That is intentional and sufficient for personal
use. Serving a second account would require the portal's production-approval
process, which is out of scope and not planned.

## What the API cannot provide (do not go looking for it)

Confirmed by probing the live API, not assumed from documentation:

- **No energy, water, cycle-count or run-history data exists at all**, even
  though the Home Connect app displays all of it. There is no endpoint for
  it, documented or otherwise.
- **Salt, rinse aid and machine-care reminders are not status fields.**
  Requesting any of them as a status returns `409 SDK.Error.UnsupportedStatus`
  — they exist only as change-only events on the SSE stream. An on-demand
  command, by construction, cannot see them.

Both of these were the reason a background event listener was considered and
then deliberately deferred (see the design spec's "Phase 2" section). It has
since been built, under its own design record
(`docs/superpowers/specs/2026-08-26-home-connect-event-recorder-design.md`),
as `daemon.py`, `store.py`, `stream.py` and `report.py` — see the module map
above. It is still the only route to anything resembling energy use, water
use, cycle counts or run history: it derives them by observing transitions
over time, never by querying an endpoint that does not exist. Do not add
further scope beyond what that spec covers (e.g. a second daemon, a
database, a web UI) without a separate spec — the value of this tool is
being small enough to trust.

## Testing

Run with:

```bash
uv run pytest                  # the full suite, before a PR
uv run pytest -m "not slow"    # quick core while developing (slow tests are @pytest.mark.slow)
```

Fixtures live under `tests/fixtures/` (recorded appliance list, idle status,
and an idle `/programs/active` response); other states used in the tests are
built inline as dataclasses. No network access happens in the suite.

### Why the launchd agent execs `uv` directly

`ProgramArguments` invokes the resolved `uv` binary with no shell in between.
An earlier version used `/bin/sh -lc` so that a login shell would put `uv` on
the `PATH`. That is unnecessary now that `install.sh` resolves `uv`'s absolute
path at install time, and it was actively harmful: a login `/bin/sh` sources
the user's profile, and any profile line using bash or zsh syntax that POSIX
`sh` cannot parse — RVM's hook, for instance — writes a syntax error into
`recorder.err` on every start. The recorder still ran, but its error log opened
with a failure that had nothing to do with it, which is exactly the noise you
do not want in the first place anyone looks when something is wrong.

