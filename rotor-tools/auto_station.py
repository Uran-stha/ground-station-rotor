r"""Unattended ground station: picks passes from auto.json, tracks them, parks, repeats.

  python auto_station.py            -> run forever (real rotor; Peltrack must be running)
  python auto_station.py --plan     -> only show the schedule for the next 24 h
  python auto_station.py --dry      -> run without moving the rotor (prints only)

What it does for every pass:
  * TLEs refreshed from Celestrak (cache older than tle_refresh_hours); my-tles.txt is used first
  * satellites = the list in auto.json, plus whole "groups" (e.g. all amateur satellites)
  * overlapping passes: higher priority wins, then higher max elevation
  * before AOS: optional radio (rigctld) set to the downlink, recorder started
  * during the pass: rotor tracking (sat_track.Tracker), Doppler correction each
    second, health check (Peltrack reachable, feedback replies, antenna following)
  * after LOS: recorder stopped, decode command run, antenna parked
Everything is written to logs\station-YYYYMMDD.log; problems also to logs\alerts.log
(and to alert.webhook_url if set).
"""
import argparse
import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone

import sat_track as st

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.path.join(HERE, "auto.json")
LOG_DIR = os.path.join(HERE, "logs")
PELTRACK_LOG = os.path.normpath(os.path.join(HERE, "..", "Peltrack-main", "peltrack.log"))
C_KMS = 299792.458

DEFAULT_CONFIG = {
    "_help": "Satellites: name = Celestrak name/NORAD, priority 1 = highest. "
             "downlink_hz used for Doppler + recording. CHECK frequencies before use.",
    "satellites": [
        {"name": "SO-50", "priority": 1, "downlink_hz": 436795000, "mode": "FM", "enabled": True},
        {"name": "ISS", "priority": 2, "downlink_hz": 437800000, "mode": "FM", "enabled": True},
    ],
    "groups": [
        {"_help": "Track MANY satellites: group = a Celestrak group name (amateur, cubesat, "
                  "weather, noaa, ...) or my-tles (all of my-tles.txt). Set enabled true to use.",
         "group": "amateur", "priority": 5, "enabled": False, "skip_norad": []},
    ],
    "min_max_el": 15,
    "tle_refresh_hours": 12,
    "pre_position_s": 120,
    "rig": {
        "_help": "Doppler: start Hamlib rigctld for your radio first, e.g. "
                 "rigctld -m <model> -r COMx -t 4532. Then set enabled true.",
        "enabled": False, "host": "localhost", "port": 4532,
        "step_hz": 500, "set_mode": True,
    },
    "recorder": {
        "_help": "Command started at AOS and stopped at LOS. {file} = path without extension, "
                 "{freq} = downlink Hz, {sat} = name. Example for RTL-SDR (rtl_fm + sox): "
                 "cmd /c rtl_fm -f {freq} -M fm -s 48k - | sox -t raw -r 48k -e s -b 16 -c 1 - {file}.wav",
        "enabled": False, "command": "", "folder": "recordings",
    },
    "decode": {
        "_help": "Run after each recording, e.g. a telemetry/APRS/SSTV decoder. {file} as above.",
        "enabled": False, "command": "",
    },
    "alert": {"webhook_url": "", "_help": "Optional: e.g. https://ntfy.sh/<your-topic> (POST text)."},
    "health": {"max_track_error_deg": 15, "error_grace_s": 20},
}


# ---------------------------------------------------------------- logging / alerts
class Log:
    def __init__(self, cfg):
        os.makedirs(LOG_DIR, exist_ok=True)
        self.cfg = cfg

    def __call__(self, msg):
        line = "%s  %s" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg)
        print(line)
        path = os.path.join(LOG_DIR, "station-%s.log" % datetime.now().strftime("%Y%m%d"))
        with open(path, "a", encoding="utf-8") as f:
            f.write(line + "\n")

    def alert(self, msg):
        self("!! ALERT: " + msg)
        with open(os.path.join(LOG_DIR, "alerts.log"), "a", encoding="utf-8") as f:
            f.write("%s  %s\n" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg))
        print("\a", end="")
        url = self.cfg.get("alert", {}).get("webhook_url")
        if url:
            try:
                urllib.request.urlopen(urllib.request.Request(
                    url, data=("Rotor: " + msg).encode(), method="POST"), timeout=10)
            except OSError as err:
                self("   (could not send webhook: %s)" % err)


