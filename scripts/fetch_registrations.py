#!/usr/bin/env python3
"""Fetch the Kick-off and Green-light assessment registrations, and the
thesis-topic picks, from the Microsoft Forms used for GEO2022.

Microsoft publishes no Graph endpoint for Forms responses, so this borrows the
endpoints the Forms web app itself uses. They are undocumented but stable, and
they authenticate with the browser session cookie rather than a bearer token:

  GET /formapi/api/{tenant}/users/{owner}/light/forms      form list (by title)
  GET /formapi/api/{tenant}/users/{owner}/forms('{id}')/questions
  GET /formapi/api/{tenant}/users/{owner}/forms('{id}')/responses

tenant and owner are not configured here: the ResponsePage link of each form is
base64(tenant GUID + owner GUID + short form id), so the script reads the links
straight out of the pages that publish them (registration/index.md for the two
assessments, potentialtopics/index.md for the topic form, which is also linked
on rules/index.md and checked to be the same form). Replace a form on the site
and the script follows, without changes.

Authentication is a browser session against forms.cloud.microsoft (NetID +
MFA), kept in a persistent Chromium profile. The first run therefore opens a
window; later runs are headless and reuse the cookies until they expire.

Outputs (gitignored: the responses carry student names, student numbers and
e-mail addresses and must not end up on the public site):

  registrations/assessments.csv        one row per response, both forms
  registrations/topics.csv             one row per topic-pick response
  registrations/<form>_responses.json  raw payload per form
  registrations/_debug/                captures and screenshots on failure

registrations/corrections.yml (hand-maintained, read-only here) carries
corrections that cannot be made at the source. The forms are authoritative for
dates, rooms and delegates -- MyCase's planning dates are nominal and often
wrong -- but a submitted response cannot always be edited by the person who
spotted the mistake, and a delegate may be appointed before MyCase knows. Each
correction is keyed by (form, response_id), which stays stable across fetches,
and is applied right after flattening, so the CSV, the reports below and
scripts/send_invitations.py all see the corrected value. A correction whose
response_id is gone is reported as stale instead of silently doing nothing:

  corrections:
    - form: kickoff
      response_id: "2"
      student: Carmel Verhaeghe        # sanity check, warned if it mismatches
      set: {date: "2027-01-21"}
      note: "Student e-mailed: the slot picked was wrong"
  delegates:                           # used when MyCase has no delegate yet
    - student: Carmel Verhaeghe
      delegate: {display_name: "Azarakhsh Rafiee", email: arafiee@tudelft.nl}
      note: "Appointed by e-mail; not in MyCase yet"

A third section, `invitations`, is not used here but by
scripts/kickoff_overview.py, for the invitations already sent by hand.

Both outputs are checked against the rest of the site data:

  - assessment registrations that have no open MyCase case (no entry in
    _data/ongoing_theses.yml), no date/room yet, or a student who submitted
    more than once;
  - topic picks for students who are not in _data/ongoing_theses.yml, and
    title / 1st supervisor disagreements.

MyCase has priority over the forms: a title or first supervisor registered there
(via mycase/mycase_index.csv) is reported as authoritative, so the form cannot
change it. The form only fills in what MyCase does not have yet -- typically a
case still in Preparation -- and --fill writes exactly those values into
_data/ongoing_theses.yml. Nothing is ever overwritten; a disagreement is
reported and left for a human.

Requires: playwright (playwright install chromium), pyyaml.

Usage:
  python3 scripts/fetch_registrations.py            # headless, reuses session
  python3 scripts/fetch_registrations.py --login     # force a fresh login
  python3 scripts/fetch_registrations.py --fill       # apply missing topics
"""

import argparse
import base64
import csv
import json
import re
import sys
import time
import uuid
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import yaml
from playwright.sync_api import sync_playwright

ORIGIN = "https://forms.cloud.microsoft"
REPO_ROOT = Path(__file__).resolve().parent.parent
PROFILE_DIR = REPO_ROOT / "registrations_profile"
OUT_DIR = REPO_ROOT / "registrations"
DEBUG_DIR = OUT_DIR / "_debug"
ASSESSMENTS_CSV = OUT_DIR / "assessments.csv"
TOPICS_CSV = OUT_DIR / "topics.csv"
CORRECTIONS_FILE = OUT_DIR / "corrections.yml"
ONGOING_YML = REPO_ROOT / "_data" / "ongoing_theses.yml"
MYCASE_INDEX = REPO_ROOT / "mycase" / "mycase_index.csv"

