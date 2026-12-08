"""The sunset alert: once a day, SUNSET_ALERT_MINUTES before sunset."""

from datetime import date, datetime, timedelta
from unittest import mock

from benji import proactive
from benji.tools import weather
from benji.tools.clock import TZ


def test_sun_times_kingston():
    rise, sets = weather.sun_times(date(2026, 12, 7))  # Open-Meteo: 7:27 and 16:27
    assert abs(rise - datetime(2026, 12, 7, 7, 27, tzinfo=TZ)) < timedelta(minutes=2)
    assert abs(sets - datetime(2026, 12, 7, 16, 27, tzinfo=TZ)) < timedelta(minutes=2)


def _run(now, state, sky="clear"):
    with mock.patch.object(proactive.notify, "post") as post, \
            mock.patch.object(proactive.notify, "send") as send, \
            mock.patch.object(proactive.notify, "available", return_value=True), \
            mock.patch.object(proactive.dnd, "active", return_value=False), \
            mock.patch.object(proactive.weather, "sky_now", return_value=sky), \
            mock.patch.object(proactive.config, "SUNSET_ALERT_MINUTES", 15):
        proactive.check_sunset(state, now)
    return post, send


def test_once_in_the_window():
    _, sets = weather.sun_times(date(2026, 12, 7))
    state = {}
    post, send = _run(sets - timedelta(minutes=20), state)
    post.assert_not_called()
    post, send = _run(sets - timedelta(minutes=14), state)
    post.assert_called_once()
    assert "the sun sets in 14 minutes" in send.call_args[0][1]
    post, send = _run(sets - timedelta(minutes=13), state)
    post.assert_not_called()  # once a day


def test_late_is_dropped_and_cloud_is_mentioned():
    _, sets = weather.sun_times(date(2026, 12, 7))
    post, _ = _run(sets + timedelta(minutes=1), {})
    post.assert_not_called()
    post, send = _run(sets - timedelta(minutes=10), {}, sky="overcast")
    assert "overcast" in send.call_args[0][1]
