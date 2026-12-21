"""スキャン結果から Bluetooth の不調を検知し、段階的に復旧する。

以前は POST のたびに無条件で `hciconfig hci0 down/up` していたが、スキャン中の
down で UART 通信が壊れ、最長70分チップが応答しなくなる原因になっていた。
そのため定期リセットは廃止し、不調を検知したときだけ復旧する。

段階（不調が続く限り、復旧のたびに1段ずつ上げる。正常なスキャンで0に戻る）:
  1. hci が DOWN なら up（DOWN でなければ 2 へ）
  2. ドライバの unbind/bind でチップを再初期化
  3. Pi の再起動（WATCHDOG_ALLOW_REBOOT=true のときのみ。間隔制限あり）
     無効なら 2 を繰り返す。
復旧はスキャンと同じプロセスでスキャンの後に行うので、スキャン中に hci を触らない。
"""
from __future__ import annotations

import sys
import time
from dataclasses import dataclass

from stay_watch import bluetooth, config, db

LEVEL_UP = 1
LEVEL_HARD_RESET = 2
LEVEL_REBOOT = 3


@dataclass
class State:
    consecutive_failures: int
    recovery_attempts: int
    last_reboot_at: float


def _load(conn) -> State:
    row = conn.execute(
        "SELECT consecutive_failures, recovery_attempts, last_reboot_at "
        "FROM watchdog WHERE id = 1"
    ).fetchone()
    return State(*row)


def _save(conn, s: State) -> None:
    conn.execute(
        "UPDATE watchdog SET consecutive_failures = ?, recovery_attempts = ?, "
        "last_reboot_at = ? WHERE id = 1",
        (s.consecutive_failures, s.recovery_attempts, s.last_reboot_at),
    )


def _log(msg: str) -> None:
    print(f"[watchdog] {msg}", file=sys.stderr, flush=True)


def required_failures(recovery_attempts: int) -> int:
    """次の復旧までに必要な連続不調スキャン数。復旧しても戻らない間は倍々に広げる。

    BLE 機器が少ない部屋で受信0件が続く場合や、ハードリセットでも戻らない場合に、
    短い間隔で unbind/bind を繰り返さないため（2, 4, 8, 16, 16, ... スキャン）。
    """
    n = config.WATCHDOG_FAILURE_THRESHOLD * (2 ** recovery_attempts)
    return min(n, max(config.WATCHDOG_MAX_BACKOFF_SCANS, config.WATCHDOG_FAILURE_THRESHOLD))


def plan(s: State, healthy: bool, now: float) -> int | None:
    """状態を更新し、実行すべき復旧段階を返す（不要なら None）。"""
    if healthy:
        s.consecutive_failures = 0
        s.recovery_attempts = 0
        return None

    s.consecutive_failures += 1
    if s.consecutive_failures < required_failures(s.recovery_attempts):
        return None

    # 復旧を試みたら、次の判定まで再び THRESHOLD 回のスキャンを待つ
    s.consecutive_failures = 0
    s.recovery_attempts += 1
    level = min(s.recovery_attempts, LEVEL_REBOOT)
    if level == LEVEL_REBOOT:
        can_reboot = (
            config.WATCHDOG_ALLOW_REBOOT
            and now - s.last_reboot_at >= config.WATCHDOG_REBOOT_MIN_INTERVAL
        )
        if not can_reboot:
            level = LEVEL_HARD_RESET
    return level


def recover(level: int, hci: int) -> bool:
    deadline = time.monotonic() + config.WATCHDOG_RECOVERY_BUDGET

    def hard() -> bool:
        return bluetooth.hard_reset(
            hci, config.BT_SERDEV_DRIVER_DIR, config.BT_SERDEV_DEVICES_DIR, deadline
        )

    if level == LEVEL_UP:
        if bluetooth.is_up(hci, deadline):
            _log(f"hci{hci} is UP but not receiving; escalating to hard reset")
            return hard()
        _log(f"hci{hci} is DOWN; bringing it up")
        return bluetooth.bring_up(hci, deadline) or hard()
    if level == LEVEL_HARD_RESET:
        return hard()
    if level == LEVEL_REBOOT:
        bluetooth.reboot()
        return True
    return False


def after_scan(healthy: bool, hci: int, now: float | None = None) -> int | None:
    """スキャンの後に呼ぶ。復旧を行った場合はその段階を返す。"""
    now = time.time() if now is None else now
    with db.connect() as conn:
        s = _load(conn)
        level = plan(s, healthy, now)
        if level == LEVEL_REBOOT:
            s.last_reboot_at = now  # 再起動前に記録しておく
        _save(conn, s)
    if level is None:
        return None
    _log(f"bluetooth unhealthy; recovery level {level} (attempt {s.recovery_attempts})")
    ok = recover(level, hci)
    _log(f"recovery level {level} {'succeeded' if ok else 'failed'}")
    return level
