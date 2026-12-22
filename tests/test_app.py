"""Run with: python3 -m unittest discover -s tests"""
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import app  # noqa: E402

MSK = timezone(timedelta(hours=3))
KEY = "A" * 33 + "peerAAAAA="
ID = KEY[-10:]


def msk(day, hour, minute=0):
    return int(datetime(2026, 1, day, hour, minute, tzinfo=MSK).timestamp())


class AppTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.now = msk(10, 12)
        for p in (mock.patch.object(app, "DB_PATH", os.path.join(tmp.name, "h.db")),
                  mock.patch.object(app, "time", SimpleNamespace(time=lambda: self.now)),
                  mock.patch.multiple(app, _names={}, _prev={}, _hist={},
                                      _session={}, _speed_hist={})):
            p.start()
            self.addCleanup(p.stop)
        app.init_db()

    def add(self, ts, down, up=0, bps=0, state="online", valid=1, key=KEY):
        with sqlite3.connect(app.DB_PATH) as con:
            con.execute("INSERT INTO peer_history VALUES (?,?,?,?,?,?,?,?)",
                        (key, ts, 0, bps, up, down, state, valid))
            con.execute("INSERT OR IGNORE INTO peer_names VALUES (?, 'phone')", (key,))


class DailyTotals(AppTest):
    def test_cycle_starts_at_six_moscow_time(self):
        self.assertEqual(app.cycle_start(msk(10, 6), 6), msk(10, 6))
        self.assertEqual(app.cycle_start(msk(10, 6) - 1, 6), msk(9, 6))
        self.assertEqual(app.cycle_start(msk(10, 0, 30), 6), msk(9, 6))
        self.assertEqual(app.cycle_start(msk(10, 23, 59), 6), msk(10, 6))

    def test_sums_differences(self):
        for minute, (down, up) in enumerate([(1000, 10), (1500, 30), (1700, 30)]):
            self.add(msk(10, 7, minute), down, up)
        self.assertEqual(app.get_daily_totals(), {ID: {"down": 700, "up": 20}})

    def test_counter_reset_counts_new_value(self):
        for minute, down in enumerate([1000, 1500, 200, 300]):
            self.add(msk(10, 7, minute), down)
        self.assertEqual(app.get_daily_totals()[ID]["down"], 500 + 200 + 100)

    def test_ignores_previous_cycle_and_invalid_rows(self):
        self.add(msk(10, 5, 59), 100)
        self.add(msk(10, 6), 1000)
        self.add(msk(10, 6, 1), 9999, valid=0)
        self.add(msk(10, 6, 2), 1200)
        self.assertEqual(app.get_daily_totals()[ID]["down"], 200)

    def test_matches_minute_history(self):
        for minute, down in enumerate([5, 80, 20, 20, 400]):
            self.add(msk(10, 8, minute * 3), down, down // 2)
        rows = app.get_history(ID, cycle_hour=6)
        self.assertEqual(app.get_daily_totals()[ID],
                         {"down": sum(r["download_bytes"] for r in rows),
                          "up": sum(r["upload_bytes"] for r in rows)})


class CombinedGraph(AppTest):
    def data(self, interval=600):
        return app.get_combined_history(24, interval)["peers"][ID]["data"]

    def test_values_are_kilobytes_per_second(self):
        self.add(msk(10, 10), 0, bps=1_000_000)
        self.assertEqual(self.data(), [[msk(10, 10) * 1000, 1000.0]])

    def test_offline_period_is_one_gap(self):
        self.add(msk(10, 10), 0, bps=1000)
        for minute in range(1, 30):
            self.add(msk(10, 10, minute), 0, state="offline")
        self.add(msk(10, 10, 30), 0, bps=2000)
        self.assertEqual([v for _, v in self.data()], [1.0, None, 2.0])

    def test_missing_minutes_break_the_line(self):
        self.add(msk(10, 10), 0, bps=1000)
        self.add(msk(10, 10, 5), 0, bps=1000)
        self.assertEqual([v for _, v in self.data()], [1.0, None, 1.0])


class Collector(AppTest):
    def dump(self, rx, tx):
        line = [KEY, "psk", "95.78.199.12:5555", "10.8.1.2/32",
                str(int(self.now) - 5), str(rx), str(tx), "25"]
        return SimpleNamespace(returncode=0, stderr="",
                               stdout="iface\tx\n" + "\t".join(line) + "\n")

    def test_speed_and_counter_reset(self):
        speeds = []
        for rx, tx in [(0, 0), (200, 4000), (0, 100)]:
            with mock.patch.object(app, "run", return_value=self.dump(rx, tx)):
                app.sample()
            speeds.append(app._hist[KEY][-1])
            self.now += 2
        self.assertEqual(speeds, [[0, 0], [100, 2000], [0, 0]])

    def test_placeholder_does_not_replace_saved_name(self):
        with mock.patch.object(app, "run", return_value=self.dump(1, 1)):
            app._names = {KEY: "phone"}
            app.store_minute_bucket(self.now, app.sample())
            app._names = {}
            app.store_minute_bucket(self.now, app.sample())
        self.assertEqual(app.get_all_names(), {KEY: "phone"})

    def test_unreadable_names_are_reported(self):
        for result in (SimpleNamespace(returncode=1, stdout=""),
                       SimpleNamespace(returncode=0, stdout="not json")):
            with mock.patch.object(app, "run", return_value=result):
                self.assertIsNone(app.load_names())


class MaskEndpoint(unittest.TestCase):
    def test_mask(self):
        for endpoint, masked in [
                ("95.78.199.12:5555", "95.78.199.x"),
                ("[2001:db8:1:2:3:4:5:6]:5555", "2001:db8:1:x"),
                ("[2001:db8::6]:5555", "2001:db8:0:x"),
                ("[::ffff:95.78.199.12]:5555", "95.78.199.x"),
                (None, None)]:
            self.assertEqual(app.mask_endpoint(endpoint), masked)


class Http(AppTest):
    def setUp(self):
        super().setUp()
        srv = app.ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
        srv.daemon_threads = True
        self.url = f"http://127.0.0.1:{srv.server_port}"
        threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01},
                         daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

    def test_routes(self):
        self.add(msk(10, 7), 100)
        self.add(msk(10, 7, 1), 150)
        with urllib.request.urlopen(self.url + "/api/daily", timeout=5) as r:
            self.assertEqual(json.load(r), {ID: {"down": 50, "up": 0}})
        with urllib.request.urlopen(self.url + "/api/state", timeout=5) as r:
            self.assertIn("peers", json.load(r))
        with self.assertRaises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(self.url + "/nope", timeout=5)
        self.assertEqual(e.exception.code, 404)
        e.exception.close()


class Deploy(unittest.TestCase):
    def test_rollback_without_backups_explains_the_failure(self):
        for make_dir in (False, True):
            with tempfile.TemporaryDirectory() as d:
                open(os.path.join(d, "app.py"), "w").close()
                if make_dir:
                    os.mkdir(os.path.join(d, "backups"))
                r = subprocess.run(["bash", os.path.join(ROOT, "deploy.sh"), "--rollback"],
                                   env={**os.environ, "AWG_DASH_DIR": d},
                                   capture_output=True, text=True, timeout=30)
                self.assertEqual(r.returncode, 1)
                self.assertIn("нет копий", r.stderr)


class Page(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_page_script(self):
        r = subprocess.run(["node", os.path.join(ROOT, "tests", "page_test.js")],
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)


if __name__ == "__main__":
    unittest.main()
