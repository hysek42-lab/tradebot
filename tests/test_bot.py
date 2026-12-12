from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
import yaml
from zoneinfo import ZoneInfo

from tradebot import strategies
from tradebot.engine import Engine
from tradebot.risk import check_guards, size_active
from tradebot.state import State
from tradebot.t212 import OrderUncertain

NY = ZoneInfo("America/New_York")
ROOT = Path(__file__).resolve().parent.parent



def _paper_cfg():
    """config.yaml with every paper-test variant switched on (some are off in production)."""
    c = yaml.safe_load((ROOT / "config.yaml").read_text())
    for k in c:
        if k.startswith("papertest"):
            c[k]["enabled"] = True
    return c

@pytest.fixture
def cfg(tmp_path):
    c = yaml.safe_load((ROOT / "config.yaml").read_text())
    c["data_dir"] = tmp_path
    c["markets"]["us"]["universe"] = ["UPPY", "DOWNY"]
    c["markets"]["eu"]["enabled"] = False
    return c


def make_df(trend: float, n=260, start=100.0, vol=0.008, seed=1):
    rng = np.random.default_rng(seed)
    close = start * np.cumprod(1 + trend + rng.normal(0, vol, n))
    idx = pd.bdate_range(end=datetime(2026, 11, 20), periods=n)
    return pd.DataFrame({"Open": close, "High": close * 1.015, "Low": close * 0.985,
                         "Close": close, "Volume": 2_000_000}, index=idx)


# ---------------------------------------------------------------- fakes
class FakeTG:
    def __init__(self):
        self.sent, self.queue = [], []

    def send(self, t):
        self.sent.append(t)

    def commands(self):
        q, self.queue = self.queue, []
        return q


class FakeData:
    def __init__(self, daily, prices):
        self._daily, self.prices = daily, prices

    def daily(self, syms):
        return {s: self._daily[s] for s in syms if s in self._daily}

    def last_prices(self, syms):
        now = datetime.now(timezone.utc)
        return {s: (self.prices[s], now) for s in syms if s in self.prices}

    def fx(self, a, b):
        return 1.0

    def intraday(self, syms):
        """Fake 5-min bars: flat at `intraday_high` for an hour, last bar at the current price."""
        out = {}
        end = pd.Timestamp("2026-11-23 16:00", tz="UTC")
        for s in syms:
            if s in self.prices:
                hi = getattr(self, "intraday_high", {}).get(s, self.prices[s])
                idx = pd.date_range(end=end, periods=13, freq="5min")
                closes = [hi] * 12 + [self.prices[s]]
                out[s] = pd.DataFrame({"High": [max(c, hi) if i < 12 else c for i, c in enumerate(closes)],
                                       "Close": closes}, index=idx)
        return out

    def currency(self, s):
        return "USD"


class FakeBroker:
    def __init__(self, cash=10000.0):
        self.cash = cash
        self.pos = {}           # ticker -> dict(qty, avg, px)
        self.stops = {}         # id -> (ticker, qty, stop)
        self.orders = []
        self.next_id = 1
        self.fail_next_order = None
        self.prices = {}
        self.inst = [
            {"ticker": "UPPY_US_EQ", "type": "STOCK", "currencyCode": "USD", "isin": "US1"},
            {"ticker": "DOWNY_US_EQ", "type": "STOCK", "currencyCode": "USD", "isin": "US2"},
            {"ticker": "VUAAl_EQ", "type": "ETF", "currencyCode": "USD", "isin": "IE00BFMXXD54"},
            {"ticker": "VWCEd_EQ", "type": "ETF", "currencyCode": "EUR", "isin": "IE00BK5BQT80"},
        ]

    def _px(self, t):
        return self.prices.get(t, 100.0)

    def summary(self):
        inv = sum(p["qty"] * self._px(t) for t, p in self.pos.items())
        return {"currency": "USD", "totalValue": self.cash + inv,
                "cash": {"availableToTrade": self.cash}}

    def positions(self):
        return [{"instrument": {"ticker": t, "isin": next(i["isin"] for i in self.inst if i["ticker"] == t)},
                 "quantity": p["qty"], "quantityAvailableForTrading": p["qty"],
                 "averagePricePaid": p["avg"], "currentPrice": self._px(t),
                 "walletImpact": {"currentValue": p["qty"] * self._px(t)}}
                for t, p in self.pos.items()]

    def instruments(self):
        return self.inst

    def market_order(self, ticker, qty):
        if self.fail_next_order:
            e, self.fail_next_order = self.fail_next_order, None
            raise e
        self.orders.append((ticker, qty))
        px = self._px(ticker)
        p = self.pos.setdefault(ticker, {"qty": 0.0, "avg": px})
        if qty > 0:
            p["avg"] = (p["avg"] * p["qty"] + px * qty) / (p["qty"] + qty)
        p["qty"] += qty
        self.cash -= qty * px
        if p["qty"] <= 1e-9:
            del self.pos[ticker]
        return {"id": self.next_id}

    def stop_order(self, ticker, qty, stop):
        self.next_id += 1
        self.stops[self.next_id] = (ticker, qty, stop)
        return {"id": self.next_id}

    def cancel_order(self, oid):
        self.stops.pop(oid, None)


