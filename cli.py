"""
cli.py — headless runner for the Dhan trading engine (no dashboard).

Use this if you just want it running in a terminal / systemd service with no
browser involved. For the live dashboard, run `python server.py` instead —
both drive the exact same engine.py, so there's only ever one real agent.

Usage:
    python cli.py            # run continuously until Ctrl+C
    python cli.py --test     # one-off connectivity check, no orders, no loop
"""

import sys
import time

from engine import (
    DhanAgentEngine, market_status, fetch_nifty_ltp, fetch_india_vix,
    get_nearest_expiry, get_option_chain, resolve_leg, DATA_SOURCE, log,
)


def self_test():
    log.info(f"Data source: {DATA_SOURCE}")
    log.info("Running a single self-test cycle (no orders, no loop)...")
    log.info(f"Market status: {market_status()}")
    px = fetch_nifty_ltp()
    log.info(f"NIFTY LTP: {px}")
    vix = fetch_india_vix()
    log.info(f"India VIX: {vix} (verify DHAN_VIX_SECURITY_ID in .env if this is None and DATA_SOURCE=dhan)")
    exp = get_nearest_expiry()
    log.info(f"Nearest expiry: {exp}")
    if not exp:
        return
    if DATA_SOURCE == "dhan":
        chain = get_option_chain(exp)
        log.info(f"Option chain fetched: {'yes' if chain else 'no'}")
    elif px:
        atm = round(px / 100) * 100
        leg = resolve_leg(atm, "CE", expiry_date=None)
        log.info(f"Resolved ATM ({atm}) CE via free scrip master: {leg}")


def main():
    engine = DhanAgentEngine()
    engine.start()
    log.info("Engine running headless. Ctrl+C to stop.")
    try:
        while True:
            time.sleep(5)
    except KeyboardInterrupt:
        engine.stop()
        log.info("Stopped.")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--test":
        self_test()
    else:
        main()
