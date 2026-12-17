#!/usr/bin/env python3
"""Build the Kick-off overview spreadsheet for the faculty admins.

Joins the sources that describe a Kick-off assessment:

  registrations/assessments.csv   date, time, room, who registered it
                                  (written by scripts/fetch_registrations.py,
                                  with registrations/corrections.yml applied)
  registrations/topics.csv        the title picked on the topic form, used
                                  only where the site data has no title yet
  mycase/cases/*.json             student number, e-mail, supervisory team,
                                  delegate, and the planning tab (used to
                                  cross-check the previous round)
  _data/ongoing_theses.yml        the public title and supervisors, which
                                  are the curated ones
  registrations/corrections.yml   delegates MyCase does not know yet, and
                                  the invitations already sent by hand (the
                                  "Invited" column; empty means not sent)
  registrations/previous_kickoffs.yml
                                  last round's kick-offs, which predate the
                                  registration form; shown on their own sheet
                                  and in the delegate tally, so delegates can
                                  be balanced across rounds

and writes registrations/kickoff_overview.xlsx (gitignored, like the
responses it is built from: it carries student numbers and e-mails).

Re-run this after every scripts/fetch_registrations.py run, and after any
change it consumes (a registrations/corrections.yml edit, a delegate
appointed in MyCase + fetch_mycase.py, a new registration): nothing
regenerates the sheet by itself, so a stale copy is what the faculty admins
keep working from. It is offline and takes about a second.

Sheets: the current round (to send to the admins), the previous round,
a delegate tally over both, and the current round's open items (missing
rooms, missing delegates, same room booked twice). Cells left empty are
highlighted, so a half-filled row is obvious at a glance. --csv also
writes a plain CSV of the current round, for pasting into an e-mail.

Usage:
  python3 scripts/kickoff_overview.py
  python3 scripts/kickoff_overview.py --form kickoff --csv
"""

import argparse
import csv
import datetime as dt
import itertools
import json
import re
import sys
import textwrap
from pathlib import Path

import yaml

import enrich_geotheses as eg  # shared name matching
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.properties import PageSetupProperties

REPO_ROOT = Path(__file__).resolve().parent.parent
REG_DIR = REPO_ROOT / "registrations"
ASSESSMENTS = REG_DIR / "assessments.csv"
TOPICS = REG_DIR / "topics.csv"
CORRECTIONS = REG_DIR / "corrections.yml"
PREVIOUS = REG_DIR / "previous_kickoffs.yml"
CASES_DIR = REPO_ROOT / "mycase" / "cases"
THESES_FILE = REPO_ROOT / "_data" / "ongoing_theses.yml"

FORM_LABELS = {"kickoff": "Kick-off", "greenlight": "Green-light"}

# Canonical row keys -> how they are shown.
COLUMNS = {
    "date": ("Date", 17, "ddd d mmm yyyy", False, False),
    "start": ("Start", 7, "hh:mm", False, False),
    "end": ("End", 7, "hh:mm", False, False),
    "student": ("Student", 22, None, False, False),
    "number": ("Student number", 11, None, False, False),
    "email": ("Student e-mail", 32, None, False, False),
    "title": ("Thesis title", 54, None, True, False),
    "supervisors": ("Supervisors", 38, None, True, False),
    "delegate": ("Delegate", 22, None, False, False),
    "delegate_email": ("Delegate e-mail", 30, None, False, False),
    "room": ("Room", 22, None, False, False),
    "registered": ("Registered on", 15, "d mmm yyyy", False, False),
    "registrar": ("Registered by", 27, None, False, False),
    "status": ("Status", 24, None, True, False),
    "invited": ("Invited", 13, "d mmm yyyy", False, True),
    "note": ("Note", 46, None, True, True),
}

CURRENT_FIELDS = ["date", "start", "end", "student", "number", "email",
                  "title", "supervisors", "delegate", "delegate_email",
                  "room", "registered", "registrar", "status", "invited"]
PREVIOUS_FIELDS = ["date", "start", "end", "student", "number", "email",
                   "title", "supervisors", "delegate", "delegate_email",
                   "room", "note"]


PREFERRED_NAMES = eg.load_preferred_names()


