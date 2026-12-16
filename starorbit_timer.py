#!/usr/bin/env python3
"""
星轨演讲倒计时 (StarOrbit Timer)
独立运行的舞台演讲倒计时客户端（支持 macOS 10.13.6+ 与 Windows 10/11）。

功能亮点：
- 自动检测扩展屏并在扩展屏全屏置顶显示（单屏默认仅显示主屏可缩放预览窗，防挡桌面）
- 主屏自带可自由缩放的「控台预览窗」：同步监看大屏画面、快捷控制（开始/暂停/重置/±1分）、发文字、自定义数字颜色
- 顶部菜单栏 / 系统托盘运行，可一键切换输出屏幕、预览窗置顶、大屏纯黑待机或复制本机 IP
- 内置 WebSocket 服务（默认端口 8767），与「星轨演示控制系统」主控网页实时双向同步
- 归零后支持两种模式：变红继续计时（+00:01...）或 00:00 柔和微闪
- 支持本机与主控网页实时发送/清除大屏临时文字提示与自定义倒计时颜色
"""

import asyncio
import json
import math
import os
import platform
import re
import socket
import threading
import time
from typing import Any, Dict, List, Optional, Set, Tuple

import websockets

WS_PORT = int(os.environ.get("STARORBIT_TIMER_PORT", "8767"))
_MAC_TIMER_REFS: List[Any] = []

COLOR_PRESETS: List[Tuple[str, str]] = [
    ("默认白", ""),
    ("极光蓝", "#38bdf8"),
    ("流光金", "#f59e0b"),
    ("翡翠绿", "#34d399"),
    ("熔岩红", "#fb7185"),
    ("星云紫", "#c084fc"),
]

_HEX_RE = re.compile(r"^#[0-9a-fA-F]{6}$")


def get_local_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        try:
            return socket.gethostbyname(socket.gethostname())
        except Exception:
            return "127.0.0.1"


def normalize_hex_color(value: str) -> str:
    v = (value or "").strip()
    if not v or v.lower() in ("auto", "default", "none"):
        return ""
    if not v.startswith("#"):
        v = "#" + v
    if _HEX_RE.match(v):
        return v.lower()
    return ""


def hex_to_rgb_float(hex_str: str) -> Tuple[float, float, float]:
    h = normalize_hex_color(hex_str) or "#f8fafc"
    r = int(h[1:3], 16) / 255.0
    g = int(h[3:5], 16) / 255.0
    b = int(h[5:7], 16) / 255.0
    return r, g, b


