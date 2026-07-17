"""
check_setup.py — confirms your .env file is actually being found and loaded,
without ever printing the secret values themselves.

Run this FIRST whenever cli.py or server.py complains about missing
credentials — it's safe to run repeatedly and safe to paste its output
here, because it never shows the values, only whether each one is set.

Usage:
    python check_setup.py
"""

import os
from pathlib import Path
from dotenv import load_dotenv

HERE = Path(__file__).parent.resolve()
env_path = HERE / ".env"

print(f"This script's folder:      {HERE}")
print(f"Looking for .env at:       {env_path}")
print(f".env file exists here:     {env_path.exists()}")

if not env_path.exists():
    print()
    print("❌ No '.env' file sitting next to check_setup.py.")
    print("   Common causes:")
    print("   - You edited '.env.example' but never saved a copy named exactly '.env'")
    print("     (not '.env.txt', not 'env', not '.env.example' — exactly '.env')")
    print("   - VS Code is showing the file but it's in a different folder than this script")
    print(f"   - Fix: make sure a file named '.env' exists inside: {HERE}")
    raise SystemExit(1)

load_dotenv(dotenv_path=env_path)

required = ["DHAN_CLIENT_ID", "DHAN_PIN", "DHAN_TOTP_SECRET"]
optional = ["DHAN_API_KEY", "DHAN_API_SECRET"]

print()
all_ok = True
for key in required:
    val = os.getenv(key, "")
    present = bool(val.strip())
    all_ok = all_ok and present
    print(f"  {key:<20} {'✅ set' if present else '❌ MISSING or blank'}")

for key in optional:
    val = os.getenv(key, "")
    present = bool(val.strip())
    print(f"  {key:<20} {'✅ set' if present else '(optional — not set)'}")

print()
if all_ok:
    print("✅ .env is loading correctly with all required values present.")
else:
    print("❌ .env was found but one or more required Dhan values are still missing.")
    print("   Open .env and check for: typos in the variable name (must match exactly,")
    print("   e.g. DHAN_PIN not DHAN_Pin), stray quotes around the value, or the line")
    print("   being commented out with a leading '#'. Save the file, then re-run this.")

# ── Database connectivity check ─────────────────────────────────────────────
print()
print("Checking database connection...")
db_backend = os.getenv("DB_BACKEND", "sqlite").strip().lower()
print(f"  DB_BACKEND = {db_backend}")

try:
    import db as _db
    _db.init_db()
    if db_backend == "mysql":
        print(f"  ✅ Connected to MySQL at {os.getenv('DB_HOST')}:{os.getenv('DB_PORT')}, "
              f"database '{os.getenv('DB_NAME')}' — tables ready.")
    else:
        print(f"  ✅ SQLite ready at {_db.SQLITE_PATH}")
except ModuleNotFoundError as e:
    print(f"  ❌ Missing driver: {e}")
    print("     Run: pip install -r requirements.txt")
except Exception as e:
    print(f"  ❌ Could not connect: {e}")
    if db_backend == "mysql":
        print("     Common causes: MySQL server not running, wrong DB_PASSWORD, the")
        print("     database/user don't exist yet (see MYSQL_SETUP.md), or MySQL isn't")
        print("     listening on DB_PORT. This does NOT print your password.")

print()
if all_ok:
    print("Next step: python cli.py --test")
