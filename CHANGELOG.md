# Changelog

All notable changes to this project will be documented in this file.

## [1.2.0] - 2026-12-18

### Bug Fixes — Memory Engine (`memory_engine.py`)
- **Fixed fighter telemetry / one-shots:** `_NODE_HEADER` was `<B6xBQ`, which read the slot pointer at `+0x21` instead of `+0x28`. Now `<B6xB7xQ`; P1/P2 `FighterSnapshot` telemetry, the `IN MATCH` pill, one-shot actions, and polling maintenance all work correctly.
- **Patch rollback:** `_enable_patch` validates lengths/sites up front and rolls back already-written sites if a later site fails or has unexpected bytes. Missing-symbol sites raise a clear error.
- **Cave cleanup:** `detach()` now always attempts `VirtualFreeEx` when a cave exists (including `restore_patches=False` / Force Rescan), eliminating the RWX page leak on repeated rescans.
- **No silent write success:** `set_money`, `set_owner_exp`, `set_all_character_points`, and `set_live_score` return the actual clamped value written (or `None`); one-shot fighter actions return `bool`. Missing signatures raise explicit feature-unavailable errors, and GUI messages reflect clamped values or "No effect".
- **Online guard hardening:** `assert_offline()` now fails closed when the `OnlineLobby` signature is missing; all write APIs also call `require_symbols` for their feature symbol.
- **Win32 prototypes:** Added proper `argtypes`/`restype` for `EnumProcessModulesEx`, `GetForegroundWindow`, and `GetWindowThreadProcessId`.
- **Dead code removed:** Removed `compile_aob`/`re` import and `GameSnapshot.chara_points_sample`; `_prepare_aob` is cached with `lru_cache`.

### Improvements — GUI (`doa6lr_trainer.py`)
- **Toggle rollback:** `_safe_run` re-syncs toggles when detached or when an action fails, fixing checkboxes that stayed enabled while detached and later ran polling-only writes without hooks.
- **Score-multiplier input safety:** Invalid Spinbox values can no longer raise `TclError`; the field resets to 10 and the Spinbox is visibly disabled while "Force Max Gain" is enabled.
- **Tolerant, off-thread attach:** Attachment and `.text` scanning run on a background thread with exponential backoff (400 ms → 4 s), clear failure reasons (not running / access denied / scan failure), and missing-AOB reporting. Partial symbol resolution leaves unaffected features usable.
- **Adaptive polling & caching:** 300 ms fast polling in-match, 500 ms in menus / when the trainer is focused, 2 s global telemetry refresh, and telemetry paused entirely while backgrounded with no active cheats (hotkeys and liveness checks continue). Includes 2 s alive check + 2 s tree refresh, contiguous fighter block reads, and pointer caching.
- **UI polish:** Cheat controls are visually disabled when detached, online, guard-unavailable, or missing required signatures; slider applies on release; reward money/EXP telemetry is now displayed; settings (entries, multiplier, max mode, speed, hotkeys, geometry) persist to `doa6lr_settings.json`; diagnostics log to `doa6lr_trainer.log`; stale telemetry resets on detach; hotkey footer notes NumLock.
- **Clean lifecycle:** Force Rescan restores bytes, frees the cave, and detaches cleanly; exit cleanup remains idempotent.

### Improvements — Cheat Engine Table (`DOA6LR_Trainer.ct`)
- **Online guard parity:** Added in-cave online gates (`[online+0x8F8] >= 5`) to the ScoreMul and TimeScale hooks, matching Damage/Break hooks. The Lua timer now runs `doa6lr_enforce_online_lock` when online: neutralizes hook configs, disables Lua-managed Damage/Break hooks, restores ScoreMul/TimeScale jump bytes, and restores all static patch bytes (Timer1/2, Challenge1/2, QuestWin, QuestStars).
- **Force rescan actually rescans:** `doa6lr_init(force)` re-registers symbols when requested; the Initialize/Rescan entry calls `doa6lr_init(true)`.
- **Drain P2 Break one-shot** added (was previously only an uncalled Lua helper).
- **Removed redundancy:** Removed conflicting CE-native speedhack entries and the incomplete Character Points slots 0–3 group (the Set All one-shot remains).
- **Scanner parity:** Lua `aob_first` now requires a unique match (`res.Count == 1`); SaveData lookup range aligned to `0x20..0x54`; symbol addresses cached after init.
- **Leaner timer:** Process check every 4 ticks (1 s), fighter pointer refresh every 2 ticks, timer body wrapped in `pcall`, attach state fully reset on process change.
- Removed unreferenced `aob_first` first-match acceptance and verified all 16 AOB patterns, static patch bytes, and hook originals match Python via `verify.py`.

