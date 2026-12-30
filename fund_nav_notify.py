"""
基金净值周五播报（周六查询）
============================

每周六查询上周五「徽银理财“安盈”稳健最低持有30天理财产品」的单位净值，
计算其相对**周四**净值的涨跌额 / 涨跌幅，并结合持仓份额，
直接给出**周五当日收益（元）**，通过项目内已有的 Resend SMTP 路径发送邮件。

为什么在周六查
--------------
银行理财净值多为 T+1 披露，周五当晚通常查不到周五净值；周六查询可确保拿到
周五数据。工作流以周六为主触发，周日 / 周一仅作延迟补发兜底。

关于「相较周四」
----------------
对比基准固定取同一周的**周四**净值。若周四恰逢节假日无净值公布，则顺延至
周五之前最近的一个净值日，并在邮件中明确标注基准日期，避免歧义。

持仓配置（由你维护）
--------------------
在下方「配置区」填写 CURRENT_NAV（现在的单位净值）与 FUND_SHARES（现有份额），
两者均从 App 抄录，净值变动或加仓 / 赎回后更新即可。

两类净值各司其职，避免口径混淆：
- 周五 vs 周四涨跌、周五当日收益：仍由官网自动抓取的净值计算（自动化核心）；
- 当前市值：按你配置的 CURRENT_NAV × 份额计算，与 App 显示一致。

优先级：命令行 --nav / --shares > 环境变量或 GitHub Secrets > 配置区常量。

数据源：徽银理财官网新版公开净值接口（2026-12 改版后，与 lccs/cpjz/?cpcode=PNHY230387A 页面同源）
主接口：/eportalapply/portlet/product/prodYield/list?prodCd=...&current=N&size=100   （JSON，分页全量历史）
备接口：/eportalapply/portlet/product/prodYield/range?prodCd=...&type=1m             （JSON，近 1 个月完整日净值；勿用 all/3m，会被抽样到 30 点）

用法
----
    python fund_nav_notify.py                        # 正常运行（每周六由 Actions 触发）
    python fund_nav_notify.py --dry-run              # 只生成报告与预览，不发送邮件
    python fund_nav_notify.py --date 2026-10-30     # 指定目标周五（补发 / 测试）
    python fund_nav_notify.py --shares 100000 --nav 1.068775 --dry-run  # 临时试算
    python fund_nav_notify.py --force               # 忽略防重复记录，强制发送
    python fund_nav_notify.py --check               # 只检查净值是否已公布，不发邮件
"""
from __future__ import annotations

import argparse
import html as html_lib
import json
import os
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# 复用项目内同一套邮件发送路径：相同的 Resend SMTP 配置、相同的环境变量 / Secrets
# （send_resend_email 定义于 buy_strategy.py，__main__ 守卫保证导入时不会执行金价分析）
from buy_strategy import send_resend_email

# ================= 配置区 =================
FUND_CODE = "PNHY230387A"
CUST_TYPE = "03"
PRODUCT_NAME = '徽银理财“安盈”稳健最低持有30天理财产品'
DISPLAY_URL = f"https://www.hsbankwm.com/hsbankwm/lccs/cpjz/?cpcode={FUND_CODE}&custType={CUST_TYPE}"
HISTORY_URL = f"https://www.hsbankwm.com/hsbankwm/lccs/gdcpjz/?cpcode={FUND_CODE}"
NAV_LIST_API = "https://www.hsbankwm.com/eportalapply/portlet/product/prodYield/list"
NAV_RANGE_API = "https://www.hsbankwm.com/eportalapply/portlet/product/prodYield/range"
NAV_PAGE_SIZE = 100
NAV_MAX_PAGES = 20

# 固定 UTC+8：不依赖 Windows 系统 tzdata，本地与 Actions 均可直接运行
BEIJING_TZ = timezone(timedelta(hours=8), "Asia/Shanghai")
TIMEOUT_SECONDS = 20

# 基金净值播报独立开关，与金价监控开关（monitor.py 的 ENABLE_GOLD_MONITOR）互不干扰
ENABLE_FUND_NAV_NOTIFY = True

# ---- 持仓配置（由你维护：从 App 抄录，净值变动或加仓 / 赎回后更新） ----
CURRENT_NAV = 1.068775        # 现在的单位净值，用于计算市值
FUND_SHARES = 84838.37        # 现有的持有份额（份）
# 口径与优先级见模块顶部说明；公开仓库提交持仓数值会泄露信息，建议改用同名 Secrets。

# 颜色遵循 A 股 / 国内理财习惯：红涨绿跌
COLOR_UP = "#d92b2b"
COLOR_DOWN = "#0f9d58"
COLOR_FLAT = "#6b7280"

STATE_PATH = Path(__file__).with_name("fund_nav_state.json")
PREVIEW_PATH = Path(__file__).with_name("fund_nav_preview.html")
# =========================================

try:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass


@dataclass(frozen=True)
class NavPoint:
    """单个净值公布日"""
    day: date
    value: float


@dataclass(frozen=True)
class NavRow:
    """带日涨跌幅的净值行（用于邮件表格）"""
    day: date
    value: float
    change_pct: Optional[float]


@dataclass
class FridayReport:
    """一次周五播报的完整结果"""
    target_friday: date
    status: str                     # OK / SUBSTITUTE / PENDING / NO_DATA
    nav_date: Optional[date] = None
    nav_value: Optional[float] = None
    base_date: Optional[date] = None
    base_value: Optional[float] = None
    base_is_thursday: bool = True       # 基准是否确为周四（False 表示顺延到了最近净值日）
    change_value: Optional[float] = None
    change_pct: Optional[float] = None
    week_base_date: Optional[date] = None
    week_base_value: Optional[float] = None
    week_change_pct: Optional[float] = None
    note: str = ""
    recent: List[NavRow] = field(default_factory=list)
    week_rows: List[NavRow] = field(default_factory=list)


# --- 数据获取与清洗 ---

def _build_session() -> requests.Session:
    session = requests.Session()
    # 与 monitor.py 保持一致：默认忽略环境代理，避免本机 / CI 代理干扰
    session.trust_env = os.getenv("TRUST_ENV", "").strip().lower() in {"1", "true", "yes"}
    retry = Retry(
        total=2,
        connect=2,
        read=2,
        backoff_factor=0.8,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=("GET",),
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    session.headers.update({
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
        ),
        "Referer": DISPLAY_URL,
        "Accept": "application/json, text/plain, */*",
    })
    return session


def _get(session: requests.Session, url: str, *, params=None, timeout: int):
    """带 SSL 降级的 GET：默认校验证书；证书链异常时自动重试一次。

    部分本地环境缺少根证书会导致校验证书失败（该站点证书链不完整）。
    读取的是公开净值数据，降级仅影响证书校验、不影响数据内容，
    可通过 NAV_SKIP_SSL_VERIFY=1 显式关闭校验。
    """
    verify = os.getenv("NAV_SKIP_SSL_VERIFY", "0").strip().lower() not in {"1", "true", "yes"}
    try:
        return session.get(url, params=params, timeout=timeout, verify=verify)
    except requests.exceptions.SSLError:
        if not verify:
            raise
        print("[warn] SSL 证书校验失败，降级为不校验并重试一次（仅用于读取公开净值数据）")
        try:
            import urllib3
            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
        except Exception:
            pass
        return session.get(url, params=params, timeout=timeout, verify=False)


def _parse_nav_records(rows: List[dict], out: Dict[date, float]) -> Optional[date]:
    """解析新版净值接口记录（驼峰字段，兼容下划线），返回本批最早日期"""
    oldest: Optional[date] = None
    for item in rows:
        day_raw = item.get("valDt") or item.get("val_dt")
        val_raw = (
            item.get("orgnlUnitNav")
            or item.get("orgnl_unit_nav")
            or item.get("unitNav")
            or item.get("accmNav")
        )
        if not day_raw or val_raw in (None, "", "--"):
            continue
        try:
            day = date.fromisoformat(str(day_raw).strip()[:10])
            value = float(val_raw)
        except (ValueError, TypeError):
            continue
        if value <= 0:
            continue
        out.setdefault(day, value)
        if oldest is None or day < oldest:
            oldest = day
    return oldest


def _parse_api_payload(resp: requests.Response) -> dict:
    resp.raise_for_status()
    # 保留 utf-8-sig 兼容可能出现的 UTF-8 BOM
    payload = json.loads(resp.content.decode("utf-8-sig"))
    if payload.get("code") not in (200, 0, "200", "0", "1"):
        raise ValueError(
            f"接口返回异常 code={payload.get('code')} "
            f"msg={payload.get('msg') or payload.get('errorMsg') or ''}"
        )
    return payload


def _fetch_from_list_api(
    session: requests.Session,
    timeout: int,
    min_date: Optional[date] = None,
) -> Dict[date, float]:
    """主数据源：官网分页净值列表 JSON 接口（无抽样，按 valDt 倒序）"""
    out: Dict[date, float] = {}
    for page in range(1, NAV_MAX_PAGES + 1):
        resp = _get(
            session,
            NAV_LIST_API,
            params={"prodCd": FUND_CODE, "current": page, "size": NAV_PAGE_SIZE},
            timeout=timeout,
        )
        payload = _parse_api_payload(resp)
        data = payload.get("data") or {}
        rows = data.get("records") or []
        if not rows:
            break
        oldest = _parse_nav_records(rows, out)
        pages = int(data.get("pages") or 1)
        # 默认只拉第 1 页（约 100 个估值日 ≈ 5 个月）；若指定了更早目标日则继续翻页
        if min_date is None or (oldest is not None and oldest <= min_date) or page >= pages:
            break
    if not out:
        raise ValueError("净值列表 JSON 接口未返回有效净值")
    return out


