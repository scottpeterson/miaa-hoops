#!/usr/bin/env python3
"""Pull everything the dashboard needs into data/season.json.

Sources, all public and unauthenticated:
  School schedule pages   <school>/sports/<sport>/schedule        (games, results, links, live stats)
  School roster pages     <school>/sports/<sport>/roster          (which season is posted)
  School stats pages      <school>/sports/<sport>/stats           (category leaders)
  D3hoops.com             d3hoops.com/top25/<men|women>/          (Top 25 poll)
  D3 Datacast             published Google Sheet CSV              (men's NPI, efficiency)
  The D3 Stat Lab         thed3statlab.com/data/*.json            (women's NPI, preseason rank)

Olivet runs PrestoSports instead of Sidearm, so it has its own parsers.
"""
import csv
from collections import Counter
import html
import io
import json
import math
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

BASE = Path(__file__).resolve().parent
DATA = BASE / "data"
SCHOOLS = json.loads((BASE / "schools.json").read_text())
SEASON = "2026-27"
SEASON_START_YEAR = 2026
FIRST_GAME_DAY = "2026-11-06"  # NCAA Division III opening day. A game before it is an exhibition.
LAST_GAME_DAY = "2027-02-21"  # Last regular-season day. Later rows are placeholders for MIAA Tournament games.
DEPARTURES = json.loads((BASE / "departures.json").read_text()) if (BASE / "departures.json").exists() else {}
GONE_YEARS = {"Senior", "Graduate", "Redshirt Senior", "Fifth Year"}
SPORTS = {"mbb": "Men's Basketball", "wbb": "Women's Basketball"}
SIDEARM_SPORT = {"mbb": "mbball", "wbb": "wbball"}
EASTERN = ZoneInfo("America/Detroit")
CENTRAL = ZoneInfo("America/Chicago")
ZONES = {"ET": EASTERN, "EST": EASTERN, "EDT": EASTERN, "EASTERN": EASTERN,
         "CT": CENTRAL, "CST": CENTRAL, "CDT": CENTRAL, "CENTRAL": CENTRAL,
         "MT": ZoneInfo("America/Denver"), "MST": ZoneInfo("America/Denver"), "MDT": ZoneInfo("America/Denver"), "MOUNTAIN": ZoneInfo("America/Denver"),
         "PT": ZoneInfo("America/Los_Angeles"), "PST": ZoneInfo("America/Los_Angeles"), "PDT": ZoneInfo("America/Los_Angeles"), "PACIFIC": ZoneInfo("America/Los_Angeles")}
UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128 Safari/537.36 (MIAA dashboard)",
      "Accept": "text/html,application/json,text/csv;q=0.9,*/*;q=0.8", "Accept-Language": "en-US,en;q=0.9"}
TAG = re.compile(r"<[^>]+>")
WARNINGS = []  # Parser fallbacks to review. They go into season.json["errors"]. The page footer shows them.
D3DATACAST_CSV = "https://docs.google.com/spreadsheets/d/e/2PACX-1vR1ycFpv6ciu3cCFcVptinzHtlVFaM4hmZpV0KZSmMCMlb9h39m3n4bByXz3i_SKuE0Me7tXmmhZHYT/pub?gid={gid}&single=true&output=csv"
D3DATACAST = {
    "mbb": {"npi_gid": "1357390615", "eff_gid": "201951160", "npi_url": "https://d3datacast.com/npi/mbb/", "eff_url": "https://d3datacast.com/efficiency-ratings/",
            "lines_gid": "788973009", "lines_url": "https://d3datacast.com/efficiency-ratings/score-predictions/"},
}
STATLAB = "https://thed3statlab.com"
# Presto's CloudFront answers 405 to every GitHub runner and answers the Mac (Olivet's schedule, roster, and
# statistics pages, 2026-11-13). So the Mac reads those pages before each run it starts (`fetch_data.py
# --presto`, from tools/dispatch_update.sh). It pushes the parsed results here for the runner to use.
PRESTO_CACHE = DATA / "presto_cache.json"
PRESTO_CACHE_MAX_AGE = timedelta(hours=3)  # older than this, the Mac's copy counts as carried forward
PRESTO_HOSTS = re.compile(r"olivetcomets\.com|prestosports\.com", re.I)
PRESTO_PACE = 10  # seconds between Presto requests: about six a minute from one address trip the WAF challenge
WAF_CHALLENGE = re.compile(r"awswaf|challenge\.js|gokuProps", re.I)
_presto_last = 0.0
MEMBERS ={sport: {s["slug"] for s in SCHOOLS if sport in s["sports"]} for sport in SPORTS}
MEMBER_NAMES = {s["slug"]: {s["name"].lower(), s["full_name"].lower(), s["name"].lower().replace("saint", "st.")} for s in SCHOOLS}


def now():
    return datetime.now(CENTRAL)


def pace(url):
    """Wait to send a Presto request until PRESTO_PACE seconds pass after the last one."""
    global _presto_last
    if PRESTO_HOSTS.search(url):
        wait = _presto_last + PRESTO_PACE - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        _presto_last = time.monotonic()


def waf_challenged(resp, body):
    """True when the Amazon Web Services (AWS) web application firewall answered with its JavaScript challenge instead of the page.
    Presto's CloudFront does this after about six requests a minute from one address. The signs are status 202,
    an x-amzn-waf-action header, or a short page that loads the challenge script.
    """
    return resp.status == 202 or bool(resp.headers.get("x-amzn-waf-action")) or (len(body) < 5000 and bool(WAF_CHALLENGE.search(body.decode("utf-8", "replace"))))


def get(url, as_json=False, timeout=40):
    """GET a URL with a browser-like user agent. Raises on HTTP and network errors, and on a WAF challenge page."""
    req = urllib.request.Request(url, headers=UA)
    for attempt in (1, 2):
        try:
            pace(url)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read()
                if waf_challenged(resp, body):
                    raise urllib.error.URLError(f"WAF challenge page from {urllib.parse.urlsplit(url).netloc}")
            break
        except (TimeoutError, urllib.error.URLError) as exc:
            if attempt == 2 or not isinstance(getattr(exc, "reason", exc), TimeoutError) and "timed out" not in str(exc):
                raise
    return json.loads(body) if as_json else body.decode("utf-8", "replace")


def text(fragment):
    return re.sub(r"\s+", " ", html.unescape(TAG.sub(" ", fragment or ""))).strip()


def absolute(url, base):
    return urllib.parse.urljoin(base, html.unescape(url.strip())) if url else None


def season_date(month, day, hour=12, minute=0, zone=EASTERN):
    """A calendar date in the 2026-27 season: August to December fall in 2026, January to July in 2027."""
    year = SEASON_START_YEAR if month >= 8 else SEASON_START_YEAR + 1
    return datetime(year, month, day, hour, minute, tzinfo=zone)


MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}


RELATIVE_DAYS = {"today": 0, "tomorrow": 1, "yesterday": -1}


def parse_month_day(label):
    """'Nov 13', 'Saturday, November 14' -> (month, day). Presto labels the current day's game 'Today' and the
    days beside it 'Tomorrow' and 'Yesterday' (Olivet at Wheaton (Ill.), 2026-11-13), read against the Eastern date."""
    word = (label or "").strip().lower()
    if word in RELATIVE_DAYS:
        day = datetime.now(EASTERN).date() + timedelta(days=RELATIVE_DAYS[word])
        return day.month, day.day
    m = re.search(r"([A-Za-z]{3})[a-z]*\.?\s+(\d{1,2})", label or "")
    if not m or m.group(1).lower() not in MONTHS:
        return None
    return MONTHS[m.group(1).lower()], int(m.group(2))


def parse_time(label):
    """'7 PM (CT)', '7:30 PM EST', '6:00 PM Central', '12 PM', 'TBA' -> (hour, minute, zone) or None when the time is TBA."""
    m = re.search(r"(\d{1,2})(?::(\d{2}))?\s*([AP])\.?M\.?(?:\s*\(?([A-Za-z]{2,8})\)?)?", label or "", re.I)
    if not m:
        return None
    hour = int(m.group(1)) % 12 + (12 if m.group(3).upper() == "P" else 0)
    zone = ZONES.get((m.group(4) or "ET").upper(), EASTERN)
    return hour, int(m.group(2) or 0), zone


def text_schedule_times(cfg):
    """Tipoff times from the school's plain-text schedule feed (schedule_txt.ashx), keyed by (month, day, opponent lowercased).

    The feed is a fixed-width table: 'Nov 7 (Sat)    5:00 PM    Home   Franklin College    Holland, MI ...'. It is the
    fallback when the schedule page's markup hides a time. Returns {} when the school has no feed or the feed fails."""
    url = cfg.get("schedule_txt")
    if not url:
        return {}
    try:
        body = get(url)
    except (urllib.error.URLError, TimeoutError, ValueError):
        return {}
    times = {}
    for line in body.splitlines():
        m = re.match(r"\s*([A-Za-z]{3})\.?\s+(\d{1,2})\s+\([A-Za-z]{3}\)\s{2,}(.+?)\s{2,}(Home|Away|Neutral)\s{2,}(.+?)(?:\s{2,}|$)", line)
        if not m or m.group(1).lower() not in MONTHS:
            continue
        month_day = (MONTHS[m.group(1).lower()], int(m.group(2)))
        parts = parse_time(m.group(3))
        if parts:
            times[month_day + (strip_poll_marks(m.group(5)).lower(),)] = parts
    return times


def time_from_text_feed(times, month_day, opponent):
    """The text feed's time for a game: by date and opponent, else by date when the feed lists one game that day."""
    if not times or month_day is None:
        return None
    exact = times.get(month_day + ((opponent or "").lower(),))
    if exact:
        return exact
    same_day = [v for k, v in times.items() if k[:2] == month_day]
    return same_day[0] if len(same_day) == 1 else None


def member_slug(opponent_name):
    name = (opponent_name or "").lower()
    name = re.sub(r"\s+", " ", name)
    for slug, names in MEMBER_NAMES.items():
        if any(n and (name == n or name.startswith(n + " ") or n in name) for n in names):
            return slug
    return None


def short_name(name):
    """'University of Wisconsin-Eau Claire' -> 'UW-Eau Claire', 'Edgewood College' -> 'Edgewood'."""
    n = html.unescape(name or "").strip()
    n = re.sub(r"^The\s+", "", n)
    n = re.sub(r"^University of Wisconsin[-\s]", "UW-", n)
    n = re.sub(r"^University of (.+)$", r"\1", n)
    n = re.sub(r"\s+(University|College)(\s+of\s+[A-Z][a-z]+)?$", "", n)
    n = re.sub(r"\s+\(.*?\)$", "", n) if len(n) > 22 else n
    return n or name


