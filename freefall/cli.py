"""freefall CLI: run | gui | doctor | config | models | stt | notes | mcp | replay"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

from . import __version__, instant
from ._win32 import ensure_dpi_aware
from .act.backend import make_input_backend
from .act.executor import Executor
from .act.focus import find_windows_for_app, get_foreground_hwnd, make_front_app, restore_window_focus
from .act.interrupt import UserInputMonitor
from .app_notes import AppNotes
from .audio.faster_whisper_stt import discover_local_models, resolve_model_path
from .audio.sources import mic_chunks, read_wav, wav_chunks
from .audio.stt import make_stt, normalize_language
from .audio.utterance import is_stop
from .audio.voice import VoicePipeline
from .brain import Brain, BrainConfig, timing_table
from .capture.capturer import Capturer
from .capture.displays_win import fake_displays, list_displays, pick_display, resolve_display
from .capture.gdi_win import make_backend
from .capture.highlight_win import (
    DRY_RUN_COLOR,
    GUIDE_COLOR,
    LIVE_COLOR,
    PREVIEW_COLOR,
    ScreenHighlightHandle,
    confirm_with_target_highlight,
    resolve_command_target,
    start_display_highlight,
    start_rect_highlight,
)
from .capture.ocr_win import build_turn_element_table, winrt_ocr_available
from .capture.ring import FrameRing
from .clock import ActionTiming, SessionClock
from .config import (
    Config,
    ConfigError,
    get_config_paths,
    load_config,
    resolve_endpoint,
    save_global_config,
    save_project_config,
    save_selected_display,
)
from .decide import get_decider
from .elements import ElementStore
from .providers import get_provider
from .providers.base import Message
from .providers.openai_connector import list_remote_models
from .recorder import SessionRecorder, iter_run
from .safety.egress import allowed_origins
from .safety.gate import SafetyGate, terminal_confirm
from .safety.killswitch import KillSwitch
from .tasks import TaskStore
from .types import DisplayGeometry


def _build_overrides(args: argparse.Namespace) -> dict[str, Any]:
    ov: dict[str, Any] = {}
    for attr, key in (
        ("model", "model"),
        ("base_url", "base_url"),
        ("api_key", "api_key"),
        ("api_key_env", "api_key_env"),
        ("ca_bundle", "ca_bundle"),
        ("decider", "decider"),
        ("stt", "stt"),
        ("whisper_model", "whisper_model"),
        ("models_dir", "models_dir"),
        ("stt_language", "stt_language"),
        ("max_turns", "max_turns"),
        ("fps", "fps"),
        ("display", "display"),
    ):
        val = getattr(args, attr, None)
        if val is not None:
            ov[key] = val
    if getattr(args, "display", None) is not None:
        ov["display_uid"] = ""
    if getattr(args, "no_highlight", False):
        ov["highlight_active_screen"] = False
    if getattr(args, "no_ocr", False):
        ov["ocr_grounding"] = False
    if getattr(args, "insecure", False):
        ov["verify_ssl"] = False
    if getattr(args, "record", False):
        ov["record_sessions"] = True
    proxy_url = getattr(args, "proxy", None)
    no_proxy = getattr(args, "no_proxy", None)
    if proxy_url is not None or no_proxy is not None:
        p: dict[str, Any] = {}
        if proxy_url is not None:
            p["http"] = proxy_url or None
            p["https"] = proxy_url or None
        if no_proxy is not None:
            p["no_proxy"] = no_proxy
        ov["proxy"] = p
    return ov


def _load_cfg_from_args(args: argparse.Namespace) -> Config:
    cfg = load_config(getattr(args, "config", None), _build_overrides(args))
    if cfg.stt_language:
        cfg.stt_language = normalize_language(cfg.stt_language)
    return cfg


def _try_instant(
    text: str,
    *,
    frame,
    executor: Executor,
    gate: SafetyGate,
    last_scroll: tuple[float, int, int] | None,
    front_app_name: str | None,
) -> tuple[bool, tuple[float, int, int] | None]:
    intent = instant.match(
        text,
        last_scroll=last_scroll,
        now=time.monotonic(),
        platform="windows",
        app=front_app_name,
    )
    if intent is None:
        return False, last_scroll
    lines = instant.plan(intent, frame.width, frame.height)

    async def _exec_instant() -> tuple[bool, tuple[float, int, int] | None]:
        from .commands import parse_line

        new_scroll = last_scroll
        for line in lines:
            parsed = parse_line(line, width=frame.width, height=frame.height)
            if not hasattr(parsed, "verb"):
                print(f"[instant] rejected: {getattr(parsed, 'reason', line)}")
                return True, new_scroll
            verdict = await gate.check(parsed, frame, context=f"Instant command: {text}")
            if verdict.action == "deny":
                print(f"[instant] denied: {parsed.raw} ({verdict.reason})")
                return True, new_scroll
            if verdict.action == "confirm":
                print(f"[instant] would ask: {parsed.raw} ({verdict.reason})")
            res = await executor.execute(parsed, frame)
            if res.error:
                print(f"[instant] error: {res.error}")
            else:
                mode_tag = "live" if executor.live else "dry-run"
                print(f"[instant] {mode_tag}: {parsed.raw}")
                if parsed.verb == "scroll":
                    new_scroll = (time.monotonic(), parsed.args["dx"], parsed.args["dy"])
        return True, new_scroll

    return asyncio.run(_exec_instant())


async def _run_once(
    task: str,
    *,
    cfg: Config,
    live: bool,
    guide: bool,
    fake: bool,
    target_app: str | None,
) -> int:
    clock = SessionClock()
    killswitch = KillSwitch()
    ring = FrameRing(size=cfg.ring_size)
    if fake or sys.platform != "win32":
        if not fake and sys.platform != "win32":
            print("Note: non-Windows OS detected; using synthetic screen & dry-run backend.", file=sys.stderr)
            live = False
        display = resolve_display(fake_displays(), cfg.display, cfg.display_uid)
        cap_backend = make_backend(fake=True)
    else:
        display = pick_display(cfg.display, cfg.display_uid)
        cap_backend = make_backend(target_app=target_app, fake=False)

    use_elements = (sys.platform == "win32" and not fake) and (
        bool(target_app) or (cfg.ocr_grounding and winrt_ocr_available())
    )
    elements_store = ElementStore() if use_elements else None
    active_highlight: ScreenHighlightHandle | None = None
    if cfg.highlight_active_screen:
        mode_tag = "LIVE" if live else ("GUIDE" if guide else "DRY-RUN")
        hl_color = LIVE_COLOR if live else (GUIDE_COLOR if guide else DRY_RUN_COLOR)
        if target_app and sys.platform == "win32" and not fake:
            wins = find_windows_for_app(target_app)
            if wins:
                wx, wy, ww, wh = wins[0]["rect"]
                active_highlight = start_rect_highlight(
                    wx,
                    wy,
                    ww,
                    wh,
                    label=f"FREEFALL {mode_tag} • {target_app}",
                    color_rgb=hl_color,
                    exclude_from_capture=True,
                )
            else:
                active_highlight = start_display_highlight(
                    display,
                    label=f"FREEFALL {mode_tag} • {display.short_label()}",
                    color_rgb=hl_color,
                    exclude_from_capture=True,
                )
        else:
            active_highlight = start_display_highlight(
                display,
                label=f"FREEFALL {mode_tag} • {display.short_label()}",
                color_rgb=hl_color,
                exclude_from_capture=True,
            )

    capturer = Capturer(
        cap_backend,
        display,
        clock,
        ring,
        fps=cfg.fps,
        max_edge=cfg.max_edge,
        jpeg_quality=cfg.jpeg_quality,
    )
    capturer.start()
    monitor = None
    tasks = TaskStore(":memory:")
    recorder = SessionRecorder(Path(cfg.runs_dir), clock, enabled=cfg.record_sessions)
    try:
        first = await ring.wait_first(timeout=5.0)
        if first is None:
            print("error: no screen frame captured", file=sys.stderr)
            return 2

        decider = get_decider(cfg.decider, cfg)

        async def cli_confirm(cmd, verdict) -> bool:
            latest = ring.newest()
            target = resolve_command_target(cmd, latest)
            if target is not None:
                print(f"[confirm-target] highlighting ({target['x']}, {target['y']}) on screen for {cmd.raw}")
            prev_hwnd = get_foreground_hwnd() if sys.platform == "win32" else None
            if monitor is not None:
                monitor.pause()
            ok = False
            try:
                ok = await confirm_with_target_highlight(cmd, verdict, latest, terminal_confirm)
                return ok
            finally:
                if ok and prev_hwnd and sys.platform == "win32":
                    await asyncio.to_thread(restore_window_focus, prev_hwnd, own_pid=os.getpid(), settle_s=0.08)
                if monitor is not None:
                    monitor.resume(grace_s=0.25)

        gate = SafetyGate(
            decider,
            threshold=cfg.risk_threshold,
            timeout_s=cfg.risk_timeout_s,
            mode=cfg.risk_check,
            live=live,
            confirmations=cfg.confirmations,
            confirm=cli_confirm if live else None,
            platform="windows",
            fast_path=cfg.risk_fast_path,
        )
        backend = make_input_backend(live=live and not fake and sys.platform == "win32")
        executor = Executor(backend, clock, killswitch, live=live, allow_open_links=cfg.allow_open_links)

        # Check instant command first (0 model calls, works without API key or base_url)
        front_app = make_front_app()
        front_name = None
        if target_app:
            front_name = target_app
        elif front_app is not None:
            pid = front_app.front_pid()
            if pid:
                front_name = front_app.app_name(pid)
        intent = instant.match(task, now=time.monotonic(), platform="windows", app=front_name)
        if intent is not None and not guide:
            from .commands import parse_line

            lines = instant.plan(intent, first.width, first.height)
            for line in lines:
                parsed = parse_line(line, width=first.width, height=first.height)
                if not hasattr(parsed, "verb"):
                    print(f"[instant] rejected: {getattr(parsed, 'reason', line)}")
                    return 2
                verdict = await gate.check(parsed, first, context=f"Instant command: {task}")
                if verdict.action == "deny":
                    print(f"[instant] denied: {parsed.raw} ({verdict.reason})")
                    return 2
                if verdict.action == "confirm":
                    print(f"[instant] would ask: {parsed.raw} ({verdict.reason})")
                res = await executor.execute(parsed, first)
                if res.error:
                    print(f"[instant] error: {res.error}", file=sys.stderr)
                    return 2
                print(f"[instant] {'live' if live else 'dry-run'}: {parsed.raw}")
            return 0

        model_spec = cfg.model or ("fake:demo" if fake else "")
        if not model_spec:
            print(
                "No model configured. Pass --model and --base-url, run `freefall config init`, or pass --fake.",
                file=sys.stderr,
            )
            return 2

        provider = get_provider(model_spec, cfg)
        if live and sys.platform == "win32" and not fake:
            monitor = UserInputMonitor(killswitch).start()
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
                    on_log=print,
                )
            except Exception as exc:
                print(f"[ocr] error: {exc}")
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
            killswitch=killswitch,
            config=bcfg,
            elements=elements_store,
            refresh_elements=refresh_turn_elements if use_elements else None,
            app_notes=app_notes,
            front_app=front_app,
            user_idle=monitor.idle_for if monitor is not None else None,
        )
        result = await brain.run(task)
        print(f"\n[{result.status}] {result.summary or result.error or ''}".strip())
        if result.timings:
            print("\n" + timing_table(result.timings))
        return 0 if result.status in ("done", "asked") else 1
    finally:
        if active_highlight is not None:
            active_highlight.stop()
        if monitor is not None:
            monitor.stop()
        capturer.stop()
        tasks.close()
        recorder.close()


def _cmd_run(args: argparse.Namespace) -> int:
    try:
        cfg = _load_cfg_from_args(args)
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2

    live = bool(args.live and not args.dry_run and not args.guide)
    guide = bool(args.guide)
    if live and not args.yes and not args.fake:
        ans = input("Live mode will control mouse/keyboard on Windows (Esc twice stops). Continue? [y/N] ")
        if ans.strip().lower() not in ("y", "yes"):
            print("Cancelled.")
            return 0

    if args.text:
        return asyncio.run(
            _run_once(args.text, cfg=cfg, live=live, guide=guide, fake=args.fake, target_app=args.target_app)
        )

    if args.voice_file:
        return asyncio.run(
            _run_voice(
                wav_chunks(args.voice_file, realtime=False),
                cfg=cfg,
                live=live,
                guide=guide,
                fake=args.fake,
                target_app=args.target_app,
                once=True,
            )
        )

    if args.voice:
        return asyncio.run(
            _run_voice(
                mic_chunks(),
                cfg=cfg,
                live=live,
                guide=guide,
                fake=args.fake,
                target_app=args.target_app,
                once=False,
            )
        )

    if args.interactive:
        print("Freefall interactive mode (type 'exit' or Ctrl+C to quit).")
        while True:
            try:
                line = input("freefall> ").strip()
            except (EOFError, KeyboardInterrupt):
                print()
                return 0
            if not line:
                continue
            if line.lower() in ("exit", "quit"):
                return 0
            asyncio.run(
                _run_once(line, cfg=cfg, live=live, guide=guide, fake=args.fake, target_app=args.target_app)
            )

    print("Specify --text, --interactive, --voice, or --voice-file.", file=sys.stderr)
    return 2


async def _run_voice(
    chunks,
    *,
    cfg: Config,
    live: bool,
    guide: bool,
    fake: bool,
    target_app: str | None,
    once: bool,
) -> int:
    stt = make_stt(cfg)
    decider = get_decider(cfg.decider, cfg)
    accepted = 0

    async def on_final(text: str) -> None:
        nonlocal accepted
        if is_stop(text):
            print(f"[voice] stop word heard: {text!r}")
            return
        accepted += 1
        print(f"[voice] heard: {text}")
        await _run_once(text, cfg=cfg, live=live, guide=guide, fake=fake, target_app=target_app)

    pipeline = VoicePipeline(
        stt=stt,
        decider=decider,
        partial_every_s=cfg.partial_every_s,
        early=False if once else (cfg.stt_early != "off"),
        on_final=on_final,
    )
    await pipeline.run(chunks)
    if accepted > 0:
        return 0
    if pipeline.stt_failures or pipeline.had_final_decision_failure:
        print(f"voice error: {pipeline.stt_failures or ['decision failed']}", file=sys.stderr)
        return 3
    return 1


def _cmd_config(args: argparse.Namespace) -> int:
    action = getattr(args, "config_action", "show")
    if action == "paths":
        print("Config search order (lowest to highest precedence):")
        for p in get_config_paths():
            try:
                mark = "[exists]" if p.is_file() else "[missing]"
            except OSError:
                mark = "[inaccessible]"
            print(f"  {mark} {p}")
        cfg = load_config(getattr(args, "config", None))
        print(f"Data dir:   {cfg.resolved_data_dir()}")
        print(f"Models dir: {cfg.resolved_models_dir()}")
        return 0

    if action == "show":
        cfg = _load_cfg_from_args(args)
        print(json.dumps(cfg.public_dict(), indent=2))
        return 0

    if action == "init":
        print("Freefall BYOK + Proxy + Offline Faster-Whisper Setup")
        base_url = input("OpenAI-compatible base URL (e.g. https://your-server/v1): ").strip()
        model = input("Default vision model ID (e.g. qwen2.5-vl-7b): ").strip()
        api_key_env = input("API key environment variable name [FREEFALL_API_KEY]: ").strip() or "FREEFALL_API_KEY"
        proxy_url = input("HTTP/HTTPS proxy URL (leave empty for direct): ").strip()
        models_dir = input("Faster-Whisper models folder [./models]: ").strip() or "./models"
        whisper_model = input("Faster-Whisper model folder name [auto]: ").strip() or "auto"
        updates: dict[str, Any] = {
            "base_url": base_url,
            "model": model,
            "api_key_env": api_key_env,
            "models_dir": models_dir,
            "whisper_model": whisper_model,
            "stt": "faster-whisper",
            "decider": "local",
            "record_sessions": False,
        }
        if proxy_url:
            updates["proxy"] = {"http": proxy_url, "https": proxy_url, "no_proxy": "127.0.0.1,localhost,::1"}
        path = save_global_config(updates) if args.use_global else save_project_config(".", updates)
        print(f"Saved configuration to {path}")
        return 0

    if action == "set":
        key = args.key.strip().replace("-", "_")
        raw_val = args.value
        val: Any = raw_val
        if raw_val.lower() in ("true", "false"):
            val = raw_val.lower() == "true"
        elif key in ("http_proxy", "https_proxy", "proxy"):
            if key == "proxy":
                updates = {"proxy": {"http": raw_val or None, "https": raw_val or None}}
            elif key == "http_proxy":
                updates = {"proxy": {"http": raw_val or None}}
            else:
                updates = {"proxy": {"https": raw_val or None}}
            path = save_global_config(updates) if args.use_global else save_project_config(".", updates)
            print(f"Updated proxy in {path}")
            return 0
        elif key == "no_proxy":
            updates = {"proxy": {"no_proxy": raw_val}}
            path = save_global_config(updates) if args.use_global else save_project_config(".", updates)
            print(f"Updated proxy.no_proxy in {path}")
            return 0
        path = save_global_config({key: val}) if args.use_global else save_project_config(".", {key: val})
        print(f"Set {key} in {path}")
        return 0

    return 2


def _cmd_models(args: argparse.Namespace) -> int:
    cfg = _load_cfg_from_args(args)
    try:
        items = list_remote_models(cfg)
    except Exception as exc:
        print(f"Failed to query models: {exc}", file=sys.stderr)
        return 1
    if not items:
        print("No models returned by endpoint.")
        return 0
    for item in items:
        owner = f" ({item['owned_by']})" if item.get("owned_by") else ""
        print(f"- {item['id']}{owner}")
    return 0


def _cmd_stt(args: argparse.Namespace) -> int:
    cfg = _load_cfg_from_args(args)
    models_dir = cfg.resolved_models_dir()
    action = getattr(args, "stt_action", "list")

    if action == "list":
        found = discover_local_models(models_dir)
        print(f"Models directory: {models_dir}")
        if not found:
            print("No local Faster-Whisper models found (expecting subfolders with model.bin).")
            return 0
        for m in found:
            print(f"- {m['name']}  ({m['path']})")
        return 0

    if action == "check":
        try:
            path = resolve_model_path(models_dir, cfg.whisper_model)
            print(f"ok: resolved local model {path}")
        except Exception as exc:
            print(f"missing: {exc}", file=sys.stderr)
            return 1
        try:
            import faster_whisper  # noqa: F401

            print("ok: faster_whisper package is installed")
        except ImportError:
            print("missing: faster_whisper package is not installed", file=sys.stderr)
            return 1
        return 0

    if action == "test":
        wav_path = Path(args.wav_path)
        if not wav_path.is_file():
            print(f"WAV file not found: {wav_path}", file=sys.stderr)
            return 2
        pcm, rate = read_wav(wav_path)
        stt = make_stt(cfg)
        t0 = time.perf_counter()
        text = asyncio.run(stt.transcribe(pcm, rate))
        ms = (time.perf_counter() - t0) * 1000
        print(f"[{ms:.0f} ms] {text}")
        return 0

    return 2


def _cmd_doctor(args: argparse.Namespace) -> int:
    cfg = _load_cfg_from_args(args)
    print(f"Freefall Python v{__version__} (platform={sys.platform}, python={sys.version.split()[0]})")

    # 1. Core packages
    for mod in ("PIL", "faster_whisper", "tkinter"):
        try:
            __import__(mod)
            print(f"  [ok]   package {mod}")
        except ImportError:
            print(f"  [miss] package {mod}")

    # 2. Windows OS capabilities
    if sys.platform == "win32":
        try:
            dpi_mode = ensure_dpi_aware()
            if dpi_mode in ("per_monitor_v2", "per_monitor"):
                print(f"  [ok]   dpi awareness: {dpi_mode}")
            else:
                print(f"  [warn] dpi awareness: {dpi_mode} (scaled monitors may offset coordinates)")
        except Exception as exc:
            print(f"  [warn] dpi awareness check failed: {exc}")
        try:
            displays = list_displays()
            print(f"  [ok]   displays: {len(displays)} monitor(s)")
            try:
                selected = resolve_display(displays, cfg.display, cfg.display_uid)
                selected_id = selected.display_id
            except Exception:
                selected_id = None
            for d in displays:
                mark = " [selected]" if d.display_id == selected_id else ""
                uid = f" uid={d.hardware_id}" if d.hardware_id else ""
                print(f"         - {d.short_label()} at ({int(d.x)},{int(d.y)}){uid}{mark}")
        except Exception as exc:
            print(f"  [err]  displays: {exc}")
        from .audio.mic_win import probe_default_mic

        ok, msg = probe_default_mic()
        print(f"  [{'ok' if ok else 'warn'}] mic: {msg}")
        if winrt_ocr_available():
            print("  [ok]   windows ocr: winrt ready")
        else:
            print("  [info] windows ocr: winrt not installed (optional)")
    else:
        print("  [info] non-Windows OS: GDI capture, SendInput, and WinMM mic activate on Windows")

    # 3. Local Faster-Whisper models
    models_dir = cfg.resolved_models_dir()
    found = discover_local_models(models_dir)
    if found:
        print(f"  [ok]   models/: {len(found)} local Faster-Whisper model(s) in {models_dir}")
    else:
        print(f"  [warn] models/: no local Faster-Whisper models found in {models_dir} (see models/README.md)")

    # 4. BYOK OpenAI & Proxy & Egress
    ep = resolve_endpoint(cfg)
    print(f"  [info] endpoint base_url: {ep['base_url'] or '(not configured)'}")
    print(f"  [info] endpoint model:    {ep['model'] or '(not configured)'}")
    print(f"  [info] api_key present:   {'yes' if ep['api_key'] else 'no'}")
    print(f"  [info] proxy:             {ep['proxies'] or 'none (direct)'}")
    print(f"  [info] allowed origins:   {sorted(allowed_origins(cfg)) or '[]'}")
    print(f"  [info] telemetry/record:  zero remote telemetry; local recording={'on' if cfg.record_sessions else 'off'}")

    if args.ping:
        if not ep["base_url"] or not ep["model"]:
            print("  [fail] --ping requires base_url and model to be configured", file=sys.stderr)
            return 1
        provider = get_provider(cfg.model, cfg)

        async def _do_ping() -> str:
            chunks = [c async for c in provider.stream([Message("user", "Reply with the single word: ok")], max_tokens=20)]
            return "".join(chunks).strip()

        try:
            reply = asyncio.run(_do_ping())
            print(f"  [ok]   ping reply: {reply!r}")
        except Exception as exc:
            print(f"  [fail] ping failed: {exc}", file=sys.stderr)
            return 1
    return 0


def _cmd_notes(args: argparse.Namespace) -> int:
    cfg = _load_cfg_from_args(args)
    notes = AppNotes.in_data_dir(cfg.resolved_data_dir())
    action = getattr(args, "notes_action", "list")
    if action == "list":
        data = notes.all()
        if not data:
            print("No per-app notes saved.")
            return 0
        for app, lines in data.items():
            print(f"{app}:")
            for ln in lines:
                print(f"  - {ln}")
        return 0
    if action == "add":
        stored, _ = notes.add(args.app, args.note)
        print(f"Added note for {stored}")
        return 0
    if action == "remove":
        removed = notes.remove(args.app)
        print(f"Removed notes for {removed}" if removed else f"No notes for {args.app}")
        return 0
    if action == "clear":
        notes.clear()
        print("Cleared all per-app notes.")
        return 0
    return 2


def _cmd_replay(args: argparse.Namespace) -> int:
    timings: list[ActionTiming] = []
    for rec in iter_run(args.path):
        if rec.get("type") == "timing":
            timings.append(
                ActionTiming(
                    turn=int(rec["turn"]),
                    index=int(rec["index"]),
                    command=str(rec["command"]),
                    frame_t=rec.get("frame_t"),
                    request_t=rec.get("request_t"),
                    headers_t=rec.get("headers_t"),
                    line_start_t=rec.get("line_start_t"),
                    line_done_t=rec.get("line_done_t"),
                    dispatched_t=rec.get("dispatched_t"),
                    app_response_t=rec.get("app_response_t"),
                    feedback_t=rec.get("feedback_t"),
                )
            )
    if not timings:
        print("No timing events in log.")
        return 0
    print(timing_table(timings))
    return 0


def _available_displays(*, fake: bool = False) -> list[DisplayGeometry]:
    if not fake and sys.platform == "win32":
        return list_displays()
    return fake_displays()


def _cmd_displays(args: argparse.Namespace) -> int:
    fake = bool(getattr(args, "fake", False) or sys.platform != "win32")
    displays = _available_displays(fake=fake)
    if not displays:
        print("No displays detected.", file=sys.stderr)
        return 1

    action = getattr(args, "displays_action", None) or "list"
    if action == "list":
        cfg = load_config(getattr(args, "config", None))
        if cfg.display == 0 and not cfg.display_uid:
            selected_id = None
            print("Configured display: Auto (Follow Cursor)")
        else:
            try:
                selected = resolve_display(displays, cfg.display, cfg.display_uid)
                selected_id = selected.display_id
            except Exception:
                selected_id = None
        for d in displays:
            mark = " [selected]" if d.display_id == selected_id else ""
            uid = f" uid={d.hardware_id}" if d.hardware_id else ""
            print(f"  {d.display_id}: {d.short_label()} origin=({int(d.x)},{int(d.y)}){uid}{mark}")
        return 0

    if action == "highlight":
        target_id = getattr(args, "display_id", None)
        duration = max(0.05, float(getattr(args, "duration", 2.5)))
        if target_id is not None:
            try:
                chosen = [resolve_display(displays, target_id, "")]
            except RuntimeError as exc:
                print(f"error: {exc}", file=sys.stderr)
                return 2
        else:
            chosen = displays
        handles: list[ScreenHighlightHandle] = []
        try:
            for d in chosen:
                print(f"Highlighting {d.short_label()} ({duration:.1f}s)...")
                handles.append(
                    start_display_highlight(
                        d,
                        label=d.short_label(),
                        color_rgb=PREVIEW_COLOR,
                        exclude_from_capture=True,
                    )
                )
            time.sleep(duration)
        finally:
            for h in handles:
                h.stop()
        return 0

    if action == "select":
        target_id = getattr(args, "display_id", None)
        use_global = bool(getattr(args, "use_global", False))
        cfg_path = getattr(args, "config", None)
        if target_id is None:
            if not sys.stdin.isatty():
                print("Specify a display_id (e.g. `freefall displays select 1` or `0` for Auto).", file=sys.stderr)
                return 2
            print("Available monitors:")
            for d in displays:
                print(f"  {d.display_id}: {d.short_label()} at ({int(d.x)},{int(d.y)})")
            print("  0: Auto (Follow Cursor)")
            print("Tip: enter `h <N>` to highlight a screen before selecting.")
            while True:
                raw = input("Select screen number [0..N or h <N>]: ").strip()
                if not raw:
                    print("Cancelled.")
                    return 0
                if raw.lower().startswith("h "):
                    try:
                        hl_id = int(raw[2:].strip())
                        d = resolve_display(displays, hl_id, "")
                    except Exception as exc:
                        print(f"Invalid screen: {exc}")
                        continue
                    with start_display_highlight(d, label=f"Preview • {d.short_label()}", color_rgb=PREVIEW_COLOR):
                        print(f"Highlighting {d.short_label()} for 2.0s...")
                        time.sleep(2.0)
                    continue
                try:
                    target_id = int(raw)
                    break
                except ValueError:
                    print("Enter a valid integer or `h <N>`.")

        if target_id == 0:
            saved_path = save_selected_display(None, config_path=cfg_path, use_global=use_global)
            print(f"Saved screen selection: Auto (Follow Cursor) -> {saved_path}")
            return 0

        try:
            picked = resolve_display(displays, target_id, "")
        except RuntimeError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2

        saved_path = save_selected_display(picked, config_path=cfg_path, use_global=use_global)
        print(f"Saved screen selection: {picked.short_label()} (uid={picked.hardware_id}) -> {saved_path}")
        if sys.platform == "win32" and not fake:
            with start_display_highlight(picked, label=f"Selected • {picked.short_label()}", color_rgb=PREVIEW_COLOR):
                time.sleep(1.5)
        return 0

    return 2


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="freefall", description="Pure-Python BYOK Windows screen & voice agent")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = p.add_subparsers(dest="command")

    def add_common(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--config", help="Path to freefall.json[c] or freefall.toml")
        sp.add_argument("--model", help="Model ID or profile:model (or fake:demo)")
        sp.add_argument("--base-url", help="BYOK OpenAI-compatible base URL (e.g. https://host/v1)")
        sp.add_argument("--api-key", help="API key (prefer FREEFALL_API_KEY env var)")
        sp.add_argument("--api-key-env", help="Env var holding the API key")
        sp.add_argument("--proxy", help="HTTP/HTTPS proxy URL (e.g. http://user:pass@proxy:8080)")
        sp.add_argument("--no-proxy", help="Comma-separated hosts bypassing proxy")
        sp.add_argument("--insecure", action="store_true", help="Disable TLS certificate verification")
        sp.add_argument("--ca-bundle", help="Path to custom CA bundle PEM file")
        sp.add_argument("--models-dir", help="Path to local Faster-Whisper models folder (default: ./models)")
        sp.add_argument("--whisper-model", help="Faster-Whisper subfolder name or 'auto'")
        sp.add_argument("--stt-language", help="ISO 639-1 spoken language code (e.g. en, es, fr)")

    # run
    r = sub.add_parser("run", help="Run the agent loop on Windows")
    add_common(r)
    r.add_argument("--text", "-t", help="Single task text to execute")
    r.add_argument("--interactive", "-i", action="store_true", help="Interactive terminal prompt")
    r.add_argument("--voice", action="store_true", help="Live WinMM microphone + local Faster-Whisper")
    r.add_argument("--voice-file", help="WAV file to transcribe locally and run")
    r.add_argument("--dry-run", action="store_true", help="Plan and print actions without injecting OS input (default)")
    r.add_argument("--live", action="store_true", help="Inject real Windows mouse/keyboard input")
    r.add_argument("--guide", action="store_true", help="Guide mode: explain and mark screen without acting")
    r.add_argument("--yes", action="store_true", help="Skip initial live-mode confirmation prompt")
    r.add_argument("--target-app", help="Private mode: capture only this app's visible windows")
    r.add_argument("--display", type=int, help="1-based Windows display index (0 = cursor display)")
    r.add_argument("--no-highlight", action="store_true", help="Disable active screen border highlight during run")
    r.add_argument("--no-ocr", action="store_true", help="Disable local Windows WinRT OCR #N grounding during run")
    r.add_argument("--fake", action="store_true", help="Use offline synthetic screen & fake:demo defaults")
    r.add_argument("--decider", help="Decider: local (default), structured, or fake")
    r.add_argument("--stt", help="STT backend: faster-whisper (default), off, or fake:<text>")
    r.add_argument("--max-turns", type=int, help="Max planner turns")
    r.add_argument("--fps", type=float, help="Screen capture FPS")
    r.add_argument("--record", action="store_true", help="Opt-in local JSONL timing log under runs/")

    # gui
    g = sub.add_parser("gui", help="Launch the pure-Python tkinter desktop Control Panel")
    g.add_argument("--config", help="Path to config file")
    g.add_argument("--fake", action="store_true", help="Use offline synthetic screen")

    # doctor
    d = sub.add_parser("doctor", help="Inspect Windows backends, local Faster-Whisper models, and BYOK/proxy config")
    add_common(d)
    d.add_argument("--ping", action="store_true", help="Send a short test request to your configured OpenAI endpoint")

    # config
    c = sub.add_parser("config", help="Inspect or write Freefall configuration")
    c.add_argument("--config", help="Path to config file")
    csub = c.add_subparsers(dest="config_action")
    csub.add_parser("show", help="Print effective config (secrets redacted)")
    csub.add_parser("paths", help="Print config, data, and models directories")
    ci = csub.add_parser("init", help="Interactive BYOK, proxy, and Faster-Whisper setup")
    ci.add_argument("--global", dest="use_global", action="store_true", help="Save to global user config dir")
    cs = csub.add_parser("set", help="Set a config key in freefall.json")
    cs.add_argument("key")
    cs.add_argument("value")
    cs.add_argument("--global", dest="use_global", action="store_true", help="Save to global user config dir")

    # models
    m = sub.add_parser("models", help="List models from your configured OpenAI server (/models)")
    add_common(m)

    # stt
    s = sub.add_parser("stt", help="Inspect or test offline Faster-Whisper models in models/")
    add_common(s)
    s.add_argument("--stt", help="STT override (e.g. fake:hello)")
    ssub = s.add_subparsers(dest="stt_action")
    ssub.add_parser("list", help="List local Faster-Whisper models found in models/")
    ssub.add_parser("check", help="Check local Faster-Whisper offline readiness")
    st = ssub.add_parser("test", help="Transcribe a local WAV file offline")
    st.add_argument("wav_path")

    # notes
    n = sub.add_parser("notes", help="Manage local per-app notes")
    n.add_argument("--config", help="Path to config file")
    nsub = n.add_subparsers(dest="notes_action")
    nsub.add_parser("list", help="List saved per-app notes")
    na = nsub.add_parser("add", help="Add a note for an app")
    na.add_argument("app")
    na.add_argument("note")
    nr = nsub.add_parser("remove", help="Remove notes for an app")
    nr.add_argument("app")
    nsub.add_parser("clear", help="Clear all per-app notes")

    # mcp
    mc = sub.add_parser("mcp", help="Run pure-stdlib JSON-RPC 2.0 MCP server over stdio")
    add_common(mc)
    mc.add_argument("--fake", action="store_true", help="Use offline synthetic screen")

    # replay
    rp = sub.add_parser("replay", help="Print timing table from an opt-in local JSONL log")
    rp.add_argument("path")

    # displays
    dp = sub.add_parser("displays", help="List, highlight, and save selected Windows monitors")
    dp.add_argument("--config", help="Path to freefall.json[c]")
    dp.add_argument("--fake", action="store_true", help="Use synthetic dual-monitor layout")
    dsub = dp.add_subparsers(dest="displays_action")
    dlist = dsub.add_parser("list", help="List detected monitors")
    dlist.add_argument("--config", default=argparse.SUPPRESS, help="Path to freefall.json[c]")
    dlist.add_argument("--fake", action="store_true", default=argparse.SUPPRESS, help="Use synthetic dual-monitor layout")
    dhl = dsub.add_parser("highlight", help="Highlight monitor borders on screen")
    dhl.add_argument("display_id", nargs="?", type=int, help="Optional 1-based display ID (default: all monitors)")
    dhl.add_argument("--duration", type=float, default=2.5, help="Highlight duration in seconds (default: 2.5)")
    dhl.add_argument("--config", default=argparse.SUPPRESS, help="Path to freefall.json[c]")
    dhl.add_argument("--fake", action="store_true", default=argparse.SUPPRESS, help="Use synthetic dual-monitor layout")
    dsel = dsub.add_parser("select", help="Save the active monitor to freefall.json")
    dsel.add_argument("display_id", nargs="?", type=int, help="1-based display ID, or 0 for Auto (Follow Cursor)")
    dsel.add_argument("--global", dest="use_global", action="store_true", help="Save to global user config dir")
    dsel.add_argument("--config", default=argparse.SUPPRESS, help="Path to freefall.json[c]")
    dsel.add_argument("--fake", action="store_true", default=argparse.SUPPRESS, help="Use synthetic dual-monitor layout")

    return p


def main(argv: list[str] | None = None) -> int:
    if sys.platform == "win32":
        try:
            ensure_dpi_aware()
        except Exception:
            pass
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.command:
        parser.print_help()
        return 0
    if args.command == "run":
        return _cmd_run(args)
    if args.command == "gui":
        from .gui.app import launch_gui

        return launch_gui(config_path=args.config, fake=args.fake)
    if args.command == "doctor":
        return _cmd_doctor(args)
    if args.command == "config":
        return _cmd_config(args)
    if args.command == "models":
        return _cmd_models(args)
    if args.command == "stt":
        return _cmd_stt(args)
    if args.command == "notes":
        return _cmd_notes(args)
    if args.command == "mcp":
        from .mcp.server import run_stdio

        run_stdio(config=_load_cfg_from_args(args), fake=args.fake)
        return 0
    if args.command == "replay":
        return _cmd_replay(args)
    if args.command == "displays":
        return _cmd_displays(args)
    return 2
