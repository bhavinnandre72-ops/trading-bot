import datetime
import os
import numpy as np
import pandas as pd
import pyotp
import requests
from SmartApi import SmartConnect

# --- Environment Variables (GitHub Secrets मधून येतील) ---
API_KEY = os.environ.get("ANGEL_API_KEY", "iemEXsyV")
CLIENT_ID = os.environ.get("ANGEL_CLIENT_ID", "B253694")
MPIN = os.environ.get("ANGEL_MPIN", "7172")
TOTP_KEY = os.environ.get("ANGEL_TOTP_KEY", "D4YNATHBA3VFIW5C7YUQPJNVIE")

TELEGRAM_BOT_TOKEN = os.environ.get(
    "TELEGRAM_BOT_TOKEN", "9208402540:AAELvOPh7JqSfRUL5Ls64BG9R20cd5mwDAo"
)
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "1486399523")

INITIAL_PAPER_CAPITAL = 180000.0
MAX_DAILY_ENTRIES = 3


def send_telegram(message: str):
  url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
  payload = {
      "chat_id": TELEGRAM_CHAT_ID,
      "text": message,
      "parse_mode": "Markdown",
  }
  resp = requests.post(url, data=payload, timeout=15)
  return resp.json()


def compute_indicators(df: pd.DataFrame, kc_period=20, atr_period=10, mult=2.0):
  data = df.copy()
  data["datetime"] = pd.to_datetime(data["datetime"])
  data["date"] = data["datetime"].dt.date

  tp = (data["high"] + data["low"] + data["close"]) / 3.0
  cum_vol = data["volume"].groupby(data["date"]).cumsum().replace(0, np.nan)
  data["vwap"] = (tp * data["volume"]).groupby(data["date"]).cumsum() / cum_vol

  prev_close = data["close"].shift(1)
  tr = pd.concat(
      [
          data["high"] - data["low"],
          (data["high"] - prev_close).abs(),
          (data["low"] - prev_close).abs(),
      ],
      axis=1,
  ).max(axis=1)
  atr = tr.rolling(atr_period).mean()

  kc_basis = data["close"].ewm(span=kc_period, adjust=False).mean()
  data["kc_upper"] = kc_basis + (mult * atr)
  data["kc_lower"] = kc_basis - (mult * atr)
  data["mc_dynamic"] = data["close"].ewm(span=20, adjust=False).mean()
  data["is_green"] = data["close"] > data["open"]
  return data


def check_signal(prev_row: pd.Series, curr_row: pd.Series) -> dict | None:
  if pd.isna(curr_row["vwap"]) or pd.isna(curr_row["kc_lower"]):
    return None

  setup_a = (
      curr_row["is_green"]
      and prev_row["vwap"] <= prev_row["kc_lower"] * 1.002
      and curr_row["close"] > curr_row["kc_lower"]
      and curr_row["vwap"] >= curr_row["kc_lower"]
  )

  mc_near_lower = (curr_row["mc_dynamic"] >= curr_row["kc_lower"]) and (
      curr_row["mc_dynamic"] <= curr_row["kc_lower"] * 1.015
  )
  setup_b = (
      curr_row["is_green"]
      and (curr_row["vwap"] > curr_row["mc_dynamic"])
      and mc_near_lower
      and (prev_row["close"] <= curr_row["kc_lower"] * 1.003)
      and (curr_row["close"] > curr_row["kc_lower"])
  )

  if setup_a or setup_b:
    entry = float(curr_row["close"])
    sl = float(curr_row["kc_lower"])
    risk = max(entry - sl, 1.0)
    return {
        "setup": "Setup A (VWAP+KC Lower)" if setup_a else "Setup B (MC Dynamic)",
        "entry": round(entry, 2),
        "sl": round(sl, 2),
        "t1": round(entry + risk, 2),
        "t2": round(entry + risk * 2, 2),
        "t3": round(entry + risk * 3, 2),
        "candle_time": str(curr_row["datetime"]),
    }
  return None


def main():
  ist_now = datetime.datetime.now(
      datetime.timezone(datetime.timedelta(hours=5, minutes=30))
  )
  print(f"GitHub Action Run (IST): {ist_now}")

  smart_api = SmartConnect(api_key=API_KEY)
  totp = pyotp.TOTP(TOTP_KEY).now()
  session = smart_api.generateSession(CLIENT_ID, MPIN, totp)

  if not (session and session.get("status")):
    err_msg = f"❌ *BANKNIFTY Action Login Failed*\n`{session}`"
    send_telegram(err_msg)
    raise RuntimeError(err_msg)

  # येथे तुमच्या BANKNIFTY ATM CE/PE चे {लेबल: (exchange, token)} टाका
  contracts = {
      # "BANKNIFTY_ATM_CE": ("NFO", "YOUR_CE_TOKEN"),
      # "BANKNIFTY_ATM_PE": ("NFO", "YOUR_PE_TOKEN"),
  }

  signals_found = []
  from_str = ist_now.strftime("%Y-%m-%d 09:15")
  to_str = ist_now.strftime("%Y-%m-%d %H:%M")

  for label, (exch, tok) in contracts.items():
    resp = smart_api.getCandleData({
        "exchange": exch,
        "symboltoken": tok,
        "interval": "FIVE_MINUTE",
        "fromdate": from_str,
        "todate": to_str,
    })
    candles = resp.get("data") or []
    if len(candles) < 25:
      continue

    df = pd.DataFrame(
        candles, columns=["datetime", "open", "high", "low", "close", "volume"]
    )
    ind = compute_indicators(df)
    sig = check_signal(ind.iloc[-2], ind.iloc[-1])
    if sig:
      signals_found.append((label, sig))

  if signals_found:
    for label, sig in signals_found:
      msg = (
          f"⚡ *GitHub Action Alert: BANKNIFTY {label}*\n"
          f"• Setup: `{sig['setup']}`\n"
          f"• Time: `{sig['candle_time']}`\n"
          f"• Entry: `{sig['entry']}` | SL: `{sig['sl']}`\n"
          f"• Targets: `1:1 -> {sig['t1']}` | `1:2 -> {sig['t2']}` | `1:3 -> {sig['t3']}`\n"
          f"• Paper Capital: `₹{INITIAL_PAPER_CAPITAL:,.2f}`"
      )
      send_telegram(msg)
  else:
    # टेस्टिंग किंवा दररोजच्या स्टार्टअप/रन पुष्टीसाठी आवश्यक असल्यास खालील ओळ वापरू शकता
    send_telegram(
        f"✅ *GitHub Action Ran ({ist_now.strftime('%H:%M IST')})*\n"
        f"• Index: `BANKNIFTY` (5-Min)\n"
        f"• Paper Capital: `₹{INITIAL_PAPER_CAPITAL:,.2f}`\n"
        f"• Status: No new entry signal on latest bar."
    )


if __name__ == "__main__":
  main()
