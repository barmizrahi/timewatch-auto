#!/usr/bin/env python3
"""
Daily automatic hours report for TimeWatch (c.timewatch.co.il).

Logs in with your company number, employee number and password, opens this
month's attendance page, and fills every day up to today that TimeWatch marks
as "missing entry/exit" (חסרה כניסה/יציאה).

Days with an absence already reported (vacation, sick day, etc.) are not
flagged as missing by TimeWatch, so they are left untouched. Future days are
never filled.

Settings come from environment variables (GitHub Secrets / Variables):
  TW_COMPANY     company number            (required, secret)
  TW_EMPLOYEE    employee number           (required, secret)
  TW_PASSWORD    password                  (required, secret)
  START_TIME     entry time, e.g. 09:00    (default 09:00)
  END_TIME       exit time, e.g. 18:00     (optional; kept for env compatibility)
  DEFAULT_HOURS  fallback day length if expected hours can't be read (default 9:00)
  DRY_RUN        "true" = only show what would be reported, change nothing
"""

import os
import random
import re
import sys
import time
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup

BASE = "https://c.timewatch.co.il"
LOGIN_URL = f"{BASE}/user/validate_user.php"
UPDATE_URL = f"{BASE}/punch/editwh3.php"
MISSING_TEXT = "חסרה כניסה/יציאה"
LIMITED_PUNCH = "limited punch"
TZ = ZoneInfo("Asia/Jerusalem")

WORKDAY_TYPES = ("יום עבודה", "חמישי")
HEB_DAYS = ["שני", "שלישי", "רביעי", "חמישי", "שישי", "שבת", "ראשון"]


class TWError(Exception):
    pass


def env(name, default=None, required=False):
    val = os.environ.get(name, "").strip()
    if not val:
        if required:
            raise TWError(f"Missing setting: {name}")
        return default
    return val


def parse_hhmm(text, name):
    m = re.fullmatch(r"(\d{1,2}):?(\d{2})", text.strip())
    if not m:
        raise TWError(f"{name} must look like 09:00 (got '{text}')")
    h, mi = int(m.group(1)), int(m.group(2))
    if h > 23 or mi > 59:
        raise TWError(f"{name} is not a valid time: '{text}'")
    return h, mi


def generate_random_times():
    # שעת התחלה: בין 09:00 ל-10:00
    start_minutes = random.randint(9 * 60, 10 * 60)

    # שעת סיום: לפחות 9 שעות אחרי ההתחלה,
    # ולא יאוחר מ-19:00
    min_end = max(18 * 60, start_minutes + 9 * 60)
    max_end = 19 * 60

    end_minutes = random.randint(min_end, max_end)

    start = datetime.strptime(
        f"{start_minutes // 60:02d}:{start_minutes % 60:02d}",
        "%H:%M",
    )

    end = datetime.strptime(
        f"{end_minutes // 60:02d}:{end_minutes % 60:02d}",
        "%H:%M",
    )

    return start.strftime("%H:%M"), end.strftime("%H:%M")


def save_debug(name, html):
    os.makedirs("debug", exist_ok=True)
    with open(os.path.join("debug", name), "w", encoding="utf-8") as f:
        f.write(html)


