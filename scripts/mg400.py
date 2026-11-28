#!/usr/bin/env python3
"""Control a NUX MG-400 over USB MIDI.

Commands:
  ports                               list MIDI ports
  list [BLOCK [MODEL]]                show blocks, models of a block, or params of a model
  apply PRESET.json [--dry-run] [--scene N]  send a preset (all 3 scenes) to the edit buffer
  scene N                             switch to scene 1-3 (CC79); CC edits only change the active scene
  order [BLOCK ...]                   set the chain order (all 10 blocks; no args = default order)
  model BLOCK MODEL [--off]           select a model in a block (resets its params to defaults)
  onoff BLOCK on|off                  switch a block on or off (needs the current model, given with --model)
  set BLOCK PARAM VALUE [--model M]   set one param; VALUE is 0-100 or with a unit: 80hz, 7khz, -3db
  program SLOT                        switch to preset slot (e.g. 15B, or 0-based number 57)
  name                                print the name of the preset in the edit buffer
  save SLOT [--name NAME] [--same-scenes] --yes
                                      write the edit buffer to SLOT (OVERWRITES it), optionally renamed;
                                      --same-scenes copies SCN1 into SCN2/SCN3 for one-tone presets
  copy SRC DST --yes                  copy a stored preset to another slot (OVERWRITES DST), byte for byte
  slots [SLOT|RANGE ...]              list the names stored in slots (reads them, no slot switch)
  show [SLOT] [--scene N]             decode a stored slot (or the edit buffer) into models and params
  export [SLOT] [--out FILE]          write a slot (or the edit buffer) as a preset JSON that `apply` takes
  backup [SLOT|RANGE ...] [--out F]   dump stored slots to a JSON file (default: all, into backups/)
  restore FILE [SLOT ...] [--to SLOT] --yes
                                      write slots back from a backup file (OVERWRITES them)
  monitor [SECONDS]                   print what the pedal sends

save, copy and restore back up the slot they overwrite to backups/ first (undo with `restore`).

CC edits only change the edit buffer; use `save` (or save on the pedal) to keep them.
"""
import argparse, json, math, os, re, sys, time

HERE = os.path.dirname(os.path.abspath(__file__))
MAP = json.load(open(os.path.join(HERE, "..", "data", "mg400.json"), encoding="utf-8"))
# Local, per-pedal description of the loaded NAM captures (not committed): show it on the NAM slots.
_nam_path = os.path.join(HERE, "..", "nam_slots.json")
if os.path.exists(_nam_path):
    for _slot, _info in json.load(open(_nam_path, encoding="utf-8-sig")).items():
        if _slot.isdigit() and str(32 + int(_slot)) in MAP["models"]["AMP"]:
            _m = MAP["models"]["AMP"][str(32 + int(_slot))]
            _m["based_on"] = f"{_info.get('name')} - {_info.get('amp', '')}{' (full rig: keep IR off)' if _info.get('full_rig') else ''}"
BLOCKS = MAP["blocks"]
OFF = MAP["midi"]["bypass_offset"]
CH = MAP["midi"]["channel"]
SEND_ORDER = ["CMP", "EFX", "AMP", "IR", "EQ", "GATE", "MOD", "DLY", "RVB", "PL"]  # AMP before IR: amp change resets cab


def norm(s):
    return re.sub(r"[^A-Z0-9]", "", str(s).upper())


def find_model(block, model):
    models = MAP["models"].get(block, {})
    if str(model).isdigit() and str(model) in models:
        return int(model), models[str(model)]
    for num, m in models.items():
        if norm(m["name"]) == norm(model):
            return int(num), m
    hits = [(n, m) for n, m in models.items() if norm(model) in norm(m["name"])]
    if len(hits) == 1:
        return int(hits[0][0]), hits[0][1]
    names = ", ".join(f"{n}:{m['name']}" for n, m in models.items())
    sys.exit(f"Unknown {block} model '{model}'. Options: {names}")


def params_for(block, model_info):
    if "params" in BLOCKS[block]:
        return BLOCKS[block]["params"]
    return model_info["params"] if model_info else []


def find_param(block, model_info, pname):
    plist = params_for(block, model_info)
    for p in plist:
        if norm(p["name"]) == norm(pname):
            return p
    # EQ bands may be written as "1K", "1KHZ", "1000"
    if block == "EQ":
        want = norm(pname).replace("HZ", "")
        for p in plist:
            n = norm(p["name"]).replace("HZ", "")
            if n == want or (want.isdigit() and n.endswith("K") and want == str(int(float(n[:-1]) * 1000))):
                return p
    if not plist:
        sys.exit(f"Block {block} needs a model to resolve param names (pass --model).")
    sys.exit(f"Unknown param '{pname}' for {block}. Options: {', '.join(p['name'] for p in plist)}")