def load_config():
    if not os.path.exists(CONFIG):
        with open(CONFIG, "w", encoding="utf-8") as f:
            json.dump(DEFAULT_CONFIG, f, indent=2)
    with open(CONFIG, encoding="utf-8") as f:
        cfg = json.load(f)
    for k, v in DEFAULT_CONFIG.items():
        cfg.setdefault(k, v)
    return cfg


# ---------------------------------------------------------------- radio (Doppler)
class Rig:
    """Talks to Hamlib rigctld over TCP: 'F <hz>' sets frequency, 'M FM 0' sets mode."""

    def __init__(self, cfg, log):
        self.cfg, self.log, self.sock, self.last_hz = cfg, log, None, None

    def _cmd(self, text):
        try:
            if self.sock is None:
                self.sock = socket.create_connection((self.cfg["host"], self.cfg["port"]), timeout=3)
            self.sock.sendall((text + "\n").encode())
            return self.sock.recv(256).decode(errors="replace").strip()
        except OSError as err:
            self.log("   rig: %s (is rigctld running?)" % err)
            self.sock = None
            return None

    def start(self, sat_cfg):
        self.last_hz = None
        if self.cfg.get("set_mode") and sat_cfg.get("mode"):
            self._cmd("M %s 0" % sat_cfg["mode"])

    def tune(self, hz):
        if self.last_hz is None or abs(hz - self.last_hz) >= self.cfg.get("step_hz", 500):
            if self._cmd("F %d" % hz) is not None:
                self.last_hz = hz

    def close(self):
        if self.sock:
            self.sock.close()
            self.sock = None


# ---------------------------------------------------------------- recorder
class Recorder:
    def __init__(self, cfg, log):
        self.cfg, self.log, self.proc, self.file = cfg, log, None, None

    def start(self, sat_name, freq, los=None):
        if not (self.cfg.get("enabled") and self.cfg.get("command")):
            return
        folder = os.path.join(HERE, self.cfg.get("folder", "recordings"))
        os.makedirs(folder, exist_ok=True)
        safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in sat_name)
        self.file = os.path.join(folder, "%s_%s" % (datetime.now().strftime("%Y%m%d_%H%M%S"), safe))
        cmd = self.cfg["command"].format(file=self.file, freq=int(freq or 0), sat=sat_name,
                                         los=(los or datetime.now(timezone.utc)).isoformat(),
                                         here=HERE)
        self.log("   recorder start: %s" % cmd)
        try:
            self.proc = subprocess.Popen(cmd, shell=True,
                                         creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
        except OSError as err:
            self.log.alert("Recorder did not start: %s" % err)
            self.proc = None

    def stop(self):
        if not self.proc:
            return None
        self.log("   recorder stop")
        try:   # ask nicely first (pluto_rec closes its WAV files), then kill the tree
            self.proc.send_signal(getattr(__import__("signal"), "CTRL_BREAK_EVENT", 15))
            self.proc.wait(timeout=15)
            self.proc = None
            return self.file
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
        try:   # kill the whole tree (cmd /c a | b)
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(self.proc.pid)],
                           capture_output=True, timeout=15)
        except (OSError, subprocess.SubprocessError):
            self.proc.kill()
        self.proc = None
        return self.file


# ---------------------------------------------------------------- health check
class Health:
    """Watches Peltrack reachability, its log for lost feedback, and tracking error."""

    def __init__(self, cfg, log):
        self.cfg, self.log = cfg.get("health", {}), log
        self.log_pos = os.path.getsize(PELTRACK_LOG) if os.path.exists(PELTRACK_LOG) else 0
        self.err_since = None
        self.alerted = set()

    def _once(self, key, msg):
        if key not in self.alerted:
            self.alerted.add(key)
            self.log.alert(msg)

    def check_peltrack_log(self):
        if not os.path.exists(PELTRACK_LOG):
            return
        size = os.path.getsize(PELTRACK_LOG)
        if size < self.log_pos:
            self.log_pos = 0            # Peltrack restarted, new file
        if size == self.log_pos:
            return
        with open(PELTRACK_LOG, encoding="utf-8", errors="replace") as f:
            f.seek(self.log_pos)
            new = f.read()
        self.log_pos = size
        # Watch the Peltrack log for trouble. "Feedback haraayo" and "atkiyo" are the
        # old (Nepali) wording of the same messages, kept so older log lines still match.
        for key, words in (("feedback", ("No reply", "Feedback haraayo", "Feedback lost", "does not answer")),
                           ("serial", ("Serial port lost", "Reconnect to")),
                           ("stall", ("atkiyo", "stuck at"))):
            if any(w in new for w in words):
                self._once(key, {"feedback": "Rotor stopped answering position queries (supply / wiring / reset?).",
                                 "serial": "USB-RS485 adapter lost.",
                                 "stall": "A rotor axis is stuck (limit / stall)."}[key])

    def check_tracking(self, az, el, pos):
        if pos is None or el < 3:
            self.err_since = None
            return
        err = max(st.ang_diff(az, pos[0]) if el < 80 else 0.0, abs(max(el, 0) - pos[1]))
        if err > self.cfg.get("max_track_error_deg", 15):
            self.err_since = self.err_since or time.time()
            if time.time() - self.err_since > self.cfg.get("error_grace_s", 20):
                self._once("track", "Antenna is %.0f deg away from the satellite (stuck?)." % err)
        else:
            self.err_since = None


