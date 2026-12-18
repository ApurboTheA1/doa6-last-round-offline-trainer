#!/usr/bin/env python3
"""Benchmark legacy vs optimized polling/read workload using the in-memory fake process."""

from __future__ import annotations

import sys
import time
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TESTS = ROOT / "tests"
for p in (str(ROOT), str(TESTS)):
    if p not in sys.path:
        sys.path.insert(0, p)

import memory_engine as me  # noqa: E402
from fake_win32 import make_fake_process  # noqa: E402
import doa6lr_trainer as gui  # noqa: E402

DURATION_S = 60.0


def legacy_snapshot(eng: me.DOA6LRMemoryEngine) -> None:
    """Emulate the pre-refactor read_snapshot() call sequence (25 RPM reads)."""
    eng.is_offline()
    owner = eng.read_u64(eng.syms.owner_ptr_va)
    reward = eng.read_u64(eng.syms.reward_ptr_va)
    sg = eng.read_u64(eng.syms.score_global_ptr_va)
    fmap = eng.read_u64(eng.syms.fighter_map_ptr_va)
    if fmap:
        head = eng.read_u64(fmap)
        if head:
            nodes = eng.read_struct(head, me._PAIR_U64_SKIP8)
            if nodes:
                for node, key in ((nodes[0], 0), (nodes[1], 1)):
                    if not node:
                        continue
                    hdr = eng.read_struct(node + 0x19, me._NODE_HEADER)
                    if not hdr or hdr[0] != 0 or hdr[1] != key or not hdr[2]:
                        continue
                    f = eng.read_u64(hdr[2] + 0x88)
                    if not f:
                        continue
                    eng.read_struct(f + 0x580, me._FIGHTER_BREAK)
                    eng.read_struct(f + 0x1750, me._FIGHTER_HEALTH)
                    st = eng.read_u64(f + 0xDF0)
                    if st:
                        eng.read_u8(st + 0x3F0)
    if owner:
        eng.read_struct(owner + 0x00, me._OWNER_ECO)
    if reward:
        eng.read_struct(reward + 0x10, me._REWARD_ECO)
    if eng.cave_base:
        task = eng.read_u64(eng.cave_base + me.CFG_SCORE_TASK_PTR)
        if task:
            eng.read_u64(task + 0x168)
    if sg:
        eng.read_f32(sg + 0x560)


def make_attached(seed: int = 77):
    proc = make_fake_process(seed=seed)
    eng = proc.engine()
    assert eng.attach(), eng.last_error
    eng.ensure_cave_page()
    task_addr = proc.addrs["score_struct"]
    proc.win32.write_u64(eng.cave_base + me.CFG_SCORE_TASK_PTR, task_addr)
    proc.win32.write_u64(task_addr + 0x168, 5000)
    return proc, eng


def measure_legacy_tick(proc, eng) -> int:
    proc.win32.reset_counters()
    legacy_snapshot(eng)
    return proc.win32.rpm_read_calls


def simulate(proc, eng, interval_s: float, global_interval_s: float, alive_s: float = 1.0) -> int:
    clock = [0.0]
    orig_time = me.time
    me.time = types.SimpleNamespace(monotonic=lambda: clock[0])
    try:
        proc.win32.reset_counters()
        next_snap = 0.0
        next_global = 0.0
        next_alive = alive_s
        t = 0.0
        while t < DURATION_S:
            clock[0] = t
            if t + 1e-9 >= next_alive:
                eng.read_bytes(eng.syms.base, 2)  # MZ alive check (1 RPM read/s)
                next_alive = t + alive_s
            if t + 1e-9 >= next_snap:
                do_global = t + 1e-9 >= next_global
                eng.read_snapshot(include_global=do_global)
                if do_global:
                    next_global = t + global_interval_s
                next_snap = t + interval_s
            candidates = [next_snap, next_alive]
            t = min(x for x in candidates if x > t + 1e-9) if any(x > t + 1e-9 for x in candidates) else DURATION_S
        return proc.win32.rpm_read_calls
    finally:
        me.time = orig_time


