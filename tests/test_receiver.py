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
    drv = tmp_path / "drivers" / "hci_uart_bcm"
    drv.mkdir(parents=True)
    for f in ("bind", "unbind", "uevent"):
        (drv / f).write_text("")
    devs = tmp_path / "devices"
    (devs / "serial0").mkdir(parents=True)      # コントローラ（対象外）
    (devs / "serial0-0").mkdir()                # Bluetooth チップ
    (drv / "serial0-0").symlink_to(devs / "serial0-0")
    (devs / "serial0-0" / "driver").symlink_to(drv)
    monkeypatch.setenv("BT_SERDEV_DRIVER_DIR", str(drv))
    monkeypatch.setenv("BT_SERDEV_DEVICES_DIR", str(devs))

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
    m = types.SimpleNamespace(btle=btle, drv=drv, devs=devs)
    for name in ("config", "db", "bluetooth", "watchdog", "scanner", "poster"):
        setattr(m, name, importlib.import_module(f"stay_watch.{name}"))
    m.db.init_db()
    return m


class FakeAdapter:
    """hciconfig と unbind/bind の振る舞いを再現する。

    wedged=True の間は up が `Connection timed out (110)` で失敗し続ける（2026-12-10 の障害）。
    hang=True の間は hciconfig が戻らない（タイムアウトするまで待たされる）。
    unbind/bind（チップの再初期化）で wedged/hang が解消する。
    sysfs の bind 状態はファイルシステム上のシンボリックリンクで再現する。
    """

    def __init__(self, sw, monkeypatch, up=True, wedged=False, hang=False):
        self.sw = sw
        self.up, self.wedged, self.hang, self.calls = up, wedged, hang, []
        self.unbinds, self.binds, self.reboots = [], [], 0
        self.clock = 0.0
        monkeypatch.setattr(sw.bluetooth, "_hciconfig", self.hciconfig)
        monkeypatch.setattr(sw.bluetooth, "reboot", self.reboot)
        # 時間は偽の時計で進める（sleep とタイムアウト待ちで進む）
        monkeypatch.setattr(sw.bluetooth.time, "monotonic", lambda: self.clock)
        monkeypatch.setattr(sw.watchdog.time, "monotonic", lambda: self.clock)
        monkeypatch.setattr(sw.bluetooth.time, "sleep", self.sleep)
        real_write = type(sw.drv / "bind").write_text
        adapter = self

        def write_text(path, data, *a, **k):
            if path.parent == sw.drv and path.name in ("bind", "unbind"):
                getattr(adapter, "_" + path.name)(data)
            return real_write(path, data, *a, **k)

        monkeypatch.setattr(type(sw.drv / "bind"), "write_text", write_text)

    def sleep(self, s):
        self.clock += s

    def _unbind(self, dev):
        self.unbinds.append(dev)
        (self.sw.drv / dev).unlink()
        (self.sw.devs / dev / "driver").unlink()
        self.up = False

    def _bind(self, dev):
        self.binds.append(dev)
        (self.sw.drv / dev).symlink_to(self.sw.devs / dev)
        (self.sw.devs / dev / "driver").symlink_to(self.sw.drv)
        self.wedged = self.hang = False
        self.up = True  # bluetoothd が自動で up にするケース

    def reboot(self):
        self.reboots += 1

    def hciconfig(self, args, timeout=5):
        self.calls.append(" ".join(args))
        if self.hang:
            self.clock += timeout
            return None  # TimeoutExpired 相当
        self.clock += 0.05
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


def test_backoff_when_recovery_does_not_help(sw, monkeypatch):
    """BLE 機器が少ない部屋・ハードリセットで戻らない場合に、unbind/bind を短い間隔で繰り返さない。"""
    adapter = FakeAdapter(sw, monkeypatch, up=True)
    calls = []
    monkeypatch.setattr(sw.bluetooth, "hard_reset", lambda *a, **k: calls.append(1) or False)
    fake_scanner(sw, **WEDGED_SCAN)
    at = []
    for i in range(1, 63):
        before = len(calls)
        sw.scanner.scan_to_db(1)
        if len(calls) > before:
            at.append(i)
    # 必要な連続不調: 2, 4, 8, 16, 16, ... スキャン
    assert at == [2, 6, 14, 30, 46, 62]
    assert adapter.reboots == 0


