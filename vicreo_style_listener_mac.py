import asyncio
import base64
import io
import json
import os
import platform
import re
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import websockets

WS_HOST = "0.0.0.0"
WS_PORT = 8765
HTTP_PORT = 8766
TCP_PORT = 10001
DEFAULT_FOLDER_NAME = "演讲文件"
CONFIG_FILE_NAME = ".vicreo_listener_state.json"
CONTROLLER_HTML_NAME = "PPT+Keynote_远程控制.html"
SUPPORTED_EXTS = {".ppt", ".pptx", ".pps", ".ppsx", ".key", ".dps"}

# 默认优先使用原生 AppleScript 跳转（无需辅助功能权限、不受中文输入法干扰），失败时自动降级到硬件键码模拟。
# 如果某版本 macOS/软件在全屏放映时原生接口无画面刷新，可改为 True 强制优先走硬件键码模拟（需授权辅助功能）。
PREFER_KEYCODE_JUMP = False

# macOS ANSI 物理键盘数字与导航键码（直接发送物理键码，尽量规避输入法字符映射问题）
MAC_DIGIT_KEYCODES = {
    "0": 29,
    "1": 18,
    "2": 19,
    "3": 20,
    "4": 21,
    "5": 23,
    "6": 22,
    "7": 26,
    "8": 28,
    "9": 25,
}
MAC_KEYCODE_RETURN = 36
MAC_KEYCODE_HOME = 115   # 等效 Fn + 左箭头
MAC_KEYCODE_END = 119    # 等效 Fn + 右箭头


def get_desktop_dir() -> Path:
    home = Path.home()
    candidates = [
        home / "Desktop",
        home / "OneDrive" / "Desktop",
        home / "桌面",
    ]
    for p in candidates:
        if p.exists() and p.is_dir():
            return p
    desktop = home / "Desktop"
    desktop.mkdir(parents=True, exist_ok=True)
    return desktop


def get_state_file_path() -> Path:
    if getattr(sys, "frozen", False):
        return Path.home() / CONFIG_FILE_NAME
    return Path(__file__).resolve().parent / CONFIG_FILE_NAME


def load_state() -> Dict[str, Any]:
    state_path = get_state_file_path()
    if state_path.exists():
        try:
            data = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {}


def save_state(data: Dict[str, Any]) -> None:
    state_path = get_state_file_path()
    try:
        state_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def ensure_watched_desktop_folder() -> Path:
    """
    运行后自动在桌面创建默认文件夹；
    若用户已在桌面将该文件夹重命名，通过记录的路径优先追踪用户修改后的文件夹名。
    """
    desktop = get_desktop_dir()
    saved = load_state()
    last_watched = saved.get("watched_folder")

    if last_watched:
        candidate = Path(last_watched)
        if candidate.exists() and candidate.is_dir():
            return candidate

    default_path = desktop / DEFAULT_FOLDER_NAME
    default_path.mkdir(parents=True, exist_ok=True)
    saved["watched_folder"] = str(default_path)
    save_state(saved)
    return default_path


def is_temp_or_hidden_name(name: str) -> bool:
    if not name:
        return True
    if name.startswith(".") or name.startswith("~$") or name.startswith("~"):
        return True
    return False


def estimate_pages(file_path: Path) -> int:
    ext = file_path.suffix.lower()
    if ext == ".pptx":
        try:
            import zipfile
            import xml.etree.ElementTree as ET

            with zipfile.ZipFile(file_path, "r") as zf:
                slides = [
                    name for name in zf.namelist()
                    if name.startswith("ppt/slides/slide") and name.endswith(".xml")
                ]
                if slides:
                    return len(slides)
                pres = zf.read("ppt/presentation.xml")
                root = ET.fromstring(pres)
                sld_ids = [el for el in root.iter() if el.tag.endswith("sldId")]
                if sld_ids:
                    return len(sld_ids)
        except Exception:
            pass
    # 对于 .key / .ppt，未打开前先返回 0，避免误把估算页数当成末页；打开或放映后由真实总页数覆盖
    return 0


_THUMBNAIL_CACHE: Dict[str, Tuple[float, int, str]] = {}


def _compress_thumb_bytes(raw: bytes, mime: str) -> Tuple[bytes, str]:
    if len(raw) <= 48 * 1024:
        return raw, mime
    try:
        from io import BytesIO
        from PIL import Image

        with Image.open(BytesIO(raw)) as im:
            im = im.convert("RGB")
            im.thumbnail((420, 260))
            buf = BytesIO()
            im.save(buf, format="JPEG", quality=75, optimize=True)
            return buf.getvalue(), "image/jpeg"
    except Exception:
        return raw, mime


def extract_slide_thumbnail(file_path: Path) -> str:
    """提取 .pptx / .ppsx / .key 内置首页缩略图（base64 data URI），带 mtime 缓存且严格限流。"""
    ext = file_path.suffix.lower()
    if ext not in {".pptx", ".ppsx", ".key"}:
        return ""
    try:
        resolved = str(file_path.resolve())
        st = file_path.stat()
        mtime = st.st_mtime
        fsize = st.st_size
    except Exception:
        return ""

    cached = _THUMBNAIL_CACHE.get(resolved)
    if cached and cached[0] == mtime and cached[1] == fsize:
        return cached[2]

    import base64
    import zipfile

    raw_bytes: Optional[bytes] = None
    mime = "image/jpeg"

    try:
        if ext in {".pptx", ".ppsx"} and file_path.is_file():
            with zipfile.ZipFile(file_path, "r") as zf:
                names_lower = {n.lower(): n for n in zf.namelist()}
                for cand in ("docprops/thumbnail.jpeg", "docprops/thumbnail.jpg", "docprops/thumbnail.png"):
                    hit = names_lower.get(cand)
                    if hit:
                        raw_bytes = zf.read(hit)
                        mime = "image/png" if hit.lower().endswith(".png") else "image/jpeg"
                        break
        elif ext == ".key":
            key_candidates = (
                "preview-web.jpg",
                "preview.jpg",
                "quicklook/thumbnail.jpg",
                "quicklook/preview.jpg",
                "preview-micro.jpg",
                "preview.png",
            )
            if file_path.is_dir():
                for cand in key_candidates:
                    for rel in (cand, cand.title(), "QuickLook/Thumbnail.jpg", "QuickLook/Preview.jpg"):
                        p = file_path / rel
                        if p.exists() and p.is_file():
                            raw_bytes = p.read_bytes()
                            mime = "image/png" if p.suffix.lower() == ".png" else "image/jpeg"
                            break
                    if raw_bytes:
                        break
            elif file_path.is_file():
                with zipfile.ZipFile(file_path, "r") as zf:
                    names_lower = {n.lower(): n for n in zf.namelist()}
                    for cand in key_candidates:
                        hit = names_lower.get(cand)
                        if hit:
                            raw_bytes = zf.read(hit)
                            mime = "image/png" if hit.lower().endswith(".png") else "image/jpeg"
                            break
    except Exception:
        raw_bytes = None

    data_uri = ""
    if raw_bytes:
        raw_bytes, mime = _compress_thumb_bytes(raw_bytes, mime)
        if len(raw_bytes) <= 220 * 1024:
            b64 = base64.b64encode(raw_bytes).decode("ascii")
            data_uri = f"data:{mime};base64,{b64}"

    _THUMBNAIL_CACHE[resolved] = (mtime, fsize, data_uri)
    return data_uri


_LIVE_PREVIEW_CACHE: Dict[str, Any] = {"key": None, "ts": 0.0, "data": "", "fail_until": 0.0}
_LIVE_PREVIEW_LOCK = threading.Lock()

MAC_CG_FLAG_SHIFT = 0x00020000
MAC_CG_FLAG_OPTION = 0x00080000
MAC_CG_FLAG_COMMAND = 0x00100000


def _mac_is_accessibility_trusted() -> bool:
    if platform.system().lower() != "darwin":
        return True
    try:
        import ctypes
        app_svc = ctypes.CDLL("/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices")
        app_svc.AXIsProcessTrusted.restype = ctypes.c_bool
        return bool(app_svc.AXIsProcessTrusted())
    except Exception:
        return False


def _mac_has_screen_capture_access() -> bool:
    """静默检测 macOS 录屏权限，绝对不会触发系统弹窗。"""
    if platform.system().lower() != "darwin":
        return True
    try:
        import ctypes
        cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        cg.CGPreflightScreenCaptureAccess.restype = ctypes.c_bool
        return bool(cg.CGPreflightScreenCaptureAccess())
    except Exception:
        return False


def _mac_post_key_cgevent(keycode: int, flags: int = 0) -> bool:
    """使用原生 CoreGraphics 发送物理按键事件（绕过 System Events 自动化权限，仅需辅助功能）。"""
    if platform.system().lower() != "darwin":
        return False
    try:
        import ctypes
        cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        cg.CGEventCreateKeyboardEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint16, ctypes.c_bool]
        cg.CGEventCreateKeyboardEvent.restype = ctypes.c_void_p
        cg.CGEventSetFlags.argtypes = [ctypes.c_void_p, ctypes.c_uint64]
        cg.CGEventSetFlags.restype = None
        cg.CGEventPost.argtypes = [ctypes.c_uint32, ctypes.c_void_p]
        cg.CGEventPost.restype = None
        cf.CFRelease.argtypes = [ctypes.c_void_p]
        cf.CFRelease.restype = None

        ev_down = cg.CGEventCreateKeyboardEvent(None, int(keycode), True)
        ev_up = cg.CGEventCreateKeyboardEvent(None, int(keycode), False)
        if not ev_down or not ev_up:
            return False
        if flags:
            cg.CGEventSetFlags(ev_down, int(flags))
            cg.CGEventSetFlags(ev_up, int(flags))
        cg.CGEventPost(0, ev_down)
        time.sleep(0.03)
        cg.CGEventPost(0, ev_up)
        cf.CFRelease(ev_down)
        cf.CFRelease(ev_up)
        return True
    except Exception as exc:
        print(f"[CGEVENT ERR] {exc}")
        return False


def _capture_live_preview_cached(active_file: str, status: str, cur: int) -> str:
    """
    轻量按需实时页面画面抓图（在后台线程异步触发，绝不阻塞翻页与主控指令）：
    - macOS 下先静默检查 CGPreflightScreenCaptureAccess()，未授权直接跳过，绝不弹系统录屏提示窗；
    - 优先截取扩展大屏（观众画面），无扩展屏时回退主屏；
    - 压缩为 360x204 JPEG（约 15~25KB），对播控电脑与局域网零负担。
    """
    if status != "playing":
        return ""
    now = time.time()
    cache_key = (active_file or "", int(cur or 0))
    if _LIVE_PREVIEW_CACHE["key"] == cache_key and (now - _LIVE_PREVIEW_CACHE["ts"]) < 3.5:
        return str(_LIVE_PREVIEW_CACHE["data"] or "")
    if (now - _LIVE_PREVIEW_CACHE["ts"]) < 0.45:
        return str(_LIVE_PREVIEW_CACHE["data"] or "")
    if now < float(_LIVE_PREVIEW_CACHE.get("fail_until") or 0.0):
        return str(_LIVE_PREVIEW_CACHE["data"] or "")

    sys_name = platform.system().lower()
    if sys_name == "darwin" and not _mac_has_screen_capture_access():
        _LIVE_PREVIEW_CACHE["fail_until"] = now + 30.0
        return ""

    if not _LIVE_PREVIEW_LOCK.acquire(blocking=False):
        return str(_LIVE_PREVIEW_CACHE["data"] or "")

    data_uri = ""
    try:
        if sys_name == "darwin":
            import tempfile
            tmp_path = os.path.join(tempfile.gettempdir(), f"starorbit_live_{os.getpid()}.jpg")
            captured = False
            for disp in ("2", "1"):
                try:
                    res = subprocess.run(
                        ["screencapture", "-x", "-t", "jpg", "-D", disp, tmp_path],
                        capture_output=True,
                        timeout=1.2,
                    )
                    if res.returncode == 0 and os.path.exists(tmp_path) and os.path.getsize(tmp_path) > 1024:
                        captured = True
                        break
                except Exception:
                    break
            if captured:
                raw = b""
                try:
                    from PIL import Image  # type: ignore
                    with Image.open(tmp_path) as src_im:
                        im = src_im.convert("RGB")
                        im.thumbnail((360, 204))
                        buf = io.BytesIO()
                        im.save(buf, format="JPEG", quality=62, optimize=True)
                        raw = buf.getvalue()
                except Exception:
                    subprocess.run(["sips", "-Z", "360", "-s", "formatOptions", "62", tmp_path], capture_output=True, timeout=1.2)
                    raw = Path(tmp_path).read_bytes()
                try:
                    os.remove(tmp_path)
                except Exception:
                    pass
                if raw and len(raw) <= 120 * 1024:
                    data_uri = "data:image/jpeg;base64," + base64.b64encode(raw).decode("ascii")
            else:
                _LIVE_PREVIEW_CACHE["fail_until"] = time.time() + 15.0
        elif sys_name == "windows":
            from PIL import ImageGrab  # type: ignore
            im = None
            try:
                im_all = ImageGrab.grab(all_screens=True)
                import ctypes
                prim_w = ctypes.windll.user32.GetSystemMetrics(0)
                prim_h = ctypes.windll.user32.GetSystemMetrics(1)
                if im_all.width > prim_w + 100:
                    im = im_all.crop((prim_w, 0, im_all.width, min(im_all.height, prim_h)))
                else:
                    im = im_all
            except Exception:
                im = ImageGrab.grab()
            if im is not None:
                im = im.convert("RGB")
                im.thumbnail((360, 204))
                buf = io.BytesIO()
                im.save(buf, format="JPEG", quality=62, optimize=True)
                raw = buf.getvalue()
                if raw and len(raw) <= 120 * 1024:
                    data_uri = "data:image/jpeg;base64," + base64.b64encode(raw).decode("ascii")
    except Exception:
        data_uri = ""
        _LIVE_PREVIEW_CACHE["fail_until"] = time.time() + 15.0
    finally:
        _LIVE_PREVIEW_LOCK.release()

    _LIVE_PREVIEW_CACHE["key"] = cache_key
    _LIVE_PREVIEW_CACHE["ts"] = now
    if data_uri:
        _LIVE_PREVIEW_CACHE["data"] = data_uri
        _LIVE_PREVIEW_CACHE["fail_until"] = 0.0
    return data_uri


