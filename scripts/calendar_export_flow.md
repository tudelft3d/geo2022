# Power Automate flow for exporting the calendar

`scripts/verify_invitations.py` checks the hand-sent assessment invitations
against the coordinator's Outlook calendar, but it cannot read the calendar by
itself: Microsoft Graph needs an app registration, which ICT does not allow.
This flow exports the events as JSON instead, using **standard connectors only**
(the same constraint as `scripts/invitation_flow.md`). There are three ways to
get the JSON out, all without premium:

```
A. flow ──► calendar.json in OneDrive/SharePoint ──► download/sync ──► verify --calendar <path>
B. flow ──► e-mail to yourself ──► copy the body ──► verify --calendar -
C. flow ──► run history ──► copy the action output ──► verify --calendar -
```

A is the most convenient for repeat runs: it produces a real file that OneDrive
syncs to your machine. B is the smallest setup. C needs no extra action at all,
but the output can be large and awkward to copy. All three are read-only.

The script makes no changes: it only compares and writes
`registrations/invitations_verification.md`.

## Build the flow

1. <https://make.powerautomate.com> → **Create** → **Instant cloud flow** →
   trigger **Manually trigger a flow**. Name it e.g.
   `GEO2022 calendar export`.
2. On the trigger, **Add an input** → **Text**, twice: call them `from` and
   `to` (dates as `YYYY-MM-DD`).
