#!/usr/bin/env python3
"""Mountain weather tracker.

    python3 tracker.py update    fetch, judge the four windows, write data/
    python3 tracker.py notify    send the push for the newest update through ntfy.sh

Needs Python 3.11 or newer and nothing else. Times and limits live in config.toml.
"""

import json
import os
import re
import sys
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
import urllib.robotparser
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
UTC = timezone.utc
USER_AGENT = "mountain-weather-tracker/1.0"

# Short names used in the JSON, and what Open-Meteo calls them.
SUMMIT = {
    "wind": "wind_speed_700hPa",  # 700 hPa is about 3,000 m, so close to the real summit
    "temp": "temperature_700hPa",
    "humidity": "relative_humidity_700hPa",
    "cloud": "cloud_cover_700hPa",
    "snow": "snowfall",
}
SLOPE = {
    "temp": "temperature_2m",
    "feels": "apparent_temperature",
    "gust": "wind_gusts_10m",
    "snow": "snowfall",
    "precip": "precipitation",
    "cloud": "cloud_cover",
    "visibility": "visibility",
    "cloud_here": "cloud_cover_850hPa",  # about 1,400 m, close to the slope
}
# A model covers an hour only if all of these have a value.
NEEDED = {
    "summit": ("wind", "temp", "humidity", "cloud", "snow"),
    "slope": ("temp", "feels", "gust", "snow", "precip", "cloud"),
}

SOURCE_NAMES = {
    "ecmwf": "ECMWF forecast",
    "icon": "ICON forecast",
    "gfs": "GFS forecast",
    "station": "Summit station",
    "temperature": "Summit temperature",
    "lifts": "Lift status",
}


class SourceError(Exception):
    """A source answered, but not with something usable. The text is shown on the page."""


# ---------------------------------------------------------------- small helpers


def load_config(path=ROOT / "config.toml"):
    cfg = tomllib.loads(Path(path).read_text(encoding="utf-8"))
    tz = cfg["tz"] = ZoneInfo(cfg["timezone"])
    cfg["stop_at"] = cfg["stop_at"].replace(tzinfo=tz)
    for window in cfg["windows"]:
        window["start"] = window["start"].replace(tzinfo=tz)
        window["end"] = window["end"].replace(tzinfo=tz)
    return cfg


def iso(moment):
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def signed(number):
    """A number with a real minus sign, for sentences."""
    return str(number).replace("-", "\u2212")


def listing(names):
    names = list(names)
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def day_name(moment):
    return ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")[moment.weekday()]


def get(url, tries=3):
    """Read a URL. Tries again on timeouts and server errors, not on other refusals."""
    for attempt in range(1, tries + 1):
        try:
            request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(request, timeout=30) as answer:
                return answer.read().decode("utf-8")
        except OSError as error:  # includes HTTPError, URLError and timeouts
            code = getattr(error, "code", None)
            if attempt == tries or (code and code < 500 and code != 429):
                raise
            time.sleep(5 * attempt)


def short_error(error):
    """A short text for the page and the log. Never holds a URL."""
    if isinstance(error, SourceError):
        return str(error)
    if isinstance(error, urllib.error.HTTPError):
        return f"HTTP {error.code}"
    if isinstance(error, OSError):  # timeouts and lost connections
        return "no answer"
    return "the answer was not readable"


# ---------------------------------------------------------------- sources


def trip_hours(cfg):
    """Every full hour of the trip days, in local time, as Open-Meteo writes them."""
    first = min(w["start"] for w in cfg["windows"]).date()
    last = max(w["end"] for w in cfg["windows"]).date()
    days = (last - first).days + 1
    return [
        f"{first + timedelta(days=day)}T{hour:02d}:00" for day in range(days) for hour in range(24)
    ]


def reach(forecast):
    """Index of the last hour that has every needed value at both places, or -1."""
    count = len(forecast["summit"]["wind"])
    for i in range(count - 1, -1, -1):
        if all(forecast[p][name][i] is not None for p in NEEDED for name in NEEDED[p]):
            return i
    return -1


