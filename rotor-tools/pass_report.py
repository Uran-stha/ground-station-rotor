r"""Pass report as a PDF. The rotor and Peltrack can be OFF: only TLEs and maths are used.

  python pass_report.py                         -> all working UHF satellites (uhf-alive), next 24 h
  python pass_report.py --sats "SO-50,ISS,43017" -> only these satellites
  python pass_report.py --auto                  -> the satellites in auto.json
  python pass_report.py --until 19:00           -> from now until 7 PM today (local time)
  python pass_report.py --hours 48 --min-el 15  -> 2 days, only passes higher than 15 deg
  python pass_report.py --sats ISS --start 2026-12-25 --days 3   -> 3 days from 25 Dec (00:00 local)
Next to the PDF a .tle (text) file with the TLEs is saved too.

The PDF is saved in reports\ and opened. It has:
  1. Trackable plan: passes that do not overlap, so ONE rotor can track all of them
  2. All passes (start / highest point / end, direction, elevation)
  3. Satellites: NORAD number, downlink frequency, TLE age
  4. The TLEs themselves (so you have them on paper / offline)
How the PDF is made: an HTML page is printed to PDF by Microsoft Edge (or Chrome), no install.
"""
import argparse
import csv
import html
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone

import sat_track as st

HERE = os.path.dirname(os.path.abspath(__file__))
OUT_DIR = os.path.join(HERE, "reports")
BROWSERS = [r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Google\Chrome\Application\chrome.exe"]
GAP_S = 120          # time the rotor needs between two passes (pre-position + park)


# ---------------------------------------------------------------- which satellites
def satnogs_info():
    """NORAD -> (nice name, UHF downlinks) from status\\alive-uhf.csv (made by sat_status.py)."""
    info = {}
    path = os.path.join(HERE, "status", "alive-uhf.csv")
    if os.path.exists(path):
        with open(path, encoding="utf-8-sig") as f:
            for r in csv.DictReader(f):
                info[int(r["norad"])] = (r["name"], r["uhf_freqs"])
    return info


def pick_sats(a):
    """List of (EarthSatellite, frequency text, TLE source) for the report."""
    out = []
    if a.sats:
        for name in [s.strip() for s in a.sats.split(",") if s.strip()]:
            try:
                out.append((st.fetch_tle(name), "", "single"))
            except SystemExit as err:
                print(err)
    elif a.auto:
        with open(os.path.join(HERE, "auto.json"), encoding="utf-8") as f:
            cfg = json.load(f)
        for sc in cfg.get("satellites", []):
            if sc.get("enabled", True):
                f0 = sc.get("downlink_hz")
                out.append((st.fetch_tle(str(sc["name"])), "%.3f %s" % (f0 / 1e6, sc.get("mode", "")) if f0 else "",
                            "auto.json"))
        for g in cfg.get("groups", []):
            if g.get("enabled"):
                out += [(s, "", g["group"]) for s in st.load_group(g["group"])]
    else:
        out = [(s, "", a.group) for s in st.load_group(a.group)]
        if not out and a.group == "uhf-alive":
            print("No status\\uhf-alive.tle yet: running sat_status.py first (about 1 minute)...")
            subprocess.run([sys.executable, os.path.join(HERE, "sat_status.py"), "--no-passes"], cwd=HERE)
            out = [(s, "", a.group) for s in st.load_group(a.group)]
    seen, uniq = set(), []
    for s, fq, src in out:                       # each NORAD number once
        if s.model.satnum not in seen:
            seen.add(s.model.satnum)
            uniq.append((s, fq, src))
    return uniq


# ---------------------------------------------------------------- report
def start_time(a):
    """--start YYYY-MM-DD (00:00 local that day) or now."""
    if a.start:
        d = datetime.strptime(a.start, "%Y-%m-%d").replace(tzinfo=st.LOCAL_TZ)
        return d.astimezone(timezone.utc)
    return datetime.now(timezone.utc)


def end_time(a, now):
    if a.days:
        return now + timedelta(days=a.days)
    if a.until:
        hh, mm = [int(x) for x in a.until.split(":")]
        local = datetime.now().astimezone().replace(hour=hh, minute=mm, second=0, microsecond=0)
        if local <= datetime.now().astimezone():
            local += timedelta(days=1)
        return local.astimezone(timezone.utc)
    return now + timedelta(hours=a.hours)


def hm(d):
    return d.astimezone(st.LOCAL_TZ).strftime("%H:%M")


def day_hm(d):
    return d.astimezone(st.LOCAL_TZ).strftime("%m-%d %H:%M")


def compass(az):
    return ["N", "NE", "E", "SE", "S", "SW", "W", "NW"][int((az + 22.5) % 360 // 45)]


def build(a):
    now = start_time(a)
    end = end_time(a, now)
    hours = (end - now).total_seconds() / 3600
    geo = st.Geo(st.load_station())
    min_el = a.min_el if a.min_el is not None else geo.st["min_el"]
    nice = satnogs_info()
    sats = pick_sats(a)
    print("Computing passes for %d satellites until %s ..." % (len(sats), day_hm(end)))
    rows, passes = [], []
    for sat, fq, src in sats:
        n = sat.model.satnum
        name = nice.get(n, (sat.name.strip(),))[0]
        fq = fq or nice.get(n, ("", ""))[1]
        age = (datetime.now(timezone.utc) - sat.epoch.utc_datetime()).total_seconds() / 86400
        ps = [p for p in geo.passes(sat, hours, min_el, start=now) if p["aos"] < end]
        for p in ps:
            p.update(sat=sat, name=name, norad=n, freq=fq)
            passes.append(p)
        rows.append({"name": name, "norad": n, "freq": fq, "age": age, "n": len(ps), "src": src})
    passes.sort(key=lambda p: p["aos"])

    # one rotor: highest passes first, no overlap (same rule as the auto station)
    plan, gap = [], timedelta(seconds=GAP_S)
    for p in sorted(passes, key=lambda p: -p["max_el"]):
        if all(p["aos"] - gap > q["los"] or p["los"] + gap < q["aos"] for q in plan):
            plan.append(p)
    plan.sort(key=lambda p: p["aos"])
    for p in plan:                       # cable-wrap plan only for the chosen ones (slower)
        p["wrap_plan"] = st.plan_wrap(geo, p["sat"], p)["mode"] if p["wrap"] else "-"
    return dict(now=now, end=end, geo=geo, min_el=min_el, sats=sats, rows=rows, passes=passes,
                plan=plan, src=a.group if not (a.sats or a.auto) else ("auto.json" if a.auto else a.sats))


CSS = """body{font-family:Segoe UI,Arial,sans-serif;font-size:10.5px;color:#111;margin:0}
h1{font-size:18px;margin:0 0 4px}h2{font-size:13px;margin:16px 0 6px;border-bottom:1.5px solid #333;padding-bottom:2px}
.sub{color:#555;margin-bottom:8px}table{border-collapse:collapse;width:100%}
th,td{border:1px solid #bbb;padding:2px 4px;text-align:left;vertical-align:top}th{background:#e8edf3}
tr:nth-child(even) td{background:#f7f9fb}td.n{text-align:right}.hi{font-weight:600}
.box{border:1px solid #999;padding:6px 8px;background:#f3f6f9;margin:6px 0}
pre{font-family:Consolas,monospace;font-size:8.5px;margin:0;white-space:pre}
@page{size:A4;margin:12mm}"""


def to_html(r):
    e = html.escape
    g = r["geo"].st
    out = ["<!DOCTYPE html><html><head><meta charset='utf-8'><style>%s</style></head><body>" % CSS]
    out.append("<h1>Satellite pass report - %s</h1>" % e(g["name"]))
    out.append("<div class='sub'>Station %.4f N, %.4f E, %d m &nbsp;|&nbsp; %s to %s (Nepal time) &nbsp;|&nbsp; "
               "passes above %.0f&deg; &nbsp;|&nbsp; satellites: %s (%d) &nbsp;|&nbsp; made %s</div>" % (
                   g["lat"], g["lon"], g["alt_m"], day_hm(r["now"]), day_hm(r["end"]), r["min_el"],
                   e(str(r["src"])), len(r["sats"]), day_hm(datetime.now(timezone.utc))))
    sats_over = len(set(p["norad"] for p in r["passes"]))
    out.append("<div class='box'><b>Summary:</b> %d passes of %d satellites in this time. "
               "With one rotor (passes must not overlap, %d s between passes) <b>%d passes can be tracked</b>. "
               "Computed from TLEs only: the rotor and Peltrack were not used. "
               "Times are good for a few days after the TLE date; for a date far ahead, make the report again "
               "a day before (the TLE is refreshed by itself).</div>"
               % (len(r["passes"]), sats_over, GAP_S, len(r["plan"])))

    out.append("<h2>1. Trackable plan (one rotor)</h2><table><tr><th>#</th><th>Start</th><th>Top</th><th>End</th>"
               "<th>Min</th><th>Max el</th><th>Start az</th><th>End az</th><th>Satellite</th><th>NORAD</th>"
               "<th>Downlink MHz</th><th>Cable wrap</th></tr>")
    for i, p in enumerate(r["plan"], 1):
        out.append("<tr><td class=n>%d</td><td class=hi>%s</td><td>%s</td><td>%s</td><td class=n>%.0f</td>"
                   "<td class=n>%.0f&deg;</td><td>%.0f&deg; %s</td><td>%.0f&deg; %s</td><td class=hi>%s</td>"
                   "<td>%d</td><td>%s</td><td>%s</td></tr>" % (
                       i, day_hm(p["aos"]), hm(p["tca"]), hm(p["los"]), (p["los"] - p["aos"]).total_seconds() / 60,
                       p["max_el"], p["aos_az"], compass(p["aos_az"]), p["los_az"], compass(p["los_az"]),
                       e(p["name"]), p["norad"], e(p["freq"].replace(";", ",")), p["wrap_plan"]))
    out.append("</table><div class='sub'>Az = true compass direction (0 = North, 90 = East). Cable wrap: - = none, "
               "skip_before / skip_after = a short low part is skipped, swing = the rotor turns round once mid-pass.</div>")

    out.append("<h2>2. All passes</h2><table><tr><th>Start</th><th>Top</th><th>End</th><th>Min</th><th>Max el</th>"
               "<th>Start az</th><th>End az</th><th>Satellite</th><th>NORAD</th><th>In plan</th></tr>")
    inplan = set(id(p) for p in r["plan"])
    for p in r["passes"]:
        out.append("<tr><td>%s</td><td>%s</td><td>%s</td><td class=n>%.0f</td><td class=n>%.0f&deg;</td>"
                   "<td>%.0f&deg; %s</td><td>%.0f&deg; %s</td><td>%s</td><td>%d</td><td>%s</td></tr>" % (
                       day_hm(p["aos"]), hm(p["tca"]), hm(p["los"]), (p["los"] - p["aos"]).total_seconds() / 60,
                       p["max_el"], p["aos_az"], compass(p["aos_az"]), p["los_az"], compass(p["los_az"]),
                       e(p["name"]), p["norad"], "yes" if id(p) in inplan else ""))
    out.append("</table>")

    out.append("<h2>3. Satellites</h2><table><tr><th>Satellite</th><th>NORAD</th><th>Downlink MHz (435-438)</th>"
               "<th>TLE age</th><th>Passes</th></tr>")
    for x in sorted(r["rows"], key=lambda x: (-x["n"], x["name"])):
        out.append("<tr><td>%s</td><td>%d</td><td>%s</td><td class=n>%s</td><td class=n>%d</td></tr>" % (
            e(x["name"]), x["norad"], e(x["freq"].replace(";", ",")),
            ("%.1f days" % x["age"]) + (" OLD" if x["age"] > 7 else ""), x["n"]))
    out.append("</table><div class='sub'>A TLE older than ~7 days gives wrong times / directions: refresh it "
               "(it happens by itself with internet) or paste a new one into my-tles.txt.</div>")

    out.append("<h2>4. TLEs used (keep for offline use)</h2><pre>")
    for sat, _, _ in r["sats"]:
        if any(p["norad"] == sat.model.satnum for p in r["passes"]):
            out.append(e(sat.name.strip()) + "\n" + e(st_lines(sat)) + "\n")
    out.append("</pre></body></html>")
    return "".join(out)


def st_lines(sat):
    """The two TLE lines of an EarthSatellite, found again in the cache text it came from."""
    return "\n".join(getattr(sat, "_tle_lines", ("(TLE lines not kept)",)))


def make_pdf(html_path, pdf_path):
    br = next((b for b in BROWSERS if os.path.exists(b)), None)
    if not br:
        print("Edge/Chrome not found: open the HTML file and use Print -> Save as PDF:\n  " + html_path)
        return False
    subprocess.run([br, "--headless=new", "--disable-gpu", "--no-pdf-header-footer",
                    "--print-to-pdf=" + pdf_path, "file:///" + html_path.replace("\\", "/")],
                   capture_output=True, timeout=120)
    return os.path.exists(pdf_path)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--group", default="uhf-alive", help="uhf-alive (default), my-tles, or a Celestrak group")
    ap.add_argument("--sats", help='comma list, e.g. "SO-50,ISS,43017"')
    ap.add_argument("--auto", action="store_true", help="satellites from auto.json")
    ap.add_argument("--hours", type=float, default=24)
    ap.add_argument("--until", help="end time today, local, e.g. 19:00")
    ap.add_argument("--start", help="first day, local, YYYY-MM-DD (default: now)")
    ap.add_argument("--days", type=float, help="number of days (instead of --hours)")
    ap.add_argument("--min-el", type=float, default=None, help="default: min_el in station.json")
    ap.add_argument("--no-open", action="store_true", help="do not open the PDF")
    a = ap.parse_args()

    # keep the two TLE lines on every satellite (for page 4)
    orig = st.to_sat
    def to_sat_keep(t):
        s = orig(t)
        s._tle_lines = (t[1], t[2])
        return s
    st.to_sat = to_sat_keep

    r = build(a)
    os.makedirs(OUT_DIR, exist_ok=True)
    label = "".join(c if c.isalnum() or c in "-" else "_" for c in (a.sats or a.group if not a.auto else "auto"))[:40]
    base = os.path.join(OUT_DIR, "passes_%s_%s" % (label, datetime.now().strftime("%Y%m%d_%H%M%S")))
    with open(base + ".html", "w", encoding="utf-8") as f:
        f.write(to_html(r))
    with open(base + ".tle", "w", encoding="utf-8") as f:     # the TLEs as plain text
        for sat, _, _ in r["sats"]:
            f.write("%s\n%s\n" % (sat.name.strip(), st_lines(sat)))
    print("TLE saved: %s.tle" % base)
    if make_pdf(base + ".html", base + ".pdf"):
        print("PDF saved: %s.pdf" % base)
        print("%d passes, %d trackable with one rotor." % (len(r["passes"]), len(r["plan"])))
        if not a.no_open:
            os.startfile(base + ".pdf")
    else:
        print("PDF failed; the HTML report is: %s.html" % base)


if __name__ == "__main__":
    main()