# Where each form's ResponsePage link is published, and which of that page's
# links it is (the registration page has one per assessment). Pages carry the
# link either as a markdown link or as an <a href> button, hence the plain URL
# scan below.
FORM_PAGES = {
    "kickoff": ("registration/index.md", 0),
    "greenlight": ("registration/index.md", 1),
    "topics": ("potentialtopics/index.md", 0),
}
# The topic form is published twice (also as a button on the rules page);
# both copies must point at the same form.
DUPLICATE_FORM_PAGES = {"topics": ["rules/index.md"]}
LINK_RE = re.compile(
    r"https://forms\.cloud\.microsoft/Pages/ResponsePage\.aspx\?id=[\w.-]+")
FIELDS = ["form", "student", "date", "time", "room",
          "submitted", "responder", "response_id"]
TOPIC_FIELDS = ["student", "topic", "supervisor", "email",
                "submitted", "response_id"]


# --------------------------------------------------------------------------
# Configuration: the published links
# --------------------------------------------------------------------------

def decode_link(url: str) -> dict:
    """ResponsePage.aspx?id=<b64> holds tenant GUID + owner GUID + form id."""
    blob = parse_qs(urlparse(url).query)["id"][0]
    raw = base64.urlsafe_b64decode(blob + "=" * (-len(blob) % 4))
    return {
        "blob": blob,
        "tenant": str(uuid.UUID(bytes_le=raw[:16])),
        "owner": str(uuid.UUID(bytes_le=raw[16:32])),
        "short_id": raw[32:].decode("ascii", "replace"),
    }


def page_links(page: str) -> list:
    """The Forms ResponsePage URLs on one page of the site, in order."""
    path = REPO_ROOT / page
    try:
        text = path.read_text()
    except OSError as e:
        raise SystemExit(f"Cannot read {path}: {e}")
    return LINK_RE.findall(text)


def form_links() -> dict:
    """Decode the form links published on the site, keyed by output name."""
    out = {}
    for key, (page, index) in FORM_PAGES.items():
        urls = page_links(page)
        if len(urls) <= index:
            raise SystemExit(
                f"{page} has {len(urls)} form link(s); expected at least "
                f"{index + 1} for the {key} form. Has the page changed?")
        out[key] = decode_link(urls[index])

    for key, pages in DUPLICATE_FORM_PAGES.items():
        for page in pages:
            urls = page_links(page)
            if out[key]["blob"] not in [decode_link(u)["blob"] for u in urls]:
                raise SystemExit(
                    f"{page} links a different {key} form than "
                    f"{FORM_PAGES[key][0]}; students would land on the "
                    f"wrong form. Fix the two links (the others in "
                    f"{page}: {[u[-20:] for u in urls]}).")

    tenants = {info["tenant"] for info in out.values()}
    owners = {info["owner"] for info in out.values()}
    if len(tenants) > 1 or len(owners) > 1:
        raise SystemExit("The form links do not share a tenant/owner; "
                         "unexpected, check them by hand.")
    return out


# --------------------------------------------------------------------------
# Browser session
# --------------------------------------------------------------------------

class FormsSession:
    """Chromium context holding the Forms cookies, plus a JSON getter.

    Playwright is started explicitly rather than through a `with` block,
    because the context has to outlive the function that creates it.
    """

    def __init__(self, headless: bool):
        self._pw = sync_playwright().start()
        # channel="chromium" forces the full Chromium build: Playwright's
        # default headless shell cannot reach the network at all on this
        # machine (new headless in the full build works fine).
        self.context = self._pw.chromium.launch_persistent_context(
            str(PROFILE_DIR), headless=headless, channel="chromium",
            viewport={"width": 1400, "height": 950})
        self.page = (self.context.pages[0] if self.context.pages
                     else self.context.new_page())
        self.page.goto(ORIGIN, wait_until="domcontentloaded")

    def close(self):
        try:
            self.context.close()
        except Exception:
            pass
        try:
            self._pw.stop()
        except Exception:
            pass

    def get(self, path: str):
        """GET a formapi path; None when the session is not authenticated."""
        body = self.page.evaluate("""async (u) => {
            const r = await fetch(u, {headers: {"Accept": "application/json"},
                                      credentials: "include"});
            const t = await r.text();
            if (!r.headers.get("content-type")?.includes("json")) return null;
            return t;
        }""", path)
        if body is None:
            return None
        try:
            return json.loads(body)
        except ValueError:
            return None

    def authenticated(self) -> bool:
        # An expired session still answers with JSON, but with an error
        # payload ({"error": {"code": "701", "message": "Required user
        # login."}}), so presence of a body proves nothing.
        try:
            info = self.get("/formapi/api/userInfo")
        except Exception:
            # A navigation in flight (the SSO redirect) destroys the JS
            # context; report "not yet" and let the caller poll again.
            return False
        return (isinstance(info, dict) and "error" not in info
                and bool(info.get("id")))


