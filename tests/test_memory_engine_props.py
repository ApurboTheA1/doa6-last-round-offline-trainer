"""Property tests for memory_engine.py. Stdlib-only randomized checks."""

from __future__ import annotations

import os
import random
import struct
import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TESTS = Path(__file__).resolve().parent
for p in (str(ROOT), str(TESTS)):
    if p not in sys.path:
        sys.path.insert(0, p)

import memory_engine as me  # noqa: E402
from fake_win32 import FakeWin32, make_fake_process  # noqa: E402


WILDCARDS = ("?", "??", "*")


def brute_aob_matches(haystack, pattern: str):
    tokens = pattern.split()
    fixed = [None if t in WILDCARDS else int(t, 16) for t in tokens]
    out = []
    for i in range(0, len(haystack) - len(fixed) + 1):
        if all(f is None or haystack[i + j] == f for j, f in enumerate(fixed)):
            out.append(i)
    return out


class TestScannerAndAssemblerProps(unittest.TestCase):
    def test_aob_scanner_matches_bruteforce(self):
        rng = random.Random(20261218)
        for _ in range(200):
            n = rng.randint(3, 10)
            tokens = []
            for _i in range(n):
                if rng.random() < 0.4:
                    tokens.append("??")
                else:
                    tokens.append(f"{rng.randrange(256):02X}")
            if all(t in WILDCARDS for t in tokens):
                tokens[rng.randrange(n)] = f"{rng.randrange(256):02X}"
            pattern = " ".join(tokens)
            tokens_arr = pattern.split()

            hay = bytearray(rng.randrange(256) for _ in range(rng.randint(40, 400)))
            if rng.random() < 0.8:
                off = rng.randint(0, max(0, len(hay) - len(tokens_arr)))
                for j, tok in enumerate(tokens_arr):
                    if tok not in WILDCARDS:
                        hay[off + j] = int(tok, 16)
                    elif off + j < len(hay):
                        hay[off + j] = rng.randrange(256)

            expected = brute_aob_matches(hay, pattern)
            if len(expected) == 1:
                self.assertEqual(me.find_aob_unique(hay, "prop", pattern), expected[0])
            elif len(expected) == 0:
                with self.assertRaises(RuntimeError):
                    me.find_aob_unique(hay, "prop", pattern)
            else:
                with self.assertRaises(RuntimeError) as ctx:
                    me.find_aob_unique(hay, "prop", pattern)
                self.assertIn("multiple", str(ctx.exception))

    def test_prepare_aob_anchor_properties(self):
        rng = random.Random(77)
        for _ in range(100):
            tokens = [
                "??" if rng.random() < 0.45 else f"{rng.randrange(256):02X}"
                for _ in range(rng.randint(3, 14))
            ]
            if all(t in WILDCARDS for t in tokens):
                tokens[1] = "7F"
            pattern = " ".join(tokens)
            total, anchor, anchor_off, checks = me._prepare_aob(pattern)
            self.assertEqual(total, len(tokens))
            # anchor must be the longest contiguous fixed-byte run
            runs = []
            start = None
            for i, tok in enumerate(tokens):
                if tok not in WILDCARDS:
                    if start is None:
                        start = i
                elif start is not None:
                    runs.append((start, i - start))
                    start = None
            if start is not None:
                runs.append((start, len(tokens) - start))
            best_len = max(r for _s, r in runs)
            self.assertEqual(len(anchor), best_len)
            self.assertTrue(any(s == anchor_off and r == best_len for s, r in runs))
            for off, val in checks:
                self.assertEqual(int(tokens[off], 16), val)
            for j, b in enumerate(anchor):
                self.assertEqual(int(tokens[anchor_off + j], 16), b)
            with self.assertRaises(ValueError):
                me._prepare_aob("?? ?? ??")

    def test_asm_builder_random_fixups(self):
        rng = random.Random(1234)
        base = 0x140000000
        for _ in range(80):
            asm = me.AsmBuilder(base)
            pads = [rng.randint(0, 40) for _ in range(4)]
            asm.emit(b"\x90" * pads[0])
            asm.label("l0")
            asm.emit(b"\x90" * pads[1])
            asm.jcc_short(0x75, "l1")
            asm.emit(b"\x90" * pads[2])
            asm.label("l1")
            target_va = base + rng.randrange(0x1000, 0x100000)
            asm.rip_mem_op(b"\x48\x8B\x0D", target_va)
            asm.jmp_near("l0")
            code = asm.finalize()
            # jcc_short rel8
            jcc_off = pads[0] + pads[1]
            rel8 = struct.unpack_from("<b", code, jcc_off + 1)[0]
            self.assertEqual(rel8, asm.labels["l1"] - (jcc_off + 2))
            # rip_mem_op disp32
            rip_disp_off = asm.labels["l1"] + 3
            disp = struct.unpack_from("<i", code, rip_disp_off)[0]
            self.assertEqual(disp, target_va - (base + rip_disp_off + 4))
            # jmp_near rel32
            jmp_off = asm.labels["l1"] + 7
            rel32 = struct.unpack_from("<i", code, jmp_off + 1)[0]
            end_off = jmp_off + 5
            self.assertEqual(rel32, asm.labels["l0"] - end_off)

        # out-of-range short jump must raise
        asm = me.AsmBuilder(base)
        asm.jcc_short(0x74, "far")
        asm.emit(b"\x90" * 200)
        asm.label("far")
        with self.assertRaises(ValueError):
            asm.finalize()
        # unknown label must raise
        asm = me.AsmBuilder(base)
        asm.jmp_near("nope")
        with self.assertRaises(KeyError):
            asm.finalize()
        # out of +-2GB rel32
        asm = me.AsmBuilder(0x1000)
        asm.jmp_abs_rel32(0x900000000)
        with self.assertRaises(ValueError):
            asm.finalize()


