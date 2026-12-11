from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

PROJECT_ROOT = Path(os.getenv("STAY_WATCH_ROOT", "/home/pi/stay-watch-reciever"))
DB_PATH = Path(os.getenv("STAY_WATCH_DB_PATH", str(PROJECT_ROOT / "tmpLog.db")))

ROOM_ID = int(os.getenv("ROOM_ID", "0"))
STAYWATCH_API_KEY = os.getenv("STAYWATCH_API_KEY", "")
SERVER_URL = os.getenv(
    "STAYWATCH_SERVER_URL",
    "https://staywatch-backend.kajilab.net/api/v1/stayers",
)

DEFAULT_SCAN_TIMEOUT = 60
DEFAULT_RSSI_THRESHOLD = -128
DEFAULT_HCI_INDEX = 0

# --- Bluetooth ウォッチドッグ ---------------------------------------------
# 連続してこの回数スキャンが不調（受信アドバタイズ0件）なら復旧を試みる
WATCHDOG_FAILURE_THRESHOLD = int(os.getenv("WATCHDOG_FAILURE_THRESHOLD", "2"))
# 最終段の Pi 再起動を許可するか（既定は無効。ハードリセットで戻らない場合のみ）
WATCHDOG_ALLOW_REBOOT = os.getenv("WATCHDOG_ALLOW_REBOOT", "false").lower() == "true"
# 再起動の最小間隔（秒）。再起動を繰り返さないための上限
WATCHDOG_REBOOT_MIN_INTERVAL = int(os.getenv("WATCHDOG_REBOOT_MIN_INTERVAL", str(6 * 3600)))
# 内蔵 Bluetooth（UART 接続）のドライバ。unbind/bind でチップを電源から再初期化する
BT_SERDEV_DRIVER_DIR = Path(
    os.getenv("BT_SERDEV_DRIVER_DIR", "/sys/bus/serial/drivers/hci_uart_bcm")
)
