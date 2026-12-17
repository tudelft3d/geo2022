#!/usr/bin/env python3
"""Run the GEO2022 calendar-export flow and download calendar.json from OneDrive.

scripts/calendar_export_flow.md describes the Power Automate flow that exports
the coordinator's Outlook calendar as JSON to OneDrive/GEO2022/calendar.json.
This script performs the whole check in one go, reusing the persistent browser
profile from scripts/fetch_registrations.py (the Microsoft/Forms login is the
same):

  1. open Power Automate (make.powerautomate.com), find the flow by name and
     read its manual-trigger URL and input schema;
  2. POST the from/to dates to the trigger URL to run the flow;
  3. wait for OneDrive to show a newer calendar.json and download it to
     registrations/calendar.json (gitignored: it carries e-mail addresses);
  4. run scripts/verify_invitations.py against it.

Requires: playwright (playwright install chromium). The profile is reused
headlessly until the Microsoft session expires; run
`python3 scripts/fetch_registrations.py --login` to refresh it.

Usage:

  python3 scripts/fetch_calendar.py
  python3 scripts/fetch_calendar.py --from 2026-11-01 --to 2027-03-01
  python3 scripts/fetch_calendar.py --no-verify
"""

import argparse
import datetime as dt
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import quote

from playwright.sync_api import sync_playwright

REPO_ROOT = Path(__file__).resolve().parent.parent
REG_DIR = REPO_ROOT / "registrations"
CALENDAR_PATH = REG_DIR / "calendar.json"
PROFILE_DIR = REPO_ROOT / "registrations_profile"

POWER_AUTOMATE = "https://make.powerautomate.com"
SHAREPOINT = "https://tud365-my.sharepoint.com"

DEFAULT_FLOW = "GEO2022 calendar export"
DEFAULT_FOLDER = "GEO2022"
DEFAULT_FILE = "calendar.json"
DEFAULT_FROM = "2026-11-01"
DEFAULT_TO = "2027-03-01"

# On this machine the VPN's DNS servers do not resolve the Microsoft endpoints
# (make.powerautomate.com, the SharePoint tenant), while the network path
# works. Resolve through DNS-over-HTTPS in Chromium so the browser can reach
# them without touching the system resolver.
BROWSER_ARGS = [
    "--enable-features=DnsOverHttps",
    "--dns-over-https-mode=secure",
    "--dns-over-https-templates=https://cloudflare-dns.com/dns-query",
]


def wait_for_one_page(session, timeout_s=30):
    """Return the first open page, creating one if the browser closed it."""
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        pages = [p for p in session.pages if not p.is_closed()]
        if pages:
            return pages[0]
        time.sleep(0.5)
    return session.new_page()


def personal_site(page):
    """Find the /personal/<site>/ segment of the signed-in OneDrive."""
    page.goto(f"{SHAREPOINT}/my", wait_until="domcontentloaded", timeout=60000)
    page.wait_for_timeout(6000)
    site = page.evaluate("""() => {
      for (const a of document.querySelectorAll('a')) {
        const h = a.getAttribute('href') || '';
        const m = h.match(/\\/personal\\/([^\\/]+)\\//);
        if (m) return m[1];
      }
      return null;
    }""")
    if not site:
        raise SystemExit("Could not find the OneDrive personal site "
                         "(session expired? run fetch_registrations.py --login)")
    return site


def list_files(page, site, folder):
    """Files in the OneDrive folder, via SharePoint's REST endpoint."""
    url = (f"{SHAREPOINT}/personal/{site}/_api/web/GetFolderByServerRelativeUrl("
           f"'/personal/{site}/Documents/{folder}')/Files"
           "?$select=Name,Length,TimeLastModified,ServerRelativeUrl")
    result = page.evaluate("""async (u) => {
      const r = await fetch(u, {headers: {"Accept": "application/json"},
                                credentials: "include"});
      const t = await r.text();
      if (!r.ok) return {status: r.status, body: t.slice(0, 500)};
      try { return {status: r.status, data: JSON.parse(t)}; }
      catch (e) { return {status: r.status, body: t.slice(0, 500)}; }
    }""", url)
    if result.get("status") != 200 or "data" not in result:
        raise SystemExit(f"Could not list OneDrive folder /{folder}: "
                         f"{result}")
    return result["data"].get("value", [])


def parse_time(value):
    return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))


