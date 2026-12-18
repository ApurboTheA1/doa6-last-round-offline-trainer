"""In-memory Win32 process simulator for deterministic engine/GUI property tests.

Implements the exact ctypes call shapes used by memory_engine.Win32Memory:
ReadProcessMemory / WriteProcessMemory / VirtualAllocEx / VirtualFreeEx /
VirtualProtectEx / VirtualQueryEx / EnumProcessModulesEx / GetAsyncKeyState.
"""

from __future__ import annotations

import ctypes
import random
import struct
import sys
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import memory_engine as me  # noqa: E402


def _addr(value) -> int:
    if isinstance(value, ctypes.c_void_p):
        return int(value.value or 0)
    if value is None:
        return 0
    return int(value)


def _set_ref(ref, value: int) -> bool:
    target = getattr(ref, "_obj", ref)
    try:
        target.value = value
        return True
    except Exception:
        return False


class _Segment:
    __slots__ = ("start", "data")

    def __init__(self, start: int, data: bytearray) -> None:
        self.start = start
        self.data = data

    @property
    def end(self) -> int:
        return self.start + len(self.data)


class FakeWin32:
    def __init__(self, base: int = 0x140000000) -> None:
        self.base = base
        self.segments: List[_Segment] = []
        self.running = False
        self.pid = 0
        self.deny_open = False
        self.open_error = 5
        self.modules_base = 0
        self.foreground = 0
        self.keys_down: set = set()
        self.handle_counter = 0
        self.active_handles: set = set()
        self.close_calls = 0
        self.allocations: List[int] = []
        self.frees: List[int] = []
        self._next_alloc = base + 0x10000000
        self.rpm_read_calls = 0
        self.rpm_write_calls = 0
        self.read_log: List[Tuple[int, int]] = []
        self.write_log: List[Tuple[int, bytes]] = []
        self.record_reads = False
        self.write_attempts = 0
        self.fail_write: Optional[Callable[[int, int, bytes], bool]] = None
        self.fail_read: Optional[Callable[[int, int], bool]] = None
        self.protect_calls = 0
        self.k32 = _Kernel32(self)
        self.psapi = _Psapi(self)
        self.u32 = _User32(self)

    # -- raw memory model -------------------------------------------------

    def add_region(self, start: int, data) -> _Segment:
        seg = _Segment(start, bytearray(data))
        self.segments.append(seg)
        self.segments.sort(key=lambda s: s.start)
        return seg

    def find_segment(self, addr: int, size: int = 1) -> Optional[_Segment]:
        for seg in self.segments:
            if seg.start <= addr and addr + size <= seg.end:
                return seg
        return None

    def mem_read(self, addr: int, size: int) -> Optional[bytes]:
        seg = self.find_segment(addr, size)
        if seg is None:
            return None
        off = addr - seg.start
        return bytes(seg.data[off : off + size])

    def mem_write(self, addr: int, data: bytes) -> bool:
        seg = self.find_segment(addr, len(data))
        if seg is None:
            return False
        off = addr - seg.start
        seg.data[off : off + len(data)] = data
        return True

    def write_direct(self, addr: int, data: bytes) -> None:
        if not self.mem_write(addr, bytes(data)):
            raise AssertionError(f"direct write outside any segment: 0x{addr:X} ({len(data)}B)")

    def read_direct(self, addr: int, size: int) -> bytes:
        data = self.mem_read(addr, size)
        if data is None:
            raise AssertionError(f"direct read outside any segment: 0x{addr:X} ({size}B)")
        return data

    def write_u8(self, addr: int, val: int) -> None:
        self.write_direct(addr, struct.pack("<B", val & 0xFF))

    def write_u16(self, addr: int, val: int) -> None:
        self.write_direct(addr, struct.pack("<H", val & 0xFFFF))

    def write_u32(self, addr: int, val: int) -> None:
        self.write_direct(addr, struct.pack("<I", val & 0xFFFFFFFF))

    def write_u64(self, addr: int, val: int) -> None:
        self.write_direct(addr, struct.pack("<Q", val & 0xFFFFFFFFFFFFFFFF))

    def read_u8(self, addr: int) -> int:
        return struct.unpack("<B", self.read_direct(addr, 1))[0]

    def read_u16(self, addr: int) -> int:
        return struct.unpack("<H", self.read_direct(addr, 2))[0]

    def read_u32(self, addr: int) -> int:
        return struct.unpack("<I", self.read_direct(addr, 4))[0]

    def read_u64(self, addr: int) -> int:
        return struct.unpack("<Q", self.read_direct(addr, 8))[0]

    def read_f32(self, addr: int) -> float:
        return struct.unpack("<f", self.read_direct(addr, 4))[0]

    # -- Win32Memory surface ---------------------------------------------

    def find_pid_by_name(self, exe_name: str) -> int:
        return self.pid if self.running else 0

    def foreground_pid(self) -> int:
        return self.foreground

    def reset_counters(self) -> None:
        self.rpm_read_calls = 0
        self.rpm_write_calls = 0
        self.read_log.clear()
        self.write_log.clear()


