# proportal-gcal

Keeps a Google Calendar in sync with a student's lesson timetable from a
college **ProSolution Parent Portal / ProPortal** (the `pstimetable.aspx`
"Lesson Timetable" page used by many UK FE colleges).

Timetables there change week to week, so this doesn't create repeating events.
Twice a day it signs in, reads the next few weeks one by one and makes the
calendar match: new lessons are added, changed ones (room, time, tutor) are
updated, and cancelled lessons or holiday weeks are removed. Share the calendar
with the student and parents and everyone sees the same, current timetable.

- Runs as a small Docker container (tested target: QNAP Container Station; works on any Docker host)
- Writes straight to Google Calendar (changes show up in minutes, unlike iCal subscriptions which Google refreshes every 12–24 h)
- Alerts you when a run fails **or** stops running, via [healthchecks.io](https://healthchecks.io) and/or [ntfy](https://ntfy.sh)
- Saves every page it fetched on the last run, so problems are easy to diagnose
- Only touches events it created (or hand-made events at exactly the same time and place, which it takes over instead of duplicating)

> Not affiliated with Advanced (makers of ProSolution) or any college. It signs in
> with your own portal login and reads the same page you see in a browser.

---

## How it works

1. `GET` the timetable link → redirected to the login page → fills in username/password like a browser.
2. For each week, posts the page's own **Week Beginning** box + **Refresh** button (ASP.NET postback).
3. Reads the grid (`table#…tbltimetable`), working out each lesson's day from its column.
4. Compares with events already in the calendar in that date range and applies the differences.

Weeks that fail to load are never used to delete anything; the run is reported as failed and retried next time.

---

## Setup

You need: a Google account that owns the target calendar, a Docker host (e.g. QNAP with Container Station), and the portal login.

### 1. Get your portal details

Sign in to the portal, open **Lesson Timetable** and copy the address. It looks like:

```
https://portal.example-college.ac.uk/ParentPortal/pages/ilp/prosolution/26_1/pstimetable.aspx?studentref=AbCdEf123&academicyearid=2627
└──────────── PORTAL_BASE_URL ───────────────┘└────────── TIMETABLE_PATH ──────────┘            └ STUDENT_REF ┘                └ ACADEMIC_YEAR_ID
```

### 2. Create the calendar

In Google Calendar: **Other calendars → + → Create new calendar** (e.g. "Sam – College").
Then **Settings and sharing** for it:

- **Share with specific people** → add the student (and anyone else) with *See all event details*.
- **Integrate calendar → Calendar ID** → copy it (ends `@group.calendar.google.com`).

### 3. Create a Google service account (the robot that edits the calendar)

A service account doesn't expire or need re-authorising, which suits a box that runs unattended.

1. Go to <https://console.cloud.google.com/> → project picker → **New project** (e.g. `proportal-gcal`).
2. **APIs & Services → Library** → search **Google Calendar API** → **Enable**.
3. **IAM & Admin → Service Accounts → Create service account** → name `proportal-gcal` → **Done** (no roles needed).
4. Open it → **Keys → Add key → Create new key → JSON**. A `.json` file downloads – treat it like a password.
5. Copy the service account's email (`proportal-gcal@<project>.iam.gserviceaccount.com`).
6. Back in Google Calendar → your calendar → **Share with specific people → Add people** → paste that email → permission **Make changes to events**.

**Google Workspace accounts** (your own domain rather than @gmail.com), two common blockers:

- *"Service account key creation is disabled"* in step 4: newer Workspace organisations enforce the policy
  `iam.disableServiceAccountKeyCreation`. Either create the project under **No organization**, or as an org admin go to
  **IAM & Admin → Organization Policies → Disable service account key creation → Manage policy → Override → Not enforced**
  for this project.
- Can't share with the service account in step 6: in the Admin console go to **Apps → Google Workspace → Calendar →
  Sharing settings → External sharing options for secondary calendars** and allow outside users to change calendars
  (or at least to "see all event details and manage" – the wording varies).

### 4. Put the files on the NAS

QNAP via SSH (Control Panel → Network & File Services → Telnet/SSH must be on):

```sh
cd /share/Container            # or any share you like
git clone https://github.com/slorek/proportal-gcal.git
cd proportal-gcal
mkdir -p data
cp .env.example .env
```

(No git on the NAS? Download the repo ZIP from GitHub and copy the folder over with File Station.)

Put the Google key into `.env` as a single base64 line. On the computer you downloaded it to:

```sh
base64 -i ~/Downloads/proportal-gcal-xxxx.json | pbcopy     # macOS – copies it to the clipboard
base64 -w0 ~/Downloads/proportal-gcal-xxxx.json              # Linux – prints it
```

and paste it after `GOOGLE_SERVICE_ACCOUNT_JSON=` in `.env`. Then delete the downloaded file.

(Or, instead, copy the file to `data/service-account.json` and leave `GOOGLE_SERVICE_ACCOUNT_JSON` empty.)

Then edit `.env`:

```sh
vi .env
```

Fill in `PORTAL_*`, `STUDENT_REF`, `ACADEMIC_YEAR_ID`, `GOOGLE_CALENDAR_ID`. Optionally set `TITLE_MAP` to get short
titles, e.g. `TITLE_MAP=vehicle=Light Vehicle;mathematics=GCSE Maths`.

Lock the secrets down: `chmod 600 .env` (and `data/service-account.json` if you used the file).

### 5. Set up failure alerts (recommended)

**healthchecks.io** (free) catches both failed runs *and* the container silently not running:

1. Sign up → **Add Check** → Schedule: **Cron** `0 6,18 * * *` (match `RUN_HOURS`), time zone `Europe/London`, grace time **2 hours**
   (the portal can be very slow).
2. Copy the ping URL (`https://hc-ping.com/…`) into `HEALTHCHECK_URL`.
3. It emails you on failure; the failure email includes that run's log.

Optional phone push: install the ntfy app, subscribe to a long random topic name and set `NTFY_URL=https://ntfy.sh/<that-topic>`.

### 6. Test, then start

From the project folder on the NAS:

```sh
docker compose run --rm proportal-gcal --check-login   # can you sign in?
docker compose run --rm proportal-gcal --dry-run       # reads all weeks, shows what it WOULD change
```

The first run takes a minute longer while it installs its Python packages into `data/.pylib`.
Check the dry-run output (or `data/debug/latest/parsed.json`) looks like the timetable, then start it for real:

```sh
docker compose up -d
docker logs -f proportal-gcal     # Ctrl+C to stop watching
```

It runs immediately and then at each hour in `RUN_HOURS`. `restart: unless-stopped` brings it back after a NAS reboot.

*Prefer the Container Station UI?* **Applications → Create**, paste `docker-compose.yml`, and change `./` and `./data`
in `volumes` and `.env` in `env_file` to absolute paths (e.g. `/share/Container/proportal-gcal`).

---

## Everyday use

| Want to… | Do |
|---|---|
| Force a sync now | `docker restart proportal-gcal` |
| See what happened | `docker logs --tail 100 proportal-gcal` or `data/logs/sync.log` |
| Pause | `docker compose stop` |
| Update | `git pull && docker restart proportal-gcal` |
| New academic year | change `ACADEMIC_YEAR_ID` (e.g. `2627` → `2728`) and check the timetable link still matches `TIMETABLE_PATH` |

---

## When something goes wrong

Every run overwrites `data/debug/latest/` with:

| File | What it is |
|---|---|
| `*-login-page.html` / `*-login-failed.html` | the login page as received (if a login happened / failed) |
| `*-week-YYYY-MM-DD.html` | each timetable week exactly as the portal returned it |
| `*-parsed.json` | the lessons read from each week, and any per-week error |
| `*-actions.json` | the calendar inserts/updates/deletes it decided on |

Plus the full log in `data/logs/sync.log` (rotated, last ~5 MB). Set `DEBUG=1` in `.env` for request-level logging.

| Symptom | Likely cause |
|---|---|
| `Login rejected` | password changed / account locked – try signing in on the website |
| `Portal unreachable after 3 attempts` | portal down or very slow; raise `HTTP_TIMEOUT` (default 180 s) |
| `no 'Week Beginning' date box` / `timetable table not found` | the college upgraded the portal and the page changed – check `TIMETABLE_PATH` against your timetable link, then look at the saved HTML |
| `portal returned week of X, asked for Y` | the week picker ignored the date; look at the saved week HTML |
| Lessons on the wrong day or missing fields | compare `parsed.json` with the saved week HTML |
| `No Google credentials` / `…is not valid JSON` | `GOOGLE_SERVICE_ACCOUNT_JSON` empty or mangled (re-run the base64 command), or `data/service-account.json` missing |
| Google `403` / `404` | calendar not shared with the service account email, or wrong `GOOGLE_CALENDAR_ID` |

The debug files contain the student's personal details (name, photo URL, timetable, possibly attendance).
**Don't attach them to public GitHub issues** – redact first.

---

## Configuration reference

| Variable | Default | |
|---|---|---|
| `PORTAL_BASE_URL` | – | e.g. `https://…/ParentPortal` |
| `PORTAL_USERNAME` / `PORTAL_PASSWORD` | – | portal login |
| `STUDENT_REF`, `ACADEMIC_YEAR_ID` | – | from the timetable link |
| `TIMETABLE_PATH` | `pages/ilp/prosolution/26_1/pstimetable.aspx` | |
| `GOOGLE_CALENDAR_ID` | – | |
| `GOOGLE_SERVICE_ACCOUNT_JSON` | empty | service account key, base64 or raw JSON; takes priority over the file |
| `GOOGLE_SERVICE_ACCOUNT_FILE` | `/data/service-account.json` | used if the variable above is empty |
| `WEEKS_AHEAD` | `6` | weeks synced, starting with the current one |
| `RUN_HOURS` | `6,18` | local hours for `--loop` |
| `TZ` | `Europe/London` | |
| `TITLE_MAP` | empty | `needle=Title;needle2=Title2` |
| `DRY_RUN` | `false` | |
| `HEALTHCHECK_URL`, `NTFY_URL` | empty | alerts |
| `HTTP_TIMEOUT` | `180` | seconds per request |
| `DEBUG` | empty | `1` for verbose logs |

## Development

```sh
pip install -r requirements.txt pytest
python -m pytest -q
```

The tests use a synthetic copy of the timetable grid (made-up names and codes), so no portal access is needed.
If your college's page is laid out differently, a redacted copy of one week's HTML is the most useful thing to include in an issue.

## Credits

Page structure reference: [GizzyUwU/prop2ical](https://github.com/GizzyUwU/prop2ical), a Chrome-extension approach to the same page.

## Licence

MIT
