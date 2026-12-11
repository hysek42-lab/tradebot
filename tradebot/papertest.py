"""Forward paper test of a small-cap momentum idea. NO real or demo orders.

Rules (config section `papertest`), decided in advance:
- Every run during US market hours, ask Yahoo for US stocks priced
  min_price–max_price that are up >= min_gain_pct today on >= min_volume shares.
- Paper-buy up to max_positions of the biggest gainers that Trading 212 lists,
  each stock at most once per day, `position_eur` each.
- Paper-sell at +take_profit_pct (limit), -stop_loss_pct (stop) or before the
  US close. If both levels are touched in the same 5-minute bar, the stop is
  assumed (worst case).
- Costs per side: half of the bid/ask spread measured at the paper buy (Yahoo quote)
  + fx_pct. Without a usable quote, spread_pct is used as the per-side estimate.
All trades are logged and summarised with /test.
"""
import logging
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import pandas as pd

log = logging.getLogger(__name__)
NY = ZoneInfo("America/New_York")


def screen_gainers(p: dict) -> list[dict]:
    """Biggest US gainers in the price band. Returns dicts: symbol, price, change_pct, volume."""
    import yfinance as yf
    from yfinance import EquityQuery as Q
    q = Q("and", [
        Q("eq", ["region", "us"]),
        Q("btwn", ["intradayprice", p["min_price"], p["max_price"]]),
        Q("gt", ["percentchange", p["min_gain_pct"] * 100]),
        Q("gt", ["dayvolume", p["min_volume"]]),
    ])
    res = yf.screen(q, sortField="percentchange", sortAsc=False, size=50)
    out = []
    for r in (res or {}).get("quotes", []):
        try:
            out.append({"symbol": r["symbol"], "price": float(r["regularMarketPrice"]),
                        "change_pct": float(r.get("regularMarketChangePercent", 0)) / 100,
                        "volume": float(r.get("regularMarketVolume", 0)),
                        "day_high": float(r.get("regularMarketDayHigh") or r["regularMarketPrice"]),
                        "bid": float(r.get("bid") or 0), "ask": float(r.get("ask") or 0)})
        except (KeyError, TypeError, ValueError):
            continue
    return out


def measured_half_spread(g: dict) -> float | None:
    """Half of the bid/ask spread relative to the mid price, or None if the quote is unusable."""
    bid, ask = g.get("bid") or 0, g.get("ask") or 0
    if bid <= 0 or ask < bid:
        return None
    mid = (bid + ask) / 2
    half = (ask - bid) / 2 / mid
    return half if half < 0.10 else None   # >20 % spread = stale/garbage quote


def fetch_quote(symbol: str) -> dict:
    """Bid/ask from Yahoo for one symbol (used when the screener has no quote)."""
    import yfinance as yf
    info = yf.Ticker(symbol).info or {}
    return {"bid": float(info.get("bid") or 0), "ask": float(info.get("ask") or 0)}


def _pct(x: float) -> str:
    return f"{x:.0%}" if x >= 0.01 else f"{x:.1%}"


