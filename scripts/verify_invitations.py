#!/usr/bin/env python3
"""Verify the assessment invitations against the coordinator's calendar.

registrations/corrections.yml records which assessments were invited by hand,
but a record is not proof. An invitation can have gone to the wrong address, at
the wrong time, or in the wrong room, and a delegate appointed after the
invitation went out never made it onto the event. This script reads the events
from the coordinator's Outlook calendar and compares each one with what the
pipeline expects:

  registrations/assessments.csv   date, time and room (corrections applied)
  registrations/corrections.yml   delegates and hand-sent invitations
  mycase/cases/*.json             student, supervisors and delegate e-mails

The expected invitation is built by scripts/send_invitations.py itself, so the
check uses exactly the same people, subject and room that the flow would send.

The calendar is read offline from an export. Microsoft Graph is deliberately
not used (ICT does not allow an app registration); two exports work:

  - the JSON returned by the standard *Get calendar view of events (V3)*
    Power Automate action, mailed to yourself (scripts/calendar_export_flow.md);
  - an .ics file saved from Outlook (the whole calendar; events are filtered
    here by date and by the assessment's student). Note that Outlook's
    published .ics feed omits ORGANIZER and ATTENDEE by design, so an .ics can
    only confirm the date, time, room and title; the script detects that and
    says the guest list was not checked.

Usage:

  python3 scripts/verify_invitations.py --calendar registrations/calendar.json
  pbpaste | python3 scripts/verify_invitations.py --calendar -
  python3 scripts/verify_invitations.py --calendar calendar.ics --form kickoff

Writes registrations/invitations_verification.md and exits 1 while an
assessment that should have been invited is missing from the calendar, or its
date, time, room or attendees disagree. Assessments still waiting for a room or
a delegate are listed with their reason and do not fail the check (unless an
event for them exists, in which case it is verified too).
"""

import argparse
import datetime as dt
import json
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path
from zoneinfo import ZoneInfo

import enrich_geotheses as eg  # shared name matching
import send_invitations as si  # expected invitations and form metadata

REPO_ROOT = Path(__file__).resolve().parent.parent
REG_DIR = REPO_ROOT / "registrations"
REPORT_PATH = REG_DIR / "invitations_verification.md"
TZ = ZoneInfo("Europe/Amsterdam")

# Windows time-zone names that Microsoft 365 returns instead of IANA ones.
WINDOWS_TZ = {
    "w. europe standard time": "Europe/Amsterdam",
    "romance standard time": "Europe/Brussels",
    "utc": "UTC",
    "coordinated universal time": "UTC",
}
MISSING_ROOMS = {"", "TBA", "TBD", "TBC", "?", "-"}
FORM_WORDS = ("kick-off", "kick off", "kickoff", "green-light", "green light",
              "greenlight", "assessment")


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------

def clean_room(room: str) -> str:
    """Canonical room code, the same rule as scripts/kickoff_overview.py.

    "room BG+West 560", "BG West 670" and "Room-08.01.West.555" become
    "BG+.West.560", "BG.West.670" and "01.West.555"; a missing room becomes "".
    A location can also combine a virtual-meeting label and a room
    ("Microsoft Teams Meeting; BG.West.670"); only the physical part counts.
    """
    text = re.sub(r"\s+", " ", str(room or "")).strip()
    if not text or text.upper() in MISSING_ROOMS:
        return ""
    parts = [p.strip() for p in re.split(r"[;|]", text) if p.strip()]
    physical = [p for p in parts
                if not re.search(r"\b(teams|zoom|online|webex|virtual)\b", p,
                                 re.I)]
    if physical:
        text = physical[0]
    elif parts:
        return ""
    # A room booked as a resource arrives as its mailbox address
    # (BG.West.670@tudelft.nl); the local part is the room code.
    text = re.sub(r"@.*$", "", text)
    text = re.sub(r"^room[-\s]+", "", text, flags=re.I)
    if "+" in text or re.search(r"\d", text):
        text = re.sub(r"\s*\+\s*", "+", text)
        text = re.sub(r"\s+", ".", text)
        # "BG+" is the mezzanine floor above BG, not a separator, so it keeps
        # its plus and gets the dot before the next part ("BG+West 560" ->
        # "BG+.West.560"). Any other plus separates parts ("01+West+555").
        text = re.sub(r"(?i)^(BG\+)\.?(?=[A-Za-z])", r"\1.", text)
        text = re.sub(r"\+(?!\.|$)", ".", text)
    parts = text.split(".")
    if (len(parts) > 3 and len(parts[0]) == 2 and parts[0].isdigit()
            and len(parts[1]) == 2 and parts[1].isdigit()):
        text = ".".join(parts[1:])
    # The room signs write "West" but the Forms sometimes return
    # "01.west.230".  Normalise the case of room-code components, keeping
    # the BG building code uppercase; plain names ("Hall P") are untouched.
    if "+" in text or re.search(r"\d", text):
        text = ".".join(
            part.upper() if part.upper() in ("BG", "BG+") else part.title()
            for part in text.split("."))
    return text


