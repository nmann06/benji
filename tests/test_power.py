"""hyde's electricity use (benji.panel.power) and the Power page's routes.

Usage: python -m unittest tests.test_power (temp data; sensors are faked, nvidia-smi never runs)
"""

import json
import time
import unittest
from datetime import datetime
from unittest import mock

from benji.panel import power, server
from tests.test_panel import Panel

CONFIG = {**power.DEFAULTS, "prices": dict(power.DEFAULTS["prices"])}
AC_FULL = {"status": "Full", "percent": 100, "watts": 0.0, "ac": True}


def at(*args):
    return datetime(*args).timestamp()


class Prices(unittest.TestCase):
    def test_winter_weekday(self):  # Tue 2026-12-01
        self.assertEqual([power.period(at(2026, 12, 1, h)) for h in (6, 7, 10, 11, 16, 17, 18, 19)],
                         ["off", "on", "on", "mid", "mid", "on", "on", "off"])

    def test_summer_weekday_swaps_on_and_mid(self):  # Wed 2026-07-15
        self.assertEqual([power.period(at(2026, 7, 15, h)) for h in (8, 12, 18, 20)],
                         ["mid", "on", "mid", "off"])

    def test_weekend_is_off_peak(self):  # Sat 2026-12-05
        self.assertEqual(power.period(at(2026, 12, 5, 12)), "off")


class Combine(unittest.TestCase):
    def test_on_the_wall(self):
        r = power.combine(10.0, 14.0, AC_FULL, False, {**CONFIG, "efficiency": 0.8})
        self.assertEqual((r["rest"], r["system"], r["wall"], r["ac"]), (6.0, 30.0, 37.5, True))

    def test_screen_and_charging_add_to_the_wall(self):
        bat = {"status": "Charging", "percent": 50, "watts": 20.0, "ac": True}
        r = power.combine(10.0, 0.0, bat, True, {**CONFIG, "efficiency": 1.0})
        self.assertEqual((r["rest"], r["chg"], r["wall"]), (10.0, 20.0, 40.0))

    def test_on_battery_is_measured_and_takes_nothing_from_the_wall(self):
        bat = {"status": "Discharging", "percent": 80, "watts": 25.0, "ac": False}
        r = power.combine(8.0, 5.0, bat, False, CONFIG)
        self.assertEqual((r["system"], r["rest"], r["wall"], r["measured"], r["ac"]),
                         (25.0, 12.0, 0.0, True, False))

    def test_missing_sensors_count_as_zero(self):
        r = power.combine(None, None, AC_FULL, False, {**CONFIG, "efficiency": 1.0})
        self.assertEqual(r["wall"], 6.0)


class WithData(unittest.TestCase):
    def setUp(self):
        import tempfile
        from pathlib import Path
        tmp = tempfile.TemporaryDirectory(prefix="pw")
        self.addCleanup(tmp.cleanup)
        patcher = mock.patch.object(power.reports, "DATA", Path(tmp.name))
        patcher.start()
        self.addCleanup(patcher.stop)
        power._cache.clear()


class Sampler(WithData):
    def sample(self, t, **kw):
        bat = kw.pop("bat", AC_FULL)
        r = power.combine(kw.pop("cpu", 10.0), kw.pop("gpu", 14.0), bat, kw.pop("screen", False),
                          kw.pop("config", CONFIG))
        r["t"] = t
        return r

    def test_writes_each_minutes_average(self):
        sampler, t0 = power.Sampler(), at(2026, 12, 1, 12, 0)
        for i, cpu in enumerate((10.0, 20.0, 30.0)):
            sampler.add(self.sample(t0 + i * 10, cpu=cpu), CONFIG)
        sampler.add(self.sample(t0 + 60), CONFIG)  # the next minute writes the first
        rows = power._rows("2026-12-01")
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["t"], rows[0]["n"], rows[0]["cpu"], rows[0]["ac"]),
                         (int(t0), 3, 20.0, 1))

    def test_battery_minutes_calibrate_the_rest(self):
        sampler, t0 = power.Sampler(), at(2026, 12, 1, 12, 0)
        bat = {"status": "Discharging", "percent": 80, "watts": 30.0, "ac": False}
        for i in range(4):
            sampler.add(self.sample(t0 + i * 10, cpu=10.0, gpu=5.0, bat=bat), CONFIG)
        sampler.flush(CONFIG)
        config = power.load_config()
        self.assertEqual((config["base_w"], config["base_source"]), (15.0, "measured"))
        for i in range(4):  # later minutes move it a little at a time
            sampler.add(self.sample(t0 + 60 + i * 10, cpu=10.0, gpu=15.0, bat=bat), config)
        sampler.flush(config)
        self.assertEqual(power.load_config()["base_w"], 14.0)

    def test_the_owners_figure_isnt_calibrated_away(self):
        config = power.set_config({"base_w": 9})
        sampler, t0 = power.Sampler(), at(2026, 12, 1, 12, 0)
        bat = {"status": "Discharging", "percent": 80, "watts": 30.0, "ac": False}
        for i in range(4):
            sampler.add(self.sample(t0 + i * 10, bat=bat), config)
        sampler.flush(config)
        self.assertEqual(power.load_config()["base_w"], 9.0)


