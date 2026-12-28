# Mountain weather for a two-day trip

A small page that answers one question: is the Zugspitze worth it on Tuesday 5 January 2027?
It updates itself every 6 hours and sends a push after each update. No database, no framework, no paid service.

- `tracker.py` fetches the forecasts, judges four time windows and writes `data/latest.json`
- `index.html` is the whole page and reads that file
- `config.toml` holds every time, place and limit
- `data/history/` keeps every update
- `.github/workflows/update.yml` runs it at 06:17, 12:17, 18:17 and 00:17 Berlin time

The limits are my own planning limits. The resort decides what opens.
Updates and messages stop on 5 January 2027 at 20:00.

## Set up

1. **Settings > Pages > Source:** choose *GitHub Actions*.
2. **Settings > Secrets and variables > Actions:** add a secret named `NTFY_TOPIC` with a long random topic name.
   Anyone who knows the name can read the messages, so keep it out of the code.
3. Install the [ntfy](https://ntfy.sh/) app and subscribe to the same topic.
4. **Actions > Update mountain weather > Run workflow** starts the first update by hand.

## Change a limit

Edit `config.toml`. It counts from the next update, or start one by hand.

## Run it on your computer

Python 3.11 or newer is enough.

```sh
python3 -m unittest            # the tests, without network
python3 tracker.py update      # one update, written to data/
python3 -m http.server         # then open http://localhost:8000
```

## How the forecasts are read

- **Summit:** values at 700 hPa, which is about 3,000 m. The models' 10 m wind is not used, because their ground lies far below the real peak.
- **Feels-like on the summit:** the standard wind chill formula. In Garmisch-Classic it is Open-Meteo's apparent temperature.
- **Rain:** total precipitation minus the water in the snow, because models also count snow showers as showers.
- **Visibility:** only GFS forecasts it. For ECMWF and ICON, cloud at slope height (850 hPa) stands in.
- **If a source fails:** its last good values stay on the page with their age. Lift status shows "unknown" instead.

## Sources

- Forecasts: [Weather data by Open-Meteo.com](https://open-meteo.com/) (CC BY 4.0), from ECMWF IFS, DWD ICON and NOAA GFS
- Summit measurements: [Deutscher Wetterdienst (DWD)](https://www.dwd.de/), read through [Bright Sky](https://brightsky.dev/)
- Lift status: [zugspitze.de](https://zugspitze.de/anlagen), read once per update and only while its robots.txt allows it
