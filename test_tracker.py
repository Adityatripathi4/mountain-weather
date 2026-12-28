"""Run with: python3 -m unittest

No test touches the network or the real data folder.
"""

import contextlib
import io
import json
import os
import tempfile
import unittest
import urllib.error
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

import tracker

CFG = tracker.load_config()
HOURS = tracker.trip_hours(CFG)
LATE_DECEMBER = datetime.fromisoformat("2026-12-30T12:17:00+01:00")
EVERYTHING_UNTIL = len(HOURS)

CALM = {"wind": 20, "temp": -10, "humidity": 40, "cloud": 0, "snow": 0}
FINE = {
    "temp": -4,
    "feels": -8,
    "gust": 20,
    "snow": 0,
    "precip": 0,
    "cloud": 20,
    "visibility": 20000,
    "cloud_here": 0,
}

RESORT_PAGE = """
<section aria-labelledby="facilities-zugspitze">
 <section class="status-group" aria-labelledby="facilities-zugspitze zugspitze-lifts"><ul>
  <li class="status-list__row"><span class="status-list__dot"></span><div>
    <div class="status-list__name"><span class="icon"></span>Seilbahn Zugspitze
    </div><div class="status-list__area">Pendelbahn</div></div>
    <div class="status-list__status"><div class="status-list__time"><span>geöffnet, </span>08:30 – 16:45 Uhr</div></div></li>
  <li class="status-list__row"><div class="status-list__name">Gletscherbahn</div>
    <div class="status-list__status"><div class="status-list__note">geschlossen</div></div></li>
 </ul></section>
 <section class="status-group" aria-labelledby="facilities-zugspitze zugspitze-slopes"><ul>
  <li class="status-list__row"><div class="status-list__name">Super-G</div><div class="status-list__status">geöffnet</div></li>
 </ul></section>
</section>
<section class="status-group" aria-labelledby="facilities-garmisch-classic garmisch-classic-lifts"><ul>
  <li class="status-list__row"><div class="status-list__name">Übungslift</div>
    <div class="status-list__status">geöffnet, 08:45 – 16:00 Uhr</div></li>
</ul></section>
"""


def forecast(summit=None, slope=None, until=EVERYTHING_UNTIL):
    """Calm, clear and dry at every hour. `summit` and `slope` change single values, by hour if a dict."""
    made = {}
    for place, base, changes in (("summit", CALM, summit), ("slope", FINE, slope)):
        series = {}
        for name, value in (base | (changes or {})).items():
            by_hour = value if isinstance(value, dict) else {}
            usual = base[name] if isinstance(value, dict) else value
            values = [by_hour.get(hour, usual) for hour in HOURS]
            series[name] = [v if i < until else None for i, v in enumerate(values)]
        made[place] = series
    return made


def window(name):
    return next(w for w in CFG["windows"] if w["id"] == name)


def judged(name, now=LATE_DECEMBER, **forecasts):
    """One window, judged from the given forecasts. A model that is not given has no data."""
    sources = {model: {"data": forecasts.get(model)} for model in CFG["models"]}
    return tracker.judge_window(window(name), sources, CFG, now)


def summit_verdict(**changes):
    return judged("tue_summit", gfs=forecast(summit=changes))["verdict"]


def slope_verdict(**changes):
    return judged("mon_lesson", gfs=forecast(slope=changes))["verdict"]


