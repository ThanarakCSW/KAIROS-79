import os
import unittest
from engine.smc import (
    _evaluate_candle_timing_gate,
    _evaluate_dealing_zone_breakout,
    _find_opposing_chart_pattern,
    _evaluate_htf_wick_gate,
    build_trade_setup,
)
from engine.order_lifecycle import OrderLifecycleManager


class TestCandleTimingAndEarlyBE(unittest.TestCase):
    def setUp(self):
        os.environ["K79_TEST_MODE"] = "1"
        os.environ["K79_TEST_CANDLE_TIMING"] = "1"

    def tearDown(self):
        os.environ.pop("K79_TEST_CANDLE_TIMING", None)

    def test_candle_timing_gate_mid_candle_blocked(self):
        """At second 15 of an M5 bar (กลางแท่ง), entry must be BLOCKED."""
        bar_start = 1700000000  # aligned to 300
        cur_time = bar_start + 15  # 15 seconds into M5 candle
        bars = [{"t": bar_start, "o": 2000.0, "h": 2005.0, "l": 1999.0, "c": 2002.0, "v": 100}]

        is_tail, reason, meta = _evaluate_candle_timing_gate(
            timeframe="M5",
            bars=bars,
            current_time=cur_time,
        )
        self.assertFalse(is_tail)
        self.assertIn("รอจังหวะปลายแท่งเทียน", reason)
        self.assertEqual(meta["elapsed_sec"], 15)
        self.assertEqual(meta["remaining_sec"], 285)

    def test_candle_timing_gate_tail_allowed(self):
        """At second 295 of an M5 bar (ปลายแท่ง 5 วินาทีสุดท้าย), entry must be ALLOWED."""
        bar_start = 1700000000
        cur_time = bar_start + 295  # 5 seconds before close
        bars = [{"t": bar_start, "o": 2000.0, "h": 2005.0, "l": 1999.0, "c": 2002.0, "v": 100}]

        is_tail, reason, meta = _evaluate_candle_timing_gate(
            timeframe="M5",
            bars=bars,
            current_time=cur_time,
        )
        self.assertTrue(is_tail)
        self.assertIn("จังหวะปลายแท่งเทียน", reason)
        self.assertEqual(meta["remaining_sec"], 5)

    def test_candle_timing_gate_mid_candle_at_41s_before_close_blocked(self):
        """At second 259 (41s before close like #1133519115), entry must be BLOCKED as mid-candle."""
        bar_start = 1700000000
        cur_time = bar_start + 259  # 41 seconds before close
        bars = [{"t": bar_start, "o": 2000.0, "h": 2005.0, "l": 1999.0, "c": 2002.0, "v": 100}]

        is_tail, reason, meta = _evaluate_candle_timing_gate(
            timeframe="M5",
            bars=bars,
            current_time=cur_time,
        )
        self.assertFalse(is_tail)
        self.assertIn("รอจังหวะปลายแท่งเทียน", reason)
        self.assertEqual(meta["remaining_sec"], 41)

    def test_dealing_zone_breakout_blocked_when_inside_range(self):
        """If price is inside range (e.g. 3527 > range low 3521), SELL in Discount is rejected."""
        structure_res = {"current_price": 3527.71, "dealing_range": {"low": 3521.00, "high": 3550.00}}
        mtf_res = {
            "mtf_regime": {"is_mtf_breakout": True, "breakout_tfs": ["H1"]},
            "overall_bias": "BEARISH",
        }
        is_ok, reason = _evaluate_dealing_zone_breakout(
            target_side="SELL",
            structure_res=structure_res,
            mtf_res=mtf_res,
            breaks=[],
            active_pat=None,
        )
        self.assertFalse(is_ok)
        self.assertIn("ราคายังลอยอยู่เหนือกรอบล่าง", reason)

    def test_candle_timing_gate_immediate_new_bar_allowed(self):
        """At second 5 of a new M5 bar (เปิดแท่งใหม่), entry must be ALLOWED."""
        bar_start = 1700000000
        cur_time = bar_start + 5
        bars = [{"t": bar_start, "o": 2000.0, "h": 2005.0, "l": 1999.0, "c": 2002.0, "v": 100}]

        is_tail, reason, meta = _evaluate_candle_timing_gate(
            timeframe="M5",
            bars=bars,
            current_time=cur_time,
        )
        self.assertTrue(is_tail)
        self.assertIn("เปิดแท่งใหม่ยืนยัน", reason)

    def test_opposing_chart_pattern_blocks_dealing_zone_breakout(self):
        """If price is in Discount, but Bullish Double Bottom (Score 85) is active, SELL is rejected."""
        structure_res = {"current_price": 2000.0, "dealing_range": {"low": 1990.0, "high": 2030.0}}
        active_pat = {
            "name_th": "ดับเบิลบอททอม (W-Pattern)",
            "bias": "BULLISH",
            "confluence_score": 85,
            "status": "forming",
        }
        # MTF claims breakout in BEARISH direction
        mtf_res = {
            "mtf_regime": {"is_mtf_breakout": True, "breakout_tfs": ["H1"]},
            "overall_bias": "BEARISH",
        }
        is_ok, reason = _evaluate_dealing_zone_breakout(
            target_side="SELL",
            structure_res=structure_res,
            mtf_res=mtf_res,
            breaks=[],
            active_pat=active_pat,
        )
        self.assertFalse(is_ok)

    def test_opposing_chart_pattern_target_reached_does_not_veto(self):
        """If opposing Bear Flag target was 3507, and price plunged to 3502, it is exhausted and does NOT veto BUY."""
        active_pat = {
            "name_th": "ธงหมี (Bear Flag)",
            "bias": "BEARISH",
            "confluence_score": 78,
            "status": "breakout",
            "target": 3507.41,
            "base_level": 3528.00,
        }
        mtf_res = {
            "timeframes": {
                "M30": {"active_chart_pattern": active_pat}
            }
        }
        # Price is at 3502.63 (target 3507 has been fulfilled and exceeded)
        opp_pat = _find_opposing_chart_pattern(
            want_bias="BULLISH",
            primary_pat=None,
            mtf_res=mtf_res,
            min_score=72,
            current_price=3502.63,
        )
        self.assertIsNone(opp_pat)

    def test_liquidity_sweep_discount_exempts_htf_wick_gate(self):
        """When sweeping liquidity in Discount, HTF upper wicks from the drop do not block BUY."""
        mtf_res = {
            "mtf_wick_rejection": {
                "block_buy_by_htf_wick": True,
                "block_buy_reason_th": "⛔ บล็อก BUY จากไส้เทียน MTF: พบแท่งเทียนทิ้งไส้บนยาว",
            }
        }
        # Normal check: blocked
        blocked, reason = _evaluate_htf_wick_gate("BUY", mtf_res, is_sweep_reversal=False)
        self.assertTrue(blocked)

        # Sweep reversal in Discount: exempted!
        blocked_exempt, _ = _evaluate_htf_wick_gate("BUY", mtf_res, is_sweep_reversal=True)
        self.assertFalse(blocked_exempt)

    def test_liquidity_sweep_reversal_buy_in_discount_allowed(self):
        """Gold plunging to 3502 in Discount with Bullish Reversal candle must ALLOW BUY trade."""
        now_ts = 1795207800
        bars = [
            {"t": now_ts - 300, "o": 3518.0, "h": 3520.0, "l": 3502.63, "c": 3506.0, "v": 200},
            {"t": now_ts, "o": 3506.12, "h": 3519.0, "l": 3505.50, "c": 3518.79, "v": 250},
        ]
        structure_res = {
            "current_price": 3518.79,
            "atr14": 4.50,
            "timeframe": "M5",
            "trend": {"direction": "BEARISH", "bias": "BEARISH"},
            "candle_behavior": {
                "dealing_range": {"low": 3502.63, "high": 3550.00, "zone": "DISCOUNT"},
                "bullish_pressure_pct": 75.0,
                "bearish_pressure_pct": 25.0,
                "wick_dominance": "BUYER_ABSORPTION",
                "live_signal": {
                    "has_signal": True,
                    "signal_bias": "BULLISH",
                    "category": "REVERSAL",
                    "strength": 82,
                    "label_th": "Bullish Engulfing (กลืนกินขาขึ้น)",
                    "pattern": "BULLISH_ENGULFING",
                    "rejection_price": 3502.63,
                },
            },
        }
        mtf_res = {
            "overall_bias": "BEARISH",
            "mtf_wick_rejection": {
                "block_buy_by_htf_wick": True,
                "block_buy_reason_th": "⛔ บล็อก BUY จากไส้เทียน MTF",
            },
        }
        sweeps = [
            {
                "type": "LIQUIDITY_SWEEP",
                "side_swept": "SELL_SIDE_LOW",
                "implication": "BULLISH_REVERSAL",
                "level": 3506.0,
                "wick_extreme": 3502.63,
            }
        ]
        setup = build_trade_setup(
            structure_res=structure_res,
            obs=[],
            fvgs=[],
            breaks=[],
            sweeps=sweeps,
            liquidity_pools=[],
            spread_usd=0.55,
            mtf_res=mtf_res,
            trading_style="rapid_fire",
            symbol="XAUUSD",
            bars=bars,
            timeframe="M5",
        )
        # Should generate a valid BUY setup without being blocked by HTF wick or counter-trend veto
        self.assertEqual(setup.get("side"), "BUY")
        self.assertFalse(setup.get("htf_wick_blocked"))
        self.assertFalse(setup.get("counter_trend_blocked", False))
        self.assertTrue(setup.get("safe_counter_scalp", False))

    def test_rapid_fire_stage0_half_risk_reduction_at_50_cents(self):
        """Rapid Fire must tighten SL by 50% at +$0.50 profit."""
        import time
        now_ts = int(time.time())
        mgr = OrderLifecycleManager()
        mgr.active_orders = []
        mgr.order_history = []
        order = {
            "order_id": "TEST-RAP-SELL-1",
            "broker_ticket": 123456,
            "symbol": "XAUUSD",
            "side": "SELL",
            "status": "FILLED",
            "strategy_mode": "RAPID_FIRE",
            "lot_size": 0.01,
            "contract_size": 100.0,
            "pip_digits": 2,
            "filled_price": 3540.00,
            "entry_mt5": 3540.00,
            "stop_mt5": 3544.00,
            "initial_stop_mt5": 3544.00,
            "initial_sl_dist": 4.00,
            "target_mt5": 3530.00,
            "initial_tp_dist": 10.00,
            "tp1_mt5": 3535.00,
            "breakeven_sl_mt5": 3539.65,
            "be_lock_usd_dist": 0.35,
            "ratchet_stage": 0,
            "highest_pnl_usd": 0.52,
            "lowest_price_reached": 3539.48,
            "created_ts": now_ts,
            "filled_ts": now_ts,
            "desired_stop_mt5": 3544.00,
            "mt5_real_pnl_usd": 0.52,
            "mt5_real_pnl_ts": now_ts,
        }
        mgr.active_orders.append(order)

        # Update price to 3539.50
        mgr.update_price_tick(3539.50, symbol="XAUUSD")

        # Desired stop should be tightened from 3544.00 to 3542.00 (half of 4.00)
        self.assertLess(order["desired_stop_mt5"], 3544.00)
        self.assertAlmostEqual(order["desired_stop_mt5"], 3542.00, places=1)
        self.assertEqual(order["ratchet_stage"], 0)

    def test_rapid_fire_stage1_breakeven_at_healthy_progress(self):
        """Rapid Fire gives room to breathe and locks Spread-Safe BE+ at >= 50% TP progress or >= $1.50 profit."""
        import time
        now_ts = int(time.time())
        mgr = OrderLifecycleManager()
        mgr.active_orders = []
        mgr.order_history = []
        order = {
            "order_id": "TEST-RAP-SELL-2",
            "broker_ticket": 123457,
            "symbol": "XAUUSD",
            "side": "SELL",
            "status": "FILLED",
            "strategy_mode": "RAPID_FIRE",
            "lot_size": 0.01,
            "contract_size": 100.0,
            "pip_digits": 2,
            "filled_price": 3540.00,
            "entry_mt5": 3540.00,
            "stop_mt5": 3544.00,
            "initial_stop_mt5": 3544.00,
            "initial_sl_dist": 4.00,
            "target_mt5": 3530.00,
            "initial_tp_dist": 10.00,
            "tp1_mt5": 3535.00,
            "breakeven_sl_mt5": 3539.65,
            "be_lock_usd_dist": 0.35,
            "ratchet_stage": 0,
            "highest_pnl_usd": 0.70,
            "lowest_price_reached": 3539.30,
            "created_ts": now_ts,
            "filled_ts": now_ts,
            "desired_stop_mt5": 3544.00,
            "mt5_real_pnl_usd": 0.70,
            "mt5_real_pnl_ts": now_ts,
        }
        mgr.active_orders.append(order)

        # 1. At only +$0.70 on a 10.00 TP order (7% TP), BE should NOT be triggered yet to prevent premature stopout!
        mgr.update_price_tick(3539.30, symbol="XAUUSD")
        self.assertFalse(order.get("sl_moved_breakeven", False))

        # 2. When profit reaches >= $1.50 (or 50% TP), Spread-Safe BE+ is locked safely
        order["mt5_real_pnl_usd"] = 1.60
        order["highest_pnl_usd"] = 1.60
        order["lowest_price_reached"] = 3538.40
        mgr.update_price_tick(3538.40, symbol="XAUUSD")

        self.assertTrue(order.get("sl_moved_breakeven"))
        self.assertLessEqual(order["desired_stop_mt5"], 3540.00)
        self.assertEqual(order["ratchet_stage"], 1)


if __name__ == "__main__":
    unittest.main()