class TestStructAndOfflineProps(unittest.TestCase):
    def test_node_header_layout_random_bytes(self):
        self.assertEqual(me._NODE_HEADER.size, 23)
        rng = random.Random(5)
        for _ in range(200):
            is_nil = rng.randrange(2)
            key = rng.randrange(2)
            slot = rng.getrandbits(64)
            # fill padding regions with nonzero garbage, like the live game
            raw = bytearray(rng.randrange(1, 256) for _ in range(23))
            raw[0] = is_nil
            raw[7] = key
            struct.pack_into("<Q", raw, 15, slot)
            self.assertEqual(me._NODE_HEADER.unpack(bytes(raw)), (is_nil, key, slot))

    def test_read_fighters_matches_planted_values(self):
        for seed in range(12):
            proc = make_fake_process(seed=seed)
            eng = proc.attached_engine()
            p1, p2 = eng._read_fighters()
            for snap, side in ((p1, 1), (p2, 2)):
                self.assertIsNotNone(snap)
                vals = proc.values[f"p{side}"]
                assert isinstance(vals, dict) and snap is not None
                self.assertEqual(snap.fighter_ptr, proc.addrs[f"fighter{side}"])
                self.assertEqual(snap.damage_mode, vals["damage_mode"])
                self.assertEqual(snap.max_hp, vals["max_hp"])
                self.assertEqual(snap.damage_taken, vals["damage_taken"])
                self.assertEqual(snap.break_cur, vals["break_cur"])
                self.assertEqual(snap.break_max, vals["break_max"])
                self.assertEqual(snap.active, vals["status_active"])
                self.assertEqual(snap.dmg_active, vals["dmg_active"])
            eng.detach()

    def test_offline_guard_property_all_flags(self):
        proc = make_fake_process(seed=3)
        eng = proc.attached_engine()
        for flag in range(256):
            proc.set_online_flag(flag)
            offline, observed = eng.is_offline()
            self.assertEqual(offline, flag >= 5)
            self.assertEqual(observed, flag)
            if flag >= 5:
                eng.assert_offline()
            else:
                with self.assertRaises(RuntimeError):
                    eng.assert_offline()
                with self.assertRaises(RuntimeError):
                    eng.set_money(1)

    def test_missing_online_symbol_locks_all_cheats(self):
        others = [n for n in me.AOBS if n != "OnlineLobby"]
        proc = make_fake_process(seed=9, include_aobs=others)
        eng = proc.attached_engine()
        self.assertIn("OnlineLobby", eng.syms.missing)
        with self.assertRaises(RuntimeError):
            eng.assert_offline()
        with self.assertRaises(RuntimeError):
            eng.set_freeze_timer(True)
        with self.assertRaises(RuntimeError):
            eng.set_money(100)


