"""Ground station control panel: a small web page on http://localhost:8080
(or the next free port, 8090 and up, if another program already uses 8080)

Buttons instead of double-clicking the .bat files. Only this PC can open it
(it listens on 127.0.0.1). Programs it starts open in their own console window,
exactly like the .bat files, so you can still read their output there.

Start:  0-panel.bat   (or: venv-sat\\Scripts\\python.exe panel.py)
"""
import http.client
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
PY = os.path.join(HERE, "venv-sat", "Scripts", "python.exe")
if not os.path.exists(PY):
    PY = sys.executable
PELTRACK = os.path.normpath(os.path.join(HERE, "..", "Peltrack-main"))
STATION = os.path.join(HERE, "station.json")
LOCK = os.path.join(HERE, "tracking.lock")
PELLOG = os.path.join(PELTRACK, "peltrack.log")
PORTS = [int(os.environ.get("PANEL_PORT", "8080"))] + list(range(8090, 8110))   # first free one is used
PANEL_ID = "ground-station-panel"     # /ping answer: how a second start finds the running panel
ROT_PORT = os.environ.get("PANEL_ROTCTL_PORT")   # tests use a fake Peltrack
NEW_CONSOLE = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
SAT_RE = re.compile(r"^[A-Za-z0-9 ()\-._+/,]{1,60}$")   # satellite name or NORAD number

jobs = {}            # name -> Popen (only programs this panel started)
DONE_DIR = os.path.join(os.environ.get("TEMP", HERE), "gs-panel")
os.makedirs(DONE_DIR, exist_ok=True)


def done_file(name):
    return os.path.join(DONE_DIR, re.sub(r"[^A-Za-z]", "_", name) + ".done")


def finished(name, p):
    """Program ended (window may still be open, waiting for a key)."""
    return p.poll() is not None or os.path.exists(done_file(name))
jobs_lock = threading.Lock()


# ------------------------------------------------------------------ helpers
def port_free(port):
    """True if no program uses this port (checked for both 127.0.0.1 and localhost's ::1)."""
    for family, addr in ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")):
        try:
            with socket.socket(family, socket.SOCK_STREAM) as s:
                s.settimeout(0.3)
                if s.connect_ex((addr, port)) == 0:
                    return False
        except OSError:
            pass                       # e.g. no IPv6 on this PC
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):      # Windows
                s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            else:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(("127.0.0.1", port))
            return True
    except OSError:
        return False


def is_panel(port):
    """True if the program on this port is this control panel."""
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open("http://127.0.0.1:%d/ping" % port, timeout=2) as r:
            return r.read(100).decode("ascii", "replace") == PANEL_ID
    except (OSError, ValueError, http.client.HTTPException):
        return False


def saved_port(name, default):
    """A port Peltrack got when it started (it writes them to small files in its folder)."""
    try:
        with open(os.path.join(PELTRACK, name), encoding="ascii") as f:
            return int(f.read())
    except (OSError, ValueError):
        return default


NOT_STARTED = "Not started yet: the rotor stays still. Press START + park on Home first."


def rotor_state():
    """Peltrack's START / cable state (dict), or None if Peltrack is off."""
    r = rotctl("\\state", 1)
    try:
        return json.loads(r[0])
    except (TypeError, ValueError, IndexError):
        return None


def tell(cmd, timeout=3):
    """One of Peltrack's own commands: 'OK text' / 'NO text' -> text."""
    r = rotctl(cmd, 1, timeout)
    if not r or not r[0]:
        return "Peltrack is not running, or it did not answer. Press 'Connect rotor' on Home."
    return r[0][3:] if r[0][:3] in ("OK ", "NO ") else "Peltrack answered: " + r[0]


def rotctl(cmd, nlines, timeout=3):
    """One command to Peltrack's control port (4533, or the next free one). Returns reply lines or None if Peltrack is off."""
    port = int(ROT_PORT) if ROT_PORT else saved_port("control_port.txt", 4533)
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=2) as s:
            s.sendall((cmd + "\n").encode())
            buf = b""
            s.settimeout(timeout)
            while buf.count(b"\n") < nlines:
                chunk = s.recv(1024)
                if not chunk:
                    break
                buf += chunk
            reply = buf.decode(errors="replace").split("\n")[:nlines]
            if cmd == "p":
                [float(x) for x in reply]      # not two numbers = another program has this port
            return reply
    except (OSError, ValueError):
        return None


def geometry():
    sys.path.insert(0, HERE)
    from sat_track import Geo
    return Geo(load_station())


def park_target(geo):
    from sat_track import park_target as pt
    return pt(geo)


def tail(path, n=25):
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 8000))
            return f.read().decode("utf-8", "replace").splitlines()[-n:]
    except OSError:
        return []


def load_station():
    with open(STATION, encoding="utf-8") as f:
        return json.load(f)


def tracking():
    try:
        if time.time() - os.path.getmtime(LOCK) > 60:
            return None
        with open(LOCK, encoding="utf-8") as f:
            until, _, name = f.read().partition(" ")
        los = datetime.fromisoformat(until)
        if los < datetime.now(timezone.utc):
            return None
        return {"sat": name.strip(), "until": los.astimezone().strftime("%H:%M:%S")}
    except (OSError, ValueError):
        return None


def is_test(name):
    """A dry run / 30x test: it does not move the rotor."""
    return bool(re.search(r"dry run|test 30x", labels.get(name, "")))


def other_tracker():
    """A tracker that drives the rotor but was not started by this panel (e.g. the old panel window
    was closed): {"pid", "what", "since"}, or None."""
    if any(n in jobs and not finished(n, jobs[n]) and not is_test(n) for n in MOVERS):
        return None                          # it is ours
    return tracker_running()


def tracker_running():
    if HERE not in sys.path:
        sys.path.insert(0, HERE)
    from sat_track import tracker_running as running
    return running()


def busy_text():
    """Why no second tracker may start, or ''."""
    who = tracker_running()
    return "" if who is None else (
        "%s is already running (since %s). Only one tracker may drive the rotor: "
        "press Stop next to it on Home first." % (who["what"], who["since"]))


def job_states():
    out = {}
    with jobs_lock:
        for name, p in list(jobs.items()):
            if not finished(name, p):
                out[name] = {"pid": p.pid, "label": labels.get(name, name)}
            else:
                del jobs[name]
    who = other_tracker()
    if who:
        out[OTHER] = {"pid": who["pid"], "label": "%s (since %s, started outside this panel)" % (who["what"], who["since"])}
    return out


JOB_LOG_DIR = os.path.join(HERE, "logs")
OTHER = "Other tracker"
MOVERS = ("Tracker", "Auto station")     # jobs that drive the rotor during passes
labels = {}          # name -> what it is doing, e.g. "Tracker: SO-50 (1 pass)"
last_job = [None]    # the job whose output the page shows


def job_log(name):
    return os.path.join(JOB_LOG_DIR, "panel-%s.log" % re.sub(r"[^A-Za-z]", "_", name))