class TimeWatch:
    def __init__(self, company, employee, password):
        self.company = company
        self.employee = employee
        self.password = password
        self.s = requests.Session()
        self.s.headers.update({
            "User-Agent": (
                "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
                "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
            ),
            "Accept-Language": "he-IL,he;q=0.9,en;q=0.8",
        })
        self.punch_path = None
        self.employee_internal = None
        self.csrf = None

    def login(self):
        r = self.s.post(
            LOGIN_URL,
            data={"comp": self.company, "name": self.employee, "pw": self.password},
            timeout=30,
        )
        r.raise_for_status()
        m = re.search(r'(/punch/editwh\.php\?[^"\']+)', r.text)
        if not m:
            save_debug("login.html", r.text)
            raise TWError("Login failed - check company number, employee number and password.")
        self.punch_path = m.group(1).replace("&amp;", "&")
        ee = re.search(r"[?&]ee=(\d+)", self.punch_path)
        if not ee:
            save_debug("login.html", r.text)
            raise TWError("Logged in, but couldn't find the internal employee id.")
        self.employee_internal = ee.group(1)
        print("Logged in.")

    def month_page(self):
        r = self.s.get(BASE + self.punch_path, timeout=30)
        r.raise_for_status()
        html = r.content.decode("utf-8", errors="replace")
        m = re.search(r'var csrf_token\s*=\s*"([^"]*)"', html)
        if not m:
            save_debug("month.html", html)
            raise TWError("Couldn't read the attendance page (no csrf token).")
        self.csrf = m.group(1)
        return html

    def prev_month_missing(self, today):
        """Read-only: workdays (Sun-Thu) of last month still marked missing."""
        first = today.replace(day=1)
        last = first - timedelta(days=1)
        path = re.sub(r"([?&]m=)\d+", rf"\g<1>{last.month}", self.punch_path)
        path = re.sub(r"([?&]y=)\d+", rf"\g<1>{last.year}", path)
        if "m=" not in path:
            path += f"&m={last.month}&y={last.year}"
        r = self.s.get(BASE + path, timeout=30)
        r.raise_for_status()
        html = r.content.decode("utf-8", errors="replace")
        days = self.missing_days(html, last, None)
        return [
            (d, t) for d, t in days
            if d.month == last.month and d.weekday() not in (4, 5) and t in WORKDAY_TYPES
        ]

    @staticmethod
    def missing_days(html, today, default_hours):
        """Return [(date, day_type)] for days up to today flagged as missing."""
        soup = BeautifulSoup(html, "html.parser")
        rows = soup.find_all("tr", class_="update-data") or soup.find_all("tr")
        jobs = []
        for row in rows:
            text = row.get_text(" ", strip=True)
            if MISSING_TEXT not in text:
                continue
            dm = re.search(r"(\d{2})-(\d{2})-(\d{4})", text)
            if not dm:
                continue
            d = date(int(dm.group(3)), int(dm.group(2)), int(dm.group(1)))
            if d > today:
                continue
            cells = [c.get_text(" ", strip=True) for c in row.find_all("td")]
            day_type = cells[2] if len(cells) > 2 else ""
            jobs.append((d, day_type))
        seen, out = set(), []
        for d, n in jobs:
            if d not in seen:
                seen.add(d)
                out.append((d, n))
        return sorted(out)

    def edit_form(self, ds):
        """Read-only: load the edit form for a date (YYYY-MM-DD) and return its
        fields exactly as a browser would submit them, plus the selected task text."""
        url = (
            f"{BASE}/punch/editwh2.php?ie={self.company}&e={self.employee_internal}"
            f"&d={ds}&jd={ds}&tl={self.employee_internal}"
        )
        r = self.s.get(url, headers={"Referer": BASE + self.punch_path}, timeout=30)
        r.raise_for_status()
        soup = BeautifulSoup(r.content.decode("utf-8", errors="replace"), "html.parser")
        data, task0_text = {}, ""
        for inp in soup.find_all("input"):
            name, typ = inp.get("name"), (inp.get("type") or "text").lower()
            if not name or typ in ("submit", "button", "image", "reset"):
                continue
            if typ in ("checkbox", "radio") and not inp.has_attr("checked"):
                continue
            data[name] = inp.get("value", "")
        for sel in soup.find_all("select"):
            opts = sel.find_all("option")
            chosen = next((o for o in opts if o.has_attr("selected")), opts[0] if opts else None)
            data[sel.get("name")] = chosen.get("value", "") if chosen else ""
            if sel.get("name") == "task0" and chosen:
                task0_text = chosen.get_text(strip=True)
        if "ehh0" not in data or "c" not in data:
            save_debug(f"form-{ds}.html", r.text)
            raise TWError(f"Couldn't read the edit form for {ds}.")
        return data, task0_text

    @staticmethod
    def existing_problem(data):
        """Return a reason if the day already has anything filled in, else None."""
        times = [
            data.get(f"{k}{i}", "").strip()
            for i in range(5)
            for k in ("ehh", "emm", "xhh", "xmm")
        ]
        if any(times):
            return "already has entry/exit times (manual report?)"
        if data.get("excuse", "0").strip() not in ("", "0"):
            return "has an absence reason (vacation/sick/etc.)"
        if data.get("atype", "0").strip() not in ("", "0"):
            return "has an absence type set"
        if data.get("remark", "").strip():
            return "already has a remark"
        return None

    def inspect_form(self, ds):
        """Read-only. Print only what's needed: times, project code and location."""
        data, _ = self.edit_form(ds)
        remark = data.get("remark", "")
        remark = remark if len(remark) <= 12 else "<long text>"
        print(
            f"  {ds}: {data.get('ehh0')}:{data.get('emm0')}-{data.get('xhh0')}:{data.get('xmm0')}"
            f"  project code={data.get('task0')}  remark='{remark}'"
        )

    def learn_from_past(self, d, weeks=4):
        """Find the same weekday in recent weeks that was reported normally and
        return (project_code, remark, prev_date) from it, or None."""
        for k in range(1, weeks + 1):
            prev = (d - timedelta(days=7 * k)).isoformat()
            try:
                data, _ = self.edit_form(prev)
            except TWError:
                print(f"  (couldn't read {prev}, trying an earlier week)")
                continue
            if data.get("ehh0", "").strip() and data.get("excuse", "0").strip() in ("", "0"):
                return data.get("task0", "0"), data.get("remark", ""), prev
        return None

    def submit(self, d, start, end, project, location, dry=False):
        ds = d.strftime("%Y-%m-%d")
        data = {
            "e": self.employee_internal,
            "tl": self.employee_internal,
            "c": self.company,
            "d": ds,
            "csrf_token": self.csrf,
            "nextdate": "",
        }
        for i in range(5):
            data.update({
                f"emm{i}": "", f"ehh{i}": "", f"xmm{i}": "", f"xhh{i}": "",
                f"task{i}": "0", f"taskdescr{i}": "", f"what{i}": "1",
            })
        data.update({
            "ehh0": f"{start[0]:02d}", "emm0": f"{start[1]:02d}",
            "xhh0": f"{end[0]:02d}", "xmm0": f"{end[1]:02d}",
            "task0": project, "excuse": "0", "teken": "", "remark": location,
        })
        if dry:
            return True
        headers = {
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            "Origin": BASE,
            "Referer": BASE + self.punch_path,
        }
        r = self.s.post(UPDATE_URL, data=data, headers=headers, timeout=30)
        r.raise_for_status()
        txt = r.content.decode("utf-8", errors="replace")
        brief = re.sub(r"\s+", " ", BeautifulSoup(txt, "html.parser").get_text(" ", strip=True))[:300]
        print(f"    server reply (HTTP {r.status_code}, {len(txt)} chars): {brief or '<empty>'}")
        if txt.strip() == LIMITED_PUNCH:
            return False
        time.sleep(1)
        back, _ = self.edit_form(ds)
        saved = (
            back.get("ehh0", "").lstrip("0") or "0",
            back.get("emm0", "").zfill(2),
            back.get("xhh0", "").lstrip("0") or "0",
            back.get("xmm0", "").zfill(2),
        )
        want = (str(start[0]), f"{start[1]:02d}", str(end[0]), f"{end[1]:02d}")
        if saved != want:
            print(f"    read-back mismatch: saved={saved} wanted={want}")
            return False
        return True