def normalise(name):
    """Key for matching people across the forms, MyCase and the site data.

    Folds case, accents and non-decomposing letters (ł, ø, ...) through the
    shared helper, so a name typed without diacritics on the registration
    form still matches the same student's MyCase case and site entry.
    """
    return eg.fold_name(name)


def preferred_person(name):
    """Preferred display spelling from scripts/preferred_names.yml."""
    name = (name or "").strip()
    return PREFERRED_NAMES.get(name, name)


def canonical_student(student, theses):
    """The student's full name as spelled on the Current Theses page, if
    they are on it: the registration form is often typed without diacritics,
    while _data/ongoing_theses.yml keeps the canonical spelling."""
    entry = theses.get(normalise(student))
    if entry:
        full = f"{entry.get('name', '')} {entry.get('surname', '')}".strip()
        if full:
            return full
    return student


def read_csv(path):
    if not path.exists():
        sys.exit(f"missing {path.relative_to(REPO_ROOT)}; run "
                 "scripts/fetch_registrations.py first")
    with path.open(newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def load_corrections():
    if not CORRECTIONS.exists():
        return {}
    return yaml.safe_load(CORRECTIONS.read_text(encoding="utf-8")) or {}


def load_delegates():
    """Delegate fallbacks from corrections.yml, keyed by student name."""
    out = {}
    for item in load_corrections().get("delegates") or []:
        delegate = item.get("delegate") or {}
        if item.get("student") and delegate.get("email"):
            out[normalise(item["student"])] = delegate
    return out


def load_invitations(form):
    """Invitations sent by hand, from corrections.yml, keyed by student name."""
    out = {}
    for item in load_corrections().get("invitations") or []:
        if (item.get("form") or "").strip().lower() != form:
            continue
        student = normalise(item.get("student"))
        sent = item.get("date")
        if not student or not sent:
            continue
        out[student] = (parse_date(str(sent))
                        or (sent if isinstance(sent, dt.date) else None))
    return out


def load_cases():
    """MyCase case data, keyed by student name."""
    out = {}
    for path in sorted(CASES_DIR.glob("*.json")):
        try:
            case = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        name = (case.get("search") or {}).get("student_name")
        if not name:
            continue
        tabs = case.get("tabs") or {}
        team = (tabs.get("stakeholders") or {}).get("team") or {}
        student = (tabs.get("summary") or {}).get("studentInfo") or {}
        planning = tabs.get("planning") or {}
        kickoff_meta = (planning.get("currentMetaData") or {}).get("kick-off") or {}
        out[normalise(name)] = {
            "name": name,
            "student_number": student.get("student_number") or "",
            "email": student.get("email") or "",
            "team": [p.get("display_name") for p in team.get("gradSupervisor") or []
                     if p.get("display_name")],
            "delegate": team.get("gradDelegate") or {},
            "kickoff_date": (planning.get("currentPlanning") or {}).get("kick-off"),
            "kickoff_time": (kickoff_meta.get("time") or "").strip(),
            "kickoff_room": (kickoff_meta.get("location") or "").strip(),
        }
    return out


def load_theses():
    """Public title and supervisors from the Current Theses page data."""
    if not THESES_FILE.exists():
        return {}
    entries = yaml.safe_load(THESES_FILE.read_text(encoding="utf-8")) or []
    return {normalise(f"{e.get('name', '')} {e.get('surname', '')}"): e
            for e in entries}


def parse_span(text):
    """"10:45 - 11:30" -> (time(10, 45), time(11, 30))."""
    parts = [p.strip() for p in (text or "").split("-") if p.strip()]
    if len(parts) != 2:
        return None, None
    try:
        return (dt.datetime.strptime(parts[0], "%H:%M").time(),
                dt.datetime.strptime(parts[1], "%H:%M").time())
    except ValueError:
        return None, None


def parse_date(text):
    try:
        return dt.datetime.strptime(str(text).strip(), "%Y-%m-%d").date()
    except ValueError:
        return None


def parse_time(text):
    try:
        return dt.datetime.strptime(str(text).strip(), "%H:%M").time()
    except ValueError:
        return None


def parse_stamp(text):
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S"):
        try:
            return dt.datetime.strptime((text or "").strip(), fmt)
        except ValueError:
            continue
    return None


MISSING_ROOMS = {"TBA", "TBD", "-"}


def is_missing_room(room):
    return not room or str(room).strip().upper() in MISSING_ROOMS


def clean_room(room):
    """Canonical room code: "room BG+West 560 " and "Room-08.01.West.555"
    become "BG+.West.560" and "01.West.555".

    MyCase prefixes a booked room with "room ", the registration form adds
    "Room-" plus the Bouwkunde building number, and both mix spaces, pluses
    and dots as separators. Only those are removed, so a name like "Hall P"
    is untouched. Same rule as scripts/fetch_registrations.py normalise_room().
    """
    text = re.sub(r"\s+", " ", str(room or "")).strip()
    if is_missing_room(text):
        return text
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


def find_case(student, cases):
    """The student's MyCase case: exact name first, then a tolerant match.

    The registry occasionally carries a doubled or reordered display name
    (MyCase's "Aileen Belina Aileen Santoso" for Belina Aileen Santoso), so
    a strict name join would lose the number, e-mail and team. The fallback
    uses the same surname + first-initial matching as the archive scripts.
    """
    key = normalise(student)
    if key in cases:
        return cases[key]
    surname, given = eg.split_full_name(student)
    entry = {"surname": surname, "name": " ".join(given)}
    for case in cases.values():
        if eg.names_match(entry, case.get("name", "")):
            return case
    return {}


def enrich(student, case, theses, topics):
    """The site/MyCase side of a row: title, supervisors, number, e-mail."""
    key = normalise(student)
    thesis = theses.get(key, {})
    topic = topics.get(key, {})

    title = (thesis.get("title") or topic.get("topic") or "").strip()
    supervisors = (thesis.get("supervisors") or "").strip()
    if not supervisors and case.get("team"):
        supervisors = "; ".join(case["team"])
    supervisors = "; ".join(preferred_person(s.strip())
                            for s in supervisors.split(";") if s.strip())
    return {
        "student": canonical_student(student, theses),
        "number": case.get("student_number", ""),
        "email": case.get("email", ""),
        "title": title,
        "supervisors": supervisors,
    }


def build_current_rows(form="kickoff"):
    assessments = [r for r in read_csv(ASSESSMENTS)
                   if (r.get("form") or "").strip() == form]
    topics = {normalise(r["student"]): r for r in read_csv(TOPICS)}
    cases = load_cases()
    theses = load_theses()
    delegates = load_delegates()
    invitations = load_invitations(form)

    rows, open_items = [], []
    for reg in assessments:
        student = (reg.get("student") or "").strip()
        key = normalise(student)
        case = find_case(student, cases)
        student = canonical_student(student, theses)

        delegate = (case.get("delegate") or {}) or delegates.get(key, {})
        delegate_name = preferred_person(delegate.get("display_name"))
        delegate_mail = (delegate.get("email") or "").strip()

        room = (reg.get("room") or "").strip()
        start, end = parse_span(reg.get("time"))

        blockers = []
        if is_missing_room(room):
            blockers.append("no room yet")
        if not delegate_mail:
            blockers.append("no delegate yet")

        row = enrich(student, case, theses, topics)
        row.update({
            "date": parse_date(reg.get("date")),
            "start": start,
            "end": end,
            "delegate": delegate_name,
            "delegate_email": delegate_mail,
            "room": "" if is_missing_room(room) else room,
            "registered": parse_stamp(reg.get("submitted")),
            "registrar": (reg.get("responder") or "").strip(),
            "status": "Ready" if not blockers
                      else " - ".join(blockers).capitalize(),
            "invited": invitations.get(key),
            "note": "",
        })
        rows.append(row)

        if is_missing_room(room):
            open_items.append((FORM_LABELS.get(form, form), student, "Room",
                               "Not filled in on the form "
                               f"(submitted as '{room or '-'}')"))
        if not delegate_mail:
            open_items.append((FORM_LABELS.get(form, form), student, "Delegate",
                               "Not appointed in MyCase nor in "
                               "registrations/corrections.yml"))
        if not case:
            open_items.append((FORM_LABELS.get(form, form), student, "MyCase",
                               "No case data found (run scripts/fetch_mycase.py)"))
        if not row["title"]:
            open_items.append((FORM_LABELS.get(form, form), student, "Title",
                               "No title on the site data nor in the topic form"))

    rows.sort(key=lambda r: (r["date"] or dt.date.max,
                             r["start"] or dt.time.max))
    return rows, open_items


def build_previous_rows(cases, theses):
    """Last round's kick-offs, from previous_kickoffs.yml, cross-checked
    against MyCase's planning tab."""
    if not PREVIOUS.exists():
        return [], []
    data = yaml.safe_load(PREVIOUS.read_text(encoding="utf-8")) or {}
    topics = {}
    rows, open_items = [], []

    for item in data.get("kickoffs") or []:
        student = (item.get("student") or "").strip()
        if not student:
            continue
        case = find_case(student, cases)
        student = canonical_student(student, theses)
        row = enrich(student, case, theses, topics)
        row.update({
            "date": parse_date(item.get("date")),
            "start": parse_time(item.get("start")),
            "end": parse_time(item.get("end")),
            "room": clean_room(item.get("room")),
            "note": (item.get("note") or "").strip().replace("\n", " ")
                    .replace("       ", " "),
        })

        wanted = (item.get("delegate") or "").strip()
        mycase_delegate = case.get("delegate") or {}
        if wanted and normalise(wanted) == \
                normalise(mycase_delegate.get("display_name")):
            row["delegate"] = preferred_person(
                mycase_delegate["display_name"])
            row["delegate_email"] = mycase_delegate.get("email", "")
        else:
            row["delegate"] = preferred_person(wanted)
            row["delegate_email"] = ""

        label = "Nov 2026"
        if not case:
            open_items.append((label, student, "MyCase",
                               "No case data found (run scripts/fetch_mycase.py)"))
        else:
            if case.get("kickoff_date") and str(case["kickoff_date"]) != str(row["date"]):
                open_items.append((label, student, "MyCase date",
                                   f"MyCase has {case['kickoff_date']}, this sheet "
                                   f"has {row['date']}"))
            if case.get("kickoff_time") and row["start"] and \
                    case["kickoff_time"] != row["start"].strftime("%H:%M"):
                open_items.append((label, student, "MyCase time",
                                   f"MyCase has {case['kickoff_time']}, this sheet "
                                   f"has {row['start']:%H:%M}"))
            case_room = clean_room(case.get("kickoff_room"))
            if case_room and case_room != row["room"]:
                open_items.append((label, student, "MyCase room",
                                   f"MyCase has {case_room!r}, this sheet has "
                                   f"{row['room']!r}"))
            if not mycase_delegate.get("email") and wanted:
                open_items.append((label, student, "Delegate",
                                   f"{preferred_person(wanted)} not appointed "
                                   "in MyCase"))

        rows.append(row)

    rows.sort(key=lambda r: (r["date"] or dt.date.max,
                             r["start"] or dt.time.max))
    return rows, open_items


def find_clashes(label, rows):
    """Two kick-offs in the same room at the same time."""
    items = []
    timed = [r for r in rows if r["date"] and r["start"] and r["end"] and r["room"]]
    for a, b in itertools.combinations(timed, 2):
        if a["date"] != b["date"] or a["room"].lower() != b["room"].lower():
            continue
        if a["start"] < b["end"] and b["start"] < a["end"]:
            items.append((label, f"{a['student']} / {b['student']}", "Room",
                          f"{a['room']} is booked for both at "
                          f"{a['start']:%H:%M}–{a['end']:%H:%M} and "
                          f"{b['start']:%H:%M}–{b['end']:%H:%M}"))
    return items


def delegate_tally(current, previous):
    """Delegate -> kick-offs per round, which is what balancing needs."""
    rounds = [("Nov 2026", previous), ("Jan 2027", current)]
    counts = {}
    for name, rows in rounds:
        for row in rows:
            who = row["delegate"] or "(no delegate yet)"
            counts.setdefault(who, {r: 0 for r, _ in rounds})[name] += 1
    table = []
    for who, per_round in counts.items():
        total = sum(per_round.values())
        table.append((who, per_round["Nov 2026"], per_round["Jan 2027"], total))
    table.sort(key=lambda t: (-t[3], t[0]))
    return table


HIGHLIGHT = PatternFill("solid", start_color="FFF2CC", end_color="FFF2CC")
HEAD_FILL = PatternFill("solid", start_color="D9E1F2", end_color="D9E1F2")
THIN = Side(style="thin", color="BFBFBF")
BORDER = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)