class TestWriteResultProps(unittest.TestCase):
    def test_money_and_exp_clamped_returns(self):
        rng = random.Random(42)
        proc = make_fake_process(seed=4)
        eng = proc.attached_engine()
        for _ in range(120):
            amount = rng.randint(-(10**12), 10**12)
            expected = max(0, min(999999999, amount))
            res = eng.set_money(amount)
            self.assertEqual(res, expected)
            self.assertEqual(proc.win32.read_u32(proc.addrs["owner"] + 0), expected)

            amount2 = rng.randint(-(10**12), 10**12)
            expected2 = max(0, min(999999999, amount2))
            res2 = eng.set_owner_exp(amount2)
            self.assertEqual(res2, expected2)
            self.assertEqual(proc.win32.read_u32(proc.addrs["owner"] + 8), expected2)

    def test_character_points_single_batched_write(self):
        rng = random.Random(43)
        proc = make_fake_process(seed=5)
        eng = proc.attached_engine()
        for _ in range(40):
            amount = rng.randint(-10**8, 10**8)
            count = rng.randint(1, 35)
            expected = max(0, min(9999999, amount))
            before_vals = [
                proc.win32.read_u32(proc.addrs["savedata"] + 0x5EDC + i * 4) for i in range(35)
            ]
            before = proc.win32.rpm_write_calls
            res = eng.set_all_character_points(amount, count)
            self.assertEqual(res, expected)
            self.assertEqual(proc.win32.rpm_write_calls - before, 1)
            for i in range(35):
                got = proc.win32.read_u32(proc.addrs["savedata"] + 0x5EDC + i * 4)
                if i < count:
                    self.assertEqual(got, expected)
                else:
                    self.assertEqual(got, before_vals[i])

    def test_failed_or_unavailable_writes_return_none(self):
        proc = make_fake_process(seed=6)
        eng = proc.attached_engine()
        proc.set_owner_ptr_zero()
        self.assertIsNone(eng.set_money(500))
        self.assertIsNone(eng.set_owner_exp(500))
        proc.set_save_ptr_zero()
        self.assertIsNone(eng.set_all_character_points(500))

        # write failure path
        proc2 = make_fake_process(seed=7)
        eng2 = proc2.attached_engine()
        proc2.win32.fail_write = lambda idx, addr, data: addr == proc2.addrs["owner"]
        self.assertIsNone(eng2.set_money(123))
        proc2.win32.fail_write = lambda idx, addr, data: addr == proc2.addrs["savedata"] + 0x5EDC
        self.assertIsNone(eng2.set_all_character_points(123))

    def test_live_score_requires_capture_and_returns_value(self):
        proc = make_fake_process(seed=8)
        eng = proc.attached_engine()
        self.assertIsNone(eng.set_live_score(1234))
        eng.ensure_cave_page()
        task_addr = proc.addrs["score_struct"]
        proc.win32.write_u64(eng.cave_base + me.CFG_SCORE_TASK_PTR, task_addr)
        proc.win32.write_u64(task_addr + 0x168, 0)
        self.assertEqual(eng.set_live_score(4242), 4242)
        self.assertEqual(proc.win32.read_u64(task_addr + 0x168), 4242)
        proc.win32.fail_write = lambda idx, addr, data: addr == task_addr + 0x168
        self.assertIsNone(eng.set_live_score(999))

    def test_one_shot_fighter_actions_return_bool(self):
        proc = make_fake_process(seed=10)
        eng = proc.attached_engine()
        p1 = proc.addrs["fighter1"]
        p2 = proc.addrs["fighter2"]
        self.assertTrue(eng.refill_p1_health())
        self.assertEqual(proc.win32.read_u32(p1 + 0x1758), 0)
        self.assertEqual(proc.win32.read_u64(p1 + 0x5B4), 0)
        self.assertEqual(proc.win32.read_u64(p1 + 0x5B8), 0)

        self.assertTrue(eng.refill_p1_break())
        self.assertEqual(
            proc.win32.read_u16(p1 + 0x580), proc.win32.read_u16(p1 + 0x582)
        )
        self.assertTrue(eng.drain_p2_break())
        self.assertEqual(proc.win32.read_u16(p2 + 0x580), 0)

        # zero break max -> no effect
        proc.set_fighter_break(1, 0, 0)
        self.assertFalse(eng.refill_p1_break())
        # null fighter pointer -> no effect
        proc.set_fighter_ptr_in_slot(1, 0)
        self.assertFalse(eng.refill_p1_health())
        self.assertFalse(eng.refill_p1_break())
        proc.set_fighter_ptr_in_slot(2, 0)
        self.assertFalse(eng.drain_p2_break())

    def test_online_blocks_all_setters(self):
        proc = make_fake_process(seed=11, online_flag=0)
        eng = proc.attached_engine()
        for fn in (
            lambda: eng.set_money(5),
            lambda: eng.set_owner_exp(5),
            lambda: eng.set_all_character_points(5),
            lambda: eng.refill_p1_health(),
            lambda: eng.refill_p1_break(),
            lambda: eng.drain_p2_break(),
            lambda: eng.set_live_score(5),
            lambda: eng.set_damage_flags(True, False),
            lambda: eng.set_break_flags(True, False),
            lambda: eng.set_score_cheat(True),
            lambda: eng.set_speed_cheat(True),
            lambda: eng.set_freeze_timer(True),
            lambda: eng.set_always_clear_challenges(True),
            lambda: eng.set_quest_always_3_stars(True),
        ):
            with self.assertRaises(RuntimeError):
                fn()
        self.assertFalse(eng.installed_hooks)
        self.assertFalse(eng.installed_patches)


