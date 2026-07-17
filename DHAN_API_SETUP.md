# Generating your DhanHQ API credentials

> ⚠️ **Never paste your API Key, API Secret, TOTP secret, or PIN into this
> chat (or any chat) to "check" them.** Anything typed here is stored in
> conversation history. If you ever do paste one by accident, treat it as
> compromised and regenerate it in Dhan's UI immediately — these values only
> belong in your local `.env` file, which you should also never paste here.

You're on the right screen: **web.dhan.co → Profile icon → DhanHQ Trading APIs**,
with the toggle set to **API Key** mode (not the 24h "Access Token" mode —
API Key mode is the one that lets this project auto-refresh itself daily
instead of you copy-pasting a token every day).

## 0. Access Token vs API Key — pick API Key

Dhan's page has a toggle between two completely different auth modes:

| | Access Token mode | API Key mode |
|---|---|---|
| What it gives you | A single token, valid 24h | A long-lived (~1yr) API Key + Secret |
| How you refresh it | Manually, copy-paste, every day | Automatically, via PIN + TOTP — no manual step |
| Works with this project? | ❌ No | ✅ Yes |

**Make sure the toggle is on "API Key" before generating anything.** If you
already generated a Key/Secret while on this mode, you're set — skip to
step 1 below. If you're not sure which mode you were on when you generated
it, it's fine to regenerate under API Key mode to be certain.

## 1. Generate the API Key

Under "Generate Access Token / API Key":

- **Application Name** — any label, e.g. `NiftyAgent`
- **Redirect URL** — required by the form even though this project never
  uses it (we don't do the browser OAuth flow). Enter a placeholder:
  `http://127.0.0.1:5000/dhan/callback`
- **Postback URL** — leave blank (only relevant if you want Dhan to POST
  order updates to your own server)
- Click **Generate API Key**

Dhan shows an **API Key** and **API Secret**. Copy both now — the secret is
often only shown once.

## 2. Set up TOTP

Scroll to **Optional Settings → Set-up TOTP / Add TOTP**, then click it.

A popup/panel opens with a QR code. **Right next to or below the QR code**
there is almost always a small line of text like *"Can't scan the QR code?
Enter this code manually"* followed by a **16–32 character code** made of
letters and numbers (e.g. `JBSWY3DPEHPK3PXP`). That text string — not the
QR image — is your `DHAN_TOTP_SECRET`.

- If you don't see that text under the QR, look for a "Copy" icon next to
  the QR, or try widening the browser window / zooming out — this kind of
  text is easy to miss on a narrow screen.
- If you've *already* scanned the QR into an authenticator app (Google
  Authenticator, Authy, etc.) and closed the popup without copying the
  text, you generally can't get the same secret back from Dhan's UI a
  second time — you'd need to click "Add TOTP" again / regenerate it,
  which usually invalidates the old one.
- This code is different from your normal Dhan login 2FA — it's specific
  to this API app you just registered.

**How to know this step is actually done:** after entering/confirming the
TOTP setup, Dhan's page will normally show a green "Enabled" / checkmark
status next to "Set-up TOTP" instead of the "Add TOTP" button. If it still
says "Add TOTP", it hasn't been saved yet.

If you're stuck on what the popup shows, share a screenshot of it (blur/crop
the QR code and secret text out first!) and I'll tell you exactly where to
click.


## 3. Get your Client ID

Left sidebar → **Profile & Account Details** → copy your Client ID.

## 4. Fill in `.env`

| Where you got it | `.env` field |
|---|---|
| Step 3 | `DHAN_CLIENT_ID` |
| Step 1 | `DHAN_API_KEY` |
| Step 1 | `DHAN_API_SECRET` |
| Your 6-digit login PIN (from account creation) | `DHAN_PIN` |
| Step 2 (base32 text, not the QR image) | `DHAN_TOTP_SECRET` |

Leave `PAPER_TRADING=true` for now.

## 5. Verify it actually works

```bash
python cli.py --test
```

This logs in using everything above and prints live NIFTY LTP, India VIX,
nearest expiry, and the option chain — no orders, no loop. If login fails,
the error message will tell you which of PIN / TOTP secret / API key is
being rejected.

## 6. About "Data APIs not Subscribed" — you don't need to pay for this

Dhan separates two things that look like one "API access" setting but
aren't:

- **Trading APIs** (orders, positions) — free, what you set up in steps 1–5
- **Data APIs** (live quotes, option chain via Dhan directly) — a
  **separate, often paid**, subscription

**This project no longer needs Data APIs.** By default (`DATA_SOURCE=free`
in `.env`) it gets NIFTY/VIX prices from Yahoo Finance (free, public) and
resolves option contracts' security IDs from Dhan's own free, unauthenticated
scrip-master CSV — no subscription required. Orders still place for real
through Dhan, same as before.

Trade-offs of free mode, worth knowing:
- Price is Yahoo's feed, which can lag a paid broker terminal by a minute
  or so — same caveat as the very first version of this project.
- There's no live *option premium* feed, so paper-mode P&L uses a rough
  intrinsic+extrinsic estimate (`estimate_premium()` in `engine.py`) rather
  than a real quoted price. Live (real-money) trades don't use this estimate
  for anything that matters — after a real order fills, the script pulls
  your actual average fill price and live unrealized P&L back from Dhan's
  own free `/positions` endpoint, so real P&L tracking is accurate even
  without the live feed.

If you ever do subscribe to Data APIs later, set `DATA_SOURCE=dhan` in
`.env` to switch to Dhan's own live feed and option chain instead.

## Checklist — how to know every step is actually done

- [ ] **API Key generated** — you have an API Key + API Secret copied somewhere safe (Dhan doesn't reliably let you re-view the secret later)
- [ ] **TOTP enabled** — the "Set-up TOTP" row shows Enabled/a checkmark, not the "Add TOTP" button, *and* you copied the manual-entry text code (not just scanned the QR)
- [ ] **Client ID copied** — from Profile & Account Details
- [ ] **PIN known** — your 6-digit Dhan login PIN
- [x] **`.env` filled in and loading** — confirmed via `check_setup.py`: all five required/optional values show ✅ set
- [ ] **`python cli.py --test` runs and prints real numbers** — this is the actual proof everything above is correct. In free mode (default) you should see a real NIFTY LTP, VIX, a nearest expiry date, and a resolved ATM CE contract with a security_id. If it errors, the message tells you which value is wrong.

The `--test` run is the real completion signal — everything before it is just gathering the pieces.



Order placement/modification/cancellation on Dhan requires **static IP
whitelisting** on your account — a separate setting from all of the above
(ask Dhan support or check the API docs for the current location of this
setting). Paper mode works fine without it; only real (`PAPER_TRADING=false`)
orders need it.