class Rules(unittest.TestCase):
    def test_wind_chill_matches_the_published_table(self):
        for temp, wind, expected in ((0, 40, -7), (-10, 20, -18), (-20, 30, -33), (-30, 60, -50)):
            self.assertEqual(round(tracker.wind_chill(temp, wind)), expected)
        self.assertEqual(tracker.wind_chill(-10, 3), -10)

    def test_summit_wind_limits(self):
        for wind, verdict in ((30, "GOOD"), (31, "MAYBE"), (40, "MAYBE"), (41, "BAD")):
            self.assertEqual(summit_verdict(wind=wind), verdict, wind)

    def test_one_windy_hour_is_enough(self):
        self.assertEqual(summit_verdict(wind={"2027-01-05T10:00": 45}), "BAD")
        self.assertEqual(summit_verdict(wind={"2027-01-05T15:00": 45}), "GOOD")  # after the window

    def test_summit_in_cloud(self):
        # Tuesday's window has seven hourly values, 08:00 to 14:00.
        hours = [f"2027-01-05T{hour:02d}:00" for hour in range(8, 15)]
        self.assertEqual(summit_verdict(cloud=dict.fromkeys(hours[:3], 80)), "MAYBE")
        self.assertEqual(summit_verdict(cloud=dict.fromkeys(hours[:4], 80)), "BAD")
        self.assertEqual(summit_verdict(humidity=98), "BAD")
        self.assertEqual(summit_verdict(snow=0.5), "BAD")

    def test_exactly_half_in_cloud_is_not_most_of_the_window(self):
        # Monday's window has four hourly values, 08:00 to 11:00.
        hours = [f"2027-01-04T{hour:02d}:00" for hour in range(8, 12)]
        for count, verdict in ((2, "MAYBE"), (3, "BAD")):
            cloudy = forecast(summit={"cloud": dict.fromkeys(hours[:count], 80)})
            self.assertEqual(judged("mon_summit", gfs=cloudy)["verdict"], verdict)

    def test_slope_limits(self):
        cases = (
            ({}, "GOOD"),
            ({"gust": 60}, "GOOD"),
            ({"gust": 61}, "BAD"),
            ({"feels": -15}, "GOOD"),
            ({"feels": -16}, "MAYBE"),
            ({"visibility": 1000}, "GOOD"),
            ({"visibility": 900}, "MAYBE"),
            ({"snow": 0.1, "precip": 0.15}, "MAYBE"),
            ({"snow": 1.0, "precip": 1.43}, "BAD"),
            ({"precip": 0.3}, "BAD"),  # rain
        )
        for changes, verdict in cases:
            self.assertEqual(slope_verdict(**changes), verdict, changes)

    def test_much_snow_over_a_long_window_is_heavy(self):
        steady = forecast(slope={"snow": 0.8, "precip": 1.15})  # 7 hours, 5.6 cm
        self.assertEqual(judged("tue_practice", gfs=steady)["verdict"], "BAD")

    def test_snow_showers_are_not_rain(self):
        # GFS on 5 January: 0.5 mm of precipitation that is all snow.
        self.assertEqual(slope_verdict(snow=0.35, precip=0.5), "MAYBE")

    def test_snow_before_the_window_does_not_count(self):
        # The value stamped 13:00 fell between 12:00 and 13:00, before the lesson.
        early = {"2027-01-04T13:00": 3.0}
        self.assertEqual(slope_verdict(snow=early, precip={"2027-01-04T13:00": 4.3}), "GOOD")

    def test_cloud_stands_in_only_where_visibility_is_missing(self):
        self.assertEqual(slope_verdict(visibility=None, cloud_here=80), "MAYBE")
        self.assertEqual(slope_verdict(visibility=None, cloud_here=20), "GOOD")
        self.assertEqual(slope_verdict(visibility=20000, cloud_here=80), "GOOD")

    def test_models_that_disagree_give_maybe_and_a_range(self):
        w = judged("tue_summit", ecmwf=forecast(), gfs=forecast(summit={"wind": 55}))
        self.assertEqual((w["verdict"], w["agree"]), ("MAYBE", False))
        self.assertEqual(w["range"]["wind"], [20, 55])
        self.assertIn("ECMWF GOOD", w["reason"])
        self.assertIn("GFS BAD (wind up to 55 km/h)", w["reason"])


class MissingModelData(unittest.TestCase):
    def test_a_model_that_does_not_reach_the_window_is_not_out_yet(self):
        sources = {"ecmwf": forecast(), "icon": forecast(until=26), "gfs": forecast()}
        self.assertEqual(judged("mon_summit", **sources)["models"]["icon"]["status"], "ok")
        tuesday = judged("tue_summit", **sources)
        self.assertEqual(tuesday["models"]["icon"], {"status": "not out yet"})
        self.assertEqual((tuesday["verdict"], tuesday["agree"]), ("GOOD", True))

    def test_a_half_covered_window_is_not_out_yet(self):
        noon = forecast(until=HOURS.index("2027-01-05T12:00"))
        self.assertEqual(judged("tue_summit", icon=noon)["models"]["icon"]["status"], "not out yet")

    def test_no_model_means_no_verdict_and_no_numbers(self):
        w = judged("tue_summit")
        self.assertEqual((w["verdict"], w["agree"], w["range"]), (None, None, {}))

    def test_fewer_than_two_models_is_too_early(self):
        for given in ({}, {"ecmwf": forecast()}, {"ecmwf": forecast(), "icon": forecast(until=26)}):
            windows = [judged(w["id"], **given) for w in CFG["windows"]]
            self.assertEqual(tracker.recommend(windows)["text"], "Too early to call")