def start_bg(name, cmdline, label):
    """Run cmdline without a window; its output goes to logs/panel-<name>.log (shown on the page)."""
    with jobs_lock:
        p = jobs.get(name)
        if p is not None and not finished(name, p):
            return ("%s is already running. Press Stop next to it on the Home page first."
                    % labels.get(name, name))
        os.makedirs(JOB_LOG_DIR, exist_ok=True)
        try:
            os.remove(done_file(name))
        except OSError:
            pass
        out = open(job_log(name), "w", encoding="utf-8")
        out.write("[%s] %s\n" % (datetime.now().strftime("%H:%M:%S"), label))
        out.flush()
        env = dict(os.environ, PYTHONUNBUFFERED="1", PYTHONIOENCODING="utf-8")
        jobs[name] = subprocess.Popen(cmdline, cwd=HERE, stdout=out, stderr=subprocess.STDOUT,
                                      stdin=subprocess.DEVNULL, env=env,
                                      creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        out.close()
        labels[name] = label
        last_job[0] = name
    return "%s started. Its output is shown on the page (Home / Track / Auto)." % label


def job_output(name, n=40):
    """Last lines of a job's log; progress lines that rewrite themselves (\\r) show their latest text."""
    try:
        with open(job_log(name), "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 12000))
            raw = f.read().decode("utf-8", "replace").replace("\r\n", "\n")
    except OSError:
        return []
    lines = [l.split("\r")[-1].rstrip() for l in raw.split("\n")]
    return [l for l in lines if l.strip()][-n:]


def start(name, cmdline):
    """Open cmdline in its own console window (stays open with pause at the end)."""
    with jobs_lock:
        p = jobs.get(name)
        if p is not None and not finished(name, p):
            return "%s is already running (see its window, or press Stop)" % labels.get(name, name)
        try:
            os.remove(done_file(name))
        except OSError:
            pass
        jobs[name] = subprocess.Popen('cmd /c "%s & type nul > "%s" & echo. & echo Finished. You can close this window. & pause"'
                                      % (cmdline, done_file(name)), cwd=HERE, creationflags=NEW_CONSOLE)
    return "%s started (new window)" % name


def stop(name):
    if name == OTHER:
        who = other_tracker()
        if not who or not who["pid"]:
            return "It is not running any more"
        subprocess.run(["taskkill", "/PID", str(who["pid"]), "/T", "/F"], capture_output=True)
        forget_pass()
        return "%s stopped" % who["what"]
    with jobs_lock:
        p = jobs.get(name)
    if p is None or finished(name, p):
        return "%s is not running" % name
    subprocess.run(["taskkill", "/PID", str(p.pid), "/T", "/F"], capture_output=True)
    forget_pass()
    return "%s stopped" % name


def forget_pass():
    """A tracker that was closed cannot remove tracking.lock itself; it would block Park for a minute."""
    if tracker_running() is None:
        try:
            os.remove(LOCK)
        except OSError:
            pass


def stop_all(tests=False):
    """The red STOP: the rotor first, then every program that would send it on again."""
    r = rotctl("S", 1)
    done = []
    for name in MOVERS + (OTHER,):
        if name in job_states() and (tests or not is_test(name)):
            done.append(stop(name))
    if done:
        rotctl("S", 1)                       # the tracker may have sent one more move in between
    return " ".join(x + "." for x in ["Rotor stopped" if r else "Peltrack is not running"] + done)


def capture(args, timeout=90):
    try:
        r = subprocess.run([PY] + args, cwd=HERE, capture_output=True, text=True,
                           timeout=timeout, encoding="utf-8", errors="replace")
        return (r.stdout + r.stderr).strip()
    except subprocess.TimeoutExpired:
        return "Took too long (timeout)."


def q(s):
    return '"%s"' % s


_pass_cache = {}     # satellite -> (time, answer): the page asks every 5 min, maths takes ~1 s


def pass_info(sat):
    """Next passes of one satellite for the Home / Track pages (JSON text). Rotor not used."""
    hit = _pass_cache.get(sat.upper())
    if hit and time.time() - hit[0] < 240:
        return hit[1]
    import sat_track as stk
    dirs = ["N", "NE", "E", "SE", "S", "SW", "W", "NW"]
    try:
        so = sys.stdout
        sys.stdout = open(os.devnull, "w")          # fetch_tle prints; keep the console quiet
        try:
            s = stk.fetch_tle(sat)
        finally:
            sys.stdout.close()
            sys.stdout = so
    except SystemExit:
        return json.dumps({"error": "Not found: %s. Try Search with part of the name, or Add my own TLE." % sat})
    geo = geometry()
    now = datetime.now(timezone.utc)
    today = now.astimezone().date()
    out = []
    for p in geo.passes(s, 48, None, start=now - timedelta(minutes=15)):
        if p["los"] < now:
            continue
        a = p["aos"].astimezone()
        day = "Today" if a.date() == today else ("Tomorrow" if (a.date() - today).days == 1 else a.strftime("%m-%d"))
        out.append({"day": day, "aos": a.strftime("%H:%M"), "los": p["los"].astimezone().strftime("%H:%M"),
                    "max": round(p["max_el"]), "from": dirs[int((p["aos_az"] + 22.5) % 360 // 45)],
                    "to": dirs[int((p["los_az"] + 22.5) % 360 // 45)]})
    ans = json.dumps({"name": s.name.strip(), "norad": s.model.satnum,
                      "age": round((now - s.epoch.utc_datetime()).total_seconds() / 86400, 1), "passes": out})
    _pass_cache[sat.upper()] = (time.time(), ans)
    return ans


# ------------------------------------------------------------------ actions
def act(a):
    kind = a.get("do")
    sat = str(a.get("sat", "")).strip()
    if (kind in ("track", "passes", "find") or (kind == "report" and a.get("one"))) and not SAT_RE.match(sat):
        return "Unknown satellite name (e.g. ISS, SO-50, 25544)"

    if kind == "peltrack":
        if rotctl("p", 2) is not None:
            return "Peltrack is already running."
        return start("Peltrack", q(os.path.join(HERE, "1-start-peltrack.bat")))
    if kind == "track":
        mode = {"dry": " --dry", "real": "", "once": " --once"}.get(a.get("mode"), " --dry")
        if mode != " --dry":
            rs = rotor_state()
            if rs is None:
                return "Peltrack is not running. Press 'Connect rotor' on Home first."
            if not rs["started"]:
                return NOT_STARTED
        if mode != " --dry" and busy_text():
            return busy_text()
        return start_bg("Tracker", "%s %s track %s%s" % (q(PY), q(os.path.join(HERE, "sat_track.py")), q(sat), mode),
                        "Tracker: %s (%s)" % (sat, {" --dry": "dry run", "": "all passes", " --once": "1 pass"}[mode]))
    if kind == "auto":
        mode = {"auto": "", "dry": " --dry", "sim": " --sim"}.get(a.get("mode"), " --dry")
        if mode == "":
            rs = rotor_state()
            if rs is None:
                return "Peltrack is not running. Press 'Connect rotor' on Home first."
            if not rs["started"]:
                return NOT_STARTED
        if mode == "" and busy_text():
            return busy_text()
        return start_bg("Auto station", "%s %s%s" % (q(PY), q(os.path.join(HERE, "auto_station.py")), mode),
                        "Auto station (%s)" % {"": "AUTO", " --dry": "dry run", " --sim": "test 30x"}[mode])
    if kind == "suncal":
        return start("Sun cal", "%s %s" % (q(PY), q(os.path.join(HERE, "sun_cal.py"))))
    if kind == "pluto":
        f = str(a.get("freq", "")).strip()
        if not f.isdigit():
            return "Enter the frequency in Hz (e.g. 436795000)"
        return start_bg("Pluto test", "%s %s --freq %s --out %s --seconds 20" % (
            q(PY), q(os.path.join(HERE, "pluto_rec.py")), f, q(os.path.join(HERE, "recordings", "pluto-test"))),
            "Pluto+ test %s Hz" % f)
    if kind == "halt":
        return stop_all(tests=bool(a.get("tests")))
    if kind == "stopjob":
        return stop(str(a.get("name", "")))
    if kind == "passes":
        return capture([os.path.join(HERE, "sat_track.py"), "passes", sat, "--hours", "48"])
    if kind == "plan":
        return capture([os.path.join(HERE, "auto_station.py"), "--plan"])
    if kind == "passinfo":    # next passes for the Home / Track pages (JSON)
        if not SAT_RE.match(sat):
            return json.dumps({"error": "Type a name or NORAD number, e.g. SO-50 or 27607"})
        return pass_info(sat)
    if kind == "status":      # alive / dead / re-entered report (sat_status.py), rotor does not move
        return capture([os.path.join(HERE, "sat_status.py")], timeout=300)
    if kind == "report":      # PDF pass report (pass_report.py): only TLEs, rotor can be off
        args = [os.path.join(HERE, "pass_report.py")]
        args += ["--sats", sat, "--hours", "48"] if a.get("one") else ["--hours", "24"]
        return capture(args, timeout=300)
    if kind == "mkreport":    # Pass report box: satellites + start date + days -> PDF and TLE file
        if not a.get("all") and not SAT_RE.match(sat):
            return "Type satellites (name or NORAD), comma between them, e.g. ISS,SO-50,43017"
        try:
            days = min(max(float(a.get("days") or 1), 0.1), 30)
            min_el = min(max(float(a.get("min_el") or 5), 0), 80)
        except ValueError:
            return "Days and min elevation must be numbers."
        who = ["--group", "uhf-alive"] if a.get("all") else ["--sats", sat]   # all UHF or the typed list
        args = [os.path.join(HERE, "pass_report.py")] + who + ["--days", str(days),
                "--min-el", str(min_el), "--no-open"]
        start_day = str(a.get("start", "")).strip()
        if start_day:
            if not re.match(r"^\d{4}-\d{2}-\d{2}$", start_day):
                return "Start date must look like 2026-12-25"
            args += ["--start", start_day]
        return capture(args, timeout=300)
    if kind == "find":        # search Celestrak / my-tles.txt by name, shows NORAD numbers
        return capture([os.path.join(HERE, "sat_track.py"), "find", sat])
    if kind == "mytles":      # open your own TLE file in Notepad (created with help text)
        from sat_track import read_my_tles, MY_TLE_FILE
        read_my_tles()
        subprocess.Popen(["notepad.exe", MY_TLE_FILE])
        return "my-tles.txt opened in Notepad. Paste TLEs (3 lines each), save, then type the name or NORAD number."

    # rotor moves: through Peltrack, like 2-rotctl does
    if kind == "start":       # the user's START: allow movement, Peltrack then parks
        return tell("\\start cable_ok" if a.get("cable_ok") else "\\start", 12)
    if kind == "cable_wound":
        return tell("\\cable_wound", 12)
    if kind == "unwind":
        return tell("\\unwind %d" % (90 if a.get("dir") == "right" else -90), 75)
    if kind == "selftest":
        return tell("\\selftest " + ("on" if a.get("on") else "off"), 12)
    if kind == "jog":         # arrow buttons: move a few degrees from where the rotor is now
        if tracking():
            return "A satellite pass is being tracked (%s). Stop the Tracker first." % tracking()["sat"]
        d = a.get("dir")
        try:
            step = float(a.get("step", 5))
        except ValueError:
            step = 5.0
        if d not in ("up", "down", "left", "right") or not 0.5 <= step <= 30:
            return "Unknown move"
        rs = rotor_state()
        if rs is None:
            return "Peltrack is not running. Press 'Connect rotor' first."
        if not rs["started"]:
            return NOT_STARTED
        geo = geometry()
        # work on the rotor scale so we never cross the cable stop
        r, el = min(max(rs["rotor_az"], geo.az_min), geo.az_max), rs["el"]
        if d == "left":
            r -= step
        elif d == "right":
            r += step
        elif d == "up":
            el += step
        else:
            el -= step
        if r < geo.az_min - 0.01 or r > geo.az_max + 0.01:
            return "End of the rotor's turn (cable stop). Go the other way."
        el = min(max(el, geo.el_min), geo.el_max)
        new_az = geo.true_az(r)
        if rotctl("P %.2f %.2f" % (new_az, el), 1) is None:
            return "Peltrack is not running."
        return "Moving to true AZ %.1f, EL %.1f" % (new_az, el)
    if kind in ("park", "goto", "lower"):
        if tracking():
            return "A satellite pass is being tracked (%s). Stop the Tracker first." % tracking()["sat"]
        if kind == "park":
            geo = geometry()
            r_az, el = park_target(geo)
            true = geo.true_az(r_az)
            r = rotctl("P %.2f %.2f" % (true, el), 1)
            if r is not None and r[0] != "RPRT -9":
                return "Park sent: dashboard AZ %.1f, EL %.1f  (true AZ %.1f). The move can take 1-2 min." % (
                    r_az, el, true)
        elif kind == "lower":     # EL 0, same AZ: the place to switch the 12 V off (self-test OFF)
            rs = rotor_state()
            if rs is None:
                return "Peltrack is not running."
            geo = geometry()
            r_az = min(max(rs["rotor_az"], geo.az_min), geo.az_max)
            r = rotctl("P %.2f 0" % geo.true_az(r_az), 1)
            if r is not None and r[0] != "RPRT -9":
                return "Lowering to EL 0. Wait until Home says you can switch the 12 V off."
        else:
            try:
                az, el = float(a["az"]), float(a["el"])
            except (KeyError, ValueError):
                return "Enter AZ and EL as numbers"
            r = rotctl("P %.2f %.2f" % (az, el), 1)
        if r is None:
            return "Peltrack is not running."
        if r[0] == "RPRT -9":
            return NOT_STARTED
        return "Sent: %s" % " ".join(r).strip()

    if kind == "save_park":
        try:
            az, el = float(a["az"]), float(a["el"])
        except (KeyError, ValueError):
            return "Enter AZ and EL as numbers"
        if not (0 <= az <= 358 and 0 <= el <= 90):
            return "AZ must be 0..358 and EL 0..90"
        st = load_station()
        st["park_rotor_az"], st["park_el"] = az, el
        st["park_on_power_up"] = bool(a.get("auto", True))
        tmp = STATION + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(st, f, indent=2)
            f.write("\n")
        os.replace(tmp, STATION)
        return "Saved to station.json: park %.1f / %.1f, park after START %s" % (
            az, el, "ON" if st["park_on_power_up"] else "OFF")
    return "Unknown action: %s" % kind


def dash_az(pos):
    try:
        return "%.2f" % geometry().rotor_az(float(pos[0]))
    except Exception:
        return None


TARGET_RE = re.compile(r"^\s*(\d\d:\d\d:\d\d)\s+P\s+(-?[\d.]+)\s+(-?[\d.]+).*?sat az\s+(-?[\d.]+)\s+el\s+(-?[\d.]+)")


def target_now():
    """Where the tracker is pointing the antenna right now (true AZ/EL), read from its output.
    Only lines from the last 20 s count, so an old pass never shows as a target."""
    now = datetime.now()
    best = None
    for name in list(jobs):
        for line in reversed(job_output(name, 15)):
            m = TARGET_RE.match(line)
            if not m:
                continue
            t = datetime.combine(now.date(), datetime.strptime(m.group(1), "%H:%M:%S").time())
            age = (now - t).total_seconds()
            if 0 <= age <= 20 and (best is None or age < best["age"]):
                best = {"age": age, "az": float(m.group(2)), "el": float(m.group(3)),
                        "sat_az": float(m.group(4)), "sat_el": float(m.group(5))}
            break
    return best


def status():
    try:
        return _status()
    except Exception as err:
        return {"time": datetime.now().strftime("%H:%M:%S"), "peltrack": False, "az": None, "rotor_az": None,
                "el": None, "tracking": None, "jobs": job_states(),
                "park": {"az": None, "el": None, "auto": True}, "log": ["panel status error: %s" % err]}


def _status():
    pos = rotctl("p", 2)
    st = {}
    try:
        st = load_station()
    except (OSError, ValueError):
        pass
    return {
        "time": datetime.now().strftime("%H:%M:%S"),
        "peltrack": pos is not None,
        "peltrack_url": "/peltrack/" if pos is not None else None,
        "az": pos[0].strip() if pos else None,
        "rotor_az": dash_az(pos),
        "el": pos[1].strip() if pos and len(pos) > 1 else None,
        "rotor": rotor_state() if pos else None,
        "tracking": tracking(),
        "target": target_now(),
        "jobs": job_states(),
        "park": {"az": st.get("park_rotor_az"), "el": st.get("park_el"),
                 "auto": st.get("park_on_power_up", True)},
        "log": tail(PELLOG),
        "live": {"name": labels.get(last_job[0], ""), "lines": job_output(last_job[0])} if last_job[0] else None,
    }


# ------------------------------------------------------------------ web
PAGE = r"""<!DOCTYPE html><html><head><meta charset="utf-8"><title>Ground station</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
/* light / dark colours: the Light/Dark button switches the class on <html> */
:root{--bg:#f4f6f9;--card:#fff;--line:#dfe4ea;--text:#1b2430;--muted:#66758a;--acc:#2563eb;--ok:#16a34a;--bad:#dc2626;--soft:#e9eef5;--pre:#f0f3f7}
.dark{--bg:#10151c;--card:#18202a;--line:#2a3542;--text:#e3e9f0;--muted:#8a9bad;--acc:#3b82f6;--ok:#22c55e;--bad:#ef4444;--soft:#26313d;--pre:#0b0f14}
*{box-sizing:border-box}body{margin:0;font-family:Segoe UI,Arial,sans-serif;background:var(--bg);color:var(--text);font-size:14px}
.side{position:fixed;top:0;bottom:0;left:0;width:210px;background:var(--card);border-right:1px solid var(--line);padding:18px 12px}
.brand{font-size:17px;font-weight:700;padding:0 10px 18px}
.nav{display:block;padding:11px 14px;border-radius:8px;color:var(--muted);font-weight:600;margin:2px 0;cursor:pointer;user-select:none}
.nav:hover{background:var(--soft)}.nav.on{background:var(--acc);color:#fff}
.theme{position:absolute;bottom:18px;left:22px;border:1px solid var(--line);border-radius:20px;padding:6px 12px;font-size:13px;background:var(--card);color:var(--text);cursor:pointer}
.main{margin-left:210px;padding:20px 26px 40px}
.top{display:flex;align-items:center;gap:14px;margin-bottom:16px}.top h2{margin:0;font-size:22px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:18px;margin-bottom:16px}
.card h3{margin:0 0 10px;font-size:15px}
.grid3{display:grid;grid-template-columns:repeat(3,1fr);gap:16px;margin-bottom:16px}
.grid2{display:grid;grid-template-columns:1.1fr 1fr;gap:16px}
  .grid2{margin-bottom:16px}.grid2 .card{margin:0}
@media(max-width:1000px){.grid3,.grid2{grid-template-columns:1fr}}
.tile{text-align:center;padding:24px 10px;margin:0}.lab{color:var(--muted);font-size:12px;text-transform:uppercase;letter-spacing:.05em}
.acc{border-collapse:collapse}.acc td,.acc th{padding:4px 14px;text-align:left}.acc td:nth-child(n+2){font-variant-numeric:tabular-nums;font-size:16px;font-weight:600}
.jogwrap{display:flex;gap:28px;align-items:center;justify-content:center;flex-wrap:wrap}
.jog{display:grid;grid-template-columns:repeat(3,56px);grid-template-rows:repeat(3,56px);gap:6px}
.jogwrap label{margin-right:14px;white-space:nowrap}.jogwrap input[type=radio]{width:auto!important;margin:0 4px 0 0;padding:0}
.jog button{margin:0;width:56px;height:56px;font-size:20px;padding:0}
.okc{color:var(--ok)}.warnc{color:#d97706}.badc{color:var(--bad)}
.num{font-size:44px;font-weight:700;line-height:1.2}.muted{color:var(--muted);font-size:13px}
button{border:0;border-radius:8px;padding:10px 18px;font-size:14px;font-weight:600;background:var(--soft);color:var(--text);margin:4px 6px 4px 0;cursor:pointer}
button.p{background:var(--acc);color:#fff}button.r{background:var(--bad);color:#fff}button.g{background:var(--ok);color:#fff}
button.big{padding:13px 24px;font-size:15px}button.sm{padding:5px 12px;font-size:13px}
input{border:1px solid var(--line);background:var(--bg);color:var(--text);border-radius:8px;padding:9px 11px;font-size:14px;width:120px}
.dot{display:inline-block;width:10px;height:10px;border-radius:50%;margin-right:6px;background:#999}
.stepn{display:inline-block;width:24px;height:24px;border-radius:50%;background:var(--acc);color:#fff;text-align:center;line-height:24px;font-weight:700;margin-right:8px;font-size:13px}
.step{margin:16px 0 8px;font-weight:600}.step:first-of-type{margin-top:4px}.ind{margin-left:32px}
table{border-collapse:collapse;width:100%}td,th{padding:7px 6px;border-bottom:1px solid var(--line);text-align:left;font-size:13px}th{color:var(--muted);font-weight:600}
pre{background:var(--pre);border:1px solid var(--line);border-radius:8px;padding:10px;font-size:12px;max-height:360px;overflow:auto;white-space:pre-wrap;margin:8px 0 0}
#msg{position:sticky;top:8px;z-index:5;background:var(--acc);color:#fff;padding:9px 14px;border-radius:8px;margin-bottom:12px;display:none}
.page{display:none}.page.on{display:block}
a{color:var(--acc)}label{cursor:pointer}
</style>
<script>if(location.search.includes('theme=dark')||(localStorage.theme==='dark'&&!location.search.includes('theme=light')))document.documentElement.classList.add('dark')</script>
</head><body>
<div class="side">
 <div class="brand">&#128752; Ground Station</div>
 <span class="nav on" data-p="home">&#8962; Home</span>
 <span class="nav" data-p="peltrack">&#8982; Peltrack</span>
<span class="nav" data-p="track">&#9678; Track satellite</span>
 <span class="nav" data-p="report">&#9636; Pass report</span>
 <span class="nav" data-p="auto">&#10227; Auto station</span>
 <span class="nav" data-p="settings">&#9881; Settings</span>
 <button class="theme" onclick="toggleTheme()" title="Switch between light and dark">&#9728; Light / &#9790; Dark</button>
</div>
<div class="main">
 <div class="top"><h2 id="ptitle">Home</h2>
  <span style="margin-left:auto"><span id="pdot" class="dot"></span><span id="pstate">...</span></span>
  <button class="r sm" title="Stop the rotor now, and the Tracker or Auto station too" onclick="go({do:'halt'})">STOP</button></div>
 <div id="msg"></div>

 <!-- HOME: where the antenna points, next pass, start / park / stop, what is running -->
 <div class="page on" id="p-home">
  <div class="grid3">
   <div class="card tile"><div class="lab">True direction (AZ)</div><div class="num" id="az">-</div>
    <div class="muted"><span id="azw">&nbsp;</span></div><div class="muted" id="razw" style="display:none">Peltrack shows <span id="raz">-</span> (rotor scale)</div></div>
   <div class="card tile"><div class="lab">True elevation (EL)</div><div class="num" id="el">-</div><div class="muted" id="elw">&nbsp;</div></div>
   <div class="card tile"><div class="lab">Next pass</div><div class="num" id="nxt">-</div><div class="muted" id="nxtw">&nbsp;</div></div>
  </div>
  <div class="card" id="tgtcard" style="display:none"><h3>Pointing accuracy (while tracking)</h3>
   <table class="acc"><tr><th></th><th>Target (satellite)</th><th>Actual (rotor)</th><th>Error</th></tr>
    <tr><td>AZ</td><td id="taz">-</td><td id="aaz">-</td><td id="eaz">-</td></tr>
    <tr><td>EL</td><td id="tel">-</td><td id="ael">-</td><td id="eel">-</td></tr></table>
   <div id="tmsg" style="font-weight:600;margin-top:8px"></div>
   <div class="muted" style="margin-top:4px">Error = how far the antenna is from where it should point. The Yagi beam is about &plusmn;7&deg;, so up to 2&deg; is good (green), 2-5&deg; still hears the satellite (amber), over 5&deg; means the rotor is lagging or the calibration is off (red): do a Sun calibration in Settings.</div>
  </div>
  <div class="card"><h3>Move by hand</h3>
   <div class="jogwrap"><div class="jog">
    <span></span><button title="Up (also arrow key)" onclick="jog('up')">&#9650;</button><span></span>
    <button title="Left / anticlockwise (also arrow key)" onclick="jog('left')">&#9664;</button>
    <button class="r" title="Stop the rotor now, and the Tracker or Auto station too" onclick="go({do:'halt'})">&#9632;</button>
    <button title="Right / clockwise (also arrow key)" onclick="jog('right')">&#9654;</button>
    <span></span><button title="Down (also arrow key)" onclick="jog('down')">&#9660;</button><span></span></div>
   <div><div class="muted">Step size</div>
    <label><input type="radio" name="jstep" value="1"> 1&deg;</label>
    <label><input type="radio" name="jstep" value="5" checked> 5&deg;</label>
    <label><input type="radio" name="jstep" value="10"> 10&deg;</label>
    <div class="muted" style="margin-top:8px;max-width:340px">Each press moves the antenna one step from where it is now. Left/right = AZ, up/down = EL.
     You can also use the arrow keys on this page. Peltrack must be running. The rotor never turns past its cable stop.</div></div></div>
  </div>
  <div class="card"><h3>Rotor</h3>
   <div id="rstate" style="font-weight:600;margin-bottom:8px"></div>
   <div id="cablebox" style="display:none;margin-bottom:10px"><b class="warnc">Look at the cable: is it wound around the mast?</b> <span class="muted" id="cablewhy"></span><br>
    <span class="muted">Not wound: press START + park. Wound: turn it back first, 90&deg; at a time.</span><br>
    <button class="sm" title="Turn 90 degrees left to free the cable" onclick="go({do:'unwind',dir:'left'})">&#9664; Unwind left 90&deg;</button>
    <button class="sm" title="Turn 90 degrees right to free the cable" onclick="go({do:'unwind',dir:'right'})">Unwind right 90&deg; &#9654;</button></div>
   <button title="Start Peltrack, the program that talks to the rotor. The rotor does not move yet." onclick="go({do:'peltrack'})">1. Connect rotor</button>
   <button class="g" title="Allow the rotor to move. It then goes to the park position by itself." onclick="startRotor()">2. START + park</button>
   <button class="p" title="Send the antenna to the park position (Settings)" onclick="go({do:'park'})">Park</button>
   <button id="lower" style="display:none" title="Tilt down to EL 0. With the self-test OFF, do this before you switch the 12 V off." onclick="go({do:'lower'})">Lower to EL 0</button>
   <button class="r" title="Stop the rotor now, and the Tracker or Auto station too" onclick="go({do:'halt'})">STOP</button>
   <div id="offtxt" style="margin-top:6px"></div>
   <div class="muted" style="margin-top:6px">Switch on the rotor 12 V, then 1, then 2. Peltrack moves nothing before START, also after a power cut.
    <span id="cabletxt"></span> <span id="lasttxt"></span></div>
  </div>
  <div class="card"><h3>What is happening now</h3><div id="trk" style="font-weight:600"></div><div id="jobs" class="muted">-</div>
   <pre class="live" style="display:none"></pre></div>
 </div>

 <!-- PELTRACK: its own page, shown inside the panel -->
 <div class="page" id="p-peltrack"><div class="card"><h3>Peltrack</h3>
  <div id="peloff" class="muted">Peltrack is off. Press 1. Connect rotor on Home first.</div>
  <a id="pellink" target="_blank" rel="noopener" style="display:none;color:var(--acc)"></a>
  <iframe id="pelframe" title="Peltrack" src="about:blank" style="display:none;width:100%;height:78vh;border:0;margin-top:10px;background:#fff"></iframe>
 </div></div>

 <!-- TRACK one satellite -->
 <div class="page" id="p-track"><div class="grid2">
  <div class="card"><h3>Track a satellite</h3>
   <div class="step"><span class="stepn">1</span>Choose satellite</div>
   <div class="ind"><input id="sat" style="width:200px" placeholder="name or NORAD number" title="Type a NORAD number (most exact) or a name, e.g. 27607 or SO-50">
    <button title="Find this satellite and show its next passes" onclick="loadSat(true)">Search</button>
    <button title="Satellite not found? Open my-tles.txt in Notepad and paste its TLE (3 lines)." onclick="go({do:'mytles'})">Add my own TLE</button>
    <div class="muted" id="found" style="margin-top:6px">Type a name or NORAD number, e.g. SO-50 or 27607, then Search.</div></div>
   <div class="step"><span class="stepn">2</span>Next pass</div>
   <div class="ind"><span id="tnext" style="font-size:22px;font-weight:700">-</span> <span class="muted" id="tnextw"></span></div>
   <div class="step"><span class="stepn">3</span>Start</div>
   <div class="ind">
    <button title="Practice: runs the tracker and prints the angles, but the rotor does NOT move" onclick="go({do:'track',sat:v('sat'),mode:'dry'})">Practice (rotor still)</button>
    <button class="p big" title="Track the next pass only, then park. Peltrack must be running." onclick="go({do:'track',sat:v('sat'),mode:'once'})">Track next pass</button>
    <button title="Track every pass of this satellite until you press Stop" onclick="go({do:'track',sat:v('sat'),mode:'real'})">Track all passes</button></div>
  </div>
  <div class="card"><h3>Upcoming passes (48 h)</h3><div id="plist" class="muted">-</div></div>
 </div>
 <div class="card"><h3>Output</h3><pre class="out">Search results and tracker output appear here.</pre><pre class="live" style="display:none"></pre></div>
 </div>

 <!-- PASS REPORT -->
 <div class="page" id="p-report"><div class="card"><h3>Pass report (PDF + TLE)</h3>
  <div class="muted">Works with the rotor OFF. Satellites: name or NORAD, comma between, e.g. ISS,SO-50,43017</div>
  <div style="margin:10px 0"><input id="rsats" value="ISS" style="width:280px" title="Satellites for the report">
   <label class="muted" title="Ignore the box and use every working satellite your Yagi can hear"><input type="checkbox" id="rall" style="width:auto"> or: all working UHF satellites</label></div>
  <div style="display:flex;gap:12px;flex-wrap:wrap;margin-bottom:8px">
   <div><div class="muted">From (empty = now)</div><input id="rstart" type="date" style="width:160px" title="First day"></div>
   <div><div class="muted">Days</div><input id="rdays" value="1" style="width:60px" title="How many days (1-30)"></div>
   <div><div class="muted">Min elevation</div><input id="rminel" value="5" style="width:60px" title="Only passes higher than this (degrees)"></div></div>
  <button class="p" title="Make the PDF and the TLE file, then show download links" onclick="mkreport()">Make PDF</button>
  <div id="rlinks" style="margin-top:10px"></div>
  <pre class="out" style="display:none"></pre></div></div>

 <!-- AUTO STATION -->
 <div class="page" id="p-auto"><div class="card"><h3>Auto station (many satellites, all day)</h3>
  <div class="muted" style="margin-bottom:8px">Uses the satellite list in auto.json. When passes overlap, the higher priority wins.</div>
  <button title="Which satellites are alive, dead or burned up, and which your 437 MHz Yagi can hear" onclick="go({do:'status'},true)">Satellite status</button>
  <button title="Show the passes the auto station will track in the next 24 hours" onclick="go({do:'plan'},true)">Today's plan</button>
  <button title="Test: the first pass at 30x speed, rotor does NOT move" onclick="go({do:'auto',mode:'sim'})">Test (rotor still)</button>
  <button class="p" title="Start the auto station: tracks every planned pass by itself, then parks (rotor moves)" onclick="go({do:'auto',mode:'auto'})">Start AUTO</button>
  <button class="r" title="Stop the auto station (or its test) and the rotor" onclick="go({do:'halt',tests:true})">Stop AUTO</button>
  <pre class="out">Results appear here.</pre><pre class="live" style="display:none"></pre></div></div>

 <!-- SETTINGS: park, manual pointing, calibration, radio, Peltrack log -->
 <div class="page" id="p-settings">
  <div class="grid2">
   <div class="card"><h3>Park position (station.json)</h3>
    <div class="muted" style="margin-bottom:6px">AZ = dashboard AZ (as in Peltrack), EL = true EL</div>
    <input id="paz" placeholder="dashboard AZ"> <input id="pel" placeholder="true EL">
    <div><label class="muted" title="Go to park by itself after you press START"><input type="checkbox" id="pauto" style="width:auto"> park by itself after START</label></div>
    <button title="Save the park position to station.json" onclick="go({do:'save_park',az:v('paz'),el:v('pel'),auto:document.getElementById('pauto').checked})">Save</button></div>
   <div class="card"><h3>Point by hand</h3>
    <div class="muted" style="margin-bottom:6px">True AZ (0 = North, 90 = East), true EL (0 = horizon, 90 = straight up)</div>
    <input id="gaz" placeholder="true AZ"> <input id="gel" placeholder="true EL">
    <button title="Turn the antenna to this direction" onclick="go({do:'goto',az:v('gaz'),el:v('gel')})">Go</button></div>
   <div class="card"><h3>Calibration</h3>
    <button title="Correct North with the sun (rotor moves, needs sunshine)" onclick="go({do:'suncal'})">Sun calibration</button>
    <div class="muted">Points at the sun; you correct it until the shadow is a dot.</div></div>
   <div class="card"><h3>Rotor power-on self-test</h3>
    <div class="muted" style="margin-bottom:6px">The rotor itself turns for 2-5 min at power-on. OFF keeps it still and Peltrack uses the saved AZ/EL. Then always press Home &gt; Lower to EL 0 before you switch the 12 V off, and do not turn the rotor by hand. After a power cut above EL 0 one self-test is needed. Last sent: <b id="stval">-</b></div>
    <button title="Tell the rotor not to move at power-on" onclick="go({do:'selftest',on:false})">Self-test OFF</button>
    <button title="Back to the factory behaviour" onclick="go({do:'selftest',on:true})">Self-test ON</button></div>
   <div class="card"><h3>Cable</h3>
    <div class="muted" style="margin-bottom:6px">Press this if you see the cable wound around the mast. Then free it with the unwind buttons on Home.</div>
    <button title="Stops the rotor and shows the unwind buttons on Home" onclick="go({do:'cable_wound'})">Cable is wound</button></div>
   <div class="card"><h3>Radio (Pluto+ SDR)</h3>
    <div class="muted" style="margin-bottom:6px">Frequency in Hz, records 20 s</div>
    <input id="freq" value="436795000" style="width:150px">
    <button title="Record 20 s with the Pluto+ SDR on this frequency" onclick="go({do:'pluto',freq:v('freq')})">Pluto+ test</button></div>
  </div>
  <div class="card"><h3>Peltrack log (latest)</h3><pre id="log"></pre></div>
 </div>
</div>
<script>
const v=id=>document.getElementById(id).value;
const DIRS=['North','North-east','East','South-east','South','South-west','West','North-west'];
const dirOf=a=>DIRS[Math.floor(((+a)+22.5)%360/45)];
let parkLoaded=false;
function toggleTheme(){const d=document.documentElement.classList.toggle('dark');localStorage.theme=d?'dark':'light'}
function show(p){document.querySelectorAll('.page').forEach(e=>e.classList.toggle('on',e.id==='p-'+p));
 document.querySelectorAll('.nav').forEach(e=>e.classList.toggle('on',e.dataset.p===p));
 document.getElementById('ptitle').textContent=document.querySelector('.nav[data-p="'+p+'"]').textContent.slice(2);
 localStorage.page=p;showPeltrack()}
document.querySelectorAll('.nav').forEach(e=>e.onclick=()=>show(e.dataset.p));
function say(t){const m=document.getElementById('msg');m.textContent=t;m.style.display='block';clearTimeout(say.t);say.t=setTimeout(()=>m.style.display='none',8000)}
function outEl(){return document.querySelector('.page.on .out')||document.querySelector('#p-track .out')}
async function post(body){const r=await fetch('/api',{method:'POST',headers:{'Content-Type':'application/json','X-Panel':'1'},body:JSON.stringify(body)});return r.text()}
async function go(body,show){say('...');const t=await post(body);
 if(show){const o=outEl();o.style.display='block';o.textContent=t;say('Done: see the output below')} else say(t); refresh()}
async function stopjob(n){go({do:'stopjob',name:n})}
// satellite: name, next passes (also shown on Home)
async function loadSat(search){const s=v('sat').trim();if(!s)return;localStorage.sat=s;
 document.getElementById('found').textContent='Looking up '+s+' ...';
 let d;try{d=JSON.parse(await post({do:'passinfo',sat:s}))}catch(e){d={error:'No answer'}}
 if(d.error){document.getElementById('found').textContent=d.error;return}
 document.getElementById('found').textContent='Found: '+d.name+' \u00b7 NORAD '+d.norad+' \u00b7 TLE '+d.age+' days old';
 const n=d.passes[0];
 document.getElementById('tnext').textContent=n?n.aos:'none in 48 h';
 document.getElementById('tnextw').textContent=n?('to '+n.los+' \u00b7 max '+n.max+'\u00b0 \u00b7 from '+n.from+' to '+n.to):'';
 // same pass the tracker will take next (station min_el); passes under 10 deg are marked low
 const g=d.passes.find(p=>p.max>=10);
 document.getElementById('nxt').textContent=n?n.aos.slice(-5):'-';
 document.getElementById('nxtw').innerHTML=n?(d.name+' \u00b7 '+n.day+' \u00b7 max '+n.max+'\u00b0'+(n.max<10?' <b class="warnc">(low, hard to hear)</b>':'')+
  (n.max<10&&g?'<br>Next good pass: '+g.day+' '+g.aos+' \u00b7 max '+g.max+'\u00b0':'')):(d.name+': no pass in 48 h');
 document.getElementById('plist').innerHTML=d.passes.length?('<table><tr><th>Start</th><th>End</th><th>Max</th><th>Direction</th></tr>'+
  d.passes.map(p=>'<tr'+(p.max<10?' class="muted" title="Low pass: hard to hear"':'')+'><td>'+p.day+' '+p.aos.slice(-5)+'</td><td>'+p.los+'</td><td>'+p.max+'\u00b0'+(p.max<10?' (low)':'')+'</td><td>'+p.from+' \u2192 '+p.to+'</td></tr>').join('')+'</table>'):'No pass in the next 48 hours.';
 if(search){go({do:'find',sat:s},true)}}
async function mkreport(){const L=document.getElementById('rlinks');L.textContent='Working... (up to a minute)';
 const t=await post({do:'mkreport',sat:v('rsats'),all:document.getElementById('rall').checked,start:v('rstart'),days:v('rdays'),min_el:v('rminel')});
 const o=document.querySelector('#p-report .out');o.textContent=t;
 const pdf=(t.match(/passes_[A-Za-z0-9_\-]+\.pdf/)||[])[0],tle=(t.match(/passes_[A-Za-z0-9_\-]+\.tle/)||[])[0];
 if(!pdf){L.textContent='No PDF made: see the message below.';o.style.display='block';return}
 o.style.display='none';
 L.innerHTML='<a href="/reports/'+pdf+'">&#11015; Download PDF</a> &nbsp;&nbsp; '+(tle?'<a href="/reports/'+tle+'">&#11015; Download TLE (.txt)</a>':'')}
function cls(e){return e<=2?'okc':(e<=5?'warnc':'badc')}
function showTarget(s){const c=document.getElementById('tgtcard'),t=s.target;
 if(!t){c.style.display='none';return} c.style.display='';
 const f=x=>(+x).toFixed(1)+'\u00b0',set=(id,x,k)=>{const e=document.getElementById(id);e.textContent=x;e.className=k||''};
 set('taz',f(t.az));set('tel',f(t.el));
 if(s.az==null||s.el==null){['aaz','ael','eaz','eel'].forEach(i=>set(i,'-'));
  set('tmsg','Rotor not connected (dry run or Peltrack off): target only, no actual position.');return}
 const ea=Math.abs(((+s.az-t.az)%360+540)%360-180),ee=Math.abs(+s.el-t.el),w=Math.max(ea,ee);
 set('aaz',f(s.az));set('ael',f(s.el));set('eaz',f(ea),cls(ea));set('eel',f(ee),cls(ee));
 set('tmsg',w<=2?'Good: pointing on target.':(w<=5?'OK: small error, still inside the beam.':'Big error: rotor lagging or calibration off.'),cls(w))}
let rs=null;
function startRotor(){const ask=rs&&!rs.started&&!rs.cable_sure;
 if(ask&&!confirm('Look at the cable. Is it free (not wound around the mast)?\n\nOK = free: START, the rotor moves to park.\nCancel = do not move.'))return;
 go({do:'start',cable_ok:!!ask})}
function showRotor(s){rs=s.rotor;const e=document.getElementById('rstate'),box=document.getElementById('cablebox');
 const set=(t,c)=>{e.textContent=t;e.className=c};
 if(!s.peltrack)set('Not connected.','muted');
 else if(!rs)set('Peltrack is an older version: close its window and press 1. Connect rotor.','badc');
 else if(!rs.online)set('Rotor does not answer: 12 V off, or its self-test is still running.','badc');
 else if(rs.problem)set(rs.problem,'badc');
 else if(!rs.started)set('Rotor is on and waits. It stays still until you press START.','warnc');
 else set('Started. The rotor may move.','okc');
 box.style.display=rs&&rs.online&&!rs.cable_sure?'':'none';
 const off=!!(rs&&rs.online&&rs.self_test==='off'&&!rs.problem),o=document.getElementById('offtxt');
 document.getElementById('lower').style.display=off?'':'none';
 o.textContent=!off?'':(rs.off_ok?'At EL 0: you can switch the 12 V off now.':'Self-test is OFF: do not switch the 12 V off now. Press Lower to EL 0 first.');
 o.className=off&&rs.off_ok?'okc':'warnc';
 const d=rs?Math.round(rs.cable_deg):0,L=rs&&rs.power_lost;
 document.getElementById('cablewhy').textContent=rs?rs.cable_why:'';
 document.getElementById('cabletxt').textContent=rs&&rs.online&&rs.cable_sure?('Cable: '+(d?Math.abs(d)+'\u00b0 '+(d>0?'right':'left')+' of straight':'straight')+' (limit about 180\u00b0).'):'';
 document.getElementById('lasttxt').textContent=L?('Last power loss: '+L.at+' at AZ '+Math.round(L.rotor_az)+'\u00b0 (rotor scale), EL '+Math.round(L.el)+'\u00b0'+(L.detail?', '+L.detail:'')+'.'):'';
 document.getElementById('stval').textContent=rs?rs.self_test.toUpperCase():'-'}
function jog(d){const r=document.querySelector('input[name=jstep]:checked');go({do:'jog',dir:d,step:r?r.value:5})}
document.addEventListener('keydown',e=>{if(!document.getElementById('p-home').classList.contains('on'))return;
 if(/INPUT|TEXTAREA|SELECT/.test(document.activeElement.tagName)&&document.activeElement.type!=='radio')return;
 const k={ArrowUp:'up',ArrowDown:'down',ArrowLeft:'left',ArrowRight:'right'}[e.key];
 if(k){e.preventDefault();if(!e.repeat)jog(k)} else if(e.key===' '||e.key==='Escape'){e.preventDefault();go({do:'halt'})}});
let fails=0,pelUrl=null;
function showPeltrack(u){if(u!==undefined)pelUrl=u;       // load Peltrack's page only while its tab is open
 const f=document.getElementById('pelframe'),on=document.getElementById('p-peltrack').classList.contains('on'),want=pelUrl&&on?pelUrl:'about:blank';
 if(f.getAttribute('src')!==want)f.setAttribute('src',want);
 f.style.display=pelUrl?'':'none';document.getElementById('peloff').style.display=pelUrl?'none':'';
 const a=document.getElementById('pellink');a.style.display=pelUrl?'':'none';if(pelUrl){a.href=pelUrl;a.textContent='Open in its own tab'}}
async function refresh(){try{const s=await (await fetch('/status',{signal:AbortSignal.timeout(15000)})).json();fails=0;
 document.getElementById('pdot').style.background=s.peltrack?'var(--ok)':'var(--bad)';
 showPeltrack(s.peltrack_url);
 document.getElementById('pstate').textContent=!s.peltrack?'Rotor not connected (Peltrack off)':(!s.rotor||s.rotor.online?(s.rotor&&!s.rotor.started?'Rotor on, waiting for START':'Rotor connected'):'Rotor does not answer');
 document.getElementById('az').textContent=s.az!=null?Math.round(s.az)+'\u00b0':'-';
 document.getElementById('azw').textContent=s.az!=null?dirOf(s.az):'';
 document.getElementById('raz').textContent=s.rotor_az!=null?Math.round(s.rotor_az)+'\u00b0':'-';
 document.getElementById('razw').style.display=s.rotor_az!=null?'':'none';
 document.getElementById('el').textContent=s.el!=null?Math.round(s.el)+'\u00b0':'-';
 document.getElementById('elw').textContent=s.el==null?'\u00a0':(+s.el>80?'straight up':(+s.el<5?'horizon':'above the horizon'));
 showTarget(s);showRotor(s);
 document.getElementById('trk').textContent=s.tracking?('Tracking '+s.tracking.sat+' until '+s.tracking.until):'';
 const j=document.getElementById('jobs');j.innerHTML='';const names=Object.keys(s.jobs);
 if(!names.length)j.textContent=s.tracking?'':'Nothing is running. Start tracking from Track satellite or Auto station.';
 names.forEach(n=>{const d=document.createElement('div');d.textContent=s.jobs[n].label+' ';
  const b=document.createElement('button');b.className='r sm';b.textContent='Stop';b.onclick=()=>stopjob(n);d.appendChild(b);j.appendChild(d)});
 if(!parkLoaded){document.getElementById('paz').value=s.park.az??'';document.getElementById('pel').value=s.park.el??'';
  document.getElementById('pauto').checked=!!s.park.auto;parkLoaded=true}
 document.getElementById('log').textContent=s.log.join('\n');
 if(s.live){document.querySelectorAll('.live').forEach(L=>{const atEnd=L.scrollTop+L.clientHeight>=L.scrollHeight-20;
  L.style.display='block';L.textContent=s.live.name+'\n'+(s.live.lines.join('\n')||'(starting...)');if(atEnd)L.scrollTop=L.scrollHeight})}
 }catch(e){console.log(e);
 // one slow answer is normal (e.g. while a satellite is looked up); warn only after 3 misses in a row
 if(++fails>=3){document.getElementById('pdot').style.background='var(--bad)';document.getElementById('pstate').textContent='No answer from the panel (is the 0-panel window still open?)'}}}
document.getElementById('sat').value=localStorage.sat||'SO-50';
document.getElementById('sat').addEventListener('keydown',e=>{if(e.key==='Enter')loadSat(true)});
show(location.hash.slice(1)||localStorage.page||'home');   // #track opens that page
loadSat(false);setInterval(()=>loadSat(false),300000);
refresh();setInterval(refresh,2000);
</script></body></html>"""


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype):
        data = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _peltrack(self, body=None):
        """Pass /peltrack/... on to Peltrack, so the user needs only the panel's port."""
        origin = self.headers.get("Origin")
        if origin and origin.split("://")[-1] != self.headers.get("Host"):
            return self._send(403, "forbidden", "text/plain")       # blocks other websites
        headers = {k: v for k, v in self.headers.items()
                   if k.lower() not in ("connection", "upgrade", "accept-encoding", "content-length")}
        conn = http.client.HTTPConnection("127.0.0.1", saved_port("web_port.txt", 5000), timeout=60)
        try:
            conn.request(self.command, self.path[len("/peltrack"):], body=body, headers=headers)
            r = conn.getresponse()
            data = r.read()
        except (OSError, http.client.HTTPException):
            return self._send(502, "Peltrack is not running. Press 1. Connect rotor on Home.", "text/plain")
        finally:
            conn.close()
        try:
            self.send_response(r.status)
            for k, v in r.getheaders():
                if k.lower() not in ("connection", "transfer-encoding", "content-length", "date", "server"):
                    self.send_header(k, v)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except OSError:
            pass                       # the browser closed the page meanwhile

    def do_GET(self):
        if self.path.startswith("/peltrack/"):
            return self._peltrack()
        if self.path.split("?")[0] == "/":            # "/?theme=dark" too
            self._send(200, PAGE, "text/html; charset=utf-8")
        elif self.path == "/ping":
            self._send(200, PANEL_ID, "text/plain")
        elif self.path == "/status":
            self._send(200, json.dumps(status()), "application/json")
        elif self.path.startswith("/reports/"):       # download a made report (PDF or TLE text)
            name = self.path[len("/reports/"):]
            path = os.path.join(HERE, "reports", name)
            if not re.match(r"^passes_[A-Za-z0-9_\-]+\.(pdf|tle)$", name) or not os.path.isfile(path):
                return self._send(404, "not found", "text/plain")
            with open(path, "rb") as f:
                data = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "application/pdf" if name.endswith(".pdf") else "text/plain")
            self.send_header("Content-Disposition", 'attachment; filename="%s"' % (
                name if name.endswith(".pdf") else name[:-4] + "_TLE.txt"))
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        else:
            self._send(404, "not found", "text/plain")

    def do_POST(self):
        if self.path.startswith("/peltrack/"):
            return self._peltrack(self.rfile.read(min(int(self.headers.get("Content-Length", 0)), 1000000)))
        # custom header = only our own page can post (blocks other websites)
        if self.path != "/api" or self.headers.get("X-Panel") != "1":
            return self._send(403, "forbidden", "text/plain")
        try:
            n = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(min(n, 10000)) or b"{}")
            msg = act(body)
        except Exception as err:          # show the error on the page instead of crashing
            msg = "Error: %s" % err
        self._send(200, msg, "text/plain; charset=utf-8")


class Server(ThreadingHTTPServer):
    allow_reuse_address = os.name != "nt"    # on Windows "reuse" would share another program's port


def main():
    srv = None
    for port in PORTS:
        if is_panel(port):
            print("The panel is already running on port %d. Opening the browser..." % port)
            webbrowser.open("http://localhost:%d" % port)
            return
    for port in PORTS + [0]:                 # 0 = all taken: let the system give any free port
        if port and not port_free(port):
            print("Port %d is used by another program, trying the next one..." % port)
            continue
        try:
            srv = Server(("127.0.0.1", port), H)
            port = srv.server_address[1]
            break
        except OSError:
            continue
    if srv is None:
        print("No free port found.")
        return
    url = "http://localhost:%d" % port
    print("Control panel: %s   (keep this window open; closing it stops the panel)" % url)
    if "--no-browser" not in sys.argv:
        threading.Timer(1.0, webbrowser.open, args=(url,)).start()
    srv.serve_forever()


if __name__ == "__main__":
    main()