def push(title, message, priority=3, tag="white_check_mark"):
    """Send a push notification to the phone via ntfy (if NTFY_TOPIC is set)."""
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    if not topic:
        return
    try:
        requests.post(
            "https://ntfy.sh/",
            json={
                "topic": topic,
                "title": title,
                "message": message,
                "priority": priority,
                "tags": [tag],
                "click": (
                    f"{os.environ.get('GITHUB_SERVER_URL', 'https://github.com')}/"
                    f"{os.environ.get('GITHUB_REPOSITORY', '')}/actions"
                ),
            },
            timeout=15,
        ).raise_for_status()
        print("Phone notification sent.")
    except requests.RequestException as e:
        print(f"Phone notification failed: {e}")


def heb_line(d, start, end, location):
    return (
        f"{d:%d.%m} ({HEB_DAYS[d.weekday()]}) "
        f"{start[0]:02d}:{start[1]:02d}–{end[0]:02d}:{end[1]:02d}"
        + (f", {location}" if location else "")
    )


def notify(alerts):
    """Print alerts and add them to the GitHub run summary."""
    print("ATTENTION - please check these days in TimeWatch:")
    for a in alerts:
        print(f"  ! {a}")
    push("TimeWatch – צריך לבדוק", "\n".join(alerts), priority=4, tag="warning")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write("### ⚠️ Please check these days in TimeWatch\n\n")
            f.writelines(f"- {a}\n" for a in alerts)


