#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Shelly-Übersicht – lokale Webseite ohne Home Assistant und ohne externe Abhängigkeiten.

- Scannt beim Start das lokale Netz nach Shelly-Geräten (Gen1 + Gen2/3/4).
- Fragt die Geräte direkt per lokaler API ab (http://<ip>/rpc/Shelly.GetStatus bzw. /status).
- Zeigt aktuelle Leistung, Tages-Ökologie (per Integration aus dem Serverstart,
  Reset um Mitternacht), Temperaturen und schaltbare Relais.
- Aktualisierung im Browser alle 4 s, Schalten per Klick.

Start:   python3 shelly_dashboard.py            (Port 8090)
Aufruf:  http://<rechner-ip>:8090/
Endpunkte: /  (Seite), /data (JSON), /toggle?ip=..&id=..&on=1, /rescan
"""

import concurrent.futures as cf
import datetime
import json
import os
import re
import threading
import time
import urllib.request
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("SHELLY_PORT", "8090"))
SUBNET = os.environ.get("SHELLY_SUBNET", "192.168.179")
POLL_INTERVAL = 4          # Sekunden zwischen den Abfragen der Geräte
# Cache: im HA-Add-on liegt /data persistent vor, sonst neben dem Skript
_DATA_DIR = "/data" if os.path.isdir("/data") else os.path.dirname(os.path.abspath(__file__))
CACHE_FILE = os.path.join(_DATA_DIR, "shelly_devices.json")

# Private Geräteliste (Namen/Modelle für Geräte, die selbst keinen Namen
# liefern, v. a. Gen1). Liegt bewusst NICHT im Skript/Repo, sondern als
# JSON-Datei; gesucht in dieser Reihenfolge:
#   /data/devices.json            (HA-Add-on: persistenter Datenordner)
#   /config/devices.json          (HA-Add-on: konfigurierbarer Home-Assistant-Ordner)
#   devices.json neben diesem Skript (Normalbetrieb)
# Format: {"MAC": {"name": "...", "model": "...", "no_switch": true}}
# (model und no_switch sind optional; no_switch blendet den Schalter aus)
MAC_NAMES = {}
MAC_MODELS = {}
NO_SWITCH = set()   # MACs, deren Relais auf der Webseite nicht schaltbar sind
for _pf in ("/data/devices.json", "/config/devices.json",
            os.path.join(os.path.dirname(os.path.abspath(__file__)), "devices.json")):
    if os.path.exists(_pf):
        try:
            for _mac, _e in json.load(open(_pf, encoding="utf-8")).items():
                _mac = _mac.upper()
                if isinstance(_e, str):
                    MAC_NAMES[_mac] = _e
                elif isinstance(_e, dict):
                    if _e.get("name"):
                        MAC_NAMES[_mac] = _e["name"]
                    if _e.get("model"):
                        MAC_MODELS[_mac] = _e["model"]
                    if _e.get("no_switch"):
                        NO_SWITCH.add(_mac)
            print(f"[shelly] Geräteliste geladen: {_pf} ({len(MAC_NAMES)} Einträge"
                  + (f", {len(NO_SWITCH)} ohne Schalter" if NO_SWITCH else "") + ")")
            break
        except Exception as e:
            print(f"[shelly] Geräteliste {_pf} unlesbar: {e}")

MODEL_NAMES = {
    "SNSW-001P16EU": "Shelly Plus 1PM",
    "S4SW-001P8EU":  "Shelly 1PM Mini Gen4",
    "S3SW-001P16EU": "Shelly 1PM Gen3",
    "S4EM-001PXCEU16": "Shelly EM Mini Gen4",
    "SNPL-00112EU":  "Shelly Plus Plug S",
    "S4SW-001P16EU": "Shelly 1PM Gen4",
}

lock = threading.Lock()
devices = {}          # ip -> geräte-dict
last_poll = 0.0


# ---------------------------------------------------------------- HTTP-Helfer
def http_get(url, timeout=2.5):
    req = urllib.request.Request(url, headers={"User-Agent": "shelly-dashboard"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def http_post_json(url, payload, timeout=2.5):
    data = json.dumps(payload).encode()
    req = urllib.request.Request(url, data=data,
                                 headers={"User-Agent": "shelly-dashboard",
                                          "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read() or b"{}")


# ---------------------------------------------------------------- Erkennung
def _probe(ip):
    """Liefert (api, status-dict) oder None."""
    try:
        return ("gen2", http_get(f"http://{ip}/rpc/Shelly.GetStatus", 1.2))
    except Exception:
        pass
    try:
        d = http_get(f"http://{ip}/status", 1.2)
        if isinstance(d, dict) and ("relays" in d or "meters" in d or "emeters" in d):
            return ("gen1", d)
    except Exception:
        pass
    return None


def scan_network():
    """Scannt das Subnetz parallel nach Shellys."""
    ips = [f"{SUBNET}.{i}" for i in range(1, 255)]
    found = []
    with cf.ThreadPoolExecutor(max_workers=64) as ex:
        for ip, res in zip(ips, ex.map(_probe, ips)):
            if res:
                found.append((ip, res[0], res[1]))
    return found


def device_name(gen, ip, status):
    """Name: Gerätename (Gen2) oder MAC-Tabelle (Gen1), sonst MAC/IP."""
    if gen == "gen2":
        try:
            info = http_get(f"http://{ip}/rpc/Shelly.GetDeviceInfo", 1.5)
            mac = (info.get("mac") or "").upper()
            model = info.get("model") or ""
            name = info.get("name")
        except Exception:
            mac, model, name = "", "", None
    else:
        mac = (status.get("mac") or "").upper()
        model = ""
        name = None
    if not name:
        name = MAC_NAMES.get(mac)
    if not name:
        name = f"Shelly …{mac[-6:]}" if mac else ip
    model = MODEL_NAMES.get(model, model)
    if not model:
        model = MAC_MODELS.get(mac, "")
    return name, mac, model


# ---------------------------------------------------------------- Parsen
def parse_gen2(status):
    relays, channels, temps = [], [], []
    for k, v in status.items():
        if not isinstance(v, dict):
            continue
        if k.startswith("switch:"):
            idx = int(k.split(":")[1])
            relays.append({"id": idx, "on": bool(v.get("output"))})
            if v.get("apower") is not None:
                channels.append({"label": f"Kanal {idx}", "power": v["apower"]})
            t = (v.get("temperature") or {}).get("tC")
            if t is not None:
                temps.append({"label": "Gerät", "tC": t})
        elif re.match(r"^em\d*:\d+$", k):
            idx = int(k.split(":")[1])
            p = v.get("act_power", v.get("apower"))
            if p is not None:
                channels.append({"label": f"Phase {idx + 1}", "power": p})
        elif re.match(r"^em\d*data:\d+$", k):
            pass  # Zähler stehen separat nicht als Leistung zur Verfügung
        elif re.match(r"^temperature:\d+$", k):
            t = v.get("tC")
            if t is not None:
                temps.append({"label": f"Sensor {int(k.split(':')[1])}", "tC": t})
    return relays, channels, temps


def parse_gen1(status):
    relays = []
    for i, r in enumerate(status.get("relays", [])):
        relays.append({"id": i, "on": bool(r.get("ison", r.get("on")))})
    channels = []
    for i, m in enumerate(status.get("meters", [])):
        if m.get("power") is not None:
            channels.append({"label": f"Kanal {i}", "power": m["power"]})
    for i, m in enumerate(status.get("emeters", [])):
        if m.get("power") is not None:
            channels.append({"label": f"Phase {i + 1}", "power": m["power"]})
    return relays, channels, []


def refresh_device(ip, gen, status):
    """Holt Status und aktualisiert den Cache (inkl. Tages-Integration)."""
    now = time.time()
    with lock:
        d = devices.setdefault(ip, {"ip": ip, "gen": gen})
        relays, channels, temps = (parse_gen2(status) if gen == "gen2"
                                   else parse_gen1(status))
        power = sum(c["power"] for c in channels)
        # Tages-Integration (Reset um Mitternacht lokaler Zeit)
        day = datetime.date.today().isoformat()
        if d.get("day") != day:
            d["day"] = day
            d["today_wh"] = 0.0
        last = d.get("last_ts")
        if last and d.get("ok", True):
            dt = min(now - last, POLL_INTERVAL * 4)
            d["today_wh"] = d.get("today_wh", 0.0) + power * dt / 3600.0
        d.update({
            "ok": True, "last_ts": now, "relays": relays,
            "no_switch": (d.get("mac") or "").upper() in NO_SWITCH,
            "channels": channels, "temps": temps, "power_w": power,
            "rssi": (status.get("wifi") or status.get("wifi_sta") or {}).get("rssi"),
            "uptime": (status.get("sys") or {}).get("uptime"),
        })


# ---------------------------------------------------------------- Poll-Schleife
def poll_all():
    global last_poll
    with lock:
        snapshot = [(ip, d["gen"]) for ip, d in devices.items()]
    if not snapshot:
        return
    def one(item):
        ip, gen = item
        try:
            url = (f"http://{ip}/rpc/Shelly.GetStatus" if gen == "gen2"
                   else f"http://{ip}/status")
            refresh_device(ip, gen, http_get(url))
        except Exception:
            with lock:
                if ip in devices:
                    devices[ip]["ok"] = False
    with cf.ThreadPoolExecutor(max_workers=16) as ex:
        list(ex.map(one, snapshot))
    last_poll = time.time()


def poller():
    while True:
        try:
            poll_all()
        except Exception:
            pass
        time.sleep(POLL_INTERVAL)


# ---------------------------------------------------------------- Start/Scan
def register(ip, gen, status):
    name, mac, model = device_name(gen, ip, status)
    with lock:
        d = devices.setdefault(ip, {})
        d.update({"ip": ip, "gen": gen, "name": name, "mac": mac,
                  "model": model, "ok": False, "last_ts": None,
                  "day": datetime.date.today().isoformat(),
                  "today_wh": d.get("today_wh", 0.0),
                  "relays": [], "channels": [], "temps": [],
                  "power_w": None, "rssi": None})


def initial_scan():
    found = scan_network()
    if not found and os.path.exists(CACHE_FILE):
        try:  # Notfall: letzte bekannte Liste versuchen
            found = [(e["ip"], e["gen"], None)
                     for e in json.load(open(CACHE_FILE)) if e.get("ip")]
        except Exception:
            found = []
    for ip, gen, status in found:
        register(ip, gen, status or {})
    # Namen/Model nachtragen (benötigt HTTP)
    for ip, d in list(devices.items()):
        try:
            st = http_get(f"http://{ip}/rpc/Shelly.GetStatus"
                          if d["gen"] == "gen2" else f"http://{ip}/status", 2.0)
            name, mac, model = device_name(d["gen"], ip, st)
            d.update({"name": name, "mac": mac, "model": model})
            refresh_device(ip, d["gen"], st)
        except Exception:
            d.setdefault("name", MAC_NAMES.get((d.get("mac") or "").upper(), ip))
    save_cache()
    print(f"[shelly] {len(devices)} Geräte gefunden:",
          ", ".join(sorted(d.get('name', ip) for ip, d in devices.items())))


def save_cache():
    try:
        with lock:
            data = [{"ip": d["ip"], "gen": d["gen"], "mac": d.get("mac"),
                     "name": d.get("name")} for d in devices.values()]
        json.dump(data, open(CACHE_FILE, "w"), indent=1)
    except Exception:
        pass


# ---------------------------------------------------------------- Webseite
PAGE = """<!doctype html>
<html lang="de"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Shelly Übersicht</title>
<style>
:root{--bg:#10141a;--card:#1a212b;--txt:#e8edf2;--dim:#8b98a5;--on:#2ecc71;--off:#3a4552;--warn:#e67e22}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--txt);font-family:-apple-system,'Segoe UI',Roboto,sans-serif}
header{padding:14px 18px;display:flex;flex-wrap:wrap;gap:10px;align-items:baseline;
       position:sticky;top:0;background:var(--bg);border-bottom:1px solid #232c38;z-index:5}
h1{font-size:1.15rem;margin:0}
#sum{font-size:1.05rem;color:var(--dim)}
#sum b{color:var(--txt)}
#stamp{color:var(--dim);font-size:.8rem;margin-left:auto}
button.rescan{background:var(--off);color:var(--txt);border:0;border-radius:8px;padding:6px 12px;cursor:pointer}
.grid{display:grid;gap:12px;padding:14px;grid-template-columns:repeat(auto-fill,minmax(280px,1fr))}
.card{background:var(--card);border-radius:14px;padding:14px 16px;display:flex;flex-direction:column;gap:6px}
.row1{display:flex;align-items:center;gap:8px}
.dot{width:10px;height:10px;border-radius:50%;background:var(--on);flex:0 0 auto}
.dot.off{background:#e74c3c}
.name{font-weight:600;font-size:1.02rem}
.model{color:var(--dim);font-size:.78rem;margin-left:auto;text-align:right}
.power{font-size:1.9rem;font-weight:700;line-height:1.1}
.power small{font-size:.9rem;color:var(--dim);font-weight:400}
.sub{color:var(--dim);font-size:.85rem}
.chan{color:var(--dim);font-size:.82rem}
.temps{color:#7fb3d5;font-size:.85rem}
.toggle{margin-top:8px;border:0;border-radius:12px;padding:14px;font-size:1.05rem;font-weight:600;
        cursor:pointer;background:var(--off);color:var(--txt)}
.toggle.on{background:var(--on);color:#08240f}
.err{color:#e74c3c;font-size:.85rem}
</style></head><body>
<header>
  <h1>⚡ Shelly-Übersicht</h1>
  <span id="sum">Lade…</span>
  <button class="rescan" onclick="rescan()">Netz neu scannen</button>
  <span id="stamp"></span>
</header>
<div class="grid" id="grid"></div>
<script>
const fmtW = w => w==null ? '–' : (Math.abs(w)>=1000 ? (w/1000).toFixed(2).replace('.',',')+' kW'
                    : (Math.abs(w)>=100 ? Math.round(w) : w.toFixed(1).replace('.',','))+' W');
const fmtKwh = wh => (wh/1000).toFixed(wh>=10000?1:2).replace('.',',')+' kWh';
let busy = {};
async function load(){
  try{
    const r = await fetch('/data'); const d = await r.json();
    const grid = document.getElementById('grid');
    let total = 0;
    for(const dev of d.devices){ if(dev.ok && dev.power_w!=null) total += dev.power_w; }
    document.getElementById('sum').innerHTML =
      `<b>${d.devices.length} Geräte</b> · gesamt <b>${fmtW(total)}</b>`;
    document.getElementById('stamp').textContent =
      'Stand ' + new Date(d.ts*1000).toLocaleTimeString('de-DE');
    const keys = d.devices.map(x=>x.ip).join('|');
    if(grid.dataset.keys !== keys){ render(grid, d.devices); grid.dataset.keys = keys; }
    update(d.devices);
  }catch(e){ document.getElementById('stamp').textContent='Verbindung zum Server verloren'; }
}
function render(grid, devs){
  grid.innerHTML = devs.map(dev=>`
   <div class="card" id="c-${dev.ip}">
     <div class="row1"><span class="dot ${dev.ok?'':'off'}" id="dot-${dev.ip}"></span>
       <span class="name" id="name-${dev.ip}">${dev.name}</span>
       <span class="model">${dev.model||''}<br>${dev.ip}${dev.rssi!=null?' · '+dev.rssi+' dBm':''}</span></div>
     <div class="power" id="pow-${dev.ip}">–</div>
     <div class="sub" id="sub-${dev.ip}"></div>
     <div class="chan" id="chan-${dev.ip}"></div>
     <div class="temps" id="temp-${dev.ip}"></div>
     <div id="rel-${dev.ip}"></div>
     <div class="err" id="err-${dev.ip}"></div>
   </div>`).join('');
}
function update(devs){
  for(const dev of devs){
    const ip = dev.ip;
    const el = id => document.getElementById(id);
    if(!el('pow-'+ip)) continue;
    el('dot-'+ip).className = 'dot ' + (dev.ok?'':'off');
    el('pow-'+ip).innerHTML = dev.ok && dev.power_w!=null
      ? fmtW(dev.power_w) : '<span style="color:var(--dim)">offline</span>';
    el('sub-'+ip).textContent = dev.ok ? 'Heute: ' + fmtKwh(dev.today_wh||0) + ' (ab Serverstart)' : '';
    el('chan-'+ip).textContent = (dev.channels||[])
      .filter(c=>dev.channels.length>1).map(c=>c.label+': '+fmtW(c.power)).join(' · ');
    el('temp-'+ip).textContent = (dev.temps||[]).map(t=>t.label+': '+t.tC.toFixed(1).replace('.',',')+' °C').join(' · ');
    el('err-'+ip).textContent = dev.ok ? '' : 'Gerät nicht erreichbar';
    const rel = el('rel-'+ip);
    const want = dev.no_switch ? '' : (dev.relays||[]).map(r=>`
      <button class="toggle ${r.on?'on':''}" id="t-${ip}-${r.id}"
        onclick="toggle('${ip}',${r.id})">${r.on?'AN':'AUS'}</button>`).join(' ');
    if(rel.dataset.want !== want){ rel.innerHTML = want; rel.dataset.want = want; }
  }
}
async function toggle(ip, id){
  const btn = document.getElementById('t-'+ip+'-'+id);
  const key = ip+':'+id;
  if(busy[key]) return; busy[key] = true;
  const on = !btn.classList.contains('on');
  btn.textContent = '…';
  try{ await fetch(`/toggle?ip=${ip}&id=${id}&on=${on?1:0}`); }catch(e){}
  busy[key] = false;
  setTimeout(load, 400);
}
async function rescan(){
  document.getElementById('stamp').textContent='Scanne Netzwerk…';
  try{ await fetch('/rescan'); }catch(e){}
  setTimeout(load, 1500);
}
load(); setInterval(load, 4000);
</script></body></html>
"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype):
        if isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        if u.path == "/":
            self._send(200, PAGE, "text/html; charset=utf-8")
        elif u.path == "/data":
            with lock:
                devs = sorted(devices.values(),
                              key=lambda d: d.get("name", d["ip"]).lower())
                out = [{k: d.get(k) for k in
                        ("ip", "name", "model", "gen", "ok", "power_w",
                         "today_wh", "channels", "relays", "no_switch",
                         "temps", "rssi")}
                       for d in devs]
            self._send(200, json.dumps({"ts": time.time(), "devices": out}),
                       "application/json")
        elif u.path == "/toggle":
            q = urllib.parse.parse_qs(u.query)
            try:
                ip = q["ip"][0]
                rid = int(q["id"][0])
                on = q.get("on", ["1"])[0] not in ("0", "false", "off")
                if (devices.get(ip, {}).get("mac") or "").upper() in NO_SWITCH:
                    self._send(403, '{"ok":false,"err":"Schalten fuer dieses Geraet ist deaktiviert"}',
                               "application/json")
                    return
                gen = devices.get(ip, {}).get("gen", "gen2")
                if gen == "gen2":
                    http_post_json(f"http://{ip}/rpc/Switch.Set",
                                   {"id": rid, "on": on}, 2.5)
                else:
                    http_get(f"http://{ip}/relay/{rid}?turn={'on' if on else 'off'}", 2.5)
                threading.Timer(1.0, lambda ip=ip: refresh_after_toggle(ip)).start()
                self._send(200, '{"ok":true}', "application/json")
            except Exception as e:
                self._send(500, json.dumps({"ok": False, "err": str(e)}),
                           "application/json")
        elif u.path == "/rescan":
            threading.Thread(target=lambda: (initial_scan(), poll_all()),
                             daemon=True).start()
            self._send(200, '{"ok":true}', "application/json")
        else:
            self._send(404, "not found", "text/plain")

    def do_POST(self):
        self.do_GET()


def refresh_after_toggle(ip):
    try:
        gen = devices.get(ip, {}).get("gen", "gen2")
        st = http_get(f"http://{ip}/rpc/Shelly.GetStatus" if gen == "gen2"
                      else f"http://{ip}/status", 2.0)
        refresh_device(ip, gen, st)
    except Exception:
        pass


def main():
    print(f"[shelly] scanne {SUBNET}.0/24 …")
    initial_scan()
    if not devices:
        print("[shelly] WARNUNG: keine Geräte gefunden!")
    threading.Thread(target=poller, daemon=True).start()
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"[shelly] läuft auf http://0.0.0.0:{PORT}/")
    srv.serve_forever()


if __name__ == "__main__":
    main()