"""
server.py — the one thing you run.

Starts the real Dhan trading engine (engine.py) in the background and serves
a local dashboard at http://localhost:PORT that reads/controls that exact
same engine. There is no separate "artifact" anymore: the page you look at
and the process placing orders are the same Python program, so an entry
shown on screen is, by construction, the entry that happened (or would have
happened, in paper mode) on Dhan.

Run:
    python server.py

Then open http://localhost:8765 (or the port set in .env) in your normal
browser. Leave the terminal running — closing it stops the agent.
"""

import os
from flask import Flask, jsonify, request, send_from_directory
from dotenv import load_dotenv

from engine import DhanAgentEngine, THRESHOLDS, log
import db

load_dotenv()

PORT = int(os.getenv("DASHBOARD_PORT", "8765"))
STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")

app = Flask(__name__, static_folder=STATIC_DIR, static_url_path="/static")
engine = DhanAgentEngine()


@app.route("/")
def index():
    return send_from_directory(STATIC_DIR, "dashboard.html")


@app.route("/api/state")
def api_state():
    return jsonify(engine.get_state())


@app.route("/api/start", methods=["POST"])
def api_start():
    engine.start()
    return jsonify({"ok": True, "running": engine.running})


@app.route("/api/stop", methods=["POST"])
def api_stop():
    engine.stop()
    return jsonify({"ok": True, "running": engine.running})


@app.route("/api/mode", methods=["POST"])
def api_mode():
    mode = (request.json or {}).get("mode", "")
    ok = engine.set_mode(mode)
    if not ok:
        return jsonify({"ok": False, "error": f"mode must be one of {list(THRESHOLDS)}"}), 400
    return jsonify({"ok": True, "mode": engine.mode})


@app.route("/api/trades")
def api_trades():
    limit = int(request.args.get("limit", 200))
    return jsonify(db.get_recent_trades(limit))


@app.route("/api/signals")
def api_signals():
    limit = int(request.args.get("limit", 300))
    return jsonify(db.get_recent_signals(limit))


@app.route("/api/pnl-check")
def api_pnl_check():
    """Cross-check: sums realized P&L independently from the DB and compares
    against the engine's in-memory running total — these should always match."""
    db_total = db.get_today_realized()
    engine_total = engine.get_state().get("realized_today", 0)
    return jsonify({"db_total": db_total, "engine_total": engine_total,
                     "match": abs(db_total - engine_total) < 0.01})


if __name__ == "__main__":
    log.info(f"Dashboard starting at http://localhost:{PORT} — this process IS the trading agent.")
    log.info("The agent does not start trading until you click Start Agent on the page (or POST /api/start).")
    app.run(host="127.0.0.1", port=PORT, debug=False, use_reloader=False)
