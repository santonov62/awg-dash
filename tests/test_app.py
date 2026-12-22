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


class Traffic(AppTest):
    def traffic(self, period="today"):
        """Count the days around now from the minute samples, then read a period."""
        app.init_db()
        return app.get_traffic(period)["peers"]

    def add_day(self, day, down, up=0):
        with sqlite3.connect(app.DB_PATH) as con:
            con.execute("INSERT INTO daily_traffic VALUES (?,?,?,?)", (KEY, day, down, up))

    def test_cycle_starts_at_six_moscow_time(self):
        self.assertEqual(app.cycle_start(msk(10, 6), 6), msk(10, 6))
        self.assertEqual(app.cycle_start(msk(10, 6) - 1, 6), msk(9, 6))
        self.assertEqual(app.cycle_start(msk(10, 0, 30), 6), msk(9, 6))
        self.assertEqual(app.cycle_start(msk(10, 23, 59), 6), msk(10, 6))

    def test_sums_differences(self):
        for minute, (down, up) in enumerate([(1000, 10), (1500, 30), (1700, 30)]):
            self.add(msk(10, 7, minute), down, up)
        self.assertEqual(self.traffic(), {ID: {"down": 700, "up": 20}})

    def test_counter_reset_counts_new_value(self):
        for minute, down in enumerate([1000, 1500, 200, 300]):
            self.add(msk(10, 7, minute), down)
        self.assertEqual(self.traffic()[ID]["down"], 500 + 200 + 100)

    def test_days_share_no_traffic_and_lose_none(self):
        self.add(msk(10, 5, 58), 40)
        self.add(msk(10, 5, 59), 100)
        self.add(msk(10, 6), 1000)
        self.add(msk(10, 6, 1), 9999, valid=0)
        self.add(msk(10, 6, 2), 1200)
        self.assertEqual(self.traffic()[ID]["down"], 1100)
        self.assertEqual(self.traffic("yesterday")[ID]["down"], 60)

    def test_periods(self):
        for day, down in [(1, 1), (3, 10), (4, 100), (9, 1000), (10, 10000)]:
            self.add_day(msk(day, 6), down, down * 2)
        self.add_day(msk(1, 6) - 86400, 100000)      # December
        for period, down in [("today", 10000), ("yesterday", 1000),
                             ("week", 11100), ("month", 11111)]:
            self.assertEqual(app.get_traffic(period)["peers"][ID]["down"], down, period)
        with self.assertRaises(ValueError):
            app.get_traffic("year")

    def test_month_changes_at_six_in_the_morning(self):
        self.now = msk(1, 5) + 31 * 86400            # February 1, 05:00
        self.add_day(msk(31, 6), 7)
        self.assertEqual(app.get_traffic("month")["peers"], {ID: {"down": 7, "up": 0}})
        self.now += 3600
        self.assertEqual(app.get_traffic("month")["peers"], {})

    def test_since_is_set_only_for_incomplete_periods(self):
        self.assertIsNone(app.get_traffic("month")["since"])
        self.add_day(msk(9, 6), 1)
        self.assertEqual(app.get_traffic("month")["since"], "09.01")
        self.assertIsNone(app.get_traffic("yesterday")["since"])

    def test_every_stored_minute_updates_its_own_day(self):
        peer = {"key": KEY, "name": "phone", "rx": 0, "tx": 100, "state": "online"}
        app.store_minute_bucket(msk(10, 5, 58), [peer])
        self.now = msk(10, 6)                        # 05:59 is stored after 06:00
        app.store_minute_bucket(msk(10, 5, 59), [{**peer, "tx": 150}])
        app.store_minute_bucket(msk(10, 6), [{**peer, "tx": 157}])
        self.assertEqual(app.get_traffic("yesterday")["peers"][ID]["down"], 50)
        self.assertEqual(app.get_traffic("today")["peers"][ID]["down"], 7)

    def test_daily_traffic_outlives_minute_samples(self):
        self.add(msk(10, 7), 0)
        self.add(msk(10, 7, 1), 500)
        app.init_db()
        self.now += 5 * 86400
        app.init_db()
        with sqlite3.connect(app.DB_PATH) as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM peer_history").fetchone(), (0,))
        self.assertEqual(app.get_traffic("week")["peers"][ID]["down"], 500)
        self.now += app.DAILY_RETENTION_DAYS * 86400
        app.init_db()
        with sqlite3.connect(app.DB_PATH) as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM daily_traffic").fetchone(), (0,))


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
    def dump(self, rx, tx, age=5):
        line = [KEY, "psk", "95.78.199.12:5555", "10.8.1.2/32",
                str(int(self.now) - age), str(rx), str(tx), "25"]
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

    def test_new_session_forgets_old_speeds(self):
        for tx, age in [(0, 5), (2_000_000, 5), (2_000_000, 500), (2_000_000, 5)]:
            with mock.patch.object(app, "run", return_value=self.dump(0, tx, age)):
                app.sample()
            self.now += 2
        peer = app._state["peers"][0]
        self.assertEqual((peer["down_bps"], peer["hist"]), (0, [[0, 0]]))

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
        app.init_db()
        with urllib.request.urlopen(self.url + "/api/traffic?period=today", timeout=5) as r:
            self.assertEqual(json.load(r)["peers"], {ID: {"down": 50, "up": 0}})
        with urllib.request.urlopen(self.url + "/api/history/combined?hours=24&interval=600",
                                    timeout=5) as r:
            self.assertIn(ID, json.load(r)["peers"])
        with urllib.request.urlopen(self.url + "/api/state", timeout=5) as r:
            self.assertIn("peers", json.load(r))
        for path, code in [("/nope", 404), ("/api/traffic?period=year", 400),
                           ("/api/history/combined?hours=abc", 400),
                           ("/api/history/combined?hours=999999999999", 400),
                           ("/api/history/combined?interval=0", 400)]:
            with self.assertRaises(urllib.error.HTTPError, msg=path) as e:
                urllib.request.urlopen(self.url + path, timeout=5)
            self.assertEqual(e.exception.code, code, path)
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


