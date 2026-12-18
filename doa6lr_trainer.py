"""
Standalone GUI Game Trainer for Dead or Alive 6 Last Round (DOA6LR.exe).
Offline / single-player only — automatically enforces online safety guard
and cleanly restores all original game bytes on disable or exit.
"""

from __future__ import annotations

import atexit
import json
import logging
import os
import queue
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import ttk
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

from memory_engine import DOA6LRMemoryEngine, GameSnapshot


# Win32 Virtual-Key codes for Numpad 0..9
VK_NUMPAD0 = 0x60
VK_NUMPAD1 = 0x61
VK_NUMPAD2 = 0x62
VK_NUMPAD3 = 0x63
VK_NUMPAD4 = 0x64
VK_NUMPAD5 = 0x65
VK_NUMPAD6 = 0x66
VK_NUMPAD7 = 0x67
VK_NUMPAD8 = 0x68
VK_NUMPAD9 = 0x69

# Adaptive polling cadence
POLL_FAST_MS = 300
POLL_ACTIVE_MS = 500
POLL_BACKGROUND_MS = 1500
POLL_WAITING_MS = 400
POLL_BACKOFF_MAX_MS = 4000
POLL_TICK_MS = 120
POLL_REATTACH_CHECK_MS = 40
ALIVE_CHECK_INTERVAL_S = 2.0
GLOBAL_REFRESH_INTERVAL_S = 2.0

SETTINGS_DEFAULT_PATH = Path(__file__).with_name("doa6lr_settings.json")
LOG_DEFAULT_PATH = Path(__file__).with_name("doa6lr_trainer.log")

DEFAULT_SETTINGS: Dict[str, Any] = {
    "entry_money": "999999999",
    "entry_exp": "99999999",
    "entry_cp": "999999",
    "entry_score": "99999999",
    "score_mult": 10,
    "score_max_mode": True,
    "speed_scale": 1.5,
    "hotkeys_enabled": True,
    "geometry": "",
}

FEATURE_REQUIREMENTS: Dict[str, Tuple[str, ...]] = {
    "damage": ("ApplyDamage", "FighterMap"),
    "break": ("BreakHelper", "FighterMap"),
    "fighter_oneshot": ("FighterMap",),
    "freeze_timer": ("Timer1", "Timer2"),
    "clear_challenges": ("Challenge1", "Challenge2"),
    "quest_3_stars": ("QuestWin", "QuestStars"),
    "score": ("ScoreMul",),
    "speed": ("TimeScale",),
    "money": ("OwnerStruct",),
    "exp": ("OwnerStruct",),
    "character_points": ("SaveData",),
    "live_score": ("ScoreMul",),
}


def load_settings(path: Union[str, Path]) -> Dict[str, Any]:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            merged = dict(DEFAULT_SETTINGS)
            merged.update(data)
            return merged
    except (OSError, ValueError):
        pass
    return dict(DEFAULT_SETTINGS)


def save_settings(path: Union[str, Path], settings: Dict[str, Any]) -> bool:
    try:
        target = Path(path)
        tmp = target.with_suffix(target.suffix + ".tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(settings, fh, indent=2, sort_keys=True)
        os.replace(tmp, target)
        return True
    except OSError:
        return False


def attach_backoff_ms(attempts: int) -> int:
    if attempts <= 0:
        return POLL_WAITING_MS
    delay = POLL_WAITING_MS * (2 ** min(attempts - 1, 6))
    return min(int(delay), POLL_BACKOFF_MAX_MS)


def sanitize_str(value: Any, default: str) -> str:
    return value if isinstance(value, str) else default


def sanitize_int(value: Any, default: int, lo: int, hi: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, parsed))


def sanitize_float(value: Any, default: float, lo: float, hi: float) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    if parsed != parsed:  # NaN
        return default
    return max(lo, min(hi, parsed))


def sanitize_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    return default


def merge_global_snapshot(fast: GameSnapshot, glob: Optional[GameSnapshot]) -> GameSnapshot:
    if glob is None:
        return fast
    fast.money = glob.money
    fast.owner_exp = glob.owner_exp
    fast.reward_money = glob.reward_money
    fast.reward_exp = glob.reward_exp
    fast.frame_speed = glob.frame_speed
    fast.live_score = glob.live_score
    return fast


def setup_logging(path: Optional[Union[str, Path]] = None) -> logging.Logger:
    logger = logging.getLogger("doa6lr_trainer")
    logger.setLevel(logging.INFO)
    if not logger.handlers:
        try:
            handler = logging.FileHandler(path or LOG_DEFAULT_PATH, encoding="utf-8")
            handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
            logger.addHandler(handler)
        except OSError:
            logger.addHandler(logging.NullHandler())
    return logger


def set_widget_enabled(widget: tk.Widget, enabled: bool) -> None:
    try:
        if isinstance(widget, ttk.Widget):
            widget.state(["!disabled"] if enabled else ["disabled"])
        else:
            widget.configure(state="normal" if enabled else "disabled")
    except tk.TclError:
        pass


