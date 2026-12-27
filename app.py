"""Modern adaptive brightness webcam app with iOS 27-style UI."""
from __future__ import annotations

import ctypes
import io
import logging
import math
import os
import queue
import struct
import sys
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path
import webbrowser

try:
    from PIL import Image, ImageTk
except ImportError as exc:
    raise SystemExit("Pillow is required: pip install pillow") from exc

try:
    import pystray
except ImportError:
    pystray = None

import customtkinter as ctk
import adaptive_brightness as engine
import app_config
import app_updates
from release_version import APP_VERSION

APP_NAME = "Adaptive Brightness Webcam"
AUTOSTART_FLAG = "--autostart"
STARTUP_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
FIXED_INTERVAL_MODE = "Fixed Interval"
SMART_ADAPTIVE_MODE = "Smart Adaptive"
DEFAULT_SAMPLING_MODE = SMART_ADAPTIVE_MODE

# ------------------------------------------------------------
# iOS 27-style design tokens
# ------------------------------------------------------------
ACCENT = ("#0A6CFF", "#5B8CFF")
ACCENT_HOVER = ("#0859DB", "#4978EA")
ACCENT_TEXT = ("#0859DB", "#9DB9FF")

SUCCESS = ("#188A55", "#3DDC84")
WARNING = ("#B36B00", "#FFC76B")

DANGER = ("#E24C4B", "#FF6961")
DANGER_HOVER = ("#C43D3C", "#E85C58")

APP_BG = ("#F4F6FA", "#0B0F14")
PAGE_BG = APP_BG
CARD_BG = ("#FFFFFF", "#151B23")

CARD_BORDER = ("#E2E7EF", "#293340")
FIELD_BG = ("#F2F4F8", "#1D2631")
FIELD_BORDER = ("#D9E0EA", "#344252")

TEXT_PRIMARY = ("#0F1828", "#F4F7FF")
TEXT_SECONDARY = ("#5C6678", "#A4AEBC")

SEG_BG = FIELD_BG
SEG_HOVER = ("#E8EEF8", "#273342")

TRACK_OFF = ("#A9B4C5", "#354252")

DISABLED_BG = ("#E8EBF0", "#222A34")
DISABLED_TEXT = ("#8B96A6", "#7C8796")
DISABLED_BORDER = ("#D4DBE5", "#35404D")

OUTLINE_HOVER = ("#E8EEF8", "#273342")
SUBTLE_BG = FIELD_BG

try:
    LANCZOS = Image.Resampling.LANCZOS
except AttributeError:
    LANCZOS = Image.LANCZOS

_ICON_MASTER = None
APP_ICON_SIZES = (256, 128, 96, 64, 48, 40, 32, 24, 20, 16)


def resolve_sampling_mode(saved_mode: str | None = None) -> str:
    """Keep a saved mode, or choose Smart Adaptive for fresh configurations."""
    if saved_mode in (FIXED_INTERVAL_MODE, SMART_ADAPTIVE_MODE):
        return saved_mode
    return DEFAULT_SAMPLING_MODE


def sampling_mode_visibility(mode: str) -> tuple[bool, bool]:
    """Return whether fixed and Smart Adaptive settings should be visible."""
    return mode != SMART_ADAPTIVE_MODE, mode == SMART_ADAPTIVE_MODE


def sampling_mode_description(mode: str) -> str:
    """Return concise help for the currently selected sampling mode."""
    if mode == SMART_ADAPTIVE_MODE:
        return (
            "Schedules measurements automatically: frequent checks while "
            "light is changing, sparse checks when it is stable. There "
            "are no interval limits to configure."
        )
    return "Checks on the configured schedule. Battery mode may increase the wait between checks."


def _responsive_wraplength(available_width: int, maximum: int) -> int:
    return max(80, min(maximum, int(available_width) - 12))


def get_windows_theme() -> str:
    try:
        import winreg
        key_path = r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as key:
            value, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
            return "light" if int(value) == 1 else "dark"
    except Exception:
        return "light"


def enable_windows_enhancements() -> None:
    """Improve Windows taskbar behavior and DPI rendering."""
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass

    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_NAME)
    except Exception:
        pass


def _surface_color_for(widget):
    """Find the nearest opaque CustomTkinter surface behind a widget."""
    while widget is not None:
        try:
            color = widget.cget("fg_color")
        except Exception:
            color = None
        if color is not None and color != "transparent":
            return color
        widget = getattr(widget, "master", None)
    return APP_BG


class SurfaceLabel(ctk.CTkLabel):
    """CTkLabel with an explicit background matching its nearest surface."""

    def __init__(self, master=None, **kwargs):
        kwargs.setdefault("bg_color", _surface_color_for(master))
        super().__init__(master, **kwargs)