def main() -> None:
    # 1) Per-snapshot RPM reads
    proc, eng = make_attached(seed=1)
    legacy_reads = measure_legacy_tick(proc, eng)
    eng.read_snapshot()  # prime caches
    proc.win32.reset_counters()
    eng.read_snapshot(include_global=False)
    fast_reads = proc.win32.rpm_read_calls
    proc.win32.reset_counters()
    eng.read_snapshot(include_global=True)
    full_reads = proc.win32.rpm_read_calls

    # 2) 60s workload per scenario (legacy baseline always 120ms full scans)
    base_proc, base_eng = make_attached(seed=2)
    legacy_per_tick = measure_legacy_tick(base_proc, base_eng) + 1  # + MZ read each old tick
    baseline_calls_per_s = legacy_per_tick / 0.12
    baseline_total = baseline_calls_per_s * DURATION_S

    active_proc, active_eng = make_attached(seed=3)
    active_total = simulate(
        active_proc, active_eng, gui.POLL_FAST_MS / 1000.0, gui.GLOBAL_REFRESH_INTERVAL_S
    )

    menu_proc, menu_eng = make_attached(seed=4)
    menu_total = simulate(
        menu_proc, menu_eng, gui.POLL_ACTIVE_MS / 1000.0, gui.GLOBAL_REFRESH_INTERVAL_S
    )

    # Backgrounded: telemetry paused; only the 1 Hz alive/MZ check remains (1 RPM call/s)
    paused_total = DURATION_S / gui.ALIVE_CHECK_INTERVAL_S

    print("=== Per-snapshot RPM reads (steady state, live score captured) ===")
    print(f"Legacy snapshot (pre-refactor): {legacy_reads}")
    print(f"Optimized fast snapshot:        {fast_reads}")
    print(f"Optimized full snapshot:        {full_reads}")
    print()
    print(f"=== Simulated {DURATION_S:.0f}s polling workload (RPM calls) ===")
    print(f"Baseline (120ms everywhere):            {baseline_total:10.1f}  ({baseline_calls_per_s:6.1f}/s)")
    print(
        f"Active match (game focused):            {active_total:10.1f}  ({active_total / DURATION_S:6.1f}/s)  "
        f"{baseline_total / active_total:5.1f}x"
    )
    print(
        f"Menu / trainer focused:                 {menu_total:10.1f}  ({menu_total / DURATION_S:6.1f}/s)  "
        f"{baseline_total / menu_total:5.1f}x"
    )
    print(
        f"Backgrounded (telemetry paused):        {paused_total:10.1f}  ({paused_total / DURATION_S:6.1f}/s)  "
        f"{baseline_total / paused_total:5.1f}x"
    )
    print()

    # Wall-clock cost proxy: time 500 simulated fast vs legacy snapshots on the fake process
    proc2, eng2 = make_attached(seed=5)
    eng2.read_snapshot()
    orig_time = me.time
    clock = [0.0]
    me.time = types.SimpleNamespace(monotonic=lambda: clock[0])
    try:
        n = 400
        t0 = time.perf_counter()
        for i in range(n):
            clock[0] = i * 0.01
            eng2.read_snapshot(include_global=False)
        fast_dt = time.perf_counter() - t0
        proc3, eng3 = make_attached(seed=6)
        t0 = time.perf_counter()
        for _ in range(n):
            legacy_snapshot(eng3)
        legacy_dt = time.perf_counter() - t0
    finally:
        me.time = orig_time
    print(f"Wall-clock proxy ({400} snapshots, fake process): legacy {legacy_dt * 1000:.1f}ms vs fast {fast_dt * 1000:.1f}ms ({legacy_dt / fast_dt:.1f}x)")


if __name__ == "__main__":
    main()