class History(WithData):
    def write(self, day, rows):
        path = power._dir() / f"{day}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(r) + "\n" for r in rows) + "not json\n")

    def test_energy_cost_and_parts(self):
        on = at(2026, 12, 1, 8, 0)  # on-peak
        off = at(2026, 12, 1, 20, 0)  # off-peak
        row = {"n": 6, "ac": 1, "cpu": 30.0, "gpu": 20.0, "rest": 10.0, "chg": 0.0, "wall": 120.0}
        self.write("2026-12-01", [{**row, "t": on + 60 * i} for i in range(30)]
                   + [{**row, "t": off + 60 * i} for i in range(30)])
        result = power.history(2, CONFIG, now=at(2026, 12, 1, 23, 59))
        today = result["days"][-1]
        self.assertEqual(today["kwh"], 0.12)  # 120 W for an hour
        self.assertAlmostEqual(today["cost"], 0.06 * (18.9 + 9.1) / 100, places=4)
        self.assertEqual(today["parts_kwh"], {"cpu": 0.06, "gpu": 0.04, "rest": 0.02, "chg": 0.0})
        self.assertEqual(result["days"][0]["kwh"], 0.0)
        self.assertEqual(result["summary"]["avg_w"], 120.0)
        self.assertEqual(result["summary"]["kwh_per_month"], 87.6)
        self.assertEqual(len(result["recent"]), 96)
        recent = {datetime.fromtimestamp(b["t"]).hour * 4 + datetime.fromtimestamp(b["t"]).minute // 15:
                  b.get("wall") for b in result["recent"]}
        self.assertEqual((recent[32], recent[33], recent[80], recent[79]), (120.0, 120.0, 120.0, None))

    def test_nothing_recorded(self):
        result = power.history(3, CONFIG)
        self.assertEqual([d["kwh"] for d in result["days"]], [0.0, 0.0, 0.0])
        self.assertIsNone(result["summary"]["cost_per_month"])


class Config(WithData):
    def test_set_and_reject(self):
        config = power.set_config({"on": 20, "efficiency": 0.9})
        self.assertEqual((config["prices"]["on"], config["prices"]["off"], config["efficiency"]),
                         (20.0, 9.1, 0.9))
        self.assertEqual(power.load_config()["prices"]["on"], 20.0)
        for bad in ({"on": "x"}, {"on": -1}, {"efficiency": 2}, {"nope": 1}, {"off": True}):
            with self.assertRaises(ValueError):
                power.set_config(bad)


class Routes(Panel):
    async def test_power(self):
        body = await self.ok(await self.get("/api/power?days=3"))
        self.assertEqual(len(body["days"]), 3)
        self.assertIsNone(body["now"])
        self.assertIn(body["period"], ("off", "mid", "on"))
        self.client.app[server.SAMPLER].latest = {"t": time.time(), "wall": 50.0}
        body = await self.ok(await self.get("/api/power"))
        self.assertEqual(body["now"]["wall"], 50.0)
        await self.failed(await self.get("/api/power?days=x"), 400)
        await self.failed(await self.client.get("/api/power"), 401)

    async def test_config(self):
        body = await self.ok(await self.post("/api/power/config", {"mid": 15}))
        self.assertEqual(body["config"]["prices"]["mid"], 15.0)
        self.assertIn("must be", await self.failed(await self.post("/api/power/config",
                                                                   {"mid": "lots"}), 400))


if __name__ == "__main__":
    unittest.main()
