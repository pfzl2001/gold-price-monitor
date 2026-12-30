"""
金价监控策略分析与通知引擎

核心设计（两套互斥模式，由是否设置持仓买入价 GOLD_COST 自动切换）：
1. 空仓模式（GOLD_COST 为空）：只在大跌或达到目标价/深度回调时触发评估，
   结合动态权重打分与右侧企稳确认，避免平时横盘乱报及单边急跌接飞刀。
2. 持仓模式（设置 GOLD_COST）：追踪持仓期间最高价，结合移动止盈、超买止盈、
   阶梯补仓与风控止损，给出明确的卖出点与补仓点建议。
"""
from __future__ import annotations

import argparse
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from email.header import Header
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from enum import Enum
import json
import os
from pathlib import Path
import smtplib
import sys
import time
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from monitor import (
    DEFAULT_TZ,
    ENABLE_GOLD_MONITOR,
    GoldPriceResult,
    _now_in_timezone,
    fetch_gold_price,
)

# ================= 个人配置区（也可用同名环境变量 / GitHub Secrets 覆盖） =================
# 买入后填写实际成交价（元/克），例如 765.50；空仓或已清仓请设为 None
GOLD_COST: Optional[float] = None

# 可选：心理理想买点（元/克），例如 760.0；不设固定目标价可保留 None
TARGET_PRICE: Optional[float] = None

# 金价邮件总开关（仅影响金价提醒，不影响 fund_nav_notify.py 基金播报）
ENABLE_EMAIL_NOTIFICATION = True
# =======================================================================================

LOG_FILE_PATH = Path(__file__).with_name("monitor.log")
STRATEGY_CONFIG_PATH = Path(__file__).with_name("strategy_config.json")
NOTIFY_STATE_PATH = Path(__file__).with_name("buy_notify_state.json")

try:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass


def send_resend_email(
    subject: str,
    html_content: str,
    receiver_email: str = "",
    *,
    sender_name: str = "金价监控助手",
) -> bool:
    """通用邮件发送函数（Resend SMTP）。

    保持签名稳定，供 buy_strategy.py 与 fund_nav_notify.py 共同复用。
    """
    smtp_host = os.getenv("SMTP_HOST", "smtp.resend.com").strip()
    try:
        smtp_port = int(os.getenv("SMTP_PORT", "465").strip() or "465")
    except ValueError:
        smtp_port = 465
    smtp_user = os.getenv("SMTP_USER", "resend").strip()
    smtp_pass = os.getenv("SMTP_PASS", "").strip()
    sender_email = os.getenv("SENDER_EMAIL", "").strip()

    if not smtp_pass or not sender_email or not receiver_email:
        print("[warn] 邮件配置不完整（SMTP_PASS/SENDER_EMAIL/EMAIL_TO 缺失），跳过发送")
        return False

    msg = MIMEMultipart("alternative")
    msg["Subject"] = Header(subject, "utf-8")
    msg["From"] = f"{sender_name} <{sender_email}>"
    msg["To"] = receiver_email

    subtype = "html" if any(tag in html_content for tag in ("<html>", "<body", "<br", "<table")) else "plain"
    msg.attach(MIMEText(html_content, subtype, "utf-8"))

    recipients = [addr.strip() for addr in receiver_email.split(",") if addr.strip()]
    last_err: Optional[Exception] = None
    for attempt in range(1, 4):
        try:
            if smtp_port == 465:
                with smtplib.SMTP_SSL(smtp_host, smtp_port, timeout=30) as server:
                    server.login(smtp_user, smtp_pass)
                    server.sendmail(sender_email, recipients, msg.as_string())
            else:
                with smtplib.SMTP(smtp_host, smtp_port, timeout=30) as server:
                    server.starttls()
                    server.login(smtp_user, smtp_pass)
                    server.sendmail(sender_email, recipients, msg.as_string())
            print(f"[alert] 📧 邮件已发送到: {', '.join(recipients)}")
            return True
        except smtplib.SMTPAuthenticationError as e:
            print(
                f"[error] Resend 认证失败（SMTP {e.smtp_code} {e.smtp_error!r}）："
                "请检查 GitHub Secret SMTP_PASS 是否为有效的 Resend API Key。"
            )
            return False
        except (smtplib.SMTPServerDisconnected, smtplib.SMTPConnectError, TimeoutError, OSError) as e:
            last_err = e
            if attempt < 3:
                print(f"[warn] 邮件发送第 {attempt} 次失败（{e}），{attempt * 3} 秒后重试…")
                time.sleep(attempt * 3)
        except Exception as e:  # noqa: BLE001
            print(f"[error] 邮件发送失败: {e}")
            return False

    print(f"[error] 邮件发送失败（已重试 3 次）: {last_err}")
    return False


def _as_percent(value: float) -> float:
    """将涨跌幅统一转换为百分数单位（如 -0.005 -> -0.5）。"""
    v = float(value)
    return v * 100.0 if abs(v) <= 1.0 else v


def _env_optional_float(name: str) -> Optional[float]:
    raw = os.getenv(name, "").strip()
    if not raw or raw.lower() in {"none", "null"}:
        return None
    try:
        val = float(raw)
        return val if val > 0 else None
    except ValueError:
        return None


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name, "").strip().lower()
    if not raw:
        return default
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    return default


def _normalize_tz(ts: datetime) -> datetime:
    tz = ZoneInfo(DEFAULT_TZ)
    return ts.replace(tzinfo=tz) if ts.tzinfo is None else ts.astimezone(tz)


class Signal(Enum):
    """子策略与空仓买入决策信号"""
    STRONG_BUY = "🟢 强烈建议买入"
    BUY = "🟡 建议关注买入"
    HOLD = "⚪ 观望等待"
    AVOID = "🔴 暂不建议"


class PositionSignal(Enum):
    """持仓模式操作信号"""
    SELL_TRAILING = "💰 移动止盈卖出点"
    SELL_TARGET = "🎯 达到止盈卖出点"
    STOP_LOSS = "🚨 触发风控止损"
    ADD_POSITION = "📉 达到推荐补仓点"
    HOLD = "⚪ 持仓观望"


@dataclass
class StrategyResult:
    """单个有效指标的分析结果"""
    name: str
    signal: Signal
    reason: str
    weight: float = 1.0


@dataclass
class PriceRecord:
    """单条真实采集价格记录"""
    timestamp: datetime
    price: float
    raise_percent: float