class _Kernel32:
    def __init__(self, owner: FakeWin32) -> None:
        self.owner = owner

    def OpenProcess(self, access, inherit, pid):
        if self.owner.deny_open or not self.owner.running or pid != self.owner.pid:
            try:
                if hasattr(ctypes, "set_last_error"):
                    ctypes.set_last_error(self.owner.open_error)
            except Exception:
                pass
            return 0
        self.owner.handle_counter += 1
        handle = 0x100 + self.owner.handle_counter
        self.owner.active_handles.add(handle)
        return handle

    def CloseHandle(self, handle):
        self.owner.close_calls += 1
        self.owner.active_handles.discard(handle)
        return True

    def ReadProcessMemory(self, handle, base, buf, size, rw_ref):
        o = self.owner
        o.rpm_read_calls += 1
        addr = _addr(base)
        size = int(size)
        if o.record_reads:
            o.read_log.append((addr, size))
        if o.fail_read and o.fail_read(addr, size):
            _set_ref(rw_ref, 0)
            return False
        data = o.mem_read(addr, size)
        if data is None or len(data) != size:
            _set_ref(rw_ref, 0)
            return False
        if isinstance(buf, int):
            dst = buf
        else:
            dst = ctypes.addressof(buf)
        ctypes.memmove(dst, data, size)
        _set_ref(rw_ref, size)
        return True

    def WriteProcessMemory(self, handle, base, src, size, rw_ref):
        o = self.owner
        o.rpm_write_calls += 1
        addr = _addr(base)
        size = int(size)
        if isinstance(src, (bytes, bytearray)):
            data = bytes(src)[:size]
        else:
            data = ctypes.string_at(src, size)
        attempt = o.write_attempts
        o.write_attempts += 1
        if o.fail_write and o.fail_write(attempt, addr, data):
            _set_ref(rw_ref, 0)
            return False
        if o.record_reads:
            o.write_log.append((addr, data))
        if not o.mem_write(addr, data):
            _set_ref(rw_ref, 0)
            return False
        _set_ref(rw_ref, size)
        return True

    def VirtualAllocEx(self, handle, lpaddr, size, alloc_type, protect):
        o = self.owner
        size = int(size)
        requested = _addr(lpaddr)
        addr = requested
        if not addr or o.find_segment(addr, 1) is not None or o.find_segment(addr, size) is not None:
            addr = (o._next_alloc + 0xFFFF) & ~0xFFFF
        while o.find_segment(addr, size) is not None:
            addr += 0x10000
        o.add_region(addr, b"\x00" * size)
        o.allocations.append(addr)
        o._next_alloc = max(o._next_alloc, addr + size)
        return addr

    def VirtualFreeEx(self, handle, lpaddr, size, free_type):
        o = self.owner
        addr = _addr(lpaddr)
        for idx, seg in enumerate(o.segments):
            if seg.start == addr:
                o.segments.pop(idx)
                o.frees.append(addr)
                return True
        return False

    def VirtualProtectEx(self, handle, lpaddr, size, new_protect, old_ref):
        o = self.owner
        o.protect_calls += 1
        _set_ref(old_ref, 0x20)
        return True

    def VirtualQueryEx(self, handle, lpaddr, mbi_ref, mbi_size):
        o = self.owner
        addr = _addr(lpaddr)
        mbi = getattr(mbi_ref, "_obj", mbi_ref)
        for seg in o.segments:
            if seg.start <= addr < seg.end:
                mbi.BaseAddress = seg.start
                mbi.AllocationBase = seg.start
                mbi.RegionSize = len(seg.data)
                mbi.State = me.MEM_COMMIT
                mbi.Protect = 0x20
                mbi.Type = 0x20000
                return int(mbi_size)
        if 0x10000000 <= addr < 0x800000000000:
            mbi.BaseAddress = addr
            mbi.AllocationBase = 0
            mbi.RegionSize = 0x60000000
            mbi.State = me.MEM_FREE
            mbi.Protect = 0
            mbi.Type = 0
            return int(mbi_size)
        return 0


