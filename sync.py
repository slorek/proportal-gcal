#!/usr/bin/env python3
"""
proportal-gcal: sync a student's lesson timetable from a ProSolution
Parent Portal / ProPortal into a Google Calendar.

Usage:
  python sync.py               run once
  python sync.py --dry-run     fetch + parse + show what would change, write nothing
  python sync.py --check-login only test the portal login
  python sync.py --loop        run now, then at every hour listed in RUN_HOURS

All configuration comes from environment variables (see .env.example).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import logging.handlers
import os
import re
import sys
import time
import traceback
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup, Tag

VERSION = "1.0.0"
TOOL_TAG = "proportal-gcal"
log = logging.getLogger(TOOL_TAG)


# --------------------------------------------------------------------------- config

def env(name: str, default: str | None = None, required: bool = False) -> str:
    val = os.environ.get(name, default)
    if required and not val:
        raise ConfigError(f"Missing required setting {name} (see .env.example)")
    return val or ""


class ConfigError(Exception):
    pass


class PortalError(Exception):
    pass


class PortalUnavailable(PortalError):
    """Portal down, timing out or returning server errors: worth retrying later."""


class YearUnavailable(PortalError):
    """The portal has no timetable page for this academic year (yet)."""


@dataclass
class Config:
    base_url: str
    username: str
    password: str
    student_ref: str
    academic_year_id: str
    timetable_path: str
    calendar_id: str
    service_account_file: str
    service_account_json: str
    weeks_ahead: int
    run_hours: list[int]
    tz: ZoneInfo
    data_dir: Path
    healthcheck_url: str
    ntfy_url: str
    title_map: list[tuple[str, str]]
    timeout: int
    summer_break: tuple[tuple[int, int], tuple[int, int]]
    retry_minutes: int
    alert_after: int

    @classmethod
    def load(cls, need_google: bool = True) -> "Config":
        title_map = []
        for part in env("TITLE_MAP", "").split(";"):
            if "=" in part:
                k, v = part.split("=", 1)
                if k.strip():
                    title_map.append((k.strip().lower(), v.strip()))
        return cls(
            base_url=env("PORTAL_BASE_URL", required=True).rstrip("/"),
            username=env("PORTAL_USERNAME", required=True),
            password=env("PORTAL_PASSWORD", required=True),
            student_ref=env("STUDENT_REF", required=True),
            academic_year_id=env("ACADEMIC_YEAR_ID", "auto").strip().lower(),
            timetable_path=env("TIMETABLE_PATH", "pages/ilp/prosolution/26_1/pstimetable.aspx").strip("/"),
            calendar_id=env("GOOGLE_CALENDAR_ID", required=need_google),
            service_account_file=env("GOOGLE_SERVICE_ACCOUNT_FILE", "/data/service-account.json"),
            service_account_json=env("GOOGLE_SERVICE_ACCOUNT_JSON", ""),
            weeks_ahead=int(env("WEEKS_AHEAD", "6")),
            run_hours=[int(h) for h in env("RUN_HOURS", "6,18").split(",") if h.strip()],
            tz=ZoneInfo(env("TZ", "Europe/London")),
            data_dir=Path(env("DATA_DIR", "/data")),
            healthcheck_url=env("HEALTHCHECK_URL", "").rstrip("/"),
            ntfy_url=env("NTFY_URL", ""),
            title_map=title_map,
            timeout=int(env("HTTP_TIMEOUT", "180")),
            summer_break=parse_summer_break(env("SUMMER_BREAK", "07-15:09-10")),
            retry_minutes=int(env("RETRY_MINUTES", "60")),
            alert_after=max(1, int(env("ALERT_AFTER_FAILURES", "3"))),
        )

    def year_for(self, d: date) -> str:
        """ProSolution academic year id for a date, e.g. 2627 for Sep 2026 - Jul 2027."""
        if self.academic_year_id not in ("", "auto"):
            return self.academic_year_id
        start = d.year if d.month >= 8 else d.year - 1
        return f"{start % 100:02d}{(start + 1) % 100:02d}"

    def timetable_url(self, year_id: str) -> str:
        return (f"{self.base_url}/{self.timetable_path}"
                f"?studentref={self.student_ref}&academicyearid={year_id}")

    def in_summer_break(self, d: date) -> bool:
        (sm, sd), (em, ed) = self.summer_break
        return (sm, sd) <= (d.month, d.day) <= (em, ed)


def parse_summer_break(value: str) -> tuple[tuple[int, int], tuple[int, int]]:
    try:
        a, b = value.split(":")
        (am, ad), (bm, bd) = (tuple(int(x) for x in part.split("-")) for part in (a, b))
        return (am, ad), (bm, bd)
    except ValueError as e:
        raise ConfigError(f"SUMMER_BREAK must look like 07-15:09-10, got {value!r}") from e


# --------------------------------------------------------------------------- model

@dataclass
class Lesson:
    date: str          # YYYY-MM-DD
    start: str         # HH:MM
    end: str           # HH:MM
    title: str
    code: str = ""
    group: str = ""
    tutor: str = ""
    room: str = ""
    extra: str = ""    # e.g. "Break: 1"
    raw: str = ""

    @property
    def key(self) -> str:
        # identifies a lesson slot; room/tutor changes become updates, not new events
        return f"{self.date}|{self.start}|{self.end}|{self.code or self.title}"


@dataclass
class WeekResult:
    monday: date
    ok: bool
    lessons: list[Lesson] = field(default_factory=list)
    note: str = ""
    transient: bool = False   # failed because the portal was unavailable


# --------------------------------------------------------------------------- debug dump

class Debug:
    """Saves every fetched page and the parsed output of the latest run to DATA_DIR/debug/latest."""

    def __init__(self, data_dir: Path):
        self.dir = data_dir / "debug" / "latest"
        self.dir.mkdir(parents=True, exist_ok=True)
        for f in self.dir.iterdir():
            if f.is_file():
                f.unlink()
        self.n = 0

    def save(self, name: str, content: str | bytes | dict | list) -> Path:
        self.n += 1
        path = self.dir / f"{self.n:02d}-{name}"
        if isinstance(content, (dict, list)):
            path.write_text(json.dumps(content, indent=2, default=str), encoding="utf-8")
        elif isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(content, encoding="utf-8")
        return path


# --------------------------------------------------------------------------- portal client

def form_fields(form: Tag) -> dict[str, str]:
    """Serialise an HTML form like a browser would, minus submit buttons."""
    data: dict[str, str] = {}
    for inp in form.find_all(["input", "select", "textarea"]):
        name = inp.get("name")
        if not name:
            continue
        if inp.name == "select":
            opt = inp.find("option", selected=True) or inp.find("option")
            data[name] = opt.get("value", opt.get_text(strip=True)) if opt else ""
        elif inp.name == "textarea":
            data[name] = inp.get_text()
        else:
            typ = (inp.get("type") or "text").lower()
            if typ in ("submit", "button", "image", "reset", "file"):
                continue
            if typ in ("checkbox", "radio") and not inp.has_attr("checked"):
                continue
            data[name] = inp.get("value", "on" if typ in ("checkbox", "radio") else "")
    return data


def find_submit(form: Tag, pattern: str) -> tuple[str, str] | None:
    rx = re.compile(pattern, re.I)
    for el in form.find_all(["input", "button"]):
        typ = (el.get("type") or ("submit" if el.name == "button" else "text")).lower()
        if typ not in ("submit", "image"):
            continue
        label = el.get("value") or el.get_text(" ", strip=True) or el.get("id") or el.get("name") or ""
        if rx.search(label) or rx.search(el.get("id") or "") or rx.search(el.get("name") or ""):
            if el.get("name"):
                return el["name"], el.get("value", "")
    return None


def find_postback_target(form: Tag, pattern: str) -> str | None:
    """ASP.NET LinkButtons submit via javascript:__doPostBack('target','')."""
    rx = re.compile(pattern, re.I)
    for a in form.find_all("a", href=True):
        m = re.search(r"__doPostBack\('([^']+)'", a["href"])
        if m and (rx.search(a.get_text(" ", strip=True)) or rx.search(a.get("id") or "")):
            return m.group(1)
    return None


class Portal:
    def __init__(self, cfg: Config, debug: Debug):
        self.cfg = cfg
        self.debug = debug
        self.s = requests.Session()
        self.s.headers["User-Agent"] = (
            "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
            f"Chrome/124.0 Safari/537.36 {TOOL_TAG}/{VERSION}")
        self.page: BeautifulSoup | None = None
        self.page_url = ""
        self.year: str | None = None

    def _req(self, method: str, url: str, **kw) -> requests.Response:
        last: Exception | None = None
        for attempt in range(1, 4):
            try:
                t0 = time.monotonic()
                r = self.s.request(method, url, timeout=self.cfg.timeout, **kw)
                log.debug("%s %s -> %s in %.1fs", method, r.url.split("?")[0], r.status_code, time.monotonic() - t0)
                r.raise_for_status()
                return r
            except requests.RequestException as e:
                last = e
                log.warning("%s %s failed (attempt %d/3): %s", method, url.split("?")[0], attempt, e)
                time.sleep(10 * attempt)
        raise PortalUnavailable(f"Portal unreachable after 3 attempts: {last}")

    @staticmethod
    def _is_login_page(soup: BeautifulSoup, url: str) -> bool:
        return "login" in url.lower() or soup.find("input", attrs={"type": "password"}) is not None

    def login(self, year_id: str) -> None:
        log.info("Opening timetable page (portal is slow, this can take a while)…")
        r = self._req("GET", self.cfg.timetable_url(year_id))
        soup = BeautifulSoup(r.text, "html.parser")
        if not self._is_login_page(soup, r.url):
            log.info("Already signed in")
            self.page, self.page_url, self.year = soup, r.url, year_id
            return
        self.debug.save("login-page.html", r.text)
        pw = soup.find("input", attrs={"type": "password"})
        if not pw:
            raise PortalError("Login page has no password box; see debug/latest/*login-page.html")
        form = pw.find_parent("form")
        data = form_fields(form)
        user = None
        for inp in form.find_all("input"):
            typ = (inp.get("type") or "text").lower()
            if typ in ("text", "email") and inp.get("name"):
                if user is None or re.search(r"user|login|email", inp["name"], re.I):
                    user = inp
                    if re.search(r"user|login|email", inp["name"], re.I):
                        break
        if not user:
            raise PortalError("Could not find the username box on the login page")
        data[user["name"]] = self.cfg.username
        data[pw["name"]] = self.cfg.password
        btn = find_submit(form, r"log\s*in|sign\s*in|login|submit")
        if btn:
            data[btn[0]] = btn[1]
        else:
            target = find_postback_target(form, r"log\s*in|sign\s*in|login")
            if target:
                data["__EVENTTARGET"] = target
        action = urljoin(r.url, form.get("action") or r.url)
        log.info("Signing in as %s…", self.cfg.username)
        r2 = self._req("POST", action, data=data)
        soup2 = BeautifulSoup(r2.text, "html.parser")
        if self._is_login_page(soup2, r2.url):
            self.debug.save("login-failed.html", r2.text)
            msg = " ".join(t.get_text(" ", strip=True) for t in soup2.select(".validation-summary-errors, .error, .text-danger, [class*=error]"))[:200]
            raise PortalError(f"Login rejected – check PORTAL_USERNAME/PORTAL_PASSWORD. Page said: {msg or 'nothing useful'}")
        log.info("Signed in")
        # the portal normally redirects back to ReturnUrl; make sure we're on the timetable
        if "pstimetable" not in r2.url.lower():
            r2 = self._req("GET", self.cfg.timetable_url(year_id))
            soup2 = BeautifulSoup(r2.text, "html.parser")
            if self._is_login_page(soup2, r2.url):
                raise PortalError("Signed in but the timetable page still asks for a login")
        self.page, self.page_url, self.year = soup2, r2.url, year_id

    @staticmethod
    def _date_box(soup: BeautifulSoup) -> Tag | None:
        return (soup.find("input", attrs={"placeholder": re.compile("dd/mm/yyyy", re.I)})
                or soup.find("input", attrs={"name": re.compile(r"date|week", re.I), "type": "text"}))

    def open_year(self, year_id: str) -> None:
        """Switch to another academic year's timetable page (new GET, fresh form state)."""
        if self.year == year_id:
            return
        log.info("Switching to academic year %s/%s", year_id[:2], year_id[2:])
        r = self._req("GET", self.cfg.timetable_url(year_id))
        soup = BeautifulSoup(r.text, "html.parser")
        if self._is_login_page(soup, r.url):
            raise PortalError("Session expired while switching academic year")
        if "pstimetable" not in r.url.lower() or self._date_box(soup) is None:
            self.debug.save(f"year-{year_id}-unavailable.html", r.text)
            raise YearUnavailable(f"no timetable page for academic year {year_id}")
        self.page, self.page_url, self.year = soup, r.url, year_id

    def fetch_week(self, monday: date) -> str:
        """Post the 'Week Beginning' form for the given Monday and return the HTML."""
        assert self.page is not None
        date_input = self._date_box(self.page)
        if not date_input:
            self.debug.save("no-date-box.html", str(self.page))
            raise PortalError("Timetable page has no 'Week Beginning' date box – page layout may have changed")
        form = date_input.find_parent("form")
        data = form_fields(form)
        data[date_input["name"]] = monday.strftime("%d/%m/%Y")
        btn = find_submit(form, r"refresh")
        if btn:
            data[btn[0]] = btn[1]
        else:
            target = find_postback_target(form, r"refresh")
            if target:
                data["__EVENTTARGET"] = target
        action = urljoin(self.page_url, form.get("action") or self.page_url)
        r = self._req("POST", action, data=data)
        soup = BeautifulSoup(r.text, "html.parser")
        if self._is_login_page(soup, r.url):
            raise PortalError("Session expired while paging through weeks")
        self.page, self.page_url = soup, r.url  # carry the new __VIEWSTATE forward
        return r.text