def strip_poll_marks(name):
    """Drop the poll ranks some schools print before an opponent: "#14/21 Baldwin Wallace", "RV/RV Calvin",
    "#RV/RV Ohio Wesleyan", "(RV) DePauw or (#20/RV) Illinois Wesleyan"."""
    return re.sub(r"(^|\bor )\(?#?(?:\d+|RV)(?:/#?(?:\d+|RV))*\)?\s+", r"\1", name or "").strip()


def game_record(school, sport, index, month_day, time_parts, home, neutral, opponent, opp_logo, location, links, result_text, note=""):
    if month_day is None:
        return None
    opponent = strip_poll_marks(opponent)
    # A tournament host lists the games it does not play ("La Roche vs Oshkosh" on Trine's 2026-11-13 schedule).
    # Two names in the opponent cell mean the row is not this school's game.
    if re.search(r"\S\s+vs\.?\s+\S", opponent, re.I):
        return None
    month, day = month_day
    if time_parts:
        hour, minute, zone = time_parts
        when = season_date(month, day, hour, minute, zone)
        tbd = False
    else:
        when = season_date(month, day, 12, 0, EASTERN)
        tbd = True
    result = pf = pa = None
    state = "pre"
    status = ""
    m = re.search(r"\b([WLT])\b\s*,?\s*(\d{1,3})\s*-\s*(\d{1,3})", result_text or "")
    if m:
        result, first, second = m.group(1), int(m.group(2)), int(m.group(3))
        # Schedule pages disagree on score order. Sidearm prints this school's score first ("L, 51-64").
        # Olivet's Presto page prints the winner's score first ("L, 64-51"). That order turned Olivet's
        # 0-4 women's start into a +101 margin on 2026-11-24. The result letter decides the order.
        hi, lo = max(first, second), min(first, second)
        pf, pa = (hi, lo) if result == "W" else (lo, hi) if result == "L" else (first, second)
        state = "post"
        if re.search(r"\bOT\b|\(\d*OT\)", result_text):
            status = "Final (OT)"
    elif re.search(r"postponed|canceled|cancelled", result_text or "", re.I):
        status = re.search(r"postponed|canceled|cancelled", result_text, re.I).group(0).capitalize()
    opp_slug = member_slug(opponent)
    local_day = when.astimezone(EASTERN).strftime("%Y-%m-%d")
    if local_day > LAST_GAME_DAY:
        return None
    exhibition = local_day < FIRST_GAME_DAY or bool(re.search(r"exhibition|scrimmage", f"{note} {opponent}", re.I))
    return {
        "id": f"{school['slug']}-{sport}-{index}",
        "exhibition": exhibition,
        "date": when.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
        "time_tbd": tbd,
        "home": home,
        "neutral": neutral,
        "opponent": {"name": opponent, "short": short_name(opponent), "logo": opp_logo, "slug": opp_slug},
        "conference": bool(opp_slug) and opp_slug in MEMBERS[sport] and school["slug"] in MEMBERS[sport] and when.month in (12, 1, 2),
        "location": location,
        "note": note,
        "state": state,
        "result": result,
        "pf": pf,
        "pa": pa,
        "status": status,
        "links": links,
        "live_feed": None,
    }


# ---------------------------------------------------------------- Sidearm schedule

def game_blocks(page, start_pattern):
    """Slices of the page, one per game, from each game's opening tag to the next game's (the last one ends at the page footer)."""
    starts = [m.start() for m in re.finditer(start_pattern, page)]
    blocks = []
    for i, a in enumerate(starts):
        b = starts[i + 1] if i + 1 < len(starts) else len(page)
        chunk = page[a:b]
        if i + 1 == len(starts):
            cut = re.search(r"<footer|</section>|<div[^>]*class=\"[^\"]*(?:footer|page-content-body)", chunk)
            if cut:
                chunk = chunk[:cut.start()]
        blocks.append(chunk)
    return blocks


def link_key(label, keys):
    """The link type for a schedule link label, or None. Schools add a note in parentheses to a label: "Watch ($)",
    "Watch (S)", "Watch (Paid)", "FloSports ($)", "Live Stats (opens in new window)". The label matches with or
    without that note. Hope's "FloSports ($)" matched nothing until 2026-12-11, so its away games had no Watch link."""
    return keys.get(label) or keys.get(re.sub(r"\s*\([^)]*\)\s*$", "", label))


def sidearm_schedule(school, sport, cfg):
    page = get(cfg["schedule_url"])
    base = cfg["schedule_url"]
    blocks = game_blocks(page, r'<li[^>]*class="sidearm-schedule-game[\s"]')
    games = []
    text_times = None
    from_text_feed = 0
    for i, b in enumerate(blocks):
        cls = re.search(r'class="([^"]*)"', b).group(1)
        home = "sidearm-schedule-home-game" in cls
        neutral = "sidearm-schedule-neutral-game" in cls
        gid = re.search(r'data-game-id="(\d+)"', b)
        # The date cell has the date and the time in separate HTML elements. The markup varies by school: Hope
        # puts a stray closing tag and a "/" separator between them. Read the time from the whole cell, not from
        # a fixed element position.
        date_m = re.search(r'sidearm-schedule-game-opponent-date[^>]*>(.*?)</div>', b, re.S)
        date_text = text(date_m.group(1)) if date_m else ""
        month_day = parse_month_day(date_text)
        time_m = re.search(r'sidearm-schedule-game-time[^>]*>(.*?)</span>', b, re.S)
        time_parts = parse_time(text(time_m.group(1))) if time_m else None
        if time_parts is None:
            time_parts = parse_time(re.sub(r"^.*?\(\w{3}\)", "", date_text))
        opp_m = re.search(r'sidearm-schedule-game-opponent-name[^>]*>(.*?)</div>', b, re.S)
        opponent = text(opp_m.group(1)) if opp_m else ""
        if time_parts is None:
            if text_times is None:
                text_times = text_schedule_times(cfg)
            time_parts = time_from_text_feed(text_times, month_day, strip_poll_marks(opponent))
            if time_parts:
                from_text_feed += 1
        logo_m = re.search(r'sidearm-schedule-game-opponent-logo.*?<img[^>]*(?:data-src|src)="([^"]+)"', b, re.S)
        opp_logo = absolute(logo_m.group(1), base) if logo_m else None
        loc_m = re.search(r'sidearm-schedule-game-location[^>]*>(.*?)</div>', b, re.S)
        location = ", ".join(text(s) for s in re.findall(r"<span[^>]*>(.*?)</span>", loc_m.group(1), re.S) if text(s)) if loc_m else ""
        # Anchor on the class boundary. Hope's date cell has a "sidearm-schedule-game-result-final" element that
        # would otherwise match first and hide the score.
        result_m = re.search(r'sidearm-schedule-game-result[\s"][^>]*>(.*?)</div>', b, re.S)
        result_text = text(result_m.group(1)) if result_m else ""
        links = {}
        for href, label in re.findall(r'<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>', b, re.S):
            label_t = text(label).lower()
            key = link_key(label_t, {"watch": "video", "video": "video", "flosports": "video", "live stats": "live_stats",
                                     "tickets": "tickets", "box score": "boxscore", "recap": "recap"})
            if key and key not in links:
                links[key] = absolute(href, base)
        tourney = re.search(r'sidearm-schedule-game-tournament[^>]*>(.*?)</div>', b, re.S)
        note = text(tourney.group(1)) if tourney else ""
        g = game_record(school, sport, gid.group(1) if gid else i, month_day, time_parts, home, neutral, opponent, opp_logo, location, links, result_text, note)
        if g and opponent:
            games.append(g)
    if not games:
        raise ValueError("no games parsed")
    if from_text_feed:
        WARNINGS.append(f"{school['name']} {sport} schedule: {from_text_feed} of {len(games)} tipoff times came from the text feed, not the page")
    return sorted(games, key=lambda g: g["date"])


# ---------------------------------------------------------------- PrestoSports schedule (Olivet)

SHORT_LINK = re.compile(r"^https?://[^/]+/links/[A-Za-z0-9]+/?$")
SHORT_LINK_DAYS = 3
_short_targets = {}  # short link -> where it redirected, so a link read once costs no second request


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def short_target(url):
    """Where a Presto short link (olivetcomets.com/links/yvtjn5) redirects: its Location header, made absolute.
    None when the link answers a page itself or refuses the read. The target is often another school's Sidearm
    live stats page, which live_feed() can turn into a feed (Olivet at Wheaton (Ill.), 2026-11-13)."""
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        pace(url)
        with opener.open(urllib.request.Request(url, headers=UA), timeout=30):
            return None
    except urllib.error.HTTPError as exc:
        if 300 <= exc.code < 400 and exc.headers.get("Location"):
            return absolute(exc.headers["Location"], url)
        return None
    except (urllib.error.URLError, TimeoutError):
        return None


def presto_schedule(school, sport, cfg):
    page = get(cfg["schedule_url"])
    base = cfg["schedule_url"]
    blocks = game_blocks(page, r'<div class="card w-100 event-row\b')
    games = []
    for i, b in enumerate(blocks):
        eid = re.search(r'data-event-id="([^"]+)"', b)
        if not eid:
            continue  # the "next event" card at the top of the page repeats the first game without an id
        opp_m = re.search(r'<span class="team-name">(.*?)</span>', b, re.S)
        opponent = text(opp_m.group(1)) if opp_m else ""
        badge = re.search(r'event-location-badge[^>]*>(.*?)</span>', b, re.S)
        badge_t = text(badge.group(1)).lower() if badge else ""
        home = badge_t.startswith("vs")
        neutral = "neutral" in badge_t or "neutral" in re.search(r'class="card w-100 event-row\b([^"]*)"', b).group(1)
        logo_m = re.search(r'<img src="([^"]+)"[^>]*alt="[^"]*team logo"', b)
        opp_logo = absolute(logo_m.group(1), base) if logo_m else None
        date_m = re.search(r'class="date[^"]*"[^>]*>.*?<span>\s*(.*?)\s*</span>', b, re.S)
        month_day = parse_month_day(text(date_m.group(1)) if date_m else "")
        status_m = re.search(r'class="status[^"]*"[^>]*>.*?<span>\s*(.*?)\s*</span>', b, re.S)
        status_t = text(status_m.group(1)) if status_m else ""
        time_parts = parse_time(status_t)
        result_m = re.search(r'event-result[^>]*>(.*?)</div>', b, re.S)
        result_text = text(result_m.group(1)) if result_m else ""
        loc_m = re.search(r'event-location[^>]*>(.*?)</(?:div|span)>', b, re.S)
        location = text(loc_m.group(1)) if loc_m and "badge" not in loc_m.group(0)[:40] else ""
        links = {}
        for href, label in re.findall(r'<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>', b, re.S):
            label_t = text(label).lower()
            key = link_key(label_t, {"statview": "live_stats", "live stats": "live_stats", "watch": "video", "video": "video",
                                     "flosports": "video", "tickets": "tickets", "box score": "boxscore", "recap": "recap"})
            if key and key not in links:
                links[key] = absolute(href, base)
        g = game_record(school, sport, eid.group(1), month_day, time_parts, home, neutral, opponent, opp_logo, location, links, result_text)
        if g and opponent:
            games.append(g)
    if not games:
        raise ValueError("no games parsed")
    # Each short link costs a paced Presto request. So only games in the next few days resolve their short
    # links, and a target read before (cached under the short link) is reused.
    soon = (datetime.now(timezone.utc) + timedelta(days=SHORT_LINK_DAYS)).isoformat()
    for g in games:
        live = g["links"].get("live_stats")
        if live and SHORT_LINK.match(live) and g["state"] != "post" and g["date"] <= soon:
            target = _short_targets.get(live) or short_target(live)
            if target:
                _short_targets[live] = target
                g["links"]["live_stats"], g["links"]["live_stats_short"] = target, live
    return sorted(games, key=lambda g: g["date"])


