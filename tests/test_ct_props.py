"""Property tests for Cheat Engine table parity and guard behavior."""

from __future__ import annotations

import re
import sys
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for p in (str(ROOT),):
    if p not in sys.path:
        sys.path.insert(0, p)

import memory_engine as me  # noqa: E402
import verify  # noqa: E402

CT_PATH = ROOT / "DOA6LR_Trainer.ct"


class CTParityPropTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tree = ET.parse(CT_PATH)
        cls.root = cls.tree.getroot()
        cls.text = CT_PATH.read_text(encoding="utf-8")
        cls.lua = cls.root.findtext(".//LuaScript") or ""

    def test_verify_script_all_checks_pass(self):
        results = verify.run_checks()
        failing = [(name, detail) for name, ok, detail in results if not ok]
        self.assertEqual(failing, [])
        self.assertEqual(verify.main(["--quiet"]), 0)

    def test_entry_ids_updated_correctly(self):
        ids = []
        entries = {}
        for entry in self.root.iter("CheatEntry"):
            id_text = entry.findtext("ID")
            if id_text:
                eid = int(id_text)
                ids.append(eid)
                entries[eid] = entry
        self.assertEqual(len(ids), len(set(ids)))
        for removed in (18, 19, 30, 31, 32, 33, 34):
            self.assertNotIn(removed, entries, f"redundant entry {removed} still present")
        self.assertIn(52, entries)
        self.assertIn(1, entries)
        script1 = entries[1].findtext("AssemblerScript") or ""
        self.assertIn("doa6lr_init(true)", script1)
        script52 = entries[52].findtext("AssemblerScript") or ""
        self.assertIn("doa6lr_drain_p2_break()", script52)

    def test_script_calls_resolve_to_lua_functions(self):
        defined = set(re.findall(r"function\s+(doa6lr_[A-Za-z0-9_]+)\s*\(", self.lua))
        called = set()
        for entry in self.root.iter("CheatEntry"):
            script = entry.findtext("AssemblerScript") or ""
            called.update(re.findall(r"\b(doa6lr_[A-Za-z0-9_]+)\s*\(", script))
        self.assertTrue(called)
        self.assertEqual(sorted(called - defined), [])
        self.assertIn("doa6lr_enforce_online_lock", defined)

    def test_lua_rescan_uniqueness_and_scan_range(self):
        self.assertIn("function doa6lr_init(force)", self.lua)
        self.assertIn("if not force and initialized", self.lua)
        self.assertIn("if res.Count ~= 1 then", self.lua)
        self.assertIn("for off = 0x20, 0x54 do", self.lua)
        self.assertIn("function doa6lr_enforce_online_lock", self.lua)
        self.assertIn("doa6lr_enforce_online_lock()", self.lua)
        self.assertIn("tickCount % 4 == 1", self.lua)
        self.assertIn("tickCount % 2 == 0", self.lua)
        self.assertIn("pcall(function()", self.lua)

    def test_online_lock_restores_all_sites(self):
        lua = self.lua
        for token in (
            "DMG_HOOK_DISABLE",
            "BRK_HOOK_DISABLE",
            "INJ_SCOREMUL",
            "INJ_TIMESCALE",
            "INJ_TIMER1",
            "INJ_TIMER2",
            "INJ_CHAL1",
            "INJ_CHAL2",
            "INJ_QUESTWIN",
            "INJ_QUESTSTARS",
        ):
            self.assertIn(token, lua)
        # Orig bytes restored by Lua must match Python canonical/static specs
        hook_hexes = {
            "SCOREMUL": ([0x48, 0x0F, 0xAF, 0x83, 0x60, 0x01, 0x00, 0x00], me._HOOK_CANONICAL["ScoreMul"]),
            "TIMESCALE": ([0x8B, 0x41, 0x10, 0xF3, 0x0F, 0x10, 0x49, 0x14], me._HOOK_CANONICAL["TimeScale"]),
        }
        for key, (vals, py_bytes) in hook_hexes.items():
            self.assertEqual(bytes(vals), py_bytes)
            hex_str = ", ".join(f"0x{b:02X}" for b in vals)
            self.assertIn(hex_str, lua)

    def test_online_guard_in_all_four_annotation_scripts(self):
        self.assertEqual(self.text.count("cmp byte ptr [rcx+8F8], 05"), 4)
        self.assertNotIn("speedhack_setSpeed", self.text)

    def test_all_aob_patterns_present_in_ct(self):
        for name, (pattern, _op_disp) in me.AOBS.items():
            self.assertIn(pattern, self.text, f"AOB {name} missing from CT")

    def test_anti_regression_markers(self):
        self.assertNotIn("compile_aob", (ROOT / "memory_engine.py").read_text(encoding="utf-8"))
        self.assertNotIn("chara_points_sample", (ROOT / "memory_engine.py").read_text(encoding="utf-8"))
        self.assertNotIn("tasklist", (ROOT / "memory_engine.py").read_text(encoding="utf-8"))
        self.assertIn("CreateToolhelp32Snapshot", (ROOT / "memory_engine.py").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