def email_key(address: str) -> str:
    """Address comparison key: case-insensitive, dots in the local part ignored.

    TU Delft hands out aliases that differ only by dots (b.m.meijers@ and
    bmmeijers@ are the same person), and the Forms responses mix them. Matching
    on the key avoids reporting a correct invitation as a missing attendee;
    when only the key matches, the report says so as an alias note.
    """
    address = (address or "").strip().lower()
    if "@" not in address:
        return address
    local, domain = address.rsplit("@", 1)
    return local.replace(".", "") + "@" + domain


def zone_for(name: str):
    """IANA zone for an ICS TZID / Graph timeZone, Amsterdam as the fallback."""
    name = (name or "").strip()
    if name.lower() in WINDOWS_TZ:
        name = WINDOWS_TZ[name.lower()]
    if name.startswith("/"):
        # /freeassociation.sourceforge.net/Europe/Amsterdam
        parts = [p for p in name.split("/") if p]
        name = "/".join(parts[-2:]) if len(parts) >= 2 else ""
    try:
        return ZoneInfo(name) if name else TZ
    except (KeyError, ValueError, OSError):
        return TZ


def parse_datetime(value, timezone_hint: str = ""):
    """A JSON/Graph date-time as an aware datetime in Amsterdam, or None.

    Accepts a string or Graph's {"dateTime": ..., "timeZone": ...} object,
    ISO strings with a Z or an offset, a naive string (interpreted in
    timezone_hint, then Amsterdam) and 7-digit fractional seconds.
    """
    if isinstance(value, dict):
        timezone_hint = value.get("timeZone") or timezone_hint
        value = value.get("dateTime") or value.get("date") or ""
    text = str(value or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    text = re.sub(r"(\.\d{6})\d+", r"\1", text)
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
            try:
                parsed = dt.datetime.strptime(text, fmt)
                break
            except ValueError:
                continue
        else:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=zone_for(timezone_hint))
    return parsed.astimezone(TZ)


def name_in_text(name: str, text: str) -> bool:
    """True when a display name appears in free text (subject, etc.).

    Exact full name first; otherwise surname plus a given-name initial, which
    copes with "Kick-off Carmel Verhaeghe" and with reordered or doubled names.
    """
    text_key = si.normalise(text)
    if not text_key:
        return False
    name_key = si.normalise(name)
    if name_key and name_key in text_key:
        return True
    surname, given = eg.split_full_name(name)
    tokens = text_key.split()
    if not surname or not all(t in tokens for t in si.normalise(surname).split()):
        return False
    if not given:
        return True
    initial = si.normalise(given[0])[:1]
    return any(token.startswith(initial) for token in tokens)


def person_matches(expected_name: str, actual_name: str) -> bool:
    surname, given = eg.split_full_name(expected_name)
    entry = {"surname": surname, "name": " ".join(given)}
    return eg.names_match(entry, actual_name)


def address_matches_name(address: str, name: str) -> bool:
    """True when an e-mail address looks like the person's name.

    The calendar export carries addresses without display names, so an alias
    with a different domain (ravi.peters@3dgi.nl for Ravi Peters, whose MyCase
    address is r.y.peters@tudelft.nl) would otherwise look like a missing
    attendee. Accept the full name in the local part, or the surname plus the
    first initial.
    """
    local = (address or "").split("@")[0]
    tokens = [t for t in re.split(r"[^a-z0-9]+", si.normalise(local)) if t]
    name_tokens = [t for t in si.normalise(name).split() if t]
    if not tokens or not name_tokens:
        return False
    if all(token in tokens for token in name_tokens):
        return True
    surname, given = eg.split_full_name(name)
    surname_tokens = [t for t in si.normalise(surname).split() if t]
    if surname_tokens:
        initial = si.normalise(given[0])[:1] if given else ""
        surname_joined = "".join(surname_tokens)
        # Initials-style TU addresses join the surname particles and put the
        # initials in front: P.J.M.vanOosterom for Peter van Oosterom.
        if initial and any(token.startswith(initial) for token in tokens) \
                and (all(token in tokens for token in surname_tokens)
                     or surname_joined in tokens):
            return True
    return False