def presto_ical_finals(cfg):
    """Finals from the school's Presto iCal feed (schedule?print=ical), keyed by Presto event id. Each value is
    (our score, their score, OT text, box score URL or None).

    From 2026-12-07 to 2026-12-20 the Mac read Olivet's men's schedule page without an error, but the page it got
    had no result after 2026-12-05. Chrome showed the 2026-12-12 Loras and 2026-12-19 Buffalo State results. The
    iCal feed had them, and it answered while the schedule page answered with the WAF challenge. The feed lists
    Olivet's score first in every game ("Olivet at Wis.-Whitewater (62-69)", "Loras (Iowa) vs. Olivet (69-54)"), so
    no result letter is needed. Returns {} when the school has no iCal URL or the read fails."""
    url = cfg.get("ical_url")
    if not url:
        return {}
    try:
        body = get(url)
    except (urllib.error.URLError, TimeoutError, ValueError):
        return {}
    body = re.sub(r"\r?\n[ \t]", "", body)  # RFC 5545 folds long lines; a folded line starts with a space
    finals = {}
    for event in re.findall(r"BEGIN:VEVENT(.*?)END:VEVENT", body, re.S):
        fields = dict(re.findall(r"^([A-Z-]+)(?:;[^:\n]*)?:(.*)$", event, re.M))
        uid = (fields.get("UID") or "").split("@")[0]
        desc = (fields.get("DESCRIPTION") or "").replace("\\,", ",")
        m = re.search(r",\s*Final(?:\s*\(([^)]*OT[^)]*)\))?\s*,\s*(\d{1,3})-(\d{1,3})\s*$", desc)
        if not uid or not m:
            continue
        box = fields.get("URL", "").strip()
        box = absolute(box, url) if "/boxscores/" in box else None
        finals[uid] = (int(m.group(2)), int(m.group(3)), m.group(1) or "", box)
    return finals


def apply_ical_finals(games, finals):
    """Writes iCal finals into games the schedule page still shows as not played. A Presto game's id ends with its
    event id. Returns the number of games changed."""
    changed = 0
    for g in games:
        final = finals.get(g["id"].rsplit("-", 1)[-1])
        if not final or g["state"] == "post":
            continue
        pf, pa, ot, box = final
        g.update({"state": "post", "pf": pf, "pa": pa, "result": "W" if pf > pa else "L" if pf < pa else "T",
                  "status": "Final (OT)" if ot else "", "live_feed": None})
        if box:
            g["links"]["boxscore"] = box
        changed += 1
    return changed


# ---------------------------------------------------------------- live feeds

_feed_cache = {}


def live_feed(url):
    """The machine-readable feed behind a live stats link, or None when there is none."""
    if not url:
        return None
    if url in _feed_cache:
        return _feed_cache[url]
    feed = None
    try:
        m = re.match(r"https?://(?:www\.)?sidearmstats\.com/([^/]+)/([^/?#]+)", url)
        p = re.match(r"https?://(?:www\.)?prestolivestats\.com/([^/]+)/([^/?#]+)", url)
        s = re.match(r"(https?://[^/]+)/sidearmstats/([^/?#]+)", url)
        if m:
            feed = {"type": "sidearm", "url": f"https://sidearmstats.com/{m.group(1)}/{m.group(2)}/game.json"}
        elif p:
            feed = {"type": "presto", "url": f"https://data.prestolivestats.com/xml/{p.group(1)}/events/{p.group(2)}.xml"}
        elif s:
            page = get(url)
            # The stat crew publishes under the folder name, which can differ from the client name
            # (Case Western: client "casewestern", folder "case").
            client = (re.search(r'livestats_foldername\s*=\s*"([^"]+)"', page)
                      or re.search(r'client_shortname\s*=\s*"([^"]+)"', page))
            if client:
                feed = {"type": "sidearm", "url": f"https://sidearmstats.com/{client.group(1)}/{s.group(2)}/game.json"}
    except (urllib.error.URLError, TimeoutError, ValueError):
        feed = None
    _feed_cache[url] = feed
    return feed


# ---------------------------------------------------------------- Sidearm hub
HUB = "https://aggregation-service.sidearmsports.com/services/games.ashx"
HUB_SPORT = {"mbb": "mbball", "wbb": "wbball"}
GENERIC_WORDS = {"university", "college", "the", "of", "at", "vs", "and", "st", "saint", "u"}


def name_words(name):
    """The distinctive words of a team name: "St. Francis (PA)" -> {"francis", "pa"}.

    An apostrophe joins its word: "Saint John's (Minn.)" -> {"johns", "minn"}. D3 Datacast writes "St. Johns", and
    while the apostrophe split the word into "john" and "s", Olivet at Saint John's got no line (2026-12-20).
    """
    name = re.sub(r"['’]", "", (name or "").lower())
    return {w for w in re.sub(r"[^a-z0-9 ]+", " ", name.replace("&", " and ")).split() if w not in GENERIC_WORDS}


def hub_games():
    """Every game a Sidearm school lists, yesterday through tomorrow, from the feed behind sidearmstats.com/hub. The
    feed answers only for about that window. The list omits canceled games (status C).
    hub_host_listings() also takes the host's tipoff and gym from listings with no live stats link. So the query
    omits livestats=1. For 2026-12-11 to 12-13 the feed listed 1,419 basketball games, and 1,027 of them had a live
    stats link.
    """
    start = (now().astimezone(timezone.utc) - timedelta(days=1)).replace(hour=5, minute=0, second=0, microsecond=0)
    stamp = lambda d: d.isoformat().replace("+00:00", "Z")
    query = urllib.parse.urlencode({"start_date": stamp(start), "end_date": stamp(start + timedelta(days=3))})
    return [g for g in get(f"{HUB}?{query}", as_json=True).get("data") or [] if g.get("status") != "C"]


def hub_host_listings(teams, sport, hub):
    """Corrects road games at non-members from the host's own hub listing. Two schedule pages can disagree on a tipoff
    time. On 2026-12-11, Hope's page listed its game at Whitman at 3:30 PM Pacific. Whitman's page and FloSports
    said 4:00. The host's listing wins, as on tonightind3wbb.com.

    If the member's row has no video link, the listing gives one. If the location names no gym, the listing gives
    it (Sherwood Athletic Center). The fetcher reads members' own pages directly, so this function corrects only
    games at non-member hosts.

    A listing is the host's when its school is the home team. A listing matches a game when all four are true:
    - The listing's sport matches the game's.
    - Its tipoff is within 6 hours of the member's.
    - The away side names the member.
    - The home side shares a word with the opponent. Returns the number of tipoff times changed.
    """
    by_slug = {s["slug"]: s for s in SCHOOLS}
    changed = 0
    for slug, team in teams.items():
        us = name_words(by_slug[slug]["name"])
        for g in team["games"]:
            if g["state"] == "post" or g["home"] or g["neutral"] or g["opponent"].get("slug") in MEMBERS[sport]:
                continue
            them = name_words(g["opponent"]["name"])
            ours = datetime.fromisoformat(g["date"].replace("Z", "+00:00"))
            for h in hub:
                info, home, away = h.get("date_info") or {}, h.get("home_team") or {}, h.get("away_team") or {}
                if (h.get("sport") or {}).get("shortname") != HUB_SPORT[sport] or h.get("school_id") != home.get("school_global_id"):
                    continue
                if not us <= name_words(away.get("name")) or not them & name_words(home.get("name")) or not info.get("datetime_utc"):
                    continue
                theirs = datetime.fromisoformat(info["datetime_utc"].replace("Z", "+00:00"))
                if abs(theirs - ours) > timedelta(hours=6):
                    continue
                if not info.get("tbd") and theirs != ours:
                    g["date"], g["time_tbd"] = info["datetime_utc"], False
                    changed += 1
                video = (h.get("media") or {}).get("video")
                if video:
                    g["links"].setdefault("video", video)
                place = h.get("location") or {}
                if not g["location"]:
                    g["location"] = (place.get("location") or "").strip()
                facility = (place.get("facility") or "").strip()
                if facility and facility.lower() not in g["location"].lower():
                    g["location"] = f'{g["location"]}, {facility}' if g["location"] else facility
                break
    return changed


def hub_feeds(teams, sport, hub):
    """Live stats links from the hub for games whose schedule row has none. This happens when a tournament host runs
    the stats crew and the member's page links nothing (Albion vs St. Francis (PA) at Heidelberg, 2026-11-13).

    A listing matches a game when the sport and tipoff agree (the local date for a TBA game) and one side names the
    member. The other side's name must also share a word with the opponent. Returns the number of games that got a
    feed.
    """
    by_slug = {s["slug"]: s for s in SCHOOLS}
    found = 0
    for slug, team in teams.items():
        us = name_words(by_slug[slug]["name"])
        for g in team["games"]:
            if g["state"] == "post" or g["live_feed"]:
                continue
            them = name_words(g["opponent"]["name"])
            local_day = datetime.fromisoformat(g["date"].replace("Z", "+00:00")).astimezone(EASTERN).strftime("%Y-%m-%d")
            for h in hub:
                info, link = h.get("date_info") or {}, (h.get("media") or {}).get("livestats")
                if (h.get("sport") or {}).get("shortname") != HUB_SPORT[sport] or not link:
                    continue
                if (info.get("date") or "")[:10] != local_day if g["time_tbd"] else info.get("datetime_utc") != g["date"]:
                    continue
                sides = [name_words((h.get(k) or {}).get("name")) for k in ("home_team", "away_team")]
                if not any(us <= side for side in sides) or not them & ((sides[0] | sides[1]) - us):
                    continue
                feed = live_feed(link)
                if feed:
                    g["links"].setdefault("live_stats", link)
                    g["live_feed"] = feed
                    found += 1
                    break
    return found