def fetch_model(cfg, model, previous=None):
    """One model, both places, in one request."""
    places = [cfg["places"]["summit"], cfg["places"]["slope"]]
    hours = trip_hours(cfg)
    query = {key: ",".join(str(p[key]) for p in places) for key in places[0]}
    query |= {
        "hourly": ",".join(dict.fromkeys([*SUMMIT.values(), *SLOPE.values()])),
        "models": cfg["models"][model],
        "wind_speed_unit": "kmh",
        "timezone": cfg["timezone"],
        "start_date": hours[0][:10],
        "end_date": hours[-1][:10],
    }
    url = "https://api.open-meteo.com/v1/forecast?" + urllib.parse.urlencode(query, safe=",/")
    answer = json.loads(get(url))
    forecast = {}
    for place, names, part in zip(("summit", "slope"), (SUMMIT, SLOPE), answer, strict=True):
        if part["hourly"]["time"] != hours:
            raise SourceError("the answer covers other hours")
        forecast[place] = {short: part["hourly"][name] for short, name in names.items()}
    if previous and reach(forecast) < reach(previous):
        raise SourceError("the answer covers fewer hours than before")
    return forecast


def fetch_station(cfg):
    """What the summit station reports now. Refuses a reading from any other station."""
    want, place = cfg["station"], cfg["places"]["summit"]
    answer = json.loads(
        get(
            "https://api.brightsky.dev/current_weather"
            f"?lat={place['latitude']}&lon={place['longitude']}&max_dist={want['max_distance_m']}"
        )
    )
    now = answer["weather"]
    station = next(s for s in answer["sources"] if s["id"] == now["source_id"])
    name, height = station["station_name"], station["height"]
    right_height = abs(height - want["height_m"]) <= want["height_tolerance_m"]
    if want["name"].lower() not in name.lower() or not right_height:
        raise SourceError(f"nearest station is {name} at {height:.0f} m, not the summit")
    return {
        "station": name.title(),
        "height": round(height),
        "at": iso(datetime.fromisoformat(now["timestamp"])),
        "wind": now["wind_speed_10"],
        "gust": now["wind_gust_speed_10"],
        "visibility": now["visibility"],
        "cloud": now["cloud_cover"],
        "condition": now["condition"],
    }


def fetch_temperature(cfg, now):
    """The station's last hourly reading, because current_weather has no temperature for it."""
    since = iso(now - timedelta(hours=6))
    answer = json.loads(
        get(
            "https://api.brightsky.dev/weather"
            f"?dwd_station_id={cfg['station']['dwd_station_id']}&date={since}&last_date={iso(now)}"
        )
    )
    # The same list also holds forecast rows. Only measured ones count here.
    measured = {s["id"] for s in answer["sources"] if s["observation_type"] != "forecast"}
    rows = [
        row
        for row in answer["weather"]
        if row["source_id"] in measured and row["temperature"] is not None
    ]
    if not rows:
        raise SourceError("no measured temperature in the last 6 hours")
    row = max(rows, key=lambda r: r["timestamp"])
    wind = row["wind_speed"]
    return {
        "at": iso(datetime.fromisoformat(row["timestamp"])),
        "temp": row["temperature"],
        "feels": None if wind is None else round(wind_chill(row["temperature"], wind), 1),
    }


class LiftPage(HTMLParser):
    """Collects each area's lifts from the resort page: name and status text."""

    def __init__(self):
        super().__init__()
        self.areas = {}
        self.area = self.row = self.field = None

    def handle_starttag(self, tag, attributes):
        attributes = dict(attributes)
        classes = (attributes.get("class") or "").split()
        if tag == "section":
            found = re.search(r"(\S+)-lifts$", attributes.get("aria-labelledby") or "")
            self.area = found[1] if found else None
        elif tag == "li" and "status-list__row" in classes and self.area:
            self.row = {"name": "", "status": ""}
        elif self.row is not None:
            for name in classes:
                if name.startswith("status-list__") and name[13:] in ("name", "area", "status"):
                    self.field = name[13:]

    def handle_data(self, data):
        if self.row is not None and self.field in self.row:
            self.row[self.field] += data

    def handle_endtag(self, tag):
        if tag == "li" and self.row is not None:
            row = {key: " ".join(text.split()) for key, text in self.row.items()}
            self.areas.setdefault(self.area, []).append(row)
            self.row = self.field = None