# --------------------------------------------------------------------------- parsing

TIME_RX = re.compile(r"(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})")
CODE_RX = re.compile(r"\b([A-Z]\d{4}-[A-Z0-9][A-Z0-9-]*)\b")
# "Surname, Firstname [Middle]": each name word starts upper-case, contains a lower-case
# letter and isn't followed by a digit, so room codes like "SP001-A" aren't swallowed.
_NAME = r"[A-Z][A-Za-z'’\-]*[a-z][A-Za-z'’\-]*(?![\w])"
TUTOR_RX = re.compile(rf"({_NAME}(?: {_NAME})*, {_NAME}(?: {_NAME})*)")
HEADER_DATE_RX = re.compile(r"(\d{1,2})/(\d{1,2})/(\d{2,4})")


def find_table(soup: BeautifulSoup) -> Tag | None:
    return soup.find("table", id=re.compile("tbltimetable", re.I)) or soup.select_one("table.timetable")


def parse_header_date(text: str) -> date | None:
    m = HEADER_DATE_RX.search(text)
    if not m:
        return None
    d, mo, y = (int(x) for x in m.groups())
    if y < 100:
        y += 2000
    return date(y, mo, d)


def parse_lesson_text(text: str, day: date) -> Lesson | None:
    text = re.sub(r"\s+", " ", text).strip()
    m = TIME_RX.search(text)
    if not m:
        return None
    start = f"{int(m.group(1)):02d}:{m.group(2)}"
    end = f"{int(m.group(3)):02d}:{m.group(4)}"
    rest = text[m.end():].strip()
    lesson = Lesson(date=day.isoformat(), start=start, end=end, title=rest, raw=text)

    extra = re.search(r"\b(Break:\s*\S+)\s*$", rest)
    if extra:
        lesson.extra = extra.group(1)
        rest = rest[:extra.start()].strip()

    code = CODE_RX.search(rest)
    if code:
        lesson.code = code.group(1)
        lesson.title = rest[:code.start()].strip()
        after = rest[code.end():].strip()
    else:
        after = rest

    tutors = list(TUTOR_RX.finditer(after))
    if tutors:
        t = tutors[-1]
        lesson.tutor = t.group(1)
        lesson.group = after[:t.start()].strip()
        lesson.room = after[t.end():].strip()
        if not code:
            lesson.title = lesson.group
    elif code:
        # no tutor recognised: assume last token is the room
        parts = after.rsplit(" ", 1)
        if len(parts) == 2:
            lesson.group, lesson.room = parts
        else:
            lesson.room = after
    lesson.title = lesson.title or lesson.group or "Lesson"
    return lesson


