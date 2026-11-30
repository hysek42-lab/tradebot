"""Historical backtest of the bot's strategies.

Run on GitHub Actions (needs internet for Yahoo data):
    python -m tradebot.backtest

Writes results/backtest.md and sends a short summary to Telegram.

Approximations (honest list, also printed in the report):
- Active strategies use DAILY bars (~2 years). Entry is assumed at the trigger
  price during the day (breakout level or +spike %, or the open if it gapped
  above). Stops fill at the stop price, or at the open on a gap below.
  When a stop and the trigger fall on the same day, the worse case is assumed.
- The dip strategy uses 5-minute bars, which Yahoo only keeps for ~60 days.
- Costs per side: 0.20 % for USD stocks (0.15 % FX conversion + spread),
  0.05 % for EUR stocks (spread only). No slippage beyond that.
- Each strategy is simulated on its own share of the account.
"""
import math
import os
from dataclasses import dataclass, field
from pathlib import Path

import pandas as pd

from . import strategies
from .config import ROOT
from .indicators import atr as atr_fn
from .risk import size_active

COST = {"USD": 0.002, "EUR": 0.0005}


@dataclass
class Result:
    name: str
    start_capital: float
    equity: pd.Series
    trades: list = field(default_factory=list)   # dicts: sym, entry, exit, pnl, reason
    open_positions: list = field(default_factory=list)
    period: str = ""

    def stats(self) -> dict:
        eq = self.equity.dropna()
        if eq.empty:
            return {}
        end = float(eq.iloc[-1])
        peak = eq.cummax()
        dd = float((eq / peak - 1).min())
        closed = [t for t in self.trades if t.get("pnl") is not None]
        wins = [t for t in closed if t["pnl"] > 0]
        losses = [t for t in closed if t["pnl"] <= 0]
        return {
            "return": end / self.start_capital - 1,
            "max_dd": dd,
            "trades": len(closed),
            "win_rate": len(wins) / len(closed) if closed else 0.0,
            "avg_win": sum(t["pnl"] for t in wins) / len(wins) if wins else 0.0,
            "avg_loss": sum(t["pnl"] for t in losses) / len(losses) if losses else 0.0,
            "end": end,
            "open": len(self.open_positions),
        }