def to_cc_value(p, value):
    """Turn a user value (number, choice name, or value with unit) into the 0-127 MIDI value."""
    if "choices" in p and not re.match(r"^-?\d+(\.\d+)?$", str(value)):
        for i, c in enumerate(p["choices"]):
            if norm(c) == norm(value):
                return i
        sys.exit(f"{p['name']}: choose one of {p['choices']}")
    s = str(value).strip().lower().replace(",", ".")
    scale = p.get("scale")
    m = re.match(r"^([+-]?\d+(?:\.\d+)?)\s*(khz|hz|db)?$", s)
    if not m:
        sys.exit(f"Bad value '{value}' for {p['name']}")
    num, unit = float(m.group(1)), m.group(2)
    if unit in ("hz", "khz"):
        hz = num * (1000 if unit == "khz" else 1)
        if scale == "lowcut":
            v = 100 * math.log(max(hz, 20) / 20) / math.log(50)
        elif scale == "highcut":
            v = 100 * math.log(max(hz, 5000) / 5000) / math.log(4)
        else:
            sys.exit(f"{p['name']} does not take Hz")
    elif unit == "db":
        if scale == "db15":
            v = (num + 15) / 0.3
        elif scale == "db12":
            v = (num + 12) / 0.24
        else:
            sys.exit(f"{p['name']} does not take dB")
    else:
        v = num
    v = int(round(v))
    lo, hi = p.get("min", 0), p.get("max", 100)
    if not lo <= v <= hi:
        clamped = max(lo, min(hi, v))
        print(f"  ! {p['name']}={value} -> {v} out of range {lo}-{hi}, using {clamped}")
        v = clamped
    return v


def describe(p, v):
    scale = p.get("scale")
    if scale == "db15": return f"{-15 + 0.3 * v:+.1f} dB"
    if scale == "db12": return f"{-12 + 0.24 * v:+.1f} dB"
    if scale == "lowcut": return f"{20 * 50 ** (v / 100):.0f} Hz"
    if scale == "highcut": return f"{5000 * 4 ** (v / 100):.0f} Hz"
    if "choices" in p: return p["choices"][v]
    return str(v)


def open_port(kind):
    import mido
    names = mido.get_output_names() if kind == "out" else mido.get_input_names()
    match = [n for n in names if MAP["midi"]["port_match"] in n]
    if not match:
        sys.exit(f"MG-400 not found. MIDI {kind} ports: {names}. Is it connected by USB?")
    return mido.open_output(match[0]) if kind == "out" else mido.open_input(match[0])


class Sender:
    def __init__(self, dry):
        self.dry = dry
        self.out = None if dry else open_port("out")
        self.inp = None if dry else open_port("in")

    def cc(self, cc, value, label=""):
        print(f"  CC{cc:<3} = {value:<3} {label}")
        if not self.dry:
            import mido
            self.out.send(mido.Message("control_change", channel=CH, control=cc, value=value))
            time.sleep(0.02)

    def settle(self, cc=None, quiet=0.2, min_wait=0.3, limit=2.0):
        """After a model change the pedal loads (and echoes) that model's defaults, sometimes slowly
        (alternate-type slots). Wait for the echo of the model CC when one comes, at least `min_wait`,
        and then for `quiet` seconds of silence, so the defaults cannot overwrite the params sent next."""
        if self.dry:
            return
        start = last = time.time()
        echoed = cc is None
        while time.time() - start < limit:
            msgs = list(self.inp.iter_pending())  # drain everything queued
            if msgs:
                last = time.time()
                echoed = echoed or any(m.type == "control_change" and m.control == cc for m in msgs)
            elif time.time() - start >= min_wait and time.time() - last >= quiet and (echoed or time.time() - start >= 1.0):
                return
            time.sleep(0.005)


# Some slots can host another block type: model CC value + 32 selects a model of the alternate type.
# Its params then live on the slot's own param CCs. (DLY has no alternate type.)
ALT_TYPE = {"CMP": "EFX", "EFX": "MOD", "MOD": "EFX", "RVB": "DLY"}
ALT_FLAG = 32
# Models missing from a slot's alternate list; later models shift down by one.
# Verified on the pedal: CMP->EFX has no TOUCH WAH (16 = HORSEMAN OD there), MOD->EFX keeps the full list.
# EFX->MOD and RVB->DLY assumed full (not exhaustively verified).
ALT_SKIP = {"CMP": {"TOUCH WAH"}}


def alt_number(slot, kind, num, info):
    skip = ALT_SKIP.get(slot, set())
    if info["name"] in skip:
        sys.exit(f"{info['name']} is not available when the {slot} slot is switched to {kind}.")
    models = MAP["models"][kind]
    return num - sum(1 for n, m in models.items() if int(n) < num and m["name"] in skip)
_bases = sorted(b["param_cc"] for b in BLOCKS.values())
SLOT_SIZE = {name: (_bases[_bases.index(b["param_cc"]) + 1] if b["param_cc"] != _bases[-1] else 78) - b["param_cc"]
             for name, b in BLOCKS.items()}


def slot_kind(slot, spec):
    kind = str(spec.get("as", slot)).upper()
    if kind != slot and ALT_TYPE.get(slot) != kind:
        options = f"'{ALT_TYPE[slot]}'" if slot in ALT_TYPE else "nothing (no alternate type)"
        sys.exit(f"Slot {slot} can only be switched to {options}, not '{kind}'.")
    return kind


def block_plan(block, spec):
    """Return list of (cc, value, label) for one block spec from a preset. `block` is the slot."""
    b = BLOCKS[block]
    kind = slot_kind(block, spec)
    tag = block if kind == block else f"{block}->{kind}"
    plan = []
    num, info = (None, None)
    if "model" in spec:
        num, info = find_model(kind, spec["model"])
        on = spec.get("on", True)
        value = (alt_number(block, kind, num, info) + ALT_FLAG if kind != block else num) + (0 if on else OFF)
        plan.append((b["type_cc"], value, f"{tag} model {info['name']}{'' if on else ' (OFF)'}"))
    elif "on" in spec or kind != block:
        sys.exit(f"{block}: 'on'/'as' need 'model' too (both live in the model CC)")
    for pname, val in spec.get("params", {}).items():
        p = find_param(kind, info, pname)
        if p["index"] >= SLOT_SIZE[block]:
            sys.exit(f"{tag}: param {p['name']} does not fit in the {block} slot ({SLOT_SIZE[block]} params max)")
        v = to_cc_value(p, val)
        plan.append((b["param_cc"] + p["index"], v, f"{tag} {p['name']} = {describe(p, v)}"))
    return plan


