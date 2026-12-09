"""Đóng gói dashboard thành một file .exe chạy độc lập.

Chạy: python packaging/build_exe.py [--onedir]
      python packaging/build_exe.py --worker   # MuseWorker.exe cho máy Xeon

nicegui-pack chỉ gom thư mục nicegui rồi gọi PyInstaller. Nó bỏ sót ba thứ mà
app này chết nếu thiếu, nên ở đây gọi thẳng PyInstaller với đủ cờ.
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENTRY = ROOT / "packaging" / "muse_app.py"
APP_NAME = "MuseMediaGenerator"
WORKER_ENTRY = ROOT / "packaging" / "muse_worker.py"
WORKER_NAME = "MuseWorker"

# Gói phải gom trọn vẹn, không thể để PyInstaller tự dò:
#   playwright   — driver chứa node.exe + gói JS; thiếu thì CloakBrowser không mở nổi
#   cloakbrowser — nạp submodule động (human, geoip) nên import analysis không thấy
#   tzdata       — dữ liệu múi giờ thuần; thiếu thì config.toml không validate nổi
#                  "Asia/Ho_Chi_Minh" và app chết ngay lúc khởi động
COLLECT_ALL = ("playwright", "cloakbrowser", "tzdata")
# Máy worker không có giao diện, API hay SQL Server: bỏ ra cho exe nhẹ.
WORKER_EXCLUDES = ("nicegui", "fastapi", "uvicorn", "pyodbc")


def package_dir(name: str) -> Path:
    module = __import__(name)
    path = getattr(module, "__file__", None)
    if path is None:
        raise SystemExit(f"không tìm thấy gói {name}")
    return Path(path).resolve().parent


def build(onefile: bool, *, worker: bool = False) -> Path:
    entry, name = (WORKER_ENTRY, WORKER_NAME) if worker else (ENTRY, APP_NAME)
    if not entry.is_file():
        raise SystemExit(f"không tìm thấy entry {entry}")

    command = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--name",
        name,
        "--onefile" if onefile else "--onedir",
        "--noconfirm",
        "--clean",
        "--distpath",
        str(ROOT / "dist"),
        "--workpath",
        str(ROOT / "build"),
        "--specpath",
        str(ROOT / "build"),
        # Bản cài editable không phải lúc nào cũng lộ ra cho PyInstaller.
        "--paths",
        str(ROOT / "src"),
    ]
    if worker:
        # Chạy nền không cửa sổ đen: watchdog gọi lại 5 phút/lần mà không nhấp nháy.
        command.append("--noconsole")
        for module in WORKER_EXCLUDES:
            command += ["--exclude-module", module]
    else:
        command += [
            # Tài nguyên tĩnh của NiceGUI — đúng phần nicegui-pack lo.
            "--add-data",
            f"{package_dir('nicegui')}{';'}nicegui",
            # load_app_config() cần file này khi chưa có config.toml.
            "--add-data",
            f"{ROOT / 'config.example.toml'}{';'}.",
        ]
    if not worker:
        # Giao diện React đã build (cd web && npm run build) → _MEIPASS/web.
        web_dist = ROOT / "web" / "dist"
        if (web_dist / "index.html").is_file():
            command += ["--add-data", f"{web_dist}{';'}web"]
        else:
            print("CẢNH BÁO: chưa có web/dist — chạy 'npm run build' trong web/ trước khi đóng gói.")

    # Tài khoản đọc license Pro trên SyncServer. Không có thì exe vẫn dựng
    # được, chỉ là chạy CloakBrowser bản Free.
    account = ROOT / "sync_account.json"
    if account.is_file():
        command += ["--add-data", f"{account}{';'}."]
        print(f"Nhúng {account.name} — exe sẽ tự lấy license Pro.")
    else:
        print(
            f"CẢNH BÁO: không thấy {account.name} ở gốc repo; "
            "exe sẽ chạy CloakBrowser bản Free. Xem packaging/README.md."
        )
    for module in COLLECT_ALL:
        command += ["--collect-all", module]
    if not worker:
        # Chỉ import khi [database] backend = "sqlserver"; khai báo rõ để exe luôn có.
        command += ["--hidden-import", "pyodbc"]
    command.append(str(entry))

    print("PyInstaller:", " ".join(command), "\n", flush=True)
    subprocess.run(command, check=True, cwd=ROOT)

    exe = ROOT / "dist" / (f"{name}.exe" if onefile else Path(name) / f"{name}.exe")
    if not exe.is_file():
        raise SystemExit(f"build xong nhưng không thấy {exe}")
    return exe


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--onedir",
        action="store_true",
        help="Xuất ra thư mục thay vì một file; khởi động nhanh hơn nhiều.",
    )
    parser.add_argument(
        "--worker",
        action="store_true",
        help="Dựng MuseWorker.exe (cài lên máy Xeon) thay vì app chính.",
    )
    args = parser.parse_args()

    if shutil.which("pyinstaller") is None:
        try:
            __import__("PyInstaller")
        except ImportError:
            raise SystemExit(
                "chưa có PyInstaller — chạy: python -m pip install pyinstaller"
            ) from None

    exe = build(onefile=not args.onedir, worker=args.worker)
    size_mb = exe.stat().st_size / 1024 / 1024
    print(f"\nXong: {exe}  ({size_mb:.0f} MB)")


if __name__ == "__main__":
    main()