def lift_state(status):
    state = "open" if "geöffnet" in status else "closed" if "geschlossen" in status else "unknown"
    hours = re.search(r"(\d{1,2}:\d{2})\s*\D{1,3}\s*(\d{1,2}:\d{2})", status)
    return {"state": state, "hours": f"{hours[1]}\u2013{hours[2]}" if hours else None}


def fetch_lifts(cfg):
    """One read of the resort page, and only if its robots.txt allows it."""
    url = cfg["lifts"]["url"]
    robots = urllib.robotparser.RobotFileParser()
    try:
        robots.parse(get(urllib.parse.urljoin(url, "/robots.txt"), tries=1).splitlines())
    except urllib.error.HTTPError as error:
        if error.code != 404:  # no robots.txt means no restrictions
            raise
        robots.parse([])
    if not robots.can_fetch(USER_AGENT, url):
        raise SourceError("robots.txt does not allow reading it")
    page = LiftPage()
    page.feed(get(url, tries=1))
    areas = []
    for area in cfg["lifts"]["areas"]:
        rows = {row["name"]: lift_state(row["status"]) for row in page.areas.get(area["id"], [])}
        if not any(lift["state"] != "unknown" for lift in rows.values()):
            raise SourceError("the resort page has a new layout")
        missing = {"state": "unknown", "hours": None}
        areas.append(
            {
                "title": area["title"],
                "open": sum(lift["state"] == "open" for lift in rows.values()),
                "total": len(rows),
                "lifts": [
                    {"title": title, "name": name, **rows.get(name, missing)}
                    for name, title in area["show"].items()
                ],
            }
        )
    return areas


def refresh(name, fetch, previous, now):
    """Run one source. If it fails, keep its last good values and their age."""
    try:
        return {"name": SOURCE_NAMES[name], "ok": True, "fetched_at": iso(now), "data": fetch()}
    except Exception as error:  # one broken source must never stop the others
        old = previous or {}
        print(f"{SOURCE_NAMES[name]} failed: {short_error(error)} ({type(error).__name__})")
        return {
            "name": SOURCE_NAMES[name],
            "ok": False,
            "error": short_error(error),
            "fetched_at": old.get("fetched_at"),
            "data": old.get("data"),
        }


# ---------------------------------------------------------------- judging


def wind_chill(temp, wind):
    """Standard wind chill in °C from °C and km/h. Not defined above 10 °C or below 4.8 km/h."""
    if temp > 10 or wind < 4.8:
        return temp
    factor = wind**0.16
    return 13.12 + 0.6215 * temp - 11.37 * factor + 0.3965 * temp * factor


def window_hours(window, hours):
    """Indexes from the full hour at or before the start to the one at or after the end."""
    first = window["start"].strftime("%Y-%m-%dT%H:00")
    last = (window["end"] + timedelta(minutes=59)).strftime("%Y-%m-%dT%H:00")
    return [i for i, hour in enumerate(hours) if first <= hour <= last]


# Both judges compare the rounded numbers that the page shows. Snow, rain and gusts
# describe the hour before their time stamp, so the window's first stamp is left out.


def judge_summit(series, at, limit):
    wind = round(max(series["wind"][i] for i in at))
    feels = round(min(wind_chill(series["temp"][i], series["wind"][i]) for i in at))
    snow = round(sum(series["snow"][i] for i in at[1:]), 1)
    in_cloud = sum(
        series["cloud"][i] >= limit["cloud_cover_pct"]
        or series["humidity"][i] >= limit["humidity_pct"]
        or series["snow"][i] >= limit["snow_cm_per_hour"]
        for i in at
    )
    bad, maybe = {}, {}
    if wind > limit["bad_wind_kmh"]:
        bad["wind"] = wind
    elif wind > limit["good_wind_kmh"]:
        maybe["wind"] = wind
    cloud = round(100 * in_cloud / len(at))
    if in_cloud * 2 > len(at):
        bad["top_cloud"] = cloud
    elif in_cloud:
        maybe["top_cloud"] = cloud
    return verdict_of(bad, maybe) | {"wind": wind, "feels": feels, "snow": snow, "cloud": cloud}