def order_ids(names):
    """Validate a chain order (all 10 blocks, each once) and return the block ids (= type CC numbers)."""
    names = [str(n).upper() for n in names]
    if sorted(names) != sorted(BLOCKS):
        sys.exit(f"Order must list each block exactly once: {MAP['chain_order']}")
    return [BLOCKS[n]["type_cc"] for n in names]


def send_order(sender, names):
    ids = order_ids(names)
    print(f"  order: {' -> '.join(str(n).upper() for n in names)}")
    if sender.dry:
        return
    sysex_exchange(sender.out, sender.inp, [0x0D, 0x01] + ids + [0, 0], SX + [0x0D, 0x02])


SCENE_CC = 79  # value 0-2 = SCN1-SCN3; CC edits only touch the active scene


def upper_keys(blocks, where):
    blocks = {k.upper(): v for k, v in blocks.items()}
    unknown = set(blocks) - set(BLOCKS)
    if unknown:
        sys.exit(f"Unknown blocks in {where}: {unknown}. Valid: {list(BLOCKS)}")
    return blocks


def merge_block(base, over):
    """Scene override on top of the base block. A different model does not inherit the base params."""
    if base is None:
        return over
    if str(over.get("as", base.get("as", ""))).upper() != str(base.get("as", "")).upper():
        return over  # different block type in this slot: nothing to inherit
    if "model" in over and find_model_name(over["model"]) != find_model_name(base.get("model")):
        return over
    merged = {**base, **{k: v for k, v in over.items() if k != "params"}}
    merged["params"] = {**base.get("params", {}), **over.get("params", {})}
    return merged


def find_model_name(model):
    return norm(model) if model is not None else None


def scene_blocks(preset):
    """Return {scene_number: blocks} for the scenes to write."""
    base = upper_keys(preset.get("blocks", {}), "blocks")
    scenes = preset.get("scenes")
    if not scenes:
        return {n: base for n in (1, 2, 3)}  # no scenes: same tone everywhere, so SCN2/3 never hold stale sounds
    out = {}
    for key, over in scenes.items():
        n = int(key)
        if n not in (1, 2, 3):
            sys.exit(f"Scene must be 1, 2 or 3 (got {key})")
        over = upper_keys(over.get("blocks", over), f"scene {n}")
        out[n] = {blk: merge_block(base.get(blk), over.get(blk, {})) if blk in over else base[blk]
                  for blk in set(base) | set(over)}
    for n in (1, 2, 3):
        out.setdefault(n, base)  # scenes not listed get the base tone
    return out


def cmd_apply(path, dry, only_scene=None, fast=False):
    preset = json.load(open(path, encoding="utf-8-sig"))  # tolerate the BOM some Windows editors add
    scenes = scene_blocks(preset)
    if only_scene:
        scenes = {only_scene: scenes[only_scene]}
    plans = {n: [(blk, blocks[blk], block_plan(blk, blocks[blk])) for blk in SEND_ORDER if blk in blocks]
             for n, blocks in scenes.items()}  # validate everything before sending anything
    order = preset.get("order")
    if order:
        order_ids(order)  # validate before sending anything
    if fast and not dry:
        return apply_fast(preset, plans, order)
    s = Sender(dry)
    print(f"Applying '{preset.get('name', path)}'{' (dry run)' if dry else ''}")
    if order:  # one chain order per preset (shared by all scenes)
        send_order(s, order)
    for n, plan in sorted(plans.items()):
        print(f" Scene {n}")
        s.cc(SCENE_CC, n - 1, f"select SCN{n}")
        s.settle(SCENE_CC)
        for blk, spec, steps in plan:
            for i, (cc, v, label) in enumerate(steps):
                s.cc(cc, v, label)
                if i == 0 and "model" in spec:
                    s.settle(cc)
    if not dry:
        verify_buffer(s, plans, order)
    if len(plans) > 1:
        s.cc(SCENE_CC, 0, "back to SCN1")
    print("Done. Edit buffer only - use `save SLOT --name ... --yes` (or save on the pedal) to keep it.")


