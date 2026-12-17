"""Pure-stdlib tkinter Control Panel, BYOK/Proxy Settings, and click-through Overlay.

Uses Python's built-in tkinter + Win32 WS_EX_LAYERED | WS_EX_TRANSPARENT on
Windows (zero third-party GUI dependencies).
"""

from __future__ import annotations

import asyncio
import ctypes
import os
import queue
import sys
import threading
import time
from pathlib import Path
from typing import Any

from .._win32 import ensure_dpi_aware
from ..act.backend import make_input_backend
from ..act.executor import Executor
from ..act.focus import find_windows_for_app, list_running_apps, make_front_app
from ..act.interrupt import UserInputMonitor
from ..app_notes import AppNotes
from ..audio.faster_whisper_stt import discover_local_models
from ..audio.sources import mic_chunks
from ..audio.stt import make_stt
from ..audio.utterance import clean_transcript, heard_speech
from ..brain import Brain, BrainConfig
from ..capture.capturer import Capturer
from ..capture.confirm_win import confirm_nonactivating
from ..capture.displays_win import fake_displays, list_displays, pick_display, resolve_display
from ..capture.gdi_win import make_backend
from ..capture.highlight_win import (
    CONFIRM_TARGET_COLOR,
    DRY_RUN_COLOR,
    GUIDE_COLOR,
    LIVE_COLOR,
    PREVIEW_COLOR,
    ScreenHighlightHandle,
    highlight_display_once,
    resolve_command_target,
    start_click_target_highlight,
    start_display_highlight,
    start_rect_highlight,
)
from ..capture.ocr_win import build_turn_element_table, winrt_ocr_available
from ..capture.ring import FrameRing
from ..clock import SessionClock
from ..config import (
    Config,
    load_config,
    resolve_save_config_path,
    save_config_file,
    save_selected_display,
)
from ..decide import get_decider
from ..elements import ElementStore
from ..providers import get_provider
from ..recorder import SessionRecorder
from ..safety.gate import SafetyGate
from ..safety.killswitch import KillSwitch
from ..tasks import TaskStore
from ..types import DisplayGeometry

GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOPMOST = 0x00000008


def _make_click_through(tk_win) -> None:
    """Make a tkinter Toplevel click-through and topmost on Windows."""
    if sys.platform != "win32":
        return
    try:
        tk_win.update_idletasks()
        hwnd = int(tk_win.wm_frame(), 16) if tk_win.wm_frame() else tk_win.winfo_id()
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        user32.SetWindowLongW(hwnd, GWL_EXSTYLE, style | WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOPMOST)
    except Exception:
        pass


class _OverlayManager:
    """Transparent click-through canvas for Guide marks & Dry-run target highlights."""

    def __init__(self, root):
        import tkinter as tk

        self._tk = tk
        self.root = root
        self.win: tk.Toplevel | None = None
        self.canvas: tk.Canvas | None = None

    def show_mark(self, x: int, y: int, label: str = "", *, color: str = "#ff7a1a", radius: int = 16) -> None:
        if self.win is None or not self.win.winfo_exists():
            self.win = self._tk.Toplevel(self.root)
            self.win.overrideredirect(True)
            self.win.attributes("-topmost", True)
            bg = "#010101"
            try:
                self.win.attributes("-transparentcolor", bg)
            except Exception:
                pass
            sw = self.root.winfo_screenwidth()
            sh = self.root.winfo_screenheight()
            self.win.geometry(f"{sw}x{sh}+0+0")
            self.canvas = self._tk.Canvas(self.win, width=sw, height=sh, bg=bg, highlightthickness=0)
            self.canvas.pack(fill="both", expand=True)
            _make_click_through(self.win)
        assert self.canvas is not None
        self.canvas.create_oval(x - radius, y - radius, x + radius, y + radius, outline=color, width=3)
        if label:
            self.canvas.create_text(x, y - radius - 12, text=label, fill=color, font=("Segoe UI", 11, "bold"))
        self.win.after(3500, self.clear)

    def clear(self) -> None:
        if self.canvas is not None:
            try:
                self.canvas.delete("all")
            except Exception:
                pass

    def close(self) -> None:
        if self.win is not None:
            try:
                self.win.destroy()
            except Exception:
                pass
            self.win = None