def scan_directory_tree(root_dir: Path, prefix: str = "") -> List[Dict[str, Any]]:
    nodes: List[Dict[str, Any]] = []
    try:
        entries = sorted(
            list(root_dir.iterdir()),
            key=lambda p: (0 if p.is_dir() else 1, p.name.lower()),
        )
    except Exception:
        return nodes

    for entry in entries:
        if is_temp_or_hidden_name(entry.name):
            continue
        rel_id = f"{prefix}/{entry.name}" if prefix else entry.name
        # macOS 上 .key 可能是单文件也可能是包目录（bundle），需优先识别后缀
        if entry.suffix.lower() in SUPPORTED_EXTS and (entry.is_file() or entry.suffix.lower() == ".key"):
            node: Dict[str, Any] = {
                "id": f"file_{rel_id}",
                "type": "file",
                "name": entry.name,
                "path": str(entry.resolve()),
                "pages": estimate_pages(entry) if entry.is_file() else 0,
            }
            thumb = extract_slide_thumbnail(entry)
            if thumb:
                node["thumbnail"] = thumb
            nodes.append(node)
        elif entry.is_dir():
            children = scan_directory_tree(entry, rel_id)
            nodes.append({
                "id": f"dir_{rel_id}",
                "type": "folder",
                "name": entry.name,
                "path": str(entry.resolve()),
                "expanded": True,
                "children": children,
            })
    return nodes


def _is_valid_lan_ipv4(ip: str) -> bool:
    if not ip:
        return False
    if ip.startswith(("127.", "0.", "255.")):
        return False
    return True


def _is_private_lan_ipv4(ip: str) -> bool:
    return (
        ip.startswith(("192.168.", "10."))
        or bool(re.match(r"^172\.(1[6-9]|2\d|3[0-1])\.", ip))
    )


_LOCAL_IPS_CACHE: Dict[str, Any] = {"ips": [], "ts": 0.0, "refreshing": False}
_LOCAL_IPS_LOCK = threading.Lock()
_CACHED_HOSTNAME: Optional[str] = None


def _probe_local_ips_now() -> List[str]:
    found: List[str] = []

    def add_ip(candidate: str) -> None:
        c = (candidate or "").strip()
        if _is_valid_lan_ipv4(c) and c not in found:
            found.append(c)

    # 1. UDP 路由表探测主出口 IP（纯内核路由查询，不发包，毫秒级）
    for target in ("223.5.5.5", "8.8.8.8"):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.settimeout(0.2)
            s.connect((target, 80))
            add_ip(s.getsockname()[0])
            s.close()
        except Exception:
            pass

    # 2. macOS 下只执行 1 次 ifconfig（一次性拿到 en0..en6 / bridge100 全部网卡 IP，避免 8 次串行 ipconfig 卡顿）
    if platform.system().lower() == "darwin":
        try:
            raw = subprocess.check_output(
                ["ifconfig"],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=1.0,
            )
            for m in re.findall(r"inet\s+(\d{1,3}(?:\.\d{1,3}){3})", raw):
                add_ip(m)
        except Exception:
            pass
    else:
        # Windows / Linux 主机名解析兜底（macOS 跳过 getaddrinfo 避免 mDNS 5秒阻塞）
        try:
            hostname = socket.gethostname()
            for info in socket.getaddrinfo(hostname, None, socket.AF_INET):
                addr = info[4][0]
                if isinstance(addr, str):
                    add_ip(addr)
        except Exception:
            pass

    lan_preferred = [ip for ip in found if ip.startswith("192.168.") or ip.startswith("10.")]
    lan_172 = [ip for ip in found if _is_private_lan_ipv4(ip) and ip not in lan_preferred]
    vpn_fake = [ip for ip in found if ip.startswith("198.18.") or ip.startswith("198.19.")]
    link_locals = [ip for ip in found if ip.startswith("169.254.")]
    others = [ip for ip in found if ip not in lan_preferred and ip not in lan_172 and ip not in vpn_fake and ip not in link_locals]
    ordered = lan_preferred + lan_172 + others + vpn_fake + link_locals
    return ordered if ordered else ["127.0.0.1"]


def _refresh_local_ips_bg() -> None:
    try:
        ips = _probe_local_ips_now()
        with _LOCAL_IPS_LOCK:
            _LOCAL_IPS_CACHE["ips"] = ips
            _LOCAL_IPS_CACHE["ts"] = time.monotonic()
    finally:
        with _LOCAL_IPS_LOCK:
            _LOCAL_IPS_CACHE["refreshing"] = False


def get_all_local_ips(force_sync: bool = False) -> List[str]:
    now = time.monotonic()
    with _LOCAL_IPS_LOCK:
        cached = list(_LOCAL_IPS_CACHE["ips"])
        age = now - float(_LOCAL_IPS_CACHE["ts"] or 0.0)
        if cached and not force_sync:
            if age > 15.0 and not _LOCAL_IPS_CACHE["refreshing"]:
                _LOCAL_IPS_CACHE["refreshing"] = True
                threading.Thread(target=_refresh_local_ips_bg, daemon=True).start()
            return cached

    ips = _probe_local_ips_now()
    with _LOCAL_IPS_LOCK:
        _LOCAL_IPS_CACHE["ips"] = ips
        _LOCAL_IPS_CACHE["ts"] = time.monotonic()
        _LOCAL_IPS_CACHE["refreshing"] = False
    return list(ips)


def get_local_ip() -> str:
    ips = get_all_local_ips()
    return ips[0] if ips else "127.0.0.1"


def get_machine_info(watched_dir: Path) -> Dict[str, Any]:
    global _CACHED_HOSTNAME
    sys_name = platform.system().lower()
    os_label = "macOS" if sys_name == "darwin" else ("Windows" if sys_name == "windows" else sys_name)
    software_label = "Keynote / PPT" if sys_name == "darwin" else "PowerPoint"
    if not _CACHED_HOSTNAME:
        _CACHED_HOSTNAME = socket.gethostname()
    hostname = _CACHED_HOSTNAME
    all_ips = get_all_local_ips()
    ip = all_ips[0] if all_ips else "127.0.0.1"
    return {
        "id": f"host_{hostname}_{ip}".replace(".", "_"),
        "name": f"{hostname} ({ip})",
        "hostname": hostname,
        "ip": ip,
        "ips": all_ips,
        "port": WS_PORT,
        "os": os_label,
        "arch": platform.machine(),
        "software": software_label,
        "root_folder_name": watched_dir.name,
        "root_folder_path": str(watched_dir.resolve()),
        "capabilities": ["first", "last", "goto", "ping_rtt"],
    }


def build_tree_payload(watched_dir: Path) -> Dict[str, Any]:
    children = scan_directory_tree(watched_dir)
    root_node = [{
        "id": f"root_{watched_dir.name}",
        "type": "folder",
        "name": watched_dir.name,
        "path": str(watched_dir.resolve()),
        "expanded": True,
        "children": children,
    }]
    return {
        "type": "file_tree",
        "root_name": watched_dir.name,
        "root_path": str(watched_dir.resolve()),
        "folders": root_node,
        "timestamp": time.time(),
    }