def _fetch_from_range_api(
    session: requests.Session,
    timeout: int,
    min_date: Optional[date] = None,
) -> Dict[date, float]:
    """备用数据源：官网近 1 个月净值走势 JSON 接口（完整日净值；勿用 all/3m，会被抽样到 30 点）"""
    _ = min_date
    resp = _get(
        session,
        NAV_RANGE_API,
        params={"prodCd": FUND_CODE, "type": "1m"},
        timeout=timeout,
    )
    payload = _parse_api_payload(resp)
    rows = payload.get("data") or []
    out: Dict[date, float] = {}
    _parse_nav_records(rows, out)
    if not out:
        raise ValueError("近 1 月净值走势 JSON 接口未返回有效净值")
    return out


def fetch_nav_map(
    timeout: int = TIMEOUT_SECONDS,
    min_date: Optional[date] = None,
) -> Tuple[Dict[date, float], str]:
    """获取净值映射，主接口失败时自动降级到近 1 月走势接口"""
    errors: List[str] = []
    with _build_session() as session:
        for label, fetcher in (
            ("JSON 净值列表接口", _fetch_from_list_api),
            ("JSON 近1月走势接口", _fetch_from_range_api),
        ):
            try:
                return fetcher(session, timeout, min_date=min_date), label
            except Exception as exc:  # noqa: BLE001 - 需降级到备用源
                errors.append(f"{label}: {exc}")
    raise RuntimeError("净值数据获取失败 → " + " | ".join(errors))


def to_points(nav_map: Dict[date, float]) -> List[NavPoint]:
    return [NavPoint(d, v) for d, v in sorted(nav_map.items()) if v > 0]


# --- 周五逻辑 ---

def resolve_target_friday(today: date, override: Optional[str] = None) -> date:
    """确定本次播报归属的周五：最近一个已到来的周五（今天若是周五则取今天）"""
    if override:
        return date.fromisoformat(override)
    return today - timedelta(days=(today.weekday() - 4) % 7)


def _pct(cur: float, prev: float) -> float:
    return (cur - prev) / prev * 100.0 if prev > 0 else 0.0


def build_report(points: List[NavPoint], target_friday: date) -> FridayReport:
    """计算目标周五净值相对**周四**的涨跌幅（周四无净值时顺延）"""
    nav_map = {p.day: p.value for p in points}
    dates = [p.day for p in points]
    latest = dates[-1]
    week_start = target_friday - timedelta(days=4)  # 同一周的周一
    week_points = [p for p in points if week_start <= p.day <= target_friday]

    report = FridayReport(target_friday=target_friday, status="NO_DATA")

    # 1) 目标周五净值已公布 → 正常播报
    # 2) 数据已越过该周五（说明该周五确无净值，节假日）→ 采用当周最后一个净值日
    # 3) 数据尚未更新到该周五（T+1 披露）→ 等待下一次触发补发，不发送
    if target_friday in nav_map:
        nav_date = target_friday
        report.status = "OK"
    elif latest > target_friday:
        if not week_points:
            report.status = "NO_DATA"
            report.note = f"{target_friday} 所在周无任何净值记录（节假日），本次跳过。"
            return report
        nav_date = week_points[-1].day
        report.status = "SUBSTITUTE"
        report.note = (
            f"{target_friday.isoformat()} 为非净值公布日（节假日或暂停披露），"
            f"已改用当周最后一个净值日 {nav_date.isoformat()} 作为周五代表值。"
        )
    else:
        report.status = "PENDING"
        report.note = (
            f"截至最新净值日 {latest.isoformat()}，{target_friday.isoformat()} 的净值尚未公布"
            f"（银行理财通常为 T+1 披露），本次跳过，等待下次触发补发。"
        )
        return report

    idx = dates.index(nav_date)
    if idx == 0:
        report.status = "NO_DATA"
        report.note = f"{nav_date.isoformat()} 之前没有可用的对比净值，无法计算涨跌幅。"
        return report

    nav_value = nav_map[nav_date]

    # 对比基准固定为同一周的周四（目标周五的前一个自然日）。
    # 周四恰逢节假日 / 暂停披露而无净值时，顺延到周五之前最近的净值日，并明确标注。
    thursday = target_friday - timedelta(days=1)
    if thursday in nav_map and thursday < nav_date:
        base_date = thursday
        report.base_is_thursday = True
    else:
        base_date = dates[idx - 1]
        report.base_is_thursday = False
        if nav_date == thursday:
            fallback_note = (
                f"因周五休市已改用周四 {nav_date.isoformat()} 净值，"
                f"对比基准顺延至上一净值日 {base_date.isoformat()}。"
            )
        else:
            fallback_note = (
                f"周四 {thursday.isoformat()} 无净值公布，对比基准顺延至最近净值日 "
                f"{base_date.isoformat()}。"
            )
        report.note = (report.note + " " + fallback_note).strip()
    base_value = nav_map[base_date]

    report.nav_date = nav_date
    report.nav_value = nav_value
    report.base_date = base_date
    report.base_value = base_value
    report.change_value = nav_value - base_value
    report.change_pct = _pct(nav_value, base_value)

    # 本周累计涨跌：以「周一之前的最后一个净值日」为基准
    if week_points:
        first_week_day = week_points[0].day
        w_idx = dates.index(first_week_day)
        if w_idx > 0:
            report.week_base_date = dates[w_idx - 1]
            report.week_base_value = nav_map[dates[w_idx - 1]]
            report.week_change_pct = _pct(nav_value, report.week_base_value)

    def to_rows(src: List[NavPoint]) -> List[NavRow]:
        rows: List[NavRow] = []
        for p in src:
            i = dates.index(p.day)
            chg = _pct(p.value, nav_map[dates[i - 1]]) if i > 0 else None
            rows.append(NavRow(day=p.day, value=p.value, change_pct=chg))
        return rows

    report.recent = to_rows(points[max(0, idx - 7): idx + 1])
    report.week_rows = to_rows(week_points)
    return report


