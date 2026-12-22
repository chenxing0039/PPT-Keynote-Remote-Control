#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$ROOT_DIR"

APP_NAME="ShowAgentMac"
BUNDLE_ID="com.pptcontrol.showagentmac"
APP_VERSION="${APP_VERSION:-2.0.0}"
ARCH_LABEL="$(uname -m)"
if [[ "$ARCH_LABEL" == "x86_64" ]]; then
  MIN_MACOS_VERSION="${MIN_MACOS_VERSION:-10.13}"
else
  MIN_MACOS_VERSION="${MIN_MACOS_VERSION:-12.0}"
fi
DIST_DIR="$ROOT_DIR/dist"
BUILD_STAGE="$ROOT_DIR/build/pkg_stage"
APP_BUNDLE="$BUILD_STAGE/${APP_NAME}.app"
COMPONENT_PKG="$BUILD_STAGE/${APP_NAME}-component.pkg"
COMPONENT_PLIST="$BUILD_STAGE/component.plist"
PKG_FILENAME="${PKG_FILENAME:-${APP_NAME}-${ARCH_LABEL}.pkg}"
OUT_PKG="$ROOT_DIR/${PKG_FILENAME}"
OUT_APP="$ROOT_DIR/${APP_NAME}.app"
OUT_APP_SRC="$DIST_DIR/${APP_NAME}.app"
OUT_BIN="$DIST_DIR/${APP_NAME}"

echo "============================================================"
echo "  Building ${APP_NAME} (.app + .pkg) for macOS (${ARCH_LABEL})"
echo "============================================================"

if [[ "$(uname -s)" != "Darwin" ]]; then
  echo "[ERROR] 此脚本必须在 macOS 环境（本地 Mac 或 GitHub Actions macos runner）中运行。"
  exit 1
fi

if [[ -d "$OUT_APP_SRC" && -f "$OUT_APP_SRC/Contents/MacOS/${APP_NAME}" ]]; then
  echo "[1/4] 检测到极速秒开 --windowed --onedir .app 产物，检查二进制架构..."
  file "$OUT_APP_SRC/Contents/MacOS/${APP_NAME}"
elif [[ -f "$OUT_BIN" ]]; then
  echo "[1/4] 检查二进制架构..."
  file "$OUT_BIN"
else
  echo "[ERROR] 未找到 PyInstaller 编译产物: $OUT_APP_SRC 或 $OUT_BIN"
  exit 1
fi

echo "[2/4] 组装 ${APP_NAME}.app 应用包..."
rm -rf "$BUILD_STAGE" "$OUT_APP" "$OUT_PKG"
mkdir -p "$BUILD_STAGE"

if [[ -d "$OUT_APP_SRC" ]]; then
  cp -R "$OUT_APP_SRC" "$APP_BUNDLE"
  mkdir -p "$APP_BUNDLE/Contents/Resources"
  find "$APP_BUNDLE" -name "*.dist-info" -type d -exec rm -rf {} + || true
else
  mkdir -p "$APP_BUNDLE/Contents/MacOS" "$APP_BUNDLE/Contents/Resources"
  cp "$OUT_BIN" "$APP_BUNDLE/Contents/MacOS/${APP_NAME}"
fi
chmod +x "$APP_BUNDLE/Contents/MacOS/${APP_NAME}"

ICON_PNG="$ROOT_DIR/assets/icons/slide_control.png"
ICON_PLIST_ENTRY=""
if [[ -f "$ICON_PNG" ]]; then
  echo "    生成自定义图标 AppIcon.icns..."
  ICONSET="$BUILD_STAGE/AppIcon.iconset"
  mkdir -p "$ICONSET"
  for sz in 16 32 128 256 512; do
    sips -z $sz $sz "$ICON_PNG" --out "$ICONSET/icon_${sz}x${sz}.png" >/dev/null
    sz2=$((sz * 2))
    sips -z $sz2 $sz2 "$ICON_PNG" --out "$ICONSET/icon_${sz}x${sz}@2x.png" >/dev/null
  done
  iconutil -c icns "$ICONSET" -o "$APP_BUNDLE/Contents/Resources/AppIcon.icns"
  ICON_PLIST_ENTRY="  <key>CFBundleIconFile</key><string>AppIcon</string>"
fi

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
  <string>${APP_NAME}</string>
${ICON_PLIST_ENTRY}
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
  <string>${MIN_MACOS_VERSION}</string>
  <key>LSUIElement</key>
  <true/>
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
