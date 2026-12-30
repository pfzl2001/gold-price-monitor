from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import datetime
import math
from pathlib import Path
from typing import Any, Dict, Optional

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


GOLD_PRICE_URL = "https://api.jdjygold.com/gw2/generic/produTools/h5/m/getGoldPrice"
DEFAULT_GOLD_CODE = "CZB-JCJ"
DEFAULT_TZ = "Asia/Shanghai"

# ================= 金价监控总开关（唯一控制点） =================
# True  = 采集金价 / 写日志 / 策略分析 / 邮件提醒
# False = 全部跳过。buy_strategy.py 与工作流均读取本开关，改这一处即可。
ENABLE_GOLD_MONITOR = True
# ==============================================================

DEFAULT_HEADERS: Dict[str, str] = {
    "accept": "application/json, text/plain, */*",
    "origin": "https://gold-price-pro.pf.jd.com",
    "referer": "https://gold-price-pro.pf.jd.com/",
    "user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
}

LOG_FILE_PATH = Path(__file__).with_name("monitor.log")


@dataclass(frozen=True)
class GoldPriceResult:
    gold_code: str
    name: str
    last_price: float
    raise_value: float
    raise_percent: float
    trade_datetime: str
    raw: Dict[str, Any]

    def summary_line(self) -> str:
        return (
            f"goldCode={self.gold_code} name={self.name} lastPrice={self.last_price} "
            f"raise={self.raise_value} raisePercent={self.raise_percent} tradeDateTime={self.trade_datetime}"
        )


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _now_in_timezone(tz_name: str) -> datetime:
    from zoneinfo import ZoneInfo

    return datetime.now(ZoneInfo(tz_name))


def _build_session() -> requests.Session:
    session = requests.Session()
    # 默认忽略环境代理：本机代理未运行或 CI 环境下会导致请求失败，需 TRUST_ENV=1 才启用
    session.trust_env = os.getenv("TRUST_ENV", "").strip().lower() in {"1", "true", "yes"}
    retry = Retry(
        total=3,
        connect=3,
        read=3,
        backoff_factor=1.0,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=("GET",),
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("https://", adapter)
    session.headers.update(DEFAULT_HEADERS)
    return session


def fetch_gold_price(
    *,
    gold_code: str = DEFAULT_GOLD_CODE,
    session: Optional[requests.Session] = None,
    timeout_seconds: int = 15,
) -> GoldPriceResult:
    def _do_fetch(sess: requests.Session) -> GoldPriceResult:
        response = sess.get(
            GOLD_PRICE_URL,
            params={"goldCode": gold_code},
            proxies={"http": None, "https": None},
            timeout=timeout_seconds,
        )
        response.raise_for_status()

        payload = response.json()
        if not isinstance(payload, dict):
            raise ValueError(f"Unexpected payload (not a dict): {payload!r}")

        result_data = payload.get("resultData")
        if not isinstance(result_data, dict):
            raise ValueError(f"Unexpected payload (missing resultData): {payload}")

        data = result_data.get("data")
        if not isinstance(data, dict):
            raise ValueError(
                f"Unexpected payload (missing resultData.data): {payload}")

        name = str(data.get("name") or "")
        last_price = float(data.get("lastPrice"))
        if not math.isfinite(last_price) or last_price <= 0:
            raise ValueError(f"Invalid lastPrice={last_price!r} in payload: {payload}")
        raise_value = float(data.get("raise"))
        raise_percent = float(data.get("raisePercent"))
        if not (math.isfinite(raise_value) and math.isfinite(raise_percent)):
            raise ValueError(f"Non-finite raise fields in payload: {payload}")

        trade_dt = data.get("tradeDateTime")
        required_dt_keys = ("year", "monthValue", "dayOfMonth", "hour", "minute", "second")
        if isinstance(trade_dt, dict) and all(isinstance(trade_dt.get(k), int) for k in required_dt_keys):
            # Keep the human timestamp stable for logs/emails.
            trade_datetime = (
                f"{trade_dt['year']}-{trade_dt['monthValue']:02d}-{trade_dt['dayOfMonth']:02d} "
                f"{trade_dt['hour']:02d}:{trade_dt['minute']:02d}:{trade_dt['second']:02d}"
            )
        else:
            trade_datetime = str(trade_dt or "")

        unique_code = str(data.get("uniqueCode") or gold_code)

        return GoldPriceResult(
            gold_code=unique_code,
            name=name,
            last_price=last_price,
            raise_value=raise_value,
            raise_percent=raise_percent,
            trade_datetime=trade_datetime,
            raw=payload,
        )

    if session is not None:
        return _do_fetch(session)
    with _build_session() as sess:
        return _do_fetch(sess)


def _append_log_line(text: str) -> None:
    LOG_FILE_PATH.parent.mkdir(parents=True, exist_ok=True)
    with LOG_FILE_PATH.open("a", encoding="utf-8") as handle:
        handle.write(text)


def main() -> int:
    # 总开关关闭时立即退出，不产生任何网络请求、日志写入或邮件
    if not ENABLE_GOLD_MONITOR:
        print("[info] 金价监控已关闭（monitor.py 中 ENABLE_GOLD_MONITOR = False），跳过本次采集。")
        return 0

    tz_name = os.getenv("GOLD_TZ", DEFAULT_TZ)
    # Schedule check removed - GitHub Actions cron handles timing precisely
    # to save Actions quota. Runs only on Beijing workdays 9:00-23:00.

    gold_code = os.getenv(
        "GOLD_CODE", DEFAULT_GOLD_CODE).strip() or DEFAULT_GOLD_CODE
    timeout_seconds = _env_int("TIMEOUT_SECONDS", 15)

    try:
        result = fetch_gold_price(
            gold_code=gold_code, timeout_seconds=timeout_seconds)
    except Exception as exc:
        now = _now_in_timezone(tz_name)
        msg = f"[{now.isoformat(sep=' ', timespec='seconds')}] error fetching gold price: {exc}\n"
        print(msg.strip())
        _append_log_line(msg)

        return 1

    now = _now_in_timezone(tz_name)
    log_payload = {
        "timestamp": now.isoformat(sep=" ", timespec="seconds"),
        "goldCode": result.gold_code,
        "name": result.name,
        "lastPrice": result.last_price,
        "raise": result.raise_value,
        "raisePercent": result.raise_percent,
        "tradeDateTime": result.trade_datetime,
    }
    log_line = json.dumps(log_payload, ensure_ascii=False) + "\n"
    print(log_line.strip())
    _append_log_line(log_line)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
