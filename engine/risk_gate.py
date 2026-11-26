#!/usr/bin/env python3
"""Deterministic Position Sizing & Risk Gate Engine (risk_gate.py).

Evolved from day-trader-skill's size.py and check.py for XAU/USD on MT5:
  - Applies Broker Price Offset ($) and Broker Spread (Points) calibration
  - Calculates exact Gold Lot Size (0.01 step) for both BUY and SELL setups:
      Lot Size = (Account Equity * Risk %) / (SL Distance ($) * Contract Size)
  - Enforces hard Risk Gate rules (PASS / CAUTION / REJECT):
      * REJECT if R:R < 1.5
      * REJECT if Expected Value (EV) <= 0
      * REJECT if inside +-30 min USD Red-Folder News Blackout
      * REJECT if Lot Size < 0.01 (SL too wide for account risk budget)
      * CAUTION if SL < 0.8 * ATR(14) (too tight for Gold)
      * CAUTION if Sweep Risk (P_sweep) > max_sweep_risk_pct
      * CAUTION if Spread > 25% of SL distance or inside Daily Rollover gap
"""

import hashlib
import json
import math
from typing import Any, Dict, List, Optional

from engine.structure import r2


def floor_lot(raw_lot: float, lot_step: float = 0.01, max_lot: float = 10.0) -> float:
    if raw_lot <= 0 or lot_step <= 0:
        return 0.0
    steps = math.floor((raw_lot + 1e-9) / lot_step)
    sized = round(steps * lot_step, 2)
    return min(max_lot, max(0.0, sized))


