# stay-watch-reciever

BLEビーコンを受信してサーバにデータを送るRaspberry Pi用のプログラムです。

## 構成

```sh
stay_watch/        Python パッケージ本体 (config / db / beacon / scanner / poster / cli)
systemd/           systemd unit ファイル (scan/post の service と timer)
scripts/install.sh セットアップスクリプト
```

実行はsystemd timerによって2系統で制御されます。

| Timer | 周期 | 内容 |
| --- | --- | --- |
| `stay-watch-scan.timer` | 70 秒間隔 | `python -m stay_watch scan -t 60` で BLE スキャン → DB 蓄積 |
| `stay-watch-post.timer` | 5 分間隔 | `python -m stay_watch post` で集計 → サーバ POST |

### Bluetooth のウォッチドッグ

以前は POST のたびに `hciconfig hci0 down/up` していましたが、廃止しました。
Raspberry Pi 3 の内蔵 Bluetooth は UART 接続で、スキャン中に down すると UART 上の HCI 通信が壊れ
（カーネルログに `Frame reassembly failed`）、チップが最長70分応答しなくなっていたためです。

代わりに、スキャンの後で受信状況を確認し、不調のときだけ段階的に復旧します。

- 受信したアドバタイズが0件のスキャンを「不調」とみなす（周囲には常に BLE 機器があるため）
- 不調が `WATCHDOG_FAILURE_THRESHOLD`（既定2）回続いたら、1段ずつ強い手段で復旧する。
  復旧しても戻らない間は、次の復旧までの間隔を 2→4→8→16 スキャンと倍々に広げる
  （上限 `WATCHDOG_MAX_BACKOFF_SCANS`。BLE 機器が少ない部屋で受信0件が続いても、unbind/bind を連発しない）
- 1回の復旧は `WATCHDOG_RECOVERY_BUDGET`（既定60秒）以内に打ち切る（`TimeoutStartSec=180` に収めるため）
- unbind の後は、中断されても必ず bind し直す。外れたままのデバイスを見つけたら bind し直す
  1. hci が DOWN なら up（UP なのに受信できていなければ 2 へ）
  2. ドライバ（`hci_uart_bcm`）の unbind/bind でチップを再初期化
  3. Pi の再起動（`WATCHDOG_ALLOW_REBOOT=true` のときのみ。`WATCHDOG_REBOOT_MIN_INTERVAL` 秒に1回まで）
- 正常なスキャンが1回あれば段階は0に戻る
- POST にはスキャンの健全性（`scanCount`: 受信できたスキャン数、`advCount`: 受信アドバタイズ数）を含める

ログの確認:

```bash
journalctl -u stay-watch-scan.service --no-pager | grep -E "\[watchdog\]|\[bluetooth\]"
journalctl -k --no-pager | grep -E "Frame reassembly|tx timeout"
```

## セットアップ (Raspberry Pi)

```bash
cp .env.example .env
$EDITOR .env                 # ROOM_ID と STAYWATCH_API_KEY を設定
./scripts/install.sh         # apt + .venv + 依存 install + systemd unit 配置 + timer 起動
```

`install.sh` は以下を自動で実行します:

1. apt で `python3-venv` / `build-essential` / `libglib2.0-dev` / `pkg-config` を導入 (bluepy のビルドに必要)
2. `./.venv` を作成し `requirements.txt` を pip install
3. `systemd/*.service` の `__REPO_DIR__` を実際のリポジトリ絶対パスに sed 置換しつつ `/etc/systemd/system/` へ配置 (`/home/pi` 以外のユーザでも動作)
4. `daemon-reload` + scan / post の両 timer を `enable --now`

## 手動操作

```bash
.venv/bin/python -m stay_watch init    # DB 初期化
.venv/bin/python -m stay_watch scan    # 1 回スキャン
.venv/bin/python -m stay_watch post    # 集計 + POST + DB クリア
.venv/bin/python -m stay_watch clear   # DB のみクリア
```

## systemd 操作 (Makefile)

```bash
make status     # timer の状態確認
make start      # timer 起動
make stop       # timer 停止
make restart    # timer 再起動
make enable     # 自動起動有効化
make disable    # 自動起動無効化
make list       # timer 一覧
make logs       # service ログを tail
```

## テスト

bluepy・hciconfig・sysfs を偽物に差し替えた単体テストがあり、実機なしで動きます。

```bash
pip install pytest python-dotenv requests
python -m pytest tests/ -q
```
