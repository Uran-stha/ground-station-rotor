"""Automatic satellite tracker for the Pivot rotor via Peltrack (rotctld on port 4533 or the next free one).

  python sat_track.py passes ISS            -> next passes list
  python sat_track.py track 25544 --dry     -> dry run (prints, no rotor)
  python sat_track.py track ISS             -> real tracking (Peltrack must be running)
  python sat_track.py find FOX              -> search satellites by name, shows NORAD numbers

Satellite = NORAD number (e.g. 25544) or name (e.g. ISS, "SO-50"). Any satellite works:
TLEs come from my-tles.txt (your own), then Celestrak, then SatNOGS DB (see fetch_tle).
Station location is in station.json (next to this file).
Peltrack takes TRUE azimuth (North = 0); its AZ_OFFSET_DEG is read (read-only)
from Peltrack config.json only to know where the cable-wrap point is.
"""
import argparse
import json
import math
import os
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

from skyfield.api import EarthSatellite, load, wgs84

HERE = os.path.dirname(os.path.abspath(__file__))
STATION_FILE = os.path.join(HERE, "station.json")
TLE_DIR = os.path.join(HERE, "tle-cache")
PELTRACK_DIR = os.path.normpath(os.path.join(HERE, "..", "Peltrack-main"))
PELTRACK_CONFIG = os.path.join(PELTRACK_DIR, "config.json")
PELTRACK_LIMITS = os.path.join(PELTRACK_DIR, "limits.json")

DEFAULT_STATION = {"name": "Kathmandu (CHANGE ME)", "lat": 27.7172, "lon": 85.3240, "alt_m": 1400,
                   "min_el": 5.0, "park_az": None, "park_el": 0.0, "half_beam_deg": 7.0}

# Short names -> NORAD numbers (Celestrak name search is a substring match).
ALIASES = {"ISS": "25544", "SO-50": "27607", "AO-91": "43017", "AO-27": "22825",
           "RS-44": "44909", "IO-117": "53106", "PO-101": "43678", "TEVEL": "TEVEL"}

TLE_MAX_AGE_H = 12   # re-download TLEs older than this
# While a pass is tracked this file holds its LOS (+60 s); park.py --watch won't park then.
TRACK_LOCK = os.path.join(HERE, "tracking.lock")
# Held open by the one program that may drive the rotor (see claim_rotor).
TRACKER_LOCK = os.path.join(HERE, "tracker.lock")

# ---- Where TLEs come from (checked in this order) ----
#  1. my-tles.txt (next to this file): TLEs you paste in yourself. Used first, never downloaded.
#  2. Celestrak (celestrak.org): every tracked object. Search by NORAD number or name.
#  3. SatNOGS DB (db.satnogs.org): fallback by NORAD number, has many new cubesats.
#  Downloads are kept in tle-cache\ so tracking still works offline.
MY_TLE_FILE = os.path.join(HERE, "my-tles.txt")
CELESTRAK = "https://celestrak.org/NORAD/elements/gp.php?"
SATNOGS_TLE = "https://db.satnogs.org/api/tle/?format=json&norad_cat_id="
SATNOGS_TX = "https://db.satnogs.org/api/transmitters/?format=json&satellite__norad_cat_id="
UA = {"User-Agent": "sat-track/1.0"}

MY_TLE_HELP = """# my-tles.txt - paste your own TLEs here (for satellites not on Celestrak,
# or a fresh TLE from the satellite team / SatNOGS / a launch announcement).
# This file is checked FIRST, before anything is downloaded.
#
# Format: 3 lines per satellite (name, line 1, line 2). Lines starting with # are ignored.
# Then type the name or the NORAD number (the 5 digits after "1 ") in the panel.
#
# Example (delete or replace it):
# MY-CUBESAT
# 1 99999U 26001A   26354.50000000  .00001000  00000+0  50000-4 0  9990
# 2 99999  97.5000 200.0000 0010000 100.0000 260.0000 15.10000000    10
#
# Remember: a TLE gets old. Paste a new one every few days, or the antenna will miss.
"""

ts = load.timescale()
LOCAL_TZ = datetime.now().astimezone().tzinfo


# ---------------------------------------------------------------- config
_claim = None            # the open lock file: Windows frees it when this program ends, however it ends


def _lock_file():
    """The lock file, locked for us, or (None, who has it)."""
    fd = os.open(TRACKER_LOCK, os.O_RDWR | os.O_CREAT)
    try:
        if os.name == "nt":
            import msvcrt
            os.lseek(fd, 1000, os.SEEK_SET)     # lock one byte after the text, so others can read the text
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd, None
    except OSError:
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            who = json.loads(os.read(fd, 900).decode("utf-8", "replace"))
        except (OSError, ValueError):
            who = {}
        os.close(fd)
        return None, {"pid": who.get("pid"), "what": who.get("what", "A tracker"), "since": who.get("since", "?")}


