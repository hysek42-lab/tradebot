"""Entry point: `python -m tradebot.main` (runs forever) or `--once` (single cycle)."""
import argparse
import logging
import time
import traceback
from logging.handlers import RotatingFileHandler

from .config import load_config
from .data import MarketData
from .engine import Engine
from .notify import Telegram
from .state import State
from .t212 import T212Client


def build(cfg) -> Engine:
    client = T212Client(cfg["environment"], cfg["api_key"], cfg["api_secret"])
    state = State(cfg["data_dir"] / "bot.sqlite")
    tg = Telegram(cfg["telegram_token"], cfg["telegram_chat_id"], state)
    return Engine(cfg, client, MarketData(), state, tg)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", help="run one cycle and exit")
    args = ap.parse_args()

    cfg = load_config()
    handlers = [logging.StreamHandler(),
                RotatingFileHandler(cfg["data_dir"] / "bot.log", maxBytes=2_000_000, backupCount=5)]
    logging.basicConfig(level=logging.INFO, handlers=handlers,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    log = logging.getLogger("tradebot")

    engine = build(cfg)
    if args.once:  # GitHub Actions mode: one cycle per scheduled run
        try:
            engine.cycle()
        except Exception as e:
            log.error("cycle failed: %s\n%s", e, traceback.format_exc())
            fails = engine.state.get("fail_streak", 0) + 1
            engine.state.set("fail_streak", fails)
            # broker outages (5xx) are usually short: alert only if they last ~15 min
            transient = getattr(e, "status", 0) >= 500
            last = engine.state.get("last_error_ts", 0)
            if (not transient or fails >= 3) and time.time() - last > 1800:
                note = f" (už {fails}× po sobě)" if transient else ""
                engine.tg.send(f"Chyba v cyklu{note}: {e}")
                engine.state.set("last_error_ts", time.time())
            raise
        if engine.state.get("fail_streak", 0) >= 3:
            engine.tg.send("Bot zase běží, spojení s Trading 212 je obnovené.")
        engine.state.set("fail_streak", 0)
        return

    engine.tg.send(f"Bot spuštěn ({cfg['environment']}{', dry run' if cfg.get('dry_run') else ''}).")
    next_cycle, last_error_msg = 0.0, 0.0
    while True:
        try:
            now = time.time()
            if now >= next_cycle:
                engine.cycle()
                open_ = any(engine.market_open(m) for m in engine.markets())
                next_cycle = now + (300 if open_ else 900)
            else:
                engine.handle_commands()
        except Exception as e:  # keep running; report at most once per 30 min
            log.error("cycle failed: %s\n%s", e, traceback.format_exc())
            if time.time() - last_error_msg > 1800:
                engine.tg.send(f"Chyba v cyklu: {e}")
                last_error_msg = time.time()
            next_cycle = time.time() + 300
        time.sleep(30)


if __name__ == "__main__":
    main()
