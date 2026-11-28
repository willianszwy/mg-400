#!/usr/bin/env python3
"""Measure the MG-400's audio over USB (it shows up as "NUX Audio").

Commands:
  devices                             list the NUX Audio devices and the channels used
  signals                             (re)generate the test signals in calibration/
  noise [SECS]                        record the pedal output with nothing played: noise floor of the edit buffer
  record OUT.wav [SECS]               record the pedal output (USB in 1-2) and the dry DI (USB in 3-4)
  reamp IN.wav OUT.wav                play IN.wav into the pedal and record its output (needs USB reamp mode)
  analyze FILE.wav                    level, loudness, crest factor, 1/3-octave spectrum
  compare A.wav B.wav                 per-band difference of B against A (what to change to make B sound like A)

Routing measured on fw V3.0.3: USB in 1-2 = processed output, USB in 3-4 = dry guitar (DI).
In the pedal's normal USB mode, USB playback goes to the headphone/line mix only; it is not processed.
"""
import argparse, os, sys, time
import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
CAL = os.path.join(HERE, "..", "calibration")
SR = 48000
BANDS = [25, 31.5, 40, 50, 63, 80, 100, 125, 160, 200, 250, 315, 400, 500, 630, 800, 1000, 1250, 1600,
         2000, 2500, 3150, 4000, 5000, 6300, 8000, 10000, 12500, 16000]


# --- devices ----------------------------------------------------------------
def nux(kind):
    import sounddevice as sd
    want = "max_input_channels" if kind == "in" else "max_output_channels"
    for api in ("WASAPI", "DirectSound", "MME"):
        for i, d in enumerate(sd.query_devices()):
            if "NUX" in d["name"] and d[want] > 0 and api in sd.query_hostapis(d["hostapi"])["name"]:
                return i, d
    sys.exit("NUX Audio device not found. Is the MG-400 connected by USB?")


def record(secs, play=None):
    """Record the 4 USB inputs for `secs` (or while `play` is playing). Returns (N, 4) float32."""
    import sounddevice as sd
    di, _ = nux("in")
    chunks = []
    with sd.InputStream(device=di, channels=4, samplerate=SR, dtype="float32",
                        callback=lambda d, f, t, s: chunks.append(d.copy())):
        time.sleep(0.3)
        if play is None:
            time.sleep(secs)
        else:
            do, _ = nux("out")
            sd.play(play, samplerate=SR, device=do, blocking=True)
        time.sleep(0.5)
    return np.concatenate(chunks)