class Recommendation(unittest.TestCase):
    def advice(self, monday_wind, tuesday_wind, now=LATE_DECEMBER):
        wind = {h: monday_wind if h < "2027-01-05" else tuesday_wind for h in HOURS}
        both = {"ecmwf": forecast(summit={"wind": wind}), "gfs": forecast(summit={"wind": wind})}
        return tracker.recommend([judged(w["id"], now, **both) for w in CFG["windows"]])

    def test_the_four_texts(self):
        keep = "Keep the plan: Zugspitze on Tuesday"
        monday = "Go up Monday morning, before the lesson. This uses both ticket days"
        skip = "Skip the Zugspitze, practise on Tuesday"
        cases = ((20, 20, keep), (20, 35, keep), (20, 50, monday), (35, 50, skip), (50, 50, skip))
        for monday_wind, tuesday_wind, text in cases:
            self.assertEqual(self.advice(monday_wind, tuesday_wind)["text"], text)

    def test_monday_morning_is_no_option_once_it_has_passed(self):
        monday_noon = datetime.fromisoformat("2027-01-04T12:17:00+01:00")
        self.assertEqual(self.advice(20, 50, monday_noon)["code"], "skip")

    def test_last_update_on_tuesday_evening(self):
        evening = datetime.fromisoformat("2027-01-05T18:17:00+01:00")
        self.assertEqual(self.advice(20, 20, evening)["code"], "over")


