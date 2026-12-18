#!/usr/bin/env python3
"""Stdlib-only parity and integrity verification for doa6lr-trainer.

Checks:
  * Python modules byte-compile cleanly.
  * Cheat Engine table parses as XML with unique entry IDs.
  * Every AOB pattern in memory_engine.AOBS appears verbatim in the CT (and vice versa).
  * Static-patch and hook original/replacement bytes match between Python and CT.
  * Online-guard offsets/checks exist on both sides.
  * FEATURE_REQUIREMENTS reference real symbol names.
  * AsmBuilder fixups, AOB scanning, and patch byte-length invariants hold.
"""

from __future__ import annotations

import py_compile
import re
import struct
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import List, Optional, Tuple

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import memory_engine  # noqa: E402


def _norm_pattern(pattern: str) -> str:
    return " ".join(pattern.upper().split())


def _hex_bytes(data: bytes) -> str:
    return " ".join(f"{b:02X}" for b in data)


def _read_source(name: str) -> str:
    return (ROOT / name).read_text(encoding="utf-8")


def check_compile() -> str:
    for name in ("memory_engine.py", "doa6lr_trainer.py", "verify.py"):
        py_compile.compile(str(ROOT / name), doraise=True)
    return "3 modules compiled"


def check_ct_xml() -> str:
    tree = ET.parse(ROOT / "DOA6LR_Trainer.ct")
    root = tree.getroot()
    if root.tag != "CheatTable":
        raise AssertionError(f"unexpected root tag {root.tag!r}")
    ids: List[str] = []
    for entry in root.iter("CheatEntry"):
        id_node = entry.find("ID")
        if id_node is not None and id_node.text:
            ids.append(id_node.text.strip())
    if not ids:
        raise AssertionError("Cheat table has no entries")
    dups = sorted({i for i in ids if ids.count(i) > 1})
    if dups:
        raise AssertionError(f"duplicate CheatEntry IDs: {dups}")
    if root.find(".//LuaScript") is None or not root.findtext(".//LuaScript"):
        raise AssertionError("embedded LuaScript missing")
    return f"{len(ids)} entries, {len(set(ids))} unique IDs"


def _ct_scan_patterns(ct_text: str) -> List[str]:
    patterns = [m.group(1).strip() for m in re.finditer(r"aobscanmodule\([^,]+,[^,]+,\s*([^)]+)\)", ct_text)]
    patterns.extend(m.group(1).strip() for m in re.finditer(r'aob_first\("([^"]+)"\)', ct_text))
    return sorted(_norm_pattern(p) for p in patterns)


def check_aob_parity() -> str:
    ct_text = _read_source("DOA6LR_Trainer.ct")
    ct_patterns = _ct_scan_patterns(ct_text)
    py_patterns = sorted(_norm_pattern(pat) for pat, _ in memory_engine.AOBS.values())
    if ct_patterns != py_patterns:
        only_py = [p for p in py_patterns if p not in ct_patterns]
        only_ct = [p for p in ct_patterns if p not in py_patterns]
        raise AssertionError(f"AOB mismatch. Python-only={only_py} CT-only={only_ct}")
    return f"{len(py_patterns)} AOB patterns identical"


def check_byte_parity() -> str:
    ct_upper = _read_source("DOA6LR_Trainer.ct").upper()
    for name, entries in memory_engine._STATIC_PATCH_SPECS.items():
        for attr, orig, repl in entries:
            if len(orig) != len(repl):
                raise AssertionError(f"{name}:{attr} orig/repl length mismatch")
            if _hex_bytes(orig) not in ct_upper:
                raise AssertionError(f"{name}:{attr} original bytes {_hex_bytes(orig)} missing from CT")
            if _hex_bytes(repl) not in ct_upper:
                raise AssertionError(f"{name}:{attr} replacement bytes {_hex_bytes(repl)} missing from CT")
    for name, orig in memory_engine._HOOK_CANONICAL.items():
        if _hex_bytes(orig) not in ct_upper:
            raise AssertionError(f"hook {name} canonical bytes {_hex_bytes(orig)} missing from CT")
    return "static patches + 4 hook originals present in CT"


