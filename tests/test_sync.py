"""
Offline tests. The fixture is a synthetic page built to match the layout of the
ProSolution 26.1 pstimetable.aspx grid (quarter-hour rows, hour cells with
rowspan, lessons as td.activity cells spanning rows, tooltip duplicates).
Names, codes and rooms are made up.

Run:  python -m pytest -q   (or: python tests/test_sync.py)
"""
import os
import sys
from datetime import date
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import sync  # noqa: E402

DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri"]


def lesson_cell(start, end, text, rows):
    body = f"{start} - {end} {text}"
    return (f'<td class="activity" rowspan="{rows}"><div class="activity cell" style="border-left: 4px solid #000">'
            f'<div class="activitydescription">{body}</div>'
            f'<span class="activitytooltip">{body}</span></div></td>')


def build_page(monday: date, lessons: dict[tuple[int, str], tuple[str, str, str]]) -> str:
    """lessons: {(day_index, 'HH:MM'): (start, end, text)}"""
    from datetime import timedelta
    head = '<tr><th></th><th></th>' + "".join(
        f'<th class="date">{DAYS[i]} {(monday + timedelta(days=i)).strftime("%d/%m/%y")}</th>' for i in range(5)) + "</tr>"
    rows, covered = [], set()
    slots = [(h, m) for h in range(9, 17) for m in (0, 15, 30, 45)]
    for idx, (h, m) in enumerate(slots):
        hhmm = f"{h:02d}:{m:02d}"
        cells = []
        if m == 0:
            cells.append(f'<td class="time hour" rowspan="4">{h}</td>')
        cells.append(f'<td class="time">{m:02d}</td>')
        for d in range(5):
            if (d, idx) in covered:
                continue
            if (d, hhmm) in lessons:
                s, e, text = lessons[(d, hhmm)]
                sh, sm = map(int, s.split(":"))
                eh, em = map(int, e.split(":"))
                span = ((eh * 60 + em) - (sh * 60 + sm) + 14) // 15
                for k in range(1, span):
                    covered.add((d, idx + k))
                cells.append(lesson_cell(s, e, text, span))
            else:
                cells.append("<td></td>")
        rows.append("<tr>" + "".join(cells) + "</tr>")
    return ('<html><body><form method="post" action="./pstimetable.aspx?studentref=X&amp;academicyearid=1">'
            '<input type="hidden" name="__VIEWSTATE" value="abc"/>'
            '<input type="text" name="ctl00$txtDate" placeholder="dd/mm/yyyy" value=""/>'
            '<input type="submit" name="ctl00$btnRefresh" value="Refresh"/>'
            f'<table id="Content_Content_Content_MainContent_timetable1_tbltimetable" class="timetable">{head}{"".join(rows)}</table>'
            '</form></body></html>')


VEH = "Level 2 Widget Making Grp 1F S1111-2627-S-P1-1F Widget Making Grp 1F Smith, Jane"
MATHS = "L2 GCSE in Mathematics (Entitlement) Grp A - Session 1 Z2001-SCEM-S-P1-OA GCSE Maths - Grp A Patel, Ravi Kumar"

MONDAY = date(2026, 12, 7)
PAGE = build_page(MONDAY, {
    (0, "09:00"): ("09:00", "10:30", VEH + " SP001-A"),
    (0, "10:45"): ("10:45", "12:15", VEH + " PA118"),
    (2, "09:00"): ("09:00", "10:30", VEH + " PA118"),
    (2, "10:45"): ("10:45", "12:15", VEH + " SP001-A"),
    (2, "13:15"): ("13:15", "14:45", VEH + " SP001-A"),
    (3, "10:45"): ("10:45", "12:15", MATHS + " AU202"),
    (3, "13:15"): ("13:15", "16:30", VEH + " SP101 Break: 1"),
    (4, "10:45"): ("10:45", "12:15", MATHS + " AU202"),
})


def cfg():
    os.environ.update(PORTAL_BASE_URL="https://x/ParentPortal", PORTAL_USERNAME="u", PORTAL_PASSWORD="p",
                      STUDENT_REF="X", ACADEMIC_YEAR_ID="1", GOOGLE_CALENDAR_ID="c", DATA_DIR="/tmp/p2g-test",
                      TITLE_MAP="mathematics=GCSE Maths;widget=Widgets")
    return sync.Config.load()


