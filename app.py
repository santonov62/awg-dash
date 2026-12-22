#!/usr/bin/env python3
"""Read-only AmneziaWG dashboard.

Reads peer state with `docker exec <container> awg show <iface> dump` and
serves it over HTTP. It never writes to the interface, the container or
awg0.conf -- there is no code path that modifies VPN state.
"""
import ipaddress
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CONTAINER = os.environ.get("AWG_CONTAINER", "amnezia-awg2")
IFACE = os.environ.get("AWG_IFACE", "awg0")
BIND = os.environ.get("AWG_DASH_BIND", "127.0.0.1")
PORT = int(os.environ.get("AWG_DASH_PORT", "8099"))
SAMPLE = float(os.environ.get("AWG_DASH_SAMPLE", "2"))

HISTORY = 150             # 150 samples * 2s = 5 minutes (live sparkline)
ONLINE_WINDOW = 180       # handshake fresher than this counts as connected
NAMES_EVERY = 15          # refresh clientsTable every N samples
FULL_ENDPOINT = os.environ.get("AWG_DASH_FULL_ENDPOINT") == "1"
DB_PATH = os.environ.get("AWG_DASH_DB", "/opt/awg-dash/history.db")
HISTORY_RETENTION_DAYS = 2
CYCLE_HOUR = 6            # daily traffic cards start at this hour, Moscow time
SPEED_AVG_WINDOW = 5      # number of samples to average (5 * 2s = 10 seconds)

_lock = threading.Lock()
_state = {
    "ts": 0, "ok": False, "error": None, "peers": [],
    "totals": {"down": 0, "up": 0, "online": 0, "total": 0},
    "iface": IFACE, "container": CONTAINER,
}
_hist, _names, _prev, _session = {}, {}, {}, {}
_speed_hist = {}  # peer_key -> deque of (up, down) for averaging
_page = b""

# --- History DB ---
def init_db():
    with sqlite3.connect(DB_PATH) as con:
        con.execute("""
            CREATE TABLE IF NOT EXISTS peer_history (
                peer_key TEXT NOT NULL,
                bucket_ts INTEGER NOT NULL,  -- minute bucket (epoch seconds)
                up_bps INTEGER NOT NULL,
                down_bps INTEGER NOT NULL,
                up_total BIGINT NOT NULL,
                down_total BIGINT NOT NULL,
                state TEXT NOT NULL,
                PRIMARY KEY (peer_key, bucket_ts)
            )
        """)
        con.execute("CREATE INDEX IF NOT EXISTS idx_history_ts ON peer_history(bucket_ts)")
        columns = {r[1] for r in con.execute("PRAGMA table_info(peer_history)")}
        if "valid" not in columns:
            con.execute("ALTER TABLE peer_history ADD COLUMN valid INTEGER NOT NULL DEFAULT 0")
        con.execute("""
            CREATE TABLE IF NOT EXISTS peer_names (
                peer_key TEXT PRIMARY KEY,
                name TEXT NOT NULL
            )
        """)
        # cleanup old data
        cutoff = int(time.time()) - HISTORY_RETENTION_DAYS * 86400
        con.execute("DELETE FROM peer_history WHERE bucket_ts < ?", (cutoff,))