def set_value(chunk, idx, val):
    """Write one unpacked value back into a raw chunk, keeping the bits unpack() does not read."""
    t = 10 + 3 * (idx // 2)
    if idx % 2 == 0:
        chunk[t] = val & 0x7F
    else:
        chunk[t + 1] = (chunk[t + 1] & ~1) | ((val >> 6) & 1)
        chunk[t + 2] = ((val << 1) & 0x7F) | (chunk[t + 2] & 1)


def build_chunks(base, plans, order):
    """Edit buffer chunks with the preset written in: the same result as the CC path, built offline.
    A model change loads that model's defaults (measured on the pedal) before the preset's params."""
    chunks = [list(c) for c in base]
    for n, plan in plans.items():
        c = chunks[n - 1]
        v = unpack(c)
        for blk, spec, steps in plan:
            if "model" in spec:
                kind = slot_kind(blk, spec)
                num, info = find_model(kind, spec["model"])
                old = decode_slot_model(blk, v[TYPE_AT[blk]])
                changed = (old[0], old[1]) != (kind, num)
                if blk == "IR":
                    if changed:
                        d = MAP["ir_defaults"]
                        for k, name in enumerate(("MIC", "MIC_POS", "LEVEL", "LOW_CUT", "HIGH_CUT")):
                            set_value(c, PARAM_AT["IR"] + k, d[name])
                else:
                    # Deterministic: every block named in the preset starts from its model defaults, so the
                    # result does not depend on what the slot held before (the CC path keeps old values
                    # when the model does not change).
                    for q in params_for(kind, info):
                        if q.get("default") is not None and q["index"] < SLOT_SIZE[blk]:
                            set_value(c, PARAM_AT[blk] + q["index"], q["default"])
                if blk == "AMP" and changed:  # the pedal also switches the IR to the amp's cab
                    cab = MAP["amp_cab"]["by_amp"][str(num)]
                    set_value(c, TYPE_AT["IR"], cab["ir"])
                    for k, x in enumerate((cab["mic"], cab["mic_pos"], cab["level"], 0, 100)):
                        set_value(c, PARAM_AT["IR"] + k, x)
                    v = unpack(c)
            for cc, val, _ in steps:
                idx, mask = cc_location(cc)
                # IR MIC/MIC_POS written by CC are plain choice values (the flag bits only come from amp defaults)
                set_value(c, idx, val)
    if order:
        for c in chunks:
            for k, bid in enumerate(order_ids(order)):
                set_value(c, ORDER_AT + k, bid)
    return chunks


def apply_fast(preset, plans, order):
    """Write the whole edit buffer by SysEx (3 chunks, about 1 s) instead of one CC at a time."""
    s = Sender(False)
    print(f"Applying '{preset.get('name')}' (fast: SysEx edit-buffer write)")
    base = read_edit_buffer(s.out, s.inp)
    for i, c in enumerate(build_chunks(base, plans, order)):
        data = c[1:-1]
        data[3], data[4] = 0x0C, 0x01  # edit buffer, write
        sysex_exchange(s.out, s.inp, data[3:], SX + [0x0C, 0x03])
    s.cc(SCENE_CC, 0, "select SCN1 (reload)")
    s.settle(SCENE_CC)
    verify_buffer(s, plans, order)
    print("Done. Edit buffer only - use `save SLOT --name ... --yes` (or save on the pedal) to keep it.")


def cc_location(cc):
    """CC number -> (index in the unpacked scene, mask) or None for CCs that are not stored per scene."""
    for slot, b in BLOCKS.items():
        if cc == b["type_cc"] and slot in TYPE_AT:
            return TYPE_AT[slot], 0x7F
        if b["param_cc"] <= cc < b["param_cc"] + SLOT_SIZE[slot]:
            k = cc - b["param_cc"]
            return PARAM_AT[slot] + k, (0x0F if slot == "IR" and k < 2 else 0x7F)
    return None


def verify_buffer(s, plans, order, retry=True):
    """Read the edit buffer back and check every CC the plan sent landed; resend the misses once."""
    chunks = read_edit_buffer(s.out, s.inp)
    misses = {}
    for n, plan in plans.items():
        v = unpack(chunks[n - 1])
        want = {}
        for _, _, steps in plan:
            for cc, val, label in steps:
                want[cc] = (val, label)  # the last value sent for a CC wins
        for cc, (val, label) in want.items():
            loc = cc_location(cc)
            if loc and (v[loc[0]] & loc[1]) != (val & loc[1]):
                misses.setdefault(n, []).append((cc, val, label, v[loc[0]]))
    if order and unpack(chunks[0])[ORDER_AT:ORDER_AT + 10] != order_ids(order):
        print("  ! chain order did not land")
        if retry:
            send_order(s, order)
    if not misses:
        print(f"Verified: the edit buffer matches the preset ({sum(len(p) for p in plans.values())} blocks).")
        return True
    for n, items in misses.items():
        for cc, val, label, got in items:
            print(f"  ! SCN{n} {label}: pedal has {got}, expected {val}")
    if not retry:
        sys.exit("Edit buffer still differs from the preset. Check the USB cable and re-apply before saving.")
    print("  re-sending the blocks that missed...")
    for n, items in misses.items():
        bad = {cc for cc, *_ in items}
        s.cc(SCENE_CC, n - 1, f"select SCN{n}")
        s.settle(SCENE_CC)
        for blk, spec, steps in plans[n]:
            if bad & {cc for cc, _, _ in steps}:  # whole block: a model CC would reset the params after it
                for i, (cc, val, label) in enumerate(steps):
                    s.cc(cc, val, label)
                    if i == 0 and "model" in spec:
                        s.settle(cc)
    return verify_buffer(s, plans, order, retry=False)


# --- SysEx: preset data (edit buffer / slots) ---------------------------------
# Messages: F0 43 58 70 <cmd> <op> <slot> <chunk> ... F7
#   cmd 0x0C = edit buffer, 0x0B = stored preset; op 00 = read request, 02 = reply, 01 = write, 03 = write ack.
# A preset is 3 chunks of 219 bytes (incl. F0/F7). The name sits at bytes 166..189 of every chunk:
# 8 triplets, each holding two ASCII chars as (c0, bit6 of c1, (c1 << 1) & 0x7F). 16 chars max.
SX = [0x43, 0x58, 0x70]
NAME_AT, NAME_LEN = 166, 16


def parse_slot(s):
    s = str(s).strip().upper()
    if s.isdigit():
        n = int(s)
    else:
        m = re.match(r"^(\d{1,2})([A-D])$", s)
        if not m:
            sys.exit(f"Bad slot '{s}'. Use bank+letter like 15B, or a 0-based number.")
        n = (int(m.group(1)) - 1) * 4 + "ABCD".index(m.group(2))
    if not 0 <= n <= 127:
        sys.exit(f"Slot out of range: {s}")
    return n


def slot_label(n):
    return f"{n // 4 + 1}{'ABCD'[n % 4]}"


def decode_name(chunk):
    seg = chunk[NAME_AT:NAME_AT + 24]
    chars = []
    for i in range(0, 24, 3):
        chars += [seg[i], (seg[i + 2] >> 1) | ((seg[i + 1] & 1) << 6)]
    return bytes(c for c in chars if c).decode("ascii", "replace")


def encode_name(name):
    if len(name) > NAME_LEN or any(not 0x20 <= ord(c) <= 0x7E for c in name):
        sys.exit(f"Name must be up to {NAME_LEN} plain ASCII characters.")
    b = name.encode("ascii").ljust(NAME_LEN, b"\0")
    out = []
    for i in range(0, NAME_LEN, 2):
        c0, c1 = b[i], b[i + 1]
        out += [c0, (c1 >> 6) & 1, (c1 << 1) & 0x7F]
    return out


def sysex_exchange(out, inp, data, want, timeout=1.5, tries=3):
    """Send one SysEx and wait for a reply whose first bytes equal `want`; resend if the pedal stays silent."""
    import mido
    for _ in range(tries):
        out.send(mido.Message("sysex", data=SX + data))
        end = time.time() + timeout
        while time.time() < end:
            for m in inp.iter_pending():
                if m.type == "sysex" and list(m.data[:len(want)]) == want:
                    return [0xF0] + list(m.data) + [0xF7]
            time.sleep(0.003)
    sys.exit(f"No reply from pedal for {bytes(data[:4]).hex(' ')} after {tries} tries. Is the USB cable connected?")


def read_edit_buffer(out, inp):
    for _ in inp.iter_pending():
        pass
    chunks = []
    for ch in range(3):
        msg = sysex_exchange(out, inp, [0x0C, 0x00, 0x00, ch, 0, 0, 0, 0, 0, 0], SX + [0x0C, 0x02])
        if msg[7] != ch or len(msg) != 219:
            sys.exit(f"Unexpected edit buffer reply (chunk {msg[7]}, {len(msg)} bytes)")
        chunks.append(msg)
    return chunks


def read_slot(out, inp, n, chunks=(0, 1, 2)):
    """Read a stored preset straight from its slot (no program change, the edit buffer is untouched)."""
    for _ in inp.iter_pending():
        pass
    got = []
    for ch in chunks:
        msg = sysex_exchange(out, inp, [0x0B, 0x00, n, ch, 0, 0, 0, 0, 0, 0], SX + [0x0B, 0x02, n, ch])
        if len(msg) != 219:
            sys.exit(f"Unexpected reply reading slot {slot_label(n)} chunk {ch} ({len(msg)} bytes)")
        got.append(msg)
    return got


BACKUP_DIR = os.path.join(HERE, "..", "backups")


def write_backup(slots, path=None, why="backup"):
    """slots: {slot_number: [3 chunks]}. Writes a JSON backup and returns its path."""
    os.makedirs(BACKUP_DIR, exist_ok=True)
    if path is None:
        tag = "-".join(slot_label(n) for n in sorted(slots)) if len(slots) <= 4 else f"{len(slots)}slots"
        path = os.path.join(BACKUP_DIR, f"{time.strftime('%Y%m%d-%H%M%S')}_{why}_{tag}.json")
    data = {"format": "mg400-backup-1", "created": time.strftime("%Y-%m-%d %H:%M:%S"),
            "slots": {slot_label(n): {"name": decode_name(c[0]), "chunks": [bytes(x).hex() for x in c]}
                      for n, c in sorted(slots.items())}}
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1)
    return os.path.normpath(path)