def open_session(force_login: bool, timeout_s: int = 600) -> FormsSession:
    """Headless if the saved cookies still work, otherwise log in for real."""
    if not force_login:
        session = FormsSession(headless=True)
        if session.authenticated():
            print("Reusing the saved Forms session.", flush=True)
            return session
        session.close()

    print("""\
==============================================================================
  A Chromium window is opening to log in to Microsoft Forms.
    1. Log in with your NetID (+ MFA).
    2. Once you are on the Forms start page, close the window.
  You do not need to open the forms: the script fetches the responses.
  The session is then reused headlessly until the cookies expire.
==============================================================================
""", flush=True)
    session = FormsSession(headless=False)
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if session.authenticated():
            print("Logged in.", flush=True)
            return session
        try:
            session.page.wait_for_timeout(3000)
        except Exception:
            # The user closed the window; the cookies may still be good.
            break
    if session.authenticated():
        print("Logged in.", flush=True)
        return session
    session.close()
    raise SystemExit("Not logged in; nothing fetched.")


# --------------------------------------------------------------------------
# Fetching
# --------------------------------------------------------------------------

def api_base(info: dict) -> str:
    return (f"/formapi/api/{info['tenant']}/users/{info['owner']}")


def list_forms(session: FormsSession, links: dict) -> dict:
    """The forms to fetch, keyed as in the outputs.

    Every form is matched by the id decoded from its published link, which is
    the same blob the API returns in the form list.
    """
    info = next(iter(links.values()))
    data = session.get(f"{api_base(info)}/light/forms") or {}
    forms = data.get("value") or []
    out = {}
    for key, link in links.items():
        match = next((f for f in forms if f.get("id") == link["blob"]), None)
        if match is None:
            raise SystemExit(
                f"The {key} form ({link['short_id']}) is not in the owner's "
                f"form list: has it been deleted or replaced? Forms on offer: "
                f"{[f.get('title') for f in forms]}")
        out[key] = {"id": match["id"], "title": match.get("title", "")}
    return out


def questions(session: FormsSession, info: dict, form_id: str) -> dict:
    """{questionId: title} for one form."""
    data = session.get(f"{api_base(info)}/forms('{form_id}')/questions") or {}
    return {q["id"]: q.get("title", "") for q in data.get("value") or []}


def responses(session: FormsSession, info: dict, form_id: str) -> list:
    data = session.get(f"{api_base(info)}/forms('{form_id}')/responses") or {}
    return data.get("value") or []


def parse_answers(resp: dict) -> list:
    """The answers arrive as a JSON string, not as a nested array."""
    answers = resp.get("answers")
    if isinstance(answers, str):
        try:
            answers = json.loads(answers)
        except ValueError:
            answers = []
    return answers or []


def answer_values(resp: dict, titles: dict) -> dict:
    """{lowercased question title: value} for one response."""
    out = {}
    for answer in parse_answers(resp):
        title = titles.get(answer.get("questionId"), "").lower().strip()
        value = answer.get("answer1")
        if title:
            out[title] = "" if value is None else str(value).strip()
    return out


def flatten(key: str, rows: list, titles: dict) -> list:
    """One dict per assessment response, questions mapped onto columns."""
    out = []
    for resp in rows:
        row = {
            "form": key,
            "response_id": resp.get("id", ""),
            "submitted": (resp.get("submitDate") or "")[:16].replace("T", " "),
            "responder": resp.get("responder", ""),
            "student": "", "date": "", "time": "", "room": "",
        }
        for title, value in answer_values(resp, titles).items():
            if title.startswith("student name"):
                row["student"] = value
            elif "date" in title:
                row["date"] = value
            elif "time" in title:
                row["time"] = value
            elif "room" in title:
                row["room"] = value
            else:
                row[title] = value
        out.append(row)
    return out