@dataclass
class BuyStrategyConfig:
    """策略配置"""
    # 空仓大跌门控与买点评估参数
    big_drop_pct: float = -0.8            # 单日触发门槛（%）
    severe_drop_pct: float = -1.8         # 单日暴跌强信号门槛（%）
    pullback_threshold: float = 2.0       # 相对近 N 日高点回撤门槛（%）
    lookback_days: int = 10               # 回调与历史分位窗口（交易日）
    quantile_low_pct: float = 25.0        # 近 N 日低分位阈值（%）
    daily_ma_periods: List[int] = field(default_factory=lambda: [5, 10, 20])
    rsi_period: int = 14
    rsi_oversold: float = 35.0
    rsi_overbought: float = 70.0
    bollinger_period: int = 20
    bollinger_std: float = 2.0
    target_price: Optional[float] = None

    # 持仓模式卖出点与补仓点参数
    actual_cost: Optional[float] = None
    take_profit_start_pct: float = 3.0    # 第一档止盈起点（%，叠加超买时提醒）
    trailing_activate_pct: float = 4.0    # 激活移动止盈的最低最高浮盈（%）
    trailing_drawdown_pct: float = 1.2    # 从持仓最高点回撤触发卖出（%）
    hard_take_profit_pct: float = 8.0     # 高浮盈直接止盈提醒（%）
    average_down_pct_1: float = 2.0       # 第一补仓点：低于买入价（%）
    average_down_pct_2: float = 4.0       # 第二补仓点：低于买入价（%）
    stop_loss_pct: float = 3.5            # 持仓风控止损警报（%）

    # 防刷屏参数
    cooldown_hours: float = 4.0
    step_pct: float = 0.5
    daily_max: int = 3

    @classmethod
    def load(cls, path: Optional[Path] = None) -> "BuyStrategyConfig":
        target_path = path or STRATEGY_CONFIG_PATH
        config = cls()
        if target_path.exists():
            try:
                with target_path.open("r", encoding="utf-8") as f:
                    data = json.load(f)
                valid_data = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
                config = cls(**valid_data)
            except Exception as e:
                print(f"[warn] 加载配置文件失败，使用默认值: {e}")

        # 优先级：环境变量/Secrets > 文件顶部常量 > 配置文件
        env_cost = _env_optional_float("GOLD_COST")
        if env_cost is not None:
            config.actual_cost = env_cost
        elif GOLD_COST is not None and GOLD_COST > 0:
            config.actual_cost = float(GOLD_COST)

        env_target = _env_optional_float("TARGET_PRICE")
        if env_target is not None:
            config.target_price = env_target
        elif TARGET_PRICE is not None and TARGET_PRICE > 0:
            config.target_price = float(TARGET_PRICE)

        if os.getenv("NOTIFY_COOLDOWN_HOURS", "").strip():
            try:
                config.cooldown_hours = float(os.getenv("NOTIFY_COOLDOWN_HOURS").strip())
            except ValueError:
                print("[warn] NOTIFY_COOLDOWN_HOURS 无效，保留默认值")
        if os.getenv("NOTIFY_DROP_PCT", "").strip():
            try:
                config.step_pct = float(os.getenv("NOTIFY_DROP_PCT").strip())
            except ValueError:
                print("[warn] NOTIFY_DROP_PCT 无效，保留默认值")
        if os.getenv("NOTIFY_DAILY_MAX", "").strip():
            try:
                config.daily_max = int(os.getenv("NOTIFY_DAILY_MAX").strip())
            except ValueError:
                print("[warn] NOTIFY_DAILY_MAX 无效，保留默认值")
        return config

    def save(self, path: Optional[Path] = None) -> None:
        target_path = path or STRATEGY_CONFIG_PATH
        data = {
            k: getattr(self, k)
            for k in self.__dataclass_fields__
            if k not in {"actual_cost", "target_price"}
        }
        if self.target_price:
            data["target_price"] = self.target_price
        with target_path.open("w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)


def load_price_history(log_path: Optional[Path] = None) -> List[PriceRecord]:
    """从 monitor.log 读取真实历史价格记录（不合成任何虚拟数据）。"""
    target_path = log_path or LOG_FILE_PATH
    records: List[PriceRecord] = []
    if not target_path.exists():
        return records

    max_lines = int(os.getenv("HISTORY_MAX_LINES", "5000").strip() or "5000")
    with target_path.open("r", encoding="utf-8") as f:
        lines = deque(f, maxlen=max_lines)

    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("["):
            continue
        parts = line.replace("}{", "}\n{").splitlines() if "}{" in line else [line]
        for part in parts:
            part = part.strip()
            if not part:
                continue
            try:
                data = json.loads(part)
                ts_str = data.get("timestamp", "")
                price = data.get("lastPrice")
                raise_pct = data.get("raisePercent", 0.0)
                if not ts_str or price is None:
                    continue
                price_val = float(price)
                if price_val <= 0:
                    continue
                ts = _normalize_tz(datetime.fromisoformat(ts_str))
                records.append(
                    PriceRecord(
                        timestamp=ts,
                        price=price_val,
                        raise_percent=_as_percent(float(raise_pct)),
                    )
                )
            except (json.JSONDecodeError, ValueError, TypeError):
                continue

    records.sort(key=lambda r: r.timestamp)
    return deduplicate_records(records)


def deduplicate_records(records: List[PriceRecord], min_gap_seconds: int = 60) -> List[PriceRecord]:
    """合并同一分钟内的重复采集点，保留最新一条。"""
    if not records:
        return []
    deduped: List[PriceRecord] = [records[0]]
    for r in records[1:]:
        if (r.timestamp - deduped[-1].timestamp).total_seconds() < min_gap_seconds:
            deduped[-1] = r
        else:
            deduped.append(r)
    return deduped


def extract_continuous_session(
    records: List[PriceRecord],
    *,
    max_gap_hours: float = 3.0,
) -> List[PriceRecord]:
    """提取最近一段连续交易时段内的真实采样点，绝不跨越夜间/周末补假 K 线。"""
    if not records:
        return []
    session = [records[-1]]
    max_gap = timedelta(hours=max_gap_hours)
    for i in range(len(records) - 2, -1, -1):
        if (session[-1].timestamp - records[i].timestamp) <= max_gap:
            session.append(records[i])
        else:
            break
    session.reverse()
    return session


def extract_daily_closes(
    records: List[PriceRecord],
    *,
    max_outage_days: int = 14,
) -> List[Tuple[Any, float]]:
    """按日期聚合每天最后一笔真实价格，若中间出现长停机断档则从恢复后重新起算。"""
    daily: Dict[Any, float] = {}
    for r in records:
        daily[r.timestamp.date()] = r.price
    sorted_pairs = sorted(daily.items(), key=lambda x: x[0])
    if len(sorted_pairs) <= 1:
        return sorted_pairs

    # 从最近一天往回找，遇超过 max_outage_days 的停机断档则截断
    recent_pairs = [sorted_pairs[-1]]
    for i in range(len(sorted_pairs) - 2, -1, -1):
        if (recent_pairs[-1][0] - sorted_pairs[i][0]).days <= max_outage_days:
            recent_pairs.append(sorted_pairs[i])
        else:
            break
    recent_pairs.reverse()
    return recent_pairs


def calculate_ma(prices: List[float], period: int) -> Optional[float]:
    if len(prices) < period or period <= 0:
        return None
    return sum(prices[-period:]) / period


def calculate_rsi(prices: List[float], period: int = 14) -> Optional[float]:
    """标准 Wilder 平滑 RSI。"""
    if len(prices) < period + 1:
        return None
    changes = [prices[i] - prices[i - 1] for i in range(1, len(prices))]
    avg_gain = sum(max(c, 0.0) for c in changes[:period]) / period
    avg_loss = sum(max(-c, 0.0) for c in changes[:period]) / period
    for c in changes[period:]:
        avg_gain = (avg_gain * (period - 1) + max(c, 0.0)) / period
        avg_loss = (avg_loss * (period - 1) + max(-c, 0.0)) / period
    if avg_loss == 0:
        return 100.0 if avg_gain > 0 else 50.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


def calculate_bollinger_bands(
    prices: List[float], period: int = 20, num_std: float = 2.0
) -> Optional[Dict[str, float]]:
    if len(prices) < period:
        return None
    recent = prices[-period:]
    middle = sum(recent) / period
    variance = sum((p - middle) ** 2 for p in recent) / period
    std_dev = variance ** 0.5
    upper = middle + num_std * std_dev
    lower = middle - num_std * std_dev
    return {
        "upper": upper,
        "middle": middle,
        "lower": lower,
        "std_dev": std_dev,
    }


def check_intraday_stabilization(
    today_records: List[PriceRecord],
) -> Dict[str, Any]:
    """判断当日分时是否止跌企稳，避免在单边急跌半山腰接飞刀。"""
    if len(today_records) < 2:
        return {
            "stabilized": False,
            "sample_count": len(today_records),
            "rebound_pct": 0.0,
            "reason": f"今日仅 {len(today_records)} 条采样，暂无法确认是否止跌",
        }

    prices = [r.price for r in today_records]
    low = min(prices)
    current = prices[-1]
    prev = prices[-2]
    rebound_pct = (current - low) / low * 100.0 if low > 0 else 0.0

    # 满足以下之一认为出现初步企稳迹象：
    # 1) 较日内最低价已反弹 >= 0.12% 且最近一笔没有继续创新低
    # 2) 最近连续两笔不创新低且最新一笔回升
    not_new_low = current > low and current >= prev
    stabilized = (rebound_pct >= 0.12 and current >= prev) or (
        len(prices) >= 3 and current > prev and prev > low and not_new_low
    )

    if stabilized:
        reason = f"今日已现止跌回升（较日内低点 {low:.2f} 回升 {rebound_pct:+.2f}%）"
    elif current <= low:
        reason = f"当前仍贴近今日最低价 {low:.2f}，仍在下探中"
    else:
        reason = f"较今日低点 {low:.2f} 仅微幅波动 {rebound_pct:+.2f}%，尚未完全企稳"

    return {
        "stabilized": stabilized,
        "sample_count": len(today_records),
        "intraday_low": low,
        "intraday_high": max(prices),
        "rebound_pct": rebound_pct,
        "reason": reason,
    }


class BuyStrategyAnalyzer:
    """金价策略分析与决策引擎"""

    def __init__(self, config: Optional[BuyStrategyConfig] = None):
        self.config = config or BuyStrategyConfig.load()
        self.history: List[PriceRecord] = []
        self.current: Optional[GoldPriceResult] = None
        self.current_raise_pct: Optional[float] = None
        self.current_ts: datetime = _now_in_timezone(DEFAULT_TZ)

    def load_data(self, *, reuse_fresh_seconds: int = 180) -> None:
        """加载历史记录与最新行情（工作流刚写入新鲜日志时直接复用，避免重复请求接口）。"""
        self.history = load_price_history()
        now = _now_in_timezone(DEFAULT_TZ)

        if self.history:
            latest = self.history[-1]
            age_seconds = (now - latest.timestamp).total_seconds()
            if 0 <= age_seconds <= reuse_fresh_seconds:
                self.current = GoldPriceResult(
                    gold_code=os.getenv("GOLD_CODE", "CZB-JCJ"),
                    name="浙商银行积存金",
                    last_price=latest.price,
                    raise_value=0.0,
                    raise_percent=0.0,
                    trade_datetime=latest.timestamp.strftime("%Y-%m-%d %H:%M:%S"),
                    raw={},
                )
                self.current_raise_pct = latest.raise_percent
                self.current_ts = latest.timestamp
                return

        try:
            self.current = fetch_gold_price()
            self.current_raise_pct = _as_percent(self.current.raise_percent)
            self.current_ts = now
        except Exception as e:
            print(f"[error] 获取当前金价失败: {e}")
            self.current = None
            self.current_raise_pct = None

    def _combined_records(self) -> List[PriceRecord]:
        records = list(self.history)
        if self.current and self.current.last_price > 0:
            records.append(
                PriceRecord(
                    timestamp=self.current_ts,
                    price=float(self.current.last_price),
                    raise_percent=float(self.current_raise_pct or 0.0),
                )
            )
        records.sort(key=lambda r: r.timestamp)
        return deduplicate_records(records)

    def _compute_market_context(self) -> Dict[str, Any]:
        """计算统一的市场上下文（技术指标只在真实数据充足时产出，不合成假数据）。"""
        assert self.current is not None
        price = float(self.current.last_price)
        raise_pct = float(self.current_raise_pct if self.current_raise_pct is not None else _as_percent(self.current.raise_percent))
        records = self._combined_records()

        daily_pairs = extract_daily_closes(records)
        daily_prices = [p for _, p in daily_pairs]

        today_date = self.current_ts.date()
        today_records = [r for r in records if r.timestamp.date() == today_date]
        session_records = extract_continuous_session(records, max_gap_hours=3.0)
        session_prices = [r.price for r in session_records]

        # 技术指标优先采用连续交易时段；若点数不足但日线天数够，则用日线作为周期基准
        rsi: Optional[float] = None
        rsi_source = ""
        if len(session_prices) >= self.config.rsi_period + 1:
            rsi = calculate_rsi(session_prices, self.config.rsi_period)
            rsi_source = f"连续分时({len(session_prices)}点)"
        elif len(daily_prices) >= self.config.rsi_period + 1:
            rsi = calculate_rsi(daily_prices, self.config.rsi_period)
            rsi_source = f"日线({len(daily_prices)}天)"

        bb: Optional[Dict[str, float]] = None
        bb_source = ""
        if len(session_prices) >= self.config.bollinger_period:
            bb = calculate_bollinger_bands(session_prices, self.config.bollinger_period, self.config.bollinger_std)
            bb_source = f"连续分时({len(session_prices)}点)"
        elif len(daily_prices) >= self.config.bollinger_period:
            bb = calculate_bollinger_bands(daily_prices, self.config.bollinger_period, self.config.bollinger_std)
            bb_source = f"日线({len(daily_prices)}天)"

        # 近 N 日高点回撤 & 分位（按真实日历窗口过滤，避免停机前的陈旧价格干扰）
        cutoff_date = today_date - timedelta(days=self.config.lookback_days + 4)
        window_prices = [p for d, p in daily_pairs if d >= cutoff_date] or [price]
        recent_high = max(window_prices)
        recent_low = min(window_prices)
        pullback_pct = (recent_high - price) / recent_high * 100.0 if recent_high > 0 else 0.0

        quantile_pct: Optional[float] = None
        if len(window_prices) >= 3 and recent_high > recent_low:
            quantile_pct = (price - recent_low) / (recent_high - recent_low) * 100.0

        # 日均线（仅计算已有足够天数的周期）
        daily_mas: Dict[int, float] = {}
        for p in self.config.daily_ma_periods:
            ma_val = calculate_ma(daily_prices, p)
            if ma_val is not None:
                daily_mas[p] = ma_val

        stabilization = check_intraday_stabilization(today_records)

        return {
            "price": price,
            "raise_pct": raise_pct,
            "daily_days": len(daily_prices),
            "daily_prices": daily_prices,
            "recent_high": recent_high,
            "recent_low": recent_low,
            "pullback_pct": pullback_pct,
            "quantile_pct": quantile_pct,
            "daily_mas": daily_mas,
            "rsi": rsi,
            "rsi_source": rsi_source,
            "bb": bb,
            "bb_source": bb_source,
            "stabilization": stabilization,
        }

    # -------------------- 空仓模式：大跌评估与买点建议 --------------------
    def _evaluate_empty_mode(self, ctx: Dict[str, Any]) -> Dict[str, Any]:
        price = ctx["price"]
        raise_pct = ctx["raise_pct"]
        pullback_pct = ctx["pullback_pct"]
        target = self.config.target_price

        # 第一层：大跌 / 低位门控（没大跌也不在低位时，直接观望）
        big_drop_hit = raise_pct <= self.config.big_drop_pct
        pullback_hit = ctx["daily_days"] >= 2 and pullback_pct >= self.config.pullback_threshold
        target_hit = target is not None and price <= target
        gate_passed = big_drop_hit or pullback_hit or target_hit

        gate_reasons: List[str] = []
        if big_drop_hit:
            gate_reasons.append(f"今日跌幅 {raise_pct:+.2f}% ≤ {self.config.big_drop_pct:.1f}%")
        if pullback_hit:
            gate_reasons.append(f"较近{ctx['daily_days']}日高点 {ctx['recent_high']:.2f} 回撤 {pullback_pct:.2f}%")
        if target_hit and target is not None:
            gate_reasons.append(f"跌破心理目标价 {target:.2f}")

        # 组装有效指标（只评估当前数据充足的指标，冷启动阶段不虚拉分母）
        results: List[StrategyResult] = []

        # 1) 单日跌幅力度（weight 2.0）
        if raise_pct <= self.config.severe_drop_pct:
            results.append(StrategyResult("单日跌幅", Signal.STRONG_BUY, f"单日暴跌 {raise_pct:+.2f}%（≤ {self.config.severe_drop_pct:.1f}%）", 2.0))
        elif raise_pct <= self.config.big_drop_pct:
            results.append(StrategyResult("单日跌幅", Signal.BUY, f"今日大跌 {raise_pct:+.2f}%（≤ {self.config.big_drop_pct:.1f}%）", 2.0))
        elif raise_pct < 0:
            results.append(StrategyResult("单日跌幅", Signal.HOLD, f"今日微跌 {raise_pct:+.2f}%，尚未达到大跌门槛", 2.0))
        else:
            results.append(StrategyResult("单日跌幅", Signal.AVOID, f"今日上涨 {raise_pct:+.2f}%，不追高", 2.0))

        # 2) 近 N 日高点回撤（weight 1.5，至少 2 天记录）
        if ctx["daily_days"] >= 2:
            if pullback_pct >= self.config.pullback_threshold * 2:
                results.append(StrategyResult("波段回调", Signal.STRONG_BUY, f"较近{ctx['daily_days']}日高点 {ctx['recent_high']:.2f} 深度回撤 {pullback_pct:.2f}%", 1.5))
            elif pullback_pct >= self.config.pullback_threshold:
                results.append(StrategyResult("波段回调", Signal.BUY, f"较近{ctx['daily_days']}日高点 {ctx['recent_high']:.2f} 回撤 {pullback_pct:.2f}%", 1.5))
            else:
                results.append(StrategyResult("波段回调", Signal.HOLD, f"距近期高点 {ctx['recent_high']:.2f} 回撤 {pullback_pct:.2f}%，幅度有限", 1.5))

        # 3) 日均线偏离（weight 1.0，仅统计已满足周期的均线）
        daily_mas: Dict[int, float] = ctx["daily_mas"]
        if daily_mas:
            below = sum(1 for v in daily_mas.values() if price < v)
            ma_str = ", ".join(f"MA{k}={v:.2f}" for k, v in sorted(daily_mas.items()))
            if below == len(daily_mas):
                results.append(StrategyResult("日均线位置", Signal.STRONG_BUY, f"低于全部已生成日均线（{ma_str}）", 1.0))
            elif below >= len(daily_mas) / 2:
                results.append(StrategyResult("日均线位置", Signal.BUY, f"低于部分日均线（{ma_str}）", 1.0))
            else:
                results.append(StrategyResult("日均线位置", Signal.AVOID, f"仍位于均线之上（{ma_str}）", 1.0))

        # 4) 合并超卖技术面：RSI 与布林带（weight 1.5，避免重复堆叠）
        rsi = ctx["rsi"]
        bb = ctx["bb"]
        if rsi is not None or bb is not None:
            bb_pos = None
            if bb is not None and bb["upper"] > bb["lower"]:
                bb_pos = (price - bb["lower"]) / (bb["upper"] - bb["lower"])

            oversold_strong = (rsi is not None and rsi <= 30.0) or (bb is not None and price <= bb["lower"])
            oversold_mild = (rsi is not None and rsi <= self.config.rsi_oversold) or (bb_pos is not None and bb_pos <= 0.25)
            overbought = (rsi is not None and rsi >= self.config.rsi_overbought) or (bb_pos is not None and bb_pos >= 0.8)

            parts = []
            if rsi is not None:
                parts.append(f"RSI={rsi:.1f}[{ctx['rsi_source']}]")
            if bb is not None:
                parts.append(f"布林下轨={bb['lower']:.2f}[{ctx['bb_source']}]")
            desc = "，".join(parts)

            if oversold_strong:
                results.append(StrategyResult("超卖共振(RSI/布林)", Signal.STRONG_BUY, f"技术面明显超卖（{desc}）", 1.5))
            elif oversold_mild:
                results.append(StrategyResult("超卖共振(RSI/布林)", Signal.BUY, f"接近超卖区间（{desc}）", 1.5))
            elif overbought:
                results.append(StrategyResult("超卖共振(RSI/布林)", Signal.AVOID, f"处于偏高/超买区间（{desc}）", 1.5))
            else:
                results.append(StrategyResult("超卖共振(RSI/布林)", Signal.HOLD, f"技术指标中性（{desc}）", 1.5))

        # 5) 历史低分位或心理目标价（weight 1.5）
        q_pct = ctx["quantile_pct"]
        if target is not None:
            if price <= target:
                results.append(StrategyResult("目标买点", Signal.STRONG_BUY, f"当前 {price:.2f} ≤ 目标买价 {target:.2f}", 1.5))
            elif (price - target) / target * 100 <= 1.0:
                results.append(StrategyResult("目标买点", Signal.BUY, f"接近目标买价 {target:.2f}", 1.5))
            else:
                results.append(StrategyResult("目标买点", Signal.HOLD, f"仍高于目标买价 {target:.2f}", 1.5))
        elif q_pct is not None:
            if q_pct <= self.config.quantile_low_pct:
                results.append(StrategyResult("近期价格分位", Signal.STRONG_BUY if q_pct <= 10 else Signal.BUY, f"处于近{ctx['daily_days']}日 {q_pct:.0f}% 低分位区间", 1.5))
            elif q_pct >= 80:
                results.append(StrategyResult("近期价格分位", Signal.AVOID, f"处于近{ctx['daily_days']}日 {q_pct:.0f}% 高分位", 1.5))
            else:
                results.append(StrategyResult("近期价格分位", Signal.HOLD, f"处于近{ctx['daily_days']}日 {q_pct:.0f}% 分位", 1.5))

        # 动态分母：只计入真正参与了计算的策略权重
        score_map = {Signal.STRONG_BUY: 2.0, Signal.BUY: 1.0, Signal.HOLD: 0.0, Signal.AVOID: -1.0}
        raw_score = sum(score_map[r.signal] * r.weight for r in results)
        max_score = sum(2.0 * r.weight for r in results) or 1.0
        score_100 = max(0, min(100, int(round((raw_score + max_score) / (2.0 * max_score) * 100.0))))

        stab = ctx["stabilization"]
        if not gate_passed:
            overall = Signal.HOLD
            advice = (
                f"当前未触发大跌或低位门槛（需今日跌 ≤ {self.config.big_drop_pct:.1f}% "
                f"或近{self.config.lookback_days}日回撤 ≥ {self.config.pullback_threshold:.1f}%），继续观望。"
            )
        elif score_100 >= 70 and (stab["stabilized"] or raise_pct <= self.config.severe_drop_pct or target_hit):
            overall = Signal.STRONG_BUY
            advice = (
                f"满足大跌/低位条件（{'；'.join(gate_reasons)}），综合评分 {score_100}/100，"
                f"且{stab['reason']}，建议可买入。"
            )
        elif score_100 >= 55:
            overall = Signal.BUY
            if stab["stabilized"]:
                advice = f"满足大跌条件（{'；'.join(gate_reasons)}），评分 {score_100}/100，可考虑轻仓试探买入。"
            else:
                advice = (
                    f"已触发大跌预警（{'；'.join(gate_reasons)}），评分 {score_100}/100，"
                    f"但{stab['reason']}——建议先分批小额或等待止跌信号，勿一把接飞刀。"
                )
        else:
            overall = Signal.HOLD
            advice = f"虽满足局部条件（{'；'.join(gate_reasons)}），但综合评分仅 {score_100}/100，暂不急于买入。"

        return {
            "mode": "EMPTY",
            "gate_passed": gate_passed,
            "gate_reasons": gate_reasons,
            "strategies": results,
            "score_100": score_100,
            "raw_score": raw_score,
            "max_score": max_score,
            "overall_signal": overall,
            "advice": advice,
        }

    # -------------------- 持仓模式：推荐卖出点与补仓点 --------------------
    def _evaluate_holding_mode(self, ctx: Dict[str, Any], *, persist_state: bool = True) -> Dict[str, Any]:
        cost = float(self.config.actual_cost)
        price = ctx["price"]
        raise_pct = ctx["raise_pct"]
        diff_pct = (price - cost) / cost * 100.0
        diff_yuan = price - cost
        stab = ctx["stabilization"]

        # 维护持仓期间最高价（用于移动止盈）
        state = self._load_notify_state()
        holding = state.get("holding_tracker")
        if not isinstance(holding, dict) or abs(float(holding.get("cost", 0.0)) - cost) > 1e-4:
            peak_price = max(cost, price)
            holding = {
                "cost": cost,
                "peak_price": peak_price,
                "peak_at": self.current_ts.isoformat(sep=" ", timespec="seconds"),
            }
        else:
            prev_peak = float(holding.get("peak_price", cost))
            peak_price = max(prev_peak, price)
            if peak_price > prev_peak:
                holding["peak_at"] = self.current_ts.isoformat(sep=" ", timespec="seconds")
            holding["peak_price"] = peak_price

        state["holding_tracker"] = holding
        if persist_state:
            self._save_notify_state(state)

        peak_gain_pct = (peak_price - cost) / cost * 100.0
        drawdown_from_peak_pct = (peak_price - price) / peak_price * 100.0 if peak_price > 0 else 0.0

        # 关键操作点位参考价
        levels = {
            "take_profit_start": cost * (1.0 + self.config.take_profit_start_pct / 100.0),
            "trailing_activate": cost * (1.0 + self.config.trailing_activate_pct / 100.0),
            "trailing_stop": peak_price * (1.0 - self.config.trailing_drawdown_pct / 100.0),
            "hard_take_profit": cost * (1.0 + self.config.hard_take_profit_pct / 100.0),
            "add_1": cost * (1.0 - self.config.average_down_pct_1 / 100.0),
            "add_2": cost * (1.0 - self.config.average_down_pct_2 / 100.0),
            "stop_loss": cost * (1.0 - self.config.stop_loss_pct / 100.0),
        }

        rsi = ctx["rsi"]
        bb = ctx["bb"]
        overbought = (
            raise_pct >= 1.2
            or (rsi is not None and rsi >= self.config.rsi_overbought)
            or (bb is not None and price >= bb["upper"])
        )
        oversold_or_big_drop = (
            raise_pct <= self.config.big_drop_pct
            or (rsi is not None and rsi <= self.config.rsi_oversold)
            or (bb is not None and price <= bb["lower"])
        )

        # 优先级决策：移动止盈 > 硬止盈/超买止盈 > 风控止损 > 补仓点 > 观望
        add_tier = 0
        if peak_gain_pct >= self.config.trailing_activate_pct and drawdown_from_peak_pct >= self.config.trailing_drawdown_pct and diff_pct > 0:
            signal = PositionSignal.SELL_TRAILING
            reason = (
                f"持仓最高曾涨至 {peak_price:.2f}（浮盈 {peak_gain_pct:+.2f}%），"
                f"当前已从高点回撤 {drawdown_from_peak_pct:.2f}% 至 {price:.2f}（当前浮盈 {diff_pct:+.2f}%），"
                "触发移动止盈卖出点，建议及时落袋为安。"
            )
        elif diff_pct >= self.config.hard_take_profit_pct:
            signal = PositionSignal.SELL_TARGET
            reason = (
                f"当前价 {price:.2f} 较买入价 {cost:.2f} 浮盈 {diff_pct:+.2f}%（≥ {self.config.hard_take_profit_pct:.1f}%），"
                "已达高收益卖出点，建议大幅止盈或全部卖出。"
            )
        elif diff_pct >= self.config.take_profit_start_pct and overbought:
            signal = PositionSignal.SELL_TARGET
            reason = (
                f"当前浮盈 {diff_pct:+.2f}%（≥ {self.config.take_profit_start_pct:.1f}%）且短线偏热/超买，"
                "推荐分批卖出点：可先卖出 1/3~1/2 仓位锁定利润，余仓交给移动止盈。"
            )
        elif diff_pct <= -self.config.stop_loss_pct:
            signal = PositionSignal.STOP_LOSS
            reason = (
                f"当前价 {price:.2f} 较买入价 {cost:.2f} 浮亏 {diff_pct:+.2f}%，"
                f"已触发风控止损线（-{self.config.stop_loss_pct:.1f}%），请评估是否止损减仓。"
            )
        elif diff_pct <= -self.config.average_down_pct_2 and (oversold_or_big_drop or stab["stabilized"]):
            signal = PositionSignal.ADD_POSITION
            add_tier = 2
            reason = (
                f"当前价 {price:.2f} 低于买入价 {abs(diff_pct):.2f}%（已触及第二补仓点 {levels['add_2']:.2f}），"
                f"建议重点补仓摊薄成本（{stab['reason']}）。"
            )
        elif diff_pct <= -self.config.average_down_pct_1 and (oversold_or_big_drop or stab["stabilized"]):
            signal = PositionSignal.ADD_POSITION
            add_tier = 1
            reason = (
                f"当前价 {price:.2f} 低于买入价 {abs(diff_pct):.2f}%（触及第一补仓点 {levels['add_1']:.2f}），"
                f"且出现回调/超卖信号（{stab['reason']}），可小额分批补仓。"
            )
        else:
            signal = PositionSignal.HOLD
            reason = (
                f"当前浮盈亏 {diff_pct:+.2f}%（{diff_yuan:+.2f} 元/克），处于正常波动区间。"
                f"第一补仓参考 {levels['add_1']:.2f}，分批止盈参考 {levels['take_profit_start']:.2f}。"
            )

        return {
            "mode": "HOLDING",
            "cost": cost,
            "price": price,
            "diff_pct": diff_pct,
            "diff_yuan": diff_yuan,
            "peak_price": peak_price,
            "peak_gain_pct": peak_gain_pct,
            "drawdown_from_peak_pct": drawdown_from_peak_pct,
            "trailing_active": peak_gain_pct >= self.config.trailing_activate_pct,
            "levels": levels,
            "signal": signal,
            "add_tier": add_tier,
            "reason": reason,
        }

    def analyze(self, *, persist_state: bool = True) -> Dict[str, Any]:
        """执行完整分析（根据是否配置 GOLD_COST 自动进入空仓或持仓模式）。"""
        self.load_data()
        if not self.current:
            return {
                "mode": "HOLDING" if (self.config.actual_cost or 0) > 0 else "EMPTY",
                "current_price": None,
                "error": "无法获取当前金价",
            }

        ctx = self._compute_market_context()
        if self.config.actual_cost is not None and self.config.actual_cost > 0:
            decision = self._evaluate_holding_mode(ctx, persist_state=persist_state)
        else:
            # 若已清仓（GOLD_COST=None），清理旧的持仓追踪状态（dry-run 不落盘）
            if persist_state:
                state = self._load_notify_state()
                if "holding_tracker" in state:
                    state.pop("holding_tracker", None)
                    self._save_notify_state(state)
            decision = self._evaluate_empty_mode(ctx)

        return {
            "current_price": ctx["price"],
            "raise_percent": ctx["raise_pct"],
            "trade_time": self.current.trade_datetime,
            "history_count": len(self.history),
            "context": ctx,
            **decision,
        }

    def print_report(self, *, persist_state: bool = True) -> Dict[str, Any]:
        result = self.analyze(persist_state=persist_state)
        print("\n" + "=" * 60)
        print("📊 金价决策分析报告")
        print("=" * 60)
        print(f"⏰ 分析时间: {self.current_ts.strftime('%Y-%m-%d %H:%M:%S')}")

        if result.get("current_price") is None:
            print("❌ 无法获取当前金价")
            return result

        ctx = result["context"]
        print(f"💰 当前金价: {result['current_price']:.2f} 元/克（今日 {result['raise_percent']:+.2f}%）")
        print(f"🕐 报价时间: {result['trade_time']}")
        print(f"📚 历史数据: {result['history_count']} 条真实采集（覆盖 {ctx['daily_days']} 个交易日）")
        print(f"🧭 分时状态: {ctx['stabilization']['reason']}")
        print("-" * 60)

        if result["mode"] == "EMPTY":
            print("📭 当前模式: 【空仓等大跌买点】")
            print(f"🚪 大跌/低位门控: {'✅ 通过' if result['gate_passed'] else '⏸️ 未触发'}")
            for r in result["strategies"]:
                print(f"  {r.signal.value} {r.name}: {r.reason}")
            print("-" * 60)
            print(f"📊 综合评分: {result['score_100']}/100 | 结论: {result['overall_signal'].value}")
            print(f"💡 操作建议: {result['advice']}")
        else:
            lv = result["levels"]
            print("📈 当前模式: 【已持仓 · 卖出点/补仓点推荐】")
            print(f"  买入成本: {result['cost']:.2f} 元/克 | 当前浮动盈亏: {result['diff_pct']:+.2f}% ({result['diff_yuan']:+.2f} 元/克)")
            print(f"  持仓期最高: {result['peak_price']:.2f} 元/克 ({result['peak_gain_pct']:+.2f}%) | 较最高回撤: {result['drawdown_from_peak_pct']:.2f}%")
            print(f"  卖出参考: 分批止盈 {lv['take_profit_start']:.2f} | 移动止盈激活 {lv['trailing_activate']:.2f} (当前回撤止盈线 {lv['trailing_stop']:.2f}) | 硬止盈 {lv['hard_take_profit']:.2f}")
            print(f"  补仓/风控: 第一补仓 {lv['add_1']:.2f} | 第二补仓 {lv['add_2']:.2f} | 风控止损 {lv['stop_loss']:.2f}")
            print("-" * 60)
            print(f"🎯 当前信号: {result['signal'].value}")
            print(f"💡 操作建议: {result['reason']}")

        print("=" * 60)
        return result

    # -------------------- 统一状态读写与防刷屏控制 --------------------
    def _load_notify_state(self) -> Dict[str, Any]:
        if not NOTIFY_STATE_PATH.exists():
            return {}
        try:
            with NOTIFY_STATE_PATH.open("r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save_notify_state(self, state: Dict[str, Any]) -> None:
        NOTIFY_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = NOTIFY_STATE_PATH.with_suffix(".json.tmp")
        with tmp_path.open("w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
        tmp_path.replace(NOTIFY_STATE_PATH)

    def _pass_rate_limit(self, *, mode_key: str, signal_name: str, price: float, upgrade_signals: Tuple[str, ...] = ()) -> bool:
        """统一防刷屏：每日上限 + 同信号冷却期 + 价格显着变化（除非信号升级）。"""
        state = self._load_notify_state()
        bucket = state.get(mode_key)
        if not isinstance(bucket, dict):
            return True

        now = self.current_ts
        today_str = now.date().isoformat()
        if bucket.get("notify_date") == today_str and int(bucket.get("notify_count_today", 0)) >= self.config.daily_max:
            print(f"[info] [{mode_key}] 今日已发 {bucket['notify_count_today']} 次提醒，达上限 {self.config.daily_max}，跳过")
            return False

        last_sig = bucket.get("last_signal")
        is_upgraded = last_sig != signal_name and signal_name in upgrade_signals

        last_at_str = bucket.get("last_notified_at")
        if isinstance(last_at_str, str) and last_at_str.strip() and not is_upgraded:
            try:
                last_dt = _normalize_tz(datetime.fromisoformat(last_at_str.strip()))
                elapsed = now - last_dt
                cooldown = timedelta(hours=self.config.cooldown_hours)
                if elapsed < cooldown:
                    rem = (cooldown - elapsed).total_seconds() / 60
                    print(f"[info] [{mode_key}] 距上次相同提醒仅 {elapsed.total_seconds()/60:.0f} 分钟，冷却剩余 {rem:.0f} 分钟，跳过")
                    return False
            except Exception:
                pass

        last_price = bucket.get("last_notified_price")
        if last_sig == signal_name and last_price is not None:
            try:
                last_p = float(last_price)
                if last_p > 0:
                    move_pct = abs(price - last_p) / last_p * 100.0
                    # 空仓买入要求价格继续更低；其他信号要求变动超过 step_pct
                    if mode_key == "empty_notify":
                        drop_from_last = (last_p - price) / last_p * 100.0
                        if drop_from_last < self.config.step_pct:
                            print(f"[info] [空仓提醒] 当前价 {price:.2f} 未比上次提醒价 {last_p:.2f} 继续下跌 ≥ {self.config.step_pct}%，跳过")
                            return False
                    elif move_pct < self.config.step_pct:
                        print(f"[info] [{mode_key}] 价格波动仅 {move_pct:.2f}%（< {self.config.step_pct}%），跳过重复提醒")
                        return False
            except Exception:
                pass

        return True

    def _record_notify_sent(self, *, mode_key: str, signal_name: str, price: float) -> None:
        now = self.current_ts
        today_str = now.date().isoformat()
        state = self._load_notify_state()
        bucket = state.get(mode_key)
        if not isinstance(bucket, dict):
            bucket = {}
        count = int(bucket.get("notify_count_today", 0)) + 1 if bucket.get("notify_date") == today_str else 1
        bucket.update({
            "last_signal": signal_name,
            "last_notified_price": float(price),
            "last_notified_at": now.isoformat(sep=" ", timespec="seconds"),
            "notify_date": today_str,
            "notify_count_today": count,
        })
        state[mode_key] = bucket
        self._save_notify_state(state)

    def _build_empty_email_html(self, result: Dict[str, Any]) -> str:
        score = result["score_100"]
        price = result["current_price"]
        raise_pct = result["raise_percent"]
        overall = result["overall_signal"]
        ctx = result["context"]
        stab = ctx["stabilization"]

        is_strong = overall == Signal.STRONG_BUY
        theme_color = "#10b981" if is_strong else "#f59e0b"
        banner_bg = "linear-gradient(135deg,#059669,#10b981)" if is_strong else "linear-gradient(135deg,#d97706,#f59e0b)"
        title_text = "🟢 大跌买点已确认 · 建议买入" if is_strong else "🟡 大跌预警 · 关注分批或等企稳"

        rows = ""
        badge_map = {
            Signal.STRONG_BUY: ("🟢 强买", "#059669", "#ecfdf5"),
            Signal.BUY: ("🟡 买入", "#d97706", "#fffbeb"),
            Signal.HOLD: ("⚪ 观望", "#6b7280", "#f9fafb"),
            Signal.AVOID: ("🔴 暂缓", "#dc2626", "#fef2f2"),
        }
        for s in result["strategies"]:
            label, c, bg = badge_map[s.signal]
            rows += (
                f"<tr><td style='padding:10px 12px;border-bottom:1px solid #f1f5f9;font-weight:600;'>{s.name}</td>"
                f"<td style='padding:10px 12px;border-bottom:1px solid #f1f5f9;text-align:center;'>"
                f"<span style='padding:3px 10px;border-radius:12px;background:{bg};color:{c};font-size:12px;font-weight:600;'>{label}</span></td>"
                f"<td style='padding:10px 12px;border-bottom:1px solid #f1f5f9;color:#475569;font-size:13px;'>{s.reason}</td></tr>"
            )

        return f"""
<html><body style="margin:0;padding:0;background:#f1f5f9;font-family:'Segoe UI','PingFang SC','Microsoft YaHei',sans-serif;">
<table width="100%" cellpadding="0" cellspacing="0" style="padding:24px 0;"><tr><td align="center">
<table width="620" cellpadding="0" cellspacing="0" style="background:#fff;border-radius:14px;overflow:hidden;box-shadow:0 4px 20px rgba(0,0,0,0.08);">
  <tr><td style="background:{banner_bg};padding:26px 32px;text-align:center;color:#fff;">
    <h1 style="margin:0;font-size:21px;">{title_text}</h1>
    <p style="margin:8px 0 0;font-size:13px;opacity:0.9;">{self.current_ts.strftime('%Y-%m-%d %H:%M:%S')} · 浙商银行积存金 (CZB-JCJ)</p>
  </td></tr>
  <tr><td style="padding:24px 32px;">
    <table width="100%" cellpadding="0" cellspacing="0" style="background:#f8fafc;border-radius:10px;padding:16px;">
      <tr>
        <td width="34%" style="text-align:center;"><div style="font-size:12px;color:#64748b;">当前金价</div><div style="font-size:26px;font-weight:800;color:#0f172a;">¥{price:.2f}</div></td>
        <td width="33%" style="text-align:center;border-left:1px solid #e2e8f0;border-right:1px solid #e2e8f0;"><div style="font-size:12px;color:#64748b;">今日涨跌</div><div style="font-size:22px;font-weight:700;color:#dc2626;">{raise_pct:+.2f}%</div></td>
        <td width="33%" style="text-align:center;"><div style="font-size:12px;color:#64748b;">量化评分</div><div style="font-size:24px;font-weight:800;color:{theme_color};">{score}/100</div></td>
      </tr>
    </table>
    <div style="margin-top:16px;padding:14px 16px;border-radius:10px;background:#f8fafc;border-left:4px solid {theme_color};font-size:14px;color:#1e293b;line-height:1.6;">
      <strong>操作建议：</strong>{result['advice']}<br/>
      <strong>分时形态：</strong>{stab['reason']}
    </div>
    <h3 style="margin:20px 0 10px;font-size:14px;color:#334155;">各维度评估</h3>
    <table width="100%" cellpadding="0" cellspacing="0" style="border-collapse:collapse;">{rows}</table>
    <p style="margin:18px 0 0;font-size:12px;color:#64748b;">提示：若你按此信号买入，请在 GitHub Secret 或 <code>buy_strategy.py</code> 中填入 <code>GOLD_COST</code>，之后将自动切换为「卖出点 / 补仓点」追踪模式。</p>
  </td></tr>
</table></td></tr></table></body></html>"""

    def _build_holding_email_html(self, result: Dict[str, Any]) -> str:
        sig: PositionSignal = result["signal"]
        price = result["price"]
        cost = result["cost"]
        diff_pct = result["diff_pct"]
        diff_yuan = result["diff_yuan"]
        peak = result["peak_price"]
        lv = result["levels"]

        style_map = {
            PositionSignal.SELL_TRAILING: ("linear-gradient(135deg,#059669,#10b981)", "#10b981", "💰 触发移动止盈卖出点"),
            PositionSignal.SELL_TARGET: ("linear-gradient(135deg,#059669,#10b981)", "#10b981", "🎯 达到止盈卖出点"),
            PositionSignal.ADD_POSITION: ("linear-gradient(135deg,#d97706,#f59e0b)", "#f59e0b", "📉 达到推荐补仓点"),
            PositionSignal.STOP_LOSS: ("linear-gradient(135deg,#dc2626,#ef4444)", "#ef4444", "🚨 触发风控止损线"),
        }
        banner_bg, accent, title = style_map.get(sig, ("linear-gradient(135deg,#334155,#475569)", "#475569", sig.value))
        pnl_color = "#10b981" if diff_pct >= 0 else "#dc2626"

        return f"""
<html><body style="margin:0;padding:0;background:#f1f5f9;font-family:'Segoe UI','PingFang SC','Microsoft YaHei',sans-serif;">
<table width="100%" cellpadding="0" cellspacing="0" style="padding:24px 0;"><tr><td align="center">
<table width="620" cellpadding="0" cellspacing="0" style="background:#fff;border-radius:14px;overflow:hidden;box-shadow:0 4px 20px rgba(0,0,0,0.08);">
  <tr><td style="background:{banner_bg};padding:26px 32px;text-align:center;color:#fff;">
    <h1 style="margin:0;font-size:21px;">{title}</h1>
    <p style="margin:8px 0 0;font-size:13px;opacity:0.9;">{self.current_ts.strftime('%Y-%m-%d %H:%M:%S')} · 持仓卖出/补仓追踪</p>
  </td></tr>
  <tr><td style="padding:24px 32px;">
    <table width="100%" cellpadding="0" cellspacing="0" style="background:#f8fafc;border-radius:10px;padding:16px;">
      <tr>
        <td width="25%" style="text-align:center;"><div style="font-size:12px;color:#64748b;">买入价</div><div style="font-size:20px;font-weight:800;">¥{cost:.2f}</div></td>
        <td width="25%" style="text-align:center;"><div style="font-size:12px;color:#64748b;">当前价</div><div style="font-size:20px;font-weight:800;">¥{price:.2f}</div></td>
        <td width="25%" style="text-align:center;"><div style="font-size:12px;color:#64748b;">持仓最高</div><div style="font-size:20px;font-weight:700;color:#475569;">¥{peak:.2f}</div></td>
        <td width="25%" style="text-align:center;"><div style="font-size:12px;color:#64748b;">浮动盈亏</div><div style="font-size:20px;font-weight:800;color:{pnl_color};">{diff_pct:+.2f}%</div><div style="font-size:11px;color:{pnl_color};">{diff_yuan:+.2f}元/克</div></td>
      </tr>
    </table>
    <div style="margin-top:16px;padding:14px 16px;border-radius:10px;background:#f8fafc;border-left:4px solid {accent};font-size:14px;color:#1e293b;line-height:1.6;">
      {result['reason']}
    </div>
    <h3 style="margin:20px 0 10px;font-size:14px;color:#334155;">关键操作点位参考</h3>
    <table width="100%" cellpadding="8" cellspacing="0" style="border-collapse:collapse;font-size:13px;color:#334155;">
      <tr style="background:#f8fafc;"><th align="left">参考动作</th><th align="right">参考价格</th><th align="left">触发说明</th></tr>
      <tr><td>分批止盈点</td><td align="right"><b>¥{lv['take_profit_start']:.2f}</b></td><td>浮盈 +{self.config.take_profit_start_pct:.1f}% 且短线超买</td></tr>
      <tr><td>移动止盈线</td><td align="right"><b>¥{lv['trailing_stop']:.2f}</b></td><td>浮盈曾超 +{self.config.trailing_activate_pct:.1f}% 后自高点回撤 {self.config.trailing_drawdown_pct:.1f}%</td></tr>
      <tr><td>高收益止盈</td><td align="right"><b>¥{lv['hard_take_profit']:.2f}</b></td><td>浮盈达到 +{self.config.hard_take_profit_pct:.1f}%</td></tr>
      <tr><td>第一补仓点</td><td align="right"><b>¥{lv['add_1']:.2f}</b></td><td>低于买入价 {self.config.average_down_pct_1:.1f}% 且出现超卖/企稳</td></tr>
      <tr><td>第二补仓点</td><td align="right"><b>¥{lv['add_2']:.2f}</b></td><td>低于买入价 {self.config.average_down_pct_2:.1f}% 且出现超卖/企稳</td></tr>
      <tr><td>风控止损线</td><td align="right"><b>¥{lv['stop_loss']:.2f}</b></td><td>浮亏达 -{self.config.stop_loss_pct:.1f}%</td></tr>
    </table>
    <p style="margin:18px 0 0;font-size:12px;color:#64748b;">提示：加仓后请更新你的平均成本 <code>GOLD_COST</code>；全部卖出后请清空 <code>GOLD_COST</code> 恢复空仓等大跌模式。</p>
  </td></tr>
</table></td></tr></table></body></html>"""

    def dispatch_notification(self, result: Dict[str, Any]) -> bool:
        """统一邮件通知出口（仅在有明确买点 / 卖出点 / 补仓点 / 止损点时触发）。"""
        if not _env_bool("ENABLE_EMAIL_NOTIFICATION", ENABLE_EMAIL_NOTIFICATION):
            print("[info] 邮件通知已关闭，跳过发送。")
            return False

        if result.get("current_price") is None:
            return False

        email_to = os.getenv("EMAIL_TO", "").strip()
        if not email_to:
            print("[warn] EMAIL_TO 为空，跳过发送")
            return False

        price = float(result["current_price"])

        if result["mode"] == "EMPTY":
            overall: Signal = result["overall_signal"]
            if overall not in (Signal.STRONG_BUY, Signal.BUY):
                return False
            sig_name = overall.name
            if not self._pass_rate_limit(
                mode_key="empty_notify",
                signal_name=sig_name,
                price=price,
                upgrade_signals=("STRONG_BUY",),
            ):
                return False

            score = result["score_100"]
            if overall == Signal.STRONG_BUY:
                subject = f"🟢 大跌买点确认！评分 {score}/100 | 金价 {price:.2f} 元/克"
            else:
                subject = f"🟡 大跌预警（待企稳）评分 {score}/100 | 金价 {price:.2f} 元/克"
            html = self._build_empty_email_html(result)
            if send_resend_email(subject, html, email_to):
                self._record_notify_sent(mode_key="empty_notify", signal_name=sig_name, price=price)
                return True
            return False

        # HOLDING mode
        pos_sig: PositionSignal = result["signal"]
        if pos_sig == PositionSignal.HOLD:
            return False

        sig_name = f"ADD_POSITION_{result.get('add_tier', 1)}" if pos_sig == PositionSignal.ADD_POSITION else pos_sig.name
        if not self._pass_rate_limit(
            mode_key="holding_notify",
            signal_name=sig_name,
            price=price,
            upgrade_signals=("SELL_TRAILING", "SELL_TARGET", "STOP_LOSS", "ADD_POSITION_2"),
        ):
            return False

        diff_pct = result["diff_pct"]
        cost = result["cost"]
        subject_prefix = {
            PositionSignal.SELL_TRAILING: "💰 移动止盈卖出点",
            PositionSignal.SELL_TARGET: "🎯 止盈卖出点",
            PositionSignal.ADD_POSITION: "📉 推荐补仓点",
            PositionSignal.STOP_LOSS: "🚨 风控止损警报",
        }[pos_sig]
        subject = f"{subject_prefix} | 盈亏 {diff_pct:+.2f}% | 金价 {price:.2f} vs 成本 {cost:.2f}"
        html = self._build_holding_email_html(result)
        if send_resend_email(subject, html, email_to):
            self._record_notify_sent(mode_key="holding_notify", signal_name=sig_name, price=price)
            return True
        return False


def main() -> int:
    if not ENABLE_GOLD_MONITOR:
        print("[info] 金价监控已关闭（monitor.py 中 ENABLE_GOLD_MONITOR = False），跳过策略分析。")
        return 0

    parser = argparse.ArgumentParser(description="金价买点/卖出/补仓策略分析")
    parser.add_argument("--target", type=float, help="设置心理目标买入价（元/克）")
    parser.add_argument("--cost", type=float, help="临时指定持仓买入成本价（元/克）")
    parser.add_argument("--save-config", action="store_true", help="保存配置到 strategy_config.json")
    parser.add_argument("--dry-run", action="store_true", help="仅分析打印，不发送邮件")
    args = parser.parse_args()

    config = BuyStrategyConfig.load()
    if args.target and args.target > 0:
        config.target_price = args.target
    if args.cost and args.cost > 0:
        config.actual_cost = args.cost
    if args.save_config:
        config.save()
        print(f"[info] 配置已保存到: {STRATEGY_CONFIG_PATH}")

    analyzer = BuyStrategyAnalyzer(config)
    result = analyzer.print_report(persist_state=not args.dry_run)
    if result.get("current_price") is None:
        return 1

    if not args.dry_run:
        analyzer.dispatch_notification(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
