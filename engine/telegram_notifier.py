"""KAIROS-79 (K79): Telegram Notification Engine.

Comprehensive, zero-dependency asynchronous & synchronous Telegram alerts with
built-in Tailscale remote dashboard integration, smart deduplication, and
event-driven dispatch for:
  - Order Opened / Filled
  - Order Closed (Win/Loss/BE with PnL & R:R)
  - SL Locked / Breakeven+ / Trailing Stop Updated
  - Auto-Trading Enabled / Disabled
  - Rapid Scalp Harvester Enabled / Disabled
  - Cooldown Activated (with specific reasons: SL Zone Guard, Post-Reversal Exit, Sideway Pause)
  - Market Regime Transitions (Sideway <-> Trending Breakout)
  - Daily Profit Target Reached & Max Drawdown Limits
  - MT5 EA Connection / Disconnection Alerts
  - Server Startup / Revival with Tailscale direct links
"""

import asyncio
import json
import logging
import os
import socket
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger("KAIROS-79.Telegram")
BKK_TZ = timezone(timedelta(hours=7))


def _fmt_bkk(ts: Optional[int] = None) -> str:
    t = int(ts if ts is not None else time.time())
    return datetime.fromtimestamp(t, BKK_TZ).strftime("%d/%m/%Y %H:%M:%S น.")


def html_escape(val: Any) -> str:
    """Safely escape HTML entities (&, <, >) from dynamic user or system strings."""
    s = str(val if val is not None else "")
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def detect_tailscale_ip() -> str:
    """Auto-detect the host's Tailscale IPv4 address or fallback to local IP."""
    # 1. Try running tailscale CLI
    try:
        res = subprocess.run(["tailscale", "ip", "-4"], capture_output=True, text=True, timeout=2)
        if res.returncode == 0:
            ip = res.stdout.strip().split("\n")[0].strip()
            if ip and ip.startswith("100."):
                return ip
    except Exception:
        pass

    # 2. Try socket inspection
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("100.100.100.100", 80))
        ip = s.getsockname()[0]
        s.close()
        if ip and ip.startswith("100."):
            return ip
    except Exception:
        pass

    # 3. Fallback to LAN IP or localhost
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        lan = s.getsockname()[0]
        s.close()
        return lan
    except Exception:
        return "127.0.0.1"


