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

        self._send_json(404, {"error": "not found"})


DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>home-dash &mdash; phone home server</title>
<style>
  *{box-sizing:border-box} body{font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;margin:0;background:#0b0c10;color:#c8d2e0}
  header{background:#111827;border-bottom:1px solid #1f2937;padding:12px 16px;position:sticky;top:0;z-index:10}
  h1{margin:0;font-size:16px;letter-spacing:.06em;color:#93c5fd}
  .wrap{max-width:760px;margin:0 auto;padding:16px}
  .grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:12px;margin-bottom:16px}
  .card{background:#111827;border:1px solid #1f2937;border-radius:10px;padding:14px}
  .card h2{margin:0 0 8px;font-size:13px;color:#60a5fa;text-transform:uppercase;letter-spacing:.05em}
  .row{display:flex;justify-content:space-between;font-size:14px;padding:4px 0;border-bottom:1px solid #1f2937}
  .row:last-child{border-bottom:none}
  .k{color:#9ca3af}.v{font-variant-numeric:tabular-nums;color:#e5e7eb}
  .big{font-size:28px;font-weight:700;color:#34d399}
  .warn{color:#fbbf24}.bad{color:#f87171}
  .section{margin-top:20px}
  .section h3{margin:0 0 8px;font-size:14px;color:#93c5fd}
  table{width:100%;border-collapse:collapse;font-size:13px}
  th{text-align:left;padding:6px 8px;color:#60a5fa;border-bottom:1px solid #1f2937}
  td{padding:6px 8px;border-bottom:1px solid #1f2937}
  tr:hover{background:#1f2937}
  .dir::before{content:"📁 "}.file::before{content:"📄 "}
  a{color:#93c5fd;text-decoration:none}a:hover{text-decoration:underline}
  .muted{color:#6b7280;font-size:12px}
  .badge{display:inline-block;font-size:11px;padding:2px 6px;border-radius:8px;background:#1f2937;color:#9ca3af;margin-left:6px}
  .online{color:#34d399}.offline{color:#f87171}
</style>
</head>
<body>
<header><h1>home-dash <span class="badge" id="addr">127.0.0.1:8080</span></h1></header>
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
</div>
<script>
const base = location.origin;
async function get(u){const r=await fetch(u);return r.json()}
function fmtBytes(b){if(!b&&b!==0)return "--";const u=["B","KB","MB","GB","TB"];let i=0,x=Number(b);while(x>=1024&&i<u.length-1){x/=1024;i++}return x.toFixed(i?1:0)+" "+u[i]}
function fmtSec(s){const d=Math.floor(s/86400);const h=Math.floor((s%86400)/3600);const m=Math.floor((s%3600)/60);return d?d+"d "+h+"h "+m+"m":(h?h+"h "+m+"m":m+"m "+Math.floor(s%60)+"s")}
function pctCls(p){return p>90?"bad":(p>75?"warn":"")}
async function render(){
  const [v,bat,list]=await Promise.all([get(base+"/api/vitals"),get(base+"/api/battery"),get(base+"/api/files")]).catch(()=>{});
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
    const bc=document.getElementById("ipclass");bc.textContent=v.ip&&v.ip!=="unavailable"?"online":"offline";bc.className="badge "+(v.ip&&v.ip!=="unavailable"?"online":"offline");
    document.getElementById("reach").textContent=v.ip&&v.ip!=="unavailable"?"reachable on LAN":"no LAN IP";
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
}
render();setInterval(render,5000);
</script>
</body>
</html>
"""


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