# ---------------------------------------------------------------- scheduling
def build_schedule(cfg, geo, log, hours=24, start=None):
    """All passes of all enabled satellites, conflicts resolved."""
    now = start or datetime.now(timezone.utc)
    cands = []
    todo, seen = [], set()          # (satellite, its settings), each NORAD number once
    for sc in cfg["satellites"]:
        if not sc.get("enabled", True):
            continue
        try:
            sat = st.fetch_tle(sc["name"])
        except SystemExit as err:
            log.alert("TLE not found: %s (%s)" % (sc["name"], err))
            continue
        seen.add(sat.model.satnum)
        todo.append((sat, sc))
    # "groups": many satellites at once (a Celestrak group, or everything in my-tles.txt).
    # Satellites already in "satellites" keep their own settings (priority, downlink_hz).
    for g in cfg.get("groups", []):
        if not g.get("enabled", False):
            continue
        sats = st.load_group(g["group"])
        if not sats:
            log.alert("TLE group not found / empty: %s" % g["group"])
        skip = set(int(n) for n in g.get("skip_norad", []))
        for sat in sats:
            if sat.model.satnum in seen or sat.model.satnum in skip:
                continue
            seen.add(sat.model.satnum)
            todo.append((sat, {"name": sat.name.strip(), "priority": g.get("priority", 9),
                               "downlink_hz": None, "group": g["group"]}))
    for sat, sc in todo:
        for p in geo.passes(sat, hours, cfg["min_max_el"], start=now - timedelta(minutes=15)):
            if p["los"] > now + timedelta(seconds=60):
                p["sat"], p["cfg"] = sat, sc
                cands.append(p)
    # priority, then elevation: greedy pick without overlap (incl. pre-position + park time)
    cands.sort(key=lambda p: (p["cfg"].get("priority", 9), -p["max_el"]))
    chosen = []
    gap = timedelta(seconds=cfg["pre_position_s"])
    for p in cands:
        if all(p["aos"] - gap > q["los"] or p["los"] + gap < q["aos"] for q in chosen):
            chosen.append(p)
    chosen.sort(key=lambda p: p["aos"])
    return chosen


def print_schedule(sched):
    print("\n  Schedule (local time)")
    print("  AOS              LOS        Max-El  Satellite        Wrap")
    for p in sched:
        print("  %s   %s   %5.1f   %-15s  %s" % (
            st.fmt_local(p["aos"]), st.fmt_local(p["los"])[6:], p["max_el"], p["cfg"]["name"],
            p["wrap"] and "yes" or "-"))
    if not sched:
        print("  (no passes)")


