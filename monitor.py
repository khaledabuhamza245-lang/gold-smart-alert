"""مراقبة الذهب (GC=F) على فريم 15 دقيقة وإرسال إشارات التداول إلى تيليجرام."""

import os
import sys
import time
from pathlib import Path

import pandas as pd
import requests
import yfinance as yf
from ta.momentum import RSIIndicator
from ta.trend import ADXIndicator, EMAIndicator
from ta.volatility import AverageTrueRange

SYMBOL = "GC=F"
PERIOD = "5d"
CANDLE = pd.Timedelta(minutes=15)
# بيانات COMEX على Yahoo متأخرة 10 دقائق، فلا تكتمل الشمعة لدينا لحظة إغلاقها.
DATA_DELAY = pd.Timedelta(minutes=10)
# عدد الشموع المغلقة التي تُفحص في كل تشغيل، تعويضاً عن تأخر جدولة GitHub.
LOOKBACK = 3
# لا نرسل إشارة مضى على إغلاق شمعتها أكثر من هذا (مثل إشارة ما قبل إغلاق السوق).
MAX_CANDLE_AGE = pd.Timedelta(minutes=60)
MIN_CANDLES = 201

ADX_MIN = 25
RSI_MID = 50
SL_ATR = 1.0
TP_ATR = 2.5

BALANCE = 108.0
LOT = 0.01
OUNCES = LOT * 100  # اللوت القياسي = 100 أونصة
MAX_SL_DISTANCE = 4.50

STATE_FILE = Path(__file__).with_name("last_signal.txt")


def fetch_candles(attempts=3):
    error = "لا توجد بيانات"
    for attempt in range(attempts):
        if attempt:
            time.sleep(5 * attempt)
        try:
            df = yf.Ticker(SYMBOL).history(period=PERIOD, interval="15m", auto_adjust=False)
            if not df.empty:
                df.index = df.index.tz_convert("UTC")
                return df[["Open", "High", "Low", "Close"]].dropna()
        except Exception as exc:
            error = exc
    raise RuntimeError(f"تعذر جلب بيانات {SYMBOL}: {error}")


def closed_candles(df, now):
    """يستبعد الشمعة الجارية والشمعة التي لم تكتمل بياناتها المتأخرة بعد."""
    df = df[df.index == df.index.floor(CANDLE)]
    return df[df.index + CANDLE + DATA_DELAY <= now]


def add_indicators(df):
    df = df.copy()
    high, low, close = df["High"], df["Low"], df["Close"]
    for span in (9, 21, 200):
        df[f"EMA{span}"] = EMAIndicator(close, span).ema_indicator()
    df["RSI"] = RSIIndicator(close, 14).rsi()
    df["ADX"] = ADXIndicator(high, low, close, 14).adx()
    df["ATR"] = AverageTrueRange(high, low, close, 14).average_true_range()
    return df


def detect_signal(prev, last):
    """يعيد BUY أو SELL أو None اعتماداً على آخر شمعتين مغلقتين."""
    if not last["ADX"] > ADX_MIN:
        return None
    crossed_up = prev["EMA9"] <= prev["EMA21"] and last["EMA9"] > last["EMA21"]
    crossed_down = prev["EMA9"] >= prev["EMA21"] and last["EMA9"] < last["EMA21"]
    if crossed_up and last["Close"] > last["EMA200"] and last["RSI"] > RSI_MID:
        return "BUY"
    if crossed_down and last["Close"] < last["EMA200"] and last["RSI"] < RSI_MID:
        return "SELL"
    return None


def market_summary(last):
    return (
        f"📊 EMA9: {last['EMA9']:.2f} | EMA21: {last['EMA21']:.2f} | EMA200: {last['EMA200']:.2f}\n"
        f"RSI: {last['RSI']:.1f} | ADX: {last['ADX']:.1f} | ATR: {last['ATR']:.2f}\n"
        f"🕒 إغلاق الشمعة: {last.name + CANDLE:%Y-%m-%d %H:%M} UTC"
    )


