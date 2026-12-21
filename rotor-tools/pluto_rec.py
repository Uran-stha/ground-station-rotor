"""Record a satellite pass with the Pluto+ SDR, Doppler-corrected in software.

  python pluto_rec.py --freq 436795000 --sat SO-50 --out recordings\\test --seconds 60
  python pluto_rec.py --freq 436795000 --sat SO-50 --out X --until 2026-12-16T18:13:55+00:00
  python pluto_rec.py --fake ...      (no Pluto: synthetic FM test signal)

Writes:
  <out>_iq.wav     48 kHz stereo I/Q (Doppler removed) - for decoders / later processing
  <out>_audio.wav  48 kHz FM-demodulated audio (for voice / APRS / SSTV decoders)

The Pluto LO stays fixed on the nominal downlink; the Doppler shift (+-10 kHz at
437 MHz) is removed digitally using the TLE, so no radio control is needed.
Needs: libiio (Windows installer from Analog Devices) + pip pyadi-iio scipy.
"""
import argparse
import math
import os
import signal
import sys
import time
import wave
from datetime import datetime, timedelta, timezone

import numpy as np
from scipy import signal as sps

import sat_track as st

FS = 960_000          # Pluto sample rate
DEC = 20              # -> 48 kHz
FS_OUT = FS // DEC
BLOCK = FS // 10      # 0.1 s
C_KMS = 299792.458


class FirDecimator:
    """Stateful low-pass FIR + decimation (no clicks between blocks)."""

    def __init__(self, cutoff_hz, fs, dec, taps=257):
        self.h = sps.firwin(taps, cutoff_hz, fs=fs).astype(np.float32)
        self.zi = np.zeros(taps - 1, dtype=np.complex64)
        self.dec, self.phase = dec, 0

    def __call__(self, x):
        y, self.zi = sps.lfilter(self.h, 1.0, x, zi=self.zi)
        out = y[self.phase::self.dec]
        self.phase = (self.phase - len(x)) % self.dec
        return out


class FmDemod:
    def __init__(self, fs, deviation=5000.0):
        self.prev = np.complex64(1)
        self.k = fs / (2 * math.pi * deviation)
        self.lp = sps.firwin(101, 4000, fs=fs)
        self.zi = np.zeros(100)
        # 1-pole de-emphasis (750 us is typical for NBFM voice audio shaping)
        a = math.exp(-1.0 / (fs * 750e-6))
        self.de_b, self.de_a, self.de_zi = [1 - a], [1, -a], np.zeros(1)

    def __call__(self, x):
        xx = np.concatenate(([self.prev], x))
        self.prev = x[-1] if len(x) else self.prev
        d = np.angle(xx[1:] * np.conj(xx[:-1])) * self.k
        d, self.zi = sps.lfilter(self.lp, 1.0, d, zi=self.zi)
        d, self.de_zi = sps.lfilter(self.de_b, self.de_a, d, zi=self.de_zi)
        return d


class Doppler:
    def __init__(self, sat_name, f0):
        self.f0 = f0
        self.geo, self.sat = None, None
        if sat_name:
            self.geo = st.Geo(st.load_station())
            self.sat = st.fetch_tle(sat_name)

    def offset(self, when):
        """Hz the signal appears above f0 at time `when`."""
        if not self.sat:
            return 0.0
        _, _, k1 = self.geo.azel(self.sat, when)
        _, _, k2 = self.geo.azel(self.sat, when + timedelta(seconds=1))
        return -self.f0 * (k2 - k1) / C_KMS


class PlutoSource:
    def __init__(self, uri, f0, gain):
        import adi   # pyadi-iio; needs libiio installed
        self.sdr = adi.Pluto(uri)
        self.sdr.sample_rate = FS
        self.sdr.rx_rf_bandwidth = 200_000
        self.sdr.rx_lo = int(f0)
        if gain is None:
            self.sdr.gain_control_mode_chan0 = "slow_attack"
        else:
            self.sdr.gain_control_mode_chan0 = "manual"
            self.sdr.rx_hardwaregain_chan0 = float(gain)
        self.sdr.rx_buffer_size = BLOCK

    def read(self):
        return (self.sdr.rx() / 2048.0).astype(np.complex64)