def cell_text(td: Tag) -> str:
    td = BeautifulSoup(str(td), "html.parser")  # copy so we can strip tooltips
    for tip in td.select("span.activitytooltip, .tooltip, [role=tooltip]"):
        tip.decompose()
    desc = td.select_one("div.activitydescription")
    return (desc or td).get_text(" ", strip=True)


def parse_week(html: str, monday: date) -> WeekResult:
    soup = BeautifulSoup(html, "html.parser")
    table = find_table(soup)
    if table is None:
        has_date_box = soup.find("input", attrs={"placeholder": re.compile("dd/mm/yyyy", re.I)}) is not None
        if has_date_box:
            # timetable page rendered, but no grid at all: treat as a week with no lessons
            return WeekResult(monday, True, [], "no timetable grid shown (holiday?)")
        return WeekResult(monday, False, [], "timetable table not found")

    rows = table.find_all("tr")
    header_row = next((r for r in rows if r.select("th.date")), None)
    if header_row is None:
        return WeekResult(monday, False, [], "no date headers in table")

    # column index of each date header, honouring colspan
    col_dates: dict[int, date] = {}
    c = 0
    for cell in header_row.find_all(["th", "td"], recursive=False):
        span = int(cell.get("colspan", 1) or 1)
        if "date" in (cell.get("class") or []):
            d = parse_header_date(cell.get_text(" ", strip=True))
            if d:
                col_dates[c] = d
        c += span
    if not col_dates:
        return WeekResult(monday, False, [], "could not read dates in header")
    first = min(col_dates.values())
    if first != monday:
        return WeekResult(monday, False, [], f"portal returned week of {first}, asked for {monday}")

    # walk the grid, tracking rowspans so each cell lands in the right column
    occupied: dict[tuple[int, int], bool] = {}
    lessons: dict[str, Lesson] = {}
    for r_idx, row in enumerate(rows):
        c = 0
        for cell in row.find_all(["td", "th"], recursive=False):
            while occupied.get((r_idx, c)):
                c += 1
            rs = int(cell.get("rowspan", 1) or 1)
            cs = int(cell.get("colspan", 1) or 1)
            for i in range(rs):
                for j in range(cs):
                    occupied[(r_idx + i, c + j)] = True
            classes = cell.get("class") or []
            is_activity = "activity" in classes or cell.select_one(".activity") is not None
            if is_activity and c in col_dates:
                lesson = parse_lesson_text(cell_text(cell), col_dates[c])
                if lesson:
                    lessons.setdefault(lesson.key + "|" + lesson.room, lesson)
            c += cs
    return WeekResult(monday, True, list(lessons.values()))


