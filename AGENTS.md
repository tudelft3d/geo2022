# AGENTS.md — geo2022

## What this is

Jekyll static site for TU Delft MSc Geomatics graduation thesis info (GEO2022).  
Hosted at `https://geomatics.bk.tudelft.nl/geo2022/`.

## Commands

```sh
# Local dev (requires Ruby + jekyll, jekyll-redirect-from gems)
jekyll serve --trace

# Production build
jekyll build --trace

# Pull thesis metadata (title, supervisors, planning, agreements, ...) for
# every MyCase case whatever its status (open, closed, on-hold,
# closed-discontinued, ...) into mycase/ (gitignored; requires
# NetID + MFA login in a browser window on first run, python requests +
# playwright). Use to check whether _data/theses_*.yml is complete. Fake
# students registered to test MyCase (e.g. Friso Kaljee, student number
# 5759250) are ignored by the scripts — never add them to the site data.
python3 scripts/fetch_mycase.py

# Clean + enrich the completed-thesis archive (_data/geotheses.yml) from the
# repository record pages (cached in .geotheses_cache/, gitignored; the
# repository's robots.txt asks for a 20 s crawl-delay, so the first full run
# takes ~1.5 h and later runs only fetch new records) and from MyCase's
# closed cases. Writes geotheses.yml.original (backup) and
# reports/geotheses_report.md (issues needing a manual look). Supervisor
# names come out as preferred display names via scripts/preferred_names.yml.
python3 scripts/enrich_geotheses.py           # add --fetch-only / --offline

# Rewrite the archive's supervisors fields through the canonical people
# table in scripts/preferred_names.yml (initials variants -> preferred
# display names). Dry-run by default; only needed after hand-editing
# preferred_names.yml (enrich_geotheses.py routes new ingests through
# the same table). Unmapped strings are reported and block the write.
python3 scripts/apply_preferred_names.py          # add --write to apply

# Expand initials-only student names in the archive to full given names:
# MyCase (closed cases) for recent theses, the thesis PDF's title pages +
# metadata for older ones, all initials-checked against the record form.
# PDFs are cached under .geotheses_cache/pdf/ (robots.txt delay, ~20 s per
# thesis on the first run); evidence goes to reports/student_names_report.md.
# Dry-run by default; unresolved entries keep their initials.
python3 scripts/expand_student_names.py          # add --write / --offline

# Validate the archive data (required fields, canonical links, duplicate
# people; image files when given --img-dir). Exit code is CI-usable.
python3 scripts/check_geotheses.py --img-dir theses/img

# Cross-check the archive against the MSc theses on 3d.bk.tudelft.nl and
# gdmc.nl (both cached in .geotheses_cache/). Investigates archive gaps
# via the repository's Programme field and the GDMC thesis PDFs' title
# pages, and writes reports/missing_theses_report.md (confirmed gaps, candidates
# for a manual look, verified non-Geomatics). Exit 1 while confirmed
# gaps remain; --add appends them to the archive flagged needs_review.
# Hand verdicts go in scripts/verified_theses.yml.
python3 scripts/find_missing_theses.py          # add --offline / --no-pdf

# Sweep the repository for pre-coverage theses (the GDMC / 3dge lists only
# reach back to the archive's start) by supervisor surname: searches the
# repository's search API for MSc theses whose supervisors include someone
# from scripts/geomatics_supervisors.yml, fetches record pages for the
# older ones and writes reports/old_theses_report.md (confirmed gaps, likely,
# name collisions). --add appends the first two buckets flagged
# needs_review; hand verdicts go in scripts/verified_theses.yml.
# --keyword-filter instead sweeps all years through the API's keyword=
# facet filter (the only filter it accepts besides record_type; comma-
# separated tags OR, see scripts/geomatics_keywords.yml), small enough
# that every hit's record page gets fetched and the Programme field
# decides — this is the net that catches theses absent from the external
# lists AND from MyCase (Xu 2024, Šileryte 2015, ...).
python3 scripts/find_old_theses.py          # add --offline / --from-year / --all-years
                                            # / --keyword-filter

# Hunt for papers (journal/conference articles) published on top of the
# archived theses, for entries without a `paper:` field: cross-checks the
# GDMC publication list (which also lists the group's papers), Crossref
# (searched per thesis) and OpenAlex works of each supervisor/student
# (skipped when OpenAlex's free daily budget is exhausted, which happens;
# re-run later), scoring candidates on co-authorship + title/abstract
# similarity. Writes reports/papers_report.md (likely, possible, nothing)
# and self-checks the entries that already carry a paper link
# (Calibration section). Adding an accepted paper is a hand edit of the
# entry's `paper:` field (several at once as a `papers:` list of
# {url, label} entries); rejected candidates go in
# scripts/verified_papers.yml ('verdict: not related'; an entry-level
# 'verdict: no papers' skips a thesis altogether).
python3 scripts/find_papers.py          # add --offline / --limit / --surname

# Sync _data/ongoing_theses.yml (Current Theses page) with MyCase's open
# cases: adds new starters (flagged needs_summary), syncs phases/
# supervisors/official titles, reports who is no longer open. --prune
# removes entries without an open case. Read-only without MyCase data.
python3 scripts/update_theses.py

# Pull the Kick-off and Green-light assessment registrations and the thesis
# topic picks from the Microsoft Forms used for GEO2022. There is no public
# Forms API, so the script calls forms.cloud.microsoft's own formapi endpoints
# with a browser session (persistent profile, reused headlessly; --login when
# the cookies expire). The form links are read from the pages that publish them
# (registration/, potentialtopics/, and rules/ cross-checked) and question
# titles come from the form definitions. Writes registrations/assessments.csv
# and topics.csv (gitignored: names, student numbers, e-mails) and flags
# registrations for students without an open MyCase case, missing dates/rooms
# and double submissions, plus topic picks that disagree with MyCase (which
# always wins) or with the published page. --fill writes a topic title /
# 1st supervisor that MyCase does not have yet into _data/ongoing_theses.yml.
# The forms are authoritative for dates/rooms; mistakes that cannot be fixed
# at the source (a wrong slot, a delegate appointed before MyCase knows) go in
# registrations/corrections.yml, keyed by (form, response_id) and applied on
# every fetch, with a note and a stale-entry warning.
python3 scripts/fetch_registrations.py          # add --login / --fill

# Build the Kick-off overview spreadsheet for the faculty admins from the
# registrations (corrections applied) + topics + mycase/cases/*.json +
# _data/ongoing_theses.yml: one table row per assessment with date/time,
# room, student number and e-mail, thesis title, supervisors and delegate,
# an "Invited" column fed by the hand-sent invitations recorded in
# registrations/corrections.yml, and an "Open items" sheet for missing
# rooms/delegates and rooms booked twice. A "Nov 2026" sheet carries last
# round's kick-offs (registrations/previous_kickoffs.yml, cross-checked
# against MyCase's planning tab) and a "Delegate tally" counts them per
# person across both rounds, for balancing the delegate role. Writes
# registrations/kickoff_overview.xlsx (gitignored: names, numbers, e-mails);
# --csv also writes a plain CSV of the current round, --form greenlight
# tabulates the other form. Offline and takes a second: ALWAYS re-run it
# after fetch_registrations.py and after any change to
# registrations/corrections.yml, a delegate appointment or a MyCase refresh,
# so the sheet the admins were sent never lags behind the forms.
python3 scripts/kickoff_overview.py             # add --csv / --form greenlight

# Send the Kick-off and Green-light calendar invitations: joins the
# registrations with the people in mycase/cases/*.json, holds an invitation
# back until MyCase has the supervisory team and the delegate, and exports the
# ready ones as one JSON batch for a Power Automate flow (standard connectors
# only; scripts/invitation_flow.md) that creates the Outlook meetings and
# mails the attendees. MyCase's planning dates are nominal (it rolls them
# forward itself), so a date there is only compared with the form -- and only
# warned about -- once that milestone carries a time and a room, i.e. an
# actual booking. Paste the batch into the flow, then import the event
# ids it mails back. Idempotent through registrations/invitations_state.json:
# an edited date/time/room/attendee list becomes an update, a vanished
# registration can be cancelled (--cancel-missing). Dry run by default;
# --test uses a dummy student and only the addresses in
# registrations/invite_config.yml (test_to), and real sending additionally
# needs allow_real_send: true there. --send is the premium HTTP-trigger
# alternative.
python3 scripts/send_invitations.py        # add --batch / --import-results -

# Verify the invitations against the coordinator's Outlook calendar: reads an
# export (the JSON from a standard-connector Power Automate flow, or an .ics
# saved from Outlook; see scripts/calendar_export_flow.md), matches each event
# to its registration by the student's e-mail/name, and reports a missing
# event, a wrong date/time/room, a missing attendee (student, supervisor or
# delegate), a cancelled event or a duplicate. Writes
# registrations/invitations_verification.md and exits 1 on differences.
# Assessments still waiting for a room or a delegate are listed with their
# reason and do not fail; a waiting one that does have an event is checked too.
# An .ics from Outlook's "Publish a calendar" works but carries no guest list
# (Exchange strips ATTENDEE), so use the JSON flow for the attendee check.
python3 scripts/verify_invitations.py --calendar registrations/calendar.json
                                            # or --calendar - (pbpaste)

# Run the export flow and verify in one step: triggers the Power Automate flow
# through the saved Microsoft browser profile, downloads /GEO2022/calendar.json
# from OneDrive into registrations/calendar.json and runs verify_invitations.py.
python3 scripts/fetch_calendar.py          # add --no-verify / --from / --to

# Generate cover thumbnails for the archive from the thesis PDFs on the
# repository (entries without a repository record fall back to the GDMC
# PDF their link points at): downloads each PDF in memory (robots.txt
# delay, so a full run takes ~2 h; PDFs are discarded after rendering,
# so nothing multi-MB is kept on disk), renders page 1 into
# theses/img/<image>, assigns image fields where missing and writes
# reports/covers_report.md (blank covers, slides/milestone picks,
# surname mismatches). Re-runs resume from
# .geotheses_cache/covers_progress.yml; --redo-all starts over.
# --keep-pdfs caches the PDFs for offline re-renders; --skip-existing
# leaves existing thumbnails alone.
python3 scripts/thesis_covers.py          # add --skip-existing / --redo-all / --limit
```