def tracker_running():
    """The tracker / auto station that drives the rotor now: {"pid", "what", "since"}, or None."""
    for _ in range(3):                  # another program may only be asking the same question
        fd, who = _lock_file()
        if fd is not None:
            os.close(fd)
            return None
        time.sleep(0.05)
    return who


def keep_awake():
    """Windows must not sleep while a tracker runs, also when nobody touches the PC: sleep stops the
    tracker in mid-pass. The screen may still switch off. Ends by itself when this program ends.
    It does not help against closing the lid or pressing Sleep."""
    if os.name != "nt":
        return True
    import ctypes
    ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
    call = ctypes.windll.kernel32.SetThreadExecutionState
    call.argtypes, call.restype = [ctypes.c_uint], ctypes.c_uint
    ok = bool(call(ES_CONTINUOUS | ES_SYSTEM_REQUIRED))     # 0 = Windows refused
    if not ok:
        print("  ! Could not keep the PC awake. Set Windows sleep to Never while you track.")
    return ok


def claim_rotor(what):
    """Only one tracker may drive the rotor: two of them send every move twice and park at different
    places. Ends this program if another one is already running."""
    global _claim
    for _ in range(10):
        _claim, who = _lock_file()
        if _claim is not None:
            break
        time.sleep(0.2)
    else:
        sys.exit("NOT STARTED: %s is already running (since %s). Only one tracker may drive the rotor. "
                 "End it first: panel > Home > Running now." % (who["what"], who["since"]))
    os.ftruncate(_claim, 0)
    os.lseek(_claim, 0, os.SEEK_SET)
    os.write(_claim, json.dumps({"pid": os.getpid(), "what": what,
                                 "since": datetime.now().strftime("%d %b %H:%M")}).encode())
    keep_awake()


def load_station():
    if not os.path.exists(STATION_FILE):
        with open(STATION_FILE, "w", encoding="utf-8") as f:
            json.dump(DEFAULT_STATION, f, indent=2)
    with open(STATION_FILE, encoding="utf-8") as f:
        st = dict(DEFAULT_STATION)
        st.update(json.load(f))
    return st


def load_rotor_geometry():
    """AZ offset (rotor az 0 -> true az) and rotor az/el limits, read-only from Peltrack."""
    off, az_min, az_max, el_min, el_max = 0.0, 0.0, 358.0, 0.0, 90.0
    try:
        with open(PELTRACK_CONFIG, encoding="utf-8") as f:
            off = float(json.load(f).get("AZ_OFFSET_DEG", 0.0))
    except (OSError, ValueError):
        pass
    try:
        with open(PELTRACK_LIMITS, encoding="utf-8") as f:
            lim = json.load(f)
        az = lim.get("az", lim)
        el = lim.get("el", lim)
        az_min = float(az.get("min", az.get("az_min", az_min)))
        az_max = float(az.get("max", az.get("az_max", az_max)))
        el_min = float(el.get("min", el.get("el_min", el_min)))
        el_max = float(el.get("max", el.get("el_max", el_max)))
    except (OSError, ValueError, AttributeError):
        pass
    return off, az_min, az_max, max(el_min, 0.0), min(el_max, 90.0)


# ---------------------------------------------------------------- TLE
def parse_tle_text(text):
    """Text -> list of (name, line1, line2). Accepts 3-line or 2-line TLEs, '# comments'."""
    lines = [l.rstrip() for l in text.splitlines() if l.strip() and not l.lstrip().startswith("#")]
    out = []
    for i in range(len(lines) - 1):
        l1, l2 = lines[i].strip(), lines[i + 1].strip()
        if l1.startswith("1 ") and l2.startswith("2 ") and len(l1) >= 60 and len(l2) >= 60:
            name = lines[i - 1].strip() if i > 0 and not lines[i - 1].lstrip()[:2] in ("1 ", "2 ") else ""
            if name.startswith("0 "):              # SatNOGS / Space-Track style "0 NAME"
                name = name[2:].strip()
            out.append((name or "NORAD " + l1[2:7].strip(), l1, l2))
    return out


def match_score(name, l1, query):
    """How well a TLE fits what the user typed. 0 = exact ... 3 = contains, None = no match."""
    q = query.strip().upper()
    if q.isdigit():
        return 0 if l1[2:7].strip().lstrip("0") == q.lstrip("0") else None
    n = name.upper()
    if n == q:
        return 0
    if "(" + q + ")" in n:                          # "SAUDISAT 1C (SO-50)" matches "SO-50"
        return 1
    if n.startswith(q):
        return 2
    if q in n:
        return 3
    return None


def best_matches(tles, query):
    scored = [(match_score(n, a, query), n, a, b) for n, a, b in tles]
    scored = [s for s in scored if s[0] is not None]
    scored.sort(key=lambda s: s[0])
    return [(n, a, b) for _, n, a, b in scored if _ == scored[0][0]] if scored else []


def _download(url):
    req = urllib.request.Request(url, headers=UA)
    return urllib.request.urlopen(req, timeout=20).read().decode("utf-8", "replace")