def test_backoff_delays_escalation(sw, monkeypatch):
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
    # 間隔は 2, 4, 8 スキャン（i=1, 5）… 10回では 1段目と2段目まで
    assert [l for l in levels if l] == [1, 2]
    assert adapter.reboots == 0


def test_reboot_after_hard_resets_fail_and_rate_limited(sw, monkeypatch):
    adapter = FakeAdapter(sw, monkeypatch, up=True)
    monkeypatch.setattr(sw.config, "WATCHDOG_ALLOW_REBOOT", True)
    monkeypatch.setattr(sw.config, "WATCHDOG_MAX_BACKOFF_SCANS", 2)  # 間隔を固定して段階だけ見る
    monkeypatch.setattr(sw.bluetooth, "hard_reset", lambda *a, **k: False)
    levels = [sw.watchdog.after_scan(False, 0, now=1_000_000.0 + i * 70) for i in range(10)]
    assert [l for l in levels if l] == [1, 2, 3, 2, 2]
    assert adapter.reboots == 1  # 6時間以内の2回目の再起動はしない


def test_find_device_ignores_controller_and_control_files(sw):
    assert sw.bluetooth.find_device(sw.drv, sw.devs) == ("serial0-0", True)


def test_unbound_device_is_rebound(sw, monkeypatch):
    """unbind 後に kill されて外れたままでも、次の復旧で bind し直して戻ること。"""
    adapter = FakeAdapter(sw, monkeypatch, up=False, wedged=True)
    adapter._unbind("serial0-0")  # 外れたまま
    adapter.unbinds.clear()
    assert sw.bluetooth.find_device(sw.drv, sw.devs) == ("serial0-0", False)
    fake_scanner(sw, **WEDGED_SCAN)
    sw.scanner.scan_to_db(1)
    sw.scanner.scan_to_db(1)
    assert adapter.unbinds == [] and adapter.binds == ["serial0-0"]
    assert adapter.up


def test_rebind_happens_even_if_interrupted(sw, monkeypatch):
    """unbind の直後に SIGTERM（SystemExit）が来ても bind し直すこと。"""
    adapter = FakeAdapter(sw, monkeypatch, up=True)

    def interrupted_sleep(s):
        raise SystemExit(143)

    monkeypatch.setattr(sw.bluetooth.time, "sleep", interrupted_sleep)
    with pytest.raises(SystemExit):
        sw.bluetooth.hard_reset(0, sw.drv, sw.devs)
    assert adapter.unbinds == ["serial0-0"] and adapter.binds == ["serial0-0"]
    assert sw.bluetooth.find_device(sw.drv, sw.devs) == ("serial0-0", True)


def test_recovery_respects_deadline_when_hciconfig_hangs(sw, monkeypatch):
    """hciconfig が戻らなくても、復旧は WATCHDOG_RECOVERY_BUDGET 内に終わること。"""
    adapter = FakeAdapter(sw, monkeypatch, up=True, hang=True)
    monkeypatch.setattr(sw.bluetooth, "hard_reset", lambda *a, **k: False)  # 再初期化しても戻らない想定
    start = adapter.clock
    sw.watchdog.recover(sw.watchdog.LEVEL_UP, 0)
    assert adapter.clock - start <= sw.config.WATCHDOG_RECOVERY_BUDGET


def test_hard_reset_wait_loop_stops_at_deadline(sw, monkeypatch):
    adapter = FakeAdapter(sw, monkeypatch, up=True)
    # bind しても固まったまま（hciconfig が毎回タイムアウト）
    real_bind = adapter._bind
    adapter._bind = lambda dev: (real_bind(dev), setattr(adapter, "hang", True))
    deadline = adapter.clock + 60
    assert sw.bluetooth.hard_reset(0, sw.drv, sw.devs, deadline) is False
    assert adapter.clock <= deadline + 0.01
