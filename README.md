<div align="center">

# 🌌 鸿蒙星空自动化助手 (XingkongAuto)

**HDC 直连 · 跨分辨率自适应 · 解压即用 · 轻快稳定的 HarmonyOS 鸿蒙星空全自动收种与好友巡游助手**

[![Release](https://img.shields.io/badge/Release-v0.6.0-2ea44f?style=flat-square&logo=github)](https://github.com/zjking/hongmeng-xingkong-auto/releases/tag/v0.6.0)
[![Platform](https://img.shields.io/badge/Platform-Windows%2010%2F11%20x64-0078D6?style=flat-square&logo=windows)](https://github.com/zjking/hongmeng-xingkong-auto/releases)
[![HarmonyOS](https://img.shields.io/badge/HarmonyOS-HDC%20直连-000000?style=flat-square)](https://github.com/zjking/hongmeng-xingkong-auto)
[![Python](https://img.shields.io/badge/Python-3.12-3776AB?style=flat-square&logo=python&logoColor=white)](https://www.python.org/)
[![GUI](https://img.shields.io/badge/GUI-PySide6%206.9-41CD52?style=flat-square&logo=qt&logoColor=white)](https://doc.qt.io/qtforpython-6/)
[![Vision](https://img.shields.io/badge/Vision-OpenCV-5C3EE8?style=flat-square&logo=opencv&logoColor=white)](https://opencv.org/)

<p>
  <a href="#-核心特性">核心特性</a> •
  <a href="#-快速开始">快速开始</a> •
  <a href="#-命令行cli速查">CLI 速查</a> •
  <a href="#-换机型--换皮肤兜底指南">校准与换皮</a> •
  <a href="#-项目架构">项目架构</a> •
  <a href="#-常见问题-faq">FAQ</a> •
  <a href="#-版本更新摘要">更新日志</a>
</p>

</div>

---

## 📸 界面预览

<div align="center">
  <img src="docs/screenshot-gui.jpg" alt="鸿蒙星空自动化助手图形界面预览" width="90%" />
  <br />
  <sub>实机运行截图（已遮挡设备序列号与游戏昵称）：顶部 HDC 实时状态栏、休眠探测与保活参数、作物循环控制、手机实时画面预览与运行日志</sub>
</div>

---

## ✨ 核心特性

- **🚀 开箱即用，轻快稳定**  
  Windows 免安装版内置 Python 运行环境、PySide6、OpenCV 与 `bin/hdc.exe`，解压即用，无需额外安装环境或依赖。
- **🌻 自家花园全自动收种 + 18 种内置预设作物**  
  自动识别成熟作物 → 收获 → 播种 → 等待成熟 → 循环往复。**内置 18 种预设作物**：前 12 种已预置种子图标（黄/彩向日葵、白/粉初心蕊、粉/蓝筑梦花、紫/蓝听海铃、珊瑚/彩色星云球、黄/红时光珀，成熟时间 1 分钟~180 分钟），**新增 #13–#18 草莓毛茸茸、芋泥毛绒绒、霞汐水晶莲、鎏金水晶莲、桃汐发条葵、绮幻发条葵共 6 种 240 分钟作物**，支持在 GUI 一键采集图标后使用；成熟时间上限放宽至 **86400 秒 / 24 小时**，并支持**同系双色防混淆匹配加固**。非向日葵作物采用**与外观无关的点地块探测**判断成熟/空地/生长中，通用稳健。
- **🔄 底部版本号展示与 4 层安全 HTTPS 自动更新检测**  
  GUI 底部新增当前版本号展示，启动时后台静默执行 **4 层安全 HTTPS 顺延检测**（GitHub API → GitHub Redirect → jsDelivr → 官方版本清单），发现新版本时点击 **「有新版本」** 即可跳转下载页。
- **🌙 智能防休眠 / 防锁屏保活**  
  HarmonyOS 7 下通过 `hidumper` 只读探测系统 `ScreenOffTime` 休眠时间并自动换算推荐安全保活间隔（读取失败回退 `45s`，换算范围 `3s~300s`）；**仅在确认处于干净花园且等待成熟阶段**轻点天空安全点 `(1000, 700)`，严防弹层误触。
- **🔌 HDC 无线调试（TCP/IP）+ 三模实时监测**  
  支持 **自动 / USB / 无线（TCP/IP）** 三种连接模式；精准识别 **4 态**（`connected` / `no_device` / `offline_or_unauthorized` / `hdc_error`），结合轻量 `shell echo xk_ok` 探活与多设备 USB 优先顺延。GUI 顶部状态卡后台异步检测（空闲期 `5s` 轮询，运行期自动降频至 `20s`），界面底部提供公众号悬停二维码浮层。
- **🖼️ 一键【获取最新画面】异步刷新**  
  手机实时画面区新增 **「获取最新画面」** 按钮，后台异步抓帧刷新预览（不阻塞界面、不污染日志与常规循环状态）。
- **🤝 好友花园单采与自动巡游**  
  支持采集当前所在好友花园的全部可采花，也支持自动进入好友列表依次巡游切换卡片采集（默认上限 23 位），完成后自动点 **「回家」** 返回本家花园。
- **🛡️ v0.4.0 跨分辨率 / 抗缩放 / 换皮三重兜底**
  1. **相对坐标 + 脱敏设备档案**：以 `metrics.py` 实现跨分辨率相对坐标换算，`profiles.py` 按设备标识 SHA256 前 12 位持久化脱敏档案 `data/profiles/<hash>.json`；预检读取物理分辨率，运行期零耗时复用截图尺寸。
  2. **多模板池 + `Color → Gray → Edge` 三级降级匹配**：应对相机缩放、亮度变化与环境皮肤切换，命中率更高、误判更少。
  3. **`L0–L4` 失败自愈状态机 + GUI 一键校准**：异常逐级恢复（轻重试 → 关弹层/回安全点 → 回花园 → 重拉元服务 → 告警停止），并内置 **一键校准向导** 与 **采图补模板**。

---

## 🚀 快速开始

### 方式一：Windows 免安装包（推荐）

前往 **[GitHub Releases](https://github.com/zjking/hongmeng-xingkong-auto/releases)** 下载最新 `XingkongAuto-v0.6.0-Windows-x64.zip`：

1. **完整解压**压缩包到任意有写入权限的文件夹（切勿只复制 exe 或在压缩包内直接运行）。
2. **手机开启 USB 调试（3 步）**：
   - 手机 `设置 → 系统和更新 → 开发人员选项 → 打开 USB 调试`；
   - 用 USB 数据线连接电脑并保持解锁亮屏；
   - 首次连接在手机弹窗中点击 **「允许 / 始终允许」**；如需无线调试，可在界面选择 **「无线调试（TCP/IP）」** 并填入手机显示的 `HOST:PORT` 连接（无需长期插线）。
3. **启动使用**：双击 **`鸿蒙星空自动化助手.exe`**，确认顶部 HDC 状态为 **「● 已连接」**，选择循环作物与成熟时间，点击 **「▶ 开始自动循环」**。

> 首次运行会在程序同级目录自动生成本地数据：`data/config.json`、`data/profiles/`、`logs/`、`shots/`（均已被 `.gitignore` 忽略）。

### 方式二：源码运行

环境要求：Windows 10/11 x64、Python 3.12。

```bat
git clone https://github.com/zjking/hongmeng-xingkong-auto.git
cd hongmeng-xingkong-auto

python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt

:: 启动图形界面（推荐）
start_gui.bat
```

核心依赖：`Pillow>=10`、`numpy>=1.24`、`opencv-python-headless>=4.8,<5.1`、`PySide6-Essentials==6.9.1`。

---

## ⌨️ 命令行（CLI）速查

> `--help`、`--list-crops`、`--check-hdc` 与 `--doctor` 均采用延迟导入，**即使没有安装 OpenCV / PySide6 也可独立运行**。  
> 使用虚拟环境时，请将 `python` 替换为 `.venv\Scripts\python.exe`。

| 参数 | 说明 | 示例 |
| --- | --- | --- |
| `--doctor` | 一站式诊断：HDC 状态、实时分辨率、设备档案、模板池统计、休眠时间与推荐保活间隔 | `python cli.py --doctor` |
| `--check-hdc` | 轻量检测 HDC 连接状态并读取手机休眠时间与推荐保活间隔（正常返回 `0`） | `python cli.py --check-hdc` |
| `--profile` | 指定设备档案 ID（12 位哈希）或档案 JSON 文件路径 | `python cli.py --doctor --profile <id或路径>` |
| `--loop` | 持续自动循环：收获 → 播种 → 等待成熟 | `python cli.py --loop` |
| `--once` | 只执行一轮收获与播种 | `python cli.py --once` |
| `--crop` | 指定循环作物名称（自动填充内置推荐成熟时间） | `python cli.py --loop --crop 彩色向日葵` |
| `--list-crops` | 列出内置作物、成熟时间及是否已有种子图标模板 | `python cli.py --list-crops` |
| `--keep-awake` / `--no-keep-awake` | 显式开启或关闭防休眠保活 | `python cli.py --loop --no-keep-awake` |
| `--keep-awake-interval SEC` | 自定义防休眠保活点击间隔（秒，范围 `3~3600`） | `python cli.py --loop --keep-awake-interval 45` |
| `--collect-friend` | 采集当前所在好友花园的全部可采花 | `python cli.py --collect-friend` |
| `--tour-friends N` | 依次巡游最多 `N` 位好友并自动采集，完成后回家 | `python cli.py --tour-friends 23` |
| `--maturity` / `--interval` / `--click-ms` | 手动覆盖成熟秒数 / 轮询秒数 / 连点间隔毫秒 | `python cli.py --loop --maturity 180 --interval 10` |
| `--unlocked` / `--device` | 覆盖已解锁地块数 / 指定 HDC 设备序列号 | `python cli.py --once --unlocked 20` |
| `--connection-mode` | HDC 连接方式：`auto`（自动，优先 USB）/ `usb`（仅 USB）/ `wireless`（无线 TCP/IP） | `python cli.py --doctor --connection-mode auto` |
| `--wireless HOST:PORT` | 指定无线调试目标地址（格式 `HOST:PORT`），自动启用无线调试连接 | `python cli.py --check-hdc --wireless HOST:PORT` |

```bat
:: 推荐首次上手先做一次全链路诊断
python cli.py --doctor

:: 指定彩色向日葵并自定义保活间隔持续挂机
python cli.py --loop --crop 彩色向日葵 --keep-awake --keep-awake-interval 60

:: 仅执行一轮白色初心蕊收种
python cli.py --once --crop 白色初心蕊
```

---

## 🎨 换机型 / 换皮肤兜底指南

默认坐标与基准模板基于 **HUAWEI Mate 80 Pro Max（HarmonyOS 7，1320×2848）** 实测。若更换不同分辨率手机或游戏内切换新环境皮肤导致按钮/UI 识别不稳定，可直接在 GUI 自助完成适配：

1. **一键校准向导**：按提示在手机实时画面上依次点选关键点位（如天空安全点、好友按钮、拜访、回家、卡片条等），自动按相对坐标写入脱敏设备档案 `data/profiles/<sha256前12位>.json`，不污染源码、不覆盖默认模板。
2. **采图补模板**：当新皮肤导致「好友按钮 / 收获篮 / 种子栏 / 小剪刀 / 大剪刀」匹配分数偏低时，直接截取新皮肤对应区域加入多模板池，即刻生效，与 `Color → Gray → Edge` 三级降级协同兜底。
3. **自定义作物图标**：选择作物后点击 **「采集种子图标」** → 手机打开底部种子栏 → 在弹窗中点击目标图标中心，即可保存到 `assets/templates/crops/`。

---

## 🏗️ 项目架构

```text
hongmeng-xingkong-auto/
├─ app.py                          # PySide6 图形界面（状态卡、校准向导、采图补模板、实时预览）
├─ cli.py                          # 命令行入口（延迟导入，支持无 OpenCV 诊断）
├─ start_gui.bat                   # 双击启动 GUI（优先 .venv / venv / PATH）
├─ run_loop.bat                    # 双击启动 CLI 循环
├─ requirements.txt                # Python 依赖清单
├─ xingkong/                       # 核心自动化模块
│  ├─ __init__.py                  # 版本号（当前 0.6.0）
│  ├─ config.py                    # 路径、默认参数、配置读写与迁移
│  ├─ device.py                    # HDC 连接 4 态检测、截图、触控、休眠探测与分辨率预检
│  ├─ vision.py                    # 多尺度/三级降级模板匹配、页面状态、成熟花、好友标记
│  ├─ crops.py                     # 内置作物目录与种子图标模板管理
│  ├─ metrics.py                   # [v0.4.0] 跨分辨率相对坐标换算与基准缩放
│  ├─ profiles.py                  # [v0.4.0] 脱敏设备档案读写与旧配置迁移
│  ├─ templates.py                 # [v0.4.0] 多模板池管理与抗缩放/换皮匹配辅助
│  ├─ recovery.py                  # [v0.4.0] L0–L4 失败自愈状态机
│  ├─ updater.py                   # [v0.6.0] 4 层安全 HTTPS 自动更新检测
│  └─ engine.py                    # 自动化主循环、收获、播种、保活、好友巡游
├─ assets/templates/               # 固定 UI、多皮肤好友按钮与作物种子模板池
├─ assets/wechat_qrcode.jpg        # GUI 底部公众号悬停二维码图片
├─ bin/hdc.exe                     # 随包 OpenHarmony HDC 工具
├─ data/grid.json                  # 通用基准地块信息（已解锁地块数=20）
├─ scripts/build_release.py        # 构建 Windows 免安装 zip 并可选上传 Release
├─ .github/workflows/release.yml   # 推送 v* 标签时自动构建并发布 Windows Release
└─ docs/screenshot-gui.jpg         # GUI 实机预览图（已脱敏）
```

> 运行期自动生成且已被 `.gitignore` 忽略：`data/config.json`、`data/profiles/`、`logs/`、`shots/`、`experiments/`。

---

## ❓ 常见问题 (FAQ)

<details>
<summary><b>1. 挂机等待作物成熟时手机自动息屏 / 锁屏怎么办？</b></summary>

程序默认开启防休眠保活（`keep_awake_enabled: true`），并会自动只读探测 HarmonyOS 系统的 `ScreenOffTime` 计算安全间隔（也可点击 GUI 的 **「读取休眠并填充」** 或通过 `--keep-awake-interval` 自定义）。等待成熟期间，仅在确认画面为干净花园时轻点天空安全点 `(1000, 700)`。如系统锁屏密码策略特殊或读取失败，可适当调小保活间隔（下限 `3s`）。
</details>

<details>
<summary><b>2. 提示未检测到手机 / offline / unauthorized 怎么办？</b></summary>

- 检查 USB 数据线是否支持数据传输、手机是否已解锁并打开「USB 调试」；
- 首次连接请在手机上点 **「允许 / 始终允许」**；
- 在终端运行 `python cli.py --check-hdc` 或 `bin\hdc.exe list targets -v` 查看状态；
- 必要时拔插数据线或执行 `bin\hdc.exe reconnect <设备序列号>` 后重试。
</details>

<details>
<summary><b>3. 更换手机分辨率或游戏换皮肤后识别不到按钮怎么办？</b></summary>

`v0.4.0` 已支持相对坐标换算、多模板池与 `Color → Gray → Edge` 三级降级匹配。如仍提示识别不稳定，可在 GUI 中依次使用 **「一键校准向导」**（生成当前设备的相对坐标档案）与 **「采图补模板」**（将新皮肤按钮加入模板池）。注：鸿蒙星空元服务核心游戏区域为单 Canvas 渲染，`dumpLayout` 无语义节点，因此继续采用多模板视觉 + 相对坐标方案。
</details>

<details>
<summary><b>4. 隐私与本地脱敏说明：会泄露我的设备序列号或游戏信息吗？</b></summary>

- 日志输出中已对设备序列号做脱敏处理；
- 设备校准档案以设备标识 **SHA256 前 12 位** 命名存储于本地 `data/profiles/<hash>.json`；
- `.gitignore` 已默认忽略 `data/config.json`、`data/profiles/`、`logs/`、`shots/` 与 `experiments/`，避免个人截图、好友信息与本机配置被误提交。对外分享日志或截图前仍建议二次核查画面中的昵称等敏感区域。
</details>

---

## 📋 版本更新摘要

- **[v0.6.0](https://github.com/zjking/hongmeng-xingkong-auto/releases/tag/v0.6.0)**（2026-12-25）  
  新增 GUI 底部版本号展示与 `xingkong/updater.py` **4 层安全 HTTPS 自动更新检测**（启动静默检查，发现新版本可点击「有新版本」跳转下载页）；预设作物扩至 **18 种**（新增 #13–#18 草莓毛茸茸、芋泥毛绒绒、霞汐水晶莲、鎏金水晶莲、桃汐发条葵、绮幻发条葵共 6 种 240 分钟作物，支持 GUI 一键采集图标）。
- **[v0.5.1](https://github.com/zjking/hongmeng-xingkong-auto/releases/tag/v0.5.1)**（2026-12-25）  
  补齐 8 种新种子图标，**内置 12 种作物全部预置种子图标**（黄/彩向日葵、白/粉初心蕊、粉/蓝筑梦花、紫/蓝听海铃、珊瑚/彩色星云球、黄/红时光珀，成熟时间覆盖 1 分钟~180 分钟）；成熟时间上限放宽至 `86400` 秒（24 小时）；加固 `vision.py` 同系双色防混淆匹配与输入边界防御。
- **[v0.5.0](https://github.com/zjking/hongmeng-xingkong-auto/releases/tag/v0.5.0)**（2026-12-25）  
  新增手机实时画面 **「获取最新画面」** 一键异步刷新、**HDC 无线调试（TCP/IP）** 自动/USB/无线三模连接及 CLI `--connection-mode` / `--wireless` 参数、连接状态竞争保护与序列号/地址脱敏、GUI 底部公众号悬停二维码浮层。
- **[v0.4.0](https://github.com/zjking/hongmeng-xingkong-auto/releases/tag/v0.4.0)**（2026-12-24）  
  新增 `metrics.py`、`profiles.py`、`templates.py`、`recovery.py`：跨分辨率相对坐标与脱敏设备档案、多模板池与 `Color → Gray → Edge` 三级抗缩放/换皮降级、`L0–L4` 失败自愈状态机、GUI 一键校准向导与采图补模板、CLI `--doctor` / `--profile` 及日志序列号脱敏。
- **[v0.3.0](https://github.com/zjking/hongmeng-xingkong-auto/releases/tag/v0.3.0)**（2026-12-24）  
  新增防休眠保活（自动只读探测 HarmonyOS 休眠时间并换算安全间隔）、HDC 连接状态 4 态实时检测（GUI 状态卡后台异步轮询，空闲 `5s` / 运行 `20s` 降频）、CLI `--check-hdc` / `--keep-awake` / `--no-keep-awake` / `--keep-awake-interval`。
- **[v0.2.0](https://github.com/zjking/hongmeng-xingkong-auto/releases/tag/v0.2.0)**（2026-12-20）  
  支持 PyInstaller Windows 免安装打包，新增 Release 构建脚本与 GitHub Actions 自动发布；兼容多环境皮肤与天空安全点 `(1000, 700)`；支持自定义循环作物与种子图标采集。

---

## 🛠️ 本地构建与发布

```bat
python -m pip install -r requirements.txt pyinstaller

:: 仅本地构建 Windows 免安装 zip（输出至 dist/releases/）
python scripts/build_release.py

:: 构建并上传至 GitHub Releases
python scripts/build_release.py --upload
```

版本号位于 `xingkong/__init__.py`。推送 `v*` 标签（如 `v0.6.0`）时，GitHub Actions 会自动在 Windows 环境构建免安装 zip 并创建/更新对应 Release。

---

## ⚠️ 免责声明

- 本项目仅供学习、研究与个人自动化效率探索使用，使用前请确认符合相关应用的服务条款与规则。
- 程序通过 HDC 模拟触控，运行期间请保持手机解锁亮屏并勿手动抢占操作。
- 开发者不对因使用本工具导致的账号风险、数据异常或其他损失承担责任。