## Per-quarter maintenance workflow

After each graduation round (or whenever, really):

1. `python3 scripts/fetch_mycase.py` — refresh MyCase data (login needed).
2. `python3 scripts/update_theses.py` — sync the Current Theses page:
   write a proposal summary (+ image in `ongoing/img/`, name it in the
   entry) for each `needs_summary` starter and drop the flag. See
   "Ongoing-thesis summaries and images" below for how.
3. `python3 scripts/fetch_registrations.py` — pull the Kick-off and
   Green-light registrations and the thesis topic picks from the three
   forms, and work through the "needs a look" list (missing rooms, double
   submissions, students with no open MyCase case, topics that disagree
   with MyCase or with the published page). MyCase wins over the forms for
   topics, but the forms are authoritative for dates and rooms — a mistake
   in a submitted response that the respondent cannot fix goes into
   `registrations/corrections.yml` (keyed by response_id, with a note);
   `--fill` copies a topic title / 1st supervisor that MyCase does not
   have yet into `_data/ongoing_theses.yml` — review that with
   `git diff`. Then appoint the delegates. For the faculty admins,
   `python3 scripts/kickoff_overview.py` turns the registrations into the
   overview sheet (`registrations/kickoff_overview.xlsx`) with the rooms,
   student numbers and delegates filled in as far as they are known. Run it
   at the end of every registration refresh — it is offline and takes a
   second — and again after any later change it consumes (a
   `corrections.yml` edit, a delegate appointed in MyCase + `fetch_mycase.py`,
   a new registration): the sheet is gitignored and not rebuilt by itself,
   so otherwise the admins keep working from a stale copy. Once
   the room is known and the
   delegate is in MyCase, `python3 scripts/send_invitations.py --batch`
   exports the calendar invitations, which you paste into the Power
   Automate flow (`scripts/invitation_flow.md`) and then read back with
   `--import-results -`; a later delegate appointment becomes an update
   through the same script. Invitations sent by hand (recorded in
   `corrections.yml`) are verified separately: export the calendar
   (`scripts/calendar_export_flow.md`), then run
   `python3 scripts/verify_invitations.py --calendar registrations/calendar.json`
   and work through `registrations/invitations_verification.md` — a missing
   attendee, a room that changed after the invite, or a corrected date shows
   up there. Do this before the round starts, not after the first Kick-off.
