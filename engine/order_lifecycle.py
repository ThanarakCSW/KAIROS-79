#!/usr/bin/env python3
"""Active Order Lifecycle & Position Tracking Engine (order_lifecycle.py).

Provides persistent, deterministic state management for XAU/USD trade plans:
  1. Prevents entry levels from jumping or vanishing when subsequent candles form.
  2. Tracks the full life cycle of trade orders:
     - PENDING: Waiting for market price to touch and fill the Pending Limit entry.
     - FILLED: Order executed (Market or Limit filled); tracks live floating PnL in USD and R.
     - TP1_REACHED: Partial profit banked (50%), SL moved to Break-Even.
     - CLOSED_TP2: Full target reached (+R:R win).
     - CLOSED_BREAKEVEN: Protected stop hit (+0.50R net win).
     - CLOSED_SL: Stop Loss hit (-1.00R loss).
     - CANCELLED: Setup invalidated or target reached before entry ever got filled.
  3. Supports both Instant Market Execution (เข้าทันทีที่ราคาปัจจุบัน) and Pending Limit (ดักเข้าล่วงหน้า).
  4. Automatically persists active trade state to `active_order.json` across server restarts.
"""

import datetime
import json
import math
import os
import threading
import time
from typing import Any, Dict, List, Optional

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ORDER_FILE_PATH = os.path.join(ROOT_DIR, "active_order.json")
BKK_TZ = datetime.timezone(datetime.timedelta(hours=7))


def r2(val: Optional[float]) -> float:
    if val is None or math.isnan(val) or math.isinf(val):
        return 0.0
    return round(float(val), 2) + 0.0


def _now_bkk_str(ts: Optional[int] = None) -> str:
    now_ts = int(ts or time.time())
    dt = datetime.datetime.fromtimestamp(now_ts, tz=BKK_TZ)
    return dt.strftime("%d/%m %H:%M:%S น.")