class Updates(unittest.TestCase):
    """Whole updates in a temporary folder, with every source replaced by a stand-in."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.data = Path(folder.name)
        self.now = LATE_DECEMBER
        self.answers = {
            "ecmwf": forecast(),
            "icon": forecast(),
            "gfs": forecast(),
            "station": {"wind": 30, "at": "2026-12-30T11:00:00Z"},
            "temperature": {"temp": -8.0, "feels": -18.0, "at": "2026-12-30T11:00:00Z"},
            "lifts": [{"title": "Zugspitze", "open": 7, "total": 8, "lifts": []}],
        }
        for name in ("fetch_station", "fetch_temperature", "fetch_lifts"):
            source = name.removeprefix("fetch_")
            self.replace(name, lambda *_, source=source: self.answer(source))
        self.replace("fetch_model", lambda cfg, model, previous=None: self.answer(model))

    def replace(self, name, stand_in):
        patch = mock.patch.object(tracker, name, stand_in)
        patch.start()
        self.addCleanup(patch.stop)

    def answer(self, source):
        if isinstance(self.answers[source], Exception):
            raise self.answers[source]
        return self.answers[source]

    def update(self, hours_later=0):
        self.now += timedelta(hours=hours_later)
        with contextlib.redirect_stdout(io.StringIO()):
            return tracker.update(CFG, self.data, self.now)

    def push(self, new, scheduled=True):
        return tracker.build_push(new, CFG, self.now, scheduled)

    # A source being down

    def test_a_failed_model_keeps_its_last_good_values_and_their_age(self):
        first = self.update()
        self.answers["gfs"] = TimeoutError()
        for _ in range(2):  # the age must not reset when it fails twice
            second = self.update(hours_later=6)
        gfs = second["sources"]["gfs"]
        self.assertFalse(gfs["ok"])
        self.assertEqual(gfs["error"], "no answer")
        self.assertEqual(gfs["fetched_at"], first["updated_at"])
        self.assertEqual(gfs["data"], first["sources"]["gfs"]["data"])
        self.assertEqual(second["windows"][2]["models"]["gfs"]["wind"], 20)
        self.assertTrue(second["sources"]["ecmwf"]["ok"])
        self.assertIn("No new data from GFS", self.push(second)["message"])
        shown = ["gfs" in update["windows"]["tue_summit"]["models"] for update in second["trend"]]
        self.assertEqual(shown, [True, False, False])  # a gap in the chart, not an old value

    def test_everything_down_still_gives_an_update_with_old_values(self):
        first = self.update()
        self.answers = dict.fromkeys(self.answers, urllib.error.URLError("offline"))
        second = self.update(hours_later=6)
        self.assertEqual(second["recommendation"]["text"], first["recommendation"]["text"])
        for source in second["sources"].values():
            self.assertFalse(source["ok"])
            self.assertEqual(source["fetched_at"], first["updated_at"])

    def test_a_source_that_never_worked_has_no_numbers(self):
        self.answers = dict.fromkeys(self.answers, TimeoutError())
        new = self.update()
        self.assertEqual(new["recommendation"]["text"], "Too early to call")
        for source in new["sources"].values():
            self.assertIsNone(source["data"])
            self.assertIsNone(source["fetched_at"])
        for w in new["windows"]:
            self.assertIsNone(w["verdict"])
            self.assertEqual({m["status"] for m in w["models"].values()}, {"no data"})

    # A changed recommendation

    def test_a_changed_recommendation_is_urgent_and_says_what_it_was(self):
        self.update()
        for model in ("ecmwf", "icon", "gfs"):
            self.answers[model] = forecast(summit={"wind": 50})
        new = self.update(hours_later=6)
        self.assertTrue(new["recommendation"]["changed"])
        self.assertIn("Keep the plan: Zugspitze on Tuesday", new["changes"][0])
        push = self.push(new)
        self.assertEqual(push["title"], "Skip the Zugspitze, practise on Tuesday")
        self.assertEqual(push["priority"], 4)
        self.assertIn("Tue: summit BAD 50 km/h, practice GOOD", push["message"])

    def test_changes_name_new_models_verdicts_and_big_moves(self):
        self.answers["icon"] = forecast(until=26)
        self.update()
        self.answers["icon"] = forecast()
        self.answers["gfs"] = forecast(summit={"wind": 38})
        changes = self.update(hours_later=6)["changes"]
        self.assertIn("Tue summit GOOD \u2192 MAYBE", changes)
        self.assertIn("ICON now covers Tue summit", changes)
        self.assertIn("Tue summit wind 20 \u2192 38 km/h (GFS)", changes)

    def test_priority_is_normal_by_day_and_low_at_night(self):
        self.update()
        new = self.update(hours_later=6)
        self.assertFalse(new["recommendation"]["changed"])
        self.assertEqual(self.push(new)["priority"], 3)
        night = self.update(hours_later=6)  # 00:17
        self.assertEqual(self.push(night)["priority"], 2)
        self.assertEqual(self.push(night, scheduled=False)["priority"], 3)
        night["recommendation"]["changed"] = True
        self.assertEqual(self.push(night)["priority"], 4)

    def test_the_push_never_has_more_than_four_lines(self):
        self.update()
        for summit_wind in ({h: 20 if h < "2027-01-05" else 50 for h in HOURS}, 35, 50, 20):
            for model in ("ecmwf", "gfs"):
                self.answers[model] = forecast(summit={"wind": summit_wind})
            self.answers["icon"] = TimeoutError()
            push = self.push(self.update(hours_later=6))
            lines = [push["title"], *push["message"].splitlines()]
            self.assertEqual(len(lines), 4, lines)
            self.assertLess(max(map(len, lines)), 170, lines)

    def test_both_ticket_days_are_mentioned_in_the_push(self):
        for model in ("ecmwf", "icon", "gfs"):
            by_day = {h: 20 if h < "2027-01-05" else 50 for h in HOURS}
            self.answers[model] = forecast(summit={"wind": by_day})
        push = self.push(self.update())
        self.assertEqual(push["title"], "Go up Monday morning, before the lesson")
        self.assertIn("This uses both ticket days", push["message"])

    # The stop date

    def test_the_last_minute_still_updates_and_the_next_does_not(self):
        self.now = CFG["stop_at"] - timedelta(minutes=1)
        self.assertIsNotNone(self.update())
        before = sorted(self.data.rglob("*.json"))
        self.answers = dict.fromkeys(self.answers, AssertionError("must not be read"))
        self.now = CFG["stop_at"]
        self.assertIsNone(self.update())
        self.assertEqual(sorted(self.data.rglob("*.json")), before)

    # Saved files

    def test_every_update_is_kept_and_shown_in_the_trend(self):
        times = [self.update(hours_later=6)["updated_at"] for _ in range(3)]
        saved = sorted((self.data / "history").glob("*.json"))
        self.assertEqual(len(saved), 3)
        latest = json.loads((self.data / "latest.json").read_text(encoding="utf-8"))
        self.assertEqual([t["at"] for t in latest["trend"]], times)
        self.assertEqual(latest["previous_at"], times[1])


class Sources(unittest.TestCase):
    """Reading each source, with `get` answering from a dictionary."""

    def serve(self, pages):
        self.asked = []

        def get(url, tries=3):
            self.asked.append(url)
            answer = next(page for start, page in pages.items() if url.startswith(start))
            if isinstance(answer, Exception):
                raise answer
            return answer if isinstance(answer, str) else json.dumps(answer)

        patch = mock.patch.object(tracker, "get", get)
        patch.start()
        self.addCleanup(patch.stop)

    def open_meteo(self, made):
        names = {"summit": tracker.SUMMIT, "slope": tracker.SLOPE}
        return [
            {"hourly": {"time": HOURS} | {names[p][k]: v for k, v in made[p].items()}}
            for p in ("summit", "slope")
        ]

    def test_a_forecast_is_read_for_both_places_in_one_request(self):
        self.serve({"https://api.open-meteo.com/": self.open_meteo(forecast())})
        self.assertEqual(tracker.fetch_model(CFG, "icon"), forecast())
        self.assertEqual(len(self.asked), 1)
        self.assertIn("models=dwd_icon_seamless", self.asked[0])
        self.assertNotIn("wind_speed_10m", self.asked[0])

    def test_an_answer_with_fewer_hours_than_before_is_refused(self):
        self.serve({"https://api.open-meteo.com/": self.open_meteo(forecast(until=30))})
        with self.assertRaises(tracker.SourceError):
            tracker.fetch_model(CFG, "gfs", previous=forecast())

    def station(self, name="Zugspitze", height=2956.0):
        reading = {"source_id": 7, "timestamp": "2026-12-28T20:30:00+00:00", "wind_speed_10": 31.7}
        reading |= {"wind_gust_speed_10": 60.1, "visibility": 113, "cloud_cover": 100}
        reading |= {"condition": "snow", "temperature": None}
        return {"weather": reading, "sources": [{"id": 7, "station_name": name, "height": height}]}

    def test_only_the_summit_station_is_accepted(self):
        self.serve({"https://api.brightsky.dev/current_weather": self.station()})
        self.assertEqual(tracker.fetch_station(CFG)["wind"], 31.7)
        for name, height in (("Garmisch-Partenkirchen", 719.0), ("Zugspitze", 2600.0)):
            self.serve({"https://api.brightsky.dev/current_weather": self.station(name, height)})
            with self.assertRaises(tracker.SourceError):
                tracker.fetch_station(CFG)

    def test_a_forecast_row_never_passes_as_a_measured_temperature(self):
        def row(source, hour, temp):
            stamp = f"2026-12-28T{hour}:00:00+00:00"
            return {"source_id": source, "timestamp": stamp, "temperature": temp, "wind_speed": 37}

        kinds = [{"id": 1, "observation_type": "current"}, {"id": 2, "observation_type": "forecast"}]
        rows = [row(1, 19, -7.9), row(1, 20, -8.0), row(1, 21, None), row(2, 22, -8.3)]
        self.serve({"https://api.brightsky.dev/weather": {"weather": rows, "sources": kinds}})
        reading = tracker.fetch_temperature(CFG, LATE_DECEMBER)
        self.assertEqual((reading["temp"], reading["at"]), (-8.0, "2026-12-28T20:00:00Z"))

    def test_lifts_are_read_once(self):
        self.serve({"https://zugspitze.de/robots.txt": "User-agent: *\nDisallow:\n", "https://zugspitze.de/anlagen": RESORT_PAGE})
        zugspitze, garmisch = tracker.fetch_lifts(CFG)
        self.assertEqual((zugspitze["open"], zugspitze["total"]), (1, 2))  # slopes are not lifts
        states = {lift["name"]: (lift["state"], lift["hours"]) for lift in zugspitze["lifts"]}
        self.assertEqual(states["Seilbahn Zugspitze"], ("open", "08:30\u201316:45"))
        self.assertEqual(states["Gletscherbahn"], ("closed", None))
        self.assertEqual(states["Zahnradbahn"], ("unknown", None))  # not on this page
        self.assertEqual(garmisch["open"], 1)
        self.assertEqual(self.asked.count("https://zugspitze.de/anlagen"), 1)

    def test_robots_txt_is_respected(self):
        self.serve({"https://zugspitze.de/robots.txt": "User-agent: *\nDisallow: /anlagen\n"})
        with self.assertRaises(tracker.SourceError):
            tracker.fetch_lifts(CFG)
        self.assertEqual(self.asked, ["https://zugspitze.de/robots.txt"])

    def test_a_new_page_layout_gives_unknown_and_not_a_wrong_status(self):
        self.serve({"https://zugspitze.de/robots.txt": "", "https://zugspitze.de/anlagen": "<p>Neu</p>"})
        with self.assertRaises(tracker.SourceError):
            tracker.fetch_lifts(CFG)


class Sending(unittest.TestCase):
    TOPIC = "test-topic-that-must-stay-secret"

    def notify(self, answer=None, stop_at=None, topic=TOPIC):
        """Run the notify command. Returns its exit code, its output and what was posted."""
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        windows = [judged(w["id"], ecmwf=forecast(), gfs=forecast()) for w in CFG["windows"]]
        latest = {
            "previous_at": None,
            "changes": ["first update, nothing to compare with yet"],
            "recommendation": tracker.recommend(windows) | {"changed": False},
            "windows": windows,
            "sources": {name: {"ok": True} for name in CFG["models"]},
        }
        (Path(folder.name) / "data").mkdir()
        (Path(folder.name) / "data" / "latest.json").write_text(json.dumps(latest))
        posted, out = [], io.StringIO()

        def urlopen(request, timeout):
            posted.append(json.loads(request.data))
            if answer:
                raise answer
            return contextlib.nullcontext()

        future = datetime.now(tracker.UTC) + timedelta(days=1)
        environment = {"NTFY_TOPIC": topic, "GITHUB_REPOSITORY": "Someone/some-repo"}
        with (
            mock.patch.object(tracker, "ROOT", Path(folder.name)),
            mock.patch.object(tracker, "load_config", lambda: CFG | {"stop_at": stop_at or future}),
            mock.patch.object(tracker.urllib.request, "urlopen", urlopen),
            mock.patch.object(tracker.time, "sleep"),
            mock.patch.dict(os.environ, environment),
            contextlib.redirect_stdout(out),
        ):
            return tracker.main("notify"), out.getvalue(), posted

    def test_tapping_the_push_opens_the_page(self):
        code, _, posted = self.notify()
        self.assertEqual(code, 0)
        self.assertEqual(posted[0]["click"], "https://someone.github.io/some-repo/")
        self.assertEqual(posted[0]["title"], "Keep the plan: Zugspitze on Tuesday")

    def test_nothing_is_sent_after_the_stop_date(self):
        code, out, posted = self.notify(stop_at=datetime.now(tracker.UTC))
        self.assertEqual((code, posted), (0, []))
        self.assertIn("ended", out)

    def test_the_topic_is_never_printed(self):
        refused = urllib.error.HTTPError(f"https://ntfy.sh/{self.TOPIC}", 403, self.TOPIC, {}, None)
        self.addCleanup(refused.close)
        code, out, posted = self.notify(answer=refused)
        self.assertEqual((code, len(posted)), (1, 1))  # a refusal is not tried again
        self.assertIn("HTTP 403", out)
        self.assertNotIn(self.TOPIC, out)

    def test_a_missing_secret_is_reported(self):
        code, out, posted = self.notify(topic="")
        self.assertEqual((code, posted), (0, []))
        self.assertIn("NTFY_TOPIC is not set", out)


if __name__ == "__main__":
    unittest.main()