class TimerEngine:
    """线程安全的倒计时状态引擎，供 WebSocket 服务与本地 GUI 渲染共同读写。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.duration_sec: float = 1200.0  # 默认 20 分钟
        self.remaining_sec: float = 1200.0
        self.status: str = "stopped"       # stopped | ready | running | paused
        self.overtime_mode: str = "countup"  # countup(变红继续计时) | blink(停在00:00柔和微闪)
        self.warn_yellow_sec: int = 120    # 剩 2 分钟变琥珀黄（未自定义颜色时生效）
        self.warn_red_sec: int = 30        # 剩 30 秒变红
        self.message: str = ""
        self.text_color: str = ""          # "" = 自动(白/黄/红)，或 "#rrggbb" 自定义颜色
        self.visible: bool = True          # False = 扩展屏纯黑待机
        self.window_open: bool = False     # 是否显示全屏大屏窗口（多屏默认自动开，单屏默认隐藏防挡桌面）
        self.has_extended: bool = False    # 是否检测到扩展屏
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
            if self.has_extended:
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

    def set_text_color(self, color: str) -> None:
        with self._lock:
            self.text_color = normalize_hex_color(color)

    def set_visible(self, visible: bool) -> None:
        with self._lock:
            self.visible = bool(visible)
            if self.visible and self.has_extended:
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
                display_hex = "#f43f5e"
            elif self.text_color:
                color = "custom"
                display_hex = self.text_color
            elif self.status == "running" and rem <= self.warn_yellow_sec:
                color = "amber"
                display_hex = "#f59e0b"
            else:
                color = "normal"
                display_hex = "#f8fafc"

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
                "text_color": self.text_color,
                "display_hex": display_hex,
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

    def broadcast_now(self) -> None:
        if self.loop and self.clients:
            try:
                asyncio.run_coroutine_threadsafe(self.broadcast_state(), self.loop)
            except Exception:
                pass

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
                elif mtype == "set_color":
                    self.engine.set_text_color(str(msg.get("color", "")))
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

    async def run_forever(self) -> None:
        self.loop = asyncio.get_running_loop()
        self.stop_event = asyncio.Event()
        ticker = asyncio.create_task(self.ticker_loop())
        try:
            async with websockets.serve(self.handle_ws, "0.0.0.0", WS_PORT):
                await self.stop_event.wait()
        finally:
            ticker.cancel()

    def start_background(self) -> threading.Thread:
        def _runner() -> None:
            try:
                asyncio.run(self.run_forever())
            except Exception as exc:
                print(f"[StarOrbitTimer] WS server stopped: {exc}")

        th = threading.Thread(target=_runner, daemon=True)
        th.start()
        return th

    def request_stop(self) -> None:
        if self.loop and self.stop_event:
            try:
                self.loop.call_soon_threadsafe(self.stop_event.set)
            except Exception:
                pass


# ==============================================================================
# macOS 原生 Cocoa：扩展屏全屏大屏 + 主屏可缩放控台预览窗 + 顶部菜单栏（兼容 10.13.6+）
# ==============================================================================
def run_macos_app(engine: TimerEngine, server: TimerWebSocketServer) -> None:
    import objc
    from AppKit import (
        NSApplication,
        NSApplicationActivationPolicyAccessory,
        NSBackingStoreBuffered,
        NSBezelStyleRounded,
        NSBorderlessWindowMask,
        NSButton,
        NSColor,
        NSFont,
        NSMenu,
        NSMenuItem,
        NSPasteboard,
        NSScreen,
        NSStatusBar,
        NSTextAlignmentCenter,
        NSTextAlignmentLeft,
        NSTextField,
        NSVariableStatusItemLength,
        NSView,
        NSWindow,
        NSWindowCollectionBehaviorCanJoinAllSpaces,
        NSWindowCollectionBehaviorFullScreenAuxiliary,
    )
    from Foundation import NSMakeRect, NSMakeSize, NSObject, NSTimer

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
        return screens[1] if len(screens) > 1 else screens[0]

    def make_mono_font(size: float, bold: bool = True) -> Any:
        if hasattr(NSFont, "monospacedDigitSystemFontOfSize_weight_"):
            return NSFont.monospacedDigitSystemFontOfSize_weight_(size, 0.4 if bold else 0.1)
        return NSFont.boldSystemFontOfSize_(size) if bold else NSFont.systemFontOfSize_(size)

    def build_label(frame: Any, size: float, bold: bool = True, align: int = NSTextAlignmentCenter) -> Any:
        tf = NSTextField.alloc().initWithFrame_(frame)
        tf.setEditable_(False)
        tf.setSelectable_(False)
        tf.setBezeled_(False)
        tf.setDrawsBackground_(False)
        tf.setAlignment_(align)
        tf.setFont_(make_mono_font(size, bold))
        tf.setTextColor_(NSColor.whiteColor())
        return tf

    def make_nscolor(hex_str: str, alpha: float = 1.0) -> Any:
        r, g, b = hex_to_rgb_float(hex_str)
        return NSColor.colorWithCalibratedRed_green_blue_alpha_(r, g, b, alpha)

    screens = get_screens()
    has_extended = len(screens) > 1
    engine.has_extended = has_extended
    engine.set_window_open(has_extended)

    # ---------- 1. 扩展屏全屏大屏窗口 ----------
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
                if key_code == 53:  # Esc
                    engine.set_window_open(False)
                    self.orderOut_(None)
                    return
                if (flags & (1 << 20)) and chars == "q":  # Cmd + Q
                    server.request_stop()
                    app.terminate_(None)
                    return
            except Exception:
                pass
            objc.super(TimerFullscreenWindow, self).keyDown_(event)

        def mouseDown_(self, event: Any) -> None:  # noqa: N802
            try:
                if int(event.clickCount()) >= 2:  # 双击隐藏
                    engine.set_window_open(False)
                    self.orderOut_(None)
                    return
            except Exception:
                pass
            objc.super(TimerFullscreenWindow, self).mouseDown_(event)

    big_win = TimerFullscreenWindow.alloc().initWithContentRect_styleMask_backing_defer_(
        frame, NSBorderlessWindowMask, NSBackingStoreBuffered, False
    )
    big_win.setLevel_(25 if has_extended else 3)
    big_win.setBackgroundColor_(NSColor.blackColor())
    big_win.setOpaque_(True)
    big_win.setCollectionBehavior_(
        NSWindowCollectionBehaviorCanJoinAllSpaces | NSWindowCollectionBehaviorFullScreenAuxiliary
    )

    content = big_win.contentView()
    w, h = frame.size.width, frame.size.height

    time_label = build_label(NSMakeRect(0, h * 0.36, w, h * 0.36), min(w * 0.22, h * 0.34), bold=True)
    content.addSubview_(time_label)

    track_h = max(12, h * 0.018)
    track_view = NSView.alloc().initWithFrame_(NSMakeRect(w * 0.12, h * 0.28, w * 0.76, track_h))
    track_view.setWantsLayer_(True)
    track_view.layer().setBackgroundColor_(NSColor.colorWithCalibratedWhite_alpha_(0.16, 1.0).CGColor())
    track_view.layer().setCornerRadius_(track_h / 2.0)
    content.addSubview_(track_view)

    fill_view = NSView.alloc().initWithFrame_(NSMakeRect(0, 0, w * 0.76, track_h))
    fill_view.setWantsLayer_(True)
    fill_view.layer().setBackgroundColor_(NSColor.whiteColor().CGColor())
    fill_view.layer().setCornerRadius_(track_h / 2.0)
    track_view.addSubview_(fill_view)

    msg_label = build_label(NSMakeRect(w * 0.08, h * 0.10, w * 0.84, h * 0.12), min(w * 0.042, h * 0.068), bold=True)
    content.addSubview_(msg_label)

    def reposition_to_screen(scr: Any) -> None:
        if not scr:
            return
        all_scr = get_screens()
        is_primary = bool(all_scr and scr == all_scr[0])
        big_win.setLevel_(3 if is_primary else 25)
        fr = scr.frame()
        big_win.setFrame_display_(fr, True)
        nw, nh = fr.size.width, fr.size.height
        time_label.setFrame_(NSMakeRect(0, nh * 0.36, nw, nh * 0.36))
        time_label.setFont_(make_mono_font(min(nw * 0.22, nh * 0.34), True))
        bar_h = max(12, nh * 0.018)
        track_view.setFrame_(NSMakeRect(nw * 0.12, nh * 0.28, nw * 0.76, bar_h))
        msg_label.setFrame_(NSMakeRect(nw * 0.08, nh * 0.10, nw * 0.84, nh * 0.12))

    if has_extended:
        big_win.orderFrontRegardless()
    else:
        big_win.orderOut_(None)

    # ---------- 2. 主屏可缩放控台预览窗 ----------
    primary = screens[0] if screens else NSScreen.mainScreen()
    pfr = primary.frame()
    init_pw, init_ph = 580.0, 450.0
    px = pfr.origin.x + (pfr.size.width - init_pw) / 2.0
    py = pfr.origin.y + (pfr.size.height - init_ph) / 2.0
    # styleMask: Titled(1) | Closable(2) | Miniaturizable(4) | Resizable(8) = 15
    preview_win = NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
        NSMakeRect(px, py, init_pw, init_ph), 15, NSBackingStoreBuffered, False
    )
    preview_win.setTitle_(f"星轨演讲倒计时 · 控台预览（{get_local_ip()}:{WS_PORT}）")
    preview_win.setMinSize_(NSMakeSize(480.0, 390.0))
    preview_win.setReleasedWhenClosed_(False)
    preview_win.setBackgroundColor_(NSColor.colorWithCalibratedRed_green_blue_alpha_(0.05, 0.07, 0.11, 1.0))

    pcontent = preview_win.contentView()
    DOCK_H = 196.0

    # 顶部实时监看黑屏区
    monitor_box = NSView.alloc().initWithFrame_(NSMakeRect(12, DOCK_H + 8, init_pw - 24, init_ph - DOCK_H - 20))
    monitor_box.setWantsLayer_(True)
    monitor_box.layer().setBackgroundColor_(NSColor.blackColor().CGColor())
    monitor_box.layer().setCornerRadius_(10.0)
    monitor_box.layer().setBorderWidth_(1.0)
    monitor_box.layer().setBorderColor_(NSColor.colorWithCalibratedRed_green_blue_alpha_(0.22, 0.74, 0.97, 0.45).CGColor())
    pcontent.addSubview_(monitor_box)

    p_status_label = build_label(NSMakeRect(12, 0, 260, 20), 11.5, bold=False, align=NSTextAlignmentLeft)
    p_status_label.setTextColor_(NSColor.colorWithCalibratedRed_green_blue_alpha_(0.58, 0.68, 0.80, 1.0))
    monitor_box.addSubview_(p_status_label)

    p_time_label = build_label(NSMakeRect(0, 50, init_pw - 24, 90), 72.0, bold=True)
    monitor_box.addSubview_(p_time_label)

    p_track = NSView.alloc().initWithFrame_(NSMakeRect(28, 42, init_pw - 80, 8))
    p_track.setWantsLayer_(True)
    p_track.layer().setBackgroundColor_(NSColor.colorWithCalibratedWhite_alpha_(0.18, 1.0).CGColor())
    p_track.layer().setCornerRadius_(4.0)
    monitor_box.addSubview_(p_track)

    p_fill = NSView.alloc().initWithFrame_(NSMakeRect(0, 0, init_pw - 80, 8))
    p_fill.setWantsLayer_(True)
    p_fill.layer().setBackgroundColor_(NSColor.whiteColor().CGColor())
    p_fill.layer().setCornerRadius_(4.0)
    p_track.addSubview_(p_fill)

    p_msg_label = build_label(NSMakeRect(14, 10, init_pw - 52, 26), 14.0, bold=True)
    monitor_box.addSubview_(p_msg_label)

    # 底部快捷操控区（固定高度 DOCK_H）
    dock_view = NSView.alloc().initWithFrame_(NSMakeRect(0, 0, init_pw, DOCK_H))
    pcontent.addSubview_(dock_view)

    def make_btn(title: str, action: str, target: Any, tag: int = 0, font_sz: float = 13.0) -> Any:
        b = NSButton.alloc().initWithFrame_(NSMakeRect(0, 0, 68, 28))
        b.setTitle_(title)
        b.setBezelStyle_(NSBezelStyleRounded)
        b.setFont_(NSFont.boldSystemFontOfSize_(font_sz))
        b.setTarget_(target)
        b.setAction_(action)
        b.setTag_(tag)
        return b

    win_shown_state = [has_extended]
    preview_on_top = [False]

    class TimerMenuDelegate(NSObject):
        def copyAddr_(self, _sender: Any) -> None:
            pb = NSPasteboard.generalPasteboard()
            pb.clearContents()
            pb.setString_forType_(f"{get_local_ip()}:{WS_PORT}", "public.utf8-plain-text")

        def togglePreviewWin_(self, _sender: Any) -> None:
            if preview_win.isVisible():
                preview_win.orderOut_(None)
            else:
                preview_win.makeKeyAndOrderFront_(None)
                app.activateIgnoringOtherApps_(True)

        def togglePreviewOnTop_(self, _sender: Any) -> None:
            preview_on_top[0] = not preview_on_top[0]
            preview_win.setLevel_(3 if preview_on_top[0] else 0)
            top_item.setState_(1 if preview_on_top[0] else 0)

        def toggleWindowOpen_(self, _sender: Any) -> None:
            new_open = not engine.window_open
            engine.set_window_open(new_open)
            if new_open:
                engine.set_visible(True)
                reposition_to_screen(pick_target_screen())
                big_win.makeKeyAndOrderFront_(None)
                app.activateIgnoringOtherApps_(True)
                win_shown_state[0] = True
            else:
                big_win.orderOut_(None)
                win_shown_state[0] = False
            server.broadcast_now()

        def toggleScreenVisible_(self, _sender: Any) -> None:
            engine.set_visible(not engine.visible)
            server.broadcast_now()

        def selectScreen_(self, sender: Any) -> None:
            idx = int(sender.tag())
            engine.screen_index = idx
            engine.set_window_open(True)
            reposition_to_screen(pick_target_screen())
            big_win.makeKeyAndOrderFront_(None)
            app.activateIgnoringOtherApps_(True)
            win_shown_state[0] = True
            server.broadcast_now()

        def actPresetMin_(self, sender: Any) -> None:
            mins = int(sender.tag())
            if mins > 0:
                engine.set_duration(mins * 60.0, auto_ready=True)
                server.broadcast_now()

        def actSetCustomMin_(self, _sender: Any) -> None:
            try:
                mins = float(str(custom_min_input.stringValue() or "0").strip())
                if mins > 0:
                    engine.set_duration(mins * 60.0, auto_ready=True)
                    server.broadcast_now()
            except Exception:
                pass

        def actStart_(self, _sender: Any) -> None:
            engine.start()
            server.broadcast_now()

        def actPause_(self, _sender: Any) -> None:
            engine.pause()
            server.broadcast_now()

        def actStop_(self, _sender: Any) -> None:
            engine.stop()
            server.broadcast_now()

        def actSubMin_(self, _sender: Any) -> None:
            engine.adjust(-60)
            server.broadcast_now()

        def actAddMin_(self, _sender: Any) -> None:
            engine.adjust(60)
            server.broadcast_now()

        def actPickColor_(self, sender: Any) -> None:
            idx = int(sender.tag())
            if 0 <= idx < len(COLOR_PRESETS):
                engine.set_text_color(COLOR_PRESETS[idx][1])
                server.broadcast_now()

        def actSendMsg_(self, _sender: Any) -> None:
            txt = str(msg_input.stringValue() or "")
            engine.set_message(txt)
            server.broadcast_now()

        def actClearMsg_(self, _sender: Any) -> None:
            msg_input.setStringValue_("")
            engine.set_message("")
            server.broadcast_now()

        def windowDidResize_(self, _notification: Any) -> None:
            layout_preview()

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
                    big_win.makeKeyAndOrderFront_(None)
                else:
                    big_win.orderOut_(None)

            alpha = 1.0
            if snap["is_overtime"] and snap["overtime_mode"] == "blink":
                alpha = 0.42 + 0.58 * (0.5 + 0.5 * math.sin(time.monotonic() * 2.4))
            c = make_nscolor(snap["display_hex"], alpha)

            # 更新大屏窗口
            if want_open:
                if not snap["visible"]:
                    time_label.setStringValue_("")
                    msg_label.setStringValue_("")
                    track_view.setHidden_(True)
                else:
                    track_view.setHidden_(False)
                    time_label.setStringValue_(snap["formatted"])
                    msg_label.setStringValue_(snap["message"])
                    time_label.setTextColor_(c)
                    bar_w = track_view.frame().size.width * snap["progress"]
                    bar_h = track_view.frame().size.height
                    fill_view.setFrame_(NSMakeRect(0, 0, max(0.0, bar_w), bar_h))
                    fill_view.layer().setBackgroundColor_(c.CGColor())

            # 更新主屏小预览窗
            if preview_win.isVisible():
                st_map = {"running": "计时中", "paused": "已暂停", "ready": "已就绪", "stopped": "待机"}
                scr_txt = "大屏:开" if (want_open and snap["visible"]) else ("大屏:纯黑" if want_open else "大屏:未开")
                p_status_label.setStringValue_(f"{st_map.get(snap['status'], '待机')} · {scr_txt} · {snap['ip']}:{snap['port']}")
                if not snap["visible"]:
                    p_time_label.setStringValue_("纯黑待机中")
                    p_time_label.setTextColor_(NSColor.colorWithCalibratedWhite_alpha_(0.45, 1.0))
                    p_msg_label.setStringValue_("")
                    p_track.setHidden_(True)
                else:
                    p_track.setHidden_(False)
                    p_time_label.setStringValue_(snap["formatted"])
                    p_time_label.setTextColor_(c)
                    p_msg_label.setStringValue_(snap["message"])
                    pw_bar = p_track.frame().size.width * snap["progress"]
                    ph_bar = p_track.frame().size.height
                    p_fill.setFrame_(NSMakeRect(0, 0, max(0.0, pw_bar), ph_bar))
                    p_fill.layer().setBackgroundColor_(c.CGColor())

    delegate = TimerMenuDelegate.alloc().init()
    preview_win.setDelegate_(delegate)

    # Row 1 (顶部): 5 / 10 / 20 / 30 分
    preset_row1 = [make_btn(f"{m}分", "actPresetMin:", delegate, tag=m, font_sz=13.0) for m in (5, 10, 20, 30)]
    for b in preset_row1:
        dock_view.addSubview_(b)

    # Row 2: 40 / 50 / 60 分 + 紧凑短自定义输入框 & 设定
    preset_row2 = [make_btn(f"{m}分", "actPresetMin:", delegate, tag=m, font_sz=13.0) for m in (40, 50, 60)]
    for b in preset_row2:
        dock_view.addSubview_(b)
    custom_min_input = NSTextField.alloc().initWithFrame_(NSMakeRect(0, 0, 52, 26))
    custom_min_input.setStringValue_("15")
    custom_min_input.setAlignment_(NSTextAlignmentCenter)
    custom_min_input.setFont_(NSFont.boldSystemFontOfSize_(13.0))
    custom_min_input.setTarget_(delegate)
    custom_min_input.setAction_("actSetCustomMin:")
    dock_view.addSubview_(custom_min_input)
    btn_set_custom = make_btn("设定", "actSetCustomMin:", delegate, font_sz=12.5)
    dock_view.addSubview_(btn_set_custom)

    # Row 3: -1分 / +1分 + 数字色
    btn_sub_min = make_btn("-1分", "actSubMin:", delegate, font_sz=12.5)
    btn_add_min = make_btn("+1分", "actAddMin:", delegate, font_sz=12.5)
    dock_view.addSubview_(btn_sub_min)
    dock_view.addSubview_(btn_add_min)

    color_lbl = build_label(NSMakeRect(0, 0, 42, 22), 12.0, bold=True, align=NSTextAlignmentLeft)
    color_lbl.setStringValue_("颜色:")
    color_lbl.setTextColor_(NSColor.colorWithCalibratedWhite_alpha_(0.78, 1.0))
    dock_view.addSubview_(color_lbl)

    color_btns = []
    for idx, (cname, _chex) in enumerate(COLOR_PRESETS):
        cb = make_btn(cname, "actPickColor:", delegate, tag=idx, font_sz=11.0)
        dock_view.addSubview_(cb)
        color_btns.append(cb)

    # Row 4: 主控大键（开始 / 暂停 / 重置 / 大屏开·关）
    ctrl_btns = [
        make_btn("▶ 开始", "actStart:", delegate, font_sz=14.0),
        make_btn("⏸ 暂停", "actPause:", delegate, font_sz=14.0),
        make_btn("↺ 重置", "actStop:", delegate, font_sz=14.0),
        make_btn("大屏开/关", "toggleWindowOpen:", delegate, font_sz=13.0),
    ]
    for b in ctrl_btns:
        dock_view.addSubview_(b)

    # Row 5 (最底): 纯空白发文字框 + 发送 + 清除
    msg_input = NSTextField.alloc().initWithFrame_(NSMakeRect(12, 10, 340, 26))
    msg_input.setFont_(NSFont.systemFontOfSize_(13.0))
    msg_input.setTarget_(delegate)
    msg_input.setAction_("actSendMsg:")
    dock_view.addSubview_(msg_input)

    btn_send_msg = make_btn("发送", "actSendMsg:", delegate, font_sz=13.0)
    btn_clr_msg = make_btn("清除", "actClearMsg:", delegate, font_sz=13.0)
    dock_view.addSubview_(btn_send_msg)
    dock_view.addSubview_(btn_clr_msg)

    def layout_preview() -> None:
        bf = pcontent.bounds()
        cw, ch = bf.size.width, bf.size.height
        mon_h = max(120.0, ch - DOCK_H - 18.0)
        mon_w = max(240.0, cw - 24.0)
        monitor_box.setFrame_(NSMakeRect(12, DOCK_H + 8, mon_w, mon_h))
        p_status_label.setFrame_(NSMakeRect(12, mon_h - 24, mon_w - 24, 18))

        t_font = max(32.0, min(mon_w * 0.20, mon_h * 0.44))
        p_time_label.setFont_(make_mono_font(t_font, True))
        p_time_label.setFrame_(NSMakeRect(8, mon_h * 0.30, mon_w - 16, mon_h * 0.48))

        p_track.setFrame_(NSMakeRect(24, mon_h * 0.22, max(80.0, mon_w - 48), 7))
        m_font = max(12.0, min(mon_w * 0.042, mon_h * 0.12))
        p_msg_label.setFont_(make_mono_font(m_font, True))
        p_msg_label.setFrame_(NSMakeRect(12, 8, mon_w - 24, max(22.0, mon_h * 0.14)))

        dock_view.setFrame_(NSMakeRect(0, 0, cw, DOCK_H))
        gap = 6.0
        col_w = (cw - 24.0 - gap * 3.0) / 4.0

        # Row 1 (y=160): 5/10/20/30分
        for i, b in enumerate(preset_row1):
            b.setFrame_(NSMakeRect(12.0 + i * (col_w + gap), 160, col_w, 30))

        # Row 2 (y=124): 40/50/60分 + 紧凑自定义[15][设定]
        for i, b in enumerate(preset_row2):
            b.setFrame_(NSMakeRect(12.0 + i * (col_w + gap), 124, col_w, 30))
        c4_x = 12.0 + 3.0 * (col_w + gap)
        set_w = min(56.0, col_w * 0.48)
        inp_w = max(36.0, col_w - set_w - 4.0)
        custom_min_input.setFrame_(NSMakeRect(c4_x, 126, inp_w, 26))
        btn_set_custom.setFrame_(NSMakeRect(c4_x + inp_w + 4.0, 124, set_w, 30))

        # Row 3 (y=88): -1分 / +1分 + 颜色预设
        adj_w = 58.0
        btn_sub_min.setFrame_(NSMakeRect(12.0, 88, adj_w, 28))
        btn_add_min.setFrame_(NSMakeRect(12.0 + adj_w + 5.0, 88, adj_w, 28))
        clr_start = 12.0 + (adj_w + 5.0) * 2.0 + 4.0
        color_lbl.setFrame_(NSMakeRect(clr_start, 90, 36, 22))
        n_clr = len(color_btns)
        clr_avail = max(120.0, cw - 12.0 - (clr_start + 38.0))
        cb_w = (clr_avail - 3.0 * (n_clr - 1)) / n_clr
        for i, b in enumerate(color_btns):
            b.setFrame_(NSMakeRect(clr_start + 38.0 + i * (cb_w + 3.0), 89, cb_w, 26))

        # Row 4 (y=46): ▶ 开始 / ⏸ 暂停 / ↺ 重置 / 大屏开/关
        n4 = len(ctrl_btns)
        bw4 = (cw - 24.0 - gap * (n4 - 1)) / n4
        for i, b in enumerate(ctrl_btns):
            b.setFrame_(NSMakeRect(12.0 + i * (bw4 + gap), 46, bw4, 34))

        # Row 5 (y=10): 纯空白发文字框 + 发送 + 清除
        btn_clr_msg.setFrame_(NSMakeRect(cw - 68, 9, 56, 28))
        btn_send_msg.setFrame_(NSMakeRect(cw - 130, 9, 58, 28))
        msg_input.setFrame_(NSMakeRect(12, 10, max(120.0, cw - 148), 26))

    layout_preview()
    preview_win.makeKeyAndOrderFront_(None)
    app.activateIgnoringOtherApps_(True)

    # ---------- 3. 顶部菜单栏 ----------
    status_item = NSStatusBar.systemStatusBar().statusItemWithLength_(NSVariableStatusItemLength)
    btn = status_item.button()
    if btn is not None:
        btn.setTitle_("⏱ 倒计时")

    menu = NSMenu.alloc().init()

    ip_item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
        f"倒计时地址: {get_local_ip()}:{WS_PORT}（点击复制）", "copyAddr:", ""
    )
    ip_item.setTarget_(delegate)
    menu.addItem_(ip_item)

    prev_item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
        "显示 / 隐藏控台预览窗", "togglePreviewWin:", ""
    )
    prev_item.setTarget_(delegate)
    menu.addItem_(prev_item)

    top_item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
        "预览窗置顶显示", "togglePreviewOnTop:", ""
    )
    top_item.setTarget_(delegate)
    menu.addItem_(top_item)

    menu.addItem_(NSMenuItem.separatorItem())

    win_item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
        "显示 / 隐藏大屏全屏窗口（按 Esc 或双击隐藏）", "toggleWindowOpen:", ""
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
        label = f"大屏输出到屏幕 {i + 1}（{'主屏' if i == 0 else '扩展屏'} {int(fr.size.width)}×{int(fr.size.height)}）"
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
    _MAC_TIMER_REFS.extend([
        big_win, preview_win, status_item, menu, delegate, ui_timer,
        time_label, track_view, fill_view, msg_label,
        monitor_box, p_status_label, p_time_label, p_track, p_fill, p_msg_label,
        dock_view, custom_min_input, btn_set_custom, btn_sub_min, btn_add_min,
        msg_input, btn_send_msg, btn_clr_msg, color_lbl,
        *preset_row1, *preset_row2, *ctrl_btns, *color_btns,
    ])
    app.run()


# ==============================================================================
# Windows 原生：主屏可缩放控台预览窗 + 扩展屏全屏大屏 + 系统托盘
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
    from tkinter import colorchooser

    # ---------- 1. 主屏可缩放控台预览窗（root） ----------
    root = tk.Tk()
    root.title(f"星轨演讲倒计时 · 控台预览（{get_local_ip()}:{WS_PORT}）")
    root.geometry("600x470")
    root.minsize(500, 410)
    root.configure(bg="#0c121e")

    def on_preview_close() -> None:
        root.withdraw()

    root.protocol("WM_DELETE_WINDOW", on_preview_close)

    # 顶部实时监看画布（随窗口缩放）
    p_canvas = tk.Canvas(root, bg="#000000", highlightthickness=1, highlightbackground="#254060")
    p_canvas.pack(fill="both", expand=True, padx=10, pady=(10, 6))

    # 底部固定操控栏（与网页倒计时区完全一致排版）
    dock = tk.Frame(root, bg="#0c121e")
    dock.pack(fill="x", padx=10, pady=(0, 10))

    btn_style = {
        "bg": "#1a2538", "fg": "#eef4ff", "activebackground": "#283955",
        "activeforeground": "#ffffff", "relief": "flat", "bd": 0,
        "font": ("Microsoft YaHei UI", 10, "bold"), "padx": 8, "pady": 5, "cursor": "hand2",
    }

    def do_preset(mins: int) -> None:
        engine.set_duration(mins * 60.0, auto_ready=True)
        server.broadcast_now()

    def do_set_custom(_event: Any = None) -> None:
        try:
            mins = float(custom_min_entry.get().strip() or "0")
            if mins > 0:
                engine.set_duration(mins * 60.0, auto_ready=True)
                server.broadcast_now()
        except Exception:
            pass

    def do_start() -> None:
        engine.start()
        server.broadcast_now()

    def do_pause() -> None:
        engine.pause()
        server.broadcast_now()

    def do_stop() -> None:
        engine.stop()
        server.broadcast_now()

    def do_adj(sec: int) -> None:
        engine.adjust(sec)
        server.broadcast_now()

    def do_toggle_big() -> None:
        new_open = not engine.window_open
        engine.set_window_open(new_open)
        if new_open:
            engine.set_visible(True)
        server.broadcast_now()

    top_var = tk.BooleanVar(value=False)

    def do_toggle_top() -> None:
        root.attributes("-topmost", bool(top_var.get()))

    # Row 1: 5 / 10 / 20 / 30 分
    r_p1 = tk.Frame(dock, bg="#0c121e")
    r_p1.pack(fill="x", pady=(0, 5))
    for i, m in enumerate((5, 10, 20, 30)):
        r_p1.columnconfigure(i, weight=1, uniform="p1")
        tk.Button(r_p1, text=f"{m}分", command=lambda mm=m: do_preset(mm), **btn_style).grid(row=0, column=i, sticky="ew", padx=(0 if i == 0 else 3, 0))

    # Row 2: 40 / 50 / 60 分 + 紧凑短自定义输入框 & 设定
    r_p2 = tk.Frame(dock, bg="#0c121e")
    r_p2.pack(fill="x", pady=(0, 5))
    for i, m in enumerate((40, 50, 60)):
        r_p2.columnconfigure(i, weight=1, uniform="p2")
        tk.Button(r_p2, text=f"{m}分", command=lambda mm=m: do_preset(mm), **btn_style).grid(row=0, column=i, sticky="ew", padx=(0 if i == 0 else 3, 0))
    r_p2.columnconfigure(3, weight=1, uniform="p2")
    custom_box = tk.Frame(r_p2, bg="#141e30")
    custom_box.grid(row=0, column=3, sticky="ew", padx=(3, 0))
    custom_min_entry = tk.Entry(
        custom_box, width=4, bg="#0d1422", fg="#f8fafc", insertbackground="#38bdf8",
        justify="center", relief="flat", font=("Consolas", 11, "bold"),
    )
    custom_min_entry.insert(0, "15")
    custom_min_entry.pack(side="left", fill="both", expand=True, padx=(2, 2), pady=2)
    custom_min_entry.bind("<Return>", do_set_custom)
    tk.Button(
        custom_box, text="设定", bg="#0284c7", fg="#ffffff", activebackground="#0369a1",
        activeforeground="#ffffff", relief="flat", font=("Microsoft YaHei UI", 9, "bold"),
        padx=8, pady=4, cursor="hand2", command=do_set_custom,
    ).pack(side="right", padx=(0, 2), pady=2)

    # Row 3: -1分 / +1分 + 数字颜色
    r_mid = tk.Frame(dock, bg="#0c121e")
    r_mid.pack(fill="x", pady=(0, 6))
    tk.Button(r_mid, text="-1分", command=lambda: do_adj(-60), **btn_style).pack(side="left", padx=(0, 4))
    tk.Button(r_mid, text="+1分", command=lambda: do_adj(60), **btn_style).pack(side="left", padx=(0, 10))
    tk.Label(r_mid, text="颜色:", bg="#0c121e", fg="#94a3b8", font=("Microsoft YaHei UI", 9, "bold")).pack(side="left", padx=(0, 4))

    def pick_preset_color(hx: str) -> None:
        engine.set_text_color(hx)
        server.broadcast_now()

    def pick_custom_color() -> None:
        res = colorchooser.askcolor(title="选择倒计时显示颜色", initialcolor=engine.text_color or "#38bdf8")
        if res and res[1]:
            engine.set_text_color(res[1])
            server.broadcast_now()

    for cname, chex in COLOR_PRESETS:
        sw_bg = chex or "#f8fafc"
        tk.Button(
            r_mid, text="●", bg="#0c121e", fg=sw_bg, activebackground="#1a2538",
            activeforeground=sw_bg, relief="flat", font=("Microsoft YaHei UI", 12, "bold"),
            padx=3, pady=0, cursor="hand2", command=lambda h=chex: pick_preset_color(h),
        ).pack(side="left", padx=1)
    tk.Button(
        r_mid, text="自定义", bg="#1e293b", fg="#e2e8f0", relief="flat",
        font=("Microsoft YaHei UI", 8, "bold"), padx=6, pady=3, cursor="hand2",
        command=pick_custom_color,
    ).pack(side="left", padx=(4, 0))
    tk.Checkbutton(
        r_mid, text="置顶", variable=top_var, command=do_toggle_top,
        bg="#0c121e", fg="#cbd5e1", selectcolor="#1a2538",
        activebackground="#0c121e", activeforeground="#ffffff",
        font=("Microsoft YaHei UI", 9),
    ).pack(side="right")

    # Row 4: 主控大键（开始 / 暂停 / 重置 / 大屏开·关）
    r_ctrl = tk.Frame(dock, bg="#0c121e")
    r_ctrl.pack(fill="x", pady=(0, 6))
    for i in range(4):
        r_ctrl.columnconfigure(i, weight=1, uniform="ctrl")
    tk.Button(
        r_ctrl, text="▶ 开始", bg="#10b981", fg="#ffffff", activebackground="#059669",
        activeforeground="#ffffff", relief="flat", font=("Microsoft YaHei UI", 11, "bold"),
        pady=7, cursor="hand2", command=do_start,
    ).grid(row=0, column=0, sticky="ew", padx=(0, 4))
    tk.Button(
        r_ctrl, text="⏸ 暂停", bg="#263348", fg="#f8fafc", activebackground="#334561",
        activeforeground="#ffffff", relief="flat", font=("Microsoft YaHei UI", 11, "bold"),
        pady=7, cursor="hand2", command=do_pause,
    ).grid(row=0, column=1, sticky="ew", padx=2)
    tk.Button(
        r_ctrl, text="↺ 重置", bg="#451a26", fg="#fda4af", activebackground="#5c2131",
        activeforeground="#ffffff", relief="flat", font=("Microsoft YaHei UI", 11, "bold"),
        pady=7, cursor="hand2", command=do_stop,
    ).grid(row=0, column=2, sticky="ew", padx=2)
    tk.Button(
        r_ctrl, text="大屏开/关", bg="#1a2538", fg="#7dd3fc", activebackground="#263854",
        activeforeground="#ffffff", relief="flat", font=("Microsoft YaHei UI", 10, "bold"),
        pady=7, cursor="hand2", command=do_toggle_big,
    ).grid(row=0, column=3, sticky="ew", padx=(4, 0))

    # Row 5: 纯空白发文字框 + 发送 + 清除
    r_msg = tk.Frame(dock, bg="#0c121e")
    r_msg.pack(fill="x")
    msg_entry = tk.Entry(
        r_msg, bg="#141e30", fg="#f8fafc", insertbackground="#38bdf8",
        relief="flat", font=("Microsoft YaHei UI", 10),
    )
    msg_entry.pack(side="left", fill="x", expand=True, ipady=5, padx=(0, 6))

    def do_send_msg(_event: Any = None) -> None:
        engine.set_message(msg_entry.get())
        server.broadcast_now()

    def do_clear_msg() -> None:
        msg_entry.delete(0, "end")
        engine.set_message("")
        server.broadcast_now()

    msg_entry.bind("<Return>", do_send_msg)
    tk.Button(
        r_msg, text="发送", bg="#0284c7", fg="#ffffff", relief="flat",
        font=("Microsoft YaHei UI", 10, "bold"), padx=12, pady=4, cursor="hand2",
        command=do_send_msg,
    ).pack(side="left", padx=(0, 4))
    tk.Button(r_msg, text="清除", command=do_clear_msg, **btn_style).pack(side="left")

    # ---------- 2. 扩展屏全屏大屏窗口（Toplevel） ----------
    big_win = tk.Toplevel(root)
    big_win.title("星轨演讲倒计时 · 大屏")
    big_win.configure(bg="#000000")
    big_win.overrideredirect(True)
    big_win.attributes("-topmost", True)

    monitors = _get_windows_monitors()
    has_extended = len(monitors) > 1
    engine.has_extended = has_extended
    engine.set_window_open(has_extended)
    win_shown_state = [has_extended]

    def apply_monitor(idx: int) -> None:
        if monitors:
            target = monitors[idx] if 0 <= idx < len(monitors) else (monitors[1] if len(monitors) > 1 else monitors[0])
            big_win.geometry(f"{target['w']}x{target['h']}+{target['x']}+{target['y']}")
        else:
            sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
            big_win.geometry(f"{sw}x{sh}+0+0")

    apply_monitor(engine.screen_index)
    if not has_extended:
        big_win.withdraw()

    def hide_big_window(_event: Any = None) -> None:
        engine.set_window_open(False)
        win_shown_state[0] = False
        big_win.withdraw()
        server.broadcast_now()

    def quit_all(_event: Any = None) -> None:
        server.request_stop()
        root.destroy()

    big_win.bind("<Escape>", hide_big_window)
    big_win.bind("<Alt-F4>", quit_all)

    big_canvas = tk.Canvas(big_win, bg="#000000", highlightthickness=0)
    big_canvas.pack(fill="both", expand=True)
    big_canvas.bind("<Double-Button-1>", hide_big_window)

    def resolve_tk_fg(snap: Dict[str, Any]) -> str:
        if snap["is_overtime"] and snap["overtime_mode"] == "blink":
            pulse = 0.5 + 0.5 * math.sin(time.monotonic() * 2.4)
            r = int(135 + 115 * pulse)
            g = int(28 + 38 * pulse)
            b = int(34 + 44 * pulse)
            return f"#{r:02x}{g:02x}{b:02x}"
        return snap["display_hex"]

    def draw_stage(cv: Any, snap: Dict[str, Any], is_preview: bool) -> None:
        w = max(240, cv.winfo_width())
        h = max(120, cv.winfo_height())
        cv.delete("all")
        if is_preview:
            st_map = {"running": "计时中", "paused": "已暂停", "ready": "已就绪", "stopped": "待机"}
            scr_txt = "大屏:开" if (snap["window_open"] and snap["visible"]) else ("大屏:纯黑" if snap["window_open"] else "大屏:未开")
            cv.create_text(
                10, 12, anchor="w",
                text=f"{st_map.get(snap['status'], '待机')} · {scr_txt} · {snap['ip']}:{snap['port']}",
                fill="#7f93ad", font=("Microsoft YaHei UI", 9),
            )
        if not snap["visible"]:
            if is_preview:
                cv.create_text(w // 2, h // 2, text="大屏纯黑待机中", fill="#475569", font=("Microsoft YaHei UI", 14, "bold"))
            return

        fg = resolve_tk_fg(snap)
        font_px = max(26 if is_preview else 48, int(min(w * 0.21, h * (0.38 if is_preview else 0.34))))
        cv.create_text(
            w // 2, int(h * 0.45),
            text=snap["formatted"],
            fill=fg,
            font=("Consolas", font_px, "bold"),
        )

        bx1, bx2 = int(w * (0.08 if is_preview else 0.12)), int(w * (0.92 if is_preview else 0.88))
        by1 = int(h * 0.72)
        by2 = by1 + max(6 if is_preview else 10, int(h * 0.022))
        cv.create_rectangle(bx1, by1, bx2, by2, fill="#222226", outline="")
        fill_x = bx1 + int((bx2 - bx1) * snap["progress"])
        if fill_x > bx1:
            cv.create_rectangle(bx1, by1, fill_x, by2, fill=fg, outline="")

        if snap["message"]:
            msg_px = max(11 if is_preview else 22, int(min(w * 0.042, h * (0.10 if is_preview else 0.065))))
            cv.create_text(
                w // 2, int(h * 0.86),
                text=snap["message"],
                fill="#ffffff",
                font=("Microsoft YaHei UI", msg_px, "bold"),
            )

    def refresh_ui() -> None:
        snap = engine.snapshot()
        want_open = bool(snap.get("window_open", False))
        if want_open != win_shown_state[0]:
            win_shown_state[0] = want_open
            if want_open:
                apply_monitor(engine.screen_index)
                big_win.deiconify()
                big_win.lift()
            else:
                big_win.withdraw()

        if want_open:
            draw_stage(big_canvas, snap, is_preview=False)
        if root.state() != "withdrawn":
            draw_stage(p_canvas, snap, is_preview=True)

        root.after(80, refresh_ui)

    # ---------- 3. 系统托盘图标 ----------
    def start_tray() -> None:
        try:
            import pystray
            from PIL import Image, ImageDraw

            img = Image.new("RGBA", (64, 64), (10, 20, 36, 255))
            dr = ImageDraw.Draw(img)
            dr.ellipse((8, 8, 56, 56), outline=(56, 189, 248, 255), width=4)
            dr.arc((8, 8, 56, 56), start=-60, end=30, fill=(244, 63, 94, 255), width=5)
            dr.line((32, 32, 32, 17), fill=(248, 250, 252, 255), width=4)
            dr.line((32, 32, 44, 32), fill=(52, 211, 153, 255), width=4)

            def copy_ip(_icon: Any, _item: Any) -> None:
                root.after(0, lambda: (root.clipboard_clear(), root.clipboard_append(f"{get_local_ip()}:{WS_PORT}")))

            def toggle_preview(_icon: Any, _item: Any) -> None:
                def _act() -> None:
                    if root.state() == "withdrawn":
                        root.deiconify()
                        root.lift()
                    else:
                        root.withdraw()
                root.after(0, _act)

            def toggle_win(_icon: Any, _item: Any) -> None:
                new_open = not engine.window_open
                engine.set_window_open(new_open)
                if new_open:
                    engine.set_visible(True)
                server.broadcast_now()

            def toggle_vis(_icon: Any, _item: Any) -> None:
                engine.set_visible(not engine.visible)
                server.broadcast_now()

            def pick_mon(mon_idx: int) -> Any:
                def _act(_icon: Any, _item: Any) -> None:
                    engine.screen_index = mon_idx
                    engine.set_window_open(True)
                    root.after(0, lambda: (apply_monitor(mon_idx), big_win.deiconify(), big_win.lift()))
                    server.broadcast_now()
                return _act

            def do_quit(icon: Any, _item: Any) -> None:
                server.request_stop()
                icon.stop()
                root.after(0, root.destroy)

            items = [
                pystray.MenuItem(f"地址: {get_local_ip()}:{WS_PORT}（复制）", copy_ip),
                pystray.MenuItem("显示 / 隐藏控台预览窗", toggle_preview),
                pystray.MenuItem("显示 / 隐藏大屏全屏窗口（Esc / 双击隐藏）", toggle_win),
                pystray.MenuItem("切换大屏内容 / 纯黑待机", toggle_vis),
                pystray.Menu.SEPARATOR,
            ]
            for i, mon in enumerate(monitors):
                tag = "主屏" if i == 0 else f"扩展屏 {i + 1}"
                items.append(pystray.MenuItem(f"大屏输出到 {tag} ({mon['w']}×{mon['h']})", pick_mon(i)))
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
