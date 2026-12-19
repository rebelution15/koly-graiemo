"""Fetch outage schedules and update data.json.

Igor: Zakarpattyaoblenergo, subqueue 1-1 (published as a PNG table, read pixel by pixel).
Max:  Prykarpattyaoblenergo, queue 5-2 (official JSON API).
Each day is a 48-char string, one char per half hour: 1 = outage, 0 = power on.
"""
import io
import json
import re
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from PIL import Image

TZ = ZoneInfo("Europe/Kyiv")
DATA = Path(__file__).with_name("data.json")
UA = {"User-Agent": "koly-graiemo/1.0 (+github pages schedule viewer)"}


def get(url, timeout=30):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def lines(n, is_line):
    out, start = [], -1
    for i in range(n + 1):
        on = i < n and is_line(i)
        if on and start < 0:
            start = i
        if not on and start >= 0:
            out.append((start + i - 1) // 2)
            start = -1
    return out


def parse_gpv(png_bytes):
    """Return 12 strings (subqueues 1-1 .. 6-2) of 48 chars."""
    img = Image.open(io.BytesIO(png_bytes)).convert("RGB")
    w, h = img.size
    px = img.load()

    def dark(x, y):
        r, g, b = px[x, y]
        return r < 90 and g < 90 and b < 90

    def white(x, y):
        r, g, b = px[x, y]
        return r > 215 and g > 215 and b > 215

    vl = lines(w, lambda x: sum(dark(x, y) for y in range(h)) > h * 0.6)
    best, best_score = -1, float("inf")
    for s in range(len(vl) - 24):
        mean = (vl[s + 24] - vl[s]) / 24
        if mean < 20:
            continue
        score = sum((vl[s + k + 1] - vl[s + k] - mean) ** 2 for k in range(24))
        if score < best_score:
            best, best_score = s, score
    if best < 0:
        raise ValueError("hour columns not found")
    left, right = vl[best], vl[best + 24]

    hl = lines(h, lambda y: sum(dark(x, y) for x in range(left, right + 1)) > (right - left) * 0.6)
    gaps = [hl[k + 1] - hl[k] for k in range(len(hl) - 1)]
    tall = max(range(len(gaps)), key=lambda k: gaps[k])
    rows = [(hl[k], hl[k + 1]) for k in range(tall + 1, len(hl) - 1)
            if 15 <= gaps[k] < gaps[tall] * 0.8]
    if len(rows) != 12:
        raise ValueError(f"expected 12 rows, found {len(rows)}")

    res = []
    for top, bottom in rows:
        y = (top + bottom) // 2
        s = ""
        for i in range(48):
            x = int(left + (i + 0.5) * (right - left) / 48)
            pts = [(x + dx, y + dy) for dx in range(-3, 4) for dy in range(-4, 5)]
            colored = sum(1 for p in pts if not white(*p) and not dark(*p))
            s += "1" if colored * 2 > len(pts) else "0"
        res.append(s)
    return res


def mark(days, dt, s, e):
    """Mark half-hour slots s..e-1 of date dt as outage (OR with what is there)."""
    a = list(days.get(dt, "0" * 48))
    for i in range(max(s, 0), min(e, 48)):
        a[i] = "1"
    days[dt] = "".join(a)


def add_range(days, d, r, spill):
    """Add 'HH:MM-HH:MM' on date d. A range past midnight (23:00-01:00) puts its tail into spill for d+1."""
    m = re.match(r"(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})", r)
    if not m:
        return
    s = int(m[1]) * 2 + round(int(m[2]) / 30)
    e = int(m[3]) * 2 + round(int(m[4]) / 30)
    days.setdefault(d.isoformat(), "0" * 48)
    if e > s:
        mark(days, d.isoformat(), s, e)
    else:  # ends at 24:00 / 00:00 or crosses midnight
        mark(days, d.isoformat(), s, 48)
        if e > 0:
            mark(spill, (d + timedelta(days=1)).isoformat(), 0, e)


def fetch_igor(today):
    api = "https://api-outage-zakarpat-energy.inneti.net"
    days = {}
    for key, off in (("pw_gpv_image_today", 0), ("pw_gpv_image_tomorrow", 1)):
        j = json.loads(get(f"{api}/api/options?option_key={key}"))
        members = j.get("hydra:member") or []
        value = members[0].get("value") if members else ""
        if not value:
            continue
        rows = parse_gpv(get(api + value))
        days[(today + timedelta(days=off)).isoformat()] = rows[0]  # row 0 = 1-1
    return days, set(days)


def fetch_max():
    j = json.loads(get("https://be-svitlo.oe.if.ua/schedule-by-queue?queue=5.2"))
    days, spill = {}, {}
    for day in j:
        d = datetime.strptime(day["eventDate"], "%d.%m.%Y").date()
        days.setdefault(d.isoformat(), "0" * 48)
        items = (day.get("queues") or {}).get("5.2") or []
        for x in items:
            if x.get("status") != 0:
                add_range(days, d, f"{x['from']}-{x['to']}", spill)
    published = set(days)
    # the after-midnight tail lands on the next day even if it is not published yet
    for dt, v in spill.items():
        days.setdefault(dt, "0" * 48)
        mark(days, dt, 0, v.rfind('1') + 1)
    return days, published


def main():
    now = datetime.now(TZ)
    today = now.date()
    try:
        old = json.loads(DATA.read_text(encoding="utf-8"))
    except Exception:
        old = {}
    people = old.get("people", {})
    keep_from = (today - timedelta(days=1)).isoformat()
    for pid, queue, fn in (("igor", "1-1", lambda: fetch_igor(today)), ("max", "5-2", fetch_max)):
        p = people.get(pid, {})
        days = {k: v for k, v in (p.get("days") or {}).items() if k >= keep_from}
        try:
            fresh, published = fn()
            days.update(fresh)
            # no schedule published for today/tomorrow = power all day; remember which were assumed
            missing = []
            for off in (0, 1):
                d = (today + timedelta(days=off)).isoformat()
                if d not in published:
                    missing.append(d)
                days[d] = fresh.get(d, "0" * 48)
            p["missing"] = missing
            p.update(queue=queue, days=days, error=None, fetchedAt=now.isoformat(timespec="seconds"))
        except Exception as e:  # keep old data, report the error
            p.update(queue=queue, days=days, error=f"{type(e).__name__}: {e}"[:300])
        people[pid] = p
        print(pid, p.get("error") or "ok", sorted(days))
    DATA.write_text(json.dumps({"people": people}, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