# --- 持仓与收益 ---

@dataclass(frozen=True)
class Position:
    """持仓配置及由净值推导出的收益（单位：元）"""
    shares: float
    has_shares: bool
    friday_profit: Optional[float] = None    # 周五当日收益（相对周四）
    market_value: Optional[float] = None     # 当前市值
    current_nav: Optional[float] = None      # 计算市值所用的净值
    nav_source: str = ""                     # 净值来源：你配置 / 官网周五净值


def _env_float(name: str) -> Optional[float]:
    raw = os.getenv(name, "").strip()
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        print(f"[warn] 环境变量 {name} 不是有效数字：{raw!r}，已忽略")
        return None


def resolve_position(
    shares_override: Optional[float] = None,
    nav_override: Optional[float] = None,
) -> Tuple[float, float]:
    """解析持仓配置，优先级：命令行参数 > 环境变量 / Secrets > py 配置区常量"""
    shares = shares_override if shares_override is not None else _env_float("FUND_SHARES")
    current_nav = nav_override if nav_override is not None else _env_float("CURRENT_NAV")
    if shares is None:
        shares = FUND_SHARES
    if current_nav is None:
        current_nav = CURRENT_NAV
    return float(shares or 0.0), float(current_nav or 0.0)


def compute_position(
    report: FridayReport,
    shares: float,
    current_nav: float = 0.0,
) -> Position:
    """按份额计算周五当日收益与当前市值

    周五当日收益 = 份额 × (官网周五净值 − 官网周四净值)   ← 自动抓取，不受配置影响
    当前市值     = 份额 × 你配置的当前净值（未配置则回退到官网周五净值）
    """
    has_shares = shares > 0
    if not has_shares or report.nav_value is None or report.base_value is None:
        return Position(shares, has_shares)

    friday_profit = shares * (report.nav_value - report.base_value)

    if current_nav > 0:
        nav_for_value = current_nav
        nav_source = "你配置"
    else:
        nav_for_value = report.nav_value
        nav_source = "官网周五净值"
    market_value = shares * nav_for_value
    return Position(shares, has_shares, friday_profit, market_value, nav_for_value, nav_source)


# --- 邮件 ---

def _color_and_arrow(value: Optional[float]) -> Tuple[str, str]:
    if value is None:
        return COLOR_FLAT, "—"
    if value > 0:
        return COLOR_UP, "▲"
    if value < 0:
        return COLOR_DOWN, "▼"
    return COLOR_FLAT, "—"


def _fmt_pct(pct: Optional[float]) -> str:
    return "—" if pct is None else f"{pct:+.4f}%"


def _fmt_value(value: Optional[float]) -> str:
    return "—" if value is None else f"{value:.6f}"


