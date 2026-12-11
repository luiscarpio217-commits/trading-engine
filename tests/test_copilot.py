"""APEX co-pilot: Telegram client, BUY/SELL alerts, buttons, morning list,
last-day reminder, trailing stop, entry window, never-trade list, setup CLI."""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from trading_engine.apex.copilot import Copilot, fmt_time
from trading_engine.config import ApexSettings, Config, CopilotSettings
from trading_engine.engine import TradingEngine
from trading_engine.execution.paper import PaperBroker
from trading_engine.notify.telegram import ButtonTap, TelegramNotifier, TextMessage
from trading_engine.storage.trade_log import TradeLog
from trading_engine.strategies.insider_breakout import InsiderBreakoutStrategy
from tests.test_apex import TODAY, TUE_1030, FakeMarket, entry, et, snap, write_watchlist

CHAT = "4242"


# ---------------------------------------------------------------------------
# fakes
# ---------------------------------------------------------------------------


class FakeResp:
    def __init__(self, body):
        self._body = body

    def json(self):
        return self._body


class FakeSession:
    """Records Bot API calls; getUpdates returns whatever is queued."""

    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.updates: list[dict] = []
        self.next_id = 100

    def post(self, url, json=None, timeout=None):
        method = url.rsplit("/", 1)[-1]
        self.calls.append((method, json or {}))
        if method == "getUpdates":
            offset = (json or {}).get("offset", 0)
            ready = [u for u in self.updates if u["update_id"] >= offset]
            return FakeResp({"ok": True, "result": ready})
        if method == "sendMessage":
            self.next_id += 1
            return FakeResp({"ok": True, "result": {"message_id": self.next_id}})
        return FakeResp({"ok": True, "result": True})

    def sent(self) -> list[dict]:
        return [p for m, p in self.calls if m == "sendMessage"]


class FakeNotifier:
    """Copilot-level fake: captures text without the HTTP layer."""

    enabled = True

    def __init__(self):
        self.messages: list[dict] = []
        self.answers: list[str] = []
        self.edits: list[str] = []
        self.inbox: list = []

    def send(self, text, buttons=None, quiet=False):
        self.messages.append({"text": text, "buttons": buttons, "quiet": quiet})
        return len(self.messages)

    def answer(self, callback_id, text=""):
        self.answers.append(text)

    def edit(self, message_id, text):
        self.edits.append(text)

    def poll(self):
        out, self.inbox = self.inbox, []
        return out


def last(tg, prefix: str) -> dict:
    """Most recent message starting with prefix."""
    hits = [m for m in tg.messages if m["text"].startswith(prefix)]
    assert hits, f"no message starting with {prefix!r}: {[m['text'][:40] for m in tg.messages]}"
    return hits[-1]


def make_engine(tmp_path, apex_overrides: dict | None = None, notifier=None):
    wl = tmp_path / "watchlist.json"
    if not wl.exists():
        write_watchlist(wl, [{"ticker": "XYZ", "score": 72, "filed_date": "2026-07-13",
                              "expires_on": "2026-07-20", "insider_class": "opportunistic",
                              "total_value_usd": 125_000, "insiders": ["DOE JANE (CEO)"]}])
    cfg = Config()
    cfg.engine.tickers = []
    cfg.engine.db_path = str(tmp_path / "trading.db")
    cfg.engine.csv_dir = str(tmp_path)
    cfg.strategies.options_flow.enabled = False
    cfg.strategies.momentum_breakout.enabled = False
    cfg.execution.trade_options = False
    cfg.risk.max_position_notional_pct = 1.0
    cfg.apex.enabled = True
    cfg.apex.watchlist_path = str(wl)
    cfg.apex.copilot.enabled = True
    cfg.apex.copilot.state_path = str(tmp_path / "copilot.json")
    for k, v in (apex_overrides or {}).items():
        setattr(cfg.apex, k, v)
    market = FakeMarket()
    broker = PaperBroker(starting_cash=100_000, slippage_bps=0)
    engine = TradingEngine(config=cfg, broker=broker, market_data=market, options_data=None,
                           earnings_lookup=lambda s: [],
                           trade_log=TradeLog(cfg.engine.db_path, cfg.engine.csv_dir))
    fake = notifier or FakeNotifier()
    engine.copilot.notifier = fake
    return engine, market, fake


# ---------------------------------------------------------------------------
# Telegram client
# ---------------------------------------------------------------------------


def test_notifier_disabled_without_credentials():
    n = TelegramNotifier("", "", session=FakeSession())
    assert not n.enabled
    assert n.send("hi") is None
    assert n.poll() == []