def run_flow(page, flow_name, date_from, date_to, timeout_s=60):
    """Trigger the Power Automate flow directly through its trigger API."""
    page.goto(f"{POWER_AUTOMATE}/flows", wait_until="domcontentloaded",
              timeout=60000)
    page.wait_for_timeout(10000)

    deadline = time.time() + 30
    href = None
    while time.time() < deadline and not href:
        href = page.evaluate("""(name) => {
          for (const a of document.querySelectorAll('a')) {
            const h = a.getAttribute('href') || '';
            const t = (a.innerText || '').trim();
            if (h.includes('/flows/') && t.toLowerCase().includes(name.toLowerCase()))
              return h;
          }
          return null;
        }""", flow_name)
        if not href:
            page.wait_for_timeout(2000)
    if not href:
        raise SystemExit(f"Flow '{flow_name}' not found in Power Automate")
    if "/details" not in href:
        href = href.split("?")[0].rstrip("/") + "/details"
    flow_id = href.split("/flows/")[1].split("/")[0]

    state = {"flow": None, "auth": None}

    def on_response(response):
        try:
            if (flow_id.lower() in response.url.lower()
                    and "powerautomate/flows/" in response.url
                    and "api-version=1" in response.url
                    and response.status == 200):
                text = response.text()
                if "flowTriggerUri" in text:
                    state["flow"] = json.loads(text)
        except Exception:
            pass

    def on_request(request):
        try:
            if (state["auth"] is None
                    and flow_id.lower() in request.url.lower()
                    and "environment.api.powerplatform.com" in request.url
                    and request.method == "GET"):
                auth = request.headers.get("authorization")
                if auth and auth.lower().startswith("bearer "):
                    state["auth"] = auth
        except Exception:
            pass

    page.on("response", on_response)
    page.on("request", on_request)
    try:
        page.goto(POWER_AUTOMATE + href, wait_until="domcontentloaded",
                  timeout=60000)
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            if state["flow"] and state["auth"]:
                break
            page.wait_for_timeout(1000)
    finally:
        page.remove_listener("response", on_response)
        page.remove_listener("request", on_request)
    if not state["flow"] or not state["auth"]:
        raise SystemExit("Could not read the flow's trigger URL from Power "
                         "Automate (is the saved session still valid?)")

    props = state["flow"].get("properties", {})
    trigger_uri = props.get("flowTriggerUri")
    trigger = (props.get("definition", {}).get("triggers", {})
               .get("manual", {}))
    schema = (trigger.get("inputs", {}).get("schema", {})
              .get("properties", {}))
    if not trigger_uri or not schema:
        raise SystemExit("The flow has no manual trigger with inputs")

    # Map the trigger's declared titles ('from', 'to') to its keys
    # (Power Automate names them text / text_1).
    by_title = {str(v.get("title", "")).lower(): k
                for k, v in schema.items()}
    from_key = by_title.get("from") or next(iter(schema))
    to_key = by_title.get("to") or next(
        (k for k in schema if k != from_key), None)
    payload = {from_key: date_from}
    if to_key:
        payload[to_key] = date_to

    response = page.request.post(
        trigger_uri,
        headers={"Authorization": state["auth"],
                 "Content-Type": "application/json"},
        data=json.dumps(payload))
    if response.status not in (200, 201, 202, 204):
        raise SystemExit(f"Flow trigger failed: HTTP {response.status} "
                         f"{response.text()[:300]}")
    print(f"Triggered flow '{flow_name}' (HTTP {response.status})")


def wait_for_file(page, site, folder, filename, previous, timeout_s=60):
    """Poll OneDrive until filename has a modification time newer than previous."""
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        files = list_files(page, site, folder)
        entry = next((f for f in files if f.get("Name", "").lower()
                      == filename.lower()), None)
        if entry:
            modified = parse_time(entry["TimeLastModified"])
            if previous is None or modified > previous:
                return entry, modified
        time.sleep(3)
    raise SystemExit("The flow did not refresh "
                     f"/{folder}/{filename} within {timeout_s} seconds")