WILDCARDS = {"?", "??", "*"}


def check_patch_site_semantics() -> str:
    for name, entries in memory_engine._STATIC_PATCH_SPECS.items():
        for attr, orig, _repl in entries:
            sym = memory_engine._PATCH_ATTR_SYMBOLS[attr]
            pattern, op_disp = memory_engine.AOBS[sym]
            tokens = pattern.split()
            if op_disp + len(orig) > len(tokens):
                raise AssertionError(f"{name}:{attr} patch site exceeds AOB length")
            for i, byte in enumerate(orig):
                tok = tokens[op_disp + i]
                if tok not in WILDCARDS and int(tok, 16) != byte:
                    raise AssertionError(
                        f"{name}:{attr} fixed token {tok} at {op_disp + i} != orig byte {byte:02X}"
                    )
    for name in ("ApplyDamage", "BreakHelper", "ScoreMul", "TimeScale"):
        pattern, op_disp = memory_engine.AOBS[name]
        tokens = pattern.split()
        orig = memory_engine._HOOK_CANONICAL[name]
        if op_disp + len(orig) > len(tokens):
            raise AssertionError(f"hook {name} canonical bytes exceed AOB length")
        for i, byte in enumerate(orig):
            tok = tokens[op_disp + i]
            if tok not in WILDCARDS and int(tok, 16) != byte:
                raise AssertionError(f"hook {name} fixed token {tok} != orig byte {byte:02X}")
    return "patch/hook sites align with AOB layouts"


def check_offsets_and_guard() -> str:
    py_src = _read_source("memory_engine.py")
    ct_text = _read_source("DOA6LR_Trainer.ct")
    hook_guard_count = ct_text.count("cmp byte ptr [rcx+8F8], 05")
    if hook_guard_count < 4:
        raise AssertionError(f"expected online guard in 4 CT hooks, found {hook_guard_count}")
    if "doa6lr_enforce_online_lock" not in ct_text:
        raise AssertionError("CT online-lock enforcement missing")
    if "\\x80\\xB9\\xF8\\x08\\x00\\x00\\x05" not in py_src:
        raise AssertionError("Python in-cave online guard opcode missing")
    required_python = ("0x8F8", "0x580", "0x582", "0x1750", "0x1754", "0x1758", "0x175C", "0x5EDC", "0x5B4")
    required_ct = ("8F8", "580", "582", "1750", "1754", "1758", "5EDC", "5B4")
    for token in required_python:
        if token not in py_src:
            raise AssertionError(f"offset {token} missing from Python engine")
    for token in required_ct:
        if token not in ct_text:
            raise AssertionError(f"offset {token} missing from Cheat Table")
    if "speedhack_setSpeed" in ct_text:
        raise AssertionError("conflicting CE native speedhack entries still present")
    if ct_text.count("doa6lr_drain_p2_break") < 2:
        raise AssertionError("CT Drain P2 Break entry is not wired up")
    if "compile_aob" in py_src or "chara_points_sample" in py_src:
        raise AssertionError("dead code still present in memory_engine.py")
    return f"guard count={hook_guard_count}, offsets synced"


def check_feature_requirements() -> str:
    gui_src = _read_source("doa6lr_trainer.py")
    block = gui_src.split("FEATURE_REQUIREMENTS", 1)[1].split("}", 1)[0]
    groups = re.findall(r":\s*\(([^)]*)\)", block)
    known = set(memory_engine.AOBS) | {"SaveData"}
    names = []
    for group in groups:
        names.extend(re.findall(r'"([A-Za-z0-9_]+)"', group))
    if not names:
        raise AssertionError("could not parse FEATURE_REQUIREMENTS")
    unknown = sorted({n for n in names if n not in known})
    if unknown:
        raise AssertionError(f"FEATURE_REQUIREMENTS reference unknown symbols: {unknown}")
    return f"{len(names)} symbol references valid"


