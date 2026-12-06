import os
import time
import pyotp
import requests
import numpy as np
import pandas as pd
from datetime import datetime, timedelta
from SmartApi import SmartConnect

# ==========================================
# १. कॉन्फिगरेशन (सेटिंग्ज)
# ==========================================
CONFIG = {
    "symbol": "BANKNIFTY",
    "exchange": "NFO",
    "interval": "FIVE_MINUTE",     # Angel One 5-minute interval
    "kc_length": 20,
    "kc_mult": 1.5,
    "mc_length": 14,
    "rr_ratio": 1.0,               # 1:1 (नवीन), 2.0 (1 महिना अनुभव), 3.0 (6 महिने अनुभव)
    "paper_capital": 100000.0,     # पेपर ट्रेडिंगसाठी सुरुवातीचा फंड (₹1,00,000)
    "lots_per_trade": 1,           # प्रति एंट्री १ लॉट
    "lot_size": 30,                # बँक निफ्टी लॉट साईझ (सध्याच्या नियमांनुसार तपासा)
    "max_trades_per_day": 3,       # दिवसात जास्तीत जास्त ३ एंट्री
    "lookback_days": 7,            # मागच्या ७ दिवसांचा डेटा
}

ANGEL_API_KEY = os.getenv("iemEXsyV", "")
ANGEL_CLIENT_ID = os.getenv("B253694", "")
ANGEL_MPIN = os.getenv("7172", "")
ANGEL_TOTP_SECRET = os.getenv("D4YNATHBA3VFIW5C7YUQPJNVIE", "")
BANKNIFTY_OPT_TOKEN = os.getenv("BANKNIFTY_OPT_TOKEN", "")

TELEGRAM_BOT_TOKEN = os.getenv("9208402540:AAELvOPh7JqSfRUL5Ls64BG9R20cd5mwDAo", "")
TELEGRAM_CHAT_ID = os.getenv("1486399523", "")


# ==========================================
# २. ANGEL ONE SMARTAPI कनेक्शन आणि डेटा फेचिंग
# ==========================================
def login_angel_smartapi() -> SmartConnect:
    if not all([ANGEL_API_KEY, ANGEL_CLIENT_ID, ANGEL_MPIN, ANGEL_TOTP_SECRET]):
        raise ValueError("Angel One चे सर्व ENV/Secrets (API_KEY, CLIENT_ID, MPIN, TOTP_SECRET) सेट करा.")

    smart_api = SmartConnect(api_key=ANGEL_API_KEY)
    totp_code = pyotp.TOTP(ANGEL_TOTP_SECRET).now()
    session_data = smart_api.generateSession(ANGEL_CLIENT_ID, ANGEL_MPIN, totp_code)

    if not session_data or not session_data.get("status"):
        raise RuntimeError(f"Angel One Login अयशस्वी: {session_data}")

    return smart_api


