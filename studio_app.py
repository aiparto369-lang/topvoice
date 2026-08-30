#!/usr/bin/env python3
"""
================================================================================
 TOPVOICE AI - Studio (desktop UI)
 Right-to-left Persian interface for the mastering engine.

 ساخته شده توسط تیم اوراتوس
================================================================================
"""
from __future__ import annotations

import os
import sys
import math
import json
import logging
import platform
import threading
import subprocess
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

import tkinter as tk
from tkinter import filedialog, messagebox

try:
    import customtkinter as ctk
except ImportError:
    tk.Tk().withdraw()
    messagebox.showerror(
        "TOPVOICE AI",
        "کتابخانه customtkinter نصب نیست.\n\nدستور نصب:\n    pip install -r requirements.txt",
    )
    sys.exit(1)

from voice_signature_engine import (
    APP_NAME, APP_VERSION, CREDIT, PLATFORM_PRESETS, SCRIPT_DIR, DEFAULT_PRESET_DIR,
    AUTO_PROCESS_DIR, BUNDLE_DIR, writable_preset_dir,
    AUDIO_EXTS, VIDEO_EXTS, CONVERTER_CODECS, AUDIT_LOG_PATH, writable_formats,
    DEFAULT_SIGNATURE,
    CancelledError, FFmpegMissingError, TopVoiceError,
    CharacterBuilder, ReferenceMatcher, available_characters, load_character,
    FiltergraphBuilder, VoiceAnalyzer, VoiceProcessor, WatchFolderDaemon,
    available_presets, ensure_ffmpeg, probe_media,
)

try:                                        # private API, so guarded
    from customtkinter.windows.widgets.scaling.scaling_tracker import ScalingTracker
except Exception:                           # pragma: no cover - version drift
    ScalingTracker = None

log = logging.getLogger("topvoice")


# =============================================================================
# Right-to-left text
# =============================================================================
# Tk 8.6 has no per-widget text direction. It shapes Persian glyphs correctly but
# lays the paragraph out left-to-right, which throws trailing colons and
# parenthesised Latin terms to the wrong side. Wrapping each line in an explicit
# embedding fixes the paragraph direction without touching the glyphs.
_RLE, _PDF = "‫", "‬"


def fa(text: str) -> str:
    """Force right-to-left paragraph direction on every line of `text`."""
    return "\n".join(f"{_RLE}{line}{_PDF}" if line else line for line in text.split("\n"))


# =============================================================================
# Design tokens
# =============================================================================
class T:
    """Single source of truth for colour. Nothing below hard-codes a hex value."""
    bg = "#06080D"
    nav = "#0A0D15"
    card = "#111622"
    card_high = "#171F30"
    input_bg = "#090D15"
    border = "#1E273D"
    border_active = "#00F5D4"

    accent = "#00F5D4"
    accent_hover = "#00D2B6"
    accent_ink = "#02120F"
    blue = "#3B82F6"
    purple = "#8B5CF6"
    purple_hover = "#7C3AED"
    green = "#10B981"
    major = "#E0A55C"
    # A solid saturated slab dominates the rail; a luminous outline on a dark
    # rose-tinted ground reads as a stop control without shouting.
    red = "#FF7A93"
    red_surface = "#241119"
    red_surface_hover = "#381A25"

    text_hi = "#F8FAFC"
    text_med = "#94A3B8"
    text_low = "#64748B"
    log_ink = "#67E8F9"

    btn = "#1E293B"
    btn_hover = "#334155"
    nav_item = "#0E1320"
    nav_item_hover = "#182236"
    nav_item_active = "#1E293B"


FONT_FAMILY = "SF Pro Display" if sys.platform == "darwin" else "Segoe UI"
FONT_CODE = "Consolas" if sys.platform == "win32" else "Menlo"


class F:
    """
    Type scale, in CustomTkinter units.

    These are multiplied by the widget scale before they reach the screen, so
    they are chosen against the *physical* result: body text lands near 15 px,
    which is the floor for comfortable reading on a desktop. Anything smaller
    was the direct cost of squeezing the layout onto a dense panel.
    """
    micro = 12      # version string, badges
    small = 13      # captions, file info, log
    code = 13       # monospace readouts
    body = 15       # entries, combos, switches
    label = 16      # card field labels
    nav = 15        # sidebar items
    title = 17      # banner headings
    action = 18     # primary buttons
    brand = 27      # wordmark

DEFAULT_PLATFORM = "Educational Video / Courses"

PROFILE_LABELS: Dict[str, str] = {
    "my_voice_signature": "امضای شخصی (Frozen v1.0)",
    "signature_a_natural_authority": "Signature A - اقتدار طبیعی",
    "signature_b_modern_presence": "Signature B - حضور مدرن",
    "signature_c_intimate_depth": "Signature C - عمق صمیمی",
}


def open_folder(path) -> None:
    target = Path(path).resolve()
    if not target.exists():
        target = target.parent
    try:
        if sys.platform == "win32":
            os.startfile(str(target))                       # noqa: S606
        elif sys.platform == "darwin":
            subprocess.run(["open", str(target)], check=False)
        else:
            subprocess.run(["xdg-open", str(target)], check=False)
    except OSError as exc:
        log.warning("could not open %s: %s", target, exc)


# Logical size the layout wants before anything has to scroll sideways.
DESIGN_W, DESIGN_H = 1010, 700
# Floor for the widget scale. Below this the type gets too small to read
# comfortably; the layout is kept compact enough that it does not need to go
# lower on a 1280x853 panel at 150% DPI.
MIN_SCALE = 0.78
_SCALING_PLAN: Optional[Dict[str, float]] = None


def plan_scaling() -> Dict[str, float]:
    """
    Choose the widget scale and window box *before* the main window is created.

    Two CustomTkinter behaviours make this necessary. set_widget_scaling() and
    set_window_scaling() are multipliers on top of the system DPI factor, not
    overrides, so on a 150% display every number handed to geometry() is
    multiplied by 1.5. And changing the scaling on a live window pins its maxsize
    to the remembered size, restoring it only a second later, so any geometry()
    call in between is silently clamped. Deciding everything up front, measured
    on a throwaway CTk root, sidesteps both.
    """
    global _SCALING_PLAN
    probe = ctk.CTk()
    probe.withdraw()
    try:
        probe.update_idletasks()
        screen_w, screen_h = probe.winfo_screenwidth(), probe.winfo_screenheight()
        dpi = 1.0
        if ScalingTracker is not None:
            try:
                # Needs a real CTk window: on a bare Tk root this reports 1.0.
                dpi = float(ScalingTracker.get_window_dpi_scaling(probe)) or 1.0
            except Exception:
                pass
    finally:
        # CTk schedules deferred work on its root; left pending, those callbacks
        # fire against a destroyed interpreter and print Tcl errors.
        try:
            for job in probe.tk.eval("after info").split():
                try:
                    probe.after_cancel(job)
                except Exception:
                    pass
        except Exception:
            pass
        probe.destroy()

    avail_w, avail_h = screen_w - 60, screen_h - 90
    # A dense-but-small panel cannot show the design at full DPI scaling. Giving
    # up a little widget size beats clipping half the controls, so the scale
    # drops only as far as the layout actually needs.
    affordable = min(avail_w / DESIGN_W, avail_h / DESIGN_H)
    factor = max(MIN_SCALE, min(1.0, affordable / dpi))
    ctk.set_widget_scaling(factor)
    ctk.set_window_scaling(factor)

    effective = dpi * factor
    logical_w = int(min(DESIGN_W, avail_w / effective))
    logical_h = int(min(DESIGN_H, avail_h / effective))
    _SCALING_PLAN = {
        "width": logical_w, "height": logical_h,
        "x": max(0, int((screen_w - logical_w * effective) / 2)),
        "y": max(0, int((screen_h - logical_h * effective) / 3)),
        "min_width": min(840, logical_w), "min_height": min(540, logical_h),
    }
    log.info("display %dx%d dpi %.2f scale %.2f -> %dx%d logical (%dx%d px)",
             screen_w, screen_h, dpi, factor, logical_w, logical_h,
             int(logical_w * effective), int(logical_h * effective))
    return _SCALING_PLAN