class MacPresentationController:
    PPT_EXTS = {".ppt", ".pptx", ".pps", ".ppsx"}

    def __init__(self) -> None:
        self._lock = threading.Lock()

    def _run_applescript(self, script: str, timeout: int = 12) -> Tuple[bool, str]:
        try:
            proc = subprocess.run(
                ["osascript", "-e", script],
                capture_output=True,
                text=True,
                timeout=timeout,
            )
            if proc.returncode == 0:
                return True, proc.stdout.strip()
            err = (proc.stderr or proc.stdout).strip()
            print(f"[OSASCRIPT ERR] {err}")
            return False, err
        except Exception as exc:
            print(f"[OSASCRIPT EXC] {exc}")
            return False, str(exc)

    def _is_ppt_file(self, file_path: Optional[str]) -> bool:
        if not file_path:
            return False
        return Path(file_path).suffix.lower() in self.PPT_EXTS

    def _escape_applescript_str(self, value: str) -> str:
        return value.replace("\\", "\\\\").replace('"', '\\"')

    def _doc_match_clause(self, file_path: Optional[str]) -> str:
        if not file_path:
            return "front document"
        p = Path(file_path)
        esc_name = self._escape_applescript_str(p.name)
        esc_stem = self._escape_applescript_str(p.stem)
        if esc_stem and esc_stem != esc_name:
            return f'(first document whose name is "{esc_name}" or name is "{esc_stem}")'
        return f'(first document whose name is "{esc_name}")'

    def _is_keynote_doc_open(self, file_name: str = "") -> bool:
        if not file_name:
            return False
        p = Path(file_name)
        esc_name = self._escape_applescript_str(p.name)
        esc_stem = self._escape_applescript_str(p.stem)
        clause = f'name is "{esc_name}" or name is "{esc_stem}"' if (esc_stem and esc_stem != esc_name) else f'name is "{esc_name}"'
        script = "\n".join([
            'tell application "System Events"',
            '    if not (exists process "Keynote") then return "closed"',
            "end tell",
            'tell application "Keynote"',
            "    if (count of documents) > 0 then",
            "        try",
            f"            set d to (first document whose {clause})",
            '            return "ready"',
            "        end try",
            "    end if",
            '    return "missing"',
            "end tell",
        ])
        ok, out = self._run_applescript(script, timeout=3)
        return ok and out == "ready"

    def _wait_for_keynote_doc(self, file_name: str = "", timeout: float = 8.0) -> bool:
        """等待 Keynote 冷启动并完成文档加载，同时兼容带/不带 .key 后缀的文档名。"""
        deadline = time.monotonic() + timeout
        p = Path(file_name) if file_name else None
        esc_name = self._escape_applescript_str(p.name) if p else ""
        esc_stem = self._escape_applescript_str(p.stem) if p else ""
        clause = f'name is "{esc_name}" or name is "{esc_stem}"' if (esc_stem and esc_stem != esc_name) else f'name is "{esc_name}"'
        while time.monotonic() < deadline:
            if esc_name:
                script = "\n".join([
                    'tell application "Keynote"',
                    "    if (count of documents) > 0 then",
                    "        try",
                    f"            set d to (first document whose {clause})",
                    '            return "ready"',
                    "        on error",
                    '            return "other"',
                    "        end try",
                    "    end if",
                    '    return "empty"',
                    "end tell",
                ])
            else:
                script = "\n".join([
                    'tell application "Keynote"',
                    '    if (count of documents) > 0 then return "ready"',
                    '    return "empty"',
                    "end tell",
                ])
            ok, out = self._run_applescript(script, timeout=4)
            if ok and out == "ready":
                return True
            time.sleep(0.18)
        return False

    def _is_powerpoint_pres_open(self, file_name: str = "") -> bool:
        if not file_name:
            return False
        p = Path(file_name)
        esc_name = self._escape_applescript_str(p.name)
        esc_stem = self._escape_applescript_str(p.stem)
        clause = f'name is "{esc_name}" or name is "{esc_stem}"' if (esc_stem and esc_stem != esc_name) else f'name is "{esc_name}"'
        script = "\n".join([
            'tell application "System Events"',
            '    if not (exists process "Microsoft PowerPoint") then return "closed"',
            "end tell",
            'tell application "Microsoft PowerPoint"',
            "    if (count of presentations) > 0 then",
            "        try",
            f"            set p to (first presentation whose {clause})",
            '            return "ready"',
            "        end try",
            "    end if",
            '    return "missing"',
            "end tell",
        ])
        ok, out = self._run_applescript(script, timeout=3)
        return ok and out == "ready"

    def _wait_for_powerpoint_pres(self, file_name: str = "", timeout: float = 10.0) -> bool:
        """等待 Microsoft PowerPoint 冷启动并完成演示文稿加载，同时兼容带/不带后缀名。"""
        deadline = time.monotonic() + timeout
        p = Path(file_name) if file_name else None
        esc_name = self._escape_applescript_str(p.name) if p else ""
        esc_stem = self._escape_applescript_str(p.stem) if p else ""
        clause = f'name is "{esc_name}" or name is "{esc_stem}"' if (esc_stem and esc_stem != esc_name) else f'name is "{esc_name}"'
        while time.monotonic() < deadline:
            if esc_name:
                script = "\n".join([
                    'tell application "Microsoft PowerPoint"',
                    "    if (count of presentations) > 0 then",
                    "        try",
                    f"            set p to (first presentation whose {clause})",
                    '            return "ready"',
                    "        on error",
                    '            return "other"',
                    "        end try",
                    "    end if",
                    '    return "empty"',
                    "end tell",
                ])
            else:
                script = "\n".join([
                    'tell application "Microsoft PowerPoint"',
                    '    if (count of presentations) > 0 then return "ready"',
                    '    return "empty"',
                    "end tell",
                ])
            ok, out = self._run_applescript(script, timeout=4)
            if ok and out == "ready":
                return True
            time.sleep(0.2)
        return False

    def _send_nav_keycodes(self, app_name: str, mode: str, page: Optional[int] = None) -> Tuple[bool, str]:
        """
        使用 macOS 物理键码发送导航按键（需系统设置 -> 隐私与安全性 -> 辅助功能 权限）：
        - first: Home 键码 115（等效 Fn + 左箭头）
        - last:  End  键码 119（等效 Fn + 右箭头）
        - goto:  逐位发送数字键码 + 短延迟 + Return 键码 36
        """
        esc_app = self._escape_applescript_str(app_name)
        lines = [
            f'tell application "{esc_app}" to activate',
            "delay 0.08",
            'tell application "System Events"',
        ]

        if mode == "first":
            lines.append(f"    key code {MAC_KEYCODE_HOME}")
        elif mode == "last":
            lines.append(f"    key code {MAC_KEYCODE_END}")
        else:
            digits = str(max(1, int(page or 1)))
            for ch in digits:
                code = MAC_DIGIT_KEYCODES.get(ch)
                if code is not None:
                    lines.append(f"    key code {code}")
                    lines.append("    delay 0.06")
            lines.append("    delay 0.05")
            lines.append(f"    key code {MAC_KEYCODE_RETURN}")

        lines.append("end tell")
        script = "\n".join(lines)
        print(f"[KEYCODE FALLBACK] app={app_name} mode={mode} page={page}")
        return self._run_applescript(script)

    # ---------------- Keynote 状态查询与控制 ----------------
    def _query_keynote_state(self) -> Tuple[bool, int, int]:
        script = "\n".join([
            'tell application "Keynote"',
            "    if (count of documents) > 0 then",
            "        set totalSlides to count of slides of front document",
            "        set curSlide to slide number of current slide of front document",
            "        set isPlaying to playing",
            '        return (isPlaying as string) & "|" & (curSlide as string) & "|" & (totalSlides as string)',
            "    else",
            '        return "false|1|0"',
            "    end if",
            "end tell",
        ])
        ok, out = self._run_applescript(script)
        if ok and "|" in out:
            parts = out.split("|")
            if len(parts) == 3:
                is_play = parts[0].strip().lower() == "true"
                try:
                    cur = max(1, int(parts[1].strip()))
                except Exception:
                    cur = 1
                try:
                    tot = max(0, int(parts[2].strip()))
                except Exception:
                    tot = 0
                return is_play, cur, tot
        return False, 1, 0

    def _build_keynote_telemetry(self, resolved_path: str, fallback_status: str) -> Dict[str, Any]:
        is_play, cur, tot = self._query_keynote_state()
        status = "playing" if is_play else fallback_status
        tel: Dict[str, Any] = {
            "active_file": resolved_path,
            "status": status,
            "current_page": cur,
            "total_pages": tot,
        }
        return {"type": "telemetry", "telemetry": tel}

    def _keynote_jump_native(self, mode: str, page: Optional[int] = None) -> Tuple[bool, str, int, int, int]:
        """
        使用现代 Keynote（7.1+）官方支持的 set current slide 进行跳转（支持放映态与编辑态）。
        返回 (ok, err, actual_cur, total_slides, intended_slide_num)。
        """
        if mode == "first":
            script = "\n".join([
                'tell application "Keynote"',
                "    activate",
                "    if (count of documents) > 0 then",
                "        tell front document",
                "            set totalSlides to count of slides",
                "            try",
                "                set targetSlide to (first slide whose skipped is false)",
                "            on error",
                "                set targetSlide to first slide",
                "            end try",
                "            set intendedNum to slide number of targetSlide",
                "            set current slide to targetSlide",
                '            return ((slide number of current slide) as string) & "|" & (totalSlides as string) & "|" & (intendedNum as string)',
                "        end tell",
                "    end if",
                "end tell",
            ])
        elif mode == "last":
            script = "\n".join([
                'tell application "Keynote"',
                "    activate",
                "    if (count of documents) > 0 then",
                "        tell front document",
                "            set totalSlides to count of slides",
                "            try",
                "                set targetSlide to (last slide whose skipped is false)",
                "            on error",
                "                set targetSlide to last slide",
                "            end try",
                "            set intendedNum to slide number of targetSlide",
                "            set current slide to targetSlide",
                '            return ((slide number of current slide) as string) & "|" & (totalSlides as string) & "|" & (intendedNum as string)',
                "        end tell",
                "    end if",
                "end tell",
            ])
        else:
            target_slide = max(1, int(page or 1))
            script = "\n".join([
                'tell application "Keynote"',
                "    activate",
                "    if (count of documents) > 0 then",
                "        tell front document",
                "            set totalSlides to count of slides",
                f"            set destNum to {target_slide}",
                "            if destNum > totalSlides then set destNum to totalSlides",
                "            if destNum < 1 then set destNum to 1",
                "            try",
                "                set targetSlide to (first slide whose slide number is destNum)",
                "            on error",
                "                set targetSlide to slide destNum",
                "            end try",
                "            set intendedNum to slide number of targetSlide",
                "            set current slide to targetSlide",
                '            return ((slide number of current slide) as string) & "|" & (totalSlides as string) & "|" & (intendedNum as string)',
                "        end tell",
                "    end if",
                "end tell",
            ])

        ok, out = self._run_applescript(script)
        if ok and "|" in out:
            parts = out.split("|")
            try:
                cur = int(parts[0].strip())
                tot = int(parts[1].strip())
                intended = int(parts[2].strip()) if len(parts) >= 3 else cur
                return True, "", cur, tot, intended
            except Exception:
                return True, "", 1, 0, 1
        return False, out, 1, 0, max(1, int(page or 1))

    def _execute_keynote_mac(self, action: str, file_path: Optional[str] = None, page: Optional[int] = None) -> Dict[str, Any]:
        p = Path(file_path) if file_path else None
        resolved_path = str(p.resolve()) if (p and p.exists()) else (file_path or "")
        doc_expr = self._doc_match_clause(file_path)

        if action == "open":
            if p and p.exists():
                res = subprocess.run(
                    ["open", "-a", "Keynote", str(p.resolve())],
                    capture_output=True,
                    text=True,
                )
                if res.returncode != 0:
                    return {"type": "ack", "ok": False, "action": action, "message": res.stderr.strip()}
                self._wait_for_keynote_doc(p.name, timeout=8.0)
            else:
                self._run_applescript('tell application "Keynote" to activate')
            return self._build_keynote_telemetry(resolved_path, "opened")

        if action == "play":
            if p and p.exists() and not self._is_keynote_doc_open(p.name):
                subprocess.run(["open", "-a", "Keynote", str(p.resolve())], capture_output=True, text=True)
                self._wait_for_keynote_doc(p.name, timeout=8.0)
            script = "\n".join([
                'tell application "Keynote"',
                "    activate",
                "    if playing is true then",
                "        try",
                "            stop front document",
                "            delay 0.15",
                "        end try",
                "    end if",
                "    try",
                f"        set targetDoc to {doc_expr}",
                "        start targetDoc from first slide of targetDoc",
                "    on error",
                "        if (count of documents) > 0 then",
                "            start front document from first slide of front document",
                "        end if",
                "    end try",
                "end tell",
            ])
            ok, err = self._run_applescript(script)
            if not ok:
                return {"type": "ack", "ok": False, "action": action, "message": f"Keynote 放映失败: {err}"}
            time.sleep(0.15)
            return self._build_keynote_telemetry(resolved_path, "playing")

        if action in ("stop_play", "exit"):
            script = "\n".join([
                'tell application "Keynote"',
                "    if playing is true then",
                "        stop front document",
                "    end if",
                "end tell",
            ])
            ok, err = self._run_applescript(script)
            if not ok:
                return {"type": "ack", "ok": False, "action": action, "message": f"退出放映失败: {err}"}
            return self._build_keynote_telemetry(resolved_path, "opened")

        if action == "close":
            script = "\n".join([
                'tell application "Keynote"',
                "    try",
                f"        set targetDoc to {doc_expr}",
                "        close targetDoc saving no",
                "    on error",
                "        if (count of documents) > 0 then",
                "            close front document saving no",
                "        end if",
                "    end try",
                "end tell",
            ])
            ok, err = self._run_applescript(script)
            if not ok:
                return {"type": "ack", "ok": False, "action": action, "message": f"关闭文件失败: {err}"}
            return {
                "type": "telemetry",
                "telemetry": {
                    "active_file": resolved_path,
                    "status": "idle",
                    "current_page": 1,
                    "total_pages": 0,
                },
            }

        if action in ("next", "prev"):
            cmd = "show next" if action == "next" else "show previous"
            script = "\n".join([
                'tell application "Keynote"',
                "    if playing is true then",
                f"        {cmd}",
                "    else",
                "        activate",
                "    end if",
                "    if (count of documents) > 0 then",
                "        set totalSlides to count of slides of front document",
                "        set curSlide to slide number of current slide of front document",
                "        set isPlaying to playing",
                '        return (isPlaying as string) & "|" & (curSlide as string) & "|" & (totalSlides as string)',
                "    else",
                '        return "false|1|0"',
                "    end if",
                "end tell",
            ])
            ok, out = self._run_applescript(script, timeout=6)
            if not ok:
                return {"type": "ack", "ok": False, "action": action, "message": f"Keynote 翻页失败: {out}"}
            if "|" in out:
                parts = out.split("|")
                if len(parts) == 3:
                    is_play = parts[0].strip().lower() == "true"
                    try:
                        cur = max(1, int(parts[1].strip()))
                    except Exception:
                        cur = 1
                    try:
                        tot = max(0, int(parts[2].strip()))
                    except Exception:
                        tot = 0
                    return {
                        "type": "telemetry",
                        "telemetry": {
                            "active_file": resolved_path,
                            "status": "playing" if is_play else "opened",
                            "current_page": cur,
                            "total_pages": tot,
                        },
                    }
            return self._build_keynote_telemetry(resolved_path, "playing")

        if action in ("first", "last", "goto"):
            is_play, _, total_slides = self._query_keynote_state()
            if action == "first" or (action == "goto" and int(page or 1) <= 1):
                jump_mode = "first"
                expected_page = 1
            elif action == "last" or (action == "goto" and (int(page or 1) >= 999999 or (total_slides > 0 and int(page or 1) >= total_slides))):
                jump_mode = "last"
                expected_page = total_slides if total_slides > 0 else 999999
            else:
                jump_mode = "goto"
                expected_page = max(1, int(page or 1))
                if total_slides > 0:
                    expected_page = min(expected_page, total_slides)

            if PREFER_KEYCODE_JUMP and is_play:
                ok_k, err_k = self._send_nav_keycodes("Keynote", jump_mode, expected_page)
                if not ok_k:
                    ok_n, err_n, _, _, _ = self._keynote_jump_native(jump_mode, expected_page)
                    if not ok_n:
                        return {"type": "ack", "ok": False, "action": action, "message": f"Keynote 跳转失败: {err_k} / {err_n}"}
            else:
                ok_n, err_n, after_cur, after_tot, intended_num = self._keynote_jump_native(jump_mode, expected_page)
                need_fallback = not ok_n
                if ok_n and is_play and after_tot > 0 and after_cur != intended_num:
                    need_fallback = True
                if need_fallback:
                    ok_k, err_k = self._send_nav_keycodes("Keynote", jump_mode, expected_page)
                    if not ok_k and not ok_n:
                        return {"type": "ack", "ok": False, "action": action, "message": f"Keynote 跳转失败: {err_n} / {err_k}"}

            time.sleep(0.08)
            return self._build_keynote_telemetry(resolved_path, "playing" if is_play else "opened")

        return {"type": "ack", "ok": True, "action": action, "file_path": resolved_path, "page": page}

    # ---------------- PowerPoint for Mac 状态查询与控制 ----------------
    def _query_powerpoint_state(self) -> Tuple[bool, int, int]:
        """
        注意：PowerPoint for Mac AppleScript 字典中 slide show view 的当前页属性是
        `current show position`（而非 `current position`），同时辅以 `slide index of slide of ssView` 兜底。
        """
        script = "\n".join([
            'tell application "Microsoft PowerPoint"',
            "    set totalSlides to 0",
            "    set curSlide to 1",
            "    set isPlaying to false",
            "    if (count of presentations) > 0 then",
            "        try",
            "            set totalSlides to count of slides of active presentation",
            "        end try",
            "    end if",
            "    if (count of slide show windows) > 0 then",
            "        set isPlaying to true",
            "        set ssView to slide show view of slide show window 1",
            "        try",
            "            set curSlide to current show position of ssView",
            "        on error",
            "            try",
            "                set curSlide to slide index of slide of ssView",
            "            end try",
            "        end try",
            "    else if (count of document windows) > 0 then",
            "        try",
            "            set curSlide to slide index of slide of view of document window 1",
            "        end try",
            "    end if",
            '    return (isPlaying as string) & "|" & (curSlide as string) & "|" & (totalSlides as string)',
            "end tell",
        ])
        ok, out = self._run_applescript(script)
        if ok and "|" in out:
            parts = out.split("|")
            if len(parts) == 3:
                is_play = parts[0].strip().lower() == "true"
                try:
                    cur = max(1, int(parts[1].strip()))
                except Exception:
                    cur = 1
                try:
                    tot = max(0, int(parts[2].strip()))
                except Exception:
                    tot = 0
                return is_play, cur, tot
        return False, 1, 0

    def _build_powerpoint_telemetry(self, resolved_path: str, fallback_status: str) -> Dict[str, Any]:
        is_play, cur, tot = self._query_powerpoint_state()
        status = "playing" if is_play else fallback_status
        tel: Dict[str, Any] = {
            "active_file": resolved_path,
            "status": status,
            "current_page": cur,
            "total_pages": tot,
        }
        return {"type": "telemetry", "telemetry": tel}

    def _powerpoint_jump_native(self, mode: str, page: Optional[int] = None) -> Tuple[bool, str, int, int]:
        """
        PowerPoint for Mac AppleScript 原生跳转：
        - 放映态（slide show view）：
          * 首页: go to first slide ssView
          * 末页: go to last slide ssView
          * 指定页: 先尝试 go to slide ssView number destNum（部分 Mac Office 版本在放映态不支持此命令，失败后自动交由物理键码 数字+回车 兜底）
          * 当前页读取使用正确的属性 `current show position of ssView`
        - 编辑态（document window view）：
          * 直接使用 go to slide (view of document window 1) number destNum
        """
        read_ss_pos_block = [
            "        set curPos to 1",
            "        try",
            "            set curPos to current show position of ssView",
            "        on error",
            "            try",
            "                set curPos to slide index of slide of ssView",
            "            end try",
            "        end try",
        ]

        if mode == "first":
            script = "\n".join([
                'tell application "Microsoft PowerPoint"',
                "    activate",
                "    set totalSlides to 0",
                "    if (count of presentations) > 0 then",
                "        set totalSlides to count of slides of active presentation",
                "    end if",
                "    if (count of slide show windows) > 0 then",
                "        set ssView to slide show view of slide show window 1",
                "        go to first slide ssView",
                *read_ss_pos_block,
                '        return (curPos as string) & "|" & (totalSlides as string)',
                "    else if (count of document windows) > 0 then",
                "        go to slide (view of document window 1) number 1",
                '        return "1|" & (totalSlides as string)',
                "    else",
                '        error "PowerPoint 未打开任何演示文稿"',
                "    end if",
                "end tell",
            ])
        elif mode == "last":
            script = "\n".join([
                'tell application "Microsoft PowerPoint"',
                "    activate",
                "    set totalSlides to 0",
                "    if (count of presentations) > 0 then",
                "        set totalSlides to count of slides of active presentation",
                "    end if",
                "    if (count of slide show windows) > 0 then",
                "        set ssView to slide show view of slide show window 1",
                "        go to last slide ssView",
                *read_ss_pos_block,
                '        return (curPos as string) & "|" & (totalSlides as string)',
                "    else if (count of document windows) > 0 and totalSlides > 0 then",
                "        go to slide (view of document window 1) number totalSlides",
                '        return (totalSlides as string) & "|" & (totalSlides as string)',
                "    else",
                '        error "PowerPoint 未打开任何演示文稿"',
                "    end if",
                "end tell",
            ])
        else:
            target_slide = max(1, int(page or 1))
            script = "\n".join([
                'tell application "Microsoft PowerPoint"',
                "    activate",
                "    set totalSlides to 0",
                "    if (count of presentations) > 0 then",
                "        set totalSlides to count of slides of active presentation",
                "    end if",
                f"    set destNum to {target_slide}",
                "    if totalSlides > 0 and destNum > totalSlides then set destNum to totalSlides",
                "    if destNum < 1 then set destNum to 1",
                "    if (count of slide show windows) > 0 then",
                "        set ssView to slide show view of slide show window 1",
                "        go to slide ssView number destNum",
                *read_ss_pos_block,
                '        return (curPos as string) & "|" & (totalSlides as string)',
                "    else if (count of document windows) > 0 then",
                "        go to slide (view of document window 1) number destNum",
                '        return (destNum as string) & "|" & (totalSlides as string)',
                "    else",
                '        error "PowerPoint 未打开任何演示文稿"',
                "    end if",
                "end tell",
            ])

        ok, out = self._run_applescript(script)
        if ok and "|" in out:
            parts = out.split("|")
            try:
                return True, "", int(parts[0].strip()), int(parts[1].strip())
            except Exception:
                return True, "", 1, 0
        return False, out, 1, 0

    def _execute_powerpoint_mac(self, action: str, file_path: Optional[str] = None, page: Optional[int] = None) -> Dict[str, Any]:
        p = Path(file_path) if file_path else None
        resolved_path = str(p.resolve()) if (p and p.exists()) else (file_path or "")
        esc_name = self._escape_applescript_str(p.name) if p else ""

        if action == "open":
            if p and p.exists():
                res = subprocess.run(
                    ["open", "-a", "Microsoft PowerPoint", str(p.resolve())],
                    capture_output=True,
                    text=True,
                )
                if res.returncode != 0:
                    return {"type": "ack", "ok": False, "action": action, "message": f"PowerPoint 打开失败: {res.stderr.strip()}"}
                self._wait_for_powerpoint_pres(p.name, timeout=10.0)
            else:
                self._run_applescript('tell application "Microsoft PowerPoint" to activate')
            return self._build_powerpoint_telemetry(resolved_path, "opened")

        if action == "play":
            if p and p.exists() and not self._is_powerpoint_pres_open(p.name):
                subprocess.run(["open", "-a", "Microsoft PowerPoint", str(p.resolve())], capture_output=True, text=True)
                self._wait_for_powerpoint_pres(p.name, timeout=10.0)
            esc_stem = self._escape_applescript_str(p.stem) if p else ""
            p_clause = (
                f'name is "{esc_name}" or name is "{esc_stem}"'
                if (esc_stem and esc_stem != esc_name)
                else f'name is "{esc_name}"'
            ) if esc_name else ""

            # 1) 激活目标演示文稿并设为演讲者放映类型；若已在放映则先退出确保从头进入演讲者视图
            prep_lines = [
                'tell application "Microsoft PowerPoint"',
                "    activate",
                "    try",
                "        if (count of slide show windows) > 0 then",
                "            exit slide show slide show view of slide show window 1",
                "            delay 0.12",
                "        end if",
                "    end try",
            ]
            if p_clause:
                prep_lines += [
                    "    try",
                    f"        set targetPres to (first presentation whose {p_clause})",
                    "        try",
                    "            set show type of slide show settings of targetPres to slide show type speaker",
                    "        end try",
                    "        try",
                    "            set index of document window 1 of targetPres to 1",
                    "        end try",
                    "    end try",
                ]
            else:
                prep_lines += [
                    "    try",
                    "        if (count of presentations) > 0 then",
                    "            set show type of slide show settings of active presentation to slide show type speaker",
                    "        end if",
                    "    end try",
                ]
            prep_lines.append("end tell")
            self._run_applescript("\n".join(prep_lines))
            time.sleep(0.25)

            def _wait_ppt_show(wait_sec: float = 1.1) -> bool:
                deadline = time.monotonic() + wait_sec
                while time.monotonic() < deadline:
                    ok_chk, cnt_out = self._run_applescript(
                        'tell application "Microsoft PowerPoint" to return (count of slide show windows)',
                        timeout=3,
                    )
                    if ok_chk and cnt_out.strip().isdigit() and int(cnt_out.strip()) > 0:
                        return True
                    time.sleep(0.15)
                return False

            ax_ok = _mac_is_accessibility_trusted()
            in_show = False

            # 2) 第一优先：原生 CoreGraphics 直接发送 Option+Return（绕过 System Events 自动化权限，M芯片直达演讲者视图）
            if ax_ok:
                if _mac_post_key_cgevent(MAC_KEYCODE_RETURN, MAC_CG_FLAG_OPTION):
                    in_show = _wait_ppt_show(1.1)
                    if in_show:
                        print("[PPT PLAY] 已通过原生 CGEvent Option+Return 进入演讲者视图")

            # 3) 第二优先：直接点击 PowerPoint 顶部菜单「幻灯片放映 -> 演讲者视图」(兼容简/繁/英文 Office)
            if not in_show:
                menu_pv_script = "\n".join([
                    'tell application "System Events"',
                    '    tell process "Microsoft PowerPoint"',
                    "        set frontmost to true",
                    "        set clickedPV to false",
                    "        repeat with mbi in menu bar items of menu bar 1",
                    "            try",
                    "                set mbName to name of mbi",
                    '                if mbName contains "幻灯片放映" or mbName contains "Slide Show" or mbName contains "投影片放映" then',
                    "                    repeat with mi in menu items of menu 1 of mbi",
                    "                        try",
                    "                            set miName to name of mi",
                    '                            if miName contains "演讲者" or miName contains "Presenter" or miName contains "簡報者" then',
                    "                                click mi",
                    "                                set clickedPV to true",
                    "                                exit repeat",
                    "                            end if",
                    "                        end try",
                    "                    end repeat",
                    "                    if clickedPV then exit repeat",
                    "                end if",
                    "            end try",
                    "        end repeat",
                    "        return clickedPV as string",
                    "    end tell",
                    "end tell",
                ])
                ok_menu, out_menu = self._run_applescript(menu_pv_script, timeout=5)
                if ok_menu and out_menu.strip().lower() == "true":
                    in_show = _wait_ppt_show(1.1)
                    if in_show:
                        print("[PPT PLAY] 已通过菜单栏「演讲者视图」进入演讲者视图")

            # 4) 第三优先：原生 CGEvent Command+Option+Return / System Events Option+Return 兜底
            if not in_show and ax_ok:
                if _mac_post_key_cgevent(MAC_KEYCODE_RETURN, MAC_CG_FLAG_COMMAND | MAC_CG_FLAG_OPTION):
                    in_show = _wait_ppt_show(0.85)
                    if in_show:
                        print("[PPT PLAY] 已通过原生 CGEvent Cmd+Option+Return 进入演讲者视图")

            # 5) 最终兜底：若系统未授予辅助功能权限导致快捷键与菜单均被拦截，则走原生 run slide show 保证演出不黑屏
            if not in_show:
                print(f"[PPT PLAY] 演讲者视图未触发 (AXIsProcessTrusted={ax_ok})，降级原生 run slide show")
                if p_clause:
                    fallback_script = "\n".join([
                        'tell application "Microsoft PowerPoint"',
                        "    activate",
                        "    try",
                        f"        set targetPres to (first presentation whose {p_clause})",
                        "        run slide show slide show settings of targetPres",
                        "    on error",
                        "        if (count of presentations) > 0 then",
                        "            run slide show slide show settings of active presentation",
                        "        end if",
                        "    end try",
                        "end tell",
                    ])
                else:
                    fallback_script = "\n".join([
                        'tell application "Microsoft PowerPoint"',
                        "    activate",
                        "    if (count of presentations) > 0 then",
                        "        run slide show slide show settings of active presentation",
                        "    end if",
                        "end tell",
                    ])
                ok, err = self._run_applescript(fallback_script)
                if not ok:
                    return {"type": "ack", "ok": False, "action": action, "message": f"PowerPoint 放映失败: {err}"}
                time.sleep(0.25)
            return self._build_powerpoint_telemetry(resolved_path, "playing")

        if action in ("stop_play", "exit"):
            script = "\n".join([
                'tell application "Microsoft PowerPoint"',
                "    try",
                "        if (count of slide show windows) > 0 then",
                "            exit slide show slide show view of slide show window 1",
                "        end if",
                "    end try",
                "end tell",
            ])
            ok, err = self._run_applescript(script)
            if not ok:
                return {"type": "ack", "ok": False, "action": action, "message": f"退出放映失败: {err}"}
            return self._build_powerpoint_telemetry(resolved_path, "opened")

        if action == "close":
            if esc_name:
                script = "\n".join([
                    'tell application "Microsoft PowerPoint"',
                    "    try",
                    f'        close (first presentation whose name is "{esc_name}") saving no',
                    "    on error",
                    "        if (count of presentations) > 0 then",
                    "            close active presentation saving no",
                    "        end if",
                    "    end try",
                    "end tell",
                ])
            else:
                script = "\n".join([
                    'tell application "Microsoft PowerPoint"',
                    "    if (count of presentations) > 0 then",
                    "        close active presentation saving no",
                    "    end if",
                    "end tell",
                ])
            ok, err = self._run_applescript(script)
            if not ok:
                return {"type": "ack", "ok": False, "action": action, "message": f"关闭文件失败: {err}"}
            return {
                "type": "telemetry",
                "telemetry": {
                    "active_file": resolved_path,
                    "status": "idle",
                    "current_page": 1,
                    "total_pages": 0,
                },
            }

        if action in ("next", "prev"):
            cmd = "go to next slide" if action == "next" else "go to previous slide"
            script = "\n".join([
                'tell application "Microsoft PowerPoint"',
                "    set totalSlides to 0",
                "    set curSlide to 1",
                "    set isPlaying to false",
                "    if (count of presentations) > 0 then",
                "        try",
                "            set totalSlides to count of slides of active presentation",
                "        end try",
                "    end if",
                "    if (count of slide show windows) > 0 then",
                "        set isPlaying to true",
                "        set ssView to slide show view of slide show window 1",
                f"        {cmd} ssView",
                "        try",
                "            set curSlide to current show position of ssView",
                "        on error",
                "            try",
                "                set curSlide to slide index of slide of ssView",
                "            end try",
                "        end try",
                "    else",
                "        activate",
                "    end if",
                '    return (isPlaying as string) & "|" & (curSlide as string) & "|" & (totalSlides as string)',
                "end tell",
            ])
            ok, out = self._run_applescript(script, timeout=6)
            if not ok:
                return {"type": "ack", "ok": False, "action": action, "message": f"PowerPoint 翻页失败: {out}"}
            if "|" in out:
                parts = out.split("|")
                if len(parts) == 3:
                    is_play = parts[0].strip().lower() == "true"
                    try:
                        cur = max(1, int(parts[1].strip()))
                    except Exception:
                        cur = 1
                    try:
                        tot = max(0, int(parts[2].strip()))
                    except Exception:
                        tot = 0
                    return {
                        "type": "telemetry",
                        "telemetry": {
                            "active_file": resolved_path,
                            "status": "playing" if is_play else "opened",
                            "current_page": cur,
                            "total_pages": tot,
                        },
                    }
            return self._build_powerpoint_telemetry(resolved_path, "playing")

        if action in ("first", "last", "goto"):
            is_play, _, total_slides = self._query_powerpoint_state()
            if action == "first" or (action == "goto" and int(page or 1) <= 1):
                jump_mode = "first"
                expected_page = 1
            elif action == "last" or (action == "goto" and (int(page or 1) >= 999999 or (total_slides > 0 and int(page or 1) >= total_slides))):
                jump_mode = "last"
                expected_page = total_slides if total_slides > 0 else 999999
            else:
                jump_mode = "goto"
                expected_page = max(1, int(page or 1))
                if total_slides > 0:
                    expected_page = min(expected_page, total_slides)

            if PREFER_KEYCODE_JUMP and is_play:
                ok_k, err_k = self._send_nav_keycodes("Microsoft PowerPoint", jump_mode, expected_page)
                if not ok_k:
                    ok_n, err_n, _, _ = self._powerpoint_jump_native(jump_mode, expected_page)
                    if not ok_n:
                        return {"type": "ack", "ok": False, "action": action, "message": f"PowerPoint 跳转失败: {err_k} / {err_n}"}
            else:
                ok_n, err_n, after_cur, after_tot = self._powerpoint_jump_native(jump_mode, expected_page)
                need_fallback = not ok_n
                if ok_n and is_play and after_tot > 0:
                    target_check = 1 if jump_mode == "first" else (after_tot if jump_mode == "last" else min(expected_page, after_tot))
                    if after_cur != target_check:
                        need_fallback = True
                if need_fallback and is_play:
                    ok_k, err_k = self._send_nav_keycodes("Microsoft PowerPoint", jump_mode, expected_page)
                    if not ok_k and not ok_n:
                        return {"type": "ack", "ok": False, "action": action, "message": f"PowerPoint 跳转失败: {err_n} / {err_k}"}
                elif not ok_n:
                    return {"type": "ack", "ok": False, "action": action, "message": f"PowerPoint 跳转失败: {err_n}"}

            time.sleep(0.08)
            return self._build_powerpoint_telemetry(resolved_path, "playing" if is_play else "opened")

        return {"type": "ack", "ok": True, "action": action, "file_path": resolved_path, "page": page}

    def execute(self, action: str, file_path: Optional[str] = None, page: Optional[int] = None) -> Dict[str, Any]:
        with self._lock:
            if self._is_ppt_file(file_path):
                return self._execute_powerpoint_mac(action, file_path, page)
            return self._execute_keynote_mac(action, file_path, page)