def write_table(ws, fields, rows, title, subtitle):
    """A titled, bordered table on ws; empty cells highlighted."""
    specs = [COLUMNS[f] for f in fields]
    last_col = get_column_letter(len(fields))

    ws.merge_cells(f"A1:{last_col}1")
    ws["A1"].value = title
    ws["A1"].font = Font(bold=True, size=14)
    ws.merge_cells(f"A2:{last_col}2")
    ws["A2"].value = subtitle
    ws["A2"].font = Font(italic=True, size=9, color="595959")

    header_row = 4
    for col, (header, _, _, _, _) in enumerate(specs, start=1):
        cell = ws.cell(row=header_row, column=col, value=header)
        cell.font = Font(bold=True)
        cell.fill = HEAD_FILL
        cell.border = BORDER
        cell.alignment = Alignment(vertical="center", wrap_text=True)

    for r, row in enumerate(rows, start=header_row + 1):
        for col, (key, (_, _, fmt, wrap, no_highlight)) in enumerate(
                zip(fields, specs), start=1):
            value = row.get(key)
            cell = ws.cell(row=r, column=col, value=value)
            cell.border = BORDER
            cell.alignment = Alignment(vertical="top", horizontal="left",
                                       wrap_text=wrap)
            if fmt:
                cell.number_format = fmt
            if not no_highlight and value in ("", None):
                cell.fill = HIGHLIGHT

    for col, (_, width, _, _, _) in enumerate(specs, start=1):
        ws.column_dimensions[get_column_letter(col)].width = width

    # Wrapped cells need an explicit row height, or viewers that do not
    # auto-fit (LibreOffice, PDF export, some web viewers) clip them.
    for r, row in enumerate(rows, start=header_row + 1):
        lines = 1
        for key, (_, width, _, wrap, _) in zip(fields, specs):
            if wrap:
                text = str(row.get(key) or "")
                lines = max(lines, len(textwrap.wrap(text, width - 1)) or 1)
        ws.row_dimensions[r].height = 12.75 * lines + 3

    ws.row_dimensions[header_row].height = 28
    ws.freeze_panes = ws.cell(row=header_row + 1, column=4)
    ws.auto_filter.ref = f"A{header_row}:{last_col}{header_row + len(rows)}"

    # One page wide on A3 landscape, header row repeated, when printed.
    ws.page_setup.orientation = "landscape"
    ws.page_setup.paperSize = ws.PAPERSIZE_A3
    ws.sheet_properties.pageSetUpPr = PageSetupProperties(fitToPage=True)
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.print_title_rows = f"{header_row}:{header_row}"
    ws.print_options.horizontalCentered = True