def flatten_topic(rows: list, titles: dict) -> list:
    """One dict per topic-pick response; the student is the responder."""
    out = []
    for resp in rows:
        row = {
            "response_id": resp.get("id", ""),
            "submitted": (resp.get("submitDate") or "")[:16].replace("T", " "),
            "student": resp.get("responderName", ""),
            "email": resp.get("responder", ""),
            "topic": "", "supervisor": "",
        }
        for title, value in answer_values(resp, titles).items():
            if "supervisor" in title:
                row["supervisor"] = value
            elif "topic" in title or "title" in title:
                row["topic"] = value
        out.append(row)
    return out


# --------------------------------------------------------------------------
# Hand corrections
# --------------------------------------------------------------------------

def load_corrections(path: Path = CORRECTIONS_FILE) -> dict:
    """registrations/corrections.yml -> {fields, delegates, path}.

    fields    {(form, response_id): correction item}
    delegates {normalised student: delegate item}
    """
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except FileNotFoundError:
        return {"fields": {}, "delegates": {}, "path": path}
    fields = {}
    for item in data.get("corrections") or []:
        key = (str(item.get("form", "")).strip().lower(),
               str(item.get("response_id", "")).strip())
        if key[1]:
            fields[key] = item
    delegates = {}
    for item in data.get("delegates") or []:
        name = normalise(str(item.get("student", "")))
        if name:
            delegates[name] = item
    return {"fields": fields, "delegates": delegates, "path": path}


def apply_corrections(rows: list, corrections: dict) -> tuple:
    """Overwrite fields of the matching responses in place.

    Returns (notes about what was applied, stale (form, response_id) keys).
    """
    applied, used = [], set()
    for row in rows:
        key = (row["form"].strip().lower(), str(row["response_id"]).strip())
        item = corrections["fields"].get(key)
        if item is None:
            continue
        used.add(key)
        expected = normalise(str(item.get("student", "")))
        if expected and normalise(row["student"]) != expected:
            applied.append(f"! {item.get('form')} response {key[1]} is "
                           f"{row['student']}, but the correction names "
                           f"{item.get('student')} -- applied anyway")
        changes = []
        for field, value in (item.get("set") or {}).items():
            old = row.get(field, "")
            row[field] = str(value)
            changes.append(f"{field} {old!r} -> {value!r}")
        note = f" -- {item['note']}" if item.get("note") else ""
        applied.append(f"{row['student'] or key[1]} ({item.get('form')}): "
                       f"{', '.join(changes) or 'nothing set'}{note}")
    stale = sorted(set(corrections["fields"]) - used)
    return applied, stale


def report_corrections(applied: list, stale: list, delegates: dict) -> None:
    if not (applied or stale or delegates):
        return
    print("\n=== corrections (registrations/corrections.yml) ===", flush=True)
    for line in applied:
        print(f"  {line}")
    for form, response_id in stale:
        print(f"  ! no {form} response {response_id} anymore -- "
              f"stale correction, remove it")
    for item in delegates.values():
        delegate = item.get("delegate") or {}
        note = f" -- {item['note']}" if item.get("note") else ""
        print(f"  {item.get('student')}: delegate "
              f"{delegate.get('display_name', '?')} "
              f"<{delegate.get('email', '?')}>{note}")


# --------------------------------------------------------------------------
# Cross-check against the open MyCase cases
# --------------------------------------------------------------------------

def ongoing_entries() -> list:
    """The entries of _data/ongoing_theses.yml (empty if unreadable)."""
    try:
        return yaml.safe_load(ONGOING_YML.read_text()) or []
    except OSError:
        return []


def ongoing_names() -> set:
    """Normalised full names of the students on the Current Theses page."""
    names = set()
    for entry in ongoing_entries():
        given = str(entry.get("name", "")).strip()
        surname = str(entry.get("surname", "")).strip()
        if given or surname:
            names.add(normalise(f"{given} {surname}"))
    return names


def normalise(name: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z ]", "", name.lower())).strip()


MISSING_ROOMS = {"TBA", "TBD", "-"}


def normalise_room(room: str) -> str:
    """Canonical room code: "Room-08.01.West.555" -> "01.West.555".

    The registration form carries a "Room-" prefix and the Bouwkunde building
    number, neither of which belongs to the room name, and it separates the
    parts of a code with spaces or pluses where the room signs use dots. With
    both cleaned up, the same room always shows up under one name. The missing
    markers and plain names without digits ("Hall P") are left alone.
    """
    text = re.sub(r"\s+", " ", str(room or "")).strip()
    if not text or text.upper() in MISSING_ROOMS:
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
    # "08.01.West.555" -> "01.West.555": the building number is the same for
    # every room in the building, the floor (01, BG, ...) is what differs.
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