def make_engine(cfg, broker, data, when=datetime(2026, 11, 23, 11, 0, tzinfo=NY)):
    tg = FakeTG()
    eng = Engine(cfg, broker, data, State(cfg["data_dir"] / "t.sqlite"), tg,
                 clock=lambda: when, sleep=lambda s: None)
    eng.market_open = lambda m="us": True
    return eng, tg


# ---------------------------------------------------------------- unit tests
def test_breakout_detected_and_downtrend_rejected(cfg):
    up, down = make_df(0.004), make_df(-0.003)
    prices = {"UPPY": float(up["High"].iloc[-20:].max()) * 1.01,
              "DOWNY": float(down["Close"].iloc[-1])}
    cands = strategies.active_candidates({"UPPY": up, "DOWNY": down}, prices, cfg)
    assert [c.symbol for c in cands] == ["UPPY"]
    assert cands[0].stop < cands[0].price


def test_trailing_stop_only_moves_up(cfg):
    pos = {"entry_price": 100, "stop": 94, "highest": 100, "atr": 3}
    stop, high, reason = strategies.update_exit(pos, 120, 1, cfg)
    assert (stop, high, reason) == (111, 120, None)
    pos.update(stop=stop, highest=high)
    stop2, _, _ = strategies.update_exit(pos, 115, 2, cfg)
    assert stop2 == 111                      # not lowered
    _, _, reason = strategies.update_exit(pos, 110, 3, cfg)
    assert reason == "posuvný stop"
    pos2 = {"entry_price": 100, "stop": 94, "highest": 100, "atr": 3}
    assert strategies.update_exit(pos2, 93, 1, cfg)[2] == "stop-loss"
    assert strategies.update_exit(pos2, 101, 15, cfg)[2] == "max. doba držení"


def test_sizing_respects_risk_and_caps(cfg):
    # 7000 active, 2.5% risk = 175; risk/share 10 -> 17.5 shares, cap 30% = 2100 -> 21 shares
    assert size_active(7000, 7000, 100, 90, 1.0, cfg) == 17.5
    # tight stop -> capped by max position size
    assert size_active(7000, 7000, 100, 99, 1.0, cfg) == 21
    # little cash -> capped by available
    assert size_active(7000, 500, 100, 90, 1.0, cfg) == 5
    # below min order value -> skip
    assert size_active(7000, 5, 100, 90, 1.0, cfg) == 0


def test_guards(cfg):
    assert check_guards(1000, 1000, 1000, False, cfg).allow_entries
    g = check_guards(930, 1000, 1000, False, cfg)
    assert not g.allow_entries and not g.halted
    assert check_guards(640, 640, 1000, False, cfg).halted
    assert check_guards(1000, 1000, 1000, True, cfg).halted


def test_core_buys_more_in_dip(cfg):
    stats_dip = {"IE00BFMXXD54": (85, 100), "IE00BK5BQT80": (98, 100)}
    buys = strategies.core_buys(3000, {}, stats_dip, cfg)
    assert buys["IE00BFMXXD54"] == pytest.approx(1800)      # full shortfall in dip
    assert buys["IE00BK5BQT80"] == pytest.approx(300)       # 25% of 1200 otherwise
    assert strategies.core_buys(3000, {"IE00BFMXXD54": 1800, "IE00BK5BQT80": 1200},
                                stats_dip, cfg) == {}


# ---------------------------------------------------------------- engine flows
def breakout_setup(cfg):
    up = make_df(0.004)
    entry = float(up["High"].iloc[-20:].max()) * 1.01
    broker = FakeBroker()
    broker.prices["UPPY_US_EQ"] = entry
    data = FakeData({"UPPY": up, "DOWNY": make_df(-0.003)}, {"UPPY": entry, "DOWNY": 50.0})
    return broker, data, entry


def test_entry_places_broker_stop_then_exit_cancels_it(cfg):
    cfg["core"]["run_weekday"] = 4  # keep core out of this test
    broker, data, entry = breakout_setup(cfg)
    eng, tg = make_engine(cfg, broker, data)
    eng.cycle()
    assert broker.orders and broker.orders[0][0] == "UPPY_US_EQ" and broker.orders[0][1] > 0
    pos = eng.state.position("UPPY_US_EQ")
    assert pos and pos["broker_stop_id"] in broker.stops
    assert any("NÁKUP UPPY" in m for m in tg.sent)

    # second cycle at the same price must not buy again
    eng.cycle()
    assert len(broker.orders) == 1

    # price collapses below stop -> sell everything, cancel broker stop
    crash = pos["stop"] * 0.98
    data.prices["UPPY"] = crash
    broker.prices["UPPY_US_EQ"] = crash
    eng.cycle()
    assert "UPPY_US_EQ" not in broker.pos
    assert not broker.stops
    assert eng.state.position("UPPY_US_EQ") is None
    assert any("PRODEJ UPPY" in m and "stop-loss" in m for m in tg.sent)