def fetch_angel_7days_5m_data(smart_api: SmartConnect, symbol_token: str) -> pd.DataFrame:
    if not symbol_token:
        raise ValueError("BANKNIFTY_OPT_TOKEN (ATM CE किंवा PE चा Symbol Token) सेट करा.")

    end_dt = datetime.now()
    start_dt = end_dt - timedelta(days=CONFIG["lookback_days"])

    all_candles = []
    current_start = start_dt

    # Angel One Historical API chunks मध्ये डेटा उत्तम देतो (३ दिवसांच्या chunks मध्ये मागवूया)
    while current_start < end_dt:
        current_end = min(current_start + timedelta(days=3), end_dt)
        params = {
            "exchange": CONFIG["exchange"],
            "symboltoken": str(symbol_token),
            "interval": CONFIG["interval"],
            "fromdate": current_start.strftime("%Y-%m-%d 09:15"),
            "todate": current_end.strftime("%Y-%m-%d 15:30"),
        }

        response = smart_api.getCandleData(params)
        if response and response.get("status") and response.get("data"):
            all_candles.extend(response["data"])
        else:
            print(f"डेटा सूचना ({params['fromdate']} ते {params['todate']}): {response}")

        current_start = current_end + timedelta(minutes=5)
        time.sleep(0.5)  # Rate limit टाळण्यासाठी थोडा पॉज

    if not all_candles:
        raise RuntimeError("Angel One मधून कोणत्याही 5-मिनिटांच्या कॅंडल्स मिळाल्या नाहीत. Token किंवा मार्केट वेळ तपासा.")

    df = pd.DataFrame(
        all_candles,
        columns=["timestamp", "open", "high", "low", "close", "volume"]
    )
    df["timestamp"] = pd.to_datetime(df["timestamp"])
    df = df.drop_duplicates(subset=["timestamp"]).sort_values("timestamp").reset_index(drop=True)
    df["date"] = df["timestamp"].dt.date

    for col in ["open", "high", "low", "close", "volume"]:
        df[col] = pd.to_numeric(df[col], errors="coerce")

    df = df.dropna(subset=["open", "high", "low", "close"]).reset_index(drop=True)
    return df


# ==========================================
# ३. इंडिकेटर्स कॅल्क्युलेशन (VWAP, KC, MC Dynamic)
# ==========================================
def calculate_vwap(df: pd.DataFrame) -> pd.Series:
    typical_price = (df["high"] + df["low"] + df["close"]) / 3.0
    tp_vol = typical_price * df["volume"]
    cum_tp_vol = tp_vol.groupby(df["date"]).cumsum()
    cum_vol = df["volume"].groupby(df["date"]).cumsum().replace(0, np.nan)
    return (cum_tp_vol / cum_vol).ffill()


def calculate_keltner_channel(df: pd.DataFrame, length: int = 20, mult: float = 1.5):
    ema = df["close"].ewm(span=length, adjust=False).mean()
    prev_close = df["close"].shift(1)
    tr = pd.concat([
        df["high"] - df["low"],
        (df["high"] - prev_close).abs(),
        (df["low"] - prev_close).abs()
    ], axis=1).max(axis=1)
    atr = tr.rolling(window=length).mean()
    upper = ema + (mult * atr)
    lower = ema - (mult * atr)
    return upper, lower


def calculate_mc_dynamic(df: pd.DataFrame, length: int = 14) -> pd.Series:
    closes = df["close"].values
    mc = np.full(len(closes), np.nan)
    first_valid = length - 1
    if len(closes) <= first_valid:
        return pd.Series(mc, index=df.index)

    mc[first_valid] = np.mean(closes[:length])
    for i in range(first_valid + 1, len(closes)):
        prev_mc = mc[i - 1]
        if pd.isna(prev_mc) or prev_mc == 0:
            mc[i] = closes[i]
        else:
            ratio = closes[i] / prev_mc
            mc[i] = prev_mc + (closes[i] - prev_mc) / (length * (ratio ** 4))
    return pd.Series(mc, index=df.index)