class DOA6LRTrainerApp:
    """Tkinter trainer GUI driving DOA6LRMemoryEngine."""

    BG = "#12151C"
    CARD_BG = "#1B202B"
    CARD_BORDER = "#2B3242"
    FG = "#E8ECF4"
    MUTED = "#93A0B8"
    ACCENT = "#4F8CFF"
    GREEN = "#35C47C"
    RED = "#F25F5C"
    RED_BG = "#382529"
    GREEN_BG = "#1D3329"

    def __init__(
        self,
        root: tk.Tk,
        engine: Optional[DOA6LRMemoryEngine] = None,
        settings_path: Optional[Union[str, Path]] = None,
        log_path: Optional[Union[str, Path]] = None,
    ) -> None:
        self.root = root
        self.settings_path = Path(settings_path) if settings_path else SETTINGS_DEFAULT_PATH
        self.log = setup_logging(log_path)
        settings = load_settings(self.settings_path)

        self.root.title("Dead or Alive 6 Last Round — Offline Trainer (DOA6LR.exe)")
        self.root.geometry("920x700")
        self.root.minsize(860, 640)
        self.root.configure(bg=self.BG)
        saved_geometry = sanitize_str(settings.get("geometry"), "")
        if saved_geometry:
            try:
                self.root.geometry(saved_geometry)
            except tk.TclError:
                pass

        self.engine = engine if engine is not None else DOA6LRMemoryEngine()
        self._cleaned = False
        self._closing = False
        atexit.register(self._cleanup_on_exit)

        self._hotkeys_enabled = tk.BooleanVar(value=sanitize_bool(settings.get("hotkeys_enabled"), True))
        self._last_hotkey_state: Dict[int, bool] = {}
        self._ui_cache: Dict[str, object] = {}

        # Background attach state
        self._attach_lock = threading.Lock()
        self._attach_inflight = False
        self._attach_generation = 0
        self._attach_attempts = 0
        self._next_attach_at = 0.0
        self._attach_thread: Optional[threading.Thread] = None
        self._attach_queue: "queue.Queue[Tuple[int, bool, str]]" = queue.Queue()
        self._last_attach_error = ""

        # Polling / snapshot state
        self._snap = GameSnapshot(attached=False)
        self._global_snap: Optional[GameSnapshot] = None
        self._next_snapshot_at = 0.0
        self._next_alive_check_at = 0.0
        self._next_global_at = 0.0
        self._paused = False
        self._last_control_ctx: Tuple[bool, bool, Tuple[str, ...]] = (False, True, ())
        self._widget_state_cache: Dict[int, bool] = {}
        self._registered_widgets: List[Tuple[tk.Widget, Tuple[str, ...]]] = []

        self._speed_dragging = False
        self._suppress_scale_cmd = False

        # Toggle states
        self.var_p1_inf_hp = tk.BooleanVar(value=False)
        self.var_p1_max_brk = tk.BooleanVar(value=False)
        self.var_p2_ohko = tk.BooleanVar(value=False)
        self.var_p2_empty_brk = tk.BooleanVar(value=False)
        self.var_freeze_timer = tk.BooleanVar(value=False)
        self.var_clear_chal = tk.BooleanVar(value=False)
        self.var_quest_3_stars = tk.BooleanVar(value=False)
        self.var_score_cheat = tk.BooleanVar(value=False)
        self.var_score_max_mode = tk.BooleanVar(value=sanitize_bool(settings.get("score_max_mode"), True))
        self.var_score_mult = tk.IntVar(value=sanitize_int(settings.get("score_mult"), 10, 2, 1000))
        self.var_speed_cheat = tk.BooleanVar(value=False)
        self.var_speed_scale = tk.DoubleVar(
            value=sanitize_float(settings.get("speed_scale"), 1.5, 0.25, 3.0)
        )

        self._toggle_vars: Tuple[tk.BooleanVar, ...] = (
            self.var_p1_inf_hp,
            self.var_p1_max_brk,
            self.var_p2_ohko,
            self.var_p2_empty_brk,
            self.var_freeze_timer,
            self.var_clear_chal,
            self.var_quest_3_stars,
            self.var_score_cheat,
            self.var_speed_cheat,
        )

        # Profile input fields
        self.entry_money = tk.StringVar(value=sanitize_str(settings.get("entry_money"), "999999999"))
        self.entry_exp = tk.StringVar(value=sanitize_str(settings.get("entry_exp"), "99999999"))
        self.entry_cp = tk.StringVar(value=sanitize_str(settings.get("entry_cp"), "999999"))
        self.entry_score = tk.StringVar(value=sanitize_str(settings.get("entry_score"), "99999999"))

        # Live telemetry variables
        self.lbl_attach_var = tk.StringVar(value="WAITING FOR DOA6LR.EXE...")
        self.lbl_guard_var = tk.StringVar(value="OFFLINE GUARD READY")
        self.lbl_match_var = tk.StringVar(value="MENU")
        self.lbl_p1_stats = tk.StringVar(value="Fighter 1 unavailable")
        self.lbl_p2_stats = tk.StringVar(value="Fighter 2 unavailable")
        self.lbl_eco_stats = tk.StringVar(
            value="Money: --   |   Owner EXP: --   |   Reward: -- / --   |   Live Score: --   |   FrameSpd: --"
        )
        self.lbl_status_msg = tk.StringVar(
            value="Offline single-player trainer ready. Waiting to attach..."
        )

        self._build_styles()
        self._build_ui()
        self._update_controls_state(False, True, ())

        self._hotkey_actions: Dict[int, Callable[[], None]] = {
            VK_NUMPAD1: lambda: self._flip_bool(self.var_p1_inf_hp, self._apply_dmg),
            VK_NUMPAD2: lambda: self._flip_bool(self.var_p1_max_brk, self._apply_brk),
            VK_NUMPAD3: lambda: self._safe_run(self.engine.refill_p1_break, "Refilled P1 Break Gauge to max."),
            VK_NUMPAD4: lambda: self._flip_bool(self.var_p2_ohko, self._apply_dmg),
            VK_NUMPAD5: lambda: self._flip_bool(self.var_p2_empty_brk, self._apply_brk),
            VK_NUMPAD6: lambda: self._flip_bool(self.var_freeze_timer, self._apply_timer),
            VK_NUMPAD7: lambda: self._flip_bool(self.var_clear_chal, self._apply_challenges),
            VK_NUMPAD8: lambda: self._flip_bool(self.var_score_cheat, self._apply_score),
            VK_NUMPAD9: lambda: self._preset_speed(0.4),
            VK_NUMPAD0: lambda: self._preset_speed(2.0),
        }
        self.log.info("Trainer UI initialized")

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(150, self._poll_loop)

    # ------------------------------------------------------------------ UI

    def _build_styles(self) -> None:
        style = ttk.Style()
        style.theme_use("clam")
        style.configure("TFrame", background=self.BG)
        style.configure("Card.TFrame", background=self.CARD_BG)
        style.configure("Header.TLabel", background=self.BG, foreground=self.FG, font=("Segoe UI", 14, "bold"))
        style.configure("Section.TLabel", background=self.CARD_BG, foreground=self.ACCENT, font=("Segoe UI", 10, "bold"))
        style.configure("Body.TLabel", background=self.CARD_BG, foreground=self.FG, font=("Segoe UI", 9))
        style.configure("Muted.TLabel", background=self.CARD_BG, foreground=self.MUTED, font=("Segoe UI", 9))
        style.configure("Toggle.TCheckbutton", background=self.CARD_BG, foreground=self.FG, font=("Segoe UI", 9))
        style.map("Toggle.TCheckbutton", background=[("active", self.CARD_BG)], foreground=[("active", self.ACCENT)])
        style.configure("TSpinbox", fieldbackground="#12151C", foreground=self.FG)

    def _register(self, widget: tk.Widget, features: Tuple[str, ...]) -> None:
        if features:
            self._registered_widgets.append((widget, features))

    def _card(self, parent: tk.Misc, title: str) -> tk.Frame:
        outer = tk.Frame(
            parent,
            bg=self.CARD_BG,
            highlightbackground=self.CARD_BORDER,
            highlightthickness=1,
            padx=12,
            pady=10,
        )
        ttk.Label(outer, text=title, style="Section.TLabel").pack(anchor="w", pady=(0, 8))
        return outer

    def _pill(self, parent: tk.Misc, var: tk.StringVar, bg: str, fg: str, padx_right: int = 4) -> tk.Label:
        lbl = tk.Label(
            parent,
            textvariable=var,
            bg=bg,
            fg=fg,
            font=("Segoe UI", 8, "bold"),
            padx=8,
            pady=4,
        )
        lbl.pack(side="left", padx=(4, padx_right))
        return lbl

    def _build_ui(self) -> None:
        # Top header bar
        hdr = tk.Frame(self.root, bg=self.BG, padx=16, pady=12)
        hdr.pack(fill="x")
        ttk.Label(hdr, text="DEAD OR ALIVE 6 Last Round — Offline Trainer", style="Header.TLabel").pack(side="left")

        pills = tk.Frame(hdr, bg=self.BG)
        pills.pack(side="right")
        self.pill_match = self._pill(pills, self.lbl_match_var, "#262C3A", self.MUTED)
        self.pill_guard = self._pill(pills, self.lbl_guard_var, self.GREEN_BG, self.GREEN)
        self.pill_attach = self._pill(pills, self.lbl_attach_var, self.RED_BG, self.RED, padx_right=0)

        # Telemetry bar
        telem = self._card(self.root, "LIVE TELEMETRY")
        telem.pack(fill="x", padx=16, pady=(0, 10))
        tgrid = tk.Frame(telem, bg=self.CARD_BG)
        tgrid.pack(fill="x")
        for row, (label, var, pady) in enumerate((
            ("Player 1:", self.lbl_p1_stats, 0),
            ("Player 2:", self.lbl_p2_stats, 2),
            ("Profile:", self.lbl_eco_stats, 0),
        )):
            ttk.Label(tgrid, text=label, style="Muted.TLabel").grid(row=row, column=0, sticky="w", pady=pady)
            ttk.Label(tgrid, textvariable=var, style="Body.TLabel").grid(row=row, column=1, sticky="w", padx=8, pady=pady)

        # Two main columns
        cols = tk.Frame(self.root, bg=self.BG)
        cols.pack(fill="both", expand=True, padx=16, pady=(0, 8))
        cols.columnconfigure(0, weight=1, uniform="col")
        cols.columnconfigure(1, weight=1, uniform="col")

        # Left column: Combat + Modes & Speed
        left_col = tk.Frame(cols, bg=self.BG)
        left_col.grid(row=0, column=0, sticky="nsew", padx=(0, 8))

        combat = self._card(left_col, "COMBAT & MATCH CHEATS")
        combat.pack(fill="x", pady=(0, 10))
        self._add_toggle(combat, "[Num 1]  Infinite Health (P1)", self.var_p1_inf_hp, self._apply_dmg, ("damage",))
        self._add_toggle(combat, "[Num 2]  Max / Infinite Break Gauge (P1)", self.var_p1_max_brk, self._apply_brk, ("break",))
        self._add_action_btn(
            combat,
            "[Num 3]  Instant Refill Break Gauge (P1)",
            lambda: self._safe_run(self.engine.refill_p1_break, "Refilled P1 Break Gauge to max."),
            features=("fighter_oneshot",),
        )
        self._add_toggle(combat, "[Num 4]  One-Hit K.O. (P2 / AI)", self.var_p2_ohko, self._apply_dmg, ("damage",))
        self._add_toggle(combat, "[Num 5]  Empty Opponent Break Gauge (P2 / AI)", self.var_p2_empty_brk, self._apply_brk, ("break",))
        self._add_toggle(combat, "[Num 6]  Freeze Match Timer", self.var_freeze_timer, self._apply_timer, ("freeze_timer",))
        self._add_toggle(combat, "[Num 7]  Always Clear Challenges", self.var_clear_chal, self._apply_challenges, ("clear_challenges",))
        self._add_toggle(
            combat,
            "Quest Mode: Always 3 Stars",
            self.var_quest_3_stars,
            self._apply_quest_3_stars,
            ("quest_3_stars",),
        )

        modes = self._card(left_col, "SCORE & GAME SPEED")
        modes.pack(fill="both", expand=True)
        self._add_toggle(modes, "[Num 8]  Enable Arcade / Survival Score Cheat", self.var_score_cheat, self._apply_score, ("score",))

        sc_opts = tk.Frame(modes, bg=self.CARD_BG, padx=18)
        sc_opts.pack(fill="x", pady=(2, 8))
        chk_max = ttk.Checkbutton(
            sc_opts,
            text="Force Max Gain (99,999,999 per hit)",
            variable=self.var_score_max_mode,
            command=self._on_score_max_toggle,
            style="Toggle.TCheckbutton",
        )
        chk_max.pack(anchor="w")
        self._register(chk_max, ("score",))
        mult_row = tk.Frame(sc_opts, bg=self.CARD_BG)
        mult_row.pack(fill="x", pady=(4, 0))
        ttk.Label(mult_row, text="Multiplier (when Force Off):", style="Muted.TLabel").pack(side="left")
        self.spin_score_mult = ttk.Spinbox(
            mult_row,
            from_=2,
            to=1000,
            textvariable=self.var_score_mult,
            width=6,
            command=self._apply_score,
            style="TSpinbox",
        )
        self.spin_score_mult.pack(side="left", padx=8)
        self._register(self.spin_score_mult, ("score",))

        self._add_toggle(modes, "Enable Custom Game Speed Hook", self.var_speed_cheat, self._apply_speed, ("speed",))
        spd_row = tk.Frame(modes, bg=self.CARD_BG, padx=18)
        spd_row.pack(fill="x", pady=2)
        self.scale_speed = tk.Scale(
            spd_row,
            from_=0.25,
            to=3.0,
            resolution=0.05,
            orient="horizontal",
            variable=self.var_speed_scale,
            bg=self.CARD_BG,
            fg=self.FG,
            highlightthickness=0,
            troughcolor="#262C3A",
            activebackground=self.ACCENT,
            command=self._on_speed_scale_cmd,
        )
        self.scale_speed.pack(fill="x")
        self.scale_speed.bind("<ButtonPress-1>", self._on_speed_press)
        self.scale_speed.bind("<ButtonRelease-1>", self._on_speed_release)
        self._register(self.scale_speed, ("speed",))

        spd_btns = tk.Frame(modes, bg=self.CARD_BG, padx=18)
        spd_btns.pack(fill="x", pady=(4, 0))
        self._mini_btn(spd_btns, "[Num 9] Slow 0.4x", lambda: self._preset_speed(0.4), ("speed",)).pack(side="left", padx=(0, 6))
        self._mini_btn(spd_btns, "Normal 1.0x", lambda: self._preset_speed(1.0, disable=True), ("speed",)).pack(side="left", padx=6)
        self._mini_btn(spd_btns, "[Num 0] Fast 2.0x", lambda: self._preset_speed(2.0), ("speed",)).pack(side="left", padx=6)

        # Right column: Money, EXP, CP & Quick Fighter Actions
        right_col = tk.Frame(cols, bg=self.BG)
        right_col.grid(row=0, column=1, sticky="nsew", padx=(8, 0))

        profile = self._card(right_col, "PLAYER MONEY, OWNER EXP & CHARACTER POINTS")
        profile.pack(fill="x", pady=(0, 10))
        self._add_editor_row(
            profile,
            "Player Points / Money:",
            self.entry_money,
            "Set",
            lambda: self._apply_numeric_entry(
                self.entry_money, self.engine.set_money, lambda v: f"Money set to {v:,}"
            ),
            ("money",),
        )
        self._add_editor_row(
            profile,
            "Owner EXP / Grade:",
            self.entry_exp,
            "Set",
            lambda: self._apply_numeric_entry(
                self.entry_exp, self.engine.set_owner_exp, lambda v: f"Owner EXP set to {v:,}"
            ),
            ("exp",),
        )
        self._add_editor_row(
            profile,
            "All Chars Points (0..34):",
            self.entry_cp,
            "Set All",
            lambda: self._apply_numeric_entry(
                self.entry_cp,
                self.engine.set_all_character_points,
                lambda v: f"Set All Character Points (0..34) to {v:,}",
            ),
            ("character_points",),
        )
        self._add_editor_row(
            profile,
            "Live Course Score:",
            self.entry_score,
            "Write",
            lambda: self._apply_numeric_entry(
                self.entry_score,
                self.engine.set_live_score,
                lambda v: f"Live Course Score set to {v:,}",
            ),
            ("live_score",),
        )

        presets = tk.Frame(profile, bg=self.CARD_BG)
        presets.pack(fill="x", pady=(8, 0))
        self._mini_btn(
            presets,
            "Max Money + EXP + Char Pts",
            self._preset_max_economy,
            ("money", "exp", "character_points"),
        ).pack(side="left")

        ctrl = self._card(right_col, "QUICK MATCH ACTIONS")
        ctrl.pack(fill="both", expand=True)
        qrow1 = tk.Frame(ctrl, bg=self.CARD_BG)
        qrow1.pack(fill="x", pady=4)
        self._mini_btn(
            qrow1,
            "Heal P1 Full HP",
            lambda: self._safe_run(self.engine.refill_p1_health, "Restored P1 damage taken to 0 (Full HP)."),
            ("fighter_oneshot",),
        ).pack(side="left", padx=(0, 6))
        self._mini_btn(
            qrow1,
            "Refill P1 Break",
            lambda: self._safe_run(self.engine.refill_p1_break, "Refilled P1 Break Gauge to max."),
            ("fighter_oneshot",),
        ).pack(side="left", padx=6)
        self._mini_btn(
            qrow1,
            "Drain P2 Break",
            lambda: self._safe_run(self.engine.drain_p2_break, "Emptied P2 Break Gauge."),
            ("fighter_oneshot",),
        ).pack(side="left", padx=6)

        ttk.Separator(ctrl, orient="horizontal").pack(fill="x", pady=10)
        self._add_action_btn(
            ctrl,
            "Disable All Active Cheats & Restore Bytes",
            self.disable_all_cheats,
            bg=self.RED_BG,
            fg=self.RED,
        )
        self._add_action_btn(ctrl, "Force Rescan DOA6LR.exe Symbols", self._force_rescan)

        # Bottom status & hotkey bar
        footer = tk.Frame(self.root, bg="#0D1016", padx=16, pady=8)
        footer.pack(fill="x", side="bottom")
        tk.Checkbutton(
            footer,
            text="Global Numpad Hotkeys (NumLock)",
            variable=self._hotkeys_enabled,
            bg="#0D1016",
            fg=self.MUTED,
            selectcolor=self.CARD_BG,
            activebackground="#0D1016",
            activeforeground=self.FG,
            font=("Segoe UI", 8),
        ).pack(side="left")
        tk.Label(
            footer,
            textvariable=self.lbl_status_msg,
            bg="#0D1016",
            fg=self.MUTED,
            font=("Segoe UI", 8),
        ).pack(side="right")

    def _add_toggle(
        self,
        parent: tk.Misc,
        text: str,
        var: tk.BooleanVar,
        cmd: Callable[[], None],
        features: Tuple[str, ...] = (),
    ) -> ttk.Checkbutton:
        cb = ttk.Checkbutton(parent, text=text, variable=var, command=cmd, style="Toggle.TCheckbutton")
        cb.pack(anchor="w", pady=3)
        self._register(cb, features)
        return cb

    def _add_action_btn(
        self,
        parent: tk.Misc,
        text: str,
        cmd: Callable[[], None],
        bg: str = "#263044",
        fg: str = "#E8ECF4",
        features: Tuple[str, ...] = (),
    ) -> tk.Button:
        btn = tk.Button(
            parent,
            text=text,
            command=cmd,
            bg=bg,
            fg=fg,
            activebackground=self.ACCENT,
            activeforeground="#FFFFFF",
            relief="flat",
            font=("Segoe UI", 9),
            padx=10,
            pady=5,
            cursor="hand2",
        )
        btn.pack(fill="x", pady=3)
        self._register(btn, features)
        return btn

    def _mini_btn(
        self,
        parent: tk.Misc,
        text: str,
        cmd: Callable[[], None],
        features: Tuple[str, ...] = (),
    ) -> tk.Button:
        btn = tk.Button(
            parent,
            text=text,
            command=cmd,
            bg="#263044",
            fg=self.FG,
            activebackground=self.ACCENT,
            activeforeground="#FFFFFF",
            relief="flat",
            font=("Segoe UI", 8, "bold"),
            padx=8,
            pady=4,
            cursor="hand2",
        )
        self._register(btn, features)
        return btn

    def _add_editor_row(
        self,
        parent: tk.Misc,
        label: str,
        var: tk.StringVar,
        btn_text: str,
        cmd: Callable[[], None],
        features: Tuple[str, ...] = (),
    ) -> tk.Entry:
        row = tk.Frame(parent, bg=self.CARD_BG)
        row.pack(fill="x", pady=3)
        ttk.Label(row, text=label, style="Muted.TLabel", width=21).pack(side="left")
        entry = tk.Entry(
            row,
            textvariable=var,
            bg="#12151C",
            fg=self.FG,
            insertbackground=self.FG,
            relief="flat",
            highlightbackground=self.CARD_BORDER,
            highlightthickness=1,
            width=14,
            font=("Consolas", 9),
        )
        entry.pack(side="left", padx=6)
        self._register(entry, features)
        self._mini_btn(row, btn_text, cmd, features).pack(side="left")
        return entry

    # --------------------------------------------------------- control state

    def _update_controls_state(self, attached: bool, offline: bool, missing: Tuple[str, ...]) -> None:
        self._last_control_ctx = (attached, offline, tuple(missing))
        guard_ok = attached and ("OnlineLobby" not in missing)
        base_enabled = attached and offline and guard_ok
        for widget, features in self._registered_widgets:
            enabled = base_enabled
            if enabled:
                for feature in features:
                    req = FEATURE_REQUIREMENTS.get(feature, ())
                    if any(sym in missing for sym in req):
                        enabled = False
                        break
            if widget is getattr(self, "spin_score_mult", None) and self.var_score_max_mode.get():
                enabled = False
            key = id(widget)
            if self._widget_state_cache.get(key) != enabled:
                self._widget_state_cache[key] = enabled
                set_widget_enabled(widget, enabled)

    def _reapply_control_states(self) -> None:
        attached, offline, missing = self._last_control_ctx
        self._update_controls_state(attached, offline, missing)

    # -------------------------------------------------------------- actions

    def _flip_bool(self, var: tk.BooleanVar, cb: Callable[[], None]) -> None:
        var.set(not var.get())
        cb()

    def _safe_run(self, fn: Callable[[], Any], ok_msg: Union[str, Callable[[Any], str]]) -> None:
        if not self.engine.is_attached:
            self.lbl_status_msg.set("DOA6LR.exe not attached yet.")
            self._sync_toggles_to_engine_state()
            return
        try:
            result = fn()
            if result is False or result is None:
                self.lbl_status_msg.set("No effect: target unavailable or write failed.")
                self.log.info("Action had no effect")
                self._sync_toggles_to_engine_state()
                return
            msg = ok_msg(result) if callable(ok_msg) else ok_msg
            self.lbl_status_msg.set(msg)
            self._next_snapshot_at = 0.0
        except Exception as exc:
            self.lbl_status_msg.set(f"Blocked/Error: {exc}")
            self.log.warning("Action failed: %s", exc)
            self._sync_toggles_to_engine_state()

    def _apply_numeric_entry(
        self,
        var: tk.StringVar,
        setter: Callable[[int], Optional[int]],
        ok_fmt: Callable[[int], str],
    ) -> None:
        raw = var.get().replace(",", "").strip()
        try:
            val = int(raw)
        except ValueError:
            self.lbl_status_msg.set(f"Invalid number: {raw!r}")
            return
        self._safe_run(lambda: setter(val), lambda applied: ok_fmt(applied))

    def _sync_toggles_to_engine_state(self) -> None:
        hooks = self.engine.installed_hooks
        patches = self.engine.installed_patches
        if "apply_dmg" not in hooks:
            self.var_p1_inf_hp.set(False)
            self.var_p2_ohko.set(False)
        if "break_helper" not in hooks:
            self.var_p1_max_brk.set(False)
            self.var_p2_empty_brk.set(False)
        if "score_mul" not in hooks:
            self.var_score_cheat.set(False)
        if "timescale" not in hooks:
            self.var_speed_cheat.set(False)
        self.var_freeze_timer.set("freeze_timer" in patches)
        self.var_clear_chal.set("clear_challenges" in patches)
        self.var_quest_3_stars.set("quest_3_stars" in patches)
        self._reapply_control_states()

    def _apply_dmg(self) -> None:
        p1, p2 = self.var_p1_inf_hp.get(), self.var_p2_ohko.get()
        self._safe_run(
            lambda: self.engine.set_damage_flags(p1, p2),
            f"Health hook updated (P1 Inf={p1}, P2 1-Hit KO={p2})",
        )

    def _apply_brk(self) -> None:
        p1, p2 = self.var_p1_max_brk.get(), self.var_p2_empty_brk.get()
        self._safe_run(
            lambda: self.engine.set_break_flags(p1, p2),
            f"Break hook updated (P1 Max={p1}, P2 Empty={p2})",
        )

    def _apply_timer(self) -> None:
        en = self.var_freeze_timer.get()
        self._safe_run(lambda: self.engine.set_freeze_timer(en), f"Match Timer {'FROZEN' if en else 'UNFROZEN'}")

    def _apply_challenges(self) -> None:
        en = self.var_clear_chal.get()
        self._safe_run(
            lambda: self.engine.set_always_clear_challenges(en),
            f"Always Clear Challenges {'ENABLED' if en else 'DISABLED'}",
        )

    def _apply_quest_3_stars(self) -> None:
        en = self.var_quest_3_stars.get()
        self._safe_run(
            lambda: self.engine.set_quest_always_3_stars(en),
            f"Quest Always 3 Stars {'ENABLED' if en else 'DISABLED'}",
        )

    def _on_score_max_toggle(self) -> None:
        self._reapply_control_states()
        self._apply_score()

    def _apply_score(self) -> None:
        en = self.var_score_cheat.get()
        mx = self.var_score_max_mode.get()
        try:
            mult = max(2, min(1000, int(self.var_score_mult.get())))
        except (tk.TclError, ValueError):
            self.log.warning("Invalid score multiplier input — resetting to 10")
            mult = 10
            try:
                self.var_score_mult.set(10)
            except tk.TclError:
                pass
        self._safe_run(
            lambda: self.engine.set_score_cheat(en, mult, mx),
            f"Score cheat {'ENABLED' if en else 'DISABLED'} (force max={mx}, mult={mult})",
        )

    def _apply_speed(self) -> None:
        en, sc = self.var_speed_cheat.get(), self.var_speed_scale.get()
        self._safe_run(
            lambda: self.engine.set_speed_cheat(en, sc),
            f"Game Speed: {sc:.2f}x" if en else "Game Speed: Normal (1.0x)",
        )

    def _on_speed_press(self, _event: Any = None) -> None:
        self._speed_dragging = True

    def _on_speed_release(self, _event: Any = None) -> None:
        self._speed_dragging = False
        if self.var_speed_cheat.get():
            self._apply_speed()

    def _on_speed_scale_cmd(self, _value: Any = None) -> None:
        if self._speed_dragging or self._suppress_scale_cmd:
            return
        if self.var_speed_cheat.get():
            self._apply_speed()

    def _preset_speed(self, rate: float, disable: bool = False) -> None:
        self._suppress_scale_cmd = True
        try:
            self.var_speed_scale.set(rate)
        finally:
            self._suppress_scale_cmd = False
        self.var_speed_cheat.set(not disable)
        self._apply_speed()

    def _preset_max_economy(self) -> None:
        def apply_all() -> bool:
            money = self.engine.set_money(999999999)
            exp = self.engine.set_owner_exp(99999999)
            cp = self.engine.set_all_character_points(999999)
            return money is not None and exp is not None and cp is not None

        self._safe_run(apply_all, "Maxed Money, Owner EXP, and Character Points (0..34).")

    def _force_rescan(self) -> None:
        self.log.info("Force rescan requested")
        self.disable_all_cheats()
        self._attach_generation += 1
        with self._attach_lock:
            self.engine.detach(restore_patches=True)
        self._attach_inflight = False
        self._attach_attempts = 0
        self._next_attach_at = 0.0
        self._last_attach_error = ""
        self._global_snap = None
        self._snap = GameSnapshot(attached=False)
        self._next_snapshot_at = 0.0
        self.lbl_status_msg.set("Detached cleanly (cave freed); rescanning DOA6LR.exe...")
        self._update_ui_from_snapshot(self._snap)

    def disable_all_cheats(self) -> None:
        for var in self._toggle_vars:
            var.set(False)
        if self.engine.is_attached:
            self.engine.disable_all_patches()
            self.engine.uninstall_all_hooks()
        self.lbl_status_msg.set("All cheats disabled and original bytes restored.")
        self.log.info("All cheats disabled; original bytes restored")
        self._reapply_control_states()

    # -------------------------------------------------------------- polling

    def _set_if_changed(self, key: str, var: tk.StringVar, value: str) -> None:
        if self._ui_cache.get(key) != value:
            self._ui_cache[key] = value
            var.set(value)

    def _style_pill(self, key: str, lbl: tk.Label, var: tk.StringVar, text: str, bg: str, fg: str) -> None:
        self._set_if_changed(f"{key}_txt", var, text)
        colors: Tuple[str, str] = (bg, fg)
        if self._ui_cache.get(f"{key}_col") != colors:
            self._ui_cache[f"{key}_col"] = colors
            lbl.configure(bg=bg, fg=fg)

    def _poll_hotkeys(self) -> None:
        if not self._hotkeys_enabled.get() or not self.engine.is_attached:
            if self._last_hotkey_state:
                self._last_hotkey_state.clear()
            return
        for vk, action in self._hotkey_actions.items():
            pressed = self.engine.hotkey_pressed(vk)
            was = self._last_hotkey_state.get(vk, False)
            self._last_hotkey_state[vk] = pressed
            if pressed and not was:
                action()

    def _auto_disable_for_guard(self, msg: str) -> None:
        if self.engine.installed_hooks or self.engine.installed_patches:
            self.disable_all_cheats()
            self.lbl_status_msg.set(msg)
            self.log.warning(msg)
        else:
            self._sync_toggles_to_engine_state()

    def _update_ui_from_snapshot(self, snap: GameSnapshot) -> None:
        if not snap.attached:
            self._style_pill("attach", self.pill_attach, self.lbl_attach_var, "WAITING FOR DOA6LR.EXE...", self.RED_BG, self.RED)
            self._style_pill("match", self.pill_match, self.lbl_match_var, "NOT ATTACHED", "#262C3A", self.MUTED)
            self._style_pill("guard", self.pill_guard, self.lbl_guard_var, "OFFLINE GUARD READY", self.GREEN_BG, self.GREEN)
            self._set_if_changed("p1", self.lbl_p1_stats, "Fighter 1 unavailable")
            self._set_if_changed("p2", self.lbl_p2_stats, "Fighter 2 unavailable")
            self._set_if_changed(
                "eco",
                self.lbl_eco_stats,
                "Money: --   |   Owner EXP: --   |   Reward: -- / --   |   Live Score: --   |   FrameSpd: --",
            )
            self._update_controls_state(False, True, ())
            return

        missing = tuple(self.engine.syms.missing) if self.engine.syms else ()
        guard_missing = "OnlineLobby" in missing
        self._style_pill("attach", self.pill_attach, self.lbl_attach_var, f"ATTACHED (PID {snap.pid})", self.GREEN_BG, self.GREEN)

        if guard_missing:
            self._style_pill(
                "guard",
                self.pill_guard,
                self.lbl_guard_var,
                "ONLINE GUARD UNAVAILABLE — CHEATS LOCKED",
                self.RED_BG,
                self.RED,
            )
            self._auto_disable_for_guard("Offline Guard: OnlineLobby signature missing; all cheats disabled.")
        elif not snap.offline:
            self._style_pill(
                "guard",
                self.pill_guard,
                self.lbl_guard_var,
                f"ONLINE DETECTED ({snap.online_flag}) — CHEATS LOCKED",
                self.RED_BG,
                self.RED,
            )
            self._auto_disable_for_guard("Offline Guard: Online mode entered; all cheats automatically disabled.")
        else:
            self._style_pill(
                "guard", self.pill_guard, self.lbl_guard_var, f"OFFLINE SAFE (FLAG {snap.online_flag})", self.GREEN_BG, self.GREEN
            )

        self._style_pill(
            "match",
            self.pill_match,
            self.lbl_match_var,
            "IN MATCH" if snap.in_match else "MENU / IDLE",
            "#1F2E4D" if snap.in_match else "#262C3A",
            self.ACCENT if snap.in_match else self.MUTED,
        )

        p1_txt = (
            f"HP: {snap.p1.current_hp} / {snap.p1.max_hp} (Dmg {snap.p1.damage_taken})   |   "
            f"Break: {snap.p1.break_cur} / {snap.p1.break_max}   |   DmgMode: {snap.p1.damage_mode}"
            if snap.p1
            else "Fighter 1 unavailable"
        )
        p2_txt = (
            f"HP: {snap.p2.current_hp} / {snap.p2.max_hp} (Dmg {snap.p2.damage_taken})   |   "
            f"Break: {snap.p2.break_cur} / {snap.p2.break_max}   |   DmgMode: {snap.p2.damage_mode}"
            if snap.p2
            else "Fighter 2 unavailable"
        )
        eco_txt = (
            f"Money: {snap.money:,}   |   Owner EXP: {snap.owner_exp:,}   |   "
            f"Reward: {snap.reward_money:,} / {snap.reward_exp:,}   |   "
            f"Live Score: {snap.live_score:,}   |   FrameSpd: {snap.frame_speed:.2f}x"
        )
        self._set_if_changed("p1", self.lbl_p1_stats, p1_txt)
        self._set_if_changed("p2", self.lbl_p2_stats, p2_txt)
        self._set_if_changed("eco", self.lbl_eco_stats, eco_txt)
        self._update_controls_state(True, snap.offline, missing)

    def _snapshot_interval_s(self, snap: GameSnapshot) -> float:
        fg = self.engine.foreground_pid()
        game_focused = fg == self.engine.pid
        trainer_focused = fg == os.getpid()
        any_cheat_active = any(var.get() for var in self._toggle_vars)
        if game_focused:
            if snap.in_match:
                return POLL_FAST_MS / 1000.0
            return POLL_ACTIVE_MS / 1000.0
        if trainer_focused or any_cheat_active:
            return POLL_ACTIVE_MS / 1000.0
        return POLL_BACKGROUND_MS / 1000.0

    def _start_attach(self) -> None:
        self._attach_inflight = True
        self._attach_generation += 1
        generation = self._attach_generation
        self._attach_thread = threading.Thread(target=self._attach_worker, args=(generation,), daemon=True)
        self._attach_thread.start()

    def _attach_worker(self, generation: int) -> None:
        ok = False
        err = ""
        try:
            with self._attach_lock:
                if self._closing:
                    self._attach_queue.put((generation, False, "Trainer closing."))
                    return
                ok = self.engine.attach()
                err = "" if ok else (self.engine.last_error or "Attach failed.")
        except Exception as exc:
            ok = False
            err = f"Attach error: {exc}"
        self._attach_queue.put((generation, ok, err))

    def _drain_attach_results(self) -> None:
        while True:
            try:
                generation, ok, err = self._attach_queue.get_nowait()
            except queue.Empty:
                break
            if generation != self._attach_generation:
                continue
            self._attach_inflight = False
            if ok:
                self._attach_attempts = 0
                self._last_attach_error = ""
                self._next_attach_at = 0.0
                missing = list(self.engine.syms.missing) if self.engine.syms else []
                msg = f"Attached to DOA6LR.exe (PID {self.engine.pid})."
                if missing:
                    msg += " Missing AOBs: " + ", ".join(missing)
                self.lbl_status_msg.set(msg)
                self.log.info("Attached pid=%s missing=%s", self.engine.pid, ",".join(missing) or "none")
                self._global_snap = None
                self._snap = GameSnapshot(attached=False)
                self._next_snapshot_at = 0.0
                self._next_alive_check_at = 0.0
                self._next_global_at = 0.0
            else:
                self._attach_attempts += 1
                delay_ms = attach_backoff_ms(self._attach_attempts)
                self._next_attach_at = time.monotonic() + delay_ms / 1000.0
                if err != self._last_attach_error:
                    self._last_attach_error = err
                    shown = "Waiting for DOA6LR.exe..." if err == "DOA6LR.exe is not running." else err
                    if shown:
                        self.lbl_status_msg.set(shown)
                    self.log.warning("Attach failed (attempt %d): %s", self._attach_attempts, err)

    def _handle_attach_scheduling(self, now: float) -> None:
        self._update_ui_from_snapshot(GameSnapshot(attached=False))
        if not self._attach_inflight and now >= self._next_attach_at:
            self._start_attach()

    def _tick_attached(self, now: float) -> None:
        if now >= self._next_alive_check_at:
            self._next_alive_check_at = now + ALIVE_CHECK_INTERVAL_S
            syms = self.engine.syms
            if not syms or self.engine.read_bytes(syms.base, 2) != b"MZ":
                self.log.info("DOA6LR.exe closed; detaching")
                with self._attach_lock:
                    self.engine.detach(restore_patches=False)
                self._global_snap = None
                self._snap = GameSnapshot(attached=False)
                self._sync_toggles_to_engine_state()
                self._attach_attempts = 0
                self._next_attach_at = 0.0
                self._paused = False
                self.lbl_status_msg.set("DOA6LR.exe closed. Waiting for game restart...")
                self._update_ui_from_snapshot(self._snap)
                return

        # Pause telemetry reads when neither the game nor the trainer is focused
        # and no cheat needs maintenance; resume immediately on focus change.
        fg = self.engine.foreground_pid()
        game_focused = fg == self.engine.pid
        trainer_focused = fg == os.getpid()
        any_cheat_active = any(var.get() for var in self._toggle_vars)
        if not (game_focused or trainer_focused or any_cheat_active):
            if not self._paused:
                self._paused = True
                self.log.info("Telemetry paused (backgrounded)")
            self._next_snapshot_at = now + 0.5
            self._poll_hotkeys()
            return
        if self._paused:
            self._paused = False
            self._next_snapshot_at = 0.0
            self.log.info("Telemetry resumed")

        if now >= self._next_snapshot_at:
            do_global = now >= self._next_global_at
            if do_global:
                snap = self.engine.read_snapshot(include_global=True)
                self._global_snap = snap
                self._next_global_at = now + GLOBAL_REFRESH_INTERVAL_S
            else:
                fast = self.engine.read_snapshot(include_global=False)
                snap = merge_global_snapshot(fast, self._global_snap)

            if snap.attached and snap.offline:
                if self.var_p1_inf_hp.get() and snap.p1 and snap.p1.damage_taken != 0:
                    if self.engine.refill_p1_health(snap.p1.fighter_ptr):
                        snap.p1.damage_taken = 0
                if (
                    self.var_p1_max_brk.get()
                    and snap.p1
                    and snap.p1.break_max > 0
                    and snap.p1.break_cur < snap.p1.break_max
                ):
                    if self.engine.refill_p1_break(snap.p1.fighter_ptr, snap.p1.break_max):
                        snap.p1.break_cur = snap.p1.break_max
                if self.var_p2_empty_brk.get() and snap.p2 and snap.p2.break_cur > 0:
                    if self.engine.drain_p2_break(snap.p2.fighter_ptr):
                        snap.p2.break_cur = 0

            self._snap = snap
            self._update_ui_from_snapshot(snap)
            self._next_snapshot_at = now + self._snapshot_interval_s(snap)

        self._poll_hotkeys()

    def _next_poll_delay_ms(self) -> int:
        if self._closing:
            return 100
        if self.engine.is_attached:
            if self._hotkeys_enabled.get():
                return POLL_TICK_MS
            remaining_ms = int((self._next_snapshot_at - time.monotonic()) * 1000)
            return max(50, min(remaining_ms if remaining_ms > 0 else 50, 500))
        if self._attach_inflight:
            return POLL_REATTACH_CHECK_MS
        remaining = self._next_attach_at - time.monotonic()
        if remaining > 0:
            return max(50, int(remaining * 1000))
        return 100

    def _poll_loop(self) -> None:
        if self._closing:
            return
        try:
            now = time.monotonic()
            self._drain_attach_results()
            if not self.engine.is_attached:
                self._handle_attach_scheduling(now)
            else:
                self._tick_attached(now)
        except Exception as exc:
            self.log.exception("Poll loop error")
            self.lbl_status_msg.set(f"Poll error: {exc}")
        if self._closing:
            return
        self.root.after(self._next_poll_delay_ms(), self._poll_loop)

    # ------------------------------------------------------------- settings

    def _settings_snapshot(self) -> Dict[str, Any]:
        try:
            mult = int(self.var_score_mult.get())
        except (tk.TclError, ValueError):
            mult = DEFAULT_SETTINGS["score_mult"]
        return {
            "entry_money": self.entry_money.get(),
            "entry_exp": self.entry_exp.get(),
            "entry_cp": self.entry_cp.get(),
            "entry_score": self.entry_score.get(),
            "score_mult": mult,
            "score_max_mode": bool(self.var_score_max_mode.get()),
            "speed_scale": float(self.var_speed_scale.get()),
            "hotkeys_enabled": bool(self._hotkeys_enabled.get()),
            "geometry": self.root.geometry(),
        }

    def _save_settings(self) -> None:
        if not save_settings(self.settings_path, self._settings_snapshot()):
            self.log.warning("Failed to persist settings to %s", self.settings_path)

    def _cleanup_on_exit(self) -> None:
        if self._cleaned:
            return
        self._cleaned = True
        self._closing = True
        try:
            with self._attach_lock:
                self.engine.detach(restore_patches=True)
        except Exception:
            self.log.exception("Cleanup on exit failed")

    def _on_close(self) -> None:
        self._save_settings()
        self.log.info("Trainer closing")
        self._cleanup_on_exit()
        self.root.destroy()


def main() -> None:
    root = tk.Tk()
    DOA6LRTrainerApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
