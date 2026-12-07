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

Safety rules:

- A week that fails to load is never used to delete anything.
- **Portal outages:** if the portal is down, times out or returns server errors, the calendar is left as it was and the
  run is retried after `RETRY_MINUTES` (60). You're only alerted once it has failed `ALERT_AFTER_FAILURES` (3) runs in a
  row, i.e. after about two hours, so the odd blip doesn't email you. Other errors (wrong password, page changed) alert straight away.
- **Academic years:** with `ACADEMIC_YEAR_ID=auto` each week is fetched under the academic year it falls in
  (August–July), so it switches to the new year by itself in September. Weeks in a year the college hasn't published yet count as empty.
- **Empty window guard:** if *every* week comes back empty outside the summer break, something is wrong (wrong year,
  changed page, enrolment ended), so it changes nothing and alerts you instead of clearing the calendar.

---

## Setup

You need: a Google account that owns the target calendar, a Docker host (e.g. a QNAP with Container Station), and the portal login.
Nothing needs building or cloning: a ready-made image is published at `ghcr.io/slorek/proportal-gcal` (Intel/AMD and ARM).

### 1. Get your portal details

Sign in to the portal, open **Lesson Timetable** and copy the address. It looks like:

```
https://portal.example-college.ac.uk/ParentPortal/pages/ilp/prosolution/26_1/pstimetable.aspx?studentref=AbCdEf123&academicyearid=2627
└──────────── PORTAL_BASE_URL ───────────────┘└────────── TIMETABLE_PATH ──────────┘            └ STUDENT_REF ┘                └ ACADEMIC_YEAR_ID
```

`ACADEMIC_YEAR_ID` can be left as `auto` – the number is just the two years (`2627` = 2026/27) and is worked out from the date.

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

### 4. Turn the Google key into one line

Environment variables can't hold a multi-line file, so encode the key as a single base64 line.
On the computer you downloaded it to:

```sh
base64 -i ~/Downloads/proportal-gcal-xxxx.json | pbcopy     # macOS – copies it to the clipboard
base64 -w0 ~/Downloads/proportal-gcal-xxxx.json              # Linux – prints it
```

Keep it on the clipboard for step 6, then delete the downloaded file.

### 5. Set up failure alerts (recommended)

**healthchecks.io** (free) catches both failed runs *and* the container silently not running:

1. Sign up → **Add Check** → Schedule: **Cron** `0 6,18 * * *` (match `RUN_HOURS`), time zone `Europe/London`, grace time **3 hours**
   (covers a slow portal and the hourly retries during a short outage).
2. Copy the ping URL (`https://hc-ping.com/…`) for `HEALTHCHECK_URL`.
3. It emails you on failure; the failure email includes that run's log.

Optional phone push: install the ntfy app, subscribe to a long random topic name and use `https://ntfy.sh/<that-topic>` as `NTFY_URL`.

### 6. Deploy in QNAP Container Station

