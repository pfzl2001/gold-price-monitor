import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import buy_strategy
from buy_strategy import (
    BuyStrategyAnalyzer,
    BuyStrategyConfig,
    PositionSignal,
    PriceRecord,
    Signal,
    check_intraday_stabilization,
    extract_continuous_session,
    extract_daily_closes,
)
from monitor import DEFAULT_TZ


TZ = ZoneInfo(DEFAULT_TZ)


def make_rec(dt: datetime, price: float, raise_pct: float = 0.0) -> PriceRecord:
    return PriceRecord(timestamp=dt.replace(tzinfo=TZ), price=price, raise_percent=raise_pct)


class StrategyTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.orig_state = buy_strategy.NOTIFY_STATE_PATH
        self.orig_log = buy_strategy.LOG_FILE_PATH
        buy_strategy.NOTIFY_STATE_PATH = self.tmp_dir / "buy_notify_state.json"
        buy_strategy.LOG_FILE_PATH = self.tmp_dir / "monitor.log"

    def tearDown(self) -> None:
        buy_strategy.NOTIFY_STATE_PATH = self.orig_state
        buy_strategy.LOG_FILE_PATH = self.orig_log
        self._tmp.cleanup()

    def test_no_fake_weekend_candles(self) -> None:
        friday_last = make_rec(datetime(2026, 12, 18, 22, 0), 790.0)
        monday_1 = make_rec(datetime(2026, 12, 21, 9, 0), 785.0)
        monday_2 = make_rec(datetime(2026, 12, 21, 10, 0), 784.0)
        session = extract_continuous_session([friday_last, monday_1, monday_2], max_gap_hours=3.0)
        self.assertEqual([r.price for r in session], [785.0, 784.0])

    def test_outage_gap_splits_daily_closes(self) -> None:
        old_rec = make_rec(datetime(2026, 11, 3, 20, 0), 842.0)
        new_1 = make_rec(datetime(2026, 12, 23, 15, 0), 780.0)
        new_2 = make_rec(datetime(2026, 12, 24, 11, 0), 781.8)
        daily = extract_daily_closes([old_rec, new_1, new_2], max_outage_days=14)
        self.assertEqual(len(daily), 2)
        self.assertEqual(daily[0][1], 780.0)

    def test_empty_mode_blocks_non_drop_market(self) -> None:
        cfg = BuyStrategyConfig()
        analyzer = BuyStrategyAnalyzer(cfg)
        now = datetime(2026, 12, 24, 11, 0, tzinfo=TZ)
        analyzer.history = [
            make_rec(datetime(2026, 12, 22, 15, 0), 780.0, 0.2),
            make_rec(datetime(2026, 12, 23, 15, 0), 781.0, 0.1),
            make_rec(datetime(2026, 12, 24, 10, 0), 781.5, 0.1),
            make_rec(datetime(2026, 12, 24, 11, 0), 781.79, 0.99),
        ]
        with patch("buy_strategy._now_in_timezone", return_value=now):
            res = analyzer.analyze()
        self.assertEqual(res["mode"], "EMPTY")
        self.assertFalse(res["gate_passed"])
        self.assertEqual(res["overall_signal"], Signal.HOLD)

    def test_empty_mode_triggers_on_big_drop_and_stabilization(self) -> None:
        cfg = BuyStrategyConfig()
        analyzer = BuyStrategyAnalyzer(cfg)
        now = datetime(2026, 12, 24, 15, 0, tzinfo=TZ)
        # 连续下跌且今天大跌并出现止跌回升
        history = [
            make_rec(datetime(2026, 12, 20, 15, 0), 810.0, 0.0),
            make_rec(datetime(2026, 12, 21, 15, 0), 805.0, -0.6),
            make_rec(datetime(2026, 12, 22, 15, 0), 800.0, -0.6),
            make_rec(datetime(2026, 12, 23, 15, 0), 795.0, -0.6),
            make_rec(datetime(2026, 12, 24, 10, 0), 782.0, -1.6),
            make_rec(datetime(2026, 12, 24, 12, 0), 776.0, -2.4),
            make_rec(datetime(2026, 12, 24, 15, 0), 778.0, -2.1),
        ]
        analyzer.history = history
        with patch("buy_strategy._now_in_timezone", return_value=now):
            # 写入 log 以走 fresh reuse 路径
            with buy_strategy.LOG_FILE_PATH.open("w", encoding="utf-8") as f:
                for r in history:
                    f.write(
                        f'{{"timestamp": "{r.timestamp.isoformat(sep=" ", timespec="seconds")}", '
                        f'"lastPrice": {r.price}, "raisePercent": {r.raise_percent / 100.0}}}\n'
                    )
            res = analyzer.analyze()
        self.assertTrue(res["gate_passed"])
        self.assertTrue(res["context"]["stabilization"]["stabilized"])
        self.assertEqual(res["overall_signal"], Signal.STRONG_BUY)

    def test_holding_mode_trailing_stop_and_add_position(self) -> None:
        cfg = BuyStrategyConfig(actual_cost=800.0)
        analyzer = BuyStrategyAnalyzer(cfg)

        # 1) 涨到 840 (+5.0%，激活 4% 移动止盈)
        t1 = datetime(2026, 12, 24, 10, 0, tzinfo=TZ)
        with buy_strategy.LOG_FILE_PATH.open("w", encoding="utf-8") as f:
            f.write(f'{{"timestamp": "{t1.isoformat(sep=" ", timespec="seconds")}", "lastPrice": 840.0, "raisePercent": 0.01}}\n')
        with patch("buy_strategy._now_in_timezone", return_value=t1):
            r1 = analyzer.analyze()
        self.assertEqual(r1["mode"], "HOLDING")
        self.assertTrue(r1["trailing_active"])
        self.assertEqual(r1["peak_price"], 840.0)

        # 2) 从 840 回撤 1.5% 到 827.4 -> 触发移动止盈卖出点
        t2 = t1 + timedelta(minutes=2)
        with buy_strategy.LOG_FILE_PATH.open("w", encoding="utf-8") as f:
            f.write(f'{{"timestamp": "{t2.isoformat(sep=" ", timespec="seconds")}", "lastPrice": 827.4, "raisePercent": -0.005}}\n')
        with patch("buy_strategy._now_in_timezone", return_value=t2):
            r2 = analyzer.analyze()
        self.assertEqual(r2["signal"], PositionSignal.SELL_TRAILING)

        # 3) 新买入价 800 且跌至 780 (-2.5%) + 大跌 -> 触发第一补仓点
        cfg2 = BuyStrategyConfig(actual_cost=800.0)
        analyzer2 = BuyStrategyAnalyzer(cfg2)
        buy_strategy.NOTIFY_STATE_PATH.unlink(missing_ok=True)
        t3 = datetime(2026, 12, 24, 14, 0, tzinfo=TZ)
        with buy_strategy.LOG_FILE_PATH.open("w", encoding="utf-8") as f:
            f.write(f'{{"timestamp": "{t3.isoformat(sep=" ", timespec="seconds")}", "lastPrice": 780.0, "raisePercent": -0.015}}\n')
        with patch("buy_strategy._now_in_timezone", return_value=t3):
            r3 = analyzer2.analyze()
        self.assertEqual(r3["signal"], PositionSignal.ADD_POSITION)
        self.assertEqual(r3["add_tier"], 1)

    def test_rate_limit_and_tier_upgrade(self) -> None:
        cfg = BuyStrategyConfig(actual_cost=800.0, cooldown_hours=4.0, step_pct=0.5, daily_max=3)
        analyzer = BuyStrategyAnalyzer(cfg)
        t1 = datetime(2026, 12, 24, 10, 0, tzinfo=TZ)
        analyzer.current_ts = t1
        self.assertTrue(
            analyzer._pass_rate_limit(
                mode_key="holding_notify",
                signal_name="ADD_POSITION_1",
                price=784.0,
                upgrade_signals=("SELL_TRAILING", "SELL_TARGET", "STOP_LOSS", "ADD_POSITION_2"),
            )
        )
        analyzer._record_notify_sent(mode_key="holding_notify", signal_name="ADD_POSITION_1", price=784.0)

        # 1 小时后同档位应被冷却拦截
        analyzer.current_ts = t1 + timedelta(hours=1)
        self.assertFalse(
            analyzer._pass_rate_limit(
                mode_key="holding_notify",
                signal_name="ADD_POSITION_1",
                price=780.0,
                upgrade_signals=("SELL_TRAILING", "SELL_TARGET", "STOP_LOSS", "ADD_POSITION_2"),
            )
        )
        # 1 小时后升级到第二补仓点应直接放行
        self.assertTrue(
            analyzer._pass_rate_limit(
                mode_key="holding_notify",
                signal_name="ADD_POSITION_2",
                price=768.0,
                upgrade_signals=("SELL_TRAILING", "SELL_TARGET", "STOP_LOSS", "ADD_POSITION_2"),
            )
        )

    def test_fund_nav_notify_import_compat(self) -> None:
        import fund_nav_notify
        self.assertTrue(callable(fund_nav_notify.send_resend_email))

    def test_dry_run_does_not_persist_holding_tracker(self) -> None:
        cfg = BuyStrategyConfig(actual_cost=800.0)
        analyzer = BuyStrategyAnalyzer(cfg)
        t1 = datetime(2026, 12, 24, 10, 0, tzinfo=TZ)
        with buy_strategy.LOG_FILE_PATH.open("w", encoding="utf-8") as f:
            f.write(f'{{"timestamp": "{t1.isoformat(sep=" ", timespec="seconds")}", "lastPrice": 845.0, "raisePercent": 0.01}}\n')
        with patch("buy_strategy._now_in_timezone", return_value=t1):
            res = analyzer.analyze(persist_state=False)
        self.assertEqual(res["peak_price"], 845.0)
        self.assertFalse(buy_strategy.NOTIFY_STATE_PATH.exists())

    def test_monitor_rejects_invalid_price_and_bad_trade_dt(self) -> None:
        from unittest.mock import MagicMock
        import monitor

        bad_resp = MagicMock()
        bad_resp.json.return_value = {
            "resultData": {"data": {"name": "金", "lastPrice": 0, "raise": 0, "raisePercent": 0}}
        }
        bad_sess = MagicMock()
        bad_sess.get.return_value = bad_resp
        with self.assertRaises(ValueError):
            monitor.fetch_gold_price(session=bad_sess)

        ok_resp = MagicMock()
        ok_resp.json.return_value = {
            "resultData": {
                "data": {
                    "name": "金",
                    "lastPrice": 780.5,
                    "raise": -1.2,
                    "raisePercent": -0.0015,
                    "tradeDateTime": {"year": 2026, "monthValue": None},
                }
            }
        }
        ok_sess = MagicMock()
        ok_sess.get.return_value = ok_resp
        parsed = monitor.fetch_gold_price(session=ok_sess)
        self.assertEqual(parsed.last_price, 780.5)
        self.assertIn("year", parsed.trade_datetime)

    def test_fund_nav_friday_holiday_note_and_backfill_state(self) -> None:
        from datetime import date
        import fund_nav_notify

        pts = [
            fund_nav_notify.NavPoint(date(2026, 12, 23), 1.0700),
            fund_nav_notify.NavPoint(date(2026, 12, 24), 1.0710),
            fund_nav_notify.NavPoint(date(2026, 12, 28), 1.0720),
        ]
        rep = fund_nav_notify.build_report(pts, date(2026, 12, 25))
        self.assertEqual(rep.status, "SUBSTITUTE")
        self.assertEqual(rep.nav_date, date(2026, 12, 24))
        self.assertEqual(rep.base_date, date(2026, 12, 23))
        self.assertIn("因周五休市已改用周四", rep.note)

        orig_state = fund_nav_notify.STATE_PATH
        try:
            fund_nav_notify.STATE_PATH = self.tmp_dir / "fund_nav_state.json"
            state = {"last_sent_friday": "2026-12-25", "history": [{"friday": "2026-12-25"}]}
            pos = fund_nav_notify.compute_position(rep, 1000.0, 1.07)
            old_rep = fund_nav_notify.FridayReport(
                target_friday=date(2026, 12, 18),
                status="OK",
                nav_date=date(2026, 12, 18),
                nav_value=1.069,
                base_date=date(2026, 12, 17),
                change_pct=0.01,
            )
            fund_nav_notify.record_sent(state, old_rep, pos)
            self.assertEqual(state["last_sent_friday"], "2026-12-25")
            self.assertEqual([h["friday"] for h in state["history"]], ["2026-12-18", "2026-12-25"])
        finally:
            fund_nav_notify.STATE_PATH = orig_state


if __name__ == "__main__":
    unittest.main()