mac_presentation_controller = MacPresentationController()


class WindowsPresentationController:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._last_file_path: Optional[str] = None

    def _send_vk(self, vk_code: int) -> None:
        import ctypes
        KEYEVENTF_KEYUP = 0x0002
        ctypes.windll.user32.keybd_event(vk_code, 0, 0, 0)
        time.sleep(0.02)
        ctypes.windll.user32.keybd_event(vk_code, 0, KEYEVENTF_KEYUP, 0)

    def _send_nav_keys(self, action: str, page: Optional[int] = None) -> None:
        VK_RETURN = 0x0D
        VK_ESCAPE = 0x1B
        VK_END = 0x23
        VK_HOME = 0x24
        VK_LEFT = 0x25
        VK_RIGHT = 0x27
        VK_F5 = 0x74
        if action == "next":
            self._send_vk(VK_RIGHT)
        elif action == "prev":
            self._send_vk(VK_LEFT)
        elif action == "first":
            self._send_vk(VK_HOME)
        elif action == "last":
            self._send_vk(VK_END)
        elif action == "play":
            self._send_vk(VK_F5)
        elif action in ("stop_play", "exit"):
            self._send_vk(VK_ESCAPE)
        elif action == "goto":
            for ch in str(max(1, int(page or 1))):
                if ch.isdigit():
                    self._send_vk(0x30 + int(ch))
                    time.sleep(0.02)
            self._send_vk(VK_RETURN)

    def _get_ppt_app(self):
        import pythoncom
        import win32com.client
        pythoncom.CoInitialize()
        for prog_id in ("PowerPoint.Application", "KWPP.Application", "WPP.Application"):
            try:
                return win32com.client.GetActiveObject(prog_id)
            except Exception:
                continue
        for prog_id in ("PowerPoint.Application", "KWPP.Application", "WPP.Application"):
            try:
                app = win32com.client.Dispatch(prog_id)
                try:
                    app.Visible = True
                except Exception:
                    pass
                return app
            except Exception:
                continue
        return None

    def _build_telemetry(self, app: Any, resolved_path: Optional[str], fallback_status: str) -> Dict[str, Any]:
        cur = 1
        tot = 0
        status = fallback_status
        active_file = resolved_path or self._last_file_path
        try:
            if app is not None:
                if app.SlideShowWindows.Count > 0:
                    ssw = app.SlideShowWindows(1)
                    status = "playing"
                    try:
                        cur = int(ssw.View.CurrentShowPosition)
                    except Exception:
                        pass
                    try:
                        tot = int(ssw.Presentation.Slides.Count)
                    except Exception:
                        pass
                    try:
                        active_file = str(ssw.Presentation.FullName or active_file or "")
                    except Exception:
                        pass
                elif app.Presentations.Count > 0:
                    pres = app.ActivePresentation
                    status = "opened" if fallback_status != "idle" else "idle"
                    try:
                        tot = int(pres.Slides.Count)
                    except Exception:
                        pass
                    try:
                        cur = int(app.ActiveWindow.View.Slide.SlideIndex)
                    except Exception:
                        cur = 1
                    try:
                        active_file = str(pres.FullName or active_file or "")
                    except Exception:
                        pass
        except Exception:
            pass
        tel: Dict[str, Any] = {
            "active_file": active_file,
            "status": status,
            "current_page": cur,
            "total_pages": tot,
        }
        if status == "playing":
            pv = _capture_live_preview_cached(active_file or "", status, cur)
            if pv:
                tel["live_preview"] = pv
        return {
            "type": "telemetry",
            "telemetry": tel,
        }

    def execute(self, action: str, file_path: Optional[str] = None, page: Optional[int] = None) -> Dict[str, Any]:
        with self._lock:
            resolved_path = file_path or self._last_file_path
            if file_path:
                self._last_file_path = file_path

            app = None
            try:
                app = self._get_ppt_app()
            except Exception:
                app = None

            if action == "open":
                if not resolved_path or not Path(resolved_path).exists():
                    return {"type": "ack", "ok": False, "action": action, "message": f"文件不存在: {resolved_path}"}
                if app is not None:
                    try:
                        target_norm = os.path.normcase(os.path.abspath(resolved_path))
                        opened_pres = None
                        for i in range(1, app.Presentations.Count + 1):
                            p_item = app.Presentations(i)
                            try:
                                if os.path.normcase(os.path.abspath(str(p_item.FullName))) == target_norm:
                                    opened_pres = p_item
                                    break
                            except Exception:
                                pass
                        if opened_pres is None:
                            opened_pres = app.Presentations.Open(os.path.abspath(resolved_path), ReadOnly=False, Untitled=False, WithWindow=True)
                        try:
                            app.Visible = True
                            app.Activate()
                        except Exception:
                            pass
                        return self._build_telemetry(app, resolved_path, "opened")
                    except Exception:
                        pass
                try:
                    os.startfile(resolved_path)  # type: ignore[attr-defined]
                    return {"type": "telemetry", "telemetry": {"active_file": resolved_path, "status": "opened", "current_page": 1, "total_pages": 0}}
                except Exception as exc:
                    return {"type": "ack", "ok": False, "action": action, "message": f"打开文件失败: {exc}"}

            if action == "play":
                if app is not None:
                    try:
                        if resolved_path and Path(resolved_path).exists():
                            target_norm = os.path.normcase(os.path.abspath(resolved_path))
                            found = None
                            for i in range(1, app.Presentations.Count + 1):
                                p_item = app.Presentations(i)
                                try:
                                    if os.path.normcase(os.path.abspath(str(p_item.FullName))) == target_norm:
                                        found = p_item
                                        break
                                except Exception:
                                    pass
                            if found is None:
                                found = app.Presentations.Open(os.path.abspath(resolved_path), ReadOnly=False, Untitled=False, WithWindow=True)
                            if app.SlideShowWindows.Count == 0:
                                sss = found.SlideShowSettings
                                try:
                                    sss.ShowType = 1             # ppShowTypeSpeaker（演讲者放映）
                                    sss.ShowPresenterView = -1   # msoTrue（强制开启演讲者视图）
                                except Exception:
                                    pass
                                sss.Run()
                        elif app.Presentations.Count > 0 and app.SlideShowWindows.Count == 0:
                            sss = app.ActivePresentation.SlideShowSettings
                            try:
                                sss.ShowType = 1
                                sss.ShowPresenterView = -1
                            except Exception:
                                pass
                            sss.Run()
                        time.sleep(0.12)
                        return self._build_telemetry(app, resolved_path, "playing")
                    except Exception:
                        pass
                if resolved_path and Path(resolved_path).exists():
                    try:
                        os.startfile(resolved_path)  # type: ignore[attr-defined]
                        time.sleep(0.8)
                    except Exception:
                        pass
                self._send_nav_keys("play")
                time.sleep(0.15)
                return self._build_telemetry(app, resolved_path, "playing")

            if action in ("stop_play", "exit"):
                if app is not None:
                    try:
                        while app.SlideShowWindows.Count > 0:
                            app.SlideShowWindows(1).View.Exit()
                        return self._build_telemetry(app, resolved_path, "opened")
                    except Exception:
                        pass
                self._send_nav_keys("stop_play")
                return self._build_telemetry(app, resolved_path, "opened")

            if action == "close":
                if app is not None:
                    try:
                        while app.SlideShowWindows.Count > 0:
                            app.SlideShowWindows(1).View.Exit()
                        if app.Presentations.Count > 0:
                            app.ActivePresentation.Close()
                    except Exception:
                        pass
                return {"type": "telemetry", "telemetry": {"active_file": resolved_path, "status": "idle", "current_page": 1, "total_pages": 0}}

            if action in ("next", "prev"):
                if app is not None:
                    try:
                        if app.SlideShowWindows.Count > 0:
                            view = app.SlideShowWindows(1).View
                            if action == "next":
                                view.Next()
                            else:
                                view.Previous()
                            time.sleep(0.05)
                            return self._build_telemetry(app, resolved_path, "playing")
                    except Exception:
                        pass
                self._send_nav_keys(action)
                time.sleep(0.05)
                return self._build_telemetry(app, resolved_path, "playing")

            if action in ("first", "last", "goto"):
                target_page = max(1, int(page or 1))
                if app is not None:
                    try:
                        if app.SlideShowWindows.Count > 0:
                            ssw = app.SlideShowWindows(1)
                            tot = int(ssw.Presentation.Slides.Count)
                            if action == "first":
                                target_page = 1
                            elif action == "last":
                                target_page = max(1, tot)
                            else:
                                target_page = min(target_page, tot) if tot > 0 else target_page
                            ssw.View.GotoSlide(target_page)
                            time.sleep(0.06)
                            return self._build_telemetry(app, resolved_path, "playing")
                        if app.Presentations.Count > 0:
                            tot = int(app.ActivePresentation.Slides.Count)
                            if action == "first":
                                target_page = 1
                            elif action == "last":
                                target_page = max(1, tot)
                            else:
                                target_page = min(target_page, tot) if tot > 0 else target_page
                            app.ActiveWindow.View.GotoSlide(target_page)
                            time.sleep(0.06)
                            return self._build_telemetry(app, resolved_path, "opened")
                    except Exception:
                        pass
                self._send_nav_keys(action, target_page)
                time.sleep(0.08)
                return self._build_telemetry(app, resolved_path, "playing")

            return {"type": "ack", "ok": True, "action": action, "file_path": resolved_path, "page": page}


