"""Offline tests: no pedal needed. Run with `python -m unittest discover tests`."""
import glob, io, json, os, sys, unittest
from contextlib import redirect_stdout

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "scripts"))
import mg400  # noqa: E402

FIXTURE = [list(bytes.fromhex(h)) for h in json.load(open(os.path.join(HERE, "fixture_preset.json")))["chunks"]]


class Names(unittest.TestCase):
    def test_round_trip(self):
        for name in ["A", "JM BELIEF", "Suiren  Clean", "x" * 16, "Jon's Sex Drive"]:
            chunk = list(FIXTURE[0])
            chunk[mg400.NAME_AT:mg400.NAME_AT + 24] = mg400.encode_name(name)
            self.assertEqual(mg400.decode_name(chunk), name)

    def test_too_long(self):
        with self.assertRaises(SystemExit):
            mg400.encode_name("x" * 17)


class Units(unittest.TestCase):
    def test_every_scaled_value_round_trips(self):
        """unit_value (used by export) must map back to the same CC value through to_cc_value (used by apply)."""
        for scale in ("db15", "db12", "lowcut", "highcut"):
            p = {"name": scale, "scale": scale, "min": 0, "max": 100}
            for v in range(101):
                self.assertEqual(mg400.to_cc_value(p, mg400.unit_value(p, v)), v, f"{scale} {v}")

    def test_choices(self):
        p = mg400.find_param("DLY", mg400.find_model("DLY", "DIGI DELAY")[1], "SUBDIV")
        self.assertEqual(mg400.to_cc_value(p, "1/8D"), 5)
        self.assertEqual(mg400.unit_value(p, 6), "1/4")

    def test_known_points(self):
        ir = mg400.BLOCKS["IR"]["params"]
        lc, hc, lvl = (next(p for p in ir if p["name"] == n) for n in ("LOW_CUT", "HIGH_CUT", "LEVEL"))
        self.assertEqual(mg400.to_cc_value(lc, "20hz"), 0)
        self.assertEqual(mg400.to_cc_value(hc, "20khz"), 100)
        self.assertEqual(mg400.to_cc_value(lvl, "0db"), 50)


class AltSlots(unittest.TestCase):
    def test_model_byte_round_trip(self):
        """alt_number (apply) and decode_slot_model (show/export) are inverses for every slot and type."""
        for slot in ("CMP", "EFX", "MOD", "RVB"):
            kind = mg400.ALT_TYPE[slot]
            for num, info in mg400.MAP["models"][kind].items():
                if info["name"] in mg400.ALT_SKIP.get(slot, set()):
                    continue
                byte = mg400.alt_number(slot, kind, int(num), info) + mg400.ALT_FLAG
                k, n, i, on = mg400.decode_slot_model(slot, byte + mg400.OFF)
                self.assertEqual((k, n, on), (kind, int(num), False), f"{slot} {info['name']}")

    def test_horseman_in_cmp_is_16(self):
        num, info = mg400.find_model("EFX", "HORSEMAN OD")
        self.assertEqual(mg400.alt_number("CMP", "EFX", num, info), 16)

    def test_no_touch_wah_in_cmp(self):
        num, info = mg400.find_model("EFX", "TOUCH WAH")
        with self.assertRaises(SystemExit):
            mg400.alt_number("CMP", "EFX", num, info)

    def test_amp_nam_is_not_alt(self):
        k, n, info, on = mg400.decode_slot_model("AMP", 37)
        self.assertEqual((k, n, info["name"], on), ("AMP", 37, "NAM 5", True))


class Decode(unittest.TestCase):
    def test_fixture_scenes(self):
        s1, order = mg400.decode_scene(FIXTURE[0])
        self.assertEqual(order, mg400.MAP["chain_order"])
        self.assertEqual(s1["CMP"], {"as": "EFX", "model": "HORSEMAN OD", "on": True,
                                     "params": {"GAIN": 25, "TREBLE": 55, "OUTPUT": 65}})
        self.assertEqual(s1["AMP"]["model"], "TWIN RVB")
        self.assertEqual(s1["IR"]["params"]["MIC"], "SM57")
        self.assertEqual(s1["IR"]["params"]["MIC_POS"], "MIDDLE")
        self.assertFalse(s1["EFX"]["on"])
        s2, _ = mg400.decode_scene(FIXTURE[1])
        self.assertTrue(s2["EFX"]["on"])
        self.assertEqual(s2["EFX"]["params"]["DRIVE"], 40)
        s3, _ = mg400.decode_scene(FIXTURE[2])
        self.assertEqual(s3["RVB"]["model"], "PLATE")
        self.assertFalse(s3["CMP"]["on"])

    def test_export_reapplies_to_the_same_scenes(self):
        """to_preset -> scene_blocks must give back what each chunk decodes to."""
        preset = mg400.to_preset(FIXTURE)
        scenes = mg400.scene_blocks(json.loads(json.dumps(preset)))
        for n in (1, 2, 3):
            want, _ = mg400.decode_scene(FIXTURE[n - 1])
            for slot, spec in want.items():
                got = scenes[n][slot]
                self.assertEqual(mg400.block_plan(slot, got), mg400.block_plan(slot, spec), f"SCN{n} {slot}")

    def test_plan_ccs_land_where_decode_reads(self):
        """cc_location (verify) points at the same value decode_scene reads."""
        s1, _ = mg400.decode_scene(FIXTURE[0])
        v = mg400.unpack(FIXTURE[0])
        for slot, spec in s1.items():
            for cc, val, label in mg400.block_plan(slot, spec):
                idx, mask = mg400.cc_location(cc)
                self.assertEqual(v[idx] & mask, val & mask, label)


class Presets(unittest.TestCase):
    def test_every_preset_dry_runs(self):
        for path in sorted(glob.glob(os.path.join(HERE, "..", "presets", "*.json"))):
            with self.subTest(preset=os.path.basename(path)), redirect_stdout(io.StringIO()):
                mg400.cmd_apply(path, dry=True)

    def test_presets_have_pl_and_neutral_names(self):
        for path in sorted(glob.glob(os.path.join(HERE, "..", "presets", "*.json"))):
            with open(path, encoding="utf-8-sig") as f:
                preset = json.load(f)
            with self.subTest(preset=os.path.basename(path)):
                self.assertIn("PL", {k.upper() for k in preset["blocks"]})
                self.assertLessEqual(len(preset["name"]), 16)
                self.assertTrue(all(0x20 <= ord(c) <= 0x7E for c in preset["name"]))


class Slots(unittest.TestCase):
    def test_parse_and_label(self):
        for n in range(128):
            self.assertEqual(mg400.parse_slot(mg400.slot_label(n)), n)
        self.assertEqual(mg400.expand_slots(["1A-1D", "5D"]), [0, 1, 2, 3, 19])
        self.assertEqual(len(mg400.expand_slots([])), 128)


if __name__ == "__main__":
    unittest.main()