class TestPatchAndHookIntegrityProps(unittest.TestCase):
    def _patch_sites(self, proc, name):
        eng_syms = proc.addrs
        entries = me._STATIC_PATCH_SPECS[name]
        return entries

    def test_patch_enable_disable_roundtrip_all_specs(self):
        for name in me._STATIC_PATCH_SPECS:
            proc = make_fake_process(seed=hash(name) & 0xFFFF)
            eng = proc.attached_engine()
            entries = []
            for attr, orig, repl in me._STATIC_PATCH_SPECS[name]:
                va = getattr(eng.syms, attr)
                entries.append((va, orig, repl))
            self.assertTrue(eng._set_static_patch(name, True))
            self.assertIn(name, eng.installed_patches)
            for va, orig, repl in entries:
                self.assertEqual(proc.win32.read_direct(va, len(repl)), repl)
            self.assertTrue(eng._set_static_patch(name, False))
            self.assertNotIn(name, eng.installed_patches)
            for va, orig, repl in entries:
                self.assertEqual(proc.win32.read_direct(va, len(orig)), orig)
            eng.detach()

    def test_partial_patch_failure_rolls_back(self):
        names = list(me._STATIC_PATCH_SPECS)
        rng = random.Random(31337)
        for _ in range(30):
            name = rng.choice(names)
            proc = make_fake_process(seed=rng.randrange(1000))
            eng = proc.attached_engine()
            entries = [
                (getattr(eng.syms, attr), orig, repl)
                for attr, orig, repl in me._STATIC_PATCH_SPECS[name]
            ]
            fail_va = rng.choice(entries)[0]
            proc.win32.fail_write = lambda idx, addr, data, target=fail_va: addr == target
            with self.assertRaises(RuntimeError):
                eng._set_static_patch(name, True)
            proc.win32.fail_write = None
            self.assertNotIn(name, eng.installed_patches)
            for va, orig, _repl in entries:
                self.assertEqual(proc.win32.read_direct(va, len(orig)), orig)
            eng.detach()

    def test_unexpected_bytes_rolls_back_previous_sites(self):
        proc = make_fake_process(seed=21)
        eng = proc.attached_engine()
        entries = [
            (getattr(eng.syms, attr), orig, repl)
            for attr, orig, repl in me._STATIC_PATCH_SPECS["quest_3_stars"]
        ]
        second_va, _orig2, _repl2 = entries[1]
        proc.win32.write_u8(second_va, 0xAA)
        with self.assertRaises(RuntimeError):
            eng._set_static_patch("quest_3_stars", True)
        first_va, first_orig, _ = entries[0]
        self.assertEqual(proc.win32.read_direct(first_va, len(first_orig)), first_orig)
        self.assertNotIn("quest_3_stars", eng.installed_patches)
        eng.detach()

    def test_patch_length_and_missing_site_checks(self):
        proc = make_fake_process(seed=22)
        eng = proc.attached_engine()
        with self.assertRaises(RuntimeError):
            eng._enable_patch("bad", [(proc.addrs["owner"], b"\x90\x90", b"\x90")])
        with self.assertRaises(RuntimeError):
            eng._enable_patch("bad2", [(0, b"\x90", b"\x90")])
        self.assertFalse(eng.installed_patches)

    def test_hook_install_failure_rolls_back(self):
        proc = make_fake_process(seed=23)
        eng = proc.attached_engine()
        patch_va = eng.syms.apply_dmg_va
        orig = me._HOOK_CANONICAL["ApplyDamage"]
        proc.win32.fail_write = lambda idx, addr, data: addr == patch_va
        with self.assertRaises(RuntimeError):
            eng.set_damage_flags(True, False)
        proc.win32.fail_write = None
        self.assertFalse(eng.installed_hooks)
        self.assertEqual(proc.win32.read_direct(patch_va, len(orig)), orig)
        eng.detach()

    def test_canonical_verification_accepts_orig_or_e9_only(self):
        rng = random.Random(24)
        proc = make_fake_process(seed=24)
        eng = proc.attached_engine()
        va = eng.syms.apply_dmg_va
        orig = me._HOOK_CANONICAL["ApplyDamage"]
        proc.win32.write_direct(va, orig)
        self.assertEqual(eng._read_canonical_or_verify(va, orig, "T"), orig)
        patched = b"\xE9" + bytes(rng.randrange(256) for _ in range(len(orig) - 1))
        proc.win32.write_direct(va, patched)
        self.assertEqual(eng._read_canonical_or_verify(va, orig, "T"), orig)
        for _ in range(20):
            junk = bytes(rng.randrange(256) for _ in range(len(orig)))
            if junk[:1] == b"\xE9":
                junk = b"\x00" + junk[1:]
            proc.win32.write_direct(va, junk)
            with self.assertRaises(RuntimeError):
                eng._read_canonical_or_verify(va, orig, "T")
        # wrong length also rejected
        proc.win32.write_direct(va, orig[:3])
        with self.assertRaises(RuntimeError):
            eng._read_canonical_or_verify(va, orig, "T")
        eng.detach()

    def test_stub_invariants_guard_zf_and_trampoline(self):
        for base in (0x140000000, 0x200000000, 0x7FF600000000):
            proc = make_fake_process(seed=25, base=base)
            eng = proc.attached_engine()
            eng.ensure_cave_page()
            guard_bytes = b"\x80\xB9\xF8\x08\x00\x00\x05"
            for builder in (
                eng.build_apply_damage_stub,
                eng.build_break_helper_stub,
                eng.build_score_mul_stub,
                eng.build_timescale_stub,
            ):
                cave_va, code, patch_va, jmp_bytes, orig = builder()
                self.assertIn(guard_bytes, code)
                self.assertLess(abs(cave_va - patch_va), 0x80000000)
                self.assertEqual(jmp_bytes[:1], b"\xE9")
                self.assertEqual(len(jmp_bytes), len(orig))
                rel = struct.unpack_from("<i", jmp_bytes, 1)[0]
                self.assertEqual(rel, cave_va - (patch_va + 5))
                self.assertEqual(code[-5], 0xE9)
                ret_rel = struct.unpack_from("<i", code, len(code) - 4)[0]
                self.assertEqual(ret_rel, (patch_va + len(orig)) - (cave_va + len(code)))
            b_cave, b_code, b_patch, _jmp, b_orig = eng.build_break_helper_stub()
            # ZF-preserving original bytes must run immediately before the return jmp
            self.assertEqual(b_code[-(len(b_orig) + 5) : -5], b_orig)
            eng.detach()

    def test_random_feature_sequences_restore_every_byte(self):
        rng = random.Random(999)
        for trial in range(12):
            proc = make_fake_process(seed=500 + trial)
            eng = proc.attached_engine()
            for _ in range(rng.randint(5, 25)):
                choice = rng.randrange(8)
                if choice == 0:
                    eng.set_damage_flags(rng.random() < 0.5, rng.random() < 0.5)
                elif choice == 1:
                    eng.set_break_flags(rng.random() < 0.5, rng.random() < 0.5)
                elif choice == 2:
                    eng.set_score_cheat(rng.random() < 0.5, rng.randint(2, 1000), rng.random() < 0.5)
                elif choice == 3:
                    eng.set_speed_cheat(rng.random() < 0.5, rng.choice([0.4, 1.0, 1.5, 2.0]))
                elif choice == 4:
                    eng.set_freeze_timer(rng.random() < 0.5)
                elif choice == 5:
                    eng.set_always_clear_challenges(rng.random() < 0.5)
                elif choice == 6:
                    eng.set_quest_always_3_stars(rng.random() < 0.5)
                else:
                    eng.refill_p1_health()
            expected_sites = {
                eng.syms.apply_dmg_va: me._HOOK_CANONICAL["ApplyDamage"],
                eng.syms.break_helper_va: me._HOOK_CANONICAL["BreakHelper"],
                eng.syms.score_mul_va: me._HOOK_CANONICAL["ScoreMul"],
                eng.syms.timescale_va: me._HOOK_CANONICAL["TimeScale"],
            }
            for spec in me._STATIC_PATCH_SPECS.values():
                for attr, orig, _repl in spec:
                    expected_sites[getattr(eng.syms, attr)] = orig
            eng.detach(restore_patches=True)
            self.assertFalse(eng.installed_hooks)
            self.assertFalse(eng.installed_patches)
            for va, orig in expected_sites.items():
                self.assertEqual(proc.win32.read_direct(va, len(orig)), orig)
            self.assertEqual(len(proc.win32.allocations), len(proc.win32.frees))

    def test_force_rescan_style_repeated_attach_detach_no_cave_leak(self):
        proc = make_fake_process(seed=26)
        eng = proc.engine()
        for i in range(8):
            self.assertTrue(eng.attach())
            if i % 2 == 0:
                eng.ensure_cave_page()
                eng.set_score_cheat(True, 5, False)
            eng.detach(restore_patches=(i % 3 != 0))
            self.assertEqual(len(proc.win32.allocations), len(proc.win32.frees))
            self.assertIsNone(eng.handle)
            self.assertIsNone(eng.syms)
            self.assertEqual(eng.cave_base, 0)
        self.assertGreaterEqual(len(proc.win32.allocations), 4)