windows_presentation_controller = WindowsPresentationController()


def execute_presentation_action(action: str, file_path: Optional[str] = None, page: Optional[int] = None) -> Dict[str, Any]:
    sys_name = platform.system().lower()
    print(f"[CMD] action={action} file={file_path} page={page} os={sys_name}")

    if sys_name == "darwin":
        return mac_presentation_controller.execute(action, file_path, page)

    if sys_name == "windows":
        return windows_presentation_controller.execute(action, file_path, page)

    return {
        "type": "ack",
        "ok": True,
        "action": action,
        "file_path": file_path,
        "page": page,
    }


class ListenerHub:
    def __init__(self) -> None:
        self.watched_dir = ensure_watched_desktop_folder()
        self.clients: Set[Any] = set()
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self.server_ready: bool = False
        self.server_error: Optional[str] = None
        self.last_command_summary: str = "暂无播控指令"
        self.stop_event: Optional[asyncio.Event] = None
        self._tcp_started: bool = False
        self.active_uploads: Dict[str, Dict[str, Any]] = {}
        self._preview_task: Optional[asyncio.Task] = None

    def _record_command(self, action: Optional[str], page: Optional[int] = None) -> None:
        if not action:
            return
        if action == "goto" and page is not None:
            self.last_command_summary = f"跳转第 {page} 页 ({time.strftime('%H:%M:%S')})"
        else:
            self.last_command_summary = f"{action} ({time.strftime('%H:%M:%S')})"

    def request_stop(self) -> None:
        if self.loop and self.stop_event:
            try:
                self.loop.call_soon_threadsafe(self.stop_event.set)
            except Exception:
                pass

    def _resolve_upload_dest(
        self,
        filename: str,
        subfolder: Optional[str] = None,
        conflict_mode: str = "rename",
    ) -> Tuple[Optional[Path], Optional[str]]:
        safe_name = Path(str(filename or "")).name.strip()
        if not safe_name or safe_name in (".", "..") or is_temp_or_hidden_name(safe_name):
            return None, "文件名不合法"
        # Strip characters invalid on Windows/macOS
        safe_name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", safe_name)

        base_dir = ensure_watched_desktop_folder().resolve()
        target_dir = base_dir
        if subfolder:
            rel_parts = [p for p in re.split(r"[\\/]+", str(subfolder).strip()) if p and p not in (".", "..")]
            if rel_parts:
                candidate = (base_dir / Path(*rel_parts)).resolve()
                try:
                    if os.path.commonpath([str(base_dir), str(candidate)]) == str(base_dir):
                        target_dir = candidate
                except Exception:
                    return None, "目标子目录路径无效"
        target_dir.mkdir(parents=True, exist_ok=True)

        dest = target_dir / safe_name
        if dest.exists() and conflict_mode != "overwrite":
            stem = dest.stem
            suffix = dest.suffix
            idx = 1
            while dest.exists() and idx < 1000:
                dest = target_dir / f"{stem}_{idx}{suffix}"
                idx += 1
        return dest, None

    def _cleanup_upload(self, transfer_id: str, remove_part: bool = True) -> None:
        info = self.active_uploads.pop(transfer_id, None)
        if not info:
            return
        fp = info.get("fp")
        if fp:
            try:
                fp.close()
            except Exception:
                pass
        part_path = info.get("part_path")
        if remove_part and part_path and Path(part_path).exists():
            try:
                Path(part_path).unlink()
            except Exception:
                pass

    def refresh_and_build_tree(self) -> Dict[str, Any]:
        self.watched_dir = ensure_watched_desktop_folder()
        return build_tree_payload(self.watched_dir)

    async def send_initial_sync(self, ws: Any) -> None:
        info = get_machine_info(self.watched_dir)
        await ws.send(json.dumps({"type": "register_machine", "machine": info}, ensure_ascii=False))
        tree_payload = await asyncio.to_thread(self.refresh_and_build_tree)
        await ws.send(json.dumps(tree_payload, ensure_ascii=False))
        print(f"[SYNC] 已推送终端信息 (IP: {info['ip']}) 与目录树 ({self.watched_dir})")

    async def broadcast(self, payload: Dict[str, Any]) -> None:
        if not self.clients:
            return
        msg = json.dumps(payload, ensure_ascii=False)
        dead = []
        for ws in list(self.clients):
            try:
                await ws.send(msg)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.clients.discard(ws)

    def _schedule_live_preview(self, tel: Dict[str, Any]) -> None:
        if tel.get("status") != "playing":
            return
        if self._preview_task and not self._preview_task.done():
            self._preview_task.cancel()

        snap = dict(tel)

        async def _capture_and_push() -> None:
            try:
                await asyncio.sleep(0.16)
                pv = await asyncio.to_thread(
                    _capture_live_preview_cached,
                    str(snap.get("active_file") or ""),
                    str(snap.get("status") or ""),
                    int(snap.get("current_page") or 0),
                )
                if pv:
                    snap["live_preview"] = pv
                    await self.broadcast({
                        "type": "telemetry",
                        "telemetry": snap,
                        "machine": get_machine_info(self.watched_dir),
                    })
            except asyncio.CancelledError:
                return
            except Exception:
                return

        self._preview_task = asyncio.create_task(_capture_and_push())

    async def _dispatch_presentation_cmd(self, ws: Any, msg_type: str, data: Dict[str, Any]) -> None:
        try:
            result = await asyncio.to_thread(
                execute_presentation_action,
                action=msg_type,
                file_path=data.get("file_path"),
                page=data.get("page"),
            )
            if isinstance(result, dict) and result.get("type") == "telemetry":
                result.setdefault("machine", get_machine_info(self.watched_dir))
                tel = result.get("telemetry")
                if isinstance(tel, dict) and tel.get("status") == "playing" and not tel.get("live_preview"):
                    self._schedule_live_preview(tel)
            try:
                await ws.send(json.dumps(result, ensure_ascii=False))
            except Exception:
                pass
            if msg_type == "close":
                await asyncio.sleep(0.3)
                tree_payload = await asyncio.to_thread(self.refresh_and_build_tree)
                await self.broadcast(tree_payload)
        except Exception as exc:
            print(f"[CMD ERR] {msg_type}: {exc}")

    async def handle_ws(self, ws: Any, path: Optional[str] = None) -> None:
        self.clients.add(ws)
        try:
            await self.send_initial_sync(ws)
            async for raw in ws:
                try:
                    data = json.loads(raw)
                except Exception:
                    continue
                if not isinstance(data, dict):
                    continue
                msg_type = data.get("type") or data.get("action")
                if msg_type == "ping":
                    info = get_machine_info(self.watched_dir)
                    pong_payload: Dict[str, Any] = {
                        "type": "pong",
                        "ip": info["ip"],
                        "machine": info,
                    }
                    if "ts" in data:
                        pong_payload["ts"] = data["ts"]
                    if "seq" in data:
                        pong_payload["seq"] = data["seq"]
                    await ws.send(json.dumps(pong_payload, ensure_ascii=False))
                elif msg_type in ("list_files", "refresh_files", "scan_files"):
                    tree_payload = await asyncio.to_thread(self.refresh_and_build_tree)
                    await ws.send(json.dumps(tree_payload, ensure_ascii=False))
                    print(f"[TREE] 响应 {msg_type}，已发送 {self.watched_dir}")
                elif msg_type == "upload_start":
                    transfer_id = str(data.get("transfer_id") or "")
                    filename = str(data.get("filename") or "")
                    subfolder = data.get("subfolder")
                    conflict_mode = str(data.get("conflict_mode") or "rename")
                    expected_size = int(data.get("size") or 0)
                    dest, err = self._resolve_upload_dest(filename, subfolder, conflict_mode)
                    if not transfer_id or err or dest is None:
                        await ws.send(json.dumps({
                            "type": "upload_ack",
                            "ok": False,
                            "stage": "start",
                            "transfer_id": transfer_id,
                            "message": err or "缺少 transfer_id",
                        }, ensure_ascii=False))
                        continue
                    self._cleanup_upload(transfer_id, remove_part=True)
                    part_path = dest.parent / f".upload_{re.sub(r'[^A-Za-z0-9_-]', '_', transfer_id)}.part"
                    try:
                        fp = open(part_path, "wb")
                        self.active_uploads[transfer_id] = {
                            "ws": ws,
                            "fp": fp,
                            "part_path": part_path,
                            "dest_path": dest,
                            "expected_size": expected_size,
                            "received_bytes": 0,
                        }
                        print(f"[UPLOAD] 开始接收文件: {dest.name} ({expected_size} bytes) -> {dest.parent}")
                        await ws.send(json.dumps({
                            "type": "upload_ack",
                            "ok": True,
                            "stage": "start",
                            "transfer_id": transfer_id,
                            "file_name": dest.name,
                        }, ensure_ascii=False))
                    except Exception as exc:
                        await ws.send(json.dumps({
                            "type": "upload_ack",
                            "ok": False,
                            "stage": "start",
                            "transfer_id": transfer_id,
                            "message": f"创建临时文件失败: {exc}",
                        }, ensure_ascii=False))
                elif msg_type == "upload_chunk":
                    transfer_id = str(data.get("transfer_id") or "")
                    uinfo = self.active_uploads.get(transfer_id)
                    if not uinfo:
                        await ws.send(json.dumps({
                            "type": "upload_ack",
                            "ok": False,
                            "stage": "chunk",
                            "transfer_id": transfer_id,
                            "message": "传输会话不存在或已过期",
                        }, ensure_ascii=False))
                        continue
                    try:
                        raw_bytes = base64.b64decode(data.get("data") or "")
                        uinfo["fp"].write(raw_bytes)
                        uinfo["received_bytes"] += len(raw_bytes)
                        await ws.send(json.dumps({
                            "type": "upload_ack",
                            "ok": True,
                            "stage": "chunk",
                            "transfer_id": transfer_id,
                            "index": int(data.get("index") or 0),
                            "received_bytes": uinfo["received_bytes"],
                        }, ensure_ascii=False))
                    except Exception as exc:
                        self._cleanup_upload(transfer_id, remove_part=True)
                        await ws.send(json.dumps({
                            "type": "upload_ack",
                            "ok": False,
                            "stage": "chunk",
                            "transfer_id": transfer_id,
                            "message": f"写入分片失败: {exc}",
                        }, ensure_ascii=False))
                elif msg_type == "upload_finish":
                    transfer_id = str(data.get("transfer_id") or "")
                    uinfo = self.active_uploads.get(transfer_id)
                    if not uinfo:
                        await ws.send(json.dumps({
                            "type": "upload_ack",
                            "ok": False,
                            "stage": "finish",
                            "transfer_id": transfer_id,
                            "message": "传输会话不存在",
                        }, ensure_ascii=False))
                        continue
                    dest = Path(uinfo["dest_path"])
                    part_path = Path(uinfo["part_path"])
                    expected_size = int(uinfo.get("expected_size") or 0)
                    received_bytes = int(uinfo.get("received_bytes") or 0)
                    try:
                        uinfo["fp"].flush()
                        uinfo["fp"].close()
                        uinfo["fp"] = None
                        if expected_size > 0 and received_bytes != expected_size:
                            raise ValueError(f"文件大小校验不一致 ({received_bytes}/{expected_size})")
                        os.replace(str(part_path), str(dest))
                        self.active_uploads.pop(transfer_id, None)
                        self.last_command_summary = f"接收文件: {dest.name} ({time.strftime('%H:%M:%S')})"
                        print(f"[UPLOAD] 接收完成: {dest} ({received_bytes} bytes)")
                        await ws.send(json.dumps({
                            "type": "upload_ack",
                            "ok": True,
                            "stage": "finish",
                            "transfer_id": transfer_id,
                            "file_name": dest.name,
                            "file_path": str(dest),
                            "received_bytes": received_bytes,
                        }, ensure_ascii=False))
                        tree_payload = await asyncio.to_thread(self.refresh_and_build_tree)
                        await self.broadcast(tree_payload)
                    except Exception as exc:
                        self._cleanup_upload(transfer_id, remove_part=True)
                        await ws.send(json.dumps({
                            "type": "upload_ack",
                            "ok": False,
                            "stage": "finish",
                            "transfer_id": transfer_id,
                            "message": f"保存文件失败: {exc}",
                        }, ensure_ascii=False))
                elif msg_type == "upload_cancel":
                    transfer_id = str(data.get("transfer_id") or "")
                    self._cleanup_upload(transfer_id, remove_part=True)
                elif msg_type in ("open", "play", "stop_play", "exit", "close", "next", "prev", "first", "last", "goto"):
                    self._record_command(msg_type, data.get("page"))
                    asyncio.create_task(self._dispatch_presentation_cmd(ws, msg_type, data))
        except Exception as exc:
            print(f"[WS] 连接结束: {exc}")
        finally:
            for tid in [k for k, v in self.active_uploads.items() if v.get("ws") is ws]:
                self._cleanup_upload(tid, remove_part=True)
            self.clients.discard(ws)

    async def watch_desktop_loop(self) -> None:
        last_signature = ""
        while True:
            tree_payload = await asyncio.to_thread(self.refresh_and_build_tree)
            sig = json.dumps(tree_payload["folders"], ensure_ascii=False)
            if sig != last_signature:
                last_signature = sig
                await self.broadcast(tree_payload)
            await asyncio.sleep(2.0)

    def start_tcp_fallback_server(self) -> None:
        if self._tcp_started:
            return
        self._tcp_started = True

        def serve_tcp() -> None:
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                srv.bind((WS_HOST, TCP_PORT))
                srv.listen(8)
            except Exception as exc:
                print(f"[TCP] bind {TCP_PORT} skipped: {exc}")
                return
            while True:
                try:
                    conn, _ = srv.accept()
                    with conn:
                        buf = conn.recv(4096).decode("utf-8", errors="ignore").strip()
                        if not buf:
                            continue
                        try:
                            req = json.loads(buf)
                            action = req.get("type") or req.get("action") or buf
                            self._record_command(action, req.get("page"))
                            res = execute_presentation_action(action, req.get("file_path"), req.get("page"))
                        except Exception:
                            self._record_command(buf)
                            res = execute_presentation_action(buf)
                        conn.sendall((json.dumps(res, ensure_ascii=False) + "\n").encode("utf-8"))
                except Exception:
                    continue

        t = threading.Thread(target=serve_tcp, daemon=True)
        t.start()

    def resolve_controller_html_path(self) -> Optional[Path]:
        candidates = []
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            candidates.append(Path(meipass) / CONTROLLER_HTML_NAME)
        if getattr(sys, "frozen", False):
            candidates.append(Path(sys.executable).resolve().parent / CONTROLLER_HTML_NAME)
        candidates.append(Path(__file__).resolve().parent / CONTROLLER_HTML_NAME)
        for p in candidates:
            if p.exists() and p.is_file():
                return p
        return None

    def start_http_controller_server(self) -> None:
        if getattr(self, "_http_started", False):
            return
        self._http_started = True
        html_path = self.resolve_controller_html_path()
        if not html_path:
            print(f"[HTTP] 未找到内置主控页 {CONTROLLER_HTML_NAME}，跳过 {HTTP_PORT} 端口服务")
            return

        def serve_http() -> None:
            from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

            config_file = get_state_file_path().parent / ".showagent_web_config.json"

            class ControllerHandler(BaseHTTPRequestHandler):
                def do_GET(self) -> None:  # noqa: N802
                    req_path = self.path.split("?", 1)[0]
                    if req_path == "/api/config":
                        try:
                            raw = config_file.read_bytes() if config_file.exists() else b"{}"
                            self.send_response(200)
                            self.send_header("Content-Type", "application/json; charset=utf-8")
                            self.send_header("Content-Length", str(len(raw)))
                            self.send_header("Cache-Control", "no-store")
                            self.end_headers()
                            self.wfile.write(raw)
                        except Exception as exc:
                            self.send_error(500, f"Config read error: {exc}")
                        return
                    if req_path in ("/", "/index.html", f"/{CONTROLLER_HTML_NAME}"):
                        try:
                            data = html_path.read_bytes()
                            self.send_response(200)
                            self.send_header("Content-Type", "text/html; charset=utf-8")
                            self.send_header("Content-Length", str(len(data)))
                            self.send_header("Cache-Control", "no-cache")
                            self.end_headers()
                            self.wfile.write(data)
                        except Exception as exc:
                            self.send_error(500, f"Read error: {exc}")
                        return
                    self.send_error(404, "Not Found")

                def do_POST(self) -> None:  # noqa: N802
                    req_path = self.path.split("?", 1)[0]
                    if req_path == "/api/config":
                        try:
                            length = int(self.headers.get("Content-Length", "0") or 0)
                            if length <= 0 or length > 2 * 1024 * 1024:
                                self.send_error(400, "Invalid payload size")
                                return
                            body = self.rfile.read(length)
                            parsed = json.loads(body.decode("utf-8"))
                            if not isinstance(parsed, dict):
                                self.send_error(400, "JSON object required")
                                return
                            config_file.write_text(
                                json.dumps(parsed, ensure_ascii=False, indent=2),
                                encoding="utf-8",
                            )
                            resp = b'{"ok":true}'
                            self.send_response(200)
                            self.send_header("Content-Type", "application/json; charset=utf-8")
                            self.send_header("Content-Length", str(len(resp)))
                            self.end_headers()
                            self.wfile.write(resp)
                        except Exception as exc:
                            self.send_error(500, f"Config save error: {exc}")
                        return
                    self.send_error(404, "Not Found")

                def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                    return

            try:
                srv = ThreadingHTTPServer((WS_HOST, HTTP_PORT), ControllerHandler)
                srv.daemon_threads = True
                srv.serve_forever()
            except Exception as exc:
                print(f"[HTTP] bind {HTTP_PORT} skipped: {exc}")

        t = threading.Thread(target=serve_http, daemon=True)
        t.start()

    async def run(self) -> None:
        self.loop = asyncio.get_running_loop()
        self.stop_event = asyncio.Event()
        self.server_ready = False
        self.server_error = None
        self.start_tcp_fallback_server()
        self.start_http_controller_server()
        info = get_machine_info(self.watched_dir)
        print("=" * 64)
        print("  ShowAgent · 跨平台多机演示受控端 (Keynote / PowerPoint)")
        print("=" * 64)
        print(f"[VICREO LISTENER] 系统架构: {info['os']} ({info['arch']})")
        print(f"[VICREO LISTENER] 本机主用局域网 IP: {info['ip']}")
        print(f"[VICREO LISTENER] 全部可用 IPv4: {', '.join(info['ips'])}")
        print(f"[VICREO LISTENER] 桌面监听目录: {self.watched_dir}")
        print(f"[VICREO LISTENER] 主控端请填写: {info['ip']}:{WS_PORT}")
        print(f"[VICREO LISTENER] WebSocket 地址: ws://{info['ip']}:{WS_PORT} (监听 {WS_HOST}:{WS_PORT})")
        print(f"[VICREO LISTENER] 通用 Web 主控台: http://{info['ip']}:{HTTP_PORT}")
        print("-" * 64)
        print("[权限提示] 首次使用请在「系统设置 -> 隐私与安全性」中开启：")
        print("  1. 自动化：允许 ShowAgentMac 控制 Keynote、Microsoft PowerPoint、System Events")
        print("  2. 辅助功能：勾选 ShowAgentMac（确保 PowerPoint 自定义跳页键码兜底生效）")
        print("=" * 64)
        watch_task = asyncio.create_task(self.watch_desktop_loop())
        try:
            async with websockets.serve(self.handle_ws, WS_HOST, WS_PORT, max_size=4 * 1024 * 1024):
                self.server_ready = True
                self.server_error = None
                await self.stop_event.wait()
        except OSError as exc:
            self.server_ready = False
            self.server_error = f"端口 {WS_PORT} 被占用或绑定失败 ({exc.strerror or exc})"
            print(f"[ERROR] {self.server_error}")
            await self.stop_event.wait()
        except Exception as exc:
            self.server_ready = False
            self.server_error = str(exc)
            print(f"[ERROR] 服务启动失败: {exc}")
            await self.stop_event.wait()
        finally:
            self.server_ready = False
            watch_task.cancel()