# --------------------------------------------------------------------------- google calendar

def short_title(lesson: Lesson, title_map: list[tuple[str, str]]) -> str:
    hay = f"{lesson.title} {lesson.group}".lower()
    for needle, name in title_map:
        if needle in hay:
            return name
    return lesson.title


def event_body(lesson: Lesson, cfg: Config) -> dict:
    desc = [lesson.title]
    if lesson.group and lesson.group != lesson.title:
        desc.append(lesson.group)
    if lesson.code:
        desc.append(f"Code: {lesson.code}")
    if lesson.tutor:
        desc.append(f"Tutor: {lesson.tutor}")
    if lesson.extra:
        desc.append(lesson.extra)
    body = {
        "summary": short_title(lesson, cfg.title_map),
        "location": lesson.room,
        "description": "\n".join(desc) + f"\n\n(Synced from the college portal by {TOOL_TAG})",
        "start": {"dateTime": f"{lesson.date}T{lesson.start}:00", "timeZone": str(cfg.tz)},
        "end": {"dateTime": f"{lesson.date}T{lesson.end}:00", "timeZone": str(cfg.tz)},
    }
    h = hashlib.sha1(json.dumps(body, sort_keys=True).encode()).hexdigest()[:16]
    body["extendedProperties"] = {"private": {"p2g": "1", "p2g_key": lesson.key, "p2g_hash": h}}
    return body


