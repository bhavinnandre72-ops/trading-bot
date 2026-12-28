import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import requests
import pandas as pd
import pyotp
from SmartApi import SmartConnect

IST = ZoneInfo("Asia/Kolkata")

# --- Angel One API आणि Telegram बॉटची माहिती ---
API_KEY = "iemEXsyV"
CLIENT_ID = "B253694"
MPIN = "7172"
TOTP_KEY = "D4YNATHBA3VFIW5C7YUQPJNVIE"

TELEGRAM_BOT_TOKEN = "9128543562:AAG9vfmFC9K2eqZtJ51XCeMaGi6A68GmWpk"
TELEGRAM_CHAT_ID = "1486399523"

# अंडरलाइंग इंडेक्स/स्टॉक (5m EMA 10 सेटअपसाठी)
UNDERLYING = {"name": "NIFTY 50", "exchange": "NSE", "symboltoken": "99926000"}

# ऑप्शन चेन कॉन्फिगरेशन
OPTION_CONFIG = {
    "name": "NIFTY",
    "exchange": "NFO",
    "expiry_date": "31DEC2026",   # तुमच्या चालू एक्सपायरीनुसार बदला
    "strike_step": 50,            # NIFTY=50, BANKNIFTY=100, FINNIFTY=50
    "min_delta": 0.60,            # 0.60 किंवा त्यापेक्षा जास्त Delta
    "iv_threshold": 15.0,         # स्ट्रॅटेजीनुसार IV निकष (माहितीसाठी/फिल्टरसाठी)
}

HTTP_TIMEOUT = 15
MAX_RETRIES = 3


def send_telegram_alert(message: str) -> None:
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": message,
        "parse_mode": "HTML",
    }
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            resp = requests.post(url, json=payload, timeout=HTTP_TIMEOUT)
            resp.raise_for_status()
            print("[OK] Telegram अलर्ट पाठवला गेला.")
            return
        except requests.exceptions.Timeout:
            print(f"[TIMEOUT] Telegram retry {attempt}/{MAX_RETRIES}")
        except Exception as e:
            print(f"[ERROR] Telegram मेसेज त्रुटी (attempt {attempt}): {e}")
        time.sleep(2 * attempt)


def connect_angel_one() -> SmartConnect:
    last_err = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            smart_api = SmartConnect(api_key=API_KEY, timeout=HTTP_TIMEOUT)
            totp = pyotp.TOTP(TOTP_KEY).now()
            data = smart_api.generateSession(CLIENT_ID, MPIN, totp)
            if not data.get("status"):
                raise RuntimeError(f"Login failed: {data}")
            print("[OK] Angel One शी कनेक्ट झाले (IST).")
            return smart_api
        except Exception as e:
            last_err = e
            print(f"[TIMEOUT/ERR] Login retry {attempt}/{MAX_RETRIES}: {e}")
            time.sleep(2 * attempt)
    raise RuntimeError(f"Angel One Login अयशस्वी: {last_err}")


def fetch_5m_candles(smart_api: SmartConnect, exchange: str, token: str, days_back: int = 2) -> pd.DataFrame:
    now_ist = datetime.now(IST)
    from_ist = now_ist - timedelta(days=days_back)

    params = {
        "exchange": exchange,
        "symboltoken": token,
        "interval": "FIVE_MINUTE",
        "fromdate": from_ist.strftime("%Y-%m-%d %H:%M"),
        "todate": now_ist.strftime("%Y-%m-%d %H:%M"),
    }

    for attempt in range(1, MAX_RETRIES + 1):
        try:
            res = smart_api.getCandleData(params)
            candles = (res or {}).get("data") or []
            if not candles:
                return pd.DataFrame()
            df = pd.DataFrame(candles, columns=["timestamp", "open", "high", "low", "close", "volume"])
            df["timestamp"] = pd.to_datetime(df["timestamp"])
            for col in ["open", "high", "low", "close", "volume"]:
                df[col] = pd.to_numeric(df[col], errors="coerce")
            df["ema10"] = df["close"].ewm(span=10, adjust=False).mean()
            return df.dropna().reset_index(drop=True)
        except Exception as e:
            print(f"[TIMEOUT/ERR] Candle fetch retry {attempt}/{MAX_RETRIES}: {e}")
            time.sleep(2 * attempt)
    return pd.DataFrame()


