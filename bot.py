"""
BTC Paper Trading Agent (virtual money only - no real trades).

Runs every 15 minutes on GitHub Actions:
  1. Gets BTC/INR 1-hour candles from CoinDCX public market data
  2. Applies the strategy rules (trend up + small dip = buy)
  3. Manages the open virtual trade (stop-loss / target)
  4. Sends every trade with its reason to Telegram
  5. Saves state in state.json and every closed trade in trades.csv
"""

import csv
import json
import os
import sys
import time
from datetime import datetime, timezone, timedelta

import requests

# ------------------------------------------------------------------
# Rules (decided in chat)
# ------------------------------------------------------------------
START_CAPITAL = 5000.0      # virtual Rs
STOP_LOSS_RS = 250.0        # close trade when net loss reaches this
TARGET_RS = 500.0           # close trade when net profit reaches this
FEE_RATE = 0.005            # assumed exchange fee per side (0.5%) - adjust if needed
TDS_RATE = 0.01             # 1% TDS on every sell value
COOLDOWN_HOURS = 2          # wait after a trade closes before a new entry

# Strategy C: trend up + small dip
EMA_FAST = 50
EMA_SLOW = 200
RSI_PERIOD = 14
RSI_BUY_BELOW = 40          # "dip" = RSI below this while trend is up

STATE_FILE = "state.json"
TRADES_FILE = "trades.csv"
IST = timezone(timedelta(hours=5, minutes=30))

TG_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TG_CHAT = os.environ.get("TELEGRAM_CHAT_ID", "").strip()


# ------------------------------------------------------------------
# Helpers
# ------------------------------------------------------------------
def now_ist():
    return datetime.now(IST)


def fmt_rs(x):
    sign = "-" if x < 0 else ""
    return f"{sign}Rs {abs(x):,.2f}"


def send_telegram(text):
    if not TG_TOKEN or not TG_CHAT:
        print("Telegram not configured. Message was:\n" + text)
        return False
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
            json={"chat_id": TG_CHAT, "text": text},
            timeout=20,
        )
        if r.status_code != 200:
            print("Telegram error:", r.status_code, r.text[:200])
            return False
        return True
    except Exception as e:  # never crash the run because of Telegram
        print("Telegram exception:", e)
        return False


def get_candles():
    """Return list of (time_ms, open, high, low, close) for BTC/INR 1h, oldest first."""
    url = "https://public.coindcx.com/market_data/candles"
    params = {"pair": "I-BTC_INR", "interval": "1h", "limit": 300}
    last_err = None
    for attempt in range(3):
        try:
            r = requests.get(url, params=params, timeout=20)
            r.raise_for_status()
            data = r.json()
            if isinstance(data, list) and len(data) > 0:
                rows = [
                    (int(c["time"]), float(c["open"]), float(c["high"]),
                     float(c["low"]), float(c["close"]))
                    for c in data
                ]
                rows.sort(key=lambda x: x[0])
                return rows
            last_err = f"empty response: {str(data)[:200]}"
        except Exception as e:
            last_err = str(e)
        time.sleep(3)
    raise RuntimeError(f"Could not get candles from CoinDCX: {last_err}")


def ema(values, period):
    """Standard EMA, seeded with the simple average of the first `period` values."""
    k = 2 / (period + 1)
    out = [None] * (period - 1)
    e = sum(values[:period]) / period
    out.append(e)
    for v in values[period:]:
        e = v * k + e * (1 - k)
        out.append(e)
    return out


def rsi(values, period=14):
    if len(values) <= period:
        return None
    gains, losses = 0.0, 0.0
    for i in range(1, period + 1):
        d = values[i] - values[i - 1]
        gains += max(d, 0)
        losses += max(-d, 0)
    avg_g, avg_l = gains / period, losses / period
    for i in range(period + 1, len(values)):
        d = values[i] - values[i - 1]
        avg_g = (avg_g * (period - 1) + max(d, 0)) / period
        avg_l = (avg_l * (period - 1) + max(-d, 0)) / period
    if avg_l == 0:
        return 100.0
    rs = avg_g / avg_l
    return 100 - 100 / (1 + rs)


def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE) as f:
            return json.load(f)
    return {
        "cash": START_CAPITAL,
        "tds_withheld": 0.0,
        "position": None,
        "last_exit_time": None,
        "trades_closed": 0,
        "wins": 0,
        "losses": 0,
        "started": now_ist().isoformat(),
        "welcome_ok": False,
    }


def save_state(state):
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2)


def append_trade(row):
    new_file = not os.path.exists(TRADES_FILE)
    with open(TRADES_FILE, "a", newline="") as f:
        w = csv.writer(f)
        if new_file:
            w.writerow([
                "entry_time_ist", "exit_time_ist", "entry_price", "exit_price",
                "btc_qty", "invested_rs", "buy_fee_rs", "sell_fee_rs", "tds_rs",
                "net_pnl_rs", "result", "entry_reason", "exit_reason",
                "cash_after_rs",
            ])
        w.writerow(row)


def sell_value(qty, price):
    gross = qty * price
    fee = gross * FEE_RATE
    tds = gross * TDS_RATE
    return gross, fee, tds