class TestAttachResilienceProps(unittest.TestCase):
    def test_random_subset_of_aobs_attaches_with_exact_missing(self):
        rng = random.Random(2026)
        all_names = list(me.AOBS)
        for trial in range(30):
            subset = rng.sample(all_names, rng.randint(0, len(all_names)))
            save_ok = rng.random() < 0.7
            proc = make_fake_process(seed=trial, include_aobs=subset, save_resolvable=save_ok)
            eng = proc.engine()
            ok = eng.attach()
            if not subset:
                self.assertFalse(ok)
                self.assertIn("No AOB", eng.last_error)
                continue
            self.assertTrue(ok, eng.last_error)
            missing = set(eng.syms.missing)
            expected = set(all_names) - set(subset)
            if "SaveDataCall" not in subset or not save_ok:
                expected.add("SaveData")
            self.assertEqual(missing, expected)
            if "OwnerStruct" in subset:
                self.assertEqual(eng.syms.owner_ptr_va, proc.addrs["ptr_owner"])
            if "SaveData" not in missing:
                self.assertEqual(eng.syms.save_data_ptr_va, proc.addrs["ptr_save"])
            for name in missing:
                if name == "SaveDataCall":
                    continue
                with self.assertRaises(RuntimeError):
                    eng.require_symbols(name)
            if "ApplyDamage" in missing:
                with self.assertRaises(RuntimeError):
                    eng.set_damage_flags(True, False)
            if "Timer1" in missing:
                with self.assertRaises(RuntimeError):
                    eng.set_freeze_timer(True)
            if "SaveData" in missing:
                with self.assertRaises(RuntimeError):
                    eng.set_all_character_points(99)
            eng.detach()

    def test_attach_failure_reasons(self):
        fake = FakeWin32()
        eng = me.DOA6LRMemoryEngine(win32=fake)
        self.assertFalse(eng.attach())
        self.assertIn("not running", eng.last_error)
        self.assertFalse(eng.is_attached)

        fake.running = True
        fake.pid = 4321
        fake.deny_open = True
        self.assertFalse(eng.attach())
        self.assertIn("access denied", eng.last_error)

        fake.deny_open = False
        fake.modules_base = 0
        self.assertFalse(eng.attach())
        self.assertIn("module base", eng.last_error)
        self.assertIsNone(eng.handle)

    def test_win32_prototypes_registered(self):
        if os.name != "nt":
            self.skipTest("Win32 only")
        w = me.Win32Memory()
        self.assertIsNotNone(w.psapi.EnumProcessModulesEx.argtypes)
        self.assertIsNotNone(w.psapi.EnumProcessModulesEx.restype)
        self.assertIsNotNone(w.u32.GetForegroundWindow.argtypes)
        self.assertIsNotNone(w.u32.GetWindowThreadProcessId.argtypes)

    def test_no_tasklist_subprocess_in_engine(self):
        src = (ROOT / "memory_engine.py").read_text(encoding="utf-8")
        self.assertNotIn("tasklist", src)
        self.assertIn("CreateToolhelp32Snapshot", src)


