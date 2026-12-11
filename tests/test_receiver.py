"""受信機の単体テスト。bluepy・hciconfig・sysfs をすべて偽物に差し替えて実機なしで動く。

    pip install pytest python-dotenv requests
    python -m pytest tests/ -q
"""
from __future__ import annotations

import importlib
import subprocess
import sys
import types

import pytest

ANDROID = "8ebc2114-4abd-0000-0000-ff0100000001"  # 36文字


@pytest.fixture()
def sw(tmp_path, monkeypatch):
    monkeypatch.setenv("STAY_WATCH_DB_PATH", str(tmp_path / "t.db"))
    monkeypatch.setenv("ROOM_ID", "1")
    drv = tmp_path / "hci_uart_bcm"
    drv.mkdir()
    for f in ("bind", "unbind", "uevent"):
        (drv / f).write_text("")
    (drv / "serial0-0").symlink_to(tmp_path)
    monkeypatch.setenv("BT_SERDEV_DRIVER_DIR", str(drv))

    btle = types.ModuleType("bluepy.btle")

    class BTLEException(Exception):
        pass

    class DefaultDelegate:
        def __init__(self):
            pass

    btle.BTLEException = BTLEException
    btle.DefaultDelegate = DefaultDelegate
    bluepy = types.ModuleType("bluepy")
    bluepy.btle = btle
    monkeypatch.setitem(sys.modules, "bluepy", bluepy)
    monkeypatch.setitem(sys.modules, "bluepy.btle", btle)

    for name in [m for m in list(sys.modules) if m.startswith("stay_watch")]:
        del sys.modules[name]
    m = types.SimpleNamespace(btle=btle, drv=drv)
    for name in ("config", "db", "bluetooth", "watchdog", "scanner", "poster"):
        setattr(m, name, importlib.import_module(f"stay_watch.{name}"))
    m.db.init_db()
    monkeypatch.setattr(m.bluetooth.time, "sleep", lambda s: None)
    return m


class FakeAdapter:
    """hciconfig と unbind/bind の振る舞いを再現する。

    wedged=True の間は up が `Connection timed out (110)` で失敗し続ける（2026-12-10 の障害）。
    unbind/bind（チップの再初期化）で wedged が解消する。
    """

    def __init__(self, sw, monkeypatch, up=True, wedged=False):
        self.up, self.wedged, self.calls = up, wedged, []
        self.unbinds = []
        monkeypatch.setattr(sw.bluetooth, "_hciconfig", self.hciconfig)
        drv = sw.drv
        real_write = type(drv / "bind").write_text

        def write_text(path, data, *a, **k):
            if path.name == "unbind":
                self.unbinds.append(data)
                self.up = False
            elif path.name == "bind":
                self.wedged = False
                self.up = True  # bluetoothd が自動で up にするケース
            return real_write(path, data, *a, **k)

        monkeypatch.setattr(type(drv / "bind"), "write_text", write_text)
        self.reboots = 0
        monkeypatch.setattr(sw.bluetooth, "reboot", self.reboot)

    def reboot(self):
        self.reboots += 1

    def hciconfig(self, args, timeout=15):
        self.calls.append(" ".join(args))
        if args[-1] == "up":
            if self.wedged:
                return subprocess.CompletedProcess(
                    args, 1, "", "Can't init device hci0: Connection timed out (110)"
                )
            self.up = True
            return subprocess.CompletedProcess(args, 0, "", "")
        state = "UP RUNNING" if self.up else "DOWN"
        return subprocess.CompletedProcess(args, 0, f"hci0:\tType: Primary\n\t{state}\n", "")


class _Dev:
    def __init__(self, rssi, vals):
        self.rssi, self._vals = rssi, vals

    def getScanData(self):
        return [(0, "", v) for v in self._vals]


def fake_scanner(sw, devices, error=None):
    class Scanner:
        def __init__(self, hci):
            pass

        def withDelegate(self, d):
            self.d = d
            return self

        def scan(self, timeout):
            for dev in devices:
                self.d.handleDiscovery(dev, True, True)
            if error:
                raise sw.btle.BTLEException(error)

    sw.btle.Scanner = Scanner


WEDGED_SCAN = dict(devices=[], error="Failed to execute management command 'scanend' (code: 11, error: Rejected)")


# --- 健全性の記録と送信 ---------------------------------------------------

def test_scan_records_health_even_without_beacons(sw, monkeypatch):
    FakeAdapter(sw, monkeypatch)
    fake_scanner(sw, [_Dev(-80, ["0201060aff4c00"])] * 3)
    assert sw.scanner.scan_to_db(1) == 0
    snap = sw.db.snapshot()
    assert snap["beacons"] == [] and (snap["scan_count"], snap["adv_count"]) == (1, 3)


def test_disconnected_at_scan_end_is_still_healthy(sw, monkeypatch):
    """"Device disconnected" はスキャン終了時に頻発するが、受信できていれば正常。"""
    FakeAdapter(sw, monkeypatch)
    fake_scanner(sw, [_Dev(-70, [ANDROID])], error="Device disconnected")
    sw.scanner.scan_to_db(1)
    assert sw.db.snapshot()["scan_count"] == 1


def test_payload_reports_unhealthy_period(sw, monkeypatch):
    FakeAdapter(sw, monkeypatch, up=False, wedged=True)
    fake_scanner(sw, **WEDGED_SCAN)
    sw.scanner.scan_to_db(1)
    payload = sw.poster.build_payload(sw.db.snapshot())
    assert payload == {"beacons": [], "roomId": 1, "scanCount": 0, "advCount": 0}


