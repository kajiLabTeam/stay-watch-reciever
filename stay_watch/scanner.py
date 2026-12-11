from __future__ import annotations

import sys
from dataclasses import dataclass

from bluepy import btle

from stay_watch import beacon, db, watchdog
from stay_watch.config import DEFAULT_HCI_INDEX, DEFAULT_RSSI_THRESHOLD


@dataclass
class ScanResult:
    beacons: list[beacon.Beacon]
    adv_count: int  # 受信したアドバタイズの総数（ビーコン以外・閾値未満も含む）
    error: str | None = None

    @property
    def healthy(self) -> bool:
        # 周囲には常に何らかの BLE 機器があるため、1件も受信できないのは受信機の不調とみなす。
        # スキャン終了時の "Device disconnected" のように、受信できていればエラーがあっても正常。
        return self.adv_count > 0


class _ScanCollector(btle.DefaultDelegate):
    def __init__(self, sensitivity: int) -> None:
        super().__init__()
        self._sensitivity = sensitivity
        self.beacons: list[beacon.Beacon] = []
        self.adv_count = 0
        self._seen_uuids: set[str] = set()

    def handleDiscovery(self, dev, isNewDev, isNewData) -> None:  # noqa: N802 (bluepy API)
        self.adv_count += 1
        if dev.rssi < self._sensitivity:
            return
        rssi = int(dev.rssi)
        for (_sdid, _desc, val) in dev.getScanData():
            self.beacons.extend(
                beacon.parse_ad_value(val, rssi, self._seen_uuids)
            )


def scan(
    timeout: int,
    hci: int = DEFAULT_HCI_INDEX,
    sensitivity: int = DEFAULT_RSSI_THRESHOLD,
) -> ScanResult:
    collector = _ScanCollector(sensitivity)
    error = None
    try:
        scanner_obj = btle.Scanner(hci).withDelegate(collector)
        scanner_obj.scan(timeout)
    except btle.BTLEException as e:
        error = str(e)
        print(f"BTLE scan error: {e}", file=sys.stderr)
    return ScanResult(collector.beacons, collector.adv_count, error)


def scan_to_db(
    timeout: int,
    hci: int = DEFAULT_HCI_INDEX,
    sensitivity: int = DEFAULT_RSSI_THRESHOLD,
) -> int:
    db.init_db()
    result = scan(timeout, hci, sensitivity)
    print(
        f"scan healthy={result.healthy} adv={result.adv_count} "
        f"beacons={len(result.beacons)}"
    )
    with db.connect() as conn:
        # ビーコンが0件でもスキャン結果は記録する（受信機の健全性としてサーバに送る）
        db.record_scan(conn, result.healthy, result.adv_count)
        for b in result.beacons:
            db.upsert_beacon(conn, b.uuid, b.msd, b.rssi)
    # 不調が続いていれば復旧する（スキャンが終わってから行うので、スキャン中に hci を触らない）
    watchdog.after_scan(result.healthy, hci)
    return len(result.beacons)