3. Add **Get calendar view of events (V3)** (*Office 365 Outlook*, standard;
   Spanish: *Obtener la vista de calendario de los eventos (V3)*):
   - **Calendar Id**: leave empty (the signed-in user's own calendar) or pick
     your calendar.
   - **Start Time**: the `from` token.
   - **End Time**: the `to` token. Both are interpreted as **UTC**, so a
     Kick-off in January 2027 needs a range such as `2026-11-01T00:00:00` to
     `2027-03-01T00:00:00`, not January 2026.
   - **Top Count**: `256` (this action returns at most 256 events). For a
     single round that is normally enough; if a range ever exceeds it, narrow
     the range or page with **Skip Count**.
   Leave the filter and order fields empty.

   Do **not** substitute **Get events (V4)** (*Obtener eventos (V4)*): it has
   no Start/End inputs, so you would have to filter by hand, and it returns a
   recurring meeting as one series instead of its occurrences. The calendar-view
   action is the right one. An export that comes back with January **2026**
   dates means its Start/End inputs were set to 2026, not that the wrong action
   was chosen.
4. Add **one** of these, using the same content expression
   `@{string(body('Get_calendar_view_of_events_(V3)')?['value'])}` (the JSON
   array the script reads):

   **A. Write a file** — *OneDrive for Business* or *SharePoint* →
   **Create file**:
   - **Folder path**: e.g. `/GEO2022` (create the folder once in OneDrive)
   - **File name**: `calendar.json`
   - **File content**: the expression above

   If the connector refuses an existing name, use **Update file** instead, or
   put the date in the file name (`calendar-2026-12-07.json`). With OneDrive
   sync running, the file then appears in a local folder and can be passed
   straight to `--calendar`.

   **B. E-mail it** — *Office 365 Outlook* → **Send an email (V2)** to
   yourself:
   - **Subject**: `GEO2022 calendar export`
   - **Body**: the expression above. Turn HTML off.

   **C. No action** — just save the flow; after each run, open the run
   history, expand *Get calendar view of events (V3)* and copy its output
   (or add a **Compose** action with the expression and copy that).
5. Save.

## Run it automatically

If the flow exists and the saved browser profile (`registrations_profile/`,
shared with `scripts/fetch_registrations.py`) is signed in, one command runs
the flow, downloads `/GEO2022/calendar.json` from OneDrive to
`registrations/calendar.json` and runs the verification:

```sh
python3 scripts/fetch_calendar.py
```

The date range defaults to `2026-11-01`–`2027-03-01`; override with
`--from YYYY-MM-DD --to YYYY-MM-DD`. Use `--no-verify` to only refresh the
file. The flow is found by its Power Automate name (`GEO2022 calendar export`)
and triggered through its manual-trigger URL; the browser is only used for
the Microsoft sign-in and the OneDrive download.

## Run it by hand

1. Power Automate → **Run flow** → run it with a range that covers the round,
   e.g. `from` = `2026-11-01`, `to` = `2027-03-01`.
2. Then, depending on the option you built:

   ```sh
   # A: download the file from OneDrive (or use the synced copy)
   python3 scripts/verify_invitations.py --calendar ~/Downloads/calendar.json

   # B or C: paste the e-mail body / copied output
   pbpaste | python3 scripts/verify_invitations.py --calendar -
   ```

   Save it as `registrations/calendar.json` if you want to keep it: that
   directory is gitignored (the export carries e-mail addresses), so it is safe
   to keep between runs.

The flow's output has the fields the script needs: `subject`, `start`, `end`,
`location`, `attendees` (with `emailAddress.address`), `organizer`,
`isCancelled` and `webLink`.

## Saving an .ics instead

Outlook on the web can produce an `.ics`, but **not a date-range extract**: it
publishes the whole calendar. Go to **Settings → Calendar → Shared calendars →
Publish a calendar**, choose the calendar and **Can view all details**,
publish, and download the **ICS** link. The published range is set server-side
(typically six months either side of today). Afterwards, **Unpublish**: anyone
with the link can read the calendar.

There are three caveats, and they matter here:

- **Published feeds omit the guest list.** Exchange strips `ORGANIZER` and
  `ATTENDEE` when publishing (RFC 5545 forbids them in published calendars),
  so an `.ics` can confirm the title, date, time and room but **not** whether
  the student, supervisors and delegate were invited. `verify_invitations.py`
  detects the missing attendee lists and reports “attendees were not checked”
  rather than flagging everyone as missing. Use the JSON flow above for the
  full check.
- **Publishing may be disabled** by the TU Delft tenant policy
  (`CalendarPublishingEnabled`); if the option is absent, that is why.
- **The link is public** until you unpublish it, so treat it as a secret and
  do not paste it into a git-tracked file (passing it to the script with
  `--calendar <url>` is fine).

A single event can also be saved as `.ics` (right-click → **Save as .ics** in
the newest Outlook web/New Outlook, where available), but that is one file per
Kick-off and still subject to the feed's attendee behaviour. For 8+ assessments
the JSON export is the practical route.

## Direct download with a premium licence

If your account does have Power Automate Premium, the cleanest variant is an
HTTP trigger plus a **Response** action instead of step 4: the flow then returns
the JSON array to the caller, and no file or e-mail is involved:

```sh
curl -s -X POST '<flow trigger URL>' \
  -H 'Content-Type: application/json' \
  -d '{"from":"2026-11-01","to":"2027-03-01"}' \
  | python3 scripts/verify_invitations.py --calendar -
```

Both the *When an HTTP request is received* trigger and the *Response* action
are premium connectors, which is why the standard recipe above avoids them.
The rest of the flow (the *Get calendar view of events* action and the output
expression) is identical.

## What the report checks

For every registration, against the event that matches it (the student's e-mail
address plus Kick-off/Green-light in the subject first; then the student's
address alone, so a recurring supervision meeting such as "Artemi thesis" is
not mistaken for the Kick-off; then the name plus the form word):

- the event exists at all (unless the assessment is still waiting for a room
  or a delegate, in which case it may legitimately be absent);
- the date, start and end time;
- the room, after normalising `BG West 670` / `Room-08.01.West.555` the same
  way `scripts/kickoff_overview.py` does;
- every attendee: student, all supervisors in MyCase, and the delegate (from
  MyCase, or the stand-in in `registrations/corrections.yml`);
- duplicates: a second event for the same student;
- `[TEST]` and cancelled events are ignored/flagged rather than counted.

Aliases such as `b.m.meijers@tudelft.nl` vs `bmmeijers@tudelft.nl` are accepted
and reported as notes, not errors, so a correct invitation is not flagged.

## Caveats

- **The signed-in user's calendar only.** The connector reads the mailbox that
  authorised it, not a shared mailbox. Invitations must have been created by
  (or sent to) that mailbox; the coordinator's own events qualify.
- **A distribution list stays a distribution list.** If a team was invited
  through a mailing list, the event shows the list address, not its members.
  The script reports the member(s) missing; invite the list or the people
  directly, then re-check.
- **Delegates appointed later are not on old events.** That is precisely what
  the check is for: a delegate who joined MyCase after the hand-sent invite
  shows up as a missing attendee.
- **The flow returns at most 256 events.** For a single graduation round that
  is normally ample; if a busy calendar ever exceeds it, narrow the date range
  or use **Skip Count** to fetch the next page.
- **The export is personal data.** It carries student and staff names and
  e-mail addresses. Keep it in a private OneDrive folder (or in
  `registrations/`, which is gitignored) and delete it when the round is
  verified.
- **OneDrive “Create file” may refuse an existing name.** Use **Update file**
  for a fixed `calendar.json`, or date-stamp the file name so each run is a
  new file.