def same_text(a: str, b: str) -> bool:
    """Compare titles/supervisor names ignoring case and spacing."""
    return re.sub(r"\s+", " ", a).strip().casefold() == \
        re.sub(r"\s+", " ", b).strip().casefold()


def report_assessments(rows: list) -> None:
    """Print the registrations and flag anything that needs a manual look."""
    current = ongoing_names()
    print("\n=== assessment registrations ===", flush=True)
    for row in sorted(rows, key=lambda r: (r["date"], r["time"])):
        print(f"  {row['form']:10s} {row['date']} {row['time']:14s} "
              f"{row['room']:22s} {row['student']}", flush=True)

    problems = []
    for row in rows:
        if not row["student"]:
            problems.append(f"response {row['response_id']} ({row['form']}) "
                            f"has no student name")
        if not row["date"]:
            problems.append(f"{row['student'] or row['response_id']} "
                            f"({row['form']}) has no date")
        if not row["room"] or row["room"].strip().upper() in MISSING_ROOMS:
            problems.append(f"{row['student'] or row['response_id']} "
                            f"({row['form']}) has no room yet")
        if current and row["student"] and normalise(row["student"]) not in current:
            problems.append(f"{row['student']} ({row['form']}) is not in "
                            f"_data/ongoing_theses.yml -- no open MyCase case?")

    seen = {}
    for row in rows:
        key = (row["form"], normalise(row["student"]))
        if not key[1]:
            continue
        seen.setdefault(key, []).append(row["response_id"])
    for (form, student), ids in seen.items():
        if len(ids) > 1:
            problems.append(f"{student} submitted the {form} form "
                            f"{len(ids)} times (responses {ids}); "
                            f"the latest edit is likely the valid one")

    print_problems(problems)