def write_tally(ws, tally):
    ws["A1"] = "Delegate tally"
    ws["A1"].font = Font(bold=True, size=14)
    ws["A2"] = ("Kick-offs per delegate, both rounds, for balancing the "
                f"delegate role. Built on {dt.date.today():%d %b %Y}.")
    ws["A2"].font = Font(italic=True, size=9, color="595959")

    headers = ("Delegate", "Nov 2026", "Jan 2027", "Total")
    for col, header in enumerate(headers, start=1):
        cell = ws.cell(row=4, column=col, value=header)
        cell.font = Font(bold=True)
        cell.fill = HEAD_FILL
        cell.border = BORDER
    for r, entry in enumerate(tally, start=5):
        for col, value in enumerate(entry, start=1):
            cell = ws.cell(row=r, column=col, value=value)
            cell.border = BORDER
            cell.alignment = Alignment(horizontal="left")
    for col, width in zip("ABCD", (28, 12, 12, 8)):
        ws.column_dimensions[col].width = width

    # Totals row.
    last = 4 + len(tally)
    for col, label in enumerate(("Total",), start=1):
        cell = ws.cell(row=last + 1, column=col, value=label)
        cell.font = Font(bold=True)
        cell.border = BORDER
    for col in range(2, 5):
        column = get_column_letter(col)
        cell = ws.cell(row=last + 1, column=col,
                       value=f"=SUM({column}5:{column}{last})")
        cell.font = Font(bold=True)
        cell.border = BORDER