def judge_slope(series, at, limit):
    gust = round(max(series["gust"][i] for i in at[1:]))
    feels = round(min(series["feels"][i] for i in at))
    hourly_snow = [series["snow"][i] for i in at[1:]]
    snow = round(sum(hourly_snow), 1)
    # Rain is what is left of the precipitation after the snow (7 cm of snow hold 10 mm).
    # Models also file snow showers under "showers", so that value cannot be used.
    rain = round(sum(max(0, series["precip"][i] - series["snow"][i] / 0.7) for i in at[1:]), 1)
    seen = [series["visibility"][i] for i in at if series["visibility"][i] is not None]
    visibility = round(min(seen)) if seen else None
    here = [series["cloud_here"][i] for i in at if series["cloud_here"][i] is not None]
    bad, maybe = {}, {}
    if rain >= limit["bad_rain_mm"]:
        bad["rain"] = rain
    if (
        round(max(hourly_snow), 1) >= limit["heavy_snow_cm_per_hour"]
        or snow >= limit["heavy_snow_cm_total"]
    ):
        bad["heavy_snow"] = snow
    elif snow >= limit["light_snow_cm_total"]:
        maybe["light_snow"] = snow
    if gust > limit["bad_gust_kmh"]:
        bad["gust"] = gust
    if visibility is not None:
        if visibility < limit["poor_visibility_m"]:
            maybe["visibility"] = visibility
    elif here and max(here) >= limit["cloud_at_slope_pct"]:
        maybe["slope_cloud"] = True
    if feels < limit["cold_feels_like_c"]:
        maybe["cold"] = feels
    return verdict_of(bad, maybe) | {
        "wind": gust,
        "feels": feels,
        "snow": snow,
        "cloud": round(sum(series["cloud"][i] for i in at) / len(at)),
        "rain": rain,
        "visibility": visibility,
    }


def verdict_of(bad, maybe):
    verdict = "BAD" if bad else "MAYBE" if maybe else "GOOD"
    return {"verdict": verdict, "why": bad or maybe}


def say(kind, value):
    if kind == "top_cloud":
        how_long = "all" if value == 100 else "most" if value > 50 else "part"
        return f"the top in cloud {how_long} of the time"
    return {
        "wind": f"wind up to {value} km/h",
        "gust": f"gusts up to {value} km/h",
        "rain": f"{value} mm of rain",
        "heavy_snow": f"{value} cm of heavy snow",
        "light_snow": f"{value} cm of light snow",
        "visibility": f"visibility down to {value} m",
        "slope_cloud": "the slope in cloud",
        "cold": f"feels like {signed(value)} °C",
    }[kind]


def reason(place, ready):
    """One sentence for a window. `ready` holds the models that cover it."""
    names = [name.upper() for name in ready]
    if not ready:
        return "No model reaches this window yet."
    if len({m["verdict"] for m in ready.values()}) > 1:
        parts = []
        for name, m in zip(names, ready.values()):
            why = ", ".join(say(kind, value) for kind, value in m["why"].items())
            parts.append(f"{name} {m['verdict']}" + (f" ({why})" if why else ""))
        return "The models disagree: " + "; ".join(parts) + "."
    lead = f"Only {names[0]} so far" if len(names) == 1 else f"{listing(names)} agree"
    everyone = list(ready.values())
    if everyone[0]["verdict"] == "GOOD":
        wind = max(m["wind"] for m in everyone)
        if place == "summit":
            return f"{lead}: wind stays at {wind} km/h or less and the top is out of cloud."
        cold = signed(min(m["feels"] for m in everyone))
        sky = "dry" if not any(m["snow"] or m["rain"] for m in everyone) else "almost dry"
        return f"{lead}: {sky}, gusts up to {wind} km/h, feels like {cold} °C at the coldest."
    worst = {}
    for m in everyone:
        for kind, value in m["why"].items():
            pick = min if kind in ("visibility", "cold") else max
            worst[kind] = pick(worst.get(kind, value), value)
    return f"{lead}: " + ", ".join(say(kind, value) for kind, value in worst.items()) + "."