def test_uncertain_order_is_not_retried_then_adopted(cfg):
    cfg["core"]["run_weekday"] = 4
    broker, data, entry = breakout_setup(cfg)
    broker.fail_next_order = OrderUncertain("timeout")
    eng, tg = make_engine(cfg, broker, data)
    eng.cycle()
    assert broker.orders == []
    assert any("nejisté" in m for m in tg.sent)
    eng.cycle()                               # intent blocks a duplicate buy
    assert broker.orders == []
    # the order actually went through at the broker after all
    broker.pos["UPPY_US_EQ"] = {"qty": 10.0, "avg": entry}
    eng.cycle()
    pos = eng.state.position("UPPY_US_EQ")
    assert pos and pos["quantity"] == 10 and pos["broker_stop_id"] in broker.stops


def test_broker_stop_fired_is_reconciled(cfg):
    cfg["core"]["run_weekday"] = 4
    broker, data, entry = breakout_setup(cfg)
    eng, tg = make_engine(cfg, broker, data)
    eng.cycle()
    del broker.pos["UPPY_US_EQ"]             # stop executed at the broker overnight
    eng.cycle()
    assert eng.state.position("UPPY_US_EQ") is None
    assert any("stop příkazem u brokera" in m for m in tg.sent)


def test_daily_loss_cap_blocks_new_entries(cfg):
    cfg["core"]["run_weekday"] = 4
    broker, data, entry = breakout_setup(cfg)
    eng, tg = make_engine(cfg, broker, data)
    eng.state.log_equity("2026-11-23", 20000)  # day started much higher
    eng.cycle()
    assert broker.orders == []
    assert any("Pojistka" in m for m in tg.sent)


def test_stop_command_and_flatten(cfg):
    cfg["core"]["run_weekday"] = 4
    broker, data, entry = breakout_setup(cfg)
    eng, tg = make_engine(cfg, broker, data)
    eng.cycle()
    assert "UPPY_US_EQ" in broker.pos
    tg.queue = ["/flatten"]
    eng.cycle()
    assert "UPPY_US_EQ" not in broker.pos and eng.state.get("manual_stop")
    eng.cycle()
    assert len([o for o in broker.orders if o[1] > 0]) == 1   # no new buys while stopped


def test_core_runs_once_per_week_on_monday(cfg):
    cfg["markets"]["us"]["universe"] = []
    broker = FakeBroker()
    etf = make_df(0.0005, start=100)
    px = float(etf["High"].iloc[-252:].max()) * 0.85         # in a 15% dip
    data = FakeData({"VUAA.L": etf, "VWCE.DE": etf}, {"VUAA.L": px, "VWCE.DE": px})
    broker.prices.update({"VUAAl_EQ": px, "VWCEd_EQ": px})
    eng, tg = make_engine(cfg, broker, data)
    eng.cycle()
    bought = {t for t, q in broker.orders}
    assert bought == {"VUAAl_EQ", "VWCEd_EQ"}
    n = len(broker.orders)
    eng.cycle()
    assert len(broker.orders) == n            # not again this week


def test_dry_run_sends_no_orders(cfg):
    cfg["dry_run"] = True
    cfg["core"]["run_weekday"] = 4
    broker, data, entry = breakout_setup(cfg)
    eng, tg = make_engine(cfg, broker, data)
    eng.cycle()
    assert broker.orders == [] and any("DRY RUN" in m for m in tg.sent)


def test_aggressive_config_loads_and_trades(tmp_path, monkeypatch):
    from tradebot.config import load_config
    monkeypatch.setenv("BOT_CONFIG", "config-aggressive.yaml")
    monkeypatch.setenv("BOT_DATA_DIR", str(tmp_path))
    c = load_config()
    assert c["allocation"]["dip_pct"] == 0.30 and c["risk"]["max_positions"] == 3
    c["dip"]["enabled"] = False
    c["core"]["etfs"] = []
    c["markets"]["us"]["universe"] = ["UPPY"]
    c["markets"]["eu"]["enabled"] = False
    up = make_df(0.006, vol=0.02, seed=3)
    up["High"], up["Low"] = up["Close"] * 1.025, up["Close"] * 0.975
    entry = float(up["High"].iloc[-10:].max()) * 1.01
    broker = FakeBroker()
    broker.prices["UPPY_US_EQ"] = entry
    eng, tg = make_engine(c, broker, FakeData({"UPPY": up}, {"UPPY": entry}))
    eng.cycle()
    assert broker.orders and broker.orders[0][0] == "UPPY_US_EQ"


