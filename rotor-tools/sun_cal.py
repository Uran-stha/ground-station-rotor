"""North (azimuth) calibration with the sun.

1. The script points the antenna at the sun using the current AZ_OFFSET.
2. You fine-tune with the Peltrack dashboard arrows (Step: Small) until a straight
   stick / pipe fixed along the antenna's pointing direction casts the SMALLEST shadow
   (shadow becomes a dot). Do NOT look at the sun.
3. Press Enter: the script reads the antenna position and the sun position at that
   moment. Do it 3 times (sun moves ~0.25 deg/min). It averages and suggests
   AZ_OFFSET_DEG, and can write it to Peltrack config.json (backup kept).
"""
import json
import os
import shutil
import time
from datetime import datetime, timezone

from skyfield.api import load

import sat_track as st

CFG = st.PELTRACK_CONFIG


def sun_azel(geo, when):
    eph = load(os.path.join(st.HERE, "de421.bsp")) if os.path.exists(os.path.join(st.HERE, "de421.bsp")) \
        else load("de421.bsp")
    sun = eph["sun"]
    earth = eph["earth"]
    t = st.ts.from_datetime(when)
    alt, az, _ = (earth + geo.obs).at(t).observe(sun).apparent().altaz()
    return az.degrees % 360.0, alt.degrees


def main():
    os.chdir(st.HERE)            # de421.bsp (sun/moon ephemeris, ~17 MB) is downloaded here once
    geo = st.Geo(st.load_station())
    off = geo.off
    rotor = st.Rotor("localhost", None, dry=False)
    az, el = sun_azel(geo, datetime.now(timezone.utc))
    print("\nSun now: az %.1f  el %.1f   (current AZ_OFFSET %.1f)" % (az, el, off))
    if el < 5:
        print("The sun is too low (el < 5). Do this during the day.")
        return
    if el > 85:
        print("The sun is almost overhead; azimuth is hard to measure. Do it in the morning or late afternoon.")
        return
    input("\nPress Enter and the antenna turns to the sun by itself...")
    if not rotor.goto(az, el):
        return
    print("Antenna moving... (15-40 s)")
    time.sleep(5)

    samples = []
    print("\nNow fine-tune with the dashboard arrows (Step: Small) until the stick's shadow is smallest (a dot).")
    print("When it is, press Enter here. We do this 3 times (q = finish).")
    while len(samples) < 3:
        if input("\n[%d/3] Aligned? Enter (q = quit): " % (len(samples) + 1)).strip().lower() == "q":
            break
        now = datetime.now(timezone.utc)
        ant_az, ant_el = rotor.get()            # true az with the CURRENT offset
        s_az, s_el = sun_azel(geo, now)
        rotor_az = (ant_az - off) % 360.0
        new_off = (s_az - rotor_az) % 360.0
        d_az = (s_az - ant_az + 180) % 360 - 180
        samples.append((new_off, d_az, s_el - ant_el))
        print("  sun az %.2f el %.2f | antenna az %.2f el %.2f | az error %+.2f  el error %+.2f"
              % (s_az, s_el, ant_az, ant_el, d_az, s_el - ant_el))
        if len(samples) < 3:
            print("  The sun moves a little: make the shadow a dot again, then Enter.")
    if not samples:
        return
    mean_d = sum(s[1] for s in samples) / len(samples)
    mean_el = sum(s[2] for s in samples) / len(samples)
    spread = max(s[1] for s in samples) - min(s[1] for s in samples)
    new = round((off + mean_d) % 360.0, 1)
    print("\n================ RESULT ================")
    print("Az error (average): %+.2f deg   (spread of the 3 samples %.2f deg)" % (mean_d, spread))
    print("El error (average): %+.2f deg   (tilt/level check; if > 2 deg, check the plate is level)" % mean_el)
    print("AZ_OFFSET_DEG: %.1f -> %.1f" % (off, new))
    if abs(mean_d) < 0.5:
        print("Already correct, no change needed.")
        return
    if input("\nWrite %.1f to config.json? (y/n): " % new).strip().lower() != "y":
        print("Not written.")
        return
    bak = CFG + ".pre-suncal-" + datetime.now().strftime("%Y%m%d%H%M")
    shutil.copy2(CFG, bak)
    with open(CFG, encoding="utf-8") as f:
        cfg = json.load(f)
    cfg["AZ_OFFSET_DEG"] = new
    with open(CFG, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)
    print("Written (backup: %s)." % bak)
    print("NOW: close Peltrack and start it again so the new offset is used.")


if __name__ == "__main__":
    main()