# ---------------------------------------------------------------- NCAA.com scoreboard
# Some games have no Sidearm or Presto feed. Olivet vs Saint John's (Minn.) in Naples, Fla., on 2026-12-20 was run by
# the host high school's crew, and Saint John's linked its live stats to ncaa.com/game/6669241. The NCAA.com
# scoreboard answers browsers only from https://www.ncaa.com, so the page cannot read it. Each update run reads it
# here and writes the score into the game record.
NCAA_GRAPHQL = "https://sdataprod.ncaa.com/"
NCAA_SCOREBOARD = "https://www.ncaa.com/scoreboard/{sport_url}/d3"
NCAA_SPORT = {"mbb": ("MBB", "basketball-men"), "wbb": ("WBB", "basketball-women")}
NCAA_CONTESTS_HASH = "4bcb5e6432fa9da365c0c19af01b1f9015cc7eb5c21e7af2dba308784a166df7"  # GetContests_web, 2026-12-20
_ncaa_hash = None


def ncaa_contests_hash(sport):
    """The persisted-query hash of GetContests_web. NCAA.com prints the current one in its scoreboard page. The
    constant is the fallback when the page cannot be read."""
    global _ncaa_hash
    if _ncaa_hash is None:
        try:
            page = html.unescape(get(NCAA_SCOREBOARD.format(sport_url=NCAA_SPORT[sport][1])))
            m = re.search(r'"GetContests_web"\s*:\s*"([0-9a-f]{64})"', page)
            _ncaa_hash = m.group(1) if m else NCAA_CONTESTS_HASH
        except (urllib.error.URLError, TimeoutError):
            _ncaa_hash = NCAA_CONTESTS_HASH
    return _ncaa_hash


def ncaa_contests(sport, day):
    """Every Division III contest NCAA.com lists for one sport on one Eastern date (YYYY-MM-DD)."""
    year, month, dom = (int(x) for x in day.split("-"))
    variables = {"sportCode": NCAA_SPORT[sport][0], "division": 3, "seasonYear": year if month >= 7 else year - 1,
                 "contestDate": f"{month:02d}/{dom:02d}/{year}", "week": None}
    extensions = {"persistedQuery": {"version": 1, "sha256Hash": ncaa_contests_hash(sport)}}
    query = urllib.parse.urlencode({"meta": "GetContests_web", "extensions": json.dumps(extensions, separators=(",", ":")),
                                    "variables": json.dumps(variables, separators=(",", ":"))})
    body = get(f"{NCAA_GRAPHQL}?{query}", as_json=True)
    if body.get("errors"):
        raise ValueError(f"NCAA.com scoreboard: {body['errors'][0].get('message', body['errors'][0])}")
    return (body.get("data") or {}).get("contests") or []


def ncaa_status(contest, sport):
    """The page's status text for a live NCAA.com contest: "3:46 1st half", "Halftime", "End of 1st quarter",
    "2:10 OT", "1:05 OT2". progress() in build_site.py reads the same forms."""
    regulation = 2 if sport == "mbb" else 4
    unit = "half" if regulation == 2 else "quarter"
    period = (contest.get("currentPeriod") or "").strip().upper()
    clock = (contest.get("contestClock") or "").strip()
    m = re.match(r"0?(\d+):(\d\d)$", clock)
    clock_text = f"{int(m.group(1))}:{m.group(2)}" if m else ""
    if period in ("HALF", "HALFTIME"):
        return "Halftime"
    p = re.match(r"([1-4])(?:ST|ND|RD|TH)$", period)
    if p:
        n = int(p.group(1))
        label = f'{("1st", "2nd", "3rd", "4th")[n - 1]} {unit}'
        if clock_text in ("", "0:00"):
            return "Halftime" if n == regulation // 2 else f"End of {label}"
        return f"{clock_text} {label}"
    o = re.match(r"(\d*)OT$", period)
    if o:
        ot = f'OT{o.group(1)}' if o.group(1) and o.group(1) != "1" else "OT"
        return f"{clock_text} {ot}".strip()
    return (contest.get("finalMessage") or "").strip().capitalize()


def ncaa_scores(teams, sport):
    """Score and status from the NCAA.com scoreboard for every member game played yesterday or today (Eastern) that
    the schedule page does not call final. A contest matches a game when its date is the game's Eastern date, its
    tipoff is within 6 hours of the game's (a TBA game skips that test), one side names the member, and the other
    side shares a word of two or more letters with the opponent. Returns the number of games updated."""
    by_slug = {s["slug"]: s for s in SCHOOLS}
    today = now().astimezone(EASTERN).date()
    days = {today.isoformat(), (today - timedelta(days=1)).isoformat()}
    wanted = [(slug, g) for slug, team in teams.items() for g in team["games"]
              if g["state"] != "post" and eastern_day(g) in days]
    if not wanted:
        return 0
    contests = {day: ncaa_contests(sport, day) for day in sorted({eastern_day(g) for _, g in wanted})}
    long_words = lambda name: {w for w in name_words(name) if len(w) > 1}
    updated = 0
    for slug, g in wanted:
        us, them = long_words(by_slug[slug]["name"]), long_words(g["opponent"]["name"])
        ours = datetime.fromisoformat(g["date"].replace("Z", "+00:00"))
        for c in contests[eastern_day(g)]:
            sides = c.get("teams") or []
            if len(sides) != 2 or (not g["time_tbd"] and c.get("startTimeEpoch")
                                   and abs(datetime.fromtimestamp(int(c["startTimeEpoch"]), timezone.utc) - ours) > timedelta(hours=6)):
                continue
            mine = next((t for t in sides if us and us <= long_words(t.get("nameShort"))), None)
            other = next((t for t in sides if t is not mine), None)
            if not mine or not them & long_words(other.get("nameShort")):
                continue
            state = c.get("gameState")
            if state not in ("I", "F") or mine.get("score") is None or other.get("score") is None:
                break
            g["pf"], g["pa"] = int(mine["score"]), int(other["score"])
            g["links"].setdefault("live_stats", f'https://www.ncaa.com{c.get("url") or "/game/" + str(c.get("contestId"))}')
            if state == "I":
                g["state"], g["status"] = "in", ncaa_status(c, sport)
            else:
                g["state"] = "post"
                g["result"] = "W" if g["pf"] > g["pa"] else "L" if g["pf"] < g["pa"] else "T"
                g["status"] = "Final (OT)" if "OT" in (c.get("finalMessage") or "").upper() else ""
                g["live_feed"] = None
            updated += 1
            break
    return updated


def team_record(team):
    """Overall and MIAA records and points from the team's finals. main() runs it after ncaa_scores(), which can
    add finals the schedule page has not posted."""
    played = [g for g in team["games"] if g["result"] and not g["exhibition"]]
    conf = [g for g in played if g["conference"]]
    team.update({
        "played": len(played),
        "wins": sum(g["result"] == "W" for g in played), "losses": sum(g["result"] == "L" for g in played),
        "conf_wins": sum(g["result"] == "W" for g in conf), "conf_losses": sum(g["result"] == "L" for g in conf),
        "pf": sum(g["pf"] for g in played), "pa": sum(g["pa"] for g in played),
    })
    team["record"] = f'{team["wins"]}-{team["losses"]}'
    team["conf_record"] = f'{team["conf_wins"]}-{team["conf_losses"]}'


def feed_fits(g, feed):
    """False for a Presto feed of a different Presto game. A Presto feed covers one event
    (data.prestolivestats.com/xml/<site>/events/<event>.xml), and an Olivet game's id ends with its event id.
    From 2026-12-07 to 2026-12-20, Olivet vs Saint John's (Minn.) carried the feed of the 2026-12-12 Loras game.
    A Sidearm feed covers a school's court, so it fits any game played there."""
    if not feed or feed.get("type") != "presto":
        return bool(feed)
    event = re.search(r"/events/([^/.]+)\.xml", feed.get("url") or "")
    own = g["id"].rsplit("-", 1)[-1]
    return not event or not re.fullmatch(r"[a-z0-9]{16}", own) or event.group(1) == own


def attach_feeds(games, previous_games):
    prev = {g["id"]: g for g in previous_games or []}
    for g in games:
        if g["state"] == "post":
            g["live_feed"] = None
            continue
        feed = live_feed(g["links"].get("live_stats")) or (prev.get(g["id"]) or {}).get("live_feed")
        g["live_feed"] = feed if feed_fits(g, feed) else None


def eastern_day(g):
    """The game's date in Eastern time, YYYY-MM-DD. A 7 PM Eastern tipoff is the next day in UTC."""
    return datetime.fromisoformat(g["date"].replace("Z", "+00:00")).astimezone(EASTERN).strftime("%Y-%m-%d")


def fill_home_gyms(sports):
    """Adds the gym to member home games whose row lists only the city. Each member's gym is its most common home
    location, in either sport, that names a gym. Trine's women's page lists "Angola, IN, MTI Center". Its men's
    page lists "Angola, IN". A row in another city, such as a neutral or alternate site, keeps its own text."""
    by_slug = {s["slug"]: s for s in SCHOOLS}
    for slug in by_slug:
        homes = [g["location"] for block in sports.values() for g in block["teams"].get(slug, {}).get("games", [])
                 if g["home"] and not g["neutral"]]
        named = Counter(loc for loc in homes if loc.count(",") >= 2)
        venue = named.most_common(1)[0][0] if named else by_slug[slug].get("venue")
        if not venue:
            continue
        city = venue.split(",")[0].strip().lower()
        for block in sports.values():
            for g in block["teams"].get(slug, {}).get("games", []):
                if g["home"] and not g["neutral"] and g["location"].count(",") < 2 and (not g["location"] or g["location"].split(",")[0].strip().lower() == city):
                    g["location"] = venue