# ------------------------------------------------------------------ active
def bt_active(name: str, cfg: dict, dfs: dict[str, pd.DataFrame], capital: float,
              cost: float) -> Result:
    a, r = cfg["active"], cfg["risk"]
    dates = sorted(set().union(*[set(df.index) for df in dfs.values()])) if dfs else []
    pos_idx = {s: {d: i for i, d in enumerate(df.index)} for s, df in dfs.items()}
    atrs = {s: atr_fn(df, a["atr_days"]) for s, df in dfs.items()}
    cash, positions, trades, curve = capital, {}, [], {}
    warmup = max(a["trend_sma_days"] + 10, 75)

    def close_pos(sym, px, d, reason):
        nonlocal cash
        p = positions.pop(sym)
        cash += p["qty"] * px * (1 - cost)
        pnl = p["qty"] * (px * (1 - cost) - p["entry"] * (1 + cost))
        trades.append({"sym": sym, "entry": p["entry"], "exit": px, "pnl": pnl,
                       "reason": reason, "kind": p["kind"], "opened": p["d0"], "closed": d})

    for d in dates:
        # exits first
        for sym in list(positions):
            df, i = dfs[sym], pos_idx[sym].get(d)
            if i is None:
                continue
            bar, p = df.iloc[i], positions[sym]
            if bar["Open"] <= p["stop"]:
                close_pos(sym, float(bar["Open"]), d, "stop (gap)")
                continue
            if bar["Low"] <= p["stop"]:
                close_pos(sym, p["stop"], d, "stop")
                continue
            p["highest"] = max(p["highest"], float(bar["High"]))
            p["stop"] = max(p["stop"], p["highest"] - a["trail_atr_mult"] * p["atr"])
            p["days"] += 1
            if p["days"] >= a["max_hold_days"]:
                close_pos(sym, float(bar["Close"]), d, "max. držení")

        # entries
        if len(positions) < r["max_positions"]:
            equity = cash + sum(p["qty"] * float(dfs[s].iloc[pos_idx[s][d] - 1]["Close"])
                                if pos_idx[s].get(d) else p["qty"] * p["entry"]
                                for s, p in positions.items())
            cands = []
            for sym, df in dfs.items():
                i = pos_idx[sym].get(d)
                if sym in positions or i is None or i < warmup:
                    continue
                hist, bar = df.iloc[max(0, i - 260):i], df.iloc[i]
                level = float(hist["High"].iloc[-a["breakout_lookback_days"]:].max())
                prev = float(hist["Close"].iloc[-1])
                triggers = []
                if bar["High"] > level:
                    triggers.append(max(float(bar["Open"]), level * 1.001))
                spike = a.get("spike_min_gain_pct")
                if spike and bar["High"] >= prev * (1 + spike):
                    triggers.append(max(float(bar["Open"]), prev * (1 + spike)))
                for px in triggers:
                    cs = strategies.active_candidates({sym: hist}, {sym: px}, cfg)
                    if cs:
                        cands.append((cs[0], bar))
                        break
            cands.sort(key=lambda cb: cb[0].score, reverse=True)
            for c, bar in cands[: r["max_positions"] - len(positions)]:
                available = min(equity * r["max_position_pct"], cash)
                qty = size_active(equity, available, c.price, c.stop, 1.0, cfg)
                if qty <= 0:
                    continue
                cash -= qty * c.price * (1 + cost)
                positions[c.symbol] = {"qty": qty, "entry": c.price, "stop": c.stop,
                                       "highest": c.price, "atr": c.atr, "days": 0,
                                       "kind": c.kind, "d0": d}
                if bar["Close"] <= c.stop or bar["Low"] <= c.stop and bar["Close"] < c.price:
                    close_pos(c.symbol, c.stop, d, "stop (týž den)")

        curve[d] = cash + sum(p["qty"] * float(dfs[s].iloc[pos_idx[s][d]]["Close"])
                              if pos_idx[s].get(d) is not None else p["qty"] * p["entry"]
                              for s, p in positions.items())

    eq = pd.Series(curve).sort_index()
    open_pos = [{"sym": s, **p} for s, p in positions.items()]
    period = f"{dates[warmup].date()} – {dates[-1].date()}" if len(dates) > warmup else ""
    return Result(name, capital, eq, trades, open_pos, period)


# --------------------------------------------------------------------- dip
def bt_dip(name: str, cfg: dict, bars: dict[str, pd.DataFrame], capital: float,
           cost_of: dict[str, float]) -> Result:
    d = cfg["dip"]
    per_pos = capital / d["max_positions"]
    window = f"{d.get('window_minutes', 30)}min"
    cooldown = pd.Timedelta(hours=d.get("cooldown_hours", 24))
    events = sorted(set().union(*[set(b.index) for b in bars.values()])) if bars else []
    idx = {s: {t: i for i, t in enumerate(b.index)} for s, b in bars.items()}
    cash, positions, trades, curve, cool = capital, {}, [], {}, {}
    last_px = {}

    for t in events:
        for sym, b in bars.items():
            i = idx[sym].get(t)
            if i is None:
                continue
            bar = b.iloc[i]
            last_px[sym] = float(bar["Close"])
            cost = cost_of[sym]
            if sym in positions:
                p = positions[sym]
                if bar["High"] >= p["target"]:
                    px = p["target"]
                    cash += p["qty"] * px * (1 - cost)
                    trades.append({"sym": sym, "entry": p["entry"], "exit": px,
                                   "pnl": p["qty"] * (px * (1 - cost) - p["entry"] * (1 + cost)),
                                   "reason": "cíl", "kind": "dip", "opened": p["t0"], "closed": t})
                    del positions[sym]
                    cool[sym] = t
                continue
            if len(positions) >= d["max_positions"] or t - cool.get(sym, pd.Timestamp(0, tz=t.tz)) < cooldown:
                continue
            # highest price in the window, same session only
            seg = b.iloc[max(0, i - 12):i + 1]
            seg = seg[(seg.index > t - pd.Timedelta(window)) & (seg.index.date == t.date())]
            hi = float(seg["High"].max())
            px = float(bar["Close"])
            if px >= d.get("min_price", 5) and px <= hi * (1 - d["min_drop_pct"]):
                qty = math.floor(min(per_pos, cash) / (px * (1 + cost)) * 100) / 100
                if qty * px < 10:
                    continue
                cash -= qty * px * (1 + cost)
                positions[sym] = {"qty": qty, "entry": px, "target": px * (1 + d["take_profit_pct"]),
                                  "t0": t}
        curve[t] = cash + sum(p["qty"] * last_px.get(s, p["entry"]) for s, p in positions.items())

    eq = pd.Series(curve)
    open_pos = [{"sym": s, "entry": p["entry"], "last": last_px.get(s, p["entry"]),
                 "unrealized": p["qty"] * (last_px.get(s, p["entry"]) - p["entry"])}
                for s, p in positions.items()]
    period = f"{events[0].date()} – {events[-1].date()}" if events else ""
    return Result(name, capital, eq, trades, open_pos, period)