def download_file(page, site, folder, filename):
    source = f"/personal/{site}/Documents/{folder}/{filename}"
    url = (f"{SHAREPOINT}/personal/{site}/_layouts/15/download.aspx"
           f"?SourceUrl={quote(source, safe='')}")
    result = page.evaluate("""async (u) => {
      const r = await fetch(u, {
        headers: {"Accept": "application/json, application/octet-stream"},
        credentials: "include"
      });
      const t = await r.text();
      if (!r.ok) return {status: r.status, body: t.slice(0, 500)};
      return {status: r.status, body: t};
    }""", url)
    if result.get("status") != 200:
        raise SystemExit(f"Download failed: HTTP {result.get('status')} "
                         f"{result.get('body')}")
    return result["body"].encode("utf-8")


def main(argv=None):
    global SHAREPOINT
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except Exception:
        pass
    parser = argparse.ArgumentParser(
        description="Run the Power Automate calendar export and verify the "
                    "assessment invitations against the downloaded file.")
    parser.add_argument("--from", dest="date_from", default=DEFAULT_FROM,
                        help=f"flow 'from' date (default {DEFAULT_FROM})")
    parser.add_argument("--to", dest="date_to", default=DEFAULT_TO,
                        help=f"flow 'to' date (default {DEFAULT_TO})")
    parser.add_argument("--flow-name", default=DEFAULT_FLOW,
                        help=f"Power Automate flow name (default {DEFAULT_FLOW})")
    parser.add_argument("--folder", default=DEFAULT_FOLDER,
                        help=f"OneDrive folder (default {DEFAULT_FOLDER})")
    parser.add_argument("--file-name", default=DEFAULT_FILE,
                        help=f"OneDrive file name (default {DEFAULT_FILE})")
    parser.add_argument("--sharepoint", default=SHAREPOINT,
                        help="OneDrive/SharePoint tenant URL")
    parser.add_argument("--no-verify", action="store_true",
                        help="skip scripts/verify_invitations.py")
    parser.add_argument("--timeout", type=int, default=60,
                        help="seconds to wait for OneDrive to update (default 60)")
    args = parser.parse_args(argv)

    SHAREPOINT = args.sharepoint.rstrip("/")

    with sync_playwright() as pw:
        context = pw.chromium.launch_persistent_context(
            str(PROFILE_DIR), headless=True, channel="chromium",
            viewport={"width": 1400, "height": 950}, args=BROWSER_ARGS)
        page = context.pages[0] if context.pages else context.new_page()

        site = personal_site(page)
        files = list_files(page, site, args.folder)
        entry = next((f for f in files if f.get("Name", "").lower()
                      == args.file_name.lower()), None)
        previous = parse_time(entry["TimeLastModified"]) if entry else None
        if previous:
            print(f"OneDrive /{args.folder}/{args.file_name} before: "
                  f"{previous.isoformat()}")
        else:
            print(f"OneDrive /{args.folder}/{args.file_name} does not exist yet")

        print(f"Running '{args.flow_name}' from {args.date_from} to "
              f"{args.date_to} ...")
        run_flow(page, args.flow_name, args.date_from, args.date_to)

        page = wait_for_one_page(context)
        page.goto(f"{SHAREPOINT}/my", wait_until="domcontentloaded",
                  timeout=60000)
        page.wait_for_timeout(3000)
        entry, modified = wait_for_file(page, site, args.folder, args.file_name,
                                        previous, timeout_s=args.timeout)
        print(f"OneDrive /{args.folder}/{args.file_name} refreshed: "
              f"{modified.isoformat()} ({entry.get('Length')} bytes)")

        body = download_file(page, site, args.folder, args.file_name)
        try:
            events = json.loads(body)
        except ValueError as exc:
            raise SystemExit(f"Downloaded file is not valid JSON: {exc}")
        if not isinstance(events, list):
            raise SystemExit("Downloaded JSON is not an event array")
        description = ""
        if events:
            starts = sorted(str(e.get("start", "")) for e in events if e)
            if starts:
                description = f", {starts[0][:10]} to {starts[-1][:10]}"
        print(f"Downloaded {len(events)} event(s){description}")

        REG_DIR.mkdir(parents=True, exist_ok=True)
        temp = CALENDAR_PATH.with_suffix(".json.tmp")
        temp.write_bytes(body)
        os.replace(temp, CALENDAR_PATH)
        print(f"Wrote {CALENDAR_PATH}")
        context.close()

    if not args.no_verify:
        verify = Path(__file__).resolve().parent / "verify_invitations.py"
        return subprocess.call([sys.executable, str(verify),
                                "--calendar", str(CALENDAR_PATH)])
    return 0


if __name__ == "__main__":
    sys.exit(main())