4. When students have their final thesis: run
   `python3 scripts/enrich_geotheses.py` — it appends closed cases that
   are missing from the archive, fetches their repository records
   (abstract, supervisors, graduation date) and writes
   `reports/geotheses_report.md` for anything needing a manual look. Then
   `python3 scripts/update_theses.py --prune` to drop them from the
   ongoing page.
5. `python3 scripts/check_geotheses.py --img-dir theses/img` —
   validate the archive (errors should stay at zero).
6. `python3 scripts/find_missing_theses.py` — cross-check the archive
   against the GDMC and 3d.bk.tudelft.nl lists (writes
   `reports/missing_theses_report.md`; exit 1 while confirmed gaps remain).
   Add the confirmed gaps (or re-run with `--add`, which flags them
   `needs_review`) and work through the report's candidates.
7. Cover images for new archive entries go into `theses/img/` under the
   entry's `image` filename (salvaged proposal-era images are already
   there for many entries; replace them with final-thesis covers as
   they arrive). `python3 scripts/thesis_covers.py` regenerates them
   from the repository PDFs wholesale and writes `reports/covers_report.md` —
   work through its flags (plain/blank first pages, surname
   mismatches) afterwards. Ongoing-thesis images go into `ongoing/img/`.

Once a year or so (papers appear long after graduation):

