#!/usr/bin/env bash
set -u

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPT_DIR"

pause_and_exit() {
  local code="${1:-0}"
  echo ""
  if [[ "$code" -eq 0 ]]; then
    echo "✅ 全部步骤执行完成！按任意键关闭窗口..."
  else
    echo "❌ 打包过程中出现错误（退出码: $code）。请将上方报错信息截图或复制发送排查。"
    echo "按任意键关闭窗口..."
  fi
  read -r -n 1 -s
  exit "$code"
}

echo "============================================================"
echo "  ShowAgentMac 本地一键打包工具 (.app + .pkg)"
echo "============================================================"

if ! command -v python3 >/dev/null 2>&1; then
  echo "[!] 未检测到 Python 3，正在为您打开官方 macOS 安装包下载页面..."
  open "https://www.python.org/downloads/macos/" || true
  echo "安装完 Python 3 后，重新双击本脚本即可自动打包。"
  pause_and_exit 1
fi

echo "[1/5] 检测到 Python: $(python3 --version) ($(uname -m))"
echo "[2/5] 创建并激活虚拟环境 .venv_build ..."
python3 -m venv .venv_build || pause_and_exit 1
# shellcheck disable=SC1091
source .venv_build/bin/activate || pause_and_exit 1

echo "[3/5] 安装打包依赖 (websockets, pyinstaller, pyobjc-framework-Cocoa)..."
if ! python -m pip install --upgrade pip websockets pyinstaller pyobjc-framework-Cocoa; then
  echo "[提示] 默认源安装失败，自动切换清华镜像重试..."
  python -m pip install -i https://pypi.tuna.tsinghua.edu.cn/simple --upgrade pip websockets pyinstaller pyobjc-framework-Cocoa || pause_and_exit 1
fi

echo "[4/5] 使用 PyInstaller 编译独立可执行文件..."
pyinstaller --noconfirm --clean --onefile --name ShowAgentMac --add-data "PPT+Keynote_远程控制.html:." --collect-all websockets --hidden-import AppKit --hidden-import Foundation --hidden-import objc vicreo_style_listener_mac.py || pause_and_exit 1

echo "[5/5] 组装 ShowAgentMac.app 并生成 .pkg 安装包..."
chmod +x packaging/build_pkg.sh
./packaging/build_pkg.sh || pause_and_exit 1

open "$SCRIPT_DIR" || true
pause_and_exit 0