# --------------------------------------------------------------------------
# Reading the calendar export
# --------------------------------------------------------------------------

def read_calendar_text(path: str) -> str:
    if path == "-":
        return sys.stdin.read()
    if re.match(r"https?://", path):
        try:
            with urllib.request.urlopen(path, timeout=60) as response:
                return response.read().decode("utf-8", "replace")
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            raise SystemExit(f"Cannot download the calendar: {error}")
    try:
        return Path(path).read_text(encoding="utf-8")
    except OSError as error:
        raise SystemExit(f"Cannot read the calendar export: {error}")


def unfold_ics(text: str) -> list:
    """Unfold the folded lines of an .ics file (a leading space continues)."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = []
    for line in text.split("\n"):
        if line[:1] in (" ", "\t") and lines:
            lines[-1] += line[1:]
        else:
            lines.append(line)
    return lines


def ics_unescape(value: str) -> str:
    return re.sub(r"\\([\\;,nN])",
                  lambda m: "\n" if m.group(1) in "nN" else m.group(1),
                  value)


def split_ics_line(line: str) -> tuple:
    head, _, value = line.partition(":")
    name, *param_parts = head.split(";")
    params = {}
    for part in param_parts:
        key, _, val = part.partition("=")
        params[key.upper()] = val.strip('"')
    return name.upper(), params, value


def parse_ics_datetime(value: str, params: dict):
    """DTSTART/DTEND value -> aware Amsterdam datetime; all-day events skipped."""
    value = value.strip()
    if "T" not in value:
        return None
    tzid = params.get("TZID")
    try:
        if value.endswith("Z"):
            parsed = dt.datetime.strptime(value[:-1], "%Y%m%dT%H%M%S")
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        else:
            try:
                parsed = dt.datetime.strptime(value, "%Y%m%dT%H%M%S")
            except ValueError:
                parsed = dt.datetime.strptime(value, "%Y%m%dT%H%M")
            parsed = parsed.replace(tzinfo=zone_for(tzid))
    except ValueError:
        return None
    return parsed.astimezone(TZ)


def mailto(value: str) -> str:
    value = value.strip()
    return value[7:] if value.lower().startswith("mailto:") else value


def parse_ics_events(text: str) -> list:
    events, current = [], None
    for line in unfold_ics(text):
        if line.strip() == "BEGIN:VEVENT":
            current = {"subject": "", "start": None, "end": None,
                       "location": "", "attendees": [], "organizer": "",
                       "cancelled": False, "uid": "", "web_link": ""}
            continue
        if line.strip() == "END:VEVENT":
            if current:
                events.append(finish_event(current))
            current = None
            continue
        if current is None:
            continue
        name, params, value = split_ics_line(line)
        if name == "SUMMARY":
            current["subject"] = ics_unescape(value)
        elif name == "DTSTART":
            current["start"] = parse_ics_datetime(value, params)
        elif name == "DTEND":
            current["end"] = parse_ics_datetime(value, params)
        elif name == "LOCATION":
            current["location"] = ics_unescape(value)
        elif name == "STATUS":
            current["cancelled"] = value.strip().upper() == "CANCELLED"
        elif name == "UID":
            current["uid"] = value.strip()
        elif name == "ORGANIZER":
            current["organizer"] = mailto(value)
        elif name == "ATTENDEE":
            kind = params.get("CUTYPE", "").upper()
            role = params.get("ROLE", "").upper()
            current["attendees"].append({
                "email": mailto(value),
                "name": ics_unescape(params.get("CN", "")),
                "room": kind in ("ROOM", "RESOURCE"),
                "optional": role == "OPT-PARTICIPANT",
            })
    return [event for event in events if event]


def attendee_texts(value) -> list:
    """Semicolon-separated attendee strings from the Outlook V2/V3 action."""
    if isinstance(value, str):
        return [part.strip() for part in value.split(";") if part.strip()]
    if isinstance(value, list):
        return [str(part).strip() for part in value if str(part).strip()]
    return []


def split_attendee_text(text: str) -> tuple:
    """"Doe, John <j.doe@x>" or "mailto:j.doe@x" -> (name, address)."""
    match = re.search(r"<([^>]+)>", text)
    if match:
        return text[:match.start()].strip().strip('"'), match.group(1).strip()
    address = text[7:] if text.lower().startswith("mailto:") else text
    return "", address.strip()


def json_attendees(item: dict) -> list:
    """Attendees from either connector shape.

    *Get calendar view of events (V3)* returns the connector's
    `GraphCalendarEventClientReceive` shape, with `requiredAttendees`,
    `optionalAttendees` and `resourceAttendees` as semicolon-separated strings.
    Other exports (or a Graph action) may carry an `attendees` array of objects
    with `emailAddress`. Both are accepted.
    """
    attendees = []
    raw = item.get("attendees")
    if isinstance(raw, list) and raw:
        for attendee in raw:
            if isinstance(attendee, str):
                name, address = split_attendee_text(attendee)
                attendees.append({"email": address, "name": name,
                                  "room": False, "optional": False})
                continue
            address = attendee.get("emailAddress") or {}
            email = address.get("address") if isinstance(address, dict) else ""
            name = address.get("name") if isinstance(address, dict) else ""
            kind = str(attendee.get("type") or "").lower()
            attendees.append({
                "email": email or attendee.get("address")
                         or attendee.get("email") or "",
                "name": name or attendee.get("name") or "",
                "room": kind in ("room", "resource"),
                "optional": kind == "optional",
            })
        return attendees
    for key, room, optional in (("requiredAttendees", False, False),
                                ("optionalAttendees", False, True),
                                ("resourceAttendees", True, False)):
        for text in attendee_texts(item.get(key)):
            name, address = split_attendee_text(text)
            if address:
                attendees.append({"email": address, "name": name,
                                  "room": room, "optional": optional})
    return attendees


def normalise_json_event(item) -> dict:
    """One event from a Graph / Power Automate JSON export, or {} if unusable."""
    if not isinstance(item, dict):
        return {}
    if item.get("isAllDay"):
        return {}
    location = item.get("location")
    if isinstance(location, dict):
        location = (location.get("displayName") or location.get("name") or "")
    organizer = item.get("organizer") or {}
    if isinstance(organizer, dict):
        address = organizer.get("emailAddress") or {}
        organizer = address.get("address") if isinstance(address, dict) else ""
    return finish_event({
        "subject": item.get("subject") or item.get("title") or "",
        # startWithTimeZone carries the offset; the plain start is naive.
        "start": parse_datetime(item.get("startWithTimeZone")
                                or item.get("start")
                                or item.get("startTime")),
        "end": parse_datetime(item.get("endWithTimeZone")
                              or item.get("end")
                              or item.get("endTime")),
        "location": str(location or ""),
        "attendees": json_attendees(item),
        "organizer": str(organizer or ""),
        "cancelled": bool(item.get("isCancelled") or item.get("is_cancelled")),
        "uid": str(item.get("uid") or item.get("id") or ""),
        "web_link": str(item.get("webLink") or item.get("web_link") or ""),
    })


def finish_event(event: dict) -> dict:
    """A room attendee without a physical location still describes the room."""
    if not clean_room(event.get("location")):
        for attendee in event.get("attendees") or []:
            if attendee.get("room") and attendee.get("email"):
                event["location"] = attendee["email"]
                break
    return event


def load_events(path: str) -> list:
    text = read_calendar_text(path).lstrip("\ufeff").strip()
    if not text:
        raise SystemExit("The calendar export is empty.")
    if "BEGIN:VEVENT" in text:
        return parse_ics_events(text)

    try:
        data = json.loads(text)
    except ValueError:
        # A pasted e-mail body may carry a greeting and signature around the
        # JSON array the flow mailed.
        start, end = text.find("["), text.rfind("]")
        if start < 0 or end <= start:
            raise SystemExit("No calendar JSON or ICS found in the input.")
        try:
            data = json.loads(text[start:end + 1])
        except ValueError:
            raise SystemExit("No calendar JSON or ICS found in the input.")

    if isinstance(data, dict):
        for key in ("value", "events", "items", "Results", "results"):
            if isinstance(data.get(key), list):
                data = data[key]
                break
        else:
            for key in ("body", "Body"):
                if isinstance(data.get(key), str):
                    try:
                        data = json.loads(data[key])
                    except ValueError:
                        pass
                    break
    if isinstance(data, dict):
        data = [data]
    return [event for event in (normalise_json_event(i) for i in data) if event]


# --------------------------------------------------------------------------
# What the pipeline expects
# --------------------------------------------------------------------------

def expected_assessments(args) -> tuple:
    """One expectation per registration, built by send_invitations.build_invites."""
    rows, _ = si.read_rows()
    config = si.load_config()
    config["organizer"] = (config.get("organizer") or "").strip()
    namespace = argparse.Namespace(form=args.form, student=args.student)
    invites = si.build_invites(rows, si.case_records(), config, namespace)

    out = []
    for invite in invites:
        case = invite.get("case") or {}
        people = []
        for email, name in ([(case.get("email"), invite["student"])]
                            + [(p.get("email"), p.get("display_name"))
                               for p in case.get("people") or []]
                            + [((case.get("delegate") or {}).get("email"),
                                (case.get("delegate") or {}).get("display_name"))]):
            email = (email or "").strip()
            if email and email.lower() != config["organizer"].lower():
                people.append({"email": email, "name": (name or "").strip()})
        unique = {}
        for person in people:
            unique.setdefault(email_key(person["email"]), person)

        out.append({
            "form": invite["form"],
            "student": invite["student"],
            "student_email": (case.get("email") or "").strip(),
            "date": dt.date.fromisoformat(invite["date"])
                    if invite.get("date") else None,
            "start": invite.get("start", ""),
            "end": invite.get("end", ""),
            "room": invite.get("room", ""),
            "attendees": list(unique.values()),
            "status": invite["status"],
            "notes": invite["waiting"] + invite["problems"],
            "subject": invite.get("subject", ""),
            "organizer": config["organizer"],
        })
    return out, config


FORM_HINTS = {
    "kickoff": ("kick-off", "kick off", "kickoff"),
    "greenlight": ("green-light", "green light", "greenlight"),
}


def event_form(subject: str) -> str:
    """'kickoff'/'greenlight' when the subject names a form, else ''."""
    text = (subject or "").lower()
    for form, words in FORM_HINTS.items():
        if any(word in text for word in words):
            return form
    return ""


def match_score(expected: dict, event: dict) -> int:
    """How strongly an event is this assessment.

    4 = the student's address and the subject names the form (Kick-off /
        Green-light): a confident match;
    3 = the student's address, but the subject is something else (a recurring
        supervision meeting such as "Artemi thesis" also lists the student);
    2 = the subject names the form and the student, but the address is absent
        (an alias or a forwarding address);
    0 = not this assessment.

    There is deliberately no date-only fallback: two assessments can share a
    date, and comparing the wrong event would report fictional problems. A
    waiting assessment (no room or delegate yet) only matches an event whose
    subject names the form, so its ordinary supervision meetings do not look
    like an invitation.
    """
    hint = event_form(event["subject"])
    if hint and hint != expected["form"]:
        return 0
    looks_like = hint == expected["form"]
    if expected.get("status") not in ("sent", "ready") and not looks_like:
        return 0
    addresses = {email_key(a["email"]) for a in event["attendees"]
                 if a["email"] and not a["room"]}
    if expected["student_email"] and \
            email_key(expected["student_email"]) in addresses:
        return 4 if looks_like else 3
    if looks_like and \
            (name_in_text(expected["student"], event["subject"])
             or any(attendee["name"]
                    and person_matches(expected["student"], attendee["name"])
                    for attendee in event["attendees"])):
        return 2
    return 0


def assign_events(expected: list, events: list) -> tuple:
    """One-to-one assignment, strongest matches first.

    Returns (matched, strays, duplicates): `matched` maps an expected index to
    (event index, score); `strays` are events that match nothing; `duplicates`
    maps an expected index to further events that match it, i.e. a second
    meeting that must not be mistaken for harmless clutter.
    """
    pairs = []
    for i, want in enumerate(expected):
        for j, event in enumerate(events):
            score = match_score(want, event)
            if score:
                pairs.append((score, i, j))
    pairs.sort(key=lambda p: (-p[0], p[1], p[2]))

    matched, used = {}, set()
    for score, i, j in pairs:
        if i in matched or j in used:
            continue
        matched[i] = (j, score)
        used.add(j)

    strays, duplicates = [], {}
    for j, event in enumerate(events):
        if j in used:
            continue
        best = max(((match_score(want, event), i)
                    for i, want in enumerate(expected)), default=(0, None))
        # A weaker second match (a supervision meeting that merely includes
        # the student) is not a duplicate of the Kick-off; an equally strong
        # one is.
        if best[0] >= 2 and best[1] in matched \
                and best[0] >= matched[best[1]][1]:
            duplicates.setdefault(best[1], []).append(event)
        else:
            strays.append(event)
    return matched, strays, duplicates


def compare(expected: dict, event: dict,
            check_attendees: bool = True) -> dict:
    """Differences between an expected invitation and the calendar event."""
    issues, notes = [], []
    if event["cancelled"]:
        issues.append("the calendar event is cancelled")
    if not event["start"]:
        issues.append("the calendar event has no start time")
    else:
        if expected["date"] and event["start"].date() != expected["date"]:
            issues.append(f"date: expected {expected['date']:%Y-%m-%d}, "
                          f"event has {event['start']:%Y-%m-%d}")
        if expected["start"] and \
                event["start"].strftime("%H:%M") != expected["start"]:
            issues.append(f"start: expected {expected['start']}, "
                          f"event has {event['start']:%H:%M}")
        if expected["end"] and event["end"] and \
                event["end"].strftime("%H:%M") != expected["end"]:
            issues.append(f"end: expected {expected['end']}, "
                          f"event has {event['end']:%H:%M}")
        if expected["start"] and not event["end"]:
            notes.append("the calendar event has no end time")

    want_room = clean_room(expected["room"])
    have_room = clean_room(event["location"])
    if want_room and not have_room:
        detail = f" (location: {event['location']})" if event["location"] else ""
        issues.append(f"room: expected {expected['room']}, the event has none"
                      f"{detail}")
    elif want_room and have_room and want_room.lower() != have_room.lower():
        issues.append(f"room: expected {expected['room']}, "
                      f"the event has {event['location']}")
    elif not want_room and have_room:
        notes.append(f"the form has no room yet; the event says "
                     f"{event['location']}")
    elif not want_room and not have_room:
        notes.append("neither the form nor the event has a room yet")

    matched, missing, aliases = set(), [], []
    if not check_attendees:
        notes.append("the calendar export carries no attendee lists, so "
                     "attendees were not checked")
    for person in expected["attendees"] if check_attendees else []:
        found = None
        for index, attendee in enumerate(event["attendees"]):
            if attendee["room"]:
                continue
            if attendee["email"] and \
                    email_key(attendee["email"]) == email_key(person["email"]):
                found = index
                break
        if found is None and person["name"]:
            for index, attendee in enumerate(event["attendees"]):
                if attendee["room"] or not attendee["email"]:
                    continue
                if address_matches_name(attendee["email"], person["name"]):
                    found = index
                    break
        if found is None:
            for index, attendee in enumerate(event["attendees"]):
                if attendee["room"] or not attendee["name"]:
                    continue
                if person_matches(person["name"] or person["email"],
                                  attendee["name"]):
                    found = index
                    break
        if found is None:
            missing.append(person)
            continue
        matched.add(found)
        actual = event["attendees"][found]
        if actual["email"] and \
                actual["email"].lower() != person["email"].lower():
            aliases.append(f"{person['email']} appears as {actual['email']}")
        if expected["student_email"] and \
                email_key(person["email"]) == email_key(
                    expected["student_email"]) and actual.get("optional"):
            notes.append("the student is only an optional attendee")
    if missing:
        issues.append("missing attendee(s): " + ", ".join(
            f"{p['name']} <{p['email']}>" if p["name"] else f"<{p['email']}>"
            for p in missing))

    extras = []
    if check_attendees:
        organizer_key = email_key(event["organizer"])
        expected_keys = {email_key(p["email"]) for p in expected["attendees"]}
        for index, attendee in enumerate(event["attendees"]):
            if index in matched or attendee["room"] or not attendee["email"]:
                continue
            if organizer_key and email_key(attendee["email"]) == organizer_key:
                continue
            if email_key(attendee["email"]) in expected_keys:
                continue
            extras.append(f"{attendee['name'] or attendee['email']} "
                          f"<{attendee['email']}>")
        if extras:
            notes.append("also invited: " + ", ".join(extras))

        if expected["organizer"] and event["organizer"] and \
                email_key(event["organizer"]) != email_key(expected["organizer"]):
            notes.append(f"organizer is {event['organizer']}, "
                         f"not {expected['organizer']}")
        if aliases:
            notes.append("alias(es): " + "; ".join(aliases))
    return {"issues": issues, "notes": notes,
            "present": len(matched) if check_attendees else None,
            "wanted": len(expected["attendees"])}


# --------------------------------------------------------------------------
# Report
# --------------------------------------------------------------------------

def describe(expected: dict) -> str:
    bits = [f"{expected['date']:%a %d %b %Y}" if expected["date"] else "no date"]
    if expected["start"]:
        bits.append(f"{expected['start']}\u2013{expected['end']}")
    bits.append(clean_room(expected["room"]) or "no room")
    return ", ".join(bits)


def describe_event(event: dict) -> str:
    bits = [f"\u201c{event['subject'] or '(no subject)'}\u201d"]
    if event["start"]:
        when = f"{event['start']:%a %d %b %Y %H:%M}"
        if event["end"]:
            when += f"\u2013{event['end']:%H:%M}"
        bits.append(when)
    room = clean_room(event["location"])
    if room:
        bits.append(room)
    elif event["location"]:
        bits.append(f"no room ({event['location']})")
    else:
        bits.append("no location")
    return ", ".join(bits)


def display_path(path: Path):
    """A repo-relative path for the console, or the path itself if outside."""
    try:
        return path.resolve().relative_to(REPO_ROOT)
    except ValueError:
        return path


def write_report(path: Path, calendar: str, events: list, expected: list,
                 results: list, waiting: list, strays: list,
                 check_attendees: bool = True,
                 span_warning: str = "") -> None:
    needs = [r for r in results if r["issues"]]
    okay = [r for r in results if not r["issues"]]
    event_dates = [e["start"].date() for e in events if e["start"]]
    span = (f", {min(event_dates):%d %b %Y} to {max(event_dates):%d %b %Y}"
            if event_dates else "")
    lines = [
        f"# Invitation verification ({dt.date.today().isoformat()})",
        "",
        f"Calendar: `{calendar}` \u2014 {len(events)} event(s){span}",
        "",
        f"{len(expected)} assessment(s) checked: {len(okay)} OK, "
        f"{len(needs)} needing attention, {len(waiting)} not invited yet.",
        "",
    ]
    if not check_attendees:
        lines += ["**Attendees were not checked.** This export carries no "
                  "ATTENDEE lines (Outlook's published .ics strips them), so "
                  "only the date, time, room and title were compared. Use the "
                  "Power Automate JSON export in "
                  "`scripts/calendar_export_flow.md` for a full check.", ""]
    if span_warning:
        lines += [f"**Wrong date range?** {span_warning}", ""]
    if needs:
        lines += [f"## Needs attention ({len(needs)})", ""]
        for result in needs:
            want, event = result["expected"], result["event"]
            lines += [f"### {want['student']} \u2014 "
                      f"{si.FORMS.get(want['form'], want['form'])}", ""]
            lines.append(f"- Expected: {describe(want)}")
            if event:
                lines.append(f"- Calendar: {describe_event(event)}")
            else:
                lines.append("- Calendar: **no matching event found**")
            lines += [f"- {issue}" for issue in result["issues"]]
            lines += [f"- note: {note}" for note in result["notes"]]
            lines.append("")
    if okay:
        lines += [f"## Verified ({len(okay)})", "",
                  "| date | time | room | student | attendees | note |",
                  "|---|---|---|---|---|---|"]
        for result in okay:
            want = result["expected"]
            note = "; ".join(result["notes"])
            attendees = ("not checked" if result["present"] is None
                         else f"{result['present']}/{result['wanted']}")
            lines.append(
                f"| {want['date']:%Y-%m-%d} | {want['start']}\u2013"
                f"{want['end']} | {clean_room(want['room']) or '\u2014'} "
                f"| {want['student']} | {attendees} | {note} |")
        lines.append("")
    if waiting:
        lines += [f"## Not invited yet ({len(waiting)})", ""]
        for want in waiting:
            reasons = "; ".join(want["notes"]) or "no event in the calendar"
            lines.append(f"- {want['student']} "
                         f"({si.FORMS.get(want['form'], want['form'])}): "
                         f"{reasons}")
        lines.append("")
    if strays:
        lines += [f"## Other events on assessment days ({len(strays)})", "",
                  "Not matched to a registration; check for a duplicate, a "
                  "replaced event or a name the export did not carry.", ""]
        for event in strays:
            lines.append(f"- {describe_event(event)}")
        lines.append("")

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines), encoding="utf-8")


# --------------------------------------------------------------------------
# Command line
# --------------------------------------------------------------------------

def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Verify the assessment invitations against an Outlook "
                    "calendar export (JSON or .ics). Exits 1 on differences.")
    parser.add_argument("--calendar", required=True, metavar="PATH",
                        help="calendar export (JSON or .ics); '-' reads stdin")
    parser.add_argument("--form", choices=sorted(si.FORMS),
                        help="only this assessment")
    parser.add_argument("--student", metavar="TEXT",
                        help="only students whose name contains TEXT")
    parser.add_argument("--report", type=Path, default=REPORT_PATH,
                        help=f"report path (default "
                             f"{REPORT_PATH.relative_to(REPO_ROOT)})")
    parser.add_argument("--from", dest="date_from", metavar="YYYY-MM-DD",
                        help="start of the window for leftover events "
                             "(default: first assessment minus 30 days)")
    parser.add_argument("--to", dest="date_to", metavar="YYYY-MM-DD",
                        help="end of the window (default: last assessment plus "
                             "30 days)")
    parser.add_argument("--include-test", action="store_true",
                        help="include [TEST] events (skipped by default)")
    return parser.parse_args(argv)


def parse_day(value, fallback):
    if not value:
        return fallback
    try:
        return dt.date.fromisoformat(value)
    except ValueError:
        raise SystemExit(f"Not a date: {value!r} (use YYYY-MM-DD)")


def main(argv=None) -> None:
    args = parse_args(argv)
    expected, _ = expected_assessments(args)
    if not expected:
        print("Nothing registered for these filters.", flush=True)
        return
    events = load_events(args.calendar)
    if not args.include_test:
        events = [e for e in events
                  if not (e["subject"] or "").lstrip().upper().startswith("[TEST]")]

    dates = [e["date"] for e in expected if e["date"]]
    event_dates = [e["start"].date() for e in events if e["start"]]
    span_warning = ""
    if dates and event_dates and (max(event_dates) < min(dates)
                                  or min(event_dates) > max(dates)):
        span_warning = (
            f"The export covers {min(event_dates):%d %b %Y} to "
            f"{max(event_dates):%d %b %Y}, but the assessments are "
            f"{min(dates):%d %b %Y} to {max(dates):%d %b %Y}; check the "
            f"flow's from/to range.")
        print(f"  ! {span_warning}", flush=True)
    start = parse_day(args.date_from,
                      min(dates) - dt.timedelta(days=30) if dates else None)
    end = parse_day(args.date_to,
                    max(dates) + dt.timedelta(days=30) if dates else None)

    matched, strays_all, duplicates = assign_events(expected, events)
    # An .ics published by Outlook strips ATTENDEE and ORGANIZER by design
    # (RFC 5545 forbids them in published calendars). Verify what is there and
    # say plainly that the guest list could not be checked, rather than
    # reporting every attendee as missing.
    check_attendees = any(event["attendees"] for event in events) if events \
        else True
    if events and not check_attendees:
        print("  ! the export has no attendee lists; only date, time and room "
              "can be checked (use the JSON export for attendees)",
              flush=True)
    results, waiting = [], []
    for index, want in enumerate(expected):
        if index in matched:
            event_index, _ = matched[index]
            event = events[event_index]
            result = {"expected": want, "event": event,
                      **compare(want, event, check_attendees)}
            for duplicate in duplicates.get(index, []):
                result["issues"].append(
                    "a second event also matches: " + describe_event(duplicate))
            # An event exists, but the pipeline may still have an open item
            # (usually no delegate). Keep it in the report; compare() already
            # covers the room.
            result["issues"] += [
                f"open item: {note}" for note in want["notes"]
                if not note.startswith(("no room yet",
                                        "the date is in the past"))]
            results.append(result)
            continue
        if want["status"] in ("sent", "ready"):
            results.append({"expected": want, "event": None,
                            "issues": ["no matching event in the calendar"],
                            "notes": [], "present": 0,
                            "wanted": len(want["attendees"])})
        else:
            waiting.append(want)

    # Leftover events on an assessment day that look like an assessment are
    # worth a human look; the rest of the calendar (ordinary meetings) is not.
    assessment_days = {e["date"] for e in expected if e["date"]}
    strays = []
    for event in strays_all:
        if not event["start"]:
            continue
        if start and end and not start <= event["start"].date() <= end:
            continue
        looks_like = any(word in (event["subject"] or "").lower()
                         for word in FORM_WORDS)
        if looks_like and event["start"].date() in assessment_days:
            strays.append(event)

    report = args.report
    write_report(report, args.calendar, events, expected, results, waiting,
                 strays, check_attendees, span_warning)

    print(f"Calendar: {len(events)} event(s)", flush=True)
    print(f"  verified {sum(1 for r in results if not r['issues'])}, "
          f"needing attention {sum(1 for r in results if r['issues'])}, "
          f"not invited yet {len(waiting)}, other events {len(strays)}",
          flush=True)
    for result in results:
        if result["issues"]:
            print(f"  ! {result['expected']['student']}: "
                  + "; ".join(result["issues"]), flush=True)
    print(f"\nReport: {display_path(report)}", flush=True)
    if any(result["issues"] for result in results):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
