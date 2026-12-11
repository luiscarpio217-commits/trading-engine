"""APEX co-pilot: Louis trades by hand, the engine watches and texts him.

How it fits together:
  * The engine still paper trades every APEX signal. That paper "shadow"
    position is what gets watched, so every exit rule (stop, target,
    trailing stop, time stop) is the same code the paper results measure.
  * When a shadow position opens, Louis gets a BUY alert with the most he
    should pay, the stop, the target and a share count for his account,
    plus I'm in / Skip buttons.
  * When the shadow position closes, he gets a SELL alert (loud if he said
    he's in or never answered, quiet if he skipped).
  * Before the open: the morning list. On a position's last day: a
    sell-by-the-close reminder. When the trailing stop moves up: the new
    stop price, so he can move his own stop order.
  * /status and /help in the Telegram chat.

Everything Louis taps is saved to state_path, so a restart doesn't forget
which trades he took. Nothing here places real orders.
"""

from __future__ import annotations

import json
import logging
import math
import os
import tempfile
import threading
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Callable, Iterable, Optional

from ..config import ApexSettings, CopilotSettings
from ..models import Signal, TradeRecord
from ..notify.telegram import ButtonTap, TelegramNotifier, TextMessage
from .watchlist import WatchlistEntry

log = logging.getLogger(__name__)

EXIT_WORDS = {
    "stop_loss": "stop hit",
    "target": "target hit",
    "trailing_stop": "trailing stop hit",
    "time_stop": "last day, time's up",
    "eod_flatten": "end of day",
    "daily_loss_halt": "daily loss limit hit",
}
KEEP_CLOSED = 200   # closed trades kept in the state file (newest first)


def fmt_time(t: time) -> str:
    """09:30 -> '9:30 AM'."""
    hour = t.hour % 12 or 12
    return f"{hour}:{t.minute:02d} {'AM' if t.hour < 12 else 'PM'}"


def money(x: float) -> str:
    return f"${x:,.2f}"


