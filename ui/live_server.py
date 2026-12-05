#!/usr/bin/env python3
"""Stream the dog's run log to the feed over the network.

Run this on the laptop that is driving the dog, from the repo root:

    python3 ui/live_server.py            # watches ./runs, port 8765

It follows the newest runs/*.jsonl as the agent writes it and streams every
line to anyone who opens the feed (Server-Sent Events on /events). When a new
run starts, viewers switch to it automatically.

Viewers open, on their own laptop (same Wi-Fi):

    ui/feed.html?live=http://<this laptop's IP>:8765

or, if this checkout still has ui/feed.html, just http://<IP>:8765/

SLAM map: the newest runs/*.slam/ or runs/*.map/ folder with a grid.png
(written by slam.py, or by agent.py/record.py/walk.py --map) is streamed too.
Whenever its grid.png changes, viewers get a "slam" event with the grid's
metadata, the trajectory (poses.jsonl, if the folder has one) and the dog's
latest pose; the image itself is served at /slam/grid.png. Anything that
rewrites runs/live.slam/grid.png + map.json while the dog walks shows up
in the feed within a second.

Standard library only. Read-only: it never touches the dog.
"""
import argparse
import json
import math
import socket
import sys
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

UI_DIR = Path(__file__).resolve().parent
POLL = 0.3          # seconds between checks of the log
KEEPALIVE = 15      # seconds between keep-alive comments


def newest_log(runs: Path):
    logs = [p for p in runs.glob("*.jsonl") if p.is_file()]
    return max(logs, key=lambda p: p.stat().st_mtime) if logs else None


def newest_map(runs: Path):
    """Newest *.slam/ or *.map/ folder that has a grid.png, by the grid's mtime."""
    grids = [d / "grid.png" for pat in ("*.slam", "*.map") for d in runs.glob(pat) if (d / "grid.png").is_file()]
    return max(grids, key=lambda g: g.stat().st_mtime).parent if grids else None


def quat_yaw(q):
    x, y, z, w = q
    return math.atan2(2 * (w * z + x * y), 1 - 2 * (y * y + z * z))


def slam_snapshot(folder: Path, max_trail=400):
    """What the feed needs to draw the map: grid metadata, trail, latest pose."""
    try:
        meta = json.loads((folder / "map.json").read_text()).get("grid")
    except (OSError, ValueError):
        meta = None
    if not meta:
        return None
    trail, pose = [], None
    pf = folder / "poses.jsonl"
    if pf.is_file():
        rows = []
        for line in pf.read_text(errors="replace").splitlines():
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if "p" in r:
                rows.append(r)
        if any(r.get("src") == "robot_pose" for r in rows):
            rows = [r for r in rows if r.get("src") == "robot_pose"]
        step = max(1, len(rows) // max_trail)
        trail = [[round(r["p"][0], 3), round(r["p"][1], 3)] for r in rows[::step]]
        if rows:
            last = rows[-1]
            pose = {"x": last["p"][0], "y": last["p"][1],
                    "yaw": quat_yaw(last["q"]) if len(last.get("q") or []) == 4 else None}
    mtime = (folder / "grid.png").stat().st_mtime
    return {"name": folder.name, "grid": f"/slam/grid.png?v={mtime:.3f}",
            "meta": {k: meta[k] for k in ("resolution", "width", "height", "origin_xy") if k in meta},
            "trail": trail, "pose": pose, "updated": mtime}


def lan_ips():
    ips = set()
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))     # no packet is sent; picks the outgoing interface
        ips.add(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except OSError:
        pass
    return sorted(ip for ip in ips if not ip.startswith("127."))


class Handler(SimpleHTTPRequestHandler):
    runs: Path = Path("runs")

    def __init__(self, *a, **kw):
        super().__init__(*a, directory=str(UI_DIR), **kw)

    def log_message(self, fmt, *args):
        if args and "/events" in str(args[0]):
            print(f"[viewer] {self.client_address[0]} {fmt % args}")

    def end_headers(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        # the grid URL carries ?v=<mtime>, so each version can be cached (no flicker on re-render)
        self.send_header("Cache-Control", "max-age=3600" if self.path.startswith("/slam/grid.png?v=") else "no-store")
        super().end_headers()

    def do_GET(self):
        route = self.path.split("?")[0]
        if route == "/events":
            return self.events()
        if route in ("/slam/grid.png", "/slam/map.json"):
            folder = newest_map(self.runs)
            f = folder / route.rsplit("/", 1)[1] if folder else None
            if not f or not f.is_file():
                return self.send_error(404, "no SLAM map yet")
            body = f.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "image/png" if f.suffix == ".png" else "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path in ("/", ""):
            if (UI_DIR / "feed.html").exists():
                self.send_response(302)
                self.send_header("Location", "/feed.html?live=")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"Live feed server is up. Stream: /events\n")
            return
        return super().do_GET()

    def send_event(self, data, event=None):
        msg = (f"event: {event}\n" if event else "") + f"data: {data}\n\n"
        self.wfile.write(msg.encode())
        self.wfile.flush()

    def events(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        print(f"[viewer] {self.client_address[0]} connected")
        current, f, buf = None, None, ""
        last_sent = time.time()
        slam_key = None
        try:
            while True:
                latest = newest_log(self.runs)
                if latest is not None and latest != current:
                    if f:
                        f.close()
                    current, f, buf = latest, latest.open("r", encoding="utf-8", errors="replace"), ""
                    self.send_event(json.dumps({"file": latest.name}), event="run")
                    print(f"[viewer] {self.client_address[0]} following {latest.name}")
                    last_sent = time.time()
                if f:
                    chunk = f.read()
                    if chunk:
                        buf += chunk
                        *lines, buf = buf.split("\n")     # keep a half-written last line
                        for line in lines:
                            if line.strip():
                                self.send_event(line.strip())
                        last_sent = time.time()
                try:                                   # a map being rewritten can vanish mid-check
                    folder = newest_map(self.runs)
                    key = folder and (folder, (folder / "grid.png").stat().st_mtime)
                    snap = slam_snapshot(folder) if key and key != slam_key else None
                except OSError:
                    key = snap = None
                if snap:
                    if snap:
                        slam_key = key
                        self.send_event(json.dumps(snap), event="slam")
                        last_sent = time.time()
                if time.time() - last_sent > KEEPALIVE:
                    self.wfile.write(b": keep-alive\n\n")
                    self.wfile.flush()
                    last_sent = time.time()
                time.sleep(POLL)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            print(f"[viewer] {self.client_address[0]} disconnected")
        finally:
            if f:
                f.close()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--runs", default="runs", help="folder the agent writes its .jsonl logs to (default ./runs)")
    ap.add_argument("--port", type=int, default=8765)
    args = ap.parse_args()
    sys.stdout.reconfigure(line_buffering=True)
    Handler.runs = Path(args.runs).resolve()
    Handler.runs.mkdir(exist_ok=True)
    srv = ThreadingHTTPServer(("0.0.0.0", args.port), Handler)
    srv.daemon_threads = True
    latest = newest_log(Handler.runs)
    print(f"Watching {Handler.runs}  (newest: {latest.name if latest else 'none yet'})")
    print("Viewers on the same Wi-Fi open feed.html with:")
    for ip in lan_ips() or ["<this laptop's IP>"]:
        print(f"    ?live=http://{ip}:{args.port}")
    print("Ctrl+C to stop.")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