def judge_window(window, sources, cfg, now):
    hours, place = trip_hours(cfg), window["place"]
    at = window_hours(window, hours)
    judge = {"summit": judge_summit, "slope": judge_slope}[place]
    models = {}
    for name in cfg["models"]:
        forecast = sources[name]["data"]
        if not forecast:
            models[name] = {"status": "no data"}
        elif any(forecast[place][key][i] is None for key in NEEDED[place] for i in at):
            late = reach(forecast) < at[-1]
            models[name] = {"status": "not out yet" if late else "no data"}
        else:
            models[name] = {"status": "ok"} | judge(forecast[place], at, cfg["limits"][place])
    ready = {name: m for name, m in models.items() if m["status"] == "ok"}
    verdicts = {m["verdict"] for m in ready.values()}
    span = {}
    for key in ("wind", "feels", "snow", "cloud") if ready else ():
        values = [m[key] for m in ready.values()]
        span[key] = [min(values), max(values)]
    return {
        "id": window["id"],
        "place": place,
        "title": window["title"],
        "short": window["short"],
        "day": day_name(window["start"]),
        "start": window["start"].isoformat(),
        "end": window["end"].isoformat(),
        "over": now >= window["end"],
        "verdict": None if not ready else verdicts.pop() if len(verdicts) == 1 else "MAYBE",
        "agree": len({m["verdict"] for m in ready.values()}) == 1 if len(ready) > 1 else None,
        "reason": reason(place, ready),
        "range": span,
        "models": models,
    }


def recommend(windows):
    """The plan that follows from Tuesday's and Monday morning's summit windows."""
    by_id = {w["id"]: w for w in windows}
    monday, tuesday = by_id["mon_summit"], by_id["tue_summit"]
    count = {w["id"]: sum(m["status"] == "ok" for m in w["models"].values()) for w in windows}
    if tuesday["over"]:
        text = "Both summit windows have passed"
        return {"code": "over", "text": text, "why": "There is nothing left to decide."}
    if count["tue_summit"] < 2:
        return early(tuesday, count["tue_summit"])
    tuesday_is = f"Tuesday\u2019s summit window is {tuesday['verdict']}"
    if tuesday["verdict"] != "BAD":
        text = "Keep the plan: Zugspitze on Tuesday"
        return {"code": "keep", "text": text, "why": tuesday_is + "."}
    if not monday["over"] and count["mon_summit"] < 2:
        return early(monday, count["mon_summit"])
    if not monday["over"] and monday["verdict"] == "GOOD":
        text = "Go up Monday morning, before the lesson. This uses both ticket days"
        return {"code": "monday", "text": text, "why": f"{tuesday_is}, Monday morning\u2019s is GOOD."}
    monday_is = "over" if monday["over"] else monday["verdict"]
    text = "Skip the Zugspitze, practise on Tuesday"
    return {"code": "skip", "text": text, "why": f"{tuesday_is}, Monday morning\u2019s is {monday_is}."}


def early(window, count):
    have = "Only one model covers" if count else "No model covers"
    day = {"Mon": "Monday", "Tue": "Tuesday"}[window["day"]]
    why = f"{have} {day}\u2019s summit window so far."
    return {"code": "early", "text": "Too early to call", "why": why}


# ---------------------------------------------------------------- comparing updates