def order_fingerprint(ticket: Dict[str, Any]) -> str:
    core = {
        "symbol": ticket.get("symbol"),
        "side": ticket.get("side"),
        "entry_mt5": ticket.get("entry_mt5"),
        "stop_mt5": ticket.get("stop_mt5"),
        "target_mt5": ticket.get("target_mt5"),
        "lot_size": ticket.get("lot_size"),
    }
    blob = json.dumps(core, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def evaluate_risk_and_size(
    trade_setup: Dict[str, Any],
    simulation: Dict[str, Any],
    news_status: Dict[str, Any],
    config: Dict[str, Any],
) -> Dict[str, Any]:
    """Pure function: size position across assets and run deterministic Risk Gate checks."""
    symbol = str(trade_setup.get("symbol") or config.get("symbol") or "XAUUSD").upper()
    is_crypto = "BTC" in symbol
    is_forex = ("EUR" in symbol or "GBP" in symbol or ("USD" in symbol and "XAU" not in symbol and not is_crypto))
    pip_digits = 5 if is_forex else 2

    def r_sym(val: Optional[float]) -> Optional[float]:
        return round(float(val), pip_digits) if val is not None else None

    balance = float(config.get("account_balance") or 30.0)
    risk_pct = float(config.get("risk_per_trade_pct") or 1.0)
    if is_crypto:
        def_contract_size = 1.0
    elif is_forex:
        def_contract_size = 100000.0
    else:
        def_contract_size = 100.0
    contract_size = float(config.get("contract_size") or def_contract_size)
    min_lot = float(config.get("min_lot") or 0.01)
    max_lot = float(config.get("max_lot") or 10.0)
    lot_step = float(config.get("lot_step") or 0.01)

    trading_style = str(trade_setup.get("trading_style") or config.get("trading_style") or "intraday").lower()
    is_smc_swing = str(trade_setup.get("strategy_mode", "")).upper() == "SMC_SWING" or trading_style == "intraday"
    is_rapid = (not is_smc_swing) and (trading_style == "rapid_fire_test" or str(trade_setup.get("strategy_mode", "")).upper() == "RAPID_FIRE")
    is_robot = (not is_smc_swing) and (trading_style == "robot_scalper" or str(trade_setup.get("strategy_mode", "")).upper() == "ROBOT_SCALP")
    is_micro = (not is_smc_swing) and (trading_style == "micro_scalp")
    is_scalp = (not is_smc_swing) and (trading_style in ("scalping", "micro_scalp", "robot_scalper", "rapid_fire_test"))
    min_rr = float(config.get("min_reward_risk") or 1.5)
    if is_rapid:
        min_rr = min(min_rr, 0.85)
    elif is_robot:
        min_rr = min(min_rr, 0.45)
    elif is_scalp:
        min_rr = min(min_rr, 1.15)
    min_sl_atr = float(config.get("min_sl_atr_mult") or 0.8)
    if is_rapid:
        min_sl_atr = min(min_sl_atr, 0.10)
    elif is_robot:
        min_sl_atr = min(min_sl_atr, 0.35)
    elif is_micro:
        min_sl_atr = min(min_sl_atr, 0.50)
    elif is_scalp:
        min_sl_atr = min(min_sl_atr, 0.65)
    max_sweep_pct = float(config.get("max_sweep_risk_pct") or 20.0)
    min_win_prob = float(config.get("min_win_prob_pct") or 0.0)

    broker_offset = float(config.get("broker_price_offset") or 0.0)
    def_spread_pts = 1500.0 if is_crypto else (15.0 if is_forex else 25.0)
    spread_points = float(config.get("broker_spread_points") or def_spread_pts)
    point_size = float(config.get("point_size") or (0.00001 if is_forex else 0.01))
    spread_usd = round(spread_points * point_size, pip_digits)

    side = str(trade_setup["side"]).upper()
    entry_raw = float(trade_setup["entry"])
    stop_raw = float(trade_setup["stop"])
    target_raw = float(trade_setup["target"])

    # Apply Broker Offset so levels match the user's MT5 chart directly
    entry_mt5 = r_sym(entry_raw + broker_offset)
    stop_mt5 = r_sym(stop_raw + broker_offset)
    target_mt5 = r_sym(target_raw + broker_offset)
    scenario_b_mt5 = r_sym(float(trade_setup.get("scenario_b_sweep_reentry") or stop_raw) + broker_offset)
    scenario_c_mt5 = r_sym(float(trade_setup.get("scenario_c_invalidation") or stop_raw) + broker_offset)

    sl_distance_usd = max(point_size, abs(entry_mt5 - stop_mt5))
    tp_distance_usd = max(point_size, abs(target_mt5 - entry_mt5))
    rr = round(tp_distance_usd / sl_distance_usd, 2)
    sl_atr_ratio = float(trade_setup.get("sl_atr_ratio") or 1.0)

    tp1_raw = trade_setup.get("tp1")
    if tp1_raw is not None:
        tp1_mt5 = r_sym(float(tp1_raw) + broker_offset)
    else:
        tp1_mt5 = r_sym(entry_mt5 + sl_distance_usd if side == "BUY" else entry_mt5 - sl_distance_usd)
    breakeven_offset = 5.0 if is_crypto else (0.00015 if is_forex else 0.15)
    breakeven_sl_mt5 = r_sym(entry_mt5 + breakeven_offset if side == "BUY" else entry_mt5 - breakeven_offset)

    probs = simulation.get("probabilities", {})
    ev_r = float(simulation.get("expected_value_r") or 0.0)
    win_pct = float(probs.get("win_pct") or 0.0)
    sweep_pct = float(probs.get("sweep_risk_pct") or 0.0)

    alloc_factor = float(trade_setup.get("allocation_factor") or 1.0)
    adapt_cfg = config.get("adaptive_tuning") or {}
    adapt_lot_scale = float(adapt_cfg.get("lot_scale") or 1.0)
    eff_alloc = max(0.35, min(1.40, alloc_factor if is_rapid else (alloc_factor * adapt_lot_scale)))

    confluence_score = int(trade_setup.get("confluence_score") or 65)
    candle_sig = trade_setup.get("candle_signal") or {}
    candle_aligned = bool(candle_sig.get("aligned", False))
    candle_str = int(candle_sig.get("strength") or 0)
    vol_scale = trade_setup.get("volume_tpsl_scaling") or {}
    delta_aligned = bool(vol_scale.get("delta_aligned", False))
    is_counter_trend = bool(trade_setup.get("is_counter_trend", False))

    # Smart Conviction-Based Dynamic Lot Allocation (Tier A+ / A / B / C)
    leverage = max(1.0, float(config.get("leverage") or 100.0))
    margin_util_cap = 0.45 if balance < 250.0 else 0.25
    max_margin_lot = floor_lot((balance * margin_util_cap * leverage) / max(1.0, contract_size * entry_mt5), lot_step=lot_step, max_lot=max_lot)
    max_allowed_lot = floor_lot((balance * leverage) / max(1.0, contract_size * entry_mt5), lot_step=lot_step, max_lot=max_lot)
    loss_per_1lot = max(0.01, sl_distance_usd * contract_size)
    max_loss_cfg = float(config.get("max_loss_usd") or 0.0)

    # Determine Conviction Tier from Confluence + Candlestick + Monte Carlo + Adaptive state
    in_defensive_adapt = adapt_lot_scale < 0.85
    if (
        not in_defensive_adapt
        and confluence_score >= 85
        and eff_alloc >= 1.15
        and win_pct >= 57.0
        and (candle_aligned or delta_aligned)
        and not (is_counter_trend and candle_str < 82)
    ):
        lot_tier = "A+"
        lot_tier_th = "Tier A+ (สไนเปอร์ความเชื่อมั่นสูงมาก)"
        tier_risk_mult = 1.85
        micro_max_risk_pct = 10.0
        micro_lot_cap = 0.03
    elif (
        not in_defensive_adapt
        and confluence_score >= 76
        and eff_alloc >= 1.00
        and win_pct >= 53.0
    ):
        lot_tier = "A"
        lot_tier_th = "Tier A (สัญญาณแข็งแกร่ง)"
        tier_risk_mult = 1.38
        micro_max_risk_pct = 8.0
        micro_lot_cap = 0.02
    elif not in_defensive_adapt and confluence_score >= 65 and eff_alloc >= 0.85:
        lot_tier = "B"
        lot_tier_th = "Tier B (มาตรฐาน)"
        tier_risk_mult = 1.00
        micro_max_risk_pct = 5.5
        micro_lot_cap = 0.02
    else:
        lot_tier = "C"
        lot_tier_th = "Tier C (ระมัดระวัง/ปรับลดความเสี่ยง)"
        tier_risk_mult = 0.65
        micro_max_risk_pct = 4.5
        micro_lot_cap = 0.01

    risk_budget_usd = round(balance * (risk_pct / 100.0) * tier_risk_mult * max(0.5, min(1.25, adapt_lot_scale)), 2)

    if is_robot:
        robot_cfg = config.get("robot_scalper") or {}
        cfg_lot = float(robot_cfg.get("lot_size") or 0.01)
        lot_size = min(cfg_lot, 0.01) if min_lot <= 0.01 else min_lot
    elif is_rapid:
        rapid_cfg = config.get("rapid_fire_test") or {}
        cfg_lot = float(rapid_cfg.get("lot_size") or 0.01)
        lot_size = min(cfg_lot, 0.01) if min_lot <= 0.01 else min_lot
    else:
        # Micro-account intelligent scaling (< $250 balance on Gold) vs standard proportional scaling (>= $250)
        is_micro_account = (not is_crypto) and (not is_forex) and balance < 250.0
        if is_micro_account:
            # Cap single-trade risk safely within tier % of balance AND <= 50% of anchored max_loss_usd
            tier_risk_cap_usd = balance * (micro_max_risk_pct / 100.0)
            if max_loss_cfg > 0.0:
                tier_risk_cap_usd = min(tier_risk_cap_usd, max_loss_cfg * 0.50)
            smart_budget_usd = max(risk_budget_usd, tier_risk_cap_usd)
            raw_lot = smart_budget_usd / loss_per_1lot
            sized_lot = floor_lot(raw_lot, lot_step=lot_step, max_lot=min(max_lot, micro_lot_cap, max_margin_lot))
            # Hard Risk Ceiling for Small Accounts: Never allow 1 loss to exceed $3.50 (or 10% balance)
            micro_risk_ceiling_usd = 3.50 if balance < 100.0 else max(balance * 0.105, 8.50)
            min_lot_risk = min_lot * loss_per_1lot
            if sized_lot < min_lot and min_lot <= max_margin_lot and min_lot_risk <= micro_risk_ceiling_usd:
                lot_size = min_lot
            else:
                lot_size = sized_lot
        else:
            # Standard accounts (>= $250): strict proportional risk budget with 4.5% hard single-trade cap
            hard_cap_usd = balance * 0.045
            if max_loss_cfg > 0.0 and max_loss_cfg >= (balance * 0.05):
                hard_cap_usd = min(hard_cap_usd, max_loss_cfg * 0.45)
            eff_budget = min(risk_budget_usd, hard_cap_usd)
            raw_lot = eff_budget / loss_per_1lot
            sized_lot = floor_lot(raw_lot, lot_step=lot_step, max_lot=min(max_lot, max_margin_lot))
            if sized_lot < min_lot and min_lot <= max_margin_lot and (min_lot * loss_per_1lot) <= max(eff_budget * 1.5, balance * 0.02):
                lot_size = min_lot
            else:
                lot_size = sized_lot

    margin_required_usd = round((lot_size * contract_size * entry_mt5) / leverage, 2)
    free_margin_usd = round(balance - margin_required_usd, 2)
    margin_level_pct = round((balance / margin_required_usd) * 100.0, 1) if margin_required_usd > 0 else 9999.0

    actual_risk_usd = round(lot_size * sl_distance_usd * contract_size, 2)
    potential_profit_usd = round(lot_size * tp_distance_usd * contract_size, 2)
    tp1_partial_profit_usd = round((lot_size * 0.5) * abs(tp1_mt5 - entry_mt5) * contract_size, 2)
    spread_cost_usd = round(lot_size * spread_usd * contract_size, 2)
    spread_to_sl_pct = round((spread_usd / sl_distance_usd) * 100.0, 1)

    lot_allocation = {
        "tier": lot_tier,
        "tier_label_th": lot_tier_th,
        "lot_size": lot_size,
        "confluence_score": confluence_score,
        "allocation_factor": round(eff_alloc, 2),
        "win_pct": round(win_pct, 1),
        "actual_risk_usd": actual_risk_usd,
        "actual_risk_pct": round((actual_risk_usd / max(1.0, balance)) * 100.0, 2),
        "adaptive_defensive": in_defensive_adapt,
        "reason_th": (
            f"⚖️ จัดสรร Lot อัจฉริยะ [{lot_tier_th}]: {lot_size:.2f} Lot "
            f"(Score {confluence_score}, Win {win_pct:.0f}%, เสี่ยง ${actual_risk_usd:.2f} = "
            f"{(actual_risk_usd / max(1.0, balance)) * 100.0:.1f}% ของพอร์ต)"
        ),
    }

    reject_reasons: List[str] = []
    caution_warnings: List[str] = []
    passed_checks: List[str] = []

    # -1. Strict Entry Quality Gates (MTF Wicks + S/R Walls + Pattern Veto + Candle Confirmation + Counter-Trend Veto + Anti-Chase + RR Floor)
    if trade_setup.get("entry_gate_blocked"):
        gate_rs = trade_setup.get("entry_gate_reasons") or ["ยังไม่ผ่านด่านคัดกรองจุดเข้าคุณภาพ (MTF Wick / Wall / Pattern / Candle / RR)"]
        for gr in gate_rs:
            reject_reasons.append(str(gr))
    pat_sig = trade_setup.get("pattern_signal") or {}
    pat_status = str(pat_sig.get("status") or "forming").lower()
    pat_score = int(pat_sig.get("score") or 0)
    should_veto_pat = pat_sig.get("opposing") and (
        pat_status in ("breakout", "confirmed") and pat_score >= 72
    )
    if should_veto_pat:
        pat_msg = f"⛔ บล็อกคำสั่ง (Pattern Veto): ขัดแย้งกับรูปแบบกราฟ {pat_sig.get('name_th') or 'Opposing Pattern'} (Score {pat_score})"
        if pat_msg not in reject_reasons:
            reject_reasons.append(pat_msg)
    elif pat_sig.get("opposing") and pat_score >= 75:
        caution_warnings.append(
            f"⚠️ รูปแบบกราฟตรงข้ามกำลังฟอร์มตัว ({pat_sig.get('name_th') or 'Opposing Pattern'}, Score {pat_score}) — โปรดระมัดระวัง"
        )

    # 0. Strict >50% TP Win Probability & Advance Entry check (when configured)
    win_prob_passed = True
    break_even_pct = float(probs.get("break_even_win_pct") or round(100.0 / (1.0 + rr), 1))
    target_win_prob = min_win_prob if is_scalp else max(break_even_pct, round(min_win_prob * (break_even_pct / 50.0), 1))

    # Hard Risk Ceiling for Small Accounts: Never allow 1 trade to risk > $3.50 (prevent disastrous drawdowns)
    min_possible_risk = round(min_lot * sl_distance_usd * contract_size, 2)
    if balance < 100.0 and not is_crypto and not is_forex and (actual_risk_usd > 3.50 or min_possible_risk > 3.50):
        win_prob_passed = False
        reject_reasons.append(
            f"🛑 เกินเพดานความเสี่ยงพอร์ตเล็ก (Hard Risk Ceiling): ระยะ SL ${sl_distance_usd:.2f} (ความเสี่ยง ${max(actual_risk_usd, min_possible_risk):.2f}) "
            f"เกินเพดานจำกัด $3.50 — รอย่อตัวเข้าใกล้ Order Block เพื่อลดระยะ SL ก่อนเข้า"
        )

    if min_win_prob > 0.0:
        if is_scalp:
            # For Rapid Fire with strong live Confluence + Candlestick confirmation, allow 44%+ unbiased reversal edge
            rapid_reversal_ok = bool(
                is_rapid
                and confluence_score >= 75
                and (candle_aligned or delta_aligned)
                and win_pct >= 44.0
            )
            if win_pct <= min_win_prob and not rapid_reversal_ok:
                win_prob_passed = False
                reject_reasons.append(
                    f"สถิติจริงจาก Monte Carlo พบโอกาสชนะ {win_pct:.1f}% (ยังไม่เกิน {min_win_prob:.0f}%) — ห้ามรีบเปิดออเดอร์ ให้รอดักโซนล่วงหน้า"
                )
            elif win_pct <= min_win_prob and rapid_reversal_ok:
                caution_warnings.append(
                    f"โอกาสชนะ Monte Carlo {win_pct:.1f}% (อนุญาตเข้าไม้ Rapid ด้วยสัญญาณแท่งเทียน/Confluence {confluence_score} คะแนน)"
                )
            else:
                passed_checks.append(
                    f"โอกาสชนะจากสถิติจริง {win_pct:.1f}% (ผ่านเกณฑ์ > {min_win_prob:.0f}%)"
                )
        else:
            if win_pct < target_win_prob or ev_r <= 0.0:
                win_prob_passed = False
                reject_reasons.append(
                    f"สถิติจริงพบโอกาสชนะ {win_pct:.1f}% (ต่ำกว่าเกณฑ์คุ้มทุน {target_win_prob:.1f}% สำหรับ R:R 1:{rr:.2f}) — ห้ามรีบเปิดออเดอร์ ให้รอดักโซนล่วงหน้า"
                )
            else:
                passed_checks.append(
                    f"โอกาสชนะ {win_pct:.1f}% เหนือกว่าเกณฑ์คุ้มทุน ({target_win_prob:.1f}%) สำหรับ R:R 1:{rr:.2f} (EV = {ev_r:+.2f}R)"
                )

    is_market_entry = (
        trade_setup.get("execution_type") == "MARKET"
        or "NOW" in str(trade_setup.get("order_type") or "")
    )
    if is_market_entry:
        passed_checks.append(
            f"สัญญาณเข้าทันทีที่ราคาปัจจุบัน ({side} NOW @ {entry_mt5:.2f}) ตามเงื่อนไขยืนยันในโซน"
        )
    elif trade_setup.get("is_advance_entry") is False:
        win_prob_passed = False
        reject_reasons.append(
            "ราคาวิ่งผ่านจุดเข้าไปแล้ว — ระบบจะแจ้งเฉพาะจุดดักเข้าล่วงหน้า (Pending Limit) เท่านั้น"
        )
    else:
        dist_entry = float(trade_setup.get("distance_to_entry_usd") or 0.0)
        passed_checks.append(
            f"จุดดักเข้าล่วงหน้า ({side} LIMIT @ {entry_mt5:.2f}) ห่างจากราคาปัจจุบัน ${dist_entry:.2f} (ยังไม่ผ่านจุดเข้า)"
        )

    # 1. R:R check
    if rr < min_rr:
        reject_reasons.append(
            f"R:R ต่ำกว่าเกณฑ์ขั้นต่ำ ({rr:.2f} < {min_rr:.2f})"
        )
    else:
        passed_checks.append(f"อัตราส่วนคุ้มค่า R:R = 1:{rr:.2f} (ผ่านเกณฑ์ >= {min_rr})")

    # 2. Expected Value check
    if ev_r <= 0.0:
        reject_reasons.append(
            f"ค่าคาดหวังทางสถิติติดลบหรือเท่ากับศูนย์ (EV = {ev_r:+.2f}R)"
        )
    else:
        passed_checks.append(f"ค่าคาดหวังเป็นบวก EV = {ev_r:+.2f}R (โอกาสชนะ {win_pct:.1f}%)")

    # 3. Lot size viability check
    if lot_size < min_lot:
        reject_reasons.append(
            f"งบความเสี่ยง ${risk_budget_usd:.2f} ไม่พอสำหรับระยะ SL ${sl_distance_usd:.2f} (ขั้นต่ำ 0.01 Lot ใช้ความเสี่ยง ${0.01 * loss_per_1lot:.2f})"
        )
    elif is_robot:
        passed_checks.append(
            f"ขนาดไม้คงที่ {lot_size:.2f} Lot ต่อออเดอร์ตามวินัยหุ่นยนต์ (เน้นการซอยไม้เพื่อกระจายความเสี่ยง)"
        )
    else:
        passed_checks.append(lot_allocation["reason_th"])

    # 4. News blackout & Pre-news shield check
    if not is_rapid and (news_status.get("in_news_blackout") or news_status.get("is_imminent_news")):
        events = news_status.get("blackout_events") or news_status.get("imminent_news_events") or []
        titles = ", ".join(e.get("title", "") for e in events) or "USD Red News"
        mins = news_status.get("blackout_minutes") or news_status.get("pre_news_minutes") or 15
        reject_reasons.append(
            f"ติดช่วงประกาศข่าวกล่องแดง USD ภายในระยะ {mins} นาที ({titles}) — หยุดการเปิดออเดอร์ใหม่เพื่อคุมความเสี่ยง"
        )
    elif is_rapid:
        passed_checks.append("🧪 โหมดทดสอบ Demo ข้ามตัวกรองข่าวเพื่อทดสอบยิงออเดอร์ต่อเนื่อง")
    else:
        passed_checks.append("ปลอดข่าวกล่องแดง USD ในระยะ ±30 นาที")

    # 5. SL vs ATR(14) check
    if sl_atr_ratio < min_sl_atr:
        asset_name = "Bitcoin" if is_crypto else ("Forex" if is_forex else "ทองคำ")
        caution_warnings.append(
            f"ระยะ SL แคบเกินไปสำหรับ{asset_name} ({sl_atr_ratio:.2f}x ATR < {min_sl_atr:.2f}x ATR) เสี่ยงโดนสะบัดหาง"
        )
    else:
        passed_checks.append(f"ระยะ SL กว้างเหมาะสม ({sl_atr_ratio:.2f}x ATR14)")

    # 6. Sweep Risk check
    if sweep_pct > max_sweep_pct:
        caution_warnings.append(
            f"โอกาสโดนกวาด SL แล้ววิ่งกลับ (Sweep Risk) สูงถึง {sweep_pct:.1f}% แนะนำพิจารณาขยับ SL หรือรอรับที่โซน {scenario_b_mt5:.2f}"
        )

    # 7. Spread vs SL check, Max Spread cap & Rollover danger
    max_spread_usd = float(config.get("max_spread_usd") or 0.0)
    if is_rapid:
        pass
    elif is_robot or is_micro:
        micro_spread_cap = 15.0 if is_crypto else 0.30
        if spread_usd > micro_spread_cap:
            reject_reasons.append(
                f"Spread สูงเกินเกณฑ์สำหรับการเทรดสั้นความถี่สูง (${spread_usd:.2f} > ${micro_spread_cap:.2f}) — ชะลอการเปิดออเดอร์เพื่อป้องกันต้นทุนแฝง"
            )
    elif max_spread_usd > 0.0 and spread_usd > max_spread_usd:
        reject_reasons.append(
            f"Spread สูงเกินเพดาน (${spread_usd:.2f} > ${max_spread_usd:.2f}) — งดเปิดออเดอร์เพื่อเลี่ยงต้นทุนแฝง"
        )
    elif spread_to_sl_pct > 25.0:
        caution_warnings.append(
            f"ค่า Spread (${spread_usd:.2f}) คิดเป็น {spread_to_sl_pct:.1f}% ของระยะ SL ซึ่งสูงเกินไป"
        )
    session_info = news_status.get("session", {})
    if session_info.get("is_rollover_danger"):
        caution_warnings.append(
            "อยู่ในช่วงตลาดเปลี่ยนวัน (Rollover Gap) โบรกเกอร์มักถ่าง Spread สูง ไม่ควรเข้าออเดอร์ใหม่"
        )

    # 8. Leverage & Margin check
    min_margin_needed = (min_lot * contract_size * entry_mt5) / max(1.0, leverage)
    if margin_required_usd > balance or (lot_size <= 0.0 and balance < min_margin_needed):
        reject_reasons.append(
            f"Margin ไม่พอเปิดออเดอร์ (ต้องการ ${max(margin_required_usd, min_margin_needed):.2f} แต่มีทุน ${balance:.2f} ที่ Leverage 1:{int(leverage)}) — แนะนำเพิ่มทุนหรือปรับ Leverage"
        )
    elif margin_required_usd > balance * 0.70:
        caution_warnings.append(
            f"Margin usage สูง ({margin_required_usd / balance * 100:.1f}% ของทุน) ที่ Leverage 1:{int(leverage)} ระวังโดน Margin Call หากเปิดออเดอร์เพิ่ม"
        )
    else:
        passed_checks.append(
            f"Margin ใช้ ${margin_required_usd:.2f} ({margin_required_usd / balance * 100:.1f}%) คงเหลือ Free Margin ${free_margin_usd:.2f} (Leverage 1:{int(leverage)})"
        )

    # 8.1 Daily Drawdown Gate (เพดานขาดทุนรายวัน)
    max_daily_loss_pct = float(config.get("max_daily_loss_pct") or 0.0)
    current_daily_loss_pct = float(config.get("current_daily_loss_pct") or 0.0)
    if max_daily_loss_pct > 0.0 and current_daily_loss_pct >= max_daily_loss_pct:
        reject_reasons.append(
            f"แตะเพดานขาดทุนรายวัน ({current_daily_loss_pct:.1f}% >= {max_daily_loss_pct:.1f}%) — หยุดเปิดออเดอร์ใหม่เพื่อรักษาวินัย"
        )

    # 9.0 Daily Profit Target Gate (เป้ากำไรรายวัน)
    daily_profit_target_usd = float(config.get("daily_profit_target_usd") or 0.0)
    daily_profit_target_enabled = bool(config.get("daily_profit_target_enabled", daily_profit_target_usd > 0))
    current_daily_profit_usd = float(config.get("current_daily_profit_usd") or 0.0)
    if daily_profit_target_enabled and daily_profit_target_usd > 0.0 and current_daily_profit_usd >= daily_profit_target_usd:
        reject_reasons.append(
            f"🏆 บรรลุเป้าหมายกำไรรายวันแล้ว (${current_daily_profit_usd:.2f} >= ${daily_profit_target_usd:.2f}) — หยุดเทรดพักพอร์ตเพื่อล็อกกำไรของวันนี้ตามวินัย (Daily Target Reached)"
        )
    elif daily_profit_target_enabled and daily_profit_target_usd > 0.0:
        passed_checks.append(
            f"🎯 เป้ากำไรรายวัน ${daily_profit_target_usd:.2f} (ปัจจุบันทำได้ ${current_daily_profit_usd:.2f})"
        )

    # 9.1 Anchored Portfolio Loss Limit (User-configured Stop Floor from Balance at Setup)
    # Note: DD Circuit Breaker lock on consecutive losses is replaced by Background Adaptive Auto-Tuning (>= 3 losses)
    anchor_loss_reached = bool(config.get("anchor_loss_limit_reached", False))
    if anchor_loss_reached:
        max_loss_usd = float(config.get("max_loss_usd") or 0.0)
        stop_floor = float(config.get("stop_floor_balance") or 0.0)
        reject_reasons.append(
            f"🛑 แตะลิมิตขาดทุนพอร์ตที่ตั้งไว้ (-${max_loss_usd:.2f} / Stop Floor ${stop_floor:.2f}) — หยุดเปิดไม้ใหม่เพื่อรักษาทุนตามแผน"
        )
    elif adapt_cfg.get("active"):
        caution_warnings.append(
            f"🧬 {adapt_cfg.get('label_th', 'โหมดวิเคราะห์ปรับปรุงอัตโนมัติทำงานอยู่')}"
        )

    # 9.2 Loss Pattern Memory Filter (จดจำและหลีกเลี่ยงรูปแบบที่เคยขาดทุน)
    loss_pattern_eval = config.get("loss_pattern_eval") or {}
    if loss_pattern_eval.get("is_high_risk"):
        reject_reasons.append(
            loss_pattern_eval.get("warning_message")
            or f"🧠 AI สกัดกั้นตามฐานความจำการขาดทุน: รูปแบบนี้เคยแพ้ซ้ำ {loss_pattern_eval.get('loss_count')} ครั้ง — งดเข้าไม้เพื่อเลี่ยงการแพ้ซ้ำ"
        )
    elif loss_pattern_eval.get("match_found"):
        caution_warnings.append(
            f"🧠 AI แจ้งเตือน: รูปแบบนี้เคยบันทึกประวัติแพ้ {loss_pattern_eval.get('loss_count')} ครั้ง (โปรดใช้ความระมัดระวัง)"
        )

    # 9.3 Duplicate EA Kill Switch disabled — Section 9.1 (Dashboard Anchored Portfolio Loss Limit) is the sole authority.

    # 10. Max Trades Per Day check
    max_trades_per_day = int(config.get("max_trades_per_day") or 0)
    trades_today_count = int(config.get("trades_today_count") or 0)
    if max_trades_per_day > 0 and trades_today_count >= max_trades_per_day:
        reject_reasons.append(
            f"ครบโควต้าจำนวนเทรดสูงสุดต่อวันแล้ว ({trades_today_count}/{max_trades_per_day} ออเดอร์) — พักการเข้าเทรดเพื่อคุมวินัย"
        )

    # 11. Open Portfolio Risk Budget check
    max_portfolio_risk_pct = float(config.get("max_portfolio_risk_pct") or 0.0)
    open_portfolio_risk_usd = float(config.get("open_portfolio_risk_usd") or 0.0)
    if max_portfolio_risk_pct > 0.0 and balance > 0.0:
        total_port_risk_pct = ((open_portfolio_risk_usd + actual_risk_usd) / balance) * 100.0
        if total_port_risk_pct > max_portfolio_risk_pct:
            reject_reasons.append(
                f"ความเสี่ยงรวมทั้งพอร์ตเกินเพดาน ({total_port_risk_pct:.2f}% > {max_portfolio_risk_pct:.2f}%) — มีออเดอร์เปิดค้างอยู่แล้ว"
            )
        elif open_portfolio_risk_usd > 0.0:
            passed_checks.append(
                f"ความเสี่ยงรวมทั้งพอร์ต {total_port_risk_pct:.2f}% (อยู่ในเพดาน <= {max_portfolio_risk_pct:.2f}%)"
            )

    # 12. Cross-Asset Capacity & USD Correlation Alignment Guard
    cross_asset_cfg = config.get("cross_asset") or {}
    if cross_asset_cfg.get("enabled", False):
        max_open_symbols = int(cross_asset_cfg.get("max_open_symbols", 2))
        active_open_symbols = list(config.get("active_open_symbols") or [])
        if symbol not in active_open_symbols and len(active_open_symbols) >= max_open_symbols:
            reject_reasons.append(
                f"เกินโควต้าจำนวนคู่เงินที่เปิดพร้อมกัน ({len(active_open_symbols)}/{max_open_symbols} คู่: {', '.join(active_open_symbols)})"
            )
        else:
            passed_checks.append(f"โควต้าคู่เงินพร้อมเทรด ({len(active_open_symbols)}/{max_open_symbols} คู่)")

        if cross_asset_cfg.get("usd_correlation_guard", True):
            usd_pairs = {"XAUUSD", "EURUSD", "GBPUSD", "AUDUSD", "NZDUSD"}
            if symbol in usd_pairs:
                active_symbol_directions = dict(config.get("active_symbol_directions") or {})
                for existing_sym, existing_side in active_symbol_directions.items():
                    if existing_sym != symbol and existing_sym in usd_pairs:
                        if str(existing_side).upper() != side:
                            reject_reasons.append(
                                f"ขัดแย้งกับทิศทาง USD Portfolio ({existing_sym} {existing_side} vs {symbol} {side}) — USD Correlation Guard ปฏิเสธเพื่อป้องกันความเสี่ยงขัดแย้ง"
                            )
                            break

    if config.get("sideway_paused"):
        caution_warnings.append(
            "⏸️ หยุดการออกไม้ใหม่ชั่วคราว: กราฟกำลังเข้าสู่ภาวะ Sideway — เฝ้ารอจังหวะหลุดกรอบเข้าสู่เทรนด์"
        )

    ai_mem_eval = trade_setup.get("ai_memory_eval") or config.get("ai_memory_eval") or {}
    if ai_mem_eval.get("smart_veto"):
        v_msg = str(ai_mem_eval.get("veto_reason_th") or ai_mem_eval.get("insight_th") or "🛑 AI Memory Smart Veto บล็อกรูปแบบที่แพ้ซ้ำซาก")
        if v_msg not in reject_reasons:
            reject_reasons.append(v_msg)
    elif ai_mem_eval.get("insight_th"):
        if ai_mem_eval.get("risk_level") == "HIGH_CAUTION":
            caution_warnings.append(ai_mem_eval["insight_th"])
        else:
            passed_checks.append(ai_mem_eval["insight_th"])

    if ai_mem_eval.get("smart_veto"):
        verdict = "REJECT"
        badge_th = "🛑 AI Memory Smart Veto (บล็อกรูปแบบที่สถิติแพ้ซ้ำซาก)"
    elif is_rapid and (trade_setup.get("entry_gate_blocked") or rr < min_rr or reject_reasons or not win_prob_passed):
        verdict = "REJECT"
        badge_th = "⏳ รอจังหวะสไนเปอร์ (ยังไม่ผ่านด่าน MTF แท่งเทียน / แนวรับ-ต้าน / แพทเทิร์น / ความเสี่ยง)"
    elif is_rapid:
        verdict = "PASS"
        badge_th = "⚡ โหมด Rapid Scalp สไนเปอร์ความถี่สูง (RAPID SCALP PASS)"
    elif reject_reasons:
        verdict = "REJECT"
        if not win_prob_passed:
            badge_th = "⏳ รอจังหวะ (โอกาสถึง TP ยังไม่เกิน 50% — ระบบกำลังเฝ้าหาจุดเข้าต่อ)"
        else:
            badge_th = "ห้ามเข้าเทรด (REJECT)"
    elif caution_warnings:
        verdict = "CAUTION"
        badge_th = "เข้าได้แต่ต้องระวัง (CAUTION)"
    else:
        verdict = "PASS"
        badge_th = "ผ่านเกณฑ์ความเสี่ยงครบทุกข้อ (PASS)"

    recommended_action = side if (win_prob_passed and not reject_reasons) else "WAIT"

    ticket = {
        "symbol": symbol,
        "pip_digits": pip_digits,
        "contract_size": contract_size,
        "point_size": point_size,
        "trading_style": trading_style,
        "is_robot_scalper": is_robot,
        "is_rapid_fire": is_rapid,
        "side": side,
        "execution_type": "MARKET" if is_market_entry else "LIMIT",
        "order_type": trade_setup.get("order_type", f"{side} NOW (Market)" if is_market_entry else f"{side} LIMIT"),
        "is_advance_entry": bool(trade_setup.get("is_advance_entry", True)),
        "distance_to_entry_usd": r_sym(float(trade_setup.get("distance_to_entry_usd") or 0.0)),
        "recommended_action": recommended_action,
        "win_prob_passed": win_prob_passed,
        "min_win_prob_pct": r2(min_win_prob),
        "next_watch_zone": simulation.get("next_watch_zone"),
        "status": "WATCHING_FOR_50PCT_EDGE" if not win_prob_passed else trade_setup.get("status", "ACTIVE_IN_ZONE"),
        "verdict": verdict,
        "badge_th": badge_th,
        "lot_size": lot_size,
        "lot_allocation": lot_allocation,
        "entry_mt5": entry_mt5,
        "stop_mt5": stop_mt5,
        "tp1_mt5": tp1_mt5,
        "breakeven_sl_mt5": breakeven_sl_mt5,
        "tp1_partial_profit_usd": tp1_partial_profit_usd,
        "target_mt5": target_mt5,
        "scenario_b_reentry_mt5": scenario_b_mt5,
        "scenario_c_invalidation_mt5": scenario_c_mt5,
        "sl_distance_usd": r_sym(sl_distance_usd),
        "tp_distance_usd": r_sym(tp_distance_usd),
        "sl_points": int(round(sl_distance_usd / point_size)),
        "tp_points": int(round(tp_distance_usd / point_size)),
        "reward_risk": rr,
        "sl_atr_ratio": sl_atr_ratio,
        "account_balance": r2(balance),
        "leverage": leverage,
        "margin_required_usd": margin_required_usd,
        "free_margin_usd": free_margin_usd,
        "margin_level_pct": margin_level_pct,
        "max_allowed_lot": max_allowed_lot,
        "risk_pct_configured": risk_pct,
        "risk_budget_usd": risk_budget_usd,
        "actual_risk_usd": actual_risk_usd,
        "potential_profit_usd": potential_profit_usd,
        "broker_offset_usd": r_sym(broker_offset),
        "broker_spread_points": int(spread_points),
        "broker_spread_usd": spread_usd,
        "spread_cost_usd": spread_cost_usd,
        "spread_to_sl_pct": spread_to_sl_pct,
        "reject_reasons": reject_reasons,
        "reason": reject_reasons[0] if reject_reasons else "",
        "caution_warnings": caution_warnings,
        "passed_checks": passed_checks,
    }
    ticket["fingerprint"] = order_fingerprint(ticket)
    return ticket