def cross_fill(teams, sport):
    """Copies feed and location between the two members' copies of a head-to-head game (same day, each listing the other)."""
    by_slug = {s["slug"]: s for s in SCHOOLS}
    own_feed = {}
    for slug, team in teams.items():
        cfg = by_slug[slug]["sports"][sport]
        own_feed[slug] = live_feed(cfg.get("live_stats_url"))
        if not own_feed[slug]:
            # Only a Sidearm feed covers the school's court. A Presto feed covers one game (see feed_fits()).
            for g in team["games"]:
                if g["live_feed"] and g["live_feed"].get("type") == "sidearm" and g["home"] and not g["neutral"]:
                    own_feed[slug] = g["live_feed"]
                    break
        own_feed = {k: v for k, v in own_feed.items() if v and v.get("type") == "sidearm"}
    index = {}
    for slug, team in teams.items():
        for g in team["games"]:
            index[(slug, eastern_day(g), g["opponent"].get("slug"))] = g
    for slug, team in teams.items():
        for g in team["games"]:
            opp = g["opponent"].get("slug")
            twin = index.get((opp, eastern_day(g), slug)) if opp else None
            if twin:
                # The other member's copy of an Olivet game has a Sidearm game id, so feed_fits() cannot test it
                # alone. A Presto feed on it must be the Olivet copy's event. Trine's copy of the 2027-02-20 game
                # kept the feed of Olivet's 2026-11-06 Franklin game and copied it back to Olivet's copy.
                fits = lambda feed: feed_fits(g, feed) and feed_fits(twin, feed)
                if g["live_feed"] and not fits(g["live_feed"]):
                    g["live_feed"] = None
                if not g["live_feed"] and g["state"] != "post" and twin["live_feed"] and fits(twin["live_feed"]):
                    g["live_feed"] = twin["live_feed"]
                # The host's copy wins for tipoff, gym, and stream, the same rule hub_host_listings() applies to
                # non-member hosts. The away school's page often lists only the city.
                host_copy = twin["home"] and not g["home"] and not g["neutral"]
                if host_copy and g["state"] == "pre" and not twin["time_tbd"]:
                    g["date"], g["time_tbd"] = twin["date"], False
                if host_copy and twin["location"] and twin["location"].count(",") > g["location"].count(","):
                    g["location"] = twin["location"]
                if host_copy and twin["links"].get("video"):
                    g["links"].setdefault("video", twin["links"]["video"])
                if not g["location"]:
                    g["location"] = twin["location"]
            if not g["live_feed"] and g["state"] != "post" and not g["neutral"]:
                host = slug if g["home"] else opp
                if host in own_feed:
                    g["live_feed"] = own_feed[host]
            if not g["location"] and g["home"] and not g["neutral"]:
                g["location"] = by_slug[slug].get("venue", "")


# ---------------------------------------------------------------- rosters

def _roster_page(school, url):
    """(season label, player count) for one roster page, or (None, 0) when it does not exist."""
    try:
        page = get(url)
    except (urllib.error.URLError, TimeoutError):
        return None, 0
    if school["vendor"] == "presto":
        title = re.search(r"<title>(.*?)</title>", page, re.S)
        m = re.search(r"(20\d\d-\d\d)", text(title.group(1)) if title else "")
        return (m.group(1) if m else None), len(re.findall(r'class="player-name-social-row', page))
    sel = re.search(r'<option[^>]*selected[^>]*roster[^>]*>\s*([^<]*)', page)
    m = re.search(r"(20\d\d-\d\d)", text(sel.group(1)) if sel else "")
    section = re.search(r"sidearm-roster-players.*?(?:sidearm-roster-coaches|$)", page, re.S)
    count = len(re.findall(r'<li[^>]*class="sidearm-roster-player\b', section.group(0) if section else page))
    return (m.group(1) if m else None), count


def roster_info(school, cfg):
    """The roster page worth linking: this season's when it lists players, otherwise last season's."""
    url = cfg["roster_url"]
    season, players = _roster_page(school, url)
    if players and season == SEASON:
        return {"url": url, "season": season, "players": players, "current": True}
    last = f"{SEASON_START_YEAR - 1}-{str(SEASON_START_YEAR)[2:]}"
    last_url = url.replace(SEASON, last) if school["vendor"] == "presto" else f"{url.rstrip('/')}/{last}"
    last_season, last_players = _roster_page(school, last_url)
    if last_players:
        return {"url": last_url, "season": last_season or last, "players": last_players, "current": False}
    return {"url": url, "season": season, "players": players, "current": bool(players)}


def sidearm_roster_people(url):
    """Headshot, position, and class year by jersey and by name, for the leaders section."""
    page = get(url)
    by_number, by_name = {}, {}
    for block in re.findall(r'<li[^>]*class="sidearm-roster-player\b.*?</li>\s*(?=<li|</ul>)', page, flags=re.S):
        name = re.search(r'sidearm-roster-player-name.*?<a[^>]*>(.*?)</a>', block, re.S)
        if not name:
            continue
        number = re.search(r'sidearm-roster-player-jersey-number[^>]*>\s*([^<]*?)\s*<', block)
        pos = re.search(r'sidearm-roster-player-position[^>]*>.*?<span[^>]*>\s*([^<]*?)\s*</span>', block, re.S)
        year = re.search(r'sidearm-roster-player-academic-year[^>]*>\s*([^<]*?)\s*<', block)
        img = re.search(r'<img[^>]*(?:data-src|src)="([^"]+)"', block)
        info = {"name": text(name.group(1)), "position": text(pos.group(1)) if pos else None,
                "year": class_year(text(year.group(1))) if year else None,
                "headshot": re.sub(r"width=\d+", "width=200", urllib.parse.urljoin(url, html.unescape(img.group(1)))) if img and "no-photo" not in img.group(1) else None}
        if number and number.group(1).strip():
            by_number[number.group(1).strip().lstrip("0") or "0"] = info
        by_name[info["name"].lower()] = info
    return by_number, by_name


def presto_roster_people(url):
    """Same shape as sidearm_roster_people, for PrestoSports roster tables."""
    page = get(url)
    by_number, by_name = {}, {}
    for row in re.findall(r"<tr>.*?</tr>", page, re.S):
        if "player-name-social-row" not in row:
            continue
        name = re.search(r'player-name-social-row.*?<a[^>]*>\s*(.*?)\s*</a>', row, re.S)
        if not name:
            continue
        def cell(field):
            m = re.search(r'data-field="' + field + r'"[^>]*>(?:\s*<span[^>]*>.*?</span>)?\s*([^<]*?)\s*</td>', row, re.S)
            return m
        number, year, pos = cell("number"), cell("year"), cell("position")
        img = re.search(r"background-image:url\('([^']+)'\)", row)
        info = {"name": text(name.group(1)), "position": text(pos.group(1)) if pos else None,
                "year": class_year(text(year.group(1))) if year else None,
                "headshot": urllib.parse.urljoin(url, html.unescape(img.group(1))) if img else None}
        if number and number.group(1).strip():
            by_number[number.group(1).strip().lstrip("0") or "0"] = info
        by_name[info["name"].lower()] = info
    return by_number, by_name


YEARS = {"fr": "First-year", "so": "Sophomore", "jr": "Junior", "sr": "Senior", "gr": "Graduate", "gs": "Graduate", "5th": "Fifth Year",
         "r-fr": "Redshirt First-year", "r-so": "Redshirt Sophomore", "r-jr": "Redshirt Junior", "r-sr": "Redshirt Senior",
         "freshman": "First-year", "sophomore": "Sophomore", "junior": "Junior", "senior": "Senior", "graduate": "Graduate"}


def class_year(label):
    if not label:
        return None
    key = label.strip().rstrip(".").lower()
    return YEARS.get(key, label.strip())


# ---------------------------------------------------------------- leaders

def _player_name(raw):
    """'#04 Overway, Jalen' -> ('Jalen Overway', '4')."""
    raw = text(raw)
    jersey = re.match(r"#?(\d+)\s+", raw)
    name = raw[jersey.end():] if jersey else raw
    name = re.sub(r"\.{2,}", "", name).strip()
    if "," in name:
        last, first = [p.strip() for p in name.split(",", 1)]
        name = f"{first} {last}"
    return name, (jersey.group(1).lstrip("0") or "0") if jersey else None