class Copilot:
    def __init__(self, settings: CopilotSettings, apex: ApexSettings,
                 notifier: Optional[TelegramNotifier] = None,
                 flatten_time: time = time(15, 55),
                 breakout_levels: Optional[Callable[[str, date], Optional[tuple[float, float]]]] = None
                 ) -> None:
        self.s = settings
        self.apex = apex
        self.notifier = notifier or TelegramNotifier(settings.token, settings.chat_id)
        self.flatten_time = flatten_time
        self.breakout_levels = breakout_levels
        self.trades: dict[str, dict] = {}       # signal_id -> what we told Louis / what he did
        self.morning_sent: str = ""             # session date of the last morning list
        self._positions: list[dict] = []        # last snapshot, for /status
        # manage (tick, SELL alerts) and the Telegram poll job run on different
        # scheduler threads; one lock keeps self.trades and the state file sane
        self._lock = threading.RLock()
        self._load()

    # -- sizing -----------------------------------------------------------------------

    def shares_for(self, entry: float, stop: float) -> int:
        """Shares so a stop-out loses <= risk_per_trade_pct of the account and
        the position is <= max_position_pct of it."""
        if entry <= 0 or stop >= entry:
            return 0
        account = self.s.account_size_usd
        by_risk = account * self.s.risk_per_trade_pct / (entry - stop)
        by_size = account * self.s.max_position_pct / entry
        return max(0, int(math.floor(min(by_risk, by_size))))

    def _hold_text(self, hold: Optional[int]) -> str:
        if hold == 1:
            return f"Out by today's close (APEX exits at {fmt_time(self.flatten_time)})."
        if hold:
            return f"Hold up to {hold} trading days. I'll tell you when to sell."
        return "I'll tell you when to sell."

    # -- events from the engine ---------------------------------------------------------

    def on_entry(self, signal: Signal, entry: Optional[WatchlistEntry],
                 now: datetime) -> None:
        """A shadow position just opened: send the BUY alert."""
        with self._lock:
            self._on_entry(signal, entry, now)

    def _on_entry(self, signal: Signal, entry: Optional[WatchlistEntry],
                  now: datetime) -> None:
        price = signal.entry_price
        max_entry = signal.max_entry_price or price
        stop, target = signal.stop_loss, signal.target_price
        shares = self.shares_for(max(price, max_entry), stop)
        lines = [
            f"BUY ALERT: {signal.symbol}",
            f"Price now: {money(price)}",
            f"Don't buy above: {money(max_entry)}",
            f"Stop: {money(stop)} (-{self.apex.stop_pct:.0%})",
            f"Target: {money(target)} (+{self.apex.target_pct:.0%})",
        ]
        if shares > 0:
            risk = shares * (max(price, max_entry) - stop)
            lines.append(f"Shares: {shares} (about {money(shares * price)}, "
                         f"risks about {money(risk)})")
        else:
            lines.append("Shares: 0 at your account size. Skip this one.")
        lines.append(self._hold_text(signal.max_hold_days))
        lines.append("Right after you buy, put in the stop and target as orders.")
        if entry is not None:
            who = ", ".join(entry.insiders[:2]) or "an insider"
            filed = entry.filed_date.isoformat() if entry.filed_date else "recently"
            lines.append(f"Why: APEX score {entry.score:.0f}, {entry.insider_class or 'insider'} "
                         f"buy by {who} ({money(entry.total_value_usd).split('.')[0]}), "
                         f"filed {filed}.")
        text = "\n".join(lines)
        msg_id = self.notifier.send(text, buttons=[("I'm in", f"in|{signal.id}"),
                                                   ("Skip", f"skip|{signal.id}")])
        self.trades[signal.id] = {
            "ticker": signal.symbol, "status": "pending", "message_id": msg_id,
            "text": text, "entry": price, "max_entry": max_entry, "stop": stop,
            "target": target, "shares": shares, "hold": signal.max_hold_days,
            "alerted_at": now.isoformat(), "closed": False, "reminded": False,
            "trail_alerted": None,
        }
        self._save()

    def on_trade_closed(self, record: TradeRecord) -> None:
        """A shadow position closed: send the SELL alert."""
        with self._lock:
            self._on_trade_closed(record)

    def _on_trade_closed(self, record: TradeRecord) -> None:
        t = self.trades.get(record.signal_id)
        if t is None or t.get("closed"):
            return
        t["closed"] = True
        reason = EXIT_WORDS.get(record.exit_reason, record.exit_reason.replace("_", " "))
        pct = ((record.exit_price / record.entry_price - 1.0) * 100.0
               if record.entry_price else 0.0)
        result = f"APEX paper exit {money(record.exit_price)} ({pct:+.1f}%)."
        t["exit"] = record.exit_price
        t["exit_reason"] = record.exit_reason
        t["paper_pct"] = round(pct, 2)
        if t["status"] == "skipped":
            self.notifier.send(f"{record.symbol} closed: {reason}. {result} "
                               f"You skipped this one, nothing to do.", quiet=True)
        else:
            lead = "SELL" if t["status"] == "in" else "SELL (if you bought it)"
            extra = {"stop_loss": "If your stop order already filled, you're done.",
                     "target": "If your target order already filled, you're done."
                     }.get(record.exit_reason, "Sell at market now.")
            self.notifier.send(f"{lead}: {record.symbol}, {reason}.\n{result}\n{extra}")
        self._save()

    def tick(self, now_local: datetime, positions: Iterable[dict],
             entries: Callable[[], list[WatchlistEntry]]) -> None:
        """Every manage pass: morning list, last-day reminders, trailing stop moves.

        positions: dicts with signal_id, symbol, source, mark, stop_loss, target,
        last_day (bool), trailing_level (float | None), sessions_held, max_hold_days.
        """
        with self._lock:
            self._tick(now_local, list(positions), entries)

    def _tick(self, now_local: datetime, positions: list[dict],
              entries: Callable[[], list[WatchlistEntry]]) -> None:
        apex_positions = [p for p in positions if p.get("source") == "apex"]
        self._positions = apex_positions
        if now_local.weekday() >= 5:
            return
        session = now_local.date().isoformat()
        t = now_local.time()
        if (self.morning_sent != session and self.s.morning_time() <= t
                and t < self.apex.window_end()):
            self.morning_sent = session
            self._send_morning_list(now_local.date(), entries(), len(apex_positions))
            self._save()

        remind_at = (datetime.combine(now_local.date(), self.flatten_time)
                     - timedelta(minutes=self.s.close_reminder_minutes)).time()
        for p in apex_positions:
            trade = self.trades.get(p["signal_id"])
            if trade is None or trade.get("closed"):
                continue
            if (p.get("last_day") and t >= remind_at and t < self.flatten_time
                    and not trade.get("reminded") and trade["status"] != "skipped"):
                trade["reminded"] = True
                self.notifier.send(
                    f"{p['symbol']}: last day. Sell before the close "
                    f"(APEX exits at {fmt_time(self.flatten_time)}). "
                    f"Now {money(p['mark'])}, you're {self._pct(trade, p['mark'])} on paper.")
                self._save()
            level = p.get("trailing_level")
            if level and trade["status"] != "skipped":
                last = trade.get("trail_alerted")
                if last is None or level >= last * (1.0 + self.s.trail_alert_min_move_pct / 100.0):
                    trade["trail_alerted"] = level
                    self.notifier.send(
                        f"{p['symbol']}: raise your stop to {money(level)} "
                        f"(trailing stop; now {money(p['mark'])}). Locks in "
                        f"{self._pct(trade, level)} if it hits.", quiet=True)
                    self._save()

    # -- Telegram input --------------------------------------------------------------

    def poll(self) -> None:
        """Handle button taps and /status, /help."""
        updates = self.notifier.poll()  # network call outside the lock
        with self._lock:
            self._handle(updates)

    def _handle(self, updates: list) -> None:
        for update in updates:
            try:
                if isinstance(update, ButtonTap):
                    self._on_tap(update)
                elif isinstance(update, TextMessage):
                    self._on_text(update.text)
            except Exception:
                log.exception("copilot could not handle a telegram update")

    def _on_tap(self, tap: ButtonTap) -> None:
        action, _, signal_id = tap.data.partition("|")
        trade = self.trades.get(signal_id)
        if trade is None:
            self.notifier.answer(tap.callback_id, "That alert has expired.")
            return
        if trade.get("closed"):
            self.notifier.answer(tap.callback_id, f"APEX already exited {trade['ticker']}.")
            return
        if action == "in":
            trade["status"] = "in"
            self.notifier.answer(tap.callback_id, f"Tracking {trade['ticker']}")
            self.notifier.edit(trade.get("message_id"),
                               trade["text"] + "\n\n> You're in. I'll tell you when to sell.")
        elif action == "skip":
            trade["status"] = "skipped"
            self.notifier.answer(tap.callback_id, f"Skipped {trade['ticker']}")
            self.notifier.edit(trade.get("message_id"), trade["text"] + "\n\n> Skipped.")
        self._save()

    def _on_text(self, text: str) -> None:
        cmd = text.strip().split()[0].lower() if text.strip() else ""
        if cmd.startswith("/status"):
            self.notifier.send(self.status_text())
        elif cmd.startswith("/help") or cmd.startswith("/start"):
            self.notifier.send(
                "APEX co-pilot. I send a morning list on trading days, BUY alerts when "
                "a stock breaks out, and SELL alerts when it's time to get out.\n"
                "Tap I'm in or Skip on each BUY alert so I know what you hold.\n"
                "/status: open APEX trades right now.")

    def status_text(self) -> str:
        if not self._positions:
            return "No open APEX trades."
        lines = ["Open APEX trades:"]
        for p in self._positions:
            trade = self.trades.get(p["signal_id"]) or {}
            who = {"in": "you're in", "skipped": "you skipped",
                   "pending": "no answer yet"}.get(trade.get("status", ""), "")
            day = ""
            if p.get("max_hold_days"):
                day = f", day {p.get('sessions_held')} of {p['max_hold_days']}"
            lines.append(f"{p['symbol']} ({who}): now {money(p['mark'])}, "
                         f"{self._pct(trade, p['mark'])}, stop {money(p['stop_loss'])}, "
                         f"target {money(p['target'])}{day}")
        return "\n".join(lines)

    # -- morning list ------------------------------------------------------------------

    def _send_morning_list(self, day: date, entries: list[WatchlistEntry],
                           open_count: int) -> None:
        window = (f"{fmt_time(self.apex.window_start())} to "
                  f"{fmt_time(self.apex.window_end())} ET")
        if not entries:
            self.notifier.send(f"APEX morning list ({day:%a %b %d}): nothing on the "
                               f"watchlist today. Open APEX trades: {open_count}.", quiet=True)
            return
        lines = [f"APEX morning list ({day:%a %b %d}): {len(entries)} stock(s)"]
        for i, e in enumerate(entries[: self.s.morning_list_max], start=1):
            who = (e.insiders[0] if e.insiders else "insider")
            line = (f"{i}. {e.ticker}, score {e.score:.0f}: {e.insider_class or 'insider'} "
                    f"buy by {who} ({money(e.total_value_usd).split('.')[0]})")
            levels = None
            if self.breakout_levels is not None:
                try:
                    levels = self.breakout_levels(e.ticker, day)
                except Exception:
                    levels = None
            if levels:
                trigger, cap = levels
                line += (f". Buys above {money(trigger)}, not above {money(cap)}"
                         f" (about {self.shares_for(cap, cap * (1 - self.apex.stop_pct))} shares)")
            lines.append(line)
        lines.append(f"BUY alerts come between {window}. Open APEX trades: {open_count}.")
        self.notifier.send("\n".join(lines), quiet=True)

    # -- helpers / persistence ------------------------------------------------------------

    @staticmethod
    def _pct(trade: dict, price: float) -> str:
        entry = trade.get("entry") or 0
        return f"{(price / entry - 1.0) * 100.0:+.1f}%" if entry else "-"

    def status(self) -> dict:
        return {
            "telegram": self.notifier.enabled,
            "account_size_usd": self.s.account_size_usd,
            "morning_sent": self.morning_sent,
            "recent": [{"signal_id": k, **{f: v.get(f) for f in
                        ("ticker", "status", "entry", "max_entry", "stop", "target",
                         "shares", "closed", "exit", "exit_reason", "paper_pct",
                         "alerted_at")}}
                       for k, v in sorted(self.trades.items(),
                                          key=lambda kv: kv[1].get("alerted_at", ""),
                                          reverse=True)[:20]],
        }

    def _load(self) -> None:
        path = Path(self.s.state_path) if self.s.state_path else None
        if path is None or not path.exists():
            return
        try:
            raw = json.loads(path.read_text())
        except (OSError, ValueError) as exc:
            log.error("copilot state %s unreadable (%s); starting fresh", path, exc)
            return
        self.trades = dict(raw.get("trades") or {})
        self.morning_sent = str(raw.get("morning_sent") or "")

    def _save(self) -> None:
        if not self.s.state_path:
            return
        closed = sorted((k for k, v in self.trades.items() if v.get("closed")),
                        key=lambda k: self.trades[k].get("alerted_at", ""), reverse=True)
        for k in closed[KEEP_CLOSED:]:
            self.trades.pop(k, None)
        target = Path(self.s.state_path)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=".copilot-", suffix=".json")
            with os.fdopen(fd, "w") as fh:
                json.dump({"trades": self.trades, "morning_sent": self.morning_sent}, fh,
                          indent=2, default=str)
            os.replace(tmp, target)
        except OSError as exc:
            log.error("could not save copilot state to %s: %s", target, exc)
