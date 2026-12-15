# 跨平台 PPT / Keynote 局域网多机播控系统（ShowAgentMac + Web 主控台）

适用于演出/会场局域网多机同步控制 **macOS（Keynote / PowerPoint）** 与 **Windows（PowerPoint）** 的轻量播控方案，无需外网、无需云端服务器。

---

## 目录结构

- `PPT+Keynote_远程控制.html`：单文件 Web 主控台（已内联全部样式，纯离线局域网可直接用浏览器打开）
- `vicreo_style_listener_mac.py`：跨平台受控端监听服务（macOS 顶部菜单栏驻留 / Windows 任务栏右下角系统托盘驻留，支持 Keynote / PowerPoint / WPS 首页、末页、自定义页码跳转与物理键码兜底）
- `.github/workflows/build-mac-pkg.yml`：GitHub Actions 云端 Apple Silicon（M 系列芯片）与 Intel（`x86_64`）自动编译 `.pkg` 配置
- `.github/workflows/build-windows-exe.yml`：GitHub Actions 云端 Windows（`x64`）系统托盘独立 `.exe` 自动编译配置
- `packaging/build_pkg.sh`：`.app` 组装、Ad-hoc 签名与 `.pkg` 安装包构建脚本
- `一键打包_生成PKG.command`：本地 Mac 双击一键打包备用脚本（带错误暂停防闪退）

---

## 方式一：GitHub Actions 云端自动编译 macOS `.pkg`（支持 M 芯片与 Intel，新 Mac 免装 Python）

1. 在 GitHub 新建一个仓库（私有即可），将本目录全部文件（务必包含 `.github/workflows/build-mac-pkg.yml`）上传到仓库根目录。
2. 打开仓库顶部的 **Actions** 页面 -> 左侧点击 **Build ShowAgentMac PKG (Apple Silicon & Intel)** -> 点击右侧 **Run workflow**（可选同时编译或单独编译 `arm64` / `x86_64`）。
3. 等待约 1~2 分钟编译完成后，点进本次运行详情页，在页面底部的 **Artifacts** 按设备芯片下载对应压缩包：
   - **M 系列芯片（Apple Silicon）**：下载 **`ShowAgentMac-arm64-PKG`** -> 解压得到 `ShowAgentMac-arm64.pkg`
   - **Intel 芯片（`x86_64`）**：下载 **`ShowAgentMac-x86_64-PKG`** -> 解压得到 `ShowAgentMac-x86_64.pkg`
4. 将对应 `.pkg` 拷贝到新 Mac：
   - **右键点击** `.pkg` -> 选择 **「打开」**（避免直接双击被未签名安全提示拦截），按向导安装到「应用程序」。
   - 打开「应用程序」双击 **ShowAgentMac**，无终端窗口、无程序坞图标，直接驻留在**屏幕顶部菜单栏右侧**（类似 VICREO Listener）。
   - 点击顶部菜单栏图标，即可查看运行状态、一键复制本机局域网 IP（如 `192.168.1.50:8765`）、打开桌面 `演讲文件` 目录、跳转系统权限设置或安全退出。

> 若双击安装或启动时仍被 macOS 安全机制拦截：
> - 前往 **系统设置 -> 隐私与安全性** 底部点击「仍要打开」；或
> - 在终端执行：`xattr -dr com.apple.quarantine /Applications/ShowAgentMac.app`

---

## 首次使用必做：开启 macOS 隐私权限

在新 Mac 首次控制 Keynote / PowerPoint 前，请点击菜单栏图标 -> **「系统权限设置」**（或前往 **系统设置 -> 隐私与安全性**）：

1. **自动化**：允许 **`ShowAgentMac`** 控制 **Keynote**、**Microsoft PowerPoint** 和 **System Events**。
2. **辅助功能**：点击 `+` 添加并勾选 **`ShowAgentMac`**，确保 PowerPoint 放映态自定义页码跳转的物理键码兜底（数字 + 回车）正常生效。

---

## Web 主控端使用提示

- 直接用手机 / iPad / 电脑浏览器打开 `PPT+Keynote_远程控制.html`（离线可用）。
- 点击右上角 **「+ 添加机器」**：支持直接粘贴 `192.168.1.50:8765` 或 `192.168.1.50:8765 舞台Mac` 自动拆分，点击 **「测试连通」** 可秒测握手延迟与自动识别系统。
- 点击右上角 **「配置/备份」**：可将全部机位 IP 与 6+ 通道快捷按钮导出为 JSON 文件，换场或更换控台设备时一键导入恢复。
