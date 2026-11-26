import time, tempfile, os
from engine.order_lifecycle import OrderLifecycleManager
from engine.risk_gate import evaluate_risk_and_size

now = int(time.time())
mgr = OrderLifecycleManager(persistence_path=os.path.join(tempfile.gettempdir(), 'test_rf_sl.json'))

# --- TEST 1: Rapid Fire Instant BE+ at +$0.55 ---
rf_order = {
    'order_id': 'TEST-RF-01',
    'symbol': 'XAUUSD',
    'side': 'BUY',
    'strategy_mode': 'RAPID_FIRE',
    'is_rapid_fire': True,
    'status': 'FILLED',
    'entry_mt5': 3725.0,
    'filled_price': 3725.0,
    'filled_ts': now - 20,
    'stop_mt5': 3722.80,
    'desired_stop_mt5': 3722.80,
    'target_mt5': 3727.50,
    'tp1_mt5': 3726.25,
    'initial_target_mt5': 3727.50,
    'initial_tp_dist': 2.50,
    'initial_stop_mt5': 3722.80,
    'initial_sl_dist': 2.20,
    'breakeven_sl_mt5': 3725.35,
    'lot_size': 0.01,
    'contract_size': 100.0,
    'point_size': 0.01,
    'pip_digits': 2,
    'ratchet_stage': 0,
    'be_lock_usd_dist': 0.35
}
mgr.active_orders = [rf_order]

# Tick at +$0.55 profit
mgr.update_price_tick(current_price=3725.55, ts=now, config={'account_balance': 36.0, 'broker_spread_points': 50.0})
print('Test 1 - Rapid Fire Instant BE+:')
print('  Ratchet stage:', rf_order.get('ratchet_stage'))
print('  Desired stop:', rf_order.get('desired_stop_mt5'))
print('  Note:', rf_order.get('management_note_th'))
assert rf_order.get('desired_stop_mt5') == 3725.35, f'Expected 3725.35, got {rf_order.get("desired_stop_mt5")}'
print('  -> TEST 1 PASSED!')

# --- TEST 2: Rapid Fire Dynamic Peak Trailing at +$1.50 and +$2.20 ---
mgr.update_price_tick(current_price=3726.50, ts=now+1, config={'account_balance': 36.0, 'broker_spread_points': 50.0})
sl_at_150 = rf_order.get('desired_stop_mt5')
print('Test 2 - Rapid Fire Trailing at +$1.50:')
print('  SL at +$1.50:', sl_at_150)
print('  Note:', rf_order.get('management_note_th'))
assert sl_at_150 >= 3725.60, f'SL should trail above BE+: {sl_at_150}'

mgr.update_price_tick(current_price=3727.20, ts=now+2, config={'account_balance': 36.0, 'broker_spread_points': 50.0})
sl_at_220 = rf_order.get('desired_stop_mt5')
print('Test 2 - Rapid Fire Trailing at +$2.20:')
print('  SL at +$2.20:', sl_at_220)
print('  Note:', rf_order.get('management_note_th'))
assert sl_at_220 > sl_at_150, f'SL should ratchet up with price! {sl_at_220} <= {sl_at_150}'
print('  -> TEST 2 PASSED!')

# --- TEST 3: SMC Swing Wide-Chamber Trailing ($6 -> lock $3, $10 -> lock $5.50) ---
smc_order = {
    'order_id': 'TEST-SMC-01',
    'symbol': 'XAUUSD',
    'side': 'BUY',
    'strategy_mode': 'SMC_SWING',
    'is_rapid_fire': False,
    'status': 'FILLED',
    'entry_mt5': 3725.0,
    'filled_price': 3725.0,
    'filled_ts': now - 20,
    'stop_mt5': 3721.50,
    'desired_stop_mt5': 3721.50,
    'target_mt5': 3755.00,
    'tp1_mt5': 3740.00,
    'initial_target_mt5': 3755.00,
    'initial_tp_dist': 30.0,
    'initial_stop_mt5': 3721.50,
    'initial_sl_dist': 3.50,
    'breakeven_sl_mt5': 3725.50,
    'lot_size': 0.01,
    'contract_size': 100.0,
    'point_size': 0.01,
    'pip_digits': 2,
    'ratchet_stage': 0,
    'be_lock_usd_dist': 0.50
}
mgr.active_orders = [smc_order]

# At +$1.85 profit -> Spread-Safe BE+
mgr.update_price_tick(current_price=3726.85, ts=now, config={'account_balance': 36.0, 'broker_spread_points': 50.0})
print('Test 3A - SMC BE+ at +$1.85:')
print('  Desired stop:', smc_order.get('desired_stop_mt5'))
print('  Note:', smc_order.get('management_note_th'))
assert smc_order.get('desired_stop_mt5') == 3725.50, 'Should lock BE+ at 3725.50'

# At +$6.00 profit -> Lock +$3.00 (User exact example!)
mgr.update_price_tick(current_price=3731.00, ts=now+1, config={'account_balance': 36.0, 'broker_spread_points': 50.0})
print('Test 3B - SMC Wide Trailing at +$6.00:')
print('  Desired stop:', smc_order.get('desired_stop_mt5'))
print('  Note:', smc_order.get('management_note_th'))
assert smc_order.get('desired_stop_mt5') == 3728.00, f'Should lock +$3.00 (3728.00), got {smc_order.get("desired_stop_mt5")}'

# At +$10.00 profit -> Lock +$5.50
mgr.update_price_tick(current_price=3735.00, ts=now+2, config={'account_balance': 36.0, 'broker_spread_points': 50.0})
print('Test 3C - SMC Wide Trailing at +$10.00:')
print('  Desired stop:', smc_order.get('desired_stop_mt5'))
print('  Note:', smc_order.get('management_note_th'))
assert smc_order.get('desired_stop_mt5') == 3730.50, f'Should lock +$5.50 (3730.50), got {smc_order.get("desired_stop_mt5")}'
print('  -> TEST 3 PASSED!')

# --- TEST 4: Hard Risk Ceiling on Small Account ---
setup_wide = {
    'side': 'BUY',
    'entry': 3725.0,
    'stop': 3719.0, # $6.00 SL distance
    'tp1': 3730.0,
    'target': 3740.0,
    'confluence_score': 85,
    'candle_signal': {'strength': 80, 'aligned': True},
    'volume_tpsl_scaling': {'sl_mult': 1.0, 'tp_mult': 1.0, 'delta_aligned': True}
}
sim_mock = {'probabilities': {'win_pct': 60.0}, 'expected_value_r': 0.8}
news_mock = {'in_news_blackout': False, 'is_imminent_news': False}
cfg_mock = {'account_balance': 36.0, 'contract_size': 100.0, 'trading_style': 'intraday', 'min_win_prob_pct': 50.0}

ticket_wide = evaluate_risk_and_size(trade_setup=setup_wide, simulation=sim_mock, news_status=news_mock, config=cfg_mock)
print('Test 4 - Hard Risk Ceiling on $6.00 SL:')
print('  Win prob passed:', ticket_wide.get('win_prob_passed'))
print('  Reject reasons:', ticket_wide.get('reject_reasons'))
assert not ticket_wide.get('win_prob_passed'), 'Should be rejected for exceeding $3.50 risk ceiling!'
assert any('Hard Risk Ceiling' in r for r in ticket_wide.get('reject_reasons', [])), 'Should cite Hard Risk Ceiling'
print('  -> TEST 4 PASSED!')

print('\n*** ALL TESTS PASSED SUCCESSFULLY! ***')