# ---------------------------------------------------------------- one pass
def do_pass(p, cfg, geo, rotor, log, dry, sim=False):
    sc, sat = p["cfg"], p["sat"]
    log("=== %s  AOS %s  max el %.0f  LOS %s" % (sc["name"], st.fmt_local(p["aos"]), p["max_el"],
                                                st.fmt_local(p["los"])))
    trk = st.Tracker(geo, sat, rotor, step=1.5, lead=1.0)
    health = Health(cfg, log)
    rig = Rig(cfg["rig"], log) if cfg["rig"].get("enabled") and not dry else None
    rec = Recorder(cfg["recorder"], log) if not dry else Recorder({}, log)
    f0 = sc.get("downlink_hz")
    state = {"rec_on": False, "last_rr": None}

    def on_tick(now, az, el, km, pos):
        health.check_peltrack_log()
        health.check_tracking(az, el, pos)
        if el > -1 and not state["rec_on"]:
            state["rec_on"] = True
            if f0:      # no downlink_hz (e.g. a group satellite) -> track only, no recording
                rec.start(sc["name"], f0, p["los"])
            elif rec.cfg.get("enabled"):
                log("   no downlink_hz for %s: tracking only, not recording" % sc["name"])
            if rig:
                rig.start(sc)
        if rig and f0 and el > -1:
            # range rate from 1 s difference -> Doppler for the downlink
            _, _, k1 = geo.azel(sat, now)
            _, _, k2 = geo.azel(sat, now + timedelta(seconds=1))
            rr = k2 - k1                        # km/s, + = going away
            rig.tune(int(round(f0 * (1 - rr / C_KMS))))

    trk.on_tick = on_tick
    try:
        trk.run_pass(p, simulate=sim)
    except OSError as err:
        log.alert("Lost the connection to Peltrack: %s" % err)
    finally:
        f = rec.stop()
        if rig:
            rig.close()
        try:
            if not trk.aborted:
                trk.park()
        except OSError as err:
            log.alert("Could not park: %s" % err)
    if trk.aborted:
        log.alert("%s dropped: the rotor lost power or was not started. Press START in the panel." % sc["name"])
    else:
        log("=== %s finished, parked." % sc["name"])
    if f and cfg["decode"].get("enabled") and cfg["decode"].get("command"):
        cmd = cfg["decode"]["command"].format(file=f, freq=int(f0 or 0), sat=sc["name"])
        log("   decode: %s" % cmd)
        subprocess.Popen(cmd, shell=True)
    return trk.aborted


# ---------------------------------------------------------------- main loop
def wait_peltrack(log, host, port):
    warned = False
    while True:
        try:
            socket.create_connection((host, port or st.control_port()), timeout=3).close()
            return
        except OSError:
            if not warned:
                log.alert("Peltrack (port %d) is not running. Start Peltrack; waiting..." % (port or st.control_port()))
                warned = True
            time.sleep(30)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--plan", action="store_true", help="show the next 24 h schedule only")
    ap.add_argument("--dry", action="store_true", help="do not move the rotor, print only")
    ap.add_argument("--sim", action="store_true", help="dry + first pass 30x fast-forward (test)")
    ap.add_argument("--host", default="localhost")
    ap.add_argument("--port", type=int, default=None, help="default: found by itself")
    a = ap.parse_args()

    cfg = load_config()
    log = Log(cfg)
    st.TLE_MAX_AGE_H = float(cfg.get("tle_refresh_hours", 12))
    if a.sim:
        a.dry = True
    geo = st.Geo(st.load_station())
    if a.plan:
        print_schedule(build_schedule(cfg, geo, log))
        return

    if not a.dry:
        st.claim_rotor("Auto station")
    log("Auto station started (%s). Ctrl+C to stop." % ("DRY" if a.dry else "REAL"))
    if not a.dry:
        wait_peltrack(log, a.host, a.port)
    rotor = st.Rotor(a.host, a.port, a.dry)
    parked = False
    dropped = None         # LOS of a pass we gave up: do not pick it again
    try:
        while True:
            cfg = load_config()                       # edits to auto.json apply at the next pass
            sched = [p for p in build_schedule(cfg, geo, log) if dropped is None or p["aos"] > dropped]
            if not sched:
                log("No pass in the next 24 h; checking again in 1 hour.")
                time.sleep(3600)
                continue
            p = sched[0]
            print_schedule(sched[:6])
            wait = (p["aos"] - datetime.now(timezone.utc)).total_seconds() - cfg["pre_position_s"]
            if wait > 0 and not a.sim:
                if not parked:
                    st.Tracker(geo, p["sat"], rotor, 1.5, 1.0).park()
                    parked = True
                log("Next: %s at %s (in %d min). Waiting..." % (
                    p["cfg"]["name"], st.fmt_local(p["aos"]), wait / 60))
                while wait > 0:
                    time.sleep(min(60, wait))
                    wait = (p["aos"] - datetime.now(timezone.utc)).total_seconds() - cfg["pre_position_s"]
            if not a.dry:
                wait_peltrack(log, a.host, a.port)
            if do_pass(p, cfg, geo, rotor, log, a.dry, a.sim):
                dropped = p["los"]
            parked = True
            if a.sim:
                break
            time.sleep(10)
    except KeyboardInterrupt:
        log("Stopped (Ctrl+C).")
        rotor.stop()


if __name__ == "__main__":
    main()