def build_message(signal, last, now):
    side = 1 if signal == "BUY" else -1
    title = "🟢 إشارة شراء (BUY)" if signal == "BUY" else "🔴 إشارة بيع (SELL)"
    entry = last["Close"]
    sl_dist = SL_ATR * last["ATR"]
    tp_dist = TP_ATR * last["ATR"]
    risk, reward = sl_dist * OUNCES, tp_dist * OUNCES
    lines = [
        f"{title} - الذهب {SYMBOL} | 15 دقيقة",
        "",
        f"💰 الدخول: {entry:.2f}",
        f"🛑 وقف الخسارة: {entry - side * sl_dist:.2f} (مسافة {sl_dist:.2f}$)",
        f"🎯 جني الأرباح: {entry + side * tp_dist:.2f} (مسافة {tp_dist:.2f}$)",
        "",
        f"💼 الحساب: {BALANCE:.0f}$ | اللوت: {LOT}",
        f"المخاطرة: {risk:.2f}$ ({risk / BALANCE:.1%}) | الربح المتوقع: {reward:.2f}$",
    ]
    if sl_dist > MAX_SL_DISTANCE:
        lines.append("⚠️ تنبيه: التذبذب مرتفع، المخاطرة تتجاوز 4.5$")
    lines += [
        "",
        market_summary(last),
        f"⏱️ مضى على إغلاق الشمعة {(now - last.name - CANDLE) // pd.Timedelta(minutes=1)} دقيقة؛ تحقق من السعر الحالي.",
        "ℹ️ الأسعار من العقود الآجلة؛ عند التنفيذ على XAUUSD طبّق المسافات على سعر وسيطك.",
    ]
    return "\n".join(lines)


def send_telegram(text):
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        raise RuntimeError("المتغيران TELEGRAM_BOT_TOKEN و TELEGRAM_CHAT_ID مطلوبان")
    try:
        response = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": text},
            timeout=20,
        )
    except requests.RequestException as exc:
        # نص الخطأ الأصلي يحتوي الرابط وبداخله التوكن، فلا نطبعه.
        raise RuntimeError(f"تعذر الاتصال بتيليجرام: {type(exc).__name__}") from None
    if not response.ok:
        raise RuntimeError(f"رفض تيليجرام الرسالة: {response.status_code} {response.text}")


def last_sent_time():
    """وقت شمعة آخر إشارة أُرسلت، أو None إن لم تُرسل أي إشارة بعد."""
    if not STATE_FILE.exists():
        return None
    content = STATE_FILE.read_text(encoding="utf-8").split()
    return pd.Timestamp(content[0]) if content else None


def pending_signals(df, now, sent_until):
    """إشارات آخر LOOKBACK شموع التي لم تُرسل بعد، من الأقدم إلى الأحدث."""
    signals = []
    for i in range(-LOOKBACK, 0):
        candle = df.iloc[i]
        if now - (candle.name + CANDLE) > MAX_CANDLE_AGE:
            continue
        if sent_until is not None and candle.name <= sent_until:
            continue
        signal = detect_signal(df.iloc[i - 1], candle)
        if signal:
            signals.append((signal, candle))
    return signals


def main():
    now = pd.Timestamp.now(tz="UTC")
    df = closed_candles(fetch_candles(), now)
    if len(df) < MIN_CANDLES:
        raise RuntimeError(f"عدد الشموع غير كافٍ لحساب EMA 200: {len(df)}")

    df = add_indicators(df)
    last = df.iloc[-1]
    print(f"آخر شمعة مغلقة: {last.name} | الإغلاق: {last['Close']:.2f}")
    print(market_summary(last))

    if os.environ.get("SEND_TEST", "").lower() == "true":
        send_telegram(
            f"✅ رسالة اختبار: بوت الذهب يعمل\n\n💰 آخر إغلاق: {last['Close']:.2f}\n{market_summary(last)}"
        )
        print("أُرسلت رسالة الاختبار.")

    signals = pending_signals(df, now, last_sent_time())
    if not signals:
        print(f"لا توجد إشارة جديدة في آخر {LOOKBACK} شموع.")
    for signal, candle in signals:
        send_telegram(build_message(signal, candle, now))
        STATE_FILE.write_text(f"{candle.name.isoformat()} {signal}\n", encoding="utf-8")
        print(f"أُرسلت إشارة {signal} لشمعة {candle.name}.")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    try:
        main()
    except RuntimeError as exc:
        sys.exit(f"خطأ: {exc}")
