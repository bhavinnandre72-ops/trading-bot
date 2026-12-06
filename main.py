import datetime
import time
import numpy as np
import pandas as pd
import pyotp
import requests
from SmartApi import SmartConnect

# --- 1. कॉन्फिगरेशन आणि क्रेडेन्शियल्स ---
API_KEY = "iemEXsyV"
CLIENT_ID = "B253694"
MPIN = "7172"
TOTP_KEY = "D4YNATHBA3VFIW5C7YUQPJNVIE"

TELEGRAM_BOT_TOKEN = "8667131376:AAE_b_p7lhL0xuK_bkxYJOAPMUFR9CIBLX0"
TELEGRAM_CHAT_ID = "1486399523"

# इंडेक्सेस आणि पेपर ट्रेडिंग भांडवल
INDEX_SYMBOLS = ["NIFTY", "BANKNIFTY", "FINNIFTY", "SENSEX"]
INITIAL_PAPER_CAPITAL = 180000.0
MAX_DAILY_ENTRIES = 3
RISK_PER_TRADE = 2000.0  # प्रति ट्रेड अंदाजे जोखीम (₹)
TARGET_RR = 2.0  # 1:1, 1:2, 1:3 पैकी डिफॉल्ट टार्गेट R:R (अनुभवानुसार बदला)


def send_telegram(message: str):
  url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
  payload = {
      "chat_id": TELEGRAM_CHAT_ID,
      "text": message,
      "parse_mode": "Markdown",
  }
  try:
    requests.post(url, data=payload, timeout=10)
  except Exception as e:
    print(f"[Telegram Error] {e}")


# --- 2. इंडिकेटर गणना (VWAP, Keltner Channel, MC Dynamic) ---
def compute_indicators(df: pd.DataFrame, kc_period=20, atr_period=10, mult=2.0):
  """
    df मध्ये 'datetime', 'open', 'high', 'low', 'close', 'volume' कॉलम्स असावेत.
    फक्त KC Upper Band, KC Lower Band, VWAP आणि MC Dynamic वापरले आहेत (Middle Band वगळला आहे).
    """
  data = df.copy()
  data["datetime"] = pd.to_datetime(data["datetime"])
  data["date"] = data["datetime"].dt.date

  # इंट्राडे VWAP (दररोज 9:15 पासून रिसेट)
  typical_price = (data["high"] + data["low"] + data["close"]) / 3.0
  tp_vol = typical_price * data["volume"]
  data["vwap"] = tp_vol.groupby(data["date"]).cumsum() / data["volume"].groupby(
      data["date"]
  ).cumsum().replace(0, np.nan)

  # ATR आणि Keltner Channel (Upper & Lower Band)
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

  # MC Dynamic (कस्टम डायनॅमिक कर्व्ह - गरजेनुसार पिरियड/सूत्र बदलता येते)
  data["mc_dynamic"] = data["close"].ewm(span=20, adjust=False).mean()

  data["is_green"] = data["close"] > data["open"]
  return data


# --- 3. एंट्री नियम तपासणी (कमाल 3 एंट्री व Profit/Loss क्रम) ---
def can_take_entry(trade_results: list) -> tuple[bool, str]:
  """
    trade_results: ['PROFIT' किंवा 'LOSS'] ची आजच्या दिवसाची यादी.
    नियम:
      - जास्तीत जास्त 3 एंट्री.
      - पहिल्या 2 मध्ये (1 Profit + 1 Loss) किंवा (1 Loss + 1 Profit) असेल तरच 3री एंट्री.
      - सलग 2 Profit किंवा सलग 2 Loss असल्यास 3री एंट्री नाही.
    """
  count = len(trade_results)
  if count >= MAX_DAILY_ENTRIES:
    return False, f"आजच्या कमाल {MAX_DAILY_ENTRIES} एंट्री पूर्ण झाल्या आहेत."

  if count == 2:
    t1, t2 = trade_results[0], trade_results[1]
    if t1 == t2:
      return (
          False,
          f"पहिल्या दोन्ही एंट्री '{t1}' झाल्यामुळे तिसरी एंट्री बंद आहे.",
      )
    return True, "1 Profit आणि 1 Loss असल्याने 3ऱ्या एंट्रीस परवानगी आहे."

  return True, f"Entry #{count + 1} साठी नियम लागू आहे."