def _table_rows(section_html):
    t = re.search(r"<table.*?</table>", section_html, re.S)
    if not t:
        return [], []
    heads = [text(h) for h in re.findall(r"<th[^>]*>(.*?)</th>", t.group(0), re.S)]
    body = re.search(r"<tbody.*?</tbody>", t.group(0), re.S)
    rows = []
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", body.group(0) if body else t.group(0), re.S):
        cells = [text(c) for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", tr, re.S)]
        if cells:
            rows.append(cells)
    return heads, rows


CATEGORIES = [("scoring", "Points", 2, ("Pts", "Pts/G")), ("reb", "Rebounds", 1, ("REB", "AVG/G")),
              ("ast", "Assists", 1, ("AST", "AST/G")), ("stl", "Steals", 1, ("STL", "STL/G")), ("blk", "Blocks", 1, ("BLK", "BLK/G"))]


def sidearm_leaders(cfg):
    page = get(cfg["stats_url"])
    title = re.search(r"<title>(.*?)</title>", page, re.S)
    season = re.search(r"(20\d\d-\d\d)", text(title.group(1)) if title else "")
    players = []
    for key, label, count, (tot_h, avg_h) in CATEGORIES:
        sec = re.search(r'<section[^>]*id="category-leaders-' + key + r'".*?</section>', page, re.S)
        if not sec:
            continue
        heads, rows = _table_rows(sec.group(0))
        try:
            ti, ai = heads.index(tot_h), heads.index(avg_h)
        except ValueError:
            continue
        for r in rows:
            if len(r) <= max(ti, ai):
                continue
            name, jersey = _player_name(r[0])
            players.append({"label": label, "want": count, "name": name, "jersey": jersey, "gp": r[1] if len(r) > 1 else None,
                            "total": r[ti], "avg": r[ai], "line": f"{r[ai]} per game, {r[ti]} total"})
    return season.group(1) if season else None, players


def presto_leaders(cfg):
    url = cfg["stats_url"] + "?tmpl=teaminfo-network-monospace-template&sort=ptspg"
    page = get(url)
    title = re.search(r"<title>(.*?)</title>", page, re.S)
    season = re.search(r"(20\d\d-\d\d)", text(title.group(1)) if title else "")
    table = next((t for t in re.findall(r"<table.*?</table>", page, re.S) if "PTS" in t and "BLK" in t and "Player" in t), None)
    if not table:
        return (season.group(1) if season else None), []
    rows = [[text(c) for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", tr, re.S)] for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", table, re.S)]
    head = next((r for r in rows if "Player" in r and "PTS" in r), None)
    if not head:
        return (season.group(1) if season else None), []
    data = [r for r in rows if len(r) == len(head) and r[0].strip().isdigit() and r[1] and not re.match(r"(Total|Opponents|TM|Team)\b", r[1])]
    cols = {"gp": head.index("GP"), "reb": head.index("TOT"), "ast": head.index("A"), "blk": head.index("BLK"), "stl": head.index("STL"), "pts": head.index("PTS")}
    avg_of = {"pts": cols["pts"] + 1, "reb": cols["reb"] + 1, "ast": head.index("A/G"), "blk": head.index("BLK/G"), "stl": head.index("STL/G")}

    def num(v):
        try:
            return float(v)
        except ValueError:
            return -1.0
    players = []
    for key, label, count in (("pts", "Points", 2), ("reb", "Rebounds", 1), ("ast", "Assists", 1), ("stl", "Steals", 1), ("blk", "Blocks", 1)):
        for r in sorted(data, key=lambda r: num(r[avg_of[key]]), reverse=True):
            if num(r[avg_of[key]]) < 0:
                continue
            name, jersey = _player_name(f"#{r[0]} {r[1]}")
            players.append({"label": label, "want": count, "name": name, "jersey": jersey, "gp": r[cols["gp"]], "total": r[cols[key]], "avg": r[avg_of[key]],
                            "line": f"{r[avg_of[key]]} per game, {r[cols[key]]} total"})
    return (season.group(1) if season else None), players


def _norm(name):
    name = re.sub(r"\b(jr|sr|ii|iii|iv)\b\.?", "", name.lower())
    return re.sub(r"[^a-z ]", "", name).split()


def same_person(a, b):
    """Full-name match, or last name plus first initial (stats pages shorten first names)."""
    x, y = _norm(a), _norm(b)
    if not x or not y:
        return False
    if x == y:
        return True
    return x[-1] == y[-1] and x[0][0] == y[0][0]


def leaders(school, cfg, roster, sport):
    """Top players from the latest statistics page, minus the ones who are not back this season.

    The list drops last season's seniors and graduates and the players in departures.json. If the school posted
    this season's roster, it also drops anyone who is not on it. The second list has the players dropped for the
    last two reasons, so the page can say who is gone.
    """
    people = sidearm_roster_people if school["vendor"] == "sidearm" else presto_roster_people
    season, pool = presto_leaders(cfg) if school["vendor"] == "presto" else sidearm_leaders(cfg)
    if not pool and school["vendor"] == "presto" and SEASON in cfg["stats_url"]:
        last = f"{SEASON_START_YEAR - 1}-{str(SEASON_START_YEAR)[2:]}"
        season, pool = presto_leaders({**cfg, "stats_url": cfg["stats_url"].replace(SEASON, last)})
    pool = [p for p in pool if p["name"] and not re.fullmatch(r"(#?tm\s*)?(team|total|totals|opponents?|tm)", p["name"].strip(), re.I)]
    if not pool:
        return season, [], []
    # Class year, position, and headshot from the roster that matches the statistics season.
    try:
        if school["vendor"] == "presto":
            stats_roster = cfg["roster_url"].replace(SEASON, season) if season else cfg["roster_url"]
        else:
            stats_roster = cfg["roster_url"] + (f"/{season}" if season else "")
        by_number, by_name = people(stats_roster)
    except (urllib.error.URLError, TimeoutError):
        by_number, by_name = {}, {}
    for p in pool:
        info = by_number.get(str(p.get("jersey")))
        if info and not same_person(p["name"], info["name"]):
            info = None
        if not info:
            info = by_name.get(p["name"].lower()) or next((v for v in by_name.values() if same_person(p["name"], v["name"])), None)
        if info:
            p.update({k: v for k, v in info.items() if k != "name" and v})
    # Names on this season's roster, if the school posted it.
    current_names = None
    if roster.get("current") and roster.get("season") == SEASON:
        try:
            current_names = [v["name"] for v in people(roster["url"])[1].values()]
        except (urllib.error.URLError, TimeoutError):
            current_names = None
    departures = DEPARTURES.get(sport, {}).get(school["slug"], [])

    def gone_reason(p):
        for d in departures:
            if same_person(p["name"], d["name"]):
                return d.get("note") or "not back"
        if p.get("year") in GONE_YEARS:
            return "class"
        if current_names is not None and not any(same_person(p["name"], n) for n in current_names):
            return f"not on the {SEASON} roster"
        return None

    players, gone, taken = [], {}, {}
    for p in pool:
        reason = gone_reason(p)
        rank_in_pool = taken.setdefault(("rank", p["label"]), 0)
        taken[("rank", p["label"])] = rank_in_pool + 1
        if reason is None:
            if taken.get(p["label"], 0) < p["want"]:
                taken[p["label"]] = taken.get(p["label"], 0) + 1
                players.append({k: v for k, v in p.items() if k != "want"})
        elif reason != "class":
            # Each departed player is listed by scoring. A player with no scoring row keeps their highest per-game average.
            try:
                avg = float(p["avg"])
            except (TypeError, ValueError):
                avg = 0.0
            order = (p["label"] != "Points", -avg)
            if p["name"] not in gone or order < gone[p["name"]]["order"]:
                gone[p["name"]] = {"name": p["name"], "reason": reason, "line": f'{p["avg"]} {p["label"].lower()} per game', "year": p.get("year"), "order": order}
    return season, players, [{k: v for k, v in g.items() if k != "order"} for g in sorted(gone.values(), key=lambda g: g["order"])]


# ---------------------------------------------------------------- D3hoops.com poll

def d3hoops_poll(sport, read_at):
    gender = "men" if sport == "mbb" else "women"
    req = urllib.request.Request(f"https://www.d3hoops.com/top25/{gender}/", headers=UA)
    with urllib.request.urlopen(req, timeout=40) as resp:
        final_url = resp.geturl()
        page = resp.read().decode("utf-8", "replace")
    heading = re.search(r"<h\d[^>]*>([^<]*Top 25[^<]*)</h\d>", page)
    table = next((t for t in re.findall(r"<table.*?</table>", page, re.S) if "Pts." in t), None)
    if not table:
        raise ValueError("poll table not found")
    cell_rows = [[text(c) for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", tr, re.S)] for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", table, re.S)]
    rv_m = re.search(r"Others receiving votes:\s*(.*?)(?:</p>|</div>|<br|\n\n)", page, re.S | re.I)
    label = text(heading.group(1)) if heading else f"D3hoops.com {gender}'s Top 25"
    return poll_block(sport, label, final_url, cell_rows, text(rv_m.group(1)) if rv_m else "", read_at)


def poll_overdue(read_at):
    """True when a poll read at `read_at` predates this week's poll. D3hoops.com publishes the Top 25 once a week,
    Sunday night or Monday. A read before the most recent Tuesday 00:00 Eastern misses the newest poll. The site's
    web application firewall (WAF) challenges every scripted read, so a person reads the poll by hand. The file went
    from Week 1 (2026-11-24) to Week 3 (2026-12-11) with no warning."""
    today = now().astimezone(EASTERN)
    tuesday = (today - timedelta(days=(today.weekday() - 1) % 7)).replace(hour=0, minute=0, second=0, microsecond=0)
    return datetime.fromisoformat(read_at).astimezone(EASTERN) < tuesday


def manual_poll(sport):
    """The poll read by hand in a browser (content/d3hoops_poll.json), for when d3hoops.com blocks scripted requests."""
    path = BASE / "content" / "d3hoops_poll.json"
    entry = json.loads(path.read_text()).get(sport) if path.exists() else None
    if not entry:
        return None
    return poll_block(sport, entry["label"], entry["url"], entry["rows"], entry["receiving_votes"], entry["read_at"])


def massey_ranks(sport):
    """Return each member's Massey D3 rank from content/massey_ranks.json.

    Massey's Cloudflare check refuses requests from Actions. The d3-bball-npi
    morning run (7:55 AM Eastern) reads both Massey pages in Chrome and pushes
    this file. Ranks are keyed by Massey's team name, schools.json massey_name.
    """
    path = BASE / "content" / "massey_ranks.json"
    entry = json.loads(path.read_text()).get(sport) if path.exists() else None
    if not entry:
        WARNINGS.append(f"Massey {sport}: content/massey_ranks.json has no {sport} ranks")
        return {}
    ranks = {}
    for school in SCHOOLS:
        if sport not in school["sports"]:
            continue
        rank = entry["ranks"].get(school["massey_name"])
        if rank is None:
            WARNINGS.append(f"Massey {sport}: no rank for {school['massey_name']!r} in content/massey_ranks.json")
        else:
            ranks[school["slug"]] = rank
    if (now().astimezone(EASTERN).date() - datetime.fromisoformat(entry["updated"]).date()).days > 2:
        WARNINGS.append(f"Massey {sport}: ranks are from {entry['updated']}; check the d3-bball-npi morning run")
    return {"updated": entry["updated"], "url": entry["url"], "ranks": ranks}


def poll_block(sport, label, url, cell_rows, receiving_text, read_at):
    """Build the poll from table rows ([rank, "School (first-place votes)", record, points, previous]) and the receiving-votes text."""
    m = re.search(r"/top25/\w+/(20\d\d-\d\d)/([a-z0-9]+)", url)
    season = m.group(1) if m else None
    week = m.group(2) if m else None
    ranks = {}
    rows = []
    for cells in cell_rows:
        cells = [str(c) for c in cells]
        if len(cells) < 4 or not cells[0].isdigit():
            continue
        fpv = re.search(r"\((\d+)\)\s*$", cells[1])
        team = re.sub(r"\s*\(\d+\)\s*$", "", cells[1]).strip()
        row = {"rank": int(cells[0]), "team": team, "record": cells[2], "points": cells[3], "first_place": int(fpv.group(1)) if fpv else 0,
               "prev": cells[4] if len(cells) > 4 else None}
        rows.append(row)
    receiving = {}
    for part in receiving_text.split(";"):
        pm = re.match(r"\s*(.+?)\s+(\d+)\s*\.?\s*$", part)
        if pm:
            receiving[pm.group(1).strip()] = int(pm.group(2))
    for s in SCHOOLS:
        if sport not in s["sports"]:
            continue
        key = s["d3hoops_name"]
        hit = next((r for r in rows if r["team"] == key or r["team"].lower().startswith(s["name"].lower())), None)
        if hit:
            ranks[s["slug"]] = hit
    return {"label": label, "season": season, "week": week, "url": url, "top25": rows, "ranks": ranks, "receiving_votes": receiving, "read_at": read_at}


# ---------------------------------------------------------------- NPI and ratings

def _datacast_rows(gid):
    body = get(D3DATACAST_CSV.format(gid=gid))
    rows = list(csv.reader(io.StringIO(body)))
    updated = None
    for r in rows[:8]:
        for i, c in enumerate(r):
            if c.strip().startswith("Updated"):
                updated = next((v.strip() for v in r[i + 1:] if v.strip()), None)
    head_i = next(i for i, r in enumerate(rows) if r[:2] == ["Rank", "Team"])
    head = rows[head_i]
    data = [dict(zip(head, r)) | {"_cells": r} for r in rows[head_i + 1:] if len(r) >= 3 and r[0].strip().isdigit()]
    return updated, data


def datacast_npi(sport, prev):
    cfg = D3DATACAST[sport]
    updated, data = _datacast_rows(cfg["npi_gid"])
    teams, count = {}, len(data)
    if not any(r["Team"].strip() for r in data):
        # Between seasons D3 Datacast blanks the NPI sheet (ranks with no team names, a 12/30/99 date).
        # Keep last season's NPI fields until the new table fills. Efficiency still refreshes below.
        npi_keys = ("rank", "record", "npi", "bid", "at_large_rank", "seed")
        teams = {slug: {k: t[k] for k in npi_keys if k in t} for slug, t in prev.get("teams", {}).items() if "rank" in t}
        updated, count, data = prev.get("updated"), prev.get("count", 0), []
        last_season = True
    else:
        last_season = False
    for s in SCHOOLS:
        if sport not in s["sports"] or s["slug"] in teams:
            continue
        row = next((r for r in data if r["Team"].strip() == s["npi_name"]), None)
        if row:
            c = row["_cells"]
            teams[s["slug"]] = {"rank": int(c[0]), "record": f"{c[4]}-{c[5]}", "npi": c[9], "bid": c[10], "at_large_rank": c[11], "seed": c[12] if len(c) > 12 else None}
    eff_updated, eff = _datacast_rows(cfg["eff_gid"])
    for s in SCHOOLS:
        if sport not in s["sports"]:
            continue
        row = next((r for r in eff if r["Team"].strip() == s["npi_name"]), None)
        if row:
            c = row["_cells"]
            teams.setdefault(s["slug"], {})
            teams[s["slug"]].update({"eff_rank": int(c[0]), "adj_em": c[4], "eff_updated": eff_updated})
    # The efficiency table lists this season's Division III teams. build_site.py uses it to mark NPI games.
    return {"source": "D3 Datacast", "url": cfg["npi_url"], "eff_url": cfg["eff_url"], "updated": updated, "eff_updated": eff_updated,
            "count": count, "teams": teams, "d3_teams": sorted(r["Team"].strip() for r in eff),
            # True while the NPI fields are last season's (see above). build_site.py says so only then.
            "last_season": last_season}


def datacast_lines(teams, sport, prev_sport):
    """Adds D3 Datacast's line and total to each of today's games (Eastern date). The score predictions tab lists
    only the current day's games. Its Line column is from the away team's side: "+16.5" for Hope at Whitman
    (2026-12-11) means Hope by 16.5. A row matches a game when one side is the member's Datacast name and the other
    side shares a word with the opponent. When the tab moves on to the next day, a game in progress keeps the line
    from this script's previous run. Returns the number of games with a line.
    """
    cfg = D3DATACAST.get(sport) or {}
    if not cfg.get("lines_gid"):
        return 0
    rows = list(csv.reader(io.StringIO(get(D3DATACAST_CSV.format(gid=cfg["lines_gid"])))))
    head_i = next(i for i, r in enumerate(rows) if [c.strip() for c in r[:4]] == ["Away", "Score", "Win %", "Home"])
    preds = [r for r in rows[head_i + 1:] if len(r) >= 9 and r[0].strip() and r[3].strip()]
    today = now().astimezone(EASTERN).strftime("%Y-%m-%d")
    previous = {g["id"]: g.get("line") for t in prev_sport.get("teams", {}).values() for g in t.get("games", [])}
    by_slug = {s["slug"]: s for s in SCHOOLS}
    found = 0
    for slug, team in teams.items():
        ours = by_slug[slug]["npi_name"]
        for g in team["games"]:
            line = None
            local_day = datetime.fromisoformat(g["date"].replace("Z", "+00:00")).astimezone(EASTERN).strftime("%Y-%m-%d")
            if local_day == today:
                them = name_words(g["opponent"]["name"])
                for r in preds:
                    away, home = r[0].strip(), r[3].strip()
                    if ours not in (away, home) or not them & name_words(home if ours == away else away):
                        continue
                    try:
                        spread, total = float(r[7]), float(r[8])
                    except ValueError:
                        break
                    line = {"favorite": away if spread > 0 else home if spread < 0 else None, "by": abs(spread), "total": total,
                            "away": away, "home": home, "away_score": as_int(r[1], None), "home_score": as_int(r[4], None),
                            "url": cfg["lines_url"]}
                    break
            if not line and g["state"] == "in":
                line = previous.get(g["id"])
            if local_day == today and not line and preds and not g.get("exhibition"):
                miss_line("D3 Datacast", sport, by_slug[slug]["name"], g, ours, [(r[0].strip(), r[3].strip()) for r in preds])
            g["line"] = line
            found += bool(line)
    return found


def miss_line(source, sport, member, g, ours, pairs):
    """Lists a game of today's that got no line from a source that has games today. A non-match is a fault to
    find: on 2026-12-20 Olivet at Saint John's (Minn.) got no D3 Datacast line because name_words split "John's",
    and nothing reported it. The warning names the source's rows for the member, so the cause shows: a name the
    match misses (fix name_words or the source name) or a game the source does not list."""
    theirs = [f"{a} at {h}" for a, h in pairs if ours in (a, h)]
    where = f"its rows for {ours}: {'; '.join(theirs)}" if theirs else f"no row names {ours!r} among its {len(pairs)} games"
    WARNINGS.append(f"{source} lines {sport}: no line for {member} vs {g['opponent']['name']}; {where}")


TONIGHT_SLATE = "https://www.tonightind3wbb.com/slates/{day}.json"  # fetch only: the page credits The D3 Stat Lab
STATLAB_LINES_URL = f"{STATLAB}/efficiency_margin.html"


def statlab_lines(teams, prev_sport):
    """Adds the Stat Lab's line and predicted score to each of today's women's games (Eastern date). Both come from
    today's scoreboard slate: `pregame_margin` (home team's expected margin) and `pregame_score` ([home, away]), the
    numbers of the Stat Lab's schedule report. The line rounds the margin to a half point, at least 0.5, as the
    report does. The member's favorite is listed by the dashboard name ("Saint Mary's"), an opponent by its Stat Lab
    name. A game matches when one slate team is the member's Stat Lab name and the other shares a word with
    the opponent. A game against a team the model does not rate has no line. A game in progress keeps the line from
    this script's previous run. Returns the number of games with a line.
    """
    today = now().astimezone(EASTERN).strftime("%Y-%m-%d")
    try:
        slate = get(TONIGHT_SLATE.format(day=today), as_json=True)
    except urllib.error.HTTPError as exc:
        if exc.code != 404:  # 404: no slate, so no D3 games today
            raise
        slate = {"games": []}
    priced = [g for g in slate.get("games", []) if g.get("modeled") and g.get("pregame_score") and not g.get("division")]
    previous = {g["id"]: g.get("line") for t in prev_sport.get("teams", {}).values() for g in t.get("games", [])}
    by_slug = {s["slug"]: s for s in SCHOOLS}
    found = 0
    for slug, team in teams.items():
        ours = by_slug[slug]["statlab_name"]
        for g in team["games"]:
            line = None
            local_day = datetime.fromisoformat(g["date"].replace("Z", "+00:00")).astimezone(EASTERN).strftime("%Y-%m-%d")
            if local_day == today:
                them = name_words(g["opponent"]["name"])
                for s in priced:
                    home, away = s["home"], s["away"]
                    if ours not in (home, away) or not them & name_words(away if ours == home else home):
                        continue
                    margin = s["pregame_margin"]
                    hs, as_ = s["pregame_score"]
                    fav_home = margin > 0
                    favorite = home if fav_home else away
                    line = {"favorite": by_slug[slug]["name"] if favorite == ours else favorite,
                            "by": max(0.5, math.floor(abs(margin) * 2 + 0.5) / 2),
                            "fav_score": hs if fav_home else as_, "dog_score": as_ if fav_home else hs,
                            "source": "The D3 Stat Lab", "url": STATLAB_LINES_URL}
                    break
            if not line and g["state"] == "in":
                line = previous.get(g["id"])
            if local_day == today and not line and slate.get("games") and not g.get("exhibition"):
                # A game the slate lists that the model does not rate has no line by design.
                listed = [s for s in slate["games"] if ours in (s["home"], s["away"])
                          and name_words(g["opponent"]["name"]) & name_words(s["away"] if ours == s["home"] else s["home"])]
                if not any(not s.get("modeled") or s.get("division") for s in listed):
                    miss_line("Stat Lab", "wbb", by_slug[slug]["name"], g, ours, [(s["away"], s["home"]) for s in slate["games"]])
            g["line"] = line
            found += bool(line)
    return found


def as_int(value, default=0):
    """An int from a JSON cell that has a number, a numeric string, or a placeholder such as '#N/A'.
    Returns default for a placeholder."""
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def statlab_npi():
    npi = get(f"{STATLAB}/data/npi.json", as_json=True)
    pre = get(f"{STATLAB}/data/preseasonRankings.json", as_json=True)
    sims = get(f"{STATLAB}/data/seasonSimulations.json", as_json=True)
    teams = {}
    for s in SCHOOLS:
        if "wbb" not in s["sports"]:
            continue
        key = s["statlab_name"]
        row = next((r for r in npi if r.get("Team") == key), None)
        if row:
            teams[s["slug"]] = {"rank": as_int(row.get("NPI Rank"), None), "npi": row.get("NPI Value"), "rank_change": as_int(row.get("Rank Diff"), None), "bid": row.get("Bid Type"),
                                "record": f'{as_int(row.get("Qual Wins"))}-{as_int(row.get("Qual Games")) - as_int(row.get("Qual Wins"))} qualifying'}
        p = next((r for r in pre if r.get("Team") == key), None)
        if p:
            teams.setdefault(s["slug"], {})
            teams[s["slug"]].update({"preseason_rank": p.get("Projected Preseason Rank"), "returning": p.get("Returning")})
        sim = next((r for r in sims if r.get("Team") == key), None)
        if sim:
            teams.setdefault(s["slug"], {})
            teams[s["slug"]].update({"tourney_pct": sim.get("Tourn%"), "aq_pct": sim.get("AQ%"), "median_record": f'{sim.get("MedW")}-{sim.get("MedL")}'})
    return {"source": "The D3 Stat Lab", "url": f"{STATLAB}/npi.html", "preseason_url": f"{STATLAB}/preseason_rankings.html",
            "sims_url": f"{STATLAB}/season_simulations.html", "count": len(npi), "teams": teams,
            # The women's teams in the NPI table. For a school with no men's team in D3 Datacast's list,
            # build_site.py uses this list to decide which games count toward the NPI.
            "d3_teams": sorted(r["Team"].strip() for r in npi if r.get("Team"))}


# ---------------------------------------------------------------- main

_presto_cache = None


def presto_cache():
    """The Mac's parsed copy of the Presto pages: {'fetched_at', 'teams': {'<slug>-<sport>': {'games', 'roster', 'leaders'}}}."""
    global _presto_cache
    if _presto_cache is None:
        try:
            _presto_cache = json.loads(PRESTO_CACHE.read_text())
        except (OSError, ValueError):
            _presto_cache = {}
    return _presto_cache


def presto_cached(slug, sport, part):
    """One cached part for a team, with the time the Mac read it, or (None, None) when the cache lacks it."""
    cache = presto_cache()
    entry = cache.get("teams", {}).get(f"{slug}-{sport}", {})
    return (entry[part], cache.get("fetched_at")) if part in entry else (None, None)


def cache_old(read_at):
    """True when the Mac's copy is older than PRESTO_CACHE_MAX_AGE, so the page should say the data is from an earlier run.
    """
    try:
        return now() - datetime.fromisoformat(read_at) > PRESTO_CACHE_MAX_AGE
    except (TypeError, ValueError):
        return True


def presto_snapshot():
    """The Mac's run. Read the schedule, roster, and statistics pages of every Presto school. Parse them and
    write data/presto_cache.json for the next run on GitHub. The pages are large (0.5 megabytes each), and the
    parsed results are small, so the cache stores the results.
    """
    DATA.mkdir(exist_ok=True)
    out = {"fetched_at": now().isoformat(timespec="seconds"), "teams": {}}
    errors = []
    for entry in presto_cache().get("teams", {}).values():
        for g in entry.get("games", []):
            if g["links"].get("live_stats_short"):
                _short_targets.setdefault(g["links"]["live_stats_short"], g["links"]["live_stats"])
    for sport in SPORTS:
        for school in SCHOOLS:
            cfg = school["sports"].get(sport)
            if not cfg or school["vendor"] != "presto":
                continue
            # Presto's WAF challenges a reader now and then. A challenge page parses as empty games, roster, and
            # leaders. The last good read of each part stays until a read succeeds.
            key = f"{school['slug']}-{sport}"
            entry = {}
            try:
                entry["games"] = presto_schedule(school, sport, cfg)
            except (urllib.error.URLError, TimeoutError, ValueError, AttributeError) as exc:
                errors.append(f"{school['name']} {sport} schedule: {exc}")
                old, _ = presto_cached(school["slug"], sport, "games")
                if old:
                    entry["games"] = old
            fixed = apply_ical_finals(entry.get("games", []), presto_ical_finals(cfg))
            if fixed:
                print(f"{school['name']} {sport}: {fixed} final(s) from the iCal feed that the schedule page did not show")
            entry["roster"] = roster_info(school, cfg)
            if not entry["roster"]["players"]:
                old, _ = presto_cached(school["slug"], sport, "roster")
                if old and old.get("players"):
                    entry["roster"] = old
            try:
                entry["leaders"] = list(leaders(school, cfg, entry["roster"], sport))
            except (urllib.error.URLError, TimeoutError, ValueError, IndexError) as exc:
                errors.append(f"{school['name']} {sport} leaders: {exc}")
            old, _ = presto_cached(school["slug"], sport, "leaders")
            if old and old[1] and not (entry.get("leaders") or [None, []])[1]:
                entry["leaders"] = old
            out["teams"][key] = entry
    PRESTO_CACHE.write_text(json.dumps(out, indent=1))
    summary = ", ".join(f"{k} {len(v.get('games', []))}g ({len((v.get('leaders') or [None, []])[1])} leaders)" for k, v in out["teams"].items())
    print(f"[{now():%Y-%m-%d %H:%M}] wrote {PRESTO_CACHE.name}: {summary}")
    if errors:
        print("errors:", *errors, sep="\n  ", file=sys.stderr)
        return 1
    return 0


def main():
    DATA.mkdir(exist_ok=True)
    previous = {}
    if (DATA / "season.json").exists():
        try:
            previous = json.loads((DATA / "season.json").read_text())
        except ValueError:
            previous = {}
    out = {"fetched_at": now().isoformat(timespec="seconds"), "season": SEASON, "sports": {}, "errors": [], "stale": {}}
    hub = None
    for sport in SPORTS:
        prev_sport = previous.get("sports", {}).get(sport, {})
        block = {"teams": {}, "poll": {}, "npi": {}}
        for school in SCHOOLS:
            cfg = school["sports"].get(sport)
            if not cfg:
                continue
            slug = school["slug"]
            prev_team = prev_sport.get("teams", {}).get(slug, {})
            team = {"games": [], "roster": {}, "players": [], "departed": [], "stats_season": None}
            try:
                games = presto_schedule(school, sport, cfg) if school["vendor"] == "presto" else sidearm_schedule(school, sport, cfg)
                attach_feeds(games, prev_team.get("games"))
                team["games"] = games
                if games and all(g["time_tbd"] for g in games):
                    out["errors"].append(f"{school['name']} {sport} schedule: every tipoff time parsed as TBA; check the page markup")
            except (urllib.error.URLError, TimeoutError, ValueError, AttributeError) as exc:
                cached, read_at = presto_cached(slug, sport, "games") if school["vendor"] == "presto" else (None, None)
                if cached:
                    attach_feeds(cached, prev_team.get("games"))
                    team["games"] = cached
                    if cache_old(read_at):
                        out["stale"][f"{slug}-{sport}-schedule"] = read_at
                else:
                    out["errors"].append(f"{school['name']} {sport} schedule: {exc}")
                    team["games"] = prev_team.get("games", [])
                    if team["games"]:
                        out["stale"][f"{slug}-{sport}-schedule"] = prev_team.get("fetched") or previous.get("fetched_at")
            team["roster"] = roster_info(school, cfg)
            if school["vendor"] == "presto" and not team["roster"]["players"]:
                # roster_info reads a refused page as an empty roster. The Mac's copy says what is posted.
                cached, read_at = presto_cached(slug, sport, "roster")
                if cached and cached.get("players"):
                    team["roster"] = cached
            try:
                team["stats_season"], team["players"], team["departed"] = leaders(school, cfg, team["roster"], sport)
            except (urllib.error.URLError, TimeoutError, ValueError, IndexError) as exc:
                cached, read_at = presto_cached(slug, sport, "leaders") if school["vendor"] == "presto" else (None, None)
                if cached and cached[1]:
                    team["stats_season"], team["players"], team["departed"] = cached
                    if cache_old(read_at):
                        out["stale"][f"{slug}-{sport}-leaders"] = read_at
                else:
                    out["errors"].append(f"{school['name']} {sport} leaders: {exc}")
                    team["players"] = prev_team.get("players", [])
                    team["departed"] = prev_team.get("departed", [])
                    team["stats_season"] = prev_team.get("stats_season")
            team["fetched"] = out["fetched_at"]
            block["teams"][slug] = team
        cross_fill(block["teams"], sport)
        try:
            if hub is None:
                hub = hub_games()
            hub_host_listings(block["teams"], sport, hub)
            hub_feeds(block["teams"], sport, hub)
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            out["errors"].append(f"Sidearm hub: {exc}")
        try:
            ncaa_scores(block["teams"], sport)
        except (urllib.error.URLError, TimeoutError, ValueError, KeyError, TypeError) as exc:
            out["errors"].append(f"NCAA.com scoreboard {sport}: {type(exc).__name__}: {exc}")
        for team in block["teams"].values():
            team_record(team)
        try:
            datacast_lines(block["teams"], sport, prev_sport)
        except (urllib.error.URLError, TimeoutError, ValueError, StopIteration, IndexError) as exc:
            out["errors"].append(f"D3 Datacast lines {sport}: {type(exc).__name__}: {exc}")
        if sport == "wbb":
            try:
                statlab_lines(block["teams"], prev_sport)
            except (urllib.error.URLError, TimeoutError, ValueError, KeyError) as exc:
                out["errors"].append(f"Stat Lab lines {sport}: {type(exc).__name__}: {exc}")
        try:
            block["poll"] = d3hoops_poll(sport, out["fetched_at"])
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            out["errors"].append(f"d3hoops {sport}: {exc}")
            # Keep whichever poll was read later: the last scripted read or the hand-read file.
            carried = prev_sport.get("poll", {})
            manual = manual_poll(sport)
            if manual and manual["read_at"] >= carried.get("read_at", ""):
                block["poll"] = manual
                if poll_overdue(manual["read_at"]):
                    WARNINGS.append(f"D3hoops.com {sport} poll: content/d3hoops_poll.json is from {manual['read_at'][:10]}, before this week's poll. Read the new poll in Chrome.")
            else:
                block["poll"] = carried
                if carried:
                    out["stale"][f"{sport}-poll"] = previous.get("fetched_at")
        block["massey"] = massey_ranks(sport)
        try:
            block["npi"] = datacast_npi(sport, prev_sport.get("npi", {})) if sport == "mbb" else statlab_npi()
        except (urllib.error.URLError, TimeoutError, ValueError, KeyError, StopIteration, TypeError, IndexError, AttributeError) as exc:
            out["errors"].append(f"npi {sport}: {type(exc).__name__}: {exc}")
            block["npi"] = prev_sport.get("npi", {})
            if block["npi"]:
                out["stale"][f"{sport}-npi"] = previous.get("fetched_at")
        out["sports"][sport] = block
    fill_home_gyms(out["sports"])
    (DATA / "season.json").write_text(json.dumps(out, indent=1))
    for sport, block in out["sports"].items():
        summary = ", ".join(f'{k} {len(v["games"])}g {v["record"]} ({len(v["players"])} leaders)' for k, v in block["teams"].items())
        print(f"[{now():%Y-%m-%d %H:%M}] {sport}: {summary}")
    out["errors"].extend(WARNINGS)
    if out["errors"]:
        print("errors:", *out["errors"], sep="\n  ", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(presto_snapshot() if "--presto" in sys.argv[1:] else main())