class OrderLifecycleManager:
    """Manages active trade order life cycle, price updates, floating PnL, and persistence.
    Supports single or multiple concurrent orders for recovery/DCA (แก้ไม้) or scale-in (ทำกำไรเพิ่ม)."""

    def __init__(self, persistence_path: Optional[str] = None):
        self.file_path = persistence_path or ORDER_FILE_PATH
        self.active_orders: List[Dict[str, Any]] = []
        self.active_order: Optional[Dict[str, Any]] = None
        self.order_history: List[Dict[str, Any]] = []
        self._last_event: Optional[Dict[str, Any]] = None
        self.last_order_add_ts: int = 0
        self.pending_ea_actions: List[Dict[str, Any]] = []
        self._io_lock = threading.Lock()
        self.notifier: Optional[Any] = None
        self.load_from_disk()

    @property
    def last_event(self) -> Optional[Dict[str, Any]]:
        return self._last_event

    @last_event.setter
    def last_event(self, ev: Optional[Dict[str, Any]]) -> None:
        self._last_event = ev
        if ev:
            self._dispatch_lifecycle_event(ev)

    @staticmethod
    def _has_valid_broker_ticket(order: Optional[Dict[str, Any]]) -> bool:
        if not order:
            return False
        tk = str(order.get("broker_ticket") or "").strip()
        return bool(tk and tk.isdigit() and int(tk) > 0)

    def _dispatch_lifecycle_event(self, event: Dict[str, Any]) -> None:
        """Route lifecycle events safely to external notifier (e.g. Telegram) without blocking."""
        if not getattr(self, "notifier", None) or not event:
            return
        try:
            ev_type = str(event.get("type") or "")
            if ev_type in ("ORDER_PURGED_GHOST", "ORDER_CANCELLED", "NEW_ORDER_REGISTERED"):
                return

            ord_item = event.get("order")
            if not ord_item and event.get("order_id"):
                ord_item = next((o for o in self.active_orders if o.get("order_id") == event["order_id"]), None)
                if not ord_item:
                    ord_item = next((h for h in reversed(self.order_history) if h.get("order_id") == event["order_id"]), None)
            if not ord_item:
                ord_item = self.active_order or {}

            if ev_type in ("ORDER_FILLED", "MT5_ORDER_ADOPTED"):
                if self._has_valid_broker_ticket(ord_item):
                    self.notifier.notify_order_opened(ord_item)
            elif ev_type in ("BREAKEVEN_LOCKED", "TRAILING_STOP_UPDATED"):
                if self._has_valid_broker_ticket(ord_item):
                    new_sl = float(event.get("new_sl") or event.get("be_sl") or ord_item.get("desired_stop_mt5") or 0.0)
                    label = str(event.get("message") or ord_item.get("management_note_th") or "")
                    self.notifier.notify_sl_locked(ord_item, new_sl, label)
            elif (
                ev_type.startswith("TRADE_CLOSED")
                or ev_type.startswith("ORDER_CLOSED")
                or ev_type == "MT5_ORDER_CLOSED"
                or "CLOSED" in str(ord_item.get("status") or "")
            ):
                raw_reason = str(
                    event.get("close_reason")
                    or event.get("reason")
                    or ord_item.get("close_reason")
                    or ord_item.get("status")
                    or ""
                ).upper()
                skip_tags = ("GHOST", "UNMATCHED", "PURGE", "CANCEL", "REJECTED", "FAILED", "SKIPPED", "TEST_CLEANUP")
                if self._has_valid_broker_ticket(ord_item) and not any(tag in raw_reason for tag in skip_tags):
                    self.notifier.notify_order_closed(ord_item)
        except Exception:
            pass

    @staticmethod
    def _normalize_bar_ts(raw_ts: Any, wall_ts: int) -> int:
        """Normalize MT5 UTC+2 (+7200s) bar/pattern timestamps back to UTC epoch."""
        try:
            t = int(raw_ts or 0)
        except (TypeError, ValueError):
            return 0
        if t <= 0:
            return 0
        if t > wall_ts + 60:
            t -= 7200
        return t

    @staticmethod
    def _recompute_order_anchors(order: Dict[str, Any], spread_usd: float = 0.56) -> None:
        """Keep breakeven_sl_mt5, initial_sl_dist, and initial_tp_dist strictly aligned
        with the REAL filled_price and clear live broker spread + slippage."""
        side = str(order.get("side") or "").upper()
        sym = str(order.get("symbol") or "XAUUSD").upper()
        is_forex = ("EUR" in sym or "GBP" in sym or ("USD" in sym and "XAU" not in sym and "BTC" not in sym))
        is_btc = "BTC" in sym
        pip_digits = int(order.get("pip_digits") or (5 if is_forex else 2))
        entry = float(order.get("filled_price") or order.get("entry_mt5") or 0.0)
        if entry <= 0.0 or side not in ("BUY", "SELL"):
            return

        is_smc = str(order.get("strategy_mode") or "").upper() == "SMC_SWING"
        # Dynamic spread-safe BE+ lock: clears XM spread + fast M1 stop slippage so BE NEVER closes red!
        # Gold: Rapid Fire locks +$0.35 (covers spread, triggers instantly at +$0.50); SMC locks +$0.50
        if is_forex:
            be_lock = max(0.00025, round(spread_usd * 0.85, pip_digits))
        elif is_btc:
            be_lock = max(35.0, round(spread_usd * 0.85, pip_digits))
        else:
            if is_smc:
                be_lock = max(0.50, round(max(0.0, float(spread_usd)) * 0.85, pip_digits))
            else:
                be_lock = max(0.35, round(min(0.40, max(0.0, float(spread_usd)) * 0.70), pip_digits))

        be_sl = round(entry + be_lock, pip_digits) if side == "BUY" else round(entry - be_lock, pip_digits)
        order["breakeven_sl_mt5"] = be_sl
        order["be_lock_usd_dist"] = be_lock

        init_sl = float(order.get("initial_stop_mt5") or order.get("stop_mt5") or 0.0)
        if init_sl > 0.0:
            sl_d = abs(entry - init_sl)
            if sl_d > 0.0:
                order["initial_sl_dist"] = round(sl_d, pip_digits)

        init_tp = float(order.get("initial_target_mt5") or order.get("target_mt5") or 0.0)
        if init_tp > 0.0:
            order["initial_target_mt5"] = round(init_tp, pip_digits)
            tp_d = abs(init_tp - entry)
            if tp_d > 0.0:
                order["initial_tp_dist"] = round(tp_d, pip_digits)

    def queue_ea_action(
        self,
        action_type: str,
        payload: Dict[str, Any],
        signal_id: str,
    ) -> None:
        """Append an EA bridge action to the outbound queue without dropping sibling order events."""
        for existing in self.pending_ea_actions:
            if existing.get("signal_id") == signal_id:
                return
        self.pending_ea_actions.append(
            {
                "action_type": action_type,
                "payload": dict(payload),
                "signal_id": signal_id,
            }
        )

    def drain_pending_ea_actions(self) -> List[Dict[str, Any]]:
        """Atomically pop and return all queued EA actions."""
        if not self.pending_ea_actions:
            return []
        actions = list(self.pending_ea_actions)
        self.pending_ea_actions.clear()
        return actions

    def _sync_primary(self) -> None:
        """Keep active_orders clean and synchronize active_order to the primary slot."""
        self.active_orders = [o for o in self.active_orders if o.get("status") in ("PENDING", "FILLED")]
        self.active_order = self.active_orders[0] if self.active_orders else None

    def load_from_disk(self) -> None:
        """Restore active orders from disk so open positions are never lost on restart."""
        if not os.path.exists(self.file_path):
            return
        try:
            with open(self.file_path, encoding="utf-8") as fh:
                doc = json.load(fh)
            if isinstance(doc, dict):
                act_list = doc.get("active_orders")
                if isinstance(act_list, list) and act_list:
                    self.active_orders = [
                        o for o in act_list if isinstance(o, dict) and o.get("status") in ("PENDING", "FILLED")
                    ]
                elif doc.get("active_order"):
                    act = doc.get("active_order")
                    if isinstance(act, dict) and act.get("status") in ("PENDING", "FILLED"):
                        self.active_orders = [act]
                self._sync_primary()
                hist = doc.get("order_history")
                if isinstance(hist, list):
                    clean_hist = []
                    ghost_removed = False
                    for h in hist:
                        if not isinstance(h, dict):
                            continue
                        h_stat = str(h.get("status") or "").upper()
                        h_reas = str(h.get("close_reason") or "").upper()
                        is_ghost = ("GHOST" in h_stat or "GHOST" in h_reas or "PURGE" in h_stat or "PURGE" in h_reas)
                        if is_ghost and not self._has_valid_broker_ticket(h):
                            ghost_removed = True
                            continue
                        clean_hist.append(h)
                    self.order_history = clean_hist[-50:]
                    if ghost_removed:
                        self.save_to_disk()
        except Exception:
            pass

    def save_to_disk(self) -> None:
        """Atomically and thread-safely persist active order state and recent trade history."""
        with self._io_lock:
            try:
                self._sync_primary()
                payload = {
                    "saved_at_bkk": _now_bkk_str(),
                    "active_order": self.active_order,
                    "active_orders": self.active_orders,
                    "order_history": self.order_history[-50:],
                }
                tmp = f"{self.file_path}.{os.getpid()}.{threading.get_ident()}.tmp"
                with open(tmp, "w", encoding="utf-8") as fh:
                    json.dump(payload, fh, indent=2, ensure_ascii=False)
                    fh.write("\n")
                os.replace(tmp, self.file_path)
            except Exception:
                pass

    def check_recent_zone_cooldown(
        self,
        symbol: str,
        side: str,
        entry_price: float,
        now_ts: Optional[int] = None,
        strategy_mode: str = "RAPID_FIRE",
    ) -> Dict[str, Any]:
        """Prevent re-entering the exact same price zone where a recent trade just hit SL
        (5 min for Rapid Fire / 10 min for SMC Swing) or just exited via Reversal Profit Lock (3 min)."""
        sym_u = (symbol or "XAUUSD").upper()
        side_u = (side or "").upper()
        cur_ts = int(now_ts or time.time())
        is_smc = "SMC" in str(strategy_mode or "").upper()
        sl_cooldown_sec = 600 if is_smc else 300  # 5 min for M1 Rapid Fire, 10 min for M15 SMC Swing
        is_btc = "BTC" in sym_u
        is_forex = ("EUR" in sym_u or "GBP" in sym_u or ("USD" in sym_u and "XAU" not in sym_u and not is_btc))

        sl_zone_radius = 35.0 if is_btc else (0.0020 if is_forex else 3.00)
        sl_close_radius = 25.0 if is_btc else (0.0015 if is_forex else 2.50)
        rev_zone_radius = 20.0 if is_btc else (0.0012 if is_forex else 1.80)

        # If the most recent trade on this side was profitable (e.g. green scalp or BE+ profit),
        # the market direction is working — do NOT let older losses block continuous trading!
        for prev_check in reversed(self.order_history[-10:]):
            if (
                str(prev_check.get("symbol") or "XAUUSD").upper() == sym_u
                and str(prev_check.get("side") or "").upper() == side_u
                and str(prev_check.get("status") or "").upper() not in ("CANCELLED", "REJECTED", "CLOSED_TEST_CLEANUP")
            ):
                if float(prev_check.get("realized_pnl_usd") or 0.0) > 0.0:
                    return {"blocked": False, "rule": "", "reason_th": ""}
                break

        for prev in reversed(self.order_history[-25:]):
            p_sym = str(prev.get("symbol") or "XAUUSD").upper()
            p_side = str(prev.get("side") or "").upper()
            if p_sym != sym_u or p_side != side_u:
                continue
            p_status = str(prev.get("status") or "").upper()
            if p_status in ("CANCELLED", "REJECTED", "CLOSED_TEST_CLEANUP") or "GHOST" in p_status:
                continue

            closed_ts = int(prev.get("closed_ts") or prev.get("created_ts") or 0)
            if closed_ts <= 0 or closed_ts > cur_ts + 60:
                continue
            age_sec = max(0, cur_ts - closed_ts)
            prev_entry = float(prev.get("filled_price") or prev.get("entry_mt5") or 0.0)
            prev_close = float(prev.get("close_price") or prev_entry)
            pnl_usd = float(prev.get("realized_pnl_usd") or 0.0)
            close_reason = str(prev.get("close_reason") or "").upper()

            # Rule 1: SL / Loss-Zone Guard (5 min Rapid / 10 min SMC, within ±$3.00 of losing entry or ±$2.50 of SL close)
            if pnl_usd < -0.10 and age_sec < sl_cooldown_sec:
                d_entry = abs(entry_price - prev_entry) if prev_entry > 0 else 999999.0
                d_close = abs(entry_price - prev_close) if prev_close > 0 else 999999.0
                if d_entry <= sl_zone_radius or d_close <= sl_close_radius:
                    mins_left = max(1, (sl_cooldown_sec - age_sec + 59) // 60)
                    return {
                        "blocked": True,
                        "rule": "SL_LOSS_ZONE_GUARD",
                        "reason_th": (
                            f"⛔ กันเข้าซ้ำโซนเดิมที่เพิ่งชน SL ({side_u} @ {prev_entry:.2f}, ขาดทุน ${pnl_usd:.2f}): "
                            f"ราคาปัจจุบัน {entry_price:.2f} ยังติดโซนเดิม — รอฉีกพ้น ${sl_zone_radius:.2f} หรือพักอีก ~{mins_left} นาที"
                        ),
                    }

            # Rule 2: Post-Reversal-Exit Cooldown (3 min / 180s, within ±$1.80 of reversal exit)
            if ("REVERSAL" in close_reason or "REVERSAL" in p_status) and age_sec < 180:
                d_rev = abs(entry_price - prev_close) if prev_close > 0 else 999999.0
                if d_rev <= rev_zone_radius:
                    secs_left = max(1, 180 - age_sec)
                    return {
                        "blocked": True,
                        "rule": "POST_REVERSAL_COOLDOWN",
                        "reason_th": (
                            f"⛔ พักโซนหลังเพิ่งชิงปิดหนีกลับตัว ({side_u} @ {prev_close:.2f}): "
                            f"งดยิงทิศเดิมซ้ำจุดเดิมอีก {secs_left} วินาที หรือรอราคาฉีกพ้น ${rev_zone_radius:.2f}"
                        ),
                    }

        return {"blocked": False, "rule": "", "reason_th": ""}

    def has_active_order(self, symbol: Optional[str] = None, strategy_mode: Optional[str] = None) -> bool:
        """Check if any order is currently active (waiting for fill or currently live in MT5).
        If symbol is provided, checks active orders specifically for that symbol.
        If strategy_mode is provided, checks active orders specifically for that strategy."""
        if symbol and strategy_mode:
            sym_u = symbol.upper()
            mode_u = strategy_mode.upper()
            return bool(any(
                o.get("status") in ("PENDING", "FILLED")
                and o.get("symbol", "XAUUSD").upper() == sym_u
                and str(o.get("strategy_mode", "SMC_SWING")).upper() == mode_u
                for o in self.active_orders
            ))
        if symbol:
            sym_u = symbol.upper()
            return bool(any(o.get("status") in ("PENDING", "FILLED") and o.get("symbol", "XAUUSD").upper() == sym_u for o in self.active_orders))
        return bool(any(o.get("status") in ("PENDING", "FILLED") for o in self.active_orders))

    def register_trade_setup(
        self,
        risk_ticket: Dict[str, Any],
        smc_setup: Optional[Dict[str, Any]] = None,
        current_price: float = 0.0,
        timeframe: str = "M5",
        trading_style: str = "intraday",
        force_replace: bool = False,
        symbol: Optional[str] = None,
        strategy_mode: Optional[str] = None,
        **kwargs,
    ) -> Optional[Dict[str, Any]]:
        """Register a new trade setup into active tracking.
        Supports Unified Multi-Strategy Engine: allows simultaneous active orders from SMC_SWING and RAPID_FIRE."""
        setup = smc_setup or kwargs.get("trade_setup") or kwargs.get("smc") or {}
        sym = str(symbol or risk_ticket.get("symbol") or setup.get("symbol") or "XAUUSD").upper()

        # Determine explicit strategy tag and badge
        style_l = str(strategy_mode or kwargs.get("strategy_mode") or trading_style or "").lower()
        if "rapid" in style_l:
            strat_tag = "RAPID_FIRE"
            badge_th = "⚡ Rapid Fire"
            strat_prefix = "RAP"
        elif "runner" in style_l:
            strat_tag = "PROMOTED_RUNNER"
            badge_th = "👑 Promoted Runner"
            strat_prefix = "RUN"
        else:
            strat_tag = "SMC_SWING"
            badge_th = "🏛️ SMC Swing"
            strat_prefix = "SMC"

        # Check if an order for this specific strategy_mode is already active on this symbol
        if not force_replace:
            existing_for_mode = [
                o for o in self.active_orders
                if o.get("symbol", "XAUUSD").upper() == sym
                and str(o.get("strategy_mode", "SMC_SWING")).upper() == strat_tag
                and o.get("status") in ("PENDING", "FILLED")
            ]
            if existing_for_mode:
                return existing_for_mode[0]
            # Cap total concurrent active orders across all modes to 10
            if len(self.active_orders) >= 10:
                return None

        # Only accept setups that passed risk gate and have a valid direction & non-zero lot size
        if str(risk_ticket.get("verdict") or "").upper() == "REJECT":
            return None
        if float(risk_ticket.get("lot_size") or 0.0) <= 0.0:
            return None
        side = str(risk_ticket.get("side") or setup.get("side") or "").upper()
        if side not in ("BUY", "SELL"):
            return None

        # Check if setup is market execution or pending limit
        exec_type = str(setup.get("execution_type") or risk_ticket.get("execution_type") or "LIMIT").upper()
        if "NOW" in str(setup.get("order_type") or "") or "NOW" in str(risk_ticket.get("order_type") or ""):
            exec_type = "MARKET"

        is_crypto = "BTC" in sym
        is_forex = ("EUR" in sym or "GBP" in sym or ("USD" in sym and "XAU" not in sym and not is_crypto))
        pip_digits = int(risk_ticket.get("pip_digits") or (5 if is_forex else 2))
        def_contract_size = 1.0 if is_crypto else (100000.0 if is_forex else 100.0)
        contract_size = float(risk_ticket.get("contract_size") or def_contract_size)
        point_size = float(risk_ticket.get("point_size") or (0.00001 if is_forex else 0.01))

        def r_sym(v: Optional[float]) -> float:
            if v is None or math.isnan(v) or math.isinf(v):
                return 0.0
            return round(float(v), pip_digits) + 0.0

        entry_mt5 = r_sym(risk_ticket.get("entry_mt5") or current_price)
        stop_mt5 = r_sym(risk_ticket.get("stop_mt5"))
        tp1_mt5 = r_sym(risk_ticket.get("tp1_mt5"))
        target_mt5 = r_sym(risk_ticket.get("target_mt5"))
        lot_size = float(risk_ticket.get("lot_size") or 0.01)
        actual_risk_usd = float(risk_ticket.get("actual_risk_usd") or round(lot_size * abs(entry_mt5 - (stop_mt5 or entry_mt5)) * contract_size, 2))
        reward_risk = float(risk_ticket.get("reward_risk") or 1.5)

        now_ts = int(time.time())
        order_id = f"K79-{sym}-{strat_prefix}-{side}-{now_ts}"

        is_filled = exec_type == "MARKET"
        initial_status = "FILLED" if is_filled else "PENDING"
        order_type_str = f"{side} NOW (Market)" if is_filled else f"{side} LIMIT"

        order = {
            "order_id": order_id,
            "order_index": len(self.active_orders) + 1,
            "symbol": sym,
            "pip_digits": pip_digits,
            "contract_size": contract_size,
            "point_size": point_size,
            "side": side,
            "strategy_mode": strat_tag,
            "strategy_badge": badge_th,
            "comment": f"K79-{strat_prefix}-{side}",
            "purpose": "INITIAL",
            "purpose_th": f"ไม้หลัก ({badge_th})",
            "execution_type": exec_type,
            "order_type": order_type_str,
            "status": initial_status,
            "timeframe": timeframe,
            "trading_style": trading_style,
            "is_robot_scalper": bool((strat_tag == "ROBOT_SCALP" or trading_style == "robot_scalper") and strat_tag != "SMC_SWING"),
            "is_rapid_fire": bool((strat_tag == "RAPID_FIRE" or trading_style == "rapid_fire_test") and strat_tag != "SMC_SWING"),
            "market_regime": setup.get("market_regime") or risk_ticket.get("market_regime") or "TRENDING",
            "is_sideway": bool(setup.get("is_sideway") or risk_ticket.get("is_sideway")),
            "regime_label_th": setup.get("regime_label_th") or risk_ticket.get("regime_label_th") or "",
            "setup_archetype": setup.get("setup_archetype") or risk_ticket.get("setup_archetype") or "ORDER_BLOCK_PULLBACK",
            "archetype_label_th": setup.get("archetype_label_th") or risk_ticket.get("archetype_label_th") or f"{badge_th} Entry",
            "entry_style": setup.get("entry_style") or "",
            "is_counter_trend": bool(setup.get("is_counter_trend", False)),
            "volume_tpsl_scaling": setup.get("volume_tpsl_scaling") or {},
            "ai_features": setup.get("ai_features") or {},
            "ai_memory_eval": setup.get("ai_memory_eval") or {},
            "entry_mt5": entry_mt5,
            "stop_mt5": stop_mt5,
            "initial_stop_mt5": stop_mt5,
            "initial_sl_dist": abs(entry_mt5 - stop_mt5),
            "initial_target_mt5": target_mt5,
            "initial_tp_dist": abs(target_mt5 - entry_mt5),
            "desired_stop_mt5": stop_mt5,
            "desired_target_mt5": target_mt5,
            "ratchet_stage": 0,
            "tp_compression_stage": 0,
            "trailing_step_index": 0,
            "tp1_mt5": tp1_mt5,
            "target_mt5": target_mt5,
            "breakeven_sl_mt5": r_sym(risk_ticket.get("breakeven_sl_mt5") or entry_mt5),
            "scenario_b_reentry_mt5": r_sym(risk_ticket.get("scenario_b_reentry_mt5") or stop_mt5),
            "scenario_c_invalidation_mt5": r_sym(risk_ticket.get("scenario_c_invalidation_mt5") or stop_mt5),
            "lot_size": lot_size,
            "actual_risk_usd": actual_risk_usd,
            "potential_profit_usd": float(risk_ticket.get("potential_profit_usd") or 100.0),
            "reward_risk": reward_risk,
            "confluence_score": int(setup.get("confluence_score") or 70),
            "confluence_factors": list(setup.get("confluence_factors") or []),
            "allocation_factor": float(setup.get("allocation_factor") or 1.0),
            "mtf_sr_context": setup.get("mtf_sr_context") or {},
            "candle_signal": setup.get("candle_signal") or {},
            "candle_timing": setup.get("candle_timing") or {},
            "pattern_signal": setup.get("pattern_signal") or {},
            "created_ts": now_ts,
            "created_bkk": _now_bkk_str(now_ts),
            "filled_ts": now_ts if is_filled else None,
            "filled_price": entry_mt5 if is_filled else None,
            "tp1_hit": False,
            "tp1_hit_ts": None,
            "sl_moved_breakeven": False,
            "floating_pnl_usd": 0.0,
            "floating_pnl_r": 0.0,
            "highest_pnl_r": 0.0,
            "highest_pnl_usd": 0.0,
            "highest_tp_progress": 0.0,
            "lowest_pnl_r": 0.0,
            "closed_ts": None,
            "close_price": None,
            "close_reason": None,
            "management_note_th": (
                f"🚀 ออเดอร์เปิดแล้ว ({order_type_str}) — ตั้ง Stop Loss ที่ {stop_mt5} และ Take Profit ที่ {target_mt5}"
                if is_filled
                else f"⏳ ตั้งคำสั่ง {order_type_str} ที่ราคา {entry_mt5} ใน MT5 — รอราคาย่อมาเกี่ยวคำสั่ง (จุดเข้าคงเดิม ไม่เปลี่ยน)"
            ),
        }

        self._recompute_order_anchors(order)

        # Multi-Order / Twin Order Architecture:
        # User requested: "และถ้าอยากถือยาวก็ถือได้แต่ควรเปิดไม้เล็กด้วยไม้เล็กก็เก็บกำไรน้อยไปๆ"
        # When an SMC Swing order is registered, automatically spawn a twin Scalp Harvester order with TP1!
        new_orders = [order]
        twin_enabled = bool(kwargs.get("twin_order", True))
        if twin_enabled and strat_tag == "SMC_SWING" and tp1_mt5 > 0.0 and abs(tp1_mt5 - entry_mt5) >= 0.70:
            twin_id = f"K79-{sym}-TWN-{side}-{now_ts}"
            twin_order = dict(order)
            twin_order["order_id"] = twin_id
            twin_order["order_index"] = len(self.active_orders) + 2
            twin_order["strategy_badge"] = "⚡ Micro Scalp"
            twin_order["purpose"] = "SCALP_HARVEST"
            twin_order["purpose_th"] = "ไม้สเกลป์เก็บกำไรสั้น"
            twin_order["target_mt5"] = tp1_mt5
            twin_order["initial_target_mt5"] = tp1_mt5
            twin_order["initial_tp_dist"] = abs(tp1_mt5 - entry_mt5)
            twin_order["desired_target_mt5"] = tp1_mt5
            twin_order["comment"] = f"K79-TWN-{side}"
            twin_order["lot_size"] = round(min(lot_size, 0.01), 2)
            twin_order["management_note_th"] = (
                f"⚡ ไม้สเกลป์เก็บกำไรสั้น ({order_type_str}) — ตั้งเป้า TP1 ที่ {tp1_mt5} เพื่อเก็บกำไรเข้ากระเป๋าก่อน"
                if is_filled
                else f"⏳ ตั้งคำสั่ง {order_type_str} (ไม้สเกลป์เก็บกำไรสั้น) ที่ราคา {entry_mt5} — รอเก็บรอบสั้นที่ TP1 ({tp1_mt5})"
            )
            self._recompute_order_anchors(twin_order)
            new_orders.append(twin_order)

        # Remove previous order only for the same symbol AND the same strategy_mode
        self.active_orders = [
            o for o in self.active_orders
            if not (o.get("symbol", "XAUUSD").upper() == sym and str(o.get("strategy_mode", "SMC_SWING")).upper() == strat_tag)
        ] + new_orders
        self._sync_primary()
        self.last_event = {
            "type": "NEW_ORDER_REGISTERED",
            "order_id": order_id,
            "symbol": sym,
            "side": side,
            "status": initial_status,
            "message": (
                f"🔔 สัญญาณเข้าทันที ({sym}): {side} NOW @ {entry_mt5} (SL {stop_mt5} | TP {target_mt5})"
                if is_filled
                else f"🔔 สัญญาณตั้งดักล่วงหน้า ({sym}): {side} LIMIT @ {entry_mt5} (SL {stop_mt5} | TP {target_mt5})"
            ),
        }
        self.save_to_disk()
        return order

    def add_sub_order(
        self,
        purpose: str = "AUTO",
        execution_type: str = "MARKET",
        current_price: float = 0.0,
        entry_price: Optional[float] = None,
        stop_loss: Optional[float] = None,
        take_profit: Optional[float] = None,
        lot_size: Optional[float] = None,
        max_allowed: Optional[int] = None,
    ) -> Optional[Dict[str, Any]]:
        """Add a secondary order for DCA/Recovery (แก้ไม้) or Scale-in (ทำกำไรเพิ่ม).
        Supports up to 10 concurrent active orders in rapid fire demo mode, or 5 in normal modes."""
        if not self.has_active_order():
            return None

        primary = self.active_orders[0]
        is_rapid_order = bool(primary.get("is_rapid_fire")) or str(primary.get("trading_style") or "").lower() == "rapid_fire_test"
        is_robot_order = bool(primary.get("is_robot_scalper")) or str(primary.get("trading_style") or "").lower() == "robot_scalper"
        default_limit = 10 if is_rapid_order else 5
        order_cap = max_allowed if max_allowed is not None else default_limit
        if len(self.active_orders) >= order_cap:
            return None
        side = primary["side"]
        now_ts = int(time.time())
        idx = len(self.active_orders) + 1

        is_market = execution_type.upper() == "MARKET"
        actual_entry = r2(current_price if is_market else (entry_price or current_price))

        # Auto-determine purpose if AUTO:
        # If price is in drawdown vs primary entry -> RECOVERY (แก้ไม้)
        # If price is in profit vs primary entry -> SCALE_IN (ทำกำไรเพิ่ม)
        purp = purpose.upper()
        if purp == "AUTO":
            primary_entry = float(primary.get("filled_price") or primary.get("entry_mt5") or actual_entry)
            if side == "BUY":
                purp = "RECOVERY" if actual_entry < primary_entry else "SCALE_IN"
            else:
                purp = "RECOVERY" if actual_entry > primary_entry else "SCALE_IN"

        purpose_th = "ไม้แก้ (DCA)" if purp == "RECOVERY" else "ไม้เพิ่มกำไร (Scale)"
        order_id = f"K79-{side}-{now_ts}-O{idx}"
        order_type_str = f"{side} NOW ({purpose_th})" if is_market else f"{side} LIMIT ({purpose_th})"
        initial_status = "FILLED" if is_market else "PENDING"

        sl = r2(stop_loss or primary.get("stop_mt5"))
        tp = r2(take_profit or primary.get("target_mt5"))
        is_rapid_order = bool(primary.get("is_rapid_fire")) or str(primary.get("trading_style") or "").lower() == "rapid_fire_test"
        is_robot_order = bool(primary.get("is_robot_scalper")) or str(primary.get("trading_style") or "").lower() == "robot_scalper"
        base_primary_lot = float(primary.get("lot_size") or 0.01)
        if is_robot_order or is_rapid_order:
            lot = round(min(base_primary_lot, 0.01), 2)
        elif lot_size is not None and float(lot_size) > 0:
            lot = round(max(0.01, float(lot_size)), 2)
        elif purp == "RECOVERY":
            lot = round(max(0.01, base_primary_lot * 0.5), 2)
        else:
            lot = round(max(0.01, base_primary_lot), 2)

        sub_sym = str(primary.get("symbol") or "XAUUSD").upper()
        sub_csize = float(primary.get("contract_size") or (1.0 if "BTC" in sub_sym else 100.0))
        sub_digits = int(primary.get("pip_digits") or (5 if ("EUR" in sub_sym or "GBP" in sub_sym) else 2))

        sub_sl_dist = abs(actual_entry - sl) if sl else 0.0
        sub_tp_dist = abs(tp - actual_entry) if tp else 0.0
        actual_risk = (
            round(max(0.10, lot * sub_sl_dist * sub_csize), 2)
            if sub_sl_dist > 0.0
            else max(1.0, float(primary.get("actual_risk_usd") or 50.0))
        )
        pot_profit = (
            round(max(0.10, lot * sub_tp_dist * sub_csize), 2)
            if sub_tp_dist > 0.0
            else float(primary.get("potential_profit_usd") or 100.0)
        )
        sub_rr = round(pot_profit / max(0.01, actual_risk), 2)

        sub_order = {
            "order_id": order_id,
            "order_index": idx,
            "symbol": sub_sym,
            "contract_size": sub_csize,
            "pip_digits": sub_digits,
            "side": side,
            "purpose": purp,
            "purpose_th": purpose_th,
            "execution_type": "MARKET" if is_market else "LIMIT",
            "order_type": order_type_str,
            "status": initial_status,
            "timeframe": primary.get("timeframe", "M5"),
            "trading_style": primary.get("trading_style", "intraday"),
            "is_robot_scalper": bool(primary.get("is_robot_scalper", False)),
            "is_rapid_fire": bool(is_rapid_order),
            "entry_mt5": actual_entry,
            "stop_mt5": sl,
            "initial_stop_mt5": sl,
            "initial_sl_dist": abs(actual_entry - sl),
            "trailing_step_index": 0,
            "tp1_mt5": primary.get("tp1_mt5", tp),
            "target_mt5": tp,
            "breakeven_sl_mt5": r2(actual_entry),
            "lot_size": lot,
            "actual_risk_usd": actual_risk,
            "potential_profit_usd": pot_profit,
            "reward_risk": sub_rr,
            "created_ts": now_ts,
            "created_bkk": _now_bkk_str(now_ts),
            "filled_ts": now_ts if is_market else None,
            "filled_price": actual_entry if is_market else None,
            "tp1_hit": False,
            "tp1_hit_ts": None,
            "sl_moved_breakeven": False,
            "floating_pnl_usd": 0.0,
            "floating_pnl_r": 0.0,
            "highest_pnl_r": 0.0,
            "lowest_pnl_r": 0.0,
            "closed_ts": None,
            "close_price": None,
            "close_reason": None,
            "management_note_th": (
                f"⚡ เปิด{purpose_th} สำเร็จ @ {actual_entry:.2f} (Lot {lot:.2f}) — คุม SL ที่ {sl:.2f} และ TP ที่ {tp:.2f}"
                if is_market
                else f"⏳ ดัก{purpose_th} @ {actual_entry:.2f} — รอเกี่ยวคำสั่ง"
            ),
        }

        self.active_orders.append(sub_order)
        self._sync_primary()
        self.last_event = {
            "type": "SUB_ORDER_ADDED",
            "order_id": order_id,
            "purpose": purp,
            "purpose_th": purpose_th,
            "side": side,
            "entry_price": actual_entry,
            "message": f"🔔 เปิด{purpose_th} สำเร็จ: {side} @ {actual_entry:.2f} (Lot {lot:.2f})",
        }
        self.save_to_disk()
        return sub_order

    def _can_afford_sub_order(
        self,
        side: str,
        current_price: float,
        sub_lot: float,
        sub_sl: float,
        atr: float,
        config: Optional[Dict[str, Any]],
        is_btc: bool,
        is_rapid_order: bool,
    ) -> Dict[str, Any]:
        """Compute active open basket SL risk, new order SL+spread cost, and margin before adding any sub-order."""
        cfg_root = config or {}
        multi_cfg = cfg_root.get("multi_order") or {}
        balance = max(1.0, float(cfg_root.get("account_balance") or 5000.0))
        leverage = max(1.0, float(cfg_root.get("leverage") or 100.0))
        primary = self.active_orders[0]
        c_size = float(primary.get("contract_size") or (1.0 if is_btc else 100.0))
        point_size = float(primary.get("point_size") or (0.00001 if ("EUR" in str(primary.get("symbol", "")).upper() or "GBP" in str(primary.get("symbol", "")).upper()) else 0.01))
        def_spread_pts = 1500.0 if is_btc else 25.0
        spread_pts = float(cfg_root.get("broker_spread_points_btc" if is_btc else "broker_spread_points") or def_spread_pts)
        spread_usd = round(spread_pts * point_size, 5)
        new_spread_cost_usd = round(sub_lot * spread_usd * c_size, 2)

        open_risk_usd = 0.0
        used_margin = 0.0
        for o in self.active_orders:
            o_lot = float(o.get("lot_size") or 0.01)
            o_ent = float(o.get("filled_price") or o.get("entry_mt5") or current_price)
            o_sl = float(o.get("desired_stop_mt5") or o.get("stop_mt5") or 0.0)
            used_margin += (o_lot * c_size * o_ent) / leverage
            if o_sl > 0.0:
                risk_dist = (o_ent - o_sl) if side == "BUY" else (o_sl - o_ent)
                open_risk_usd += max(0.0, risk_dist) * o_lot * c_size

        new_sl_dist = max(abs(current_price - sub_sl), max(10.0, atr) if is_btc else 0.50) if sub_sl > 0.0 else max(1.50, 1.2 * atr)
        new_order_cost_usd = round((sub_lot * new_sl_dist * c_size) + new_spread_cost_usd, 2)
        new_margin = round((sub_lot * c_size * current_price) / leverage, 2)

        raw_bundle_pct = float(multi_cfg.get("max_bundle_drawdown_pct") or 0.0)
        if balance < 150.0 and not is_btc:
            max_basket_risk_usd = min(5.50, max(3.50, balance * 0.08))
        elif raw_bundle_pct > 0.0:
            max_basket_risk_usd = balance * (raw_bundle_pct / 100.0)
        elif is_rapid_order:
            max_basket_risk_usd = balance * 0.045
        else:
            max_basket_risk_usd = balance * 0.08

        max_loss_cfg = float(cfg_root.get("max_loss_usd") or 0.0)
        if max_loss_cfg > 0.0:
            max_basket_risk_usd = min(max_basket_risk_usd, max_loss_cfg * 0.50)

        projected_risk_usd = round(open_risk_usd + new_order_cost_usd, 2)
        projected_margin_usd = round(used_margin + new_margin, 2)
        allowed = (projected_risk_usd <= max_basket_risk_usd) and (projected_margin_usd <= balance * 0.40)
        return {
            "allowed": allowed,
            "projected_risk_usd": projected_risk_usd,
            "max_basket_risk_usd": round(max_basket_risk_usd, 2),
            "new_spread_cost_usd": new_spread_cost_usd,
            "projected_margin_usd": projected_margin_usd,
        }

    def check_and_apply_auto_multi_order(
        self,
        current_price: float,
        high: Optional[float] = None,
        low: Optional[float] = None,
        atr: float = 2.5,
        structure: Optional[Dict[str, Any]] = None,
        smc: Optional[Dict[str, Any]] = None,
        risk_ticket: Optional[Dict[str, Any]] = None,
        config: Optional[Dict[str, Any]] = None,
        ts: Optional[int] = None,
    ) -> Optional[Dict[str, Any]]:
        """Autonomously scan for cost-controlled recovery/DCA (แก้ไม้) or scale-in (ทำกำไรเพิ่ม)
        opportunities with anti-clustering spacing and MTF wick/wall safety."""
        if not self.has_active_order():
            return None

        cfg = (config or {}).get("multi_order") or {}
        if not cfg.get("auto_mode_enabled", True):
            return None

        primary = self.active_orders[0]
        side = primary["side"]
        is_rapid_order = bool(primary.get("is_rapid_fire")) or str(primary.get("trading_style") or "").lower() == "rapid_fire_test"
        is_robot_order = bool(primary.get("is_robot_scalper")) or str(primary.get("trading_style") or "").lower() == "robot_scalper"
        rf_cfg = (config or {}).get("rapid_fire_test") or {}
        rs_cfg = (config or {}).get("robot_scalper") or {}
        is_btc = "BTC" in str(primary.get("symbol", "")).upper()

        if is_rapid_order:
            max_orders = int(rf_cfg.get("max_concurrent_orders") or 3)
            cfg_spacing = rf_cfg.get("min_spacing_usd_btc" if is_btc else "min_spacing_usd")
            default_spacing = 15.0 if is_btc else max(1.50, round(0.60 * atr, 2))
            min_spacing = float(cfg_spacing) if cfg_spacing is not None else default_spacing
            # Enforce safe live spacing floor when multiple positions or live MT5 ticket exist
            if not is_btc and (primary.get("broker_ticket") or len(self.active_orders) >= 2):
                min_spacing = max(min_spacing, 1.20)
            cooldown = int(rf_cfg["cooldown_seconds"]) if "cooldown_seconds" in rf_cfg else 30
        elif is_robot_order and rs_cfg:
            max_orders = int(rs_cfg.get("max_concurrent_orders") or 5)
            min_spacing = float(rs_cfg.get("min_spacing_usd_btc" if is_btc else "min_spacing_usd") or (80.0 if is_btc else 1.50))
            cooldown = 10
        else:
            max_orders = int(cfg.get("max_concurrent_orders") or 3)
            min_spacing = float(cfg.get("min_spacing_usd") or max(2.50, 0.8 * atr))
            cooldown = int(cfg["cooldown_seconds"]) if "cooldown_seconds" in cfg else 30

        if len(self.active_orders) >= max_orders:
            return None

        now_ts = int(ts or time.time())
        if (now_ts - getattr(self, "last_order_add_ts", 0)) < cooldown:
            return None

        st = structure or {}
        st_smc = smc or {}
        primary_entry = float(primary.get("filled_price") or primary.get("entry_mt5") or current_price)
        stop_p = float(primary.get("stop_mt5") or 0.0)
        target_p = float(primary.get("target_mt5") or 0.0)

        # MTF Sideway Guard for Rapid Fire: Strictly disallow DCA recovery or scaling in consolidation/sideway
        st_trend = st.get("trend") or {}
        st_regime = str(st_trend.get("regime") or "").upper()
        st_bias = str(st_trend.get("bias") or st.get("current_bias") or "").upper()
        st_vf = st.get("volume_flow") or {}
        st_rng_ratio = st_vf.get("range_expansion_ratio")
        mtf_data = st_smc.get("mtf") or {}
        mtf_reg = mtf_data.get("mtf_regime") or {}
        mtf_wick = mtf_data.get("mtf_wick_rejection") or {}

        is_sideway = bool(
            primary.get("is_sideway")
            or mtf_reg.get("is_mtf_sideway")
            or "RANGING" in st_regime
            or "SIDEWAY" in st_regime
            or st_bias in ("NEUTRAL", "CHOP", "SIDEWAY")
            or str(st_trend.get("ema_alignment") or "").upper() == "MIXED"
            or "SLOWDOWN" in str(st_vf.get("flow_state") or "").upper()
            or (st_rng_ratio is not None and float(st_rng_ratio) < 0.78)
        )
        if is_rapid_order and is_sideway:
            return None

        # MTF Candlestick Wick Rejection / Pattern Veto / Wall Safety Guard for Sub-Orders
        if (side == "BUY" and mtf_wick.get("block_buy_by_htf_wick")) or (side == "SELL" and mtf_wick.get("block_sell_by_htf_wick")):
            return None
        ts_setup = st_smc.get("trade_setup") or {}
        if str(ts_setup.get("side") or side).upper() == side and (
            ts_setup.get("htf_wick_blocked")
            or ts_setup.get("pattern_gate_blocked")
            or ts_setup.get("mtf_wall_blocked")
        ):
            return None

        # Anti-clustering distance check across ALL existing active orders (never allow stacked orders in 30 cents)
        for o in self.active_orders:
            o_entry = float(o.get("filled_price") or o.get("entry_mt5") or current_price)
            if abs(current_price - o_entry) < min_spacing:
                return None

        bar_hi = high if high is not None else current_price
        bar_lo = low if low is not None else current_price

        # ---------------- 0. Structural Disadvantage Invalidation (ตัดขาดทุนเมื่อเสียเปรียบ) ----------------
        # STRICT GUARD: Only react to a GENUINE NEW opposing CHOCH formed AFTER entry + sufficient hold time!
        filled_ts_prim = int(primary.get("filled_ts") or primary.get("created_ts") or 0)
        hold_sec_prim = max(0, int(time.time()) - filled_ts_prim) if filled_ts_prim > 0 else 0
        min_hold_disadv = 600 if not is_rapid_order else 180
        if hold_sec_prim >= min_hold_disadv:
            breaks = st.get("breaks") or []
            for brk in breaks:
                brk_ts = int(brk.get("time") or brk.get("timestamp") or 0)
                if brk_ts <= filled_ts_prim:
                    continue  # Ignore ancient historical breaks from before this order opened!
                if brk.get("type") == "CHOCH" and (
                    (side == "BUY" and brk.get("direction") == "BEARISH")
                    or (side == "SELL" and brk.get("direction") == "BULLISH")
                ):
                    flt_r = float(primary.get("floating_pnl_r") or 0.0)
                    if flt_r <= -0.65:  # Genuine deep disadvantage (never trigger from entry spread!)
                        ev = self.close_active_order(
                            reason="STRUCTURAL_DISADVANTAGE",
                            current_price=current_price,
                        )
                        if ev:
                            ev["type"] = "ORDER_CLOSED_DISADVANTAGE"
                            ev["reason_th"] = (
                                f"🛡️ AI ปิดตัดขาดทุนก่อนชน SL เต็ม เนื่องจากโครงสร้างเปลี่ยนทางใหม่หลังเข้าไม้ "
                                f"({brk.get('type')} {brk.get('direction')})"
                            )
                        return ev

        # ---------------- 0.5 Bundle Drawdown Circuit Breaker ----------------
        max_bundle_dd_pct = float(cfg.get("max_bundle_drawdown_pct") or 0.0)
        equity_base = float((config or {}).get("account_balance") or 0.0)
        if max_bundle_dd_pct > 0.0 and equity_base > 0.0:
            bundle_pnl_usd = 0.0
            for o in self.active_orders:
                if o.get("status") != "FILLED":
                    continue
                o_lot = float(o.get("lot_size") or 0.10)
                o_ent = float(o.get("filled_price") or o.get("entry_mt5") or current_price)
                d = (current_price - o_ent) if o.get("side") == "BUY" else (o_ent - current_price)
                bundle_pnl_usd += d * o_lot * 100.0
            if bundle_pnl_usd < 0.0:
                bundle_dd_pct = abs(bundle_pnl_usd) / equity_base * 100.0
                if bundle_dd_pct >= max_bundle_dd_pct:
                    ev = self.close_active_order(
                        reason="BUNDLE_DRAWDOWN_LIMIT",
                        current_price=current_price,
                    )
                    if ev:
                        ev["type"] = "BUNDLE_CIRCUIT_BREAKER"
                        ev["reason_th"] = (
                            f"🛑 ตัดวงจร Bundle Drawdown ({bundle_dd_pct:.2f}% >= {max_bundle_dd_pct:.1f}%) "
                            f"ปิดทุกไม้อัตโนมัติเพื่อรักษาเงินทุน"
                        )
                    return ev

        # ---------------- 0.9 Rapid Scalp Production Scaling (Cost-Controlled Momentum Expansion) ----------------
        if is_rapid_order and cfg.get("scale_in_enabled", True) and len(self.active_orders) < max_orders:
            target_dist = float(rf_cfg.get("target_tp_usd") or max(1.20, 1.2 * atr))
            sl_dist = float(rf_cfg.get("hard_sl_usd") or max(1.50, 1.5 * atr))
            sub_sl = r2(current_price - sl_dist if side == "BUY" else current_price + sl_dist)
            sub_tp = r2(current_price + target_dist if side == "BUY" else current_price - target_dist)
            lot = round(min(float(primary.get("lot_size") or 0.01), 0.01), 2)

            cost_eval = self._can_afford_sub_order(
                side=side,
                current_price=current_price,
                sub_lot=lot,
                sub_sl=sub_sl,
                atr=atr,
                config=config,
                is_btc=is_btc,
                is_rapid_order=True,
            )
            primary_floating = float(primary.get("floating_pnl_usd") or 0.0)
            any_be_locked = any(bool(o.get("sl_moved_breakeven")) for o in self.active_orders)
            spread_cover_usd = max(1.00, cost_eval["new_spread_cost_usd"] * 2.5)
            is_covered_profit = any_be_locked or primary_floating >= spread_cover_usd

            aligned_move = (
                (side == "BUY" and current_price >= primary_entry + min_spacing)
                or (side == "SELL" and current_price <= primary_entry - min_spacing)
            )

            if cost_eval["allowed"] and is_covered_profit and aligned_move:
                trigger_reason = (
                    f"⚡ ขยายไม้โมเมนตัมคุมต้นทุน (Rapid Scale #{len(self.active_orders) + 1}/{max_orders} • "
                    f"NetRisk ${cost_eval['projected_risk_usd']:.2f}/${cost_eval['max_basket_risk_usd']:.2f})"
                )
                sub = self.add_sub_order(
                    purpose="RAPID_SCALE",
                    execution_type="MARKET",
                    current_price=current_price,
                    lot_size=lot,
                    stop_loss=sub_sl,
                    take_profit=sub_tp,
                    max_allowed=max_orders,
                )
                if sub:
                    sub["trigger_reason"] = trigger_reason
                    sub["management_note_th"] = f"⚡ ขยายไม้ตามโมเมนตัมคุมต้นทุน @ {current_price:.2f}"
                    self.last_order_add_ts = now_ts
                    self.last_event = {
                        "type": "AUTO_ORDER_ADDED",
                        "order_id": sub["order_id"],
                        "purpose": "RAPID_SCALE",
                        "purpose_th": "ขยายไม้โมเมนตัม",
                        "side": side,
                        "entry_price": current_price,
                        "trigger_reason": trigger_reason,
                        "message": f"⚡ Rapid Scalp: ออกไม้ขยายกำไรคุมต้นทุน {side} @ {current_price:.2f}",
                    }
                    self.save_to_disk()
                    return self.last_event

        # ---------------- 1. Recovery Opportunity (แก้ไม้ DCA แบบคุมต้นทุนและมีสัญญาณเทคนิค) ----------------
        max_recovery_orders = int(cfg.get("max_recovery_orders") or 1)
        current_recovery_count = sum(
            1 for o in self.active_orders if str(o.get("purpose") or "").upper() == "RECOVERY"
        )
        require_htf = bool(cfg.get("require_htf_alignment_for_dca", True))
        trend_bias = (st.get("trend") or {}).get("bias")
        htf_aligned_for_dca = True
        if require_htf and trend_bias:
            htf_aligned_for_dca = (
                (side == "BUY" and trend_bias == "BULLISH")
                or (side == "SELL" and trend_bias == "BEARISH")
            )

        if cfg.get("recovery_enabled", True) and current_recovery_count < max_recovery_orders and htf_aligned_for_dca:
            in_drawdown = False
            safe_above_sl = False

            if side == "BUY":
                in_drawdown = current_price <= (primary_entry - min_spacing)
                safe_above_sl = current_price >= (stop_p + 0.35 * atr)
            else:
                in_drawdown = current_price >= (primary_entry + min_spacing)
                safe_above_sl = current_price <= (stop_p - 0.35 * atr)

            if in_drawdown and safe_above_sl:
                trigger_reason = None

                # Trigger A: Scenario B Liquidity Sweep zone
                scen_b = float(primary.get("scenario_b_reentry_mt5") or 0.0)
                if scen_b > 0 and abs(current_price - scen_b) <= (0.6 * atr):
                    trigger_reason = f"แตะโซนดัก Liquidity Sweep ({scen_b:.2f})"

                # Trigger B: Deep Historical S&R level
                if not trigger_reason:
                    raw_hsr = st.get("historical_sr")
                    hist_sr = (
                        raw_hsr.get("levels") or []
                        if isinstance(raw_hsr, dict)
                        else (raw_hsr if isinstance(raw_hsr, list) else [])
                    )
                    for sr in hist_sr:
                        if not isinstance(sr, dict):
                            continue
                        sr_price = float(sr.get("price") or 0.0)
                        if abs(current_price - sr_price) <= (0.45 * atr) and sr.get("touches", 0) >= 2:
                            trigger_reason = f"แตะแนวรับประวัติศาสตร์ ({sr_price:.2f}, ทดสอบ {sr['touches']} ครั้ง)"
                            break

                # Trigger C: Unmitigated Order Block / FVG
                if not trigger_reason:
                    obs = st_smc.get("order_blocks") or []
                    for ob in obs:
                        ob_hi = float(ob.get("high") or 0.0)
                        ob_lo = float(ob.get("low") or 0.0)
                        if ob_lo <= current_price <= ob_hi:
                            trigger_reason = f"แตะโซน Order Block ({ob.get('type', 'OB')})"
                            break

                # Trigger D: RSI Oversold / Overbought Rebound
                if not trigger_reason:
                    rsi_val = float((st.get("rsi") or {}).get("rsi14") or 50.0)
                    scalp_info = st.get("scalping") or {}
                    stoch_k = float(scalp_info.get("stoch_rsi_k") or 50.0)
                    if side == "BUY" and (rsi_val <= 34.0 or stoch_k <= 22.0):
                        trigger_reason = f"RSI อยู่ในโซนขายมากเกินไป (Oversold {rsi_val:.1f})"
                    elif side == "SELL" and (rsi_val >= 66.0 or stoch_k >= 78.0):
                        trigger_reason = f"RSI อยู่ในโซนซื้อมากเกินไป (Overbought {rsi_val:.1f})"

                # Trigger E: Genuine Lower / Upper shadow rejection (ignore tiny micro-tick noise < 0.35x ATR)
                min_wick_rng = max(0.0001 if atr < 0.1 else 0.45, 0.35 * atr)
                if not trigger_reason and abs(bar_hi - bar_lo) >= min_wick_rng:
                    candle_rng = abs(bar_hi - bar_lo)
                    if side == "BUY" and (min(current_price, bar_hi) - bar_lo) / candle_rng >= 0.40:
                        trigger_reason = "เกิดไส้เทียนล่างปฏิเสธราคา (Wick Rejection)"
                    elif side == "SELL" and (bar_hi - max(current_price, bar_lo)) / candle_rng >= 0.40:
                        trigger_reason = "เกิดไส้เทียนบนปฏิเสธราคา (Wick Rejection)"

                if trigger_reason:
                    lot = 0.01 if (is_robot_order or is_rapid_order) else float(primary.get("lot_size") or 0.10)
                    cost_eval = self._can_afford_sub_order(
                        side=side,
                        current_price=current_price,
                        sub_lot=lot,
                        sub_sl=stop_p,
                        atr=atr,
                        config=config,
                        is_btc=is_btc,
                        is_rapid_order=is_rapid_order,
                    )
                    if not cost_eval["allowed"]:
                        return None
                    sub = self.add_sub_order(
                        purpose="RECOVERY",
                        execution_type="MARKET",
                        current_price=current_price,
                        lot_size=lot,
                    )
                    if sub:
                        sub["trigger_reason"] = trigger_reason
                        label_mode = "🛡️ ไม้แก้ Rapid คุมต้นทุน" if is_rapid_order else "🤖 AI เปิดไม้แก้ (DCA)"
                        sub["management_note_th"] = f"{label_mode} @ {current_price:.2f} — {trigger_reason}"
                        self.last_order_add_ts = now_ts
                        self.last_event = {
                            "type": "AUTO_ORDER_ADDED",
                            "order_id": sub["order_id"],
                            "purpose": "RECOVERY",
                            "purpose_th": "ไม้แก้ (DCA)",
                            "side": side,
                            "entry_price": current_price,
                            "trigger_reason": trigger_reason,
                            "message": f"🤖 AI เปิดไม้แก้ (DCA) อัตโนมัติ: {side} @ {current_price:.2f} ({trigger_reason})",
                        }
                        self.save_to_disk()
                        return self.last_event

        # ---------------- 2. Scale-in Opportunity (ทำกำไรเพิ่ม) ----------------
        if not is_rapid_order and cfg.get("scale_in_enabled", True):
            primary_flt_r = float(primary.get("floating_pnl_r") or 0.0)
            in_profit = (primary_flt_r >= 0.60 or primary.get("tp1_hit") or primary.get("sl_moved_breakeven"))

            aligned_direction = False
            if side == "BUY" and current_price >= (primary_entry + min_spacing):
                aligned_direction = True
            elif side == "SELL" and current_price <= (primary_entry - min_spacing):
                aligned_direction = True

            if in_profit and aligned_direction:
                trend_bias = (st.get("trend") or {}).get("bias")
                is_trend_aligned = (side == "BUY" and trend_bias == "BULLISH") or (side == "SELL" and trend_bias == "BEARISH")

                trigger_reason = None
                ema_info = st.get("ema") or {}
                ema20 = float(ema_info.get("ema20") or 0.0)

                if is_trend_aligned:
                    if side == "BUY" and ema20 > 0 and current_price >= ema20:
                        trigger_reason = "เทรนด์แข็งแกร่ง ยืนเหนือ EMA20 พร้อมขยายกำไร"
                    elif side == "SELL" and ema20 > 0 and current_price <= ema20:
                        trigger_reason = "เทรนด์แข็งแกร่ง อยู่ใต้ EMA20 พร้อมขยายกำไร"
                    else:
                        trigger_reason = "กำไรทะลุ +0.6R และโมเมนตัมขยายตัวตามแนวโน้ม"

                if not trigger_reason:
                    raw_hsr = st.get("historical_sr")
                    hist_sr = (
                        raw_hsr.get("levels") or []
                        if isinstance(raw_hsr, dict)
                        else (raw_hsr if isinstance(raw_hsr, list) else [])
                    )
                    for sr in hist_sr:
                        if not isinstance(sr, dict):
                            continue
                        sr_p = float(sr.get("price") or 0.0)
                        if side == "BUY" and current_price >= sr_p and primary_entry < sr_p:
                            trigger_reason = f"ราคาทะลุแนวต้านประวัติศาสตร์ 15,000 แท่ง ({sr_p:.2f}) เพิ่มความได้เปรียบ"
                            break
                        elif side == "SELL" and current_price <= sr_p and primary_entry > sr_p:
                            trigger_reason = f"ราคาทะลุแนวรับประวัติศาสตร์ 15,000 แท่ง ({sr_p:.2f}) เพิ่มความได้เปรียบ"
                            break

                if trigger_reason:
                    prim_lot = float(primary.get("lot_size") or 0.01)
                    lot = 0.01 if is_robot_order else prim_lot
                    cost_eval = self._can_afford_sub_order(
                        side=side,
                        current_price=current_price,
                        sub_lot=lot,
                        sub_sl=stop_p,
                        atr=atr,
                        config=config,
                        is_btc=is_btc,
                        is_rapid_order=False,
                    )
                    if not cost_eval["allowed"]:
                        return None
                    sub = self.add_sub_order(
                        purpose="SCALE_IN",
                        execution_type="MARKET",
                        current_price=current_price,
                        lot_size=lot,
                    )
                    if sub:
                        sub["trigger_reason"] = trigger_reason
                        label_mode = "🤖 AI เปิดไม้ทำกำไร (Scale)"
                        sub["management_note_th"] = f"{label_mode} @ {current_price:.2f} — {trigger_reason}"
                        self.last_order_add_ts = now_ts
                        self.last_event = {
                            "type": "AUTO_ORDER_ADDED",
                            "order_id": sub["order_id"],
                            "purpose": "SCALE_IN",
                            "purpose_th": "ไม้เพิ่มกำไร (Scale)",
                            "side": side,
                            "entry_price": current_price,
                            "trigger_reason": trigger_reason,
                            "message": f"🤖 AI เปิดไม้เพิ่มกำไรอัตโนมัติ: {side} @ {current_price:.2f} ({trigger_reason})",
                        }
                        self.save_to_disk()
                        return self.last_event

        return None

    def check_robot_basket_drawdown(
        self,
        current_price: float,
        account_balance: float,
        config: Optional[Dict[str, Any]] = None,
        symbol: str = "XAUUSD",
    ) -> Optional[Dict[str, Any]]:
        """Evaluate total floating drawdown of active robot scalper orders.
        If total drawdown exceeds max_basket_drawdown_pct (e.g. 2.5% of account balance),
        automatically close all robot orders as an emergency circuit breaker to protect capital."""
        cfg = (config or {}).get("robot_scalper") or {}
        max_basket_dd_pct = float(cfg.get("max_basket_drawdown_pct") or 2.5)
        if max_basket_dd_pct <= 0 or account_balance <= 0:
            return None

        sym_u = (symbol or "XAUUSD").upper()
        is_btc = "BTC" in sym_u
        def_contract = 1.0 if is_btc else 100.0

        robot_orders = [
            o
            for o in self.active_orders
            if o.get("status") == "FILLED"
            and (str(o.get("symbol") or "XAUUSD").upper() == sym_u)
            and (
                bool(o.get("is_robot_scalper"))
                or str(o.get("trading_style") or "").lower() == "robot_scalper"
                or bool(cfg.get("enabled", False))
            )
        ]

        if not robot_orders:
            return None

        total_floating_usd = 0.0
        for o in robot_orders:
            side = o.get("side", "BUY")
            o_ent = float(o.get("filled_price") or o.get("entry_mt5") or current_price)
            o_lot = float(o.get("lot_size") or 0.01)
            o_contract = float(o.get("contract_size") or def_contract)
            delta = (current_price - o_ent) if side == "BUY" else (o_ent - current_price)
            flt = delta * o_lot * o_contract
            total_floating_usd += flt

        if total_floating_usd < 0:
            loss_pct = (abs(total_floating_usd) / account_balance) * 100.0
            if loss_pct >= max_basket_dd_pct:
                now_ts = int(time.time())
                tickets_to_close = []
                for o in robot_orders:
                    o["status"] = "CLOSED_ROBOT_BASKET_CUT"
                    o["closed_ts"] = now_ts
                    o["close_price"] = current_price
                    o["close_reason"] = "ROBOT_BASKET_DRAWDOWN_CUT"
                    o["realized_pnl_usd"] = round(o.get("floating_pnl_usd") or 0.0, 2)
                    o["management_note_th"] = (
                        f"🛑 ตัดวงจร Basket Drawdown Kill-Switch ({loss_pct:.2f}% >= {max_basket_dd_pct:.1f}%) "
                        f"ปิดทุกไม้อัตโนมัติเพื่อพิทักษ์เงินทุน (${total_floating_usd:+.2f})"
                    )
                    bt = o.get("broker_ticket")
                    if bt and bt not in tickets_to_close:
                        tickets_to_close.append(bt)
                    self.order_history.append(dict(o))

                self.active_orders = [o for o in self.active_orders if o not in robot_orders]
                self._sync_primary()
                self.save_to_disk()

                ev = {
                    "type": "ROBOT_BASKET_CUT",
                    "symbol": sym_u,
                    "loss_usd": round(total_floating_usd, 2),
                    "loss_pct": round(loss_pct, 2),
                    "max_allowed_pct": max_basket_dd_pct,
                    "broker_tickets": tickets_to_close,
                    "orders": [dict(o) for o in robot_orders],
                    "message": (
                        f"🛑 ตัดวงจร Robot Basket Kill-Switch ({loss_pct:.2f}% >= {max_basket_dd_pct:.1f}%): "
                        f"ปิดออเดอร์หุ่นยนต์ทั้งหมดทันทีเพื่อรักษาเงินทุน (${total_floating_usd:+.2f})"
                    ),
                }
                self.last_event = ev
                return ev
        return None

    def update_price_tick(
        self,
        current_price: float,
        high: Optional[float] = None,
        low: Optional[float] = None,
        ts: Optional[int] = None,
        contract_size: float = 100.0,
        config: Optional[Dict[str, Any]] = None,
        symbol: str = "XAUUSD",
        market_context: Optional[Dict[str, Any]] = None,
        mt5_open_positions: Optional[List[Dict[str, Any]]] = None,
    ) -> Optional[Dict[str, Any]]:
        """Evaluate active orders against the latest price tick / candle bar.
        Returns the last significant state transition event if occurred, and populates
        `self.pending_ea_actions` with all MT5 MODIFY_ORDER / CLOSE_ORDER actions."""
        if not self.has_active_order():
            return None

        # Check Robot Basket Drawdown circuit breaker before normal evaluations
        acc_bal = float((config or {}).get("account_balance") or 5000.0)
        is_small_account = acc_bal < 250.0
        basket_cut = self.check_robot_basket_drawdown(
            current_price=current_price,
            account_balance=acc_bal,
            config=config,
            symbol=symbol,
        )
        if basket_cut:
            return basket_cut

        bar_hi = high if high is not None else current_price
        bar_lo = low if low is not None else current_price
        wall_ts = int(time.time())
        # Guard against MT5 broker server-time candle timestamps (UTC+2 = +7200s ahead of UTC)
        # which would spoof holding_seconds = 7200s on tick 1 and poison closed_ts in the future!
        now_ts = int(ts) if (ts is not None and int(ts) <= wall_ts + 60) else wall_ts
        last_event = None

        # Map freshest live MT5 open positions by ticket so PnL/SL/TP/Entry are 100% real (net of broker spread)
        mt5_pos_map: Dict[str, Dict[str, Any]] = {}
        for p in (mt5_open_positions or []):
            tk = str(p.get("ticket") or "").strip()
            if tk:
                mt5_pos_map[tk] = p

        sym_u = (symbol or "XAUUSD").upper()
        remaining_orders = []
        for order in self.active_orders:
            order_sym = str(order.get("symbol") or "XAUUSD").upper()
            if order_sym != sym_u:
                remaining_orders.append(order)
                continue

            # Sync real MT5 position telemetry right inside tick evaluation if available
            bt_key = str(order.get("broker_ticket") or "").strip()
            is_forex = ("EUR" in order_sym or "GBP" in order_sym or ("USD" in order_sym and "XAU" not in order_sym and "BTC" not in order_sym))
            is_btc = "BTC" in order_sym
            pip_digits = int(order.get("pip_digits") or (5 if is_forex else 2))
            if bt_key and bt_key in mt5_pos_map:
                mpos = mt5_pos_map[bt_key]
                if mpos.get("profit") is not None:
                    order["mt5_real_pnl_usd"] = round(float(mpos["profit"]), 2)
                    order["mt5_real_pnl_ts"] = wall_ts
                m_open = float(mpos.get("open_price") or 0.0)
                if m_open > 0.0:
                    order["mt5_real_open_price"] = round(m_open, pip_digits)
                    if abs(m_open - float(order.get("filled_price") or order.get("entry_mt5") or 0.0)) > (0.00005 if is_forex else 0.05):
                        order["entry_mt5"] = round(m_open, pip_digits)
                        order["filled_price"] = round(m_open, pip_digits)
                        self._recompute_order_anchors(order)
                m_sl = float(mpos.get("sl") or 0.0)
                if m_sl > 0.0:
                    order["mt5_real_sl"] = round(m_sl, pip_digits)
                m_tp = float(mpos.get("tp") or 0.0)
                if m_tp > 0.0:
                    order["mt5_real_tp"] = round(m_tp, pip_digits)
                m_vol = float(mpos.get("lots") or mpos.get("volume") or mpos.get("lot") or 0.0)
                if m_vol > 0.0 and abs(m_vol - float(order.get("lot_size") or 0.0)) > 0.005:
                    order["lot_size"] = round(m_vol, 2)

            # Ensure anchors (breakeven_sl_mt5, initial_target_mt5, initial_tp_dist) are always valid
            if not order.get("initial_target_mt5") or not order.get("initial_tp_dist"):
                self._recompute_order_anchors(order)

            side = order["side"]
            entry = float(order["entry_mt5"])
            stop = float(order["stop_mt5"])
            tp1 = float(order["tp1_mt5"])
            target = float(order["target_mt5"])
            lot = float(order.get("lot_size") or 0.10)
            order_contract = float(order.get("contract_size") or contract_size)
            risk_usd = max(1.0, float(order.get("actual_risk_usd") or 50.0))
            rr = float(order.get("reward_risk") or 1.5)
            be_sl = float(order.get("breakeven_sl_mt5") or entry)
            invalidation = float(order.get("scenario_c_invalidation_mt5") or stop)
            is_ea_managed = bool(order.get("ea_dispatch_status") or order.get("broker_ticket"))

            # ---------------- Case 1: PENDING LIMIT ORDER ----------------
            if order["status"] == "PENDING":
                dist = abs(current_price - entry)
                order["distance_to_entry_usd"] = round(dist, pip_digits)

                # Live MT5 Adopted Pending Orders (Manual or already live in MT5):
                # NEVER virtually fill or auto-cancel them! Keep them visible on Dashboard until
                # MT5 actually fills or deletes them (user can cancel anytime via Dashboard button).
                if order.get("ea_dispatch_status") == "ADOPTED_MT5" or order.get("is_manual_mt5"):
                    remaining_orders.append(order)
                    continue

                # If order was dispatched to MT5 or has a live MT5 ticket:
                # NEVER virtually fill it based on local ticks! Wait for MT5 EA to report it in open_positions!
                if is_ea_managed or order.get("broker_ticket"):
                    remaining_orders.append(order)
                    continue

                filled = False
                if side == "BUY" and bar_lo <= entry:
                    filled = True
                elif side == "SELL" and bar_hi >= entry:
                    filled = True

                if filled:
                    order["status"] = "FILLED"
                    order["filled_ts"] = now_ts
                    order["filled_price"] = entry
                    order["filled_bkk"] = _now_bkk_str(now_ts)
                    order["management_note_th"] = (
                        f"🚀 ออเดอร์เกี่ยวกับตลาดแล้ว ({order.get('purpose_th', side)})! "
                        f"ถือครองตามแผน — TP1 {tp1:.2f} / TP2 {target:.2f}"
                    )
                    last_event = {
                        "type": "ORDER_FILLED",
                        "order_id": order["order_id"],
                        "side": side,
                        "filled_price": entry,
                        "message": f"🚀 ออเดอร์เกี่ยวกับตลาดแล้ว: {side} @ {entry:.2f}!",
                    }
                    remaining_orders.append(order)
                else:
                    invalidated = False
                    reason = ""
                    note_th = "คำสั่งถูกยกเลิกเนื่องจากราคาเลยจุดเข้าหรือชนเป้าก่อน"

                    ms_cfg = (config or {}).get("multi_strategy") or {}
                    expiry_mins = float(ms_cfg.get("pending_expiry_minutes") or 180.0)
                    created_ts = int(order.get("created_ts") or order.get("registered_ts") or now_ts)
                    pending_mins = max(0.0, (now_ts - created_ts) / 60.0)
                    sl_dist = float(order.get("initial_sl_dist") or abs(entry - stop) or 3.0)
                    max_adverse_atr = float(ms_cfg.get("max_adverse_distance_atr") or 2.5)
                    runaway_dist = max(7.0, max_adverse_atr * sl_dist)

                    if (side == "BUY" and bar_lo <= invalidation) or (side == "SELL" and bar_hi >= invalidation):
                        invalidated = True
                        reason = "INVALIDATED_BEFORE_FILL"
                        note_th = "คำสั่งถูกยกเลิกเนื่องจากราคาหลุดแนวต้าน/รับก่อนเกี่ยวออเดอร์"
                    elif (side == "BUY" and bar_hi >= target) or (side == "SELL" and bar_lo <= target):
                        invalidated = True
                        reason = "MISSED_TARGET"
                        note_th = "คำสั่งถูกยกเลิกเนื่องจากราคาวิ่งชนเป้าหมายทำกำไรไปก่อนแล้วโดยไม่ย่อมารับ"
                    elif expiry_mins > 0 and pending_mins >= expiry_mins:
                        invalidated = True
                        reason = "EXPIRED_TIMEOUT"
                        note_th = f"คำสั่งถูกยกเลิกอัตโนมัติเนื่องจากรอเกี่ยวเกิน {pending_mins:.0f} นาที เพื่อคืน Margin และปลดล็อกรอบใหม่"
                    elif (side == "BUY" and (current_price - entry) >= runaway_dist) or (side == "SELL" and (entry - current_price) >= runaway_dist):
                        invalidated = True
                        reason = "EXPIRED_STRUCTURE_RUNAWAY"
                        note_th = f"คำสั่งถูกยกเลิกอัตโนมัติเนื่องจากราคาฉีกหนีโซนไปไกล ({dist:.2f} USD) เพื่อรอโครงสร้างรอบใหม่ที่สดกว่า"

                    if invalidated:
                        order["status"] = "CANCELLED"
                        order["closed_ts"] = now_ts
                        order["close_price"] = current_price
                        order["close_reason"] = reason
                        order["management_note_th"] = note_th
                        # Queue real MT5 OrderDelete so pending order is actually removed on broker!
                        if order.get("broker_ticket"):
                            self.queue_ea_action(
                                "CLOSE_ORDER",
                                {"ticket": int(order["broker_ticket"]), "symbol": order_sym},
                                signal_id=f"{order['order_id']}-CANCEL",
                            )
                        # Deduplicate CANCELLED entries in order_history
                        bt_chk = str(order.get("broker_ticket") or "")
                        already_logged = any(
                            h.get("status") == "CANCELLED"
                            and (
                                h.get("order_id") == order["order_id"]
                                or (bt_chk and str(h.get("broker_ticket") or "") == bt_chk)
                            )
                            for h in self.order_history[-20:]
                        )
                        if not already_logged:
                            self.order_history.append(dict(order))
                        last_event = {
                            "type": "ORDER_CANCELLED",
                            "order_id": order["order_id"],
                            "side": side,
                            "reason": reason,
                            "broker_ticket": order.get("broker_ticket"),
                            "symbol": order.get("symbol", "XAUUSD"),
                            "message": f"คำสั่ง {order['order_id']} ถูกยกเลิก ({reason}): {note_th}",
                        }
                    else:
                        remaining_orders.append(order)

            # ---------------- Case 2: FILLED ACTIVE TRADE ----------------
            elif order["status"] == "FILLED":
                # In live MT5 bridge mode, NEVER virtually ratchet/harvest/close an un-ticketed order before MT5 confirms fill!
                if (mt5_open_positions is not None or order.get("ea_dispatch_status")) and not self._has_valid_broker_ticket(order):
                    remaining_orders.append(order)
                    continue

                filled_p = float(order.get("filled_price") or entry)
                delta = (current_price - filled_p) if side == "BUY" else (filled_p - current_price)
                spread_pts_cfg = float((config or {}).get("broker_spread_points") or 56.0)
                pt_sz = float(order.get("point_size") or (0.00001 if is_forex else 0.01))
                est_spread_usd = spread_pts_cfg * pt_sz

                has_fresh_mt5_pnl = (
                    order.get("mt5_real_pnl_usd") is not None
                    and (wall_ts - int(order.get("mt5_real_pnl_ts") or 0)) <= 15
                )
                if has_fresh_mt5_pnl:
                    real_pnl_usd = round(float(order["mt5_real_pnl_usd"]), 2)
                    effective_move = real_pnl_usd / max(0.0001, lot * order_contract)
                else:
                    est_net_delta = (delta - est_spread_usd) if side == "SELL" else delta
                    real_pnl_usd = round(est_net_delta * lot * order_contract, 2)
                    effective_move = est_net_delta

                flt_usd = real_pnl_usd
                flt_r = round(flt_usd / risk_usd, 2)

                init_tp_val = float(order.get("initial_target_mt5") or target)
                init_tp_dist = float(order.get("initial_tp_dist") or abs(init_tp_val - filled_p) or 1.50)
                init_sl_val = float(order.get("initial_stop_mt5") or stop)
                init_sl_dist = float(order.get("initial_sl_dist") or abs(filled_p - init_sl_val) or 2.50)
                tp_progress = round(effective_move / max(0.0001, init_tp_dist), 3)

                # Live effective exit price (Bid for BUY, Ask for SELL — exact match with MT5 stop rules)
                eff_exit_px = (filled_p + effective_move) if side == "BUY" else (filled_p - effective_move)
                min_stop_buf = 0.00025 if is_forex else (25.0 if is_btc else 0.15)
                min_tp_buf = 0.00015 if is_forex else (15.0 if is_btc else 0.20)
                eps_px = 0.00005 if is_forex else 0.05

                order["floating_pnl_usd"] = flt_usd
                order["floating_pnl_r"] = flt_r
                order["tp_progress"] = tp_progress
                order["highest_pnl_r"] = max(float(order.get("highest_pnl_r") or flt_r), flt_r)
                order["highest_pnl_usd"] = max(float(order.get("highest_pnl_usd") or flt_usd), flt_usd)
                order["highest_tp_progress"] = max(float(order.get("highest_tp_progress") or tp_progress), tp_progress)
                order["lowest_pnl_r"] = min(float(order.get("lowest_pnl_r") or flt_r), flt_r)

                highest_r = float(order["highest_pnl_r"])
                highest_usd = float(order["highest_pnl_usd"])
                highest_tp_prog = float(order["highest_tp_progress"])

                is_smc_order = str(order.get("strategy_mode") or "").upper() == "SMC_SWING"
                is_rapid = (
                    not is_smc_order and (
                        bool(order.get("is_rapid_fire"))
                        or str(order.get("strategy_mode") or "").upper() == "RAPID_FIRE"
                        or str(order.get("trading_style") or "").lower() == "rapid_fire_test"
                    )
                )
                is_scalp_order = str(order.get("trading_style") or "").lower() in ("scalping", "micro_scalp")
                is_robot_order = bool(order.get("is_robot_scalper")) or str(order.get("trading_style") or "").lower() == "robot_scalper"

                # Contextual market analysis
                ctx_st = (market_context.get("structure") or {}) if market_context else {}
                ctx_trend = ctx_st.get("trend") or {}
                ctx_regime = str(ctx_trend.get("regime") or "").upper()
                ctx_bias = str(ctx_trend.get("bias") or ctx_st.get("current_bias") or "").upper()
                ctx_vf = ctx_st.get("volume_flow") or {}
                ctx_rng_ratio = ctx_vf.get("range_expansion_ratio")
                rvol_now = float(ctx_vf.get("rvol") or 1.0)
                vdelta_now = float(ctx_vf.get("volume_delta_pct") or 0.0)
                delta_opposing = (side == "BUY" and vdelta_now <= -15.0) or (side == "SELL" and vdelta_now >= 15.0)
                is_ctx_sideway = bool(
                    "RANGING" in ctx_regime
                    or "SIDEWAY" in ctx_regime
                    or ctx_bias in ("NEUTRAL", "CHOP", "SIDEWAY")
                    or str(ctx_trend.get("ema_alignment") or "").upper() == "MIXED"
                    or "SLOWDOWN" in str(ctx_vf.get("flow_state") or "").upper()
                    or "CONSOLIDATION" in str(ctx_vf.get("flow_state") or "").upper()
                    or (ctx_rng_ratio is not None and float(ctx_rng_ratio) < 0.78)
                )
                order_sideway = bool(order.get("is_sideway")) or is_ctx_sideway

                filled_ts = int(order.get("filled_ts") or order.get("registered_ts") or order.get("created_ts") or now_ts)
                holding_seconds = max(0, now_ts - filled_ts)

                # Helper: fresh opposing candlestick pattern formed strictly AFTER filled_ts (UTC+2 normalized!)
                cb_ctx = ctx_st.get("candle_behavior") or {}
                opp_bias = "BEARISH" if side == "BUY" else "BULLISH"
                fresh_opp_candle = next(
                    (
                        cp for cp in reversed(cb_ctx.get("recent_patterns") or [])
                        if self._normalize_bar_ts(cp.get("t"), wall_ts) > filled_ts
                        and str(cp.get("bias") or "").upper() == opp_bias
                    ),
                    None,
                )

                # Helper: live bar rejection wick ratio against our position
                bar_rng = max(0.0, bar_hi - bar_lo)
                min_bar_rng = 0.0004 if is_forex else (25.0 if is_btc else 0.40)
                opp_wick_ratio = 0.0
                if bar_rng >= min_bar_rng:
                    if side == "BUY":
                        upper_wick = bar_hi - max(current_price, bar_lo + (bar_rng * 0.40))
                        opp_wick_ratio = max(0.0, upper_wick / bar_rng)
                    else:
                        lower_wick = min(current_price, bar_hi - (bar_rng * 0.40)) - bar_lo
                        opp_wick_ratio = max(0.0, lower_wick / bar_rng)

                # =====================================================================
                # 0.1 Dual-Personality TP-Progress Ratchet SL (Runs for BOTH live MT5 and paper orders!)
                # - SMC_SWING / PROMOTED_RUNNER: Breathing room to ride $15-$30+ big swing moves!
                # - RAPID_FIRE / Scalper: Fast Small-Account Ratchet SL with Spread-Safe BE+!
                # =====================================================================
                self._recompute_order_anchors(order, spread_usd=est_spread_usd)
                be_sl = float(order.get("breakeven_sl_mt5") or be_sl)
                be_lock_dist = float(order.get("be_lock_usd_dist") or (0.00025 if is_forex else (35.0 if is_btc else (0.50 if is_smc_order else 0.35))))
                is_swing_runner = bool(
                    (is_smc_order and str(order.get("purpose", "")).upper() != "SCALP_HARVEST")
                    or order.get("is_promoted_runner")
                    or str(order.get("strategy_mode") or "").upper() == "PROMOTED_RUNNER"
                )

                cur_sl_ref = float(order.get("desired_stop_mt5") or order.get("stop_mt5") or stop)
                cur_ratchet = int(order.get("ratchet_stage") or 0)
                be_thresh = 0.55 if (is_rapid and order_sideway) else (0.60 if (is_rapid or is_scalp_order or is_robot_order) else 0.70)
                min_be_trigger_usd = round((be_lock_dist + min_stop_buf + 0.10) * lot * order_contract, 2) if not is_forex else 0.90
                min_be_trigger_usd = max(0.85, min_be_trigger_usd)

                cand_stage = -1
                cand_sl = 0.0
                cand_label = ""

                # Track peak favorable price reached during order lifetime
                if side == "BUY":
                    order["highest_price_reached"] = max(float(order.get("highest_price_reached") or current_price), current_price, bar_hi)
                    peak_price = float(order["highest_price_reached"])
                else:
                    order["lowest_price_reached"] = min(float(order.get("lowest_price_reached") or current_price), current_price, bar_lo)
                    peak_price = float(order["lowest_price_reached"])

                atr_now = float((market_context or {}).get("structure", {}).get("atr14") or 1.50)

                if is_swing_runner:
                    # =========================================================================
                    # 🏛️ SMC Swing: Wide-Chamber Breakeven & TP-Reaching Ratchet
                    # =========================================================================
                    # Breakeven & Trailing are designed to give trades ample breathing room to reach full TP!
                    # Stage 0 (Half Risk): At 35% TP (or +$1.40 USD), reduce risk by 50% while leaving wide room above entry.
                    # Stage 1 (Spread-Safe BE+): Only at >= 55% TP progress (or +$2.50 USD), move SL to BE+ (entry + $0.35-$0.50).
                    # Stage 2 (Lock Profit 1): At >= 72% TP progress (or +$4.00 USD), lock 35% of TP distance.
                    # Stage 3 (Near-TP Wide Trail): At >= 85% TP progress (or +$6.00 USD), trail with wide buffer ($1.80 - $3.00).
                    be_lock_usd = round(be_lock_dist * lot * order_contract, 2)

                    if is_forex:
                        smc_trail_buffer = round(max(0.0012, 0.85 * atr_now), 5)
                        smc_be_triggered = (tp_progress >= 0.55 or flt_usd >= 2.00 or highest_usd >= 2.20)
                        smc_half_risk_triggered = (tp_progress >= 0.35 or highest_usd >= 1.20)
                        smc_lock_p1_triggered = (tp_progress >= 0.72 or highest_usd >= 3.50)
                        smc_trailing_active = (tp_progress >= 0.85 or highest_usd >= 5.00)
                    elif is_btc:
                        smc_trail_buffer = round(max(80.0, 0.85 * atr_now), 2)
                        smc_be_triggered = (tp_progress >= 0.55 or flt_usd >= 45.0 or highest_usd >= 50.0)
                        smc_half_risk_triggered = (tp_progress >= 0.35 or highest_usd >= 25.0)
                        smc_lock_p1_triggered = (tp_progress >= 0.72 or highest_usd >= 75.0)
                        smc_trailing_active = (tp_progress >= 0.85 or highest_usd >= 100.0)
                    else:
                        # Gold: Generous buffer of $1.80 - $3.00 USD (0.85x ATR14)
                        smc_trail_buffer = round(max(1.80, min(3.00, 0.85 * atr_now)), 2)
                        smc_be_triggered = (tp_progress >= 0.55 or (highest_usd >= 2.50 and flt_usd >= 2.00))
                        smc_half_risk_triggered = (tp_progress >= 0.35 or highest_usd >= 1.40)
                        smc_lock_p1_triggered = (tp_progress >= 0.72 or highest_usd >= 4.00)
                        smc_trailing_active = (tp_progress >= 0.85 or highest_usd >= 6.00)

                    if smc_trailing_active:
                        cand_stage = 3
                        if side == "BUY":
                            raw_trail = round(peak_price - smc_trail_buffer, pip_digits)
                            min_p2 = round(filled_p + (0.35 * init_tp_dist), pip_digits)
                            cand_sl = max(be_sl, min_p2, raw_trail)
                        else:
                            raw_trail = round(peak_price + smc_trail_buffer, pip_digits)
                            min_p2 = round(filled_p - (0.35 * init_tp_dist), pip_digits)
                            cand_sl = min(be_sl, min_p2, raw_trail)
                        locked_d = abs(cand_sl - filled_p)
                        locked_profit_est = round(locked_d * lot * order_contract, 2)
                        room_usd = round(highest_usd - locked_profit_est, 2)
                        cand_label = (
                            f"👑 SMC Wide Trailing (จ่อ TP): ดึง SL ตามจุดกำไรสูงสุด (${peak_price:.2f}) → SL {cand_sl:.2f} "
                            f"(ล็อกกำไร +${locked_profit_est:.2f} • Buffer กว้าง ${smc_trail_buffer:.2f} • เว้นระยะ ${room_usd:.2f} สู่เป้าหมายเต็ม 100%)"
                        )
                    elif smc_lock_p1_triggered and cur_ratchet < 3:
                        cand_stage = 2
                        lock_dist = round(0.35 * init_tp_dist, pip_digits)
                        cand_sl = round(filled_p + lock_dist, pip_digits) if side == "BUY" else round(filled_p - lock_dist, pip_digits)
                        locked_profit_est = round(lock_dist * lot * order_contract, 2)
                        rem_dist = round(abs(init_tp_val - cand_sl), pip_digits)
                        cand_label = (
                            f"🔒 SMC ล็อกกำไรขั้นที่ 1 (35% TP): วิ่งถึง +${highest_usd:.2f} ({highest_tp_prog*100:.0f}% TP) "
                            f"ล็อก SL ที่ {cand_sl:.2f} (+${locked_profit_est:.2f}) เว้นระยะ ${rem_dist:.2f} ให้ราคาพุ่งชน TP เต็มแผน"
                        )
                    elif smc_be_triggered and cur_ratchet < 2:
                        cand_stage = 1
                        cand_sl = be_sl
                        cand_label = (
                            f"🛡️ SMC กันหน้าทุน (BE+): วิ่งเกินครึ่งทางแล้ว +${highest_usd:.2f} ({highest_tp_prog*100:.0f}% TP) "
                            f"ขยับ SL บังทุน +${be_lock_dist:.2f} ({cand_sl:.2f}) ตัดความเสี่ยง 100% ปล่อยรันต่อสู่ TP"
                        )
                    elif smc_half_risk_triggered and cur_ratchet < 1:
                        cand_stage = 0
                        half_d = 0.50 * init_sl_dist
                        cand_sl = round(filled_p - half_d, pip_digits) if side == "BUY" else round(filled_p + half_d, pip_digits)
                        cand_label = (
                            f"🛡️ SMC ลดเสี่ยงครึ่งหนึ่ง (35% TP): กำไรแตะ +${highest_usd:.2f} "
                            f"บีบ SL เข้ามาเหลือ ${half_d:.2f} ({cand_sl:.2f}) ยังคงพื้นที่หายใจเต็มที่ให้ราคาไต่สู่เป้าหมาย"
                        )
                    else:
                        cand_stage = -1
                        target_lock_usd = None
                else:
                    # =========================================================================
                    # ⚡ Rapid Fire: Wide-Chamber Breakeven & TP-Reaching Ratchet
                    # =========================================================================
                    # Give Rapid Scalp breathing room to hit its full TP instead of choking on tiny spread fluctuations!
                    if is_forex:
                        rapid_trail_buffer = round(max(0.0008, 0.65 * atr_now), 5)
                        rapid_trailing_active = (tp_progress >= 0.80 or highest_usd >= 1.50)
                        rapid_lock_p1_triggered = (tp_progress >= 0.68 or highest_usd >= 1.20)
                        rapid_be_triggered = (tp_progress >= 0.50 or (flt_usd >= 0.85 and highest_usd >= 0.95))
                        rapid_half_risk_triggered = (tp_progress >= 0.35 or highest_usd >= 0.60)
                    elif is_btc:
                        rapid_trail_buffer = round(max(50.0, 0.65 * atr_now), 2)
                        rapid_trailing_active = (tp_progress >= 0.80 or highest_usd >= 45.0)
                        rapid_lock_p1_triggered = (tp_progress >= 0.68 or highest_usd >= 35.0)
                        rapid_be_triggered = (tp_progress >= 0.50 or (flt_usd >= 25.0 and highest_usd >= 28.0))
                        rapid_half_risk_triggered = (tp_progress >= 0.35 or highest_usd >= 18.0)
                    else:
                        # Gold: Trailing buffer is at least $1.20 - $1.80 USD (0.65x ATR14) - never choke at spread!
                        rapid_trail_buffer = round(max(1.20, min(1.80, 0.65 * atr_now)), 2)
                        rapid_trailing_active = (tp_progress >= 0.80 or highest_usd >= 2.60)
                        rapid_lock_p1_triggered = (tp_progress >= 0.68 or highest_usd >= 2.00)
                        rapid_be_triggered = (tp_progress >= 0.50 or (flt_usd >= 1.35 and highest_usd >= 1.50))
                        rapid_half_risk_triggered = (tp_progress >= 0.25 or highest_usd >= 0.50)

                    if rapid_trailing_active:
                        cand_stage = 3
                        if side == "BUY":
                            raw_trail = round(peak_price - rapid_trail_buffer, pip_digits)
                            min_p2 = round(filled_p + (0.35 * init_tp_dist), pip_digits)
                            cand_sl = max(be_sl, min_p2, raw_trail)
                        else:
                            raw_trail = round(peak_price + rapid_trail_buffer, pip_digits)
                            min_p2 = round(filled_p - (0.35 * init_tp_dist), pip_digits)
                            cand_sl = min(be_sl, min_p2, raw_trail)
                        locked_d = abs(cand_sl - filled_p)
                        locked_profit_est = round(locked_d * lot * order_contract, 2)
                        room_usd = round(highest_usd - locked_profit_est, 2)
                        cand_label = (
                            f"📈 Rapid Wide Trailing: ดึง SL ตามราคาพีค (${peak_price:.2f}) → SL {cand_sl:.2f} "
                            f"(ล็อกกำไร +${locked_profit_est:.2f} • Buffer กว้าง ${rapid_trail_buffer:.2f} • เว้นระยะ ${room_usd:.2f})"
                        )
                    elif rapid_lock_p1_triggered and cur_ratchet < 3:
                        cand_stage = 2
                        lock_dist = round(0.35 * init_tp_dist, pip_digits)
                        cand_sl = round(filled_p + lock_dist, pip_digits) if side == "BUY" else round(filled_p - lock_dist, pip_digits)
                        locked_profit_est = round(lock_dist * lot * order_contract, 2)
                        rem_dist = round(abs(init_tp_val - cand_sl), pip_digits)
                        cand_label = (
                            f"🔒 Rapid ล็อกกำไรขั้นที่ 1 (35% TP): วิ่งถึง +${highest_usd:.2f} ({highest_tp_prog*100:.0f}% TP) "
                            f"ล็อก SL ที่ {cand_sl:.2f} (+${locked_profit_est:.2f}) เว้นระยะ ${rem_dist:.2f} ให้ราคาพุ่งชน TP"
                        )
                    elif rapid_be_triggered and cur_ratchet < 2:
                        cand_stage = 1
                        cand_sl = be_sl
                        cand_label = (
                            f"🛡️ Rapid กันหน้าทุน (BE+): วิ่งเกินครึ่งทาง +${highest_usd:.2f} ({highest_tp_prog*100:.0f}% TP) "
                            f"ขยับ SL ล็อกหน้าทุน +${be_lock_dist:.2f} ({cand_sl:.2f}) ไร้ความเสี่ยงเด็ดขาด!"
                        )
                    elif rapid_half_risk_triggered and cur_ratchet < 1:
                        cand_stage = 0
                        half_d = 0.50 * init_sl_dist
                        cand_sl = round(filled_p - half_d, pip_digits) if side == "BUY" else round(filled_p + half_d, pip_digits)
                        cand_label = (
                            f"🛡️ Rapid ลดเสี่ยง 50%: กำไรแตะ +${highest_usd:.2f} "
                            f"บีบ SL เข้ามาเหลือ ${half_d:.2f} ({cand_sl:.2f}) เว้นพื้นที่หายใจให้ราคาไต่สู่ TP"
                        )
                    else:
                        cand_stage = -1

                if cand_stage >= 0 and cand_sl > 0.0:
                    # Clamp to broker min stop distance from live effective exit price
                    if side == "BUY":
                        max_safe_sl = round(eff_exit_px - min_stop_buf, pip_digits)
                        if cand_sl > max_safe_sl:
                            cand_sl = max_safe_sl
                        improves_sl = cand_sl > (cur_sl_ref + eps_px)
                        clears_be_spread = (cand_sl - filled_p) >= (be_lock_dist - eps_px)
                    else:
                        min_safe_sl = round(eff_exit_px + min_stop_buf, pip_digits)
                        if cand_sl < min_safe_sl:
                            cand_sl = min_safe_sl
                        improves_sl = (cur_sl_ref <= 0.0) or (cand_sl < (cur_sl_ref - eps_px))
                        clears_be_spread = (filled_p - cand_sl) >= (be_lock_dist - eps_px)

                    # For BE+ & Profit Lock stages, NEVER settle for an SL that fails to clear spread+slippage!
                    be_stage_min = 1
                    if cand_stage >= be_stage_min and not clears_be_spread:
                        improves_sl = False

                    if improves_sl:
                        order["ratchet_stage"] = cand_stage
                        order["desired_stop_mt5"] = cand_sl
                        order["stop_mt5"] = cand_sl
                        if cand_stage >= be_stage_min:
                            order["sl_moved_breakeven"] = True
                        if cand_stage >= (2 if is_swing_runner else 3):
                            order["tp1_hit"] = True
                            order["locked_r"] = round(abs(cand_sl - filled_p) / max(0.01, init_sl_dist), 2)
                        order["management_note_th"] = cand_label
                        last_event = {
                            "type": "BREAKEVEN_LOCKED" if cand_stage == be_stage_min else "TRAILING_STOP_UPDATED",
                            "order_id": order["order_id"],
                            "side": side,
                            "be_sl": cand_sl,
                            "new_sl": cand_sl,
                            "step_index": cand_stage,
                            "broker_ticket": order.get("broker_ticket"),
                            "order": dict(order),
                            "message": cand_label,
                        }

                # =====================================================================
                # 0.2 Step Trailing Stop for Larger Targets / SMC Swing (Runs BEFORE live MT5 continue!)
                # =====================================================================
                step_trailing_cfg = (config or {}).get("step_trailing") or {}
                if step_trailing_cfg.get("enabled", True) and highest_r >= 1.20:
                    trail_steps = step_trailing_cfg.get("steps") or [
                        {"trigger_r": 1.4, "lock_r": 0.60},
                        {"trigger_r": 1.8, "lock_r": 1.00},
                        {"trigger_r": 2.2, "lock_r": 1.40},
                    ]
                    cur_step_idx = int(order.get("trailing_step_index") or 0)
                    for idx_step, step in enumerate(trail_steps, 1):
                        trig_r = float(step.get("trigger_r", 999.0))
                        lck_r = float(step.get("lock_r", 0.0))
                        if highest_r >= trig_r and idx_step > cur_step_idx:
                            tsl = round(filled_p + (lck_r * init_sl_dist), pip_digits) if side == "BUY" else round(filled_p - (lck_r * init_sl_dist), pip_digits)
                            if side == "BUY":
                                tsl = min(tsl, round(eff_exit_px - min_stop_buf, pip_digits))
                            else:
                                tsl = max(tsl, round(eff_exit_px + min_stop_buf, pip_digits))
                            cur_sl_now = float(order.get("desired_stop_mt5") or order.get("stop_mt5") or 0.0)
                            imp = (tsl > cur_sl_now + eps_px) if side == "BUY" else (cur_sl_now <= 0.0 or tsl < cur_sl_now - eps_px)
                            if imp:
                                order["trailing_step_index"] = idx_step
                                order["desired_stop_mt5"] = tsl
                                order["stop_mt5"] = tsl
                                order["sl_moved_breakeven"] = True
                                order["locked_r"] = lck_r
                                order["management_note_th"] = f"🔒 Step Trailing #{idx_step}: ล็อกกำไรที่ +{lck_r:.2f}R (SL → {tsl})"
                                last_event = {
                                    "type": "TRAILING_STOP_UPDATED",
                                    "order_id": order["order_id"],
                                    "side": side,
                                    "new_sl": tsl,
                                    "locked_r": lck_r,
                                    "step_index": idx_step,
                                    "broker_ticket": order.get("broker_ticket"),
                                    "order": dict(order),
                                    "message": order["management_note_th"],
                                }

                # =====================================================================
                # 0.3 Dynamic TP Compression (ขยับ TP เข้ามาใกล้ขึ้นอัตโนมัติเมื่อหมดแรง/เจอแนวขวาง/จ่อ TP)
                # =====================================================================
                cur_tp_ref = float(order.get("desired_target_mt5") or order.get("target_mt5") or target)
                cur_tp_comp_stage = int(order.get("tp_compression_stage") or 0)
                min_tp_profit_dist = (
                    max(0.0006, est_spread_usd + 0.0003) if is_forex
                    else (max(60.0, est_spread_usd + 30.0) if is_btc else max(0.75, est_spread_usd + 0.35))
                )
                cand_tp = 0.0
                cand_tp_stage = cur_tp_comp_stage
                cand_tp_reason = ""

                # 3A. Time + Momentum Fade Pull-In (SMC Swing gets 20+ min breathing room to reach $20-$30 targets!)
                momentum_fading = (
                    (rvol_now < 0.85)
                    or delta_opposing
                    or order_sideway
                    or (highest_usd > 0.35 and flt_usd < highest_usd * 0.85)
                )
                if is_swing_runner:
                    # Only gently tighten SMC Swing TP after >= 20 min AND already >= 65% of big target
                    if holding_seconds >= 1200 and highest_tp_prog >= 0.65 and momentum_fading and cur_tp_comp_stage < 1:
                        comp_d = max(min_tp_profit_dist, 0.82 * init_tp_dist)
                        cand_tp = round(filled_p + comp_d, pip_digits) if side == "BUY" else round(filled_p - comp_d, pip_digits)
                        cand_tp_stage = 1
                        cand_tp_reason = f"🎯 SMC Swing หด TP รับกำไรใหญ่ (82% เป้า → {cand_tp}) หลังถือ {holding_seconds//60} นาที"
                    # Near-Miss Magnet for SMC Swing (>= 88% of big TP stalling >= 60s)
                    if tp_progress >= 0.88 or highest_tp_prog >= 0.90:
                        if not order.get("near_tp_since_ts"):
                            order["near_tp_since_ts"] = now_ts
                        elif (now_ts - int(order["near_tp_since_ts"])) >= 60 and cur_tp_comp_stage < 3:
                            mag_d = max(min_tp_profit_dist, 0.92 * init_tp_dist)
                            mag_tp = round(filled_p + mag_d, pip_digits) if side == "BUY" else round(filled_p - mag_d, pip_digits)
                            cand_tp = mag_tp
                            cand_tp_stage = 3
                            cand_tp_reason = f"🧲 SMC Near-Miss Magnet: จ่อเป้าใหญ่ >88% นาน 60s ดึง TP เข้ามารับปิดที่ {cand_tp}"
                else:
                    fade_t1 = 90
                    fade_t2 = 180
                    if holding_seconds >= fade_t2 and highest_tp_prog >= 0.30 and momentum_fading and cur_tp_comp_stage < 2:
                        comp_d = max(min_tp_profit_dist, 0.60 * init_tp_dist)
                        cand_tp = round(filled_p + comp_d, pip_digits) if side == "BUY" else round(filled_p - comp_d, pip_digits)
                        cand_tp_stage = 2
                        cand_tp_reason = f"🎯 หด TP เข้ามาใกล้ (60% เป้า → {cand_tp}) หลังถือ {holding_seconds}s และแรงส่งแผ่ว"
                    elif holding_seconds >= fade_t1 and highest_tp_prog >= 0.30 and momentum_fading and cur_tp_comp_stage < 1:
                        comp_d = max(min_tp_profit_dist, 0.75 * init_tp_dist)
                        cand_tp = round(filled_p + comp_d, pip_digits) if side == "BUY" else round(filled_p - comp_d, pip_digits)
                        cand_tp_stage = 1
                        cand_tp_reason = f"🎯 หด TP เข้ามาใกล้ (75% เป้า → {cand_tp}) หลังถือ {holding_seconds}s และแรงส่งเริ่มชะลอ"

                    # 3B. Opposing Rejection Wick / Fresh Opposing Candle Wall Pull-In (Rapid/Scalp only)
                    if (tp_progress >= 0.30 or flt_usd >= 0.45) and (fresh_opp_candle or opp_wick_ratio >= 0.50):
                        wall_d = max(min_tp_profit_dist, 0.70 * init_tp_dist)
                        wall_tp = round(filled_p + wall_d, pip_digits) if side == "BUY" else round(filled_p - wall_d, pip_digits)
                        mtf_sr_ctx = order.get("mtf_sr_context") or {}
                        opp_zone = mtf_sr_ctx.get("nearest_resistance") if side == "BUY" else mtf_sr_ctx.get("nearest_support")
                        if opp_zone and float(opp_zone.get("mid") or 0.0) > 0.0:
                            z_mid = float(opp_zone["mid"])
                            pad = 0.00015 if is_forex else (15.0 if is_btc else 0.15)
                            z_tp = round(z_mid - pad, pip_digits) if side == "BUY" else round(z_mid + pad + est_spread_usd, pip_digits)
                            if side == "BUY" and (z_tp - filled_p) >= min_tp_profit_dist:
                                wall_tp = min(wall_tp, z_tp)
                            elif side == "SELL" and (filled_p - z_tp) >= min_tp_profit_dist:
                                wall_tp = max(wall_tp, z_tp)
                        if cand_tp <= 0.0 or (side == "BUY" and wall_tp < cand_tp) or (side == "SELL" and wall_tp > cand_tp):
                            cand_tp = wall_tp
                            cand_tp_stage = max(cand_tp_stage, 2)
                            cand_tp_reason = f"🎯 ดึง TP เข้ามาก่อนแนวต้าน/ไส้ปฏิเสธใหม่ (TP → {cand_tp}) เพื่อรีบเก็บกำไร"

                    # 3C. Near-Miss Magnet (>= 78% of TP stalling for >= 12s)
                    if tp_progress >= 0.78 or highest_tp_prog >= 0.80:
                        if not order.get("near_tp_since_ts"):
                            order["near_tp_since_ts"] = now_ts
                        elif (now_ts - int(order["near_tp_since_ts"])) >= 12 and cur_tp_comp_stage < 3:
                            mag_d = max(min_tp_profit_dist, 0.85 * init_tp_dist)
                            mag_tp = round(filled_p + mag_d, pip_digits) if side == "BUY" else round(filled_p - mag_d, pip_digits)
                            if cand_tp <= 0.0 or (side == "BUY" and mag_tp < cand_tp) or (side == "SELL" and mag_tp > cand_tp):
                                cand_tp = mag_tp
                                cand_tp_stage = 3
                                cand_tp_reason = f"🧲 Near-Miss Magnet: ราคาจ่อ TP เกิน 80% แล้วชะลอตัว ดึง TP เข้ามารับปิดที่ {cand_tp}"

                if cand_tp > 0.0:
                    # Ensure cand_tp is still safely ahead of live exit price and strictly closer than current TP
                    min_tighten = 0.0001 if is_forex else (10.0 if is_btc else 0.10)
                    if side == "BUY":
                        cand_tp = max(cand_tp, round(eff_exit_px + min_tp_buf, pip_digits))
                        valid_tighten = (
                            (cand_tp - filled_p) >= min_tp_profit_dist
                            and cand_tp < (cur_tp_ref - min_tighten)
                        )
                    else:
                        cand_tp = min(cand_tp, round(eff_exit_px - min_tp_buf, pip_digits))
                        valid_tighten = (
                            (filled_p - cand_tp) >= min_tp_profit_dist
                            and cand_tp > (cur_tp_ref + min_tighten)
                        )
                    if valid_tighten:
                        order["tp_compression_stage"] = cand_tp_stage
                        order["desired_target_mt5"] = cand_tp
                        order["target_mt5"] = cand_tp
                        order["management_note_th"] = cand_tp_reason
                        last_event = {
                            "type": "TP_COMPRESSED",
                            "order_id": order["order_id"],
                            "side": side,
                            "new_tp": cand_tp,
                            "new_sl": float(order.get("desired_stop_mt5") or order.get("stop_mt5") or 0.0),
                            "broker_ticket": order.get("broker_ticket"),
                            "order": dict(order),
                            "message": cand_tp_reason,
                        }

                # 0.4 Sideway Stagnation Drag Guard for Rapid Fire:
                # In sideway/consolidation, if position sits for >= 180s (3 min) and is floating negative (<= -0.20R),
                # cut the position immediately so it NEVER gets dragged!
                if is_rapid and order_sideway and holding_seconds >= 180 and flt_r <= -0.20:
                    order["status"] = "CLOSED_SIDEWAY_STAGNATION_GUARD"
                    order["closed_ts"] = now_ts
                    order["close_price"] = current_price
                    order["close_reason"] = "SIDEWAY_STAGNATION_GUARD"
                    order["realized_pnl_r"] = flt_r
                    order["realized_pnl_usd"] = flt_usd
                    mins_held = int(holding_seconds / 60)
                    order["management_note_th"] = (
                        f"🛡️ ตัดปิดไม้หน่วง Sideway (Stagnation Guard): ถือครอง {mins_held} นาทีในกรอบพักตัว "
                        f"และเริ่มติดลบ ({flt_r:+.2f}R) ชิงตัดไม้ทันทีเพื่อป้องกันการถูกลาก"
                    )
                    self.order_history.append(dict(order))
                    if order.get("broker_ticket"):
                        self.queue_ea_action(
                            "CLOSE_ORDER",
                            {"ticket": int(order["broker_ticket"]), "symbol": order_sym},
                            signal_id=f"{order['order_id']}-STAG-CLOSE",
                        )
                    last_event = {
                        "type": "TRADE_CLOSED_SIDEWAY_STAGNATION_GUARD",
                        "order_id": order["order_id"],
                        "side": side,
                        "pnl_r": flt_r,
                        "pnl_usd": flt_usd,
                        "broker_ticket": order.get("broker_ticket"),
                        "order": dict(order),
                        "message": f"🛡️ ตัดปิดไม้หน่วง Sideway: {side} {order_sym} ({flt_r:+.2f}R) ชิงออกเพื่อไม่ให้ถูกลาก",
                    }
                    continue

                # 0.5 Time-Decay Auto-Exit for Scalping / Micro-Scalp (Stale Position Guard)
                ms_cfg = (config or {}).get("micro_scalp") or {}
                max_hold_sec = float(ms_cfg.get("time_decay_seconds") or 720.0)
                if is_scalp_order and holding_seconds >= max_hold_sec and -0.40 <= flt_r <= 0.40:
                    order["status"] = "CLOSED_TIME_DECAY"
                    order["closed_ts"] = now_ts
                    order["close_price"] = current_price
                    order["close_reason"] = "TIME_DECAY_EXIT"
                    order["realized_pnl_r"] = flt_r
                    order["realized_pnl_usd"] = flt_usd
                    mins_held = int(holding_seconds / 60)
                    order["management_note_th"] = (
                        f"⏱️ ตัดปิดไม้ตามเวลา (Time-Decay Exit) หลังถือครองครบ {mins_held} นาทีโดยราคาไม่วิ่งต่อ "
                        f"เพื่อดึง Margin คืนและเปิดรับสัญญาณใหม่ ({flt_r:+.2f}R)"
                    )
                    self.order_history.append(dict(order))
                    if order.get("broker_ticket"):
                        self.queue_ea_action(
                            "CLOSE_ORDER",
                            {"ticket": int(order["broker_ticket"]), "symbol": order_sym},
                            signal_id=f"{order['order_id']}-TDECAY-CLOSE",
                        )
                    last_event = {
                        "type": "TRADE_CLOSED_TIME_DECAY",
                        "order_id": order["order_id"],
                        "side": side,
                        "pnl_r": flt_r,
                        "pnl_usd": flt_usd,
                        "broker_ticket": order.get("broker_ticket"),
                        "order": dict(order),
                        "message": f"⏱️ ปิดไม้ตามเวลา (Time-Decay Exit): {side} {order_sym} ({flt_r:+.2f}R)",
                    }
                    continue

                # 0.6 Dynamic Order State Morphing / Promotion (DISABLED for small accounts < $250 so we never push TP away!)
                strat_mode = str(order.get("strategy_mode") or "").upper()
                is_morphable = (
                    not is_small_account
                    and (
                        strat_mode == "RAPID_FIRE"
                        or bool(order.get("is_rapid_fire"))
                        or str(order.get("trading_style") or "").lower() in ("rapid_fire_test", "scalping", "micro_scalp")
                    )
                )
                if is_morphable and not order.get("is_promoted_runner") and flt_r >= 0.70:
                    can_promote = True
                    if order_sideway:
                        can_promote = False
                    elif market_context:
                        st_ctx = market_context.get("structure") or {}
                        bias = (st_ctx.get("trend") or {}).get("bias") or st_ctx.get("current_bias") or ""
                        if side == "BUY" and bias == "BEARISH":
                            can_promote = False
                        elif side == "SELL" and bias == "BULLISH":
                            can_promote = False

                    if can_promote:
                        order["is_promoted_runner"] = True
                        order["strategy_mode"] = "PROMOTED_RUNNER"
                        order["trading_style"] = "swing_runner"
                        order["purpose"] = "PROMOTED_RUNNER"
                        order["purpose_th"] = "👑 ไม้รันเทรนด์ (Promoted Runner)"
                        order["strategy_badge"] = "👑 Promoted Runner (เลื่อนขั้นถือยาว)"

                        promoted_sl = round(filled_p + (0.40 * init_sl_dist), pip_digits) if side == "BUY" else round(filled_p - (0.40 * init_sl_dist), pip_digits)
                        cur_sl = float(order.get("desired_stop_mt5") or order.get("stop_mt5") or 0.0)
                        improves_sl = (promoted_sl > cur_sl) if side == "BUY" else (cur_sl <= 0.0 or promoted_sl < cur_sl)
                        if improves_sl:
                            order["desired_stop_mt5"] = promoted_sl
                            order["stop_mt5"] = promoted_sl
                            order["sl_moved_breakeven"] = True
                            order["locked_r"] = 0.40

                        promoted_tp = round(filled_p + (3.5 * init_sl_dist), pip_digits) if side == "BUY" else round(filled_p - (3.5 * init_sl_dist), pip_digits)
                        if market_context:
                            st_ctx = market_context.get("structure") or {}
                            sw_tp = st_ctx.get("swing_target") or (st_ctx.get("trade_setup") or {}).get("target_mt5")
                            if sw_tp:
                                promoted_tp = round(float(sw_tp), pip_digits)

                        order["desired_target_mt5"] = promoted_tp
                        order["target_mt5"] = promoted_tp
                        order["management_note_th"] = (
                            f"👑 เลื่อนขั้นเป็นไม้รันเทรนด์ (Promoted Runner): ตลาดโมเมนตัมแรงขยายตัวตามเทรนด์ใหญ่ "
                            f"ล็อกกำไร SL ที่ {order['stop_mt5']:.2f} (+0.40R) และขยายเป้าหมาย TP เป็น {promoted_tp:.2f} เพื่อรันกำไรสูงสุด"
                        )
                        last_event = {
                            "type": "ORDER_PROMOTED_TO_RUNNER",
                            "order_id": order["order_id"],
                            "side": side,
                            "new_sl": order["stop_mt5"],
                            "new_tp": promoted_tp,
                            "locked_r": 0.40,
                            "broker_ticket": order.get("broker_ticket"),
                            "order": dict(order),
                            "message": f"👑 เลื่อนขั้นออเดอร์ {side} เป็นไม้รันเทรนด์! ล็อกกำไร SL @ {order['stop_mt5']:.2f} ขยาย TP @ {promoted_tp:.2f}",
                        }

                # =====================================================================
                # 0.7 Dual-Personality Reversal Profit Harvest
                # - SMC_SWING: NEVER closed by tiny $0.75-$1.50 M1 pullbacks! Only harvests on major >=40% TP / >=$8 peak reversal + >=5min hold!
                # - RAPID_FIRE: Fast small-account reversal profit harvest (12s hold, $0.75/$1.20 peak giveback)
                # =====================================================================
                reversal_trigger = None
                reversal_trigger_th = None
                if is_swing_runner:
                    # Let SMC Swing breathe and run to $20-$30+! Protected by BE+ & Ratchet SL.
                    is_winning = (holding_seconds >= 300 and flt_usd >= 4.00 and (highest_tp_prog >= 0.40 or highest_usd >= 8.00))
                else:
                    # Give developing trades room to run towards TP! Minimum 60s and at least 65% of TP progress.
                    min_rev_hold = 60 if (is_rapid or is_scalp_order or is_robot_order) else 120
                    min_rev_usd = 1.20 if is_small_account else 1.80
                    is_winning = (holding_seconds >= min_rev_hold and flt_usd >= min_rev_usd and highest_tp_prog >= 0.65)

                if is_winning and is_swing_runner:
                    # Major Swing Peak Giveback: peaked >= 40% TP (or >= $8) and gave back >= 40%
                    if flt_usd <= (highest_usd * 0.60):
                        reversal_trigger = "SWING_MAJOR_PEAK_HARVEST"
                        reversal_trigger_th = (
                            f"SMC Swing เคยบวกใหญ่ +${highest_usd:.2f} ({highest_tp_prog*100:.0f}% เป้า TP) "
                            f"แต่ย่อคืน >40% เหลือ +${flt_usd:.2f} ชิงเก็บกำไรก้อนใหญ่ทันที"
                        )
                    elif market_context:
                        for brk in (ctx_st.get("breaks") or []):
                            brk_ts = self._normalize_bar_ts(brk.get("time") or brk.get("timestamp"), wall_ts)
                            if brk_ts <= filled_ts:
                                continue
                            if brk.get("type") == "CHOCH":
                                if (side == "BUY" and brk.get("direction") == "BEARISH") or (side == "SELL" and brk.get("direction") == "BULLISH"):
                                    reversal_trigger = "SWING_OPPOSITE_CHOCH"
                                    reversal_trigger_th = f"SMC Swing โครงสร้างกลับตัว CHoCH {brk.get('direction')} ขณะบวกใหญ่ +${flt_usd:.2f}"
                                    break
                elif is_winning:
                    ema_opposing = (
                        (side == "BUY" and ctx_bias == "BEARISH")
                        or (side == "SELL" and ctx_bias == "BULLISH")
                    )
                    has_rev_confirmation = bool(
                        fresh_opp_candle
                        or opp_wick_ratio >= 0.55
                        or delta_opposing
                        or ema_opposing
                    )

                    # Trigger A1: Near-TP Major Profit Giveback (peaked >= 75% TP or >= $3.00, gave back >= 35%)
                    if (highest_tp_prog >= 0.75 or highest_usd >= 3.00) and flt_usd <= (highest_usd * 0.65) and flt_usd >= 1.50:
                        reversal_trigger = "HIGH_PEAK_PROFIT_HARVEST"
                        reversal_trigger_th = (
                            f"กำไรจริงเคยแตะ +${highest_usd:.2f} ({highest_tp_prog*100:.0f}% เป้า TP) "
                            f"แต่เริ่มย่อคืน >35% เหลือ +${flt_usd:.2f} ชิงเก็บกำไรก้อนโตก่อนไหลลง"
                        )

                    # Trigger B: Strong Rejection Wick near target (peaked >= 70% TP or >= $2.50)
                    wick_threshold = 0.60
                    if not reversal_trigger and (tp_progress >= 0.70 or flt_usd >= 2.50) and opp_wick_ratio >= wick_threshold and flt_usd < (highest_usd * 0.85):
                        reversal_trigger = "BEARISH_REJECTION_WICK" if side == "BUY" else "BULLISH_REJECTION_WICK"
                        reversal_trigger_th = (
                            f"เกิดแท่งเทียนทิ้งไส้{'บน' if side == 'BUY' else 'ล่าง'}ปฏิเสธราคาชัดเจนใกล้เป้า TP "
                            f"({opp_wick_ratio*100:.0f}% ของแท่ง) ขณะบวก +${flt_usd:.2f}"
                        )

                    # Trigger C: Fresh Opposite Structure Break (CHoCH / BOS) when significantly in profit (>= 60% TP)
                    if not reversal_trigger and market_context and (tp_progress >= 0.60 or flt_usd >= 2.00):
                        for brk in (ctx_st.get("breaks") or []):
                            brk_ts = self._normalize_bar_ts(brk.get("time") or brk.get("timestamp"), wall_ts)
                            if brk_ts <= filled_ts:
                                continue
                            if brk.get("type") in ("CHOCH", "BOS"):
                                if (side == "BUY" and brk.get("direction") == "BEARISH") or (side == "SELL" and brk.get("direction") == "BULLISH"):
                                    reversal_trigger = f"OPPOSITE_{brk.get('type')}"
                                    reversal_trigger_th = f"โครงสร้างตลาดเกิดสัญญาณกลับตัวใหม่ {brk.get('type')} {brk.get('direction')} ขณะบวก +${flt_usd:.2f}"
                                    break
                                    reversal_trigger_th = f"โครงสร้างตลาดเกิดสัญญาณกลับตัวใหม่ {brk.get('type')} {brk.get('direction')} ขณะบวก +${flt_usd:.2f}"
                                    break

                    # Trigger D: Opposing MTF S/R + Fresh Opposing Candlestick Rejection — UTC+2 normalized!
                    if not reversal_trigger and market_context and fresh_opp_candle and flt_usd >= 0.35:
                        mtf_sr_ctx = order.get("mtf_sr_context") or {}
                        opp_zone = mtf_sr_ctx.get("nearest_resistance") if side == "BUY" else mtf_sr_ctx.get("nearest_support")
                        if opp_zone:
                            dist_wall = abs(current_price - float(opp_zone.get("mid") or current_price))
                            if dist_wall <= 0.70:
                                reversal_trigger = "MTF_SR_CANDLE_REJECTION"
                                reversal_trigger_th = (
                                    f"ราคาชนแนว{'ต้าน' if side == 'BUY' else 'รับ'} {opp_zone.get('timeframe', 'MTF')} "
                                    f"({float(opp_zone.get('mid') or 0):.2f}) + เกิด {fresh_opp_candle.get('label_th', opp_bias)}"
                                )

                if is_winning and reversal_trigger:
                        order["status"] = "CLOSED_REVERSAL_PROFIT_LOCK"
                        order["closed_ts"] = now_ts
                        order["close_price"] = eff_exit_px
                        order["close_reason"] = "REVERSAL_PROFIT_LOCK"
                        order["realized_pnl_r"] = flt_r
                        order["realized_pnl_usd"] = flt_usd
                        order["management_note_th"] = (
                            f"💰 ชิงปิดเก็บกำไรเร็ว (Profit Harvest): {reversal_trigger_th} "
                            f"ล็อกกำไรสำเร็จ (${flt_usd:+.2f}, {flt_r:+.2f}R) ก่อนกราฟพลิกกลับ"
                        )
                        self.order_history.append(dict(order))
                        if order.get("broker_ticket"):
                            self.queue_ea_action(
                                "CLOSE_ORDER",
                                {"ticket": int(order["broker_ticket"]), "symbol": order_sym},
                                signal_id=f"{order['order_id']}-REV-CLOSE",
                            )
                        last_event = {
                            "type": "TRADE_CLOSED_REVERSAL_PROFIT_LOCK",
                            "order_id": order["order_id"],
                            "side": side,
                            "pnl_r": flt_r,
                            "pnl_usd": flt_usd,
                            "broker_ticket": order.get("broker_ticket"),
                            "order": dict(order),
                            "message": f"💰 ชิงปิดเก็บกำไรเร็ว: {side} (${flt_usd:+.2f}) — {reversal_trigger}",
                        }
                        continue

                # 0.8 Rapid Fire MTF S/R Breakdown + Opposing Candle Cut (ตัดขาดทุนเมื่อหลุดแนวรับ/ต้าน TF ใหญ่จริง)
                if is_rapid and holding_seconds >= 120 and flt_r <= -0.60 and market_context and fresh_opp_candle:
                    mtf_sr_ctx = order.get("mtf_sr_context") or {}
                    prot_zone = mtf_sr_ctx.get("nearest_support") if side == "BUY" else mtf_sr_ctx.get("nearest_resistance")
                    if prot_zone:
                        broke_sr = (
                            (side == "BUY" and current_price < float(prot_zone.get("low") or 0) - 0.35)
                            or (side == "SELL" and current_price > float(prot_zone.get("high") or 0) + 0.35)
                        )
                        if broke_sr:
                            order["status"] = "CLOSED_DISADVANTAGE"
                            order["closed_ts"] = now_ts
                            order["close_price"] = current_price
                            order["close_reason"] = "MTF_SR_BREAKDOWN_CUT"
                            order["realized_pnl_r"] = flt_r
                            order["realized_pnl_usd"] = flt_usd
                            order["management_note_th"] = (
                                f"✂️ ตัดออเดอร์เมื่อหลุดแนว{'รับ' if side == 'BUY' else 'ต้าน'} {prot_zone.get('timeframe', 'MTF')} "
                                f"({float(prot_zone.get('mid') or 0):.2f}) + {fresh_opp_candle.get('label_th', opp_bias)} ({flt_r:+.2f}R)"
                            )
                            self.order_history.append(dict(order))
                            if order.get("broker_ticket"):
                                self.queue_ea_action(
                                    "CLOSE_ORDER",
                                    {"ticket": int(order["broker_ticket"]), "symbol": order_sym},
                                    signal_id=f"{order['order_id']}-CUT-CLOSE",
                                )
                            last_event = {
                                "type": "ORDER_CLOSED_DISADVANTAGE",
                                "order_id": order["order_id"],
                                "side": side,
                                "pnl_r": flt_r,
                                "pnl_usd": flt_usd,
                                "broker_ticket": order.get("broker_ticket"),
                                "order": dict(order),
                                "message": order["management_note_th"],
                            }
                            continue

                # =====================================================================
                # 0.9 Verify & Retry MODIFY_ORDER on Live MT5 Orders (Zero Dropped SL/TP Updates!)
                # =====================================================================
                active_sl = float(order.get("desired_stop_mt5") or order.get("stop_mt5") or (be_sl if order.get("sl_moved_breakeven") else stop))
                is_live_mt5_order = bool(is_ea_managed and order.get("broker_ticket"))

                if is_live_mt5_order:
                    des_sl = float(order.get("desired_stop_mt5") or order.get("stop_mt5") or 0.0)
                    des_tp = float(order.get("desired_target_mt5") or order.get("target_mt5") or 0.0)
                    real_sl = float(order.get("mt5_real_sl") or 0.0)
                    real_tp = float(order.get("mt5_real_tp") or 0.0)

                    # Only request SL modify if desired SL is strictly tighter than real MT5 SL AND currently valid vs eff_exit_px
                    sl_better = des_sl > 0.0 and (
                        real_sl <= 0.0
                        or (side == "BUY" and des_sl > real_sl + eps_px)
                        or (side == "SELL" and des_sl < real_sl - eps_px)
                    )
                    sl_valid_now = (
                        (side == "BUY" and (eff_exit_px - des_sl) >= (min_stop_buf * 0.85))
                        or (side == "SELL" and (des_sl - eff_exit_px) >= (min_stop_buf * 0.85))
                    )
                    sl_needs_sync = sl_better and sl_valid_now

                    # Only request TP modify if desired TP is strictly closer (compressed) or explicitly promoted AND valid vs eff_exit_px
                    tp_differs = des_tp > 0.0 and real_tp > 0.0 and (
                        (side == "BUY" and des_tp < real_tp - eps_px)
                        or (side == "SELL" and des_tp > real_tp + eps_px)
                        or (bool(order.get("is_promoted_runner")) and abs(des_tp - real_tp) > eps_px)
                    )
                    tp_valid_now = (
                        (side == "BUY" and (des_tp - eff_exit_px) >= (min_tp_buf * 0.85))
                        or (side == "SELL" and (eff_exit_px - des_tp) >= (min_tp_buf * 0.85))
                    )
                    tp_needs_sync = tp_differs and tp_valid_now

                    last_mod_ts = int(order.get("last_modify_dispatch_ts") or 0)
                    if (sl_needs_sync or tp_needs_sync) and (wall_ts - last_mod_ts) >= 2:
                        order["last_modify_dispatch_ts"] = wall_ts
                        send_sl = round(des_sl if sl_needs_sync else (real_sl if real_sl > 0.0 else des_sl), pip_digits)
                        send_tp = round(des_tp if tp_needs_sync else (real_tp if real_tp > 0.0 else des_tp), pip_digits)
                        self.queue_ea_action(
                            "MODIFY_ORDER",
                            {
                                "ticket": int(order["broker_ticket"]),
                                "symbol": order_sym,
                                "new_sl": send_sl,
                                "new_tp": send_tp,
                            },
                            signal_id=f"{order['order_id']}-MOD-{wall_ts // 2}",
                        )

                    # For live MT5 orders with real broker Hard SL/TP, NEVER virtually close on server-side
                    # candle High/Low or external feed ticks — let MT5 broker execute exact SL/TP!
                    remaining_orders.append(order)
                    continue

                # For non-EA simulation/paper orders, avoid prior-candle High/Low false triggers in first 60s
                eval_hi = current_price if holding_seconds < 60 else bar_hi
                eval_lo = current_price if holding_seconds < 60 else bar_lo

                # 1. Full Target TP2
                cur_target_eval = float(order.get("target_mt5") or target)
                hit_tp2 = False
                if side == "BUY" and eval_hi >= cur_target_eval:
                    hit_tp2 = True
                elif side == "SELL" and eval_lo <= cur_target_eval:
                    hit_tp2 = True

                if hit_tp2:
                    realized_tp_usd = round(abs(cur_target_eval - filled_p) * lot * order_contract, 2)
                    realized_tp_r = round(realized_tp_usd / risk_usd, 2)
                    order["status"] = "CLOSED_TP2"
                    order["closed_ts"] = now_ts
                    order["close_price"] = cur_target_eval
                    order["close_reason"] = "TP2_FULL_TARGET"
                    order["realized_pnl_r"] = realized_tp_r
                    order["realized_pnl_usd"] = realized_tp_usd
                    order["management_note_th"] = f"🏆 ชนะแตะเป้า TP ({cur_target_eval}) สมบูรณ์! (+{realized_tp_r:.2f}R)"
                    self.order_history.append(dict(order))
                    last_event = {
                        "type": "TRADE_CLOSED_TP2",
                        "order_id": order["order_id"],
                        "side": side,
                        "pnl_r": realized_tp_r,
                        "broker_ticket": order.get("broker_ticket"),
                        "order": dict(order),
                        "message": f"🏆 ชนะแตะเป้า TP สมบูรณ์! {side} {order_sym} (+{realized_tp_r:.2f}R)",
                    }
                    continue

                # 1.5 Early Exit on Structural Disadvantage / Invalidation (ปิดเมื่อเสียเปรียบ)
                hit_disadvantage = False
                if side == "BUY" and eval_lo <= invalidation and invalidation > stop:
                    hit_disadvantage = True
                elif side == "SELL" and eval_hi >= invalidation and invalidation < stop:
                    hit_disadvantage = True

                if hit_disadvantage:
                    order["status"] = "CLOSED_DISADVANTAGE"
                    order["closed_ts"] = now_ts
                    order["close_price"] = invalidation
                    order["close_reason"] = "STRUCTURAL_DISADVANTAGE"
                    order["realized_pnl_r"] = flt_r
                    order["realized_pnl_usd"] = flt_usd
                    order["management_note_th"] = (
                        f"🛡️ AI ปิดตัดขาดทุนเมื่อเสียเปรียบทางโครงสร้างราคา "
                        f"({invalidation}) ก่อนชน SL เต็ม ({flt_r:+.2f}R)"
                    )
                    self.order_history.append(dict(order))
                    last_event = {
                        "type": "ORDER_CLOSED_DISADVANTAGE",
                        "order_id": order["order_id"],
                        "side": side,
                        "pnl_r": flt_r,
                        "pnl_usd": flt_usd,
                        "broker_ticket": order.get("broker_ticket"),
                        "order": dict(order),
                        "message": f"🛡️ ปิดตัดขาดทุนเมื่อเสียเปรียบ: {side} @ {invalidation} ({flt_r:+.2f}R)",
                    }
                    continue

                # 2. Stop Loss / Breakeven SL / Ratchet SL
                hit_sl = False
                if side == "BUY" and eval_lo <= active_sl:
                    hit_sl = True
                elif side == "SELL" and eval_hi >= active_sl:
                    hit_sl = True

                if hit_sl:
                    sl_delta = (active_sl - filled_p) if side == "BUY" else (filled_p - active_sl)
                    sl_pnl_usd = round(sl_delta * lot * order_contract, 2)
                    sl_pnl_r = round(sl_pnl_usd / risk_usd, 2)
                    if int(order.get("trailing_step_index") or 0) > 0 or int(order.get("ratchet_stage") or 0) >= 3:
                        order["status"] = "CLOSED_TRAILING"
                        order["realized_pnl_r"] = sl_pnl_r
                        order["realized_pnl_usd"] = sl_pnl_usd
                        order["management_note_th"] = f"🔒 ชน Trailing/Ratchet SL ({active_sl}) ล็อกกำไร (${sl_pnl_usd:+.2f})"
                        last_event = {
                            "type": "TRADE_CLOSED_TRAILING",
                            "order_id": order["order_id"],
                            "side": side,
                            "pnl_r": sl_pnl_r,
                            "broker_ticket": order.get("broker_ticket"),
                            "order": dict(order),
                            "message": order["management_note_th"],
                        }
                    elif order.get("sl_moved_breakeven"):
                        order["status"] = "CLOSED_BREAKEVEN"
                        order["realized_pnl_r"] = sl_pnl_r
                        order["realized_pnl_usd"] = sl_pnl_usd
                        order["management_note_th"] = f"🟢 ชน SL บังทุน ({active_sl}) ปลอดภัย (${sl_pnl_usd:+.2f})"
                        last_event = {
                            "type": "TRADE_CLOSED_BREAKEVEN",
                            "order_id": order["order_id"],
                            "side": side,
                            "pnl_r": sl_pnl_r,
                            "broker_ticket": order.get("broker_ticket"),
                            "order": dict(order),
                            "message": order["management_note_th"],
                        }
                    else:
                        order["status"] = "CLOSED_SL"
                        order["realized_pnl_r"] = sl_pnl_r
                        order["realized_pnl_usd"] = sl_pnl_usd
                        order["management_note_th"] = f"🔴 ชน Stop Loss ({active_sl}) จบแผนตามวินัย ({sl_pnl_r:+.2f}R)"
                        last_event = {
                            "type": "TRADE_CLOSED_SL",
                            "order_id": order["order_id"],
                            "side": side,
                            "pnl_r": sl_pnl_r,
                            "broker_ticket": order.get("broker_ticket"),
                            "order": dict(order),
                            "message": f"🔴 ออเดอร์ชน Stop Loss ที่ {active_sl} ({sl_pnl_r:+.2f}R)",
                        }
                    order["closed_ts"] = now_ts
                    order["close_price"] = active_sl
                    order["close_reason"] = "BREAKEVEN_SL" if order.get("sl_moved_breakeven") else "STOP_LOSS"
                    self.order_history.append(dict(order))
                    continue

                remaining_orders.append(order)

        self.active_orders = remaining_orders
        self._sync_primary()
        if last_event:
            self.last_event = last_event
        self.save_to_disk()
        return last_event

    def close_order_by_id(
        self,
        order_id: str,
        current_price: Optional[float] = None,
        reason: str = "MANUAL_CLOSE",
        realized_pnl_usd: Optional[float] = None,
        realized_pnl_r: Optional[float] = None,
        swap_usd: float = 0.0,
        commission_usd: float = 0.0,
        deal_id: Optional[Any] = None,
        contract_size: float = 100.0,
    ) -> Optional[Dict[str, Any]]:
        """Close a specific active order by its ID."""
        target_ord = None
        for o in self.active_orders:
            if o.get("order_id") == order_id:
                target_ord = o
                break
        if not target_ord:
            return None

        now_ts = int(time.time())
        cp = current_price or target_ord.get("entry_mt5") or 0.0
        side = target_ord["side"]
        lot = float(target_ord.get("lot_size") or 0.10)
        entry_p = float(target_ord.get("filled_price") or target_ord.get("entry_mt5") or cp)
        risk_usd = max(1.0, float(target_ord.get("actual_risk_usd") or 50.0))

        ord_csize = float(target_ord.get("contract_size") or (1.0 if "BTC" in str(target_ord.get("symbol", "")).upper() else contract_size))
        if realized_pnl_usd is not None:
            flt_usd = round(float(realized_pnl_usd), 2)
            flt_r = round(flt_usd / risk_usd, 2) if realized_pnl_r is None else round(float(realized_pnl_r), 2)
        else:
            delta = (cp - entry_p) if side == "BUY" else (entry_p - cp)
            flt_usd = round(delta * lot * ord_csize, 2)
            flt_r = round(flt_usd / risk_usd, 2)

        target_ord["status"] = "CLOSED_MANUAL" if "MANUAL" in reason else f"CLOSED_{reason}"
        target_ord["closed_ts"] = now_ts
        target_ord["close_price"] = cp
        target_ord["close_reason"] = reason
        target_ord["realized_pnl_usd"] = flt_usd
        target_ord["realized_pnl_r"] = flt_r
        target_ord["swap_usd"] = round(float(swap_usd or 0.0), 2)
        target_ord["commission_usd"] = round(float(commission_usd or 0.0), 2)
        if deal_id is not None:
            target_ord["broker_deal_id"] = deal_id

        if swap_usd != 0.0 or commission_usd != 0.0:
            target_ord["management_note_th"] = (
                f"ปิดการเทรดสำเร็จ (เหตุผล: {reason}, กำไรสุทธิ {flt_usd:+.2f} USD ({flt_r:+.2f}R), "
                f"Swap ${swap_usd:+.2f}, Comm ${commission_usd:+.2f})"
            )
        else:
            target_ord["management_note_th"] = f"จบการเทรดไม้นี้เรียบร้อย (PnL {flt_r:+.2f}R, {flt_usd:+.2f} USD)"

        self.order_history.append(dict(target_ord))
        self.active_orders = [o for o in self.active_orders if o.get("order_id") != order_id]
        self._sync_primary()
        event_type = "ORDER_CLOSED_MANUAL" if "MANUAL" in reason else f"ORDER_CLOSED_{reason}"
        event = {
            "type": event_type,
            "order_id": order_id,
            "pnl_usd": flt_usd,
            "profit_usd": flt_usd,
            "pnl_r": flt_r,
            "swap_usd": round(float(swap_usd or 0.0), 2),
            "commission_usd": round(float(commission_usd or 0.0), 2),
            "deal_id": deal_id,
            "close_reason": reason,
            "message": f"จบการเทรดไม้ {target_ord.get('purpose_th', '')} เรียบร้อย ({flt_usd:+.2f} USD)",
        }
        self.last_event = event
        self.save_to_disk()
        return event

    def close_all_orders(
        self,
        current_price: Optional[float] = None,
        reason: str = "MANUAL_CLOSE_ALL",
    ) -> List[Dict[str, Any]]:
        """Close all currently active orders simultaneously."""
        events = []
        order_ids = [o["order_id"] for o in list(self.active_orders)]
        for oid in order_ids:
            ev = self.close_order_by_id(oid, current_price=current_price, reason=reason)
            if ev:
                events.append(ev)
        self.active_orders = []
        self._sync_primary()
        self.save_to_disk()
        return events

    def close_active_order(self, reason: str = "MANUAL_CLOSE", current_price: Optional[float] = None) -> Optional[Dict[str, Any]]:
        """Backwards-compatible: closes the active order (or all if multiple)."""
        if not self.has_active_order():
            return None
        if len(self.active_orders) > 1:
            events = self.close_all_orders(current_price=current_price, reason=reason)
            return events[-1] if events else None
        else:
            return self.close_order_by_id(self.active_orders[0]["order_id"], current_price=current_price, reason=reason)

    def cancel_active_order(self, reason: str = "MANUAL_CANCEL", order_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """Cancel a pending limit order (or all pending orders if order_id is None)."""
        if not self.has_active_order():
            return None
        if order_id:
            for o in self.active_orders:
                if o.get("order_id") == order_id:
                    o["status"] = "CANCELLED"
                    o["closed_ts"] = int(time.time())
                    o["close_reason"] = reason
                    self.order_history.append(dict(o))
                    self.active_orders = [x for x in self.active_orders if x.get("order_id") != order_id]
                    self._sync_primary()
                    self.save_to_disk()
                    bt = o.get("broker_ticket")
                    if bt:
                        self.queue_ea_action(
                            "CLOSE_ORDER",
                            {"ticket": int(bt), "symbol": o.get("symbol", "XAUUSD")},
                            signal_id=f"{order_id}-CANCEL",
                        )
                    return {"type": "ORDER_CANCELLED", "order_id": order_id, "message": "ยกเลิกคำสั่งเรียบร้อย"}
            return None
        else:
            for o in list(self.active_orders):
                if o.get("status") == "PENDING":
                    o["status"] = "CANCELLED"
                    o["closed_ts"] = int(time.time())
                    o["close_reason"] = reason
                    self.order_history.append(dict(o))
                    bt = o.get("broker_ticket")
                    if bt:
                        self.queue_ea_action(
                            "CLOSE_ORDER",
                            {"ticket": int(bt), "symbol": o.get("symbol", "XAUUSD")},
                            signal_id=f"{o.get('order_id')}-CANCEL",
                        )
            self.active_orders = [o for o in self.active_orders if o.get("status") == "FILLED"]
            self._sync_primary()
            self.save_to_disk()
            return {"type": "ORDER_CANCELLED", "message": "ยกเลิกคำสั่งที่รอทั้งหมดเรียบร้อย"}

    def purge_unexecuted_order(
        self,
        order_id: str,
        reason: str = "GHOST_UNMATCHED_CLEANUP",
    ) -> Optional[Dict[str, Any]]:
        """Silently remove an unexecuted order that never received an MT5 ticket
        without recording a fake closed trade in history or firing close notifications."""
        if not order_id:
            return None
        before = len(self.active_orders)
        self.active_orders = [o for o in self.active_orders if o.get("order_id") != order_id]
        if len(self.active_orders) == before:
            return None
        self._sync_primary()
        self.save_to_disk()
        return {
            "type": "ORDER_PURGED_GHOST",
            "order_id": order_id,
            "reason": reason,
        }

    def fill_now(self, current_price: float, order_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """User pressed fill now for pending order(s)."""
        if not self.has_active_order():
            return None
        target = None
        for o in self.active_orders:
            if (not order_id or o.get("order_id") == order_id) and o.get("status") == "PENDING":
                target = o
                break
        if not target:
            return None

        now_ts = int(time.time())
        target["status"] = "FILLED"
        target["filled_ts"] = now_ts
        target["filled_price"] = current_price
        target["filled_bkk"] = _now_bkk_str(now_ts)
        target["management_note_th"] = (
            f"🚀 เปิดออเดอร์แล้ว @ {current_price:.2f} — ติดตามเป้าหมาย TP1 ({target['tp1_mt5']:.2f}) และ TP2 ({target['target_mt5']:.2f})"
        )
        self._sync_primary()
        event = {
            "type": "ORDER_FILLED",
            "order_id": target["order_id"],
            "filled_price": current_price,
            "message": f"เปลี่ยนสถานะเป็นเปิดออเดอร์แล้ว @ {current_price:.2f}",
        }
        self.last_event = event
        self.save_to_disk()
        return event

    def set_breakeven(self, order_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """User marked SL as moved to Break-Even."""
        if not self.has_active_order():
            return None
        affected = 0
        for o in self.active_orders:
            if (not order_id or o.get("order_id") == order_id) and o.get("status") == "FILLED":
                o["sl_moved_breakeven"] = True
                o["management_note_th"] = f"🛡️ เลื่อน SL บังทุนที่ {o.get('breakeven_sl_mt5', o['entry_mt5']):.2f} เรียบร้อย"
                affected += 1
        if affected == 0:
            return None
        self._sync_primary()
        event = {
            "type": "SL_MOVED_BREAKEVEN",
            "message": f"บันทึกการขยับ SL บังทุน ({affected} ไม้) เรียบร้อย",
        }
        self.last_event = event
        self.save_to_disk()
        return event

    def get_active_order_dict(self, current_price: Optional[float] = None, symbol: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """Return serialized active order data with individual positions and portfolio aggregates.
        If symbol is provided, filters for that specific symbol."""
        self._sync_primary()
        target_orders = (
            [o for o in self.active_orders if o.get("symbol", "XAUUSD").upper() == symbol.upper()]
            if symbol
            else self.active_orders
        )
        if not target_orders:
            return None

        primary = target_orders[0]
        out = dict(primary)
        cp = current_price if current_price is not None else float(primary.get("entry_mt5") or 0.0)

        orders_data = []
        total_lot = 0.0
        total_pnl_usd = 0.0
        total_pnl_r = 0.0
        weighted_entry_sum = 0.0

        for idx, ord_item in enumerate(target_orders, 1):
            o_dict = dict(ord_item)
            o_dict["order_index"] = idx
            purp = str(o_dict.get("purpose") or "INITIAL").upper()
            strat_m = str(o_dict.get("strategy_mode") or "SMC_SWING").upper()
            if not o_dict.get("strategy_badge"):
                if "RAPID" in strat_m:
                    o_dict["strategy_badge"] = "⚡ Rapid Fire"
                elif "ROBOT" in strat_m:
                    o_dict["strategy_badge"] = "🤖 Robot Scalp"
                elif "RUNNER" in strat_m:
                    o_dict["strategy_badge"] = "👑 Promoted Runner"
                else:
                    o_dict["strategy_badge"] = "🏛️ SMC Swing"

            if purp == "PROMOTED_RUNNER" or strat_m == "PROMOTED_RUNNER":
                o_dict["purpose_badge_th"] = "👑 ไม้รันเทรนด์ (Promoted Runner)"
                o_dict["purpose_desc_th"] = "เลื่อนขั้นจากไม้สเกลป์เป็นไม้รันเทรนด์ถือยาวตามโครงสร้าง BOS พร้อมขยายเป้าหมายกำไรสูงสุด"
            elif purp == "RECOVERY":
                o_dict["purpose_badge_th"] = "🛡️ ไม้แก้ขาดทุน (Recovery / DCA)"
                o_dict["purpose_desc_th"] = "ไม้แก้พอร์ตดึงทุนเฉลี่ยอัตโนมัติในโซนกลับตัวสำคัญ"
            elif purp == "SCALE_IN":
                o_dict["purpose_badge_th"] = "🚀 ไม้ทบเพิ่มกำไร (Scale-In)"
                o_dict["purpose_desc_th"] = "ไม้ทบเพิ่มกำไรตามเทรนด์เมื่อออเดอร์หลักบวกและโมเมนตัมขยายตัว"
            else:
                o_dict["purpose"] = "INITIAL"
                o_dict["purpose_badge_th"] = f"🎯 ไม้ทำกำไรหลัก ({o_dict['strategy_badge']})"
                o_dict["purpose_desc_th"] = "ไม้เปิดทำกำไรหลักตามสัญญาณวิเคราะห์อัตโนมัติ"

            lot = float(o_dict.get("lot_size") or 0.10)
            risk_usd = max(1.0, float(o_dict.get("actual_risk_usd") or 50.0))
            entry_p = float(o_dict.get("filled_price") or o_dict.get("entry_mt5") or cp)
            side = o_dict.get("side", "BUY")
            order_csize = float(o_dict.get("contract_size") or (1.0 if "BTC" in str(o_dict.get("symbol", "")).upper() else 100.0))
            order_digits = int(o_dict.get("pip_digits") or 2)

            if o_dict.get("status") == "PENDING":
                o_dict["distance_to_entry_usd"] = round(abs(cp - entry_p), order_digits)
            elif o_dict.get("status") == "FILLED":
                delta = (cp - entry_p) if side == "BUY" else (entry_p - cp)
                flt_usd = round(delta * lot * order_csize, 2)
                flt_r = round(flt_usd / risk_usd, 2)
                o_dict["floating_pnl_usd"] = flt_usd
                o_dict["floating_pnl_r"] = flt_r

                total_lot += lot
                total_pnl_usd += flt_usd
                total_pnl_r += flt_r
                weighted_entry_sum += entry_p * lot

            orders_data.append(o_dict)

        order_pip_digits = int(primary.get("pip_digits") or 2)
        avg_entry = round(weighted_entry_sum / total_lot, order_pip_digits) if total_lot > 0 else float(primary.get("entry_mt5") or cp)

        out["orders"] = orders_data
        out["total_orders_count"] = len(orders_data)
        out["filled_orders_count"] = sum(1 for o in orders_data if o.get("status") == "FILLED")
        out["pending_orders_count"] = sum(1 for o in orders_data if o.get("status") == "PENDING")
        out["initial_orders_count"] = sum(1 for o in orders_data if str(o.get("purpose") or "INITIAL").upper() == "INITIAL")
        out["recovery_orders_count"] = sum(1 for o in orders_data if str(o.get("purpose") or "").upper() == "RECOVERY")
        out["scale_in_orders_count"] = sum(1 for o in orders_data if str(o.get("purpose") or "").upper() == "SCALE_IN")
        out["total_lot_size"] = round(total_lot, 2) if total_lot > 0 else float(primary.get("lot_size") or 0.10)
        out["total_floating_pnl_usd"] = round(total_pnl_usd, 2)
        out["total_floating_pnl_r"] = round(total_pnl_r, 2)
        out["avg_entry_price"] = avg_entry

        if len(orders_data) > 1:
            out["floating_pnl_usd"] = round(total_pnl_usd, 2)
            out["floating_pnl_r"] = round(total_pnl_r, 2)
        elif len(orders_data) == 1 and orders_data[0].get("status") == "FILLED":
            out["floating_pnl_usd"] = orders_data[0]["floating_pnl_usd"]
            out["floating_pnl_r"] = orders_data[0]["floating_pnl_r"]

        return out

    def bind_execution_report(self, rec: Dict[str, Any]) -> bool:
        """Bind an MT5 EA execution report strictly by signal_id / ticket."""
        status = str(rec.get("status") or "").upper()
        sig_id = str(rec.get("signal_id") or "").strip()
        ticket = rec.get("ticket")
        try:
            ticket_int = int(ticket) if ticket is not None and str(ticket).strip() != "" else 0
        except (TypeError, ValueError):
            ticket_int = 0
        fill_px = float(rec.get("fill_price") or 0.0)

        target_ord = None
        if sig_id:
            for o in self.active_orders:
                if o.get("order_id") == sig_id:
                    target_ord = o
                    break
        if target_ord is None and ticket_int > 0:
            for o in self.active_orders:
                if str(o.get("broker_ticket") or "") == str(ticket_int):
                    target_ord = o
                    break
        if target_ord is None and not sig_id and status in ("FILLED", "OPENED", "PLACED"):
            # Fallback only when signal_id wasn't reported (legacy/manual test payloads)
            for o in self.active_orders:
                if not o.get("broker_ticket"):
                    target_ord = o
                    break
            if target_ord is None and self.active_order and not self.active_order.get("broker_ticket"):
                target_ord = self.active_order

        if target_ord is None:
            if ticket_int > 0 or sig_id:
                for hist_ord in self.order_history:
                    matched_hist = (
                        (sig_id and hist_ord.get("order_id") == sig_id)
                        or (ticket_int > 0 and str(hist_ord.get("broker_ticket") or "") == str(ticket_int))
                    )
                    if matched_hist:
                        if rec.get("profit") is not None:
                            d_profit = float(rec.get("profit") or 0.0)
                            d_swap = float(rec.get("swap") or 0.0)
                            d_comm = float(rec.get("commission") or 0.0)
                            risk_u = max(1.0, float(hist_ord.get("actual_risk_usd") or 50.0))
                            hist_ord["realized_pnl_usd"] = round(d_profit + d_swap + d_comm, 2)
                            hist_ord["realized_pnl_r"] = round(hist_ord["realized_pnl_usd"] / risk_u, 2)
                            hist_ord["swap_usd"] = round(d_swap, 2)
                            hist_ord["commission_usd"] = round(d_comm, 2)
                        if rec.get("deal"):
                            hist_ord["broker_deal_id"] = rec["deal"]
                        if fill_px > 0.0:
                            hist_ord["close_price"] = fill_px
                        deal_reas = rec.get("close_reason") or rec.get("deal_reason")
                        if deal_reas:
                            hist_ord["close_reason"] = deal_reas
                        self.save_to_disk()
                        return True

                # Real MT5 Deal capture: if MT5 reports a closed deal not yet in history, add it directly!
                if status in ("DEAL_CLOSED", "CLOSED", "CLOSED_DEAL_SL", "CLOSED_DEAL_TP"):
                    d_profit = float(rec.get("profit") or 0.0)
                    d_swap = float(rec.get("swap") or 0.0)
                    d_comm = float(rec.get("commission") or 0.0)
                    tot_pnl = round(d_profit + d_swap + d_comm, 2)
                    d_side = str(rec.get("side") or ("SELL" if str(rec.get("order_type")).upper() == "SELL" else "BUY")).upper()
                    new_hist = {
                        "order_id": sig_id or f"MT5-DEAL-{rec.get('deal') or ticket_int}",
                        "symbol": str(rec.get("symbol") or "XAUUSD").upper(),
                        "side": d_side,
                        "lot_size": float(rec.get("lot") or 0.01),
                        "entry_mt5": fill_px,
                        "stop_mt5": 0.0,
                        "target_mt5": 0.0,
                        "close_price": fill_px,
                        "status": "CLOSED_DEAL_" + str(rec.get("close_reason") or "CLOSE"),
                        "close_reason": str(rec.get("close_reason") or "DEAL_CLOSE"),
                        "realized_pnl_usd": tot_pnl,
                        "realized_pnl_r": round(tot_pnl / 5.0, 2),
                        "broker_ticket": ticket_int if ticket_int > 0 else None,
                        "broker_deal_id": rec.get("deal"),
                        "strategy_mode": "MT5_EXECUTION",
                        "strategy_badge": "🤖 MT5 Real Deal",
                        "management_note_th": f"ออเดอร์ปิดจริงใน MT5 (Ticket #{ticket_int}, PnL: ${tot_pnl:+.2f})",
                        "closed_ts": int(time.time()),
                    }
                    self.order_history.append(new_hist)
                    self.save_to_disk()
                    return True
            return False

        now_ts = int(time.time())
        target_ord["ea_dispatch_status"] = status
        is_rejection = (
            status.startswith("REJECTED")
            or status.startswith("FAILED")
            or status
            in (
                "SKIPPED_DUPLICATE",
                "SKIPPED_KILL_SWITCH",
                "SKIPPED_ROLLOVER",
                "STALE_SIGNAL",
            )
        )
        if is_rejection:
            target_ord["ea_last_error"] = rec.get("error_msg") or status
            # If this order never got an MT5 ticket, purge it silently from active orders immediately
            if not self._has_valid_broker_ticket(target_ord):
                oid = target_ord.get("order_id")
                if oid:
                    self.purge_unexecuted_order(oid, reason=f"MT5_{status}")
                return True
            self._sync_primary()
            self.save_to_disk()
            return True

        target_ord["ea_last_error"] = ""
        target_ord["reconcile_miss_count"] = 0

        if status == "PLACED":
            if ticket_int > 0:
                target_ord["broker_ticket"] = ticket_int
            target_ord["status"] = "PENDING"
            if fill_px > 0.0:
                target_ord["entry_mt5"] = fill_px
        elif status in ("FILLED", "OPENED"):
            if ticket_int > 0:
                target_ord["broker_ticket"] = ticket_int
            if fill_px > 0.0:
                target_ord["entry_mt5"] = fill_px
                target_ord["filled_price"] = fill_px
                target_ord["mt5_real_open_price"] = fill_px
                self._recompute_order_anchors(target_ord)
            rep_sl = float(rec.get("sl") or 0.0)
            rep_tp = float(rec.get("tp") or 0.0)
            if rep_sl > 0.0:
                target_ord["mt5_real_sl"] = rep_sl
                target_ord["stop_mt5"] = rep_sl
                target_ord["desired_stop_mt5"] = rep_sl
            if rep_tp > 0.0:
                target_ord["mt5_real_tp"] = rep_tp
                target_ord["target_mt5"] = rep_tp
                target_ord["desired_target_mt5"] = rep_tp
                target_ord["initial_target_mt5"] = rep_tp
                self._recompute_order_anchors(target_ord)
            target_ord["status"] = "FILLED"
            if not target_ord.get("filled_ts"):
                target_ord["filled_ts"] = now_ts
            # Enrich execution report with lifecycle metadata so notifications always carry accurate strategy badge
            rec["strategy_badge"] = target_ord.get("strategy_badge")
            rec["strategy_mode"] = target_ord.get("strategy_mode")
            rec["is_rapid_fire"] = target_ord.get("is_rapid_fire")
            rec["actual_risk_usd"] = target_ord.get("actual_risk_usd")
            rec["potential_profit_usd"] = target_ord.get("potential_profit_usd")
            rec["reward_risk"] = target_ord.get("reward_risk")
            if not rec.get("sl") and target_ord.get("desired_stop_mt5"):
                rec["sl"] = target_ord.get("desired_stop_mt5")
            if not rec.get("tp") and target_ord.get("desired_target_mt5"):
                rec["tp"] = target_ord.get("desired_target_mt5")
        elif status == "PARTIAL_CLOSED":
            closed_lot = float(rec.get("lot") or 0.0)
            cur_lot = float(target_ord.get("lot_size") or 0.0)
            if closed_lot > 0.0 and cur_lot > closed_lot:
                target_ord["lot_size"] = round(cur_lot - closed_lot, 2)
            new_sl = float(rec.get("sl") or 0.0)
            if new_sl > 0.0:
                target_ord["mt5_real_sl"] = new_sl
                target_ord["stop_mt5"] = new_sl
                target_ord["desired_stop_mt5"] = new_sl
                target_ord["sl_moved_breakeven"] = True
            target_ord["tp1_hit"] = True
        elif status == "MODIFIED":
            new_sl = float(rec.get("sl") or 0.0)
            new_tp = float(rec.get("tp") or 0.0)
            if new_sl > 0.0:
                target_ord["mt5_real_sl"] = new_sl
                target_ord["stop_mt5"] = new_sl
            if new_tp > 0.0:
                target_ord["mt5_real_tp"] = new_tp
                target_ord["target_mt5"] = new_tp
        elif status in ("CLOSED", "DEAL_CLOSED"):
            deal_profit = float(rec.get("profit") or 0.0)
            deal_swap = float(rec.get("swap") or 0.0)
            deal_comm = float(rec.get("commission") or 0.0)
            deal_px = float(rec.get("fill_price") or fill_px or 0.0)
            deal_reason = rec.get("close_reason") or rec.get("deal_reason") or "MT5_CLOSED"
            has_financials = rec.get("profit") is not None or rec.get("deal") is not None
            total_net_pnl = round(deal_profit + deal_swap + deal_comm, 2) if has_financials else None

            oid = target_ord.get("order_id")
            if oid:
                self.close_order_by_id(
                    oid,
                    current_price=deal_px or None,
                    reason=deal_reason,
                    realized_pnl_usd=total_net_pnl,
                    swap_usd=deal_swap,
                    commission_usd=deal_comm,
                    deal_id=rec.get("deal"),
                )
                return True
        elif status == "CANCELLED":
            oid = target_ord.get("order_id")
            if oid:
                self.cancel_active_order(reason="MT5_CANCELLED", order_id=oid)
                return True

        self._sync_primary()
        self.save_to_disk()
        return True

    @staticmethod
    def _normalize_mt5_symbol(raw_sym: str) -> str:
        s = str(raw_sym or "XAUUSD").upper().strip()
        if "XAU" in s or "GOLD" in s:
            return "XAUUSD"
        if "BTC" in s:
            return "BTCUSD"
        if "EURUSD" in s:
            return "EURUSD"
        if "GBPUSD" in s:
            return "GBPUSD"
        return s

    def _adopt_mt5_position(
        self,
        pos: Dict[str, Any],
        now_ts: int,
        expected_symbol: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Auto-adopt an open MT5 position opened outside KAIROS (Manual / Mobile / Other EA)
        and manage it with Option 2: Full Fast Profit Harvester (Hard SL + Spread-Safe BE+ + Ratchet SL + TP Compression + Reversal Harvest)."""
        tk_str = str(pos.get("ticket") or "").strip()
        if not tk_str:
            return None
        norm_sym = self._normalize_mt5_symbol(str(pos.get("symbol") or "XAUUSD"))
        if expected_symbol and norm_sym != expected_symbol.upper():
            return None

        raw_type = str(pos.get("type") or "").upper()
        side = "BUY" if "BUY" in raw_type else ("SELL" if "SELL" in raw_type else "")
        if not side:
            return None

        open_px = float(pos.get("open_price") or 0.0)
        if open_px <= 0.0:
            return None

        is_btc = "BTC" in norm_sym
        is_forex = ("EUR" in norm_sym or "GBP" in norm_sym or ("USD" in norm_sym and "XAU" not in norm_sym and not is_btc))
        pip_digits = 5 if is_forex else 2
        contract_size = 1.0 if is_btc else (100000.0 if is_forex else 100.0)
        point_size = 0.00001 if is_forex else 0.01

        lot = round(max(0.01, float(pos.get("lots") or pos.get("volume") or pos.get("lot") or 0.01)), 2)
        pos_sl = round(float(pos.get("sl") or 0.0), pip_digits)
        pos_tp = round(float(pos.get("tp") or 0.0), pip_digits)
        real_pnl = round(float(pos.get("profit") or 0.0), 2)
        magic_val = int(pos.get("magic") or 0)
        comment_str = str(pos.get("comment") or "").strip()

        # Default Emergency Hard SL if user opened a manual trade with SL=0!
        emerg_sl_dist = 45.0 if is_btc else (0.0035 if is_forex else 4.00)
        if pos_sl <= 0.0:
            des_sl = round(open_px - emerg_sl_dist, pip_digits) if side == "BUY" else round(open_px + emerg_sl_dist, pip_digits)
        else:
            des_sl = pos_sl

        sl_dist = abs(open_px - des_sl) if des_sl > 0.0 else emerg_sl_dist
        # Virtual TP reference ($2.50 Gold) when manual trade has TP=0 so Ratchet SL & Reversal Harvest still protect profits!
        default_tp_dist = 35.0 if is_btc else (0.0025 if is_forex else 2.50)
        tp_dist = abs(pos_tp - open_px) if pos_tp > 0.0 else default_tp_dist
        eff_tp = pos_tp if pos_tp > 0.0 else (round(open_px + default_tp_dist, pip_digits) if side == "BUY" else round(open_px - default_tp_dist, pip_digits))
        tp1 = round(open_px + (tp_dist * 0.5), pip_digits) if side == "BUY" else round(open_px - (tp_dist * 0.5), pip_digits)
        risk_usd = round(max(1.0, sl_dist * lot * contract_size), 2)
        pot_profit_usd = round(max(1.0, tp_dist * lot * contract_size), 2)
        rr = round(tp_dist / max(0.01, sl_dist), 2)

        is_kairos_magic = (magic_val == 797979)
        strat_mode = "MT5_MANUAL" if not is_kairos_magic else ("SMC_SWING" if "SMC" in comment_str.upper() else "RAPID_FIRE")
        badge = "🖐️ MT5 Manual" if not is_kairos_magic else ("🏛️ SMC Swing" if strat_mode == "SMC_SWING" else "⚡ Rapid Fire")
        # Option 2: Manual orders use Full Fast Profit Harvester (`is_rapid_fire=True`)!
        use_fast_harvester = (strat_mode != "SMC_SWING")

        adopted: Dict[str, Any] = {
            "order_id": f"MT5-MAN-{norm_sym}-{side}-{tk_str}" if not is_kairos_magic else f"K79-SYNC-{norm_sym}-{side}-{tk_str}",
            "order_index": len(self.active_orders) + 1,
            "symbol": norm_sym,
            "pip_digits": pip_digits,
            "contract_size": contract_size,
            "point_size": point_size,
            "side": side,
            "strategy_mode": strat_mode,
            "strategy_badge": badge,
            "comment": comment_str or f"MT5-MAN-{side}",
            "purpose": "MANUAL_ADOPTED" if not is_kairos_magic else "SYNCED",
            "purpose_th": "ไม้มือ MT5 (KAIROS ดูแลเก็บเร็ว)" if not is_kairos_magic else f"ไม้ซิงก์ ({badge})",
            "execution_type": "MARKET",
            "order_type": f"{side} MT5 ({'Manual' if not is_kairos_magic else 'Synced'})",
            "status": "FILLED",
            "timeframe": "M1",
            "trading_style": "rapid_fire_test" if use_fast_harvester else "intraday",
            "is_robot_scalper": False,
            "is_rapid_fire": use_fast_harvester,
            "is_manual_mt5": not is_kairos_magic,
            "mt5_magic": magic_val,
            "broker_ticket": int(tk_str) if tk_str.isdigit() else tk_str,
            "ea_dispatch_status": "ADOPTED_MT5",
            "entry_mt5": round(open_px, pip_digits),
            "filled_price": round(open_px, pip_digits),
            "mt5_real_open_price": round(open_px, pip_digits),
            "stop_mt5": pos_sl if pos_sl > 0.0 else des_sl,
            "initial_stop_mt5": des_sl,
            "desired_stop_mt5": des_sl,
            "mt5_real_sl": pos_sl,
            "initial_sl_dist": round(sl_dist, pip_digits),
            "target_mt5": pos_tp if pos_tp > 0.0 else eff_tp,
            "initial_target_mt5": eff_tp,
            "desired_target_mt5": pos_tp if pos_tp > 0.0 else 0.0,
            "mt5_real_tp": pos_tp,
            "initial_tp_dist": round(tp_dist, pip_digits),
            "tp1_mt5": tp1,
            "ratchet_stage": 0,
            "tp_compression_stage": 0,
            "trailing_step_index": 0,
            "lot_size": lot,
            "actual_risk_usd": risk_usd,
            "potential_profit_usd": pot_profit_usd,
            "reward_risk": rr,
            "confluence_score": 75,
            "created_ts": now_ts,
            "created_bkk": _now_bkk_str(now_ts),
            "filled_ts": now_ts - 12,
            "tp1_hit": False,
            "sl_moved_breakeven": False,
            "floating_pnl_usd": real_pnl,
            "mt5_real_pnl_usd": real_pnl,
            "mt5_real_pnl_ts": now_ts,
            "floating_pnl_r": round(real_pnl / risk_usd, 2),
            "highest_pnl_r": round(real_pnl / risk_usd, 2),
            "highest_pnl_usd": real_pnl,
            "highest_tp_progress": 0.0,
            "lowest_pnl_r": round(real_pnl / risk_usd, 2),
            "management_note_th": (
                f"🖐️ รับดูแลไม้มือ MT5 #{tk_str} ({side} {lot:.2f} @ {open_px:.2f}) เต็มระบบเก็บเร็ว "
                f"(Spread-Safe BE+ / Ratchet SL / TP Compression / Reversal Harvest)"
            ),
        }
        self._recompute_order_anchors(adopted)
        return adopted

    def _adopt_mt5_pending(
        self,
        po: Dict[str, Any],
        now_ts: int,
        expected_symbol: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Auto-adopt an untracked MT5 pending order so it appears on Dashboard and can be managed."""
        tk_str = str(po.get("ticket") or "").strip()
        if not tk_str:
            return None
        norm_sym = self._normalize_mt5_symbol(str(po.get("symbol") or "XAUUSD"))
        if expected_symbol and norm_sym != expected_symbol.upper():
            return None
        raw_type = str(po.get("type") or "").upper()
        side = "BUY" if "BUY" in raw_type else ("SELL" if "SELL" in raw_type else "")
        if not side:
            return None
        open_px = float(po.get("open_price") or 0.0)
        if open_px <= 0.0:
            return None

        is_btc = "BTC" in norm_sym
        is_forex = ("EUR" in norm_sym or "GBP" in norm_sym or ("USD" in norm_sym and "XAU" not in norm_sym and not is_btc))
        pip_digits = 5 if is_forex else 2
        contract_size = 1.0 if is_btc else (100000.0 if is_forex else 100.0)
        point_size = 0.00001 if is_forex else 0.01
        lot = round(max(0.01, float(po.get("lots") or po.get("volume") or po.get("lot") or 0.01)), 2)
        pos_sl = round(float(po.get("sl") or 0.0), pip_digits)
        pos_tp = round(float(po.get("tp") or 0.0), pip_digits)
        magic_val = int(po.get("magic") or 0)
        is_kairos_magic = (magic_val == 797979)
        comment_str = str(po.get("comment") or "").upper()
        is_rapid = "RAPID" in comment_str
        strat_mode = "RAPID_FIRE" if is_rapid else ("SMC_SWING" if is_kairos_magic else "MT5_MANUAL")
        style_val = "rapid_fire_test" if is_rapid else "intraday"

        return {
            "order_id": f"MT5-PEND-{norm_sym}-{side}-{tk_str}",
            "order_index": len(self.active_orders) + 1,
            "symbol": norm_sym,
            "pip_digits": pip_digits,
            "contract_size": contract_size,
            "point_size": point_size,
            "side": side,
            "strategy_mode": strat_mode,
            "strategy_badge": "⚡ Rapid Pending" if is_rapid else ("🏛️ SMC Pending" if is_kairos_magic else "🖐️ MT5 Manual Pending"),
            "comment": str(po.get("comment") or f"MT5-PEND-{side}"),
            "purpose": "MANUAL_PENDING",
            "purpose_th": "คำสั่งรอล่วงหน้า MT5 (Manual)",
            "execution_type": "LIMIT",
            "order_type": f"{side} PENDING (MT5)",
            "status": "PENDING",
            "timeframe": "M1",
            "trading_style": style_val,
            "is_rapid_fire": is_rapid,
            "is_manual_mt5": not is_kairos_magic,
            "mt5_magic": magic_val,
            "broker_ticket": int(tk_str) if tk_str.isdigit() else tk_str,
            "ea_dispatch_status": "ADOPTED_MT5",
            "entry_mt5": round(open_px, pip_digits),
            "stop_mt5": pos_sl,
            "initial_stop_mt5": pos_sl,
            "target_mt5": pos_tp,
            "initial_target_mt5": pos_tp,
            "tp1_mt5": pos_tp,
            "lot_size": lot,
            "actual_risk_usd": round(max(1.0, abs(open_px - pos_sl) * lot * contract_size), 2) if pos_sl > 0 else 4.0,
            "potential_profit_usd": round(max(1.0, abs(pos_tp - open_px) * lot * contract_size), 2) if pos_tp > 0 else 4.0,
            "reward_risk": round(abs(pos_tp - open_px) / max(0.01, abs(open_px - pos_sl)), 2) if (pos_sl > 0 and pos_tp > 0) else 1.0,
            "created_ts": now_ts,
            "created_bkk": _now_bkk_str(now_ts),
            "floating_pnl_usd": 0.0,
            "floating_pnl_r": 0.0,
            "management_note_th": f"⏳ ซิงก์คำสั่งรอล่วงหน้า MT5 #{tk_str} ({side} @ {open_px:.2f}) เข้าสู่ Dashboard แล้ว",
        }

    def reconcile_mt5_positions(
        self,
        open_positions: List[Dict[str, Any]],
        pending_orders: Optional[List[Dict[str, Any]]] = None,
        current_price: float = 0.0,
        adopt_external: bool = True,
        expected_symbol: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Reconcile active tracked orders against live MT5 positions & pending orders,
        and auto-adopt any untracked manual/external MT5 orders when adopt_external=True."""
        if not self.has_active_order() and not open_positions and not pending_orders:
            return None

        pos_by_ticket: Dict[str, Dict[str, Any]] = {}
        for p in (open_positions or []):
            t = str(p.get("ticket") or "").strip()
            if t:
                pos_by_ticket[t] = p

        pend_by_ticket: Dict[str, Dict[str, Any]] = {}
        for po in (pending_orders or []):
            t = str(po.get("ticket") or "").strip()
            if t:
                pend_by_ticket[t] = po

        now_ts = int(time.time())
        changed = False
        reconcile_event = None

        for ord_item in list(self.active_orders):
            bt = str(ord_item.get("broker_ticket") or "").strip()

            # Recover missing broker_ticket via comment == order_id
            if not bt and ord_item.get("order_id"):
                oid = ord_item["order_id"]
                for tk, p in pos_by_ticket.items():
                    if str(p.get("comment") or "") == oid:
                        ord_item["broker_ticket"] = int(tk) if tk.isdigit() else tk
                        bt = tk
                        changed = True
                        break
                if not bt:
                    for tk, po in pend_by_ticket.items():
                        if str(po.get("comment") or "") == oid:
                            ord_item["broker_ticket"] = int(tk) if tk.isdigit() else tk
                            bt = tk
                            changed = True
                            break

            if not self._has_valid_broker_ticket(ord_item):
                # Ghost Order Detection: Order never received a valid numeric ticket from MT5
                miss = int(ord_item.get("reconcile_miss_count") or 0) + 1
                ord_item["reconcile_miss_count"] = miss
                age_sec = now_ts - int(ord_item.get("created_ts") or now_ts)
                disp_st = str(ord_item.get("ea_dispatch_status") or "").upper()
                is_failed_dispatch = (
                    disp_st.startswith("REJECTED")
                    or disp_st.startswith("FAILED")
                    or disp_st in ("SKIPPED_KILL_SWITCH", "SKIPPED_ROLLOVER", "STALE_SIGNAL")
                )
                if is_failed_dispatch or (miss >= 2 and age_sec >= 8):
                    oid = ord_item.get("order_id")
                    if oid:
                        clean_reason = f"GHOST_CLEANUP_{disp_st}" if is_failed_dispatch else "GHOST_UNMATCHED_CLEANUP"
                        reconcile_event = self.purge_unexecuted_order(oid, reason=clean_reason)
                        changed = True
                continue

            if bt in pos_by_ticket:
                pos = pos_by_ticket[bt]
                ord_item["reconcile_miss_count"] = 0
                o_sym = str(ord_item.get("symbol") or "XAUUSD").upper()
                o_forex = ("EUR" in o_sym or "GBP" in o_sym or ("USD" in o_sym and "XAU" not in o_sym and "BTC" not in o_sym))
                o_digits = int(ord_item.get("pip_digits") or (5 if o_forex else 2))
                o_eps = 0.00005 if o_forex else 0.05
                o_side = str(ord_item.get("side") or "").upper()

                open_px = float(pos.get("open_price") or 0.0)
                if ord_item.get("status") == "PENDING":
                    ord_item["status"] = "FILLED"
                    ord_item["filled_ts"] = now_ts
                    if open_px > 0.0:
                        ord_item["entry_mt5"] = round(open_px, o_digits)
                        ord_item["filled_price"] = round(open_px, o_digits)
                        ord_item["mt5_real_open_price"] = round(open_px, o_digits)
                        self._recompute_order_anchors(ord_item)
                    changed = True
                elif open_px > 0.0:
                    ord_item["mt5_real_open_price"] = round(open_px, o_digits)
                    if abs(open_px - float(ord_item.get("filled_price") or ord_item.get("entry_mt5") or 0.0)) > o_eps:
                        ord_item["entry_mt5"] = round(open_px, o_digits)
                        ord_item["filled_price"] = round(open_px, o_digits)
                        self._recompute_order_anchors(ord_item)
                        changed = True

                # Capture real MT5 net floating PnL (already includes live broker spread + swap!)
                if pos.get("profit") is not None:
                    real_p = round(float(pos["profit"]), 2)
                    ord_item["mt5_real_pnl_usd"] = real_p
                    ord_item["mt5_real_pnl_ts"] = now_ts
                    ord_item["floating_pnl_usd"] = real_p
                    risk_u = max(1.0, float(ord_item.get("actual_risk_usd") or 50.0))
                    ord_item["floating_pnl_r"] = round(real_p / risk_u, 2)
                    ord_item["highest_pnl_usd"] = max(float(ord_item.get("highest_pnl_usd") or real_p), real_p)
                    ord_item["highest_pnl_r"] = max(float(ord_item.get("highest_pnl_r") or ord_item["floating_pnl_r"]), ord_item["floating_pnl_r"])

                pos_vol = float(pos.get("lots") or pos.get("volume") or pos.get("lot") or 0.0)
                if pos_vol > 0.0 and abs(pos_vol - float(ord_item.get("lot_size") or 0.0)) > 0.005:
                    ord_item["lot_size"] = round(pos_vol, 2)
                    changed = True

                pos_sl = float(pos.get("sl") or 0.0)
                if pos_sl > 0.0:
                    pos_sl_r = round(pos_sl, o_digits)
                    ord_item["mt5_real_sl"] = pos_sl_r
                    # If MT5 EA moved SL even tighter (via Local Tick BE/Trailing), adopt it as desired_stop_mt5 too!
                    des_sl = float(ord_item.get("desired_stop_mt5") or 0.0)
                    ea_is_tighter = (
                        des_sl <= 0.0
                        or (o_side == "BUY" and pos_sl_r > des_sl + o_eps)
                        or (o_side == "SELL" and pos_sl_r < des_sl - o_eps)
                    )
                    if ea_is_tighter:
                        ord_item["desired_stop_mt5"] = pos_sl_r
                    if abs(pos_sl_r - float(ord_item.get("stop_mt5") or 0.0)) > o_eps:
                        ord_item["stop_mt5"] = pos_sl_r
                        changed = True

                pos_tp = float(pos.get("tp") or 0.0)
                if pos_tp > 0.0:
                    pos_tp_r = round(pos_tp, o_digits)
                    ord_item["mt5_real_tp"] = pos_tp_r
                    if not ord_item.get("desired_target_mt5"):
                        ord_item["desired_target_mt5"] = pos_tp_r
                    if not ord_item.get("initial_target_mt5"):
                        ord_item["initial_target_mt5"] = pos_tp_r
                        self._recompute_order_anchors(ord_item)
                    if abs(pos_tp_r - float(ord_item.get("target_mt5") or 0.0)) > o_eps:
                        ord_item["target_mt5"] = pos_tp_r
                        changed = True
            elif bt in pend_by_ticket:
                ord_item["reconcile_miss_count"] = 0
            else:
                miss = int(ord_item.get("reconcile_miss_count") or 0) + 1
                ord_item["reconcile_miss_count"] = miss
                age_sec = max(0, now_ts - int(ord_item.get("created_ts") or now_ts))
                # If ticket is missing from both open positions and pending orders in MT5 for 2+ heartbeats,
                # it has been closed or cancelled externally in MT5. Clean it immediately!
                if miss >= 2:
                    oid = ord_item.get("order_id")
                    if oid:
                        if ord_item.get("status") == "PENDING":
                            reconcile_event = self.cancel_active_order(reason="MT5_EXTERNAL_CANCEL", order_id=oid)
                        else:
                            reconcile_event = self.close_order_by_id(
                                oid,
                                current_price=current_price or None,
                                reason="MT5_EXTERNAL_CLOSE",
                            )
                        changed = True

        # Auto-Adopt any open MT5 positions & pending orders NOT yet tracked by KAIROS (e.g. opened manually on MT5!)
        if adopt_external:
            tracked_tickets = {
                str(o.get("broker_ticket") or "").strip()
                for o in self.active_orders
                if o.get("broker_ticket")
            }
            for tk, pos in pos_by_ticket.items():
                if tk not in tracked_tickets:
                    adopted = self._adopt_mt5_position(pos, now_ts, expected_symbol=expected_symbol)
                    if adopted:
                        self.active_orders.append(adopted)
                        tracked_tickets.add(tk)
                        changed = True
                        reconcile_event = {
                            "type": "MT5_ORDER_ADOPTED",
                            "order_id": adopted["order_id"],
                            "broker_ticket": adopted["broker_ticket"],
                            "side": adopted["side"],
                            "message": adopted["management_note_th"],
                        }
            for tk, po in pend_by_ticket.items():
                if tk not in tracked_tickets:
                    adopted_p = self._adopt_mt5_pending(po, now_ts, expected_symbol=expected_symbol)
                    if adopted_p:
                        self.active_orders.append(adopted_p)
                        tracked_tickets.add(tk)
                        changed = True

        if changed:
            self._sync_primary()
            if reconcile_event:
                self.last_event = reconcile_event
            self.save_to_disk()
        return reconcile_event

    def force_sync_with_mt5(
        self,
        open_positions: List[Dict[str, Any]],
        pending_orders: Optional[List[Dict[str, Any]]] = None,
        current_price: float = 0.0,
    ) -> Dict[str, Any]:
        """Force immediate full synchronization with live MT5 state. Purge all ghost/unmatched orders."""
        mt5_open_tickets = {
            str(p.get("ticket") or "").strip(): p
            for p in (open_positions or [])
            if p.get("ticket")
        }
        mt5_pend_tickets = {
            str(po.get("ticket") or "").strip(): po
            for po in (pending_orders or [])
            if po.get("ticket")
        }

        purged = []
        synced = []

        for ord_item in list(self.active_orders):
            bt = str(ord_item.get("broker_ticket") or "").strip()
            oid = ord_item.get("order_id")

            if bt and bt in mt5_open_tickets:
                pos = mt5_open_tickets[bt]
                ord_item["status"] = "FILLED"
                ord_item["reconcile_miss_count"] = 0
                open_px = float(pos.get("open_price") or 0.0)
                if open_px > 0.0:
                    ord_item["entry_mt5"] = open_px
                    ord_item["filled_price"] = open_px
                    ord_item["mt5_real_open_price"] = open_px
                    self._recompute_order_anchors(ord_item)
                if pos.get("profit") is not None:
                    ord_item["mt5_real_pnl_usd"] = round(float(pos["profit"]), 2)
                    ord_item["mt5_real_pnl_ts"] = int(time.time())
                synced.append(bt)
            elif bt and bt in mt5_pend_tickets:
                ord_item["status"] = "PENDING"
                ord_item["reconcile_miss_count"] = 0
                synced.append(bt)
            else:
                # Unmatched in MT5 -> Purge immediately!
                if not self._has_valid_broker_ticket(ord_item):
                    if oid:
                        self.purge_unexecuted_order(oid, reason="MANUAL_SYNC_PURGE")
                elif ord_item.get("status") == "PENDING":
                    self.cancel_active_order(reason="MANUAL_SYNC_PURGE", order_id=oid)
                else:
                    self.close_order_by_id(
                        oid,
                        current_price=current_price or None,
                        reason="MANUAL_SYNC_PURGE",
                    )
                purged.append(oid or bt or "unknown")

        self._sync_primary()
        self.save_to_disk()
        return {
            "status": "ok",
            "purged_count": len(purged),
            "purged_orders": purged,
            "synced_count": len(synced),
            "synced_tickets": synced,
            "mt5_open_count": len(mt5_open_tickets),
            "mt5_pending_count": len(mt5_pend_tickets),
        }