# ------------------------------------------------------------
# High-quality app icon
# ------------------------------------------------------------
def _build_icon_master() -> Image.Image:
    icon_path = Path(__file__).resolve().parent / "assets" / "app_icon.png"
    try:
        with Image.open(icon_path) as source:
            icon = source.convert("RGBA")
    except OSError as exc:
        raise RuntimeError(f"Could not load application icon: {icon_path}") from exc

    visible_alpha = icon.getchannel("A").point(
        lambda alpha: 255 if alpha >= 16 else 0
    )
    bounds = visible_alpha.getbbox()
    if bounds is None:
        raise RuntimeError(f"Application icon is fully transparent: {icon_path}")
    icon = icon.crop(bounds)

    side = max(icon.size)
    padding = max(1, round(side * 0.03))
    canvas_size = side + padding * 2
    canvas = Image.new("RGBA", (canvas_size, canvas_size), (0, 0, 0, 0))
    canvas.alpha_composite(
        icon,
        ((canvas_size - icon.width) // 2, (canvas_size - icon.height) // 2),
    )
    return canvas


def _get_icon_master() -> Image.Image:
    global _ICON_MASTER
    if _ICON_MASTER is None:
        _ICON_MASTER = _build_icon_master()
    return _ICON_MASTER


def create_app_icon(size: int = 256) -> Image.Image:
    size = max(16, int(size))
    return _get_icon_master().resize((size, size), LANCZOS)


def save_app_icon_ico(path: str | Path) -> Path:
    """Write high-quality PNG-backed frames for common Windows icon sizes."""
    target = Path(path)
    frames = []
    for size in APP_ICON_SIZES:
        buffer = io.BytesIO()
        create_app_icon(size).save(buffer, format="PNG")
        frames.append((size, buffer.getvalue()))

    offset = 6 + 16 * len(frames)
    with target.open("wb") as icon_file:
        icon_file.write(struct.pack("<HHH", 0, 1, len(frames)))
        for size, data in frames:
            dimension = 0 if size == 256 else size
            icon_file.write(
                struct.pack(
                    "<BBBBHHII",
                    dimension,
                    dimension,
                    0,
                    0,
                    1,
                    32,
                    len(data),
                    offset,
                )
            )
            offset += len(data)
        for _size, data in frames:
            icon_file.write(data)
    return target


def save_app_icon() -> Path | None:
    try:
        path = Path(tempfile.gettempdir()) / f"adaptive_brightness_webcam_{os.getpid()}.ico"
        return save_app_icon_ico(path)
    except Exception:
        return None


class AutoHideScrollableFrame(ctk.CTkScrollableFrame):
    """CTkScrollableFrame that hides the scrollbar when content fits."""

    def __init__(self, master=None, **kwargs):
        super().__init__(master, **kwargs)

        self._ah_ready = False
        self._ah_canvas = getattr(self, "_parent_canvas", None)
        self._ah_scrollbar = getattr(self, "_scrollbar", None)
        self._ah_frame = getattr(self, "_frame", None)

        if self._ah_canvas is not None and self._ah_scrollbar is not None:
            self._ah_manager = self._ah_scrollbar.winfo_manager() or "grid"
            self._ah_ready = True
            self._hide_scrollbar()
            self._ah_canvas.configure(takefocus=1)

            self._ah_canvas.bind("<Configure>", self._ah_on_configure, add="+")
            self.bind("<Configure>", self._ah_on_configure, add="+")

            if self._ah_frame is not None:
                self._ah_frame.bind("<Configure>", self._ah_on_configure, add="+")

            self.after(80, self._ah_refresh)
            self.after(500, self._ah_refresh)

    def _ah_on_configure(self, event=None):
        self._ah_refresh()

    def _hide_scrollbar(self):
        try:
            if self._ah_manager == "grid":
                self._ah_scrollbar.grid_remove()
            elif self._ah_manager == "pack":
                self._ah_scrollbar.pack_forget()
            else:
                self._ah_scrollbar.place_forget()
        except Exception:
            pass

    def _show_scrollbar(self):
        try:
            if self._ah_manager == "grid":
                self._ah_scrollbar.grid()
            elif self._ah_manager == "pack":
                self._ah_scrollbar.pack(side="right", fill="y")
            else:
                self._ah_scrollbar.place(relx=1.0, rely=0.0, relheight=1.0, anchor="ne")
        except Exception:
            pass

    def _ah_refresh(self):
        if not self._ah_ready:
            return

        try:
            bbox = self._ah_canvas.bbox("all")
            if not bbox:
                self._hide_scrollbar()
                return

            content_height = bbox[3] - bbox[1]
            canvas_height = self._ah_canvas.winfo_height()

            if content_height > canvas_height + 8:
                self._show_scrollbar()
            else:
                self._hide_scrollbar()
        except Exception:
            pass


class BrightnessApp(ctk.CTk):
    def __init__(self, window_request_event=None) -> None:
        super().__init__()

        self.window_request_event = window_request_event
        # Restore persisted preferences before any variable is built,
        # so a restart (including a Windows reboot / autostart launch)
        # comes back exactly as the user left it. Loading never writes,
        # so defaults cannot overwrite valid saved preferences here.
        self._saved_settings = app_config.load_settings()
        self._persist_job = None

        self.current_theme = get_windows_theme()
        ctk.set_appearance_mode(self.current_theme)

        self.title(APP_NAME)
        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self.geometry("980x700")
        self.minsize(860, 600)
        self.configure(fg_color=APP_BG)

        # Icons
        self.app_icon = create_app_icon(512)
        self._icon_path = save_app_icon()
        self._icon_fallback_images = []
        self._apply_window_icon()

        # App state
        self.worker_thread = None
        self.stop_event = threading.Event()
        self.camera_lock = threading.Lock()
        self.brightness_lock = threading.Lock()
        self.events: queue.Queue = queue.Queue()

        self.worker_generation = 0
        self.testing = False
        self.is_running = False
        self.update_check_running = False
        self.update_download_running = False
        self.pending_release = None
        self.update_status_var = ctk.StringVar(value="Checking for updates…")

        self.tray_icon = None
        self.tray_thread = None
        self.tray_toggle_item = None
        self.toast_job = None

        self.camera_chips = []

        # Settings variables (restored from the settings file above)
        self.camera_var = ctk.StringVar(value=str(self._saved_settings.camera_index))
        self.mode_var = ctk.StringVar(
            value=resolve_sampling_mode(self._saved_settings.sampling_mode)
        )
        self.mode_hint_var = ctk.StringVar(value="")
        self.interval_var = ctk.StringVar(
            value=str(self._saved_settings.fixed_interval)
        )
        self.startup_var = ctk.BooleanVar(value=self.startup_enabled())
        self.close_to_tray_var = ctk.BooleanVar(
            value=self._saved_settings.close_to_tray
        )
        for variable in (
            self.camera_var,
            self.mode_var,
            self.interval_var,
            self.close_to_tray_var,
        ):
            self._trace(variable, self._schedule_persist)

        # Stats variables
        self.last_value_var = ctk.StringVar(value="-")
        self.last_target_var = ctk.StringVar(value="-")
        self.last_update_var = ctk.StringVar(value="-")
        self.current_interval_var = ctk.StringVar(value="-")
        self.stability_var = ctk.StringVar(value="-")
        self.trend_var = ctk.StringVar(value="-")

        self.build_ui()
        self.center_window()

        self.after(150, self.process_events)
        if self.window_request_event is not None:
            self.after(250, self.poll_window_request)
        self.after(500, self.apply_theme)
        self.after(8000, self.theme_tick)
        self.after(1200, self.check_for_updates)

        # Some Windows taskbars only pick the icon reliably after mapping.
        self.after(250, self._apply_window_icon)
        self.after(1200, self._apply_window_icon)

        self.start_tray()
        self.ensure_startup_command()

    def center_window(self) -> None:
        self.update_idletasks()
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        w = min(1120, max(860, int(sw * 0.76), sw - 24))
        h = min(820, max(600, int(sh * 0.82), sh - 90))
        self.geometry(f"{w}x{h}+{max(0, (sw - w) // 2)}+{max(0, (sh - h) // 2 - 16)}")

    def _apply_window_icon(self) -> None:
        if getattr(self, "_icon_path", None):
            try:
                self.update_idletasks()
                self.iconbitmap(str(self._icon_path))
            except Exception:
                pass

            try:
                self.iconbitmap(bitmap=str(self._icon_path), default=True)
            except Exception:
                pass

        if not self._icon_fallback_images:
            for size in APP_ICON_SIZES:
                try:
                    self._icon_fallback_images.append(
                        ImageTk.PhotoImage(create_app_icon(size))
                    )
                except Exception:
                    pass

        if self._icon_fallback_images:
            try:
                self.iconphoto(True, *self._icon_fallback_images)
            except Exception:
                pass

    # ------------------------------------------------------------
    # Safe widget helpers
    # ------------------------------------------------------------
    def _trace(self, variable, callback):
        try:
            variable.trace_add("write", callback)
        except AttributeError:
            try:
                variable.trace("w", callback)
            except Exception:
                pass

    def make_frame(self, parent, bg_color=APP_BG, **kwargs):
        """Create a CTkFrame with explicit bg_color for clean rounded corners."""
        try:
            return ctk.CTkFrame(parent, bg_color=bg_color, **kwargs)
        except TypeError:
            return ctk.CTkFrame(parent, **kwargs)

    def _make_ctk_button(self, parent, **kwargs):
        kwargs.setdefault("bg_color", _surface_color_for(parent))
        try:
            button = ctk.CTkButton(parent, **kwargs)
        except TypeError:
            for key in ("text_color_disabled", "border_color", "corner_radius"):
                kwargs.pop(key, None)
            button = ctk.CTkButton(parent, **kwargs)
        self._make_keyboard_activatable(button)
        return button

    def _make_keyboard_activatable(self, widget, activate=None):
        activate = activate or getattr(widget, "invoke", None)
        if not callable(activate):
            return widget

        targets = (
            widget,
            getattr(widget, "_canvas", None),
            getattr(widget, "_text_label", None),
            getattr(widget, "_image_label", None),
        )
        focus_targets = (
            (getattr(widget, "_canvas"),)
            if getattr(widget, "_canvas", None) is not None
            else (widget,)
        )

        def activate_from_key(_event):
            activate()
            return "break"

        for target in focus_targets:
            try:
                target.configure(takefocus=1)
            except Exception:
                pass

        for target in targets:
            if target is not None:
                try:
                    target.bind("<Return>", activate_from_key, add="+")
                    target.bind("<space>", activate_from_key, add="+")
                except Exception:
                    continue

        return widget

    def _safe_configure(self, widget, **kwargs):
        try:
            widget.configure(**kwargs)
        except Exception:
            for key in ("text_color_disabled", "border_color", "corner_radius"):
                kwargs.pop(key, None)
            try:
                widget.configure(**kwargs)
            except Exception:
                pass

    def ui_button(self, parent, text, command=None, kind="primary", width=170, height=48, **kwargs):
        styles = {
            "primary": {
                "fg_color": ACCENT,
                "hover_color": ACCENT_HOVER,
                "text_color": "#FFFFFF",
                "border_width": 0,
                "text_color_disabled": "#FFFFFF",
            },
            "danger_filled": {
                "fg_color": DANGER,
                "hover_color": DANGER_HOVER,
                "text_color": "#FFFFFF",
                "border_width": 0,
                "text_color_disabled": "#FFFFFF",
            },
            "outline": {
                "fg_color": "transparent",
                "hover_color": OUTLINE_HOVER,
                "text_color": ACCENT_TEXT,
                "border_width": 1,
                "border_color": ACCENT,
                "text_color_disabled": ACCENT_TEXT,
            },
        }

        style = styles.get(kind, styles["primary"]).copy()
        style.update(kwargs)

        base = dict(
            text=text,
            command=command,
            width=width,
            height=height,
            corner_radius=20,
            font=("Segoe UI", 11, "bold"),
        )
        base.update(style)

        return self._make_ctk_button(parent, **base)

    def make_switch(self, parent, variable, command=None):
        base = dict(
            text="",
            variable=variable,
            command=command,
            bg_color=_surface_color_for(parent),
            width=54,
            height=30,
            corner_radius=17,
            progress_color=SUCCESS,
            fg_color=TRACK_OFF,
            button_color=("#FFFFFF", "#F5F8FF"),
            button_hover_color=("#E8EEFF", "#DCE6FF"),
        )

        try:
            switch = ctk.CTkSwitch(
                parent,
                border_width=1,
                border_color=("#98A9CB", "#46587F"),
                **base,
            )
        except TypeError:
            try:
                switch = ctk.CTkSwitch(parent, **base)
            except TypeError:
                base.pop("corner_radius", None)
                switch = ctk.CTkSwitch(parent, **base)

        toggle = getattr(switch, "toggle", None)
        if callable(toggle):
            self._make_keyboard_activatable(switch, toggle)
        return switch

    def ios_section_title(self, parent, text):
        SurfaceLabel(
            parent,
            text=text.upper(),
            font=("Segoe UI", 11, "bold"),
            text_color=TEXT_SECONDARY,
        ).pack(anchor="w", pady=(0, 8))

    def ios_hint(self, parent, text):
        label = SurfaceLabel(
            parent,
            text=text,
            font=("Segoe UI", 11),
            text_color=TEXT_SECONDARY,
            wraplength=520,
            justify="left",
        )
        self._fit_label_wrap(label, 520)
        label.pack(fill="x", pady=(6, 0))
        return label

    def _fit_label_wrap(self, label, maximum):
        label.configure(anchor="w", justify="left")

        def fit_height():
            requested_height = label._label.winfo_reqheight()
            height = max(28, label._reverse_widget_scaling(requested_height))
            if height != label.cget("height"):
                label.configure(height=height)

        def resize(_event=None):
            width = label.winfo_width()
            if width > 1:
                logical_width = label._reverse_widget_scaling(width)
                wraplength = _responsive_wraplength(logical_width, maximum)
                if wraplength != label.cget("wraplength"):
                    label.configure(wraplength=wraplength)
                label.after_idle(fit_height)

        label.bind("<Configure>", resize, add="+")
        label.after_idle(resize)
        return label

    def ios_divider(self, parent):
        self.make_frame(
            parent,
            bg_color=CARD_BG,
            height=1,
            fg_color=CARD_BORDER,
        ).pack(fill="x", pady=18)

    def ios_row(self, parent, label=None):
        row = self.make_frame(parent, bg_color=CARD_BG, fg_color="transparent")
        row.pack(fill="x", pady=(0, 8))

        if label:
            SurfaceLabel(
                row,
                text=label,
                font=("Segoe UI", 11, "bold"),
                text_color=TEXT_PRIMARY,
            ).pack(side="left")

        return row

    def ios_switch_row(self, parent, title, subtitle, variable, command=None):
        row = self.make_frame(parent, bg_color=CARD_BG, fg_color="transparent")
        row.pack(fill="x", pady=(0, 12))

        left = self.make_frame(row, bg_color=CARD_BG, fg_color="transparent")
        left.pack(side="left", fill="x", expand=True)

        SurfaceLabel(
            left,
            text=title,
            font=("Segoe UI", 11, "bold"),
            text_color=TEXT_PRIMARY,
        ).pack(anchor="w")

        if subtitle:
            SurfaceLabel(
                left,
                text=subtitle,
                font=("Segoe UI", 11),
                text_color=TEXT_SECONDARY,
            ).pack(anchor="w", pady=(2, 0))

        self.make_switch(row, variable, command).pack(side="right", pady=(2, 0))
        return row

    def ios_segmented(self, parent, values, variable, command=None, width=None, height=40):
        frame = self.make_frame(
            parent,
            bg_color=CARD_BG,
            corner_radius=14,
            fg_color=SEG_BG,
            border_width=1,
            border_color=CARD_BORDER,
        )

        if width is not None:
            frame.configure(width=width, height=height + 6)
            frame.pack_propagate(False)

        frame.grid_rowconfigure(0, weight=1)
        buttons = []

        def select(value):
            if variable.get() != value:
                variable.set(value)
            if callable(command):
                command(value)
            refresh()

        def refresh(*_args):
            current = variable.get()
            for btn, value in buttons:
                if value == current:
                    btn.configure(
                        fg_color=ACCENT,
                        hover_color=ACCENT_HOVER,
                        text_color="#FFFFFF",
                    )
                else:
                    btn.configure(
                        fg_color="transparent",
                        hover_color=SEG_HOVER,
                        text_color=TEXT_SECONDARY,
                    )

        for i, value in enumerate(values):
            frame.grid_columnconfigure(i, weight=1)
            btn = self._make_ctk_button(
                frame,
                text=value,
                height=height - 6,
                corner_radius=11,
                fg_color="transparent",
                hover_color=SEG_HOVER,
                text_color=TEXT_SECONDARY,
                font=("Segoe UI", 11, "bold"),
                command=lambda v=value: select(v),
            )
            btn.grid(row=0, column=i, sticky="nsew", padx=3, pady=3)
            buttons.append((btn, value))

        self._trace(variable, refresh)
        refresh()
        return frame

    # ------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------
    def build_ui(self) -> None:
        self.configure(fg_color=APP_BG)
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(2, weight=1)

        # Header
        header = self.make_frame(self, bg_color=APP_BG, fg_color="transparent")
        header.grid(row=0, column=0, sticky="ew", padx=30, pady=(28, 14))
        header.grid_columnconfigure(1, weight=1)

        header_icon = ctk.CTkImage(
            light_image=self.app_icon,
            dark_image=self.app_icon,
            size=(64, 64),
        )
        self._header_icon = header_icon

        SurfaceLabel(
            header,
            image=header_icon,
            text="",
        ).grid(row=0, column=0, rowspan=2, padx=(0, 18))

        SurfaceLabel(
            header,
            text="Adaptive Brightness",
            font=("Segoe UI", 28, "bold"),
            text_color=TEXT_PRIMARY,
        ).grid(row=0, column=1, sticky="w")

        SurfaceLabel(
            header,
            text="Automatically adjusts your screen to the light around you",
            font=("Segoe UI", 11),
            text_color=TEXT_SECONDARY,
        ).grid(row=1, column=1, sticky="w", pady=(4, 0))

        # Status card
        self.status_card = self.make_frame(
            self,
            bg_color=APP_BG,
            corner_radius=24,
            border_width=1,
            fg_color=CARD_BG,
            border_color=CARD_BORDER,
        )
        self.status_card.grid(row=1, column=0, sticky="ew", padx=30, pady=(8, 14))
        self.build_status(self.status_card)

        # Scrollable content
        try:
            scroll = AutoHideScrollableFrame(
                self,
                fg_color=APP_BG,
                corner_radius=0,
                bg_color=APP_BG,
                scrollbar_width=16,
                scrollbar_fg_color=FIELD_BG,
                scrollbar_button_color=CARD_BORDER,
                scrollbar_button_hover_color=ACCENT,
            )
        except TypeError:
            try:
                scroll = AutoHideScrollableFrame(
                    self,
                    fg_color=APP_BG,
                    corner_radius=0,
                    bg_color=APP_BG,
                )
            except TypeError:
                scroll = AutoHideScrollableFrame(self, fg_color=APP_BG)

        scroll.grid(row=2, column=0, sticky="nsew", padx=0, pady=0)
        self._scroll_frame = scroll
        self._scroll_canvas = getattr(scroll, "_parent_canvas", None)
        if self._scroll_canvas is not None:
            self._scroll_canvas.configure(takefocus=1)
        self.bind("<Next>", lambda event: self._scroll_page(event, 1), add="+")
        self.bind("<Prior>", lambda event: self._scroll_page(event, -1), add="+")
        self.bind(
            "<Control-Shift-space>",
            lambda event: self._dispatch_shortcut(event, self.toggle_running),
            add="+",
        )
        self.bind(
            "<Control-Shift-t>",
            lambda event: self._dispatch_shortcut(event, self.test_once),
            add="+",
        )
        for camera_index in range(6):
            self.bind(
                f"<Control-Alt-Key-{camera_index + 1}>",
                lambda event, value=camera_index: self._dispatch_shortcut(
                    event, lambda: self.camera_var.set(str(value))
                ),
                add="+",
            )

        content = self.make_frame(scroll, bg_color=APP_BG, fg_color="transparent")
        content.pack(fill="both", expand=True)

        inner = self.make_frame(content, bg_color=APP_BG, fg_color="transparent")
        inner.pack(fill="both", expand=True, padx=30, pady=(8, 16))

        inner.grid_columnconfigure(0, weight=11)
        inner.grid_columnconfigure(1, weight=9)
        inner.grid_rowconfigure(0, weight=1)

        settings = self.make_frame(
            inner,
            bg_color=APP_BG,
            corner_radius=24,
            border_width=1,
            fg_color=CARD_BG,
            border_color=CARD_BORDER,
        )
        settings.grid(row=0, column=0, sticky="nsew", padx=(0, 12), pady=(0, 14))

        stats = self.make_frame(
            inner,
            bg_color=APP_BG,
            corner_radius=24,
            border_width=1,
            fg_color=CARD_BG,
            border_color=CARD_BORDER,
        )
        stats.grid(row=0, column=1, sticky="nsew", padx=(12, 0), pady=(0, 14))

        self.build_settings(settings)
        self.build_stats(stats)

        # Footer
        footer = self.make_frame(self, bg_color=APP_BG, fg_color="transparent")
        footer.grid(row=3, column=0, sticky="ew", padx=30, pady=(10, 26))
        footer.grid_columnconfigure(1, weight=1)

        SurfaceLabel(
            footer,
            text="Privacy first — no images are stored or uploaded",
            font=("Segoe UI", 11),
            text_color=TEXT_SECONDARY,
        ).grid(row=0, column=0, sticky="w")

        SurfaceLabel(
            footer,
            text="Keyboard: Tab/Enter · PgUp/PgDn · Ctrl+Shift+Space run · Ctrl+Shift+T test",
            font=("Segoe UI", 10),
            text_color=TEXT_SECONDARY,
        ).grid(row=0, column=2, sticky="e")

        self.toast = SurfaceLabel(
            footer,
            text="",
            font=("Segoe UI", 11, "bold"),
            text_color=ACCENT_TEXT,
        )
        self.toast.grid(row=0, column=1, sticky="w", padx=18)

        refresh = getattr(scroll, "_ah_refresh", None)
        if callable(refresh):
            self.after(180, refresh)

    def build_status(self, parent) -> None:
        inner = self.make_frame(parent, bg_color=CARD_BG, fg_color="transparent")
        inner.pack(fill="x", padx=28, pady=26)

        left = self.make_frame(inner, bg_color=CARD_BG, fg_color="transparent")
        left.pack(side="left", fill="x", expand=True)

        row = self.make_frame(left, bg_color=CARD_BG, fg_color="transparent")
        row.pack(anchor="w")

        self.status_dot = SurfaceLabel(
            row,
            text="●",
            font=("Segoe UI", 18),
            text_color=TEXT_SECONDARY,
        )
        self.status_dot.pack(side="left", padx=(0, 12))

        self.status_label = SurfaceLabel(
            row,
            text="Ready to start",
            font=("Segoe UI", 18, "bold"),
            text_color=TEXT_PRIMARY,
        )
        self.status_label.pack(side="left")

        self.status_sub = SurfaceLabel(
            left,
            text="Start automation to adjust brightness automatically.",
            font=("Segoe UI", 11),
            text_color=TEXT_SECONDARY,
        )
        self.status_sub.pack(anchor="w", pady=(6, 0))

        buttons = self.make_frame(inner, bg_color=CARD_BG, fg_color="transparent")
        buttons.pack(side="right")

        self.start_btn = self.ui_button(
            buttons,
            "Start automation",
            self.start,
            kind="primary",
            width=210,
            height=52,
        )
        self.start_btn.pack(side="left", padx=(0, 12))

        self.stop_btn = self.ui_button(
            buttons,
            "Stop",
            self.stop,
            kind="danger_filled",
            width=115,
            height=52,
            state="disabled",
        )
        self.stop_btn.pack(side="left")

        self.refresh_run_controls()

    def refresh_run_controls(self):
        """Make enabled/disabled state of Start and Stop visually obvious."""
        if not hasattr(self, "start_btn") or not hasattr(self, "stop_btn"):
            return

        if self.is_running:
            # Start becomes disabled gray.
            self._safe_configure(
                self.start_btn,
                state="disabled",
                fg_color=DISABLED_BG,
                hover_color=DISABLED_BG,
                text_color=DISABLED_TEXT,
                text_color_disabled=DISABLED_TEXT,
                border_width=1,
                border_color=DISABLED_BORDER,
            )

            # Stop becomes active red.
            self._safe_configure(
                self.stop_btn,
                state="normal",
                fg_color=DANGER,
                hover_color=DANGER_HOVER,
                text_color="#FFFFFF",
                text_color_disabled="#FFFFFF",
                border_width=0,
                border_color=DANGER,
            )
        else:
            # Start becomes active blue.
            self._safe_configure(
                self.start_btn,
                state="normal",
                fg_color=ACCENT,
                hover_color=ACCENT_HOVER,
                text_color="#FFFFFF",
                text_color_disabled="#FFFFFF",
                border_width=0,
                border_color=ACCENT,
            )

            # Stop becomes disabled gray.
            self._safe_configure(
                self.stop_btn,
                state="disabled",
                fg_color=DISABLED_BG,
                hover_color=DISABLED_BG,
                text_color=DISABLED_TEXT,
                text_color_disabled=DISABLED_TEXT,
                border_width=1,
                border_color=DISABLED_BORDER,
            )

    def _scroll_page(self, event, direction):
        widget_class = ""
        try:
            widget_class = event.widget.winfo_class().lower()
        except Exception:
            pass
        if any(name in widget_class for name in ("entry", "text", "spinbox")):
            return None
        if self._scroll_canvas is not None:
            self._scroll_canvas.yview_scroll(direction, "pages")
            return "break"
        return None

    def _dispatch_shortcut(self, event, callback):
        widget = getattr(event, "widget", None)
        editable = getattr(self, "interval_entry", None)
        if widget is editable or widget is getattr(editable, "_entry", None):
            return None
        callback()
        return "break"

    def card_header(self, parent, title, subtitle):
        SurfaceLabel(
            parent,
            text=title,
            font=("Segoe UI", 19, "bold"),
            text_color=TEXT_PRIMARY,
        ).pack(anchor="w")

        SurfaceLabel(
            parent,
            text=subtitle,
            font=("Segoe UI", 11),
            text_color=TEXT_SECONDARY,
        ).pack(anchor="w", pady=(5, 0))

    def build_settings(self, parent) -> None:
        body = self.make_frame(parent, bg_color=CARD_BG, fg_color="transparent")
        body.pack(fill="both", expand=True, padx=26, pady=26)

        self.card_header(
            body,
            "Settings",
            "Camera, interval, startup, tray behavior, and software updates.",
        )

        container = self.make_frame(body, bg_color=CARD_BG, fg_color="transparent")
        container.pack(fill="both", expand=True, pady=(20, 0))

        # Camera
        self.ios_section_title(container, "Camera")

        cam_row = self.ios_row(container, "Webcam source")

        self.camera_value_label = SurfaceLabel(
            cam_row,
            text=f"Camera {self.camera_var.get()}",
            font=("Segoe UI", 11, "bold"),
            text_color=ACCENT_TEXT,
        )
        self.camera_value_label.pack(side="right")

        self._trace(self.camera_var, self._update_camera_badge)

        self.build_camera_chips(container)

        self.ios_hint(
            container,
            "0 is usually the built-in webcam. The camera wakes only for each brief check and turns off in between.",
        )
        camera_actions = self.make_frame(
            container,
            bg_color=CARD_BG,
            fg_color="transparent",
        )
        camera_actions.pack(fill="x", pady=(10, 0))
        self.test_btn = self.ui_button(
            camera_actions,
            "Test camera",
            self.test_once,
            kind="outline",
            width=160,
            height=42,
        )
        self.test_btn.pack(side="right")
        self.ios_divider(container)

        # Sampling mode
        self.ios_section_title(container, "Sampling mode")
        self.ios_segmented(
            container,
            [FIXED_INTERVAL_MODE, SMART_ADAPTIVE_MODE],
            self.mode_var,
            command=self.on_sampling_mode_change,
        ).pack(fill="x")
        self.mode_hint = self.ios_hint(
            container,
            "",
        )
        self.mode_hint.configure(textvariable=self.mode_hint_var)
        self.sampling_settings_container = self.make_frame(
            container,
            bg_color=CARD_BG,
            fg_color="transparent",
        )
        self.sampling_settings_container.pack(fill="x", pady=(8, 0))

        # Fixed interval
        self.fixed_settings = self.make_frame(
            self.sampling_settings_container,
            bg_color=CARD_BG,
            fg_color="transparent",
        )
        self.fixed_settings.pack(fill="x")
        self.ios_section_title(self.fixed_settings, "Check interval")
        interval_row = self.ios_row(self.fixed_settings, "Seconds")

        self.interval_entry = ctk.CTkEntry(
            interval_row,
            textvariable=self.interval_var,
            width=92,
            height=42,
            corner_radius=14,
            fg_color=FIELD_BG,
            border_color=FIELD_BORDER,
            border_width=1,
            text_color=TEXT_PRIMARY,
            font=("Segoe UI", 12, "bold"),
            justify="center",
        )
        self.interval_entry.pack(side="right")

        self.ios_hint(
            self.fixed_settings,
            "Minimum 30 seconds. Battery mode automatically adds extra delay.",
        )
        self.adaptive_settings = self.make_frame(
            self.sampling_settings_container,
            bg_color=CARD_BG,
            fg_color="transparent",
        )
        self.adaptive_settings.pack(fill="x")
        self.ios_section_title(self.adaptive_settings, "Smart Adaptive")
        self.ios_hint(
            self.adaptive_settings,
            "Smart Adaptive decides when to measure on its own: frequent "
            "checks while your lighting is changing, sparse checks when "
            "the room is stable. The webcam opens only for each brief "
            "check and its light turns off in between. The current "
            "interval is shown under Live readings.",
        )
        self._refresh_sampling_mode()
        self.ios_divider(container)

        # Behavior
        self.ios_section_title(container, "Behavior")

        self.ios_switch_row(
            container,
            "Launch with Windows",
            "Start automatically when you sign in",
            self.startup_var,
            self.toggle_startup,
        )

        self.ios_switch_row(
            container,
            "Close to tray",
            "Keep running quietly in the system tray",
            self.close_to_tray_var,
        )

        self.ios_divider(container)

        # Updates
        self.ios_section_title(container, "Software updates")
        update_row = self.make_frame(
            container,
            bg_color=CARD_BG,
            fg_color="transparent",
        )
        update_row.pack(fill="x", pady=(0, 8))
        self.update_status_label = SurfaceLabel(
            update_row,
            textvariable=self.update_status_var,
            font=("Segoe UI", 11),
            text_color=TEXT_SECONDARY,
            justify="left",
            wraplength=360,
        )
        self._fit_label_wrap(self.update_status_label, 360)
        self.update_status_label.pack(side="left", fill="x", expand=True, padx=(0, 12))
        self.update_button = self.ui_button(
            update_row,
            "Check now",
            command=self.check_for_updates,
            width=150,
            height=42,
            font=("Segoe UI", 11, "bold"),
        )
        self.update_button.pack(side="right")
        self.ios_hint(
            container,
            "Checks GitHub Releases over HTTPS. Downloads are verified before installation.",
        )
        self.ios_divider(container)

        note = self.make_frame(
            body,
            bg_color=CARD_BG,
            corner_radius=16,
            fg_color=FIELD_BG,
            border_width=1,
            border_color=FIELD_BORDER,
        )
        note.pack(fill="x", side="bottom", pady=(18, 0))

        privacy_note = SurfaceLabel(
            note,
            text="No frames are saved or uploaded. The camera is active only during each brief check.",
            font=("Segoe UI", 11),
            text_color=TEXT_SECONDARY,
            wraplength=480,
            justify="left",
        )
        self._fit_label_wrap(privacy_note, 520)
        privacy_note.pack(fill="x", padx=16, pady=12)

    def _update_camera_badge(self, *_args):
        try:
            self.camera_value_label.configure(text=f"Camera {self.camera_var.get()}")
        except Exception:
            pass

    def _refresh_sampling_mode(self, *_args):
        mode = resolve_sampling_mode(self.mode_var.get())
        fixed_visible, smart_visible = sampling_mode_visibility(mode)
        try:
            self.mode_hint_var.set(sampling_mode_description(mode))
            if smart_visible:
                self.fixed_settings.pack_forget()
                self.adaptive_settings.pack(fill="x")
            elif fixed_visible:
                self.adaptive_settings.pack_forget()
                self.fixed_settings.pack(fill="x")
                self.interval_entry.configure(state="normal")
        except AttributeError:
            pass

    # ------------------------------------------------------------
    # Settings persistence
    # ------------------------------------------------------------
    def _current_settings(self) -> app_config.AppSettings:
        try:
            camera_index = int(self.camera_var.get())
        except (TypeError, ValueError):
            camera_index = self._saved_settings.camera_index
        try:
            fixed_interval = float(self.interval_var.get())
        except (TypeError, ValueError):
            fixed_interval = self._saved_settings.fixed_interval
        return app_config.AppSettings(
            camera_index=camera_index,
            sampling_mode=resolve_sampling_mode(self.mode_var.get()),
            fixed_interval=fixed_interval,
            close_to_tray=bool(self.close_to_tray_var.get()),
        )

    def _persist_settings(self) -> None:
        self._persist_job = None
        self._saved_settings = self._current_settings()
        app_config.save_settings(self._saved_settings)

    def _schedule_persist(self, *_args) -> None:
        if self._persist_job is not None:
            try:
                self.after_cancel(self._persist_job)
            except Exception:
                pass
            self._persist_job = None
        try:
            self._persist_job = self.after(600, self._persist_settings)
        except Exception:
            self._persist_settings()

    def on_sampling_mode_change(self, _value=None):
        if self.is_running:
            self.stop()
            self.show_toast(
                "Automation stopped. Start again to apply the new sampling mode.",
                "warning",
            )
        self._refresh_sampling_mode()

    def build_camera_chips(self, parent):
        """iOS-like selectable camera grid instead of a dropdown."""
        grid = self.make_frame(parent, bg_color=CARD_BG, fg_color="transparent")
        grid.pack(fill="x", pady=(10, 0))

        for col in range(3):
            grid.grid_columnconfigure(col, weight=1)

        self.camera_chips = []

        for index in range(6):
            row, col = divmod(index, 3)

            chip = self._make_ctk_button(
                grid,
                text=f"Camera {index}",
                height=50,
                corner_radius=16,
                font=("Segoe UI", 11, "bold"),
                command=lambda i=index: self.camera_var.set(str(i)),
            )
            chip.grid(row=row, column=col, sticky="nsew", padx=4, pady=4)

            self.camera_chips.append((chip, str(index)))

        def refresh(*_args):
            current = self.camera_var.get()

            for chip, value in self.camera_chips:
                selected = value == current

                if selected:
                    chip.configure(
                        fg_color=ACCENT,
                        hover_color=ACCENT_HOVER,
                        text_color="#FFFFFF",
                        border_width=0,
                        border_color=ACCENT,
                        text_color_disabled="#FFFFFF",
                    )
                else:
                    chip.configure(
                        fg_color=FIELD_BG,
                        hover_color=SEG_HOVER,
                        text_color=TEXT_PRIMARY,
                        border_width=1,
                        border_color=FIELD_BORDER,
                        text_color_disabled=TEXT_PRIMARY,
                    )

        self._trace(self.camera_var, refresh)
        refresh()

    def build_stats(self, parent) -> None:
        body = self.make_frame(parent, bg_color=CARD_BG, fg_color="transparent")
        body.pack(fill="both", expand=True, padx=26, pady=26)

        self.card_header(
            body,
            "Live readings",
            "Latest light estimate and target brightness.",
        )

        content = self.make_frame(body, bg_color=CARD_BG, fg_color="transparent")
        content.pack(fill="both", expand=True, pady=(20, 0))

        self.metric_card(content, "Ambient light", self.last_value_var, "camera value")
        target = self.metric_card(content, "Target brightness", self.last_target_var, "display level")

        self.progress = ctk.CTkProgressBar(
            target,
            height=10,
            corner_radius=5,
            progress_color=ACCENT,
            fg_color=("#E7ECF6", "#2A3140"),
        )
        self.progress.pack(fill="x", pady=(14, 0))
        self.progress.set(0)

        meta = self.make_frame(target, bg_color=FIELD_BG, fg_color="transparent")
        meta.pack(fill="x", pady=(12, 0))

        SurfaceLabel(
            meta,
            text="LAST UPDATE",
            font=("Segoe UI", 10, "bold"),
            text_color=TEXT_SECONDARY,
        ).pack(side="left")

        SurfaceLabel(
            meta,
            textvariable=self.last_update_var,
            font=("Segoe UI", 12, "bold"),
            text_color=TEXT_PRIMARY,
        ).pack(side="right")

        self.metric_card(content, "Sampling interval", self.current_interval_var, "seconds")
        self.metric_card(content, "Environment", self.stability_var, "stability")
        self.metric_card(content, "Recent trend", self.trend_var, "camera units/s")

        tip = self.make_frame(
            body,
            bg_color=CARD_BG,
            corner_radius=16,
            fg_color=FIELD_BG,
            border_width=1,
            border_color=FIELD_BORDER,
        )
        tip.pack(fill="x", side="bottom", pady=(18, 0))

        tip_label = SurfaceLabel(
            tip,
            text="Keep the webcam uncovered and facing the room for best results.",
            font=("Segoe UI", 11),
            text_color=TEXT_SECONDARY,
            wraplength=320,
            justify="left",
        )
        self._fit_label_wrap(tip_label, 520)
        tip_label.pack(fill="x", padx=16, pady=12)

    def metric_card(self, parent, title, variable, unit):
        card = self.make_frame(
            parent,
            bg_color=CARD_BG,
            corner_radius=20,
            fg_color=FIELD_BG,
            border_width=1,
            border_color=FIELD_BORDER,
        )
        card.pack(fill="x", pady=(0, 12))

        inner = self.make_frame(card, bg_color=FIELD_BG, fg_color="transparent")
        inner.pack(fill="x", padx=20, pady=18)

        SurfaceLabel(
            inner,
            text=title.upper(),
            font=("Segoe UI", 10, "bold"),
            text_color=TEXT_SECONDARY,
        ).pack(anchor="w")

        value_label = SurfaceLabel(
            inner,
            textvariable=variable,
            font=("Segoe UI", 20, "bold"),
            text_color=TEXT_PRIMARY,
            anchor="w",
            justify="left",
            wraplength=520,
        )
        self._fit_label_wrap(value_label, 520)
        value_label.pack(fill="x", pady=(8, 0))

        if unit:
            SurfaceLabel(
                inner,
                text=unit,
                font=("Segoe UI", 11),
                text_color=TEXT_SECONDARY,
                anchor="w",
            ).pack(anchor="w", pady=(4, 0))

        return inner

    def show_toast(self, message, mode="info"):
        colors = {
            "success": SUCCESS,
            "error": DANGER,
            "warning": WARNING,
            "info": ACCENT_TEXT,
        }

        self.toast.configure(text=message, text_color=colors.get(mode, ACCENT_TEXT))

        if self.toast_job:
            try:
                self.after_cancel(self.toast_job)
            except Exception:
                pass

        self.toast_job = self.after(4200, lambda: self.toast.configure(text=""))

    def set_status(self, text, sub=None, mode="idle"):
        colors = {
            "running": SUCCESS,
            "testing": ACCENT_TEXT,
            "error": DANGER,
            "warning": WARNING,
            "success": SUCCESS,
            "idle": TEXT_SECONDARY,
        }

        self.status_label.configure(text=text)
        self.status_dot.configure(text_color=colors.get(mode, TEXT_SECONDARY))

        if sub is not None:
            self.status_sub.configure(text=sub)

    # ------------------------------------------------------------
    # Theme transition
    # ------------------------------------------------------------
    def _hex_to_rgb(self, value):
        value = str(value).lstrip("#")
        return tuple(int(value[i:i + 2], 16) for i in (0, 2, 4))

    def _rgb_to_hex(self, rgb):
        r, g, b = [max(0, min(255, int(c))) for c in rgb]
        return f"#{r:02x}{g:02x}{b:02x}"

    def _mix_color(self, color_a, color_b, t):
        rgb_a = self._hex_to_rgb(color_a)
        rgb_b = self._hex_to_rgb(color_b)
        mixed = tuple(rgb_a[i] + (rgb_b[i] - rgb_a[i]) * t for i in range(3))
        return self._rgb_to_hex(mixed)

    def _animate_theme(self, old_theme, new_theme, steps=8, interval=20):
        if getattr(self, "_theme_anim_job", None):
            try:
                self.after_cancel(self._theme_anim_job)
            except Exception:
                pass

        if getattr(self, "_theme_overlay", None):
            try:
                self._theme_overlay.destroy()
            except Exception:
                pass

        old_color = APP_BG[1] if old_theme == "dark" else APP_BG[0]
        new_color = APP_BG[1] if new_theme == "dark" else APP_BG[0]

        overlay = ctk.CTkFrame(
            self,
            fg_color=old_color,
            corner_radius=0,
            border_width=0,
        )

        try:
            overlay.configure(bg_color=old_color)
        except Exception:
            pass

        overlay.place(x=0, y=0, relwidth=1, relheight=1)
        overlay.lift()
        self._theme_overlay = overlay

        state = {"switched": False}

        def step(i):
            try:
                if not self.winfo_exists():
                    return
            except Exception:
                return

            t = i / max(1, steps)

            try:
                overlay.configure(fg_color=self._mix_color(old_color, new_color, t))
            except Exception:
                pass

            if not state["switched"] and i >= steps // 2:
                state["switched"] = True
                try:
                    ctk.set_appearance_mode(new_theme)
                    self.configure(fg_color=APP_BG)
                except Exception:
                    pass

            if i >= steps:
                try:
                    overlay.destroy()
                except Exception:
                    pass
                self._theme_overlay = None
                self._theme_anim_job = None
                return

            self._theme_anim_job = self.after(interval, lambda: step(i + 1))

        step(0)

    def apply_theme(self) -> None:
        theme = self.detect_theme()
        if theme == self.current_theme:
            return

        old_theme = self.current_theme
        self.current_theme = theme
        self._animate_theme(old_theme, theme)

    def theme_tick(self) -> None:
        self.apply_theme()
        self.after(8000, self.theme_tick)

    def detect_theme(self) -> str:
        return get_windows_theme()

    # ------------------------------------------------------------
    # App logic
    # ------------------------------------------------------------
    def start(self):
        if self.worker_thread and self.worker_thread.is_alive():
            self.stop_event.set()
            self.worker_generation += 1
            self.is_running = False
            self.refresh_run_controls()
            self.update_tray_state()
            self.show_toast("Previous run is still stopping.", "error")
            return

        try:
            camera = int(self.camera_var.get())
        except (TypeError, ValueError):
            self.show_toast("Enter a valid camera number.", "error")
            return
        mode = resolve_sampling_mode(self.mode_var.get())
        interval = engine.DEFAULT_FIXED_INTERVAL
        if mode == FIXED_INTERVAL_MODE:
            try:
                interval = float(self.interval_var.get())
            except (TypeError, ValueError):
                self.show_toast("Enter a valid interval.", "error")
                return
        if camera < 0:
            self.show_toast("Camera number must be non-negative.", "error")
            return
        if mode == FIXED_INTERVAL_MODE and (
            not math.isfinite(interval) or interval < 30.0
        ):
            self.show_toast("Interval must be a finite value of at least 30 seconds.", "error")
            return
        adaptive_config = (
            engine.AdaptiveSamplingConfig()
            if mode == SMART_ADAPTIVE_MODE
            else None
        )

        worker_stop_event = threading.Event()
        self.stop_event = worker_stop_event
        self.worker_generation += 1
        gen = self.worker_generation

        self.worker_thread = threading.Thread(
            target=self.worker,
            args=(camera, interval, gen, worker_stop_event, mode, adaptive_config),
            daemon=True,
        )
        self.worker_thread.start()

        self.is_running = True

        status_text = (
            "Smart Adaptive running"
            if mode == SMART_ADAPTIVE_MODE
            else "Running"
        )
        self.set_status(status_text, "Monitoring ambient light", "running")
        self.refresh_run_controls()
        self.update_tray_state()
        self._persist_settings()
        self.show_toast("Automation started", "success")

    def stop(self):
        self.stop_event.set()
        self.worker_generation += 1
        self.is_running = False

        self.set_status("Paused", "Automation stopped")
        self.refresh_run_controls()
        self.update_tray_state()

    def toggle_running(self):
        if self.is_running:
            self.stop()
        else:
            self.start()

    def worker(
        self,
        camera,
        interval,
        generation,
        worker_stop_event,
        mode=FIXED_INTERVAL_MODE,
        adaptive_config=None,
    ):
        controller = engine.BrightnessController()
        calibration = engine.ExposureCalibration()
        smart = mode == SMART_ADAPTIVE_MODE
        adaptive = (
            engine.AdaptiveSamplingController(adaptive_config)
            if smart
            else None
        )
        # Both modes use intermittent capture: each measurement cycle
        # opens the camera once, warms up, captures, and releases it,
        # so the webcam LED is off while waiting for the next scheduled
        # check. Smart Adaptive additionally passes every proposed
        # brightness through the anti-flicker gate; the adaptive
        # scheduler (not a persistent session) is what keeps the long
        # stable-room intervals calm.
        gate = engine.BrightnessChangeGate() if smart else None
        last_measured_target = None
        last_commanded_target = None

        while not worker_stop_event.is_set() and generation == self.worker_generation:
            try:
                with self.camera_lock:
                    value = engine.sample_camera(
                        camera,
                        calibration=calibration,
                        detailed=True,
                    )

                if value is None:
                    self.events.put(("status", ("Camera unavailable", "Waiting for next check", "warning")))
                    wait_interval = adaptive.current_interval if adaptive else interval
                else:
                    target = controller.update(value)
                    brightness_error = (
                        target - last_commanded_target
                        if target is not None
                        and last_commanded_target is not None
                        else None
                    )
                    decision = (
                        adaptive.update(
                            value, brightness_error=brightness_error
                        )
                        if adaptive
                        else None
                    )
                    if target is None:
                        self.events.put(
                            (
                                "status",
                                (
                                    "Invalid camera reading",
                                    "Waiting for next check",
                                    "warning",
                                ),
                            )
                        )
                        wait_interval = decision.interval if decision else interval
                        worker_stop_event.wait(
                            wait_interval
                            if adaptive
                            else self.power_aware_interval(wait_interval)
                        )
                        continue
                    last_measured_target = target

                    apply_target = target
                    if gate is not None:
                        apply_target = gate.observe(
                            target, last_commanded_target
                        )

                    if not worker_stop_event.is_set() and generation == self.worker_generation:
                        if apply_target is not None:
                            with self.brightness_lock:
                                if not worker_stop_event.is_set() and generation == self.worker_generation:
                                    if last_commanded_target is None:
                                        result = engine.apply_brightness(apply_target)
                                        if result.ok:
                                            last_commanded_target = (
                                                result.readback
                                                if result.readback is not None
                                                else apply_target
                                            )
                                        else:
                                            logging.error(
                                                "brightness not applied: %s",
                                                result,
                                            )
                                            self.events.put(
                                                (
                                                    "status",
                                                    (
                                                        "Brightness not applied",
                                                        f"Target {apply_target}% could not be applied ({result.status}); will retry on the next check",
                                                        "warning",
                                                    ),
                                                )
                                            )
                                    elif abs(apply_target - last_commanded_target) >= 3:
                                        completed = engine.ramp_brightness(
                                            last_commanded_target,
                                            apply_target,
                                            lambda: worker_stop_event.is_set()
                                            or generation != self.worker_generation,
                                        )
                                        if completed:
                                            last_commanded_target = apply_target

                        if not worker_stop_event.is_set() and generation == self.worker_generation:
                            display_value = (
                                value.value
                                if isinstance(value, engine.AmbientMeasurement)
                                else value
                            )
                            logging.info(
                                "controller: raw=%.1f effective=%s filtered=%s target=%s "
                                "dim=%s scene_boost=%s trend_penalty=%s",
                                display_value,
                                controller.last_effective_ambient,
                                controller.filtered_ambient,
                                last_measured_target,
                                controller.last_dim_scene,
                                controller.last_scene_boost,
                                controller.last_trend_penalty,
                            )
                            self.events.put(
                                (
                                    "reading",
                                    (
                                        display_value,
                                        last_measured_target,
                                        decision,
                                        last_commanded_target,
                                    ),
                                )
                            )
                    wait_interval = decision.interval if decision else interval

            except Exception as exc:
                logging.exception("Brightness update failed")
                self.events.put(("status", ("Update failed", str(exc), "error")))
                wait_interval = adaptive.current_interval if adaptive else interval

            worker_stop_event.wait(
                wait_interval if adaptive else self.power_aware_interval(wait_interval)
            )

        if self.worker_thread is threading.current_thread():
            self.worker_thread = None

    @staticmethod
    def power_aware_interval(base_interval):
        """Reduce webcam wakeups while the laptop is running on battery."""
        try:
            class SystemPowerStatus(ctypes.Structure):
                _fields_ = [
                    ("ACLineStatus", ctypes.c_ubyte),
                    ("BatteryFlag", ctypes.c_ubyte),
                    ("BatteryLifePercent", ctypes.c_ubyte),
                    ("Reserved", ctypes.c_ubyte),
                    ("BatteryLifeTime", ctypes.c_ulong),
                    ("BatteryFullLifeTime", ctypes.c_ulong),
                ]

            status = SystemPowerStatus()

            if ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(status)):
                if status.ACLineStatus == 0:
                    return max(base_interval * 2.5, 300.0)
        except Exception:
            pass

        return base_interval

    def test_once(self):
        if self.testing:
            return

        try:
            camera = int(self.camera_var.get())
        except (TypeError, ValueError):
            self.show_toast("Enter a valid camera number.", "error")
            return
        if camera < 0:
            self.show_toast("Camera number must be non-negative.", "error")
            return

        self.testing = True
        self.test_btn.configure(state="disabled")
        self.set_status("Testing camera", "Capturing a brief sample", "testing")

        threading.Thread(target=self._test_worker, args=(camera,), daemon=True).start()

    def _test_worker(self, camera):
        try:
            with self.camera_lock:
                value = engine.sample_camera(
                    camera,
                    calibration=engine.ExposureCalibration(),
                )

            if value is None:
                self.events.put(("test_error", "Camera not found. Check camera number and Windows permissions."))
            else:
                self.events.put(("test_done", (value, engine.value_to_brightness(value))))
        except Exception as exc:
            self.events.put(("test_error", str(exc)))

    def process_events(self):
        try:
            while True:
                kind, payload = self.events.get_nowait()

                if kind == "reading":
                    value, target = payload[:2]
                    decision = payload[2] if len(payload) > 2 else None
                    applied = payload[3] if len(payload) > 3 else None

                    self.last_value_var.set(f"{value:.1f}")
                    self.last_target_var.set(f"{target}%")
                    # The bar shows what the display actually runs at
                    # (last applied/verified), not just the target.
                    self.progress.set(
                        (applied if applied is not None else target) / 100
                    )
                    self.last_update_var.set(datetime.now().strftime("%H:%M:%S"))
                    if decision is not None:
                        self.current_interval_var.set(
                            f"{decision.interval:.1f} ({decision.direction})"
                        )
                        self.stability_var.set(decision.state.title())
                        self.trend_var.set(f"{decision.trend:+.2f}")

                    if self.is_running:
                        applied_note = (
                            f" · applied {applied}%"
                            if applied is not None and applied != target
                            else ""
                        )
                        if decision is not None:
                            self.set_status(
                                "Smart Adaptive running",
                                f"{decision.state.title()} · next sample in {decision.interval:.1f}s{applied_note}",
                                "running",
                            )
                        else:
                            self.set_status(
                                "Running",
                                f"Monitoring ambient light{applied_note}",
                                "running",
                            )

                elif kind == "status":
                    self.set_status(*payload)

                elif kind == "update_check_complete":
                    self._show_update_result(payload)

                elif kind == "update_check_failed":
                    self.update_check_running = False
                    self.update_status_var.set(f"Update check failed: {payload}")
                    self.update_button.configure(
                        text="Check again",
                        command=self.check_for_updates,
                        state="normal",
                    )

                elif kind == "update_download_complete":
                    release, target, downloaded = payload
                    self.update_download_running = False
                    self._install_downloaded_update(release, target, downloaded)

                elif kind == "update_download_failed":
                    self.update_download_running = False
                    self.update_status_var.set(f"Update download failed: {payload}")
                    self.update_button.configure(
                        text="Try again",
                        command=self.download_update,
                        state="normal",
                    )

                elif kind == "test_done":
                    value, target = payload

                    self.last_value_var.set(f"{value:.1f}")
                    self.last_target_var.set(f"{target}%")
                    self.progress.set(target / 100)
                    self.last_update_var.set(datetime.now().strftime("%H:%M:%S"))
                    self.current_interval_var.set("-")
                    self.stability_var.set("-")
                    self.trend_var.set("-")

                    self.testing = False
                    self.test_btn.configure(state="normal")

                    self.set_status("Test complete", "Camera sample captured", "success")
                    self.show_toast(f"Ambient {value:.1f} -> Target {target}%", "success")

                elif kind == "test_error":
                    self.testing = False
                    self.test_btn.configure(state="normal")

                    self.set_status("Camera error", str(payload), "error")
                    self.show_toast(str(payload), "error")

                elif kind == "tray":
                    action = {
                        "show": self.show_window,
                        "start": self.start,
                        "stop": self.stop,
                        "toggle": self.toggle_running,
                        "quit": self.quit_app,
                    }.get(payload)

                    if callable(action):
                        action()

        except queue.Empty:
            pass

        self.after(150, self.process_events)

    def check_for_updates(self) -> None:
        if self.update_check_running:
            return
        self.update_check_running = True
        self.update_status_var.set("Checking GitHub Releases…")
        self.update_button.configure(text="Checking…", state="disabled")
        threading.Thread(target=self._check_updates_worker, daemon=True).start()

    def _check_updates_worker(self) -> None:
        try:
            release = app_updates.fetch_latest_release()
        except Exception as exc:
            logging.exception("GitHub release check failed")
            self.events.put(("update_check_failed", str(exc)))
        else:
            self.events.put(("update_check_complete", release))

    def _show_update_result(self, release) -> None:
        self.update_check_running = False
        self.pending_release = release
        if release is None:
            self.update_status_var.set(f"You're up to date (v{APP_VERSION}).")
            self.update_button.configure(
                text="Check again",
                command=self.check_for_updates,
                state="normal",
            )
        elif getattr(sys, "frozen", False):
            self.update_status_var.set(
                f"Version {release.version} is available."
            )
            self.update_button.configure(
                text=f"Download and install v{release.version}",
                command=self.download_update,
                state="normal",
            )
        else:
            self.update_status_var.set(
                f"Version {release.version} is available from GitHub."
            )
            self.update_button.configure(
                text=f"View v{release.version}",
                command=lambda: self.open_release_page(release),
                state="normal",
            )

    def open_release_page(self, release) -> None:
        try:
            webbrowser.open(release.release_url)
        except Exception as exc:
            self.update_status_var.set(f"Could not open release page: {exc}")

    def download_update(self) -> None:
        release = self.pending_release
        if release is None or self.update_download_running:
            return
        if not getattr(sys, "frozen", False):
            self.open_release_page(release)
            return

        target = Path(sys.executable).resolve()
        self.update_download_running = True
        self.update_status_var.set(f"Downloading and verifying v{release.version}…")
        self.update_button.configure(text="Downloading…", state="disabled")
        threading.Thread(
            target=self._download_update_worker,
            args=(release, target),
            daemon=True,
        ).start()

    def _download_update_worker(self, release, target: Path) -> None:
        try:
            downloaded = app_updates.download_verified_update(release, target)
        except Exception as exc:
            logging.exception("Update download failed")
            self.events.put(("update_download_failed", str(exc)))
        else:
            self.events.put(
                ("update_download_complete", (release, target, downloaded))
            )

    def _install_downloaded_update(self, release, target: Path, downloaded: Path) -> None:
        try:
            app_updates.launch_update_helper(
                target,
                downloaded,
                os.getpid(),
                parent_process_id=os.getppid(),
                autostart=AUTOSTART_FLAG in sys.argv,
            )
        except app_updates.UpdateError as exc:
            downloaded.unlink(missing_ok=True)
            self.update_status_var.set(f"Could not start update: {exc}")
            self.update_button.configure(
                text="Try again",
                command=self.download_update,
                state="normal",
            )
            return

        self.update_status_var.set(
            f"Installing v{release.version}; the app will restart shortly."
        )
        self.quit_app()

    # ------------------------------------------------------------
    # Startup / tray
    # ------------------------------------------------------------
    def startup_enabled(self):
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, STARTUP_KEY) as key:
                winreg.QueryValueEx(key, APP_NAME)
            return True
        except (ImportError, FileNotFoundError, OSError):
            return False

    @staticmethod
    def startup_command():
        if getattr(sys, "frozen", False):
            return f'"{sys.executable}" {AUTOSTART_FLAG}'

        return (
            f'"{Path(sys.executable).with_name("pythonw.exe")}" '
            f'"{Path(__file__).resolve()}" {AUTOSTART_FLAG}'
        )

    def ensure_startup_command(self):
        if not self.startup_var.get():
            return

        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, STARTUP_KEY, 0, winreg.KEY_SET_VALUE) as key:
                winreg.SetValueEx(key, APP_NAME, 0, winreg.REG_SZ, self.startup_command())
        except OSError:
            pass

    def toggle_startup(self):
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, STARTUP_KEY, 0, winreg.KEY_SET_VALUE) as key:
                if self.startup_var.get():
                    winreg.SetValueEx(key, APP_NAME, 0, winreg.REG_SZ, self.startup_command())
                else:
                    try:
                        winreg.DeleteValue(key, APP_NAME)
                    except FileNotFoundError:
                        pass

            self.show_toast("Startup setting updated", "success")
        except OSError as exc:
            self.startup_var.set(False)
            self.show_toast(str(exc), "error")

    def start_tray(self):
        if pystray is None:
            return

        automation_item = None
        tray_action = lambda *_: self.events.put(("tray", "toggle"))

        try:
            automation_item = pystray.MenuItem(
                "Automation",
                tray_action,
                checked=bool(self.is_running),
            )
        except TypeError:
            automation_item = pystray.MenuItem("Automation", tray_action)
        except Exception:
            automation_item = None

        items = [
            pystray.MenuItem("Show", lambda *_: self.events.put(("tray", "show")), default=True),
        ]

        if automation_item is not None:
            items.append(automation_item)

        items.append(pystray.Menu.SEPARATOR)
        items.append(pystray.MenuItem("Quit", lambda *_: self.events.put(("tray", "quit"))))

        menu = pystray.Menu(*items)

        self.tray_toggle_item = automation_item
        self.tray_icon = pystray.Icon(
            APP_NAME,
            create_app_icon(64),
            APP_NAME,
            menu,
        )

        self.tray_thread = threading.Thread(target=self.tray_icon.run, daemon=True)
        self.tray_thread.start()

        self.after(300, self.update_tray_state)

    def update_tray_state(self):
        if self.tray_toggle_item is None:
            return

        try:
            self.tray_toggle_item.checked = bool(self.is_running)
        except Exception:
            pass

        if self.tray_icon is not None:
            try:
                self.tray_icon.update_menu()
            except Exception:
                pass

    def launch_autostart(self):
        self.start()
        if self.tray_icon is not None:
            self.withdraw()

    def poll_window_request(self):
        try:
            if app_updates.single_instance_window_requested(
                self.window_request_event
            ):
                self.show_window()
        except OSError:
            logging.exception("Could not check for a request to show the app window")
            self.window_request_event = None
            return
        if not self.stop_event.is_set():
            self.after(250, self.poll_window_request)

    def show_window(self):
        self.deiconify()
        self.lift()
        self.focus_force()

    def quit_app(self):
        self.on_close(force=True)

    def on_close(self, force=False):
        try:
            self._persist_settings()
        except Exception:
            pass
        if not force and self.close_to_tray_var.get() and self.tray_icon is not None:
            self.withdraw()
            return

        self.stop_event.set()
        self.worker_generation += 1
        self.is_running = False

        if self.tray_icon:
            try:
                self.tray_icon.stop()
            except Exception:
                pass

        self._finish_close()

    def _finish_close(self):
        if self.worker_thread and self.worker_thread.is_alive():
            self.after(50, self._finish_close)
            return
        self.destroy()


def main():
    if not app_updates.acquire_single_instance():
        if not app_updates.request_existing_instance_window():
            ctypes.windll.user32.MessageBoxW(
                None,
                f"{APP_NAME} is already running.",
                APP_NAME,
                0x40,
            )
        return

    enable_windows_enhancements()
    ctk.set_default_color_theme("blue")

    try:
        window_request_event = app_updates.create_single_instance_window_event()
    except OSError:
        logging.exception("Could not create the single-instance window event")
        window_request_event = None
    app = BrightnessApp(window_request_event)

    if AUTOSTART_FLAG in sys.argv:
        app.withdraw()
        app.after(400, app.launch_autostart)

    app.mainloop()


if __name__ == "__main__":
    main()