def main():
    company = env("TW_COMPANY", required=True)
    employee = env("TW_EMPLOYEE", required=True)
    password = env("TW_PASSWORD", required=True)
    parse_hhmm(env("START_TIME", "09:00"), "START_TIME")
    parse_hhmm(env("DEFAULT_HOURS", "9:00"), "DEFAULT_HOURS")

    project_fixed = env("PROJECT_CODE")
    home_days_raw = env("HOME_DAYS")
    home_days = (
        {x.strip().lower()[:3] for x in home_days_raw.split(",")}
        if home_days_raw else None
    )
    max_age = int(env("MAX_AGE_DAYS", "1"))
    home_text = env("HOME_TEXT", "בית")
    office_text = env("OFFICE_TEXT", "לקוח")
    dry = env("DRY_RUN", "false").lower() in ("1", "true", "yes")

    now = datetime.now(TZ)
    today = now.date()
    print(f"Today (Israel): {today}  |  dry run: {dry}")

    cutoff = today
    if env("SCHEDULED", "false").lower() == "true":
        win = env("RUN_WINDOW", "19:00-20:00")
        w0, w1 = (parse_hhmm(x, "RUN_WINDOW") for x in win.split("-"))
        w_start = now.replace(hour=w0[0], minute=w0[1], second=0, microsecond=0)
        w_end = now.replace(hour=w1[0], minute=w1[1], second=0, microsecond=0)
        max_wait = timedelta(hours=float(env("MAX_WAIT_HOURS", "5.5")))
        if now < w_end:
            target = w_start + timedelta(
                seconds=random.randint(0, int((w_end - w_start).total_seconds()) - 60)
            )
            target = max(target, now)
            if target - now > max_wait:
                cutoff = today - timedelta(days=1)
                print(f"Too early for the {win} window ({now:%H:%M}) - catch-up only (days before today).")
            else:
                tw0 = TimeWatch(company, employee, password)
                tw0.login()
                if not any(d == today for d, _ in tw0.missing_days(tw0.month_page(), today, None)):
                    print("Today is already filled - nothing to wait for.")
                    cutoff = today - timedelta(days=1)
                else:
                    print(f"Waiting until {target:%H:%M} before reporting...")
                    time.sleep(max(0, (target - datetime.now(TZ)).total_seconds()))
        else:
            print(f"Late trigger ({now:%H:%M}) - reporting now.")

    tw = TimeWatch(company, employee, password)
    tw.login()

    if env("TEST_PUSH", "false").lower() == "true":
        push("בדיקת התראה 🔔", "אם אתה רואה את זה – ההתראות לאייפון עובדות.", tag="bell")
        return 0

    if env("TEST_ALERT", "false").lower() == "true":
        notify(["Test alert - this is only a test, nothing was changed in TimeWatch."])
        raise TWError("Test alert (intentional failure so GitHub sends an email).")

    if dry:
        soup = BeautifulSoup(tw.month_page(), "html.parser")
        rows = soup.find_all("tr", class_="update-data")
        print("Attendance page: " + re.sub(r"(ee|e|ie|tl)=\d+", r"\1=***", tw.punch_path))
        print(f"Attendance rows found: {len(rows)}")
        for row in rows:
            text = row.get_text(" ", strip=True)
            dm = re.search(r"\d{2}-\d{2}-\d{4}", text)
            if dm:
                status = "MISSING" if MISSING_TEXT in text else "ok"
                print(f"  {dm.group(0)}  {status}")
        dates = (env("INSPECT_DATES") or "").split()
        if dates:
            print("Past reports (read-only):")
        for ds in dates:
            tw.inspect_form(ds)

    alerts, handled, submitted = [], set(), set()
    done_lines = []
    for attempt in range(4):
        html = tw.month_page()
        jobs = [
            (d, t) for d, t in tw.missing_days(html, cutoff, None)
            if d.isoformat() not in handled
        ]
        if not jobs:
            break
        if attempt == 3:
            save_debug("month.html", html)
            raise TWError("Some days are still missing after 3 tries - please check in the app.")
        print(f"Days to fill: {len(jobs)}" if attempt == 0 else f"Retrying {len(jobs)} day(s)")
        for d, day_type in jobs:
            ds = d.isoformat()
            if ds in submitted:
                alerts.append(f"{ds} ({d:%a}): sent, but TimeWatch still shows it as missing")
                handled.add(ds)
                continue

            age = (today - d).days
            if age > max_age:
                alerts.append(f"{ds} ({d:%a}): missing for {age} days (skipped)")
                handled.add(ds)
                continue

            form_data, _ = tw.edit_form(ds)
            problem = tw.existing_problem(form_data)
            if problem:
                alerts.append(f"{ds} ({d:%a}): {problem}")
                handled.add(ds)
                continue

            learned = tw.learn_from_past(d)
            project = project_fixed or (learned[0] if learned else "0")
            if home_days is not None:
                location = home_text if d.strftime("%a").lower()[:3] in home_days else office_text
            else:
                location = learned[1] if learned else ""

            start_str, end_str = generate_random_times()
            start = parse_hhmm(start_str, "START_TIME")
            end = parse_hhmm(end_str, "END_TIME")

            print(f"  {ds} ({day_type}): {start[0]:02d}:{start[1]:02d}-{end[0]:02d}:{end[1]:02d} task={project} remark='{location}'")
            ok = tw.submit(d, start, end, project, location, dry=dry)
            if ok:
                submitted.add(ds)
                done_lines.append(heb_line(d, start, end, location))
            else:
                alerts.append(f"{ds} ({d:%a}): limited punch or read-back mismatch")
                handled.add(ds)

    if done_lines and not dry:
        push("TimeWatch – דווחו שעות", "\n".join(done_lines))

    if alerts:
        notify(alerts)
        return 1
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except TWError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(1)