# ------------------------------------------------------------------- data
def download(symbols, period, interval):
    import yfinance as yf
    out = {}
    if not symbols:
        return out
    raw = yf.download(symbols, period=period, interval=interval, auto_adjust=True,
                      group_by="ticker", progress=False, threads=True)
    for s in symbols:
        try:
            df = raw[s] if len(symbols) > 1 else raw
            if isinstance(df.columns, pd.MultiIndex):
                df = df.droplevel(0, axis=1)
            df = df.dropna(subset=["Close"])
            if len(df) > 20:
                out[s] = df
        except KeyError:
            pass
    return out


def buy_and_hold(df: pd.DataFrame, start, end) -> float:
    s = df["Close"].loc[(df.index >= start) & (df.index <= end)]
    return float(s.iloc[-1] / s.iloc[0] - 1) if len(s) > 1 else float("nan")


# ----------------------------------------------------------------- report
def fmt_result(r: Result) -> list[str]:
    s = r.stats()
    if not s:
        return [f"### {r.name}", "Žádná data."]
    lines = [f"### {r.name}",
             f"Období: {r.period}",
             f"- Výsledek: **{s['return']:+.1%}** (z {r.start_capital:.0f} na {s['end']:.0f} €)",
             f"- Největší propad: {s['max_dd']:.1%}",
             f"- Uzavřené obchody: {s['trades']}, úspěšnost {s['win_rate']:.0%}",
             f"- Průměrný zisk / ztráta: {s['avg_win']:+.1f} € / {s['avg_loss']:+.1f} €"]
    if r.open_positions:
        lines.append(f"- Otevřené na konci: {len(r.open_positions)}")
        for p in r.open_positions:
            if "unrealized" in p:
                lines.append(f"  - {p['sym']}: nákup {p['entry']:.2f}, teď {p['last']:.2f} "
                             f"({p['unrealized']:+.1f} €)")
    if r.trades:
        by_kind = {}
        for t in r.trades:
            k = by_kind.setdefault(t["kind"], [0, 0.0])
            k[0] += 1
            k[1] += t["pnl"]
        lines.append("- Podle typu: " + ", ".join(f"{k} {n}× ({p:+.0f} €)" for k, (n, p) in by_kind.items()))
        worst = sorted(r.trades, key=lambda t: t["pnl"])[:3]
        best = sorted(r.trades, key=lambda t: t["pnl"], reverse=True)[:3]
        lines.append("- Nejlepší: " + ", ".join(f"{t['sym']} {t['pnl']:+.0f} €" for t in best))
        lines.append("- Nejhorší: " + ", ".join(f"{t['sym']} {t['pnl']:+.0f} €" for t in worst))
    return lines