def backup_before_overwrite(out, inp, n, why):
    chunks = read_slot(out, inp, n)
    path = write_backup({n: chunks}, why=why)
    print(f"Slot {slot_label(n)} held {decode_name(chunks[0])!r}; backed up to {path}")
    return chunks


def write_slot(out, inp, n, chunks, name=None):
    for i, c in enumerate(chunks):
        data = list(c[1:-1])                  # strip F0/F7
        data[3], data[4], data[5], data[6] = 0x0B, 0x01, n, i   # stored preset, write, target slot, chunk
        if name is not None:
            data[NAME_AT - 1:NAME_AT - 1 + 24] = encode_name(name)
        sysex_exchange(out, inp, data[3:], SX + [0x0B, 0x03, n, i])


def expand_slots(items):
    """Slots like 4C, ranges like 1A-8D, or 'all' / nothing for all 128."""
    if not items or [str(i).upper() for i in items] == ["ALL"]:
        return list(range(128))
    out = []
    for it in items:
        if "-" in str(it):
            a, b = (parse_slot(x) for x in str(it).split("-", 1))
            out += range(min(a, b), max(a, b) + 1)
        else:
            out.append(parse_slot(it))
    return sorted(set(out))


def cmd_slots(items):
    out, inp = open_port("out"), open_port("in")
    for n in expand_slots(items):
        print(f"{slot_label(n):>4}  {decode_name(read_slot(out, inp, n, chunks=(0,))[0])}")


