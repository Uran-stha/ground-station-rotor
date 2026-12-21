r"""Satellite status report: which satellites are working, which are dead, which fell down.
The rotor never moves. Data comes from SatNOGS DB (db.satnogs.org), cached for 24 h.

  python sat_status.py            -> summary + your tracked satellites + UHF list with passes
  python sat_status.py --no-passes  (faster, skips the pass calculation)

Groups (one satellite is in only one group):
  RE-ENTERED  = fell back into the atmosphere and burned up (or launch failed). Gone forever.
  DEAD        = still in orbit, but no working radio is known. The rotor can point at it, but
                you will hear nothing.
  ALIVE       = in orbit and SatNOGS DB marks at least one radio as working.
     UHF      = ALIVE and sends on 435-438 MHz, so your 437 MHz Yagi can hear it. These are
                the ones whose data you can actually receive and use.
  FUTURE      = not launched yet.

Files written to status\ (open them with Excel or Notepad):
  alive-uhf.csv, alive-other.csv, dead.csv, re-entered.csv
  uhf-alive.tle  -> TLEs of every ALIVE + UHF satellite. In auto.json you can use
                    {"group": "uhf-alive", ...} so the auto station tracks only these.
"""
import argparse
import csv
import json
import os
import threading
import time
import urllib.request
from datetime import datetime, timedelta, timezone

import sat_track as st

HERE = os.path.dirname(os.path.abspath(__file__))
OUT_DIR = os.path.join(HERE, "status")
SATNOGS = "https://db.satnogs.org/api/"
UHF_LOW, UHF_HIGH = 435.0e6, 438.0e6     # what the Yagi can hear (Hz)
CACHE_H = 24                              # SatNOGS lists are big (~6 MB), refresh once a day


def satnogs_list(what):
    """'satellites' or 'transmitters' from SatNOGS DB, cached in tle-cache\\satnogs_<what>.json."""
    path = os.path.join(st.TLE_DIR, "satnogs_%s.json" % what)
    if not (os.path.exists(path) and time.time() - os.path.getmtime(path) < CACHE_H * 3600):
        try:
            req = urllib.request.Request(SATNOGS + what + "/?format=json", headers=st.UA)
            data = urllib.request.urlopen(req, timeout=180).read()
            json.loads(data)                       # check it is complete before saving
            os.makedirs(st.TLE_DIR, exist_ok=True)
            with open(path, "wb") as f:
                f.write(data)
        except (OSError, ValueError) as err:
            print("SatNOGS %s download failed (%s); using the cached copy if any." % (what, err))
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def load_all():
    """Download both lists at the same time (each takes ~45 s the first time each day)."""
    res = {}
    print("Reading SatNOGS DB (first time each day takes about 1 minute)...")
    th = [threading.Thread(target=lambda w=w: res.__setitem__(w, satnogs_list(w)))
          for w in ("satellites", "transmitters")]
    for t in th:
        t.start()
    for t in th:
        t.join()
    return res["satellites"], res["transmitters"]


def classify(sats, txs):
    """norad -> dict(name, group, downlinks, uhf, decoder, decayed)."""
    radios = {}
    for t in txs:
        if t.get("alive") and t.get("status") == "active" and t.get("downlink_low") and t.get("norad_cat_id"):
            radios.setdefault(t["norad_cat_id"], []).append(t)
    out = {}
    for s in sats:
        n = s.get("norad_cat_id")
        if not n:
            continue
        dl = radios.get(n, [])
        uhf = [t for t in dl if UHF_LOW <= t["downlink_low"] <= UHF_HIGH]
        status = s.get("status")
        if status in ("re-entered", "launch failed"):
            group = "RE-ENTERED"
        elif status == "future":
            group = "FUTURE"
        elif not dl:
            group = "DEAD"
        else:
            group = "ALIVE"
        out[n] = {"norad": n, "name": s.get("name") or "", "other_names": s.get("names") or "",
                  "group": group, "uhf": bool(uhf) and group == "ALIVE",
                  "decoder": bool(s.get("telemetries")),     # SatNOGS can decode its telemetry
                  "decayed": (s.get("decayed") or "")[:10],
                  "uhf_freqs": sorted(set("%.3f %s" % (t["downlink_low"] / 1e6, t.get("mode") or "")
                                          for t in uhf)),
                  "all_freqs": sorted(set("%.3f" % (t["downlink_low"] / 1e6) for t in dl))}
    return out


def tracked_now():
    """Satellites the auto station uses now (auto.json), as (label, NORAD or None)."""
    try:
        with open(os.path.join(HERE, "auto.json"), encoding="utf-8") as f:
            cfg = json.load(f)
    except (OSError, ValueError):
        return [], []
    sats = [s for s in cfg.get("satellites", []) if s.get("enabled", True)]
    groups = [g["group"] for g in cfg.get("groups", []) if g.get("enabled")]
    return sats, groups


def next_pass(geo, sat, hours):
    """(number of passes, first AOS, best max el) in the next `hours` (fast: no wrap check)."""
    t0 = datetime.now(timezone.utc)
    times, events = sat.find_events(geo.obs, st.ts.from_datetime(t0),
                                    st.ts.from_datetime(t0 + timedelta(hours=hours)),
                                    altitude_degrees=float(geo.st.get("min_el", 5.0)))
    aos = [t.utc_datetime() for t, e in zip(times, events) if e == 0]
    best = max([geo.azel(sat, t.utc_datetime())[1] for t, e in zip(times, events) if e == 1] or [0])
    return len(aos), (aos[0] if aos else None), best