def test_notifier_sends_buttons_and_ignores_other_chats():
    s = FakeSession()
    n = TelegramNotifier("TOKEN", CHAT, session=s)
    mid = n.send("BUY", buttons=[("I'm in", "in|sig-1"), ("Skip", "skip|sig-1")], quiet=True)
    assert mid == 101
    payload = s.sent()[0]
    assert payload["chat_id"] == CHAT and payload["disable_notification"] is True
    assert payload["reply_markup"]["inline_keyboard"][0][0] == {"text": "I'm in",
                                                                 "callback_data": "in|sig-1"}
    s.updates = [
        {"update_id": 5, "callback_query": {"id": "cb1", "data": "in|sig-1",
                                            "message": {"message_id": 101, "text": "BUY",
                                                        "chat": {"id": 4242}}}},
        {"update_id": 6, "callback_query": {"id": "cb2", "data": "in|sig-1",
                                            "message": {"message_id": 9, "text": "x",
                                                        "chat": {"id": 999}}}},
        {"update_id": 7, "message": {"text": "/status", "chat": {"id": 4242}}},
        {"update_id": 8, "message": {"text": "/status", "chat": {"id": 999}}},
    ]
    got = n.poll()
    assert got == [ButtonTap("cb1", "in|sig-1", 101, "BUY"), TextMessage("/status")]
    assert n.poll() == []  # offset moved past update 8
    assert s.calls[-1][1]["offset"] == 9


# ---------------------------------------------------------------------------
# sizing and the BUY alert
# ---------------------------------------------------------------------------


def test_share_count_respects_risk_and_position_cap():
    c = Copilot(CopilotSettings(account_size_usd=1_000, state_path=""), ApexSettings(),
                notifier=FakeNotifier())
    # 1% of $1,000 = $10 risk; $0.60 risk/share -> 16; 25% cap = $250 / $10 = 25
    assert c.shares_for(10.0, 9.4) == 16
    # tight stop: risk allows 100, cap allows 25
    assert c.shares_for(10.0, 9.9) == 25
    assert c.shares_for(10.0, 10.0) == 0


def test_strategy_sets_dont_buy_above_price():
    sig = InsiderBreakoutStrategy(ApexSettings()).evaluate(snap(), entry())
    # prior-day high 10.10, max chase 3%
    assert sig.max_entry_price == pytest.approx(10.1 * 1.03, abs=1e-3)
    assert sig.entry_price <= sig.max_entry_price


def test_buy_alert_has_price_cap_stop_target_shares_and_buttons(tmp_path):
    engine, _, tg = make_engine(tmp_path)
    signals = engine.scan_once(now=TUE_1030)
    assert len(signals) == 1
    buy = last(tg, "BUY ALERT")
    text = buy["text"]
    assert text.startswith("BUY ALERT: XYZ")
    assert "Don't buy above: $10.40" in text
    assert "Stop: $9.59 (-6%)" in text and "Target: $11.42 (+12%)" in text
    assert "Shares: 12" in text  # $10 risk / (10.403 - 9.588) per share = 12.3
    assert "Hold up to 5 trading days" in text
    assert "DOE JANE (CEO)" in text and "$125,000" in text
    assert buy["buttons"] == [("I'm in", f"in|{signals[0].id}"),
                              ("Skip", f"skip|{signals[0].id}")]
    assert engine.copilot.trades[signals[0].id]["status"] == "pending"
    engine.shutdown()


def test_no_alert_when_paper_trade_is_not_placed(tmp_path):
    engine, _, tg = make_engine(tmp_path)
    engine._ensure_session(TUE_1030)
    engine.risk._halt("test")  # kill switch: risk blocks the entry
    engine.scan_once(now=TUE_1030)
    assert not any(m["text"].startswith("BUY") for m in tg.messages)
    engine.shutdown()


# ---------------------------------------------------------------------------
# buttons, SELL alerts, /status
# ---------------------------------------------------------------------------


def test_tap_in_then_target_sends_loud_sell(tmp_path):
    engine, market, tg = make_engine(tmp_path)
    sig = engine.scan_once(now=TUE_1030)[0]
    tg.inbox = [ButtonTap("cb", f"in|{sig.id}", 1, "BUY")]
    engine.copilot_poll()
    assert engine.copilot.trades[sig.id]["status"] == "in"
    assert tg.answers == ["Tracking XYZ"] and "You're in" in tg.edits[-1]

    market.price = 11.6  # above the +12% target
    engine.manage_once(now=TUE_1030 + timedelta(minutes=10))
    sell = last(tg, "SELL")
    assert sell["text"].startswith("SELL: XYZ, target hit.")
    assert "If your target order already filled" in sell["text"]
    assert sell["quiet"] is False
    assert engine.copilot.trades[sig.id]["closed"] is True
    engine.shutdown()