def is_green_non_doji(row: pd.Series) -> bool:
    body = row["close"] - row["open"]
    rng = max(row["high"] - row["low"], 1e-9)
    return body > 0 and (body / rng) >= 0.15


def is_red_non_doji(row: pd.Series) -> bool:
    body = row["open"] - row["close"]
    rng = max(row["high"] - row["low"], 1e-9)
    return body > 0 and (body / rng) >= 0.15


def detect_latest_signal(df: pd.DataFrame) -> dict | None:
    """
    शेवटच्या पूर्ण झालेल्या 5m कॅण्डलवर 10 EMA Breakout सेटअप तपासतो.
    """
    if len(df) < 15:
        return None

    today_ist = datetime.now(IST).date()
    # शेवटची कॅण्डल running असू शकते, म्हणून i = len(df) - 1 किंवा -2 तपासा
    for i in range(len(df) - 1, 3, -1):
        row_curr = df.iloc[i]
        if row_curr["timestamp"].date() != today_ist:
            break

        s1, s2, s3 = df.iloc[i - 4], df.iloc[i - 3], df.iloc[i - 2]
        pb = df.iloc[i - 1]

        # BUY: 3 White Soldiers + Red Pullback (Close > EMA10) + High Break
        if (
            is_green_non_doji(s1) and is_green_non_doji(s2) and is_green_non_doji(s3)
            and s2["close"] > s1["close"] and s3["close"] > s2["close"]
            and is_red_non_doji(pb) and pb["close"] > pb["ema10"]
            and row_curr["high"] >= pb["high"]
        ):
            return {
                "side": "BUY",
                "option_type": "CE",
                "time": row_curr["timestamp"].strftime("%H:%M"),
                "spot": float(row_curr["close"]),
                "spot_sl_ema10": round(float(row_curr["ema10"]), 2),
            }

        # SELL: 3 Black Soldiers + Green Pullback (Close < EMA10) + Low Break
        if (
            is_red_non_doji(s1) and is_red_non_doji(s2) and is_red_non_doji(s3)
            and s2["close"] < s1["close"] and s3["close"] < s2["close"]
            and is_green_non_doji(pb) and pb["ema10"] > pb["close"]
            and row_curr["low"] <= pb["low"]
        ):
            return {
                "side": "SELL",
                "option_type": "PE",
                "time": row_curr["timestamp"].strftime("%H:%M"),
                "spot": float(row_curr["close"]),
                "spot_sl_ema10": round(float(row_curr["ema10"]), 2),
            }

    return None


def fetch_option_greeks(smart_api: SmartConnect, name: str, expiry: str) -> list[dict]:
    """
    SmartAPI वरून Option Greeks मिळवण्याचा प्रयत्न करतो.
    न मिळाल्यास रिक्त यादी परत करतो.
    """
    for fn_name in ("optionGreek", "getOptionGreek"):
        fn = getattr(smart_api, fn_name, None)
        if callable(fn):
            try:
                res = fn({"name": name, "expirydate": expiry})
                data = (res or {}).get("data") or []
                if isinstance(data, list) and data:
                    return data
            except Exception as e:
                print(f"[WARN] {fn_name} कॉल अयशस्वी: {e}")
    return []


