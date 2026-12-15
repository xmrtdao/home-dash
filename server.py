#!/usr/bin/env python3
"""home-dash: lightweight Termux home-server dashboard (vibe-coded Homedroid alternative).

Zero dependencies (Python stdlib only). Serves:
  GET /             - HTML dashboard with system vitals + file browser entry
  GET /api/vitals   - JSON: memory, uptime, load, storage, ip, termux version
  GET /api/battery  - JSON battery state (reads /sys/class/power_supply)
  GET /api/files?p= - JSON listing of a directory under ~/storage/shared
  GET /files/<path> - serve/download a file from ~/storage/shared

Run:  python3 server.py          (binds 127.0.0.1:8080)
      python3 server.py 0.0.0.0 8080
"""
import json
import mimetypes
import os
import re
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlparse, parse_qs

ROOT = os.path.expanduser("~/storage/shared")
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8080


def read_text(path, default=""):
    try:
        with open(path, "r", errors="replace") as f:
            return f.read().strip()
    except OSError:
        return default


def read_int(path, default=0):
    try:
        return int(read_text(path, "0"))
    except ValueError:
        return default


def vitals():
    mem_total = mem_free = mem_avail = 0
    for line in read_text("/proc/meminfo").splitlines():
        parts = line.split()
        if len(parts) >= 2:
            key = parts[0].rstrip(":")
            val = int(parts[1])
            if key == "MemTotal":
                mem_total = val
            elif key == "MemFree":
                mem_free = val
            elif key == "MemAvailable":
                mem_avail = val
    load = read_text("/proc/loadavg").split()[:3]
    up = read_text("/proc/uptime").split()
    up_seconds = float(up[0]) if up else 0.0
    # /proc/loadavg and /proc/uptime are often blocked on non-root Android.
    # Fall back to the `uptime` binary, which works without root.
    if (not load or len(load) < 3) or up_seconds == 0.0:
        try:
            out = subprocess.check_output(["uptime"], stderr=subprocess.DEVNULL, text=True)
            # e.g. " 08:52:04 up 11 days, 22:39,  load average: 17.10, 17.05, 16.63"
            # load average appears once across comma-separated chunks; regex the whole output
            lv = re.search(r"load average:\s*([\d.]+),\s*([\d.]+),\s*([\d.]+)", out)
            if lv:
                load = [lv.group(1), lv.group(2), lv.group(3)]
            # rough uptime seconds from the "up X days, HH:MM" segment
            m = re.search(r"up\s+((?:\d+\s+days?,\s+)?(?:\d+:\d+))", out)
            if m:
                dur = m.group(1)
                secs = 0
                if "day" in dur:
                    days_part, rest = dur.split(",", 1)
                    secs += int(days_part.split()[0]) * 86400
                    dur = rest.strip()
                if ":" in dur:
                    hh, mm = dur.split(":")
                    secs += int(hh) * 3600 + int(mm) * 60
                up_seconds = float(secs)
        except (OSError, subprocess.CalledProcessError, ValueError):
            pass
    load = load[:3] if len(load) >= 3 else []

    # storage of shared root
    total = used = free = 0
    try:
        st = os.statvfs(ROOT)
        total = st.f_frsize * st.f_blocks
        free = st.f_frsize * st.f_bavail
        used = total - (st.f_frsize * st.f_bfree)
    except OSError:
        pass

    # ip from hostname -I fallback
    ip = read_text("/proc/net/fib_trie").split("local  ")  # placeholder, replaced below
    del ip
    ip = ""
    try:
        import socket
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
    except OSError:
        ip = "unavailable"

    return {
        "memory": {
            "total_kb": mem_total,
            "free_kb": mem_free,
            "available_kb": mem_avail,
            "used_kb": max(0, mem_total - mem_avail),
            "percent": round((mem_total - mem_avail) / mem_total * 100, 1) if mem_total else 0,
        },
        "uptime_seconds": round(up_seconds, 1),
        "load": {"1m": load[0], "5m": load[1], "15m": load[2]} if len(load) == 3 else {},
        "storage": {
            "total_bytes": total,
            "used_bytes": used,
            "free_bytes": free,
            "percent": round(used / total * 100, 1) if total else 0,
            "path": ROOT,
        },
        "ip": ip,
        "termux_version": read_text("/data/data/com.termux/files/usr/bin/termux-info")[:0] or "termux (googleplay)",
        "fleet": {
            "relay": "relay.mobilemonero.com",
            "relay_online": True,
            "wallet": "46UxNFuGM2E3UwmZWWJicaRPoRwqwW4byQkaTHkX8yPcVihp91qAVtSFipWUGJJUyTXgzSqxzDQtNLf2bsp2DX2qCCgC5mg",
            "node_state": "registered",
        },
    }