def describe_changes(old, new):
    """What is different from the last update, most important first."""
    if not old:
        return ["first update, nothing to compare with yet"]
    changes, moves = [], []
    if new["recommendation"]["changed"]:
        changes.append(f"new recommendation, it was \u201c{old['recommendation']['text']}\u201d")
    before = {w["id"]: w for w in old["windows"]}
    for w in new["windows"]:
        was = before.get(w["id"])
        if not was or w["over"]:
            continue
        label = f"{w['day']} {w['short']}"
        if was["verdict"] != w["verdict"]:
            before_it, now_it = was["verdict"] or "no verdict", w["verdict"] or "no verdict"
            changes.append(f"{label} {before_it} \u2192 {now_it}")
        for name, m in w["models"].items():
            m_was = was["models"].get(name, {"status": "no data"})
            if m["status"] == "ok" and m_was["status"] != "ok":
                changes.append(f"{name.upper()} now covers {label}")
            elif m["status"] == m_was["status"] == "ok":
                for key, unit, big in (("wind", "km/h", 5), ("snow", "cm", 1), ("feels", "°C", 4)):
                    size = abs(m[key] - m_was[key]) / big
                    if size >= 1:
                        what = "gusts" if key == "wind" and w["place"] == "slope" else key
                        what = {"feels": "feels-like"}.get(what, what)
                        shift = f"{signed(m_was[key])} \u2192 {signed(m[key])} {unit}"
                        moves.append((size, f"{label} {what} {shift} ({name.upper()})"))
    moves.sort(key=lambda move: -move[0])
    if not changes and not moves:
        return ["no verdict changed, and the numbers barely moved"]
    if not changes:
        changes = ["no verdict changed"]
    return changes + [text for _, text in moves[:3]]


def read_trend(folder):
    """The verdicts and new key numbers of every saved update, oldest first.

    A model whose source failed is left out, so the chart shows a gap and not an old value.
    """
    trend = []
    for path in sorted(folder.glob("*.json")):
        update = json.loads(path.read_text(encoding="utf-8"))
        windows = {}
        for w in update["windows"]:
            windows[w["id"]] = {
                "verdict": w["verdict"],
                "models": {
                    name: {key: m[key] for key in ("verdict", "wind", "feels", "snow", "cloud")}
                    for name, m in w["models"].items()
                    if m["status"] == "ok" and update["sources"][name]["ok"]
                },
            }
        trend.append({"at": update["updated_at"], "windows": windows})
    return trend


def pretty(value):
    """JSON with one entry per line, but plain lists on one line, so updates are easy to compare."""
    text = json.dumps(value, ensure_ascii=False, indent=1)
    short = re.sub(r"\[[^\[\]{}\"]*\]", lambda m: " ".join(m[0].split()), text)
    return (short if json.loads(short) == value else text) + "\n"


def update(cfg, data=ROOT / "data", now=None):
    """Fetch, judge and save. Returns the new snapshot, or None once tracking has ended."""
    now = now or datetime.now(UTC)
    if now >= cfg["stop_at"]:
        return None
    latest = data / "latest.json"
    old = json.loads(latest.read_text(encoding="utf-8")) if latest.exists() else None
    old_sources = old["sources"] if old else {}

    def run(name, fetch):
        return refresh(name, fetch, old_sources.get(name), now)

    sources = {}
    for model in cfg["models"]:
        last_good = (old_sources.get(model) or {}).get("data")
        sources[model] = run(model, lambda: fetch_model(cfg, model, last_good))
    sources["station"] = run("station", lambda: fetch_station(cfg))
    sources["temperature"] = run("temperature", lambda: fetch_temperature(cfg, now))
    sources["lifts"] = run("lifts", lambda: fetch_lifts(cfg))

    windows = [judge_window(w, sources, cfg, now) for w in cfg["windows"]]
    advice = recommend(windows)
    advice["changed"] = bool(old) and old["recommendation"]["code"] != advice["code"]
    new = {
        "updated_at": iso(now),
        "previous_at": old["updated_at"] if old else None,
        "stop_at": cfg["stop_at"].isoformat(),
        "stale_after_hours": cfg["stale_after_hours"],
        "recommendation": advice,
        "windows": windows,
        "limits": cfg["limits"],
        "lifts_url": cfg["lifts"]["url"],
        "hours": trip_hours(cfg),
        "sources": sources,
    }
    new["changes"] = describe_changes(old, new)

    history = data / "history"
    history.mkdir(parents=True, exist_ok=True)
    stamp = new["updated_at"].replace(":", "")
    (history / f"{stamp}.json").write_text(pretty(new), encoding="utf-8")
    new["trend"] = read_trend(history)
    fresh = data / "latest.json.new"
    fresh.write_text(pretty(new), encoding="utf-8")
    fresh.replace(latest)
    return new