class PaperTest:
    """One paper-test variant. `section` picks the config block, which also
    prefixes its stored state, so several variants can run side by side."""

    def __init__(self, engine, screener=screen_gainers, section="papertest", quote=None):
        self.e = engine
        self.section = section
        self.p = engine.cfg.get(section) or {}
        self.screener = screener
        self.quote = quote            # fallback for bid/ask; None = no extra request
        self.k = self.p.get("state_key") or ("paper" if section == "papertest" else section)
        self.label = self.p.get("label", "[TEST]")
        self.quiet = bool(self.p.get("quiet"))

    @property
    def enabled(self) -> bool:
        return bool(self.p.get("enabled"))

    def _cost(self, spread_side: float | None = None) -> float:
        """Cost per side. `spread_side` = measured half-spread; None = config estimate."""
        if spread_side is None:
            spread_side = self.p.get("spread_pct", 0.01)
        return spread_side + self.p.get("fx_pct", 0.0015)


    def _eurusd(self) -> float:
        """USD za 1 EUR, aby pozice za 300 € byla opravdu 300 €."""
        try:
            rate = float(self.e.data.fx("EUR", "USD"))
            return rate if 0.5 < rate < 2.0 else 1.0
        except Exception as ex:  # noqa: BLE001
            log.warning("papertest fx failed: %s", ex)
            return 1.0

    def _open(self) -> dict:
        return self.e.state.get(f"{self.k}_open", {})

    def _close(self, sym: str, price: float, reason: str, now: float) -> None:
        open_ = self._open()
        pos = open_.pop(sym, None)
        if pos is None:              # už prodáno (ochrana proti dvojímu prodeji)
            return
        c = self._cost(pos.get("spread"))
        fx = pos.get("eurusd", 1.0)          # USD za 1 EUR při nákupu; staré pozice 1.0
        gross = pos["qty"] * (price - pos["entry"]) / fx
        net = pos["qty"] * (price * (1 - c) - pos["entry"] * (1 + c)) / fx
        trades = self.e.state.get(f"{self.k}_trades", [])
        trades.append({"sym": sym, "entry": pos["entry"], "exit": price, "qty": pos["qty"],
                       "gross": gross, "net": net, "reason": reason, "spread": pos.get("spread"),
                       "opened": pos["ts"], "closed": now})
        self.e.state.set(f"{self.k}_trades", trades[-1000:])
        self.e.state.set(f"{self.k}_open", open_)
        if not self.quiet:
            self.e.tg.send(f"{self.label} prodal by {sym} @ {price:.3f} ({reason}), "
                           f"{(price / pos['entry'] - 1):+.1%}, po nákladech {net:+.2f} €")

    def rules(self) -> str:
        p = self.p
        exit_ = (f"posuvný stop −{p['trail_pct']:.0%}" if p.get("trail_pct")
                 else f"cíl +{p['take_profit_pct']:.0%}")
        extra = []
        if p.get("pullback_pct"):
            extra.append(f"nákup po stažení −{p['pullback_pct']:.0%} od maxima")
        if p.get("entry_until_ny"):
            extra.append(f"nákupy do {p['entry_until_ny']} NY")
        if p.get("max_gain_pct"):
            extra.append(f"bez akcií nad +{p['max_gain_pct']:.0%}")
        return ", ".join([exit_, f"stop −{p['stop_loss_pct']:.0%}"] + extra)

    def run(self, now_ny: datetime | None = None) -> None:
        if not self.enabled:
            return
        now_ny = now_ny or datetime.now(tz=NY)
        now = now_ny.timestamp()
        close_t = now_ny.replace(hour=15, minute=50, second=0, microsecond=0)
        open_ = self._open()

        # exits from 5-minute bars since entry
        if open_:
            bars = self.e.data.intraday(list(open_))
            for sym, pos in list(open_.items()):
                b = bars.get(sym)
                if b is None or not len(b):
                    continue
                since = b[b.index >= pd.Timestamp(pos["ts"], unit="s", tz="UTC")]
                stop = pos["entry"] * (1 - self.p["stop_loss_pct"])
                trail = self.p.get("trail_pct")
                if trail:
                    # posuvný stop: −trail od nejvyššího bodu od nákupu (vrchol z předchozích svíček)
                    # vrchol se vždy počítá znovu od nákupu, svíčku po svíčce, aby se
                    # starší svíčky neporovnávaly s vrcholem, který přišel až po nich
                    peak, exit_px = pos["entry"], None
                    for _, bar in since.iterrows():
                        level = max(stop, peak * (1 - trail))
                        if float(bar["Low"]) <= level:
                            exit_px = level
                            break
                        peak = max(peak, float(bar["High"]))
                    if exit_px is not None:
                        why = "stop" if exit_px <= stop else "posuvný stop"
                        self._close(sym, exit_px, why, now)
                    elif now_ny >= close_t:
                        self._close(sym, float(b["Close"].iloc[-1]), "konec dne", now)
                    else:
                        # ulož vrchol do čerstvého stavu, ne do staré kopie
                        # (stará kopie by vrátila mezitím prodané pozice zpět)
                        cur = self._open()
                        if sym in cur:
                            cur[sym]["peak"] = peak
                            self.e.state.set(f"{self.k}_open", cur)
                    continue
                target = pos["entry"] * (1 + self.p["take_profit_pct"])
                hit_stop = len(since) and float(since["Low"].min()) <= stop
                hit_target = len(since) and float(since["High"].max()) >= target
                if hit_stop:
                    self._close(sym, stop, f"stop −{self.p['stop_loss_pct']:.0%}", now)
                elif hit_target:
                    self._close(sym, target, f"cíl +{self.p['take_profit_pct']:.0%}", now)
                elif now_ny >= close_t:
                    self._close(sym, float(b["Close"].iloc[-1]), "konec dne", now)

        # entries
        open_ = self._open()
        if now_ny >= close_t or len(open_) >= self.p["max_positions"]:
            return
        until = self.p.get("entry_until_ny")          # např. "11:30" = 17:30 u nás
        if until:
            hh, mm = map(int, until.split(":"))
            if (now_ny.hour, now_ny.minute) >= (hh, mm):
                return
        today = now_ny.date().isoformat()
        seen = self.e.state.get(f"{self.k}_seen", {})
        seen = {k: v for k, v in seen.items() if v == today}
        try:
            gainers = self.screener(self.p)
        except Exception as ex:  # screener is unofficial; never break the main bot
            log.warning("papertest screener failed: %s", ex)
            return
        self.e.state.set(f"{self.k}_last_scan", {"ts": now, "found": [g["symbol"] for g in gainers[:5]]})
        for g in gainers:
            if len(open_) >= self.p["max_positions"]:
                break
            sym = g["symbol"]
            if sym in open_ or sym in seen:
                continue
            # vlastní filtr varianty (výsledky hledání můžou být sdílené)
            if not (self.p["min_price"] <= g["price"] <= self.p["max_price"]
                    and g["change_pct"] >= self.p["min_gain_pct"]
                    and g.get("volume", 0) >= self.p["min_volume"]):
                continue
            if not self.e.ticker_for(sym, "us"):
                continue
            if self.p.get("max_gain_pct") and g["change_pct"] > self.p["max_gain_pct"]:
                continue
            pb = self.p.get("pullback_pct")
            if pb and g["price"] > g.get("day_high", g["price"]) * (1 - pb):
                continue
            eurusd = self._eurusd()
            qty = self.p["position_eur"] * eurusd / g["price"]
            spread = measured_half_spread(g)
            if spread is None and self.quote:
                try:
                    spread = measured_half_spread(self.quote(sym))
                except Exception as ex:  # noqa: BLE001
                    log.warning("quote %s failed: %s", sym, ex)
            cap = self.p.get("max_spread_pct")
            if spread is not None and cap and 2 * spread > cap:
                log.info("%s spread %.2f%% over cap, using estimate", sym, 200 * spread)
                spread = None
            open_[sym] = {"entry": g["price"], "qty": qty, "ts": now, "eurusd": eurusd,
                          "spread": spread}
            seen[sym] = today
            if not self.quiet:
                sp = open_[sym]["spread"]
                sp_txt = f"spread {2 * sp:.2%}" if sp is not None else "spread neznámý"
                self.e.tg.send(f"{self.label} koupil by {sym} @ {g['price']:.3f} "
                               f"(dnes {g['change_pct']:+.0%}, {sp_txt}), {self.rules()}")
        self.e.state.set(f"{self.k}_open", open_)
        self.e.state.set(f"{self.k}_seen", seen)

    def _unique_trades(self) -> list[dict]:
        """Obchody bez duplicit (stejný titul + stejný čas nákupu = jeden obchod).
        Odstraní fantomové prodeje, které vznikly chybou v posuvném stopu."""
        seen, out = set(), []
        for t in self.e.state.get(f"{self.k}_trades", []):
            key = (t["sym"], t["opened"])
            if key not in seen:
                seen.add(key)
                out.append(t)
        return out

    def summary(self) -> str:
        trades = self._unique_trades()
        open_ = self._open()
        if not trades and not open_:
            return f"{self.label} Zatím žádné testovací obchody."
        wins = [t for t in trades if t["net"] > 0]
        gross = sum(t["gross"] for t in trades)
        net = sum(t["net"] for t in trades)
        days = len({datetime.fromtimestamp(t["closed"], NY).date() for t in trades}) or 1
        measured = [t["spread"] for t in trades if t.get("spread") is not None]
        if measured:
            sp_line = (f"Spread změřený u {len(measured)} z {len(trades)} obchodů, "
                       f"průměr {2 * sum(measured) / len(measured):.2%}")
            if len(measured) < len(trades):
                sp_line += f", u zbytku odhad {_pct(2 * self.p.get('spread_pct', 0.01))}"
        else:
            sp_line = f"Spread zatím odhadem {_pct(2 * self.p.get('spread_pct', 0.01))} (bez měření)"
        lines = [f"{self.label} {self.p.get('name', 'Malé akcie')}: {self.rules()} (jen na papíře)",
                 f"{'ZISK' if net >= 0 else 'ZTRÁTA'}: {net:+.2f} € po všech nákladech",
                 f"Obchodů: {len(trades)} za {days} {_days_word(days)}, v zisku po nákladech {len(wins)}",
                 f"Před náklady: {gross:+.2f} €, náklady {gross - net:.2f} €",
                 sp_line,
                 f"Na pozici {self.p.get('position_eur', 0):.0f} €, max {self.p.get('max_positions', 0)} najednou"]
        by_reason = {}
        for t in trades:
            reason = t["reason"].split(" (vrchol")[0]   # staré záznamy měly vrchol v názvu
            r = by_reason.setdefault(reason, [0, 0.0])
            r[0] += 1
            r[1] += t["net"]
        lines += [f"- {k}: {n}× ({v:+.2f} €)" for k, (n, v) in by_reason.items()]
        if open_:
            lines.append("Otevřené: " + ", ".join(f"{s} @ {p['entry']:.3f}" for s, p in open_.items()))
        return "\n".join(lines)


def net_result(pt) -> float:
    return sum(t["net"] for t in pt._unique_trades())


def overview(tests: list) -> str:
    """Pořadí variant podle výsledku po nákladech, nejlepší nahoře."""
    if not tests:
        return ""
    ranked = sorted(tests, key=net_result, reverse=True)
    lines = ["Testy na papíře, výsledek po nákladech:"]
    for pt in ranked:
        n = net_result(pt)
        lines.append(f"{pt.label} {pt.p.get('name', '')}: {'zisk' if n >= 0 else 'ztráta'} {n:+.2f} €")
    return "\n".join(lines)


def _days_word(n: int) -> str:
    return "den" if n == 1 else "dny" if 2 <= n <= 4 else "dní"


def variants(engine, screener=screen_gainers, quote=None) -> list:
    """All configured paper-test variants (papertest, papertest_b, …)."""
    return [PaperTest(engine, screener, k, quote) for k in sorted(engine.cfg)
            if k.startswith("papertest") and (engine.cfg.get(k) or {}).get("enabled")]