class AutoDeploy(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work, self.server = (os.path.join(tmp.name, d) for d in ("work", "server"))
        self.log = os.path.join(tmp.name, "log")
        os.mkdir(self.work)
        shutil.copy(os.path.join(ROOT, "auto-deploy.sh"), self.work)
        self.git("init", "-q")
        self.git("checkout", "-q", "-b", "main")
        self.commit("one")
        self.git("clone", "-q", "-b", "main", self.work, self.server)

    def git(self, *args):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@localhost",
                        "-c", "commit.gpgsign=false", *args],
                       cwd=self.work, check=True, capture_output=True, timeout=30)

    def commit(self, name, code=0):
        """Commit a deploy.sh that only logs its name."""
        path = os.path.join(self.work, "deploy.sh")
        with open(path, "w") as f:
            f.write(f"#!/bin/sh\necho {name} >> '{self.log}'\nexit {code}\n")
        os.chmod(path, 0o755)
        self.git("add", ".")
        self.git("commit", "-q", "-m", name)

    def deploy(self):
        """Run the script; return its exit code and all deploys so far."""
        r = subprocess.run([os.path.join(self.server, "auto-deploy.sh")],
                           capture_output=True, text=True, timeout=30)
        with open(self.log) as f:
            return r.returncode, f.read().split()

    def test_deploys_every_main_commit_once(self):
        self.assertEqual(self.deploy(), (0, ["one"]))
        self.assertEqual(self.deploy(), (0, ["one"]))
        self.commit("two")
        self.assertEqual(self.deploy(), (0, ["one", "two"]))

    def test_ignores_dev_until_it_is_merged(self):
        self.deploy()
        self.git("checkout", "-q", "-b", "dev")
        self.commit("two")
        self.assertEqual(self.deploy(), (0, ["one"]))
        self.git("checkout", "-q", "main")
        self.git("merge", "-q", "--no-ff", "-m", "merge", "dev")
        self.assertEqual(self.deploy(), (0, ["one", "two"]))

    def test_rejected_commit_is_not_repeated(self):
        self.deploy()
        self.commit("bad", code=1)
        self.assertEqual(self.deploy(), (1, ["one", "bad"]))
        self.assertEqual(self.deploy(), (0, ["one", "bad"]))
        self.commit("fixed")
        self.assertEqual(self.deploy(), (0, ["one", "bad", "fixed"]))


class Page(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_page_script(self):
        r = subprocess.run(["node", os.path.join(ROOT, "tests", "page_test.js")],
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)


if __name__ == "__main__":
    unittest.main()