def human_duration(seconds: float) -> str:
    seconds = int(max(0, seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


# =============================================================================
# Header
# =============================================================================
class StudioHeader(tk.Canvas):
    """
    Brand bar with an activity indicator.

    Redraws only while work is running. Idle, it paints once and stops: the old
    version rebuilt ~34 canvas items 28 times a second forever, which is a
    constant CPU draw on a laptop that is doing nothing.
    """

    IDLE_MS = 220
    ACTIVE_MS = 40

    def __init__(self, master, height: int = 66, **kwargs):
        # A large requested width would pin the grid column's minimum size and
        # clip the page beside it, so the canvas asks for very little and takes
        # its real width from the geometry manager.
        super().__init__(master, width=200, height=height, bg=T.nav,
                         highlightthickness=0, bd=0, **kwargs)
        self.h = height
        self.w = 200
        self.phase = 0.0
        self.is_active = False
        self._alive = True
        self._job: Optional[str] = None
        self.bind("<Configure>", self._on_resize)
        self._draw()

    def _on_resize(self, event) -> None:
        if event.width > 1 and event.width != self.w:
            self.w = event.width
            self._draw()

    def set_active(self, active: bool) -> None:
        if active == self.is_active:
            return
        self.is_active = active
        self._schedule(immediate=True)

    def _schedule(self, immediate: bool = False) -> None:
        if not self._alive:
            return
        if self._job is not None:
            try:
                self.after_cancel(self._job)
            except tk.TclError:
                pass
            self._job = None
        delay = 1 if immediate else (self.ACTIVE_MS if self.is_active else self.IDLE_MS)
        self._job = self.after(delay, self._tick)

    def _tick(self) -> None:
        self._job = None
        if not self._alive:
            return
        self._draw()
        if self.is_active:
            self._schedule()

    def _draw(self) -> None:
        if not self._alive:
            return
        try:
            self.delete("all")
        except tk.TclError:
            return

        cy = self.h / 2
        self.phase += 0.16 if self.is_active else 0.0
        self.create_line(0, self.h - 1, self.w, self.h - 1, fill=T.border, width=1)

        # Orbital mark
        ox = self.w - 46
        rings = ((24, 9, self.phase, T.accent),
                 (19, 7, -self.phase * 1.25 + 0.8, T.purple),
                 (14, 5, self.phase * 0.85 + 1.6, T.blue))
        for rx, ry, angle, colour in rings:
            pts: List[float] = []
            for i in range(28):
                th = 2 * math.pi * i / 28
                x, y = rx * math.cos(th), ry * math.sin(th)
                ca, sa = math.cos(angle), math.sin(angle)
                pts.extend([ox + x * ca - y * sa, cy + x * sa + y * ca])
            self.create_polygon(pts, fill="", outline=colour, width=2, smooth=True)
        core = 4 + (1.4 * math.sin(self.phase * 1.6) if self.is_active else 0)
        self.create_oval(ox - core, cy - core, ox + core, cy + core,
                         fill=T.accent, outline=T.text_hi, width=1)

        self.create_text(ox - 40, cy - 9, text=APP_NAME, anchor="e",
                         font=(FONT_FAMILY, F.title, "bold"), fill=T.text_hi)
        self.create_text(ox - 40, cy + 11, text=fa("استودیوی مسترینگ صدا و روتوش ویدیو"),
                         anchor="e", font=(FONT_FAMILY, F.small), fill=T.text_med)

        # Level meter on the left, mirroring the RTL reading direction
        bars, bw, gap = 26, 4, 4
        for b in range(bars):
            if self.is_active:
                bh = 5 + 20 * abs(math.sin(self.phase * 1.7 + b * 0.42))
            else:
                bh = 3
            bx = 24 + b * (bw + gap)
            if bx > ox - 230:
                break
            colour = (T.accent, T.purple, T.blue)[b % 3]
            self.create_line(bx, cy - bh, bx, cy + bh, fill=colour, width=bw, capstyle="round")

    def destroy(self) -> None:
        self._alive = False
        if self._job is not None:
            try:
                self.after_cancel(self._job)
            except tk.TclError:
                pass
        super().destroy()


# =============================================================================
# Application
# =============================================================================
class TopVoiceStudio(ctk.CTk):

    NAV = (
        ("voice", "مسترینگ صدای گوینده", "Audio Mastering"),
        ("video", "روتوش صدای ویدیو", "Video Voice Retouch"),
        ("character", "کاراکترهای صدا", "Voice Characters"),
        ("ducking", "موزیک و داکینگ هوشمند", "Smart Sidechain BGM"),
        ("converter", "مبدل فرمت‌های صوتی", "Media Converter"),
        ("watch", "پایش خودکار پوشه", "Zero-Click Watch"),
        ("wizard", "کالیبراسیون برای دیگران", "Voice Calibration"),
    )

    def _apply_window_icon(self) -> None:
        """Put the application icon on the window and the taskbar button.

        A frozen build gets its icon from the executable, but running from
        source does not, and on Windows the taskbar reads the window icon
        rather than the file's. Purely cosmetic, so any failure here is
        swallowed: an odd window manager must not stop the studio opening.
        """
        for folder in (BUNDLE_DIR, SCRIPT_DIR):
            ico = folder / "packaging" / "icon.ico"
            png = folder / "packaging" / "icon.png"
            try:
                if sys.platform == "win32" and ico.exists():
                    # `default` hands the icon to the dialogs as well, so a file
                    # picker does not open wearing the bare Tk feather.
                    self.iconbitmap(default=str(ico))
                    return
                if png.exists():
                    self._icon_image = tk.PhotoImage(file=str(png))
                    self.iconphoto(True, self._icon_image)
                    return
            except Exception:
                continue

    def __init__(self):
        super().__init__()
        self.title(f"{APP_NAME} - استودیوی مسترینگ صدا")
        self.configure(fg_color=T.bg)
        self._apply_window_icon()

        self._fit_to_display()

        # --- job state -------------------------------------------------
        self._busy = False
        self._cancel = threading.Event()
        self._run_buttons: List[ctk.CTkButton] = []
        self.watch_daemon: Optional[WatchFolderDaemon] = None
        self.last_output: Optional[Path] = None

        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=1)

        self._build_sidebar()
        self.header = StudioHeader(self)
        self.header.grid(row=0, column=0, sticky="ew")
        self._build_pages()
        self._switch_tab("voice")
        # Deferred: inside __init__ the window is not mapped yet, so winfo_width()
        # still reports the placeholder default and centring lands nowhere.
        self.after(80, self._autosize)

        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(400, self._startup_checks)

    # ------------------------------------------------------------------
    # display fitting
    # ------------------------------------------------------------------
    def _fit_to_display(self) -> None:
        plan = _SCALING_PLAN or plan_scaling()
        self.minsize(int(plan["min_width"]), int(plan["min_height"]))
        self.geometry(f"{int(plan['width'])}x{int(plan['height'])}")

    def _autosize(self) -> None:
        """
        Size the window from what the built pages actually need.

        Predicting the size from DPI numbers is not reliable: the same code lands
        on a different window size depending on the DPI-awareness context the
        process is launched in, and a window that looked right when driven
        in-process came up clipped when started from a shell. Measuring how many
        real pixels one geometry unit produces, then sizing from the pages'
        measured requirement, works in every context.
        """
        try:
            self.update_idletasks()
            # Real pixels produced by one geometry unit. Asked of the live window,
            # this is the one number that is correct in every DPI context.
            ratio = 1.0
            if ScalingTracker is not None:
                try:
                    ratio = float(ScalingTracker.get_window_scaling(self)) or 1.0
                except Exception:
                    ratio = 1.0
            if not (0.1 < ratio < 10):
                ratio = 1.0

            need_w = max(page.winfo_reqwidth() for page in self.pages.values())
            need_h = max(page.winfo_reqheight() for page in self.pages.values())
            need_w += self.sidebar.winfo_reqwidth() + int(70 * ratio)
            need_h += self.header.winfo_reqheight() + int(60 * ratio)

            screen_w, screen_h = self.winfo_screenwidth(), self.winfo_screenheight()
            want_w = int(min(need_w, screen_w - 60))
            want_h = int(min(need_h, screen_h - 90))

            units_w, units_h = int(want_w / ratio), int(want_h / ratio)
            self.minsize(min(700, units_w), min(480, units_h))
            self.geometry(f"{units_w}x{units_h}")
            self.update_idletasks()
            real_w, real_h = self.winfo_width(), self.winfo_height()
            self.wm_geometry(f"+{max(0, (screen_w - real_w) // 2)}"
                             f"+{max(0, (screen_h - real_h) // 3)}")
            log.info("autosize: ratio %.3f, need %dx%d -> window %dx%d on %dx%d screen",
                     ratio, need_w, need_h, real_w, real_h, screen_w, screen_h)
        except tk.TclError:
            pass

    # ------------------------------------------------------------------
    # helpers
    # ------------------------------------------------------------------
    def _ui(self, func: Callable, *args, **kwargs) -> None:
        """Marshal a call onto the Tk thread, tolerating a closed window."""
        def run() -> None:
            try:
                func(*args, **kwargs)
            except tk.TclError:
                pass
        try:
            self.after(0, run)
        except (tk.TclError, RuntimeError):
            pass

    def _startup_checks(self) -> None:
        try:
            ensure_ffmpeg()
        except FFmpegMissingError as exc:
            messagebox.showerror(f"{APP_NAME} - FFmpeg", str(exc))
            return
        try:
            processor = VoiceProcessor("my_voice_signature")
        except TopVoiceError as exc:
            messagebox.showerror(f"{APP_NAME} - پریست", str(exc))
            return
        for warning in processor.preset_warnings:
            self._log(self.voice_log, f"[هشدار پریست] {warning}")

    # ------------------------------------------------------------------
    def _log(self, box: ctk.CTkTextbox, message: str) -> None:
        box.configure(state="normal")
        box.insert("end", message.rstrip() + "\n")
        box.see("end")
        box.configure(state="disabled")

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        state = "disabled" if busy else "normal"
        for button in self._run_buttons:
            try:
                button.configure(state=state)
            except tk.TclError:
                pass
        self.btn_cancel.configure(state="normal" if busy else "disabled")
        self.header.set_active(busy)

    def run_job(
        self,
        work: Callable[[Callable[[float, str], None], threading.Event], object],
        log_box: ctk.CTkTextbox,
        progress: Optional[ctk.CTkProgressBar] = None,
        title: str = "پردازش",
    ) -> None:
        """
        Run one background job at a time.

        Every action funnels through here so the whole UI shares a single busy
        state and a single cancel signal; previously three of the six pages had
        no re-entrancy guard at all and two clicks raced on the same output file.
        """
        if self._busy:
            messagebox.showinfo(APP_NAME, fa("یک پردازش دیگر در حال اجراست. لطفاً صبر کنید یا آن را لغو کنید."))
            return

        self._cancel.clear()
        self._set_busy(True)
        if progress is not None:
            progress.set(0)
        self._log(log_box, f"\n▶ {title}")

        def report(fraction: float, message: str) -> None:
            if progress is not None:
                self._ui(progress.set, max(0.0, min(1.0, fraction)))
            self._ui(self._log, log_box, f"   {message}")

        def runner() -> None:
            try:
                result = work(report, self._cancel)
                if isinstance(result, Path):
                    self.last_output = result
                    self._ui(self._log, log_box, f"✔ ذخیره شد: {result}")
                    self._ui(self.btn_open_output.configure, state="normal")
                self._ui(self._log, log_box, "✔ پایان یافت.")
            except CancelledError:
                self._ui(self._log, log_box, "■ لغو شد.")
                if progress is not None:
                    self._ui(progress.set, 0)
            except Exception as exc:                        # surfaced, never swallowed
                log.exception("job failed")
                self._ui(self._log, log_box, f"✖ خطا: {exc}")
                self._ui(messagebox.showerror, f"{APP_NAME} - خطا", str(exc))
            finally:
                self._ui(self._set_busy, False)

        threading.Thread(target=runner, daemon=True).start()

    def _cancel_job(self) -> None:
        if self._busy:
            self._cancel.set()

    # ------------------------------------------------------------------
    # sidebar
    # ------------------------------------------------------------------
    def _build_sidebar(self) -> None:
        self.sidebar = ctk.CTkFrame(self, width=228, corner_radius=0, fg_color=T.nav,
                                    border_width=1, border_color=T.border)
        self.sidebar.grid(row=0, column=1, rowspan=2, sticky="nsew")
        self.sidebar.grid_propagate(False)
        self.sidebar.grid_columnconfigure(0, weight=1)
        self.sidebar.grid_rowconfigure(8, weight=1)

        brand = ctk.CTkFrame(self.sidebar, fg_color="transparent")
        brand.grid(row=0, column=0, padx=16, pady=(14, 8), sticky="ew")
        ctk.CTkLabel(brand, text="NEURAL AUDIO ENGINE", anchor="e",
                     font=ctk.CTkFont(FONT_FAMILY, F.micro, weight="bold"),
                     text_color=T.accent).pack(anchor="e", fill="x")
        ctk.CTkLabel(brand, text="TOPVOICE", anchor="e",
                     font=ctk.CTkFont(FONT_FAMILY, F.brand, weight="bold"),
                     text_color=T.text_hi).pack(anchor="e", fill="x")

        self.nav_btns: Dict[str, ctk.CTkButton] = {}
        for index, (tab_id, title_fa, sub_en) in enumerate(self.NAV, start=1):
            button = ctk.CTkButton(
                self.sidebar, text=fa(title_fa) + f"\n{sub_en}", anchor="e",
                font=ctk.CTkFont(FONT_FAMILY, F.body, weight="bold"),
                height=48, corner_radius=8, fg_color=T.nav_item,
                hover_color=T.nav_item_hover, text_color=T.text_hi,
                command=lambda t=tab_id: self._switch_tab(t),
            )
            button.grid(row=index, column=0, padx=12, pady=4, sticky="ew")
            self.nav_btns[tab_id] = button

        status = ctk.CTkFrame(self.sidebar, corner_radius=8, fg_color=T.card,
                              border_width=1, border_color=T.border)
        status.grid(row=9, column=0, padx=12, pady=(10, 5), sticky="ew")
        ctk.CTkLabel(status, text="● ACTIVE SIGNATURE", anchor="e",
                     font=ctk.CTkFont(FONT_FAMILY, F.micro, weight="bold"),
                     text_color=T.green).pack(anchor="e", fill="x", padx=12, pady=(10, 2))
        self.lbl_status_profile = ctk.CTkLabel(
            status, text="", anchor="e", justify="right", wraplength=180,
            font=ctk.CTkFont(FONT_FAMILY, F.small, weight="bold"), text_color=T.accent)
        self.lbl_status_profile.pack(anchor="e", fill="x", padx=12, pady=(0, 10))

        self.btn_cancel = ctk.CTkButton(
            self.sidebar, text=fa("لغو پردازش جاری"), height=36,
            font=ctk.CTkFont(FONT_FAMILY, F.body, weight="bold"),
            fg_color=T.red_surface, hover_color=T.red_surface_hover,
            text_color=T.red, border_width=1, border_color=T.red,
            state="disabled", command=self._cancel_job)
        self.btn_cancel.grid(row=10, column=0, padx=14, pady=(0, 6), sticky="ew")

        self.btn_open_output = ctk.CTkButton(
            self.sidebar, text=fa("باز کردن پوشه‌ی خروجی"), height=36,
            font=ctk.CTkFont(FONT_FAMILY, F.body), fg_color=T.btn, hover_color=T.btn_hover,
            state="disabled",
            command=lambda: open_folder(self.last_output.parent if self.last_output else SCRIPT_DIR))
        self.btn_open_output.grid(row=11, column=0, padx=14, pady=(0, 8), sticky="ew")

        ctk.CTkLabel(
            self.sidebar, text=fa(CREDIT) + "\nv" + APP_VERSION,
            font=ctk.CTkFont(FONT_FAMILY, F.small, weight="bold"),
            text_color=T.text_med, justify="center",
        ).grid(row=12, column=0, padx=12, pady=(2, 10), sticky="ew")

    # ------------------------------------------------------------------
    # reusable pieces
    # ------------------------------------------------------------------
    @staticmethod
    def _card(parent) -> ctk.CTkFrame:
        card = ctk.CTkFrame(parent, corner_radius=10, fg_color=T.card,
                            border_width=1, border_color=T.border)
        card.pack(fill="x", pady=4)
        return card

    def _file_row(self, parent, label: str, placeholder: str,
                  filetypes: Sequence[Tuple[str, str]],
                  on_pick: Optional[Callable[[str], None]] = None,
                  button_text: str = "انتخاب فایل") -> ctk.CTkEntry:
        """
        One labelled file picker.

        Columns run button / field / label so that, read right to left, the label
        comes first and the action last - the order a Persian reader expects.
        """
        card = self._card(parent)
        card.grid_columnconfigure(1, weight=1)

        entry = ctk.CTkEntry(card, height=40, fg_color=T.input_bg, border_color=T.border,
                             text_color=T.text_hi, font=ctk.CTkFont(FONT_FAMILY, F.body),
                             placeholder_text=fa(placeholder), justify="right")
        entry.grid(row=0, column=1, padx=8, pady=8, sticky="ew")

        ctk.CTkLabel(card, text=fa(label), anchor="e", width=112,
                     font=ctk.CTkFont(FONT_FAMILY, F.label, weight="bold"), text_color=T.accent
                     ).grid(row=0, column=2, padx=(10, 12), pady=10, sticky="e")

        def browse() -> None:
            chosen = filedialog.askopenfilename(filetypes=list(filetypes))
            if chosen:
                entry.delete(0, "end")
                entry.insert(0, chosen)
                if on_pick:
                    on_pick(chosen)

        ctk.CTkButton(card, text=fa(button_text), height=40, width=104,
                      font=ctk.CTkFont(FONT_FAMILY, F.body, weight="bold"),
                      fg_color=T.btn, hover_color=T.btn_hover, command=browse
                      ).grid(row=0, column=0, padx=14, pady=9)
        return entry

    def _dir_row(self, parent, label: str, initial: str = "") -> ctk.CTkEntry:
        card = self._card(parent)
        card.grid_columnconfigure(1, weight=1)
        entry = ctk.CTkEntry(card, height=40, fg_color=T.input_bg, border_color=T.border,
                             text_color=T.text_hi, font=ctk.CTkFont(FONT_FAMILY, F.body),
                             placeholder_text=fa("پیش‌فرض: کنار فایل ورودی"), justify="right")
        if initial:
            entry.insert(0, initial)
        entry.grid(row=0, column=1, padx=10, pady=9, sticky="ew")
        ctk.CTkLabel(card, text=fa(label), anchor="e",
                     font=ctk.CTkFont(FONT_FAMILY, F.label, weight="bold"), text_color=T.text_hi
                     ).grid(row=0, column=2, padx=16, pady=9, sticky="e")

        def browse() -> None:
            chosen = filedialog.askdirectory()
            if chosen:
                entry.delete(0, "end")
                entry.insert(0, chosen)

        ctk.CTkButton(card, text=fa("انتخاب پوشه"), height=40, width=104,
                      font=ctk.CTkFont(FONT_FAMILY, F.body, weight="bold"),
                      fg_color=T.btn, hover_color=T.btn_hover, command=browse
                      ).grid(row=0, column=0, padx=14, pady=9)
        return entry

    def _action_button(self, parent, text: str, command: Callable[[], None]) -> ctk.CTkButton:
        button = ctk.CTkButton(parent, text=fa(text), height=48, corner_radius=10,
                               font=ctk.CTkFont(FONT_FAMILY, F.action, weight="bold"),
                               fg_color=T.accent, hover_color=T.accent_hover,
                               text_color=T.accent_ink, command=command)
        button.pack(fill="x", pady=(12, 4))
        self._run_buttons.append(button)
        return button

    @staticmethod
    def _log_box(parent, height: int = 150) -> ctk.CTkTextbox:
        box = ctk.CTkTextbox(parent, height=height, corner_radius=10, fg_color=T.input_bg,
                             border_width=1, border_color=T.border, wrap="word",
                             font=ctk.CTkFont(FONT_CODE, F.code), text_color=T.log_ink)
        box.pack(fill="both", expand=True, pady=(6, 0))
        box.configure(state="disabled")
        return box

    @staticmethod
    def _progress(parent) -> ctk.CTkProgressBar:
        bar = ctk.CTkProgressBar(parent, height=8, corner_radius=4,
                                 progress_color=T.accent, fg_color=T.card_high)
        bar.set(0)
        bar.pack(fill="x", pady=4)
        return bar

    # ------------------------------------------------------------------
    def _build_pages(self) -> None:
        self.content = ctk.CTkFrame(self, fg_color=T.bg, corner_radius=0)
        self.content.grid(row=1, column=0, sticky="nsew", padx=16, pady=(10, 14))
        self.content.grid_columnconfigure(0, weight=1)
        self.content.grid_rowconfigure(0, weight=1)

        self.pages: Dict[str, ctk.CTkScrollableFrame] = {}
        for tab_id, builder in (
            ("voice", self._page_voice), ("video", self._page_video),
            ("character", self._page_character),
            ("ducking", self._page_ducking), ("converter", self._page_converter),
            ("watch", self._page_watch), ("wizard", self._page_wizard),
        ):
            # Scrollable, so a short window scrolls instead of hiding the controls.
            frame = ctk.CTkScrollableFrame(self.content, fg_color="transparent",
                                           scrollbar_button_color=T.border,
                                           scrollbar_button_hover_color=T.btn_hover)
            frame.grid_columnconfigure(0, weight=1)
            builder(frame)
            self.pages[tab_id] = frame

    def _switch_tab(self, tab_id: str) -> None:
        for other, button in self.nav_btns.items():
            if other == tab_id:
                button.configure(fg_color=T.nav_item_active, text_color=T.accent,
                                 border_width=1, border_color=T.border_active)
            else:
                button.configure(fg_color=T.nav_item, text_color=T.text_hi, border_width=0)
        for other, page in self.pages.items():
            if other == tab_id:
                page.grid(row=0, column=0, sticky="nsew")
            else:
                page.grid_forget()

    # ------------------------------------------------------------------
    # page 1: audio mastering
    # ------------------------------------------------------------------
    def _page_voice(self, page) -> None:
        self.entry_voice_in = self._file_row(
            page, "فایل صوتی خام:", "مسیر فایل صوتی (wav / mp3 / m4a / flac)",
            [("Audio", "*.wav *.mp3 *.m4a *.flac *.aac *.ogg *.opus"), ("All files", "*.*")],
            on_pick=lambda p: self._show_media_info(p, self.lbl_voice_info))

        self.lbl_voice_info = ctk.CTkLabel(page, text="", anchor="e", justify="right",
                                           font=ctk.CTkFont(FONT_CODE, F.code), text_color=T.text_med)
        self.lbl_voice_info.pack(fill="x", padx=6, pady=(0, 2))

        card = self._card(page)
        card.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(card, text=fa("پلتفرم انتشار:"), anchor="e", width=112,
                     font=ctk.CTkFont(FONT_FAMILY, F.label, weight="bold"), text_color=T.text_hi
                     ).grid(row=0, column=1, padx=(10, 12), pady=(12, 4), sticky="e")
        self.combo_platform = ctk.CTkComboBox(
            card, height=38, values=list(PLATFORM_PRESETS), justify="right",
            font=ctk.CTkFont(FONT_FAMILY, F.body), fg_color=T.input_bg, border_color=T.border,
            button_color=T.btn, button_hover_color=T.btn_hover, command=self._on_platform)
        self.combo_platform.set(DEFAULT_PLATFORM)
        self.combo_platform.grid(row=0, column=0, padx=(14, 8), pady=(12, 4), sticky="ew")

        ctk.CTkLabel(card, text=fa("پروفایل امضا:"), anchor="e", width=112,
                     font=ctk.CTkFont(FONT_FAMILY, F.label, weight="bold"), text_color=T.text_hi
                     ).grid(row=1, column=1, padx=(10, 12), pady=4, sticky="e")
        self.profile_keys = available_presets() or ["my_voice_signature"]
        self.combo_profile = ctk.CTkComboBox(
            card, height=38, values=[fa(PROFILE_LABELS.get(k, k)) for k in self.profile_keys],
            justify="right", font=ctk.CTkFont(FONT_FAMILY, F.body), fg_color=T.input_bg,
            border_color=T.border, button_color=T.btn, button_hover_color=T.btn_hover,
            command=self._on_profile)
        default_key = (DEFAULT_SIGNATURE if DEFAULT_SIGNATURE in self.profile_keys
                       else self.profile_keys[0])
        self.combo_profile.set(fa(PROFILE_LABELS.get(default_key, default_key)))
        self.combo_profile.grid(row=1, column=0, padx=(14, 8), pady=4, sticky="ew")

        self.lbl_platform_desc = ctk.CTkLabel(
            card, text=fa(PLATFORM_PRESETS[DEFAULT_PLATFORM]["desc"]),
            anchor="e", justify="right", wraplength=520,
            font=ctk.CTkFont(FONT_FAMILY, F.body), text_color=T.green)
        self.lbl_platform_desc.grid(row=2, column=0, columnspan=2, padx=14, pady=(6, 2), sticky="ew")

        self.lbl_target = ctk.CTkLabel(card, text="", anchor="e",
                                       font=ctk.CTkFont(FONT_CODE, F.code), text_color=T.text_hi)
        self.lbl_target.grid(row=3, column=0, columnspan=2, padx=14, pady=(0, 2), sticky="ew")

        self.lbl_platform_src = ctk.CTkLabel(
            card, text="", anchor="e", justify="right", wraplength=520,
            font=ctk.CTkFont(FONT_FAMILY, F.small), text_color=T.text_med)
        self.lbl_platform_src.grid(row=4, column=0, columnspan=2, padx=14, pady=(0, 4), sticky="ew")

        self.lbl_signature_hint = ctk.CTkLabel(
            card, text="", anchor="e", justify="right", wraplength=520,
            font=ctk.CTkFont(FONT_FAMILY, F.small), text_color=T.text_med)
        self.lbl_signature_hint.grid(row=5, column=0, columnspan=2, padx=14, pady=(0, 10), sticky="ew")
        opts = self._card(page)
        self.sw_silence = ctk.CTkSwitch(opts, text=fa("حذف خودکار سکوت‌های اضافی"),
                                        font=ctk.CTkFont(FONT_FAMILY, F.label, weight="bold"),
                                        text_color=T.text_hi, progress_color=T.accent)
        self.sw_silence.pack(side="right", padx=(18, 10), pady=12)
        self.sw_denoise = ctk.CTkSwitch(opts, text=fa("کاهش نویز زمینه"),
                                        font=ctk.CTkFont(FONT_FAMILY, F.label, weight="bold"),
                                        text_color=T.text_hi, progress_color=T.accent)
        self.sw_denoise.pack(side="right", padx=10, pady=12)
        self.seg_format = ctk.CTkSegmentedButton(
            opts, height=36, values=[fa("WAV و MP3"), fa("فقط WAV"), fa("فقط MP3")],
            font=ctk.CTkFont(FONT_FAMILY, F.body, weight="bold"),
            selected_color=T.purple, selected_hover_color=T.purple_hover,
            fg_color=T.input_bg, unselected_color=T.card_high)
        self.seg_format.set(fa("WAV و MP3"))
        self.seg_format.pack(side="left", padx=18, pady=12)

        self.btn_use_signature = ctk.CTkButton(
            card, text=fa("اعمال امضای پیشنهادی پلتفرم"), height=30,
            font=ctk.CTkFont(FONT_FAMILY, F.small), fg_color=T.btn,
            hover_color=T.btn_hover, command=self._use_recommended_signature)
        self.btn_use_signature.grid(row=6, column=0, columnspan=2, padx=14, pady=(0, 10), sticky="e")

        # Runs last: it writes into every label and button built above.
        self._on_platform(DEFAULT_PLATFORM)

        self.entry_voice_out = self._dir_row(page, "پوشه‌ی خروجی:")
        self._action_button(page, "پردازش و مسترینگ هوشمند", self._run_voice)
        self.voice_progress = self._progress(page)
        self.voice_log = self._log_box(page)

    AUTHORITY_LABEL = {
        "published": ("استاندارد منتشرشده", T.green),
        "measured": ("رفتار اندازه‌گیری‌شده", T.accent),
        "engineering": ("انتخاب مهندسی", T.text_med),
    }

    def _on_platform(self, value: str) -> None:
        """
        Show what the selection actually does, and on whose authority.

        The old copy promised tonal qualities - "maximum word separation",
        "velvety" - that a loudness target cannot deliver; tone comes from the
        signature profile. What the platform genuinely controls is the delivery
        spec, so that is what it now reports, along with whether the figure is a
        published standard or a measurement of undocumented behaviour.
        """
        spec = PLATFORM_PRESETS.get(value)
        if not spec:
            return
        tag, colour = self.AUTHORITY_LABEL[spec["authority"]]
        self.lbl_platform_desc.configure(text=fa(spec["desc"]))
        self.lbl_target.configure(
            text=f"{spec['target_lufs']:.0f} LUFS stereo  ·  {spec['mono_lufs']:.0f} mono"
                 f"   |   peak {spec['target_tp']:.1f} dBTP   |   range {spec['target_lra']:.0f} LU")
        norm = ("پلتفرم روی پخش نرمال‌سازی می‌کند"
                if spec["normalises"] else "پلتفرم سطح را دست نمی‌زند")
        self.lbl_platform_src.configure(text=fa(f"[{tag}] {spec['source']} — {norm}"),
                                        text_color=colour)

        self._refresh_signature_hint()

    def _on_profile(self, _value: str) -> None:
        self._refresh_status_card()
        self._refresh_signature_hint()

    def _refresh_signature_hint(self) -> None:
        """
        Say what tone the platform would suggest, without acting on it.

        The signature is a voice identity, so the app never trades it away on a
        dropdown change; the suggestion sits here with its reason until someone
        chooses to take it.
        """
        spec = PLATFORM_PRESETS.get(self.combo_platform.get())
        if not spec:
            return
        wanted = spec["signature"]
        applied = self._selected_profile_key() == wanted
        self.btn_use_signature.configure(state="disabled" if applied else "normal")
        if applied:
            self.lbl_signature_hint.configure(
                text=fa("امضای فعلی، پیشنهاد همین پلتفرم است: " + spec["signature_reason"]),
                text_color=T.green)
        else:
            self.lbl_signature_hint.configure(
                text=fa(f"پیشنهاد این پلتفرم «{PROFILE_LABELS.get(wanted, wanted)}» است — "
                        f"{spec['signature_reason']}"),
                text_color=T.text_med)

    def _use_recommended_signature(self) -> None:
        spec = PLATFORM_PRESETS.get(self.combo_platform.get())
        if not spec or spec["signature"] not in self.profile_keys:
            return
        key = spec["signature"]
        self.combo_profile.set(fa(PROFILE_LABELS.get(key, key)))
        self._refresh_status_card()
        self._refresh_signature_hint()

    def _selected_profile_key(self) -> str:
        label = self.combo_profile.get()
        for key in self.profile_keys:
            if fa(PROFILE_LABELS.get(key, key)) == label:
                return key
        return self.profile_keys[0]

    def _refresh_status_card(self) -> None:
        key = self._selected_profile_key()
        try:
            preset = json.loads(VoiceProcessor.resolve_preset_path(key).read_text(encoding="utf-8"))
            name = str(preset.get("profile_name", key))
            version = preset.get("version", "?")
        except Exception:
            name, version = key, "?"
        # Profile names carry a long parenthetical that will not fit the rail.
        name = name.split("(")[0].strip() or key
        if len(name) > 34:
            name = name[:33] + "…"
        self.lbl_status_profile.configure(text=fa(name + "\nنسخه " + str(version)))

    def _show_media_info(self, path: str, label: ctk.CTkLabel) -> None:
        def work() -> None:
            try:
                info = probe_media(Path(path))
                text = (f"{human_duration(info['duration'])}   ·   "
                        f"{info['sample_rate'] or '?'} Hz   ·   "
                        f"{info['channels'] or '?'} ch   ·   {info['audio_codec'] or '?'}")
                if not info["has_audio"]:
                    text = "این فایل تراک صوتی ندارد"
            except Exception as exc:
                text = f"{exc}"
            self._ui(label.configure, text=text)
        threading.Thread(target=work, daemon=True).start()

    def _run_voice(self) -> None:
        src = self.entry_voice_in.get().strip()
        if not src or not Path(src).exists():
            messagebox.showwarning(APP_NAME, fa("لطفاً ابتدا یک فایل صوتی معتبر انتخاب کنید."))
            return

        spec = PLATFORM_PRESETS.get(self.combo_platform.get(), {})
        target_lufs = spec.get("target_lufs", -16.0)
        target_tp = spec.get("target_tp", -1.0)
        target_lra = spec.get("target_lra", 7.0)
        mono_lufs = spec.get("mono_lufs")
        profile = self._selected_profile_key()
        fmt_label = self.seg_format.get()
        fmt = "wav" if fa("فقط WAV") == fmt_label else "mp3" if fa("فقط MP3") == fmt_label else "both"
        remove_silence = bool(self.sw_silence.get())
        denoise = bool(self.sw_denoise.get())

        out_dir = self.entry_voice_out.get().strip()
        out_path = str(Path(out_dir) / f"{Path(src).stem}_Mastered.wav") if out_dir else None

        def work(report, cancel):
            processor = VoiceProcessor(preset_path=profile)
            for warning in processor.preset_warnings:
                report(0.0, f"هشدار پریست: {warning}")
            return processor.process_file(
                input_path=src, output_path=out_path, target_lufs=target_lufs,
                target_tp=target_tp, target_lra=target_lra, mono_lufs=mono_lufs,
                output_format=fmt, remove_silence=remove_silence,
                denoise=denoise, progress_callback=report, cancel=cancel)

        self.run_job(work, self.voice_log, self.voice_progress,
                     f"مسترینگ {Path(src).name}  →  {target_lufs:.1f} LUFS / {target_tp:.1f} dBTP")

    # ------------------------------------------------------------------
    # page 2: video
    # ------------------------------------------------------------------
    def _page_video(self, page) -> None:
        banner = self._card(page)
        ctk.CTkLabel(banner, text=fa("روتوش صدای ویدیوهای آموزشی"), anchor="e",
                     font=ctk.CTkFont(FONT_FAMILY, F.nav, weight="bold"), text_color=T.green
                     ).pack(anchor="e", fill="x", padx=16, pady=(10, 2))
        ctk.CTkLabel(banner, anchor="e", justify="right", wraplength=560,
                     text=fa("بدون حذف سکوت، تصویر کپی مستقیم می‌شود و ۱۰۰٪ دست‌نخورده می‌ماند.\n"
                             "با فعال کردن حذف سکوت، تصویر هم برش می‌خورد و ناچار دوباره رمزگذاری می‌شود."),
                     font=ctk.CTkFont(FONT_FAMILY, F.body), text_color=T.text_med
                     ).pack(anchor="e", fill="x", padx=16, pady=(0, 10))

        self.entry_video_in = self._file_row(
            page, "فایل ویدیو:", "mp4 / mov / mkv / avi / webm",
            [("Video", "*.mp4 *.mov *.mkv *.avi *.webm *.m4v"), ("All files", "*.*")],
            on_pick=lambda p: self._show_media_info(p, self.lbl_video_info),
            button_text="انتخاب ویدیو")
        self.lbl_video_info = ctk.CTkLabel(page, text="", anchor="e",
                                           font=ctk.CTkFont(FONT_CODE, F.code), text_color=T.text_med)
        self.lbl_video_info.pack(fill="x", padx=6, pady=(0, 2))

        self.entry_video_bgm = self._file_row(
            page, "موزیک پس‌زمینه:", "اختیاری",
            [("Audio", "*.mp3 *.wav *.m4a *.flac *.ogg"), ("All files", "*.*")],
            button_text="انتخاب موزیک")

        card = self._card(page)
        card.grid_columnconfigure((0, 2), weight=1)
        ctk.CTkLabel(card, text=fa("ولوم موزیک (dB):"), anchor="e",
                     font=ctk.CTkFont(FONT_FAMILY, F.body), text_color=T.text_hi
                     ).grid(row=0, column=3, padx=(14, 6), pady=10, sticky="e")
        self.slider_bgm_vol = ctk.CTkSlider(card, from_=-36, to=-12, number_of_steps=24,
                                            progress_color=T.purple, button_color=T.purple,
                                            command=lambda v: self.lbl_bgm_vol.configure(text=f"{v:.0f} dB"))
        self.slider_bgm_vol.set(-22)
        self.slider_bgm_vol.grid(row=0, column=2, padx=6, pady=8, sticky="ew")
        self.lbl_bgm_vol = ctk.CTkLabel(card, text="-22 dB", width=58,
                                        font=ctk.CTkFont(FONT_CODE, F.code), text_color=T.accent)
        self.lbl_bgm_vol.grid(row=0, column=1, padx=(0, 10), pady=10)

        ctk.CTkLabel(card, text=fa("عمق داکینگ:"), anchor="e",
                     font=ctk.CTkFont(FONT_FAMILY, F.body), text_color=T.text_hi
                     ).grid(row=1, column=3, padx=(14, 6), pady=(0, 12), sticky="e")
        self.slider_duck = ctk.CTkSlider(card, from_=4, to=24, number_of_steps=20,
                                         progress_color=T.purple, button_color=T.purple,
                                         command=lambda v: self.lbl_duck.configure(text=f"-{v:.0f} dB"))
        self.slider_duck.set(15)
        self.slider_duck.grid(row=1, column=2, padx=6, pady=(0, 12), sticky="ew")
        self.lbl_duck = ctk.CTkLabel(card, text="-15 dB", width=58,
                                     font=ctk.CTkFont(FONT_CODE, F.code), text_color=T.accent)
        self.lbl_duck.grid(row=1, column=1, padx=(0, 10), pady=(0, 12))

        opts = self._card(page)
        self.sw_video_silence = ctk.CTkSwitch(
            opts, text=fa("حذف سکوت‌ها (تصویر دوباره رمزگذاری می‌شود)"),
            font=ctk.CTkFont(FONT_FAMILY, F.label, weight="bold"),
            text_color=T.text_hi, progress_color=T.accent)
        self.sw_video_silence.pack(side="right", padx=18, pady=12)
        self.sw_video_denoise = ctk.CTkSwitch(opts, text=fa("کاهش نویز زمینه"),
                                              font=ctk.CTkFont(FONT_FAMILY, F.label, weight="bold"),
                                              text_color=T.text_hi, progress_color=T.accent)
        self.sw_video_denoise.pack(side="right", padx=10, pady=12)

        self.entry_video_out = self._dir_row(page, "پوشه‌ی خروجی:")
        self._action_button(page, "روتوش صدا و ریمکس ویدیو", self._run_video)
        self.video_progress = self._progress(page)
        self.video_log = self._log_box(page, 130)

    def _run_video(self) -> None:
        src = self.entry_video_in.get().strip()
        if not src or not Path(src).exists():
            messagebox.showwarning(APP_NAME, fa("لطفاً ابتدا یک فایل ویدیویی معتبر انتخاب کنید."))
            return
        bgm = self.entry_video_bgm.get().strip()
        bgm = bgm if bgm and Path(bgm).exists() else None
        spec = PLATFORM_PRESETS.get(self.combo_platform.get(), {})
        target_lufs = spec.get("target_lufs", -16.0)
        target_tp = spec.get("target_tp", -1.5)
        target_lra = spec.get("target_lra", 7.0)
        mono_lufs = spec.get("mono_lufs")
        profile = self._selected_profile_key()
        bgm_vol = float(self.slider_bgm_vol.get())
        duck = float(self.slider_duck.get())
        remove_silence = bool(self.sw_video_silence.get())
        denoise = bool(self.sw_video_denoise.get())
        out_dir = self.entry_video_out.get().strip()
        src_path = Path(src)
        out_path = (str(Path(out_dir) / f"{src_path.stem}_Mastered{src_path.suffix}")
                    if out_dir else None)

        def work(report, cancel):
            processor = VoiceProcessor(preset_path=profile)
            return processor.process_video(
                video_path=src, output_path=out_path, target_lufs=target_lufs,
                target_tp=target_tp, target_lra=target_lra, mono_lufs=mono_lufs,
                remove_silence=remove_silence, denoise=denoise,
                bgm_path=bgm, bgm_volume=bgm_vol, bgm_ducking_db=duck,
                progress_callback=report, cancel=cancel)

        self.run_job(work, self.video_log, self.video_progress, f"روتوش {src_path.name}")


    # ------------------------------------------------------------------
    # page: voice characters
    # ------------------------------------------------------------------
    CATEGORY_TITLES = {
        "authentic": "بازتولید مسیرهای واقعی سیگنال",
        "voice": "شخصیت گوینده",
        "fantasy": "فانتزی",
        "digital": "دیجیتال و رباتیک",
    }

    def _page_character(self, page) -> None:
        note = self._card(page)
        ctk.CTkLabel(
            note, anchor="e", justify="right", wraplength=560,
            text=fa("کاراکتر، کل رنگ صدا را در دست می‌گیرد و جای امضا را می‌گیرد.\n"
                    "بلندی خروجی همچنان با مشخصات پلتفرم انتخابی تنظیم می‌شود."),
            font=ctk.CTkFont(FONT_FAMILY, F.body), text_color=T.green,
        ).pack(anchor="e", fill="x", padx=16, pady=10)

        self.entry_char_in = self._file_row(
            page, "فایل ورودی:", "صوت یا ویدیو",
            [("Media", "*.wav *.mp3 *.m4a *.flac *.mp4 *.mov *.mkv *.webm"), ("All files", "*.*")],
            on_pick=lambda p: self._show_media_info(p, self.lbl_char_info))
        self.lbl_char_info = ctk.CTkLabel(page, text="", anchor="e",
                                          font=ctk.CTkFont(FONT_CODE, F.small),
                                          text_color=T.text_med)
        self.lbl_char_info.pack(fill="x", padx=6, pady=(0, 2))

        # Characters are grouped by what they are, and each row says whether it
        # reproduces a real signal path or is a designed effect. The distinction
        # is the honest part of the feature and belongs on screen, not in a doc.
        self.character_specs = {}
        for name in available_characters():
            try:
                self.character_specs[name] = load_character(name)
            except Exception as exc:
                log.warning("skipping character %s: %s", name, exc)

        card = self._card(page)
        card.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(card, text=fa("کاراکتر:"), anchor="e", width=112,
                     font=ctk.CTkFont(FONT_FAMILY, F.label, weight="bold"),
                     text_color=T.accent).grid(row=0, column=1, padx=(10, 12), pady=9, sticky="e")

        self.char_labels = {}
        values = []
        for spec in sorted(self.character_specs.values(),
                           key=lambda x: (x.get("order", 999))):
            badge = "واقعی" if spec["kind"] == "authentic" else "جلوه"
            label = fa(f"{spec['name_fa']}  ·  {badge}")
            self.char_labels[label] = spec["id"]
            values.append(label)
        if not values:
            values = [fa("(کاراکتری یافت نشد)")]

        self.combo_character = ctk.CTkComboBox(
            card, height=38, values=values, justify="right",
            font=ctk.CTkFont(FONT_FAMILY, F.body), fg_color=T.input_bg,
            border_color=T.border, button_color=T.btn, button_hover_color=T.btn_hover,
            command=self._on_character)
        self.combo_character.set(values[0])
        self.combo_character.grid(row=0, column=0, padx=(14, 8), pady=9, sticky="ew")

        self.lbl_char_note = ctk.CTkLabel(
            card, text="", anchor="e", justify="right", wraplength=520,
            font=ctk.CTkFont(FONT_FAMILY, F.small), text_color=T.text_med)
        self.lbl_char_note.grid(row=1, column=0, columnspan=2, padx=14, pady=(2, 4), sticky="ew")

        self.lbl_char_detail = ctk.CTkLabel(
            card, text="", anchor="e", font=ctk.CTkFont(FONT_CODE, F.code),
            text_color=T.text_hi)
        self.lbl_char_detail.grid(row=2, column=0, columnspan=2, padx=14, pady=(0, 10), sticky="ew")

        self.entry_char_out = self._dir_row(page, "پوشه‌ی خروجی:")
        self._action_button(page, "اعمال کاراکتر", self._run_character)
        self.char_progress = self._progress(page)
        self.char_log = self._log_box(page, 150)
        self._on_character(values[0])

    def _on_character(self, label: str) -> None:
        spec = self.character_specs.get(self.char_labels.get(label, ""))
        if not spec:
            return
        self.lbl_char_note.configure(text=fa(spec.get("note_fa", "")))

        bits = []
        pitch = spec.get("pitch_semitones")
        if pitch:
            formant = spec.get("formant", "preserved")
            bits.append(f"pitch {pitch:+g} st ({formant})")
        band = spec.get("band") or {}
        if band.get("high_pass") or band.get("low_pass"):
            bits.append(f"band {band.get('high_pass', 20):.0f}-{band.get('low_pass', 20000):.0f} Hz")
        if spec.get("freq_shift_hz"):
            bits.append(f"freq shift {spec['freq_shift_hz']:+g} Hz")
        if spec.get("crush"):
            bits.append(f"crush {spec['crush']['bits']} bit")
        if spec.get("echo"):
            bits.append(f"{len(spec['echo'])} echo")
        kind = "بازتولید واقعی" if spec["kind"] == "authentic" else "جلوه‌ی طراحی‌شده"
        self.lbl_char_detail.configure(
            text=f"[{kind}]   " + "   |   ".join(bits) if bits else f"[{kind}]")

    def _run_character(self) -> None:
        src = self.entry_char_in.get().strip()
        if not src or not Path(src).exists():
            messagebox.showwarning(APP_NAME, fa("لطفاً ابتدا یک فایل معتبر انتخاب کنید."))
            return
        character = self.char_labels.get(self.combo_character.get())
        if not character:
            messagebox.showwarning(APP_NAME, fa("کاراکتری انتخاب نشده است."))
            return

        spec = PLATFORM_PRESETS.get(self.combo_platform.get(), {})
        target_lufs = spec.get("target_lufs", -16.0)
        target_tp = spec.get("target_tp", -1.0)
        target_lra = spec.get("target_lra", 7.0)
        mono_lufs = spec.get("mono_lufs")
        src_path = Path(src)
        out_dir = self.entry_char_out.get().strip()
        is_video = src_path.suffix.lower() in VIDEO_EXTS
        suffix = src_path.suffix if is_video else ".wav"
        out_path = (str(Path(out_dir) / f"{src_path.stem}_{character}{suffix}")
                    if out_dir else None)

        def work(report, cancel):
            processor = VoiceProcessor(preset_path=DEFAULT_SIGNATURE)
            if is_video:
                return processor.process_video(
                    video_path=src, output_path=out_path, target_lufs=target_lufs,
                    target_tp=target_tp, target_lra=target_lra, mono_lufs=mono_lufs,
                    character=character, progress_callback=report, cancel=cancel)
            return processor.process_file(
                input_path=src, output_path=out_path, target_lufs=target_lufs,
                target_tp=target_tp, target_lra=target_lra, mono_lufs=mono_lufs,
                character=character, output_format="both",
                progress_callback=report, cancel=cancel)

        self.run_job(work, self.char_log, self.char_progress,
                     f"کاراکتر «{self.character_specs[character]['name_fa']}» روی {src_path.name}")

    # ------------------------------------------------------------------
    # page 3: ducking
    # ------------------------------------------------------------------
    def _page_ducking(self, page) -> None:
        note = self._card(page)
        ctk.CTkLabel(note, anchor="e", justify="right", wraplength=560,
                     text=fa("صدای گوینده ابتدا مستر می‌شود، سپس موزیک زیر آن میکس می‌شود.\n"
                             "عمق داکینگ بر حسب دسی‌بل واقعی اعمال می‌شود."),
                     font=ctk.CTkFont(FONT_FAMILY, F.body), text_color=T.green
                     ).pack(anchor="e", fill="x", padx=14, pady=9)

        self.entry_duck_voice = self._file_row(
            page, "صدای گوینده:", "wav / mp3",
            [("Audio", "*.wav *.mp3 *.m4a *.flac"), ("All files", "*.*")], button_text="انتخاب صدا")
        self.entry_duck_bgm = self._file_row(
            page, "تراک موزیک:", "wav / mp3",
            [("Audio", "*.wav *.mp3 *.m4a *.flac"), ("All files", "*.*")], button_text="انتخاب موزیک")

        card = self._card(page)
        card.grid_columnconfigure(2, weight=1)
        ctk.CTkLabel(card, text=fa("عمق داکینگ:"), anchor="e",
                     font=ctk.CTkFont(FONT_FAMILY, F.body), text_color=T.text_hi
                     ).grid(row=0, column=3, padx=(14, 6), pady=9, sticky="e")
        self.slider_duck2 = ctk.CTkSlider(card, from_=4, to=24, number_of_steps=20,
                                          progress_color=T.purple, button_color=T.purple,
                                          command=lambda v: self.lbl_duck2.configure(text=f"-{v:.0f} dB"))
        self.slider_duck2.set(15)
        self.slider_duck2.grid(row=0, column=2, padx=6, pady=9, sticky="ew")
        self.lbl_duck2 = ctk.CTkLabel(card, text="-15 dB", width=58,
                                      font=ctk.CTkFont(FONT_CODE, F.code), text_color=T.accent)
        self.lbl_duck2.grid(row=0, column=1, padx=(0, 10), pady=12)
        self.sw_duck_master = ctk.CTkSwitch(card, text=fa("مسترینگ صدا پیش از میکس"),
                                            font=ctk.CTkFont(FONT_FAMILY, F.body, weight="bold"),
                                            text_color=T.text_hi, progress_color=T.accent)
        self.sw_duck_master.select()
        self.sw_duck_master.grid(row=1, column=0, columnspan=4, padx=16, pady=(0, 12), sticky="e")

        self._action_button(page, "ایجاد خروجی پادکست با داکینگ خودکار", self._run_ducking)
        self.duck_progress = self._progress(page)
        self.duck_log = self._log_box(page, 160)

    def _run_ducking(self) -> None:
        voice = self.entry_duck_voice.get().strip()
        music = self.entry_duck_bgm.get().strip()
        if not (voice and music and Path(voice).exists() and Path(music).exists()):
            messagebox.showwarning(APP_NAME, fa("لطفاً هر دو فایل صدا و موزیک را انتخاب کنید."))
            return
        profile = self._selected_profile_key()
        depth = float(self.slider_duck2.get())
        master_first = bool(self.sw_duck_master.get())
        spec = PLATFORM_PRESETS.get(self.combo_platform.get(), {})
        target_lufs = spec.get("target_lufs", -16.0)
        target_tp = spec.get("target_tp", -1.0)
        target_lra = spec.get("target_lra", 7.0)
        mono_lufs = spec.get("mono_lufs")
        voice_path = Path(voice)
        out = voice_path.parent / f"{voice_path.stem}_Podcast_Mix.wav"

        def work(report, cancel):
            processor = VoiceProcessor(preset_path=profile)
            source = voice
            temp: Optional[Path] = None
            try:
                if master_first:
                    temp = voice_path.parent / f".{voice_path.stem}_tmp_master.wav"
                    processor.process_file(
                        input_path=voice, output_path=str(temp), target_lufs=target_lufs,
                        target_tp=target_tp, target_lra=target_lra, mono_lufs=mono_lufs,
                        output_format="wav", verify_output=False,
                        progress_callback=lambda f, m: report(f * 0.7, m), cancel=cancel)
                    source = str(temp)
                report(0.8, "میکس موزیک با داکینگ ساید‌چین...")
                return processor.mix_with_ducking(
                    voice_wav=source, bgm_audio_path=music, output_path=str(out),
                    ducking_depth_db=depth, cancel=cancel)
            finally:
                if temp and temp.exists():
                    try:
                        temp.unlink()
                    except OSError:
                        pass

        self.run_job(work, self.duck_log, self.duck_progress, f"میکس پادکست {voice_path.name}")

    # ------------------------------------------------------------------
    # page 4: converter
    # ------------------------------------------------------------------
    def _page_converter(self, page) -> None:
        self.entry_conv_in = self._file_row(
            page, "فایل ورودی:", "هر فایل صوتی یا ویدیویی",
            [("Media", "*.wav *.mp3 *.m4a *.flac *.aac *.ogg *.opus *.mp4 *.mov *.mkv"),
             ("All files", "*.*")])

        card = self._card(page)
        card.grid_columnconfigure((0, 2, 4), weight=1)
        ctk.CTkLabel(card, text=fa("فرمت مقصد:"), anchor="e",
                     font=ctk.CTkFont(FONT_FAMILY, F.body, weight="bold"), text_color=T.text_hi
                     ).grid(row=0, column=5, padx=(14, 6), pady=9, sticky="e")
        # Offer only what this FFmpeg can actually write. Homebrew's build has
        # no libvorbis, so a mac would otherwise show OGG and then refuse it.
        self.combo_fmt = ctk.CTkComboBox(card, height=36, values=writable_formats(),
                                         font=ctk.CTkFont(FONT_FAMILY, F.body), fg_color=T.input_bg,
                                         border_color=T.border, button_color=T.btn,
                                         button_hover_color=T.btn_hover, command=self._on_format)
        self.combo_fmt.set(writable_formats()[0])
        self.combo_fmt.grid(row=0, column=4, padx=6, pady=9, sticky="ew")

        ctk.CTkLabel(card, text=fa("بیت‌ریت:"), anchor="e",
                     font=ctk.CTkFont(FONT_FAMILY, F.body, weight="bold"), text_color=T.text_hi
                     ).grid(row=0, column=3, padx=(14, 6), pady=9, sticky="e")
        self.combo_br = ctk.CTkComboBox(card, height=36, values=["320k", "256k", "192k", "128k"],
                                        font=ctk.CTkFont(FONT_FAMILY, F.body), fg_color=T.input_bg,
                                        border_color=T.border, button_color=T.btn,
                                        button_hover_color=T.btn_hover)
        self.combo_br.set("320k")
        self.combo_br.grid(row=0, column=2, padx=6, pady=9, sticky="ew")

        ctk.CTkLabel(card, text=fa("سمپل‌ریت:"), anchor="e",
                     font=ctk.CTkFont(FONT_FAMILY, F.body, weight="bold"), text_color=T.text_hi
                     ).grid(row=0, column=1, padx=(14, 6), pady=9, sticky="e")
        self.combo_sr = ctk.CTkComboBox(card, height=36, values=["48000", "44100", "96000"],
                                        font=ctk.CTkFont(FONT_FAMILY, F.body), fg_color=T.input_bg,
                                        border_color=T.border, button_color=T.btn,
                                        button_hover_color=T.btn_hover)
        self.combo_sr.set("48000")
        self.combo_sr.grid(row=0, column=0, padx=(14, 6), pady=9, sticky="ew")

        self.entry_conv_out = self._dir_row(page, "پوشه‌ی خروجی:")
        self._action_button(page, "تبدیل فرمت", self._run_convert)
        self.conv_progress = self._progress(page)
        self.conv_log = self._log_box(page, 160)
        self._on_format("MP3")

    def _on_format(self, value: str) -> None:
        """Bitrate is meaningless for the lossless formats, so grey it out."""
        lossless = value.upper() in ("WAV", "FLAC")
        self.combo_br.configure(state="disabled" if lossless else "normal")

    def _run_convert(self) -> None:
        src = self.entry_conv_in.get().strip()
        if not src or not Path(src).exists():
            messagebox.showwarning(APP_NAME, fa("لطفاً ابتدا فایل ورودی را انتخاب کنید."))
            return
        fmt = self.combo_fmt.get().strip().lower()
        if fmt not in CONVERTER_CODECS:
            messagebox.showerror(APP_NAME, fa(f"فرمت «{fmt}» پشتیبانی نمی‌شود."))
            return
        bitrate = self.combo_br.get()
        rate = int(self.combo_sr.get())
        src_path = Path(src)
        out_dir = Path(self.entry_conv_out.get().strip() or src_path.parent)
        out = out_dir / f"{src_path.stem}_Converted.{fmt}"

        def work(report, cancel):
            report(0.1, f"تبدیل به {fmt.upper()}...")
            processor = VoiceProcessor(self._selected_profile_key())
            result = processor.convert_media(input_path=src, output_path=str(out),
                                             target_format=fmt, sample_rate=rate,
                                             bitrate=bitrate, cancel=cancel)
            report(1.0, "تبدیل کامل شد.")
            return result

        self.run_job(work, self.conv_log, self.conv_progress, f"تبدیل {src_path.name} به {fmt.upper()}")

    # ------------------------------------------------------------------
    # page 5: watch folder
    # ------------------------------------------------------------------
    def _page_watch(self, page) -> None:
        info = self._card(page)
        ctk.CTkLabel(info, anchor="e", justify="right", wraplength=560,
                     text=fa("هر فایل صوتی یا ویدیویی را در پوشه‌ی Input بگذارید تا خودکار مستر شود.\n"
                             "فایل‌های موفق به Archive و فایل‌های ناموفق به Failed منتقل می‌شوند."),
                     font=ctk.CTkFont(FONT_FAMILY, F.label), text_color=T.green
                     ).pack(anchor="e", fill="x", padx=14, pady=9)

        buttons = self._card(page)
        buttons.grid_columnconfigure((0, 1, 2, 3), weight=1)
        base = AUTO_PROCESS_DIR
        self.btn_watch = ctk.CTkButton(
            buttons, text=fa("فعال‌سازی پایش خودکار"), height=44,
            font=ctk.CTkFont(FONT_FAMILY, F.nav, weight="bold"),
            fg_color=T.accent, hover_color=T.accent_hover, text_color=T.accent_ink,
            command=self._toggle_watch)
        self.btn_watch.grid(row=0, column=3, padx=10, pady=9, sticky="ew")
        for col, (label, folder) in enumerate(
                (("پوشه Input", base / "Input"), ("پوشه Output", base / "Output"),
                 ("پوشه Failed", base / "Failed"))):
            ctk.CTkButton(buttons, text=fa(label), height=44,
                          font=ctk.CTkFont(FONT_FAMILY, F.label), fg_color=T.btn,
                          hover_color=T.btn_hover,
                          command=lambda f=folder: open_folder(f)
                          ).grid(row=0, column=2 - col, padx=10, pady=9, sticky="ew")

        ctk.CTkLabel(page, text=f"audit log: {AUDIT_LOG_PATH}", anchor="e", wraplength=580,
                     justify="right", font=ctk.CTkFont(FONT_CODE, F.micro), text_color=T.text_low
                     ).pack(fill="x", padx=6, pady=(6, 0))
        self.watch_log = self._log_box(page, 250)

    def _toggle_watch(self) -> None:
        if self.watch_daemon is not None and self.watch_daemon.running:
            self._log(self.watch_log, "در حال توقف؛ فایل در حال پردازش تا پایان ادامه می‌یابد...")
            self.btn_watch.configure(state="disabled")

            def stopper() -> None:
                self.watch_daemon.stop()
                self._ui(self.btn_watch.configure, state="normal",
                         text=fa("فعال‌سازی پایش خودکار"), fg_color=T.accent,
                         hover_color=T.accent_hover, text_color=T.accent_ink,
                         border_width=0)
                self._ui(self.header.set_active, self._busy)
            threading.Thread(target=stopper, daemon=True).start()
            return

        spec = PLATFORM_PRESETS.get(self.combo_platform.get(), {})
        try:
            self.watch_daemon = WatchFolderDaemon(
                preset=self._selected_profile_key(),
                target_lufs=spec.get("target_lufs", -16.0),
                target_tp=spec.get("target_tp", -1.5),
                target_lra=spec.get("target_lra", 7.0),
                mono_lufs=spec.get("mono_lufs"))
        except TopVoiceError as exc:
            messagebox.showerror(APP_NAME, str(exc))
            return
        self.watch_daemon.start(log_callback=lambda m: self._ui(self._log, self.watch_log, m))
        self.header.set_active(True)
        self.btn_watch.configure(text=fa("توقف پایش خودکار"), fg_color=T.red_surface,
                                 hover_color=T.red_surface_hover, text_color=T.red,
                                 border_width=1, border_color=T.red)

    # ------------------------------------------------------------------
    # page 6: calibration wizard
    # ------------------------------------------------------------------
    def _page_wizard(self, page) -> None:
        note = self._card(page)
        ctk.CTkLabel(note, anchor="e", justify="right", wraplength=560,
                     text=fa("یک نمونه‌ی صدای خام بدهید تا مشخصات فرکانسی استخراج شود.\n"
                             "می‌توانید از همان تحلیل، یک پریست جدید بسازید."),
                     font=ctk.CTkFont(FONT_FAMILY, F.label), text_color=T.accent
                     ).pack(anchor="e", fill="x", padx=14, pady=9)

        self.entry_wiz_in = self._file_row(
            page, "فایل صدای خام:", "نمونه‌ی صدا برای کالیبراسیون",
            [("Media", "*.wav *.mp3 *.m4a *.flac *.mp4 *.mov *.mkv"), ("All files", "*.*")])

        card = self._card(page)
        card.grid_columnconfigure(1, weight=1)
        self.entry_wiz_name = ctk.CTkEntry(card, height=40, fg_color=T.input_bg,
                                           border_color=T.border, text_color=T.text_hi,
                                           font=ctk.CTkFont(FONT_FAMILY, F.body), justify="right",
                                           placeholder_text=fa("مثلاً: speaker_ali"))
        self.entry_wiz_name.grid(row=0, column=1, padx=10, pady=9, sticky="ew")
        ctk.CTkLabel(card, text=fa("نام پریست جدید:"), anchor="e",
                     font=ctk.CTkFont(FONT_FAMILY, F.label, weight="bold"), text_color=T.text_hi
                     ).grid(row=0, column=2, padx=16, pady=9, sticky="e")

        self._action_button(page, "تحلیل صدا و استخراج فرمانت‌ها", lambda: self._run_wizard(False))
        self._action_button(page, "تحلیل و ساخت پریست جدید", lambda: self._run_wizard(True))

        divider = self._card(page)
        ctk.CTkLabel(
            divider, anchor="e", justify="right", wraplength=560,
            text=fa("تطبیق با مرجع:\n"
                    "یک فایل مرجع بدهید تا تعادل تُنال آن اندازه‌گیری شود و منحنی‌ای ساخته "
                    "شود که صدای شما را به همان فضا نزدیک کند.\n"
                    "این کار رنگ صدا را نزدیک می‌کند، نه هویت آن را: اینکه صدا مال چه کسی "
                    "است از شکل حنجره و واج‌ها و آهنگ کلام می‌آید، نه از منحنی فیلتر."),
            font=ctk.CTkFont(FONT_FAMILY, F.body), text_color=T.green,
        ).pack(anchor="e", fill="x", padx=16, pady=10)

        self.entry_ref = self._file_row(
            page, "فایل مرجع:", "صدایی که می‌خواهید تعادل تُنالش را بگیرید",
            [("Media", "*.wav *.mp3 *.m4a *.flac *.mp4 *.mov *.mkv"), ("All files", "*.*")],
            button_text="انتخاب مرجع")

        card = self._card(page)
        card.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(card, text=fa("شدت تطبیق:"), anchor="e", width=112,
                     font=ctk.CTkFont(FONT_FAMILY, F.label, weight="bold"),
                     text_color=T.text_hi).grid(row=0, column=3, padx=(10, 12), pady=9, sticky="e")
        self.slider_match = ctk.CTkSlider(
            card, from_=10, to=100, number_of_steps=18,
            progress_color=T.purple, button_color=T.purple,
            command=lambda v: self.lbl_match.configure(text=f"{v:.0f}%"))
        self.slider_match.set(80)
        self.slider_match.grid(row=0, column=1, columnspan=2, padx=8, pady=9, sticky="ew")
        self.lbl_match = ctk.CTkLabel(card, text="80%", width=58,
                                      font=ctk.CTkFont(FONT_CODE, F.code), text_color=T.accent)
        self.lbl_match.grid(row=0, column=0, padx=(14, 6), pady=9)

        self._action_button(page, "اندازه‌گیری مرجع و ساخت پریست تطبیق",
                            self._run_reference_match)

        self.wiz_progress = self._progress(page)
        self.wiz_log = self._log_box(page, 220)

    def _run_wizard(self, make_preset: bool) -> None:
        src = self.entry_wiz_in.get().strip()
        if not src or not Path(src).exists():
            messagebox.showwarning(APP_NAME, fa("لطفاً ابتدا یک فایل صوتی انتخاب کنید."))
            return
        name = self.entry_wiz_name.get().strip()
        if make_preset and not name:
            messagebox.showwarning(APP_NAME, fa("برای ساخت پریست، یک نام وارد کنید."))
            return

        def work(report, cancel):
            report(0.15, "تحلیل آکوستیک روی نمونه‌ی نماینده...")
            report_data = VoiceAnalyzer.analyze_audio(src)
            report(0.75, "نتایج تحلیل:")
            self._ui(self._log, self.wiz_log,
                     json.dumps(report_data, indent=2, ensure_ascii=False))
            if not make_preset:
                report(1.0, f"فرکانس پایه: {report_data['pitch']['f0_median_hz']} Hz")
                return None
            preset = VoiceAnalyzer.build_preset_from_analysis(report_data, name)
            dest = writable_preset_dir() / f"{name}.json"
            dest.write_text(json.dumps(preset, indent=2, ensure_ascii=False), encoding="utf-8")
            report(1.0, f"پریست ساخته شد: {dest.name}")
            self._ui(self._reload_profiles)
            return dest

        self.run_job(work, self.wiz_log, self.wiz_progress, f"تحلیل {Path(src).name}")


    def _run_reference_match(self) -> None:
        source = self.entry_wiz_in.get().strip()
        reference = self.entry_ref.get().strip()
        if not source or not Path(source).exists():
            messagebox.showwarning(APP_NAME, fa("فایل صدای خودتان را انتخاب کنید."))
            return
        if not reference or not Path(reference).exists():
            messagebox.showwarning(APP_NAME, fa("فایل مرجع را انتخاب کنید."))
            return
        name = self.entry_wiz_name.get().strip() or "matched_reference"
        strength = float(self.slider_match.get()) / 100.0

        def work(report, cancel):
            report(0.15, "اندازه‌گیری تعادل تُنال هر دو فایل...")
            before = ReferenceMatcher.distance(source, reference)
            report(0.45, f"فاصله‌ی تُنال فعلی: {before:.2f} dB")
            preset = ReferenceMatcher.build_preset(
                source=source, reference=reference, name=name, strength=strength)
            dest = writable_preset_dir() / f"{name}.json"
            dest.write_text(json.dumps(preset, indent=2, ensure_ascii=False), encoding="utf-8")
            report(0.85, f"{len(preset['match_layer'])} باند نوشته شد:")
            for band in preset["match_layer"]:
                self._ui(self._log, self.wiz_log,
                         f"      {band['freq']:>7.1f} Hz   {band['gain']:+6.2f} dB")
            report(1.0, f"پریست «{name}» ساخته شد — از منوی پروفایل امضا انتخابش کنید.")
            self._ui(self._reload_profiles)
            return dest

        self.run_job(work, self.wiz_log, self.wiz_progress,
                     f"تطبیق با مرجع {Path(reference).name}")

    def _reload_profiles(self) -> None:
        self.profile_keys = available_presets() or ["my_voice_signature"]
        self.combo_profile.configure(values=[fa(PROFILE_LABELS.get(k, k)) for k in self.profile_keys])

    # ------------------------------------------------------------------
    def _on_close(self) -> None:
        if self._busy and not messagebox.askokcancel(
                APP_NAME, fa("یک پردازش در حال اجراست. با بستن برنامه لغو می‌شود. ادامه می‌دهید؟")):
            return
        self._cancel.set()
        if self.watch_daemon is not None and self.watch_daemon.running:
            self.watch_daemon.running = False
        self.destroy()


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s | %(message)s", stream=sys.stderr)
    ctk.set_appearance_mode("Dark")
    ctk.set_default_color_theme("blue")
    plan_scaling()
    app = TopVoiceStudio()
    app._refresh_status_card()
    app.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