def local_start(ev: dict, tz: ZoneInfo) -> str:
    s = ev.get("start", {}).get("dateTime", "")
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(tz).strftime("%Y-%m-%dT%H:%M")
    except ValueError:
        return ""


def local_end(ev: dict, tz: ZoneInfo) -> str:
    s = ev.get("end", {}).get("dateTime", "")
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(tz).strftime("%Y-%m-%dT%H:%M")
    except ValueError:
        return ""


def plan_changes(lessons: list[Lesson], existing: list[dict], synced_weeks: list[date], cfg: Config) -> list[dict]:
    """Work out inserts/updates/deletes. Pure function so it can be tested without Google."""
    desired = {l.key: event_body(l, cfg) for l in lessons}
    managed: dict[str, dict] = {}
    unmanaged: list[dict] = []
    actions: list[dict] = []
    for ev in existing:
        props = ev.get("extendedProperties", {}).get("private", {})
        if props.get("p2g") == "1" and props.get("p2g_key"):
            if props["p2g_key"] in managed:  # duplicate left by an interrupted run
                actions.append({"op": "delete", "id": ev["id"], "summary": ev.get("summary"), "why": "duplicate"})
            else:
                managed[props["p2g_key"]] = ev
        else:
            unmanaged.append(ev)

    for key, body in desired.items():
        if key in managed:
            ev = managed.pop(key)
            if ev.get("extendedProperties", {}).get("private", {}).get("p2g_hash") != body["extendedProperties"]["private"]["p2g_hash"]:
                actions.append({"op": "update", "id": ev["id"], "body": body})
            continue
        # adopt a hand-made event at the same time and place instead of duplicating it
        s, e = body["start"]["dateTime"][:16], body["end"]["dateTime"][:16]
        match = next((u for u in unmanaged if local_start(u, cfg.tz) == s and local_end(u, cfg.tz) == e
                      and (u.get("location", "") == body["location"] or u.get("summary") == body["summary"])), None)
        if match:
            unmanaged.remove(match)
            actions.append({"op": "update", "id": match["id"], "body": body, "why": "adopt"})
        else:
            actions.append({"op": "insert", "body": body})

    synced = {w.isoformat() for w in synced_weeks}
    for key, ev in managed.items():
        d = date.fromisoformat(key.split("|")[0])
        monday = d - timedelta(days=d.weekday())
        if monday.isoformat() in synced:
            actions.append({"op": "delete", "id": ev["id"], "summary": ev.get("summary"), "why": "no longer on portal"})
    return actions