def test_parse_days_and_fields():
    res = sync.parse_week(PAGE, MONDAY)
    assert res.ok, res.note
    got = sorted((l.date, l.start, l.end, l.room) for l in res.lessons)
    assert got == [
        ("2026-12-07", "09:00", "10:30", "SP001-A"),
        ("2026-12-07", "10:45", "12:15", "PA118"),
        ("2026-12-09", "09:00", "10:30", "PA118"),
        ("2026-12-09", "10:45", "12:15", "SP001-A"),
        ("2026-12-09", "13:15", "14:45", "SP001-A"),
        ("2026-12-10", "10:45", "12:15", "AU202"),
        ("2026-12-10", "13:15", "16:30", "SP101"),
        ("2026-12-11", "10:45", "12:15", "AU202"),
    ], got
    thu = next(l for l in res.lessons if l.date == "2026-12-10" and l.start == "13:15")
    assert thu.tutor == "Smith, Jane" and thu.extra == "Break: 1" and thu.code == "S1111-2627-S-P1-1F"
    maths = next(l for l in res.lessons if l.room == "AU202")
    assert maths.tutor == "Patel, Ravi Kumar", maths.tutor
    assert maths.title.startswith("L2 GCSE in Mathematics")


def test_wrong_week_is_rejected():
    res = sync.parse_week(PAGE, date(2026, 12, 14))
    assert not res.ok and "asked for" in res.note


def test_empty_week_is_ok():
    page = build_page(date(2026, 12, 21), {})
    res = sync.parse_week(page, date(2026, 12, 21))
    assert res.ok and res.lessons == []


def test_missing_table_is_failure():
    res = sync.parse_week("<html><body>Server error</body></html>", MONDAY)
    assert not res.ok


def test_form_serialisation():
    from bs4 import BeautifulSoup
    form = BeautifulSoup(PAGE, "html.parser").find("form")
    data = sync.form_fields(form)
    assert data["__VIEWSTATE"] == "abc" and "ctl00$btnRefresh" not in data
    assert sync.find_submit(form, "refresh") == ("ctl00$btnRefresh", "Refresh")


def test_plan_insert_update_delete_adopt():
    c = cfg()
    lessons = sync.parse_week(PAGE, MONDAY).lessons
    # first run: everything is new, except a hand-made event that gets adopted
    handmade = {"id": "h1", "summary": "Widgets", "location": "SP001-A",
                "start": {"dateTime": "2026-12-07T09:00:00Z"}, "end": {"dateTime": "2026-12-07T10:30:00Z"}}
    actions = sync.plan_changes(lessons, [handmade], [MONDAY], c)
    assert sum(a["op"] == "insert" for a in actions) == 7
    assert [a for a in actions if a["op"] == "update"][0]["why"] == "adopt"
    assert all(a["body"]["summary"] in ("Widgets", "GCSE Maths") for a in actions)

    # second run against what we wrote: nothing to do
    existing = [dict(a["body"], id=f"e{i}") for i, a in enumerate(actions)]
    for e in existing:  # Google returns UTC; simulate
        pass
    assert sync.plan_changes(lessons, existing, [MONDAY], c) == []

    # room change -> update; lesson cancelled -> delete; other weeks untouched
    changed = [l for l in lessons]
    changed[0] = sync.Lesson(**{**changed[0].__dict__, "room": "ZZ999"})
    dropped = changed[:-1]
    later = dict(existing[0], id="later",
                 extendedProperties={"private": {"p2g": "1", "p2g_key": "2027-01-04|09:00|10:30|X", "p2g_hash": "x"}})
    acts = sync.plan_changes(dropped, existing + [later], [MONDAY], c)
    ops = sorted(a["op"] for a in acts)
    assert ops == ["delete", "update"], acts
    assert not any(a.get("id") == "later" for a in acts)