# --- 4. स्ट्रॅटेजी सिग्नल लॉजिक (5-Min Chart, Option Buying Only) ---
def check_signal_on_bar(prev_row: pd.Series, curr_row: pd.Series) -> dict | None:
  """
    फक्त Buying साठी:
    सेटअप A: मागील कॅंडलवर VWAP हा KC Lower Band च्या खाली/जवळ होता आणि करंट ग्रीन कॅंडलने
             KC Lower Band ला खालून वर ब्रेक केले (VWAP > KC Lower Band).
    सेटअप B: VWAP हा MC Dynamic च्या वरती आहे, MC Dynamic हा KC Lower Band च्या आत/जवळ आहे,
             आणि ग्रीन कॅंडलने KC Lower Band / MC Dynamic जवळ क्रॉसओव्हर केला आहे.
    SL = KC Lower Band
    """
  if pd.isna(curr_row["vwap"]) or pd.isna(curr_row["kc_lower"]):
    return None

  # जर VWAP KC Upper Band च्या खूप वर/जवळ असेल आणि MC Dynamic सेटअप नसेल तर वगळा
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
    entry_price = float(curr_row["close"])
    sl_price = float(curr_row["kc_lower"])
    risk = max(entry_price - sl_price, 1.0)
    t1 = round(entry_price + risk * 1.0, 2)
    t2 = round(entry_price + risk * 2.0, 2)
    t3 = round(entry_price + risk * 3.0, 2)

    return {
        "setup": "Setup A (VWAP+KC Lower Breakout)" if setup_a else "Setup B (MC Dynamic + KC Lower)",
        "entry": round(entry_price, 2),
        "sl": round(sl_price, 2),
        "t1": t1,
        "t2": t2,
        "t3": t3,
    }
  return None


# --- 5. बॅकटेस्टिंग इंजिन (स्ट्रॅटेजी खरंच काम करते का तपासण्यासाठी) ---
def backtest_strategy(
    df: pd.DataFrame, capital: float = INITIAL_PAPER_CAPITAL, rr: float = TARGET_RR
) -> dict:
  data = compute_indicators(df)
  current_cap = capital
  all_trades = []

  for trade_date, day_df in data.groupby("date"):
    day_df = day_df.reset_index(drop=True)
    day_results = []
    in_position = False
    entry_p = sl_p = target_p = 0.0

    for i in range(1, len(day_df)):
      row = day_df.iloc[i]
      prev = day_df.iloc[i - 1]

      if in_position:
        # SL किंवा Target हिट झाले का तपासा
        if row["low"] <= sl_p:
          pnl = -RISK_PER_TRADE
          current_cap += pnl
          day_results.append("LOSS")
          all_trades.append(
              {"date": trade_date, "result": "LOSS", "pnl": pnl}
          )
          in_position = False
        elif row["high"] >= target_p:
          pnl = RISK_PER_TRADE * rr
          current_cap += pnl
          day_results.append("PROFIT")
          all_trades.append(
              {"date": trade_date, "result": "PROFIT", "pnl": pnl}
          )
          in_position = False
        continue

      allowed, _ = can_take_entry(day_results)
      if not allowed:
        break

      sig = check_signal_on_bar(prev, row)
      if sig:
        entry_p = sig["entry"]
        sl_p = sig["sl"]
        risk = max(entry_p - sl_p, 0.5)
        target_p = entry_p + (risk * rr)
        in_position = True

  total_trades = len(all_trades)
  wins = sum(1 for t in all_trades if t["result"] == "PROFIT")
  win_rate = (wins / total_trades * 100.0) if total_trades > 0 else 0.0
  net_pnl = current_cap - capital

  return {
      "initial_capital": capital,
      "final_capital": round(current_cap, 2),
      "net_pnl": round(net_pnl, 2),
      "total_trades": total_trades,
      "wins": wins,
      "losses": total_trades - wins,
      "win_rate_%": round(win_rate, 2),
  }


