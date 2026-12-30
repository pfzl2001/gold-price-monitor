# 金价监控与买入策略分析系统

[![GitHub Actions](https://github.com/pfzl2001/gold-price-monitor/actions/workflows/gold_price_monitor.yml/badge.svg)](https://github.com/pfzl2001/gold-price-monitor/actions)

基于 Python + GitHub Actions 的黄金价格自动监控与量化买入分析系统。金价数据来源于**京东金融**黄金价格接口，系统定时获取实时金价并结合多种量化技术指标自动分析买入时机，满足条件时通过邮件发送提醒通知。

此外，项目还包含**基金净值周五播报**：每周六查询上周五徽银理财产品（PNHY230387A）的单位净值，计算相对**周四**的涨跌幅，并结合你配置的当前净值与份额直接给出周五收益，通过同一套 Resend 邮件通道推送。

> [!IMPORTANT]
> 金价监控已**开启**（`monitor.py` → `ENABLE_GOLD_MONITOR = True`），邮件通知已**开启**（`buy_strategy.py` → `ENABLE_EMAIL_NOTIFICATION = True`）；基金净值播报独立运行，互不干扰。

## ✨ 功能特性

- 📊 **定时金价采集** — 通过京东金融接口自动获取实时金价，工作流内自动复用刚采集到的价格避免重复请求
- 📉 **空仓大跌买点引擎** — 仅在大跌、深度回调或跌破目标价时激活评估，结合动态权重与右侧企稳确认，拒绝平时横盘乱报及半山腰接飞刀
- 💰 **持仓卖出/补仓点引擎** — 填写买入价 `GOLD_COST` 后自动切换，追踪持仓期最高价，提供移动止盈卖出点、超买/高收益止盈点、阶梯补仓点及风控止损线
- 📧 **统一防刷屏邮件通知** — 通过 [Resend](https://resend.com) SMTP 发送 HTML 决策报告（冷却期 + 每日上限 + 价格阶梯变化过滤）
- 📈 **基金净值周五播报** — 周六查询周五净值相对周四的涨跌，按持仓直接报出周五收益，含本周明细与近 8 日走势
- 🔛 **一键启停** — 金价监控由 `monitor.py` 中单个布尔开关控制，随时可恢复
- 🔁 **GitHub Actions 自动运行** — 零成本云端定时执行

---

## 📂 项目结构

```text
gold-price-monitor/
├── monitor.py               # 金价获取与记录核心脚本（含总开关 ENABLE_GOLD_MONITOR）
├── buy_strategy.py          # 多维度技术指标分析与邮件提醒策略
├── fund_nav_notify.py       # 基金净值周六播报（抓取 / 周四基准 / 收益 / HTML 邮件）
├── requirements.txt         # 项目依赖库
├── .env.example             # 环境变量配置模板
├── .github/
│   └── workflows/
│       ├── gold_price_monitor.yml   # 金价监控工作流（读取 py 开关决定是否执行）
│       └── fund_nav_notify.yml      # 基金净值播报工作流（周六查询周五数据）
└── fund_nav_state.json      # 基金播报防重复状态（由 Actions 提交）
```

---

## 🚀 快速开始

### 方式一：GitHub Actions 自动运行（推荐）

1. **Fork 本仓库**

2. **配置 Repository Secrets**

   进入你 Fork 的仓库 → **Settings** → **Secrets and variables** → **Actions** → **New repository secret**，添加以下 Secrets：

   | Secret 名称 | 必填 | 说明 |
   |-------------|------|------|
   | `SMTP_PASS` | ✅ | Resend API Key（在 [resend.com](https://resend.com) 注册获取） |
   | `SENDER_EMAIL` | ✅ | 发件人邮箱（需在 Resend 中验证域名，如 `noreply@mail.yourdomain.com`） |
   | `EMAIL_TO` | ✅ | 收件人邮箱（支持逗号分隔多个邮箱） |
   | `CURRENT_NAV` | ⭕ | 基金当前单位净值（可选，用于计算市值；不填则回退到 py 配置区） |
   | `FUND_SHARES` | ⭕ | 基金持有份额（可选，用于计算周五收益；不填则回退到 py 配置区） |

3. **启用 GitHub Actions**

   Fork 后的仓库默认禁用 Actions，进入 **Actions** 标签页点击 **I understand my workflows, go ahead and enable them**。

4. **完成！** 基金净值播报会在每周六（含周日 / 周一补发窗口）自动发送；金价工作流仍按原调度触发，但当前开关为关闭状态，会立即退出、不产生任何请求与邮件（如需恢复见下方开关章节）。

> [!TIP]
> 金价链路当前由 `ENABLE_GOLD_MONITOR = False` 关闭，工作流触发后会立即退出、不产生采集与邮件；基金净值播报不受影响，但仍需 `SMTP_PASS` / `SENDER_EMAIL` / `EMAIL_TO` 才能发信。

---

### 方式二：本地运行

1. **克隆仓库**
   ```bash
   git clone https://github.com/pfzl2001/gold-price-monitor.git
   cd gold-price-monitor
   ```

2. **安装依赖**
   ```bash
   pip install -r requirements.txt
   ```

3. **配置环境变量**（可选，仅邮件通知需要）
   ```bash
   cp .env.example .env
   # 编辑 .env 文件，填入你的配置
   ```

4. **运行金价采集**
   ```bash
   python monitor.py
   ```

5. **运行策略分析**
   ```bash
   python buy_strategy.py
   ```

---

## 📧 邮件通知配置

本项目使用 [Resend](https://resend.com) 作为邮件发送服务。

### 获取 Resend API Key

1. 注册 [Resend](https://resend.com) 账号（免费额度：每月 3000 封）
2. 在 Resend 控制台中添加并验证你的域名
3. 生成 API Key

### 环境变量说明

| 环境变量 | 默认值 | 说明 |
|---------|--------|------|
| `SMTP_HOST` | `smtp.resend.com` | SMTP 服务器地址 |
| `SMTP_PORT` | `465` | SMTP 端口 |
| `SMTP_USER` | `resend` | SMTP 用户名 |
| `SMTP_PASS` | — | **Resend API Key**（必填） |
| `SENDER_EMAIL` | — | **发件人邮箱**（必填，需在 Resend 中验证域名） |
| `EMAIL_TO` | — | **收件人邮箱**（必填，支持逗号分隔多个邮箱） |
| `EMAIL_SUBJECT` | `🔔 金价买入提醒` | 邮件主题前缀 |

### 通知防刷屏参数

| 环境变量 | 默认值 | 说明 |
|---------|--------|------|
| `NOTIFY_COOLDOWN_HOURS` | `4` | 两次通知之间最少间隔（小时） |
| `NOTIFY_DROP_PCT` | `0.5` | 价格需比上次通知价低多少 % 才再次通知 |
| `NOTIFY_DAILY_MAX` | `3` | 每天最多通知次数 |

---

## 🔛 金价监控开关（当前：开启）

金价监控由 **`monitor.py` 文件头部的单个开关**控制，这是唯一控制点：

```python
# ================= 金价监控总开关（唯一控制点） =================
ENABLE_GOLD_MONITOR = True
# ==============================================================
```

| 取值 | 行为 |
|------|------|
| `False` | **停止监控**：不请求金价接口、不写 `monitor.log`、不执行策略分析、不发送任何金价邮件 |
| `True` | **开启监控**：采集 / 分析 / 提醒全部运行 |

---

## ⚙️ 策略配置（空仓 / 持仓自动切换）

### 方式一：修改 GitHub Secrets（推荐，不暴露个人持仓价）或 `buy_strategy.py` 头部常量

```python
GOLD_COST: Optional[float] = None      # 买入后填实际成交价，如 765.50；空仓填 None
TARGET_PRICE: Optional[float] = None   # 可选心理目标买价
ENABLE_EMAIL_NOTIFICATION = True       # 金价邮件总开关
```

- **空仓时**（`GOLD_COST = None`）：仅在单日大跌（默认 `≤ -0.8%`）、波段较近 10 日高点回撤 `≥ 2.0%` 或跌破 `TARGET_PRICE` 时触发买点评估，并结合分时是否企稳区分「🟢 大跌买点确认」与「🟡 大跌预警（待企稳）」。
- **买入后**（填写 `GOLD_COST`）：自动切换为持仓追踪模式，追踪持仓期最高价并给出以下推荐点位：

| 信号类型 | 默认规则 | 说明 |
|---------|---------|------|
| 💰 移动止盈卖出点 | 浮盈曾达 +4.0% 后自高点回撤 1.2% | 锁住波段利润，避免坐过山车 |
| 🎯 止盈卖出点 | 浮盈 +3.0% 叠加超买，或浮盈达 +8.0% | 推荐分批止盈或高收益卖出 |
| 📉 推荐补仓点 | 低于买入价 -2.0%（一档）/ -4.0%（二档）且超卖或企稳 | 跌够幅度且企稳再补，摊薄成本 |
| 🚨 风控止损警报 | 浮亏达到 -3.5% | 提示关注仓位风控 |

---

## 📈 基金净值周五播报（周六查询）

`fund_nav_notify.py` 每周六查询上周五「徽银理财“安盈”稳健最低持有30天理财产品」（代码 `PNHY230387A`）的净值，计算其相对**周四**的涨跌幅，并结合持仓直接给出**周五当日收益（元）**，发送到 `EMAIL_TO`。

**为什么周六查、对比周四**：银行理财净值多为 T+1 披露，周五当晚通常查不到周五净值；周六查询可确保拿到周五数据。对比基准固定取同一周的**周四**净值；若周四恰逢节假日无净值公布，则顺延至周五之前最近的净值日，并在邮件中明确标注基准日期。

**持仓配置（由你维护）**：在 `fund_nav_notify.py` 配置区填写，从 App 抄录这两个数字，净值变动或加仓 / 赎回后更新即可：

```python
CURRENT_NAV = 1.068775        # 现在的单位净值
FUND_SHARES = 84838.37        # 现有的持有份额（份）
```

优先级：`--nav` / `--shares` 命令行参数 > 环境变量或 GitHub Secrets > 配置区常量。变量名为 `CURRENT_NAV`、`FUND_SHARES`。

**两类净值各司其职**（避免口径混淆）：

| 用途 | 净值来源 |
|------|---------|
| 周五 vs 周四涨跌、周五当日收益 | 官网自动抓取的周五 / 周四净值，脚本自动计算 |
| 当前市值 | **你配置的** `CURRENT_NAV` × 份额，与 App 显示一致 |

收益口径：

| 指标 | 计算方式 |
|------|---------|
| 周五当日收益 | `份额 × (官网周五净值 − 官网周四净值)` |
| 当前市值 | `份额 × 你配置的 CURRENT_NAV` |

> [!WARNING]
> 直接把净值 / 份额写进 py 并提交到公开仓库会公开持仓信息。若不想公开，把两个常量改回 `0.0`，在仓库 **Settings → Secrets** 里新增 `CURRENT_NAV`、`FUND_SHARES`（工作流会自动注入为环境变量）；`CURRENT_NAV` 不配置时市值会回退到官网周五净值。

邮件主题与正文首屏会直接显示「周五当日收益 ¥xx.xx」，红涨绿跌；明细区显示你配置的当前净值与由此算出的市值。

**数据来源**：徽银理财官网新版接口 `/eportalapply/portlet/product/prodYield/list?prodCd=PNHY230387A&current=N&size=100` 分页净值 JSON（与 `hsbankwm/lccs/cpjz/?cpcode=PNHY230387A&custType=03` 页面同源）；主接口异常时自动降级到 `/eportalapply/portlet/product/prodYield/range?prodCd=PNHY230387A&type=1m`（近 1 个月完整日净值；注意 `type=all`/`3m` 会抽样为 30 个点）。接口返回的重复日期记录会自动去重。若本地环境缺少根证书导致 SSL 校验失败，脚本会自动降级重试一次，也可设置 `NAV_SKIP_SSL_VERIFY=1` 显式跳过校验。

**推送时机**（`.github/workflows/fund_nav_notify.yml`，cron 使用 UTC）：

| 北京时间 | 用途 |
|---------|------|
| 周六 09:00 / 12:00 / 18:00 | 主触发，此时周五净值已披露 |
| 周日 10:00 | 披露延迟时补发 |
| 周一 09:00 | 节假日顺延等极端延迟的兜底 |

脚本每次触发都会自动判断：若目标周五净值尚未公布则跳过、等待下次补发；同一周五只发送一次（`fund_nav_state.json` 防重复）。若该周五本身是非净值日（节假日），则改用当周最后一个净值日并在邮件中注明；周四无净值时基准顺延并标注。

**本地调试**：

```bash
python fund_nav_notify.py --dry-run                                   # 生成报告与 HTML 预览，不发送邮件
python fund_nav_notify.py --check                                     # 只检查净值是否已公布
python fund_nav_notify.py --date 2026-10-30 --dry-run                # 指定周五补发 / 测试
python fund_nav_notify.py --nav 1.068775 --shares 100000 --dry-run         # 临时试算
python fund_nav_notify.py --force                                     # 忽略防重复记录强制发送
```

> 邮件复用项目已有的 Resend SMTP 配置（`SMTP_PASS` / `SENDER_EMAIL` / `EMAIL_TO`），无需新增邮件 Secrets；持仓为可选 Secrets。涨跌配色遵循国内习惯：**红涨绿跌**。

---

## 🛠️ 系统工作流程

> 当前金价链路已由 `ENABLE_GOLD_MONITOR = False` 关闭（下图整条链路跳过）；基金净值播报由独立工作流每周六触发，不受影响。

```
GitHub Actions Cron / 手动触发
        │
        ▼
  ┌─────────────┐      ┌──────────────┐
  │ monitor.py  │ ───▶ │ monitor.log  │   金价采集 → 记录日志
  └─────────────┘      └──────────────┘
        │
        ▼
  ┌──────────────────┐  ┌──────────────────────┐
  │ buy_strategy.py  │──│ 7 种策略 + 高频策略   │
  └──────────────────┘  └──────────────────────┘
        │
        ▼ (满足买入条件)
  ┌──────────────┐
  │ Resend SMTP  │ ──▶ 📧 邮件通知
  └──────────────┘
        │
        ▼
  ┌──────────────────────────┐
  │ git commit & push 日志   │   状态同步回仓库
  └──────────────────────────┘
```

基金净值播报（独立工作流 `fund_nav_notify.yml`）：

```
周六 09/12/18 点 · 周日补发 · 周一兜底 (Cron)
        │
        ▼
  fund_nav_notify.py ──▶ 官网分页净值 JSON（失败降级近 1 月走势 JSON）
        │
        ├─ 目标周五净值未公布 ──▶ 跳过，等待下次触发补发
        │
        └─ 已公布 ──▶ 计算周五 vs 周四涨跌 ──▶ 按份额算周五收益 ──▶ HTML 报告
                                                                        │
                                                                        ▼
                                  📧 Resend SMTP 邮件 + fund_nav_state.json 防重复
```

---

## 📡 数据来源

本项目的金价数据来源于 **京东金融** 黄金价格公开接口。
基金净值数据来源于 **徽银理财官网** 新版产品净值披露接口（`/eportalapply/portlet/product/prodYield/list` / `/eportalapply/portlet/product/prodYield/range`）。

> [!NOTE]
> 本项目仅供学习和个人使用，金价数据的准确性和实时性取决于上游接口。投资有风险，策略分析结果仅供参考，不构成任何投资建议。

---

## 📜 License

MIT