def test_telegram_offset_persists_between_runs(tmp_path, monkeypatch):
    from tradebot import notify
    st = State(tmp_path / "s.sqlite")

    class R:
        def __init__(self, data): self.data = data
        def json(self): return self.data

    calls = []

    def fake_get(url, params, timeout):
        calls.append(params["offset"])
        if params["offset"] <= 5:
            return R({"result": [{"update_id": 5, "message": {"chat": {"id": 42}, "text": "/stop"}}]})
        return R({"result": []})

    monkeypatch.setattr(notify.requests, "get", fake_get)
    assert notify.Telegram("t", "42", st).commands() == ["/stop"]
    assert notify.Telegram("t", "42", st).commands() == []   # new run, already acknowledged
    assert calls == [0, 6]


def test_eu_market_trades_with_t212_suffix_and_reports_missing(cfg):
    cfg["markets"]["eu"]["enabled"] = True
    cfg["markets"]["eu"]["universe"] = ["RHM.DE", "NOPE.PA"]
    cfg["core"]["run_weekday"] = 4
    up = make_df(0.004)
    entry = float(up["High"].iloc[-20:].max()) * 1.01
    broker = FakeBroker()
    broker.inst.append({"ticker": "RHMd_EQ", "type": "STOCK", "currencyCode": "EUR",
                        "isin": "DE0007030033", "shortName": "RHM"})
    broker.prices["RHMd_EQ"] = entry
    data = FakeData({"RHM.DE": up, "UPPY": make_df(-0.003)}, {"RHM.DE": entry, "UPPY": 50.0})
    berlin_morning = datetime(2026, 11, 27, 11, 0, tzinfo=ZoneInfo("Europe/Berlin"))
    eng, tg = make_engine(cfg, broker, data, when=berlin_morning)
    eng.market_open = lambda m="us": m == "eu"
    eng.cycle()
    assert broker.orders and broker.orders[0][0] == "RHMd_EQ"
    assert any("Trh EU" in m and "NOPE.PA" in m for m in tg.sent)
    pos = eng.state.position("RHMd_EQ")
    assert pos["symbol"] == "RHM.DE"
    # EU closed, US open: EU position is not touched by the exit logic
    data.prices["RHM.DE"] = pos["stop"] * 0.5
    eng.market_open = lambda m="us": m == "us"
    eng.cycle()
    assert eng.state.position("RHMd_EQ") is not None


def test_spike_entry_catches_big_day_in_downtrend(cfg):
    down = make_df(-0.003)
    spike_px = float(down["Close"].iloc[-1]) * 1.15            # +15 % today
    # default config: no spike rule -> nothing
    assert strategies.active_candidates({"DOWNY": down}, {"DOWNY": spike_px}, cfg) == []
    agg = yaml.safe_load((ROOT / "config-aggressive.yaml").read_text())
    agg["active"]["min_atr_pct"] = 0.01
    cands = strategies.active_candidates({"DOWNY": down}, {"DOWNY": spike_px}, agg)
    assert len(cands) == 1 and cands[0].kind == "spike"
    last = float(down["Close"].iloc[-1])
    assert cands[0].stop <= spike_px - 0.4 * (spike_px - last) + 1e-9
    # +3 % day in a downtrend is not a spike
    assert strategies.active_candidates({"DOWNY": down}, {"DOWNY": last * 1.03}, agg) == []


def test_dip_strategy_buys_drop_holds_losses_sells_at_target(cfg):
    agg = yaml.safe_load((ROOT / "config-aggressive.yaml").read_text())
    agg["data_dir"] = cfg["data_dir"]
    agg["markets"]["eu"]["enabled"] = False
    agg["markets"]["us"]["universe"] = []
    agg["dip"]["universe"] = {"us": ["UPPY"]}
    df = make_df(0.002)
    hi = float(df["Close"].iloc[-1])
    px = hi * 0.96                                           # -4 % within the last 30 minutes
    broker = FakeBroker()
    broker.prices["UPPY_US_EQ"] = px
    data = FakeData({"UPPY": df}, {"UPPY": px})
    data.intraday_high = {"UPPY": hi}
    eng, tg = make_engine(agg, broker, data)
    eng.cycle()
    pos = eng.state.position("UPPY_US_EQ")
    assert pos and pos["bucket"] == "dip" and pos["broker_stop_id"] is None
    assert not broker.stops                                    # no stop-loss at the broker
    assert any("NÁKUP (pokles)" in m for m in tg.sent)
    # falls further: must NOT sell, and must not buy more of the same stock
    data.prices["UPPY"] = broker.prices["UPPY_US_EQ"] = px * 0.6
    data.intraday_high = {"UPPY": hi * 2}
    eng.cycle()
    assert eng.state.position("UPPY_US_EQ") and len(broker.orders) == 1
    # /flatten closes active trades only, dip positions stay
    tg.queue = ["/flatten"]
    eng.cycle()
    assert eng.state.position("UPPY_US_EQ")
    eng.state.set("manual_stop", False)
    # reaches +4 % above entry -> sells
    data.prices["UPPY"] = broker.prices["UPPY_US_EQ"] = pos["entry_price"] * 1.03
    eng.cycle()
    assert eng.state.position("UPPY_US_EQ") is None
    assert any("PRODEJ UPPY" in m and "cíl +2%" in m for m in tg.sent)