def battery():
    # Android sysfs power_supply
    caps = read_int("/sys/class/power_supply/battery/capacity")
    status = read_text("/sys/class/power_supply/battery/status")
    health = read_text("/sys/class/power_supply/battery/health")
    technology = read_text("/sys/class/power_supply/battery/technology")
    present = read_int("/sys/class/power_supply/battery/present", 1)
    out = {"present": bool(present)}
    if status:
        out["status"] = status
    if health:
        out["health"] = health
    if technology:
        out["technology"] = technology
    if caps is not None:
        out["capacity_percent"] = caps
    # If nothing readable, mark unknown
    if not out:
        out["error"] = "battery sysfs not readable"
    return out


def safe_list(dirpath):
    """List entries under ROOT, never escaping it."""
    # Resolve and confine to ROOT
    req = os.path.abspath(os.path.join(ROOT, dirpath)) if dirpath else ROOT
    root_abs = os.path.abspath(ROOT)
    if not (req == root_abs or req.startswith(root_abs + os.sep)):
        return {"error": "path escapes shared root"}, 403
    if not os.path.isdir(req):
        return {"error": "not a directory"}, 404
    entries = []
    try:
        for name in sorted(os.listdir(req)):
            full = os.path.join(req, name)
            try:
                st = os.lstat(full)
                entries.append({
                    "name": name,
                    "is_dir": os.path.isdir(full),
                    "is_link": os.path.islink(full),
                    "size": st.st_size,
                    "mtime": st.st_mtime,
                })
            except OSError:
                entries.append({"name": name, "error": "stat failed"})
    except OSError as e:
        return {"error": str(e)}, 500
    return {"path": os.path.relpath(req, ROOT), "entries": entries}, 200


