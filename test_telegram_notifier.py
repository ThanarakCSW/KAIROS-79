import unittest
from engine.telegram_notifier import TelegramNotifier, detect_tailscale_ip


class TestTelegramNotifier(unittest.TestCase):
    def setUp(self):
        self.sent_messages = []
        self.cfg = {
            "telegram": {
                "enabled": True,
                "bot_token": "123456:ABC-DEF1234ghIkl-zyx57W2v1u123ew11",
                "chat_id": "987654321",
                "tailscale_ip": "100.124.138.72",
                "tailscale_port": 8000,
                "events": {
                    "order_opened": True,
                    "order_closed": True,
                    "sl_breakeven_locked": True,
                    "auto_trading_toggle": True,
                    "rapid_scalp_toggle": True,
                    "cooldown_triggered": True,
                    "market_regime_changed": True,
                    "profit_target_reached": True,
                    "max_drawdown_tripped": True,
                    "mt5_connection_status": True,
                    "server_heartbeat_alert": True,
                },
            }
        }
        self.notifier = TelegramNotifier(self.cfg, port=8000)
        # Mock synchronous sender to capture outgoing HTML text
        self.notifier._send_payload_sync = lambda text: self.sent_messages.append(text) or {"ok": True}

    def test_tailscale_ip_detection(self):
        ip = detect_tailscale_ip()
        self.assertTrue(ip)
        self.assertEqual(self.notifier.tailscale_ip, "100.124.138.72")
        self.assertEqual(self.notifier.tailscale_url, "http://100.124.138.72:8000/")

    def test_order_opened_notification(self):
        order = {
            "order_id": "K79-TEST-BUY-01",
            "symbol": "XAUUSD",
            "side": "BUY",
            "lot_size": 0.05,
            "filled_price": 3715.50,
            "desired_stop_mt5": 3712.50,
            "desired_target_mt5": 3725.00,
            "broker_ticket": 99887766,
            "strategy_badge": "⚡ Rapid Fire",
            "actual_risk_usd": 15.00,
            "potential_profit_usd": 47.50,
            "reward_risk": 3.17,
        }
        self.notifier.notify_order_opened(order)
        self.assertEqual(len(self.sent_messages), 1)
        msg = self.sent_messages[0]
        self.assertIn("เปิดออเดอร์ใหม่ (BUY)", msg)
        self.assertIn("3715.50", msg)
        self.assertIn("#99887766", msg)
        self.assertIn("http://100.124.138.72:8000/", msg)

    def test_order_closed_notification(self):
        order = {
            "order_id": "K79-TEST-BUY-01",
            "symbol": "XAUUSD",
            "side": "BUY",
            "lot_size": 0.05,
            "filled_price": 3715.50,
            "close_price": 3721.00,
            "realized_pnl_usd": 27.50,
            "floating_pnl_r": 1.83,
            "broker_ticket": 99887766,
            "strategy_badge": "⚡ Rapid Fire",
            "close_reason": "TP_HIT",
            "management_note_th": "ชนเป้าหมายทำกำไรสมบูรณ์",
            "filled_ts": 1795090000,
            "closed_ts": 1795090120,
        }
        self.notifier.notify_order_closed(order, balance=1027.50, equity=1027.50)
        self.assertEqual(len(self.sent_messages), 1)
        msg = self.sent_messages[0]
        self.assertIn("ปิดทำกำไรสำเร็จ (PROFIT EXIT)", msg)
        self.assertIn("+$27.50 USD", msg)
        self.assertIn("$1027.50", msg)
        self.assertIn("http://100.124.138.72:8000/", msg)

    def test_sl_locked_notification(self):
        order = {
            "order_id": "K79-TEST-BUY-01",
            "symbol": "XAUUSD",
            "side": "BUY",
            "lot_size": 0.05,
            "filled_price": 3715.50,
            "broker_ticket": 99887766,
            "strategy_badge": "⚡ Rapid Fire",
            "management_note_th": "🛡️ Rapid Instant BE+: ดัน SL ล็อกหน้าทุน +$0.35 พ้นสเปรด",
        }
        self.notifier.notify_sl_locked(order, new_sl=3715.85, lock_label="Spread-Safe BE+")
        self.assertEqual(len(self.sent_messages), 1)
        msg = self.sent_messages[0]
        self.assertIn("ดัน SL กันหน้าทุน", msg)
        self.assertIn("3715.85", msg)
        self.assertIn("http://100.124.138.72:8000/", msg)

    def test_toggle_notifications(self):
        self.notifier.notify_auto_trading_toggle(True)
        self.notifier.notify_rapid_scalp_toggle(False)
        self.assertEqual(len(self.sent_messages), 2)
        self.assertIn("เปิดทำงาน (ENABLED)", self.sent_messages[0])
        self.assertIn("หยุดทำงาน (DISABLED)", self.sent_messages[1])

    def test_cooldown_and_regime_notifications(self):
        self.notifier.notify_cooldown_triggered("POST_REVERSAL_COOLDOWN", "⛔ พักโซนหลังเพิ่งชิงปิดหนีกลับตัว", 180)
        self.notifier.notify_market_regime_change("SIDEWAY", "STRONG_TREND_BREAKOUT", "BULLISH", 2.45, "HIGH_MOMENTUM")
        self.assertEqual(len(self.sent_messages), 2)
        self.assertIn("Safety Cooldown", self.sent_messages[0])
        self.assertIn("ตรวจพบการระเบิดเทรนด์ (Trend Breakout)", self.sent_messages[1])

    def test_profit_target_and_mt5_connection(self):
        self.notifier.notify_daily_profit_target_reached(today_pnl=32.50, target_pnl=30.00, balance=1032.50)
        self.notifier.notify_mt5_connection(False, "ขาดหายไป 30 วินาที")
        self.notifier.notify_mt5_connection(True, "Server: XMGlobal-MT5 9")
        self.assertEqual(len(self.sent_messages), 3)
        self.assertIn("กำไรแตะเป้าหมายประจำวันเรียบร้อย", self.sent_messages[0])
        self.assertIn("MT5 ขาดการเชื่อมต่อ", self.sent_messages[1])
        self.assertIn("MT5 EA เชื่อมต่อสำเร็จ", self.sent_messages[2])


if __name__ == "__main__":
    unittest.main()