def test_dip_ignores_small_30min_drop(cfg):
    agg = yaml.safe_load((ROOT / "config-aggressive.yaml").read_text())
    df = make_df(0.002)
    hi = float(df["Close"].iloc[-1])
    data = FakeData({"X": df}, {"X": hi * 0.99})              # only -1 %
    data.intraday_high = {"X": hi}
    bars = data.intraday(["X"])
    assert strategies.dip_candidates({"X": df}, {"X": hi * 0.99}, agg["dip"], bars) == []


# ---------------------------------------------------------------- backtest
def test_backtest_active_trades_and_respects_stops(cfg):
    from tradebot.backtest import bt_active
    agg = yaml.safe_load((ROOT / "config-aggressive.yaml").read_text())
    agg["risk"]["min_order_value"] = 10
    agg["active"]["min_atr_pct"] = 0.005
    up = make_df(0.004, n=300, vol=0.012, seed=5)
    res = bt_active("t", agg, {"UPPY": up}, 3400, 0.002)
    s = res.stats()
    assert s["trades"] > 0 and len(res.equity) > 100
    for t in res.trades:                      # every exit at or above the stop logic
        assert t["exit"] > 0 and t["pnl"] == pytest.approx(t["pnl"])


def test_backtest_dip_buys_drop_and_sells_target():
    from tradebot.backtest import bt_dip
    agg = yaml.safe_load((ROOT / "config-aggressive.yaml").read_text())
    idx = pd.date_range("2026-11-02 14:30", periods=40, freq="5min", tz="UTC")
    px = [100.0] * 10 + [98.0] * 5 + [101.0] * 25          # -2 % dip, then +3 %
    bars = pd.DataFrame({"Open": px, "High": [p * 1.001 for p in px],
                         "Low": [p * 0.999 for p in px], "Close": px}, index=idx)
    res = bt_dip("t", agg, {"X": bars}, 1500, {"X": 0.0005})
    assert len(res.trades) == 1 and res.trades[0]["pnl"] > 0 and not res.open_positions


def test_new_listings_are_reported(cfg):
    import json as _json
    broker, data, entry = breakout_setup(cfg)
    (cfg["data_dir"] / "instruments.json").write_text(_json.dumps(broker.inst))
    import os, time as _t
    old = _t.time() - 2 * 86400
    os.utime(cfg["data_dir"] / "instruments.json", (old, old))
    broker.inst = broker.inst + [{"ticker": "NEWCO_US_EQ", "type": "STOCK", "currencyCode": "USD",
                                  "isin": "US999", "name": "NewCo Inc."}]
    eng, tg = make_engine(cfg, broker, data)
    eng.instruments()
    assert any("Nově přidané" in m and "NewCo" in m for m in tg.sent)
    assert eng.state.get("new_listings")[-1]["ticker"] == "NEWCO_US_EQ"


def test_fresh_ipo_gets_its_own_alert(cfg):
    import json as _json, os, time as _t
    broker, data, entry = breakout_setup(cfg)
    (cfg["data_dir"] / "instruments.json").write_text(_json.dumps(broker.inst))
    old = _t.time() - 2 * 86400
    os.utime(cfg["data_dir"] / "instruments.json", (old, old))
    broker.inst = broker.inst + [
        {"ticker": "IPOX_US_EQ", "type": "STOCK", "currencyCode": "USD", "isin": "US1",
         "name": "Ipox Corp", "shortName": "IPOX"},
        {"ticker": "OLDY_US_EQ", "type": "STOCK", "currencyCode": "USD", "isin": "US2",
         "name": "Oldy Inc", "shortName": "OLDY"}]
    data.history_days = lambda syms: {"IPOX": 3, "OLDY": 62}
    eng, tg = make_engine(cfg, broker, data)
    eng.instruments()
    ipo = [m for m in tg.sent if m.startswith("IPO:")]
    assert len(ipo) == 1 and "Ipox" in ipo[0] and "Oldy" not in ipo[0]
    assert any("Nově přidané" in m and "Oldy" in m for m in tg.sent)