class _Psapi:
    def __init__(self, owner: FakeWin32) -> None:
        self.owner = owner

    def EnumProcessModulesEx(self, handle, mods, cb, needed_ref, flags):
        o = self.owner
        if not o.modules_base:
            _set_ref(needed_ref, 0)
            return True
        mods[0] = o.modules_base
        _set_ref(needed_ref, 1)
        return True


class _User32:
    def __init__(self, owner: FakeWin32) -> None:
        self.owner = owner

    def GetAsyncKeyState(self, vk):
        return -32768 if self.owner.keys_down and int(vk) in self.owner.keys_down else 0

    def GetForegroundWindow(self):
        return 1 if self.owner.foreground else 0

    def GetWindowThreadProcessId(self, hwnd, pid_ref):
        _set_ref(pid_ref, self.owner.foreground)
        return self.owner.foreground


# Layout offsets inside the fake process's data block
_DATA_OFF = {
    "ptr_owner": 0x0000,
    "ptr_reward": 0x0020,
    "ptr_fmap": 0x0040,
    "ptr_score": 0x0060,
    "ptr_online": 0x0080,
    "ptr_save": 0x00A0,
    "owner_struct": 0x1000,
    "reward_struct": 0x2000,
    "fmap_struct": 0x3000,
    "head_struct": 0x3100,
    "score_struct": 0x4000,
    "online_obj": 0x5000,
    "node1": 0x6000,
    "node2": 0x6200,
    "slot1": 0x6400,
    "slot2": 0x6600,
    "status1": 0x8000,
    "status2": 0x9000,
    "fighter1": 0x10000,
    "fighter2": 0x12000,
    "savedata": 0x70000,
}

_POINTER_AOBS = {
    "OwnerStruct": "ptr_owner",
    "RewardStruct": "ptr_reward",
    "FighterMap": "ptr_fmap",
    "ScoreGlobal": "ptr_score",
    "OnlineLobby": "ptr_online",
}