def get_log_file_path() -> Path:
    if platform.system().lower() == "windows":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        log_dir = base / "ShowAgentWin"
        log_dir.mkdir(parents=True, exist_ok=True)
        return log_dir / "ShowAgentWin.log"
    log_dir = Path.home() / "Library" / "Logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    return log_dir / "ShowAgentMac.log"


def setup_gui_logging() -> Path:
    log_path = get_log_file_path()
    try:
        if log_path.exists() and log_path.stat().st_size > 2 * 1024 * 1024:
            log_path.write_text("", encoding="utf-8")
        log_fp = open(log_path, "a", encoding="utf-8", buffering=1)
        sys.stdout = log_fp
        sys.stderr = log_fp
    except Exception:
        pass
    return log_path


def run_macos_menubar_app(hub: ListenerHub) -> bool:
    try:
        import objc
        from AppKit import (
            NSApplication,
            NSApplicationActivationPolicyAccessory,
            NSImage,
            NSMenu,
            NSMenuItem,
            NSPasteboard,
            NSPasteboardTypeString,
            NSStatusBar,
            NSVariableStatusItemLength,
        )
        from Foundation import NSObject
    except Exception as exc:
        print(f"[MENUBAR] AppKit 不可用，回退到终端运行模式: {exc}")
        return False

    log_path = get_log_file_path()
    if not sys.stdout or not sys.stdout.isatty():
        setup_gui_logging()

    def start_hub_thread() -> None:
        def _runner() -> None:
            try:
                asyncio.run(hub.run())
            except Exception as exc:
                print(f"[HUB] 后台线程异常: {exc}")

        t = threading.Thread(target=_runner, daemon=True)
        t.start()

    start_hub_thread()

    class ShowAgentMenuDelegate(NSObject):
        def initWithHub_(self, target_hub: ListenerHub):
            self = objc.super(ShowAgentMenuDelegate, self).init()
            if self is None:
                return None
            self.hub = target_hub
            self.copied_tip_until = 0.0
            return self

        def _add_info_item(self, menu: Any, title: str) -> None:
            item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(title, None, "")
            item.setEnabled_(False)
            menu.addItem_(item)

        def _add_action_item(self, menu: Any, title: str, action: str) -> Any:
            item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(title, action, "")
            item.setTarget_(self)
            menu.addItem_(item)
            return item

        def menuWillOpen_(self, menu: Any) -> None:
            menu.removeAllItems()
            info = get_machine_info(self.hub.watched_dir)
            addr = f"{info['ip']}:{WS_PORT}"

            if self.hub.server_ready:
                self._add_info_item(menu, f"● ShowAgentMac 运行中 (端口 {WS_PORT})")
            elif self.hub.server_error:
                self._add_info_item(menu, f"✕ {self.hub.server_error}")
            else:
                self._add_info_item(menu, "○ 正在启动监听服务...")

            if time.time() < self.copied_tip_until:
                self._add_action_item(menu, f"✓ 已复制：{addr}", "copyAddress:")
            else:
                self._add_action_item(menu, f"连接地址：{addr}（点击复制）", "copyAddress:")

            extra_ips = [ip for ip in info.get("ips", []) if ip != info["ip"]]
            if extra_ips:
                self._add_info_item(menu, f"其他可用 IP：{', '.join(extra_ips)}")

            self._add_info_item(menu, f"已连接主控端：{len(self.hub.clients)} 台")
            self._add_info_item(menu, f"最近指令：{self.hub.last_command_summary}")
            self._add_info_item(menu, f"系统架构：{info['os']} ({info['arch']})")
            ax_str = "✓ 已生效" if _mac_is_accessibility_trusted() else "⚠ 未生效"
            sc_str = "✓ 已生效" if _mac_has_screen_capture_access() else "○ 未开启"
            self._add_info_item(menu, f"权限体检：辅助功能 {ax_str} ｜ 录屏 {sc_str}")

            menu.addItem_(NSMenuItem.separatorItem())

            if self.hub.resolve_controller_html_path():
                self._add_action_item(menu, f"复制主控台网址：http://{info['ip']}:{HTTP_PORT}", "copyWebUrl:")
            self._add_action_item(menu, f"打开「{self.hub.watched_dir.name}」目录", "openWatchedFolder:")
            self._add_action_item(menu, "复制连接地址", "copyAddress:")

            menu.addItem_(NSMenuItem.separatorItem())

            perm_item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_("系统权限设置", None, "")
            perm_submenu = NSMenu.alloc().init()
            auto_item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                "打开「自动化」权限（控制 Keynote / PPT）", "openAutomationSettings:", ""
            )
            auto_item.setTarget_(self)
            perm_submenu.addItem_(auto_item)

            acc_item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                "打开「辅助功能」权限（物理键码兜底）", "openAccessibilitySettings:", ""
            )
            acc_item.setTarget_(self)
            perm_submenu.addItem_(acc_item)

            perm_item.setSubmenu_(perm_submenu)
            menu.addItem_(perm_item)

            self._add_action_item(menu, "查看运行日志", "openLogFile:")

            menu.addItem_(NSMenuItem.separatorItem())
            self._add_action_item(menu, "退出 ShowAgentMac", "quitApp:")

        def copyAddress_(self, sender: Any) -> None:
            info = get_machine_info(self.hub.watched_dir)
            addr = f"{info['ip']}:{WS_PORT}"
            pb = NSPasteboard.generalPasteboard()
            pb.clearContents()
            pb.setString_forType_(addr, NSPasteboardTypeString)
            self.copied_tip_until = time.time() + 3.0

        def copyWebUrl_(self, sender: Any) -> None:
            info = get_machine_info(self.hub.watched_dir)
            url = f"http://{info['ip']}:{HTTP_PORT}"
            pb = NSPasteboard.generalPasteboard()
            pb.clearContents()
            pb.setString_forType_(url, NSPasteboardTypeString)

        def openWatchedFolder_(self, sender: Any) -> None:
            self.hub.watched_dir = ensure_watched_desktop_folder()
            subprocess.Popen(["open", str(self.hub.watched_dir)])

        def openAutomationSettings_(self, sender: Any) -> None:
            subprocess.Popen(["open", "x-apple.systempreferences:com.apple.preference.security?Privacy_Automation"])

        def openAccessibilitySettings_(self, sender: Any) -> None:
            subprocess.Popen(["open", "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility"])

        def openLogFile_(self, sender: Any) -> None:
            if not log_path.exists():
                log_path.touch()
            subprocess.Popen(["open", str(log_path)])

        def quitApp_(self, sender: Any) -> None:
            self.hub.request_stop()
            NSApplication.sharedApplication().terminate_(None)

    app = NSApplication.sharedApplication()
    app.setActivationPolicy_(NSApplicationActivationPolicyAccessory)

    status_bar = NSStatusBar.systemStatusBar()
    status_item = status_bar.statusItemWithLength_(NSVariableStatusItemLength)
    button = status_item.button()
    if button is not None:
        icon = None
        if hasattr(NSImage, "imageWithSystemSymbolName_accessibilityDescription_"):
            try:
                icon = NSImage.imageWithSystemSymbolName_accessibilityDescription_(
                    "play.rectangle.fill", "ShowAgentMac"
                )
                if icon is None:
                    icon = NSImage.imageWithSystemSymbolName_accessibilityDescription_("display", "ShowAgentMac")
            except Exception:
                icon = None
        if icon is not None:
            icon.setTemplate_(True)
            button.setImage_(icon)
            button.setTitle_("")
        else:
            button.setTitle_("▶ PPT")
        button.setToolTip_("ShowAgentMac · PPT / Keynote 远程播控")

    menu = NSMenu.alloc().init()
    delegate = ShowAgentMenuDelegate.alloc().initWithHub_(hub)
    menu.setDelegate_(delegate)
    status_item.setMenu_(menu)

    # Keep strong references in module global so GC does not collect status_item/delegate
    global _MAC_MENUBAR_REFS
    _MAC_MENUBAR_REFS = [status_item, menu, delegate]

    app.run()
    return True