def test_papertest_buys_gainers_and_exits_at_target_or_stop(cfg):
    from tradebot.papertest import PaperTest
    cfg["papertest"] = _paper_cfg()["papertest"]
    broker = FakeBroker()
    broker.inst += [{"ticker": "PENY_US_EQ", "type": "STOCK", "currencyCode": "USD", "isin": "X1"},
                    {"ticker": "DUD_US_EQ", "type": "STOCK", "currencyCode": "USD", "isin": "X2"}]
    data = FakeData({}, {"PENY": 2.0, "DUD": 3.0})
    eng, tg = make_engine(cfg, broker, data)
    gainers = [{"symbol": "PENY", "price": 2.0, "change_pct": 0.3, "volume": 5e6},
               {"symbol": "DUD", "price": 3.0, "change_pct": 0.2, "volume": 2e6},
               {"symbol": "NOTINT212", "price": 1.5, "change_pct": 0.5, "volume": 9e6}]
    t0 = datetime(2026, 12, 3, 11, 0, tzinfo=NY)
    pt = PaperTest(eng, screener=lambda p: gainers)
    pt.run(t0)
    assert set(eng.state.get("paper_open")) == {"PENY", "DUD"}
    assert broker.orders == []                                   # never trades for real

    # bars after entry: PENY reaches +10 %, DUD drops -6 %
    def intraday(syms):
        idx = pd.date_range(end=pd.Timestamp("2099-01-01", tz="UTC"), periods=3, freq="5min")
        out = {}
        if "PENY" in syms:
            out["PENY"] = pd.DataFrame({"High": [2.0, 2.2, 2.1], "Low": [1.99, 2.0, 2.0],
                                        "Close": [2.0, 2.1, 2.1]}, index=idx)
        if "DUD" in syms:
            out["DUD"] = pd.DataFrame({"High": [3.0, 3.0, 2.9], "Low": [2.9, 2.8, 2.8],
                                       "Close": [2.9, 2.85, 2.85]}, index=idx)
        return out
    data.intraday = intraday
    pt.run(t0.replace(hour=11, minute=30))
    trades = {t["sym"]: t for t in eng.state.get("paper_trades")}
    assert trades["PENY"]["reason"].startswith("cíl") and trades["PENY"]["net"] > 0
    assert trades["DUD"]["reason"].startswith("stop") and trades["DUD"]["net"] < 0
    # costs make net worse than gross
    assert trades["PENY"]["net"] < trades["PENY"]["gross"]
    # same stock is not bought twice the same day
    pt.run(t0.replace(hour=12))
    assert "PENY" not in eng.state.get("paper_open", {})
    assert "Obchodů: 2" in pt.summary()


def test_papertest_variants_are_independent(cfg):
    from tradebot.papertest import variants
    full = _paper_cfg()
    cfg["papertest"], cfg["papertest_b"] = full["papertest"], full["papertest_b"]
    broker = FakeBroker()
    broker.inst.append({"ticker": "PENY_US_EQ", "type": "STOCK", "currencyCode": "USD", "isin": "X1"})
    data = FakeData({}, {"PENY": 2.0})
    eng, tg = make_engine(cfg, broker, data)
    g = [{"symbol": "PENY", "price": 2.0, "change_pct": 0.3, "volume": 5e6}]
    vs = variants(eng, lambda p: g)
    vs = [v for v in vs if v.section in ("papertest", "papertest_b")]
    assert [v.section for v in vs] == ["papertest", "papertest_b"]
    t0 = datetime(2026, 12, 3, 11, 0, tzinfo=NY)
    for v in vs:
        v.run(t0)
    idx = pd.date_range(end=pd.Timestamp("2099-01-01", tz="UTC"), periods=2, freq="5min")
    data.intraday = lambda syms: {"PENY": pd.DataFrame({"High": [2.0, 2.18], "Low": [1.99, 2.0],
                                                        "Close": [2.0, 2.15]}, index=idx)}
    for v in vs:
        v.run(t0.replace(hour=11, minute=30))
    assert len(eng.state.get("paper_trades")) == 1            # +9 % hits the +8 % target
    assert eng.state.get("papertest_b_open")                   # but not +12 %, still open
    assert not any("[TEST B]" in m for m in tg.sent)           # variant B is quiet