def run(config_names=("config-aggressive.yaml", "config.yaml"), capital=5000.0):
    import yaml
    out = ["# Backtest obchodního bota", "",
           "Simulace na historických datech z Yahoo Finance. Viz omezení na konci.", ""]
    cache_daily, cache_5m = {}, {}

    def daily(syms):
        miss = [s for s in syms if s not in cache_daily]
        cache_daily.update(download(miss, "2y", "1d"))
        return {s: cache_daily[s] for s in syms if s in cache_daily}

    def intraday(syms):
        miss = [s for s in syms if s not in cache_5m]
        cache_5m.update(download(miss, "60d", "5m"))
        return {s: cache_5m[s] for s in syms if s in cache_5m}

    bench = daily(["SPY", "EXS1.DE"])
    summary = []
    for name in config_names:
        cfg = yaml.safe_load((ROOT / name).read_text())
        cfg["risk"]["min_order_value"] = 10
        alloc = cfg["allocation"]
        out += [f"## {name}", ""]
        for mname, m in (cfg.get("markets") or {}).items():
            if not m.get("enabled", True):
                continue
            mcfg = {**cfg, "active": {**cfg["active"], **(m.get("overrides") or {})}}
            dfs = daily(m.get("universe", []))
            res = bt_active(f"Aktivní strategie {mname.upper()} ({alloc['active_pct']:.0%} účtu)",
                            mcfg, dfs, capital * alloc["active_pct"], COST.get(m["currency"], 0.002))
            out += fmt_result(res)
            if res.period and mname == "us" and "SPY" in bench:
                b = buy_and_hold(bench["SPY"], res.equity.index[0], res.equity.index[-1])
                out.append(f"- Srovnání: S&P 500 (SPY) za stejné období {b:+.1%}")
            if res.period and mname == "eu" and "EXS1.DE" in bench:
                b = buy_and_hold(bench["EXS1.DE"], res.equity.index[0], res.equity.index[-1])
                out.append(f"- Srovnání: DAX (EXS1.DE) za stejné období {b:+.1%}")
            out.append("")
            s = res.stats()
            if s:
                summary.append(f"{name.split('.')[0]} aktivní {mname.upper()}: {s['return']:+.1%}, "
                               f"{s['trades']} obchodů, propad {s['max_dd']:.0%}")
        d = cfg.get("dip") or {}
        if d.get("enabled"):
            bars, cost_of = {}, {}
            for mname, syms in (d.get("universe") or {}).items():
                ccy = (cfg["markets"].get(mname) or {}).get("currency", "USD")
                got = intraday(syms)
                bars.update(got)
                cost_of.update({s: COST.get(ccy, 0.002) for s in got})
            res = bt_dip(f"Poklesová strategie ({alloc.get('dip_pct', 0):.0%} účtu, posledních ~60 dní)",
                         cfg, bars, capital * alloc.get("dip_pct", 0), cost_of)
            out += fmt_result(res)
            if res.period and "SPY" in bench:
                eq = res.equity
                b = buy_and_hold(bench["SPY"], eq.index[0].tz_localize(None).normalize(),
                                 eq.index[-1].tz_localize(None))
                out.append(f"- Srovnání: S&P 500 (SPY) za stejné období {b:+.1%}")
            out.append("")
            s = res.stats()
            if s:
                summary.append(f"{name.split('.')[0]} poklesy: {s['return']:+.1%}, {s['trades']} obchodů, "
                               f"otevřených {s['open']}")
    out += ["## Omezení simulace", "",
            "- Aktivní strategie: denní data, vstup za cenu spouštěče během dne, stop za cenu stopu "
            "(při mezeře za otevírací cenu). Skutečné plnění může být horší.",
            "- Poklesová strategie: 5minutová data jen za ~60 dní (víc Yahoo nedává).",
            "- Náklady na stranu: 0,20 % u USD akcií, 0,05 % u EUR akcií.",
            "- Minulost nezaručuje budoucnost; seznam akcií je vybraný dnes (zkreslení přeživších).", ""]
    report = "\n".join(out)
    return report, summary


def main():
    report, summary = run()
    path = ROOT / "results" / "backtest.md"
    path.parent.mkdir(exist_ok=True)
    path.write_text(report)
    print(report)
    token, chat = os.environ.get("TELEGRAM_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if token and chat:
        import requests
        text = "Backtest hotový:\n" + "\n".join(summary) + "\n\nCelý report: results/backtest.md na GitHubu"
        requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                      json={"chat_id": chat, "text": text}, timeout=10)


if __name__ == "__main__":
    main()
