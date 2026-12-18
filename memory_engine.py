"""
Win32 memory engine, fast anchored AOB resolver, and x64 code-cave manager
for Dead or Alive 6 Last Round (DOA6LR.exe).

Offline / single-player only: continuously verifies the game's online
match state flag and refuses to enable or maintain cheats online.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import functools
import struct
import time
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Tuple


# Win32 constants
PROCESS_ALL_ACCESS_NEEDED = (
    0x0008  # PROCESS_VM_OPERATION
    | 0x0010  # PROCESS_VM_READ
    | 0x0020  # PROCESS_VM_WRITE
    | 0x0400  # PROCESS_QUERY_INFORMATION
)
MEM_COMMIT = 0x1000
MEM_RESERVE = 0x2000
MEM_RELEASE = 0x8000
MEM_FREE = 0x10000
PAGE_EXECUTE_READWRITE = 0x40
LIST_MODULES_ALL = 0x03
TH32CS_SNAPPROCESS = 0x00000002
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
MAX_PATH = 260

# Precompiled binary structs
_U8 = struct.Struct("<B")
_U16 = struct.Struct("<H")
_U32 = struct.Struct("<I")
_U64 = struct.Struct("<Q")
_I32 = struct.Struct("<i")
_F32 = struct.Struct("<f")
_PAIR_U64_SKIP8 = struct.Struct("<Q8xQ")
_NODE_HEADER = struct.Struct("<B6xB7xQ")        # +0x19 is_nil (1B), skip 6B, +0x20 key (1B), skip 7B, +0x28 slot (8B)
_FIGHTER_BREAK = struct.Struct("<HH")           # +0x580 break_cur (2B), +0x582 break_max (2B)
_FIGHTER_HEALTH = struct.Struct("<IIIB")        # +0x1750 mode (4B), +0x1754 max_hp (4B), +0x1758 dmg (4B), +0x175C active (1B)
_OWNER_ECO = struct.Struct("<I4xI")             # +0x00 money (4B), skip 4B, +0x08 owner_exp (4B)
_REWARD_ECO = struct.Struct("<I4xI")            # +0x10 reward_money (4B), skip 4B, +0x18 reward_exp (4B)

# One contiguous fighter read covers break gauge, status pointer, and health block.
_FIGHTER_BLOCK_BASE = 0x580
_FIGHTER_BLOCK_OFF_STATUS_PTR = 0xDF0 - _FIGHTER_BLOCK_BASE
_FIGHTER_BLOCK_OFF_HEALTH = 0x1750 - _FIGHTER_BLOCK_BASE
_FIGHTER_BLOCK_SIZE = _FIGHTER_HEALTH.size + _FIGHTER_BLOCK_OFF_HEALTH
_FIGHTER_STATUS_ACTIVE_OFF = 0x3F0
_FIGHTER_CACHE_TTL = 2.0
_PTR_CACHE_TTL = 2.0


class MEMORY_BASIC_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BaseAddress", ctypes.c_uint64),
        ("AllocationBase", ctypes.c_uint64),
        ("AllocationProtect", wt.DWORD),
        ("PartitionId", wt.WORD),
        ("Reserved1", wt.WORD),
        ("RegionSize", ctypes.c_uint64),
        ("State", wt.DWORD),
        ("Protect", wt.DWORD),
        ("Type", wt.DWORD),
    ]


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wt.DWORD),
        ("cntUsage", wt.DWORD),
        ("th32ProcessID", wt.DWORD),
        ("th32DefaultHeapID", ctypes.c_void_p),
        ("th32ModuleID", wt.DWORD),
        ("cntThreads", wt.DWORD),
        ("th32ParentProcessID", wt.DWORD),
        ("pcPriClassBase", wt.LONG),
        ("dwFlags", wt.DWORD),
        ("szExeFile", wt.WCHAR * MAX_PATH),
    ]


class Win32Memory:
    """Thin ctypes wrapper around Win32 process & memory operations."""

    def __init__(self) -> None:
        self.k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self.psapi = ctypes.WinDLL("psapi", use_last_error=True)
        self.u32 = ctypes.WinDLL("user32", use_last_error=True)

        self.k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
        self.k32.OpenProcess.restype = wt.HANDLE
        self.k32.CloseHandle.argtypes = [wt.HANDLE]
        self.k32.CloseHandle.restype = wt.BOOL
        self.k32.CreateToolhelp32Snapshot.argtypes = [wt.DWORD, wt.DWORD]
        self.k32.CreateToolhelp32Snapshot.restype = wt.HANDLE
        self.k32.Process32FirstW.argtypes = [wt.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
        self.k32.Process32FirstW.restype = wt.BOOL
        self.k32.Process32NextW.argtypes = [wt.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
        self.k32.Process32NextW.restype = wt.BOOL
        self.k32.ReadProcessMemory.argtypes = [
            wt.HANDLE,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_size_t,
            ctypes.POINTER(ctypes.c_size_t),
        ]
        self.k32.ReadProcessMemory.restype = wt.BOOL
        self.k32.WriteProcessMemory.argtypes = [
            wt.HANDLE,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_size_t,
            ctypes.POINTER(ctypes.c_size_t),
        ]
        self.k32.WriteProcessMemory.restype = wt.BOOL
        self.k32.VirtualAllocEx.argtypes = [
            wt.HANDLE,
            ctypes.c_void_p,
            ctypes.c_size_t,
            wt.DWORD,
            wt.DWORD,
        ]
        self.k32.VirtualAllocEx.restype = ctypes.c_uint64
        self.k32.VirtualFreeEx.argtypes = [
            wt.HANDLE,
            ctypes.c_void_p,
            ctypes.c_size_t,
            wt.DWORD,
        ]
        self.k32.VirtualFreeEx.restype = wt.BOOL
        self.k32.VirtualProtectEx.argtypes = [
            wt.HANDLE,
            ctypes.c_void_p,
            ctypes.c_size_t,
            wt.DWORD,
            ctypes.POINTER(wt.DWORD),
        ]
        self.k32.VirtualProtectEx.restype = wt.BOOL
        self.k32.VirtualQueryEx.argtypes = [
            wt.HANDLE,
            ctypes.c_void_p,
            ctypes.POINTER(MEMORY_BASIC_INFORMATION),
            ctypes.c_size_t,
        ]
        self.k32.VirtualQueryEx.restype = ctypes.c_size_t
        self.psapi.EnumProcessModulesEx.argtypes = [
            wt.HANDLE,
            ctypes.POINTER(wt.HMODULE),
            wt.DWORD,
            ctypes.POINTER(wt.DWORD),
            wt.DWORD,
        ]
        self.psapi.EnumProcessModulesEx.restype = wt.BOOL
        self.u32.GetAsyncKeyState.argtypes = [ctypes.c_int]
        self.u32.GetAsyncKeyState.restype = ctypes.c_short
        self.u32.GetForegroundWindow.argtypes = []
        self.u32.GetForegroundWindow.restype = wt.HWND
        self.u32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
        self.u32.GetWindowThreadProcessId.restype = wt.DWORD

    def foreground_pid(self) -> int:
        hwnd = self.u32.GetForegroundWindow()
        if not hwnd:
            return 0
        pid = wt.DWORD()
        self.u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return int(pid.value)

    def find_pid_by_name(self, exe_name: str) -> int:
        """Resolve PID natively via Toolhelp32 without spawning external processes."""
        snap = self.k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        if not snap or snap == INVALID_HANDLE_VALUE:
            return 0
        target = exe_name.lower()
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        try:
            if not self.k32.Process32FirstW(snap, ctypes.byref(entry)):
                return 0
            while True:
                if entry.szExeFile.lower() == target:
                    return int(entry.th32ProcessID)
                if not self.k32.Process32NextW(snap, ctypes.byref(entry)):
                    break
        finally:
            self.k32.CloseHandle(snap)
        return 0


class AsmBuilder:
    """Minimal deterministic x64 machine-code assembler with label & RIP fixups."""

    def __init__(self, base_va: int) -> None:
        self.base_va = base_va
        self.buf = bytearray()
        self.labels: Dict[str, int] = {}
        self._rel8_fixups: List[Tuple[int, str]] = []
        self._rel32_fixups: List[Tuple[int, int, object, bool]] = []

    def label(self, name: str) -> None:
        self.labels[name] = len(self.buf)

    def emit(self, raw: bytes) -> None:
        self.buf.extend(raw)

    def jcc_short(self, opcode: int, target: str) -> None:
        self.buf.append(opcode)
        self._rel8_fixups.append((len(self.buf), target))
        self.buf.append(0)

    def jcc_near(self, short_opcode: int, target: str) -> None:
        self.buf.append(0x0F)
        self.buf.append(short_opcode + 0x10)
        rel_off = len(self.buf)
        self.buf.extend(b"\x00\x00\x00\x00")
        self._rel32_fixups.append((rel_off, len(self.buf), target, True))

    def jmp_short(self, target: str) -> None:
        self.jcc_short(0xEB, target)

    def jmp_near(self, target: str) -> None:
        self.buf.append(0xE9)
        rel_off = len(self.buf)
        self.buf.extend(b"\x00\x00\x00\x00")
        self._rel32_fixups.append((rel_off, len(self.buf), target, True))

    def jmp_abs_rel32(self, target_va: int) -> None:
        self.buf.append(0xE9)
        rel_off = len(self.buf)
        self.buf.extend(b"\x00\x00\x00\x00")
        self._rel32_fixups.append((rel_off, len(self.buf), target_va, False))

    def rip_mem_op(self, prefix: bytes, target_va: int, trailing: bytes = b"") -> None:
        """Emit instruction whose disp32 is relative to end of full instruction."""
        self.buf.extend(prefix)
        rel_off = len(self.buf)
        self.buf.extend(b"\x00\x00\x00\x00")
        self.buf.extend(trailing)
        self._rel32_fixups.append((rel_off, len(self.buf), target_va, False))

    def finalize(self) -> bytes:
        for off, lbl in self._rel8_fixups:
            if lbl not in self.labels:
                raise KeyError(f"Unknown label {lbl!r}")
            rel = self.labels[lbl] - (off + 1)
            if not (-128 <= rel <= 127):
                raise ValueError(f"Short jump to {lbl!r} out of range: {rel}")
            struct.pack_into("<b", self.buf, off, rel)

        for rel_off, end_off, target, is_lbl in self._rel32_fixups:
            t_va = (self.base_va + self.labels[str(target)]) if is_lbl else int(target)
            rel = t_va - (self.base_va + end_off)
            if not (-0x80000000 <= rel <= 0x7FFFFFFF):
                raise ValueError(f"rel32 out of ±2GB range: 0x{rel:X}")
            _I32.pack_into(self.buf, rel_off, rel)

        return bytes(self.buf)


@functools.lru_cache(maxsize=128)
def _prepare_aob(pattern: str) -> Tuple[int, bytes, int, List[Tuple[int, int]]]:
    """Extract the longest fixed byte anchor plus remaining (offset, byte) checks."""
    tokens = pattern.strip().split()
    total_len = len(tokens)
    fixed: List[Optional[int]] = [None if t in ("?", "??", "*") else int(t, 16) for t in tokens]

    best_start, best_len = 0, 0
    cur_start, cur_len = 0, 0
    for i, val in enumerate(fixed):
        if val is not None:
            if cur_len == 0:
                cur_start = i
            cur_len += 1
            if cur_len > best_len:
                best_start, best_len = cur_start, cur_len
        else:
            cur_len = 0

    if best_len == 0:
        raise ValueError(f"AOB pattern has no fixed bytes: {pattern!r}")

    anchor = bytes(fixed[best_start + j] for j in range(best_len))  # type: ignore[misc]
    checks = [
        (i, val)
        for i, val in enumerate(fixed)
        if val is not None and not (best_start <= i < best_start + best_len)
    ]
    return total_len, anchor, best_start, checks


def find_aob_unique(haystack: bytes | bytearray, name: str, pattern: str) -> int:
    """Locate a single unique AOB match using C-level literal anchor search."""
    pat_len, anchor, anchor_off, checks = _prepare_aob(pattern)
    end_limit = len(haystack) - pat_len
    found_off: Optional[int] = None
    pos = anchor_off

    while True:
        hit = haystack.find(anchor, pos)
        if hit == -1:
            break
        cand = hit - anchor_off
        if 0 <= cand <= end_limit:
            if all(haystack[cand + off] == val for off, val in checks):
                if found_off is not None:
                    raise RuntimeError(f"AOB signature '{name}' matched multiple locations.")
                found_off = cand
        pos = hit + 1

    if found_off is None:
        raise RuntimeError(f"AOB signature '{name}' not found in live DOA6LR.exe.")
    return found_off


def parse_rel32(buf: bytes | bytearray, offset: int) -> int:
    return _I32.unpack_from(buf, offset)[0]


@dataclass
class ResolvedSymbols:
    base: int
    text_va: int
    text_size: int
    owner_ptr_va: int
    reward_ptr_va: int
    save_data_ptr_va: int
    fighter_map_ptr_va: int
    score_global_ptr_va: int
    online_obj_ptr_va: int
    apply_dmg_va: int
    break_helper_va: int
    score_mul_va: int
    timescale_va: int
    timer1_patch_va: int
    timer2_patch_va: int
    chal1_patch_va: int
    chal2_patch_va: int
    quest_win_patch_va: int
    quest_stars_patch_va: int
    missing: Tuple[str, ...] = ()


@dataclass
class FighterSnapshot:
    fighter_ptr: int
    damage_taken: int
    max_hp: int
    break_cur: int
    break_max: int
    damage_mode: int
    active: int
    dmg_active: int = 0

    @property
    def current_hp(self) -> int:
        return max(0, self.max_hp - self.damage_taken)


@dataclass
class GameSnapshot:
    attached: bool = False
    pid: int = 0
    offline: bool = True
    online_flag: int = 255
    in_match: bool = False
    money: int = 0
    owner_exp: int = 0
    reward_money: int = 0
    reward_exp: int = 0
    frame_speed: float = 1.0
    live_score: int = 0
    p1: Optional[FighterSnapshot] = None
    p2: Optional[FighterSnapshot] = None


# Shared config layout inside our 4KB near-cave page (starting at offset 0x000)
CFG_P1_INF_HP = 0x00       # u32
CFG_P2_OHKO = 0x04         # u32
CFG_P1_MAX_BRK = 0x08      # u32
CFG_P2_EMPTY_BRK = 0x0C    # u32
CFG_SCORE_MULT = 0x10      # u32
CFG_SCORE_MAX_MODE = 0x14  # u32
CFG_SPEED_ENABLED = 0x18   # u32
CFG_SPEED_SCALE = 0x1C     # f32
CFG_SCORE_TASK_PTR = 0x20  # u64
CFG_ONLINE_OBJ_PTR = 0x28  # u64
CFG_FIGHTER_MAP_PTR = 0x30 # u64

CAVE_APPLY_DMG_OFF = 0x100
CAVE_BREAK_HELPER_OFF = 0x300
CAVE_SCORE_MUL_OFF = 0x500
CAVE_TIMESCALE_OFF = 0x700


AOBS = {
    "OwnerStruct": ("48 8B 05 ?? ?? ?? ?? 48 83 C4 38 C3 48 8D 0D 30", 3),
    "RewardStruct": ("48 8B 05 ?? ?? ?? ?? 8B 40 10 48 83 C4 28", 3),
    "FighterMap": ("48 8B 05 ?? ?? ?? ?? 48 85 C0 75 22 48 89 37 48", 3),
    "ScoreGlobal": ("48 8B 05 ?? ?? ?? ?? 8B 90 10 05 00 00 33 C0 89 54 24 38 83 7C 84 38 00 75 27", 3),
    "OnlineLobby": ("48 8B 05 ?? ?? ?? ?? 48 85 C0 74 11 0F B6 80 F8 08 00 00 3C 01 0F 94 C0 48 83 C4 28 C3 B0 FF", 3),
    "SaveDataCall": ("E8 ?? ?? ?? ?? 48 8B 0D ?? ?? ?? ?? 44 8B C3 48 83 C1 78 BA 5E F5 4B 4F 48 8B F8 E8 ?? ?? ?? ?? 48 98 48 83 F8 64", 1),
    # Wildcarded at patched bytes so re-attaching succeeds even if orphaned hooks/patches remain
    "ApplyDamage": ("?? ?? ?? ?? ?? ?? ?? 44 3B F0 41 0F 9D C4 43 8D 0C 3E 3B C8 89 4E 20 0F 9D 45 67 7C 05 89 46 20 8B C8 85 C9 79 05 89 56 20 8B CA 83 7E 18 02", 0),
    "BreakHelper": ("?? ?? ?? ?? ?? ?? ?? 66 89 3B 74 0C 66 85 FF 75 07 0F B7 43 02 66", 0),
    "ScoreMul": ("?? ?? ?? ?? ?? ?? ?? ?? 48 C7 83 60 01 00 00 00 00 00 00 48 01 83 68 01 00 00 48 83", 0),
    "TimeScale": ("?? ?? ?? ?? ?? ?? ?? ?? F3 48 0F 2A C0 F3 0F 5E C8 F3 0F 58 8B 70 01 00 00", 0),
    "Timer1": ("F3 0F 5E C1 F3 0F 59 41 14 F3 0F 58 45 08 ?? ?? ?? ?? ?? 0F B6 87 20 02", 0x0E),
    "Timer2": ("F3 0F 5E C1 F3 0F 59 41 14 F3 0F 58 46 08 ?? ?? ?? ?? ?? 0F B6 87 20 02", 0x0E),
    "Challenge1": ("24 01 00 00 ?? ?? ?? EB 4F 83 F9 01 75 37 44 88 7C 24", 0x04),
    "Challenge2": ("24 01 00 00 ?? ?? ?? EB 02 32 C0 4C 8D 5C 24 60 49 8B", 0x04),
    "QuestWin": ("0F B6 4E 58 48 8B 45 48 ?? ?? ?? ?? ?? ?? 44 8B 46 38 48 8B 4D F0", 0x08),
    "QuestStars": ("88 5D 50 48 8B 0F 48 8B 01 48 8B 50 28 49 3B D4 0F 85 ?? ?? ?? ?? 0F B6 81 ?? 01 00 00 88 45 51", 0x16),
}

# Declarative table for inline byte-replacement cheats:
# patch_name -> ((ResolvedSymbols_attr, original_bytes, replacement_bytes), ...)
_STATIC_PATCH_SPECS: Dict[str, Tuple[Tuple[str, bytes, bytes], ...]] = {
    "freeze_timer": (
        ("timer1_patch_va", b"\xF3\x0F\x11\x45\x08", b"\x90" * 5),
        ("timer2_patch_va", b"\xF3\x0F\x11\x46\x08", b"\x90" * 5),
    ),
    "clear_challenges": (
        ("chal1_patch_va", b"\x0F\x9D\xC0", b"\xB0\x01\x90"),
        ("chal2_patch_va", b"\x0F\x9D\xC0", b"\xB0\x01\x90"),
    ),
    "quest_3_stars": (
        ("quest_win_patch_va", b"\x38\x08\x0F\x94\x45\xD8", b"\xC6\x45\xD8\x01\x90\x90"),
        ("quest_stars_patch_va", b"\x0F\xB6\x81\x24\x01\x00\x00", b"\x0F\xB6\x81\x28\x01\x00\x00"),
    ),
}

_PATCH_ATTR_SYMBOLS: Dict[str, str] = {
    "timer1_patch_va": "Timer1",
    "timer2_patch_va": "Timer2",
    "chal1_patch_va": "Challenge1",
    "chal2_patch_va": "Challenge2",
    "quest_win_patch_va": "QuestWin",
    "quest_stars_patch_va": "QuestStars",
}

_HOOK_CANONICAL: Dict[str, bytes] = {
    "ApplyDamage": b"\x44\x8B\x76\x20\x8B\x46\x1C",
    "BreakHelper": b"\x80\x7B\x06\x00\x0F\xB7\xC7",
    "ScoreMul": b"\x48\x0F\xAF\x83\x60\x01\x00\x00",
    "TimeScale": b"\x8B\x41\x10\xF3\x0F\x10\x49\x14",
}


class DOA6LRMemoryEngine:
    """Manages attachment, scanning, live telemetry, inline patches, and code caves."""

    PROCESS_NAME = "DOA6LR.exe"

    def __init__(self, win32: Optional[Win32Memory] = None) -> None:
        self.w32 = win32 if win32 is not None else Win32Memory()
        self.handle: Optional[int] = None
        self.pid: int = 0
        self.syms: Optional[ResolvedSymbols] = None
        self.cave_base: int = 0
        self.last_error: str = ""
        self.installed_hooks: Dict[str, Tuple[int, bytes]] = {}
        self.installed_patches: Dict[str, List[Tuple[int, bytes]]] = {}
        self._fighter_cache: Optional[Dict[str, object]] = None
        self._ptr_cache: Dict[str, Tuple[float, int]] = {}
        self._small_buf = (ctypes.c_ubyte * 64)()
        self._fighter_block_buf = (ctypes.c_ubyte * _FIGHTER_BLOCK_SIZE)()
        self._rw_size = ctypes.c_size_t()
        self._old_prot = wt.DWORD()
        self._dummy_prot = wt.DWORD()

    @property
    def is_attached(self) -> bool:
        return bool(self.handle and self.syms)

    def find_pid(self) -> int:
        return self.w32.find_pid_by_name(self.PROCESS_NAME)

    def foreground_pid(self) -> int:
        return self.w32.foreground_pid()

    def require_symbols(self, *names: str) -> None:
        if not self.syms:
            raise RuntimeError("Not attached.")
        missing = [name for name in names if name in self.syms.missing]
        if missing:
            raise RuntimeError("Feature unavailable — missing AOB signature(s): " + ", ".join(missing))

    def detach(self, restore_patches: bool = True) -> None:
        if self.handle:
            if restore_patches:
                try:
                    self.disable_all_patches()
                except Exception:
                    pass
                try:
                    self.uninstall_all_hooks()
                except Exception:
                    pass
            if self.cave_base:
                try:
                    self.w32.k32.VirtualFreeEx(
                        self.handle, ctypes.c_void_p(self.cave_base), 0, MEM_RELEASE
                    )
                except Exception:
                    pass
            try:
                self.w32.k32.CloseHandle(self.handle)
            except Exception:
                pass
        self.cave_base = 0
        self.installed_hooks.clear()
        self.installed_patches.clear()
        self._fighter_cache = None
        self._ptr_cache.clear()
        self.handle = None
        self.pid = 0
        self.syms = None

    def attach(self) -> bool:
        self.last_error = ""
        pid = self.find_pid()
        if not pid:
            self.last_error = "DOA6LR.exe is not running."
            self.detach(restore_patches=False)
            return False
        if self.handle and self.pid == pid and self.syms:
            if self.read_bytes(self.syms.base, 2) == b"MZ":
                return True
            self.detach(restore_patches=True)

        self.detach(restore_patches=True)
        h = self.w32.k32.OpenProcess(PROCESS_ALL_ACCESS_NEEDED, False, pid)
        if not h:
            err = ctypes.get_last_error()
            if err == 5:
                self.last_error = "OpenProcess access denied (WinError 5). Try running as administrator."
            else:
                self.last_error = f"OpenProcess failed (WinError {err})."
            return False
        self.handle = h
        self.pid = pid

        mods = (wt.HMODULE * 1024)()
        needed = wt.DWORD()
        if not self.w32.psapi.EnumProcessModulesEx(
            h, mods, ctypes.sizeof(mods), ctypes.byref(needed), LIST_MODULES_ALL
        ):
            self.last_error = f"EnumProcessModulesEx failed (WinError {ctypes.get_last_error()})."
            self.detach(restore_patches=False)
            return False
        base = mods[0]
        if not base:
            self.last_error = "Could not resolve DOA6LR.exe module base address."
            self.detach(restore_patches=False)
            return False

        try:
            self.syms = self._scan_symbols(base)
        except Exception as exc:
            self.last_error = f"AOB symbol scan failed: {exc}"
            self.detach(restore_patches=False)
            return False
        return True

    def _read_into(self, addr: int, buf, size: int) -> int:
        if not self.handle or not addr or size <= 0:
            return 0
        ok = self.w32.k32.ReadProcessMemory(
            self.handle, ctypes.c_void_p(addr), buf, size, ctypes.byref(self._rw_size)
        )
        return self._rw_size.value if ok else 0

    def read_bytes(self, addr: int, size: int) -> bytes:
        if size <= len(self._small_buf):
            got = self._read_into(addr, self._small_buf, size)
            return bytes(self._small_buf[:got]) if got else b""
        buf = (ctypes.c_ubyte * size)()
        got = self._read_into(addr, buf, size)
        return bytes(buf[:got]) if got else b""

    def read_struct(self, addr: int, fmt: struct.Struct) -> Optional[Tuple]:
        """Read directly into the reusable scratch buffer and unpack with zero bytes copies."""
        size = fmt.size
        if size <= len(self._small_buf):
            if self._read_into(addr, self._small_buf, size) == size:
                return fmt.unpack_from(self._small_buf, 0)
            return None
        raw = self.read_bytes(addr, size)
        return fmt.unpack_from(raw, 0) if len(raw) == size else None

    def write_bytes(self, addr: int, data: bytes, protect_rwx: bool = False) -> bool:
        if not self.handle or not addr or not data:
            return False
        changed = False
        if protect_rwx:
            changed = bool(
                self.w32.k32.VirtualProtectEx(
                    self.handle,
                    ctypes.c_void_p(addr),
                    len(data),
                    PAGE_EXECUTE_READWRITE,
                    ctypes.byref(self._old_prot),
                )
            )
        ok = bool(
            self.w32.k32.WriteProcessMemory(
                self.handle, ctypes.c_void_p(addr), data, len(data), ctypes.byref(self._rw_size)
            )
        )
        if changed:
            self.w32.k32.VirtualProtectEx(
                self.handle, ctypes.c_void_p(addr), len(data), self._old_prot.value, ctypes.byref(self._dummy_prot)
            )
        return ok and self._rw_size.value == len(data)

    def _read_scalar(self, addr: int, st: struct.Struct, default):
        if self._read_into(addr, self._small_buf, st.size) == st.size:
            return st.unpack_from(self._small_buf, 0)[0]
        return default

    def read_u8(self, addr: int) -> int:
        return self._read_scalar(addr, _U8, 0)

    def read_u16(self, addr: int) -> int:
        return self._read_scalar(addr, _U16, 0)

    def read_u32(self, addr: int) -> int:
        return self._read_scalar(addr, _U32, 0)

    def read_u64(self, addr: int) -> int:
        return self._read_scalar(addr, _U64, 0)

    def read_f32(self, addr: int) -> float:
        return self._read_scalar(addr, _F32, 0.0)

    def write_u8(self, addr: int, val: int) -> bool:
        return self.write_bytes(addr, _U8.pack(val & 0xFF))

    def write_u16(self, addr: int, val: int) -> bool:
        return self.write_bytes(addr, _U16.pack(val & 0xFFFF))

    def write_u32(self, addr: int, val: int) -> bool:
        return self.write_bytes(addr, _U32.pack(val & 0xFFFFFFFF))

    def write_u64(self, addr: int, val: int) -> bool:
        return self.write_bytes(addr, _U64.pack(val & 0xFFFFFFFFFFFFFFFF))

    def write_f32(self, addr: int, val: float) -> bool:
        return self.write_bytes(addr, _F32.pack(float(val)))

    def _get_text_section(self, base: int) -> Tuple[int, int]:
        hdr = self.read_bytes(base, 0x1000)
        if len(hdr) < 0x100 or hdr[:2] != b"MZ":
            raise RuntimeError("Invalid PE header in DOA6LR.exe memory.")
        e_lfanew = _U32.unpack_from(hdr, 0x3C)[0]
        num_sec = _U16.unpack_from(hdr, e_lfanew + 0x06)[0]
        opt_sz = _U16.unpack_from(hdr, e_lfanew + 0x14)[0]
        sec_off = e_lfanew + 0x18 + opt_sz
        for i in range(num_sec):
            off = sec_off + i * 40
            if off + 40 > len(hdr):
                break
            if hdr[off : off + 8].rstrip(b"\x00") == b".text":
                vsize, vaddr = struct.unpack_from("<II", hdr, off + 8)
                return vaddr, vsize
        raise RuntimeError("Could not locate .text section header.")

    def _scan_symbols(self, base: int) -> ResolvedSymbols:
        text_rva, text_sz = self._get_text_section(base)
        text = bytearray(text_sz)
        chunk_sz = 0x100000
        valid_bytes = 0

        for off in range(0, text_sz, chunk_sz):
            size = min(chunk_sz, text_sz - off)
            buf = (ctypes.c_ubyte * size).from_buffer(text, off)
            valid_bytes += self._read_into(base + text_rva + off, buf, size)

        if valid_bytes < text_sz // 2:
            raise RuntimeError("Failed to read decrypted .text section from DOA6LR.exe.")

        text_base_va = base + text_rva
        hits_va: Dict[str, int] = {}
        missing: List[str] = []
        for name, (pat, _) in AOBS.items():
            try:
                hits_va[name] = text_base_va + find_aob_unique(text, name, pat)
            except (RuntimeError, ValueError):
                missing.append(name)
        if not hits_va:
            raise RuntimeError(
                "No AOB signatures matched in DOA6LR.exe .text (missing: " + ", ".join(missing) + ")."
            )

        def rip_at(name: str) -> int:
            va = hits_va.get(name)
            if not va:
                return 0
            off = va - text_base_va
            op_disp = AOBS[name][1]
            return va + op_disp + 4 + parse_rel32(text, off + op_disp)

        def patch_site(name: str) -> int:
            va = hits_va.get(name)
            return va + AOBS[name][1] if va else 0

        save_ptr_va = 0
        if "SaveDataCall" in hits_va:
            save_call_va = hits_va["SaveDataCall"]
            get_save_va = save_call_va + 5 + parse_rel32(text, save_call_va - text_base_va + 1)
            get_save_bytes = self.read_bytes(get_save_va, 0x60)
            for o in range(0x20, min(0x55, len(get_save_bytes) - 7)):
                if get_save_bytes[o : o + 3] == b"\x48\x8B\x05":
                    save_ptr_va = get_save_va + o + 7 + parse_rel32(get_save_bytes, o + 3)
                    break
        if not save_ptr_va:
            missing.append("SaveData")

        return ResolvedSymbols(
            base=base,
            text_va=text_rva,
            text_size=text_sz,
            owner_ptr_va=rip_at("OwnerStruct"),
            reward_ptr_va=rip_at("RewardStruct"),
            save_data_ptr_va=save_ptr_va,
            fighter_map_ptr_va=rip_at("FighterMap"),
            score_global_ptr_va=rip_at("ScoreGlobal"),
            online_obj_ptr_va=rip_at("OnlineLobby"),
            apply_dmg_va=hits_va.get("ApplyDamage", 0),
            break_helper_va=hits_va.get("BreakHelper", 0),
            score_mul_va=hits_va.get("ScoreMul", 0),
            timescale_va=hits_va.get("TimeScale", 0),
            timer1_patch_va=patch_site("Timer1"),
            timer2_patch_va=patch_site("Timer2"),
            chal1_patch_va=patch_site("Challenge1"),
            chal2_patch_va=patch_site("Challenge2"),
            quest_win_patch_va=patch_site("QuestWin"),
            quest_stars_patch_va=patch_site("QuestStars"),
            missing=tuple(missing),
        )

    def ensure_cave_page(self) -> int:
        if self.cave_base:
            return self.cave_base
        if not self.handle or not self.syms:
            raise RuntimeError("Not attached.")

        # Search for MEM_FREE region within ±1.5 GB of DOA6LR.exe .text (above base first, then below)
        center = self.syms.base + self.syms.text_va
        low = max(0x10000000, center - 0x60000000)
        high = center + 0x60000000
        mbi = MEMORY_BASIC_INFORMATION()
        mbi_sz = ctypes.sizeof(mbi)

        for r_start, r_end in ((max(low, self.syms.base), high), (low, self.syms.base)):
            addr = r_start
            while addr < r_end:
                if not self.w32.k32.VirtualQueryEx(self.handle, ctypes.c_void_p(addr), ctypes.byref(mbi), mbi_sz):
                    break
                if mbi.State == MEM_FREE and mbi.RegionSize >= 0x10000:
                    cand = (mbi.BaseAddress + 0xFFFF) & ~0xFFFF
                    if cand + 0x1000 <= mbi.BaseAddress + mbi.RegionSize and abs(cand - center) < 0x70000000:
                        alloc = self.w32.k32.VirtualAllocEx(
                            self.handle,
                            ctypes.c_void_p(cand),
                            0x1000,
                            MEM_COMMIT | MEM_RESERVE,
                            PAGE_EXECUTE_READWRITE,
                        )
                        if alloc:
                            self.cave_base = alloc
                            self._init_cave_memory()
                            return alloc
                addr = mbi.BaseAddress + mbi.RegionSize

        raise RuntimeError("Could not allocate executable code cave within ±2GB of DOA6LR.exe.")

    def _init_cave_memory(self) -> None:
        assert self.syms and self.cave_base
        self.write_bytes(self.cave_base, b"\x00" * 0x100)
        self.write_u32(self.cave_base + CFG_SCORE_MULT, 10)
        self.write_f32(self.cave_base + CFG_SPEED_SCALE, 1.5)
        self.write_u64(self.cave_base + CFG_ONLINE_OBJ_PTR, self.syms.online_obj_ptr_va)
        self.write_u64(self.cave_base + CFG_FIGHTER_MAP_PTR, self.syms.fighter_map_ptr_va)

    def _emit_online_guard(self, asm: AsmBuilder, lbl_online_abort: str, lbl_ok: str) -> None:
        """Uses RCX as scratch. Jumps to lbl_online_abort if Online flag < 5."""
        asm.rip_mem_op(b"\x48\x8B\x0D", self.cave_base + CFG_ONLINE_OBJ_PTR)  # mov rcx, [rip + slot]
        asm.emit(b"\x48\x8B\x09\x48\x85\xC9")                                  # mov rcx, [rcx]; test rcx, rcx
        asm.jcc_short(0x74, lbl_ok)
        asm.emit(b"\x80\xB9\xF8\x08\x00\x00\x05")                              # cmp byte ptr [rcx+0x8F8], 5
        asm.jcc_near(0x72, lbl_online_abort)
        asm.label(lbl_ok)

    def _emit_fmap_head(self, asm: AsmBuilder, lbl_fail: str) -> None:
        """Loads FighterMap RB-tree head into RCX. Jumps to lbl_fail if null."""
        asm.rip_mem_op(b"\x48\x8B\x0D", self.cave_base + CFG_FIGHTER_MAP_PTR)
        for _ in range(2):
            asm.emit(b"\x48\x8B\x09\x48\x85\xC9")                              # mov rcx, [rcx]; test rcx, rcx
            asm.jcc_near(0x74, lbl_fail)

    def _emit_fighter_gate(
        self,
        asm: AsmBuilder,
        cfg_off: int,
        head_offset: int,
        expected_key: int,
        lbl_skip: str,
        cmp_bytes: bytes,
        pre_check: Optional[Callable[[], None]] = None,
    ) -> None:
        """Gate on cave config flag != 0, optional pre_check, then verify fighter node matches."""
        asm.rip_mem_op(b"\x83\x3D", self.cave_base + cfg_off, b"\x00")
        asm.jcc_near(0x74, lbl_skip)
        if pre_check:
            pre_check()
        asm.emit(b"\x48\x8B\x11" if head_offset == 0 else b"\x48\x8B\x51" + bytes([head_offset]))
        asm.emit(b"\x48\x85\xD2")                                              # test rdx, rdx
        asm.jcc_near(0x74, lbl_skip)
        asm.emit(b"\x80\x7A\x19\x00")                                          # cmp byte ptr [rdx+0x19], 0
        asm.jcc_near(0x75, lbl_skip)
        asm.emit(b"\x80\x7A\x20" + bytes([expected_key]))                      # cmp byte ptr [rdx+0x20], key
        asm.jcc_near(0x75, lbl_skip)
        asm.emit(b"\x48\x8B\x52\x28\x48\x85\xD2")                              # mov rdx, [rdx+0x28]; test rdx, rdx
        asm.jcc_near(0x74, lbl_skip)
        asm.emit(b"\x48\x8B\x92\x88\x00\x00\x00")                              # mov rdx, [rdx+0x88]
        asm.emit(cmp_bytes)
        asm.jcc_near(0x75, lbl_skip)

    def _read_canonical_or_verify(self, patch_va: int, canonical_orig: bytes, label: str) -> bytes:
        cur = self.read_bytes(patch_va, len(canonical_orig))
        if cur == canonical_orig or (len(cur) == len(canonical_orig) and cur[:1] == b"\xE9"):
            return canonical_orig
        raise RuntimeError(f"Unexpected bytes at {label} (0x{patch_va:X}): {cur.hex()}")

    def _finalize_trampoline(
        self, asm: AsmBuilder, cave_va: int, patch_va: int, orig: bytes
    ) -> Tuple[int, bytes, int, bytes, bytes]:
        nops = b"\x90" * (len(orig) - 5)
        jmp = b"\xE9" + _I32.pack(cave_va - (patch_va + 5)) + nops
        return cave_va, asm.finalize(), patch_va, jmp, orig

    def build_apply_damage_stub(self) -> Tuple[int, bytes, int, bytes, bytes]:
        assert self.syms and self.cave_base
        patch_va = self.syms.apply_dmg_va
        cave_va = self.cave_base + CAVE_APPLY_DMG_OFF
        orig = self._read_canonical_or_verify(patch_va, _HOOK_CANONICAL["ApplyDamage"], "ApplyDamage")

        asm = AsmBuilder(cave_va)
        asm.emit(orig)                                   # mov r14d,[rsi+20]; mov eax,[rsi+1C]
        asm.emit(b"\x51\x52")                            # push rcx; push rdx
        self._emit_online_guard(asm, "done", "online_ok")
        self._emit_fmap_head(asm, "done")

        self._emit_fighter_gate(asm, CFG_P1_INF_HP, 0x00, 0, "chk_p2", b"\x48\x3B\x56\x08")
        asm.emit(b"\x45\x33\xF6\x45\x33\xFF")            # xor r14d, r14d; xor r15d, r15d
        asm.jmp_near("done")

        asm.label("chk_p2")
        def chk_positive_dmg() -> None:
            asm.emit(b"\x45\x85\xFF")                    # test r15d, r15d
            asm.jcc_near(0x7E, "done")

        self._emit_fighter_gate(asm, CFG_P2_OHKO, 0x10, 1, "done", b"\x48\x3B\x56\x08", chk_positive_dmg)
        asm.emit(b"\x44\x8B\xF8")                        # mov r15d, eax

        asm.label("done")
        asm.emit(b"\x5A\x59")                            # pop rdx; pop rcx
        asm.jmp_abs_rel32(patch_va + len(orig))
        return self._finalize_trampoline(asm, cave_va, patch_va, orig)

    def build_break_helper_stub(self) -> Tuple[int, bytes, int, bytes, bytes]:
        assert self.syms and self.cave_base
        patch_va = self.syms.break_helper_va
        cave_va = self.cave_base + CAVE_BREAK_HELPER_OFF
        orig = self._read_canonical_or_verify(patch_va, _HOOK_CANONICAL["BreakHelper"], "BreakHelper")

        asm = AsmBuilder(cave_va)
        asm.emit(b"\x50\x51\x52")                        # push rax; push rcx; push rdx
        self._emit_online_guard(asm, "done", "online_ok")
        self._emit_fmap_head(asm, "done")
        asm.emit(b"\x48\x8D\x83\x80\xFA\xFF\xFF")        # lea rax, [rbx-0x580]

        self._emit_fighter_gate(asm, CFG_P1_MAX_BRK, 0x00, 0, "chk_p2", b"\x48\x39\xD0")
        asm.emit(b"\x0F\xB7\x7B\x02")                    # movzx edi, word ptr [rbx+2]
        asm.jmp_near("done")

        asm.label("chk_p2")
        self._emit_fighter_gate(asm, CFG_P2_EMPTY_BRK, 0x10, 1, "done", b"\x48\x39\xD0")
        asm.emit(b"\x31\xFF")                            # xor edi, edi

        asm.label("done")
        asm.emit(b"\x5A\x59\x58")                        # pop rdx; pop rcx; pop rax
        asm.emit(orig)                                   # Run original bytes last to preserve ZF
        asm.jmp_abs_rel32(patch_va + len(orig))
        return self._finalize_trampoline(asm, cave_va, patch_va, orig)

    def build_score_mul_stub(self) -> Tuple[int, bytes, int, bytes, bytes]:
        assert self.syms and self.cave_base
        patch_va = self.syms.score_mul_va
        cave_va = self.cave_base + CAVE_SCORE_MUL_OFF
        orig = self._read_canonical_or_verify(patch_va, _HOOK_CANONICAL["ScoreMul"], "ScoreMul")

        asm = AsmBuilder(cave_va)
        asm.rip_mem_op(b"\x48\x89\x1D", self.cave_base + CFG_SCORE_TASK_PTR)
        asm.emit(orig)                                   # imul rax, [rbx+0x160]
        asm.emit(b"\x51")                                # push rcx
        self._emit_online_guard(asm, "online_abort", "online_ok")  # RCX scratch -> online skips modification
        asm.label("online_ok")
        asm.rip_mem_op(b"\x8B\x0D", self.cave_base + CFG_SCORE_MULT)
        asm.emit(b"\x83\xF9\x01")                        # cmp ecx, 1
        asm.jcc_short(0x7E, "chk_max")
        asm.emit(b"\x48\x63\xC9\x48\x0F\xAF\xC1")        # movsxd rcx, ecx; imul rax, rcx
        asm.label("chk_max")
        asm.rip_mem_op(b"\x83\x3D", self.cave_base + CFG_SCORE_MAX_MODE, b"\x00")
        asm.jcc_short(0x74, "done")
        asm.emit(b"\xB8\xFF\xE0\xF5\x05")                # mov eax, 99999999
        asm.label("done")
        asm.emit(b"\x59")                                # pop rcx
        asm.jmp_abs_rel32(patch_va + len(orig))
        asm.label("online_abort")
        asm.emit(b"\x59")                                # pop rcx
        asm.jmp_abs_rel32(patch_va + len(orig))
        return self._finalize_trampoline(asm, cave_va, patch_va, orig)

    def build_timescale_stub(self) -> Tuple[int, bytes, int, bytes, bytes]:
        assert self.syms and self.cave_base
        patch_va = self.syms.timescale_va
        cave_va = self.cave_base + CAVE_TIMESCALE_OFF
        orig = self._read_canonical_or_verify(patch_va, _HOOK_CANONICAL["TimeScale"], "TimeScale")

        asm = AsmBuilder(cave_va)
        asm.emit(orig)
        asm.emit(b"\x51")                                # push rcx
        self._emit_online_guard(asm, "online_abort", "online_ok")
        asm.label("online_ok")
        asm.emit(b"\x59")                                # pop rcx
        asm.rip_mem_op(b"\x83\x3D", self.cave_base + CFG_SPEED_ENABLED, b"\x00")
        asm.jcc_short(0x74, "done")
        asm.rip_mem_op(b"\xF3\x0F\x59\x0D", self.cave_base + CFG_SPEED_SCALE)
        asm.label("done")
        asm.jmp_abs_rel32(patch_va + len(orig))
        asm.label("online_abort")
        asm.emit(b"\x59")                                # pop rcx
        asm.jmp_abs_rel32(patch_va + len(orig))
        return self._finalize_trampoline(asm, cave_va, patch_va, orig)

    def _install_hook(self, name: str, builder_fn) -> None:
        if name in self.installed_hooks:
            return
        self.ensure_cave_page()
        cave_va, cave_code, patch_va, jmp_bytes, orig = builder_fn()
        if not self.write_bytes(cave_va, cave_code, protect_rwx=False):
            raise RuntimeError(f"Failed writing cave for hook {name}")
        if not self.write_bytes(patch_va, jmp_bytes, protect_rwx=True):
            raise RuntimeError(f"Failed patching jump for hook {name}")
        self.installed_hooks[name] = (patch_va, orig)

    def _uninstall_hook(self, name: str) -> None:
        item = self.installed_hooks.pop(name, None)
        if item:
            self.write_bytes(item[0], item[1], protect_rwx=True)

    def uninstall_all_hooks(self) -> None:
        for name in list(self.installed_hooks):
            self._uninstall_hook(name)

    def set_damage_flags(self, p1_inf: bool, p2_ohko: bool) -> bool:
        if p1_inf or p2_ohko:
            self.require_symbols("ApplyDamage", "FighterMap", "OnlineLobby")
            self.assert_offline()
            self._install_hook("apply_dmg", self.build_apply_damage_stub)
        ok = True
        if self.cave_base:
            ok = self.write_u32(self.cave_base + CFG_P1_INF_HP, 1 if p1_inf else 0)
            ok = self.write_u32(self.cave_base + CFG_P2_OHKO, 1 if p2_ohko else 0) and ok
        if p1_inf:
            self.refill_p1_health()
        if not p1_inf and not p2_ohko:
            self._uninstall_hook("apply_dmg")
        return ok

    def set_break_flags(self, p1_max: bool, p2_empty: bool) -> bool:
        if p1_max or p2_empty:
            self.require_symbols("BreakHelper", "FighterMap", "OnlineLobby")
            self.assert_offline()
            self._install_hook("break_helper", self.build_break_helper_stub)
        ok = True
        if self.cave_base:
            ok = self.write_u32(self.cave_base + CFG_P1_MAX_BRK, 1 if p1_max else 0)
            ok = self.write_u32(self.cave_base + CFG_P2_EMPTY_BRK, 1 if p2_empty else 0) and ok
        if p1_max:
            self.refill_p1_break()
        if p2_empty:
            self.drain_p2_break()
        if not p1_max and not p2_empty:
            self._uninstall_hook("break_helper")
        return ok

    def set_score_cheat(self, enabled: bool, multiplier: int = 10, max_mode: bool = True) -> bool:
        if enabled:
            self.require_symbols("ScoreMul", "OnlineLobby")
            self.assert_offline()
            self._install_hook("score_mul", self.build_score_mul_stub)
        ok = True
        if self.cave_base:
            ok = self.write_u32(self.cave_base + CFG_SCORE_MULT, max(1, int(multiplier)))
            ok = self.write_u32(self.cave_base + CFG_SCORE_MAX_MODE, 1 if max_mode else 0) and ok
        if not enabled:
            self._uninstall_hook("score_mul")
        return ok

    def set_speed_cheat(self, enabled: bool, scale: float = 1.5) -> bool:
        if enabled:
            self.require_symbols("TimeScale", "OnlineLobby")
            self.assert_offline()
            self._install_hook("timescale", self.build_timescale_stub)
        ok = True
        if self.cave_base:
            ok = self.write_u32(self.cave_base + CFG_SPEED_ENABLED, 1 if enabled else 0)
            ok = self.write_f32(self.cave_base + CFG_SPEED_SCALE, float(scale)) and ok
        if not enabled:
            self._uninstall_hook("timescale")
        return ok

    def _set_static_patch(self, name: str, enabled: bool) -> bool:
        if not self.syms:
            return False
        if not enabled:
            self._disable_patch(name)
            return True
        self.require_symbols(*(_PATCH_ATTR_SYMBOLS[attr] for attr, _, _ in _STATIC_PATCH_SPECS[name]))
        self.assert_offline()
        entries = [
            (getattr(self.syms, attr), orig, repl)
            for attr, orig, repl in _STATIC_PATCH_SPECS[name]
        ]
        self._enable_patch(name, entries)
        return True

    def set_freeze_timer(self, enabled: bool) -> bool:
        return self._set_static_patch("freeze_timer", enabled)

    def set_always_clear_challenges(self, enabled: bool) -> bool:
        return self._set_static_patch("clear_challenges", enabled)

    def set_quest_always_3_stars(self, enabled: bool) -> bool:
        """Force Quest match end to award win status and all 3 star objectives."""
        return self._set_static_patch("quest_3_stars", enabled)

    def _enable_patch(self, name: str, entries: List[Tuple[int, bytes, bytes]]) -> None:
        if name in self.installed_patches:
            return
        for idx, (va, expected_orig, repl) in enumerate(entries):
            if not va:
                raise RuntimeError(f"Missing symbol for patch '{name}' (site {idx}).")
            if len(expected_orig) != len(repl):
                raise RuntimeError(f"Patch '{name}' byte-length mismatch at site {idx}.")
        saved: List[Tuple[int, bytes]] = []
        try:
            for va, expected_orig, repl in entries:
                cur = self.read_bytes(va, len(expected_orig))
                if cur != expected_orig and cur != repl:
                    raise RuntimeError(f"Unexpected bytes at patch '{name}' (0x{va:X}): {cur.hex()}")
                if not self.write_bytes(va, repl, protect_rwx=True):
                    raise RuntimeError(f"Failed applying patch '{name}' at 0x{va:X}")
                saved.append((va, expected_orig))
        except Exception:
            for rva, orig in reversed(saved):
                try:
                    self.write_bytes(rva, orig, protect_rwx=True)
                except Exception:
                    pass
            raise
        self.installed_patches[name] = saved

    def _disable_patch(self, name: str) -> None:
        saved = self.installed_patches.pop(name, None)
        if saved:
            for va, orig in saved:
                self.write_bytes(va, orig, protect_rwx=True)

    def disable_all_patches(self) -> None:
        for name in list(self.installed_patches):
            self._disable_patch(name)

    def is_offline(self) -> Tuple[bool, int]:
        if not self.syms or not self.syms.online_obj_ptr_va:
            return True, 255
        obj = self.read_u64(self.syms.online_obj_ptr_va)
        if not obj:
            return True, 255
        flag = self.read_u8(obj + 0x8F8)
        return flag >= 5, flag

    def assert_offline(self) -> None:
        if self.syms and "OnlineLobby" in self.syms.missing:
            raise RuntimeError("Offline guard unavailable — OnlineLobby signature missing; cheats locked.")
        offline, flag = self.is_offline()
        if not offline:
            raise RuntimeError(f"Offline guard blocked cheat (online state={flag}).")

    def _cached_ptr(self, key: str, va: int) -> int:
        if not va:
            return 0
        now = time.monotonic()
        entry = self._ptr_cache.get(key)
        if entry and now - entry[0] < _PTR_CACHE_TTL:
            return entry[1]
        val = self.read_u64(va)
        self._ptr_cache[key] = (now, val)
        return val

    def _read_fighter_fields(
        self, fighter_ptr: int, read_active: bool = True, cached_active: int = 0
    ) -> Optional[FighterSnapshot]:
        if not fighter_ptr:
            return None
        buf = self._fighter_block_buf
        got = self._read_into(fighter_ptr + _FIGHTER_BLOCK_BASE, buf, _FIGHTER_BLOCK_SIZE)
        if got != _FIGHTER_BLOCK_SIZE:
            return None
        brk = _FIGHTER_BREAK.unpack_from(buf, 0)
        hp = _FIGHTER_HEALTH.unpack_from(buf, _FIGHTER_BLOCK_OFF_HEALTH)
        status_ptr = _U64.unpack_from(buf, _FIGHTER_BLOCK_OFF_STATUS_PTR)[0]
        if read_active:
            active = self.read_u8(status_ptr + _FIGHTER_STATUS_ACTIVE_OFF) if status_ptr else 0
        else:
            active = cached_active
        return FighterSnapshot(
            fighter_ptr=fighter_ptr,
            damage_taken=hp[2],
            max_hp=hp[1],
            break_cur=brk[0],
            break_max=brk[1],
            damage_mode=hp[0],
            active=active,
            dmg_active=hp[3],
        )

    def _read_fighters(self, refresh: bool = False) -> Tuple[Optional[FighterSnapshot], Optional[FighterSnapshot]]:
        if not self.syms or not self.syms.fighter_map_ptr_va:
            return None, None
        now = time.monotonic()
        cache = self._fighter_cache
        if (
            not refresh
            and cache is not None
            and now - float(cache["time"]) < _FIGHTER_CACHE_TTL
            and cache["p1"]
            and cache["p2"]
        ):
            p1_fast = self._read_fighter_fields(
                int(cache["p1"]), read_active=False, cached_active=int(cache.get("a1", 0))
            )
            p2_fast = self._read_fighter_fields(
                int(cache["p2"]), read_active=False, cached_active=int(cache.get("a2", 0))
            )
            if p1_fast is not None and p2_fast is not None:
                return p1_fast, p2_fast

        fmap = self.read_u64(self.syms.fighter_map_ptr_va)
        if not fmap:
            self._fighter_cache = None
            return None, None
        head = self.read_u64(fmap)
        if not head:
            self._fighter_cache = None
            return None, None
        nodes = self.read_struct(head, _PAIR_U64_SKIP8)
        if not nodes:
            self._fighter_cache = None
            return None, None

        def read_side(node: int, expected_key: int) -> Optional[FighterSnapshot]:
            if not node:
                return None
            hdr = self.read_struct(node + 0x19, _NODE_HEADER)
            if not hdr or hdr[0] != 0 or hdr[1] != expected_key or not hdr[2]:
                return None
            f = self.read_u64(hdr[2] + 0x88)
            if not f:
                return None
            return self._read_fighter_fields(f, read_active=True)

        p1 = read_side(nodes[0], 0)
        p2 = read_side(nodes[1], 1)
        self._fighter_cache = {
            "time": now,
            "p1": p1.fighter_ptr if p1 else 0,
            "p2": p2.fighter_ptr if p2 else 0,
            "a1": p1.active if p1 else 0,
            "a2": p2.active if p2 else 0,
        }
        return p1, p2

    def read_snapshot(self, include_global: bool = True) -> GameSnapshot:
        if not self.is_attached or not self.syms:
            return GameSnapshot(attached=False)
        offline, flag = self.is_offline()
        p1, p2 = self._read_fighters()
        in_match = bool((p1 and (p1.active or p1.dmg_active)) or (p2 and (p2.active or p2.dmg_active)))
        if not include_global:
            return GameSnapshot(
                attached=True,
                pid=self.pid,
                offline=offline,
                online_flag=flag,
                in_match=in_match,
                p1=p1,
                p2=p2,
            )

        owner = self._cached_ptr("owner", self.syms.owner_ptr_va)
        reward = self._cached_ptr("reward", self.syms.reward_ptr_va)
        sg = self._cached_ptr("score_global", self.syms.score_global_ptr_va)
        owner_vals = self.read_struct(owner + 0x00, _OWNER_ECO) if owner else None
        reward_vals = self.read_struct(reward + 0x10, _REWARD_ECO) if reward else None

        live_score = 0
        if self.cave_base:
            st = self.read_u64(self.cave_base + CFG_SCORE_TASK_PTR)
            if st:
                live_score = self.read_u64(st + 0x168)

        return GameSnapshot(
            attached=True,
            pid=self.pid,
            offline=offline,
            online_flag=flag,
            in_match=in_match,
            money=owner_vals[0] if owner_vals else 0,
            owner_exp=owner_vals[1] if owner_vals else 0,
            reward_money=reward_vals[0] if reward_vals else 0,
            reward_exp=reward_vals[1] if reward_vals else 0,
            frame_speed=self.read_f32(sg + 0x560) if sg else 1.0,
            live_score=live_score,
            p1=p1,
            p2=p2,
        )

    def _resolve_fighter_ptr(self, index: int, fighter_ptr: int = 0) -> int:
        self.require_symbols("FighterMap")
        if fighter_ptr:
            return fighter_ptr
        fighters = self._read_fighters(refresh=True)
        snap = fighters[index]
        return snap.fighter_ptr if snap else 0

    def set_money(self, amount: int) -> Optional[int]:
        self.require_symbols("OwnerStruct")
        self.assert_offline()
        clamped = max(0, min(999999999, int(amount)))
        owner = self.read_u64(self.syms.owner_ptr_va)
        if not owner or not self.write_u32(owner + 0x00, clamped):
            return None
        return clamped

    def set_owner_exp(self, amount: int) -> Optional[int]:
        self.require_symbols("OwnerStruct")
        self.assert_offline()
        clamped = max(0, min(999999999, int(amount)))
        owner = self.read_u64(self.syms.owner_ptr_va)
        if not owner or not self.write_u32(owner + 0x08, clamped):
            return None
        return clamped

    def set_all_character_points(self, amount: int, count: int = 35) -> Optional[int]:
        self.require_symbols("SaveData")
        self.assert_offline()
        clamped = max(0, min(9999999, int(amount)))
        count = max(1, int(count))
        sd = self.read_u64(self.syms.save_data_ptr_va)
        if not sd or not self.write_bytes(sd + 0x5EDC, _U32.pack(clamped) * count):
            return None
        return clamped

    def refill_p1_break(self, fighter_ptr: int = 0, break_max: int = 0) -> bool:
        self.require_symbols("FighterMap")
        self.assert_offline()
        ptr = self._resolve_fighter_ptr(0, fighter_ptr)
        if not ptr:
            return False
        mx = break_max or self.read_u16(ptr + 0x582)
        if mx <= 0:
            return False
        return self.write_u16(ptr + 0x580, mx)

    def refill_p1_health(self, fighter_ptr: int = 0) -> bool:
        self.require_symbols("FighterMap")
        self.assert_offline()
        ptr = self._resolve_fighter_ptr(0, fighter_ptr)
        if not ptr:
            return False
        ok_dmg = self.write_u32(ptr + 0x1758, 0)
        ok_extra = self.write_u64(ptr + 0x5B4, 0)  # Clears both +0x5B4 and +0x5B8 atomically
        return ok_dmg and ok_extra

    def drain_p2_break(self, fighter_ptr: int = 0) -> bool:
        self.require_symbols("FighterMap")
        self.assert_offline()
        ptr = self._resolve_fighter_ptr(1, fighter_ptr)
        if not ptr:
            return False
        return self.write_u16(ptr + 0x580, 0)

    def set_live_score(self, value: int) -> Optional[int]:
        self.require_symbols("ScoreMul")
        self.assert_offline()
        if not self.cave_base:
            return None
        st = self.read_u64(self.cave_base + CFG_SCORE_TASK_PTR)
        if not st:
            return None
        clamped = max(0, min(0xFFFFFFFFFFFFFFFF, int(value)))
        if not self.write_u64(st + 0x168, clamped):
            return None
        return clamped

    def hotkey_pressed(self, vk: int) -> bool:
        return bool(self.w32.u32.GetAsyncKeyState(vk) & 0x8000)