def load_service_account_json(value: str) -> dict:
    """Accepts the key as raw JSON or base64-encoded JSON (base64 avoids quoting problems in .env)."""
    import base64
    value = value.strip()
    if not value.startswith("{"):
        try:
            value = base64.b64decode(value).decode("utf-8")
        except ValueError as e:
            raise ConfigError(f"GOOGLE_SERVICE_ACCOUNT_JSON is neither JSON nor base64: {e}") from e
    try:
        info = json.loads(value)
    except json.JSONDecodeError as e:
        raise ConfigError(f"GOOGLE_SERVICE_ACCOUNT_JSON is not valid JSON: {e}") from e
    if info.get("type") != "service_account" or "private_key" not in info:
        raise ConfigError("GOOGLE_SERVICE_ACCOUNT_JSON doesn't look like a service account key")
    return info


class GoogleCalendar:
    def __init__(self, cfg: Config):
        from google.oauth2 import service_account
        from googleapiclient.discovery import build
        scopes = ["https://www.googleapis.com/auth/calendar.events"]
        if cfg.service_account_json:
            creds = service_account.Credentials.from_service_account_info(
                load_service_account_json(cfg.service_account_json), scopes=scopes)
        elif Path(cfg.service_account_file).exists():
            creds = service_account.Credentials.from_service_account_file(cfg.service_account_file, scopes=scopes)
        else:
            raise ConfigError("No Google credentials: set GOOGLE_SERVICE_ACCOUNT_JSON "
                              f"or put the key file at {cfg.service_account_file}")
        self.svc = build("calendar", "v3", credentials=creds, cache_discovery=False)
        self.cal = cfg.calendar_id

    def list(self, start: datetime, end: datetime) -> list[dict]:
        out, token = [], None
        while True:
            res = self.svc.events().list(calendarId=self.cal, timeMin=start.isoformat(), timeMax=end.isoformat(),
                                         singleEvents=True, maxResults=250, pageToken=token).execute()
            out += res.get("items", [])
            token = res.get("nextPageToken")
            if not token:
                return out

    def apply(self, a: dict) -> None:
        ev = self.svc.events()
        if a["op"] == "insert":
            ev.insert(calendarId=self.cal, body=a["body"]).execute()
        elif a["op"] == "update":
            ev.patch(calendarId=self.cal, eventId=a["id"], body=a["body"]).execute()
        elif a["op"] == "delete":
            ev.delete(calendarId=self.cal, eventId=a["id"]).execute()


# --------------------------------------------------------------------------- alerts

def ping(cfg: Config, suffix: str = "", body: str = "") -> None:
    if not cfg.healthcheck_url:
        return
    try:
        url = cfg.healthcheck_url + suffix
        if body:
            requests.post(url, data=body.encode()[-90_000:], timeout=20)
        else:
            requests.get(url, timeout=20)
    except requests.RequestException as e:
        log.warning("Healthcheck ping failed: %s", e)


