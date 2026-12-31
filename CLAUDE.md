# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Commands

Run the test suite (from a venv with `requirements.txt` plus `pytest` and `cbor2` installed):

```bash
python3 -m pytest -q -p no:cacheprovider
```

Run a single test:

```bash
python3 -m pytest -q test_app.py::test_design_page_is_public_and_linked_from_the_front_page
```

Run the dev server:

```bash
python3 app.py
```

It reads config from environment variables (all optional, with insecure/local defaults): `MEETINGHOUSE_DB`, `MEETINGHOUSE_ADMIN_PASSWORD`, `MEETINGHOUSE_SECRET_KEY`, `MEETINGHOUSE_UPLOADS`, `MEETINGHOUSE_GEO`, `MEETINGHOUSE_MODELS`, `MEETINGHOUSE_IDCHECK` (`"practice"` for local testing — anyone can approve themselves; unset means nobody can join), `MEETINGHOUSE_MAIL` (unset just records mail in memory), `MEETINGHOUSE_SANDBOX`, `MEETINGHOUSE_DEBUG`, `MEETINGHOUSE_HOST`, `MEETINGHOUSE_PORT`.

Seed a local database with a fake Meeting (eight Members, sample Conversations) for manual testing:

```bash
python3 sandbox.py /path/to/sandbox.db [/path/to/uploads]
```

There is no lint/format tool configured in this repo.

Deploying to the live site (`meetinghouse.ai`) is `bash deploy_local/deploy.sh` — not tracked in git (`deploy_local/` is gitignored, since it holds real secrets in `config.py`). It rsyncs to a `meetinghouse-check` staging copy on the server, runs the full test suite there, and only rsyncs into the live web root if every test passes; otherwise it aborts and the live site is untouched. After a deploy, run `python3 site_check.py` to check both sites as a visitor would.

## Drawings

`static/art/` keeps drawings for the site, described in its README (Charlie's high striker and the Yes/Abstain/No tower among them). Look there before asking the user for a picture again.

## Architecture

**The engine is deliberately pure.** `meetinghouse.py` is an in-memory domain model with no clock, disk, or network access of its own — every action takes an explicit `now` argument. This is what makes the engine's own tests deterministic. Everything the engine doesn't do (wall-clock time, HTTP, sessions, SQLite) is `app.py`'s job: it holds the one in-process `house` object, feeds it real time and real requests, and calls into `persistence.py` after each mutation to snapshot the changed Participant/Topic to SQLite. `persistence.py` can also rebuild an equivalent in-memory `Meetinghouse` from those snapshots on startup.

Login credentials and security (passkeys, email recovery, guess limits — `security.py`) are kept in their own tables, separate from the engine's domain tables, because they aren't a Meetinghouse domain concept (the real-world Participation form arrives by mail, not a signup form).

**Three Committees, one shared mechanic.** The Meetinghouse has Forum (outside matters), Rules (how Meetinghouse itself works, software included), and Jury (temporarily dismissing a Participant) — all three built on the same underlying Topic/Poll mechanics in `meetinghouse.py`, distinguished by `Subsection`.

**Supporting modules, each independent and documented by its own module docstring** (read the top of the file rather than guessing): `groups.py` (recursive group-splitting: Group A splits into AA/AB, etc.), `stewards.py` (the staggered three-Steward vote and the Stewards' list), `animals.py` (each new group is named after an animal from where its Members live; names in the public log as `group_named`, never reused; a group renames itself by a Rules Vote of its own Members), `steward_mail.py` (Stewards replying to the list by email: per-Steward reply addresses, read from an IMAP mailbox by the tick), `ranked.py` (instant-runoff counting, shared by Steward votes, group splits, and Forum Polls that choose it), `idcheck.py` (pluggable outside ID-verification provider, configured via `MEETINGHOUSE_IDCHECK`), `facecheck.py` (Meetinghouse's own duplicate-face check using OpenCV YuNet/SFace), `sameperson.py` (the second-round human appeal when a face match is ambiguous), `geo.py` (postal-code-to-map-location data from GeoNames), `mailer.py` (outgoing email; defaults to recording messages in memory for local testing), `tick_runner.py`/`tick.py` (closing eligible Topics/Polls — runs as a background thread in-process, or standalone via cron on hosts like TigerTech shared hosting where a FastCGI worker's thread can't be relied on to stay alive), `installer.py` (the server installs its own approved software changes: a passed Rules Vote names an exact GitHub commit, which this cron script downloads, tests, and installs only if the tests pass), `sandbox.py` (seeds a fresh, empty-only database with a pretend Meeting for the public practice site; `/sandbox/controls` on the sandbox rebuilds it with more Members, groups and Conversations, remembered in `sandbox_settings.json` for the nightly reset; `/sandbox/tour` links to a live example of every step: each stage of dividing a group, every kind of Forum, Rules and Jury Vote), `treasury.py` (the public record of donations, bills and payments, kept by the Stewards), `downloads.py` (everything public as CSV files, and the Votes as they stood at any moment), `launch.py` (run once on the server at launch: writes `site_launched` in the public log, after which the admin pages are gone for good), `errors.py` (every failing page, sandbox rebuild or tick job goes to `errors.log` and is emailed to `MEETINGHOUSE_ERROR_EMAIL`, throttled; never query strings, forms or cookies; the error page shows the visitor the full report with email addresses and server folders blanked), `site_check.py` (run from any computer after a deploy: loads every important page on the live site and the sandbox, rebuilds the sandbox, checks again; standard library only).

**Some decisions live in the public log.** A passed Rules Vote on an ID-check company or the Fiscal Host is written to the log (`id_company_added`, `id_company_removed`, `fiscal_host_changed`), and the site reads the approved list and the Fiscal Host back from there (`persistence.ApprovedCompanies`, `persistence.FiscalHost`), the same way `installer.py` reads approved software versions.

**The design document lives in two places that must be kept in sync by hand.** The authoritative, editable write-up of how Meetinghouse works is a Claude Doc ("Meetinghouse Design"), not a file in this repo. `templates/design.html` is a static snapshot of that Doc, hand-converted (there is no automated sync): when the Doc changes, `templates/design.html` has to be regenerated/edited to match, including its diagrams, which are hand-drawn static SVGs recreating the Doc's diagram widgets with the site's own fixed color palette (the Doc's diagrams use CSS custom properties that don't exist outside Claude's own rendering). Tests like `test_app.py::test_design_page_is_public_and_linked_from_the_front_page` assert on specific text fragments from the current design page, so they need updating whenever the page's content changes structurally.
