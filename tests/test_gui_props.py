"""Property tests for doa6lr_trainer.py UI logic with a fake engine + hidden Tk root."""

from __future__ import annotations

import atexit
import logging
import math
import os
import random
import sys
import tempfile
import time
import tkinter as tk
import unittest
from pathlib import Path
from tkinter import ttk
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
TESTS = Path(__file__).resolve().parent
for p in (str(ROOT), str(TESTS)):
    if p not in sys.path:
        sys.path.insert(0, p)

import doa6lr_trainer as gui  # noqa: E402
import memory_engine as me  # noqa: E402
from fake_win32 import FakeWin32, make_fake_process  # noqa: E402


def widget_disabled(widget) -> bool:
    if isinstance(widget, ttk.Widget):
        return bool(widget.instate(["disabled"]))
    try:
        return str(widget.cget("state")) == "disabled"
    except tk.TclError:
        return False


def feature_widgets(app, feature: str):
    return [w for w, feats in app._registered_widgets if feature in feats]


class GuiPropTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.tmp = Path(cls._tmp.name)
        cls.log_path = cls.tmp / "trainer.log"

    @classmethod
    def tearDownClass(cls):
        logger = logging.getLogger("doa6lr_trainer")
        for handler in list(logger.handlers):
            logger.removeHandler(handler)
            try:
                handler.close()
            except Exception:
                pass
        cls._tmp.cleanup()

    def setUp(self):
        self._apps = []
        self._counter = 0

    def tearDown(self):
        for app, root in self._apps:
            try:
                atexit.unregister(app._cleanup_on_exit)
            except Exception:
                pass
            try:
                app._cleanup_on_exit()
            except Exception:
                pass
            try:
                for aid in root.tk.call("after", "info"):
                    try:
                        root.after_cancel(aid)
                    except tk.TclError:
                        pass
                root.destroy()
            except tk.TclError:
                pass

    def _make_app(self, engine=None):
        self._counter += 1
        root = tk.Tk()
        root.withdraw()
        if engine is None:
            engine = me.DOA6LRMemoryEngine(win32=FakeWin32())
        settings_path = self.tmp / f"settings_{self._counter}.json"
        app = gui.DOA6LRTrainerApp(root, engine=engine, settings_path=settings_path, log_path=self.log_path)
        self._apps.append((app, root))
        return app, root, settings_path

    # --------------------------------------------------------- toggles

    def test_toggle_before_attach_reverts(self):
        eng = me.DOA6LRMemoryEngine(win32=FakeWin32())
        app, _root, _sp = self._make_app(engine=eng)
        actions = [
            (app.var_p1_inf_hp, app._apply_dmg),
            (app.var_p2_ohko, app._apply_dmg),
            (app.var_p1_max_brk, app._apply_brk),
            (app.var_p2_empty_brk, app._apply_brk),
            (app.var_freeze_timer, app._apply_timer),
            (app.var_clear_chal, app._apply_challenges),
            (app.var_quest_3_stars, app._apply_quest_3_stars),
            (app.var_score_cheat, app._apply_score),
            (app.var_speed_cheat, app._apply_speed),
        ]
        rng = random.Random(7)
        for _ in range(20):
            chosen = [a for a in actions if rng.random() < 0.5]
            for var, _cb in chosen:
                var.set(True)
            if not chosen:
                chosen = [actions[0]]
                chosen[0][0].set(True)
            chosen[rng.randrange(len(chosen))][1]()
            for var, _cb in actions:
                self.assertFalse(var.get())
            self.assertEqual(app.lbl_status_msg.get(), "DOA6LR.exe not attached yet.")
            self.assertFalse(eng.installed_hooks)
            self.assertFalse(eng.installed_patches)

    def test_safe_run_syncs_toggles_on_errors(self):
        # online guard error
        proc = make_fake_process(seed=101)
        eng = proc.attached_engine()
        app, _root, _sp = self._make_app(engine=eng)
        proc.set_online_flag(1)
        app.var_p1_inf_hp.set(True)
        app.var_freeze_timer.set(True)
        app._apply_dmg()
        self.assertFalse(app.var_p1_inf_hp.get())
        self.assertFalse(app.var_freeze_timer.get())
        self.assertIn("Blocked/Error", app.lbl_status_msg.get())
        self.assertFalse(eng.installed_hooks)

        # missing symbol error
        subset = [n for n in me.AOBS if n != "ApplyDamage"]
        proc2 = make_fake_process(seed=102, include_aobs=subset)
        eng2 = proc2.attached_engine()
        app2, _root2, _sp2 = self._make_app(engine=eng2)
        app2.var_p1_inf_hp.set(True)
        app2._apply_dmg()
        self.assertFalse(app2.var_p1_inf_hp.get())
        self.assertIn("ApplyDamage", app2.lbl_status_msg.get())
        self.assertFalse(eng2.installed_hooks)

    def test_numeric_entry_messages_clamp_invalid_and_no_effect(self):
        proc = make_fake_process(seed=103)
        eng = proc.attached_engine()
        app, _root, _sp = self._make_app(engine=eng)
        rng = random.Random(13)
        for _ in range(25):
            big = rng.randint(999999999, 10**12)
            app.entry_money.set(str(big))
            app._apply_numeric_entry(
                app.entry_money, eng.set_money, lambda v: f"Money set to {v:,}"
            )
            self.assertEqual(app.lbl_status_msg.get(), "Money set to 999,999,999")
            self.assertEqual(proc.win32.read_u32(proc.addrs["owner"]), 999999999)
            val = rng.randint(0, 999999999)
            app.entry_exp.set(f"{val:,}")
            app._apply_numeric_entry(
                app.entry_exp, eng.set_owner_exp, lambda v: f"Owner EXP set to {v:,}"
            )
            self.assertEqual(app.lbl_status_msg.get(), f"Owner EXP set to {val:,}")

        for bad in ("abc", "", "12.5", "--"):
            app.entry_money.set(bad)
            app._apply_numeric_entry(app.entry_money, eng.set_money, lambda v: f"{v}")
            self.assertIn("Invalid number", app.lbl_status_msg.get())

        # no effect paths
        proc.set_owner_ptr_zero()
        app.entry_money.set("500")
        app._apply_numeric_entry(app.entry_money, eng.set_money, lambda v: f"Money set to {v:,}")
        self.assertIn("No effect", app.lbl_status_msg.get())
        self.assertNotIn("Money set", app.lbl_status_msg.get())
        app._preset_max_economy()
        self.assertIn("No effect", app.lbl_status_msg.get())
        app.entry_score.set("777")
        app._apply_numeric_entry(
            app.entry_score, eng.set_live_score, lambda v: f"Live Course Score set to {v:,}"
        )
        self.assertIn("No effect", app.lbl_status_msg.get())

    def test_score_multiplier_never_raises_tcl_error(self):
        proc = make_fake_process(seed=104)
        eng = proc.attached_engine()
        app, _root, _sp = self._make_app(engine=eng)
        for exc in (tk.TclError("bad"), ValueError("bad")):
            with mock.patch.object(app.var_score_mult, "get", side_effect=exc):
                app._apply_score()  # must not propagate
            app.var_score_mult.set(99999)
        self.assertEqual(app.var_score_mult.get(), 99999)
        with mock.patch.object(app.var_score_mult, "get", side_effect=tk.TclError("bad")):
            app._apply_score()
        self.assertEqual(app.var_score_mult.get(), 10)
        self.assertIn("Score cheat", app.lbl_status_msg.get())

    # --------------------------------------------------------- guard / controls

    def test_online_autodisable_restores_and_locks_controls(self):
        proc = make_fake_process(seed=105)
        eng = proc.attached_engine()
        app, _root, _sp = self._make_app(engine=eng)
        app._update_ui_from_snapshot(eng.read_snapshot())
        self.assertTrue(any(not widget_disabled(w) for w in feature_widgets(app, "damage")))

        self.assertTrue(eng.set_freeze_timer(True))
        self.assertTrue(eng.set_damage_flags(True, False))
        app.var_freeze_timer.set(True)
        app.var_p1_inf_hp.set(True)
        patch_va = eng.syms.timer1_patch_va
        hook_va = eng.syms.apply_dmg_va
        self.assertEqual(proc.win32.read_direct(patch_va, 5), b"\x90" * 5)
        self.assertEqual(proc.win32.read_u8(hook_va), 0xE9)

        proc.set_online_flag(0)
        snap = eng.read_snapshot()
        app._update_ui_from_snapshot(snap)
        self.assertFalse(eng.installed_hooks)
        self.assertFalse(eng.installed_patches)
        self.assertFalse(app.var_freeze_timer.get())
        self.assertFalse(app.var_p1_inf_hp.get())
        self.assertIn("ONLINE DETECTED", app.lbl_guard_var.get())
        self.assertEqual(proc.win32.read_direct(patch_va, 5), me._STATIC_PATCH_SPECS["freeze_timer"][0][1])
        self.assertEqual(
            proc.win32.read_direct(hook_va, 7), me._HOOK_CANONICAL["ApplyDamage"]
        )
        for widget, _features in app._registered_widgets:
            self.assertTrue(widget_disabled(widget))

    def test_guard_unavailable_when_online_symbol_missing(self):
        subset = [n for n in me.AOBS if n != "OnlineLobby"]
        proc = make_fake_process(seed=106, include_aobs=subset)
        eng = proc.attached_engine()
        app, _root, _sp = self._make_app(engine=eng)
        app.var_p1_inf_hp.set(True)
        app._update_ui_from_snapshot(eng.read_snapshot())
        self.assertIn("GUARD UNAVAILABLE", app.lbl_guard_var.get())
        self.assertFalse(app.var_p1_inf_hp.get())
        for widget, _features in app._registered_widgets:
            self.assertTrue(widget_disabled(widget))

    def test_feature_lock_states(self):
        proc = make_fake_process(seed=107)
        eng = proc.attached_engine()
        app, _root, _sp = self._make_app(engine=eng)
        app._update_ui_from_snapshot(eng.read_snapshot())
        for feature in ("damage", "break", "freeze_timer", "score", "speed", "money", "exp", "character_points", "fighter_oneshot"):
            widgets = feature_widgets(app, feature)
            self.assertTrue(widgets)
            enabled_flags = [not widget_disabled(w) for w in widgets]
            if feature == "score":
                # spinbox is disabled while Force Max is on; the toggle itself is enabled
                self.assertTrue(any(enabled_flags))
                self.assertTrue(widget_disabled(app.spin_score_mult))
            else:
                self.assertTrue(all(enabled_flags), f"{feature} should be fully enabled")
        app.var_score_max_mode.set(False)
        app._on_score_max_toggle()
        self.assertFalse(widget_disabled(app.spin_score_mult))

        subset = [n for n in me.AOBS if n not in ("ScoreMul", "Timer1")]
        proc2 = make_fake_process(seed=108, include_aobs=subset)
        eng2 = proc2.attached_engine()
        app2, _root2, _sp2 = self._make_app(engine=eng2)
        app2._update_ui_from_snapshot(eng2.read_snapshot())
        for w in feature_widgets(app2, "score"):
            self.assertTrue(widget_disabled(w))
        for w in feature_widgets(app2, "freeze_timer"):
            self.assertTrue(widget_disabled(w))
        for w in feature_widgets(app2, "damage"):
            self.assertFalse(widget_disabled(w))
        for w in feature_widgets(app2, "fighter_oneshot"):
            self.assertFalse(widget_disabled(w))

    # --------------------------------------------------------- rescan / cleanup

    def test_force_rescan_frees_cave_and_restores(self):
        proc = make_fake_process(seed=109)
        eng = proc.attached_engine()
        app, _root, _sp = self._make_app(engine=eng)
        for i in range(4):
            if not eng.is_attached:
                self.assertTrue(eng.attach())
            if i % 2 == 0:
                self.assertTrue(eng.set_freeze_timer(True))
            self.assertTrue(eng.set_damage_flags(True, False))
            self.assertGreater(eng.cave_base, 0)
            app.var_freeze_timer.set(True)
            app._force_rescan()
            self.assertFalse(eng.is_attached)
            self.assertEqual(len(proc.win32.allocations), len(proc.win32.frees))
            self.assertFalse(app.var_freeze_timer.get())
            self.assertFalse(app.var_p1_inf_hp.get())
            self.assertIn("rescanning", app.lbl_status_msg.get())

    def test_force_rescan_byte_integrity_via_process_addrs(self):
        proc = make_fake_process(seed=110)
        eng = proc.attached_engine()
        app, _root, _sp = self._make_app(engine=eng)
        sites = {}
        eng.ensure_cave_page()
        self.assertTrue(eng.set_freeze_timer(True))
        self.assertTrue(eng.set_damage_flags(True, False))
        for attr, orig, _repl in me._STATIC_PATCH_SPECS["freeze_timer"]:
            sites[getattr(eng.syms, attr)] = orig
        sites[eng.syms.apply_dmg_va] = me._HOOK_CANONICAL["ApplyDamage"]
        app._force_rescan()
        for va, orig in sites.items():
            self.assertEqual(proc.win32.read_direct(va, len(orig)), orig)
        self.assertEqual(len(proc.win32.allocations), len(proc.win32.frees))

    def test_disable_all_and_cleanup_idempotent(self):
        proc = make_fake_process(seed=111)
        eng = proc.attached_engine()
        app, _root, _sp = self._make_app(engine=eng)
        app.var_freeze_timer.set(True)
        app.var_p1_inf_hp.set(True)
        self.assertTrue(eng.set_freeze_timer(True))
        self.assertTrue(eng.set_damage_flags(True, False))
        app.disable_all_cheats()
        self.assertFalse(eng.installed_hooks)
        self.assertFalse(eng.installed_patches)
        self.assertFalse(app.var_freeze_timer.get())
        self.assertFalse(app.var_p1_inf_hp.get())
        self.assertEqual(
            proc.win32.read_direct(eng.syms.timer1_patch_va, 5),
            me._STATIC_PATCH_SPECS["freeze_timer"][0][1],
        )
        eng.set_freeze_timer(True)
        app._cleanup_on_exit()
        self.assertIsNone(eng.handle)
        closes = proc.win32.close_calls
        app._cleanup_on_exit()
        self.assertEqual(proc.win32.close_calls, closes)
        self.assertEqual(len(proc.win32.allocations), len(proc.win32.frees))

    # --------------------------------------------------------- settings

    def test_settings_roundtrip_and_helpers(self):
        rng = random.Random(117)
        for i in range(25):
            data = {
                "entry_money": str(rng.randrange(0, 10**9)),
                "entry_exp": str(rng.randrange(0, 10**8)),
                "entry_cp": str(rng.randrange(0, 10**6)),
                "entry_score": str(rng.randrange(0, 10**8)),
                "score_mult": rng.randint(2, 1000),
                "score_max_mode": rng.random() < 0.5,
                "speed_scale": round(rng.uniform(0.25, 3.0), 2),
                "hotkeys_enabled": rng.random() < 0.5,
                "geometry": rng.choice(["920x700", "1000x800+10+20", ""]),
            }
            path = self.tmp / f"settings_roundtrip_{i}.json"
            self.assertTrue(gui.save_settings(path, data))
            loaded = gui.load_settings(path)
            for key, value in data.items():
                self.assertEqual(loaded[key], value)
        bad = self.tmp / "corrupt.json"
        bad.write_text("{not valid json", encoding="utf-8")
        self.assertEqual(gui.load_settings(bad), gui.DEFAULT_SETTINGS)

        self.assertEqual(gui.sanitize_int("abc", 10, 2, 1000), 10)
        self.assertEqual(gui.sanitize_int(5000, 10, 2, 1000), 1000)
        self.assertEqual(gui.sanitize_float("nan", 1.5, 0.25, 3.0), 1.5)
        self.assertEqual(gui.sanitize_float(float("nan"), 1.5, 0.25, 3.0), 1.5)
        self.assertEqual(gui.sanitize_float(0.0, 1.5, 0.25, 3.0), 0.25)
        self.assertIs(gui.sanitize_bool("yes", True), True)
        self.assertEqual(gui.sanitize_str(123, "x"), "x")

    def test_gui_persists_settings(self):
        sp = self.tmp / "gui_persist.json"
        pre = dict(gui.DEFAULT_SETTINGS)
        pre.update(
            {
                "entry_money": "123456",
                "entry_exp": "654321",
                "entry_cp": "4242",
                "entry_score": "8888",
                "score_mult": 77,
                "score_max_mode": False,
                "speed_scale": 2.25,
                "hotkeys_enabled": False,
            }
        )
        gui.save_settings(sp, pre)
        root = tk.Tk()
        root.withdraw()
        app = gui.DOA6LRTrainerApp(root, engine=me.DOA6LRMemoryEngine(win32=FakeWin32()), settings_path=sp, log_path=self.log_path)
        self._apps.append((app, root))
        self.assertEqual(app.entry_money.get(), "123456")
        self.assertEqual(app.entry_exp.get(), "654321")
        self.assertEqual(app.entry_cp.get(), "4242")
        self.assertEqual(app.entry_score.get(), "8888")
        self.assertEqual(app.var_score_mult.get(), 77)
        self.assertFalse(app.var_score_max_mode.get())
        self.assertAlmostEqual(app.var_speed_scale.get(), 2.25, places=3)
        self.assertFalse(app._hotkeys_enabled.get())
        app.entry_money.set("999")
        app.var_score_mult.set(250)
        app.var_speed_scale.set(0.5)
        app._hotkeys_enabled.set(True)
        app._save_settings()

        root2 = tk.Tk()
        root2.withdraw()
        app2 = gui.DOA6LRTrainerApp(root2, engine=me.DOA6LRMemoryEngine(win32=FakeWin32()), settings_path=sp, log_path=self.log_path)
        self._apps.append((app2, root2))
        self.assertEqual(app2.entry_money.get(), "999")
        self.assertEqual(app2.var_score_mult.get(), 250)
        self.assertAlmostEqual(app2.var_speed_scale.get(), 0.5, places=3)
        self.assertTrue(app2._hotkeys_enabled.get())

    # --------------------------------------------------------- attach / worker

    def test_attach_backoff_property_and_worker(self):
        prev = 0
        for attempts in range(1, 25):
            delay = gui.attach_backoff_ms(attempts)
            self.assertGreaterEqual(delay, prev)
            self.assertGreaterEqual(delay, gui.POLL_WAITING_MS)
            self.assertLessEqual(delay, gui.POLL_BACKOFF_MAX_MS)
            prev = delay
        self.assertEqual(gui.attach_backoff_ms(0), gui.POLL_WAITING_MS)

        app, _root, _sp = self._make_app()
        gen = app._attach_generation
        app._attach_queue.put((gen, False, "DOA6LR.exe is not running."))
        app._drain_attach_results()
        self.assertEqual(app._attach_attempts, 1)
        self.assertGreater(app._next_attach_at, time.monotonic() - 1.0)
        self.assertEqual(app.lbl_status_msg.get(), "Waiting for DOA6LR.exe...")
        self.assertFalse(app._attach_inflight)
        # stale generation result ignored
        app._attach_generation = 50
        before = app._attach_attempts
        app._attach_queue.put((49, True, ""))
        app._drain_attach_results()
        self.assertEqual(app._attach_attempts, before)
        self.assertFalse(app.engine.is_attached)

        # real background worker with a running fake process
        proc = make_fake_process(seed=120)
        eng = proc.engine()
        app2, _root2, _sp2 = self._make_app(engine=eng)
        app2._start_attach()
        assert app2._attach_thread is not None
        app2._attach_thread.join(timeout=3.0)
        self.assertFalse(app2._attach_thread.is_alive())
        app2._drain_attach_results()
        self.assertTrue(eng.is_attached)
        self.assertIn("Attached to DOA6LR.exe", app2.lbl_status_msg.get())
        self.assertEqual(app2._attach_attempts, 0)
        self.assertFalse(app2._attach_inflight)

    # --------------------------------------------------------- hotkeys

    def test_hotkey_rising_edge_and_stale_state(self):
        proc = make_fake_process(seed=121)
        eng = proc.attached_engine()
        app, _root, _sp = self._make_app(engine=eng)
        proc.win32.keys_down.add(gui.VK_NUMPAD1)
        app._poll_hotkeys()
        self.assertTrue(app.var_p1_inf_hp.get())
        self.assertIn("apply_dmg", eng.installed_hooks)
        app._poll_hotkeys()  # key held: no re-toggle
        self.assertTrue(app.var_p1_inf_hp.get())
        proc.win32.keys_down.clear()
        app._poll_hotkeys()
        proc.win32.keys_down.add(gui.VK_NUMPAD1)
        app._poll_hotkeys()
        self.assertFalse(app.var_p1_inf_hp.get())
        self.assertNotIn("apply_dmg", eng.installed_hooks)

        proc.win32.keys_down.add(gui.VK_NUMPAD4)
        app._poll_hotkeys()
        self.assertTrue(app.var_p2_ohko.get())
        app.engine.detach(restore_patches=False)
        app._poll_hotkeys()
        self.assertFalse(app._last_hotkey_state)

        proc2 = make_fake_process(seed=122)
        eng2 = proc2.attached_engine()
        app2, _root2, _sp2 = self._make_app(engine=eng2)
        proc2.win32.keys_down.add(gui.VK_NUMPAD2)
        app2._poll_hotkeys()
        self.assertTrue(app2.var_p1_max_brk.get())
        app2._hotkeys_enabled.set(False)
        app2._poll_hotkeys()
        self.assertFalse(app2._last_hotkey_state)

    # --------------------------------------------------------- telemetry / policy

    def test_telemetry_display_and_merge_and_policy(self):
        proc = make_fake_process(seed=123)
        eng = proc.attached_engine()
        app, _root, _sp = self._make_app(engine=eng)
        snap = eng.read_snapshot()
        app._update_ui_from_snapshot(snap)
        eco = app.lbl_eco_stats.get()
        self.assertIn(f"Reward: {proc.values['reward_money']:,} / {proc.values['reward_exp']:,}", eco)
        self.assertIn(f"Money: {proc.values['money']:,}", eco)
        self.assertIn("OFFLINE SAFE (FLAG 5)", app.lbl_guard_var.get())
        p1 = proc.values["p1"]
        assert isinstance(p1, dict)
        self.assertIn(f"HP: {max(0, p1['max_hp'] - p1['damage_taken'])} / {p1['max_hp']}", app.lbl_p1_stats.get())

        rng = random.Random(55)
        for _ in range(30):
            fast = me.GameSnapshot(
                attached=True,
                pid=rng.randint(1, 1000),
                offline=rng.random() < 0.5,
                online_flag=rng.randint(0, 255),
                in_match=rng.random() < 0.5,
                p1=me.FighterSnapshot(rng.randint(1, 99), 1, 2, 3, 4, 5, 6),
            )
            fast_p1 = fast.p1
            glob = me.GameSnapshot(
                money=rng.randint(0, 1000),
                owner_exp=rng.randint(0, 1000),
                reward_money=rng.randint(0, 1000),
                reward_exp=rng.randint(0, 1000),
                frame_speed=rng.random(),
                live_score=rng.randint(0, 10**6),
                p1=None,
            )
            merged = gui.merge_global_snapshot(fast, glob)
            self.assertIs(merged.p1, fast_p1)
            self.assertEqual(merged.offline, fast.offline)
            self.assertEqual(merged.in_match, fast.in_match)
            self.assertEqual(merged.money, glob.money)
            self.assertEqual(merged.owner_exp, glob.owner_exp)
            self.assertEqual(merged.reward_money, glob.reward_money)
            self.assertEqual(merged.reward_exp, glob.reward_exp)
            self.assertEqual(merged.frame_speed, glob.frame_speed)
            self.assertEqual(merged.live_score, glob.live_score)
            self.assertIs(gui.merge_global_snapshot(fast, None), fast)

        # snapshot cadence policy
        in_match_true = me.GameSnapshot(attached=True, in_match=True, p1=me.FighterSnapshot(1, 0, 100, 0, 10, 0, 1))
        in_match_false = me.GameSnapshot(attached=True, in_match=False, p1=me.FighterSnapshot(1, 0, 100, 0, 10, 0, 0))
        eng.w32.foreground = eng.pid
        self.assertAlmostEqual(app._snapshot_interval_s(in_match_true), gui.POLL_FAST_MS / 1000.0)
        self.assertAlmostEqual(app._snapshot_interval_s(in_match_false), gui.POLL_ACTIVE_MS / 1000.0)
        eng.w32.foreground = os.getpid()
        self.assertAlmostEqual(app._snapshot_interval_s(in_match_false), gui.POLL_ACTIVE_MS / 1000.0)
        eng.w32.foreground = 0x7FFFFFFF
        for var in app._toggle_vars:
            var.set(False)
        self.assertAlmostEqual(app._snapshot_interval_s(in_match_false), gui.POLL_BACKGROUND_MS / 1000.0)
        app.var_speed_cheat.set(True)
        self.assertAlmostEqual(app._snapshot_interval_s(in_match_false), gui.POLL_ACTIVE_MS / 1000.0)

    def test_background_pause_skips_snapshot_reads_and_resumes(self):
        proc = make_fake_process(seed=124)
        eng = proc.attached_engine()
        app, _root, _sp = self._make_app(engine=eng)
        now = time.monotonic()
        app._next_alive_check_at = now + 100.0
        app._next_snapshot_at = 0.0
        proc.win32.foreground = 0x7FFFFFFF  # neither game nor trainer focused
        for var in app._toggle_vars:
            var.set(False)
        proc.win32.reset_counters()
        app._tick_attached(now)
        self.assertTrue(app._paused)
        self.assertEqual(proc.win32.rpm_read_calls, 0)
        # resume when game regains focus
        proc.win32.foreground = eng.pid
        app._tick_attached(now + 0.01)
        self.assertFalse(app._paused)
        self.assertGreater(proc.win32.rpm_read_calls, 0)
        # active cheat keeps polling even when backgrounded
        proc.win32.foreground = 0x7FFFFFFF
        app.var_speed_cheat.set(True)
        app._next_snapshot_at = 0.0
        proc.win32.reset_counters()
        app._tick_attached(now + 0.02)
        self.assertFalse(app._paused)
        self.assertGreater(proc.win32.rpm_read_calls, 0)

    def test_log_file_written(self):
        self.assertTrue(self.log_path.exists())
        self.assertGreater(self.log_path.stat().st_size, 0)


if __name__ == "__main__":
    unittest.main()
