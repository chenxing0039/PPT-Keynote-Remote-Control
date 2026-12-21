#!/usr/bin/env python3
"""
星轨演讲倒计时 (StarOrbit Timer)
独立运行的舞台演讲倒计时客户端（支持 macOS 10.13.6+ 与 Windows 10/11）。

功能亮点：
- 主屏自带可自由缩放的暗黑座舱「演讲倒计时」预览窗（与网页端 1:1 统一视觉风格）
- 启动默认显示 00:00:00，无任何多余状态文字；纯黑待机时画面全黑
- 「输出」开关按钮默认灰色（未输出），点击整颗按钮任意位置即可切换绿色（正在输出大屏），与网页端双向同步
- 内置 5/10/20/30/40/50/60 分常用时间 + 紧凑自定义分钟 + ±1分 + 6色圆点选色 + 开始/暂停/重置 + 纯空白发文字框
- 顶部菜单栏 / 系统托盘运行，可一键复制本机 IP:8767、预览窗置顶、切换输出屏幕或退出
- 内置 WebSocket 服务（默认端口 8767），与「星轨演示控制系统」主控网页实时双向同步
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
        self.duration_sec: float = 0.0     # 启动默认 00:00:00
        self.remaining_sec: float = 0.0
        self.status: str = "stopped"       # stopped | ready | running | paused
        self.overtime_mode: str = "countup"  # countup(变红继续计时) | blink(停在00:00柔和微闪)
        self.warn_yellow_sec: int = 120    # 剩 2 分钟变琥珀黄（未自定义颜色时生效）
        self.warn_red_sec: int = 30        # 剩 30 秒变红
        self.message: str = ""
        self.text_color: str = ""          # "" = 自动(白/黄/红)，或 "#rrggbb" 自定义数字颜色
        self.message_color: str = "#fbbf24"  # 消息文字颜色（默认琥珀金，可自定义）
        self.progress_color: str = ""      # "" = 跟随数字色，或 "#rrggbb" 自定义进度条颜色
        self.show_clock: bool = False      # 是否在右上角显示当前系统时间（默认关闭）
        self.visible: bool = True          # False = 纯黑待机
        self.window_open: bool = False     # 「输出」开关：默认关闭（灰色），点开变绿输出全屏大屏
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
            self.visible = True
            self._last_tick = time.monotonic()

    def start(self) -> None:
        with self._lock:
            if self.duration_sec <= 0 and self.remaining_sec <= 0:
                return
            if self.status == "stopped":
                self.remaining_sec = self.duration_sec
            self.status = "running"
            self.visible = True
            self._last_tick = time.monotonic()

    def pause(self) -> None:
        self.tick()
        with self._lock:
            if self.status == "running":
                self.status = "paused"

    def stop(self) -> None:
        with self._lock:
            if self.duration_sec > 0:
                self.status = "ready"
                self.remaining_sec = self.duration_sec
            else:
                self.status = "stopped"
                self.remaining_sec = 0.0
            self._last_tick = time.monotonic()

    def adjust(self, delta_sec: float) -> None:
        self.tick()
        with self._lock:
            self.remaining_sec += float(delta_sec)
            if self.remaining_sec < 0 and self.status != "running":
                self.remaining_sec = 0.0
            if self.remaining_sec > self.duration_sec:
                self.duration_sec = self.remaining_sec
            if self.duration_sec > 0 and self.status == "stopped":
                self.status = "ready"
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

    def set_message_color(self, color: str) -> None:
        with self._lock:
            self.message_color = normalize_hex_color(color) or "#fbbf24"

    def set_progress_color(self, color: str) -> None:
        with self._lock:
            self.progress_color = normalize_hex_color(color)

    def set_show_clock(self, show: bool) -> None:
        with self._lock:
            self.show_clock = bool(show)

    def set_visible(self, visible: bool) -> None:
        with self._lock:
            self.visible = bool(visible)

    def set_window_open(self, opened: bool) -> None:
        with self._lock:
            self.window_open = bool(opened)
            if self.window_open:
                self.visible = True

    def snapshot(self) -> Dict[str, Any]:
        self.tick()
        with self._lock:
            rem = self.remaining_sec
            is_overtime = (self.status == "running" and (rem < 0 or rem <= 0.001))
            if self.status == "stopped" and self.duration_sec <= 0 and abs(rem) < 0.01:
                formatted = "00:00:00"
            else:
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

            msg_display_hex = self.message_color or "#fbbf24"
            prog_display_hex = self.progress_color or display_hex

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
                "message_color": self.message_color,
                "message_display_hex": msg_display_hex,
                "progress_color": self.progress_color,
                "progress_display_hex": prog_display_hex,
                "show_clock": self.show_clock,
                "system_time": time.strftime("%H:%M:%S"),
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
                elif mtype == "set_message_color":
                    self.engine.set_message_color(str(msg.get("color", "")))
                elif mtype == "set_progress_color":
                    self.engine.set_progress_color(str(msg.get("color", "")))
                elif mtype == "set_show_clock":
                    self.engine.set_show_clock(bool(msg.get("show", False)))
                elif mtype == "set_output":
                    self.engine.set_window_open(bool(msg.get("open", False)))
                elif mtype == "set_visible":
                    vis = bool(msg.get("visible", True))
                    self.engine.set_window_open(vis)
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
# macOS 原生 Cocoa：暗黑座舱可缩放预览窗 + 扩展屏全屏大屏 + 顶部菜单栏（兼容 10.13.6+）
# ==============================================================================
def run_macos_app(engine: TimerEngine, server: TimerWebSocketServer) -> None:
    import objc
    from AppKit import (
        NSApplication,
        NSApplicationActivationPolicyAccessory,
        NSBackingStoreBuffered,
        NSBorderlessWindowMask,
        NSButton,
        NSColor,
        NSFont,
        NSFontAttributeName,
        NSForegroundColorAttributeName,
        NSMenu,
        NSMenuItem,
        NSMutableParagraphStyle,
        NSParagraphStyleAttributeName,
        NSPasteboard,
        NSScreen,
        NSStatusBar,
        NSTextAlignmentCenter,
        NSTextAlignmentLeft,
        NSTextAlignmentRight,
        NSTextField,
        NSVariableStatusItemLength,
        NSView,
        NSWindow,
        NSWindowCollectionBehaviorCanJoinAllSpaces,
        NSWindowCollectionBehaviorFullScreenAuxiliary,
    )
    from Foundation import NSAttributedString, NSMakeRect, NSMakeSize, NSObject, NSTimer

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
            return NSFont.monospacedDigitSystemFontOfSize_weight_(size, 0.45 if bold else 0.1)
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

    def set_btn_style(
        btn: Any,
        title: str,
        bg_hex: str,
        fg_hex: str = "#eef4ff",
        border_hex: str = "#26364d",
        border_w: float = 1.0,
        radius: float = 8.0,
        font_sz: float = 13.5,
    ) -> None:
        btn.setBordered_(False)
        btn.setWantsLayer_(True)
        btn.layer().setBackgroundColor_(make_nscolor(bg_hex, 1.0).CGColor())
        btn.layer().setCornerRadius_(radius)
        btn.layer().setBorderWidth_(border_w)
        btn.layer().setBorderColor_(make_nscolor(border_hex, 1.0).CGColor())
        ps = NSMutableParagraphStyle.alloc().init()
        ps.setAlignment_(NSTextAlignmentCenter)
        attrs = {
            NSForegroundColorAttributeName: make_nscolor(fg_hex, 1.0),
            NSFontAttributeName: NSFont.boldSystemFontOfSize_(font_sz),
            NSParagraphStyleAttributeName: ps,
        }
        btn.setAttributedTitle_(NSAttributedString.alloc().initWithString_attributes_(title, attrs))

    def make_dark_btn(
        title: str,
        action: str,
        target: Any,
        tag: int = 0,
        bg_hex: str = "#111a2b",
        fg_hex: str = "#eef4ff",
        border_hex: str = "#25354c",
        font_sz: float = 13.5,
        radius: float = 8.0,
    ) -> Any:
        b = NSButton.alloc().initWithFrame_(NSMakeRect(0, 0, 68, 30))
        b.setTarget_(target)
        b.setAction_(action)
        b.setTag_(tag)
        set_btn_style(b, title, bg_hex, fg_hex, border_hex, 1.0, radius, font_sz)
        return b

    def make_dark_input(frame: Any, text: str = "", align: int = NSTextAlignmentLeft, font_sz: float = 13.0) -> Any:
        tf = NSTextField.alloc().initWithFrame_(frame)
        tf.setEditable_(True)
        tf.setSelectable_(True)
        tf.setBezeled_(False)
        tf.setDrawsBackground_(True)
        tf.setBackgroundColor_(make_nscolor("#0f1726", 1.0))
        tf.setTextColor_(make_nscolor("#f8fafc", 1.0))
        tf.setAlignment_(align)
        tf.setFont_(NSFont.boldSystemFontOfSize_(font_sz) if align == NSTextAlignmentCenter else NSFont.systemFontOfSize_(font_sz))
        tf.setWantsLayer_(True)
        tf.layer().setCornerRadius_(7.0)
        tf.layer().setBorderWidth_(1.0)
        tf.layer().setBorderColor_(make_nscolor("#26364d", 1.0).CGColor())
        if text:
            tf.setStringValue_(text)
        return tf

    screens = get_screens()
    has_extended = len(screens) > 1
    engine.has_extended = has_extended
    # 默认「输出」开关关闭（灰色），由用户主动点亮输出
    engine.set_window_open(False)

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
                if key_code == 53:  # Esc 关闭输出
                    engine.set_window_open(False)
                    self.orderOut_(None)
                    server.broadcast_now()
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
                if int(event.clickCount()) >= 2:  # 双击关闭输出
                    engine.set_window_open(False)
                    self.orderOut_(None)
                    server.broadcast_now()
                    return
            except Exception:
                pass
            objc.super(TimerFullscreenWindow, self).mouseDown_(event)

        def rightMouseDown_(self, event: Any) -> None:  # noqa: N802
            try:
                engine.set_window_open(False)
                self.orderOut_(None)
                server.broadcast_now()
                return
            except Exception:
                pass
            objc.super(TimerFullscreenWindow, self).rightMouseDown_(event)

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

    clock_label = build_label(
        NSMakeRect(w * 0.68, h * 0.88, w * 0.28, h * 0.08),
        max(18.0, min(w * 0.026, h * 0.044)),
        bold=False,
        align=NSTextAlignmentRight,
    )
    clock_label.setTextColor_(make_nscolor("#94a3b8", 0.92))
    content.addSubview_(clock_label)

    msg_label = build_label(NSMakeRect(w * 0.08, h * 0.69, w * 0.84, h * 0.14), min(w * 0.045, h * 0.072), bold=True)
    content.addSubview_(msg_label)

    time_label = build_label(NSMakeRect(0, h * 0.30, w, h * 0.36), min(w * 0.22, h * 0.34), bold=True)
    content.addSubview_(time_label)

    track_h = max(12, h * 0.018)
    track_view = NSView.alloc().initWithFrame_(NSMakeRect(w * 0.12, h * 0.19, w * 0.76, track_h))
    track_view.setWantsLayer_(True)
    track_view.layer().setBackgroundColor_(NSColor.colorWithCalibratedWhite_alpha_(0.16, 1.0).CGColor())
    track_view.layer().setCornerRadius_(track_h / 2.0)
    content.addSubview_(track_view)

    fill_view = NSView.alloc().initWithFrame_(NSMakeRect(0, 0, 0, track_h))
    fill_view.setWantsLayer_(True)
    fill_view.layer().setBackgroundColor_(NSColor.whiteColor().CGColor())
    fill_view.layer().setCornerRadius_(track_h / 2.0)
    track_view.addSubview_(fill_view)

    def reposition_to_screen(scr: Any) -> None:
        if not scr:
            return
        all_scr = get_screens()
        is_primary = bool(all_scr and scr == all_scr[0])
        big_win.setLevel_(3 if is_primary else 25)
        fr = scr.frame()
        big_win.setFrame_display_(fr, True)
        nw, nh = fr.size.width, fr.size.height
        clock_label.setFrame_(NSMakeRect(nw * 0.68, nh * 0.88, nw * 0.28, nh * 0.08))
        clock_label.setFont_(make_mono_font(max(18.0, min(nw * 0.026, nh * 0.044)), False))
        msg_label.setFrame_(NSMakeRect(nw * 0.08, nh * 0.69, nw * 0.84, nh * 0.14))
        msg_label.setFont_(make_mono_font(min(nw * 0.045, nh * 0.072), True))
        time_label.setFrame_(NSMakeRect(0, nh * 0.30, nw, nh * 0.36))
        time_label.setFont_(make_mono_font(min(nw * 0.22, nh * 0.34), True))
        bar_h = max(12, nh * 0.018)
        track_view.setFrame_(NSMakeRect(nw * 0.12, nh * 0.19, nw * 0.76, bar_h))

    big_win.orderOut_(None)

    # ---------- 2. 主屏可缩放暗黑座舱预览窗 ----------
    primary = screens[0] if screens else NSScreen.mainScreen()
    pfr = primary.frame()
    init_pw, init_ph = 640.0, 510.0
    px = pfr.origin.x + (pfr.size.width - init_pw) / 2.0
    py = pfr.origin.y + (pfr.size.height - init_ph) / 2.0
    preview_win = NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
        NSMakeRect(px, py, init_pw, init_ph), 15, NSBackingStoreBuffered, False
    )
    preview_win.setTitle_("演讲倒计时")
    preview_win.setMinSize_(NSMakeSize(560.0, 450.0))
    preview_win.setReleasedWhenClosed_(False)
    preview_win.setBackgroundColor_(make_nscolor("#0b101b", 1.0))

    pcontent = preview_win.contentView()
    DOCK_H = 248.0

    # 顶部纯净全黑监看区（无任何多余状态文字）
    monitor_box = NSView.alloc().initWithFrame_(NSMakeRect(14, DOCK_H + 10, init_pw - 28, init_ph - DOCK_H - 22))
    monitor_box.setWantsLayer_(True)
    monitor_box.layer().setBackgroundColor_(NSColor.blackColor().CGColor())
    monitor_box.layer().setCornerRadius_(12.0)
    monitor_box.layer().setBorderWidth_(1.0)
    monitor_box.layer().setBorderColor_(make_nscolor("#1f3a52", 1.0).CGColor())
    pcontent.addSubview_(monitor_box)

    p_clock_label = build_label(NSMakeRect(init_pw - 180, 180, 140, 22), 13.0, bold=False, align=NSTextAlignmentRight)
    p_clock_label.setTextColor_(make_nscolor("#94a3b8", 0.92))
    monitor_box.addSubview_(p_clock_label)

    p_msg_label = build_label(NSMakeRect(14, 145, init_pw - 56, 26), 14.0, bold=True)
    monitor_box.addSubview_(p_msg_label)

    p_time_label = build_label(NSMakeRect(0, 48, init_pw - 28, 90), 72.0, bold=True)
    monitor_box.addSubview_(p_time_label)

    p_track = NSView.alloc().initWithFrame_(NSMakeRect(28, 28, init_pw - 84, 7))
    p_track.setWantsLayer_(True)
    p_track.layer().setBackgroundColor_(make_nscolor("#1e293b", 1.0).CGColor())
    p_track.layer().setCornerRadius_(3.5)
    monitor_box.addSubview_(p_track)

    p_fill = NSView.alloc().initWithFrame_(NSMakeRect(0, 0, 0, 7))
    p_fill.setWantsLayer_(True)
    p_fill.layer().setBackgroundColor_(NSColor.whiteColor().CGColor())
    p_fill.layer().setCornerRadius_(3.5)
    p_track.addSubview_(p_fill)

    # 底部暗黑座舱操控区（与网页端 1:1 统一）
    dock_view = NSView.alloc().initWithFrame_(NSMakeRect(0, 0, init_pw, DOCK_H))
    pcontent.addSubview_(dock_view)

    win_shown_state = [False]
    output_btn_state = [None]
    clock_btn_state = [None]
    last_color_sig = [None]
    preview_on_top = [False]

    def update_output_btn_visual(is_on: bool) -> None:
        if output_btn_state[0] == is_on:
            return
        output_btn_state[0] = is_on
        if is_on:
            set_btn_style(btn_output, "● 输出", "#10b981", "#ffffff", "#34d399", 1.2, 8.0, 14.5)
        else:
            set_btn_style(btn_output, "○ 输出", "#242c38", "#94a3b8", "#3d4859", 1.2, 8.0, 14.5)

    def update_clock_btn_visual(is_on: bool) -> None:
        if clock_btn_state[0] == is_on:
            return
        clock_btn_state[0] = is_on
        if is_on:
            set_btn_style(btn_clock, "● 系统时间", "#10b981", "#ffffff", "#34d399", 1.2, 8.0, 13.0)
        else:
            set_btn_style(btn_clock, "○ 系统时间", "#242c38", "#94a3b8", "#3d4859", 1.2, 8.0, 13.0)

    def _style_dot_group(btns: List[Any], cur_hex: str, default_fill: str = "#f8fafc") -> None:
        cur = (cur_hex or "").lower()
        for idx, (_cname, chex) in enumerate(COLOR_PRESETS):
            on = (chex.lower() == cur)
            fill_hex = chex or default_fill
            b = btns[idx]
            b.layer().setBackgroundColor_(make_nscolor(fill_hex, 1.0).CGColor())
            b.layer().setBorderWidth_(2.0 if on else 1.0)
            b.layer().setBorderColor_(make_nscolor("#ffffff" if on else "#475569", 1.0).CGColor())

    def update_all_color_dots(tc: str, mc: str, pc: str) -> None:
        _style_dot_group(color_btns, tc, "#f8fafc")
        _style_dot_group(msg_color_btns, mc, "#fbbf24")
        _style_dot_group(prog_color_btns, pc, "#38bdf8")

    def exit_fullscreen_now() -> None:
        if engine.window_open or win_shown_state[0]:
            engine.set_window_open(False)
            win_shown_state[0] = False
            big_win.orderOut_(None)
            update_output_btn_visual(False)
            server.broadcast_now()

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
                reposition_to_screen(pick_target_screen())
                big_win.makeKeyAndOrderFront_(None)
                if not has_extended:
                    app.activateIgnoringOtherApps_(True)
                win_shown_state[0] = True
            else:
                big_win.orderOut_(None)
                win_shown_state[0] = False
            update_output_btn_visual(new_open)
            server.broadcast_now()

        def toggleShowClock_(self, _sender: Any) -> None:
            new_show = not engine.show_clock
            engine.set_show_clock(new_show)
            update_clock_btn_visual(new_show)
            server.broadcast_now()

        def selectScreen_(self, sender: Any) -> None:
            idx = int(sender.tag())
            engine.screen_index = idx
            engine.set_window_open(True)
            reposition_to_screen(pick_target_screen())
            big_win.makeKeyAndOrderFront_(None)
            win_shown_state[0] = True
            update_output_btn_visual(True)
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
                update_all_color_dots(engine.text_color, engine.message_color, engine.progress_color)
                server.broadcast_now()

        def actPickMsgColor_(self, sender: Any) -> None:
            idx = int(sender.tag())
            if 0 <= idx < len(COLOR_PRESETS):
                chex = COLOR_PRESETS[idx][1] or "#ffffff"
                engine.set_message_color(chex)
                update_all_color_dots(engine.text_color, engine.message_color, engine.progress_color)
                server.broadcast_now()

        def actPickProgColor_(self, sender: Any) -> None:
            idx = int(sender.tag())
            if 0 <= idx < len(COLOR_PRESETS):
                engine.set_progress_color(COLOR_PRESETS[idx][1])
                update_all_color_dots(engine.text_color, engine.message_color, engine.progress_color)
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
            update_output_btn_visual(want_open)
            update_clock_btn_visual(bool(snap.get("show_clock", False)))

            alpha = 1.0
            if snap["is_overtime"] and snap["overtime_mode"] == "blink":
                alpha = 0.42 + 0.58 * (0.5 + 0.5 * math.sin(time.monotonic() * 2.4))
            c = make_nscolor(snap["display_hex"], alpha)
            mc = make_nscolor(snap["message_display_hex"], 1.0)
            pc = make_nscolor(snap["progress_display_hex"], alpha)
            clk_txt = snap["system_time"] if snap.get("show_clock") else ""

            # 更新大屏窗口
            if want_open:
                if not snap["visible"]:
                    time_label.setStringValue_("")
                    msg_label.setStringValue_("")
                    clock_label.setStringValue_("")
                    track_view.setHidden_(True)
                else:
                    track_view.setHidden_(False)
                    clock_label.setStringValue_(clk_txt)
                    time_label.setStringValue_(snap["formatted"])
                    time_label.setTextColor_(c)
                    msg_label.setStringValue_(snap["message"])
                    msg_label.setTextColor_(mc)
                    bar_w = track_view.frame().size.width * snap["progress"]
                    bar_h = track_view.frame().size.height
                    fill_view.setFrame_(NSMakeRect(0, 0, max(0.0, bar_w), bar_h))
                    fill_view.layer().setBackgroundColor_(pc.CGColor())

            # 更新主屏预览窗（纯黑无杂字）
            if preview_win.isVisible():
                if not snap["visible"]:
                    p_time_label.setStringValue_("")
                    p_msg_label.setStringValue_("")
                    p_clock_label.setStringValue_("")
                    p_track.setHidden_(True)
                else:
                    p_track.setHidden_(False)
                    p_clock_label.setStringValue_(clk_txt)
                    p_time_label.setStringValue_(snap["formatted"])
                    p_time_label.setTextColor_(c)
                    p_msg_label.setStringValue_(snap["message"])
                    p_msg_label.setTextColor_(mc)
                    pw_bar = p_track.frame().size.width * snap["progress"]
                    ph_bar = p_track.frame().size.height
                    p_fill.setFrame_(NSMakeRect(0, 0, max(0.0, pw_bar), ph_bar))
                    p_fill.layer().setBackgroundColor_(pc.CGColor())
                sig = (snap.get("text_color", ""), snap.get("message_color", ""), snap.get("progress_color", ""))
                if last_color_sig[0] != sig:
                    last_color_sig[0] = sig
                    update_all_color_dots(*sig)

    delegate = TimerMenuDelegate.alloc().init()
    preview_win.setDelegate_(delegate)

    # 注册本地 + 全局快捷键：全屏输出时按 Esc 或 F11 随时立刻退出全屏
    try:
        from AppKit import NSEvent, NSKeyDownMask

        def _handle_local_key(event: Any) -> Any:
            try:
                kc = int(event.keyCode())
                if engine.window_open and kc in (53, 103):  # Esc / F11
                    exit_fullscreen_now()
                    return None
            except Exception:
                pass
            return event

        def _handle_global_key(event: Any) -> None:
            try:
                kc = int(event.keyCode())
                if engine.window_open and kc in (53, 103):  # Esc / F11
                    exit_fullscreen_now()
            except Exception:
                pass

        local_mon = NSEvent.addLocalMonitorForEventsMatchingMask_handler_(NSKeyDownMask, _handle_local_key)
        global_mon = NSEvent.addGlobalMonitorForEventsMatchingMask_handler_(NSKeyDownMask, _handle_global_key)
        _MAC_TIMER_REFS.extend([local_mon, global_mon])
    except Exception:
        pass

    # Row 1: 5 / 10 / 20 / 30 分
    preset_row1 = [make_dark_btn(f"{m}分", "actPresetMin:", delegate, tag=m, font_sz=14.0) for m in (5, 10, 20, 30)]
    for b in preset_row1:
        dock_view.addSubview_(b)

    # Row 2: 40 / 50 / 60 分 + 紧凑短自定义输入框 & 设定
    preset_row2 = [make_dark_btn(f"{m}分", "actPresetMin:", delegate, tag=m, font_sz=14.0) for m in (40, 50, 60)]
    for b in preset_row2:
        dock_view.addSubview_(b)
    custom_min_input = make_dark_input(NSMakeRect(0, 0, 52, 32), text="15", align=NSTextAlignmentCenter, font_sz=14.0)
    custom_min_input.setTarget_(delegate)
    custom_min_input.setAction_("actSetCustomMin:")
    dock_view.addSubview_(custom_min_input)
    btn_set_custom = make_dark_btn("设定", "actSetCustomMin:", delegate, bg_hex="#0c2d48", fg_hex="#38bdf8", border_hex="#0284c7", font_sz=13.5)
    dock_view.addSubview_(btn_set_custom)

    # Row 3: -1分 / +1分 + 「系统时间」开关
    btn_sub_min = make_dark_btn("-1分", "actSubMin:", delegate, font_sz=13.5)
    btn_add_min = make_dark_btn("+1分", "actAddMin:", delegate, font_sz=13.5)
    btn_clock = make_dark_btn("○ 系统时间", "toggleShowClock:", delegate, bg_hex="#242c38", fg_hex="#94a3b8", border_hex="#3d4859", font_sz=13.0)
    dock_view.addSubview_(btn_sub_min)
    dock_view.addSubview_(btn_add_min)
    dock_view.addSubview_(btn_clock)

    # Row 4: 三组颜色自定义（数字色 / 消息色 / 进度色）
    def make_color_group(title: str, action: str) -> Tuple[Any, List[Any]]:
        lbl = build_label(NSMakeRect(0, 0, 36, 20), 11.5, bold=True, align=NSTextAlignmentLeft)
        lbl.setStringValue_(title)
        lbl.setTextColor_(make_nscolor("#94a3b8", 1.0))
        dock_view.addSubview_(lbl)
        btns = []
        for idx, _p in enumerate(COLOR_PRESETS):
            cb = NSButton.alloc().initWithFrame_(NSMakeRect(0, 0, 18, 18))
            cb.setTitle_("")
            cb.setBordered_(False)
            cb.setWantsLayer_(True)
            cb.layer().setCornerRadius_(9.0)
            cb.setTarget_(delegate)
            cb.setAction_(action)
            cb.setTag_(idx)
            dock_view.addSubview_(cb)
            btns.append(cb)
        return lbl, btns

    color_lbl, color_btns = make_color_group("数字:", "actPickColor:")
    msg_color_lbl, msg_color_btns = make_color_group("消息:", "actPickMsgColor:")
    prog_color_lbl, prog_color_btns = make_color_group("进度:", "actPickProgColor:")
    update_all_color_dots(engine.text_color, engine.message_color, engine.progress_color)

    # Row 5: 主控突出大键（▶ 开始 / ⏸ 暂停 / ↺ 重置 / ○ 输出）
    btn_start = make_dark_btn("▶ 开始", "actStart:", delegate, bg_hex="#10b981", fg_hex="#ffffff", border_hex="#34d399", font_sz=15.0)
    btn_pause = make_dark_btn("⏸ 暂停", "actPause:", delegate, bg_hex="#263348", fg_hex="#f8fafc", border_hex="#3d506b", font_sz=15.0)
    btn_reset = make_dark_btn("↺ 重置", "actStop:", delegate, bg_hex="#3b1622", fg_hex="#fb7185", border_hex="#be123c", font_sz=15.0)
    btn_output = make_dark_btn("○ 输出", "toggleWindowOpen:", delegate, bg_hex="#242c38", fg_hex="#94a3b8", border_hex="#3d4859", font_sz=14.5)
    ctrl_btns = [btn_start, btn_pause, btn_reset, btn_output]
    for b in ctrl_btns:
        dock_view.addSubview_(b)

    # Row 6: 纯空白发文字框 + 发送 + 清除
    msg_input = make_dark_input(NSMakeRect(14, 12, 340, 32), text="", align=NSTextAlignmentLeft, font_sz=13.5)
    msg_input.setTarget_(delegate)
    msg_input.setAction_("actSendMsg:")
    dock_view.addSubview_(msg_input)

    btn_send_msg = make_dark_btn("发送", "actSendMsg:", delegate, bg_hex="#0c2d48", fg_hex="#38bdf8", border_hex="#0284c7", font_sz=13.5)
    btn_clr_msg = make_dark_btn("清除", "actClearMsg:", delegate, font_sz=13.5)
    dock_view.addSubview_(btn_send_msg)
    dock_view.addSubview_(btn_clr_msg)

    def layout_preview() -> None:
        bf = pcontent.bounds()
        cw, ch = bf.size.width, bf.size.height
        mon_h = max(140.0, ch - DOCK_H - 22.0)
        mon_w = max(260.0, cw - 28.0)
        monitor_box.setFrame_(NSMakeRect(14, DOCK_H + 10, mon_w, mon_h))

        # 监看区排版：右上系统时间、上方消息、中间数字、下方进度条
        clk_font = max(11.0, min(mon_w * 0.025, mon_h * 0.085))
        p_clock_label.setFont_(make_mono_font(clk_font, False))
        p_clock_label.setFrame_(NSMakeRect(mon_w - 130, mon_h - max(24.0, clk_font + 10), 118, max(20.0, clk_font + 6)))

        m_font = max(13.0, min(mon_w * 0.042, mon_h * 0.12))
        p_msg_label.setFont_(make_mono_font(m_font, True))
        p_msg_label.setFrame_(NSMakeRect(14, mon_h * 0.72, mon_w - 28, max(24.0, mon_h * 0.16)))

        t_font = max(36.0, min(mon_w * 0.165, mon_h * 0.44))
        p_time_label.setFont_(make_mono_font(t_font, True))
        p_time_label.setFrame_(NSMakeRect(8, mon_h * 0.24, mon_w - 16, mon_h * 0.48))

        p_track.setFrame_(NSMakeRect(28, mon_h * 0.14, max(80.0, mon_w - 56), 7))

        dock_view.setFrame_(NSMakeRect(0, 0, cw, DOCK_H))
        gap = 8.0
        pad = 14.0
        col_w = (cw - pad * 2.0 - gap * 3.0) / 4.0

        # Row 1 (y=206): 5/10/20/30分
        for i, b in enumerate(preset_row1):
            b.setFrame_(NSMakeRect(pad + i * (col_w + gap), 206, col_w, 34))

        # Row 2 (y=166): 40/50/60分 + 紧凑自定义[15][设定]
        for i, b in enumerate(preset_row2):
            b.setFrame_(NSMakeRect(pad + i * (col_w + gap), 166, col_w, 34))
        c4_x = pad + 3.0 * (col_w + gap)
        set_w = min(56.0, col_w * 0.48)
        inp_w = max(36.0, col_w - set_w - 5.0)
        custom_min_input.setFrame_(NSMakeRect(c4_x, 168, inp_w, 30))
        btn_set_custom.setFrame_(NSMakeRect(c4_x + inp_w + 5.0, 166, set_w, 34))

        # Row 3 (y=128): -1分 / +1分 + 「系统时间」开关
        btn_sub_min.setFrame_(NSMakeRect(pad, 128, col_w, 32))
        btn_add_min.setFrame_(NSMakeRect(pad + col_w + gap, 128, col_w, 32))
        btn_clock.setFrame_(NSMakeRect(pad + (col_w + gap) * 3.0, 128, col_w, 32))

        # Row 4 (y=94): 三组颜色自定义（数字 / 消息 / 进度）等分三栏
        grp_w = (cw - pad * 2.0 - gap * 2.0) / 3.0
        dot_sz = 18.0
        dot_gap = max(3.0, min(5.0, (grp_w - 38.0 - 6.0 * dot_sz) / 5.0))
        for gi, (lbl, btns) in enumerate([(color_lbl, color_btns), (msg_color_lbl, msg_color_btns), (prog_color_lbl, prog_color_btns)]):
            gx = pad + gi * (grp_w + gap)
            lbl.setFrame_(NSMakeRect(gx, 95, 34, 20))
            for di, b in enumerate(btns):
                b.setFrame_(NSMakeRect(gx + 35 + di * (dot_sz + dot_gap), 96, dot_sz, dot_sz))

        # Row 5 (y=48): ▶ 开始 / ⏸ 暂停 / ↺ 重置 / ○ 输出
        for i, b in enumerate(ctrl_btns):
            b.setFrame_(NSMakeRect(pad + i * (col_w + gap), 48, col_w, 38))

        # Row 6 (y=10): 纯空白发文字框 + 发送 + 清除
        btn_clr_msg.setFrame_(NSMakeRect(cw - pad - 58, 10, 58, 32))
        btn_send_msg.setFrame_(NSMakeRect(cw - pad - 58 - 6 - 58, 10, 58, 32))
        msg_input.setFrame_(NSMakeRect(pad, 11, max(120.0, cw - pad * 2.0 - 128), 30))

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
        "显示 / 隐藏预览窗", "togglePreviewWin:", ""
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
        "切换输出（Esc / F11 / 双击退出全屏）", "toggleWindowOpen:", ""
    )
    win_item.setTarget_(delegate)
    menu.addItem_(win_item)
    menu.addItem_(NSMenuItem.separatorItem())

    for i, scr in enumerate(screens):
        fr = scr.frame()
        label = f"输出到屏幕 {i + 1}（{'主屏' if i == 0 else '扩展屏'} {int(fr.size.width)}×{int(fr.size.height)}）"
        si = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(label, "selectScreen:", "")
        si.setTag_(i)
        si.setTarget_(delegate)
        menu.addItem_(si)

    menu.addItem_(NSMenuItem.separatorItem())
    quit_item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_("退出演讲倒计时", "quitApp:", "q")
    quit_item.setTarget_(delegate)
    menu.addItem_(quit_item)
    status_item.setMenu_(menu)

    ui_timer = NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
        0.08, delegate, "onUiTick:", None, True
    )
    _MAC_TIMER_REFS.extend([
        big_win, preview_win, status_item, menu, delegate, ui_timer,
        clock_label, time_label, track_view, fill_view, msg_label,
        monitor_box, p_clock_label, p_time_label, p_track, p_fill, p_msg_label,
        dock_view, custom_min_input, btn_set_custom, btn_sub_min, btn_add_min, btn_clock,
        msg_input, btn_send_msg, btn_clr_msg, color_lbl, msg_color_lbl, prog_color_lbl,
        *preset_row1, *preset_row2, *ctrl_btns, *color_btns, *msg_color_btns, *prog_color_btns,
    ])
    app.run()


# ==============================================================================
# Windows 原生：暗黑座舱可缩放预览窗 + 扩展屏全屏大屏 + 系统托盘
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

    # ---------- 1. 主屏可缩放预览窗（标题简洁：演讲倒计时） ----------
    root = tk.Tk()
    root.title("演讲倒计时")
    root.geometry("660x520")
    root.minsize(580, 460)
    root.configure(bg="#0b101b")

    def on_preview_close() -> None:
        root.withdraw()

    root.protocol("WM_DELETE_WINDOW", on_preview_close)

    # 顶部纯净全黑监看画布（无任何多余状态文字）
    p_canvas = tk.Canvas(root, bg="#000000", highlightthickness=1, highlightbackground="#1f3a52")
    p_canvas.pack(fill="both", expand=True, padx=12, pady=(12, 8))

    # 底部固定暗黑座舱操控栏
    dock = tk.Frame(root, bg="#0b101b")
    dock.pack(fill="x", padx=12, pady=(0, 12))

    btn_style = {
        "bg": "#111a2b", "fg": "#eef4ff", "activebackground": "#1d2c47",
        "activeforeground": "#ffffff", "relief": "flat", "bd": 0,
        "highlightthickness": 1, "highlightbackground": "#25354c",
        "font": ("Microsoft YaHei UI", 10, "bold"), "padx": 8, "pady": 6, "cursor": "hand2",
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

    def do_toggle_output() -> None:
        new_open = not engine.window_open
        engine.set_window_open(new_open)
        server.broadcast_now()

    def do_toggle_clock() -> None:
        engine.set_show_clock(not engine.show_clock)
        server.broadcast_now()

    top_var = tk.BooleanVar(value=False)

    def do_toggle_top() -> None:
        root.attributes("-topmost", bool(top_var.get()))

    # Row 1: 5 / 10 / 20 / 30 分
    r_p1 = tk.Frame(dock, bg="#0b101b")
    r_p1.pack(fill="x", pady=(0, 6))
    for i, m in enumerate((5, 10, 20, 30)):
        r_p1.columnconfigure(i, weight=1, uniform="p1")
        tk.Button(r_p1, text=f"{m}分", command=lambda mm=m: do_preset(mm), **btn_style).grid(row=0, column=i, sticky="ew", padx=(0 if i == 0 else 4, 0))

    # Row 2: 40 / 50 / 60 分 + 紧凑短自定义输入框 & 设定
    r_p2 = tk.Frame(dock, bg="#0b101b")
    r_p2.pack(fill="x", pady=(0, 6))
    for i, m in enumerate((40, 50, 60)):
        r_p2.columnconfigure(i, weight=1, uniform="p2")
        tk.Button(r_p2, text=f"{m}分", command=lambda mm=m: do_preset(mm), **btn_style).grid(row=0, column=i, sticky="ew", padx=(0 if i == 0 else 4, 0))
    r_p2.columnconfigure(3, weight=1, uniform="p2")
    custom_box = tk.Frame(r_p2, bg="#111a2b", highlightthickness=1, highlightbackground="#25354c")
    custom_box.grid(row=0, column=3, sticky="ew", padx=(4, 0))
    custom_min_entry = tk.Entry(
        custom_box, width=4, bg="#0b101b", fg="#f8fafc", insertbackground="#38bdf8",
        justify="center", relief="flat", font=("Consolas", 11, "bold"),
    )
    custom_min_entry.insert(0, "15")
    custom_min_entry.pack(side="left", fill="both", expand=True, padx=(2, 2), pady=2)
    custom_min_entry.bind("<Return>", do_set_custom)
    tk.Button(
        custom_box, text="设定", bg="#0c2d48", fg="#38bdf8", activebackground="#0284c7",
        activeforeground="#ffffff", relief="flat", font=("Microsoft YaHei UI", 9, "bold"),
        padx=8, pady=5, cursor="hand2", command=do_set_custom,
    ).pack(side="right", padx=(0, 2), pady=2)

    # Row 3: -1分 / +1分 + 「系统时间」开关 + 置顶
    r_mid = tk.Frame(dock, bg="#0b101b")
    r_mid.pack(fill="x", pady=(0, 6))
    tk.Button(r_mid, text="-1分", command=lambda: do_adj(-60), **btn_style).pack(side="left", padx=(0, 5))
    tk.Button(r_mid, text="+1分", command=lambda: do_adj(60), **btn_style).pack(side="left", padx=(0, 10))
    btn_win_clock = tk.Button(
        r_mid, text="○ 系统时间", bg="#242c38", fg="#94a3b8", activebackground="#334155",
        activeforeground="#ffffff", relief="flat", highlightthickness=1, highlightbackground="#3d4859",
        font=("Microsoft YaHei UI", 9, "bold"), padx=10, pady=5, cursor="hand2", command=do_toggle_clock,
    )
    btn_win_clock.pack(side="left", padx=(0, 8))
    tk.Checkbutton(
        r_mid, text="置顶", variable=top_var, command=do_toggle_top,
        bg="#0b101b", fg="#cbd5e1", selectcolor="#1a2538",
        activebackground="#0b101b", activeforeground="#ffffff",
        font=("Microsoft YaHei UI", 9),
    ).pack(side="right")

    # Row 4: 三组颜色自定义（数字色 / 消息色 / 进度色）
    r_colors = tk.Frame(dock, bg="#0b101b")
    r_colors.pack(fill="x", pady=(0, 7))
    for i in range(3):
        r_colors.columnconfigure(i, weight=1, uniform="cgrp")

    def build_color_group(col_idx: int, label_txt: str, on_pick: Any, on_custom: Any, default_dot: str) -> None:
        fr = tk.Frame(r_colors, bg="#0b101b")
        fr.grid(row=0, column=col_idx, sticky="w", padx=(0 if col_idx == 0 else 6, 0))
        tk.Label(fr, text=label_txt, bg="#0b101b", fg="#94a3b8", font=("Microsoft YaHei UI", 8, "bold")).pack(side="left", padx=(0, 2))
        for _cname, chex in COLOR_PRESETS:
            sw_bg = chex or default_dot
            tk.Button(
                fr, text="●", bg="#0b101b", fg=sw_bg, activebackground="#1a2538",
                activeforeground=sw_bg, relief="flat", font=("Microsoft YaHei UI", 11, "bold"),
                padx=1, pady=0, cursor="hand2", command=lambda h=chex: on_pick(h),
            ).pack(side="left")
        tk.Button(
            fr, text="自选", bg="#1e293b", fg="#cbd5e1", relief="flat",
            font=("Microsoft YaHei UI", 8), padx=4, pady=1, cursor="hand2", command=on_custom,
        ).pack(side="left", padx=(2, 0))

    def pick_text_color(hx: str) -> None:
        engine.set_text_color(hx)
        server.broadcast_now()

    def pick_text_custom() -> None:
        res = colorchooser.askcolor(title="选择倒计时数字颜色", initialcolor=engine.text_color or "#38bdf8")
        if res and res[1]:
            engine.set_text_color(res[1])
            server.broadcast_now()

    def pick_msg_color(hx: str) -> None:
        engine.set_message_color(hx or "#ffffff")
        server.broadcast_now()

    def pick_msg_custom() -> None:
        res = colorchooser.askcolor(title="选择消息提示文字颜色", initialcolor=engine.message_color or "#fbbf24")
        if res and res[1]:
            engine.set_message_color(res[1])
            server.broadcast_now()

    def pick_prog_color(hx: str) -> None:
        engine.set_progress_color(hx)
        server.broadcast_now()

    def pick_prog_custom() -> None:
        res = colorchooser.askcolor(title="选择进度条颜色", initialcolor=engine.progress_color or "#38bdf8")
        if res and res[1]:
            engine.set_progress_color(res[1])
            server.broadcast_now()

    build_color_group(0, "数字:", pick_text_color, pick_text_custom, "#f8fafc")
    build_color_group(1, "消息:", pick_msg_color, pick_msg_custom, "#fbbf24")
    build_color_group(2, "进度:", pick_prog_color, pick_prog_custom, "#38bdf8")

    # Row 5: 主控突出大键（▶ 开始 / ⏸ 暂停 / ↺ 重置 / ○ 输出）
    r_ctrl = tk.Frame(dock, bg="#0b101b")
    r_ctrl.pack(fill="x", pady=(0, 7))
    for i in range(4):
        r_ctrl.columnconfigure(i, weight=1, uniform="ctrl")
    tk.Button(
        r_ctrl, text="▶ 开始", bg="#10b981", fg="#ffffff", activebackground="#059669",
        activeforeground="#ffffff", relief="flat", font=("Microsoft YaHei UI", 11, "bold"),
        pady=8, cursor="hand2", command=do_start,
    ).grid(row=0, column=0, sticky="ew", padx=(0, 4))
    tk.Button(
        r_ctrl, text="⏸ 暂停", bg="#263348", fg="#f8fafc", activebackground="#334561",
        activeforeground="#ffffff", relief="flat", font=("Microsoft YaHei UI", 11, "bold"),
        pady=8, cursor="hand2", command=do_pause,
    ).grid(row=0, column=1, sticky="ew", padx=2)
    tk.Button(
        r_ctrl, text="↺ 重置", bg="#3b1622", fg="#fb7185", activebackground="#521d2e",
        activeforeground="#ffffff", relief="flat", highlightthickness=1, highlightbackground="#be123c",
        font=("Microsoft YaHei UI", 11, "bold"), pady=8, cursor="hand2", command=do_stop,
    ).grid(row=0, column=2, sticky="ew", padx=2)
    btn_win_output = tk.Button(
        r_ctrl, text="○ 输出", bg="#242c38", fg="#94a3b8", activebackground="#334155",
        activeforeground="#ffffff", relief="flat", highlightthickness=1, highlightbackground="#3d4859",
        font=("Microsoft YaHei UI", 11, "bold"), pady=8, cursor="hand2", command=do_toggle_output,
    )
    btn_win_output.grid(row=0, column=3, sticky="ew", padx=(4, 0))

    # Row 6: 纯空白发文字框 + 发送 + 清除
    r_msg = tk.Frame(dock, bg="#0b101b")
    r_msg.pack(fill="x")
    msg_entry = tk.Entry(
        r_msg, bg="#0f1726", fg="#f8fafc", insertbackground="#38bdf8",
        relief="flat", highlightthickness=1, highlightbackground="#25354c",
        font=("Microsoft YaHei UI", 10),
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
        r_msg, text="发送", bg="#0c2d48", fg="#38bdf8", activebackground="#0284c7",
        activeforeground="#ffffff", relief="flat", highlightthickness=1, highlightbackground="#0284c7",
        font=("Microsoft YaHei UI", 10, "bold"), padx=12, pady=5, cursor="hand2",
        command=do_send_msg,
    ).pack(side="left", padx=(0, 5))
    tk.Button(r_msg, text="清除", command=do_clear_msg, **btn_style).pack(side="left")

    # ---------- 2. 扩展屏全屏大屏窗口（Toplevel） ----------
    big_win = tk.Toplevel(root)
    big_win.title("演讲倒计时")
    big_win.configure(bg="#000000")
    big_win.overrideredirect(True)
    big_win.attributes("-topmost", True)

    monitors = _get_windows_monitors()
    has_extended = len(monitors) > 1
    engine.has_extended = has_extended
    engine.set_window_open(False)
    win_shown_state = [False]
    win_out_visual = [None]
    win_clk_visual = [None]
    last_open_ts = [0.0]

    def apply_monitor(idx: int) -> None:
        if monitors:
            target = monitors[idx] if 0 <= idx < len(monitors) else (monitors[1] if len(monitors) > 1 else monitors[0])
            big_win.geometry(f"{target['w']}x{target['h']}+{target['x']}+{target['y']}")
        else:
            sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
            big_win.geometry(f"{sw}x{sh}+0+0")

    apply_monitor(engine.screen_index)
    big_win.withdraw()

    def hide_big_window(_event: Any = None) -> None:
        if engine.window_open or win_shown_state[0]:
            engine.set_window_open(False)
            win_shown_state[0] = False
            big_win.withdraw()
            server.broadcast_now()

    def quit_all(_event: Any = None) -> None:
        server.request_stop()
        root.destroy()

    # 预览窗与全屏窗双端绑定 Esc / F11 / 双击 / 右键退出全屏
    big_win.bind("<Escape>", hide_big_window)
    big_win.bind("<F11>", hide_big_window)
    big_win.bind("<Alt-F4>", quit_all)
    root.bind("<Escape>", hide_big_window)
    root.bind("<F11>", hide_big_window)

    big_canvas = tk.Canvas(big_win, bg="#000000", highlightthickness=0)
    big_canvas.pack(fill="both", expand=True)
    big_canvas.bind("<Double-Button-1>", hide_big_window)
    big_canvas.bind("<Button-3>", hide_big_window)

    try:
        import ctypes as _win_ctypes
        _get_async_key = _win_ctypes.windll.user32.GetAsyncKeyState
    except Exception:
        _get_async_key = None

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
        if not snap["visible"]:
            return

        fg = resolve_tk_fg(snap)
        msg_fg = snap.get("message_display_hex") or "#fbbf24"
        prog_fg = snap.get("progress_display_hex") or fg

        # 右上角柔和系统时间（开启开关时显示）
        if snap.get("show_clock"):
            clk_px = max(11 if is_preview else 20, int(min(w * 0.024, h * (0.08 if is_preview else 0.04))))
            pad_x = max(12, int(w * 0.03))
            pad_y = max(8, int(h * 0.04))
            cv.create_text(
                w - pad_x, pad_y,
                anchor="ne",
                text=snap.get("system_time", ""),
                fill="#94a3b8",
                font=("Consolas", clk_px, "bold"),
            )

        # 上方区域：自定义颜色消息文字提示
        if snap["message"]:
            msg_px = max(12 if is_preview else 24, int(min(w * 0.042, h * (0.11 if is_preview else 0.068))))
            cv.create_text(
                w // 2, int(h * 0.21),
                text=snap["message"],
                fill=msg_fg,
                font=("Microsoft YaHei UI", msg_px, "bold"),
            )

        # 中央区域：超大倒计时数字
        scale_w = 0.165 if is_preview else 0.18
        font_px = max(30 if is_preview else 48, int(min(w * scale_w, h * (0.42 if is_preview else 0.34))))
        cv.create_text(
            w // 2, int(h * 0.51),
            text=snap["formatted"],
            fill=fg,
            font=("Consolas", font_px, "bold"),
        )

        # 下方区域：自定义颜色进度条
        bx1, bx2 = int(w * (0.08 if is_preview else 0.12)), int(w * (0.92 if is_preview else 0.88))
        by1 = int(h * 0.77)
        by2 = by1 + max(6 if is_preview else 10, int(h * 0.022))
        cv.create_rectangle(bx1, by1, bx2, by2, fill="#1e293b", outline="")
        fill_x = bx1 + int((bx2 - bx1) * snap["progress"])
        if fill_x > bx1:
            cv.create_rectangle(bx1, by1, fill_x, by2, fill=prog_fg, outline="")

    def refresh_ui() -> None:
        # 全局快捷键监听：全屏输出开启时，按 Esc 或 F11 无论焦点在哪都立即退出全屏
        if engine.window_open and _get_async_key is not None and (time.monotonic() - last_open_ts[0] > 0.35):
            try:
                esc_down = bool(_get_async_key(0x1B) & 0x8000)   # VK_ESCAPE
                f11_down = bool(_get_async_key(0x7A) & 0x8000)   # VK_F11
                if esc_down or f11_down:
                    hide_big_window()
            except Exception:
                pass

        snap = engine.snapshot()
        want_open = bool(snap.get("window_open", False))
        if want_open != win_shown_state[0]:
            win_shown_state[0] = want_open
            if want_open:
                last_open_ts[0] = time.monotonic()
                apply_monitor(engine.screen_index)
                big_win.deiconify()
                big_win.lift()
            else:
                big_win.withdraw()

        if win_out_visual[0] != want_open:
            win_out_visual[0] = want_open
            if want_open:
                btn_win_output.configure(text="● 输出", bg="#10b981", fg="#ffffff", highlightbackground="#34d399")
            else:
                btn_win_output.configure(text="○ 输出", bg="#242c38", fg="#94a3b8", highlightbackground="#3d4859")

        want_clk = bool(snap.get("show_clock", False))
        if win_clk_visual[0] != want_clk:
            win_clk_visual[0] = want_clk
            if want_clk:
                btn_win_clock.configure(text="● 系统时间", bg="#10b981", fg="#ffffff", highlightbackground="#34d399")
            else:
                btn_win_clock.configure(text="○ 系统时间", bg="#242c38", fg="#94a3b8", highlightbackground="#3d4859")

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
                engine.set_window_open(not engine.window_open)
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
                pystray.MenuItem("显示 / 隐藏预览窗", toggle_preview),
                pystray.MenuItem("切换输出（Esc / F11 / 双击退出全屏）", toggle_win),
                pystray.Menu.SEPARATOR,
            ]
            for i, mon in enumerate(monitors):
                tag = "主屏" if i == 0 else f"扩展屏 {i + 1}"
                items.append(pystray.MenuItem(f"输出到 {tag} ({mon['w']}×{mon['h']})", pick_mon(i)))
            items.extend([pystray.Menu.SEPARATOR, pystray.MenuItem("退出演讲倒计时", do_quit)])

            tray = pystray.Icon("StarOrbitTimer", img, f"演讲倒计时 ({get_local_ip()}:{WS_PORT})", pystray.Menu(*items))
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