def write_csv(name, rows, extra=()):
    os.makedirs(OUT_DIR, exist_ok=True)
    cols = ["norad", "name", "other_names", "group", "uhf_freqs", "all_freqs", "decoder", "decayed"] + list(extra)
    with open(os.path.join(OUT_DIR, name), "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            r = dict(r, uhf_freqs="; ".join(r["uhf_freqs"]), all_freqs="; ".join(r["all_freqs"]))
            w.writerow(r)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--no-passes", action="store_true", help="skip the pass calculation (faster)")
    ap.add_argument("--hours", type=float, default=24, help="look this far ahead for passes")
    a = ap.parse_args()

    sats, txs = load_all()
    if not sats:
        print("No SatNOGS data (offline and no cached copy). Try again with internet.")
        return
    info = classify(sats, txs)
    by = {}
    for r in info.values():
        by.setdefault(r["group"], []).append(r)
    alive = by.get("ALIVE", [])
    uhf = sorted([r for r in alive if r["uhf"]], key=lambda r: r["name"])

    print("\n=== All satellites known to SatNOGS DB (%d) ===" % len(info))
    print("  ALIVE (in orbit, radio works) ...... %5d" % len(alive))
    print("     of these on 435-438 MHz (UHF) ... %5d   <- your Yagi can hear these" % len(uhf))
    print("  DEAD (in orbit, silent) ............ %5d" % len(by.get("DEAD", [])))
    print("  RE-ENTERED (burned up / failed) .... %5d" % len(by.get("RE-ENTERED", [])))
    print("  FUTURE (not launched yet) .......... %5d" % len(by.get("FUTURE", [])))

    # what the auto station tracks right now
    cfg_sats, groups = tracked_now()
    print("\n=== What your auto station tracks now (auto.json) ===")
    for sc in cfg_sats:
        try:
            sat = st.fetch_tle(str(sc["name"]))
            r = info.get(sat.model.satnum)
        except SystemExit:
            sat, r = None, None
        if r is None:
            state = "not in SatNOGS DB"
        else:
            state = r["group"] + (" + UHF (data usable)" if r["uhf"] else
                                  (" (radio not on UHF)" if r["group"] == "ALIVE" else ""))
        print("  %-10s NORAD %-6s  %s" % (sc["name"], sat.model.satnum if sat else "?", state))
    print("  Groups on: %s" % (", ".join(groups) or "none (only the list above)"))

    # UHF list: the satellites whose data you can actually receive
    st.TLE_MAX_AGE_H = 24
    tles = {int(t[1][2:7]) if t[1][2:7].strip().isdigit() else None: t for t in st.satnogs_all()}
    geo = st.Geo(st.load_station())
    rows = []
    for r in uhf:
        t = tles.get(r["norad"])
        r["has_tle"] = "yes" if t else "no"
        r["passes"], r["next_aos"], r["best_el"] = "", "", ""
        if t and not a.no_passes:
            n, aos, best = next_pass(geo, st.to_sat(t), a.hours)
            r["passes"], r["best_el"] = n, round(best)
            r["next_aos"] = st.fmt_local(aos) if aos else ""
        rows.append(r)
    os.makedirs(OUT_DIR, exist_ok=True)
    with open(os.path.join(OUT_DIR, "uhf-alive.tle"), "w", encoding="utf-8") as f:
        for r in rows:
            t = tles.get(r["norad"])
            if t:
                f.write("%s\n%s\n%s\n" % t)
    write_csv("alive-uhf.csv", rows, ["has_tle", "passes", "next_aos", "best_el"])
    write_csv("alive-other.csv", sorted([r for r in alive if not r["uhf"]], key=lambda r: r["name"]))
    write_csv("dead.csv", sorted(by.get("DEAD", []), key=lambda r: r["name"]))
    write_csv("re-entered.csv", sorted(by.get("RE-ENTERED", []), key=lambda r: r["decayed"], reverse=True))

    if a.no_passes:
        print("\n=== ALIVE + UHF satellites: %d (passes skipped) ===" % len(rows))
    else:
        over = [r for r in rows if r["passes"]]
        over.sort(key=lambda r: -r["best_el"])
        print("\n=== ALIVE + UHF satellites passing over you in the next %d h: %d of %d ==="
              % (a.hours, len(over), len(rows)))
        print("  NORAD  Name                      Passes  Best el  Next pass       UHF downlink")
        for r in over[:40]:
            print("  %5s  %-24s  %4s    %4s     %-14s  %s" % (
                r["norad"], r["name"][:24], r["passes"], r["best_el"], r["next_aos"],
                ", ".join(r["uhf_freqs"][:2])))
        if len(over) > 40:
            print("  ... %d more in status\\alive-uhf.csv" % (len(over) - 40))
    print("\nFull lists saved in %s" % OUT_DIR)
    print("  alive-uhf.csv  alive-other.csv  dead.csv  re-entered.csv  uhf-alive.tle")
    print("Note: 'ALIVE' means SatNOGS DB marks at least one of its radios as working (volunteer data).")
    print("      A satellite can die any day; check the TLE age and SatNOGS if you hear nothing.")


if __name__ == "__main__":
    main()