# --- 6. Angel One लॉगिन आणि लाइव्ह मॉनिटरिंग लूप ---
def login_angel_one():
  smart_api = SmartConnect(api_key=API_KEY)
  totp = pyotp.TOTP(TOTP_KEY).now()
  session = smart_api.generateSession(CLIENT_ID, MPIN, totp)
  if not (session and session.get("status")):
    raise RuntimeError(f"Angel One Login Failed: {session}")
  return smart_api


def fetch_5min_candles(smart_api, exchange: str, symbol_token: str) -> pd.DataFrame:
  """Angel One SmartAPI वरून आजचा 5-मिनिटांचा डेटा घेणे"""
  today_str = datetime.datetime.now().strftime("%Y-%m-%d 09:15")
  now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
  params = {
      "exchange": exchange,
      "symboltoken": symbol_token,
      "interval": "FIVE_MINUTE",
      "fromdate": today_str,
      "todate": now_str,
  }
  resp = smart_api.getCandleData(params)
  candles = resp.get("data") or []
  if not candles:
    return pd.DataFrame()
  return pd.DataFrame(
      candles, columns=["datetime", "open", "high", "low", "close", "volume"]
  )


def run_live_bot():
  paper_capital = INITIAL_PAPER_CAPITAL
  today_trade_results = []
  last_alerted_bar = {}

  try:
    smart_api = login_angel_one()
    send_telegram(
        "🟢 *5-Min Option Buying Bot Active*\n"
        f"Indices: `{', '.join(INDEX_SYMBOLS)}`\n"
        f"Paper Capital: `₹{paper_capital:,.2f}`\n"
        f"Max Daily Entries: `{MAX_DAILY_ENTRIES}`"
    )
  except Exception as e:
    send_telegram(f"🔴 *Bot Startup Error:* `{e}`")
    return

  # येथे तुमच्या सक्रिय ATM CE/PE कॉन्ट्रॅक्टचे {लेबल: (exchange, token)} मॅपिंग द्या
  watched_contracts = {
      # "NIFTY_ATM_CE": ("NFO", "YOUR_TOKEN_HERE"),
  }

  while True:
    now_dt = datetime.datetime.now()
    now_t = now_dt.time()

    if datetime.time(9, 15) <= now_t <= datetime.time(15, 30):
      allowed, reason = can_take_entry(today_trade_results)
      if not allowed:
        print(reason)
        time.sleep(300)
        continue

      for label, (exch, tok) in watched_contracts.items():
        df = fetch_5min_candles(smart_api, exch, tok)
        if len(df) < 25:
          continue

        ind_df = compute_indicators(df)
        prev_bar = ind_df.iloc[-2]
        curr_bar = ind_df.iloc[-1]
        bar_key = f"{label}_{curr_bar['datetime']}"

        if last_alerted_bar.get(label) == bar_key:
          continue

        sig = check_signal_on_bar(prev_bar, curr_bar)
        if sig:
          last_alerted_bar[label] = bar_key
          msg = (
              f"⚡ *BUY SIGNAL: {label}* ({sig['setup']})\n"
              f"• Entry: `{sig['entry']}`\n"
              f"• SL (KC Lower): `{sig['sl']}`\n"
              f"• Targets: `1:1 -> {sig['t1']}` | `1:2 -> {sig['t2']}` | `1:3 -> {sig['t3']}`\n"
              f"• Paper Capital: `₹{paper_capital:,.2f}` | Trades Today: `{len(today_trade_results)}/{MAX_DAILY_ENTRIES}`"
          )
          send_telegram(msg)

      time.sleep(60)
    else:
      time.sleep(300)


if __name__ == "__main__":
  # स्ट्रॅटेजी तपासण्यासाठी बॅकटेस्ट उदाहरणादाखल:
  # sample_df = pd.read_csv("5min_option_data.csv")
  # print(backtest_strategy(sample_df))

  # लाइव्ह / पेपर अलर्ट बॉट सुरू करण्यासाठी खालील ओळ अनकमेंट करा:
  run_live_bot()
    