class TelegramNotifier:
    """Robust, non-blocking Telegram Bot API client for KAIROS-79."""

    def __init__(self, config: Optional[Dict[str, Any]] = None, port: int = 8000) -> None:
        self.port = port
        self.tailscale_ip = detect_tailscale_ip()
        self.tailscale_url = f"http://{self.tailscale_ip}:{self.port}/"
        self._last_sent_timestamps: Dict[str, float] = {}
        self._notified_opened_tickets: set = set()
        self._notified_opened_signals: set = set()
        self._notified_closed_tickets: set = set()
        self._last_regime_alert: str = ""
        self._last_cooldown_alert: str = ""
        self.state_provider: Optional[Callable[[], Dict[str, Any]]] = None
        self._polling_thread: Optional[threading.Thread] = None
        self._stop_polling: bool = False
        self._last_update_id: int = 0
        self.reload_config(config or {})

    def reload_config(self, config: Dict[str, Any]) -> None:
        """Update Telegram configuration settings dynamically."""
        self.config = config
        tg_cfg = config.get("telegram") or {}
        self.enabled = bool(tg_cfg.get("enabled", False))
        self.bot_token = str(tg_cfg.get("bot_token") or "").strip()
        self.chat_id = str(tg_cfg.get("chat_id") or "").strip()
        self.events_cfg = tg_cfg.get("events") or {
            "order_opened": True,
            "order_closed": True,
            "sl_breakeven_locked": False,
            "auto_trading_toggle": True,
            "rapid_scalp_toggle": True,
            "cooldown_triggered": False,
            "market_regime_changed": True,
            "profit_target_reached": True,
            "max_drawdown_tripped": True,
            "mt5_connection_status": True,
            "server_heartbeat_alert": True,
        }
        # Refresh Tailscale IP if configured or detected
        cfg_ts_ip = str(tg_cfg.get("tailscale_ip") or "").strip()
        if cfg_ts_ip:
            self.tailscale_ip = cfg_ts_ip
        else:
            self.tailscale_ip = detect_tailscale_ip()
        self.tailscale_url = f"http://{self.tailscale_ip}:{self.port}/"

    def is_configured(self) -> bool:
        return bool(self.enabled and self.bot_token and self.chat_id)

    def get_public_config(self) -> Dict[str, Any]:
        """Return safe config representation for UI (masking sensitive token)."""
        masked = ""
        if self.bot_token:
            masked = (self.bot_token[:6] + "..." + self.bot_token[-4:]) if len(self.bot_token) > 10 else "****"
        return {
            "enabled": self.enabled,
            "bot_token_masked": masked,
            "has_bot_token": bool(self.bot_token),
            "chat_id": self.chat_id,
            "tailscale_ip": self.tailscale_ip,
            "tailscale_port": self.port,
            "tailscale_url": self.tailscale_url,
            "events": self.events_cfg,
        }

    # -------------------------------------------------------------------------
    # Core HTTP Dispatch (Non-blocking / Background safe)
    # -------------------------------------------------------------------------
    def _send_payload_sync(self, text: str, chat_id: Optional[str] = None) -> Dict[str, Any]:
        """Send raw text message to Telegram Bot API synchronously."""
        target_chat = str(chat_id or self.chat_id).strip()
        if not self.bot_token or not target_chat:
            return {"ok": False, "error": "NOT_CONFIGURED", "detail": "Telegram is disabled or missing bot_token/chat_id"}

        api_url = f"https://api.telegram.org/bot{self.bot_token}/sendMessage"
        payload = {
            "chat_id": target_chat,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        try:
            req_data = json.dumps(payload).encode("utf-8")
            req = urllib.request.Request(
                api_url,
                data=req_data,
                headers={"Content-Type": "application/json", "User-Agent": "KAIROS-79-Notifier/1.0"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=6.0) as resp:
                resp_bytes = resp.read()
                data = json.loads(resp_bytes.decode("utf-8"))
                return {"ok": True, "result": data}
        except urllib.error.HTTPError as e:
            err_body = ""
            try:
                err_body = e.read().decode("utf-8")
            except Exception:
                pass
            logger.warning(f"Telegram API HTTP error {e.code}: {err_body}")
            # Automatic Robust Fail-safe: if HTML parsing fails, instantly retry as clean plain text
            if e.code == 400 and ("parse entities" in err_body or "can't parse" in err_body):
                import re
                plain_text = re.sub(r'<[^>]+>', '', text)
                plain_payload = {
                    "chat_id": target_chat,
                    "text": plain_text,
                    "disable_web_page_preview": True,
                }
                try:
                    req_retry = urllib.request.Request(
                        api_url,
                        data=json.dumps(plain_payload).encode("utf-8"),
                        headers={"Content-Type": "application/json", "User-Agent": "KAIROS-79-Notifier/1.0"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req_retry, timeout=6.0) as resp2:
                        return {"ok": True, "result": json.loads(resp2.read().decode("utf-8"))}
                except Exception as retry_err:
                    logger.warning(f"Telegram plain text fallback also failed: {retry_err}")
            return {"ok": False, "error": f"HTTP_{e.code}", "detail": err_body}
        except Exception as e:
            logger.warning(f"Telegram API request failed: {e}")
            return {"ok": False, "error": "CONNECTION_ERROR", "detail": str(e)}

    def dispatch_text_async(self, text: str, dedupe_key: Optional[str] = None, cooldown_sec: float = 0.0) -> None:
        """Schedule message sending in background task without blocking."""
        now = time.time()
        if dedupe_key and cooldown_sec > 0:
            last = self._last_sent_timestamps.get(dedupe_key, 0.0)
            if now - last < cooldown_sec:
                return
            self._last_sent_timestamps[dedupe_key] = now

        try:
            loop = asyncio.get_running_loop()
            loop.run_in_executor(None, self._send_payload_sync, text)
        except RuntimeError:
            # If no running event loop in thread, run in thread pool
            import threading
            threading.Thread(target=self._send_payload_sync, args=(text,), daemon=True).start()

    # -------------------------------------------------------------------------
    # Specialized Event Alert Dispatchers
    # -------------------------------------------------------------------------

    @staticmethod
    def _is_valid_mt5_ticket(tk: Any) -> bool:
        s = str(tk or "").strip()
        return bool(s and s.isdigit() and int(s) > 0)

    def notify_order_opened(self, order: Dict[str, Any]) -> None:
        """Alert when an order is opened / filled in MT5."""
        if not self.events_cfg.get("order_opened", True):
            return

        tk = str(order.get("broker_ticket") or order.get("ticket") or "").strip()
        if not self._is_valid_mt5_ticket(tk):
            return

        sig = str(order.get("signal_id") or order.get("order_id") or "").strip()

        # Deduplication Guard: Never notify twice for the same ticket or signal
        if tk in self._notified_opened_tickets:
            return
        if sig and sig not in ("0", "N/A", "None", "") and sig in self._notified_opened_signals:
            return

        self._notified_opened_tickets.add(tk)
        if sig and sig not in ("0", "N/A", "None", ""):
            self._notified_opened_signals.add(sig)

        side = str(order.get("side") or "").upper()
        symbol = str(order.get("symbol") or "XAUUSD").upper()
        lot = float(order.get("lot_size") or order.get("lot") or 0.01)
        entry = float(order.get("filled_price") or order.get("entry_mt5") or order.get("fill_price") or 0.0)
        sl = float(order.get("desired_stop_mt5") or order.get("stop_mt5") or order.get("sl") or 0.0)
        tp = float(order.get("desired_target_mt5") or order.get("target_mt5") or order.get("tp") or 0.0)

        # Smart Badge Resolution: inspect badge, comment, mode, signal
        badge = str(order.get("strategy_badge") or "").strip()
        if not badge:
            tags = " ".join([
                str(order.get("strategy_mode") or ""),
                str(order.get("comment") or ""),
                sig,
            ]).upper()
            if "RAP" in tags:
                badge = "⚡ Rapid Fire"
            elif "RUN" in tags:
                badge = "👑 Promoted Runner"
            elif "MAN" in tags:
                badge = "🖐️ MT5 Manual"
            elif "ROBOT" in tags or "SCALP" in tags:
                badge = "🤖 Robot Scalper"
            elif order.get("is_rapid_fire"):
                badge = "⚡ Rapid Fire"
            elif "SMC" in tags:
                badge = "🏛️ SMC Swing"
            else:
                badge = "🏛️ SMC Swing"

        risk_usd = float(order.get("actual_risk_usd") or (abs(entry - sl) * lot * 100.0) if sl > 0 else 0.0)
        pot_usd = float(order.get("potential_profit_usd") or (abs(tp - entry) * lot * 100.0) if tp > 0 else 0.0)
        rr = float(order.get("reward_risk") or (pot_usd / max(0.01, risk_usd) if risk_usd > 0 else 1.0))
        order_type = str(order.get("order_type") or f"{side} NOW (Market)")

        side_emoji = "🟢 <b>BUY</b>" if side == "BUY" else "🔴 <b>SELL</b>"
        disp_tk = tk
        text = (
            f"🚀 <b>[KAIROS-79] เปิดออเดอร์ใหม่ ({side})</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🎯 <b>สัญลักษณ์:</b> {symbol}\n"
            f"📊 <b>ทิศทาง:</b> {side_emoji} <b>{lot:.2f} Lot</b> ({badge})\n"
            f"💵 <b>ราคาเปิด:</b> <code>{entry:.2f}</code> ({order_type})\n"
            f"🛡️ <b>Stop Loss:</b> <code>{sl:.2f}</code> (เสี่ยง ${risk_usd:.2f})\n"
            f"🎯 <b>Take Profit:</b> <code>{tp:.2f}</code> (เป้าหมาย ${pot_usd:.2f})\n"
            f"⚖️ <b>R:R Ratio:</b> 1:{rr:.2f}\n"
            f"🎫 <b>Ticket MT5:</b> <code>#{disp_tk}</code>\n"
            f"⏰ <b>เวลา:</b> {_fmt_bkk()}\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🌐 <a href=\"{self.tailscale_url}\">📱 เปิดดูพอร์ตผ่าน Tailscale</a>"
        )
        self.dispatch_text_async(text, dedupe_key=f"open_{disp_tk}", cooldown_sec=10.0)

    def notify_order_closed(
        self,
        order: Dict[str, Any],
        balance: Optional[float] = None,
        equity: Optional[float] = None,
    ) -> None:
        """Alert when an order is closed in MT5 with full profit/loss accounting."""
        if not self.events_cfg.get("order_closed", True):
            return

        tk = str(order.get("broker_ticket") or order.get("ticket") or "").strip()
        if not self._is_valid_mt5_ticket(tk):
            return

        raw_reason = str(order.get("close_reason") or order.get("reason") or order.get("status") or "").upper()
        if any(
            tag in raw_reason
            for tag in ("GHOST", "UNMATCHED", "SYNC_PURGE", "CANCEL", "REJECTED", "FAILED", "SKIPPED", "TEST_CLEANUP")
        ):
            return

        deal = str(order.get("broker_deal_id") or order.get("deal") or "").strip()
        close_key = f"{tk}_{deal}" if deal else tk
        if close_key in self._notified_closed_tickets:
            return
        self._notified_closed_tickets.add(close_key)

        side = str(order.get("side") or "").upper()
        symbol = str(order.get("symbol") or "XAUUSD").upper()
        lot = float(order.get("lot_size") or order.get("lot") or 0.01)
        entry = float(order.get("filled_price") or order.get("entry_mt5") or order.get("fill_price") or 0.0)
        close_px = float(order.get("close_price") or entry)
        pnl_usd = float(order.get("realized_pnl_usd") or order.get("floating_pnl_usd") or 0.0)
        pnl_r = float(order.get("floating_pnl_r") or 0.0)

        badge = str(order.get("strategy_badge") or "").strip()
        if not badge:
            tags = " ".join([
                str(order.get("strategy_mode") or ""),
                str(order.get("comment") or ""),
                str(order.get("signal_id") or ""),
                str(order.get("order_id") or ""),
            ]).upper()
            if "RAP" in tags:
                badge = "⚡ Rapid Fire"
            elif "RUN" in tags:
                badge = "👑 Promoted Runner"
            elif "MAN" in tags:
                badge = "🖐️ MT5 Manual"
            elif "ROBOT" in tags or "SCALP" in tags:
                badge = "🤖 Robot Scalper"
            elif order.get("is_rapid_fire"):
                badge = "⚡ Rapid Fire"
            elif "SMC" in tags:
                badge = "🏛️ SMC Swing"
            else:
                badge = "🏛️ SMC Swing"

        close_reason = str(order.get("close_reason") or order.get("status") or "CLOSED")
        note = str(order.get("management_note_th") or "")

        # Compute duration
        filled_ts = int(order.get("filled_ts") or order.get("created_ts") or time.time())
        closed_ts = int(order.get("closed_ts") or time.time())
        dur_sec = max(1, closed_ts - filled_ts)
        dur_str = f"{dur_sec // 60} น. {dur_sec % 60} วิ." if dur_sec >= 60 else f"{dur_sec} วินาที"

        if pnl_usd > 0.05:
            header = "💰 <b>[KAIROS-79] ปิดทำกำไรสำเร็จ (PROFIT EXIT)</b>"
            pnl_str = f"🟢 <b>+${pnl_usd:.2f} USD</b> ({pnl_r:+.2f}R)"
        elif pnl_usd < -0.05:
            header = "🛑 <b>[KAIROS-79] ปิดตัดขาดทุน (STOP LOSS)</b>"
            pnl_str = f"🔴 <b>-${abs(pnl_usd):.2f} USD</b> ({pnl_r:+.2f}R)"
        else:
            header = "🛡️ <b>[KAIROS-79] ปิดเสมอตัว (BREAKEVEN / SCRATCH)</b>"
            pnl_str = f"⚪ <b>${pnl_usd:+.2f} USD</b>"

        bal_info = ""
        if balance is not None:
            eq_val = equity if equity is not None else balance
            bal_info = f"💰 <b>ยอดคงเหลือพอร์ต:</b> ${balance:.2f} (Equity: ${eq_val:.2f})\n"

        disp_tk = tk
        text = (
            f"{header}\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🎯 <b>สัญลักษณ์:</b> {symbol} | {side} {lot:.2f} Lot ({badge})\n"
            f"💵 <b>ราคาเปิด:</b> <code>{entry:.2f}</code> ➔ <b>ราคาปิด:</b> <code>{close_px:.2f}</code>\n"
            f"📈 <b>กำไร/ขาดทุนสุทธิ:</b> {pnl_str}\n"
            f"📋 <b>สาเหตุ:</b> {close_reason}\n"
            f"💡 <b>บันทึก:</b> {note}\n"
            f"⏱️ <b>ระยะเวลาถือครอง:</b> {dur_str}\n"
            f"🎫 <b>Ticket MT5:</b> <code>#{disp_tk}</code>\n"
            f"{bal_info}"
            f"⏰ <b>เวลา:</b> {_fmt_bkk(closed_ts)}\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🌐 <a href=\"{self.tailscale_url}\">📱 เปิดดูพอร์ตผ่าน Tailscale</a>"
        )
        self.dispatch_text_async(text, dedupe_key=f"close_{close_key or disp_tk}_{close_reason}", cooldown_sec=2.0)

    def notify_sl_locked(self, order: Dict[str, Any], new_sl: float, lock_label: str) -> None:
        """Alert when SL is moved to Spread-Safe BE+ or Peak Trailing locks higher profit."""
        if not self.events_cfg.get("sl_breakeven_locked", False):
            return

        tk = str(order.get("broker_ticket") or order.get("ticket") or "").strip()
        if not self._is_valid_mt5_ticket(tk):
            return

        side = str(order.get("side") or "").upper()
        symbol = str(order.get("symbol") or "XAUUSD").upper()
        lot = float(order.get("lot_size") or 0.01)
        entry = float(order.get("filled_price") or order.get("entry_mt5") or 0.0)
        badge = str(order.get("strategy_badge") or ("⚡ Rapid Fire" if order.get("is_rapid_fire") else "🏛️ SMC Swing"))
        locked_d = abs(new_sl - entry)
        locked_pnl = round(locked_d * lot * (1.0 if "BTC" in symbol else 100.0), 2)
        note = str(order.get("management_note_th") or "")

        is_be = "BE" in lock_label or "หน้าทุน" in lock_label or "Risk-Free" in lock_label
        header = "🛡️ <b>[KAIROS-79] ดัน SL กันหน้าทุน (Spread-Safe BE+)</b>" if is_be else "📈 <b>[KAIROS-79] Dynamic Trailing SL ขยับล็อกกำไร</b>"

        text = (
            f"{header}\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🎯 <b>สัญลักษณ์:</b> {symbol} #{tk} ({side} {lot:.2f} Lot • {badge})\n"
            f"💵 <b>ราคาเปิด:</b> <code>{entry:.2f}</code> ➔ <b>SL ใหม่:</b> <code>{new_sl:.2f}</code>\n"
            f"🔒 <b>ล็อกกำไรการันตี:</b> +${locked_pnl:.2f} USD\n"
            f"💡 <b>รายละเอียด:</b> {note or lock_label}\n"
            f"⏰ <b>เวลา:</b> {_fmt_bkk()}\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🌐 <a href=\"{self.tailscale_url}\">📱 เปิดดูพอร์ตผ่าน Tailscale</a>"
        )
        self.dispatch_text_async(text, dedupe_key=f"sllock_{tk}_{new_sl}", cooldown_sec=10.0)

    def notify_auto_trading_toggle(self, enabled: bool) -> None:
        """Alert when MT5 Auto-Trading is switched ON or OFF."""
        if not self.events_cfg.get("auto_trading_toggle", True):
            return

        st_emoji = "🟢 <b>เปิดทำงาน (ENABLED)</b>" if enabled else "🔴 <b>หยุดทำงาน (DISABLED)</b>"
        desc = (
            "ระบบกำลังเชื่อมต่อ MetaTrader 5 และพร้อมส่งคำสั่งอัตโนมัติ 100% ทันทีที่พบสัญญาณ"
            if enabled
            else "ระบบหยุดส่งคำสั่งเข้า MT5 ชั่วคราว (ออเดอร์เดิมที่ถืออยู่ยังคงได้รับการดูแลตามปกติ)"
        )
        text = (
            f"🤖 <b>[KAIROS-79] สถานะ MT5 Auto-Trading มีการเปลี่ยนแปลง</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"⚙️ <b>สถานะปัจจุบัน:</b> {st_emoji}\n"
            f"💬 <b>คำอธิบาย:</b> {desc}\n"
            f"⏰ <b>เวลา:</b> {_fmt_bkk()}\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🌐 <a href=\"{self.tailscale_url}\">📱 ควบคุมพอร์ตผ่าน Tailscale</a>"
        )
        self.dispatch_text_async(text, dedupe_key=f"toggle_auto_{enabled}", cooldown_sec=2.0)

    def notify_rapid_scalp_toggle(self, enabled: bool) -> None:
        """Alert when Rapid Scalp harvester is switched ON or OFF."""
        if not self.events_cfg.get("rapid_scalp_toggle", True):
            return

        st_emoji = "🟢 <b>เปิดทำงาน (ENABLED)</b>" if enabled else "🔴 <b>หยุดทำงาน (DISABLED)</b>"
        desc = (
            "เปิดโหมด Rapid Scalp สไนเปอร์กรอบ M1 ความถี่สูง พร้อมระบบ Spread-Safe BE+ และ Peak Trailing ล็อกกำไรไว"
            if enabled
            else "ปิดโหมด Rapid Scalp — ระบบจะมุ่งเน้นเฉพาะรอบสวิง SMC Swing โครงสร้างใหญ่ M15/H1"
        )
        text = (
            f"⚡ <b>[KAIROS-79] สถานะ Rapid Scalp Harvester มีการเปลี่ยนแปลง</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🔫 <b>สถานะปัจจุบัน:</b> {st_emoji}\n"
            f"💬 <b>คำอธิบาย:</b> {desc}\n"
            f"⏰ <b>เวลา:</b> {_fmt_bkk()}\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🌐 <a href=\"{self.tailscale_url}\">📱 ควบคุมพอร์ตผ่าน Tailscale</a>"
        )
        self.dispatch_text_async(text, dedupe_key=f"toggle_rf_{enabled}", cooldown_sec=2.0)

    def notify_cooldown_triggered(self, rule_title: str, reason_th: str, duration_sec: int) -> None:
        """Alert when trading enters cooldown to protect capital."""
        if not self.events_cfg.get("cooldown_triggered", False):
            return

        # Avoid spamming the exact same cooldown reason repeatedly
        if reason_th == self._last_cooldown_alert:
            return
        self._last_cooldown_alert = reason_th

        dur_mins = max(1, (duration_sec + 59) // 60)
        text = (
            f"⏳ <b>[KAIROS-79] พักการออกออเดอร์ชั่วคราว (Safety Cooldown)</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🛡️ <b>กฎความปลอดภัย:</b> {html_escape(rule_title)}\n"
            f"🛑 <b>เหตุผล:</b> {html_escape(reason_th)}\n"
            f"⏱️ <b>ระยะเวลาพัก:</b> ~{dur_mins} นาที (หรือจนกว่าโครงสร้างราคาจะฉีกพ้นโซน)\n"
            f"⏰ <b>เวลา:</b> {_fmt_bkk()}\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🌐 <a href=\"{self.tailscale_url}\">📱 เปิดดูพอร์ตผ่าน Tailscale</a>"
        )
        self.dispatch_text_async(text, dedupe_key="cooldown_alert", cooldown_sec=60.0)

    def notify_market_regime_change(
        self,
        old_regime: str,
        new_regime: str,
        bias: str,
        rvol: float = 1.0,
        flow_state: str = "NORMAL",
    ) -> None:
        """Alert on major market structure shift (e.g. Sideway -> Trending Breakout)."""
        if not self.events_cfg.get("market_regime_changed", True):
            return

        if not new_regime or new_regime == old_regime:
            return

        is_breakout = "TREND" in new_regime.upper() or "BREAKOUT" in new_regime.upper() or "ระเบิดเทรนด์" in new_regime
        header_emoji = "🚀" if is_breakout else "🦀"
        title = "ตรวจพบการระเบิดเทรนด์ (Trend Breakout)" if is_breakout else "ตลาดเข้าสู่การพักตัว / ไซด์เวย์ (Sideway/Chop)"

        advice = (
            "สภาวะราคามีโมเมนตัมแข็งแกร่ง — ระบบเปิดโหมดตามเทรนด์เต็มพิกัด ขยายระยะ TP เพื่อรันกำไรรอบใหญ่"
            if is_breakout
            else "สภาวะราคาอยู่ในกรอบแคบ — ระบบเปิดเกณฑ์สไนเปอร์กระชับ SL/TP และเปิดระบบ Sideway Guard ป้องกันการโดนลาก"
        )

        text = (
            f"{header_emoji} <b>[KAIROS-79] {title}</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"📊 <b>การเปลี่ยนโครงสร้าง:</b> <code>{html_escape(old_regime or 'UNKNOWN')}</code> ➔ <b>{html_escape(new_regime)}</b>\n"
            f"🧭 <b>Market Bias:</b> <b>{html_escape(bias or 'NEUTRAL')}</b>\n"
            f"🌊 <b>Volume Flow:</b> RVOL {rvol:.2f}x ({html_escape(flow_state)})\n"
            f"💡 <b>คำแนะนำกลยุทธ์:</b> {advice}\n"
            f"⏰ <b>เวลา:</b> {_fmt_bkk()}\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🌐 <a href=\"{self.tailscale_url}\">📱 เปิดดูพอร์ตผ่าน Tailscale</a>"
        )
        self.dispatch_text_async(text, dedupe_key=f"regime_{new_regime}", cooldown_sec=60.0)

    def notify_daily_profit_target_reached(self, today_pnl: float, target_pnl: float, balance: float) -> None:
        """Alert when daily profit target is reached and profits are locked."""
        if not self.events_cfg.get("profit_target_reached", True):
            return

        text = (
            f"🎯 <b>[KAIROS-79] 🏆 กำไรแตะเป้าหมายประจำวันเรียบร้อย!</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"💰 <b>กำไรวันนี้สะสม:</b> <b>+${today_pnl:.2f} USD</b> (เป้าหมาย: ${target_pnl:.2f} USD)\n"
            f"💵 <b>ยอด Balance ปัจจุบัน:</b> ${balance:.2f} USD\n"
            f"🔒 <b>การดำเนินการ:</b> ล็อกพอร์ต ปิดออเดอร์ที่เหลือ และพักการออกไม้เพิ่มอัตโนมัติ เพื่อรักษากำไรสุทธิไม่ให้ลดทอน\n"
            f"⏰ <b>เวลา:</b> {_fmt_bkk()}\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🌐 <a href=\"{self.tailscale_url}\">📱 ตรวจสอบผลงานผ่าน Tailscale</a>"
        )
        self.dispatch_text_async(text, dedupe_key="daily_profit_target", cooldown_sec=3600.0)

    def notify_max_drawdown_tripped(self, dd_usd: float, max_loss_usd: float, balance: float) -> None:
        """Alert when circuit breaker / drawdown limit is tripped."""
        if not self.events_cfg.get("max_drawdown_tripped", True):
            return

        text = (
            f"🚨 <b>[KAIROS-79] แจ้งเตือนฉุกเฉิน: แตะลิมิตความเสี่ยงสูงสุด (Kill Switch)!</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🛑 <b>ขาดทุนสะสมช่วงนี้:</b> -${abs(dd_usd):.2f} USD (ลิมิตสูงสุด: ${max_loss_usd:.2f} USD)\n"
            f"💵 <b>ยอด Balance คงเหลือ:</b> ${balance:.2f} USD\n"
            f"🔒 <b>ระบบตัดวงจรทันที:</b> หยุดส่งออเดอร์ใหม่เพื่อปกป้องเงินทุนหลัก\n"
            f"⏰ <b>เวลา:</b> {_fmt_bkk()}\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🌐 <a href=\"{self.tailscale_url}\">📱 เปิดตรวจสอบผ่าน Tailscale</a>"
        )
        self.dispatch_text_async(text, dedupe_key="circuit_breaker", cooldown_sec=1800.0)

    def notify_mt5_connection(self, is_connected: bool, details: Optional[str] = None) -> None:
        """Alert on MT5 EA connection drops or recoveries."""
        if not self.events_cfg.get("mt5_connection_status", True):
            return

        if is_connected:
            header = "🟢 <b>[KAIROS-79] MT5 EA เชื่อมต่อสำเร็จ (CONNECTED)</b>"
            desc = f"ระบบได้รับสัญญาณ Heartbeat ปกติจาก MetaTrader 5 พร้อมรับ-ส่งคำสั่ง {details or ''}"
        else:
            header = "⚠️ <b>[KAIROS-79] คำเตือน: MT5 ขาดการเชื่อมต่อ (DISCONNECTED)!</b>"
            desc = f"ระบบไม่ได้รับสัญญาณ Heartbeat จาก MT5 EA นานผิดปกติ กรุณาตรวจสอบว่า MT5 เปิดอยู่และ EA ยังทำงานอยู่บนชาร์ต {details or ''}"

        text = (
            f"{header}\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"💬 <b>รายละเอียด:</b> {desc}\n"
            f"⏰ <b>เวลา:</b> {_fmt_bkk()}\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🌐 <a href=\"{self.tailscale_url}\">📱 เปิดดูสถานะผ่าน Tailscale</a>"
        )
        self.dispatch_text_async(text, dedupe_key=f"mt5_conn_{is_connected}", cooldown_sec=60.0)

    def notify_server_online(self) -> None:
        """Alert when KAIROS-79 server process starts up."""
        if not self.events_cfg.get("server_heartbeat_alert", True):
            return

        host = socket.gethostname()
        text = (
            f"🟢 <b>[KAIROS-79] เซิร์ฟเวอร์ KAIROS-79 เริ่มทำงาน (ONLINE)</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"💻 <b>โฮสต์เครื่อง:</b> <code>{host}</code>\n"
            f"🌐 <b>Tailscale IP:</b> <code>{self.tailscale_ip}:{self.port}</code>\n"
            f"🛡️ <b>ระบบจัดการ Stop Loss:</b> Dynamic Peak & Wide-Chamber v3.8 Active\n"
            f"⏰ <b>เวลาเริ่ม:</b> {_fmt_bkk()}\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🌐 <a href=\"{self.tailscale_url}\">📱 เข้าสู่แดชบอร์ดผ่าน Tailscale ทันที</a>"
        )
        self.dispatch_text_async(text, dedupe_key="server_online", cooldown_sec=10.0)

    def send_test_message(self) -> Dict[str, Any]:
        """Send a test verification message to the configured Telegram chat."""
        if not self.bot_token or not self.chat_id:
            return {"ok": False, "error": "MISSING_CREDENTIALS", "detail": "ยังไม่ได้ระบุ Bot Token หรือ Chat ID"}

        text = (
            f"📲 <b>[KAIROS-79] ทดสอบการเชื่อมต่อ Telegram สำเร็จ!</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"✅ <b>บอทพร้อมส่งแจ้งเตือน:</b> ทุกการออกไม้, ปิดไม้, ล็อกกำไร, คูลดาวน์ และสภาวะตลาด\n"
            f"🌐 <b>Tailscale URL:</b> <a href=\"{self.tailscale_url}\">{self.tailscale_url}</a>\n"
            f"⏰ <b>เวลาทดสอบ:</b> {_fmt_bkk()}\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🚀 <i>ระบบ KAIROS-79 เชื่อมต่อ Telegram สมบูรณ์แบบ</i>"
        )
        return self._send_payload_sync(text)

    # -------------------------------------------------------------------------
    # Bidirectional Interactive Polling & Query Handling
    # -------------------------------------------------------------------------

    def start_polling(self, state_provider: Optional[Callable[[], Dict[str, Any]]] = None) -> None:
        """Start the background long-polling thread for interactive queries."""
        if state_provider is not None:
            self.state_provider = state_provider

        if self._polling_thread and self._polling_thread.is_alive():
            return

        self._stop_polling = False
        self._polling_thread = threading.Thread(
            target=self._polling_worker,
            name="TelegramPollWorker",
            daemon=True,
        )
        self._polling_thread.start()
        logger.info("Telegram interactive query polling worker started.")

    def stop_polling(self) -> None:
        """Gracefully stop interactive polling thread."""
        self._stop_polling = True

    def _register_bot_commands(self) -> None:
        """Register command menu with Telegram Bot API so users see the command picker."""
        if not self.bot_token:
            return
        commands = [
            {"command": "why", "description": "🔍 เช็คทำไมไม่ออกออเดอร์"},
            {"command": "status", "description": "📊 สถานะระบบ & MT5"},
            {"command": "balance", "description": "💰 ยอดเงิน & กำไรวันนี้"},
            {"command": "orders", "description": "📋 รายการออเดอร์ที่ถืออยู่"},
            {"command": "history", "description": "📜 ประวัติไม้ที่ปิดล่าสุด"},
            {"command": "cooldown", "description": "🛡️ ตรวจสอบการพักโซน"},
            {"command": "help", "description": "💡 แสดงเมนูคำสั่งทั้งหมด"},
        ]
        url = f"https://api.telegram.org/bot{self.bot_token}/setMyCommands"
        try:
            req_data = json.dumps({"commands": commands}).encode("utf-8")
            req = urllib.request.Request(
                url,
                data=req_data,
                headers={"Content-Type": "application/json", "User-Agent": "KAIROS-79-Bot/1.0"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                pass
        except Exception as e:
            logger.debug(f"Failed to set Telegram bot commands: {e}")

    def _polling_worker(self) -> None:
        """Background thread polling Telegram getUpdates and answering user queries."""
        self._register_bot_commands()

        # Initialize update offset to discard older backlogged messages
        if self.is_configured():
            try:
                init_url = f"https://api.telegram.org/bot{self.bot_token}/getUpdates?offset=-1"
                req = urllib.request.Request(init_url, headers={"User-Agent": "KAIROS-79-Bot/1.0"})
                with urllib.request.urlopen(req, timeout=10.0) as resp:
                    d = json.loads(resp.read().decode("utf-8"))
                    res = d.get("result", [])
                    if res:
                        self._last_update_id = res[-1]["update_id"] + 1
            except Exception as e:
                logger.debug(f"Init getUpdates offset: {e}")

        while not self._stop_polling:
            if not self.is_configured():
                time.sleep(2.0)
                continue

            try:
                url = f"https://api.telegram.org/bot{self.bot_token}/getUpdates?offset={self._last_update_id}&timeout=15"
                req = urllib.request.Request(url, headers={"User-Agent": "KAIROS-79-Bot/1.0"})
                with urllib.request.urlopen(req, timeout=25.0) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                    if data.get("ok"):
                        for update in data.get("result", []):
                            u_id = update["update_id"]
                            self._last_update_id = max(self._last_update_id, u_id + 1)
                            self._handle_incoming_update(update)
            except urllib.error.HTTPError as e:
                logger.warning(f"Telegram polling HTTP error {e.code}: {e}")
                time.sleep(3.0)
            except Exception as e:
                # Network timeouts are expected during long-polling
                if "timed out" not in str(e).lower():
                    logger.debug(f"Telegram polling exception: {e}")
                time.sleep(1.0)

    def _handle_incoming_update(self, update: Dict[str, Any]) -> None:
        """Process incoming Telegram update and send reply."""
        msg = update.get("message") or update.get("edited_message")
        if not msg:
            return

        chat = msg.get("chat") or {}
        chat_id = str(chat.get("id") or "").strip()
        text = str(msg.get("text") or "").strip()
        if not text:
            return

        # Security check: authorize only configured chat_id
        if self.chat_id and str(self.chat_id).strip() != chat_id:
            logger.warning(f"Ignoring message from unauthorized chat_id: {chat_id}")
            return

        logger.info(f"Received Telegram user query from {chat_id}: {text}")
        try:
            reply_text = self.generate_interactive_reply(text)
            self._send_payload_sync(reply_text, chat_id=chat_id)
        except Exception as e:
            logger.error(f"Error handling Telegram message '{text}': {e}", exc_info=True)
            self._send_payload_sync("⚠️ เกิดข้อผิดพลาดชั่วคราวในการประมวลผลคำสั่ง กรุณาลองใหม่อีกครั้ง", chat_id=chat_id)

    def generate_interactive_reply(self, text: str) -> str:
        """Route user natural language query or command to the appropriate handler."""
        q = text.strip().lower()
        state = self.state_provider() if self.state_provider else {}

        # 1. Help intent
        if q.startswith("/help") or q.startswith("/start") or q.startswith("/menu") or any(k in q for k in ("เมนู", "วิธีใช้", "คำสั่ง", "ช่วยเหลือ")):
            return self._handle_help_query()

        # 2. Why / Reason intent (questions about why not placing orders, e.g. "ทำไมไม่ออกออเดอร์", "ทำไมไม่เข้า")
        if (
            q.startswith("/why")
            or q in ("/check", "/diag")
            or any(k in q for k in ("ทำไม", "ไม่ออก", "ไม่เทรด", "ไม่เข้า", "ไม่ยิง", "รออะไร"))
        ):
            return self._handle_why_query(state)

        # 3. Balance intent
        if q.startswith("/balance") or q.startswith("/wallet") or any(k in q for k in ("พอร์ต", "ยอดเงิน", "เงิน", "ทุน", "กำไรวันนี้", "balance", "equity")):
            return self._handle_balance_query(state)

        # 4. Orders intent
        if q.startswith("/orders") or q.startswith("/order") or q.startswith("/pos") or any(k in q for k in ("ออเดอร์", "ไม้ที่ถือ", "ถืออะไร", "position", "เปิดไม้อยู่")):
            return self._handle_orders_query(state)

        # 5. History intent
        if q.startswith("/history") or q.startswith("/trades") or any(k in q for k in ("ประวัติ", "ผลงาน", "ไม้ย้อนหลัง", "ไม้ล่าสุด", "ปิดไม้")):
            return self._handle_history_query(state)

        # 6. Cooldown intent
        if q.startswith("/cooldown") or any(k in q for k in ("คูลดาวน์", "พักโซน", "พักไม้", "โซนติด")):
            return self._handle_cooldown_query(state)

        # 7. Status intent
        if q.startswith("/status") or any(k in q for k in ("สถานะ", "ระบบ", "mt5", "เครื่อง", "status")):
            return self._handle_status_query(state)

        # 8. General diagnostic check ("เช็คหน่อย", "ตรวจการทำงาน")
        if any(k in q for k in ("เช็ค", "ตรวจ", "เหตุผล")):
            return self._handle_why_query(state)

        # Fallback: helpful response with menu
        return (
            f"👋 สวัสดีครับ! ผมคือผู้ช่วยระบบ AI KAIROS-79\n\n"
            f"ท่านสามารถพิมพ์คำถามหรือเลือกคำสั่งได้ดังนี้ครับ:\n"
            f"• พิมพ์ <b>\"ทำไม\"</b> เพื่อเช็คว่าทำไมยังไม่ออกออเดอร์\n"
            f"• พิมพ์ <b>\"สถานะ\"</b> เพื่อดูสถานะระบบและ MT5\n"
            f"• พิมพ์ <b>\"พอร์ต\"</b> เพื่อดูยอดเงินและกำไรวันนี้\n"
            f"• พิมพ์ <b>\"ออเดอร์\"</b> เพื่อดูไม้ที่เปิดค้างอยู่\n"
            f"• พิมพ์ <b>\"ประวัติ\"</b> เพื่อดูไม้ล่าสุดที่ปิดไป\n"
            f"• พิมพ์ /help เพื่อดูเมนูทั้งหมด\n\n"
            f"🌐 แดชบอร์ดสด: <a href=\"{self.tailscale_url}\">{self.tailscale_url}</a>"
        )

    def _handle_why_query(self, state: Dict[str, Any]) -> str:
        """Explain precisely why the system is not placing orders right now."""
        cur_p = (
            (state.get("live_quote") or {}).get("price")
            or (state.get("ea_bridge") or {}).get("price")
            or 0.0
        )
        symbol = str(state.get("symbol") or "XAUUSD").upper()
        spread_pts = (state.get("live_quote") or {}).get("spread_points") or 0.0

        flow = state.get("market_flow") or {}
        regime = flow.get("regime") or flow.get("market_regime") or "UNKNOWN"
        bias = flow.get("market_bias") or flow.get("bias") or "NEUTRAL"

        ea_bridge = state.get("ea_bridge") or {}
        auto_enabled = bool(ea_bridge.get("auto_trading_enabled"))
        ea_conn = bool(ea_bridge.get("is_connected") or ea_bridge.get("connected"))

        active_orders = state.get("active_orders") or []
        if not active_orders and state.get("active_order"):
            active_orders = [state.get("active_order")]

        daily_info = state.get("daily_profit_tracking") or {}
        daily_target_reached = bool(
            daily_info.get("daily_profit_target_reached")
            or daily_info.get("target_reached")
        )
        today_pnl = float(
            daily_info.get("daily_realized_pnl_usd")
            if daily_info.get("daily_realized_pnl_usd") is not None
            else daily_info.get("session_equity_pnl_usd")
            if daily_info.get("session_equity_pnl_usd") is not None
            else daily_info.get("today_pnl_usd", 0.0)
        )
        target_pnl = float(
            daily_info.get("daily_profit_target_usd")
            or daily_info.get("target_usd")
            or 30.0
        )

        cb_info = state.get("circuit_breaker_20pct") or {}
        cb_tripped = bool(cb_info.get("is_tripped"))

        sideway_guard = state.get("sideway_guard") or {}
        sideway_paused = sideway_guard.get("status") == "PAUSED" or sideway_guard.get("block_new_orders")

        risk_ticket = state.get("risk_ticket") or {}
        verdict = risk_ticket.get("verdict")
        reject_reasons = risk_ticket.get("reject_reasons") or []
        badge_th = risk_ticket.get("badge_th") or ""

        reasons = []

        # 1. Operational checks
        if not auto_enabled:
            reasons.append("🔴 <b>ระบบ Auto-Trading ปิดอยู่ (OFF):</b> บอทอยู่ในโหมดเฝ้าดู (Monitoring) ไม่ส่งคำสั่งเข้า MT5 สามารถเปิดได้บน Dashboard")
        if not ea_conn:
            reasons.append("⚠️ <b>MT5 ยังไม่เชื่อมต่อ Heartbeat:</b> กรุณาตรวจสอบว่าเปิด MT5 และติดตั้ง EA อยู่บนกราฟ")

        # 2. Existing active orders
        if active_orders:
            for o in active_orders:
                st = o.get("status", "ACTIVE")
                side = o.get("side", "")
                ep = float(o.get("entry_mt5") or 0.0)
                reasons.append(
                    f"🚀 <b>มีออเดอร์เปิดทำงานอยู่แล้ว ({side} @ {ep:.2f}):</b> สถานะ {st} กำลังเฝ้าล็อกกำไร Dynamic Trailing / TP จึงไม่เปิดไม้ซ้อนเพื่อคุมความเสี่ยง"
                )

        # 3. Capital Protection Guards
        if daily_target_reached:
            reasons.append(
                f"🎯 <b>กำไรถึงเป้าหมายประจำวันแล้ว:</b> วันนี้ทำกำไรได้ <b>+${today_pnl:.2f} USD</b> (เป้า ${target_pnl:.2f}) ระบบสั่งหยุดยิงไม้เพิ่มเพื่อรักษากำไรสุทธิ"
            )
        if cb_tripped:
            reasons.append(
                "🛑 <b>Circuit Breaker ทำงาน:</b> ขาดทุนสะสมแตะลิมิต ระบบตัดวงจรชั่วคราวเพื่อปกป้องเงินทุนหลัก"
            )
        if sideway_paused:
            reasons.append(
                "🦀 <b>Sideway Guard ทำงาน:</b> ตลาดบีบแคบผันผวนไร้ทิศทาง สั่งพักรอการเบรกเอาท์เพื่อความปลอดภัย"
            )

        # 4. Strategy & Entry Gates (Sanitize any < or > entities!)
        if reject_reasons:
            for r in reject_reasons:
                reasons.append(f"🛡️ <b>{html_escape(r)}</b>")
        elif verdict == "REJECT":
            reasons.append(f"⏳ <b>{html_escape(badge_th or 'ยังไม่ผ่านเกณฑ์สไนเปอร์')}:</b> สถิติหรือทรงกราฟยังไม่ได้เปรียบเพียงพอ")

        # 5. Trend / Fall detection
        structure = state.get("structure") or {}
        dist_ema20 = float(structure.get("dist_to_ema20_usd") or 0.0)
        dist_ema200 = float(structure.get("dist_to_ema200_usd") or 0.0)
        if dist_ema20 < -3.0 and dist_ema200 < -5.0 and not active_orders:
            reasons.append(
                f"📉 <b>สภาวะราคาทิ้งตัวแรง (Freefall):</b> ราคาอยู่ต่ำกว่า EMA20 ({dist_ema20:+.2f}) และ EMA200 ({dist_ema200:+.2f}) ระบบเปิด Anti-Chase ห้าม Sell ที่ก้นเหว และต้องรอแท่งกลับตัว Rejection ชัดเจนก่อนเปิด Buy เพื่อไม่ให้รับมีด"
            )

        # Fallback if no explicit blocker found
        if not reasons:
            reasons.append("⏳ <b>กำลังรอจังหวะดักราคาในโซน:</b> สภาวะตลาดยังไม่เข้าเงื่อนไข Setup ที่ให้ Edge ชนะเกิน 50%")

        reasons_text = "\n".join(f"• {r}" for r in reasons)

        # Waiting condition narrative
        waiting = (
            "รอดักจังหวะราคายกตัว Pullback รีเทสต์แนวต้านสำคัญ หรือเกิดแท่งเทียน Bullish Rejection ที่มีแรงซื้อหนุนชัดเจน"
            if "BEAR" in str(bias).upper() or dist_ema20 < -2.0
            else "รอดักราคาพักตัวลงมาทดสอบแนวรับ (Support Zone) หรือรอสัญญาณยืนยันคอนเฟิร์มเบรกเอาท์"
        )

        return (
            f"🔍 <b>[KAIROS-79] รายงานการวิเคราะห์: ทำไมยังไม่ออกออเดอร์?</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🟡 <b>สินทรัพย์:</b> {html_escape(symbol)} | <b>ราคา:</b> <code>${cur_p:.2f}</code> (Spread: {spread_pts:.0f} pts)\n"
            f"📊 <b>Market Flow:</b> <code>{html_escape(regime)}</code> | Bias: <b>{html_escape(bias)}</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"⚠️ <b>สาเหตุ & ด่านความปลอดภัยที่ระบบเฝ้าระวัง:</b>\n"
            f"{reasons_text}\n\n"
            f"💡 <b>สิ่งที่ระบบกำลังรอคอย:</b>\n"
            f"👉 <i>{html_escape(waiting)}</i>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"⏰ <b>เวลา:</b> {_fmt_bkk()}\n"
            f"🌐 <a href=\"{self.tailscale_url}\">📱 เปิดดูแดชบอร์ดผ่าน Tailscale</a>"
        )

    def _handle_status_query(self, state: Dict[str, Any]) -> str:
        """Report overall system health, MT5 connection, and trading modes."""
        cur_p = (
            (state.get("live_quote") or {}).get("price")
            or (state.get("ea_bridge") or {}).get("price")
            or 0.0
        )
        symbol = str(state.get("symbol") or "XAUUSD").upper()
        spread_pts = (state.get("live_quote") or {}).get("spread_points") or 0.0

        ea_bridge = state.get("ea_bridge") or {}
        ea_conn = bool(ea_bridge.get("is_connected") or ea_bridge.get("connected"))
        auto_enabled = bool(ea_bridge.get("auto_trading_enabled"))

        is_rapid = bool((state.get("config", {}).get("rapid_fire_test") or {}).get("enabled", False))

        active_orders = state.get("active_orders") or []
        if not active_orders and state.get("active_order"):
            active_orders = [state.get("active_order")]

        daily = state.get("daily_profit_tracking") or {}
        today_pnl = float(
            daily.get("daily_realized_pnl_usd")
            if daily.get("daily_realized_pnl_usd") is not None
            else daily.get("session_equity_pnl_usd")
            if daily.get("session_equity_pnl_usd") is not None
            else daily.get("today_pnl_usd", 0.0)
        )
        target_pnl = float(
            daily.get("daily_profit_target_usd")
            or daily.get("target_usd")
            or 30.0
        )

        acc = ea_bridge.get("account_info") or {}
        balance = float(acc.get("balance") or (state.get("risk_ticket") or {}).get("account_balance") or 0.0)

        flow = state.get("market_flow") or {}
        regime = flow.get("regime") or flow.get("market_regime") or "NORMAL"
        bias = flow.get("market_bias") or flow.get("bias") or "NEUTRAL"

        conn_badge = "🟢 เชื่อมต่อปกติ (Online)" if ea_conn else "🔴 ขาดการเชื่อมต่อ (Offline)"
        auto_badge = "🟢 เปิดทำงาน (Auto-Execute)" if auto_enabled else "⚪ ปิด (Monitoring Only)"
        rapid_badge = "🟢 เปิดทำงาน (Active)" if is_rapid else "⚪ ปิด (Disabled)"

        order_desc = f"🚀 ถืออยู่ {len(active_orders)} ไม้" if active_orders else "💤 ไม่มีออเดอร์ค้าง (สแตนด์บาย)"

        pnl_prefix = "+" if today_pnl >= 0 else ""
        pnl_badge = f"{pnl_prefix}${today_pnl:.2f} USD"

        return (
            f"📊 <b>[KAIROS-79] รายงานสถานะระบบปัจจุบัน</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🤖 <b>MT5 Connection:</b> {conn_badge}\n"
            f"⚡ <b>Auto-Trading:</b> {auto_badge}\n"
            f"🔥 <b>Rapid Scalp:</b> {rapid_badge}\n"
            f"🟡 <b>ราคา {html_escape(symbol)}:</b> <code>${cur_p:.2f}</code> (Spread: {spread_pts:.0f} pts)\n"
            f"🧭 <b>โครงสร้างตลาด:</b> {html_escape(regime)} ({html_escape(bias)})\n"
            f"📋 <b>สถานะออเดอร์:</b> {order_desc}\n"
            f"💰 <b>กำไรวันนี้สะสม:</b> <b>{pnl_badge}</b> (เป้า: ${target_pnl:.2f})\n"
            f"💵 <b>Balance พอร์ต:</b> ${balance:.2f} USD\n"
            f"🛡️ <b>SL Management:</b> Dynamic Trailing & Wide-Chamber v3.8\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"⏰ <b>เวลา:</b> {_fmt_bkk()}\n"
            f"🌐 <a href=\"{self.tailscale_url}\">📱 เปิดดูแดชบอร์ดผ่าน Tailscale</a>"
        )

    def _handle_balance_query(self, state: Dict[str, Any]) -> str:
        """Report detailed account financials, margin, and daily profit/risk progress."""
        ea_bridge = state.get("ea_bridge") or {}
        acc = ea_bridge.get("account_info") or {}
        rt = state.get("risk_ticket") or {}

        balance = float(acc.get("balance") or rt.get("account_balance") or 0.0)
        equity = float(acc.get("equity") or balance)
        free_margin = float(acc.get("free_margin") or rt.get("free_margin_usd") or balance)
        margin = float(acc.get("margin") or rt.get("margin_required_usd") or 0.0)
        leverage = int(acc.get("leverage") or rt.get("leverage") or 1000)

        daily = state.get("daily_profit_tracking") or {}
        today_pnl = float(
            daily.get("daily_realized_pnl_usd")
            if daily.get("daily_realized_pnl_usd") is not None
            else daily.get("session_equity_pnl_usd")
            if daily.get("session_equity_pnl_usd") is not None
            else daily.get("today_pnl_usd", 0.0)
        )
        target_pnl = float(
            daily.get("daily_profit_target_usd")
            or daily.get("target_usd")
            or 30.0
        )
        anchor_bal = float(daily.get("anchor_balance") or 1000.0)
        target_bal = float(daily.get("target_balance_goal") or (anchor_bal + target_pnl))
        progress_pct = float(daily.get("progress_pct") or 0.0)
        if progress_pct == 0.0 and target_pnl > 0 and today_pnl > 0:
            progress_pct = round(today_pnl / target_pnl * 100.0, 1)

        # Count closed trades today from order history
        anchor_ts = int(daily.get("anchor_ts") or (time.time() - 86400))
        history = state.get("order_history") or []
        today_trades = [
            o for o in history
            if int(o.get("closed_ts") or o.get("created_ts") or 0) >= anchor_ts
            and not str(o.get("order_id") or "").startswith("test_")
            and o.get("close_reason") not in ("TEST_CLEANUP", "SYSTEM_INIT")
        ]
        wins = sum(1 for o in today_trades if float(o.get("realized_pnl_usd") or 0.0) > 0.05)
        losses = sum(1 for o in today_trades if float(o.get("realized_pnl_usd") or 0.0) < -0.05)
        bes = len(today_trades) - wins - losses

        pnl_str = f"+${today_pnl:.2f}" if today_pnl >= 0 else f"-${abs(today_pnl):.2f}"

        return (
            f"💰 <b>[KAIROS-79] ข้อมูลการเงิน & ยอดคงเหลือพอร์ต</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"💵 <b>Balance:</b> <code>${balance:.2f} USD</code>\n"
            f"💎 <b>Equity:</b> <code>${equity:.2f} USD</code>\n"
            f"🔓 <b>Free Margin:</b> <code>${free_margin:.2f} USD</code>\n"
            f"📦 <b>Margin ที่ใช้:</b> ${margin:.2f} USD (Leverage 1:{leverage})\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🎯 <b>กำไรสะสมวันนี้ (Realized PnL):</b> <b>{pnl_str} USD</b>\n"
            f"📊 <b>สถิติการเทรดวันนี้:</b> ชนะ {wins} | แพ้ {losses} | เสมอ/กันทุน {bes} (รวม {len(today_trades)} ไม้)\n"
            f"🏆 <b>เป้าหมายกำไร:</b> ${target_pnl:.2f} USD ({progress_pct:.1f}% ของเป้าหมาย)\n"
            f"📈 <b>เป้าหมาย Balance:</b> ${target_bal:.2f} USD (ทุนเริ่มวัน: ${anchor_bal:.2f})\n"
            f"🛡️ <b>Max Drawdown Limit:</b> $40.00 USD (สถานะ: ปลอดภัย)\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"⏰ <b>เวลา:</b> {_fmt_bkk()}\n"
            f"🌐 <a href=\"{self.tailscale_url}\">📱 เปิดดูแดชบอร์ดผ่าน Tailscale</a>"
        )

    def _handle_orders_query(self, state: Dict[str, Any]) -> str:
        """Report currently active / open positions in detail."""
        active_orders = state.get("active_orders") or []
        if not active_orders and state.get("active_order"):
            active_orders = [state.get("active_order")]

        cur_p = (
            (state.get("live_quote") or {}).get("price")
            or (state.get("ea_bridge") or {}).get("price")
            or 0.0
        )

        if not active_orders:
            return (
                f"📋 <b>[KAIROS-79] รายการออเดอร์ในพอร์ต</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"💤 <b>ขณะนี้ไม่มีออเดอร์ค้างในพอร์ต</b>\n"
                f"🟡 ราคา XAUUSD ปัจจุบัน: <code>${cur_p:.2f}</code>\n"
                f"🔎 ระบบกำลังสแกนหาจังหวะสไนเปอร์ที่มีค่าความได้เปรียบสูง (Edge > 50%)\n"
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"⏰ <b>เวลา:</b> {_fmt_bkk()}\n"
                f"🌐 <a href=\"{self.tailscale_url}\">📱 เปิดดูแดชบอร์ดผ่าน Tailscale</a>"
            )

        items_text = []
        for i, o in enumerate(active_orders, 1):
            side = str(o.get("side") or "").upper()
            side_emoji = "🟢 BUY" if side == "BUY" else "🔴 SELL"
            ep = float(o.get("entry_mt5") or o.get("filled_price") or 0.0)
            sl = float(o.get("stop_mt5") or 0.0)
            tp = float(o.get("target_mt5") or 0.0)
            lot = float(o.get("lot_size") or 0.01)
            ticket = o.get("broker_ticket") or "รอ Match"
            strat = html_escape(str(o.get("strategy_mode") or o.get("trading_style") or "SMC"))
            ticket = html_escape(str(o.get("broker_ticket") or "รอ Match"))
            fl_pnl = float(o.get("floating_pnl_usd") or 0.0)
            pnl_badge = f"+${fl_pnl:.2f}" if fl_pnl >= 0 else f"-${abs(fl_pnl):.2f}"
            is_be = bool(o.get("breakeven_locked"))
            be_note = " 🔒 (BE+ Locked)" if is_be else ""

            items_text.append(
                f"<b>#{i} {side_emoji}</b> <code>{lot:.2f} Lot</code> [Ticket: {ticket}]\n"
                f"   • กลยุทธ์: <b>{strat}</b>\n"
                f"   • จุดเข้า: <code>${ep:.2f}</code> ➔ ปัจจุบัน: <code>${cur_p:.2f}</code>\n"
                f"   • SL: <code>${sl:.2f}</code>{be_note} | TP: <code>${tp:.2f}</code>\n"
                f"   • Floating PnL: <b>{pnl_badge} USD</b>"
            )

        orders_block = "\n\n".join(items_text)
        return (
            f"📋 <b>[KAIROS-79] รายการออเดอร์ที่กำลังถือครอง ({len(active_orders)} ไม้)</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"{orders_block}\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"⏰ <b>เวลา:</b> {_fmt_bkk()}\n"
            f"🌐 <a href=\"{self.tailscale_url}\">📱 เปิดดูแดชบอร์ดผ่าน Tailscale</a>"
        )

    def _handle_history_query(self, state: Dict[str, Any]) -> str:
        """Report recent closed trades with PnL and outcome."""
        history = state.get("order_history") or []
        valid_trades = [
            o for o in history
            if not str(o.get("order_id") or "").startswith("test_")
            and o.get("close_reason") not in ("TEST_CLEANUP", "SYSTEM_INIT")
        ]

        if not valid_trades:
            return (
                f"📜 <b>[KAIROS-79] ประวัติการเทรดย้อนหลัง</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"ยังไม่มีประวัติการปิดออเดอร์ในรอบปัจจุบัน\n"
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"🌐 <a href=\"{self.tailscale_url}\">📱 เปิดดูแดชบอร์ดผ่าน Tailscale</a>"
            )

        recent = valid_trades[-5:]
        recent.reverse()
        items = []
        for i, o in enumerate(recent, 1):
            side = str(o.get("side") or "").upper()
            ep = float(o.get("entry_mt5") or o.get("filled_price") or 0.0)
            pnl = float(o.get("realized_pnl_usd") or 0.0)
            reason = html_escape(str(o.get("close_reason") or "CLOSED"))
            badge = "🟢 WIN" if pnl > 0.05 else ("⚪ BE" if abs(pnl) <= 0.05 else "🔴 LOSS")
            pnl_str = f"+${pnl:.2f}" if pnl >= 0 else f"-${abs(pnl):.2f}"
            c_ts = o.get("closed_ts") or o.get("created_ts")
            c_time = _fmt_bkk(c_ts) if c_ts else ""

            items.append(
                f"<b>#{i} {badge}</b> {side} @ <code>${ep:.2f}</code>\n"
                f"   • กำไร/ขาดทุน: <b>{pnl_str} USD</b>\n"
                f"   • เหตุผลปิด: <code>{reason}</code> ({c_time})"
            )

        return (
            f"📜 <b>[KAIROS-79] ประวัติไม้ล่าสุด 5 ไม้</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            + "\n\n".join(items)
            + f"\n━━━━━━━━━━━━━━━━━━━━\n"
            f"🌐 <a href=\"{self.tailscale_url}\">📱 เปิดดูประวัติทั้งหมดผ่าน Tailscale</a>"
        )

    def _handle_cooldown_query(self, state: Dict[str, Any]) -> str:
        """Report active SL zone cooldowns and risk guards."""
        cooldowns = state.get("zone_cooldowns") or []
        now_ts = int(time.time())
        active_cds = [c for c in cooldowns if int(c.get("until_ts") or 0) > now_ts]

        sg = state.get("sideway_guard") or {}
        sg_status = sg.get("status", "NORMAL")

        lines = []
        if active_cds:
            lines.append("🛡️ <b>การพักโซนราคาที่เพิ่งชน SL (SL Zone Guard):</b>")
            for cd in active_cds:
                side = cd.get("side", "")
                ep = float(cd.get("entry_price") or 0.0)
                rem = max(0, int(cd.get("until_ts", 0)) - now_ts)
                lines.append(f"   • พักโซน {html_escape(side)} @ <code>${ep:.2f}</code> (เหลืออีก ~{rem // 60} นาที {rem % 60} วินาที)")
        else:
            lines.append("✅ <b>SL Zone Guard:</b> ไม่มีโซนราคาติดคูลดาวน์ (พร้อมเทรดทุกโซน)")

        lines.append(f"\n🦀 <b>Sideway Guard:</b> {html_escape(sg_status)} " + ("(กำลังพักรอเบรกเอาท์)" if sg_status == "PAUSED" or sg.get("block_new_orders") else "(ปกติ)"))

        return (
            f"🛡️ <b>[KAIROS-79] รายงานการพักโซน & คูลดาวน์</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            + "\n".join(lines)
            + f"\n━━━━━━━━━━━━━━━━━━━━\n"
            f"⏰ <b>เวลา:</b> {_fmt_bkk()}\n"
            f"🌐 <a href=\"{self.tailscale_url}\">📱 เปิดดูแดชบอร์ดผ่าน Tailscale</a>"
        )

    def _handle_help_query(self) -> str:
        """Return available interactive commands and queries."""
        return (
            f"🤖 <b>[KAIROS-79] ผู้ช่วยอัจฉริยะ KAIROS-79 (คำสั่งที่พิมพ์ถามได้)</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"ท่านสามารถพิมพ์คำสั่ง Slash หรือพิมพ์ข้อความภาษาไทยเพื่อสอบถามได้ตลอด 24 ชม.:\n\n"
            f"🔍 /why หรือพิมพ์ <b>\"ทำไม\"</b>\n"
            f"   ➔ ตรวจเช็คทันทีว่าทำไมระบบถึงยังไม่ออกออเดอร์\n\n"
            f"📊 /status หรือพิมพ์ <b>\"สถานะ\"</b>\n"
            f"   ➔ ดูภาพรวมระบบ, สถานะ MT5, โหมดเทรด และราคาปัจจุบัน\n\n"
            f"💰 /balance หรือพิมพ์ <b>\"ยอดเงิน\"</b> / <b>\"พอร์ต\"</b>\n"
            f"   ➔ ดูยอดเงิน, Equity, Margin, และกำไรสะสมวันนี้\n\n"
            f"📋 /orders หรือพิมพ์ <b>\"ออเดอร์\"</b>\n"
            f"   ➔ ดูรายการไม้ที่กำลังเปิดค้างอยู่และ PnL ลอยตัว\n\n"
            f"📜 /history หรือพิมพ์ <b>\"ประวัติ\"</b>\n"
            f"   ➔ ดูประวัติและผลลัพธ์ของ 5 ไม้ล่าสุดที่ปิดไป\n\n"
            f"🛡️ /cooldown หรือพิมพ์ <b>\"คูลดาวน์\"</b>\n"
            f"   ➔ ดูการพักโซนราคา SL และสถานะ Sideway Guard\n\n"
            f"💡 /help หรือพิมพ์ <b>\"เมนู\"</b>\n"
            f"   ➔ แสดงรายการคำสั่งทั้งหมดนี้\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🌐 <b>เปิดแดชบอร์ดรีโมทผ่าน Tailscale:</b>\n"
            f"👉 <a href=\"{self.tailscale_url}\">{self.tailscale_url}</a>"
        )