def _copy_text_windows(text: str) -> None:
    import ctypes
    CF_UNICODETEXT = 13
    GMEM_MOVEABLE = 0x0002
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    data = (text + "\0").encode("utf-16-le")
    if not user32.OpenClipboard(None):
        return
    try:
        user32.EmptyClipboard()
        h_mem = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
        if not h_mem:
            return
        ptr = kernel32.GlobalLock(h_mem)
        if ptr:
            ctypes.memmove(ptr, data, len(data))
            kernel32.GlobalUnlock(h_mem)
            user32.SetClipboardData(CF_UNICODETEXT, h_mem)
    finally:
        user32.CloseClipboard()


def run_windows_tray_app(hub: ListenerHub) -> bool:
    try:
        import pystray
        from PIL import Image, ImageDraw
    except Exception as exc:
        print(f"[TRAY] pystray/Pillow 不可用，回退到终端运行模式: {exc}")
        return False

    log_path = get_log_file_path()
    if not sys.stdout or not sys.stdout.isatty():
        setup_gui_logging()

    def _runner() -> None:
        try:
            asyncio.run(hub.run())
        except Exception as exc:
            print(f"[HUB] 后台线程异常: {exc}")

    threading.Thread(target=_runner, daemon=True).start()

    def create_tray_image() -> Any:
        img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        draw.rounded_rectangle([4, 4, 60, 60], radius=14, fill=(37, 99, 235, 255))
        draw.polygon([(24, 19), (24, 45), (46, 32)], fill=(255, 255, 255, 255))
        return img

    copied_tip_until = [0.0]

    def get_status_text(_item: Any) -> str:
        if hub.server_ready:
            return f"● ShowAgentWin 运行中 (端口 {WS_PORT})"
        if hub.server_error:
            return f"✕ {hub.server_error}"
        return "○ 正在启动监听服务..."

    def get_addr_text(_item: Any) -> str:
        info = get_machine_info(hub.watched_dir)
        addr = f"{info['ip']}:{WS_PORT}"
        if time.time() < copied_tip_until[0]:
            return f"✓ 已复制：{addr}"
        return f"连接地址：{addr}（点击复制）"

    def get_clients_text(_item: Any) -> str:
        return f"已连接主控端：{len(hub.clients)} 台"

    def get_last_cmd_text(_item: Any) -> str:
        return f"最近指令：{hub.last_command_summary}"

    def get_arch_text(_item: Any) -> str:
        info = get_machine_info(hub.watched_dir)
        return f"系统架构：{info['os']} ({info['arch']})"

    def on_copy_address(icon: Any, _item: Any) -> None:
        info = get_machine_info(hub.watched_dir)
        addr = f"{info['ip']}:{WS_PORT}"
        _copy_text_windows(addr)
        copied_tip_until[0] = time.time() + 3.0
        try:
            icon.notify(f"已复制连接地址：{addr}", "ShowAgentWin")
        except Exception:
            pass

    def on_open_folder(_icon: Any, _item: Any) -> None:
        hub.watched_dir = ensure_watched_desktop_folder()
        try:
            os.startfile(str(hub.watched_dir))  # type: ignore[attr-defined]
        except Exception:
            pass

    def on_open_log(_icon: Any, _item: Any) -> None:
        if not log_path.exists():
            log_path.touch()
        try:
            os.startfile(str(log_path))  # type: ignore[attr-defined]
        except Exception:
            pass

    def on_copy_web_url(icon: Any, _item: Any) -> None:
        info = get_machine_info(hub.watched_dir)
        url = f"http://{info['ip']}:{HTTP_PORT}"
        _copy_text_windows(url)
        try:
            icon.notify(f"已复制主控台网址：{url}", "ShowAgentWin")
        except Exception:
            pass

    def on_quit(icon: Any, _item: Any) -> None:
        hub.request_stop()
        icon.stop()

    menu = pystray.Menu(
        pystray.MenuItem(get_status_text, None, enabled=False),
        pystray.MenuItem(get_addr_text, on_copy_address, default=True),
        pystray.MenuItem(get_clients_text, None, enabled=False),
        pystray.MenuItem(get_last_cmd_text, None, enabled=False),
        pystray.MenuItem(get_arch_text, None, enabled=False),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem(
            lambda _item: f"复制主控台网址：http://{get_machine_info(hub.watched_dir)['ip']}:{HTTP_PORT}",
            on_copy_web_url,
        ),
        pystray.MenuItem(lambda _item: f"打开「{hub.watched_dir.name}」目录", on_open_folder),
        pystray.MenuItem("复制连接地址", on_copy_address),
        pystray.MenuItem("查看运行日志", on_open_log),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("退出 ShowAgentWin", on_quit),
    )

    tray_icon = pystray.Icon(
        "ShowAgentWin",
        create_tray_image(),
        "ShowAgentWin · PPT 远程播控",
        menu,
    )
    tray_icon.run()
    return True


if __name__ == "__main__":
    hub = ListenerHub()
    cli_only = "--cli" in sys.argv
    sys_name = platform.system().lower()
    if sys_name == "darwin" and not cli_only:
        if run_macos_menubar_app(hub):
            sys.exit(0)
    elif sys_name == "windows" and not cli_only:
        if run_windows_tray_app(hub):
            sys.exit(0)
    try:
        asyncio.run(hub.run())
    except KeyboardInterrupt:
        print("\n[VICREO LISTENER] 已停止")
