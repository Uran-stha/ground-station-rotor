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
from concurrent.futures import ThreadPoolExecutor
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


def plain(text):
    """The user does not want to see the name Peltrack in the panel. It keeps running as before, and its
    own page is still at /peltrack/. File and folder names (Peltrack-main, peltrack.log) stay as they are."""
    text = re.sub(r'(^|[.!?:]\s+|["\n]\s*)Peltrack\b(?!-)', r"\1Rotor program", text)
    return re.sub(r"\bPeltrack\b(?!-)", "the rotor program", text)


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
        return "Peltrack is not running, or it did not answer. Press Connect rotor on Home."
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
        "end it on Home (Running now) first." % (who["what"], who["since"]))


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
            return ("%s is already running. End it on Home (Running now) first."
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
    return "%s started. Its output is on this page." % label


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
            return "%s is already running (see its window)" % labels.get(name, name)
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
    if r and r[0].strip() == "RPRT 0":
        first = "The rotor stopped"
    elif r is None:
        first = "STOP did not reach the rotor: Peltrack is not running. If the rotor still moves, switch off its 12 V"
    else:
        first = "STOP failed: the command was not sent to the rotor. If the rotor still moves, switch off its 12 V"
    return " ".join(x + "." for x in [first] + done)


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


_pass_lock = threading.Lock()   # it swaps sys.stdout: two pages asking at once would mix that up


def pass_info(sat):
    """Next passes of one satellite for the Home / Track pages (JSON text). Rotor not used."""
    with _pass_lock:
        return _pass_info(sat)


def _pass_info(sat):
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
        return start("Rotor program", q(os.path.join(HERE, "1-start-peltrack.bat")))
    if kind == "track":
        mode = {"dry": " --dry", "real": "", "once": " --once"}.get(a.get("mode"), " --dry")
        if mode != " --dry":
            rs = rotor_state()
            if rs is None:
                return "Peltrack is not running. Press Connect rotor on Home first."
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
                return "Peltrack is not running. Press Connect rotor on Home first."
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
            return "A satellite pass is being tracked (%s). End tracking first." % tracking()["sat"]
        d = a.get("dir")
        try:
            step = float(a.get("step", 5))
        except ValueError:
            step = 5.0
        if d not in ("up", "down", "left", "right") or not 0.5 <= step <= 30:
            return "Unknown move"
        rs = rotor_state()
        if rs is None:
            return "Peltrack is not running. Press Connect rotor on Home first."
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
        r = rotctl("P %.2f %.2f" % (new_az, el), 1)
        if r is None:
            return "Peltrack is not running."
        if r[0].strip() == "RPRT -9":
            return NOT_STARTED
        if r[0].strip() != "RPRT 0":
            return "Peltrack refused the move (%s)." % " ".join(r).strip()
        return "Moving to true AZ %.1f, EL %.1f" % (new_az, el)
    if kind in ("park", "goto", "lower"):
        if tracking():
            return "A satellite pass is being tracked (%s). End tracking first." % tracking()["sat"]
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
                return "Lowering to EL 0. Wait until Home shows: You can switch the 12 V off now."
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
        if r[0].strip() != "RPRT 0":
            return "Peltrack refused the move (%s)." % " ".join(r).strip()
        return "Moving to true AZ %.1f, EL %.1f" % (az, el)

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
with open(os.path.join(HERE, "panel_page.html"), encoding="utf-8") as _f:
    PAGE = _f.read()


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
            return self._send(502, "Peltrack is not running. Press Connect rotor on Home.", "text/plain")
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
            self._send(200, plain(json.dumps(status())), "application/json")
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
        self._send(200, plain(msg), "text/plain; charset=utf-8")


class Server(ThreadingHTTPServer):
    allow_reuse_address = os.name != "nt"    # on Windows "reuse" would share another program's port


def main():
    srv = None
    # Ask all ports at once: on Windows a closed port takes up to 2 s to say so.
    with ThreadPoolExecutor(len(PORTS)) as pool:
        running = list(pool.map(is_panel, PORTS))
    for port, found in zip(PORTS, running):
        if found:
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