def cmd_backup(items, path):
    out, inp = open_port("out"), open_port("in")
    slots = {n: read_slot(out, inp, n) for n in expand_slots(items)}
    print(f"Backed up {len(slots)} slot(s) to {write_backup(slots, path, why='backup')}")


def cmd_restore(path, items, to, yes):
    data = json.load(open(path, encoding="utf-8-sig"))
    if data.get("format") != "mg400-backup-1":
        sys.exit(f"{path} is not an mg400 backup file.")
    stored = {parse_slot(k): v for k, v in data["slots"].items()}
    want = expand_slots(items) if items else sorted(stored)
    missing = [slot_label(n) for n in want if n not in stored]
    if missing:
        sys.exit(f"Not in the backup: {missing}. It holds: {[slot_label(n) for n in sorted(stored)]}")
    if to is not None and len(want) != 1:
        sys.exit("--to needs exactly one slot to restore.")
    targets = {n: (parse_slot(to) if to is not None else n) for n in want}
    if not yes:
        plan = ", ".join(f"{stored[n]['name']!r} -> {slot_label(d)}" for n, d in targets.items())
        sys.exit(f"This overwrites: {plan}. Re-run with --yes once the user agreed.")
    out, inp = open_port("out"), open_port("in")
    before = {d: read_slot(out, inp, d) for d in targets.values()}
    print(f"Backed up the {len(before)} target slot(s) to {write_backup(before, why='prerestore')}")
    for n, d in targets.items():
        write_slot(out, inp, d, [list(bytes.fromhex(h)) for h in stored[n]["chunks"]])
        print(f"Restored {stored[n]['name']!r} to {slot_label(d)}")


# --- Decoding a preset chunk (one chunk = one scene) --------------------------
# From byte 10 on, the chunk is a list of values packed in triplets (a, b, c) -> [a, ((b & 1) << 6) | (c >> 1)].
# Mapped on the pedal (fw V3.0.3) by moving every CC and diffing the edit buffer:
#   v[0..8]  model byte per slot: model number, +32 alternate block type, +64 bypassed
#   params   from PARAM_AT[slot] + param index;  v[92..101] chain order (block ids = type CCs);  v[104..119] name
TYPE_AT = {"CMP": 0, "EFX": 1, "AMP": 2, "EQ": 3, "GATE": 4, "MOD": 5, "DLY": 6, "RVB": 7, "IR": 8}
PARAM_AT = {"CMP": 15, "EFX": 20, "AMP": 27, "EQ": 36, "GATE": 49, "MOD": 54, "DLY": 61, "RVB": 70, "IR": 75, "PL": 85}
ORDER_AT = 92


def unpack(chunk):
    v = []
    for t in range(10, 217, 3):
        v += [chunk[t], ((chunk[t + 1] & 1) << 6) | (chunk[t + 2] >> 1)]
    return v


def unit_value(p, v):
    """A value `apply` accepts that maps back to the same CC value."""
    scale = p.get("scale")
    if "choices" in p:  # IR MIC / MIC_POS carry flag bits above the choice (seen 35 = SM57, 17 = MIDDLE)
        return p["choices"][v & 0x0F] if (v & 0x0F) < len(p["choices"]) else v
    if scale == "db15": return f"{-15 + 0.3 * v:+.1f}db"
    if scale == "db12": return f"{-12 + 0.24 * v:+.2f}db"
    if scale == "lowcut": return f"{20 * 50 ** (v / 100):.1f}hz"
    if scale == "highcut": return f"{5000 * 4 ** (v / 100):.0f}hz"
    return v


def decode_slot_model(slot, byte):
    """Model byte -> (kind, number, info, on). kind is the block type the slot hosts."""
    on = not byte & OFF
    if slot == "AMP" or slot not in ALT_TYPE:
        num = byte & (OFF - 1)
        return slot, num, MAP["models"].get(slot, {}).get(str(num)), on
    kind = ALT_TYPE[slot] if byte & ALT_FLAG else slot
    num = byte & (ALT_FLAG - 1)
    if kind != slot:  # undo the skipped models of this slot's alternate list
        skip = ALT_SKIP.get(slot, set())
        for n, m in sorted(MAP["models"][kind].items(), key=lambda x: int(x[0])):
            if m["name"] in skip and int(n) <= num:
                num += 1
    return kind, num, MAP["models"].get(kind, {}).get(str(num)), on


def decode_scene(chunk):
    v = unpack(chunk)
    blocks = {}
    for slot in MAP["chain_order"]:
        spec = {}
        if slot in TYPE_AT:
            kind, num, info, on = decode_slot_model(slot, v[TYPE_AT[slot]])
            if kind != slot:
                spec["as"] = kind
            spec["model"] = info["name"] if info else num
            spec["on"] = on
        else:
            kind, info = slot, None
        params = {}
        for p in params_for(kind, info):
            if p["index"] < SLOT_SIZE[slot]:
                params[p["name"]] = unit_value(p, v[PARAM_AT[slot] + p["index"]])
        if params:
            spec["params"] = params
        blocks[slot] = spec
    ids = {b["type_cc"]: n for n, b in BLOCKS.items()}
    order = [ids.get(x, f"?{x}") for x in v[ORDER_AT:ORDER_AT + 10]]
    return blocks, order


def chunks_for(slot):
    out, inp = open_port("out"), open_port("in")
    if slot is None:
        c = read_edit_buffer(out, inp)
        return c, f"edit buffer (slot {slot_label(c[0][6])})"
    n = parse_slot(slot)
    return read_slot(out, inp, n), f"slot {slot_label(n)}"