def write_open_items(ws, open_items):
    ws["A1"] = "Open items"
    ws["A1"].font = Font(bold=True, size=14)
    ws["A2"] = ("Current round only: what is still missing or disagrees "
                "between the sources. "
                "Rooms and delegates block an invitation; the rest is bookkeeping.")
    ws["A2"].font = Font(italic=True, size=9, color="595959")

    for col, header in enumerate(("Round", "Student", "Item", "Detail"), start=1):
        cell = ws.cell(row=4, column=col, value=header)
        cell.font = Font(bold=True)
        cell.fill = HEAD_FILL
        cell.border = BORDER
    if open_items:
        for r, entry in enumerate(open_items, start=5):
            for col, value in enumerate(entry, start=1):
                cell = ws.cell(row=r, column=col, value=value)
                cell.border = BORDER
                cell.alignment = Alignment(vertical="top", wrap_text=col == 4)
    else:
        ws.cell(row=5, column=1, value="Nothing outstanding.")
    for col, width in zip("ABCD", (14, 30, 16, 62)):
        ws.column_dimensions[col].width = width
    ws.page_setup.orientation = "landscape"
    ws.sheet_properties.pageSetUpPr = PageSetupProperties(fitToPage=True)
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0


def write_csv(rows, out_path):
    fields = CURRENT_FIELDS
    with out_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow([COLUMNS[f][0] for f in fields])
        for row in rows:
            out = []
            for key in fields:
                value = row.get(key)
                if isinstance(value, (dt.date, dt.datetime)):
                    value = value.strftime("%Y-%m-%d")
                elif isinstance(value, dt.time):
                    value = value.strftime("%H:%M")
                out.append("" if value is None else value)
            writer.writerow(out)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--form", default="kickoff", choices=sorted(FORM_LABELS),
                        help="which registration form to tabulate (default: kickoff)")
    parser.add_argument("--out", type=Path,
                        default=REG_DIR / "kickoff_overview.xlsx",
                        help="spreadsheet to write (default: "
                             "registrations/kickoff_overview.xlsx)")
    parser.add_argument("--csv", action="store_true",
                        help="also write a plain CSV of the current round")
    args = parser.parse_args()

    current, open_items = build_current_rows(args.form)
    if not current:
        sys.exit(f"no {args.form} registrations in "
                 f"{ASSESSMENTS.relative_to(REPO_ROOT)}")

    cases, theses = load_cases(), load_theses()
    previous, _ = build_previous_rows(cases, theses)
    # The Open items sheet is for the current round's to-dos only;
    # previous-round checks are history, not something to act on.
    open_items += find_clashes("Jan 2027", current)
    open_items.sort(key=lambda item: (item[0], item[1]))

    wb = Workbook()
    ws = wb.active
    ws.title = FORM_LABELS.get(args.form, args.form.title())
    write_table(ws, CURRENT_FIELDS, current,
                f"MSc Geomatics (GEO2022) — {FORM_LABELS.get(args.form, 'Kick-off')} "
                "registrations",
                f"Built from the registration form and MyCase on "
                f"{dt.date.today():%d %b %Y}. Empty cells: still missing.")

    if previous:
        write_table(wb.create_sheet("Nov 2026"), PREVIOUS_FIELDS, previous,
                    "MSc Geomatics (GEO2022) — Kick-offs, previous round "
                    "(November 2026)",
                    "That round predates the registration form; rebuilt from "
                    "MyCase's planning tab and the 2 Nov 2026 snapshot.")
        write_tally(wb.create_sheet("Delegate tally"),
                    delegate_tally(current, previous))
    write_open_items(wb.create_sheet("Open items"), open_items)

    args.out.parent.mkdir(parents=True, exist_ok=True)
    wb.save(args.out)
    print(f"Wrote {args.out.relative_to(REPO_ROOT)} ({len(current)} current"
          f"{f', {len(previous)} previous' if previous else ''} registration(s))")
    if args.csv:
        csv_path = args.out.with_suffix(".csv")
        write_csv(current, csv_path)
        print(f"Wrote {csv_path.relative_to(REPO_ROOT)}")
    if open_items:
        print(f"{len(open_items)} open item(s), see the 'Open items' sheet:")
        for label, student, item, _ in open_items:
            print(f"  - [{label}] {student}: {item}")


if __name__ == "__main__":
    main()