def select_strike_delta_060(smart_api: SmartConnect, spot: float, option_type: str) -> dict:
    """
    Option Chain मधून Delta >= 0.60 असलेली स्ट्राइक निवडतो.
    API Greeks उपलब्ध नसल्यास ATM च्या जवळची ITM स्ट्राइक (fallback) देतो.
    """
    step = OPTION_CONFIG["strike_step"]
    atm_strike = int(round(spot / step) * step)
    min_delta = OPTION_CONFIG["min_delta"]

    greeks = fetch_option_greeks(smart_api, OPTION_CONFIG["name"], OPTION_CONFIG["expiry_date"])
    candidates = []

    for row in greeks:
        opt_t = str(row.get("optionType") or row.get("option_type") or "").upper()
        if opt_t != option_type:
            continue
        try:
            strike = float(row.get("strikePrice") or row.get("strike_price"))
            delta = abs(float(row.get("delta", 0.0)))
            iv = float(row.get("impliedVolatility") or row.get("iv") or 0.0)
            ltp = float(row.get("ltp") or row.get("lastTradedPrice") or 0.0)
        except (TypeError, ValueError):
            continue

        if delta >= min_delta:
            candidates.append({
                "strike": int(strike),
                "delta": round(delta, 2),
                "iv": round(iv, 2),
                "ltp": ltp,
                "dist_atm": abs(strike - atm_strike),
            })

    if candidates:
        # ATM च्या सर्वात जवळची पण Delta >= 0.60 असलेली स्ट्राइक
        candidates.sort(key=lambda x: (x["dist_atm"], x["delta"]))
        chosen = candidates[0]
        chosen["source"] = "API_DELTA"
        chosen["atm"] = atm_strike
        return chosen

    # Fallback: CE साठी 1-2 स्ट्राइक ITM (ATM - step), PE साठी ITM (ATM + step)
    fallback_strike = atm_strike - step if option_type == "CE" else atm_strike + step
    return {
        "strike": fallback_strike,
        "delta": 0.60,
        "iv": 0.0,
        "ltp": 0.0,
        "atm": atm_strike,
        "source": "ATM_ITM_FALLBACK",
    }


def run_once() -> None:
    smart_api = connect_angel_one()
    df = fetch_5m_candles(smart_api, UNDERLYING["exchange"], UNDERLYING["symboltoken"], days_back=2)
    if df.empty:
        print("[INFO] 5m कॅण्डल डेटा मिळाला नाही.")
        return

    signal = detect_latest_signal(df)
    if not signal:
        print("[INFO] आजच्या 5m चार्टवर नवीन 10 EMA Breakout सेटअप नाही.")
        return

    opt = select_strike_delta_060(smart_api, signal["spot"], signal["option_type"])
    entry_price = opt["ltp"] if opt["ltp"] > 0 else signal["spot"]
    # पर्यायी SL: प्रीमियम उपलब्ध असल्यास ~25% किंवा स्पॉट 10 EMA संदर्भ
    sl_price = round(entry_price * 0.75, 2) if opt["ltp"] > 0 else signal["spot_sl_ema10"]
    t1 = round(entry_price + (entry_price - sl_price) * 1.0, 2)
    t2 = round(entry_price + (entry_price - sl_price) * 2.0, 2)

    iv_note = f"IV: {opt['iv']}%" if opt["iv"] > 0 else "IV: N/A"
    msg = (
        f"<b>10 EMA + Delta ≥ 0.60 Alert</b>\n"
        f"Underlying: <b>{UNDERLYING['name']}</b> ({signal['time']} IST)\n"
        f"ATM: <code>{opt['atm']}</code> | Strike: <b>{opt['strike']} {signal['option_type']}</b>\n"
        f"Delta: <code>{opt['delta']}</code> | {iv_note} ({opt['source']})\n"
        f"Entry Ref: <code>{round(entry_price, 2)}</code>\n"
        f"SL Ref: <code>{sl_price}</code>\n"
        f"Targets: 1:1 <code>{t1}</code> | 1:2 <code>{t2}</code>\n"
        f"Spot 10 EMA SL Ref: <code>{signal['spot_sl_ema10']}</code>"
    )
    send_telegram_alert(msg)


if __name__ == "__main__":
    run_once()