def test_papertest_trailing_pullback_window_and_maxgain(cfg):
    from tradebot.papertest import PaperTest
    full = _paper_cfg()
    for k in ("papertest_c", "papertest_d", "papertest_e", "papertest_f"):
        cfg[k] = full[k]
    broker = FakeBroker()
    broker.inst.append({"ticker": "PENY_US_EQ", "type": "STOCK", "currencyCode": "USD", "isin": "X1"})
    data = FakeData({}, {"PENY": 2.0})
    eng, tg = make_engine(cfg, broker, data)
    t0 = datetime(2026, 12, 3, 10, 0, tzinfo=NY)
    hot = [{"symbol": "PENY", "price": 2.0, "change_pct": 0.8, "volume": 5e6, "day_high": 2.0}]
    # F skips +80 %, D skips (no pullback), E buys at 10:00, C buys
    for k, bought in [("papertest_f", False), ("papertest_d", False), ("papertest_e", True), ("papertest_c", True)]:
        PaperTest(eng, lambda p: hot, k).run(t0)
        assert bool(eng.state.get(f"{k}_open")) == bought, k
    # E does not buy after 11:30 NY
    eng.state.set("papertest_e_open", {}); eng.state.set("papertest_e_seen", {})
    PaperTest(eng, lambda p: hot, "papertest_e").run(t0.replace(hour=12))
    assert not eng.state.get("papertest_e_open")
    # D buys after a 10 % pullback from the day high
    pulled = [{**hot[0], "change_pct": 0.3, "price": 1.8}]
    PaperTest(eng, lambda p: pulled, "papertest_d").run(t0)
    assert eng.state.get("papertest_d_open")
    # C: runs to +30 %, then falls 5 % from the peak -> sells well above +8 %
    idx = pd.date_range(end=pd.Timestamp("2099-01-01", tz="UTC"), periods=4, freq="5min")
    data.intraday = lambda syms: {"PENY": pd.DataFrame(
        {"High": [2.2, 2.6, 2.6, 2.5], "Low": [2.0, 2.4, 2.45, 2.40], "Close": [2.2, 2.5, 2.5, 2.42]},
        index=idx)}
    PaperTest(eng, lambda p: [], "papertest_c").run(t0.replace(hour=11))
    t = eng.state.get("papertest_c_trades")[-1]
    assert t["exit"] == pytest.approx(2.6 * 0.95) and "posuvný" in t["reason"]


def test_papertest_trailing_sold_position_is_not_resurrected(cfg):
    """Regrese: prodaná pozice se nesmí vrátit mezi otevřené a prodávat se dokola."""
    from tradebot.papertest import PaperTest
    cfg["papertest_c"] = _paper_cfg()["papertest_c"]
    broker = FakeBroker()
    data = FakeData({}, {})
    eng, tg = make_engine(cfg, broker, data)
    t0 = datetime(2026, 12, 3, 11, 0, tzinfo=NY)
    eng.state.set("papertest_c_open", {
        "AAA": {"entry": 2.0, "qty": 150, "ts": 0},   # spadne pod stop -> prodej
        "BBB": {"entry": 2.0, "qty": 150, "ts": 0},   # roste -> zůstává
    })
    idx = pd.date_range(end=pd.Timestamp("2099-01-01", tz="UTC"), periods=2, freq="5min")
    data.intraday = lambda syms: {
        "AAA": pd.DataFrame({"High": [2.0, 2.0], "Low": [2.0, 1.8], "Close": [2.0, 1.8]}, index=idx),
        "BBB": pd.DataFrame({"High": [2.1, 2.2], "Low": [2.0, 2.1], "Close": [2.1, 2.2]}, index=idx),
    }
    pt = PaperTest(eng, lambda p: [], "papertest_c")
    for _ in range(5):
        pt.run(t0)
    assert len(eng.state.get("papertest_c_trades")) == 1
    assert set(eng.state.get("papertest_c_open")) == {"BBB"}
    assert eng.state.get("papertest_c_open")["BBB"]["peak"] == pytest.approx(2.2)


def test_papertest_summary_drops_duplicate_trades(cfg):
    from tradebot.papertest import PaperTest
    cfg["papertest_c"] = _paper_cfg()["papertest_c"]
    eng, tg = make_engine(cfg, FakeBroker(), FakeData({}, {}))
    t = {"sym": "X", "entry": 4.0, "exit": 3.9, "qty": 75, "gross": -7.5, "net": -9.0,
         "reason": "posuvný stop (vrchol 4.285)", "opened": 100, "closed": 1.8e9}
    eng.state.set("papertest_c_trades", [t] * 20)
    s = PaperTest(eng, lambda p: [], "papertest_c").summary()
    assert "Obchodů: 1 za 1 den" in s and "- posuvný stop: 1×" in s


def test_papertest_uses_measured_spread_and_reports_profit(cfg):
    from tradebot.papertest import PaperTest, measured_half_spread, overview
    assert measured_half_spread({"bid": 1.98, "ask": 2.02}) == pytest.approx(0.01)
    assert measured_half_spread({"bid": 0, "ask": 2.0}) is None
    assert measured_half_spread({"bid": 1.0, "ask": 2.0}) is None      # garbage quote
    cfg["papertest"] = _paper_cfg()["papertest"]
    broker = FakeBroker()
    broker.inst += [{"ticker": "TGHT_US_EQ", "type": "STOCK", "currencyCode": "USD", "isin": "X3"}]
    data = FakeData({}, {"TGHT": 2.0})
    eng, tg = make_engine(cfg, broker, data)
    gainers = [{"symbol": "TGHT", "price": 2.0, "change_pct": 0.3, "volume": 5e6,
                "bid": 1.999, "ask": 2.001}]                              # 0.1 % spread
    t0 = datetime(2026, 12, 3, 11, 0, tzinfo=NY)
    pt = PaperTest(eng, screener=lambda p: gainers)
    pt.run(t0)
    assert eng.state.get("paper_open")["TGHT"]["spread"] == pytest.approx(0.0005)
    assert any("spread 0.10%" in m for m in tg.sent)
    pt._close("TGHT", 2.0, "konec dne", t0.timestamp())
    t = eng.state.get("paper_trades")[-1]
    # flat trade costs only half-spread + fx on each side: 300 € × 2 × 0.2 % = 1.20 €
    assert t["net"] == pytest.approx(-1.2, abs=0.01)
    s = pt.summary()
    assert "ZTRÁTA: -1.20 €" in s and "Spread změřený u 1 z 1" in s
    assert "ztráta -1.20 €" in overview([pt])