class TestSnapshotAndCachingProps(unittest.TestCase):
    def _expected_in_match(self, vals1, vals2):
        return bool(
            (vals1["status_active"] or vals1["dmg_active"])
            or (vals2["status_active"] or vals2["dmg_active"])
        )

    def test_full_snapshot_matches_planted_memory(self):
        for seed in range(10):
            proc = make_fake_process(seed=200 + seed)
            eng = proc.attached_engine()
            snap = eng.read_snapshot()
            self.assertTrue(snap.attached)
            self.assertEqual(snap.pid, proc.win32.pid)
            self.assertEqual(snap.online_flag, proc.values["online_flag"])
            self.assertEqual(snap.offline, proc.values["online_flag"] >= 5)
            self.assertEqual(snap.money, proc.values["money"])
            self.assertEqual(snap.owner_exp, proc.values["owner_exp"])
            self.assertEqual(snap.reward_money, proc.values["reward_money"])
            self.assertEqual(snap.reward_exp, proc.values["reward_exp"])
            self.assertAlmostEqual(snap.frame_speed, proc.values["frame_speed"], places=4)
            v1 = proc.values["p1"]
            v2 = proc.values["p2"]
            assert isinstance(v1, dict) and isinstance(v2, dict)
            self.assertEqual(snap.in_match, self._expected_in_match(v1, v2))
            for side_snap, vals in ((snap.p1, v1), (snap.p2, v2)):
                assert side_snap is not None
                self.assertEqual(side_snap.current_hp, max(0, vals["max_hp"] - vals["damage_taken"]))
                self.assertEqual(side_snap.max_hp, vals["max_hp"])
                self.assertEqual(side_snap.damage_taken, vals["damage_taken"])
                self.assertEqual(side_snap.break_cur, vals["break_cur"])
                self.assertEqual(side_snap.break_max, vals["break_max"])
            eng.detach()

    def test_fast_snapshot_tracks_mutations_and_cache_expires(self):
        proc = make_fake_process(seed=31)
        eng = proc.attached_engine()
        snap1 = eng.read_snapshot()
        assert snap1.p1 is not None
        self.assertEqual(snap1.p1.fighter_ptr, proc.addrs["fighter1"])
        # value mutations are visible immediately even through pointer cache
        proc.set_fighter_damage(1, 777)
        proc.set_owner_money(12345)
        snap2 = eng.read_snapshot()
        assert snap2.p1 is not None
        self.assertEqual(snap2.p1.damage_taken, 777)
        self.assertEqual(snap2.money, 12345)
        # pointer swap requires TTL expiry
        proc.set_fighter_ptr_in_slot(1, proc.addrs["fighter2"])
        snap3 = eng.read_snapshot()
        assert snap3.p1 is not None
        self.assertEqual(snap3.p1.fighter_ptr, proc.addrs["fighter1"])  # still cached
        assert eng._fighter_cache is not None
        eng._fighter_cache["time"] = float(eng._fighter_cache["time"]) - 10.0
        snap4 = eng.read_snapshot()
        assert snap4.p1 is not None
        self.assertEqual(snap4.p1.fighter_ptr, proc.addrs["fighter2"])
        eng.detach()

    def test_fast_snapshot_uses_fewer_rpm_calls(self):
        proc = make_fake_process(seed=32)
        eng = proc.attached_engine()
        eng.read_snapshot()  # prime pointer caches
        proc.win32.reset_counters()
        proc.win32.record_reads = True
        full = eng._read_fighters(refresh=True)
        full_reads = proc.win32.rpm_read_calls
        proc.win32.reset_counters()
        fast = eng._read_fighters(refresh=False)
        fast_reads = proc.win32.rpm_read_calls
        self.assertLess(fast_reads, full_reads)
        self.assertGreater(full_reads, 0)
        for side in range(2):
            a, b = full[side], fast[side]
            assert a is not None and b is not None
            self.assertEqual(a.fighter_ptr, b.fighter_ptr)
            self.assertEqual(a.max_hp, b.max_hp)
            self.assertEqual(a.damage_taken, b.damage_taken)
            self.assertEqual(a.break_cur, b.break_cur)
            self.assertEqual(a.active, b.active)
        # include_global=False must be cheaper than full snapshot
        eng.read_snapshot()
        proc.win32.reset_counters()
        eng.read_snapshot(include_global=False)
        fast_snap_reads = proc.win32.rpm_read_calls
        proc.win32.reset_counters()
        eng.read_snapshot(include_global=True)
        full_snap_reads = proc.win32.rpm_read_calls
        self.assertLess(fast_snap_reads, full_snap_reads)
        eng.detach()

    def test_detached_snapshot_is_empty(self):
        proc = make_fake_process(seed=33)
        eng = proc.engine()
        snap = eng.read_snapshot()
        self.assertFalse(snap.attached)
        self.assertIsNone(snap.p1)
        self.assertIsNone(snap.p2)


if __name__ == "__main__":
    unittest.main()