def to_preset(chunks):
    scenes = [decode_scene(c) for c in chunks]
    base, order = scenes[0]
    preset = {"name": decode_name(chunks[0]), "order": order, "blocks": base}
    over = {}
    for n, (blocks, _) in enumerate(scenes[1:], start=2):
        d = {}
        for slot, spec in blocks.items():
            b = base[slot]
            if spec == b:
                continue
            if spec.get("model") == b.get("model") and spec.get("as") == b.get("as") and "model" in spec:
                o = {k: spec[k] for k in ("as", "model", "on") if k in spec}
                pd = {k: x for k, x in spec.get("params", {}).items() if b.get("params", {}).get(k) != x}
                if pd:
                    o["params"] = pd
                d[slot] = o
            elif "model" not in spec:
                d[slot] = {"params": {k: x for k, x in spec["params"].items() if b["params"].get(k) != x}}
            else:
                d[slot] = spec
        if d:
            over[str(n)] = {"blocks": d}
    if over:
        preset["scenes"] = over
    return preset


def fmt_block(slot, spec):
    if "model" not in spec:
        return f"  {slot:5} " + "  ".join(f"{k}={x}" for k, x in spec.get("params", {}).items())
    kind = f"{slot}->{spec['as']}" if "as" in spec else slot
    ps = "  ".join(f"{k}={x}" for k, x in spec.get("params", {}).items())
    return f"  {kind:9} {'ON ' if spec['on'] else 'off'} {str(spec['model']):16} {ps}"


def cmd_show(slot, scene):
    chunks, where = chunks_for(slot)
    print(f"{where}: {decode_name(chunks[0])!r}")
    for n in ([scene] if scene else (1, 2, 3)):
        blocks, order = decode_scene(chunks[n - 1])
        print(f" SCN{n}  order: {' -> '.join(order)}")
        for b in order:
            if b in blocks:
                print(fmt_block(b, blocks[b]))


def cmd_export(slot, path):
    chunks, where = chunks_for(slot)
    text = json.dumps(to_preset(chunks), indent=2)
    if path:
        open(path, "w", encoding="utf-8").write(text + "\n")
        print(f"Exported {where} {decode_name(chunks[0])!r} to {path}")
    else:
        print(text)


def cmd_name():
    out, inp = open_port("out"), open_port("in")
    chunks = read_edit_buffer(out, inp)
    print(f"Edit buffer (slot {slot_label(chunks[0][6])}): {decode_name(chunks[0])!r}")


def cmd_save(slot, name, yes, same_scenes=False):
    n = parse_slot(slot)
    if not yes:
        sys.exit(f"This overwrites slot {slot_label(n)} on the pedal. Re-run with --yes once the user agreed.")
    out, inp = open_port("out"), open_port("in")
    chunks = read_edit_buffer(out, inp)
    old = decode_name(chunks[0])
    if name is None and chunks[0][6] != n:
        sys.exit(f"The edit buffer is from slot {slot_label(chunks[0][6])} ({old!r}), not {slot_label(n)}. "
                 "The user may have switched presets. Pass --name, or switch back and re-apply first.")
    if same_scenes:  # one-tone preset: SCN2/SCN3 become exact copies of SCN1 (no stale params in bypassed blocks)
        chunks = [chunks[0][:7] + [i] + chunks[0][8:] for i in range(3)]
    backup_before_overwrite(out, inp, n, "presave")
    write_slot(out, inp, n, chunks, name)
    print(f"Saved to {slot_label(n)} as {name if name is not None else old!r} (pedal acknowledged all 3 chunks).")


def cmd_copy(src, dst, yes):
    """Copy a stored preset to another slot byte for byte (all scenes, order, name)."""
    s, d = parse_slot(src), parse_slot(dst)
    if not yes:
        sys.exit(f"This overwrites slot {slot_label(d)}. Re-run with --yes once the user agreed.")
    out, inp = open_port("out"), open_port("in")
    chunks = read_slot(out, inp, s)
    backup_before_overwrite(out, inp, d, "precopy")
    write_slot(out, inp, d, chunks)
    print(f"Copied {slot_label(s)} {decode_name(chunks[0])!r} -> {slot_label(d)} (pedal acknowledged all 3 chunks).")