def test_skip_then_stop_is_quiet(tmp_path):
    engine, market, tg = make_engine(tmp_path)
    sig = engine.scan_once(now=TUE_1030)[0]
    tg.inbox = [ButtonTap("cb", f"skip|{sig.id}", 1, "BUY")]
    engine.copilot_poll()
    market.price = 9.0
    engine.manage_once(now=TUE_1030 + timedelta(minutes=10))
    msg = last(tg, "XYZ closed")
    assert "You skipped this one" in msg["text"] and msg["quiet"] is True
    # a late tap after the exit is answered, not applied
    tg.inbox = [ButtonTap("cb2", f"in|{sig.id}", 1, "BUY")]
    engine.copilot_poll()
    assert tg.answers[-1] == "APEX already exited XYZ."
    engine.shutdown()


def test_no_answer_sell_says_if_you_bought_it(tmp_path):
    engine, market, tg = make_engine(tmp_path)
    engine.scan_once(now=TUE_1030)
    market.price = 9.0
    engine.manage_once(now=TUE_1030 + timedelta(minutes=10))
    assert last(tg, "SELL")["text"].startswith("SELL (if you bought it): XYZ, stop hit.")
    engine.shutdown()


def test_status_and_help_commands(tmp_path):
    engine, market, tg = make_engine(tmp_path)
    sig = engine.scan_once(now=TUE_1030)[0]
    engine.manage_once(now=TUE_1030 + timedelta(minutes=1))
    tg.inbox = [TextMessage("/status")]
    engine.copilot_poll()
    status = last(tg, "Open APEX trades")["text"]
    assert "XYZ (no answer yet): now $10.20" in status and "day 1 of 5" in status
    tg.inbox = [TextMessage("/help")]
    engine.copilot_poll()
    assert "/status" in tg.messages[-1]["text"]
    assert engine.get_status()["copilot"]["recent"][0]["signal_id"] == sig.id
    engine.shutdown()


def test_taps_survive_restart(tmp_path):
    engine, _, tg = make_engine(tmp_path)
    sig = engine.scan_once(now=TUE_1030)[0]
    tg.inbox = [ButtonTap("cb", f"in|{sig.id}", 1, "BUY")]
    engine.copilot_poll()
    engine.shutdown()
    again = Copilot(CopilotSettings(state_path=str(tmp_path / "copilot.json")),
                    ApexSettings(), notifier=FakeNotifier())
    assert again.trades[sig.id]["status"] == "in"


# ---------------------------------------------------------------------------
# morning list, last-day reminder, trailing stop
# ---------------------------------------------------------------------------


def test_morning_list_once_per_weekday(tmp_path):
    engine, _, tg = make_engine(tmp_path)
    engine.manage_once(now=et(TODAY, 8, 50))
    assert tg.messages == []
    engine.manage_once(now=et(TODAY, 9, 1))
    engine.manage_once(now=et(TODAY, 9, 5))
    lists = [m for m in tg.messages if m["text"].startswith("APEX morning list")]
    assert len(lists) == 1
    text = lists[0]["text"]
    assert "1. XYZ, score 72" in text
    assert "Buys above $10.10, not above $10.40" in text
    assert "BUY alerts (with share counts) come from 9:30 AM to 3:30 PM ET" in text
    sat = TODAY + timedelta(days=4)
    engine.manage_once(now=et(sat, 9, 30))
    assert len([m for m in tg.messages if m["text"].startswith("APEX morning list")]) == 1
    engine.shutdown()


def test_same_day_trade_gets_sell_by_close_reminder(tmp_path):
    engine, _, tg = make_engine(tmp_path, {"max_hold_days": 1})
    sig = engine.scan_once(now=TUE_1030)[0]
    assert "Out by today's close" in last(tg, "BUY ALERT")["text"]
    engine.manage_once(now=et(TODAY, 15, 39))
    assert not any("last day" in m["text"] for m in tg.messages)
    engine.manage_once(now=et(TODAY, 15, 41))
    engine.manage_once(now=et(TODAY, 15, 45))
    reminders = [m for m in tg.messages if "last day" in m["text"]]
    assert len(reminders) == 1 and "Sell before the close (APEX exits at 3:55 PM)" in \
        reminders[0]["text"]
    engine.manage_once(now=et(TODAY, 15, 56))  # flatten window: time stop
    assert last(tg, "SELL")["text"].startswith("SELL (if you bought it): XYZ, last day")
    assert engine.copilot.trades[sig.id]["exit_reason"] == "time_stop"
    engine.shutdown()