def build_email_html(report: FridayReport, source_name: str, position: Position) -> str:
    """生成与项目现有邮件风格一致的 HTML 报告"""
    color, arrow = _color_and_arrow(report.change_pct)
    safe_name = html_lib.escape(PRODUCT_NAME)
    safe_note = html_lib.escape(report.note)
    weekday_cn = "一二三四五六日"[report.target_friday.weekday()]
    base_label = "周四" if report.base_is_thursday else "最近净值日"

    change_color, _ = _color_and_arrow(report.change_value)
    change_text = (
        f"{report.change_value:+.6f}" if report.change_value is not None else "—"
    )

    # ---- 周五收益卡片 ----
    if position.has_shares and position.friday_profit is not None:
        pc, pa = _color_and_arrow(position.friday_profit)
        profit_html = f"""
  <tr><td style="padding:4px 40px 8px;">
    <table width="100%" cellpadding="0" cellspacing="0" style="background:#f8fafc;border:1px solid #e5e7eb;border-radius:14px;">
      <tr><td style="padding:20px;text-align:center;">
        <p style="margin:0;font-size:13px;color:#6b7280;letter-spacing:0.5px;">💰 周五当日收益（对比{base_label}）</p>
        <p style="margin:6px 0 0;font-size:36px;font-weight:800;color:{pc};line-height:1.1;">{pa} ¥{position.friday_profit:+,.2f}</p>
        <p style="margin:6px 0 0;font-size:12px;color:#6b7280;">
          持有份额 {position.shares:,.2f} 份 × 每份净值变动 {report.change_value:+.6f} 元
        </p>
        <p style="margin:4px 0 0;font-size:12px;color:#9ca3af;">
          当前净值 {position.current_nav:.6f}（{position.nav_source}）→ 市值 ¥{position.market_value:,.2f}
        </p>
      </td></tr>
    </table>
  </td></tr>"""

        position_detail_html = f"""
  <tr><td style="padding:0 40px 20px;">
    <table width="100%" cellpadding="0" cellspacing="0" style="background:#ffffff;border:1px solid #e5e7eb;border-radius:12px;">
      <tr>
        <td width="50%" style="padding:14px;text-align:center;">
          <p style="margin:0;font-size:12px;color:#6b7280;">当前净值（你配置）</p>
          <p style="margin:5px 0 0;font-size:18px;font-weight:700;color:#1e293b;">{position.current_nav:.6f}</p>
          <p style="margin:3px 0 0;font-size:13px;color:#6b7280;">{position.shares:,.2f} 份</p>
        </td>
        <td width="50%" style="padding:14px;text-align:center;border-left:1px solid #e5e7eb;">
          <p style="margin:0;font-size:12px;color:#6b7280;">当前市值</p>
          <p style="margin:5px 0 0;font-size:18px;font-weight:700;color:#1e293b;">¥{position.market_value:,.2f}</p>
          <p style="margin:3px 0 0;font-size:13px;color:#6b7280;">份额 × 配置净值</p>
        </td>
      </tr>
    </table>
    <p style="margin:8px 0 0;font-size:12px;color:#9ca3af;line-height:1.6;">
      口径：当前市值 = 份额 × 你配置的净值 {position.current_nav:.6f}；周五涨跌与当日收益由官网周五 / 周四净值自动计算。
    </p>
  </td></tr>"""
    else:
        profit_html = """
  <tr><td style="padding:4px 40px 20px;">
    <div style="padding:14px 16px;border-radius:10px;background:#fffbeb;border-left:4px solid #f59e0b;color:#92400e;font-size:13px;line-height:1.7;">
      💡 尚未配置持仓，暂无法计算周五收益。在 <code>fund_nav_notify.py</code> 配置区填写
      <b>CURRENT_NAV</b>（现在的净值）与 <b>FUND_SHARES</b>（现有份额），
      也可用环境变量 / GitHub Secrets 设置同名变量。
    </div>
  </td></tr>"""
        position_detail_html = ""

    # 本周 / 近 8 个净值日表格
    def table_rows(rows: List[NavRow]) -> str:
        out = ""
        for r in rows:
            c, a = _color_and_arrow(r.change_pct)
            out += f"""
            <tr>
              <td style="padding:9px 14px;border-bottom:1px solid #f3f4f6;color:#374151;font-size:13px;">{r.day.isoformat()}</td>
              <td style="padding:9px 14px;border-bottom:1px solid #f3f4f6;text-align:right;color:#1e293b;font-size:13px;font-weight:600;">{r.value:.6f}</td>
              <td style="padding:9px 14px;border-bottom:1px solid #f3f4f6;text-align:right;color:{c};font-size:13px;font-weight:600;">{a} {_fmt_pct(r.change_pct)}</td>
            </tr>"""
        return out

    week_chg_html = ""
    if report.week_change_pct is not None and report.week_base_date:
        wc, wa = _color_and_arrow(report.week_change_pct)
        week_chg_html = f"""
        <tr><td style="padding:0 40px 8px;">
          <p style="margin:0;font-size:13px;color:#6b7280;">
            本周累计（对比 {report.week_base_date.isoformat()} 净值 {_fmt_value(report.week_base_value)}）：
            <b style="color:{wc};">{wa} {_fmt_pct(report.week_change_pct)}</b>
          </p>
        </td></tr>"""

    note_html = ""
    if safe_note:
        note_html = f"""
        <tr><td style="padding:0 40px 20px;">
          <div style="padding:12px 16px;border-radius:10px;background:#fffbeb;border-left:4px solid #f59e0b;color:#92400e;font-size:13px;line-height:1.6;">
            ⚠️ {safe_note}
          </div>
        </td></tr>"""

    now_text = datetime.now(BEIJING_TZ).strftime("%Y-%m-%d %H:%M:%S")

    return f"""
<html>
<body style="margin:0;padding:0;background:#f0f2f5;font-family:'Segoe UI','PingFang SC','Microsoft YaHei',sans-serif;">
<table width="100%" cellpadding="0" cellspacing="0" style="background:#f0f2f5;padding:24px 0;">
<tr><td align="center">
<table width="640" cellpadding="0" cellspacing="0" style="background:#ffffff;border-radius:16px;overflow:hidden;box-shadow:0 4px 24px rgba(0,0,0,0.08);">

  <tr><td style="background:linear-gradient(135deg,#1e293b,#334155);padding:30px 40px;text-align:center;">
    <p style="margin:0;font-size:13px;color:#94a3b8;letter-spacing:1px;">WEEKLY NAV REPORT</p>
    <h1 style="margin:8px 0 0;color:#ffffff;font-size:22px;font-weight:700;">{_trend_icon(report.change_pct)} 每周五基金净值播报</h1>
    <p style="margin:10px 0 0;color:#cbd5e1;font-size:14px;">{safe_name}</p>
    <p style="margin:4px 0 0;color:#94a3b8;font-size:12px;">产品代码 {FUND_CODE} · 归属周 {report.target_friday.isoformat()}（周{weekday_cn}）· 周六查询（T+1 披露）</p>
  </td></tr>

  <tr><td style="padding:28px 40px 8px;text-align:center;">
    <p style="margin:0;font-size:13px;color:#6b7280;letter-spacing:0.5px;">单位净值（{report.nav_date.isoformat() if report.nav_date else '—'}）</p>
    <p style="margin:6px 0 0;font-size:44px;font-weight:800;color:#1e293b;line-height:1.1;">{_fmt_value(report.nav_value)}</p>
    <p style="margin:12px 0 0;">
      <span style="display:inline-block;padding:8px 20px;border-radius:10px;background:{color};color:#ffffff;font-size:22px;font-weight:800;letter-spacing:0.5px;">
        {arrow} {_fmt_pct(report.change_pct)}
      </span>
    </p>
    <p style="margin:8px 0 0;font-size:13px;color:{change_color};font-weight:600;">较{base_label} {change_text}</p>
  </td></tr>

  {profit_html}
  {position_detail_html}

  <tr><td style="padding:24px 40px 20px;">
    <table width="100%" cellpadding="0" cellspacing="0" style="background:#f8fafc;border-radius:12px;">
      <tr>
        <td width="50%" style="padding:16px 20px;text-align:center;border-right:1px solid #e5e7eb;">
          <p style="margin:0;font-size:12px;color:#6b7280;">对比基准日（{base_label}）</p>
          <p style="margin:6px 0 0;font-size:16px;font-weight:700;color:#1e293b;">{report.base_date.isoformat() if report.base_date else '—'}</p>
          <p style="margin:4px 0 0;font-size:13px;color:#6b7280;">净值 {_fmt_value(report.base_value)}</p>
        </td>
        <td width="50%" style="padding:16px 20px;text-align:center;">
          <p style="margin:0;font-size:12px;color:#6b7280;">本次净值日</p>
          <p style="margin:6px 0 0;font-size:16px;font-weight:700;color:#1e293b;">{report.nav_date.isoformat() if report.nav_date else '—'}</p>
          <p style="margin:4px 0 0;font-size:13px;color:#6b7280;">净值 {_fmt_value(report.nav_value)}</p>
        </td>
      </tr>
    </table>
    <p style="margin:10px 0 0;font-size:12px;color:#9ca3af;line-height:1.6;">
      说明：按设定，周五涨跌以<strong>周四</strong>净值为基准计算；周四无净值公布时顺延至最近净值日并在上方提示。周五净值通常于周六披露，故本邮件在周六发送。
    </p>
  </td></tr>

  {note_html}
  {week_chg_html}

  <tr><td style="padding:8px 40px 24px;">
    <h2 style="margin:0 0 12px;font-size:15px;color:#1e293b;border-bottom:2px solid #e5e7eb;padding-bottom:8px;">📅 本周净值明细</h2>
    <table width="100%" cellpadding="0" cellspacing="0" style="border-collapse:collapse;background:#ffffff;">
      <tr style="background:#f8fafc;">
        <th style="padding:8px 14px;text-align:left;font-size:12px;color:#6b7280;border-bottom:2px solid #e5e7eb;">净值日期</th>
        <th style="padding:8px 14px;text-align:right;font-size:12px;color:#6b7280;border-bottom:2px solid #e5e7eb;">单位净值</th>
        <th style="padding:8px 14px;text-align:right;font-size:12px;color:#6b7280;border-bottom:2px solid #e5e7eb;">日涨跌</th>
      </tr>
      {table_rows(report.week_rows)}
    </table>
  </td></tr>

  <tr><td style="padding:0 40px 28px;">
    <h2 style="margin:0 0 12px;font-size:15px;color:#1e293b;border-bottom:2px solid #e5e7eb;padding-bottom:8px;">📊 近 8 个净值日走势</h2>
    <table width="100%" cellpadding="0" cellspacing="0" style="border-collapse:collapse;background:#ffffff;">
      <tr style="background:#f8fafc;">
        <th style="padding:8px 14px;text-align:left;font-size:12px;color:#6b7280;border-bottom:2px solid #e5e7eb;">净值日期</th>
        <th style="padding:8px 14px;text-align:right;font-size:12px;color:#6b7280;border-bottom:2px solid #e5e7eb;">单位净值</th>
        <th style="padding:8px 14px;text-align:right;font-size:12px;color:#6b7280;border-bottom:2px solid #e5e7eb;">日涨跌</th>
      </tr>
      {table_rows(report.recent)}
    </table>
  </td></tr>

  <tr><td style="padding:18px 40px;background:#f8fafc;text-align:center;border-top:1px solid #e5e7eb;">
    <p style="margin:0;font-size:12px;color:#6b7280;">
      数据来源：<a href="{DISPLAY_URL}" style="color:#2563eb;text-decoration:none;">徽银理财官网产品净值页</a>（{html_lib.escape(source_name)}）
    </p>
    <p style="margin:6px 0 0;font-size:12px;color:#9ca3af;">⚠️ 本邮件由自动化脚本生成，净值以管理人官方披露为准，仅供参考，不构成投资建议。</p>
    <p style="margin:4px 0 0;font-size:11px;color:#cbd5e1;">生成时间 {now_text} · Gold Price Monitor / Fund NAV Report</p>
  </td></tr>

</table>
</td></tr>
</table>
</body>
</html>""".strip()