def mycase_topics() -> dict:
    """{normalised name: {'title', 'supervisor'}} from MyCase's case index.

    Optional: mycase/ only exists after scripts/fetch_mycase.py has run. Open
    cases win over closed ones for the same student.
    """
    try:
        with MYCASE_INDEX.open(encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
    except OSError:
        return {}
    out = {}
    for row in rows:
        key = normalise(row.get("student_name", ""))
        if not key:
            continue
        if key in out and out[key]["_status"] == "open":
            continue
        out[key] = {
            "title": (row.get("thesis_title") or "").strip(),
            "supervisor": (row.get("supervisor_1") or "").strip(),
            "_status": row.get("status", ""),
        }
    return out


def report_topics(rows: list, fill: bool = False) -> None:
    """Print the topic picks and compare them with the rest of the site data.

    MyCase has priority: a title or first supervisor registered there is
    authoritative, and the form only fills in what is still missing (usually a
    case that is in Preparation, where MyCase has neither yet). Nothing is ever
    overwritten, and a disagreement is reported rather than resolved.
    """
    entries = ongoing_entries()
    by_name = {normalise(f"{e.get('name', '')} {e.get('surname', '')}"): e
               for e in entries}
    mycase = mycase_topics()
    print("\n=== thesis topic picks ===", flush=True)
    for row in rows:
        print(f"  {row['student'] or row['email']}", flush=True)
        print(f"    {row['topic']}", flush=True)
        print(f"    1st supervisor: {row['supervisor']}", flush=True)
    if not mycase:
        print("  (mycase/mycase_index.csv missing: run scripts/fetch_mycase.py "
              "to let MyCase take priority)", flush=True)

    problems, fills = [], []
    for row in rows:
        key = normalise(row["student"])
        entry = by_name.get(key)
        if entry is None:
            problems.append(f"{row['student'] or row['email']} filled in the "
                            f"topic form but is not in _data/ongoing_theses.yml")
            continue
        yaml_title = str(entry.get("title") or "").strip()
        yaml_supervisors = str(entry.get("supervisors") or "").strip()
        known = mycase.get(key) or {}
        mc_title = known.get("title", "")
        mc_supervisor = known.get("supervisor", "")

        # The value that wins, and where it came from.
        title, title_src = ((mc_title, "MyCase") if mc_title
                            else (yaml_title, "_data/ongoing_theses.yml"))
        supervisor, supervisor_src = (
            (mc_supervisor, "MyCase") if mc_supervisor
            else (yaml_supervisors.split(";")[0].strip(),
                  "_data/ongoing_theses.yml"))

        if not row["topic"]:
            problems.append(f"{row['student']} submitted no topic title")
        elif not title:
            fills.append((entry, "title", row["topic"], row))
        elif not same_text(title, row["topic"]):
            problems.append(
                f"{row['student']}: the form says {row['topic']!r} but "
                f"{title_src} has {title!r} -- {title_src} wins, so either "
                f"the form or the case needs correcting")

        if not row["supervisor"]:
            problems.append(f"{row['student']} submitted no 1st supervisor")
        elif not supervisor:
            fills.append((entry, "supervisors", row["supervisor"], row))
        elif not same_text(supervisor, row["supervisor"]):
            problems.append(
                f"{row['student']}: the form says 1st supervisor "
                f"{row['supervisor']!r} but {supervisor_src} has "
                f"{supervisor!r} -- {supervisor_src} wins")

        # MyCase has moved on from the published page: sync it.
        if mc_title and yaml_title and not same_text(mc_title, yaml_title):
            problems.append(f"{row['student']}: MyCase title {mc_title!r} is "
                            f"not in _data/ongoing_theses.yml ({yaml_title!r}) "
                            f"-- run scripts/update_theses.py")

        if not row["email"].lower().endswith(("@tudelft.nl", "@student.tudelft.nl")):
            problems.append(f"{row['student']} replied from {row['email']!r}; "
                            f"not a TU Delft address, check that it is the "
                            f"right student")

    for entry, field, value, row in fills:
        print(f"  + {'filled' if fill else 'can fill'} "
              f"{row['student']}.{field} = {value!r}", flush=True)
    if fills and fill:
        for entry, field, value, _ in fills:
            entry[field] = value
        import update_theses
        update_theses.write_yaml(entries)
        print(f"Updated {rel(ONGOING_YML)} "
              f"({len(fills)} fields); review with git diff.", flush=True)
    elif fills:
        print("  (re-run with --fill to write those into "
              "_data/ongoing_theses.yml)", flush=True)

    print_problems(problems)


def print_problems(problems: list) -> None:
    if problems:
        print("\n=== needs a look ===", flush=True)
        for problem in problems:
            print(f"  ! {problem}", flush=True)
    else:
        print("  nothing to flag.", flush=True)


def rel(path: Path) -> str:
    """Path relative to the repo when possible (for messages)."""
    try:
        return str(path.relative_to(REPO_ROOT))
    except ValueError:
        return str(path)


def write_csv(path: Path, columns: list, rows: list) -> None:
    columns = columns + sorted({c for r in rows for c in r} - set(columns))
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    print(f"Wrote {rel(path)} ({len(rows)} rows)", flush=True)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--login", action="store_true",
                    help="force a fresh browser login")
    ap.add_argument("--timeout", type=int, default=600,
                    help="seconds to wait for the login (default 600)")
    ap.add_argument("--fill", action="store_true",
                    help="write topics/1st supervisors that MyCase does not "
                         "have yet into _data/ongoing_theses.yml")
    args = ap.parse_args()

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    links = form_links()
    info = next(iter(links.values()))  # both forms share tenant/owner
    print(f"tenant {info['tenant']}, owner {info['owner']}", flush=True)

    assessments, topics = [], []
    session = open_session(force_login=args.login, timeout_s=args.timeout)
    try:
        for key, form in list_forms(session, links).items():
            titles = questions(session, info, form["id"])
            raw = responses(session, info, form["id"])
            (OUT_DIR / f"{key}_responses.json").write_text(
                json.dumps(raw, indent=1, ensure_ascii=False))
            if key == "topics":
                flat_topics = flatten_topic(raw, titles)
                print(f"topics: {len(flat_topics)} responses "
                      f"({form['title']})", flush=True)
                topics.extend(flat_topics)
            else:
                flat = flatten(key, raw, titles)
                print(f"{key}: {len(flat)} responses ({form['title']})",
                      flush=True)
                assessments.extend(flat)
    finally:
        session.close()

    corrections = load_corrections()
    applied, stale = apply_corrections(assessments, corrections)
    for row in assessments:
        row["room"] = normalise_room(row["room"])

    write_csv(ASSESSMENTS_CSV, FIELDS, assessments)
    write_csv(TOPICS_CSV, TOPIC_FIELDS, topics)

    report_corrections(applied, stale, corrections["delegates"])
    report_assessments(assessments)
    report_topics(topics, fill=args.fill)
    print("\nNext: python3 scripts/kickoff_overview.py -- refresh the sheet the "
          "faculty admins hold (offline, a second); re-run it after every "
          "corrections.yml edit or delegate appointment too.", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