def test_duplicates_removed():
    c = cfg()
    lessons = sync.parse_week(PAGE, MONDAY).lessons[:1]
    body = sync.event_body(lessons[0], c)
    acts = sync.plan_changes(lessons, [dict(body, id="a"), dict(body, id="b")], [MONDAY], c)
    assert acts == [{"op": "delete", "id": "b", "summary": body["summary"], "why": "duplicate"}]


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)


class FakeResp:
    def __init__(self, url, text, status=200):
        self.url, self.text, self.status_code = url, text, status

    def raise_for_status(self):
        if self.status_code >= 400:
            raise sync.requests.HTTPError(self.status_code)


LOGIN = ('<html><body><form method="post" action="./CCCLogin.aspx?ReturnUrl=x">'
         '<input type="hidden" name="__VIEWSTATE" value="L"/>'
         '<input type="text" name="ctl00$txtUsername"/><input type="password" name="ctl00$txtPassword"/>'
         '<input type="checkbox" name="ctl00$chkRemember"/>'
         '<input type="submit" name="ctl00$btnLogin" value="Log In"/></form></body></html>')


def test_portal_login_and_week_paging(monkeypatch, tmp_path):
    c = cfg()
    c.data_dir = tmp_path
    calls = []
    state = {"authed": False}

    def fake_request(self, method, url, timeout=None, data=None, **kw):
        calls.append((method, url, dict(data or {})))
        if "CCCLogin" in url and method == "POST":
            ok = data.get("ctl00$txtUsername") == "u" and data.get("ctl00$txtPassword") == "p" and "ctl00$btnLogin" in data
            state["authed"] = ok
            return FakeResp(c.timetable_url if ok else url, PAGE if ok else LOGIN)
        if not state["authed"]:
            return FakeResp("https://x/ParentPortal/_CCC/Authentication/CCCLogin.aspx?ReturnUrl=y", LOGIN)
        if method == "POST":
            d, m, y = map(int, data["ctl00$txtDate"].split("/"))
            assert data["ctl00$btnRefresh"] == "Refresh" and data["__VIEWSTATE"] == "abc"
            return FakeResp(url, build_page(date(y, m, d), {}) if (d, m) != (7, 12) else PAGE)
        return FakeResp(url, PAGE)

    monkeypatch.setattr(sync.requests.Session, "request", fake_request)
    p = sync.Portal(c, sync.Debug(tmp_path))
    p.login()
    assert state["authed"]
    assert sync.parse_week(p.fetch_week(MONDAY), MONDAY).lessons
    assert sync.parse_week(p.fetch_week(date(2026, 12, 14)), date(2026, 12, 14)).ok
    assert calls[-1][1].startswith("https://x/ParentPortal/pages/ilp/prosolution/26_1/pstimetable.aspx")


def test_bad_password_reported(monkeypatch, tmp_path):
    c = cfg()
    c.password = "wrong"
    monkeypatch.setattr(sync.requests.Session, "request",
                        lambda self, m, url, **kw: FakeResp("https://x/ParentPortal/_CCC/Authentication/CCCLogin.aspx", LOGIN))
    try:
        sync.Portal(c, sync.Debug(tmp_path)).login()
    except sync.PortalError as e:
        assert "Login rejected" in str(e)
    else:
        raise AssertionError("expected PortalError")


def _fake_key():
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.hazmat.primitives import serialization
    pem = rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()
    return {"type": "service_account", "project_id": "p", "private_key_id": "k", "private_key": pem,
            "client_email": "bot@p.iam.gserviceaccount.com", "client_id": "1",
            "token_uri": "https://oauth2.googleapis.com/token"}


def test_service_account_from_env_raw_and_base64():
    import base64, json as _j
    from google.oauth2 import service_account
    key = _fake_key()
    raw = _j.dumps(key)
    for value in (raw, base64.b64encode(raw.encode()).decode()):
        info = sync.load_service_account_json(value)
        creds = service_account.Credentials.from_service_account_info(info)
        assert creds.service_account_email == "bot@p.iam.gserviceaccount.com"


def test_service_account_env_rejects_garbage():
    for bad in ("not base64 !!", "eyJ0eXBlIjogInVzZXIifQ=="):  # second is {"type": "user"}
        try:
            sync.load_service_account_json(bad)
        except sync.ConfigError:
            continue
        raise AssertionError(f"accepted {bad!r}")
