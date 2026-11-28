"""Offline tests for scripts/audio.py analysis (no pedal, no sound card)."""
import os, sys, unittest
import numpy as np
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts"))
import audio  # noqa: E402

SR = audio.SR
t = np.arange(10 * SR) / SR


class Loudness(unittest.TestCase):
    def test_bs1770_reference_sine(self):
        # a 997 Hz sine at -20 dBFS in one channel reads -23.0 LUFS
        self.assertAlmostEqual(audio.lufs((0.1 * np.sin(2 * np.pi * 997 * t))[:, None]), -23.0, delta=0.1)

    def test_silence_is_gated(self):
        self.assertEqual(audio.lufs(np.zeros((SR * 2, 1))), -120.0)


class Spectrum(unittest.TestCase):
    def test_tone_lands_in_its_band(self):
        b = audio.third_octaves((0.1 * np.sin(2 * np.pi * 1000 * t))[:, None])
        self.assertEqual(audio.BANDS[int(np.argmax(b))], 1000)

    def test_compare_finds_a_treble_boost(self):
        from scipy.signal import butter, lfilter
        rng = np.random.default_rng(1)
        a = rng.standard_normal((SR * 5, 1)) * 0.05
        bh, ah = butter(2, 4000 / (SR / 2), "high")
        b = a + lfilter(bh, ah, a, axis=0)  # +~6 dB above 4 kHz
        bands, d, _ = audio.compare(a, b)
        hi, lo = d[bands >= 8000].mean(), d[bands <= 500].mean()
        self.assertGreater(hi - lo, 4)


class Signals(unittest.TestCase):
    def test_deterministic_and_safe_levels(self):
        x1, x2 = audio.gen_signals(), audio.gen_signals()
        for k in x1:
            self.assertTrue(np.array_equal(x1[k], x2[k]), k)
            self.assertLess(np.max(np.abs(x1[k])), 0.6, k)  # never near full scale


if __name__ == "__main__":
    unittest.main()
