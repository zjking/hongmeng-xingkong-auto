# 鸿蒙星空自动化助手（自研版）

针对 **HUAWEI Mate 80 Pro Max（SGT-AL10，HarmonyOS 7.0.0.130，1320×2848）** 实测开发的 Windows 端自动化工具。  
通过 **HDC 直连手机**，不依赖特定固定坐标：用多尺度模板匹配识别成熟向日葵，用模板识别收获篮 / 种子栏 / 大剪刀面板，自动完成：

- **自家花园**：自动收获成熟向日葵 → 自动播种 20 块地 → 等待成熟 → 循环往复
- **好友花园**：采集当前好友全部可采花；或自动巡游好友列表依次采集
- 自动拉起鸿蒙星空、自动关闭弹层、运行日志与实时截图预览

> 不需要安装 StarFriendAssistant，也不需要配置 Tesseract OCR / 本地大模型。

## 仓库内容说明

- 已提交：程序源码、识别模板、`data/grid.json`（仅保留已解锁地块数等通用信息）、`bin/` 下的 HDC 工具（OpenHarmony 开源组件）、启动脚本与说明。
- 已忽略（`.gitignore`）：`logs/`、`shots/`、`experiments/`、`data/config.json`（包含本机路径/设备序列号等个人信息）。
- 首次运行会在本地自动生成 `data/config.json`；如需手动配置，复制 `xingkong/config.py` 的默认值即可。

## 目录结构

```text
Y:\ZCode_Project\server_ops\starfriend_auto\
├─ app.py                 # PySide6 图形界面（推荐）
├─ cli.py                 # 命令行入口
├─ start_gui.bat          # 双击启动图形界面
├─ run_loop.bat           # 双击后台命令行循环（带控制台）
├─ bin\hdc.exe            # 随包 HDC 工具
├─ assets\templates\      # 画面识别模板（向日葵、收获篮、种子栏、小剪刀、大剪刀）
├─ data\grid.json         # 设备校准信息（已解锁地块数=20）
├─ data\config.json       # 参数配置（GUI 会自动保存）
├─ logs\assistant.log     # 运行日志
└─ shots\                 # 最近截图（自动保留最近 120 张）
```

Python 虚拟环境：`Y:\AI_Project\Dev_Env\venv-xingkong\`（Python 3.12 + PySide6 + OpenCV + NumPy + Pillow）。

## 使用方法

### 图形界面（推荐）

双击 `start_gui.bat`，打开「鸿蒙星空自动化助手」：

1. 手机解锁，用 USB 连接电脑；**首次请确认手机上的 USB 调试授权弹窗**（允许 / 始终允许）。
2. 点击 **「▶ 开始自动循环」**：
   - 自动检测并收获当前成熟作物
   - 自动打开种子栏并播种 20 块地
   - 按「作物成熟时间」等待后再次收获，循环往复
3. 其他按钮：
   - **执行一轮**：只做一次「收获 + 播种」
   - **采集当前好友**：手机当前停在好友花园时，自动采集该好友全部可采花
   - **好友巡游采集**：自动进入好友列表 → 第一位好友 → 依次切换底部好友卡片采集 → 完成后点「回家」返回自己的花园（可设置巡游人数上限，默认 23 位，对应当前账号好友数）
   - **■ 停止**：随时停止

右侧显示手机当前画面预览，下方显示实时日志。

### 命令行

```bat
cd /d Y:\ZCode_Project\server_ops\starfriend_auto

:: 持续自动循环（收获→播种→等待成熟）
Y:\AI_Project\Dev_Env\venv-xingkong\Scripts\python.exe cli.py --loop

:: 只执行一轮
Y:\AI_Project\Dev_Env\venv-xingkong\Scripts\python.exe cli.py --once

:: 采集当前所在好友花园
Y:\AI_Project\Dev_Env\venv-xingkong\Scripts\python.exe cli.py --collect-friend

:: 巡游最多 23 位好友采集
Y:\AI_Project\Dev_Env\venv-xingkong\Scripts\python.exe cli.py --tour-friends 23
```

可选参数：`--maturity 60`（成熟秒数）、`--interval 10`（轮询秒数）、`--click-ms 850`（点击间隔毫秒）、`--unlocked 20`（已解锁地块数）、`--device <HDC序列号>`。

## 实测记录（2026-12-20）

- 自家花园：连续多轮 **20 块成熟向日葵收获 → 20 块播种 → 约 60 秒成熟** 自动循环成功。
- 视图自适应：游戏内镜头轻微平移（约 20–30 px）不影响识别，模板匹配自动定位花盘/收获篮/种子图标。
- 好友花园：单个好友 20 朵全部采集；巡游 2 位好友分别采集 20 朵 / 16 朵后自动返回本家花园。
- 好友采集的「修剪次数」按游戏实际次数递增（如 0→20→36→…→70/200）。

## 注意事项

- 手机需保持**解锁亮屏**并停留在鸿蒙星空；锁屏会导致停止（日志会提示）。
- 模拟点击期间请勿手动操作手机，避免打断自动流程。
- 自家循环按当前账号布局配置 `已解锁地块数 = 20`；如果以后解锁了新地块，请在界面里修改该数值。
- 作物种类目前针对**黄色向日葵**（1 分钟成熟）优化；换其它作物时需更换 `assets/templates/flower_head.png` 模板并调整成熟时间。
- 好友花园的按钮坐标（好友、拜访、回家、底部卡片）基于 1320×2848 分辨率实测，其它分辨率需调整 `xingkong/config.py` 中的坐标。

## 故障排查

| 现象 | 处理 |
| --- | --- |
| 提示未检测到手机 | 检查 USB 线/接口，`bin\hdc.exe list targets -v` 应显示 `Connected`；手机解锁并确认调试授权弹窗 |
| 提示未授权 | 手机上点「允许」；必要时执行 `bin\hdc.exe reconnect 5XM0226106005938` |
| 提示不在花园页面 | 解锁手机并手动点回自己的花园；程序也会自动尝试拉起鸿蒙星空 |
| 好友巡游切换失败 | 确认在好友花园界面且底部好友卡片条可见；点击日志中的截图路径查看当前画面 |
| 需要重新连接 | 停止后重新点击「开始自动循环」即可 |