def cmd_list(block, model):
    if not block:
        for name, b in BLOCKS.items():
            n = len(MAP["models"].get(name, {}))
            print(f"{name:5} type CC{b['type_cc']:<3} params from CC{b['param_cc']:<3} {n} models")
        return
    block = block.upper()
    if not model:
        for n, m in MAP["models"].get(block, {}).items():
            ref = f"  <- {m['based_on']}{' (inferred)' if m.get('reference') == 'inferred' else ''}" if m.get("based_on") else ""
            print(f"{n:>3}  {m['name']:16}{ref}")
        if "params" in BLOCKS[block]:
            print("params:", ", ".join(p["name"] for p in BLOCKS[block]["params"]))
        return
    num, info = find_model(block, model)
    ref = f"  (based on {info['based_on']}{', inferred' if info.get('reference') == 'inferred' else ''})" if info.get("based_on") else ""
    print(f"{block} {num}: {info['name']}{ref}")
    for p in params_for(block, info):
        extra = p.get("scale") or ("switch" if p.get("switch") else "") or ("/".join(p["choices"]) if "choices" in p else "")
        print(f"  {p['name']:12} CC{BLOCKS[block]['param_cc'] + p['index']:<3} {p['min']}-{p['max']}  default={p.get('default')}  {extra}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("ports")
    p = sub.add_parser("list"); p.add_argument("block", nargs="?"); p.add_argument("model", nargs="?")
    p = sub.add_parser("apply"); p.add_argument("preset"); p.add_argument("--dry-run", action="store_true")
    p.add_argument("--fast", action="store_true", help="write the whole edit buffer by SysEx (~1 s) instead of CCs")
    p.add_argument("--scene", type=int, choices=[1, 2, 3], help="apply only this scene")
    p = sub.add_parser("scene"); p.add_argument("n", type=int, choices=[1, 2, 3])
    p = sub.add_parser("order"); p.add_argument("blocks", nargs="*", help="all 10 blocks in chain order; empty = default")
    p = sub.add_parser("model"); p.add_argument("block"); p.add_argument("model"); p.add_argument("--off", action="store_true")
    p = sub.add_parser("onoff"); p.add_argument("block"); p.add_argument("state", choices=["on", "off"]); p.add_argument("--model", required=True)
    p = sub.add_parser("set"); p.add_argument("block"); p.add_argument("param"); p.add_argument("value"); p.add_argument("--model")
    p.add_argument("--as", dest="as_type", help="the slot hosts another block type (e.g. CMP slot --as EFX)")
    p = sub.add_parser("program"); p.add_argument("slot")
    sub.add_parser("name")
    p = sub.add_parser("copy"); p.add_argument("src"); p.add_argument("dst"); p.add_argument("--yes", action="store_true")
    p = sub.add_parser("save"); p.add_argument("slot"); p.add_argument("--name"); p.add_argument("--yes", action="store_true")
    p.add_argument("--same-scenes", action="store_true", help="copy SCN1 into SCN2 and SCN3 (presets without scenes)")
    p = sub.add_parser("slots"); p.add_argument("slots", nargs="*", help="slots like 4C or ranges like 1A-8D; empty = all")
    p = sub.add_parser("show"); p.add_argument("slot", nargs="?", help="stored slot like 4C; empty = edit buffer")
    p.add_argument("--scene", type=int, choices=[1, 2, 3])
    p = sub.add_parser("export"); p.add_argument("slot", nargs="?", help="stored slot like 4C; empty = edit buffer")
    p.add_argument("--out", help="output preset JSON (default: print)")
    p = sub.add_parser("backup"); p.add_argument("slots", nargs="*", help="slots like 4C or ranges like 1A-8D; empty = all 128")
    p.add_argument("--out", help="output JSON file (default: backups/<time>.json)")
    p = sub.add_parser("restore"); p.add_argument("file"); p.add_argument("slots", nargs="*")
    p.add_argument("--to", help="restore the one given slot into this other slot"); p.add_argument("--yes", action="store_true")
    p = sub.add_parser("monitor"); p.add_argument("seconds", nargs="?", type=float, default=30)
    a = ap.parse_args()

    if a.cmd == "ports":
        import mido
        print("IN: ", mido.get_input_names()); print("OUT:", mido.get_output_names())
    elif a.cmd == "list":
        cmd_list(a.block, a.model)
    elif a.cmd == "apply":
        cmd_apply(a.preset, a.dry_run, a.scene, a.fast)
    elif a.cmd == "scene":
        Sender(False).cc(SCENE_CC, a.n - 1, f"select SCN{a.n}")
    elif a.cmd == "order":
        send_order(Sender(False), a.blocks or MAP["chain_order"])
    elif a.cmd in ("model", "onoff"):
        blk = a.block.upper()
        on = (not a.off) if a.cmd == "model" else a.state == "on"
        num, info = find_model(blk, a.model)
        Sender(False).cc(BLOCKS[blk]["type_cc"], num + (0 if on else OFF), f"{blk} {info['name']} {'ON' if on else 'OFF'}")
    elif a.cmd == "set":
        blk = a.block.upper()  # the slot
        kind = slot_kind(blk, {"as": a.as_type} if a.as_type else {})
        info = find_model(kind, a.model)[1] if a.model else None
        p = find_param(kind, info, a.param)
        v = to_cc_value(p, a.value)
        tag = blk if kind == blk else f"{blk}->{kind}"
        Sender(False).cc(BLOCKS[blk]["param_cc"] + p["index"], v, f"{tag} {p['name']} = {describe(p, v)}")
    elif a.cmd == "program":
        import mido
        n = parse_slot(a.slot)
        open_port("out").send(mido.Message("program_change", channel=CH, program=n))
        print(f"program {n} ({slot_label(n)})")
    elif a.cmd == "name":
        cmd_name()
    elif a.cmd == "copy":
        cmd_copy(a.src, a.dst, a.yes)
    elif a.cmd == "save":
        cmd_save(a.slot, a.name, a.yes, a.same_scenes)
    elif a.cmd == "slots":
        cmd_slots(a.slots)
    elif a.cmd == "show":
        cmd_show(a.slot, a.scene)
    elif a.cmd == "export":
        cmd_export(a.slot, a.out)
    elif a.cmd == "backup":
        cmd_backup(a.slots, a.out)
    elif a.cmd == "restore":
        cmd_restore(a.file, a.slots, a.to, a.yes)
    elif a.cmd == "monitor":
        inp = open_port("in"); end = time.time() + a.seconds
        while time.time() < end:
            for msg in inp.iter_pending():
                print(msg.hex() if msg.type == "sysex" else msg)
            time.sleep(0.005)


if __name__ == "__main__":
    main()