def _trend_icon(value: Optional[float]) -> str:
    """按涨跌方向返回图标（主题 + 正文标题共用）：涨 📈 / 跌 📉 / 持平 ➖ / 无数据 📊"""
    if value is None:
        return "📊"
    if value > 0:
        return "📈"
    if value < 0:
        return "📉"
    return "➖"


def build_subject(report: FridayReport, position: Position) -> str:
    _, arrow = _color_and_arrow(report.change_pct)
    icon = _trend_icon(report.change_pct)
    profit_part = ""
    if position.has_shares and position.friday_profit is not None:
        _, p_arrow = _color_and_arrow(position.friday_profit)
        profit_part = (
            f" | {_trend_icon(position.friday_profit)} 周五收益 "
            f"{p_arrow} {position.friday_profit:+,.2f} 元"
        )
    return (
        f"{icon} 周五净值播报 {report.target_friday.isoformat()} | "
        f"{FUND_CODE} 净值 {_fmt_value(report.nav_value)} {arrow} {_fmt_pct(report.change_pct)}"
        f"{profit_part}"
    )


# --- 状态（防止同一周五重复发送） ---

def load_state() -> Dict:
    if not STATE_PATH.exists():
        return {}
    try:
        data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_state(state: Dict) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(STATE_PATH)