1. In **File Station**, create a folder for the logs and debug files, e.g. `Container/proportal-gcal`
   (on the NAS that's `/share/Container/proportal-gcal`).
2. In **Container Station → Applications → Create**, name it `proportal-gcal` and paste:

   ```yaml
   services:
     proportal-gcal:
       image: ghcr.io/slorek/proportal-gcal:latest
       container_name: proportal-gcal
       restart: unless-stopped
       pull_policy: always        # recreating the app also fetches the latest version
       environment:
         PORTAL_BASE_URL: 'https://portal.example-college.ac.uk/ParentPortal'
         PORTAL_USERNAME: ''
         PORTAL_PASSWORD: ''
         STUDENT_REF: ''
         ACADEMIC_YEAR_ID: 'auto'
         GOOGLE_CALENDAR_ID: ''
         GOOGLE_SERVICE_ACCOUNT_JSON: ''
         TITLE_MAP: ''
         HEALTHCHECK_URL: ''
         NTFY_URL: ''
         WEEKS_AHEAD: '6'
         RUN_HOURS: '6,18'
         TZ: 'Europe/London'
         DRY_RUN: 'true'
       volumes:
         - /share/Container/proportal-gcal:/data
   ```

3. Fill in the values between the quotes (paste the base64 key into `GOOGLE_SERVICE_ACCOUNT_JSON`).
   `TITLE_MAP` is optional, for short event titles, e.g. `'vehicle=Light Vehicle;mathematics=GCSE Maths'`.

   > **Two quoting rules for the password (and any other value):** write a `$` as `$$`
   > (Compose treats a single `$` as a variable), and write a `'` as `''`.

4. **Create.** It starts with `DRY_RUN: 'true'`, so it signs in, reads every week and lists the calendar
   changes it *would* make, without writing anything. Check the container's **Logs** tab, and
   `debug/latest/…-parsed.json` in the folder from step 1, against the real timetable.
5. Happy? Change `DRY_RUN` to `'false'`: in **Applications**, select `proportal-gcal`, click the arrow next to
   **Edit → Recreate**, edit the YAML and click **Update**. It runs for real straight away, then at each hour in
   `RUN_HOURS`. `restart: unless-stopped` brings it back after a NAS reboot.

To change any setting later, use the same **Edit → Recreate** steps. Recreating only discards what's inside the
container; logs and debug files are in the data folder and are kept.

The settings, including the portal password and Google key, are stored in Container Station's application
config on the NAS, so keep admin access to the NAS (and Container Station) to yourself.

#### Alternative: command line (any Docker host)

```sh
mkdir -p proportal-gcal/data && cd proportal-gcal
curl -fsSLO https://raw.githubusercontent.com/slorek/proportal-gcal/main/docker-compose.yml
curl -fsSL  https://raw.githubusercontent.com/slorek/proportal-gcal/main/.env.example -o .env
chmod 600 .env && vi .env                                   # fill in, paste the key after GOOGLE_SERVICE_ACCOUNT_JSON=
docker compose pull
docker compose run --rm proportal-gcal --check-login        # can you sign in?
docker compose run --rm proportal-gcal --dry-run            # shows what it WOULD change
docker compose up -d
```

In a `.env` file values aren't quoted and `$` needs no escaping.
(Instead of the env var you can also put the key file at `data/service-account.json`.)

---

## Everyday use

| Want to… | Container Station | Command line |
|---|---|---|
| Force a sync now | restart the container | `docker restart proportal-gcal` |
| See what happened | container **Logs** tab, or `logs/sync.log` in the data folder | `docker logs --tail 100 proportal-gcal` |
| Pause | stop the application | `docker compose stop` |
| Update to the latest version | **Edit → Recreate → Update** (with `pull_policy: always` it fetches the newest image); occasionally remove old images under **Images** | `docker compose pull && docker compose up -d` |
| Change a setting | **Edit → Recreate**, change the YAML, **Update** | edit `.env`, then `docker compose up -d` |
| New academic year | nothing with `ACADEMIC_YEAR_ID: 'auto'`. In September check the calendar has filled in; if the college upgraded the portal, the timetable link's `26_1` part may have changed – update `TIMETABLE_PATH` | same |

Every push to `main` publishes `:latest`, and each build is also tagged `sha-<commit>`, so you can pin to a
known-good version by using that tag in place of `latest`.

---

## When something goes wrong

Every run overwrites `debug/latest/` in the data folder with:

| File | What it is |
|---|---|
| `*-login-page.html` / `*-login-failed.html` | the login page as received (if a login happened / failed) |
| `*-week-YYYY-MM-DD.html` | each timetable week exactly as the portal returned it |
| `*-parsed.json` | the lessons read from each week, and any per-week error |
| `*-actions.json` | the calendar inserts/updates/deletes it decided on |

Plus the full log in `logs/sync.log` (rotated, last ~5 MB). Both are in the data folder (`/share/Container/proportal-gcal` in the setup above). Set `DEBUG` to `1` for request-level logging.

| Symptom | Likely cause |
|---|---|
| `Login rejected` | password changed / account locked – try signing in on the website |
| `Portal unavailable N times in a row` | the portal has been down for a while; nothing to do unless it persists – it keeps retrying hourly |
| `No lessons found in any of the next N weeks…` | wrong `STUDENT_REF`/`ACADEMIC_YEAR_ID`, the page changed, or the student's timetable has ended. The calendar is left untouched |
| `Portal unreachable after 3 attempts` (in the log) | portal down or very slow; retried automatically. If it's just slow, raise `HTTP_TIMEOUT` (default 180 s) |
| `no 'Week Beginning' date box` / `timetable table not found` | the college upgraded the portal and the page changed – check `TIMETABLE_PATH` against your timetable link, then look at the saved HTML |
| `portal returned week of X, asked for Y` | the week picker ignored the date; look at the saved week HTML |
| Lessons on the wrong day or missing fields | compare `parsed.json` with the saved week HTML |
| `No Google credentials` / `…is not valid JSON` | `GOOGLE_SERVICE_ACCOUNT_JSON` empty or cut short when pasting – re-run the base64 command and paste again |
| Google `403` / `404` | calendar not shared with the service account email, or wrong `GOOGLE_CALENDAR_ID` |

The debug files contain the student's personal details (name, photo URL, timetable, possibly attendance).
**Don't attach them to public GitHub issues** – redact first.

---

## Configuration reference

| Variable | Default | |
|---|---|---|
| `PORTAL_BASE_URL` | – | e.g. `https://…/ParentPortal` |
| `PORTAL_USERNAME` / `PORTAL_PASSWORD` | – | portal login |
| `STUDENT_REF` | – | from the timetable link |
| `ACADEMIC_YEAR_ID` | `auto` | `auto`, or a fixed id like `2627` |
| `TIMETABLE_PATH` | `pages/ilp/prosolution/26_1/pstimetable.aspx` | |
| `GOOGLE_CALENDAR_ID` | – | |
| `GOOGLE_SERVICE_ACCOUNT_JSON` | empty | service account key, base64 or raw JSON; takes priority over the file |
| `GOOGLE_SERVICE_ACCOUNT_FILE` | `/data/service-account.json` | used if the variable above is empty |
| `WEEKS_AHEAD` | `6` | weeks synced, starting with the current one |
| `RUN_HOURS` | `6,18` | local hours to run (the container also runs once on start) |
| `TZ` | `Europe/London` | |
| `TITLE_MAP` | empty | `needle=Title;needle2=Title2` |
| `DRY_RUN` | `false` | |
| `SUMMER_BREAK` | `07-15:09-10` | `MM-DD:MM-DD` when an all-empty window is expected |
| `RETRY_MINUTES` | `60` | wait before retrying after a portal outage |
| `ALERT_AFTER_FAILURES` | `3` | outage runs in a row before alerting |
| `HEALTHCHECK_URL`, `NTFY_URL` | empty | alerts |
| `HTTP_TIMEOUT` | `180` | seconds per request |
| `DEBUG` | empty | `1` for verbose logs |

## Development

```sh
pip install -r requirements.txt pytest
python -m pytest -q
docker build -t proportal-gcal .      # local image
```

CI (`.github/workflows/ci.yml`) runs the tests on every push and, if they pass, publishes the multi-arch image to GHCR.

The tests use a synthetic copy of the timetable grid (made-up names and codes), so no portal access is needed.
If your college's page is laid out differently, a redacted copy of one week's HTML is the most useful thing to include in an issue.

## Credits

Page structure reference: [GizzyUwU/prop2ical](https://github.com/GizzyUwU/prop2ical), a Chrome-extension approach to the same page.

## Licence

MIT