# ==========================================
# ४. स्ट्रॅटेजी बॅकटेस्टिंग इंजिन (1 Lot + ₹1,00,000 Fund)
# ==========================================
def run_strategy_backtest(df: pd.DataFrame):
    df = df.copy()
    df["vwap"] = calculate_vwap(df)
    df["kc_upper"], df["kc_lower"] = calculate_keltner_channel(
        df, CONFIG["kc_length"], CONFIG["kc_mult"]
    )
    df["mc_dynamic"] = calculate_mc_dynamic(df, CONFIG["mc_length"])

    current_capital = CONFIG["paper_capital"]
    qty = CONFIG["lots_per_trade"] * CONFIG["lot_size"]
    trades = []

    def finalize_trade(trade_obj, exit_time_str, exit_price_val):
        nonlocal current_capital
        pnl_pts = exit_price_val - trade_obj["entry_price"]
        pnl_inr = pnl_pts * qty
        current_capital += pnl_inr
        trade_obj["exit_time"] = exit_time_str
        trade_obj["exit_price"] = round(exit_price_val, 2)
        trade_obj["pnl_pts"] = round(pnl_pts, 2)
        trade_obj["pnl_inr"] = round(pnl_inr, 2)
        trade_obj["capital_after"] = round(current_capital, 2)
        trade_obj["result"] = "PROFIT" if pnl_inr >= 0 else "LOSS"
        trades.append(trade_obj)
        return "PROFIT" if pnl_inr >= 0 else "LOSS"

    for trade_date, day_df in df.groupby("date"):
        day_df = day_df.reset_index(drop=True)
        entry_count = 0
        win_count = 0
        loss_count = 0
        in_position = False
        active_trade = None

        for i in range(1, len(day_df)):
            row = day_df.iloc[i]
            prev = day_df.iloc[i - 1]

            if any(pd.isna(x) for x in [row["vwap"], row["kc_upper"], row["kc_lower"], row["mc_dynamic"]]):
                continue

            if in_position and active_trade is not None:
                if row["low"] <= active_trade["sl"]:
                    res = finalize_trade(active_trade, row["timestamp"].strftime("%H:%M"), active_trade["sl"])
                    if res == "PROFIT":
                        win_count += 1
                    else:
                        loss_count += 1
                    in_position = False
                    active_trade = None
                    continue

                elif row["high"] >= active_trade["target"]:
                    res = finalize_trade(active_trade, row["timestamp"].strftime("%H:%M"), active_trade["target"])
                    if res == "PROFIT":
                        win_count += 1
                    else:
                        loss_count += 1
                    in_position = False
                    active_trade = None
                    continue

            if not in_position:
                if entry_count >= CONFIG["max_trades_per_day"]:
                    continue

                if entry_count == 2 and (loss_count == 2 or win_count == 2):
                    continue

                # फक्त Green Candle वरच Buying एंट्री
                if row["close"] <= row["open"]:
                    continue

                entry_price = row["close"]
                sl_price = row["kc_lower"]
                risk = entry_price - sl_price

                if risk <= 0:
                    continue

                required_fund = entry_price * qty
                if current_capital < required_fund:
                    continue

                # नियम १: VWAP ने KC Lower Band ला खालून वर ब्रेक केले व Green Candle Breakout
                vwap_broke_lower_up = (prev["vwap"] <= prev["kc_lower"]) and (row["vwap"] > row["kc_lower"])
                near_lower_band = abs(row["low"] - row["kc_lower"]) <= (row["high"] - row["low"]) * 1.5
                cond_vwap_breakout = vwap_broke_lower_up and near_lower_band

                # नियम २: VWAP हा MC Dynamic च्या वरती असावा व MC Dynamic ने KC Lower Band जवळ Green Candle ने क्रॉसओव्हर केला असावा
                vwap_above_mc = row["vwap"] > row["mc_dynamic"]
                mc_near_lower = abs(row["mc_dynamic"] - row["kc_lower"]) <= (row["kc_upper"] - row["kc_lower"]) * 0.25
                mc_crossed_lower = (
                    (prev["low"] <= prev["kc_lower"] and row["close"] > prev["kc_lower"])
                    or (prev["mc_dynamic"] <= prev["kc_lower"] and row["mc_dynamic"] > prev["kc_lower"])
                )
                cond_mc_dynamic = vwap_above_mc and mc_near_lower and mc_crossed_lower

                reason = None
                if cond_vwap_breakout:
                    reason = "VWAP Lower Band Breakout (Green Candle)"
                elif cond_mc_dynamic:
                    reason = "MC Dynamic + VWAP Above MC (Lower Band Crossover)"

                if reason:
                    target_price = entry_price + (risk * CONFIG["rr_ratio"])
                    entry_count += 1
                    in_position = True
                    active_trade = {
                        "date": str(trade_date),
                        "trade_no": entry_count,
                        "lots": CONFIG["lots_per_trade"],
                        "qty": qty,
                        "entry_time": row["timestamp"].strftime("%H:%M"),
                        "entry_price": round(entry_price, 2),
                        "sl": round(sl_price, 2),
                        "target": round(target_price, 2),
                        "capital_before": round(current_capital, 2),
                        "reason": reason,
                    }

        if in_position and active_trade is not None:
            last_row = day_df.iloc[-1]
            finalize_trade(active_trade, last_row["timestamp"].strftime("%H:%M"), last_row["close"])

    return trades, current_capital


