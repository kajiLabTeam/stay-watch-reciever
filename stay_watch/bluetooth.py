"""Bluetooth アダプタの状態確認と復旧操作。

Raspberry Pi 3 の内蔵 Bluetooth は UART で接続されている。UART 上の HCI 通信が
壊れる（カーネルログに `Frame reassembly failed`）と、チップがコマンドに応答しなくなり、
`hciconfig hci0 down/up` では戻らない（HCI_Reset がタイムアウトし続ける）ことがある。
その場合はドライバを unbind/bind して、チップを電源から再初期化する。
"""
from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

HCICONFIG = "/usr/bin/hciconfig"

# ドライバディレクトリ内のデバイス以外のエントリ
_DRIVER_CONTROL_FILES = {"bind", "unbind", "uevent", "module", "new_id", "remove_id"}


def _log(msg: str) -> None:
    print(f"[bluetooth] {msg}", file=sys.stderr, flush=True)


def _hciconfig(args: list[str], timeout: float = 15) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(
            [HCICONFIG, *args], capture_output=True, text=True, timeout=timeout
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        _log(f"hciconfig {' '.join(args)} failed: {e}")
        return None


def is_up(hci: int) -> bool:
    r = _hciconfig([f"hci{hci}"])
    return r is not None and r.returncode == 0 and "UP RUNNING" in r.stdout


def bring_up(hci: int) -> bool:
    r = _hciconfig([f"hci{hci}", "up"])
    if r is None or r.returncode != 0:
        msg = (r.stderr or r.stdout).strip() if r is not None else "no result"
        _log(f"hci{hci} up failed: {msg}")
        return False
    return is_up(hci)


def find_serdev(driver_dir: Path) -> str | None:
    """ドライバにぶら下がっているシリアルデバイス名（例: serial0-0）を返す。"""
    try:
        for entry in sorted(driver_dir.iterdir()):
            if entry.name not in _DRIVER_CONTROL_FILES and entry.is_symlink():
                return entry.name
    except OSError as e:
        _log(f"cannot list {driver_dir}: {e}")
    return None


def hard_reset(hci: int, driver_dir: Path, settle: float = 2.0, wait_up: float = 20.0) -> bool:
    """ドライバの unbind/bind でチップを再初期化し、hci を up にする。"""
    dev = find_serdev(driver_dir)
    if dev is None:
        _log(f"no device bound to {driver_dir}; cannot hard reset")
        return False
    _log(f"hard reset: unbind/bind {dev} on {driver_dir.name}")
    try:
        (driver_dir / "unbind").write_text(dev)
        time.sleep(settle)
        (driver_dir / "bind").write_text(dev)
    except OSError as e:
        _log(f"unbind/bind failed: {e}")
        return False

    # ファームウェアの読み込みに数秒かかる。bluetoothd が自動で up にすることもある。
    deadline = time.monotonic() + wait_up
    while time.monotonic() < deadline:
        if is_up(hci) or bring_up(hci):
            _log(f"hci{hci} is up after hard reset")
            return True
        time.sleep(2.0)
    _log(f"hci{hci} did not come up within {wait_up}s after hard reset")
    return False


def reboot() -> None:
    _log("rebooting the system (last-resort recovery)")
    subprocess.run(["/usr/bin/systemctl", "reboot"], check=False)