def store_minute_bucket(now, peers):
    """Aggregate current second into minute bucket and upsert."""
    bucket = int(now // 60) * 60
    with sqlite3.connect(DB_PATH) as con:
        for p in peers:
            k = p["key"]
            con.execute("""
                INSERT INTO peer_history (peer_key, bucket_ts, up_bps, down_bps, up_total, down_total, state, valid)
                VALUES (?, ?, ?, ?, ?, ?, ?, 1)
                ON CONFLICT(peer_key, bucket_ts) DO UPDATE SET
                    up_bps=excluded.up_bps,
                    down_bps=excluded.down_bps,
                    up_total=excluded.up_total,
                    down_total=excluded.down_total,
                    state=excluded.state,
                    valid=1
            """, (k, bucket, int(p.get("up_bps", 0)), int(p.get("down_bps", 0)),
                  p["rx"], p["tx"], p["state"]))
            # Store the name. A generated "peer-xxx" placeholder never replaces
            # a real name saved earlier.
            if p.get("placeholder"):
                con.execute("INSERT OR IGNORE INTO peer_names (peer_key, name) VALUES (?, ?)",
                            (k, p["name"]))
            elif p.get("name"):
                con.execute("""
                    INSERT INTO peer_names (peer_key, name) VALUES (?, ?)
                    ON CONFLICT(peer_key) DO UPDATE SET name=excluded.name
                """, (k, p["name"]))


def cycle_start(now, cycle_hour):
    """Epoch second when the current daily cycle began (Moscow time, UTC+3)."""
    shift = cycle_hour * 3600 - 3 * 3600
    return int((now - shift) // 86400) * 86400 + shift


def get_daily_totals():
    """Bytes transferred by every peer since the start of the daily cycle.

    Sums counter differences between minutes. A counter lower than the previous
    one was reset by a restart, so its whole value is new traffic.
    """
    start = cycle_start(time.time(), CYCLE_HOUR)
    with sqlite3.connect(DB_PATH) as con:
        rows = con.execute("""
            SELECT peer_key,
                   SUM(CASE WHEN prev_down IS NULL THEN 0
                            WHEN down_total >= prev_down THEN down_total - prev_down
                            ELSE down_total END),
                   SUM(CASE WHEN prev_up IS NULL THEN 0
                            WHEN up_total >= prev_up THEN up_total - prev_up
                            ELSE up_total END)
            FROM (SELECT peer_key, down_total, up_total,
                         LAG(down_total) OVER w AS prev_down,
                         LAG(up_total) OVER w AS prev_up
                  FROM peer_history
                  WHERE bucket_ts >= ? AND bucket_ts < ? AND valid=1
                  WINDOW w AS (PARTITION BY peer_key ORDER BY bucket_ts))
            GROUP BY peer_key
        """, (start, start + 86400)).fetchall()
    return {k[-10:]: {"down": down, "up": up} for k, down, up in rows}


def get_history(peer_key, hours=24, cycle_hour=None):
    """
    peer_key can be short ID (last 10 chars) or full key.
    If cycle_hour is set (0-23), use fixed daily cycle at that hour in Moscow time (UTC+3).
    Otherwise use sliding window of 'hours'.
    """
    now = time.time()
    
    if cycle_hour is not None:
        day_start = cycle_start(now, cycle_hour)
        day_end = day_start + 86400
        
        start_ts = day_start
        end_ts = day_end
        cycle_info = {"day_start": day_start, "day_end": day_end}
    else:
        # Sliding window
        start_ts = int(now) - hours * 3600
        end_ts = int(now)
        cycle_info = None
    
    with sqlite3.connect(DB_PATH) as con:
        con.row_factory = sqlite3.Row
        # try exact match first, then suffix match
        rows = con.execute("""
            SELECT bucket_ts, up_bps, down_bps, up_total, down_total, state
            FROM peer_history
            WHERE peer_key = ? AND bucket_ts >= ? AND bucket_ts < ? AND valid=1
            ORDER BY bucket_ts
        """, (peer_key, start_ts, end_ts)).fetchall()
        if not rows and len(peer_key) <= 20:
            rows = con.execute("""
                SELECT bucket_ts, up_bps, down_bps, up_total, down_total, state
                FROM peer_history
                WHERE substr(peer_key, -10) = ? AND bucket_ts >= ? AND bucket_ts < ? AND valid=1
                ORDER BY bucket_ts
            """, (peer_key, start_ts, end_ts)).fetchall()
        result = [dict(r) for r in rows]
        
        # Counter differences measure transferred bytes, independently of speed units.
        full_key = peer_key
        if len(peer_key) <= 20:
            match = con.execute(
                "SELECT peer_key FROM peer_history WHERE substr(peer_key, -10) = ? LIMIT 1",
                (peer_key,)).fetchone()
            if match:
                full_key = match[0]
        
        # For cycle mode, get the totals at day boundaries
        if cycle_info:
            # Get totals at day_start (first record >= day_start)
            first = con.execute("""
                SELECT down_total, up_total FROM peer_history 
                WHERE peer_key = ? AND valid=1 AND bucket_ts >= ? 
                ORDER BY bucket_ts ASC LIMIT 1
            """, (full_key, cycle_info["day_start"])).fetchone()
            
            # Get totals at day_end (last record < day_end)
            last = con.execute("""
                SELECT down_total, up_total FROM peer_history 
                WHERE peer_key = ? AND valid=1 AND bucket_ts < ? 
                ORDER BY bucket_ts DESC LIMIT 1
            """, (full_key, cycle_info["day_end"])).fetchone()
            
            start_down = first[0] if first else None
            start_up = first[1] if first else None
            end_down = last[0] if last else None
            end_up = last[1] if last else None
        else:
            # Sliding window: get previous record before cutoff
            previous = con.execute(
                "SELECT down_total, up_total FROM peer_history WHERE peer_key = ? AND valid=1 "
                "AND bucket_ts < ? ORDER BY bucket_ts DESC LIMIT 1",
                (full_key, start_ts)).fetchone()
            start_down = previous[0] if previous else None
            start_up = previous[1] if previous else None
            end_down = None
            end_up = None
        
        result = [dict(r) for r in rows]
        
        # Calculate deltas
        last_down = start_down
        last_up = start_up
        for row in result:
            total = row["down_total"]
            if last_down is None:
                row["download_bytes"] = 0
            else:
                row["download_bytes"] = total - last_down if total >= last_down else total
            last_down = total
            
            upload = row["up_total"]
            if last_up is None:
                row["upload_bytes"] = 0
            else:
                row["upload_bytes"] = upload - last_up if upload >= last_up else upload
            last_up = upload
        
        if cycle_info:
            # Add cycle info to first row for frontend
            if result:
                result[0]["_cycle"] = cycle_info
        
        return result


def get_combined_history(hours=24, interval=300):
    """Return aggregated download speed for all peers over the last N hours,
    aggregated into intervals of given seconds (default 300 = 5 min).
    Offline periods and missing minute samples separate online segments with null.
    Returns:
      {
        "interval": 300,
        "peers": {
          "peer_id": {"name": "...", "color": "#...", "data": [[ts, down_kbps], ...]},
          ...
        }
      }
    """
    now = int(time.time())
    cutoff = now - hours * 3600
    with sqlite3.connect(DB_PATH) as con:
        con.row_factory = sqlite3.Row
        # Get all valid peer keys and their names
        peers = con.execute("""
            SELECT DISTINCT peer_key, name FROM peer_names
        """).fetchall()
        
        result = {"interval": interval, "start": cutoff * 1000,
                  "end": now * 1000, "peers": {}}
        
        # Fixed distinct color palette for consistent, non-colliding colors
        COLOR_PALETTE = [
            "#3fb950",  # green
            "#58a6ff",  # blue
            "#d29922",  # gold
            "#f85149",  # red
            "#a371f7",  # purple
            "#39c5cf",  # cyan
            "#f78166",  # orange
            "#8b949e",  # gray
            "#ff7b72",  # light red
            "#7ee787",  # light green
        ]
        
        color_overrides = {
            "1NvKFtxkI=": "#8b949e",  # iPhone 14 pro: gray
            "zImp5LsTg=": "#a371f7",  # Honor: purple
        }

        for idx, peer in enumerate(peers):
            peer_key = peer["peer_key"]
            name = peer["name"] or peer_key[-10:]
            color = color_overrides.get(
                peer_key[-10:], COLOR_PALETTE[idx % len(COLOR_PALETTE)]
            )
            
            # Query minute buckets for this peer
            rows = con.execute("""
                SELECT bucket_ts, down_bps, state
                FROM peer_history
                WHERE peer_key = ? AND bucket_ts >= ? AND bucket_ts <= ? AND valid=1
                ORDER BY bucket_ts
            """, (peer_key, cutoff, now)).fetchall()
            
            if not rows:
                continue
            
            # Aggregate each uninterrupted online run independently, even when
            # an offline gap falls inside a single selected graph interval.
            data_points = []
            group = None
            previous_ts = None

            def flush_group():
                if group is not None:
                    kbps = round(group["sum"] / group["count"] / 1000, 1)
                    data_points.append([group["start"] * 1000, kbps])
                    if group["end"] != group["start"]:
                        data_points.append([group["end"] * 1000, kbps])

            def add_gap(ts):
                # one null is enough to break the line, however long the gap
                if not data_points or data_points[-1][1] is not None:
                    data_points.append([ts * 1000, None])

            for row in rows:
                ts = row["bucket_ts"]
                if previous_ts is not None and ts - previous_ts > 60:
                    flush_group()
                    group = None
                    add_gap(previous_ts + 60)
                previous_ts = ts
                if row["state"] not in ("active", "online"):
                    flush_group()
                    group = None
                    add_gap(ts)
                    continue
                interval_ts = (ts // interval) * interval
                if group is None or group["bucket"] != interval_ts:
                    flush_group()
                    group = {"bucket": interval_ts, "start": ts, "end": ts,
                             "sum": 0, "count": 0}
                group["end"] = ts
                group["sum"] += row["down_bps"]
                group["count"] += 1
            flush_group()
            
            if data_points:
                result["peers"][peer_key[-10:]] = {
                    "name": name,
                    "color": color,
                    "data": data_points
                }
        
        return result


def get_all_names():
    with sqlite3.connect(DB_PATH) as con:
        rows = con.execute("SELECT peer_key, name FROM peer_names").fetchall()
        return {k: n for k, n in rows}


def run(*args):
    return subprocess.run(args, capture_output=True, text=True, timeout=10)


def load_names():
    """clientId -> clientName from Amnezia's clientsTable, None if unreadable."""
    r = run("docker", "exec", CONTAINER, "cat", "/opt/amnezia/awg/clientsTable")
    if r.returncode != 0:
        return None
    try:
        rows = json.loads(r.stdout)
    except ValueError:
        return None
    out = {}
    for row in rows:
        cid = row.get("clientId")
        name = (row.get("userData") or {}).get("clientName")
        if cid and name:
            out[cid] = name
    return out


def mask_endpoint(ep):
    """Hide the host part of a client's public address.

    The full endpoint is a real public IP of a person; only the first three
    octets (IPv4) or groups (IPv6) are kept, which is enough to tell clients
    apart.
    """
    if not ep or FULL_ENDPOINT:
        return ep
    host = ep.rsplit(":", 1)[0].strip("[]").split("%")[0]
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return "x"
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    if ip.version == 4:
        return ".".join(str(ip).split(".")[:3]) + ".x"
    return ":".join(g.lstrip("0") or "0" for g in ip.exploded.split(":")[:3]) + ":x"


def read_peers():
    """Parse `awg show <iface> dump`.

    The first line describes the interface and differs between WireGuard and
    every AmneziaWG version (29 tab-separated fields here), so it is skipped
    entirely. Peer lines are a stable 8 fields across all versions.
    """
    r = run("docker", "exec", CONTAINER, "awg", "show", IFACE, "dump")
    if r.returncode != 0:
        raise RuntimeError((r.stderr or "awg show failed").strip()[:300])

    peers = []
    for line in r.stdout.rstrip("\n").split("\n")[1:]:
        f = line.split("\t")
        if len(f) < 8:
            continue
        allowed = f[3]
        ip = "" if allowed in ("(none)", "") else allowed.split(",")[0].split("/")[0]
        peers.append({
            "key": f[0],
            "endpoint": None if f[2] in ("(none)", "") else f[2],
            "ip": ip,
            "hs": int(f[4] or 0),
            "rx": int(f[5] or 0),
            "tx": int(f[6] or 0),
        })
    return peers


def sample():
    now = time.time()
    peers = read_peers()
    out = []
    tot_up = tot_down = 0.0
    online = 0

    for p in peers:
        k = p["key"]
        old = _prev.get(k)
        if old and p["rx"] >= old[1] and p["tx"] >= old[2]:
            dt = now - old[0]
            up = (p["rx"] - old[1]) / dt if dt > 0 else 0.0
            down = (p["tx"] - old[2]) / dt if dt > 0 else 0.0
        else:
            up = down = 0.0          # first sample, or counters reset by restart
        _prev[k] = (now, p["rx"], p["tx"])

        age = now - p["hs"] if p["hs"] else None
        if age is None or age > ONLINE_WINDOW:
            st = "offline"
            avg_up = avg_down = 0.0
            _session.pop(k, None)
        else:
            # Track instantaneous speed for sparkline history
            h = _hist.setdefault(k, deque(maxlen=HISTORY))
            h.append([int(up), int(down)])

            # Track speed history for averaging (10-second window = 5 samples)
            sh = _speed_hist.setdefault(k, deque(maxlen=SPEED_AVG_WINDOW))
            sh.append((up, down))
            avg_up = sum(s[0] for s in sh) / len(sh)
            avg_down = sum(s[1] for s in sh) / len(sh)

            # Active/online based on AVERAGED speed
            st = "active" if avg_up + avg_down > 102400 else "online"
            _session.setdefault(k, now)
            online += 1

        out.append({
            "id": k[-10:],
            "name": _names.get(k) or "peer-" + k[-6:],
            "ip": p["ip"],
            "endpoint": mask_endpoint(p["endpoint"]),
            "up_bps": int(avg_up),
            "down_bps": int(avg_down),
            "up_total": p["rx"],      # server rx = client upload
            "down_total": p["tx"],    # server tx = client download
            "state": st,
            "age": None if age is None else int(age),
            "since": int(_session[k]) if k in _session else None,
            "hist": list(h) if age is not None and age <= ONLINE_WINDOW else [],
        })
        tot_up += avg_up
        tot_down += avg_down

    # online/active first, then by total downloaded traffic descending within each group
    def sort_key(p):
        is_online = p["state"] in ("active", "online")
        return (0 if is_online else 1, -p["down_total"])
    out.sort(key=sort_key)

    # keep raw peers (with full keys) for history storage
    raw_peers = []
    for p in peers:
        # find matching output peer for name
        name = None
        for op in out:
            if op["id"] == p["key"][-10:]:
                name = op["name"]
                break
        raw_peers.append({
            "key": p["key"],
            "name": name,
            "placeholder": not _names.get(p["key"]),
            "rx": p["rx"],
            "tx": p["tx"],
            "up_bps": op["up_bps"],
            "down_bps": op["down_bps"],
            "state": op["state"],
        })

    with _lock:
        _state.update({
            "ts": int(now * 1000), "ok": True, "error": None, "peers": out,
            "totals": {"down": int(tot_down), "up": int(tot_up),
                       "online": online, "total": len(out)},
        })
    return raw_peers


def poll_forever():
    global _names
    # load names from DB as fallback
    try:
        _names = get_all_names()
    except Exception:
        _names = {}
    n = 0
    last_bucket = -1
    minute_samples = {}
    last_cleanup = int(time.time())
    while True:
        if n % NAMES_EVERY == 0:
            try:
                names = load_names()
                if names is not None:   # keep the known names on failure
                    _names = names
            except Exception:
                pass
        try:
            now = time.time()
            raw_peers = sample()
            # Average all successful samples in each minute, not one instant.
            bucket = int(now // 60)
            if last_bucket != -1 and bucket != last_bucket:
                averaged = []
                for record in minute_samples.values():
                    p = dict(record["peer"])
                    p["up_bps"] = record["up"] / record["count"]
                    p["down_bps"] = record["down"] / record["count"]
                    averaged.append(p)
                store_minute_bucket(last_bucket * 60, averaged)
                minute_samples = {}
            last_bucket = bucket
            for p in raw_peers:
                r = minute_samples.setdefault(p["key"], {"up": 0, "down": 0, "count": 0})
                r["peer"] = p
                r["up"] += p["up_bps"]
                r["down"] += p["down_bps"]
                r["count"] += 1
            # periodic DB cleanup (once per hour)
            if int(now) - last_cleanup > 3600:
                cutoff = int(now) - HISTORY_RETENTION_DAYS * 86400
                with sqlite3.connect(DB_PATH) as con:
                    con.execute("DELETE FROM peer_history WHERE bucket_ts < ?", (cutoff,))
                last_cleanup = int(now)
        except Exception as e:
            with _lock:
                _state.update({"ts": int(time.time() * 1000), "ok": False,
                               "error": str(e)})
        n += 1
        time.sleep(SAMPLE)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _send(self, code, body, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/":
            self._send(200, _page, "text/html; charset=utf-8")
        elif path == "/api/state":
            with _lock:
                body = json.dumps(_state, ensure_ascii=False).encode()
            self._send(200, body, "application/json; charset=utf-8")
        elif path == "/events":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            last = -1
            try:
                while True:
                    with _lock:
                        ts = _state["ts"]
                        body = json.dumps(_state, ensure_ascii=False)
                    if ts != last:
                        self.wfile.write(("data: " + body + "\n\n").encode())
                        self.wfile.flush()
                        last = ts
                    time.sleep(0.5)
            except (BrokenPipeError, ConnectionResetError):
                pass

        elif path == "/api/daily":
            try:
                self._send(200, json.dumps(get_daily_totals()).encode(),
                           "application/json; charset=utf-8")
            except Exception as e:
                self._send(500, str(e).encode(), "text/plain")

        elif path.startswith("/api/history/combined"):
            # /api/history/combined?hours=24&interval=300
            from urllib.parse import urlparse, parse_qs
            qs = parse_qs(urlparse(self.path).query)
            hours = int(qs.get("hours", ["24"])[0])
            interval = int(qs.get("interval", ["300"])[0])  # seconds, default 5 min
            try:
                data = get_combined_history(hours, interval)
                self._send(200, json.dumps(data, ensure_ascii=False).encode(),
                           "application/json; charset=utf-8")
            except Exception as e:
                self._send(500, str(e).encode(), "text/plain")

        elif path.startswith("/api/history"):
            # /api/history?peer=<key>&hours=24&cycle_hour=6
            from urllib.parse import urlparse, parse_qs
            qs = parse_qs(urlparse(self.path).query)
            peer_key = qs.get("peer", [""])[0]
            hours = int(qs.get("hours", ["24"])[0])
            cycle_hour = qs.get("cycle_hour")
            cycle_hour = int(cycle_hour[0]) if cycle_hour else None
            if not peer_key:
                self._send(400, b"missing peer", "text/plain")
                return
            try:
                data = get_history(peer_key, hours, cycle_hour)
                self._send(200, json.dumps(data, ensure_ascii=False).encode(),
                           "application/json; charset=utf-8")
            except Exception as e:
                self._send(500, str(e).encode(), "text/plain")
        else:
            self._send(404, b"not found", "text/plain")

    def log_message(self, fmt, *args):
        pass


def main():
    global _page, _names
    here = os.path.dirname(os.path.abspath(__file__))
    with open(os.path.join(here, "index.html"), encoding="utf-8") as f:
        _page = f.read().encode()

    if "--once" in sys.argv:
        _names = load_names() or {}
        sample()
        time.sleep(1.0)
        sample()
        with _lock:
            print(json.dumps(_state, ensure_ascii=False, indent=2))
        return

    # Fail here, in the main thread: the process exits and systemd restarts it.
    init_db()
    threading.Thread(target=poll_forever, daemon=True).start()
    srv = ThreadingHTTPServer((BIND, PORT), Handler)
    srv.daemon_threads = True
    print(f"awg-dash listening on http://{BIND}:{PORT}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
