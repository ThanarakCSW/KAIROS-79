"""Unit tests for KAIROS-79 Interactive Telegram Bot queries."""

import unittest
from engine.telegram_notifier import TelegramNotifier


class TestInteractiveTelegram(unittest.TestCase):

    def setUp(self):
        self.mock_config = {
            "telegram": {
                "enabled": True,
                "bot_token": "123456:FAKE_TOKEN",
                "chat_id": "9212512727",
            }
        }
        self.notifier = TelegramNotifier(self.mock_config, port=8000)

        # Mock rich state
        self.mock_state = {
            "symbol": "XAUUSD",
            "live_quote": {
                "price": 3704.19,
                "spread_points": 55.0,
            },
            "market_flow": {
                "regime": "TRENDING_BREAKOUT",
                "market_bias": "STRONG_BEARISH",
            },
            "ea_bridge": {
                "connected": True,
                "auto_trading_enabled": True,
                "account_info": {
                    "balance": 989.06,
                    "equity": 989.06,
                    "free_margin": 963.13,
                    "margin": 25.93,
                    "leverage": 1000,
                },
            },
            "daily_profit_tracking": {
                "today_pnl_usd": -10.94,
                "target_usd": 30.0,
                "target_reached": False,
            },
            "circuit_breaker_20pct": {
                "is_tripped": False,
            },
            "sideway_guard": {
                "status": "NORMAL",
            },
            "risk_ticket": {
                "verdict": "REJECT",
                "badge_th": "⏳ รอจังหวะสไนเปอร์ (ยังไม่ผ่านด่าน)",
                "reject_reasons": [
                    "⛔ กันเข้าซ้ำโซนเดิมที่เพิ่งชน SL (SELL @ 3704.51): รอฉีกพ้น $3.00 หรือพักอีก ~5 นาที",
                    "สถิติจริงจาก Monte Carlo พบโอกาสชนะ 35.1% (ยังไม่เกิน 50%) — ห้ามรีบเปิดออเดอร์",
                ],
            },
            "structure": {
                "dist_to_ema20_usd": -4.09,
                "dist_to_ema200_usd": -10.46,
            },
            "active_orders": [],
            "order_history": [
                {
                    "side": "SELL",
                    "entry_mt5": 3707.08,
                    "realized_pnl_usd": 7.68,
                    "close_reason": "CLOSED_REVERSAL_PROFIT_LOCK",
                    "closed_ts": 1795106000,
                },
                {
                    "side": "BUY",
                    "entry_mt5": 3712.71,
                    "realized_pnl_usd": -27.93,
                    "close_reason": "CLOSED_DEAL_SL",
                    "closed_ts": 1795106500,
                },
                {
                    "side": "SELL",
                    "entry_mt5": 3704.51,
                    "realized_pnl_usd": -1.30,
                    "close_reason": "CLOSED_REVERSAL_PROFIT_LOCK",
                    "closed_ts": 1795107100,
                },
            ],
            "zone_cooldowns": [
                {
                    "side": "SELL",
                    "entry_price": 3704.51,
                    "until_ts": 1895107100,
                }
            ],
        }
        self.notifier.state_provider = lambda: self.mock_state

    def test_why_query(self):
        reply = self.notifier.generate_interactive_reply("/why")
        self.assertIn("ทำไมยังไม่ออกออเดอร์", reply)
        self.assertIn("3704.19", reply)
        self.assertIn("กันเข้าซ้ำโซนเดิมที่เพิ่งชน SL", reply)
        self.assertIn("Monte Carlo", reply)

    def test_why_query_thai(self):
        reply = self.notifier.generate_interactive_reply("ทำไมไม่ออกออเดอร์")
        self.assertIn("ทำไมยังไม่ออกออเดอร์", reply)
        self.assertIn("3704.19", reply)

    def test_status_query(self):
        reply = self.notifier.generate_interactive_reply("/status")
        self.assertIn("รายงานสถานะระบบปัจจุบัน", reply)
        self.assertIn("Online", reply)
        self.assertIn("Auto-Execute", reply)
        self.assertIn("989.06", reply)

    def test_status_query_thai(self):
        reply = self.notifier.generate_interactive_reply("สถานะระบบตอนนี้")
        self.assertIn("รายงานสถานะระบบปัจจุบัน", reply)

    def test_balance_query(self):
        reply = self.notifier.generate_interactive_reply("/balance")
        self.assertIn("ข้อมูลการเงิน & ยอดคงเหลือพอร์ต", reply)
        self.assertIn("$989.06 USD", reply)
        self.assertIn("Free Margin", reply)

    def test_balance_query_thai(self):
        reply = self.notifier.generate_interactive_reply("เช็คพอร์ตหน่อย")
        self.assertIn("ข้อมูลการเงิน & ยอดคงเหลือพอร์ต", reply)

    def test_orders_query_empty(self):
        reply = self.notifier.generate_interactive_reply("/orders")
        self.assertIn("ขณะนี้ไม่มีออเดอร์ค้างในพอร์ต", reply)

    def test_orders_query_with_order(self):
        self.mock_state["active_orders"] = [
            {
                "side": "BUY",
                "entry_mt5": 3705.50,
                "stop_mt5": 3701.00,
                "target_mt5": 3715.00,
                "lot_size": 0.05,
                "broker_ticket": 113009988,
                "strategy_mode": "RAPID_SCALP",
                "floating_pnl_usd": 3.45,
                "breakeven_locked": True,
            }
        ]
        reply = self.notifier.generate_interactive_reply("ออเดอร์")
        self.assertIn("รายการออเดอร์ที่กำลังถือครอง", reply)
        self.assertIn("BUY", reply)
        self.assertIn("3705.50", reply)
        self.assertIn("BE+ Locked", reply)

    def test_history_query(self):
        reply = self.notifier.generate_interactive_reply("/history")
        self.assertIn("ประวัติไม้ล่าสุด", reply)
        self.assertIn("3707.08", reply)
        self.assertIn("3712.71", reply)
        self.assertIn("3704.51", reply)

    def test_cooldown_query(self):
        reply = self.notifier.generate_interactive_reply("/cooldown")
        self.assertIn("รายงานการพักโซน & คูลดาวน์", reply)
        self.assertIn("3704.51", reply)

    def test_help_query(self):
        reply = self.notifier.generate_interactive_reply("/help")
        self.assertIn("/why", reply)
        self.assertIn("/status", reply)
        self.assertIn("/balance", reply)
        self.assertIn("/orders", reply)
        self.assertIn("/history", reply)
        self.assertIn("/cooldown", reply)


if __name__ == "__main__":
    unittest.main()
