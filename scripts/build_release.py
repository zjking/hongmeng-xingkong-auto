"""构建 Windows 免安装发布包（PyInstaller 目录版），并可选上传到 GitHub Releases。

用法：
    python scripts/build_release.py            # 构建 zip
    python scripts/build_release.py --upload   # 构建并上传到 GitHub Releases
"""
from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from xingkong import __version__  # noqa: E402

APP_NAME = "XingkongAuto"
RELEASE_EXE_NAME = "鸿蒙星空自动化助手.exe"
BUILD_DIR = ROOT / "build"
DIST_DIR = BUILD_DIR / "pyinstaller_dist"
WORK_DIR = BUILD_DIR / "pyinstaller_work"
RELEASE_ROOT = BUILD_DIR / "release"
ZIP_DIR = ROOT / "dist" / "releases"
FOLDER_NAME = f"XingkongAuto-v{__version__}-Windows-x64"
ZIP_PATH = ZIP_DIR / f"{FOLDER_NAME}.zip"

USAGE_TXT = """鸿蒙星空自动化助手 v{version}（Windows 64 位免安装版）

使用步骤：
1. 将压缩包完整解压到一个有写入权限的文件夹（不要只复制 exe，不要直接在压缩包里运行）。
2. 手机解锁亮屏，用 USB 数据线连接电脑；首次连接请在手机上点“允许 USB 调试”。
3. 双击“{exe}”打开界面。
4. 选择循环作物与成熟时间，点击“▶ 开始自动循环”。
5. 首次运行会在当前目录生成 data/config.json、logs/、shots/ 等本机数据。

说明：
- 程序已内置 Python 运行环境、PySide6、OpenCV、NumPy、Pillow 与 HDC 工具，无需安装任何依赖。
- 默认针对 1320×2848 分辨率（HUAWEI Mate 80 Pro Max / HarmonyOS 7）实测；
  其它分辨率或环境皮肤如识别不稳定，可参考 README.md 调整/补充模板。
- 使用期间请保持手机解锁并停留在鸿蒙星空，不要手动操作手机。
"""


def run(cmd: list[str], **kwargs) -> None:
    print("+", " ".join(str(c) for c in cmd))
    subprocess.run(cmd, check=True, **kwargs)


def build() -> Path:
    for folder in (DIST_DIR, WORK_DIR):
        if folder.exists():
            shutil.rmtree(folder)
    spec_file = BUILD_DIR / f"{APP_NAME}.spec"
    if spec_file.exists():
        spec_file.unlink()
    BUILD_DIR.mkdir(parents=True, exist_ok=True)

    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--windowed",
        "--name",
        APP_NAME,
        "--distpath",
        str(DIST_DIR),
        "--workpath",
        str(WORK_DIR),
        "--specpath",
        str(BUILD_DIR),
        "--paths",
        str(ROOT),
        "--hidden-import",
        "PIL._tkinter_finder",
        str(ROOT / "app.py"),
    ]
    run(cmd, cwd=str(ROOT))

    py_dist = DIST_DIR / APP_NAME
    if not (py_dist / f"{APP_NAME}.exe").exists():
        raise SystemExit(f"PyInstaller 构建失败：未找到 {py_dist / (APP_NAME + '.exe')}")

    if RELEASE_ROOT.exists():
        shutil.rmtree(RELEASE_ROOT)
    target = RELEASE_ROOT / FOLDER_NAME
    target.mkdir(parents=True, exist_ok=True)
    # exe 与 _internal
    shutil.copy2(py_dist / f"{APP_NAME}.exe", target / RELEASE_EXE_NAME)
    shutil.copytree(py_dist / "_internal", target / "_internal")
    # 外部资源：与 exe 同级，便于查看/替换模板与公众号二维码
    shutil.copytree(ROOT / "assets", target / "assets")
    if not (target / "assets" / "wechat_qrcode.jpg").is_file():
        raise SystemExit(f"发布包缺少公众号二维码资源：{target / 'assets' / 'wechat_qrcode.jpg'}")
    shutil.copytree(ROOT / "bin", target / "bin")
    (target / "data").mkdir(exist_ok=True)
    shutil.copy2(ROOT / "data" / "grid.json", target / "data" / "grid.json")
    shutil.copy2(ROOT / "README.md", target / "README.md")
    (target / "使用说明.txt").write_text(
        USAGE_TXT.format(version=__version__, exe=RELEASE_EXE_NAME), encoding="utf-8"
    )

    ZIP_DIR.mkdir(parents=True, exist_ok=True)
    if ZIP_PATH.exists():
        ZIP_PATH.unlink()
    with zipfile.ZipFile(ZIP_PATH, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for path in sorted(target.rglob("*")):
            arcname = Path(FOLDER_NAME) / path.relative_to(target)
            if path.is_dir():
                continue
            zf.write(path, arcname.as_posix())
    print(f"ZIP: {ZIP_PATH}  ({ZIP_PATH.stat().st_size / 1024 / 1024:.1f} MB)")
    return ZIP_PATH


def upload(zip_path: Path) -> None:
    tag = f"v{__version__}"
    notes = (
        f"## 鸿蒙星空自动化助手 v{__version__}\n\n"
        "- 解压即用：内置 Python/PySide6/OpenCV/HDC，无需安装任何环境或依赖\n"
        "- 支持自定义循环作物（内置黄色/彩色向日葵、白色/粉色初心蕊种子图标，其它作物可在界面采集种子图标）\n"
        "- 支持自家花园自动收获→播种→等待成熟循环、好友花园采集与好友巡游\n"
        "- 兼容游戏相机缩放与多套环境皮肤\n\n"
        "下载：`XingkongAuto-v" + __version__ + "-Windows-x64.zip`，解压后双击 `鸿蒙星空自动化助手.exe` 即可使用。"
    )
    gh = shutil.which("gh") or "gh"
    view = subprocess.run([gh, "release", "view", tag, "--repo", "zjking/hongmeng-xingkong-auto"],
                          capture_output=True, text=True)
    if view.returncode == 0:
        run([gh, "release", "upload", tag, str(zip_path), "--clobber",
             "--repo", "zjking/hongmeng-xingkong-auto"])
    else:
        run([gh, "release", "create", tag, str(zip_path),
             "--title", f"v{__version__} 鸿蒙星空自动化助手（Windows 免安装版）",
             "--notes", notes,
             "--repo", "zjking/hongmeng-xingkong-auto"])


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--upload", action="store_true", help="构建后上传到 GitHub Releases")
    args = ap.parse_args()
    zip_path = build()
    if args.upload:
        upload(zip_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