def notify(cfg: Config, title: str, message: str) -> None:
    if not cfg.ntfy_url:
        return
    try:
        requests.post(cfg.ntfy_url, data=message.encode()[:3000],
                      headers={"Title": title, "Priority": "high", "Tags": "warning"}, timeout=20)
    except requests.RequestException as e:
        log.warning("ntfy notification failed: %s", e)


# --------------------------------------------------------------------------- main run

def mondays(cfg: Config) -> list[date]:
    today = datetime.now(cfg.tz).date()
    this_monday = today - timedelta(days=today.weekday())
    return [this_monday + timedelta(weeks=i) for i in range(cfg.weeks_ahead)]


def run_once(cfg: Config, dry_run: bool = False, check_login_only: bool = False) -> int:
    debug = Debug(cfg.data_dir)
    portal = Portal(cfg, debug)
    weeks = mondays(cfg)
    first_year = cfg.year_for(weeks[0])
    portal.login(first_year)
    if check_login_only:
        log.info("Login OK")
        return 0

    results: list[WeekResult] = []
    for monday in weeks:
        year = cfg.year_for(monday)
        log.info("Fetching week beginning %s (year %s/%s)…", monday.strftime("%d %b %Y"), year[:2], year[2:])
        try:
            portal.open_year(year)
            html = portal.fetch_week(monday)
            debug.save(f"week-{monday}.html", html)
            res = parse_week(html, monday)
        except YearUnavailable as e:
            # next year's timetable not published yet: nothing to show, not an error
            res = WeekResult(monday, year != first_year, [], str(e))
        except PortalUnavailable as e:
            res = WeekResult(monday, False, [], str(e), transient=True)
        except PortalError as e:
            res = WeekResult(monday, False, [], str(e))
        results.append(res)
        log.info("  %s: %d lessons%s", "ok" if res.ok else "FAILED", len(res.lessons), f" ({res.note})" if res.note else "")

    debug.save("parsed.json", [{"week": r.monday, "ok": r.ok, "note": r.note,
                                "lessons": [asdict(l) for l in r.lessons]} for r in results])
    good = [r for r in results if r.ok]
    if not good:
        if all(r.transient for r in results):
            raise PortalUnavailable("Portal unavailable – no weeks could be read")
        raise PortalError("No weeks could be read from the portal – see debug/latest")

    lessons = [l for r in good for l in r.lessons]
    today = datetime.now(cfg.tz).date()
    if not lessons and len(results) >= 4 and not cfg.in_summer_break(today):
        # Six empty weeks in term time almost certainly means the wrong academic year, a changed
        # page or a lost enrolment, not a holiday. Stop before deleting anything.
        raise PortalError(f"No lessons found in any of the next {len(results)} weeks outside the summer break – "
                          "calendar left unchanged. Check ACADEMIC_YEAR_ID/STUDENT_REF and debug/latest")
    window_start = datetime.combine(results[0].monday, datetime.min.time(), cfg.tz)
    window_end = datetime.combine(results[-1].monday + timedelta(days=7), datetime.min.time(), cfg.tz)

    if dry_run and not cfg.calendar_id:
        log.info("Dry run (no calendar configured): parsed %d lessons, see debug/latest/parsed.json", len(lessons))
        return 0

    gcal = GoogleCalendar(cfg)
    existing = gcal.list(window_start, window_end)
    actions = plan_changes(lessons, existing, [r.monday for r in good], cfg)
    debug.save("actions.json", actions)
    counts = {op: sum(1 for a in actions if a["op"] == op) for op in ("insert", "update", "delete")}
    log.info("Calendar changes: %d new, %d updated, %d removed%s", counts["insert"], counts["update"],
             counts["delete"], " (DRY RUN – nothing written)" if dry_run else "")
    for a in actions:
        b = a.get("body", {})
        log.info("  %-6s %s %s %s", a["op"], b.get("start", {}).get("dateTime", "")[:16], b.get("summary", a.get("summary", "")),
                 f"[{a['why']}]" if a.get("why") else "")
    if not dry_run:
        for a in actions:
            gcal.apply(a)

    failed = [r for r in results if not r.ok]
    if failed:
        msg = "Some weeks could not be read: " + "; ".join(f"{r.monday}: {r.note}" for r in failed)
        raise (PortalUnavailable if all(r.transient for r in failed) else PortalError)(msg)
    return 0