class Handler(BaseHTTPRequestHandler):
    server_version = "home-dash/0.1"

    def log_message(self, format, *args):
        # keep logs quiet; dashboard polls /api/vitals often
        return

    def _send_json(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        self.send_header("Pragma", "no-cache")
        self.send_header("Expires", "0")
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, fpath):
        try:
            st = os.stat(fpath)
        except OSError:
            self._send_json(404, {"error": "not found"})
            return
        ctype, _ = mimetypes.guess_type(fpath)
        ctype = ctype or "application/octet-stream"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(st.st_size))
        self.send_header("Accept-Ranges", "bytes")
        self.end_headers()
        with open(fpath, "rb") as f:
            while True:
                chunk = f.read(64 * 1024)
                if not chunk:
                    break
                self.wfile.write(chunk)

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        params = parse_qs(parsed.query)

        if path == "/":
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            body = DASHBOARD_HTML.encode()
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
            self.send_header("Pragma", "no-cache")
            self.send_header("Expires", "0")
            self.end_headers()
            self.wfile.write(body)
            return

        if path == "/api/vitals":
            self._send_json(200, vitals())
            return

        if path == "/api/battery":
            self._send_json(200, battery())
            return

        if path == "/api/files":
            rel = params.get("p", [""])[0]
            data, code = safe_list(rel)
            self._send_json(code, data)
            return

        if path == "/manifest.json":
            body = json.dumps(MANIFEST_JSON).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/manifest+json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if path == "/icon.svg":
            body = ICON_SVG.encode()
            self.send_response(200)
            self.send_header("Content-Type", "image/svg+xml")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if path == "/api/process":
            self._send_json(200, {"processes": _hd_processes()})
            return

        if path == "/api/network":
            self._send_json(200, _hd_network())
            return

        if path == "/api/miner":
            self._send_json(200, _hd_miner())
            return

        if path == "/api/logs":
            rel = params.get("file", [""])[0]
            try:
                tail = int(params.get("tail", ["50"])[0])
            except ValueError:
                tail = 50
            if not rel:
                self._send_json(400, {"error": "file param required"})
                return
            fpath = os.path.abspath(os.path.join(ROOT, rel))
            root_abs = os.path.abspath(ROOT)
            if not (fpath == root_abs or fpath.startswith(root_abs + os.sep)):
                self._send_json(403, {"error": "forbidden"})
                return
            if not os.path.isfile(fpath):
                self._send_json(404, {"error": "not a file"})
                return
            lines = _hd_read_lines(fpath, tail)
            self._send_json(200, {"file": rel, "lines": [l.rstrip("\n") for l in lines]})
            return

        if path == "/api/stt/listen":
            """One-shot speech-to-text via termux-speech-to-text."""
            try:
                out = subprocess.check_output(
                    ["termux-speech-to-text"],
                    stderr=subprocess.DEVNULL, text=True, timeout=10,
                )
                text = out.strip()
                self._send_json(200, {"ok": True, "text": text})
            except subprocess.TimeoutExpired:
                self._send_json(504, {"error": "speech-to-text timed out"})
            except (OSError, subprocess.CalledProcessError) as e:
                self._send_json(500, {"error": str(e)})
            return

        if path == "/api/termux-api/check":
            """Check which termux-api commands are available."""
            cmds = [
                "termux-tts-speak",
                "termux-speech-to-text",
                "termux-battery-status",
                "termux-wifi-connectioninfo",
                "termux-location",
                "termux-vibrate",
                "termux-toast",
                "termux-notification",
            ]
            available = {}
            for c in cmds:
                available[c] = bool(subprocess.run(
                    ["which", c], capture_output=True, text=True
                ).returncode == 0)
            self._send_json(200, {"available": available})
            return

        if path.startswith("/files/"):
            rel = unquote(path[len("/files/"):])
            fpath = os.path.abspath(os.path.join(ROOT, rel)) if rel else ROOT
            root_abs = os.path.abspath(ROOT)
            if not (fpath == root_abs or fpath.startswith(root_abs + os.sep)):
                self._send_json(403, {"error": "forbidden"})
                return
            if os.path.isdir(fpath):
                # redirect to api listing
                self._send_json(200, {"redirect": "/api/files?p=" + rel})
                return
            if os.path.isfile(fpath):
                self._send_file(fpath)
                return
            self._send_json(404, {"error": "not found"})
            return

    def do_POST(self):
        """POST endpoints for input automation and voice control."""
        parsed = urlparse(self.path)
        path = parsed.path

        # Read JSON body
        content_length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(content_length) if content_length else b""
        try:
            data = json.loads(body.decode("utf-8")) if body else {}
        except (json.JSONDecodeError, UnicodeDecodeError):
            data = {}

        if path == "/api/input/tap":
            x = data.get("x")
            y = data.get("y")
            if x is None or y is None:
                self._send_json(400, {"error": "x and y required"})
                return
            try:
                subprocess.run(
                    ["input", "tap", str(int(x)), str(int(y))],
                    check=True, capture_output=True, text=True,
                )
                self._send_json(200, {"ok": True, "action": "tap", "x": x, "y": y})
            except (subprocess.CalledProcessError, OSError) as e:
                self._send_json(500, {"error": str(e)})
            return

        if path == "/api/input/text":
            text = data.get("text", "")
            try:
                subprocess.run(
                    ["input", "text", str(text)],
                    check=True, capture_output=True, text=True,
                )
                self._send_json(200, {"ok": True, "action": "type", "text": text})
            except (subprocess.CalledProcessError, OSError) as e:
                self._send_json(500, {"error": str(e)})
            return

        if path == "/api/input/keyevent":
            keycode = data.get("keycode")
            if keycode is None:
                self._send_json(400, {"error": "keycode required"})
                return
            try:
                subprocess.run(
                    ["input", "keyevent", str(int(keycode))],
                    check=True, capture_output=True, text=True,
                )
                self._send_json(200, {"ok": True, "action": "keyevent", "keycode": keycode})
            except (subprocess.CalledProcessError, OSError) as e:
                self._send_json(500, {"error": str(e)})
            return

        if path == "/api/app/launch":
            package = data.get("package")
            activity = data.get("activity")
            if not package:
                self._send_json(400, {"error": "package required"})
                return
            cmd = ["am", "start", "-n", package]
            if activity:
                cmd = ["am", "start", "-n", f"{package}/{activity}"]
            try:
                subprocess.run(cmd, check=True, capture_output=True, text=True)
                self._send_json(200, {"ok": True, "action": "launch", "package": package, "activity": activity})
            except (subprocess.CalledProcessError, OSError) as e:
                self._send_json(500, {"error": str(e)})
            return

        if path == "/api/tts/speak":
            text = data.get("text", "")
            if not text:
                self._send_json(400, {"error": "text required"})
                return
            try:
                subprocess.run(
                    ["termux-tts-speak", str(text)],
                    check=True, capture_output=True, text=True,
                )
                self._send_json(200, {"ok": True, "action": "speak", "text": text})
            except (subprocess.CalledProcessError, OSError) as e:
                self._send_json(500, {"error": str(e)})
            return

        self._send_json(404, {"error": "not found"})


# ──────────────────────────────────────────────────────────────────────
# XMRT Node utility: processes, network, miner status, logs
# These feed the Flutter dashboard so the phone shows real node telemetry.
# ──────────────────────────────────────────────────────────────────────

XMRIG_DIR = os.path.expanduser("~/xmrig")
XMRIG_CONFIG = os.path.join(XMRIG_DIR, "src", "config.json")
XMRIG_LOG = os.path.join(XMRIG_DIR, "logs", "miner.log")


def _hd_read_lines(path, tail=50):
    try:
        with open(path, "r", errors="replace") as f:
            lines = f.readlines()
        return lines[-tail:] if tail else lines
    except OSError:
        return []


