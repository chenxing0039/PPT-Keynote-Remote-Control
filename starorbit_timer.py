#!/usr/bin/env python3
"""
StarOrbit Timer · 星轨演讲倒计时（独立扩展屏客户端）
支持 macOS (10.13.6+ Intel & Apple Silicon) 与 Windows (x64)
- 菜单栏 / 系统托盘驻留，无黑框终端窗口
- 自动识别主屏与扩展屏，一键全屏置顶输出到扩展屏
- WebSocket 8767 端口，与「星轨演示控制系统」主控网页无缝联动
"""

import asyncio
import json
import math
import os
import platform
import re
import socket
import subprocess
import sys
import threading
import time
from typing import Any, Dict, List, Optional, Set

import websockets

WS_HOST = "0.0.0.0"
WS_PORT = 8767

_MAC_TIMER_REFS: List[Any] = []


def _is_valid_lan_ipv4(ip: str) -> bool:
    return bool(ip) and not ip.startswith(("127.", "0.", "255."))


def _is_private_lan_ipv4(ip: str) -> bool:
    return (
        ip.startswith(("192.168.", "10."))
        or bool(re.match(r"^172\.(1[6-9]|2\d|3[0-1])\.", ip))
    )


def get_local_ip() -> str:
    found: List[str] = []

    def add_ip(c: str) -> None:
        c = (c or "").strip()
        if _is_valid_lan_ipv4(c) and c not in found:
            found.append(c)

    for target in ("223.5.5.5", "8.8.8.8"):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.settimeout(0.4)
            s.connect((target, 80))
            add_ip(s.getsockname()[0])
            s.close()
        except Exception:
            pass

    if platform.system().lower() == "darwin":
        for iface in ("en0", "en1", "en2", "en3", "en4", "bridge100"):
            try:
                out = subprocess.check_output(
                    ["ipconfig", "getifaddr", iface],
                    stderr=subprocess.DEVNULL,
                    text=True,
                    timeout=1.0,
                ).strip()
                add_ip(out)
            except Exception:
                pass

    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            if isinstance(info[4][0], str):
                add_ip(info[4][0])
    except Exception:
        pass

    priv = [ip for ip in found if _is_private_lan_ipv4(ip)]
    return priv[0] if priv else (found[0] if found else "127.0.0.1")