class FakeProcess:
    def __init__(
        self,
        win32: FakeWin32,
        base: int,
        text_base_va: int,
        text_size: int,
        addrs: Dict[str, int],
        values: Dict[str, object],
        hits_off: Dict[str, int],
    ) -> None:
        self.win32 = win32
        self.base = base
        self.text_base_va = text_base_va
        self.text_size = text_size
        self.addrs = addrs
        self.values = values
        self.hits_off = hits_off

    def engine(self) -> me.DOA6LRMemoryEngine:
        return me.DOA6LRMemoryEngine(win32=self.win32)

    def attached_engine(self) -> me.DOA6LRMemoryEngine:
        eng = self.engine()
        if not eng.attach():
            raise AssertionError(f"fake attach failed: {eng.last_error}")
        return eng

    def set_online_flag(self, flag: int) -> None:
        self.win32.write_u8(self.addrs["online_obj"] + 0x8F8, flag)

    def set_fighter_damage(self, side: int, damage: int) -> None:
        self.win32.write_u32(self.addrs[f"fighter{side}"] + 0x1758, damage)

    def set_fighter_break(self, side: int, cur: int, mx: Optional[int] = None) -> None:
        addr = self.addrs[f"fighter{side}"]
        self.win32.write_u16(addr + 0x580, cur)
        if mx is not None:
            self.win32.write_u16(addr + 0x582, mx)

    def set_fighter_ptr_in_slot(self, side: int, fighter_ptr: int) -> None:
        self.win32.write_u64(self.addrs[f"slot{side}"] + 0x88, fighter_ptr)

    def set_owner_money(self, value: int) -> None:
        self.win32.write_u32(self.addrs["owner"] + 0, value)

    def set_owner_exp(self, value: int) -> None:
        self.win32.write_u32(self.addrs["owner"] + 8, value)

    def set_reward(self, money: int, exp_pts: int) -> None:
        self.win32.write_u32(self.addrs["reward"] + 0x10, money)
        self.win32.write_u32(self.addrs["reward"] + 0x18, exp_pts)

    def set_online_obj_zero(self) -> None:
        self.win32.write_u64(self.addrs["ptr_online"], 0)

    def set_owner_ptr_zero(self) -> None:
        self.win32.write_u64(self.addrs["ptr_owner"], 0)

    def set_save_ptr_zero(self) -> None:
        self.win32.write_u64(self.addrs["ptr_save"], 0)