8. `python3 scripts/find_papers.py` — look for papers published on top
   of archived theses (`reports/papers_report.md`). Add the good
   candidates to the entries' `paper:` field and record rejected ones
   in `scripts/verified_papers.yml` so they stop reappearing.

## Ongoing-thesis summaries and images

Students upload their graduation plan (A1 proposal) to MyCase as a file
roughly one week before their kick-off, categorised
`msc-gra-project-kickoff` (status may be `draft` or `for_review` — both
are fine to use). Cases in the Preparation phase and freshly created
ones have no files yet; leave those `needs_summary`. The five tab
endpoints fetched by `scripts/fetch_mycase.py` do NOT include uploads —
fetch plans separately, reusing that script's `Tokens`/`MyCase` classes
(import it; if the saved session is older than ~25 min the refresh
fails and a browser login opens):

- list files:  `GET /mycase/api/v1/files/?caseid={case_uuid}`
- download:    `GET /mycase/api/v1/files/{file_id}/download/?caseid={case_uuid}`

Both need the case *UUID* (`case_uuid` in `mycase/cases/*.json`), not
the numeric case id. The download needs a PDF-friendly `Accept` header
(`application/pdf, application/octet-stream, */*`) — the tab API's
`Accept: application/json` returns 406. Check the planning tab's
kick-off dates to see who should have a plan by now.

Summaries (max 100 words, one paragraph):

- Extract the PDF text with pymupdf (`page.get_text()`); extraction is
  usually clean, but lean on abstract / introduction / research
  questions / methodology when tables scramble.
- Third person, present tense, opening "This thesis proposal …",
  covering problem → method/data → goal. No markdown, citations or
  names. Match the register of the existing summaries in
  `_data/ongoing_theses.yml`.
- Delegating one sub-agent per proposal (give it the extracted text,
  these constraints and the registered title) works well; afterwards
  spot-check a few specific claims against the PDF text.
- Set the entry's `summary:` field, delete its `needs_summary:` flag,
  and rewrite the file with `update_theses.write_yaml()` to keep the
  formatting.

Images (`ongoing/img/<firstname>.jpg`, RGB JPEG ≤ 800 px wide):

- Extract the PDF's embedded images with pymupdf
  (`doc.extract_image(xref)`, keep those ≥ 150 px), build a labelled
  contact sheet per student and pick the most representative figure by
  actually looking at it (methodology overview, study-area map, key
  data). Dark-mode figures and text-heavy diagrams read badly at the
  96 px thumbnail size; portrait/square figures work best.
- Figures drawn as vectors are not in the embedded images: locate the
  figure on the rendered page and crop it with
  `page.get_pixmap(dpi=300, clip=rect)`.
- Set the entry's `image:` field to the filename. The thumbnail box is
  A4-shaped with `object-fit: contain`, so wide figures letterbox —
  that is accepted (see juan/josephine/segher), but prefer shapelier
  figures for new entries.

## Deployment

- A push to `main` runs `.github/workflows/jekyll-build.yml`: CI builds
  the site as a check, then calls the publish webhook on the web server
  (a `git pull` + `jekyll build` into `_site`). The webhook is
  `/var/www/update/update2021.php` on geomatics01.bk.tudelft.nl (URL and
  token are the repo secrets `NEW_UPDATE_URL` / `DEPLOY_TOKEN`); nginx
  serves `/geo2022` from `/var/www/courses/geo2021/_site` (the checkout
  kept the pre-rename geo2021 name).
- Since the October 2026 PHP restrictions the server only accepts
  campus/VPN connections, so CI's webhook call fails from GitHub's
  runners and pushes publish late. A daily systemd timer
  `geo2022-update.timer` on geomatics01 (06:17 CET, as `www-data`,
  script `/var/www/update/update-geo2022.sh`) catches up: fetch, and if
  `origin/main` moved, fast-forward + rebuild. Check with
  `systemctl list-timers geo2022-update.timer`, logs with
  `sudo journalctl -u geo2022-update.service`, trigger now with
  `sudo systemctl start geo2022-update.service`.