def download_celestrak(query):
    """Celestrak TLE text for a NORAD number or (part of a) name; '' if not found."""
    q = {"CATNR": query} if query.isdigit() else {"NAME": query}
    q["FORMAT"] = "tle"
    try:
        return _download(CELESTRAK + urllib.parse.urlencode(q))
    except urllib.error.HTTPError as err:
        if err.code == 404:          # Celestrak answers 404 when nothing matches
            return ""
        raise


def satnogs_all():
    """All SatNOGS DB TLEs (~1700, about 0.5 MB), cached 24 h. They use ham nicknames
    such as 'AO-91', so names that Celestrak does not know are found here."""
    path = os.path.join(TLE_DIR, "satnogs_all.tle")
    if not (os.path.exists(path) and time.time() - os.path.getmtime(path) < 24 * 3600):
        print("Downloading the SatNOGS list (once a day, about 30 s)...")
        try:
            rows = json.loads(urllib.request.urlopen(urllib.request.Request(
                "https://db.satnogs.org/api/tle/?format=json", headers=UA), timeout=90).read())
            os.makedirs(TLE_DIR, exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                f.write("".join("%s\n%s\n%s\n" % (r["tle0"], r["tle1"], r["tle2"]) for r in rows))
        except (OSError, ValueError) as err:
            print("SatNOGS list download failed (%s)." % err)
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        return parse_tle_text(f.read())


def download_satnogs(norad):
    """SatNOGS DB TLE as 3-line text ('' if none)."""
    rows = json.loads(_download(SATNOGS_TLE + str(int(norad))))
    return "".join("%s\n%s\n%s\n" % (r["tle0"], r["tle1"], r["tle2"]) for r in rows)


def read_my_tles():
    """TLEs from my-tles.txt (the file is created with instructions the first time)."""
    if not os.path.exists(MY_TLE_FILE):
        with open(MY_TLE_FILE, "w", encoding="utf-8") as f:
            f.write(MY_TLE_HELP)
    with open(MY_TLE_FILE, encoding="utf-8") as f:
        return parse_tle_text(f.read())


def to_sat(t):
    return EarthSatellite(t[1], t[2], t[0], ts)


def fetch_tle(sat):
    """Return EarthSatellite for a NORAD number or name.
    Order: my-tles.txt -> tle-cache (if fresh) -> Celestrak -> SatNOGS -> old cache."""
    os.makedirs(TLE_DIR, exist_ok=True)
    sat = ALIASES.get(sat.strip().upper(), sat.strip())

    # 1. your own pasted TLEs
    mine = best_matches(read_my_tles(), sat)
    if mine:
        print("TLE from my-tles.txt: %s" % mine[0][0])
        return to_sat(mine[0])

    # 2./3. downloaded TLEs, cached in tle-cache\<query>.tle
    key = "".join(c if c.isalnum() else "_" for c in sat.upper())
    path = os.path.join(TLE_DIR, key + ".tle")
    fresh = os.path.exists(path) and time.time() - os.path.getmtime(path) < TLE_MAX_AGE_H * 3600
    if not fresh:
        text = ""
        try:
            text = download_celestrak(sat)
            if not parse_tle_text(text):
                print("Celestrak: '%s' not found (%s)" % (sat, text.strip()[:80]))
                text = ""
        except OSError as err:
            print("Celestrak download failed (%s)." % err)
        if not text and sat.isdigit():
            try:
                text = download_satnogs(sat)
                if parse_tle_text(text):
                    print("TLE from SatNOGS DB (not on Celestrak).")
            except (OSError, ValueError) as err:
                print("SatNOGS download failed (%s)." % err)
        if not text and not sat.isdigit():     # a ham nickname like AO-91 -> SatNOGS list
            hits = best_matches(satnogs_all(), sat)
            if hits:
                print("Name found in SatNOGS DB: %s (NORAD %s)" % (hits[0][0], hits[0][1][2:7].strip()))
                text = "".join("%s\n%s\n%s\n" % h for h in hits)
        if parse_tle_text(text):
            with open(path, "w", encoding="utf-8") as f:
                f.write(text)
        elif os.path.exists(path):
            print("Using the cached copy (offline or not found).")
    if not os.path.exists(path):
        sys.exit("No TLE for '%s'. Try: sat_track.py find %s  (or paste it into my-tles.txt)"
                 % (sat, sat))
    with open(path, encoding="utf-8") as f:
        tles = parse_tle_text(f.read())
    if not tles:
        sys.exit("TLE file is damaged: " + path)
    hits = best_matches(tles, sat) or tles
    if len(hits) > 1:
        print("Several satellites match '%s', using the first: %s (NORAD %s)" % (
            sat, hits[0][0], hits[0][1][2:7].strip()))
        print("  Others: %s" % ", ".join("%s=%s" % (n, a[2:7].strip()) for n, a, _ in hits[1:8]))
        print("  To be exact, type the NORAD number instead of the name.")
    return to_sat(hits[0])


def load_group(group):
    """All satellites of a Celestrak group (e.g. 'amateur', 'cubesat', 'weather', 'noaa'),
    or 'my-tles' for everything in my-tles.txt. Cached like single TLEs."""
    if group.lower() in ("my-tles", "my-tles.txt", "mine"):
        return [to_sat(t) for t in read_my_tles()]
    if group.lower() == "uhf-alive":      # made by sat_status.py: working sats your Yagi hears
        path = os.path.join(HERE, "status", "uhf-alive.tle")
        if not os.path.exists(path):
            print("status\\uhf-alive.tle not found: run sat_status.py (panel: Satellite status) first.")
            return []
        with open(path, encoding="utf-8") as f:
            return [to_sat(t) for t in parse_tle_text(f.read())]
    os.makedirs(TLE_DIR, exist_ok=True)
    path = os.path.join(TLE_DIR, "group_%s.tle" % "".join(c if c.isalnum() else "_" for c in group))
    if not (os.path.exists(path) and time.time() - os.path.getmtime(path) < TLE_MAX_AGE_H * 3600):
        try:
            text = _download(CELESTRAK + urllib.parse.urlencode({"GROUP": group, "FORMAT": "tle"}))
            if parse_tle_text(text):
                with open(path, "w", encoding="utf-8") as f:
                    f.write(text)
            else:
                print("Celestrak group '%s' not found (%s)" % (group, text.strip()[:80]))
        except OSError as err:
            print("Group download failed (%s); using the cached copy." % err)
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        return [to_sat(t) for t in parse_tle_text(f.read())]


def downlinks(norad):
    """Active downlink frequencies from SatNOGS DB: list of (MHz, mode, description)."""
    try:
        rows = json.loads(_download(SATNOGS_TX + str(int(norad))))
    except (OSError, ValueError):
        return []
    return [(r["downlink_low"] / 1e6, r.get("mode") or "?", r.get("description") or "")
            for r in rows if r.get("alive") and r.get("status") == "active" and r.get("downlink_low")]


def find_sats(query):
    """Print every satellite whose name contains the text (or with that NORAD number)."""
    query = query.strip()
    hits = [("my-tles.txt",) + t for t in read_my_tles() if match_score(t[0], t[1], query) is not None]
    try:
        hits += [("Celestrak",) + t for t in parse_tle_text(download_celestrak(query))]
    except OSError as err:
        print("Celestrak search failed (%s)." % err)
    if not hits and query.isdigit():
        try:
            hits += [("SatNOGS",) + t for t in parse_tle_text(download_satnogs(query))]
        except (OSError, ValueError):
            pass
    if not query.isdigit():          # ham nicknames (AO-91, HADES ...) from the SatNOGS list
        have = set(a[2:7] for _, _, a, _ in hits)
        hits += [("SatNOGS",) + t for t in satnogs_all()
                 if match_score(t[0], t[1], query) is not None and t[1][2:7] not in have]
    if not hits:
        print("Nothing found for '%s'. Try a shorter part of the name (e.g. FOX, NOAA, CUBE)"
              " or the NORAD number. Not online at all? Paste the TLE into my-tles.txt." % query)
        return
    print("\nFound %d for '%s':\n\n  NORAD  Name                        From         TLE age" % (len(hits), query))
    now = datetime.now(timezone.utc)
    for src, n, a, b in hits[:60]:
        age = (now - to_sat((n, a, b)).epoch.utc_datetime()).days
        print("  %5s  %-26s  %-11s  %d days" % (a[2:7].strip(), n[:26], src, age))
    if len(hits) > 60:
        print("  ... and %d more (type more of the name)" % (len(hits) - 60))
    if len(hits) <= 5:     # show radio frequencies for a short list
        print("\nDownlinks (SatNOGS DB). Your Yagi is for ~435-438 MHz:")
        for src, n, a, b in hits:
            dl = downlinks(a[2:7])
            print("  %s: %s" % (n.strip(), ", ".join(
                "%.3f MHz %s%s" % (f, m, " <- fits" if 435 <= f <= 438 else "") for f, m, _ in dl)
                or "no active downlink listed"))
    print("\nTo track: type the NORAD number (most exact) or the name in the Satellite box.")


# ---------------------------------------------------------------- geometry
class Geo:
    def __init__(self, st):
        self.st = st
        self.obs = wgs84.latlon(st["lat"], st["lon"], elevation_m=st["alt_m"])
        self.off, self.az_min, self.az_max, self.el_min, self.el_max = load_rotor_geometry()

    def azel(self, sat, when):
        t = ts.from_datetime(when)
        alt, az, dist = (sat - self.obs).at(t).altaz()
        return az.degrees % 360.0, alt.degrees, dist.km

    def rotor_az(self, true_az):
        return (true_az - self.off) % 360.0

    def true_az(self, rotor_az):
        return (rotor_az + self.off) % 360.0

    def passes(self, sat, hours=24.0, min_el=None, start=None):
        min_el = self.st["min_el"] if min_el is None else min_el
        t0 = start or datetime.now(timezone.utc)
        t1 = t0 + timedelta(hours=hours)
        times, events = sat.find_events(self.obs, ts.from_datetime(t0), ts.from_datetime(t1),
                                        altitude_degrees=0.0)
        out, cur = [], {}
        for t, e in zip(times, events):
            d = t.utc_datetime()
            if e == 0:
                cur = {"aos": d}
            elif e == 1:
                cur["tca"] = d
            elif e == 2 and "aos" in cur and "tca" in cur:
                cur["los"] = d
                cur["max_el"] = self.azel(sat, cur["tca"])[1]
                if cur["max_el"] >= min_el:
                    cur["aos_az"] = self.azel(sat, cur["aos"])[0]
                    cur["los_az"] = self.azel(sat, d)[0]
                    cur["wrap"] = self.crosses_wrap(sat, cur["aos"], d)
                    out.append(cur)
                cur = {}
        return out

    def crosses_wrap(self, sat, aos, los):
        prev = None
        t = aos
        while t <= los:
            r = self.rotor_az(self.azel(sat, t)[0])
            if prev is not None and abs(r - prev) > 180:
                return True
            prev = r
            t += timedelta(seconds=5)
        return False


def fmt_local(d):
    return d.astimezone(LOCAL_TZ).strftime("%m-%d %H:%M:%S")


def print_passes(geo, sat, hours, min_el):
    ps = geo.passes(sat, hours, min_el)
    print("\n%s  |  station %s (%.4f, %.4f, %d m)" % (sat.name, geo.st["name"], geo.st["lat"],
                                                    geo.st["lon"], geo.st["alt_m"]))
    print("Next %d hours, max el >= %.0f deg  (local time)\n" % (hours, min_el))
    if not ps:
        print("  No passes.")
        return ps
    print("  #  AOS (start)      Max-El  LOS (end)       Min  AOS-az LOS-az  Wrap")
    for i, p in enumerate(ps, 1):
        mins = (p["los"] - p["aos"]).total_seconds() / 60
        print("%3d  %s  %5.1f   %s  %4.1f  %5.0f  %5.0f   %s" % (
            i, fmt_local(p["aos"]), p["max_el"], fmt_local(p["los"]), mins,
            p["aos_az"], p["los_az"], plan_wrap(geo, sat, p)["mode"] if p["wrap"] else "-"))
    print("\nWrap: cable-wrap point is true az ~%.0f (South). Crossing North (0/360) is fine."
          % geo.true_az(geo.az_max + 1))
    print("  skip_before / skip_after = the short, low part on one side of the wrap point is skipped; no full turn.")
    print("  swing = both parts are long; the rotor turns round once mid-pass (~48 s of signal lost).")
    return ps


# ---------------------------------------------------------------- rotor link
def control_port():
    """Peltrack's control port (it writes the port it got to control_port.txt)."""
    try:
        with open(os.path.join(os.path.dirname(PELTRACK_CONFIG), "control_port.txt"), encoding="ascii") as f:
            return int(f.read())
    except (OSError, ValueError):
        return 4533


class Rotor:
    """Minimal rotctld client. port None = find Peltrack's port. dry=True prints only."""

    def __init__(self, host, port, dry):
        self.dry = dry
        self.sock = None
        self.addr = (host, port)
        if not dry:
            self.connect()

    def connect(self):
        self.sock = socket.create_connection((self.addr[0], self.addr[1] or control_port()), timeout=5)
        self.buf = b""

    def _line(self):
        while b"\n" not in self.buf:
            chunk = self.sock.recv(1024)
            if not chunk:
                raise OSError("Peltrack closed the connection")
            self.buf += chunk
        line, self.buf = self.buf.split(b"\n", 1)
        return line.decode().strip()

    def _cmd(self, text, nlines):
        for attempt in range(2):
            try:
                self.sock.sendall((text + "\n").encode())
                return [self._line() for _ in range(nlines)]
            except OSError as err:
                print("  ! rotor link: %s, reconnect..." % err)
                time.sleep(1)
                try:
                    self.connect()
                except OSError:
                    pass
        raise OSError("Cannot connect to Peltrack (port %d). Is Peltrack running?" % (self.addr[1] or control_port()))

    def get(self):
        if self.dry:
            return None
        a, e = self._cmd("p", 2)
        return float(a), float(e)

    def renew(self):
        """Fresh connection before a pass (Peltrack refuses the first move on a connection
        that is older than the last power loss)."""
        if self.dry:
            return
        try:
            self.sock.close()
            self.connect()
        except OSError:
            pass            # _cmd reports it and tries again

    def goto(self, az, el):
        """True = accepted. False = refused: START not pressed, or the rotor lost power."""
        if self.dry:
            return True
        r = self._cmd("P %.2f %.2f" % (az, el), 1)
        if r[0] == "RPRT -9":
            print("  ! Rotor not started (or it lost power). It stays still until you press START.")
            return False
        if r[0] != "RPRT 0":
            print("  ! Peltrack reply: %s" % r[0])
        return True

    def stop(self):
        if not self.dry:
            try:
                self._cmd("S", 1)
            except OSError:
                pass


def slept_for(last_turn):
    """Say it when the tracking loop (about 1 s per turn) stood still: the PC was asleep."""
    gap = time.time() - last_turn
    if gap > 45:
        print("  ! The PC was asleep (or stopped) for %d s: the rotor was not steered in that time." % gap)


def ang_diff(a, b):
    return abs((a - b + 180) % 360 - 180)


# ---------------------------------------------------------------- tracker
class Tracker:
    def __init__(self, geo, sat, rotor, step, lead):
        self.geo, self.sat, self.rotor = geo, sat, rotor
        self.step, self.lead = step, lead
        self.last_sent = None          # (rotor_az, el)
        self.sent_at = 0.0
        self.last_pos = None
        self.pos_changed_at = 0.0
        self.unwrapped = None          # continuous rotor az of the satellite
        self.aborted = False           # pass dropped: the rotor lost power / START not pressed

    def busy(self, pos):
        """True while Peltrack is still moving to the last target (avoid queueing goto's)."""
        if self.last_sent is None or pos is None:
            return False
        now = time.time()
        if self.last_pos is None or ang_diff(pos[0], self.last_pos[0]) > 0.2 or abs(pos[1] - self.last_pos[1]) > 0.2:
            self.pos_changed_at = now
        self.last_pos = pos
        r_az = self.geo.rotor_az(pos[0])
        reached = abs(r_az - self.last_sent[0]) <= 1.0 and abs(pos[1] - self.last_sent[1]) <= 1.0
        stalled = now - self.pos_changed_at > 3.0 and now - self.sent_at > 3.0
        timeout = now - self.sent_at > 90
        return not (reached or stalled or timeout)

    def rotor_target(self, true_az, el):
        """Rotor az inside [az_min, az_max], keeping continuity across the cable-wrap point.
        Past a limit we hold at the limit while the satellite is within half beamwidth,
        then swing round once."""
        g = self.geo
        raw = g.rotor_az(true_az)
        if self.unwrapped is None:
            self.unwrapped = raw
        else:
            d = (raw - self.unwrapped + 180) % 360 - 180
            self.unwrapped += d
        u = self.unwrapped
        hb = g.st["half_beam_deg"]
        if u > g.az_max:
            if u - g.az_max <= hb:
                r = g.az_max
            else:
                self.unwrapped -= 360
                r = max(self.unwrapped, g.az_min)
                print("  >> cable-wrap: rotor turning back the other way (az %.0f -> %.0f)" % (g.az_max, r))
        elif u < g.az_min:
            if g.az_min - u <= hb:
                r = g.az_min
            else:
                self.unwrapped += 360
                r = min(self.unwrapped, g.az_max)
                print("  >> cable-wrap: rotor turning back the other way (az %.0f -> %.0f)" % (g.az_min, r))
        else:
            r = u
        # never command the tilt right down to its bottom end (stall -> rotor reset)
        el = min(max(el, g.el_min, float(g.st.get("min_cmd_el", 2.0))), g.el_max)
        return r, el

    def send(self, r_az, el, why):
        true = self.geo.true_az(r_az)
        if not self.rotor.goto(true, el):
            self.last_sent = None
            self.aborted = True
            return
        self.last_sent = (r_az, el)
        self.sent_at = time.time()
        print("  %s  P %6.1f %5.1f   (rotor az %5.1f)  %s" % (
            datetime.now().strftime("%H:%M:%S"), true, el, r_az, why))

    on_tick = None   # optional callback(now_utc, az, el, km, antenna_pos) each second (auto_station)

    def run_pass(self, p, simulate=False):
        """Track one pass. simulate=True runs the pass in fast-forward (dry test)."""
        g, st = self.geo, self.geo.st
        self.unwrapped = None
        self.rotor.renew()
        clock0 = datetime.now(timezone.utc)
        sim_start = p["aos"] - timedelta(seconds=90)

        def now_utc():
            if simulate:
                return sim_start + (datetime.now(timezone.utc) - clock0) * 30
            return datetime.now(timezone.utc)

        real = not simulate and not self.rotor.dry
        hb = [0.0]

        def heartbeat():
            """Rewrite tracking.lock every 5 s: Peltrack then knows a pass is live and
            does not auto-park when the rotor comes back after a power cut."""
            if real and time.time() - hb[0] >= 5:
                hb[0] = time.time()
                try:
                    with open(TRACK_LOCK, "w", encoding="utf-8") as f:
                        f.write((p["los"] + timedelta(seconds=60)).isoformat() + " " + self.sat.name)
                except OSError:
                    pass
        heartbeat()
        plan = plan_wrap(g, self.sat, p)
        if plan["mode"] != "none":
            print("  WRAP PLAN: " + plan["why"])

        # --- pre-position at AOS azimuth (or at the far side of the wrap), horizon
        first = plan["t_cross"] + timedelta(seconds=2) if plan["mode"] == "skip_before" else p["aos"]
        az0, el0, _ = g.azel(self.sat, first)
        r, e = self.rotor_target(az0, max(el0, 0.0) if plan["mode"] == "skip_before" else 0.0)
        self.send(r, e, "pre-position (%s)" % ("far side of the wrap point" if plan["mode"] == "skip_before" else "AOS"))
        self.aborted = False       # not started yet is fine here: START may still come before AOS
        print("  Pass start: %s local, max el %.0f, end %s" % (
            fmt_local(p["aos"]), p["max_el"], fmt_local(p["los"])))
        if not simulate:
            while now_utc() < p["aos"] - timedelta(seconds=2):
                heartbeat()
                left = (p["aos"] - now_utc()).total_seconds()
                print("\r  %4d s until AOS...   " % left, end="", flush=True)
                time.sleep(min(5, max(left - 2, 0.5)))
            print()

        last_turn = time.time()
        while now_utc() < p["los"] + timedelta(seconds=5):
            slept_for(last_turn)
            last_turn = time.time()
            t = now_utc() + timedelta(seconds=self.lead)
            if plan["mode"] == "skip_before" and t < plan["t_cross"] + timedelta(seconds=2):
                time.sleep(0.05 if simulate else 1.0)       # wait on the far side
                continue
            if plan["mode"] == "skip_after" and t > plan["t_cross"] - timedelta(seconds=2):
                print("  Wrap point reached: skipping the last %d s of the pass (to protect the cable). Parking."
                      % (p["los"] - t).total_seconds())
                break
            heartbeat()
            az, el, km = g.azel(self.sat, t)
            pos = self.rotor.get()
            if self.on_tick:
                self.on_tick(now_utc(), az, el, km, pos)
            if el < -1:
                time.sleep(0.05 if simulate else 1.0)
                continue
            r, e = self.rotor_target(az, max(el, 0.0))
            if not self.busy(pos):
                # off = antenna is far from what we last asked: the rotor lost that move
                # (power cut / self-test / feedback loss), so ask again.
                off = (pos is not None and self.last_sent is not None
                       and (abs(g.rotor_az(pos[0]) - self.last_sent[0]) > 3 * self.step
                            or abs(pos[1] - self.last_sent[1]) > 3 * self.step))
                if (self.last_sent is None or off or abs(r - self.last_sent[0]) >= self.step
                        or abs(e - self.last_sent[1]) >= self.step):
                    if off and abs(r - self.last_sent[0]) < self.step and abs(e - self.last_sent[1]) < self.step:
                        print("  ! antenna is not on target (rotor reset / power?), sending again")
                    extra = "sat az %.1f el %.1f  %d km" % (az, el, km)
                    if pos:
                        extra += "  | antenna %.1f %.1f" % pos
                    self.send(r, e, extra)
                    if self.aborted:
                        print("  Pass dropped. Press START: the rotor parks, then the next pass is tracked.")
                        break
            time.sleep(0.05 if simulate else 1.0)
        slept_for(last_turn)          # slept past the end of the pass: say so, it is not a normal finish
        print("  Pass finished (LOS).")
        try:
            os.remove(TRACK_LOCK)
        except OSError:
            pass

    def park(self):
        r_az, el = park_target(self.geo)
        self.send(r_az, el, "park")
        self.unwrapped = None


def plan_wrap(geo, sat, p, min_el=3.0):
    """Decide BEFORE AOS what to do if the pass crosses the cable-wrap point.

    The rotor has 358 deg without overlap (position feedback is single-turn, so
    going past 360 would be unsafe for the coax). Options:
      none        - no crossing, track the whole pass
      skip_before - the part before the crossing is short/low: start on the far side
      skip_after  - the part after the crossing is short/low: stop at the crossing
      swing       - both parts are worth it: swing round once (~40 s lost)
    """
    t, prev, t_cross = p["aos"], None, None
    before = after = 0.0
    swing_loss = 360.0 / 9.4 + 10      # s: full swing at AZ speed + settle
    while t <= p["los"]:
        az, el, _ = geo.azel(sat, t)
        r = geo.rotor_az(az)
        if prev is not None and abs(r - prev) > 180 and t_cross is None:
            t_cross = t
        if el >= min_el:
            if t_cross is None:
                before += 2
            else:
                after += 2
        prev = r
        t += timedelta(seconds=2)
    if t_cross is None:
        return {"mode": "none", "t_cross": None, "why": ""}
    tc = fmt_local(t_cross)
    if min(before, after) < 2 * swing_loss:   # short side is low anyway; skipping it is kinder to coax
        if before <= after:
            return {"mode": "skip_before", "t_cross": t_cross,
                    "why": "Wrap point at %s. Skip the first %d s (low), track the next %d s. No full turn."
                           % (tc, before, after)}
        return {"mode": "skip_after", "t_cross": t_cross,
                "why": "Wrap point at %s. Track the first %d s, skip the last %d s (low). No full turn."
                       % (tc, before, after)}
    return {"mode": "swing", "t_cross": t_cross,
            "why": "Wrap point at %s; both parts are long (%d s / %d s), so the rotor turns round once (~%d s of signal lost)."
                   % (tc, before, after, swing_loss)}


def park_target(geo):
    """(rotor az, el) of the park position from station.json.
    park_az = TRUE azimuth, or null = cable-neutral middle of the rotor range."""
    st = dict(geo.st)
    try:                                         # read it again: it may have been changed in Settings
        new = load_station()
        st.update({k: new.get(k) for k in ("park_rotor_az", "park_az", "park_el")})
    except (OSError, ValueError):
        pass
    if st.get("park_rotor_az") is not None:      # dashboard (rotor) az: unaffected by AZ_OFFSET changes
        r_az = min(max(float(st["park_rotor_az"]), geo.az_min), geo.az_max)
    elif st.get("park_az") is None:
        r_az = (geo.az_min + geo.az_max) / 2.0
    else:
        r_az = min(max(geo.rotor_az(float(st["park_az"])), geo.az_min), geo.az_max)
    el = min(max(float(st.get("park_el", 2.0)), geo.el_min), geo.el_max)     # 0 is fine for parking
    return r_az, el


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("mode", choices=["passes", "track", "where", "find"])
    ap.add_argument("sat", help="NORAD number or name (e.g. 25544, ISS, SO-50)")
    ap.add_argument("--hours", type=float, default=24)
    ap.add_argument("--min-el", type=float, default=None)
    ap.add_argument("--dry", action="store_true", help="do not move the rotor, print only")
    ap.add_argument("--sim", action="store_true", help="dry + next pass 30x fast-forward")
    ap.add_argument("--once", action="store_true", help="track one pass only")
    ap.add_argument("--step", type=float, default=1.5, help="min change before a new P is sent (deg)")
    ap.add_argument("--lead", type=float, default=1.0, help="aim this many seconds ahead (s)")
    ap.add_argument("--host", default="localhost")
    ap.add_argument("--port", type=int, default=None, help="default: found by itself")
    a = ap.parse_args()

    if a.mode == "find":          # search only, no rotor, no station needed
        find_sats(a.sat)
        return
    st = load_station()
    if a.min_el is None:
        a.min_el = st["min_el"]
    geo = Geo(st)
    sat = fetch_tle(a.sat)
    epoch_age = (datetime.now(timezone.utc) - sat.epoch.utc_datetime()).days
    print("Satellite: %s  (NORAD %d, TLE %d days old)" % (sat.name, sat.model.satnum, epoch_age))
    print("Rotor: AZ_OFFSET %.0f, rotor az %.0f..%.0f, el %.0f..%.0f (from Peltrack)"
          % (geo.off, geo.az_min, geo.az_max, geo.el_min, geo.el_max))

    if a.mode == "where":
        az, el, km = geo.azel(sat, datetime.now(timezone.utc))
        print("Now: az %.1f  el %.1f  range %d km" % (az, el, km))
        return
    if a.mode == "passes":
        print_passes(geo, sat, a.hours, a.min_el)
        return

    dry = a.dry or (a.sim and a.port in (None, 4533, control_port()))   # never fast-forward the real rotor
    if not dry:
        claim_rotor("Tracker: %s" % sat.name)
    rotor = Rotor(a.host, a.port, dry)
    trk = Tracker(geo, sat, rotor, a.step, a.lead)
    print("Mode: %s.  Ctrl+C to stop.\n" % ("DRY RUN (rotor does not move)" if dry else "REAL - rotor moves"))
    try:
        dropped = None         # LOS of a pass we gave up: do not pick it again
        while True:
            ps = geo.passes(sat, 48, a.min_el,
                            start=datetime.now(timezone.utc) - timedelta(minutes=20))
            ps = [p for p in ps if p["los"] > datetime.now(timezone.utc)
                  and (dropped is None or p["aos"] > dropped)]
            if not ps:
                print("No pass in the next 48 hours.")
                break
            p = ps[0]
            print("Next pass: %s  max el %.0f  wrap %s" % (fmt_local(p["aos"]), p["max_el"],
                                                          "YES" if p["wrap"] else "no"))
            if not a.sim:
                wait = (p["aos"] - datetime.now(timezone.utc)).total_seconds() - 120
                if wait > 0:
                    trk.park()
                    while wait > 0:
                        print("\r  Pass in %d min. Waiting at park...   " % (wait / 60 + 2),
                              end="", flush=True)
                        time.sleep(min(30, wait))
                        wait = (p["aos"] - datetime.now(timezone.utc)).total_seconds() - 120
                    print()
            trk.run_pass(p, simulate=a.sim)
            if trk.aborted:
                dropped = p["los"]
            else:
                trk.park()
            if a.once or a.sim:
                break
            time.sleep(5)
    except KeyboardInterrupt:
        print("\nStopped (Ctrl+C).")
        rotor.stop()


if __name__ == "__main__":
    main()

