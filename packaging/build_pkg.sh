#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$ROOT_DIR"

APP_NAME="ShowAgentMac"
BUNDLE_ID="com.pptcontrol.showagentmac"
APP_VERSION="${APP_VERSION:-2.0.0}"
ARCH_LABEL="$(uname -m)"
DIST_DIR="$ROOT_DIR/dist"
BUILD_STAGE="$ROOT_DIR/build/pkg_stage"
APP_BUNDLE="$BUILD_STAGE/${APP_NAME}.app"
COMPONENT_PKG="$BUILD_STAGE/${APP_NAME}-component.pkg"
COMPONENT_PLIST="$BUILD_STAGE/component.plist"
OUT_PKG="$ROOT_DIR/${APP_NAME}-${ARCH_LABEL}.pkg"
OUT_APP="$ROOT_DIR/${APP_NAME}.app"
OUT_BIN="$DIST_DIR/${APP_NAME}"

echo "============================================================"
echo "  Building ${APP_NAME} (.app + .pkg) for macOS (${ARCH_LABEL})"
echo "============================================================"

if [[ "$(uname -s)" != "Darwin" ]]; then
  echo "[ERROR] 此脚本必须在 macOS 环境（本地 Mac 或 GitHub Actions macos runner）中运行。"
  exit 1
fi

if [[ ! -f "$OUT_BIN" ]]; then
  echo "[ERROR] 未找到 PyInstaller 编译产物: $OUT_BIN"
  exit 1
fi

echo "[1/4] 检查二进制架构..."
file "$OUT_BIN"

echo "[2/4] 组装 ${APP_NAME}.app 应用包..."
rm -rf "$BUILD_STAGE" "$OUT_APP" "$OUT_PKG"
mkdir -p "$APP_BUNDLE/Contents/MacOS" "$APP_BUNDLE/Contents/Resources"

cp "$OUT_BIN" "$APP_BUNDLE/Contents/MacOS/${APP_NAME}Bin"
chmod +x "$APP_BUNDLE/Contents/MacOS/${APP_NAME}Bin"

cat > "$APP_BUNDLE/Contents/MacOS/${APP_NAME}Launcher" <<'LAUNCHER_EOF'
#!/usr/bin/env bash
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
BIN_PATH="$SCRIPT_DIR/ShowAgentMacBin"

# 如果已在交互式终端内直接运行，则直接在当前窗口执行
if [[ -t 0 && -t 1 ]]; then
  exec "$BIN_PATH"
fi

# 从「应用程序」双击启动时，自动拉起终端窗口显示本机真实局域网 IP 与实时日志
ESCAPED_BIN="${BIN_PATH//\"/\\\"}"
osascript <<OSA_EOF
tell application "Terminal"
    activate
    do script "clear && \"${ESCAPED_BIN}\""
end tell
OSA_EOF
LAUNCHER_EOF
chmod +x "$APP_BUNDLE/Contents/MacOS/${APP_NAME}Launcher"

cat > "$APP_BUNDLE/Contents/Info.plist" <<PLIST_EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleDevelopmentRegion</key>
  <string>zh_CN</string>
  <key>CFBundleDisplayName</key>
  <string>${APP_NAME}</string>
  <key>CFBundleExecutable</key>
  <string>${APP_NAME}Launcher</string>
  <key>CFBundleIdentifier</key>
  <string>${BUNDLE_ID}</string>
  <key>CFBundleInfoDictionaryVersion</key>
  <string>6.0</string>
  <key>CFBundleName</key>
  <string>${APP_NAME}</string>
  <key>CFBundlePackageType</key>
  <string>APPL</string>
  <key>CFBundleShortVersionString</key>
  <string>${APP_VERSION}</string>
  <key>CFBundleVersion</key>
  <string>${APP_VERSION}</string>
  <key>LSMinimumSystemVersion</key>
  <string>12.0</string>
  <key>NSHighResolutionCapable</key>
  <true/>
  <key>NSAppleEventsUsageDescription</key>
  <string>ShowAgentMac 需要通过自动化权限控制 Keynote、Microsoft PowerPoint 与 System Events，用于局域网远程翻页与跳页。</string>
  <key>NSDesktopFolderUsageDescription</key>
  <string>ShowAgentMac 需要访问桌面「演讲文件」目录，以便向主控台同步演示文稿列表。</string>
  <key>NSLocalNetworkUsageDescription</key>
  <string>ShowAgentMac 需要在局域网 8765 端口提供 WebSocket 服务以接收主控台播控指令。</string>
</dict>
</plist>
PLIST_EOF

echo "[3/4] 对 ${APP_NAME}.app 执行 Ad-hoc 签名（Apple Silicon 必需）..."
codesign --force --deep --sign - "$APP_BUNDLE"
codesign --verify --verbose=2 "$APP_BUNDLE"

# 复制一份 .app 到项目根目录便于排查或直接使用
cp -R "$APP_BUNDLE" "$OUT_APP"

echo "[4/4] 使用 pkgbuild + productbuild 打包安装程序 (${OUT_PKG})..."
PKG_PAYLOAD="$BUILD_STAGE/payload"
mkdir -p "$PKG_PAYLOAD"
cp -R "$APP_BUNDLE" "$PKG_PAYLOAD/${APP_NAME}.app"

# 禁用 BundleIsRelocatable，确保总是安装到 /Applications/ShowAgentMac.app
pkgbuild --analyze --root "$PKG_PAYLOAD" "$COMPONENT_PLIST"
/usr/libexec/PlistBuddy -c "Set :0:BundleIsRelocatable false" "$COMPONENT_PLIST" 2>/dev/null || true

pkgbuild \
  --root "$PKG_PAYLOAD" \
  --component-plist "$COMPONENT_PLIST" \
  --identifier "$BUNDLE_ID" \
  --version "$APP_VERSION" \
  --install-location "/Applications" \
  "$COMPONENT_PKG"

productbuild \
  --package "$COMPONENT_PKG" \
  "$OUT_PKG"

echo "============================================================"
echo "  打包完成！"
echo "  PKG 安装包: $OUT_PKG"
echo "  APP 应用包: $OUT_APP"
echo "============================================================"
ls -lh "$OUT_PKG"
