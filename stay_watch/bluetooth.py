"""Bluetooth アダプタの状態確認と復旧操作。

Raspberry Pi 3 の内蔵 Bluetooth は UART で接続されている。UART 上の HCI 通信が
壊れる（カーネルログに `Frame reassembly failed`）と、チップがコマンドに応答しなくなり、
`hciconfig hci0 down/up` では戻らない（HCI_Reset がタイムアウトし続ける）ことがある。
その場合はドライバを unbind/bind して、チップを電源から再初期化する。

どの操作も締め切り（deadline, time.monotonic() 基準）を受け取り、それを超えて待たない。
チップが固まっていると hciconfig 自体が数秒〜十数秒戻らないことがあるため。
"""
from __future__ import annotations

import re
import subprocess
import sys
import time
from pathlib import Path

HCICONFIG = "/usr/bin/hciconfig"
HCICONFIG_TIMEOUT = 5.0

# ドライバディレクトリ内のデバイス以外のエントリ
_DRIVER_CONTROL_FILES = {"bind", "unbind", "uevent", "module", "new_id", "remove_id"}


def _log(msg: str) -> None:
    print(f"[bluetooth] {msg}", file=sys.stderr, flush=True)


def _remaining(deadline: float | None) -> float:
    return float("inf") if deadline is None else deadline - time.monotonic()


def _hciconfig(args: list[str], timeout: float = HCICONFIG_TIMEOUT) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(
            [HCICONFIG, *args], capture_output=True, text=True, timeout=timeout
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        _log(f"hciconfig {' '.join(args)} failed: {e}")
        return None


def _call(args: list[str], deadline: float | None) -> subprocess.CompletedProcess | None:
    timeout = min(HCICONFIG_TIMEOUT, _remaining(deadline))
    if timeout <= 0:
        return None
    return _hciconfig(args, timeout=timeout)


def is_up(hci: int, deadline: float | None = None) -> bool:
    r = _call([f"hci{hci}"], deadline)
    return r is not None and r.returncode == 0 and "UP RUNNING" in r.stdout


def bring_up(hci: int, deadline: float | None = None) -> bool:
    r = _call([f"hci{hci}", "up"], deadline)
    if r is None or r.returncode != 0:
        msg = (r.stderr or r.stdout).strip() if r is not None else "no result"
        _log(f"hci{hci} up failed: {msg}")
        return False
    return is_up(hci, deadline)


def bound_device(driver_dir: Path) -> str | None:
    """ドライバにぶら下がっているシリアルデバイス名（例: serial0-0）を返す。"""
    try:
        for entry in sorted(driver_dir.iterdir()):
            if entry.name not in _DRIVER_CONTROL_FILES and entry.is_symlink():
                return entry.name
    except OSError as e:
        _log(f"cannot list {driver_dir}: {e}")
    return None


def find_device(driver_dir: Path, devices_dir: Path) -> tuple[str | None, bool]:
    """(デバイス名, ドライバに bind されているか) を返す。

    unbind したまま bind できなかった（途中で kill された等）場合でも、
    バス上のデバイス一覧から見つけて bind し直せるようにする。
    """
    dev = bound_device(driver_dir)
    if dev is not None:
        return dev, True
    try:
        for entry in sorted(devices_dir.iterdir()):
            # serialN はコントローラ、serialN-M がその上のデバイス（Bluetooth チップ）
            if re.fullmatch(r"serial\d+-\d+", entry.name) and not (entry / "driver").exists():
                return entry.name, False
    except OSError as e:
        _log(f"cannot list {devices_dir}: {e}")
    return None, False


def _bind(driver_dir: Path, dev: str) -> bool:
    try:
        (driver_dir / "bind").write_text(dev)
        return True
    except OSError as e:
        _log(f"bind failed: {e}")
        return False


def hard_reset(
    hci: int,
    driver_dir: Path,
    devices_dir: Path,
    deadline: float | None = None,
    settle: float = 2.0,
) -> bool:
    """ドライバの unbind/bind でチップを再初期化し、hci を up にする。"""
    dev, bound = find_device(driver_dir, devices_dir)
    if dev is None:
        _log(f"no serial device for {driver_dir.name}; cannot hard reset")
        return False
    _log(f"hard reset: {'unbind/bind' if bound else 'bind (was unbound)'} {dev} on {driver_dir.name}")
    if bound:
        try:
            (driver_dir / "unbind").write_text(dev)
        except OSError as e:
            _log(f"unbind failed: {e}")
            return False
        try:
            time.sleep(settle)
        finally:
            # unbind の後は（SIGTERM で中断されても）必ず bind し直す。
            # finally 内で return すると SystemExit を握りつぶすので、結果だけ受け取る
            rebound = _bind(driver_dir, dev)
        if not rebound:
            return False
    elif not _bind(driver_dir, dev):
        return False

    # ファームウェアの読み込みに数秒かかる。bluetoothd が自動で up にすることもある。
    while _remaining(deadline) > 0:
        if is_up(hci, deadline) or bring_up(hci, deadline):
            _log(f"hci{hci} is up after hard reset")
            return True
        time.sleep(min(2.0, max(0.0, _remaining(deadline))))
    _log(f"hci{hci} did not come up before the recovery deadline")
    return False


def reboot() -> None:
    _log("rebooting the system (last-resort recovery)")
    subprocess.run(["/usr/bin/systemctl", "reboot"], check=False)