class FakeSource:
    """Synthetic NBFM 1 kHz tone at f0 + Doppler(t) + noise, real-time paced."""

    def __init__(self, doppler):
        self.dop, self.n, self.t0 = doppler, 0, time.time()
        self.start = datetime.now(timezone.utc)

    def read(self):
        t = (self.n + np.arange(BLOCK)) / FS
        now = self.start + timedelta(seconds=self.n / FS)
        f = self.dop.offset(now)
        phase = 2 * math.pi * f * t + (5000 / 1000) * np.sin(2 * math.pi * 1000 * t)
        x = 0.5 * np.exp(1j * phase) + 0.05 * (np.random.randn(BLOCK) + 1j * np.random.randn(BLOCK))
        self.n += BLOCK
        lag = self.t0 + self.n / FS - time.time()
        if lag > 0:
            time.sleep(lag)
        return x.astype(np.complex64)


def open_wav(path, ch):
    w = wave.open(path, "wb")
    w.setnchannels(ch)
    w.setsampwidth(2)
    w.setframerate(FS_OUT)
    return w


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--freq", type=float, required=True, help="downlink Hz")
    ap.add_argument("--sat", default="", help="satellite (Doppler correction); blank = none")
    ap.add_argument("--out", required=True, help="output path without extension")
    ap.add_argument("--seconds", type=float, default=None)
    ap.add_argument("--until", default=None, help="ISO UTC time to stop (LOS)")
    ap.add_argument("--uri", default="ip:192.168.2.1", help="Pluto: ip:192.168.2.1 or usb:")
    ap.add_argument("--gain", type=float, default=None, help="dB manual gain; blank = AGC")
    ap.add_argument("--fake", action="store_true")
    a = ap.parse_args()

    stop_at = None
    if a.seconds:
        stop_at = datetime.now(timezone.utc) + timedelta(seconds=a.seconds)
    if a.until:
        stop_at = datetime.fromisoformat(a.until)

    dop = Doppler(a.sat, a.freq)
    src = FakeSource(dop) if a.fake else PlutoSource(a.uri, a.freq, a.gain)
    dec = FirDecimator(20_000, FS, DEC)
    fm = FmDemod(FS_OUT)
    os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
    w_iq = open_wav(a.out + "_iq.wav", 2)
    w_au = open_wav(a.out + "_audio.wav", 1)

    running = {"on": True}

    def _stop(*_):
        running["on"] = False
    for s in ("SIGINT", "SIGTERM", "SIGBREAK"):
        if hasattr(signal, s):
            signal.signal(getattr(signal, s), _stop)

    print("Recording %.3f MHz %s -> %s_*.wav" % (a.freq / 1e6, a.sat, a.out))
    nco_phase, n_blocks = 0.0, 0
    t_block = datetime.now(timezone.utc)
    try:
        while running["on"]:
            if stop_at and datetime.now(timezone.utc) >= stop_at:
                break
            x = src.read()
            now = datetime.now(timezone.utc)
            f = dop.offset(now)
            ph = nco_phase - 2 * math.pi * f * np.arange(len(x)) / FS
            x = x * np.exp(1j * ph).astype(np.complex64)
            nco_phase = (ph[-1] - 2 * math.pi * f / FS) % (2 * math.pi)
            y = dec(x)
            iq = np.empty(2 * len(y), dtype=np.int16)
            iq[0::2] = np.clip(y.real * 16000, -32767, 32767)
            iq[1::2] = np.clip(y.imag * 16000, -32767, 32767)
            w_iq.writeframes(iq.tobytes())        # header is patched on every write
            au = np.clip(fm(y) * 12000, -32767, 32767).astype(np.int16)
            w_au.writeframes(au.tobytes())
            n_blocks += 1
            if n_blocks % 50 == 0:
                lvl = 20 * math.log10(float(np.sqrt(np.mean(np.abs(y) ** 2))) + 1e-9)
                print("  %s  doppler %+7.0f Hz  level %5.1f dBFS" % (now.strftime("%H:%M:%S"), f, lvl),
                      flush=True)
    finally:
        w_iq.close()
        w_au.close()
        print("Saved %s_iq.wav and %s_audio.wav" % (a.out, a.out))


if __name__ == "__main__":
    main()