- Manual publish over VPN: ssh geomatics01.bk.tudelft.nl (via the
  bastion), then `sudo -u www-data /var/www/update/update-geo2022.sh`;
  or curl the webhook with its `X-Deploy-Token` header (URL in the repo
  secrets, token in `/var/www/update/update2021.php`).
- Public mirror (reachable off-campus): `https://tudelft3d.github.io/geo2022/`,
  rebuilt on every push to `main` by `.github/workflows/deploy-pages.yml`
  (Jekyll → GitHub Pages; entirely outside TU infrastructure). It lags
  only by its own build time; the TU site stays the canonical one.

## Structure

| Path | Purpose |
|---|---|
| `_data/ongoing_theses.yml` | Current theses (open MyCase cases), synced by `scripts/update_theses.py` |
| `_data/geotheses.yml` | Completed-thesis archive data (2013–today) |
| `_posts/*.md` | News items (rendered on homepage) |
| `_layouts/` | Jinja-like HTML templates (default, page, post) |
| `_includes/` | Reusable partials (head, thesis_current, thesis_archive) |
| `assets/css/` | Bulma + FontAwesome + custom `geo2022.css` |
| `rules/`, `templates/`, `faq/`, etc. | Content pages (markdown) |
| `ongoing/` | Current Theses page (`/ongoing/`); images in `ongoing/img/` |
| `theses/` | Thesis archive page (`/theses/`); cover images in `theses/img/` |
| `reports/` | Generated maintenance reports (enrichment, covers, cross-checks, student names); written by the scripts above |
| `scripts/fetch_mycase.py` | MyCase metadata fetcher (output gitignored) |
| `scripts/update_theses.py` | Syncs ongoing theses with MyCase open cases |
| `scripts/fetch_registrations.py` | Pulls the assessment registrations and thesis-topic picks from the Microsoft Forms |
| `scripts/kickoff_overview.py` | Builds the Kick-off overview spreadsheet for the faculty admins (`registrations/kickoff_overview.xlsx`), with the previous round and a delegate tally |
| `scripts/send_invitations.py` | Turns the registrations into Outlook invitations: gates on the delegate/room, exports a batch for a standard-connector Power Automate flow, imports the event ids back (dry-run, `--test`, idempotent state; assessments already invited by hand — recorded in `registrations/corrections.yml` — stay out of the batch) |
| `scripts/invitation_flow.md` | Recipe for that Power Automate flow (manual trigger, batch, results e-mail; premium HTTP variant noted) |
| `scripts/verify_invitations.py` | Verifies the invitations against a calendar export (JSON or .ics): missing event, wrong date/time/room, missing attendee, cancellation or duplicate; writes `registrations/invitations_verification.md` |
| `scripts/calendar_export_flow.md` | Recipe for the standard-connector flow that exports the calendar as JSON for `verify_invitations.py` (and the .ics alternative) |
| `scripts/enrich_geotheses.py` | Cleans/enriches the archive from repository records + MyCase |
| `scripts/preferred_names.yml` | Preferred display names for the archive's people (`aliases` = repository/MyCase initials variants) |
| `scripts/apply_preferred_names.py` | Rewrites archive supervisor names through `preferred_names.yml` (dry-run by default) |
| `scripts/expand_student_names.py` | Replaces initials-only student names with full given names (MyCase / thesis PDF title pages; evidence in `reports/student_names_report.md`) |
| `scripts/check_geotheses.py` | Validates the archive data |
| `scripts/find_missing_theses.py` | Cross-checks the archive with the GDMC + 3dge thesis lists |
| `scripts/find_old_theses.py` | Sweeps the repository for pre-coverage theses by supervisor surname (`--keyword-filter` for an all-years, tag-filtered sweep) |
| `scripts/find_papers.py` | Hunts for papers published on top of archived theses (GDMC list + Crossref + OpenAlex) |
| `scripts/thesis_covers.py` | Generates the archive's cover thumbnails from the repository/GDMC thesis PDFs |
| `scripts/geomatics_supervisors.yml` | Supervisor list feeding `find_old_theses.py` (status `yes`/`pending`) |
| `scripts/geomatics_keywords.yml` | Geomatics-typical repository keyword tags for `find_old_theses.py --keyword-filter` |

## Conventions

- Permalinks: `pretty` (no `.html` suffix)
- `future: true` in `_config.yml` — future-dated posts are visible
- Base URL: `/geo2022` (not root)
- CI (GitHub Actions) runs `jekyll build --trace` on push to `main`
- The `jekyll-redirect-from` plugin is available
- No package manager (Gemfile), no asset bundler — raw CSS in `assets/css/`