### Performance
- Per-snapshot steady-state `ReadProcessMemory` calls reduced from 25 (pre-refactor) to 4 fast / 9 full; fighter tree walk cached for 2 s with cached active byte; owner/reward/score globals cached for 2 s; `.text` scanned directly into the target bytearray buffer.
- Simulated 60 s polling workload (fake process, `benchmarks/bench.py`): active match 9.6x fewer RPM calls, menu/trainer-focused 12.4x, backgrounded 433x; wall-clock snapshot proxy ~4.2x faster.

### Verification & Tests
- Added [`verify.py`](verify.py) (9 stdlib checks: compile, CT XML/IDs, AOB parity, byte parity, patch site semantics, offsets/guard parity, feature symbol references, `_NODE_HEADER` layout, scanner/`AsmBuilder` fixups).
- Added 55 property tests under [`tests/`](tests/) with an in-memory fake Win32 process covering every bug fixed in this release plus prior invariants (offline guard, patch/hook restoration, ZF preservation, cave range, batched writes, adaptive cadence, settings roundtrip, CT wiring).
- Added [`benchmarks/bench.py`](benchmarks/bench.py).

## [1.1.0] - 2026-11-11

### Performance & Memory Engine ([`memory_engine.py`](memory_engine.py))
- **Native Win32 process lookup:** Replaced per-poll `tasklist.exe` subprocess spawning with `CreateToolhelp32Snapshot` / `Process32FirstW` / `Process32NextW` (`Win32Memory.find_pid_by_name`).
- **Anchored `.text` AOB scanner:** Read `.text` chunks directly into a single `bytearray` buffer and implemented `find_aob_unique` using C-level literal anchor scanning (`bytearray.find`) instead of backtracking wildcard-leading regexes.
- **Batched telemetry & writes:**
  - Added reusable `64`-byte scratch buffer and `read_struct` for contiguous game structs (`_PAIR_U64_SKIP8`, `_NODE_HEADER`, `_FIGHTER_BREAK`, `_FIGHTER_HEALTH`, `_OWNER_ECO`, `_REWARD_ECO`).
  - Removed unused `SaveData` character-point sampling from `read_snapshot()`.
  - Batched `set_all_character_points` (slots `0..34`) into a single contiguous `WriteProcessMemory` call and merged `+0x5B4`/`+0x5B8` clear writes in `refill_p1_health` into one `write_u64`.
- **Code cleanup:** Consolidated static inline patches via `_STATIC_PATCH_SPECS` / `_set_static_patch` and factored shared x64 hook assembly (`_emit_fighter_gate`, `_finalize_trampoline`) while preserving exact hook machine code.

### GUI Trainer ([`doa6lr_trainer.py`](doa6lr_trainer.py))
- **Adaptive poll interval:** Polls at `400 ms` while waiting for `DOA6LR.exe` and `120 ms` once attached.
- **Zero redundant snapshot / UI redraws:** Passes cached `fighter_ptr` into refill/drain helpers, updates `FighterSnapshot` values in place instead of triggering a second full memory snapshot, and caches pill/telemetry text & colors (`_set_if_changed`, `_style_pill`).
- **Input & lifecycle hardening:** Consolidated numeric profile setters into `_apply_numeric_entry` with graceful `ValueError` status reporting, cleared stale `_last_hotkey_state` when hotkeys are disabled/detached, and guarded exit cleanup against duplicate calls (`_cleaned`).

### Cheat Engine Table ([`DOA6LR_Trainer.ct`](DOA6LR_Trainer.ct))
- **Cached fighter symbols:** Extracted `read_fighter_node` out of the `250 ms` timer and added `sync_fighter_symbol` with `lastP1` / `lastP2` caching so `DOA6LR_P1Fighter` / `DOA6LR_P2Fighter` are only re-registered when pointers change.
- **Leaner timer loop:** Reused cached fighter pointers directly inside `OnTimer` via `write_p1_health`, `write_p1_break`, and `write_p2_break` instead of re-initializing on every tick.

---

## [1.0.0] - 2026-11-11

### Initial Release
- Added standalone Python 3 Tkinter GUI trainer (`doa6lr_trainer.py` + `memory_engine.py`) and Cheat Engine 7.x table (`DOA6LR_Trainer.ct`, CT v45).
- Implemented offline combat, challenge, Quest 3 Stars, Arcade/Survival score, custom game speed (`TimeScale`), and Money / Owner EXP / Character Points (`0..34`) cheats with automatic Online Safety Guard (`OnlineLobby + 0x8F8`) and byte restoration.
