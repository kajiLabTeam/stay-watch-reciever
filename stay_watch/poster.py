from __future__ import annotations

import json
import sys

import requests
from requests.adapters import HTTPAdapter
from urllib3.util import Retry

from stay_watch import config, db


def _build_session() -> requests.Session:
    session = requests.Session()
    retries = Retry(
        total=5,
        backoff_factor=2,
        status_forcelist=[500, 502, 503, 504],
    )
    session.mount(config.SERVER_URL, HTTPAdapter(max_retries=retries))
    return session


def build_payload(snap: dict) -> dict:
    return {
        "beacons": snap["beacons"],
        "roomId": config.ROOM_ID,
        # 受信機の健全性。scanCount=0 は「この期間は受信できていなかった」ことを表す。
        # (現行のサーバは未使用。受け取っても無視されるので後方互換)
        "scanCount": snap["scan_count"],
        "advCount": snap["adv_count"],
    }


def post_and_clear() -> int:
    db.init_db()
    snap = db.snapshot()
    payload = build_payload(snap)
    print(payload)
    try:
        with _build_session() as session:
            response = session.post(
                url=config.SERVER_URL,
                headers={
                    "Content-Type": "application/json",
                    "X-API-Key": config.STAYWATCH_API_KEY,
                },
                data=json.dumps(payload),
                timeout=(10.0, 30.0),
            )
        status = response.status_code
    except requests.RequestException as e:
        print(f"POST failed: {e}", file=sys.stderr)
        status = -1
    finally:
        # 従来どおり送信の成否に関わらず送った範囲は破棄する（古い観測を後から送らない）。
        # 集計後に scan が書いた行は id の範囲外なので残る。
        db.delete_upto(snap["max_user_id"], snap["max_scan_id"])

    print(f"Response = {status}")
    return status