def test_payload_aggregates_scans_and_beacons(sw, monkeypatch):
    FakeAdapter(sw, monkeypatch)
    fake_scanner(sw, [_Dev(-70, [ANDROID]), _Dev(-90, ["x"])])
    sw.scanner.scan_to_db(1)
    fake_scanner(sw, [_Dev(-74, [ANDROID])])
    sw.scanner.scan_to_db(1)
    payload = sw.poster.build_payload(sw.db.snapshot())
    assert (payload["scanCount"], payload["advCount"]) == (2, 3)
    assert payload["beacons"] == [
        {"uuid": "8ebc21144abd00000000ff0100000001", "msd": "", "rssi": -72}
    ]


def test_rows_written_after_snapshot_survive_delete(sw):
    with sw.db.connect() as c:
        sw.db.record_scan(c, True, 5)
        sw.db.upsert_beacon(c, "a", "", -70)
    snap = sw.db.snapshot()
    with sw.db.connect() as c:  # 集計〜削除の間に scan が書いた行（同じビーコンを含む）
        sw.db.record_scan(c, True, 9)
        sw.db.upsert_beacon(c, "a", "", -60)
    sw.db.delete_upto(snap["max_user_id"], snap["max_scan_id"])
    left = sw.db.snapshot()
    assert left["beacons"] == [{"uuid": "a", "msd": "", "rssi": -60}]
    assert (left["scan_count"], left["adv_count"]) == (1, 9)


def test_post_never_touches_bluetooth(sw, monkeypatch):
    adapter = FakeAdapter(sw, monkeypatch)

    class Resp:
        status_code = 201

    class Sess:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, **k):
            return Resp()

    monkeypatch.setattr(sw.poster, "_build_session", lambda: Sess())
    assert sw.poster.post_and_clear() == 201
    assert adapter.calls == [] and adapter.unbinds == []


# --- ウォッチドッグ ------------------------------------------------------

def test_healthy_scans_do_nothing(sw, monkeypatch):
    adapter = FakeAdapter(sw, monkeypatch)
    fake_scanner(sw, [_Dev(-70, [ANDROID])])
    for _ in range(5):
        sw.scanner.scan_to_db(1)
    assert adapter.calls == [] and adapter.unbinds == []


def test_single_bad_scan_does_not_trigger_recovery(sw, monkeypatch):
    adapter = FakeAdapter(sw, monkeypatch)
    fake_scanner(sw, **WEDGED_SCAN)
    sw.scanner.scan_to_db(1)
    fake_scanner(sw, [_Dev(-70, [ANDROID])])
    sw.scanner.scan_to_db(1)
    fake_scanner(sw, **WEDGED_SCAN)
    sw.scanner.scan_to_db(1)
    assert adapter.unbinds == [] and not any(c.endswith("up") for c in adapter.calls)


def test_wedged_controller_recovers_with_hard_reset(sw, monkeypatch):
    """2026-12-10 の再現: up がタイムアウトし続ける状態から、unbind/bind で戻ること。"""
    adapter = FakeAdapter(sw, monkeypatch, up=False, wedged=True)
    fake_scanner(sw, **WEDGED_SCAN)
    sw.scanner.scan_to_db(1)          # 1回目の不調: まだ何もしない
    assert adapter.unbinds == []
    sw.scanner.scan_to_db(1)          # 2回目: 復旧（DOWN なので up → 失敗 → ハードリセット）
    assert "hci0 up" in adapter.calls
    assert adapter.unbinds == ["serial0-0"]
    assert adapter.up and not adapter.wedged
    fake_scanner(sw, [_Dev(-70, [ANDROID])])
    sw.scanner.scan_to_db(1)
    with sw.db.connect() as c:
        assert sw.watchdog._load(c).recovery_attempts == 0  # 正常に戻ったらリセット


def test_up_but_deaf_goes_straight_to_hard_reset(sw, monkeypatch):
    adapter = FakeAdapter(sw, monkeypatch, up=True)
    fake_scanner(sw, **WEDGED_SCAN)
    sw.scanner.scan_to_db(1)
    sw.scanner.scan_to_db(1)
    assert adapter.unbinds == ["serial0-0"]
    assert not any(c.endswith(" up") for c in adapter.calls)


def test_escalation_without_reboot_repeats_hard_reset(sw, monkeypatch):
    adapter = FakeAdapter(sw, monkeypatch, up=True)
    # ハードリセットしても受信できない状態が続く
    monkeypatch.setattr(sw.bluetooth, "hard_reset", lambda *a, **k: adapter.unbinds.append("x") or False)
    fake_scanner(sw, **WEDGED_SCAN)
    for _ in range(8):
        sw.scanner.scan_to_db(1)
    assert len(adapter.unbinds) == 4  # 2スキャンごとに1回
    assert adapter.reboots == 0


def test_reboot_is_opt_in_and_rate_limited(sw, monkeypatch):
    adapter = FakeAdapter(sw, monkeypatch, up=True)
    monkeypatch.setattr(sw.config, "WATCHDOG_ALLOW_REBOOT", True)
    monkeypatch.setattr(sw.bluetooth, "hard_reset", lambda *a, **k: False)
    fake_scanner(sw, **WEDGED_SCAN)
    t = 1_000_000.0
    levels = []
    for i in range(10):
        monkeypatch.setattr(sw.watchdog.time, "time", lambda t=t + i * 70: t)
        sw.db.init_db()
        result = sw.scanner.scan(1)
        with sw.db.connect() as c:
            sw.db.record_scan(c, result.healthy, result.adv_count)
        levels.append(sw.watchdog.after_scan(result.healthy, 0, now=t + i * 70))
    assert [l for l in levels if l] == [1, 2, 3, 2, 2]
    assert adapter.reboots == 1  # 6時間以内の2回目の再起動はしない


def test_find_serdev_ignores_control_files(sw):
    assert sw.bluetooth.find_serdev(sw.drv) == "serial0-0"