# ---------------------------------------------------------------- push


def page_url(cfg):
    if cfg["page_url"]:
        return cfg["page_url"]
    owner, _, repo = os.environ.get("GITHUB_REPOSITORY", "").partition("/")
    return f"https://{owner.lower()}.github.io/{repo}/" if repo else None


def build_push(new, cfg, now, scheduled):
    """Four lines at most: the recommendation as the title, then Monday, Tuesday and the change."""
    title, _, extra = new["recommendation"]["text"].partition(". ")

    def line(day):
        parts = []
        for w in new["windows"]:
            if w["day"] != day:
                continue
            text = f"{w['short']} {'over' if w['over'] else w['verdict'] or 'not out yet'}"
            if w["place"] == "summit" and w["range"] and not w["over"]:
                low, high = w["range"]["wind"]
                text += f" {low}\u2013{high} km/h" if low != high else f" {low} km/h"
            parts.append(text)
        return f"{day}: " + ", ".join(parts)

    monday = line("Mon") + (f". {extra}" if extra else "")
    change, *others = new["changes"]
    for other in others:
        if len(change) + len(other) > 90:
            break
        change += ", " + other
    if new["previous_at"]:
        since = datetime.fromisoformat(new["previous_at"]).astimezone(cfg["tz"])
        change = f"Since {since:%H:%M}: {change}"
    failed = [name.upper() for name in cfg["models"] if not new["sources"][name]["ok"]]
    if failed:
        change += f". No new data from {listing(failed)}"
    night = scheduled and now.astimezone(cfg["tz"]).hour < 6
    push = {
        "title": title,
        "message": "\n".join([monday, line("Tue"), change[0].upper() + change[1:]]),
        "priority": 4 if new["recommendation"]["changed"] else 2 if night else 3,
    }
    if page_url(cfg):
        push["click"] = page_url(cfg)
    return push


def send_push(topic, push, tries=4):
    """Post to ntfy.sh. The topic works like a password, so it is never printed."""
    body = json.dumps({"topic": topic, **push}).encode("utf-8")
    headers = {"Content-Type": "application/json", "User-Agent": USER_AGENT}
    for attempt in range(1, tries + 1):
        try:
            request = urllib.request.Request("https://ntfy.sh/", data=body, headers=headers)
            with urllib.request.urlopen(request, timeout=30):
                return
        except OSError as error:
            code = getattr(error, "code", None)
            if attempt == tries or (code and code < 500 and code != 429):
                raise
            time.sleep(15 * attempt)


# ---------------------------------------------------------------- command line


def tell_github(name, value):
    if path := os.environ.get("GITHUB_OUTPUT"):
        with open(path, "a", encoding="utf-8") as out:
            out.write(f"{name}={value}\n")


def main(command):
    cfg = load_config()
    now = datetime.now(UTC)
    if now >= cfg["stop_at"]:
        print("Tracking has ended. Nothing fetched, nothing sent.")
        tell_github("updated", "false")
        return 0
    if command == "update":
        new = update(cfg, now=now)
        tell_github("updated", "true")
        print(new["recommendation"]["text"])
        for w in new["windows"]:
            print(f"  {w['day']} {w['short']}: {w['verdict']}. {w['reason']}")
        print("  Changed: " + "; ".join(new["changes"]))
        return 0
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    if not topic:
        print("::warning::The secret NTFY_TOPIC is not set, so no push was sent.")
        return 0
    new = json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))
    scheduled = os.environ.get("GITHUB_EVENT_NAME") == "schedule"
    try:
        send_push(topic, build_push(new, cfg, now, scheduled))
    except Exception as error:
        print(f"::error::ntfy.sh did not take the push: {short_error(error)}")
        return 1
    print("Push sent.")
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in ("update", "notify"):
        sys.exit(__doc__)
    sys.exit(main(sys.argv[1]))