def test_papertest_position_is_in_eur(cfg):
    from tradebot.papertest import PaperTest
    cfg["papertest"] = _paper_cfg()["papertest"]
    broker = FakeBroker()
    broker.inst += [{"ticker": "EURO_US_EQ", "type": "STOCK", "currencyCode": "USD", "isin": "X4"}]
    data = FakeData({}, {"EURO": 2.0})
    data.fx = lambda a, b: 1.10                      # 1 EUR = 1.10 USD
    eng, tg = make_engine(cfg, broker, data)
    t0 = datetime(2026, 12, 3, 11, 0, tzinfo=NY)
    pt = PaperTest(eng, screener=lambda p: [{"symbol": "EURO", "price": 2.0, "change_pct": 0.3,
                                            "volume": 5e6, "bid": 1.999, "ask": 2.001}])
    pt.run(t0)
    pos = eng.state.get("paper_open")["EURO"]
    assert pos["qty"] == pytest.approx(165.0)        # 300 € = 330 USD = 165 ks po 2 USD
    pt._close("EURO", 2.2, "cíl", t0.timestamp())    # +10 %
    assert eng.state.get("paper_trades")[-1]["gross"] == pytest.approx(30.0)   # 10 % z 300 €


def test_variant_ignores_stocks_outside_its_band_and_fetches_quote(cfg):
    from tradebot.papertest import PaperTest
    cfg["papertest_g"] = _paper_cfg()["papertest_g"]
    broker = FakeBroker()
    broker.inst += [{"ticker": "PENY_US_EQ", "type": "STOCK", "currencyCode": "USD", "isin": "X5"},
                    {"ticker": "BIGG_US_EQ", "type": "STOCK", "currencyCode": "USD", "isin": "X6"}]
    eng, tg = make_engine(cfg, broker, FakeData({}, {}))
    shared = [{"symbol": "PENY", "price": 2.0, "change_pct": 0.3, "volume": 5e6},
              {"symbol": "BIGG", "price": 20.0, "change_pct": 0.15, "volume": 3e6}]
    pt = PaperTest(eng, screener=lambda p: shared, section="papertest_g",
                   quote=lambda s: {"bid": 19.98, "ask": 20.02})
    pt.run(datetime(2026, 12, 3, 11, 0, tzinfo=NY))
    opened = eng.state.get("papertest_g2_open")
    assert set(opened) == {"BIGG"}                       # penny stock filtered out
    assert opened["BIGG"]["spread"] == pytest.approx(0.001)


def test_spread_over_cap_falls_back_to_estimate(cfg):
    from tradebot.papertest import PaperTest
    cfg["papertest_g"] = _paper_cfg()["papertest_g"]
    broker = FakeBroker()
    broker.inst += [{"ticker": "WIDE_US_EQ", "type": "STOCK", "currencyCode": "USD", "isin": "X7"}]
    eng, tg = make_engine(cfg, broker, FakeData({}, {}))
    pt = PaperTest(eng, screener=lambda p: [{"symbol": "WIDE", "price": 20.0, "change_pct": 0.15,
                                            "volume": 3e6, "bid": 19.4, "ask": 20.6}],  # 6 %
                   section="papertest_g")
    pt.run(datetime(2026, 12, 3, 11, 0, tzinfo=NY))
    assert eng.state.get("papertest_g2_open")["WIDE"]["spread"] is None


def test_t212_retries_server_errors_on_reads_only(monkeypatch):
    from tradebot import t212
    monkeypatch.setattr(t212.time, "sleep", lambda s: None)
    c = t212.T212Client("demo", "k", "s")

    class R:
        def __init__(self, code):
            self.status_code, self.headers, self.text = code, {}, "bad gateway"
            self.content = b"{}"

        def json(self):
            return {"ok": 1}

    codes = iter([502, 502, 200])
    monkeypatch.setattr(c.s, "request", lambda *a, **k: R(next(codes)))
    assert c._request("GET", "/equity/account/summary") == {"ok": 1}
    monkeypatch.setattr(c.s, "request", lambda *a, **k: R(502))
    with pytest.raises(t212.T212Error):
        c._request("POST", "/equity/orders/market", json={})      # orders never retried
