import math
from datetime import date, datetime, timedelta, timezone

import requests

from benji.tools import tool
from benji.tools.clock import TZ

# Kingston, Ontario
LATITUDE, LONGITUDE = 44.23, -76.49

# WMO weather codes used by Open-Meteo, grouped coarsely
CODES = {0: "clear", 1: "mainly clear", 2: "partly cloudy", 3: "overcast", 45: "fog", 48: "fog",
         51: "light drizzle", 53: "drizzle", 55: "heavy drizzle", 56: "freezing drizzle",
         57: "freezing drizzle", 61: "light rain", 63: "rain", 65: "heavy rain",
         66: "freezing rain", 67: "freezing rain", 71: "light snow", 73: "snow",
         75: "heavy snow", 77: "snow grains", 80: "light showers", 81: "showers",
         82: "heavy showers", 85: "snow showers", 86: "heavy snow showers",
         95: "thunderstorm", 96: "thunderstorm with hail", 99: "thunderstorm with hail"}


def sun_times(day=None):
    """(sunrise, sunset) in Kingston on day (today by default), local datetimes, from NOAA's
    approximate solar equations: within a minute or so, and no network needed."""
    day = day or datetime.now(TZ).date()
    n = day.timetuple().tm_yday
    g = 2 * math.pi / 365 * (n - 1)  # fractional year at noon, near enough for times of day
    eqtime = 229.18 * (0.000075 + 0.001868 * math.cos(g) - 0.032077 * math.sin(g)
                       - 0.014615 * math.cos(2 * g) - 0.040849 * math.sin(2 * g))
    decl = (0.006918 - 0.399912 * math.cos(g) + 0.070257 * math.sin(g) - 0.006758 * math.cos(2 * g)
            + 0.000907 * math.sin(2 * g) - 0.002697 * math.cos(3 * g) + 0.00148 * math.sin(3 * g))
    lat = math.radians(LATITUDE)
    ha = math.degrees(math.acos(math.cos(math.radians(90.833)) / (math.cos(lat) * math.cos(decl))
                                - math.tan(lat) * math.tan(decl)))
    midnight = datetime.combine(day, datetime.min.time(), timezone.utc)
    at = lambda minutes: (midnight + timedelta(minutes=minutes)).astimezone(TZ)  # noqa: E731
    return at(720 - 4 * (LONGITUDE + ha) - eqtime), at(720 - 4 * (LONGITUDE - ha) - eqtime)


def sky_now():
    """The sky right now in a word or two ('clear', 'overcast'), or None if it can't be had."""
    try:
        r = requests.get("https://api.open-meteo.com/v1/forecast", timeout=10, params={
            "latitude": LATITUDE, "longitude": LONGITUDE, "current": "weather_code"})
        r.raise_for_status()
        return CODES.get(r.json()["current"]["weather_code"])
    except Exception:
        return None


@tool("Current weather and today's forecast for Kingston, Ontario (metric).")
def get_weather():
    r = requests.get("https://api.open-meteo.com/v1/forecast", timeout=10, params={
        "latitude": LATITUDE, "longitude": LONGITUDE, "timezone": "America/Toronto",
        "forecast_days": 1,
        "current": "temperature_2m,apparent_temperature,weather_code,wind_speed_10m",
        "daily": "temperature_2m_max,temperature_2m_min,precipitation_probability_max,weather_code",
    })
    r.raise_for_status()
    cur, day = r.json()["current"], r.json()["daily"]
    rise, sets = sun_times()
    return {
        "now": f"{CODES.get(cur['weather_code'], 'unknown')}, {cur['temperature_2m']}°C "
               f"(feels like {cur['apparent_temperature']}°C), wind {cur['wind_speed_10m']} km/h",
        "today": f"{CODES.get(day['weather_code'][0], 'unknown')}, high {day['temperature_2m_max'][0]}°C, "
                 f"low {day['temperature_2m_min'][0]}°C, "
                 f"{day['precipitation_probability_max'][0]}% chance of precipitation",
        "sun": f"sunrise {rise:%-I:%M %p}, sunset {sets:%-I:%M %p}",
    }