def record_sent(state: Dict, report: FridayReport, position: Position) -> None:
    now = datetime.now(BEIJING_TZ).isoformat(sep=" ", timespec="seconds")
    friday_iso = report.target_friday.isoformat()
    existing_last = str(state.get("last_sent_friday") or "")
    # 历史补发（--date 早于已记录最新周五）不回退 last_sent_* 指针
    if not existing_last or friday_iso >= existing_last:
        state["last_sent_friday"] = friday_iso
        state["last_sent_nav_date"] = report.nav_date.isoformat() if report.nav_date else None
        state["last_sent_nav_value"] = report.nav_value
        state["last_sent_base_date"] = report.base_date.isoformat() if report.base_date else None
        state["last_sent_change_pct"] = report.change_pct
        state["last_sent_friday_profit"] = position.friday_profit
        state["last_sent_shares"] = position.shares
        state["last_sent_current_nav"] = position.current_nav
        state["last_sent_at"] = now

    history = [h for h in (state.get("history") or []) if h.get("friday") != friday_iso]
    history.append({
        "friday": friday_iso,
        "nav_date": report.nav_date.isoformat() if report.nav_date else None,
        "base_date": report.base_date.isoformat() if report.base_date else None,
        "nav_value": report.nav_value,
        "change_pct": report.change_pct,
        "friday_profit": position.friday_profit,
        "sent_at": now,
    })
    history.sort(key=lambda h: str(h.get("friday") or ""))
    state["history"] = history[-20:]
    save_state(state)