def test_trailing_stop_alerts_then_exits(tmp_path):
    engine, market, tg = make_engine(tmp_path, {"trail_arm_pct": 4.0,
                                                "trail_giveback_pct": 3.0})
    sig = engine.scan_once(now=TUE_1030)[0]
    t = TUE_1030
    market.price = 10.70  # +4.9%: armed, level 10.379
    engine.manage_once(now=t + timedelta(minutes=1))
    raise_msgs = [m for m in tg.messages if "raise your stop" in m["text"]]
    assert len(raise_msgs) == 1 and "$10.38" in raise_msgs[0]["text"]
    market.price = 10.72  # tiny new high: no new text
    engine.manage_once(now=t + timedelta(minutes=2))
    assert len([m for m in tg.messages if "raise your stop" in m["text"]]) == 1
    market.price = 11.00  # level 10.67, +2.8% over last alert
    engine.manage_once(now=t + timedelta(minutes=3))
    assert len([m for m in tg.messages if "raise your stop" in m["text"]]) == 2
    market.price = 10.60  # below 11.00 * 0.97 = 10.67
    engine.manage_once(now=t + timedelta(minutes=4))
    assert last(tg, "SELL")["text"].startswith("SELL (if you bought it): XYZ, trailing stop hit")
    assert engine.copilot.trades[sig.id]["exit_reason"] == "trailing_stop"
    engine.shutdown()


def test_trailing_off_by_default(tmp_path):
    engine, market, tg = make_engine(tmp_path)
    engine.scan_once(now=TUE_1030)
    market.price = 11.0
    engine.manage_once(now=TUE_1030 + timedelta(minutes=1))
    market.price = 10.5
    engine.manage_once(now=TUE_1030 + timedelta(minutes=2))
    assert len(engine.orders.open_positions()) == 1
    assert not any("raise your stop" in m["text"] for m in tg.messages)
    engine.shutdown()


# ---------------------------------------------------------------------------
# entry window and never-trade list
# ---------------------------------------------------------------------------


def test_no_new_entries_outside_window(tmp_path):
    engine, _, tg = make_engine(tmp_path)
    assert engine.scan_once(now=et(TODAY, 15, 35)) == []
    assert engine.orders.open_positions() == []
    engine.shutdown()


def test_restricted_ticker_never_alerts(tmp_path):
    engine, _, tg = make_engine(tmp_path, {"restricted_tickers": ["xyz"]})
    assert engine.scan_once(now=TUE_1030) == []
    engine.manage_once(now=et(TODAY, 9, 1))
    assert not any("XYZ" in m["text"] for m in tg.messages)
    engine.shutdown()


def test_copilot_off_by_default_changes_nothing(tmp_path):
    cfg = Config()
    assert cfg.apex.copilot.enabled is False
    assert cfg.apex.profit_protection().trailing.enabled is False


# ---------------------------------------------------------------------------
# setup command
# ---------------------------------------------------------------------------


def test_telegram_setup_prints_chat_id_and_sends_test(monkeypatch, capsys):
    from trading_engine import cli

    s = FakeSession()
    s.updates = [{"update_id": 1, "message": {"text": "hi",
                                              "chat": {"id": 4242, "first_name": "Louis"}}}]
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "TOKEN")
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    args = cli.argparse.Namespace(config=None)
    assert cli.cmd_telegram_setup(args, session=s) == 0
    assert "chat id 4242  (Louis)" in capsys.readouterr().out

    monkeypatch.setenv("TELEGRAM_CHAT_ID", "4242")
    assert cli.cmd_telegram_setup(args, session=s) == 0
    assert "test message sent" in capsys.readouterr().out
    assert s.sent()[-1]["chat_id"] == "4242"


def test_fmt_time():
    assert fmt_time(__import__("datetime").time(9, 30)) == "9:30 AM"
    assert fmt_time(__import__("datetime").time(15, 55)) == "3:55 PM"
    assert fmt_time(__import__("datetime").time(12, 0)) == "12:00 PM"


def test_loss_halt_from_other_strategies_keeps_apex_position(tmp_path):
    engine, market, tg = make_engine(tmp_path)
    engine.scan_once(now=TUE_1030)
    engine.manage_once(now=TUE_1030 + timedelta(minutes=1))
    engine.risk.on_trade_closed(-5_000)  # e.g. EDGE2 losses trip the 3% limit
    assert engine.risk.halted
    engine.manage_once(now=TUE_1030 + timedelta(minutes=2))
    assert [p.symbol for p in engine.orders.open_positions()] == ["XYZ"]
    assert not any(m["text"].startswith("SELL") for m in tg.messages)
    engine.shutdown()



def test_size_cap_skips_big_stocks(tmp_path):
    # FakeMarket's daily bars trade about $10M a day
    small, big = tmp_path / "small", tmp_path / "big"
    small.mkdir()
    big.mkdir()
    engine, _, _ = make_engine(small, {"max_avg_dollar_volume": 5_000_000.0})
    assert engine.scan_once(now=TUE_1030) == []
    engine.shutdown()
    engine, _, _ = make_engine(big, {"max_avg_dollar_volume": 50_000_000.0})
    assert len(engine.scan_once(now=TUE_1030)) == 1
    engine.shutdown()