# ------------------------------------------------------------------
# Main logic
# ------------------------------------------------------------------
def main():
    state = load_state()

    if not state.get("welcome_ok"):
        state["welcome_ok"] = send_telegram(
            "BTC Paper Agent chalu ho gaya (sirf virtual paisa).\n"
            f"Capital: {fmt_rs(START_CAPITAL)} | Stop-loss: {fmt_rs(STOP_LOSS_RS)} | "
            f"Target: {fmt_rs(TARGET_RS)}\n"
            "Rule: trend upar (EMA50 > EMA200) + chhota dip (RSI < 40) = BUY.\n"
            "Har 15 minute check karunga."
        )

    candles = get_candles()
    closes = [c[4] for c in candles]
    price = closes[-1]

    if len(closes) < EMA_SLOW + 5:
        print(f"Not enough candles yet ({len(closes)}).")
        save_state(state)
        return

    ema_fast = ema(closes, EMA_FAST)[-1]
    ema_slow = ema(closes, EMA_SLOW)[-1]
    r = rsi(closes, RSI_PERIOD)
    ts = now_ist()
    print(f"{ts:%Y-%m-%d %H:%M} IST | price {price:,.0f} | EMA50 {ema_fast:,.0f} | "
          f"EMA200 {ema_slow:,.0f} | RSI {r:.1f}")

    pos = state.get("position")

    # ---------------- manage open trade ----------------
    if pos:
        qty = pos["qty"]
        gross, sell_fee, tds = sell_value(qty, price)
        net_pnl = (gross - sell_fee - tds) - pos["invested"]
        exit_reason = None
        if net_pnl <= -STOP_LOSS_RS:
            exit_reason = f"Stop-loss hit: net loss {fmt_rs(net_pnl)} (limit {fmt_rs(-STOP_LOSS_RS)})"
        elif net_pnl >= TARGET_RS:
            exit_reason = f"Target hit: net profit {fmt_rs(net_pnl)} (target {fmt_rs(TARGET_RS)})"

        if exit_reason:
            state["cash"] += gross - sell_fee - tds
            state["tds_withheld"] += tds
            state["trades_closed"] += 1
            result = "WIN" if net_pnl > 0 else "LOSS"
            state["wins" if net_pnl > 0 else "losses"] += 1
            state["last_exit_time"] = ts.isoformat()
            append_trade([
                pos["entry_time"], ts.isoformat(timespec="minutes"),
                round(pos["entry_price"], 2), round(price, 2), round(qty, 8),
                round(pos["invested"], 2), round(pos["buy_fee"], 2),
                round(sell_fee, 2), round(tds, 2), round(net_pnl, 2), result,
                pos["reason"], exit_reason, round(state["cash"], 2),
            ])
            state["position"] = None
            send_telegram(
                f"SELL (virtual) - {result}\n"
                f"Price: {fmt_rs(price)}\n"
                f"Kyun: {exit_reason}\n"
                f"Fee: {fmt_rs(sell_fee)} | TDS 1%: {fmt_rs(tds)} (ITR mein wapas claim hota hai)\n"
                f"Naya balance: {fmt_rs(state['cash'])}\n"
                f"Score: {state['wins']} win / {state['losses']} loss"
            )
        else:
            print(f"Holding. Net P&L now {fmt_rs(net_pnl)}")
        save_state(state)
        return

    # ---------------- look for new entry ----------------
    if state.get("last_exit_time"):
        last_exit = datetime.fromisoformat(state["last_exit_time"])
        if ts - last_exit < timedelta(hours=COOLDOWN_HOURS):
            print("Cooldown after last trade. No entry.")
            save_state(state)
            return

    trend_up = ema_fast > ema_slow and price > ema_slow
    dip = r < RSI_BUY_BELOW

    if trend_up and dip and state["cash"] > 100:
        invest = state["cash"]
        buy_fee = invest * FEE_RATE
        qty = (invest - buy_fee) / price
        reason = (f"Trend upar hai (EMA50 {ema_fast:,.0f} > EMA200 {ema_slow:,.0f}) "
                  f"aur chhota dip aaya (RSI {r:.1f} < {RSI_BUY_BELOW}).")
        state["position"] = {
            "entry_time": ts.isoformat(timespec="minutes"),
            "entry_price": price,
            "qty": qty,
            "invested": invest,
            "buy_fee": buy_fee,
            "reason": reason,
        }
        state["cash"] = 0.0
        send_telegram(
            f"BUY (virtual)\n"
            f"Price: {fmt_rs(price)}\n"
            f"Lagaya: {fmt_rs(invest)} (fee {fmt_rs(buy_fee)})\n"
            f"Kyun: {reason}\n"
            f"Exit tab: loss {fmt_rs(STOP_LOSS_RS)} ya profit {fmt_rs(TARGET_RS)}"
        )
    else:
        why = []
        if not trend_up:
            why.append("trend upar nahi")
        if not dip:
            why.append(f"dip nahi (RSI {r:.1f})")
        print("No entry: " + ", ".join(why))

    save_state(state)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print("ERROR:", e)
        send_telegram(f"BTC Paper Agent error: {e}")
        sys.exit(1)