# --- wav i/o (16/24/32-bit PCM and float, no extra deps) ----------------------
def read_wav(path):
    from scipy.io import wavfile
    sr, x = wavfile.read(path)
    if x.dtype.kind == "i":
        x = x.astype(np.float32) / float(np.iinfo(x.dtype).max)
    x = x.astype(np.float32)
    if x.ndim == 1:
        x = x[:, None]
    if sr != SR:
        from scipy.signal import resample_poly
        from math import gcd
        g = gcd(sr, SR)
        x = resample_poly(x, SR // g, sr // g, axis=0).astype(np.float32)
    return x


def write_wav(path, x):
    from scipy.io import wavfile
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    wavfile.write(path, SR, np.asarray(x, np.float32))


# --- analysis -----------------------------------------------------------------
def db(x):
    return 20 * np.log10(np.maximum(x, 1e-12))


def k_weight(x):
    """ITU-R BS.1770 K-weighting (48 kHz coefficients)."""
    from scipy.signal import lfilter
    b1, a1 = [1.53512485958697, -2.69169618940638, 1.19839281085285], [1, -1.69065929318241, 0.73248077421585]
    b2, a2 = [1.0, -2.0, 1.0], [1, -1.99004745483398, 0.99007225036621]
    return lfilter(b2, a2, lfilter(b1, a1, x, axis=0), axis=0)


def lufs(x):
    """Integrated loudness (BS.1770 with the -70 LUFS absolute and -10 LU relative gates)."""
    y = k_weight(x)
    blk, hop = int(0.4 * SR), int(0.1 * SR)
    if len(y) < blk:
        return -120.0
    ms = np.array([np.sum(np.mean(y[i:i + blk] ** 2, axis=0)) for i in range(0, len(y) - blk + 1, hop)])
    l = -0.691 + 10 * np.log10(np.maximum(ms, 1e-12))
    g = ms[l > -70]
    if not len(g):
        return -120.0
    rel = -0.691 + 10 * np.log10(np.mean(g)) - 10
    g = ms[(l > -70) & (l > rel)]
    return float(-0.691 + 10 * np.log10(np.mean(g)))


def third_octaves(x):
    """Level per 1/3-octave band (dB, power-averaged over the whole file, mono sum)."""
    from scipy.signal import welch
    m = x.mean(axis=1) if x.ndim > 1 else x
    f, p = welch(m, SR, nperseg=8192)
    out = []
    for fc in BANDS:
        lo, hi = fc / 2 ** (1 / 6), fc * 2 ** (1 / 6)
        sel = (f >= lo) & (f < hi)
        out.append(10 * np.log10(np.sum(p[sel]) + 1e-20) if sel.any() else -200.0)
    return np.array(out)


def summary(x):
    m = x.mean(axis=1) if x.ndim > 1 else x
    rms, peak = np.sqrt(np.mean(m ** 2)), np.max(np.abs(m))
    return {"rms_dbfs": float(db(rms)), "peak_dbfs": float(db(peak)), "crest_db": float(db(peak) - db(rms)),
            "lufs": lufs(x)}


def describe(x, title):
    s = summary(x)
    print(f"{title}: {s['lufs']:.1f} LUFS, RMS {s['rms_dbfs']:.1f} dBFS, peak {s['peak_dbfs']:.1f} dBFS, "
          f"crest {s['crest_db']:.1f} dB")
    bands = third_octaves(x)
    ref = bands.max()
    for fc, b in zip(BANDS, bands):
        bar = "#" * int(max(0, (b - ref + 48) / 1.5))
        print(f"  {fc:>7g} Hz {b - ref:6.1f} dB  {bar}")


def compare(a, b):
    """Per-band level of b minus a, both normalised to the same loudness. Positive = b has more."""
    ba, bb = third_octaves(a), third_octaves(b)
    off = lufs(b) - lufs(a)
    return np.array(BANDS), bb - ba - off, off


# --- test signals ---------------------------------------------------------------
def gen_signals():
    """Deterministic test signals (no third-party audio). Levels are set for a guitar-level input."""
    rng = np.random.default_rng(400)
    t = lambda s: np.arange(int(s * SR)) / SR
    out = {}
    # exponential sine sweep 20 Hz-20 kHz, 10 s, at -18 dBFS (frequency response of clean/linear presets)
    T, f1, f2 = 10.0, 20.0, 20000.0
    tt = t(T); L = T / np.log(f2 / f1)
    sweep = np.sin(2 * np.pi * f1 * L * (np.exp(tt / L) - 1))
    fade = np.minimum(1, np.minimum(tt / 0.05, (T - tt) / 0.05))
    out["sweep"] = 10 ** (-18 / 20) * sweep * fade
    # pink noise, 10 s, -24 dBFS RMS
    w = rng.standard_normal(int(10 * SR))
    f = np.fft.rfftfreq(len(w), 1 / SR); spec = np.fft.rfft(w); spec[1:] /= np.sqrt(f[1:]); spec[0] = 0
    pink = np.fft.irfft(spec, len(w)); pink *= 10 ** (-24 / 20) / np.sqrt(np.mean(pink ** 2))
    out["pink"] = pink
    # level steps: 1 kHz-ish plucked-string bursts at -36..-6 dBFS (how gain/compression respond to picking)
    steps = []
    for lvl in range(-36, 0, 6):
        n = t(1.0); env = np.exp(-n * 3)
        tone = sum(np.sin(2 * np.pi * 196 * k * n) / k for k in range(1, 9))  # G3 with harmonics
        tone /= np.max(np.abs(tone))
        steps += [10 ** (lvl / 20) * tone * env, np.zeros(int(0.25 * SR))]
    out["levels"] = np.concatenate(steps)
    # one short click every 2 s (delay time, repeats and reverb tail)
    clicks = np.zeros(int(8 * SR))
    for k in range(4):
        i = int((0.5 + 2 * k) * SR); clicks[i:i + 48] = 0.25 * np.hanning(48)
    out["clicks"] = clicks
    os.makedirs(CAL, exist_ok=True)
    for name, x in out.items():
        write_wav(os.path.join(CAL, f"{name}.wav"), x.astype(np.float32))
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("devices"); sub.add_parser("signals")
    p = sub.add_parser("noise"); p.add_argument("secs", nargs="?", type=float, default=3)
    p = sub.add_parser("record"); p.add_argument("out"); p.add_argument("secs", nargs="?", type=float, default=10)
    p = sub.add_parser("reamp"); p.add_argument("inp"); p.add_argument("out")
    p = sub.add_parser("analyze"); p.add_argument("file")
    p = sub.add_parser("compare"); p.add_argument("a"); p.add_argument("b")
    a = ap.parse_args()

    if a.cmd == "devices":
        for k in ("in", "out"):
            i, d = nux(k)
            print(f"{k}: #{i} {d['name']} ({d['max_input_channels' if k == 'in' else 'max_output_channels']} ch)")
        print("USB in 1-2 = processed output, USB in 3-4 = dry DI")
    elif a.cmd == "signals":
        for name in gen_signals():
            print(os.path.normpath(os.path.join(CAL, f"{name}.wav")))
    elif a.cmd == "noise":
        x = record(a.secs)[:, :2]
        s = summary(x)
        print(f"Noise floor: RMS {s['rms_dbfs']:.1f} dBFS, peak {s['peak_dbfs']:.1f} dBFS")
    elif a.cmd == "record":
        x = record(a.secs)
        base = os.path.splitext(a.out)[0]
        write_wav(a.out, x[:, :2]); write_wav(base + "_di.wav", x[:, 2:3])
        print(f"Wrote {a.out} (processed) and {base}_di.wav (dry DI). DI peak {db(np.max(np.abs(x[:, 2]))):.1f} dBFS")
    elif a.cmd == "reamp":
        src = read_wav(a.inp)
        play = np.repeat(src[:, :1], 2, axis=1) if src.shape[1] == 1 else src[:, :2]
        x = record(0, play=play)[:, :2]
        if np.max(np.abs(x)) < 10 ** (-80 / 20):
            sys.exit("Nothing came back from the pedal. Turn on its USB reamp mode (pedal settings) and retry.")
        write_wav(a.out, x)
        print(f"Wrote {a.out}")
        describe(x, os.path.basename(a.out))
    elif a.cmd == "analyze":
        describe(read_wav(a.file), os.path.basename(a.file))
    elif a.cmd == "compare":
        fa, fb = read_wav(a.a), read_wav(a.b)
        bands, d, off = compare(fa, fb)
        print(f"B is {off:+.1f} LU louder than A. Spectrum of B minus A after level matching:")
        for fc, x in zip(bands, d):
            bar = ("+" if x > 0 else "-") * int(min(30, abs(x)))
            print(f"  {fc:>7g} Hz {x:+6.1f} dB  {bar}")


if __name__ == "__main__":
    main()