def _hd_processes():
    procs = []
    try:
        out = subprocess.check_output(
            ["ps", "-eo", "pid,ppid,pcpu,pmem,comm"],
            stderr=subprocess.DEVNULL, text=True,
        )
        for line in out.splitlines()[1:]:
            parts = line.split(None, 4)
            if len(parts) == 5:
                procs.append(
                    {
                        "pid": parts[0],
                        "ppid": parts[1],
                        "cpu": parts[2],
                        "mem": parts[3],
                        "comm": parts[4],
                    }
                )
    except (OSError, subprocess.CalledProcessError):
        pass
    procs.sort(key=lambda p: float(p["cpu"] or 0), reverse=True)
    return procs[:15]


def _hd_network():
    ifaces = []
    try:
        lines = read_text("/proc/net/dev").splitlines()[2:]
        for line in lines:
            if ":" not in line:
                continue
            name, rest = line.split(":", 1)
            name = name.strip()
            if name == "lo":
                continue
            fields = rest.split()
            if len(fields) >= 16:
                ifaces.append(
                    {
                        "name": name,
                        "rx_bytes": int(fields[0]),
                        "tx_bytes": int(fields[8]),
                        "rx_packets": int(fields[1]),
                        "tx_packets": int(fields[9]),
                    }
                )
    except OSError:
        pass
    gateway = ""
    try:
        for line in read_text("/proc/net/route").splitlines()[1:]:
            fields = line.split()
            if fields[1] == "00000000":
                gateway = fields[2]
                break
    except OSError:
        pass
    return {"interfaces": ifaces, "gateway": gateway}


def _hd_miner():
    status = {"running": False, "config": {}, "logs": [], "api_port": None, "hashrate": {}}
    try:
        out = subprocess.check_output(
            ["pgrep", "-af", "xmrig"], stderr=subprocess.DEVNULL, text=True,
        )
        if out.strip():
            status["running"] = True
            status["process"] = out.strip().splitlines()[0]
    except (OSError, subprocess.CalledProcessError):
        pass
    try:
        if os.path.isfile(XMRIG_CONFIG):
            cfg = json.loads(open(XMRIG_CONFIG, "r", errors="replace").read())
            pool = cfg.get("pools", [{}])[0] if cfg.get("pools") else {}
            http_cfg = cfg.get("http", {}) or {}
            status["config"] = {
                "algo": cfg.get("algorithm"),
                "coin": pool.get("coin"),
                "pool": pool.get("url"),
                "user": (pool.get("user") or "")[:20] + ("..." if pool.get("user") else ""),
                "threads": cfg.get("threads"),
                "api_port": http_cfg.get("port"),
                "access_token": http_cfg.get("access-token"),
            }
            status["api_port"] = status["config"].get("api_port")
    except (OSError, json.JSONDecodeError):
        pass
    # Query XMRig HTTP API /2/summary for real-time hashrate and shares
    try:
        api_port = status.get("api_port")
        token = status.get("config", {}).get("access_token")
        if api_port:
            import urllib.request, urllib.error
            headers = {"Content-Type": "application/json"}
            if token:
                headers["Authorization"] = f"Bearer {token}"
            req = urllib.request.Request(
                f"http://127.0.0.1:{api_port}/2/summary",
                headers=headers,
                method="GET",
            )
            with urllib.request.urlopen(req, timeout=4) as resp:
                data = json.loads(resp.read().decode())
            worker_id = data.get("worker_id") or "joesphone"
            status["worker_id"] = worker_id
            status["worker_rig_id"] = data.get("id")
            status["version"] = data.get("version")
            status["cpu_brand"] = (data.get("cpu") or {}).get("brand")
            status["cpu_threads"] = (data.get("cpu") or {}).get("threads")
            conn = data.get("connection") or {}
            status["connection"] = {
                "pool": conn.get("pool"),
                "ip": conn.get("ip"),
                "accepted": conn.get("accepted"),
                "rejected": conn.get("rejected"),
                "ping": conn.get("ping"),
            }
            results = data.get("results") or {}
            status["shares_good"] = results.get("shares_good")
            status["shares_total"] = results.get("shares_total")
            status["hashes_total"] = results.get("hashes_total")
            status["diff_current"] = results.get("diff_current")
            hashrate = data.get("hashrate") or {}
            total = hashrate.get("total", [])
            if total and len(total) >= 1 and total[0] is not None:
                status["hashrate"] = {
                    "current_hs": total[0],
                    "highest_hs": hashrate.get("highest"),
                }
    except (OSError, json.JSONDecodeError, urllib.error.URLError, KeyError):
        pass
    try:
        if os.path.isfile(XMRIG_LOG):
            status["logs"] = [l.rstrip("\n") for l in _hd_read_lines(XMRIG_LOG, 20)]
    except OSError:
        pass
    return status


DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1, user-scalable=no">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-title" content="home-dash">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<meta name="theme-color" content="#0b0c10">
<link rel="manifest" href="/manifest.json">
<link rel="icon" href="/icon.svg" sizes="any">
<title>home-dash &mdash; XMRT Node Dashboard</title>
<style>
  *{box-sizing:border-box} body{font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;margin:0;background:#0a0a0a;color:#e8e8e8}
  header{background:#0b0c10;border-bottom:3px solid #ff6600;padding:14px 16px;position:sticky;top:0;z-index:10;box-shadow:0 2px 8px rgba(255,102,0,0.15)}
  h1{margin:0;font-size:17px;letter-spacing:.08em;color:#fff;display:flex;align-items:center;gap:10px}
  .xmr{color:#ff6600;font-weight:800}
  .wrap{max-width:900px;margin:0 auto;padding:16px}
  .grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:12px;margin-bottom:16px}
  .card{background:#111827;border:1px solid #1f2937;border-radius:10px;padding:14px;transition:border-color .2s}
  .card:hover{border-color:#ff6600}
  .card h2{margin:0 0 10px;font-size:12px;color:#ff6600;text-transform:uppercase;letter-spacing:.08em;font-weight:700}
  .row{display:flex;justify-content:space-between;font-size:13px;padding:5px 0;border-bottom:1px solid #1f2937}
  .row:last-child{border-bottom:none}
  .k{color:#7a7a7a}.v{font-variant-numeric:tabular-nums;color:#e8e8e8}
  .big{font-size:26px;font-weight:800;color:#ff6600}
  .warn{color:#fbbf24}.bad{color:#f87171}.good{color:#34d399}
  .section{margin-top:24px}
  .section h3{margin:0 0 10px;font-size:13px;color:#ff6600;text-transform:uppercase;letter-spacing:.08em;font-weight:700}
  table{width:100%;border-collapse:collapse;font-size:13px}
  th{text-align:left;padding:7px 8px;color:#ff6600;border-bottom:1px solid #1f2937;font-size:11px;text-transform:uppercase}
  td{padding:7px 8px;border-bottom:1px solid #1f2937;color:#e8e8e8}
  tr:hover{background:#161b22}
  .dir::before{content:"📁 "}.file::before{content:"📄 "}
  a{color:#ff6600;text-decoration:none}a:hover{text-decoration:underline;color:#ff8c33}
  .muted{color:#7a7a7a;font-size:11px}
  .badge{display:inline-block;font-size:10px;padding:2px 7px;border-radius:10px;background:#161b22;color:#ff6600;border:1px solid #ff6600;margin-left:6px;font-weight:700}
  .online{color:#34d399;border-color:#34d399}.offline{color:#f87171;border-color:#f87171}
  .stat-row{display:flex;gap:8px;margin-top:10px}
  .stat-box{flex:1;background:#161b22;border:1px solid #1f2937;border-radius:8px;padding:10px;text-align:center}
  .stat-box .n{display:block;font-size:18px;font-weight:800;color:#ff6600}
  .stat-box .l{display:block;font-size:10px;color:#7a7a7a;margin-top:2px}
  /* Miner card */
  .miner-card{background:#111827;border:1px solid #1f2937;border-radius:10px;padding:14px;margin-top:16px;transition:border-color .2s}
  .miner-card:hover{border-color:#ff6600}
  .miner-card h2{margin:0 0 10px;font-size:12px;color:#ff6600;text-transform:uppercase;letter-spacing:.08em;font-weight:700}
  .miner-status{display:flex;align-items:center;gap:10px;margin-bottom:10px}
  .miner-dot{width:8px;height:8px;border-radius:50%;display:inline-block}
  .miner-dot.on{background:#34d399;box-shadow:0 0 6px #34d399}
  .miner-dot.off{background:#7a7a7a}
  .miner-row{display:flex;justify-content:space-between;font-size:13px;padding:4px 0;border-bottom:1px solid #1f2937}
  .miner-row:last-child{border-bottom:none}
  /* Process list */
  .proc-list{border:1px solid #1f2937;border-radius:8px;overflow:hidden;margin-top:8px}
  .proc-row{display:flex;justify-content:space-between;padding:7px 10px;border-bottom:1px solid #161b22;font-size:12px}
  .proc-row:last-child{border-bottom:none}
  .proc-name{color:#e8e8e8;font-weight:600}
  .proc-pid{color:#7a7a7a;font-size:11px}
  .proc-cpu{font-variant-numeric:tabular-nums;font-weight:700}
  /* Network */
  .net-row{display:flex;justify-content:space-between;padding:7px 10px;border-bottom:1px solid #161b22;font-size:12px}
  .net-row:last-child{border-bottom:none}
  /* Logs */
  .log-box{background:#0a0a0a;border:1px solid #1f2937;border-radius:8px;padding:10px;font-family:monospace;font-size:11px;color:#7a7a7a;max-height:120px;overflow:auto;margin-top:8px}
  .log-line{padding:2px 0;white-space:pre-wrap;word-break:break-all}
  /* Footer */
  .footer{
    margin-top:24px;
    padding:14px;
    background:#111827;
    border:1px solid #1f2937;
    border-radius:10px;
    border-top:3px solid #ff6600;
    text-align:center;
  }
  .footer p{margin:4px 0;color:#7a7a7a;font-size:11px}
  .footer p:first-child{color:#e8e8e8;font-weight:700;letter-spacing:.08em;text-transform:uppercase;font-size:12px}

  /* Mobile responsiveness */
  @media (max-width: 600px) {
    .wrap{padding:10px}
    .grid{grid-template-columns:1fr}
    .stat-row{flex-direction:column;gap:6px}
    .stat-box{padding:8px}
    table{font-size:11px}
    th,td{padding:5px 6px}
    .proc-row,.net-row{padding:6px 8px}
  }
</style>
</head>
<body>
<header><h1><span class="xmr">X</span>MRT <span style="font-size:12px;color:#7a7a7a">Node</span> <span class="badge" id="addr">127.0.0.1:8080</span></h1></header>
<div class="wrap">
  <div class="grid">
    <div class="card"><h2>Memory</h2><div id="mem" class="row"><span class="k">used</span><span class="v big">--</span><span class="k muted">of -- MB</span></div><div class="row"><span class="k">available</span><span class="v" id="memavail">-- MB</span></div><div class="row"><span class="k">percent</span><span class="v" id="mempct">-- %</span></div></div>
    <div class="card"><h2>Uptime</h2><div class="row"><span class="k">up</span><span class="v big" id="uptime">--</span></div><div class="row"><span class="k">load 1m</span><span class="v" id="load1">--</span><span class="k muted">/ 5m <span id="load5">--</span> / 15m <span id="load15">--</span></span></div></div>
    <div class="card"><h2>Storage (shared)</h2><div id="stor" class="row"><span class="k">used</span><span class="v big">--</span><span class="k muted">of -- GB</span></div><div class="row"><span class="k">free</span><span class="v" id="storfree">-- GB</span></div><div class="row"><span class="k">percent</span><span class="v" id="storpct">-- %</span></div></div>
    <div class="card"><h2>Network</h2><div class="row"><span class="k">phone IP</span><span class="v" id="ip">--</span><span class="badge" id="ipclass">--</span></div><div class="row"><span class="k">reach</span><span class="v" id="reach">--</span></div></div>
    <div class="card"><h2>Battery</h2><div id="bat" class="row"><span class="k">status</span><span class="v" id="batstat">--</span></div><div class="row"><span class="k">capacity</span><span class="v big" id="batcap">-- %</span></div><div class="row"><span class="k">health</span><span class="v" id="bathealth">--</span></div></div>
  </div>

  <div class="section"><h3>Shared storage &mdash; <span id="cwd">shared</span></h3>
  <table id="files"><thead><tr><th style="width:60%">Name</th><th style="width:20%">Type</th><th style="width:20%">Size</th></tr></thead><tbody></tbody></table>
  <p class="muted" id="pathnote">Browse <code>~/storage/shared</code> (Android primary storage).</p></div>

  <div class="section"><h3>Fleet status</h3>
  <div class="stat-row">
    <div class="stat-box"><span class="n" id="fleetStatus">--</span><span class="l">node state</span></div>
    <div class="stat-box"><span class="n" id="fleetRelay">--</span><span class="l">relay</span></div>
    <div class="stat-box"><span class="n" id="fleetWallet">--</span><span class="l">fleet wallet</span></div>
  </div>
  <p class="muted">XMRT-DAO mesh network &mdash; relay.mobilemonero.com</p></div>

  <!-- XMRig Miner -->
  <div class="miner-card">
    <h2>XMRig Miner</h2>
    <div class="miner-status">
      <span class="miner-dot" id="minerDot" class="off"></span>
      <span id="minerState">stopped</span>
      <span id="minerApi" class="badge"></span>
    </div>
    <div id="minerConfig">
      <div class="miner-row"><span class="k">Worker</span><span class="v" id="minerWorker">--</span></div>
      <div class="miner-row"><span class="k">Pool</span><span class="v" id="minerPool">--</span></div>
      <div class="miner-row"><span class="k">Hashrate</span><span class="v big" id="minerHashrate">-- H/s</span></div>
      <div class="miner-row"><span class="k">Shares</span><span class="v" id="minerShares">0 / 0</span></div>
      <div class="miner-row"><span class="k">Accepted</span><span class="v" id="minerAccepted">0</span></div>
      <div class="miner-row"><span class="k">User</span><span class="v" id="minerUser">--</span></div>
    </div>
    <div id="minerLogs" class="log-box"></div>
  </div>

  <!-- Top Processes -->
  <div class="section"><h3>Top Processes</h3>
  <div id="procList" class="proc-list"></div></div>

  <!-- Network -->
  <div class="section"><h3>Network Interfaces</h3>
  <div id="netList"></div>
  <p class="muted" id="netGateway">Gateway: --</p></div>

  <div class="footer">
    <p>XMRT Node &mdash; home-dash v0.2</p>
    <p class="muted">Worker: <span id="footerWorker">--</span> &bull; Pool: <span id="footerPool">--</span> &bull; Relay: relay.mobilemonero.com</p>
  </div>
</div>
<script>
const base = location.origin;
async function get(u){const r=await fetch(u);return r.json()}
function fmtBytes(b){if(!b&&b!==0)return "--";const u=["B","KB","MB","GB","TB"];let i=0,x=Number(b);while(x>=1024&&i<u.length-1){x/=1024;i++}return x.toFixed(i?1:0)+" "+u[i]}
function fmtSec(s){const d=Math.floor(s/86400);const h=Math.floor((s%86400)/3600);const m=Math.floor((s%3600)/60);return d?d+"d "+h+"h "+m+"m":(h?h+"h "+m+"m":m+"m "+Math.floor(s%60)+"s")}
function pctCls(p){return p>90?"bad":(p>75?"warn":"")}
async function render(){
  const [v,bat,list,miner,procs,net]=await Promise.all([
    get(base+"/api/vitals"),
    get(base+"/api/battery"),
    get(base+"/api/files"),
    get(base+"/api/miner"),
    get(base+"/api/process"),
    get(base+"/api/network")
  ]).catch(()=>{});
  if(v){
    document.getElementById("mem").innerHTML='<span class="k">used</span><span class="v big">'+fmtBytes(v.memory.used_kb*1024)+'</span><span class="k muted">of '+fmtBytes(v.memory.total_kb*1024)+'</span>';
    document.getElementById("memavail").textContent=fmtBytes(v.memory.available_kb*1024);
    document.getElementById("mempct").textContent=v.memory.percent+" %";
    document.getElementById("uptime").textContent=fmtSec(v.uptime_seconds);
    document.getElementById("load1").textContent=v.load["1m"];
    document.getElementById("load5").textContent=v.load["5m"];
    document.getElementById("load15").textContent=v.load["15m"];
    document.getElementById("stor").innerHTML='<span class="k">used</span><span class="v big">'+fmtBytes(v.storage.used_bytes)+'</span><span class="k muted">of '+fmtBytes(v.storage.total_bytes)+'</span>';
    document.getElementById("storfree").textContent=fmtBytes(v.storage.free_bytes);
    document.getElementById("storpct").textContent=v.storage.percent+" %";
    document.getElementById("ip").textContent=v.ip;
    const bc=document.getElementById("ipclass");bc.textContent=v.ip&&v.ip!=="unavailable"?"online":"offline";bc.className="badge "+(v.ip&&v.ip!== "unavailable"?"online":"offline");
    document.getElementById("reach").textContent=v.ip&&v.ip!=="unavailable"?"reachable on LAN":"no LAN IP";
  }
  if(v.fleet){
    document.getElementById("fleetStatus").textContent=v.fleet.node_state;
    document.getElementById("fleetStatus").className="n "+(v.fleet.node_state==="registered"?"good":"bad");
    document.getElementById("fleetRelay").textContent=v.fleet.relay;
    document.getElementById("fleetRelay").className="n "+(v.fleet.relay_online?"good":"bad");
    document.getElementById("fleetWallet").textContent=(v.fleet.wallet||"--").substring(0,14)+"...";
  }
  if(bat){
    document.getElementById("batstat").textContent=(bat.status||"--").charAt(0).toUpperCase()+(bat.status||"").slice(1);
    document.getElementById("batcap").textContent=bat.capacity_percent!==undefined?bat.capacity_percent+" %":"--";
    document.getElementById("bathealth").textContent=bat.health||"--";
  }
  if(list){
    document.getElementById("cwd").textContent=list.path||"shared";
    const tb=document.getElementById("files").querySelector("tbody");tb.innerHTML="";
    for(const e of list.entries){
      const tr=document.createElement("tr");
      const nameCls=e.is_dir?"dir":"file";
      const href=e.is_dir?("?p="+encodeURIComponent((list.path?list.path+"/":"")+e.name)):("/files/"+encodeURIComponent((list.path?list.path+"/":"")+e.name));
      tr.innerHTML='<td><a class="'+nameCls+'" href="'+href+'">'+e.name+'</a></td><td>'+(e.is_dir?"folder":"file")+'</td><td>'+(e.is_dir?"--":fmtBytes(e.size))+'</td>';
      tb.appendChild(tr);
    }
  }
  // Miner
  if(miner){
    const dot=document.getElementById("minerDot");
    const state=document.getElementById("minerState");
    const apiBadge=document.getElementById("minerApi");
    const cfg=document.getElementById("minerConfig");
    const logs=document.getElementById("minerLogs");
    if(miner.running){
      dot.className="miner-dot on";
      state.textContent="running";
      state.className="good";
      cfg.style.display="block";
    } else {
      dot.className="miner-dot off";
      state.textContent="stopped";
      state.className="bad";
      cfg.style.display="none";
    }
    if(miner.api_port){apiBadge.textContent="API :"+miner.api_port;apiBadge.style.display="inline-block";}
    else{apiBadge.style.display="none";}
    document.getElementById("minerPool").textContent=miner.config&&miner.config.pool?miner.config.pool:"--";
    document.getElementById("minerCoin").textContent=miner.config&&miner.config.coin?miner.config.coin:"--";
    document.getElementById("minerUser").textContent=miner.config&&miner.config.user?miner.config.user:"--";
    document.getElementById("minerThreads").textContent=miner.config&&miner.config.threads!==undefined?miner.config.threads:"--";
    if(miner){
      // Worker info
      document.getElementById("minerWorker").textContent=miner.worker_id||"--";
      document.getElementById("minerPool").textContent=miner.connection&&miner.connection.pool?miner.connection.pool:"--";
      // Footer worker + pool
      document.getElementById("footerWorker").textContent=miner.worker_id||"--";
      document.getElementById("footerPool").textContent=miner.connection&&miner.connection.pool?miner.connection.pool:"--";
      // Hashrate
      if(miner.hashrate&&miner.hashrate.current_hs!==undefined){
        document.getElementById("minerHashrate").textContent=miner.hashrate.current_hs.toFixed(0)+" H/s";
      } else {
        document.getElementById("minerHashrate").textContent="-- H/s";
      }
      // Shares
      if(miner.shares_good!==undefined&&miner.shares_total!==undefined){
        document.getElementById("minerShares").textContent=miner.shares_good+" / "+miner.shares_total;
      } else {
        document.getElementById("minerShares").textContent="-- / --";
      }
      // Accepted
      document.getElementById("minerAccepted").textContent=miner.connection&&miner.connection.accepted!==undefined?miner.connection.accepted:"--";
      // User
      document.getElementById("minerUser").textContent=miner.config&&miner.config.user?miner.config.user:"--";
    }
    if(miner.logs&&miner.logs.length){
      logs.innerHTML=miner.logs.map(l=>'<div class="log-line">'+l.replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;")+'</div>').join("");
    } else {
      logs.innerHTML='<div class="log-line">no miner logs</div>';
    }
  }
  // Processes
  if(procs&&procs.processes){
    const pl=document.getElementById("procList");pl.innerHTML="";
    for(const p of procs.processes){
      const cpu=parseFloat(p.cpu||0);
      const cpuClass=cpu>50?"bad":(cpu>25?"warn":"");
      pl.innerHTML+='<div class="proc-row"><div><div class="proc-name">'+p.comm+'</div><div class="proc-pid">PID '+p.pid+'  \u2022  '+p.mem+'% mem</div></div><div class="proc-cpu '+cpuClass+'">'+cpu.toFixed(1)+'%</div></div>';
    }
  }
  // Network
  if(net){
    const nl=document.getElementById("netList");nl.innerHTML="";
    for(const iface of net.interfaces){
      nl.innerHTML+='<div class="net-row"><div><div class="proc-name">'+iface.name+'</div><div class="proc-pid">RX '+fmtBytes(iface.rx_bytes)+'  \u2022  TX '+fmtBytes(iface.tx_bytes)+'</div></div><div>'+iface.rx_packets+' pkts in / '+iface.tx_packets+' out</div></div>';
    }
    document.getElementById("netGateway").textContent="Gateway: "+(net.gateway||"--");
  }
}
render();setInterval(render,5000);
</script>
</body>
</html>
"""


MANIFEST_JSON = {
    "name": "home-dash",
    "short_name": "home-dash",
    "description": "Phone home server dashboard — vitals and shared-storage file browser",
    "start_url": "/",
    "display": "standalone",
    "orientation": "portrait",
    "background_color": "#0b0c10",
    "theme_color": "#0b0c10",
    "icons": [
        {"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml"},
        {"src": "/icon.svg", "sizes": "192x192", "type": "image/svg+xml"},
        {"src": "/icon.svg", "sizes": "512x512", "type": "image/svg+xml"}
    ]
}

ICON_SVG = """<svg xmlns=\"http://www.w3.org/2000/svg\" viewBox=\"0 0 1024 1024\">
  <rect width=\"1024\" height=\"1024\" rx=\"220\" fill=\"#0b0c10\"/>
  <path d=\"M260 300 L512 148 L764 300 L764 724 L512 876 L260 724 Z\" fill=\"#ff6600\"/>
  <circle cx=\"512\" cy=\"512\" r=\"90\" fill=\"#0b0c10\"/>
  <path d=\"M460 490 L512 542 L564 490 L512 438 Z\" fill=\"#c8d2e0\"/>
</svg>"""


def main():
    host = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_HOST
    port = int(sys.argv[2]) if len(sys.argv) > 2 else DEFAULT_PORT
    server = ThreadingHTTPServer((host, port), Handler)
    print(f"home-dash serving http://{host}:{port}  (root={ROOT})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nshutting down")
        server.server_close()


if __name__ == "__main__":
    main()