def check_node_header_layout() -> str:
    size = memory_engine._NODE_HEADER.size
    if size != 23:
        raise AssertionError(f"_NODE_HEADER size is {size}, expected 23")
    raw = bytearray(23)
    raw[0] = 0  # +0x19 is_nil
    raw[7] = 1  # +0x20 key
    struct.pack_into("<Q", raw, 15, 0x1122334455667788)  # +0x28 slot
    is_nil, key, slot = memory_engine._NODE_HEADER.unpack(bytes(raw))
    if (is_nil, key, slot) != (0, 1, 0x1122334455667788):
        raise AssertionError("_NODE_HEADER offsets do not map to +0x19/+0x20/+0x28")
    return "offsets +0x19/+0x20/+0x28 verified"


def check_scanner_asm_invariants() -> str:
    me = memory_engine
    pattern = "48 8B 05 ?? ?? ?? ?? C3"
    haystack = bytearray(b"\x90" * 40)
    # Place the pattern with wildcard bytes filled in at offset 16,
    # and make sure the anchor is not duplicated elsewhere.
    embedded = b"\x48\x8B\x05\x11\x22\x33\x44\xC3"
    haystack[16 : 16 + len(embedded)] = embedded
    if me.find_aob_unique(haystack, "Test", pattern) != 16:
        raise AssertionError("find_aob_unique did not locate synthetic pattern")
    dup = bytearray(haystack)
    dup[4 : 4 + len(embedded)] = embedded
    try:
        me.find_aob_unique(dup, "Dup", pattern)
        raise AssertionError("find_aob_unique failed to reject duplicate match")
    except RuntimeError:
        pass

    asm = me.AsmBuilder(0x10000000)
    asm.emit(b"\x90")
    asm.jcc_short(0x74, "end")
    asm.emit(b"\x90" * 10)
    asm.label("end")
    asm.rip_mem_op(b"\x48\x8B\x0D", 0x10000100)
    asm.jmp_near("end")
    code = asm.finalize()
    if code[1] != 0x74 or struct.unpack_from("<b", code, 2)[0] != 10:
        raise AssertionError("AsmBuilder rel8 fixup incorrect")
    disp = struct.unpack_from("<i", code, 16)[0]
    if disp != 0x10000100 - (0x10000000 + 20):
        raise AssertionError("AsmBuilder rip_mem_op disp32 incorrect")
    rel32 = struct.unpack_from("<i", code, 21)[0]
    if rel32 != 13 - 25:
        raise AssertionError("AsmBuilder jmp_near rel32 incorrect")
    return "scanner + AsmBuilder fixups verified"


CHECKS = (
    ("compile", check_compile),
    ("ct_xml", check_ct_xml),
    ("aob_parity", check_aob_parity),
    ("byte_parity", check_byte_parity),
    ("patch_sites", check_patch_site_semantics),
    ("offsets_guard", check_offsets_and_guard),
    ("feature_symbols", check_feature_requirements),
    ("node_header", check_node_header_layout),
    ("scanner_asm", check_scanner_asm_invariants),
)


def run_checks() -> List[Tuple[str, bool, str]]:
    results: List[Tuple[str, bool, str]] = []
    for name, fn in CHECKS:
        try:
            results.append((name, True, fn()))
        except Exception as exc:
            results.append((name, False, f"{type(exc).__name__}: {exc}"))
    return results


def main(argv: Optional[List[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    quiet = "--quiet" in args
    results = run_checks()
    failed = 0
    for name, ok, detail in results:
        status = "PASS" if ok else "FAIL"
        if not ok:
            failed += 1
        if not quiet or not ok:
            print(f"[{status}] {name}: {detail}")
    if failed:
        print(f"{failed}/{len(results)} checks failed")
    elif not quiet:
        print(f"All {len(results)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