def launch_gui(config_path: str | None = None, *, fake: bool = False) -> int:
    """Launch the pure-stdlib tkinter Control Panel."""
    dpi_mode = "non_windows"
    dpi_error: str | None = None
    try:
        dpi_mode = ensure_dpi_aware()
    except Exception as exc:
        dpi_error = str(exc)

    try:
        import tkinter as tk
        from tkinter import filedialog, messagebox, ttk
    except ImportError as exc:
        print(f"tkinter is not available in this Python installation: {exc}", file=sys.stderr)
        return 1

    cfg = load_config(config_path)
    ui_queue: queue.Queue[tuple[str, Any]] = queue.Queue()
    stop_flag = threading.Event()
    active_ks: dict[str, KillSwitch | None] = {"ks": None}
    ptt_state: dict[str, Any] = {"active": False, "stop": None, "frames": []}
    preview_hl: dict[str, ScreenHighlightHandle | None] = {"h": None}
    active_hl: dict[str, ScreenHighlightHandle | None] = {"h": None}
    confirm_hl: dict[str, ScreenHighlightHandle | None] = {"h": None}
    display_choices: list[tuple[str, DisplayGeometry | None]] = []

    def stop_preview_highlight() -> None:
        h = preview_hl["h"]
        preview_hl["h"] = None
        if h is not None:
            h.stop()

    def stop_active_highlight() -> None:
        h = active_hl["h"]
        active_hl["h"] = None
        if h is not None:
            h.stop()

    def stop_confirm_highlight() -> None:
        h = confirm_hl["h"]
        confirm_hl["h"] = None
        if h is not None:
            h.stop()

    root = tk.Tk()
    root.title("Freefall — Windows Pure Python (Zero Telemetry)")
    root.geometry("700x610")
    root.minsize(580, 480)

    overlay = _OverlayManager(root)

    # ---- Top status bar
    top = ttk.Frame(root, padding=10)
    top.pack(fill="x")
    status_var = tk.StringVar(value="Idle (Zero telemetry: data stays on PC & configured AI server)")
    ttk.Label(top, textvariable=status_var, font=("Segoe UI", 9, "bold")).pack(side="left")

    # ---- Mode & Private Target App row
    opts = ttk.Frame(root, padding=(10, 0, 10, 6))
    opts.pack(fill="x")

    ttk.Label(opts, text="Mode:").pack(side="left")
    mode_var = tk.StringVar(value="dry-run" if cfg.dry_run else "live")
    mode_box = ttk.Combobox(opts, textvariable=mode_var, values=("dry-run", "live", "guide"), width=10, state="readonly")
    mode_box.pack(side="left", padx=(4, 14))

    ttk.Label(opts, text="Target App (Private):").pack(side="left")
    target_var = tk.StringVar(value="(Whole Screen)")
    target_box = ttk.Combobox(opts, textvariable=target_var, width=26)
    target_box.pack(side="left", padx=4)

    def refresh_apps() -> None:
        names = ["(Whole Screen)"]
        if sys.platform == "win32" and not fake:
            try:
                for app in list_running_apps():
                    label = app.get("name") or app.get("title")
                    if label and label not in names:
                        names.append(label)
            except Exception:
                pass
        target_box["values"] = names

    # ---- Whole Screen monitor selector + Highlight button row
    screen_row = ttk.Frame(root, padding=(10, 0, 10, 8))
    screen_row.pack(fill="x")

    ttk.Label(screen_row, text="Screen:").pack(side="left")
    screen_var = tk.StringVar()
    screen_box = ttk.Combobox(screen_row, textvariable=screen_var, width=42, state="readonly")
    screen_box.pack(side="left", padx=(4, 8), fill="x", expand=True)

    def _current_displays() -> list[DisplayGeometry]:
        if sys.platform == "win32" and not fake:
            try:
                found = list_displays()
                if found:
                    return found
            except Exception as exc:
                ui_queue.put(
                    ("log", f"Warning: Windows display detection failed ({exc}); falling back to default geometry.")
                )
        return fake_displays()

    def get_selected_display() -> tuple[DisplayGeometry | None, bool]:
        chosen_label = screen_var.get()
        for label, disp in display_choices:
            if label == chosen_label:
                return disp, (disp is None)
        return None, True

    def resolve_effective_display() -> DisplayGeometry:
        disp, is_auto = get_selected_display()
        if not is_auto and disp is not None:
            return disp
        if sys.platform == "win32" and not fake:
            try:
                return pick_display(0)
            except Exception:
                pass
        return _current_displays()[0]

    def refresh_displays(*, preserve_current: bool = False) -> None:
        nonlocal display_choices
        prev_disp, prev_auto = get_selected_display() if preserve_current and display_choices else (None, False)
        displays = _current_displays()
        display_choices = [(d.short_label(), d) for d in displays]
        display_choices.append(("Auto (Follow Cursor)", None))
        screen_box["values"] = [label for label, _ in display_choices]

        selected_label = display_choices[0][0]
        if preserve_current:
            if prev_auto:
                selected_label = "Auto (Follow Cursor)"
            elif prev_disp is not None:
                try:
                    matched = resolve_display(displays, prev_disp.display_id, prev_disp.hardware_id)
                    selected_label = matched.short_label()
                except Exception:
                    pass
        else:
            if cfg.display == 0 and not cfg.display_uid:
                selected_label = "Auto (Follow Cursor)" if len(displays) > 1 else displays[0].short_label()
            else:
                try:
                    matched = resolve_display(displays, cfg.display, cfg.display_uid)
                    selected_label = matched.short_label()
                except Exception:
                    selected_label = displays[0].short_label()
        screen_var.set(selected_label)

    def on_target_changed(_event=None) -> None:
        chosen = target_var.get().strip()
        is_whole = not chosen or chosen == "(Whole Screen)"
        screen_box.configure(state="readonly" if is_whole else "disabled")

    def on_screen_selected(_event=None) -> None:
        nonlocal cfg
        chosen, is_auto = get_selected_display()
        try:
            saved_path = save_selected_display(chosen, config_path=config_path)
            cfg.display = 0 if chosen is None else int(chosen.display_id)
            cfg.display_uid = "" if chosen is None else (chosen.hardware_id or "")
            label = "Auto (Follow Cursor)" if is_auto or chosen is None else chosen.short_label()
            log_line(f"Saved selected screen ({label}) to {saved_path}")
        except Exception as exc:
            log_line(f"Warning: could not save selected screen: {exc}")
        stop_preview_highlight()
        eff = resolve_effective_display()
        preview_hl["h"] = highlight_display_once(
            eff,
            duration_s=2.0,
            label=f"Selected • {eff.short_label()}",
            color_rgb=PREVIEW_COLOR,
            on_log=log_line,
        )

    def on_highlight_click() -> None:
        stop_preview_highlight()
        chosen_target = target_var.get().strip()
        target_app = None if not chosen_target or chosen_target == "(Whole Screen)" else chosen_target
        if target_app:
            if sys.platform == "win32" and not fake:
                wins = find_windows_for_app(target_app)
                if wins:
                    wx, wy, ww, wh = wins[0]["rect"]
                    log_line(f"Highlighting window for {target_app} (2.5s)...")
                    preview_hl["h"] = start_rect_highlight(
                        wx,
                        wy,
                        ww,
                        wh,
                        label=f"Selected App • {target_app}",
                        color_rgb=PREVIEW_COLOR,
                        duration_s=2.5,
                        exclude_from_capture=True,
                        on_log=log_line,
                    )
                else:
                    log_line(f"No visible window found for {target_app}.")
                return
            eff = resolve_effective_display()
            log_line(f"Highlighting preview area for {target_app} on {eff.short_label()} (2.5s)...")
            preview_hl["h"] = highlight_display_once(
                eff,
                duration_s=2.5,
                label=f"Selected App • {target_app}",
                color_rgb=PREVIEW_COLOR,
                on_log=log_line,
            )
            return

        eff = resolve_effective_display()
        log_line(f"Highlighting {eff.short_label()} (2.5s)...")
        preview_hl["h"] = highlight_display_once(
            eff,
            duration_s=2.5,
            label=f"Selected • {eff.short_label()}",
            color_rgb=PREVIEW_COLOR,
            on_log=log_line,
        )

    def refresh_all() -> None:
        refresh_apps()
        refresh_displays(preserve_current=True)
        on_target_changed()

    refresh_apps()
    refresh_displays()
    on_target_changed()

    if sys.platform == "win32" and not fake:
        if dpi_error:
            ui_queue.put(("log", f"Warning: could not configure Windows DPI awareness ({dpi_error})."))
        elif dpi_mode not in ("per_monitor_v2", "per_monitor"):
            ui_queue.put(
                (
                    "log",
                    f"Warning: Windows locked DPI awareness to {dpi_mode}; click coordinates on scaled monitors may be offset.",
                )
            )

    screen_box.bind("<<ComboboxSelected>>", on_screen_selected)
    target_box.bind("<<ComboboxSelected>>", on_target_changed)
    target_box.bind("<KeyRelease>", on_target_changed)

    ttk.Button(screen_row, text="Highlight", command=on_highlight_click).pack(side="left", padx=(0, 4))
    ttk.Button(opts, text="Refresh", command=refresh_all).pack(side="left", padx=4)
    ttk.Button(opts, text="Settings...", command=lambda: open_settings()).pack(side="right")

    # ---- Prompt input & action buttons
    ask_frame = ttk.Frame(root, padding=(10, 4, 10, 8))
    ask_frame.pack(fill="x")

    ask_var = tk.StringVar()
    ask_entry = ttk.Entry(ask_frame, textvariable=ask_var, font=("Segoe UI", 11))
    ask_entry.pack(side="left", fill="x", expand=True, padx=(0, 8))

    def log_line(msg: str) -> None:
        ui_queue.put(("log", msg))

    def run_task_text(text: str) -> None:
        task_text = text.strip()
        if not task_text:
            return
        if active_ks["ks"] is not None:
            messagebox.showinfo("Freefall", "A task is already running. Press Stop (or Esc twice) first.")
            return
        chosen_mode = mode_var.get()
        chosen_target = target_var.get().strip()
        target_app = None if not chosen_target or chosen_target == "(Whole Screen)" else chosen_target
        chosen_display, is_auto_display = get_selected_display()

        if chosen_mode == "live" and not fake:
            ok = messagebox.askyesno(
                "Confirm Live Mode",
                f"Run in LIVE mode (will move mouse / type on Windows)?\n\nTask: {task_text}",
            )
            if not ok:
                return

        stop_preview_highlight()
        ask_entry.configure(state="disabled")
        status_var.set(f"Running ({chosen_mode})...")
        log_line(f"--- Task ({chosen_mode}): {task_text} ---")

        def worker() -> None:
            nonlocal cfg
            cfg = load_config(config_path)
            ks = KillSwitch()
            active_ks["ks"] = ks
            monitor = None
            capturer = None
            tasks = TaskStore(":memory:")
            clock = SessionClock()
            recorder = SessionRecorder(Path(cfg.runs_dir), clock, enabled=cfg.record_sessions)
            try:
                live = chosen_mode == "live"
                guide = chosen_mode == "guide"
                ring = FrameRing(size=cfg.ring_size)
                if fake or sys.platform != "win32":
                    if not is_auto_display and chosen_display is not None:
                        display = chosen_display
                    else:
                        display = resolve_display(fake_displays(), cfg.display, cfg.display_uid)
                    cap_backend = make_backend(fake=True)
                else:
                    if not is_auto_display and chosen_display is not None:
                        display = pick_display(chosen_display.display_id, chosen_display.hardware_id)
                    else:
                        display = pick_display(cfg.display, cfg.display_uid)
                    cap_backend = make_backend(target_app=target_app, fake=False)

                if cfg.highlight_active_screen:
                    hl_color = LIVE_COLOR if live else (GUIDE_COLOR if guide else DRY_RUN_COLOR)
                    mode_tag = chosen_mode.upper()
                    if target_app and sys.platform == "win32" and not fake:
                        wins = find_windows_for_app(target_app)
                        if wins:
                            wx, wy, ww, wh = wins[0]["rect"]
                            active_hl["h"] = start_rect_highlight(
                                wx,
                                wy,
                                ww,
                                wh,
                                label=f"FREEFALL {mode_tag} • {target_app}",
                                color_rgb=hl_color,
                                exclude_from_capture=True,
                                on_log=log_line,
                            )
                        else:
                            active_hl["h"] = start_display_highlight(
                                display,
                                label=f"FREEFALL {mode_tag} • {display.short_label()}",
                                color_rgb=hl_color,
                                exclude_from_capture=True,
                                on_log=log_line,
                            )
                    else:
                        active_hl["h"] = start_display_highlight(
                            display,
                            label=f"FREEFALL {mode_tag} • {display.short_label()}",
                            color_rgb=hl_color,
                            exclude_from_capture=True,
                            on_log=log_line,
                        )

                capturer = Capturer(
                    cap_backend, display, clock, ring, fps=cfg.fps, max_edge=cfg.max_edge, jpeg_quality=cfg.jpeg_quality
                )
                capturer.start()

                provider = get_provider(cfg.model or ("fake:demo" if fake else ""), cfg)
                decider = get_decider(cfg.decider, cfg)

                async def tk_fallback_confirm(cmd, verdict, target) -> bool:
                    ans_q: queue.Queue[bool] = queue.Queue()
                    ui_queue.put(("confirm", (cmd, verdict, target, ans_q)))
                    return await asyncio.to_thread(ans_q.get)

                async def gui_confirm(cmd, verdict) -> bool:
                    stop_confirm_highlight()
                    return await confirm_nonactivating(
                        cmd,
                        verdict,
                        ring.newest(),
                        display=display,
                        monitor=monitor,
                        killswitch=ks,
                        fallback_confirm=tk_fallback_confirm,
                        on_log=log_line,
                    )

                gate = SafetyGate(
                    decider,
                    threshold=cfg.risk_threshold,
                    timeout_s=cfg.risk_timeout_s,
                    mode=cfg.risk_check,
                    live=live,
                    confirmations=cfg.confirmations,
                    confirm=gui_confirm,
                    platform="windows",
                    fast_path=cfg.risk_fast_path,
                )
                if live and sys.platform == "win32" and not fake:
                    monitor = UserInputMonitor(ks).start()
                backend = make_input_backend(live=live and not fake and sys.platform == "win32")
                executor = Executor(backend, clock, ks, live=live, allow_open_links=cfg.allow_open_links)
                if monitor is not None:
                    executor.user_event_count = lambda: monitor.user_events

                bcfg = BrainConfig(
                    max_turns=cfg.turns_for("drive" if live else "dry-run"),
                    max_seconds=cfg.max_seconds,
                    max_tokens=cfg.max_tokens,
                    frames_per_turn=cfg.frames_per_turn,
                    app_response_timeout_s=cfg.app_response_timeout_s,
                    dry_run=not live,
                    guide=guide,
                    coordinate_space=cfg.coordinate_space,
                    language=cfg.stt_language,
                    platform="windows",
                    app_client=True,
                )
                app_notes = AppNotes.in_data_dir(cfg.resolved_data_dir()) if cfg.app_notes else None
                ocr_ready = winrt_ocr_available() if (sys.platform == "win32" and not fake) else False
                if sys.platform == "win32" and not fake and cfg.ocr_grounding and not ocr_ready:
                    log_line("[ocr] winrt packages not found in this Python environment (using coordinate mode).")
                use_elements = (sys.platform == "win32" and not fake) and (
                    bool(target_app) or (cfg.ocr_grounding and ocr_ready)
                )
                elements_store = ElementStore() if use_elements else None

                async def refresh_turn_elements(frame):
                    try:
                        return await build_turn_element_table(
                            frame,
                            cap_backend=cap_backend,
                            display=display,
                            target_app=target_app,
                            ocr_enabled=cfg.ocr_grounding,
                            language=cfg.stt_language,
                            max_elements=cfg.ocr_max_elements,
                            on_log=log_line,
                        )
                    except Exception as exc:
                        log_line(f"[ocr] error: {exc}")
                        return None

                brain = Brain(
                    provider=provider,
                    decider=decider,
                    ring=ring,
                    executor=executor,
                    gate=gate,
                    clock=clock,
                    telemetry=recorder,
                    tasks=tasks,
                    killswitch=ks,
                    config=bcfg,
                    printer=log_line,
                    elements=elements_store,
                    refresh_elements=refresh_turn_elements if use_elements else None,
                    app_notes=app_notes,
                    front_app=make_front_app(),
                )
                res = asyncio.run(brain.run(task_text))
                log_line(f"Result: {res.status} — {res.summary or res.error or ''}")
            except Exception as exc:
                log_line(f"Error: {exc}")
            finally:
                stop_confirm_highlight()
                stop_active_highlight()
                if monitor is not None:
                    monitor.stop()
                if capturer is not None:
                    capturer.stop()
                tasks.close()
                recorder.close()
                active_ks["ks"] = None
                ui_queue.put(("status", "Idle"))

        threading.Thread(target=worker, name="freefall-gui-task", daemon=True).start()

    def stop_task() -> None:
        ks = active_ks["ks"]
        if ks is not None:
            ks.trigger("Stopped from GUI")
            log_line("Stop requested.")

    def toggle_ptt() -> None:
        if ptt_state["active"]:
            ptt_state["active"] = False
            if ptt_state["stop"] is not None:
                ptt_state["stop"].set()
            ptt_btn.configure(text="Talk (Local Whisper)")
            return

        if sys.platform != "win32":
            messagebox.showinfo("Faster-Whisper Voice", "Live WinMM microphone requires Windows. Use CLI --voice-file on other OSes.")
            return

        ptt_state["active"] = True
        ptt_state["frames"] = []
        stop_ev = threading.Event()
        ptt_state["stop"] = stop_ev
        ptt_btn.configure(text="Stop Talking...")
        status_var.set("Listening (local Faster-Whisper)...")

        def ptt_worker() -> None:
            async def capture_and_transcribe() -> None:
                pcm_buf = bytearray()
                try:
                    async for chunk, rate in mic_chunks(rate=16000, chunk_ms=30):
                        pcm_buf.extend(chunk)
                        if stop_ev.is_set():
                            break
                    pcm = bytes(pcm_buf)
                    if not heard_speech(pcm, 16000):
                        log_line("Voice: silence only.")
                        return
                    stt = make_stt(load_config(config_path))
                    text = clean_transcript(await stt.transcribe(pcm, 16000))
                    if text:
                        log_line(f"Heard: {text}")
                        ui_queue.put(("run_voice", text))
                    else:
                        log_line("Voice: no speech recognized.")
                except Exception as exc:
                    log_line(f"Voice error: {exc}")
                finally:
                    ptt_state["active"] = False
                    ui_queue.put(("ptt_reset", None))
                    ui_queue.put(("status", "Idle"))

            asyncio.run(capture_and_transcribe())

        threading.Thread(target=ptt_worker, name="freefall-gui-ptt", daemon=True).start()

    ask_entry.bind("<Return>", lambda _e: run_task_text(ask_var.get()))
    ttk.Button(ask_frame, text="Run", command=lambda: run_task_text(ask_var.get())).pack(side="left", padx=(0, 4))
    ptt_btn = ttk.Button(ask_frame, text="Talk (Local Whisper)", command=toggle_ptt)
    ptt_btn.pack(side="left", padx=(0, 4))
    ttk.Button(ask_frame, text="Stop", command=stop_task).pack(side="left")

    # ---- Output log
    log_frame = ttk.Frame(root, padding=(10, 0, 10, 10))
    log_frame.pack(fill="both", expand=True)
    log_box = tk.Text(log_frame, wrap="word", state="disabled", font=("Consolas", 9), bg="#141820", fg="#e5e9f0")
    scroll = ttk.Scrollbar(log_frame, orient="vertical", command=log_box.yview)
    log_box.configure(yscrollcommand=scroll.set)
    log_box.pack(side="left", fill="both", expand=True)
    scroll.pack(side="right", fill="y")

    def open_settings() -> None:
        nonlocal cfg
        cfg = load_config(config_path)
        win = tk.Toplevel(root)
        win.title("Freefall Settings — BYOK, Proxy & Faster-Whisper")
        win.geometry("560x660")
        frm = ttk.Frame(win, padding=12)
        frm.pack(fill="both", expand=True)

        models_found = [m["name"] for m in discover_local_models(cfg.resolved_models_dir())]
        entries: dict[str, tk.Variable] = {
            "base_url": tk.StringVar(value=cfg.base_url),
            "model": tk.StringVar(value=cfg.model),
            "api_key_env": tk.StringVar(value=cfg.api_key_env),
            "api_key": tk.StringVar(value=cfg.api_key),
            "coordinate_space": tk.StringVar(value=cfg.coordinate_space or "auto"),
            "max_edge": tk.StringVar(value=str(cfg.max_edge)),
            "proxy_http": tk.StringVar(value=str(cfg.proxy.get("http") or "")),
            "proxy_https": tk.StringVar(value=str(cfg.proxy.get("https") or "")),
            "no_proxy": tk.StringVar(value=str(cfg.proxy.get("no_proxy") or "127.0.0.1,localhost,::1")),
            "verify_ssl": tk.BooleanVar(value=cfg.verify_ssl),
            "ca_bundle": tk.StringVar(value=cfg.ca_bundle),
            "models_dir": tk.StringVar(value=str(cfg.resolved_models_dir())),
            "whisper_model": tk.StringVar(value=cfg.whisper_model),
            "stt_language": tk.StringVar(value=cfg.stt_language),
            "confirmations": tk.BooleanVar(value=cfg.confirmations),
            "highlight_active_screen": tk.BooleanVar(value=cfg.highlight_active_screen),
            "ocr_grounding": tk.BooleanVar(value=cfg.ocr_grounding),
        }

        rows = [
            ("Model Base URL (OpenAI /v1):", "base_url", False),
            ("Model ID:", "model", False),
            ("API Key Env Var:", "api_key_env", False),
            ("API Key (optional inline):", "api_key", True),
            ("Max Screenshot Edge (px):", "max_edge", False),
            ("HTTP Proxy URL:", "proxy_http", False),
            ("HTTPS Proxy URL:", "proxy_https", False),
            ("No Proxy Hosts:", "no_proxy", False),
            ("CA Bundle Path (optional):", "ca_bundle", False),
            ("Faster-Whisper Models Dir:", "models_dir", False),
            ("Whisper Language (e.g. en, es):", "stt_language", False),
        ]
        for r_idx, (label, key, masked) in enumerate(rows):
            ttk.Label(frm, text=label).grid(row=r_idx, column=0, sticky="w", pady=3)
            ent = ttk.Entry(frm, textvariable=entries[key], width=40, show="*" if masked else "")
            ent.grid(row=r_idx, column=1, sticky="ew", padx=(8, 0), pady=3)

        r = len(rows)
        ttk.Label(frm, text="Coordinate Space:").grid(row=r, column=0, sticky="w", pady=3)
        cbox = ttk.Combobox(
            frm,
            textvariable=entries["coordinate_space"],
            values=("auto", "norm1000", "pixels"),
            width=37,
            state="readonly",
        )
        cbox.grid(row=r, column=1, sticky="ew", padx=(8, 0), pady=3)

        r += 1
        ttk.Label(frm, text="Faster-Whisper Model:").grid(row=r, column=0, sticky="w", pady=3)
        wbox = ttk.Combobox(frm, textvariable=entries["whisper_model"], values=["auto", *models_found], width=37)
        wbox.grid(row=r, column=1, sticky="ew", padx=(8, 0), pady=3)

        r += 1
        ttk.Checkbutton(frm, text="Verify TLS/SSL certificates", variable=entries["verify_ssl"]).grid(
            row=r, column=1, sticky="w", padx=(8, 0), pady=4
        )
        r += 1
        ttk.Checkbutton(frm, text="Ask confirmation before risky actions", variable=entries["confirmations"]).grid(
            row=r, column=1, sticky="w", padx=(8, 0), pady=4
        )
        r += 1
        ttk.Checkbutton(
            frm,
            text="Highlight active screen border while running",
            variable=entries["highlight_active_screen"],
        ).grid(row=r, column=1, sticky="w", padx=(8, 0), pady=4)
        r += 1
        ttk.Checkbutton(
            frm,
            text="Use local Windows OCR (#N click grounding)",
            variable=entries["ocr_grounding"],
        ).grid(row=r, column=1, sticky="w", padx=(8, 0), pady=4)
        frm.columnconfigure(1, weight=1)

        def save_settings() -> None:
            try:
                raw_edge = int(entries["max_edge"].get().strip())
                max_edge_val = max(640, min(3840, raw_edge))
            except (TypeError, ValueError):
                max_edge_val = cfg.max_edge
            updates = {
                "base_url": entries["base_url"].get().strip(),
                "model": entries["model"].get().strip(),
                "api_key_env": entries["api_key_env"].get().strip() or "FREEFALL_API_KEY",
                "api_key": entries["api_key"].get().strip(),
                "coordinate_space": entries["coordinate_space"].get().strip() or "auto",
                "max_edge": max_edge_val,
                "proxy": {
                    "http": entries["proxy_http"].get().strip() or None,
                    "https": entries["proxy_https"].get().strip() or None,
                    "no_proxy": entries["no_proxy"].get().strip() or "127.0.0.1,localhost,::1",
                },
                "verify_ssl": bool(entries["verify_ssl"].get()),
                "ca_bundle": entries["ca_bundle"].get().strip(),
                "models_dir": entries["models_dir"].get().strip(),
                "whisper_model": entries["whisper_model"].get().strip() or "auto",
                "stt_language": entries["stt_language"].get().strip(),
                "confirmations": bool(entries["confirmations"].get()),
                "highlight_active_screen": bool(entries["highlight_active_screen"].get()),
                "ocr_grounding": bool(entries["ocr_grounding"].get()),
            }
            path = save_config_file(resolve_save_config_path(config_path), updates)
            log_line(f"Saved settings to {path}")
            win.destroy()

        btn_row = ttk.Frame(frm)
        btn_row.grid(row=r + 1, column=0, columnspan=2, pady=(12, 0), sticky="e")
        ttk.Button(btn_row, text="Cancel", command=win.destroy).pack(side="left", padx=4)
        ttk.Button(btn_row, text="Save", command=save_settings).pack(side="left")

    def poll_ui() -> None:
        while True:
            try:
                kind, payload = ui_queue.get_nowait()
            except queue.Empty:
                break
            if kind == "log":
                log_box.configure(state="normal")
                log_box.insert("end", str(payload) + "\n")
                log_box.see("end")
                log_box.configure(state="disabled")
            elif kind == "status":
                status_var.set(str(payload))
                if str(payload) == "Idle":
                    ask_entry.configure(state="normal")
            elif kind == "ptt_reset":
                ptt_btn.configure(text="Talk (Local Whisper)")
            elif kind == "run_voice":
                ask_var.set(str(payload))
                run_task_text(str(payload))
            elif kind == "confirm":
                cmd, verdict, target, ans_q = payload
                target_line = (
                    f"\nTarget on screen: ({target['x']}, {target['y']}) — highlighted on screen"
                    if target is not None
                    else ""
                )
                ok = messagebox.askyesno(
                    "Confirm Action",
                    f"Command: {cmd.raw}{target_line}\nReason: {verdict.reason}\n\nAllow Freefall to execute this?",
                )
                ans_q.put(bool(ok))
        if not stop_flag.is_set():
            root.after(50, poll_ui)

    def on_close() -> None:
        stop_flag.set()
        stop_confirm_highlight()
        stop_preview_highlight()
        stop_active_highlight()
        if active_ks["ks"] is not None:
            active_ks["ks"].trigger("GUI closed")
        overlay.close()
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", on_close)
    root.after(50, poll_ui)
    root.mainloop()
    return 0