def setup_logging(cfg: Config) -> Path:
    logdir = cfg.data_dir / "logs"
    logdir.mkdir(parents=True, exist_ok=True)
    logfile = logdir / "sync.log"
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S")
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if os.environ.get("DEBUG") else logging.INFO)
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    fh = logging.handlers.RotatingFileHandler(logfile, maxBytes=1_000_000, backupCount=5, encoding="utf-8")
    fh.setFormatter(fmt)
    root.handlers = [sh, fh]
    for noisy in ("googleapiclient", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    return logfile


class FailureCounter:
    """Consecutive 'portal unavailable' runs, kept in DATA_DIR so it survives restarts."""

    def __init__(self, data_dir: Path):
        self.path = data_dir / "state.json"

    def get(self) -> int:
        try:
            return int(json.loads(self.path.read_text()).get("consecutive_unavailable", 0))
        except (OSError, ValueError):
            return 0

    def set(self, n: int) -> None:
        try:
            self.path.write_text(json.dumps({"consecutive_unavailable": n}))
        except OSError as e:
            log.warning("Could not save state: %s", e)


def guarded_run(cfg: Config, logfile: Path, **kw) -> str:
    """Run once and report. Returns 'ok', 'retry' (portal unavailable, not alerted yet) or 'fail'."""
    started = time.monotonic()
    mark = logfile.stat().st_size if logfile.exists() else 0
    counter = FailureCounter(cfg.data_dir)
    ping(cfg, "/start")

    def report(e: Exception) -> None:
        with open(logfile, "rb") as f:
            f.seek(mark)
            tail = f.read().decode("utf-8", "replace")
        ping(cfg, "/fail", tail + "\n" + traceback.format_exc())
        notify(cfg, "Timetable sync failed", f"{e}\n\nSee logs/sync.log and debug/latest/ in the data folder")

    try:
        run_once(cfg, **kw)
        log.info("Finished OK in %.0fs", time.monotonic() - started)
        counter.set(0)
        ping(cfg)
        return "ok"
    except PortalUnavailable as e:
        n = counter.get() + 1
        counter.set(n)
        if n < cfg.alert_after:
            log.warning("Portal unavailable (%d of %d tries before alerting): %s – calendar left as it was, "
                        "retrying in %d min", n, cfg.alert_after, e, cfg.retry_minutes)
            return "retry"
        log.error("SYNC FAILED: portal unavailable %d times in a row: %s", n, e)
        report(e)
        return "retry"
    except Exception as e:  # noqa: BLE001 – report anything else straight away
        log.error("SYNC FAILED: %s", e)
        log.debug(traceback.format_exc())
        report(e)
        return "fail"


def next_scheduled(cfg: Config, now: datetime) -> datetime:
    candidates = []
    for d in (0, 1):
        for h in cfg.run_hours:
            t = (now + timedelta(days=d)).replace(hour=h, minute=0, second=0, microsecond=0)
            if t > now:
                candidates.append(t)
    return min(candidates)


def sleep_until_next(cfg: Config, retry: bool = False) -> None:
    now = datetime.now(cfg.tz)
    nxt = next_scheduled(cfg, now)
    if retry:
        nxt = min(nxt, now + timedelta(minutes=cfg.retry_minutes))
    log.info("Next run at %s", nxt.strftime("%a %d %b %H:%M"))
    time.sleep(max(1, (nxt - now).total_seconds()))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true", help="show changes without writing to Google")
    ap.add_argument("--check-login", action="store_true", help="only test the portal login")
    ap.add_argument("--loop", action="store_true", help="keep running at RUN_HOURS")
    args = ap.parse_args()

    try:
        cfg = Config.load(need_google=not (args.check_login or args.dry_run))
    except ConfigError as e:
        print(f"Config error: {e}", file=sys.stderr)
        return 2
    logfile = setup_logging(cfg)
    log.info("%s %s – student ref ending …%s, %d weeks ahead", TOOL_TAG, VERSION, cfg.student_ref[-3:], cfg.weeks_ahead)
    dry = args.dry_run or os.environ.get("DRY_RUN", "").lower() in ("1", "true", "yes")

    if not args.loop:
        status = guarded_run(cfg, logfile, dry_run=dry, check_login_only=args.check_login)
        return {"ok": 0, "retry": 3, "fail": 1}[status]
    while True:
        status = guarded_run(cfg, logfile, dry_run=dry)
        sleep_until_next(cfg, retry=(status == "retry"))


if __name__ == "__main__":
    sys.exit(main())