# --- 主流程 ---

def main() -> int:
    parser = argparse.ArgumentParser(description="基金净值周五播报")
    parser.add_argument("--dry-run", action="store_true", help="只生成报告与 HTML 预览，不发送邮件、不更新状态")
    parser.add_argument("--force", action="store_true", help="忽略防重复记录，强制发送")
    parser.add_argument("--check", action="store_true", help="只检查净值是否已公布，不发送邮件")
    parser.add_argument("--date", help="指定目标周五（YYYY-MM-DD），用于补发或测试")
    parser.add_argument("--shares", type=float, help="临时覆盖持有份额（试算用，不修改配置）")
    parser.add_argument("--nav", type=float, help="临时覆盖「现在的净值」（试算用）")
    args = parser.parse_args()

    if not ENABLE_FUND_NAV_NOTIFY:
        print("[info] 基金净值播报已关闭（fund_nav_notify.py 中 ENABLE_FUND_NAV_NOTIFY = False）。")
        return 0

    today = datetime.now(BEIJING_TZ).date()
    target = resolve_target_friday(today, args.date)
    print(f"[info] 运行日 {today.isoformat()}，目标周五 {target.isoformat()}")

    try:
        # 仅在需要回溯更早日期（如 --date 补发历史）时触发自动翻页
        min_date = target - timedelta(days=14) if args.date else None
        nav_map, source_name = fetch_nav_map(min_date=min_date)
    except Exception as exc:  # noqa: BLE001
        print(f"[error] 净值数据获取失败：{exc}")
        return 1

    points = to_points(nav_map)
    if not points:
        print("[error] 清洗后无有效净值数据")
        return 1
    print(f"[info] 数据源：{source_name}；有效净值 {len(points)} 条；"
          f"最新 {points[-1].day.isoformat()} = {points[-1].value:.6f}")

    report = build_report(points, target)

    if report.status in ("PENDING", "NO_DATA"):
        print(f"[info] 状态 {report.status}：{report.note}")
        return 0

    shares, current_nav = resolve_position(args.shares, args.nav)
    if shares < 0 or current_nav < 0:
        print(f"[error] 持仓参数不能为负数：shares={shares}, current_nav={current_nav}")
        return 1
    position = compute_position(report, shares, current_nav)

    print(f"[info] 状态 {report.status}；净值日 {report.nav_date} = {report.nav_value:.6f}；"
          f"基准日 {report.base_date}（{'周四' if report.base_is_thursday else '顺延'}）= {report.base_value:.6f}；"
          f"涨跌 {report.change_value:+.6f}（{_fmt_pct(report.change_pct)}）")
    if position.current_nav is not None and position.market_value is not None:
        print(f"[info] 持仓配置：当前净值 {position.current_nav:.6f}（{position.nav_source}）"
              f" × 份额 {shares:,.2f} = 市值 {position.market_value:,.2f} 元")
    if position.has_shares and position.friday_profit is not None:
        print(f"[info] 周五当日收益：{position.friday_profit:+,.2f} 元（份额 {shares:,.2f} 份）")
    else:
        print("[info] 未配置持有份额，邮件将提示填写 CURRENT_NAV / FUND_SHARES")
    if args.check:
        print("[info] --check 模式，不发送邮件。")
        return 0

    state = load_state()
    already = state.get("last_sent_friday") == target.isoformat()
    if already and not args.force and not args.dry_run:
        print(f"[info] 周五 {target.isoformat()} 已推送过（{state.get('last_sent_at')}），跳过，避免重复打扰。")
        return 0

    body = build_email_html(report, source_name, position)
    subject = build_subject(report, position)

    if args.dry_run:
        PREVIEW_PATH.write_text(body, encoding="utf-8")
        print(f"[dry-run] 已生成邮件预览：{PREVIEW_PATH}")
        print(f"[dry-run] 邮件主题：{subject}")
        print(f"[dry-run] 本周净值行数 {len(report.week_rows)}，近 8 日行数 {len(report.recent)}")
        print("[dry-run] 未发送邮件、未写入状态文件。")
        return 0

    email_to = os.getenv("EMAIL_TO", "").strip()
    if not email_to:
        print("[warn] EMAIL_TO 为空，跳过发送")
        return 1

    ok = send_resend_email(subject, body, email_to, sender_name="基金净值播报")
    if not ok:
        print("[error] 邮件发送失败，状态文件不更新，下次触发将自动重试。")
        return 1

    record_sent(state, report, position)
    print(f"[ok] 周五净值播报已发送，状态已记录：{STATE_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