def make_fake_process(
    seed: int = 0,
    include_aobs: Optional[List[str]] = None,
    save_resolvable: bool = True,
    base: int = 0x140000000,
    online_flag: int = 5,
    pid: Optional[int] = None,
) -> FakeProcess:
    rng = random.Random(seed)
    text_rva = 0x1000
    text_size = 0x20000
    data_size = 0x100000

    header = bytearray(0x1000)
    header[0:2] = b"MZ"
    struct.pack_into("<I", header, 0x3C, 0x80)
    header[0x80:0x84] = b"PE\x00\x00"
    struct.pack_into("<H", header, 0x86, 1)       # NumberOfSections
    struct.pack_into("<H", header, 0x94, 0xE0)    # SizeOfOptionalHeader
    sec_off = 0x80 + 0x18 + 0xE0
    header[sec_off : sec_off + 8] = b".text\x00\x00\x00"
    struct.pack_into("<II", header, sec_off + 8, text_size, text_rva)

    text = bytearray(b"\xCC" * text_size)
    data = bytearray(data_size)

    data_base_va = base + text_rva + text_size
    text_base_va = base + text_rva

    def D(off: int) -> int:
        return data_base_va + off

    addrs = {key: D(off) for key, off in _DATA_OFF.items()}
    addrs["owner"] = D(_DATA_OFF["owner_struct"])
    addrs["reward"] = D(_DATA_OFF["reward_struct"])
    addrs["ptr_owner_var"] = D(_DATA_OFF["ptr_owner"])
    addrs["ptr_reward_var"] = D(_DATA_OFF["ptr_reward"])
    addrs["ptr_fmap_var"] = D(_DATA_OFF["ptr_fmap"])
    addrs["ptr_score_var"] = D(_DATA_OFF["ptr_score"])
    addrs["ptr_online_var"] = D(_DATA_OFF["ptr_online"])
    addrs["ptr_save_var"] = D(_DATA_OFF["ptr_save"])

    included = list(me.AOBS.keys()) if include_aobs is None else [n for n in include_aobs if n in me.AOBS]
    included_set = set(included)
    hits_off: Dict[str, int] = {}

    # 1) place all requested AOB patterns with randomized wildcard bytes
    cursor = 0x100
    for name in me.AOBS:
        if name not in included_set:
            continue
        pat, op_disp = me.AOBS[name]
        tokens = pat.split()
        raw = bytearray(len(tokens))
        for i, tok in enumerate(tokens):
            if tok in ("?", "??", "*"):
                raw[i] = rng.randrange(256)
            else:
                raw[i] = int(tok, 16)
        off = cursor + rng.randrange(0, 0x100)
        cursor += 0x700
        hit_va = text_base_va + off
        if name in _POINTER_AOBS:
            target = addrs[_POINTER_AOBS[name]]
            rel = target - (hit_va + op_disp + 4)
            struct.pack_into("<i", raw, op_disp, rel)
        elif name == "SaveDataCall":
            get_save_off = 0x1E000
            get_save_va = text_base_va + get_save_off
            rel = get_save_va - (hit_va + 5)
            struct.pack_into("<i", raw, 1, rel)
            blob = bytearray(0x60)
            if save_resolvable:
                o = rng.randrange(0x20, 0x55)
                blob[o : o + 3] = b"\x48\x8B\x05"
                rel_ptr = addrs["ptr_save"] - (get_save_va + o + 7)
                struct.pack_into("<i", blob, o + 3, rel_ptr)
            text[get_save_off : get_save_off + 0x60] = blob
        text[off : off + len(raw)] = raw
        hits_off[name] = off

    # 2) overwrite hook/patch sites with their canonical original bytes
    for name in ("ApplyDamage", "BreakHelper", "ScoreMul", "TimeScale"):
        if name in hits_off:
            orig = me._HOOK_CANONICAL[name]
            off = hits_off[name]
            text[off : off + len(orig)] = orig
    for spec in me._STATIC_PATCH_SPECS.values():
        for attr, orig, _repl in spec:
            sym = me._PATCH_ATTR_SYMBOLS[attr]
            if sym in hits_off:
                start = hits_off[sym] + me.AOBS[sym][1]
                text[start : start + len(orig)] = orig

    # 3) data structures: pointer graph + randomized telemetry values
    def gen_fighter() -> Dict[str, int]:
        max_hp = rng.randrange(100, 1000)
        brk_max = rng.randrange(1, 300)
        return {
            "damage_mode": rng.randrange(0, 4),
            "max_hp": max_hp,
            "damage_taken": rng.randrange(0, max_hp),
            "active": rng.randrange(0, 2),
            "dmg_active": rng.randrange(0, 2),
            "break_cur": rng.randrange(0, brk_max + 1),
            "break_max": brk_max,
            "status_active": rng.randrange(0, 2),
        }

    values: Dict[str, object] = {
        "money": rng.randrange(0, 999999999),
        "owner_exp": rng.randrange(0, 999999999),
        "reward_money": rng.randrange(0, 999999999),
        "reward_exp": rng.randrange(0, 999999999),
        "frame_speed": rng.choice([0.5, 1.0, 1.25, 1.5, 2.0]),
        "online_flag": online_flag,
        "p1": gen_fighter(),
        "p2": gen_fighter(),
        "cp_before": [rng.randrange(0, 9999999) for _ in range(35)],
        "p1_extra_qword": rng.getrandbits(63) | 1,
        "p2_extra_qword": rng.getrandbits(63) | 1,
    }

    # pointer variables point at their structures
    ptr_map = {
        "ptr_owner": "owner_struct",
        "ptr_reward": "reward_struct",
        "ptr_fmap": "fmap_struct",
        "ptr_score": "score_struct",
        "ptr_online": "online_obj",
        "ptr_save": "savedata",
    }
    for ptr_key, struct_key in ptr_map.items():
        struct.pack_into("<Q", data, _DATA_OFF[ptr_key], D(_DATA_OFF[struct_key]))

    struct.pack_into("<I", data, _DATA_OFF["owner_struct"] + 0x00, int(values["money"]))
    struct.pack_into("<I", data, _DATA_OFF["owner_struct"] + 0x08, int(values["owner_exp"]))
    struct.pack_into("<I", data, _DATA_OFF["reward_struct"] + 0x10, int(values["reward_money"]))
    struct.pack_into("<I", data, _DATA_OFF["reward_struct"] + 0x18, int(values["reward_exp"]))
    struct.pack_into("<f", data, _DATA_OFF["score_struct"] + 0x560, float(values["frame_speed"]))
    data[_DATA_OFF["online_obj"] + 0x8F8] = int(values["online_flag"]) & 0xFF

    struct.pack_into("<Q", data, _DATA_OFF["fmap_struct"], D(_DATA_OFF["head_struct"]))
    struct.pack_into("<Q", data, _DATA_OFF["head_struct"] + 0x00, D(_DATA_OFF["node1"]))
    struct.pack_into("<Q", data, _DATA_OFF["head_struct"] + 0x10, D(_DATA_OFF["node2"]))

    def write_node(node_off: int, key: int, slot_off: int) -> None:
        # Random nonzero padding bytes expose the historic struct-layout bug if regressed.
        data[node_off + 0x19] = 0
        for i in range(0x1A, 0x20):
            data[node_off + i] = rng.randrange(1, 256)
        data[node_off + 0x20] = key & 0xFF
        for i in range(0x21, 0x28):
            data[node_off + i] = rng.randrange(1, 256)
        struct.pack_into("<Q", data, node_off + 0x28, D(slot_off))

    write_node(_DATA_OFF["node1"], 0, _DATA_OFF["slot1"])
    write_node(_DATA_OFF["node2"], 1, _DATA_OFF["slot2"])

    struct.pack_into("<Q", data, _DATA_OFF["slot1"] + 0x88, D(_DATA_OFF["fighter1"]))
    struct.pack_into("<Q", data, _DATA_OFF["slot2"] + 0x88, D(_DATA_OFF["fighter2"]))

    def write_fighter(side: int, fighter_off: int, status_off: int, extra_off: int) -> None:
        vals = values[f"p{side}"]
        assert isinstance(vals, dict)
        extra = values[f"p{side}_extra_qword"]
        struct.pack_into("<HH", data, fighter_off + 0x580, vals["break_cur"], vals["break_max"])
        struct.pack_into("<Q", data, fighter_off + 0x5B4, int(extra))
        struct.pack_into("<Q", data, fighter_off + 0xDF0, D(status_off))
        struct.pack_into(
            "<IIIB",
            data,
            fighter_off + 0x1750,
            vals["damage_mode"],
            vals["max_hp"],
            vals["damage_taken"],
            vals["dmg_active"],
        )
        data[status_off + 0x3F0] = vals["status_active"]

    write_fighter(1, _DATA_OFF["fighter1"], _DATA_OFF["status1"], 0)
    write_fighter(2, _DATA_OFF["fighter2"], _DATA_OFF["status2"], 0)

    for idx, cp in enumerate(values["cp_before"]):
        assert isinstance(cp, int)
        struct.pack_into("<I", data, _DATA_OFF["savedata"] + 0x5EDC + idx * 4, cp)

    main = bytearray(header) + text + data
    win32 = FakeWin32(base=base)
    win32.add_region(base, main)
    win32.running = True
    win32.pid = pid if pid is not None else rng.randrange(1000, 99999)
    win32.modules_base = base
    win32.foreground = win32.pid
    win32._next_alloc = base + 0x20000000

    return FakeProcess(win32, base, text_base_va, text_size, addrs, values, hits_off)