# ==========================================
# ५. TELEGRAM अलर्ट रिपोर्ट
# ==========================================
def format_telegram_report(trades: list, final_capital: float) -> str:
    start_capital = CONFIG["paper_capital"]
    total_pts = sum(t["pnl_pts"] for t in trades)
    total_inr = final_capital - start_capital
    return_pct = (total_inr / start_capital * 100) if start_capital > 0 else 0.0
    wins = sum(1 for t in trades if t["result"] == "PROFIT")
    losses = sum(1 for t in trades if t["result"] == "LOSS")

    lines = [
        f"📊 *Angel One BANKNIFTY 7-Day Report (1 Lot)*",
        f"⏱ Interval: `{CONFIG['interval']}` | R:R `1:{int(CONFIG['rr_ratio'])}` | Qty/Lot: `{CONFIG['lot_size']}`",
        f"💼 सुरुवातीचा फंड: *₹{start_capital:,.0f}*",
        f"💰 अंतिम फंड: *₹{final_capital:,.0f}* (`{return_pct:+.2f}%`)",
        f"━━━━━━━━━━━━━━━━━━━━",
        f"🔢 एकूण एंट्री: *{len(trades)}* (✅ Win: {wins} | ❌ Loss: {losses})",
        f"📈 एकूण Points: *{total_pts:+.2f} pts*",
        f"💵 निव्वळ नफा/तोटा: *₹{total_inr:+,.0f}*",
        f"━━━━━━━━━━━━━━━━━━━━",
    ]

    if not trades:
        lines.append("मागच्या ७ दिवसांत नियमांनुसार कोणतीही एंट्री मिळाली नाही.")
    else:
        for t in trades:
            icon = "✅" if t["result"] == "PROFIT" else "❌"
            lines.append(
                f"{icon} *{t['date']}* (Entry #{t['trade_no']} @ `{t['entry_time']}` | `{t['lots']} Lot`)\n"
                f"   • कारण: _{t['reason']}_\n"
                f"   • Entry: `{t['entry_price']}` | SL: `{t['sl']}` | Target: `{t['target']}`\n"
                f"   • Exit (`{t['exit_time']}`): `{t['exit_price']}` → *{t['pnl_pts']:+.2f} pts* (`₹{t['pnl_inr']:+,.0f}`)\n"
                f"   • फंड: `₹{t['capital_before']:,.0f}` → *₹{t['capital_after']:,.0f}*"
            )

    return "\n".join(lines)


def send_telegram_message(message: str):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("TELEGRAM_BOT_TOKEN किंवा TELEGRAM_CHAT_ID सेट नाही.\n")
        print(message)
        return

    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": message,
        "parse_mode": "Markdown",
    }
    resp = requests.post(url, json=payload, timeout=15)
    if resp.status_code != 200:
        print(f"Telegram अलर्ट पाठवताना त्रुटी: {resp.text}")
    else:
        print("Telegram अलर्ट यशस्वीरित्या पाठवला गेला!")


if __name__ == "__main__":
    client = login_angel_smartapi()
    df_7d = fetch_angel_7days_5m_data(client, BANKNIFTY_OPT_TOKEN)
    executed_trades, final_fund = run_strategy_backtest(df_7d)
    report_msg = format_telegram_report(executed_trades, final_fund)
    send_telegram_message(report_msg)
    