class TimerEngine:
    """线程安全的倒计时状态引擎，供 WebSocket 服务与本地 GUI 渲染共同读写。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.duration_sec: float = 1200.0  # 默认 20 分钟
        self.remaining_sec: float = 1200.0
        self.status: str = "stopped"       # stopped | ready | running | paused
        self.overtime_mode: str = "countup"  # countup(变红继续计时) | blink(停在00:00柔和微闪)
        self.warn_yellow_sec: int = 120    # 剩 2 分钟变琥珀黄
        self.warn_red_sec: int = 30        # 剩 30 秒变红
        self.message: str = ""
        self.visible: bool = True          # False = 扩展屏纯黑待机
        self.window_open: bool = False     # 是否显示全屏窗口（多屏默认自动开，单屏默认隐藏防挡桌面）
        self.screen_index: int = -1        # -1 = 自动优先扩展屏
        self._last_tick: float = time.monotonic()

    def tick(self) -> None:
        now = time.monotonic()
        with self._lock:
            dt = max(0.0, now - self._last_tick)
            self._last_tick = now
            if self.status == "running":
                self.remaining_sec -= dt
                if self.overtime_mode == "blink" and self.remaining_sec < 0:
                    self.remaining_sec = 0.0

    def set_duration(self, seconds: float, auto_ready: bool = True) -> None:
        sec = max(1.0, min(86400.0, float(seconds)))
        with self._lock:
            self.duration_sec = sec
            self.remaining_sec = sec
            self.status = "ready" if auto_ready else "stopped"
            self._last_tick = time.monotonic()

    def start(self) -> None:
        with self._lock:
            if self.duration_sec <= 0:
                self.duration_sec = 600.0
                self.remaining_sec = 600.0
            if self.status == "stopped":
                self.remaining_sec = self.duration_sec
            self.status = "running"
            self.visible = True
            self.window_open = True
            self._last_tick = time.monotonic()

    def pause(self) -> None:
        self.tick()
        with self._lock:
            if self.status == "running":
                self.status = "paused"

    def stop(self) -> None:
        with self._lock:
            self.status = "ready"
            self.remaining_sec = self.duration_sec
            self._last_tick = time.monotonic()

    def adjust(self, delta_sec: float) -> None:
        self.tick()
        with self._lock:
            self.remaining_sec += float(delta_sec)
            if self.remaining_sec > self.duration_sec:
                self.duration_sec = self.remaining_sec
            if self.overtime_mode == "blink" and self.remaining_sec < 0:
                self.remaining_sec = 0.0

    def set_overtime_mode(self, mode: str) -> None:
        if mode in ("countup", "blink"):
            with self._lock:
                self.overtime_mode = mode
                if mode == "blink" and self.remaining_sec < 0:
                    self.remaining_sec = 0.0

    def set_message(self, text: str) -> None:
        with self._lock:
            self.message = (text or "").strip()[:120]

    def set_visible(self, visible: bool) -> None:
        with self._lock:
            self.visible = bool(visible)
            if self.visible:
                self.window_open = True

    def set_window_open(self, opened: bool) -> None:
        with self._lock:
            self.window_open = bool(opened)

    def snapshot(self) -> Dict[str, Any]:
        self.tick()
        with self._lock:
            rem = self.remaining_sec
            is_overtime = (rem < 0) or (rem <= 0.001 and self.status == "running")
            if rem >= 0:
                disp_sec = int(math.ceil(rem)) if self.status == "running" else int(round(rem))
                sign = ""
            else:
                disp_sec = int(math.floor(abs(rem)))
                sign = "+"

            hrs = disp_sec // 3600
            mins = (disp_sec % 3600) // 60
            secs = disp_sec % 60
            if hrs > 0:
                formatted = f"{sign}{hrs:02d}:{mins:02d}:{secs:02d}"
            else:
                formatted = f"{sign}{mins:02d}:{secs:02d}"

            if is_overtime or (self.status == "running" and rem <= self.warn_red_sec):
                color = "red"
            elif self.status == "running" and rem <= self.warn_yellow_sec:
                color = "amber"
            else:
                color = "normal"

            progress = 0.0
            if self.duration_sec > 0:
                progress = max(0.0, min(1.0, rem / self.duration_sec))

            return {
                "type": "timer_state",
                "duration_sec": int(round(self.duration_sec)),
                "remaining_sec": round(rem, 2),
                "formatted": formatted,
                "status": self.status,
                "overtime_mode": self.overtime_mode,
                "is_overtime": is_overtime,
                "color": color,
                "progress": round(progress, 4),
                "message": self.message,
                "visible": self.visible,
                "window_open": self.window_open,
                "screen_index": self.screen_index,
                "ip": get_local_ip(),
                "port": WS_PORT,
                "hostname": socket.gethostname(),
            }


class TimerWebSocketServer:
    def __init__(self, engine: TimerEngine) -> None:
        self.engine = engine
        self.clients: Set[Any] = set()
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self.stop_event: Optional[asyncio.Event] = None

    async def broadcast_state(self) -> None:
        if not self.clients:
            return
        payload = json.dumps(self.engine.snapshot(), ensure_ascii=False)
        dead = []
        for ws in list(self.clients):
            try:
                await ws.send(payload)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.clients.discard(ws)

    async def handle_ws(self, ws: Any) -> None:
        self.clients.add(ws)
        try:
            await ws.send(json.dumps(self.engine.snapshot(), ensure_ascii=False))
            async for raw in ws:
                try:
                    msg = json.loads(raw)
                except Exception:
                    continue
                mtype = msg.get("type") or msg.get("action") or ""
                if mtype == "ping":
                    await ws.send(json.dumps({
                        "type": "pong",
                        "role": "timer",
                        "name": socket.gethostname(),
                        "ip": get_local_ip(),
                        "port": WS_PORT,
                    }, ensure_ascii=False))
                    continue
                elif mtype == "set_duration":
                    sec = float(msg.get("seconds", 0) or 0)
                    if sec <= 0 and msg.get("minutes") is not None:
                        sec = float(msg.get("minutes", 0) or 0) * 60.0
                    if sec > 0:
                        self.engine.set_duration(sec, auto_ready=True)
                elif mtype == "start":
                    self.engine.start()
                elif mtype == "pause":
                    self.engine.pause()
                elif mtype == "stop":
                    self.engine.stop()
                elif mtype == "adjust":
                    delta = float(msg.get("delta_sec", 0) or 0)
                    self.engine.adjust(delta)
                elif mtype == "set_overtime_mode":
                    self.engine.set_overtime_mode(str(msg.get("mode", "countup")))
                elif mtype == "set_message":
                    self.engine.set_message(str(msg.get("text", "")))
                elif mtype == "clear_message":
                    self.engine.set_message("")
                elif mtype == "set_visible":
                    self.engine.set_visible(bool(msg.get("visible", True)))
                await self.broadcast_state()
        except Exception:
            pass
        finally:
            self.clients.discard(ws)

    async def ticker_loop(self) -> None:
        while True:
            await asyncio.sleep(0.35)
            if self.clients:
                await self.broadcast_state()

    async def run(self) -> None:
        self.loop = asyncio.get_running_loop()
        self.stop_event = asyncio.Event()
        tick_task = asyncio.create_task(self.ticker_loop())
        try:
            async with websockets.serve(self.handle_ws, WS_HOST, WS_PORT):
                await self.stop_event.wait()
        finally:
            tick_task.cancel()

    def start_background(self) -> threading.Thread:
        def _runner() -> None:
            asyncio.run(self.run())

        t = threading.Thread(target=_runner, daemon=True)
        t.start()
        return t

    def request_stop(self) -> None:
        if self.loop and self.stop_event:
            try:
                self.loop.call_soon_threadsafe(self.stop_event.set)
            except Exception:
                pass


# ==============================================================================
# macOS 原生 Cocoa 扩展屏全屏倒计时 + 顶部菜单栏（兼容 macOS 10.13.6+ & M 芯片）
# ==============================================================================
def run_macos_app(engine: TimerEngine, server: TimerWebSocketServer) -> None:
    import objc
    from AppKit import (
        NSApplication,
        NSApplicationActivationPolicyAccessory,
        NSBackingStoreBuffered,
        NSBorderlessWindowMask,
        NSColor,
        NSFont,
        NSMenu,
        NSMenuItem,
        NSPasteboard,
        NSScreen,
        NSStatusBar,
        NSTextAlignmentCenter,
        NSTextField,
        NSVariableStatusItemLength,
        NSView,
        NSWindow,
        NSWindowCollectionBehaviorCanJoinAllSpaces,
        NSWindowCollectionBehaviorFullScreenAuxiliary,
    )
    from Foundation import NSMakeRect, NSObject, NSTimer

    app = NSApplication.sharedApplication()
    app.setActivationPolicy_(NSApplicationActivationPolicyAccessory)

    def get_screens() -> List[Any]:
        return list(NSScreen.screens() or [])

    def pick_target_screen() -> Any:
        screens = get_screens()
        if not screens:
            return NSScreen.mainScreen()
        idx = engine.screen_index
        if 0 <= idx < len(screens):
            return screens[idx]
        # 默认优先输出到扩展屏（第 2 块屏幕）
        return screens[1] if len(screens) > 1 else screens[0]

    def build_label(frame: Any, size: float, bold: bool = True) -> Any:
        tf = NSTextField.alloc().initWithFrame_(frame)
        tf.setEditable_(False)
        tf.setSelectable_(False)
        tf.setBezeled_(False)
        tf.setDrawsBackground_(False)
        tf.setAlignment_(NSTextAlignmentCenter)
        font = (
            NSFont.monospacedDigitSystemFontOfSize_weight_(size, 0.4 if bold else 0.1)
            if hasattr(NSFont, "monospacedDigitSystemFontOfSize_weight_")
            else NSFont.boldSystemFontOfSize_(size)
        )
        tf.setFont_(font)
        tf.setTextColor_(NSColor.whiteColor())
        return tf

    screens = get_screens()
    has_extended = len(screens) > 1
    engine.set_window_open(has_extended)

    screen = pick_target_screen()
    frame = screen.frame()

    class TimerFullscreenWindow(NSWindow):
        def canBecomeKeyWindow(self) -> bool:  # noqa: N802
            return True

        def keyDown_(self, event: Any) -> None:  # noqa: N802
            try:
                key_code = int(event.keyCode())
                flags = int(event.modifierFlags())
                chars = (event.charactersIgnoringModifiers() or "").lower()
                # Esc 键：立即隐藏全屏窗口
                if key_code == 53:
                    engine.set_window_open(False)
                    self.orderOut_(None)
                    return
                # Command + Q：彻底退出软件
                if (flags & (1 << 20)) and chars == "q":
                    server.request_stop()
                    app.terminate_(None)
                    return
            except Exception:
                pass
            objc.super(TimerFullscreenWindow, self).keyDown_(event)

        def mouseDown_(self, event: Any) -> None:  # noqa: N802
            try:
                # 鼠标双击大屏：立即隐藏全屏窗口
                if int(event.clickCount()) >= 2:
                    engine.set_window_open(False)
                    self.orderOut_(None)
                    return
            except Exception:
                pass
            objc.super(TimerFullscreenWindow, self).mouseDown_(event)

    win = TimerFullscreenWindow.alloc().initWithContentRect_styleMask_backing_defer_(
        frame, NSBorderlessWindowMask, NSBackingStoreBuffered, False
    )
    # 有扩展屏时在扩展屏置顶；仅单屏时不高于系统菜单栏，避免盖死菜单栏
    win.setLevel_(25 if has_extended else 3)
    win.setBackgroundColor_(NSColor.blackColor())
    win.setOpaque_(True)
    win.setCollectionBehavior_(
        NSWindowCollectionBehaviorCanJoinAllSpaces | NSWindowCollectionBehaviorFullScreenAuxiliary
    )

    content = win.contentView()
    w, h = frame.size.width, frame.size.height

    time_label = build_label(NSMakeRect(0, h * 0.36, w, h * 0.36), min(w * 0.22, h * 0.34), bold=True)
    content.addSubview_(time_label)

    track_view = NSView.alloc().initWithFrame_(NSMakeRect(w * 0.12, h * 0.28, w * 0.76, max(12, h * 0.018)))
    track_view.setWantsLayer_(True)
    track_view.layer().setBackgroundColor_(NSColor.colorWithCalibratedWhite_alpha_(0.14, 1.0).CGColor())
    track_view.layer().setCornerRadius_(6.0)
    content.addSubview_(track_view)

    fill_view = NSView.alloc().initWithFrame_(NSMakeRect(0, 0, w * 0.76, max(12, h * 0.018)))
    fill_view.setWantsLayer_(True)
    fill_view.layer().setCornerRadius_(6.0)
    track_view.addSubview_(fill_view)

    msg_label = build_label(NSMakeRect(w * 0.08, h * 0.10, w * 0.84, h * 0.12), min(w * 0.042, h * 0.068), bold=True)
    content.addSubview_(msg_label)

    def reposition_to_screen(scr: Any) -> None:
        if not scr:
            return
        all_scr = get_screens()
        is_primary = bool(all_scr and scr == all_scr[0])
        win.setLevel_(3 if is_primary else 25)
        fr = scr.frame()
        win.setFrame_display_(fr, True)
        nw, nh = fr.size.width, fr.size.height
        time_label.setFrame_(NSMakeRect(0, nh * 0.36, nw, nh * 0.36))
        font_sz = min(nw * 0.22, nh * 0.34)
        fnt = (
            NSFont.monospacedDigitSystemFontOfSize_weight_(font_sz, 0.4)
            if hasattr(NSFont, "monospacedDigitSystemFontOfSize_weight_")
            else NSFont.boldSystemFontOfSize_(font_sz)
        )
        time_label.setFont_(fnt)
        bar_h = max(12, nh * 0.018)
        track_view.setFrame_(NSMakeRect(nw * 0.12, nh * 0.28, nw * 0.76, bar_h))
        msg_label.setFrame_(NSMakeRect(nw * 0.08, nh * 0.10, nw * 0.84, nh * 0.12))

    if has_extended:
        win.orderFrontRegardless()
    else:
        win.orderOut_(None)

    status_item = NSStatusBar.systemStatusBar().statusItemWithLength_(NSVariableStatusItemLength)
    btn = status_item.button()
    if btn is not None:
        btn.setTitle_("⏱ 倒计时")

    win_shown_state = [has_extended]

    class TimerMenuDelegate(NSObject):
        def copyAddr_(self, _sender: Any) -> None:
            pb = NSPasteboard.generalPasteboard()
            pb.clearContents()
            pb.setString_forType_(f"{get_local_ip()}:{WS_PORT}", "public.utf8-plain-text")

        def toggleWindowOpen_(self, _sender: Any) -> None:
            new_open = not engine.window_open
            engine.set_window_open(new_open)
            if new_open:
                engine.set_visible(True)
                reposition_to_screen(pick_target_screen())
                win.makeKeyAndOrderFront_(None)
                app.activateIgnoringOtherApps_(True)
                win_shown_state[0] = True
            else:
                win.orderOut_(None)
                win_shown_state[0] = False

        def toggleScreenVisible_(self, _sender: Any) -> None:
            engine.set_visible(not engine.visible)

        def selectScreen_(self, sender: Any) -> None:
            idx = int(sender.tag())
            engine.screen_index = idx
            engine.set_window_open(True)
            reposition_to_screen(pick_target_screen())
            win.makeKeyAndOrderFront_(None)
            app.activateIgnoringOtherApps_(True)
            win_shown_state[0] = True

        def quitApp_(self, _sender: Any) -> None:
            server.request_stop()
            app.terminate_(None)

        def onUiTick_(self, _timer: Any) -> None:
            snap = engine.snapshot()
            want_open = bool(snap.get("window_open", False))
            if want_open != win_shown_state[0]:
                win_shown_state[0] = want_open
                if want_open:
                    reposition_to_screen(pick_target_screen())
                    win.makeKeyAndOrderFront_(None)
                else:
                    win.orderOut_(None)
            if not want_open:
                return

            if not snap["visible"]:
                time_label.setStringValue_("")
                msg_label.setStringValue_("")
                track_view.setHidden_(True)
                return

            track_view.setHidden_(False)
            time_label.setStringValue_(snap["formatted"])
            msg_label.setStringValue_(snap["message"])

            color_key = snap["color"]
            alpha = 1.0
            if snap["is_overtime"] and snap["overtime_mode"] == "blink":
                alpha = 0.42 + 0.58 * (0.5 + 0.5 * math.sin(time.monotonic() * 2.4))

            if color_key == "red":
                c = NSColor.colorWithCalibratedRed_green_blue_alpha_(0.96, 0.26, 0.32, alpha)
            elif color_key == "amber":
                c = NSColor.colorWithCalibratedRed_green_blue_alpha_(0.98, 0.68, 0.12, 1.0)
            else:
                c = NSColor.colorWithCalibratedRed_green_blue_alpha_(0.95, 0.98, 1.0, 1.0)

            time_label.setTextColor_(c)
            bar_w = track_view.frame().size.width * snap["progress"]
            bar_h = track_view.frame().size.height
            fill_view.setFrame_(NSMakeRect(0, 0, max(0.0, bar_w), bar_h))
            fill_view.layer().setBackgroundColor_(c.CGColor())

    delegate = TimerMenuDelegate.alloc().init()
    menu = NSMenu.alloc().init()

    ip_item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
        f"倒计时地址: {get_local_ip()}:{WS_PORT}（点击复制）", "copyAddr:", ""
    )
    ip_item.setTarget_(delegate)
    menu.addItem_(ip_item)

    win_item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
        "显示 / 隐藏全屏窗口（按 Esc 或双击隐藏）", "toggleWindowOpen:", ""
    )
    win_item.setTarget_(delegate)
    menu.addItem_(win_item)

    toggle_item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
        "切换大屏内容 / 纯黑待机", "toggleScreenVisible:", ""
    )
    toggle_item.setTarget_(delegate)
    menu.addItem_(toggle_item)
    menu.addItem_(NSMenuItem.separatorItem())

    for i, scr in enumerate(screens):
        fr = scr.frame()
        label = f"输出到屏幕 {i + 1}（{'主屏' if i == 0 else '扩展屏'} {int(fr.size.width)}×{int(fr.size.height)}）"
        si = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(label, "selectScreen:", "")
        si.setTag_(i)
        si.setTarget_(delegate)
        menu.addItem_(si)

    menu.addItem_(NSMenuItem.separatorItem())
    quit_item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_("退出星轨倒计时", "quitApp:", "q")
    quit_item.setTarget_(delegate)
    menu.addItem_(quit_item)
    status_item.setMenu_(menu)

    ui_timer = NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
        0.08, delegate, "onUiTick:", None, True
    )
    _MAC_TIMER_REFS.extend([win, status_item, menu, delegate, ui_timer, time_label, track_view, fill_view, msg_label])
    app.run()


# ==============================================================================
# Windows 原生系统托盘 + 多屏扩展全屏置顶倒计时
# ==============================================================================
def _get_windows_monitors() -> List[Dict[str, int]]:
    monitors: List[Dict[str, int]] = []
    try:
        import ctypes
        from ctypes import wintypes

        class RECT(ctypes.Structure):
            _fields_ = [("left", wintypes.LONG), ("top", wintypes.LONG), ("right", wintypes.LONG), ("bottom", wintypes.LONG)]

        def _cb(_hmon: Any, _hdc: Any, lprect: Any, _lparam: Any) -> int:
            r = lprect.contents
            monitors.append({"x": r.left, "y": r.top, "w": r.right - r.left, "h": r.bottom - r.top})
            return 1

        CB_TYPE = ctypes.WINFUNCTYPE(ctypes.c_int, wintypes.HMONITOR, wintypes.HDC, ctypes.POINTER(RECT), wintypes.LPARAM)
        ctypes.windll.user32.EnumDisplayMonitors(0, 0, CB_TYPE(_cb), 0)
    except Exception:
        pass
    return monitors


def run_windows_app(engine: TimerEngine, server: TimerWebSocketServer) -> None:
    import tkinter as tk

    root = tk.Tk()
    root.title("星轨演讲倒计时")
    root.configure(bg="#000000")
    root.overrideredirect(True)
    root.attributes("-topmost", True)

    monitors = _get_windows_monitors()
    has_extended = len(monitors) > 1
    engine.set_window_open(has_extended)
    win_shown_state = [has_extended]

    def apply_monitor(idx: int) -> None:
        if monitors:
            target = monitors[idx] if 0 <= idx < len(monitors) else (monitors[1] if len(monitors) > 1 else monitors[0])
            root.geometry(f"{target['w']}x{target['h']}+{target['x']}+{target['y']}")
        else:
            sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
            root.geometry(f"{sw}x{sh}+0+0")

    apply_monitor(engine.screen_index)
    if not has_extended:
        root.withdraw()

    def hide_window(_event: Any = None) -> None:
        engine.set_window_open(False)
        win_shown_state[0] = False
        root.withdraw()

    def quit_all(_event: Any = None) -> None:
        server.request_stop()
        root.destroy()

    root.bind("<Escape>", hide_window)
    root.bind("<Alt-F4>", quit_all)

    canvas = tk.Canvas(root, bg="#000000", highlightthickness=0)
    canvas.pack(fill="both", expand=True)
    canvas.bind("<Double-Button-1>", hide_window)

    def refresh_ui() -> None:
        snap = engine.snapshot()
        want_open = bool(snap.get("window_open", False))
        if want_open != win_shown_state[0]:
            win_shown_state[0] = want_open
            if want_open:
                apply_monitor(engine.screen_index)
                root.deiconify()
                root.focus_force()
            else:
                root.withdraw()
        if not want_open:
            root.after(120, refresh_ui)
            return

        w = max(320, canvas.winfo_width())
        h = max(240, canvas.winfo_height())
        canvas.delete("all")
        if snap["visible"]:
            ck = snap["color"]
            if ck == "red":
                if snap["is_overtime"] and snap["overtime_mode"] == "blink":
                    pulse = 0.5 + 0.5 * math.sin(time.monotonic() * 2.4)
                    r = int(135 + 115 * pulse)
                    g = int(28 + 38 * pulse)
                    b = int(34 + 44 * pulse)
                    fg = f"#{r:02x}{g:02x}{b:02x}"
                else:
                    fg = "#f43f5e"
            elif ck == "amber":
                fg = "#f59e0b"
            else:
                fg = "#f8fafc"

            font_px = max(48, int(min(w * 0.21, h * 0.34)))
            canvas.create_text(
                w // 2, int(h * 0.44),
                text=snap["formatted"],
                fill=fg,
                font=("Consolas", font_px, "bold"),
            )

            bx1, bx2 = int(w * 0.12), int(w * 0.88)
            by1 = int(h * 0.70)
            by2 = by1 + max(10, int(h * 0.018))
            canvas.create_rectangle(bx1, by1, bx2, by2, fill="#222226", outline="")
            fill_x = bx1 + int((bx2 - bx1) * snap["progress"])
            if fill_x > bx1:
                canvas.create_rectangle(bx1, by1, fill_x, by2, fill=fg, outline="")

            if snap["message"]:
                msg_px = max(22, int(min(w * 0.04, h * 0.065)))
                canvas.create_text(
                    w // 2, int(h * 0.84),
                    text=snap["message"],
                    fill="#ffffff",
                    font=("Microsoft YaHei UI", msg_px, "bold"),
                )

        root.after(80, refresh_ui)

    # 系统托盘图标
    def start_tray() -> None:
        try:
            import pystray
            from PIL import Image, ImageDraw

            img = Image.new("RGBA", (64, 64), (10, 20, 36, 255))
            dr = ImageDraw.Draw(img)
            dr.ellipse((8, 8, 56, 56), outline=(56, 189, 248, 255), width=4)
            dr.line((32, 32, 32, 17), fill=(52, 211, 153, 255), width=4)
            dr.line((32, 32, 44, 32), fill=(52, 211, 153, 255), width=4)

            def copy_ip(_icon: Any, _item: Any) -> None:
                root.after(0, lambda: (root.clipboard_clear(), root.clipboard_append(f"{get_local_ip()}:{WS_PORT}")))

            def toggle_win(_icon: Any, _item: Any) -> None:
                new_open = not engine.window_open
                engine.set_window_open(new_open)
                if new_open:
                    engine.set_visible(True)

            def toggle_vis(_icon: Any, _item: Any) -> None:
                engine.set_visible(not engine.visible)

            def pick_mon(mon_idx: int) -> Any:
                def _act(_icon: Any, _item: Any) -> None:
                    engine.screen_index = mon_idx
                    engine.set_window_open(True)
                    root.after(0, lambda: (apply_monitor(mon_idx), root.deiconify(), root.focus_force()))
                return _act

            def do_quit(icon: Any, _item: Any) -> None:
                server.request_stop()
                icon.stop()
                root.after(0, root.destroy)

            items = [
                pystray.MenuItem(f"地址: {get_local_ip()}:{WS_PORT}（复制）", copy_ip),
                pystray.MenuItem("显示 / 隐藏全屏窗口（Esc / 双击隐藏）", toggle_win),
                pystray.MenuItem("切换大屏内容 / 纯黑待机", toggle_vis),
                pystray.Menu.SEPARATOR,
            ]
            for i, mon in enumerate(monitors):
                tag = "主屏" if i == 0 else f"扩展屏 {i + 1}"
                items.append(pystray.MenuItem(f"输出到 {tag} ({mon['w']}×{mon['h']})", pick_mon(i)))
            items.extend([pystray.Menu.SEPARATOR, pystray.MenuItem("退出星轨倒计时", do_quit)])

            tray = pystray.Icon("StarOrbitTimer", img, f"星轨倒计时 ({get_local_ip()}:{WS_PORT})", pystray.Menu(*items))
            tray.run()
        except Exception:
            pass

    threading.Thread(target=start_tray, daemon=True).start()
    root.after(100, refresh_ui)
    root.mainloop()


def main() -> None:
    engine = TimerEngine()
    server = TimerWebSocketServer(engine)
    server.start_background()
    sys_name = platform.system().lower()
    if sys_name == "darwin":
        run_macos_app(engine, server)
    elif sys_name == "windows":
        run_windows_app(engine, server)
    else:
        print(f"StarOrbit Timer running on ws://{get_local_ip()}:{WS_PORT}")
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            server.request_stop()


if __name__ == "__main__":
    main()
