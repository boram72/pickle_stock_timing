import json
import math
import os
import sqlite3
import time
import urllib.parse
from datetime import datetime, timezone, timedelta

import requests
from flask import Flask, jsonify, request

app = Flask(__name__)

KST = timezone(timedelta(hours=9))
DATA_DIR = os.environ.get("DATA_DIR") or os.getcwd()
DB_PATH = os.path.join(DATA_DIR, "stock_timing.db")
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; PickleStockTiming/1.0)"}

DEFAULT_WATCHLIST = [
    {"symbol": "005930.KS", "name": "삼성전자", "market": "KR", "exchange": "KOSPI"},
    {"symbol": "000660.KS", "name": "SK하이닉스", "market": "KR", "exchange": "KOSPI"},
    {"symbol": "229200.KS", "name": "KODEX 코스닥150", "market": "KR", "exchange": "KOSPI"},
    {"symbol": "035420.KS", "name": "NAVER", "market": "KR", "exchange": "KOSPI"},
    {"symbol": "005380.KS", "name": "현대차", "market": "KR", "exchange": "KOSPI"},
    {"symbol": "GOOGL", "name": "Alphabet", "market": "US", "exchange": "NASDAQ"},
    {"symbol": "NVDA", "name": "NVIDIA", "market": "US", "exchange": "NASDAQ"},
    {"symbol": "AAPL", "name": "Apple", "market": "US", "exchange": "NASDAQ"},
    {"symbol": "MSFT", "name": "Microsoft", "market": "US", "exchange": "NASDAQ"},
    {"symbol": "TSLA", "name": "Tesla", "market": "US", "exchange": "NASDAQ"},
    {"symbol": "AMZN", "name": "Amazon", "market": "US", "exchange": "NASDAQ"},
    {"symbol": "QQQ", "name": "Invesco QQQ", "market": "US", "exchange": "NASDAQ"},
]

CACHE_TTL_STOCK = 600   # 10 min
CACHE_TTL_MACRO = 600   # 10 min


def get_db():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS watchlist (
            symbol TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            market TEXT NOT NULL,
            exchange TEXT NOT NULL,
            pos INTEGER NOT NULL DEFAULT 0
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS cache (
            key TEXT PRIMARY KEY,
            payload TEXT NOT NULL,
            ts INTEGER NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
    """)
    cnt = conn.execute("SELECT COUNT(*) FROM watchlist").fetchone()[0]
    if cnt == 0:
        for i, it in enumerate(DEFAULT_WATCHLIST):
            conn.execute(
                "INSERT OR IGNORE INTO watchlist (symbol, name, market, exchange, pos) VALUES (?, ?, ?, ?, ?)",
                (it["symbol"], it["name"], it["market"], it["exchange"], i),
            )
    conn.commit()
    return conn


def get_watchlist(conn):
    rows = conn.execute(
        "SELECT symbol, name, market, exchange FROM watchlist ORDER BY pos ASC, symbol ASC"
    ).fetchall()
    return [dict(r) for r in rows]


def cache_get(conn, key, ttl):
    row = conn.execute("SELECT payload, ts FROM cache WHERE key = ?", (key,)).fetchone()
    if row and (time.time() - row["ts"]) < ttl:
        return json.loads(row["payload"])
    return None


def cache_get_stale(conn, key):
    row = conn.execute("SELECT payload FROM cache WHERE key = ?", (key,)).fetchone()
    if row:
        return json.loads(row["payload"])
    return None


def cache_set(conn, key, data):
    conn.execute(
        "INSERT OR REPLACE INTO cache (key, payload, ts) VALUES (?, ?, ?)",
        (key, json.dumps(data, ensure_ascii=False), int(time.time())),
    )
    conn.commit()


def clamp(v, lo, hi):
    return max(lo, min(hi, v))


def safe_round(v, d=2):
    if v is None or (isinstance(v, float) and (math.isnan(v) or math.isinf(v))):
        return None
    return round(float(v), d)


def fmt_won_or_usd(v, currency):
    if v is None:
        return "-"
    if currency == "KRW":
        return f"₩{int(round(v)):,}"
    return f"${v:,.2f}"


def fetch_yahoo_bars(symbol, range_str="2y", interval="1d"):
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(symbol)}?range={range_str}&interval={interval}"
    r = requests.get(url, headers=HEADERS, timeout=7)
    if not r.ok:
        raise ValueError(f"Yahoo HTTP {r.status_code} for {symbol}")
    data = r.json()
    results = data.get("chart", {}).get("result")
    if not results:
        raise ValueError(f"No chart data for {symbol}")
    res = results[0]
    meta = res.get("meta", {})
    timestamps = res.get("timestamp") or []
    quote = (res.get("indicators", {}).get("quote") or [{}])[0]
    opens = quote.get("open") or []
    highs = quote.get("high") or []
    lows = quote.get("low") or []
    closes = quote.get("close") or []
    vols = quote.get("volume") or []

    bars = []
    for i, ts in enumerate(timestamps):
        c = closes[i] if i < len(closes) else None
        o = opens[i] if i < len(opens) else None
        h = highs[i] if i < len(highs) else None
        l = lows[i] if i < len(lows) else None
        v = vols[i] if i < len(vols) else 0
        if c is None or o is None or h is None or l is None:
            continue
        dt = datetime.fromtimestamp(ts, KST).strftime("%Y-%m-%d")
        bars.append({
            "t": dt,
            "o": float(o),
            "h": float(h),
            "l": float(l),
            "c": float(c),
            "v": float(v or 0),
        })
    if len(bars) < 25:
        raise ValueError(f"Insufficient bars ({len(bars)}) for {symbol}")
    return meta, bars


def compute_indicators(bars):
    closes = [b["c"] for b in bars]
    highs = [b["h"] for b in bars]
    lows = [b["l"] for b in bars]
    n = len(bars)

    def sma_at(arr, i, w):
        if i + 1 < w:
            return None
        return sum(arr[i - w + 1 : i + 1]) / w

    # RSI(14) Wilder
    rsi = [None] * n
    if n > 14:
        gains = []
        losses = []
        for i in range(1, 15):
            diff = closes[i] - closes[i - 1]
            gains.append(max(diff, 0.0))
            losses.append(max(-diff, 0.0))
        avg_g = sum(gains) / 14.0
        avg_l = sum(losses) / 14.0
        rsi[14] = 100.0 if avg_l == 0 else 100.0 - (100.0 / (1.0 + avg_g / avg_l))
        for i in range(15, n):
            diff = closes[i] - closes[i - 1]
            g = max(diff, 0.0)
            l = max(-diff, 0.0)
            avg_g = (avg_g * 13.0 + g) / 14.0
            avg_l = (avg_l * 13.0 + l) / 14.0
            rsi[i] = 100.0 if avg_l == 0 else 100.0 - (100.0 / (1.0 + avg_g / avg_l))

    # ATR(14)
    atr = [None] * n
    trs = [0.0] * n
    for i in range(1, n):
        trs[i] = max(
            highs[i] - lows[i],
            abs(highs[i] - closes[i - 1]),
            abs(lows[i] - closes[i - 1]),
        )
    if n > 14:
        atr[14] = sum(trs[1:15]) / 14.0
        for i in range(15, n):
            atr[i] = (atr[i - 1] * 13.0 + trs[i]) / 14.0

    # MACD (12, 26, 9) & Oscillator (Histogram)
    def ema_series(arr, period):
        out = [None] * len(arr)
        if len(arr) < period:
            return out
        k = 2.0 / (period + 1.0)
        seed = sum(arr[:period]) / period
        out[period - 1] = seed
        prev = seed
        for i in range(period, len(arr)):
            cur = arr[i] * k + prev * (1.0 - k)
            out[i] = cur
            prev = cur
        return out

    ema12 = ema_series(closes, 12)
    ema26 = ema_series(closes, 26)
    macd_line = [
        (ema12[i] - ema26[i]) if (ema12[i] is not None and ema26[i] is not None) else None
        for i in range(n)
    ]
    macd_sig = [None] * n
    macd_osc = [None] * n
    valid_macd = [(i, v) for i, v in enumerate(macd_line) if v is not None]
    if len(valid_macd) >= 9:
        k9 = 2.0 / 10.0
        seed_sig = sum(v for _, v in valid_macd[:9]) / 9.0
        idx_seed = valid_macd[8][0]
        macd_sig[idx_seed] = seed_sig
        macd_osc[idx_seed] = macd_line[idx_seed] - seed_sig
        prev_sig = seed_sig
        for idx_m, val_m in valid_macd[9:]:
            cur_sig = val_m * k9 + prev_sig * (1.0 - k9)
            macd_sig[idx_m] = cur_sig
            macd_osc[idx_m] = val_m - cur_sig
            prev_sig = cur_sig

    # Enrich each bar
    enriched = []
    signals = []
    last_buy_i = -999
    last_sell_i = -999

    for i in range(n):
        c = closes[i]
        ma5 = sma_at(closes, i, 5)
        ma20 = sma_at(closes, i, 20)
        ma60 = sma_at(closes, i, 60)
        ma100 = sma_at(closes, i, 100)

        bbu = bbl = pct_b = None
        if ma20 is not None:
            sl = closes[i - 19 : i + 1]
            var = sum((x - ma20) ** 2 for x in sl) / 20.0
            sd = math.sqrt(var)
            bbu = ma20 + 2.0 * sd
            bbl = ma20 - 2.0 * sd
            pct_b = ((c - bbl) / (bbu - bbl) * 100.0) if (bbu - bbl) > 0 else 50.0

        # Stochastic %K (14) smoothed 3
        stoch = None
        if i >= 16:
            k_vals = []
            for j in range(i - 2, i + 1):
                hh = max(highs[j - 13 : j + 1])
                ll = min(lows[j - 13 : j + 1])
                k_vals.append(((closes[j] - ll) / (hh - ll) * 100.0) if hh > ll else 50.0)
            stoch = sum(k_vals) / 3.0

        # CCI(20)
        cci = None
        if i >= 19:
            tps = [(highs[j] + lows[j] + closes[j]) / 3.0 for j in range(i - 19, i + 1)]
            tp_ma = sum(tps) / 20.0
            md = sum(abs(x - tp_ma) for x in tps) / 20.0
            cci = ((tps[-1] - tp_ma) / (0.015 * md)) if md > 0 else 0.0

        r = rsi[i]
        row = {
            "t": bars[i]["t"],
            "o": safe_round(bars[i]["o"], 2),
            "h": safe_round(bars[i]["h"], 2),
            "l": safe_round(bars[i]["l"], 2),
            "c": safe_round(c, 2),
            "v": bars[i]["v"],
            "ma5": safe_round(ma5, 2),
            "ma20": safe_round(ma20, 2),
            "ma60": safe_round(ma60, 2),
            "ma100": safe_round(ma100, 2),
            "bbu": safe_round(bbu, 2),
            "bbl": safe_round(bbl, 2),
            "rsi": safe_round(r, 1),
            "pct_b": safe_round(pct_b, 1),
            "stoch": safe_round(stoch, 1),
            "cci": safe_round(cci, 1),
            "atr": safe_round(atr[i], 2),
            "macd": safe_round(macd_line[i], 2),
            "msig": safe_round(macd_sig[i], 2),
            "mosc": safe_round(macd_osc[i], 2),
        }
        enriched.append(row)

        if pct_b is not None and stoch is not None and cci is not None and r is not None:
            above100_i = (ma100 is not None and c >= ma100)
            if above100_i:
                buy_cnt = sum([pct_b <= 12.0, stoch <= 22.0, cci <= -100.0, r <= 36.0])
                buy_tag = "매수(눌림)"
            else:
                buy_cnt = sum([pct_b <= 2.0, stoch <= 15.0, cci <= -130.0, r <= 28.0])
                buy_tag = "매수(패닉)"
            sell_cnt = sum([pct_b >= 96.0, stoch >= 88.0, cci >= 140.0, r >= 75.0])
            if buy_cnt == 4 and (i - last_buy_i) >= 10:
                signals.append({"orig_idx": i, "t": row["t"], "type": "BUY", "price": row["c"], "tag": buy_tag})
                last_buy_i = i
            elif sell_cnt >= 3 and (i - last_sell_i) >= 10:
                signals.append({"orig_idx": i, "t": row["t"], "type": "SELL", "price": row["c"], "tag": "매도(과열)"})
                last_sell_i = i

    return enriched, signals


def compute_weekly_ma20(bars):
    weeks = {}
    order = []
    for b in bars:
        dt = datetime.strptime(b["t"], "%Y-%m-%d")
        wk = dt.isocalendar()[:2]
        if wk not in weeks:
            order.append(wk)
        weeks[wk] = b["c"]
    w_closes = [weeks[wk] for wk in order]
    if len(w_closes) < 20:
        return None, len(w_closes)
    return sum(w_closes[-20:]) / 20.0, len(w_closes)


def build_proxy_fng(bars, name, note):
    enriched, _ = compute_indicators(bars)
    tail = enriched[-60:]
    if not tail:
        return None
    hist = []
    for i in range(max(0, len(enriched) - 30), len(enriched)):
        b = enriched[i]
        c = b["c"]
        r = b["rsi"] if b["rsi"] is not None else 50.0
        ma20 = b["ma20"] if b["ma20"] is not None else c
        ma60 = b["ma60"] if b["ma60"] is not None else c
        mom20 = (c / ma20 - 1.0) * 100.0 if ma20 else 0.0
        mom60 = (c / ma60 - 1.0) * 100.0 if ma60 else 0.0
        s = int(round(clamp(0.45 * r + 0.30 * (50 + mom20 * 5.0) + 0.25 * (50 + mom60 * 3.0), 5, 95)))
        hist.append({"t": b["t"], "s": s})
    score = hist[-1]["s"]
    prev = hist[-2]["s"] if len(hist) >= 2 else score
    week = hist[-6]["s"] if len(hist) >= 6 else score
    month = hist[0]["s"]
    scores = [p["s"] for p in hist]
    if score <= 24:
        rating, label = "극단적 공포", "과매도 패닉"
    elif score <= 44:
        rating, label = "공포", "방어 우위"
    elif score <= 55:
        rating, label = "중립", "관망 균형"
    elif score <= 74:
        rating, label = "탐욕", "위험선호"
    else:
        rating, label = "극단적 탐욕", "과열 주의"

    last = enriched[-1]
    c = last["c"]
    ma20 = last["ma20"] or c
    ma60 = last["ma60"] or c
    rsi_s = int(round(clamp(last["rsi"] if last["rsi"] is not None else 50, 0, 100)))
    m20_s = int(round(clamp(50 + (c / ma20 - 1.0) * 500, 0, 100)))
    m60_s = int(round(clamp(50 + (c / ma60 - 1.0) * 300, 0, 100)))
    pb_s = int(round(clamp(last["pct_b"] if last["pct_b"] is not None else 50, 0, 100)))

    return {
        "score": score,
        "rating": rating,
        "label": label,
        "prev": prev,
        "week": week,
        "month": month,
        "year": round(sum(scores) / len(scores)),
        "min": min(scores),
        "avg": round(sum(scores) / len(scores)),
        "max": max(scores),
        "as_of": last["t"],
        "axes": [
            {"name": "모멘텀 (20일선 대비)", "score": m20_s},
            {"name": "추세 강도 (60일선 대비)", "score": m60_s},
            {"name": "RSI(14) 심리", "score": rsi_s},
            {"name": "볼린저 위치(%B)", "score": pb_s},
        ],
        "history": hist,
        "note": note,
    }


def fetch_macro_data(conn, force=False):
    if not force:
        cached = cache_get(conn, "macro", CACHE_TTL_MACRO)
        if cached:
            return cached

    def quick_quote(sym):
        meta, bars = fetch_yahoo_bars(sym, range_str="6mo", interval="1d")
        c = bars[-1]["c"]
        prev = bars[-2]["c"] if len(bars) >= 2 else c
        chg = c - prev
        chg_pct = (chg / prev * 100.0) if prev else 0.0
        return meta, bars, c, chg, chg_pct

    try:
        indices = []
        index_bars = {}
        for sym, name, mkt in [
            ("^KS11", "코스피", "KR"),
            ("^KQ11", "코스닥", "KR"),
            ("^IXIC", "나스닥", "US"),
            ("^DJI", "다우존스", "US"),
        ]:
            _, bars, c, chg, chg_pct = quick_quote(sym)
            indices.append({
                "symbol": sym,
                "name": name,
                "market": mkt,
                "price": safe_round(c, 2),
                "chg": safe_round(chg, 2),
                "chg_pct": safe_round(chg_pct, 2),
            })
            index_bars[sym] = bars

        _, _, vix_val, _, vix_chg = quick_quote("^VIX")
        _, _, dxy_val, _, dxy_chg = quick_quote("DX-Y.NYB")
        _, _, tnx_val, _, tnx_chg = quick_quote("^TNX")
        _, _, btc_val, _, btc_chg = quick_quote("BTC-USD")
        _, _, fx_val, _, _ = quick_quote("KRW=X")
        _, qqq_bars, qqq_price, _, _ = quick_quote("QQQ")

        qqq_enr, _ = compute_indicators(qqq_bars)
        qqq_last = qqq_enr[-1]
        qqq_ma20 = qqq_last["ma20"] or qqq_price
        qqq_ma60 = qqq_last["ma60"] or qqq_price
        qqq_ma100 = qqq_last["ma100"] or qqq_price
        qqq_above100 = qqq_price >= qqq_ma100

        escape_reasons = []
        if vix_val >= 22:
            escape_reasons.append(f"VIX {vix_val:.2f}≥22")
        if dxy_val >= 106:
            escape_reasons.append(f"DXY {dxy_val:.2f}≥106")
        if tnx_val >= 4.5:
            escape_reasons.append(f"미10년물 {tnx_val:.3f}%≥4.5%")
        if not qqq_above100:
            escape_reasons.append("QQQ 100일선 하회")

        escape_stage = max(1, min(4, len(escape_reasons)))
        if escape_stage == 1:
            badge, env_label, escape_desc = "정상 · 추세 우호", "위험선호 · 분할 접근", "현금 15~25% · 정상 비중 운용"
        elif escape_stage == 2:
            badge, env_label, escape_desc = "주의 · 비중 조절", "경계 · 선별 진입", "현금 40~50% · 신규 비중 50% 이하"
        elif escape_stage == 3:
            badge, env_label, escape_desc = "강력 방어 · 현금 확대", "현금 방어 · 관망", "현금 50~65% · 신규 비중 30% 이하"
        else:
            badge, env_label, escape_desc = "비상 방어 · 진입 중단", "극단 방어 · 관망", "현금 70%+ · 패닉 4/4 외 금지"

        recovery_stage = sum([qqq_price >= qqq_ma20, qqq_price >= qqq_ma60, qqq_above100])
        recovery_stage = max(1, recovery_stage) if recovery_stage == 0 else recovery_stage
        recovery_desc = {
            1: "반등 확인 전까지 대기",
            2: "단기 회복 진행 · 분할 접근",
            3: "추세 회복 완료 · 정상 비중 복귀",
        }.get(recovery_stage, "반등 확인 전까지 대기")

        env_score = int(round(clamp(100 - (len(escape_reasons) * 19) - max(0, vix_val - 15) * 1.4, 10, 95)))

        # Crypto Fear & Greed (official alternative.me)
        crypto_fng = None
        try:
            rc = requests.get("https://api.alternative.me/fng/?limit=30", timeout=5)
            if rc.ok:
                items = rc.json().get("data") or []
                if items:
                    scores = [int(x["value"]) for x in items]
                    cur = scores[0]
                    hist = [
                        {"t": datetime.fromtimestamp(int(x["timestamp"]), KST).strftime("%Y-%m-%d"), "s": int(x["value"])}
                        for x in reversed(items)
                    ]
                    if cur <= 24:
                        kr_r, kr_l = "극단적 공포", "패닉 투매 구간"
                    elif cur <= 44:
                        kr_r, kr_l = "공포", "위험회피"
                    elif cur <= 55:
                        kr_r, kr_l = "중립", "관망 균형"
                    elif cur <= 74:
                        kr_r, kr_l = "탐욕", "매수 과열"
                    else:
                        kr_r, kr_l = "극단적 탐욕", "과열 경고"
                    crypto_fng = {
                        "score": cur,
                        "rating": kr_r,
                        "label": kr_l,
                        "prev": scores[1] if len(scores) > 1 else cur,
                        "week": scores[6] if len(scores) > 6 else cur,
                        "month": scores[-1],
                        "year": round(sum(scores) / len(scores)),
                        "min": min(scores),
                        "avg": round(sum(scores) / len(scores)),
                        "max": max(scores),
                        "as_of": hist[-1]["t"],
                        "axes": [{"name": "Alternative.me 실시간 지수", "score": cur}],
                        "history": hist,
                        "note": "출처: alternative.me 암호화폐 공포·탐욕 지수 (실시간)",
                    }
        except Exception:
            crypto_fng = None

        proxy_note = "실제 Yahoo Finance 지수의 모멘텀(20·60일선)·RSI(14)·볼린저 %B로 산출한 자체 공포·탐욕 추정치입니다."
        fng = {
            "KOSPI": build_proxy_fng(index_bars["^KS11"], "코스피", proxy_note),
            "KOSDAQ": build_proxy_fng(index_bars["^KQ11"], "코스닥", proxy_note),
            "NASDAQ": build_proxy_fng(index_bars["^IXIC"], "나스닥", proxy_note),
            "DOW": build_proxy_fng(index_bars["^DJI"], "다우존스", proxy_note),
        }
        if crypto_fng:
            fng["CRYPTO"] = crypto_fng
        else:
            fng["CRYPTO"] = fng["NASDAQ"]

        data = {
            "indices": indices,
            "defense": {
                "badge": badge,
                "env_score": env_score,
                "env_label": env_label,
                "escape_stage": escape_stage,
                "escape_reasons": escape_reasons,
                "escape_desc": escape_desc,
                "recovery_stage": recovery_stage,
                "recovery_desc": recovery_desc,
                "vix": {
                    "val": safe_round(vix_val, 2),
                    "chg": safe_round(vix_chg, 2),
                    "tag": "고변동 경고" if vix_val >= 22 else ("주의" if vix_val >= 18 else "안정"),
                    "desc": "22 이상 고변동 · 18 미만 안정",
                },
                "dxy": {
                    "val": safe_round(dxy_val, 2),
                    "chg": safe_round(dxy_chg, 2),
                    "tag": "106 저항 돌파" if dxy_val >= 106 else "중립",
                    "desc": "106 이상 — 달러 강세 압박",
                },
                "tnx": {
                    "val": safe_round(tnx_val, 3),
                    "chg": safe_round(tnx_chg, 2),
                    "tag": "긴축 압박" if tnx_val >= 4.5 else "안정권",
                    "desc": "4.5% 이상 — 성장주 할인율 부담",
                },
                "btc": {
                    "val": safe_round(btc_val, 0),
                    "chg": safe_round(btc_chg, 2),
                    "krw": int(round(btc_val * fx_val)),
                    "fx": safe_round(fx_val, 1),
                    "tag": "위험선호 양호" if btc_chg >= 0 else "위험회피",
                    "desc": f"원화 약 ₩{int(round(btc_val * fx_val)):,} · 환율 {fx_val:,.1f}",
                },
                "qqq": {
                    "price": safe_round(qqq_price, 2),
                    "ma100": safe_round(qqq_ma100, 2),
                    "status": "100일선 상회" if qqq_above100 else "100일선 하회",
                },
            },
            "fng": fng,
            "updated_at": qqq_last["t"],
        }
        cache_set(conn, "macro", data)
        return data
    except Exception:
        stale = cache_get_stale(conn, "macro")
        if stale:
            return stale
        raise


def build_stock_payload(conn, symbol, display_name=None, macro=None, force=False):
    cache_key = f"stock:{symbol}"
    if not force:
        cached = cache_get(conn, cache_key, CACHE_TTL_STOCK)
        if cached:
            if display_name:
                cached["name"] = display_name
            return cached

    try:
        meta, raw_bars = fetch_yahoo_bars(symbol, range_str="2y", interval="1d")
        enriched, all_signals = compute_indicators(raw_bars)
        view_len = min(180, len(enriched))
        offset = len(enriched) - view_len
        view_bars = enriched[offset:]

        chart_signals = []
        for s in all_signals:
            if s["orig_idx"] >= offset:
                chart_signals.append({
                    "idx": s["orig_idx"] - offset,
                    "t": s["t"],
                    "type": s["type"],
                    "price": s["price"],
                    "tag": s["tag"],
                })
        recent_signals = list(reversed(chart_signals[-6:]))

        last = enriched[-1]
        prev = enriched[-2] if len(enriched) >= 2 else last
        price = last["c"]
        chg = price - prev["c"]
        chg_pct = (chg / prev["c"] * 100.0) if prev["c"] else 0.0

        currency = meta.get("currency") or ("KRW" if symbol.endswith((".KS", ".KQ")) else "USD")
        market = "KR" if symbol.endswith((".KS", ".KQ")) else "US"
        exchange = meta.get("fullExchangeName") or meta.get("exchangeName") or ("KRX" if market == "KR" else "US")
        name = display_name or meta.get("shortName") or meta.get("longName") or symbol

        ma20 = last["ma20"] or price
        ma60 = last["ma60"] or price
        ma100 = last["ma100"] or price
        bbu = last["bbu"] or price * 1.05
        bbl = last["bbl"] or price * 0.95
        atr = last["atr"] or price * 0.03
        atr_pct = (atr / price * 100.0) if price else 3.0
        pct_b = last["pct_b"] if last["pct_b"] is not None else 50.0
        stoch = last["stoch"] if last["stoch"] is not None else 50.0
        cci = last["cci"] if last["cci"] is not None else 0.0
        rsi_val = last["rsi"] if last["rsi"] is not None else 50.0

        # Weekly 20-week MA filter
        wma20, week_cnt = compute_weekly_ma20(raw_bars)
        above_wma20 = (price >= wma20) if wma20 is not None else True
        wma20_gap = ((price / wma20 - 1.0) * 100.0) if wma20 else None

        # 2-tier Buy/Sell conditions based on 100-day MA + sell 10-bar cooldown
        above_ma100 = price >= ma100
        if above_ma100:
            buy_conds = [
                {"label": "볼린저 %B ≤ 12", "val": safe_round(pct_b, 1), "ok": pct_b <= 12.0},
                {"label": "스토캐스틱 ≤ 22", "val": safe_round(stoch, 1), "ok": stoch <= 22.0},
                {"label": "CCI ≤ -100", "val": safe_round(cci, 1), "ok": cci <= -100.0},
                {"label": "RSI ≤ 36", "val": safe_round(rsi_val, 1), "ok": rsi_val <= 36.0},
            ]
            buy_tier_label = "눌림 완화 (100일선 위)"
        else:
            buy_conds = [
                {"label": "볼린저 %B ≤ 2", "val": safe_round(pct_b, 1), "ok": pct_b <= 2.0},
                {"label": "스토캐스틱 ≤ 15", "val": safe_round(stoch, 1), "ok": stoch <= 15.0},
                {"label": "CCI ≤ -130", "val": safe_round(cci, 1), "ok": cci <= -130.0},
                {"label": "RSI ≤ 28", "val": safe_round(rsi_val, 1), "ok": rsi_val <= 28.0},
            ]
            buy_tier_label = "패닉 엄격 (100일선 아래)"
        sell_conds = [
            {"label": "볼린저 %B ≥ 96", "val": safe_round(pct_b, 1), "ok": pct_b >= 96.0},
            {"label": "스토캐스틱 ≥ 88", "val": safe_round(stoch, 1), "ok": stoch >= 88.0},
            {"label": "CCI ≥ +140", "val": safe_round(cci, 1), "ok": cci >= 140.0},
            {"label": "RSI ≥ 75", "val": safe_round(rsi_val, 1), "ok": rsi_val >= 75.0},
        ]
        buy_cnt = sum(1 for x in buy_conds if x["ok"])
        sell_cnt = sum(1 for x in sell_conds if x["ok"])

        # Price levels (buy2 = buy1 * 0.90 matching reference!)
        low20 = min(b["l"] for b in enriched[-20:])
        buy1 = min(bbl, low20, price - 1.2 * atr)
        if buy1 >= price * 0.98:
            buy1 = price * 0.92
        buy2 = buy1 * 0.90
        stop_buf = clamp(atr_pct * 0.006, 0.03, 0.06)
        stop = buy2 * (1.0 - stop_buf)
        tp1 = max(ma60, bbu, buy1 * 1.15)
        tp2 = max(ma100, tp1 * 1.04)

        rr_entry = (tp1 - buy1) / (buy1 - stop) if buy1 > stop else 0.0
        rr_now = (tp1 - price) / (price - stop) if price > stop else 0.0

        # Macro state
        esc_st = macro["defense"]["escape_stage"] if macro else 2
        vix_val = macro["defense"]["vix"]["val"] if macro else 18.0
        badge_txt = macro["defense"]["badge"] if macro else "주의 · 비중 조절"

        # 4-lens scorecard
        above_ma60 = price >= ma60
        above_ma20 = price >= ma20

        trend_score = int(round(clamp(
            20 + (30 if above_ma100 else 0) + (25 if above_ma60 else 0) + (15 if above_ma20 else 0)
            + (10 if (enriched[-1]["ma20"] or 0) >= (enriched[-6]["ma20"] or 0) else -5),
            5, 98,
        )))
        mr_score = int(round(clamp(
            50 + (50 - rsi_val) * 0.9 + (50 - pct_b) * 0.35 + (buy_cnt * 8) - (sell_cnt * 10),
            5, 98,
        )))
        avg_vol20 = sum(b["v"] for b in enriched[-20:]) / 20.0 if len(enriched) >= 20 else 1.0
        vol_ratio = (last["v"] / avg_vol20) if avg_vol20 > 0 else 1.0
        pa_score = int(round(clamp(
            45 + (15 if price >= ma60 else -5) + (10 if chg_pct > 0 else -5) + clamp((vol_ratio - 1.0) * 18, -12, 20),
            5, 98,
        )))
        macro_score = int(round(clamp(95 - (esc_st - 1) * 20 - max(0, vix_val - 18) * 1.5, 10, 95)))

        def lens_state(sc):
            if sc >= 65:
                return "매수"
            if sc <= 38:
                return "회피"
            return "대기"

        lenses = [
            {"name": "추세 추종", "score": trend_score, "state": lens_state(trend_score)},
            {"name": "평균 회귀·역발상", "score": mr_score, "state": lens_state(mr_score)},
            {"name": "수급·가격행동", "score": pa_score, "state": lens_state(pa_score)},
            {"name": "매크로·리스크", "score": macro_score, "state": lens_state(macro_score)},
        ]
        counts = {}
        for l in lenses:
            counts[l["state"]] = counts.get(l["state"], 0) + 1
        dom_state, dom_cnt = max(counts.items(), key=lambda x: x[1])
        agree_pct = int(round(dom_cnt / 4.0 * 100))
        dom_label = {"매수": "매수 우위", "대기": "대기 (관망)", "회피": "회피 (방어)"}[dom_state]

        total_score = int(round(0.28 * trend_score + 0.27 * mr_score + 0.20 * pa_score + 0.25 * macro_score))
        ma100_gap = (price / ma100 - 1.0) * 100.0 if ma100 else 0.0

        if buy_cnt == 4:
            action = "패닉 분할 매수" if not above_ma100 else "눌림 분할 매수"
            tone = "buy"
            sub = "4/4 동시 충족 · 1차 분할"
        elif sell_cnt >= 3:
            action, tone, sub = "과열 분할 매도", "sell", f"매도 {sell_cnt}/4 충족 · 10봉 쿨다운"
        elif not above_wma20:
            action, tone, sub = "관망 · 추세매수 금지", "hold", f"주봉 20주선 하회 · 4/4 극단 분할만"
        elif esc_st >= 3 and not above_ma100:
            action, tone, sub = "관망 · 현금 사수", "hold", f"탈출 {esc_st}단계 · 물타기 금지"
        elif above_ma100 and above_wma20 and total_score >= 62:
            action, tone, sub = "추세 보유 · 눌림 매수", "buy", f"100일·20주선 상회 · 비중 확대 가능"
        else:
            action, tone, sub = "중립 · 대기", "hold", f"탈출 {esc_st}단계 · 조건 확인 후 진입"

        # ATR(14) position sizing: 1% max risk / (2 * ATR%), capped at 15%
        atr_pos_raw = (50.0 / atr_pct) if atr_pct > 0 else 15.0
        atr_pos_pct = safe_round(clamp(atr_pos_raw, 1.0, 15.0), 1)
        weight = f"≤{atr_pos_pct:.1f}%"

        # No-averaging-down warning & cash ratio guide
        no_avg_warn = (not above_ma100) or (esc_st >= 2)
        if esc_st == 4:
            cash_guide = "70%+"
        elif esc_st == 3:
            cash_guide = "50~65%"
        elif esc_st == 2:
            cash_guide = "40~50%"
        elif not above_ma100:
            cash_guide = "40~50%"
        else:
            cash_guide = "15~25%"
        warn_reasons = []
        if not above_ma100:
            warn_reasons.append("100일선 하회")
        if esc_st >= 2:
            warn_reasons.append(f"탈출 {esc_st}단계")
        if not above_wma20 and wma20 is not None:
            warn_reasons.append("20주선 하회")

        # Slim bars (keep keys short to stay well inside 192KB!)
        slim_bars = [
            {
                "t": b["t"],
                "o": b["o"],
                "h": b["h"],
                "l": b["l"],
                "c": b["c"],
                "ma5": b["ma5"],
                "ma20": b["ma20"],
                "ma60": b["ma60"],
                "ma100": b["ma100"],
                "bbu": b["bbu"],
                "bbl": b["bbl"],
                "rsi": b["rsi"],
                "macd": b["macd"],
                "msig": b["msig"],
                "mosc": b["mosc"],
            }
            for b in view_bars
        ]

        data = {
            "symbol": symbol,
            "name": name,
            "market": market,
            "exchange": exchange,
            "currency": currency,
            "quote": {
                "price": safe_round(price, 2),
                "chg": safe_round(chg, 2),
                "chg_pct": safe_round(chg_pct, 2),
                "high": safe_round(last["h"], 2),
                "low": safe_round(last["l"], 2),
                "vol": int(last["v"]),
                "vol_ratio": safe_round(vol_ratio, 2),
                "as_of": last["t"],
            },
            "verdict": {
                "action": action,
                "tone": tone,
                "score": total_score,
                "sub": sub,
                "score_sub": "매수 우위" if total_score >= 62 else ("방어 우위" if total_score <= 42 else "중립 관망"),
                "buy_cnt": buy_cnt,
                "sell_cnt": sell_cnt,
                "weight": weight,
                "atr_pos_pct": atr_pos_pct,
                "atr_pos_raw": safe_round(atr_pos_raw, 1),
                "atr_pct": safe_round(atr_pct, 1),
                "wma20": safe_round(wma20, 2),
                "wma20_gap": safe_round(wma20_gap, 1),
                "above_wma20": above_wma20,
                "week_cnt": week_cnt,
                "no_avg_warn": no_avg_warn,
                "warn_reasons": warn_reasons,
                "cash_guide": cash_guide,
                "banner_title": f"탈출 {esc_st}단계 · {'100일선 상회' if above_ma100 else '100일선 하회'}",
                "banner_body": f"100일선({fmt_won_or_usd(ma100, currency)}) 대비 {ma100_gap:+.1f}% · 20주선 {fmt_won_or_usd(wma20, currency) if wma20 else '계산불가'} · 매수 {buy_cnt}/4",
            },
            "levels": {
                "buy1": safe_round(buy1, 2),
                "buy1_pct": safe_round((buy1 / price - 1.0) * 100.0, 1),
                "buy2": safe_round(buy2, 2),
                "tp1": safe_round(tp1, 2),
                "tp1_pct": safe_round((tp1 / buy1 - 1.0) * 100.0, 1),
                "tp2": safe_round(tp2, 2),
                "tp2_now_pct": safe_round((tp2 / price - 1.0) * 100.0, 1),
                "stop": safe_round(stop, 2),
                "stop_pct": safe_round((stop / price - 1.0) * 100.0, 1),
                "rr_entry": safe_round(rr_entry, 2),
                "rr_now": safe_round(rr_now, 2),
            },
            "conditions": {
                "mode": buy_tier_label,
                "buy": buy_conds,
                "sell": sell_conds,
                "note": f"4/4 동시 매수 · 3/4+ 매도 (10봉 쿨다운) · 100일선 {fmt_won_or_usd(ma100, currency)}",
            },
            "scorecard": {
                "dominant": dom_label,
                "agree_pct": agree_pct,
                "summary": f"4개 관점 중 {dom_state} {dom_cnt}개 · {badge_txt}",
                "lenses": lenses,
                "checks": [
                    {
                        "ok": price <= ma60,
                        "title": "60봉 평균 단가 기준",
                        "desc": f"평균 단가 {fmt_won_or_usd(ma60, currency)} 대비 {'아래' if price <= ma60 else '위'}",
                    },
                    {
                        "ok": above_ma100,
                        "title": "100일선 추세",
                        "desc": f"100일선 {fmt_won_or_usd(ma100, currency)} {'상회 — 추세 유지' if above_ma100 else '하회 — 보수적 접근'}",
                    },
                    {
                        "ok": vol_ratio >= 1.0,
                        "title": "거래량 확인",
                        "desc": f"20일 평균 대비 {vol_ratio:.2f}배",
                    },
                ],
                "profiles": {
                    "trend": {
                        "name": "추세추종형",
                        "fit": trend_score,
                        "cond": f"100일선({fmt_won_or_usd(ma100, currency)}) 돌파·유지 시",
                        "entry": f"{fmt_won_or_usd(ma20, currency)} 부근 안착 확인",
                        "stop": f"{fmt_won_or_usd(ma60 * 0.96, currency)} 이탈",
                        "target": "추세 홀딩 (과열 3/4 시 분할 익절)",
                    },
                    "reverse": {
                        "name": "역발상 분할형",
                        "fit": mr_score,
                        "cond": "패닉 4/4 조건 동시 충족",
                        "entry": f"1차 {fmt_won_or_usd(buy1, currency)} / 2차 {fmt_won_or_usd(buy2, currency)}",
                        "stop": f"{fmt_won_or_usd(stop, currency)} 종가 이탈",
                        "target": f"{fmt_won_or_usd(tp1, currency)} 분할 익절",
                    },
                    "defense": {
                        "name": "보수적 방어형",
                        "fit": int(round(clamp(100 - macro_score + 55, 25, 96))),
                        "cond": f"현재 탈출 {esc_st}단계 · VIX {vix_val:.1f}",
                        "entry": f"신규 비중 {weight}, {fmt_won_or_usd(buy1, currency)} 이하 소액",
                        "stop": f"{fmt_won_or_usd(stop, currency)}",
                        "target": f"{fmt_won_or_usd(tp1, currency)} 청산",
                    },
                },
            },
            "chart": {
                "source": "Yahoo Finance (일봉 180봉)",
                "bars": slim_bars,
                "signals": chart_signals,
            },
            "recent_signals": recent_signals,
        }
        cache_set(conn, cache_key, data)
        return data
    except Exception:
        stale = cache_get_stale(conn, cache_key)
        if stale:
            return stale
        raise


def search_symbols(query):
    q = query.strip()
    if not q:
        return []
    out = []
    seen = set()

    # 1. Korean search via Naver Finance autocomplete
    try:
        r = requests.get(
            "https://ac.stock.naver.com/ac?q=" + urllib.parse.quote(q) + "&target=stock",
            headers=HEADERS,
            timeout=5,
        )
        if r.ok:
            for it in (r.json().get("items") or [])[:8]:
                code = it.get("code")
                if not code or it.get("nationCode") != "KOR":
                    continue
                tcode = it.get("typeCode", "")
                suffix = ".KQ" if "KOSDAQ" in tcode.upper() else ".KS"
                sym = f"{code}{suffix}"
                if sym in seen:
                    continue
                seen.add(sym)
                out.append({
                    "symbol": sym,
                    "name": it.get("name") or sym,
                    "market": "KR",
                    "exchange": it.get("typeName") or tcode or "KRX",
                })
    except Exception:
        pass

    # 2. US/Global search via Yahoo Finance
    try:
        r2 = requests.get(
            "https://query1.finance.yahoo.com/v1/finance/search?q="
            + urllib.parse.quote(q)
            + "&quotesCount=8&newsCount=0",
            headers=HEADERS,
            timeout=5,
        )
        if r2.ok:
            for qt in (r2.json().get("quotes") or []):
                sym = qt.get("symbol")
                qtype = qt.get("quoteType", "")
                if not sym or qtype not in ("EQUITY", "ETF", "INDEX", "CRYPTOCURRENCY"):
                    continue
                if sym in seen:
                    continue
                seen.add(sym)
                mkt = "KR" if sym.endswith((".KS", ".KQ")) else "US"
                out.append({
                    "symbol": sym,
                    "name": qt.get("shortname") or qt.get("longname") or sym,
                    "market": mkt,
                    "exchange": qt.get("exchDisp") or qt.get("exchange") or "US",
                })
    except Exception:
        pass

    return out[:10]


@app.get("/api/load")
def api_load():
    conn = get_db()
    try:
        wl = get_watchlist(conn)
        active = wl[0]["symbol"] if wl else "005930.KS"
        macro = fetch_macro_data(conn, force=False)
        name_map = {x["symbol"]: x["name"] for x in wl}
        stock = build_stock_payload(conn, active, display_name=name_map.get(active), macro=macro, force=False)
        return jsonify(watchlist=wl, macro=macro, stock=stock)
    except Exception as e:
        return jsonify(error=str(e)), 500
    finally:
        conn.close()


@app.get("/api/stock")
def api_stock():
    sym = (request.args.get("symbol") or "").strip().upper()
    force = request.args.get("force") == "1"
    if not sym:
        return jsonify(error="symbol required"), 400
    conn = get_db()
    try:
        wl = get_watchlist(conn)
        name_map = {x["symbol"]: x["name"] for x in wl}
        macro = fetch_macro_data(conn, force=force)
        stock = build_stock_payload(conn, sym, display_name=name_map.get(sym), macro=macro, force=force)
        return jsonify(stock=stock, macro=macro)
    except Exception as e:
        return jsonify(error=str(e)), 502
    finally:
        conn.close()


@app.get("/api/search")
def api_search():
    q = (request.args.get("q") or "").strip()
    if not q:
        return jsonify(items=[])
    return jsonify(items=search_symbols(q))


@app.post("/api/watchlist")
def api_watchlist_add():
    body = request.get_json(silent=True) or {}
    sym = (body.get("symbol") or "").strip().upper()
    name = (body.get("name") or sym).strip()
    market = (body.get("market") or ("KR" if sym.endswith((".KS", ".KQ")) else "US")).strip()
    exchange = (body.get("exchange") or ("KRX" if market == "KR" else "US")).strip()
    if not sym:
        return jsonify(error="symbol required"), 400
    conn = get_db()
    try:
        # Validate symbol exists before saving
        macro = fetch_macro_data(conn, force=False)
        stock = build_stock_payload(conn, sym, display_name=name, macro=macro, force=False)
        max_pos = conn.execute("SELECT COALESCE(MAX(pos), -1) FROM watchlist").fetchone()[0]
        conn.execute(
            "INSERT OR REPLACE INTO watchlist (symbol, name, market, exchange, pos) VALUES (?, ?, ?, ?, ?)",
            (sym, stock["name"], market, exchange, max_pos + 1),
        )
        conn.commit()
        return jsonify(watchlist=get_watchlist(conn), stock=stock)
    except Exception as e:
        return jsonify(error=f"종목을 불러오지 못했어요: {e}"), 400
    finally:
        conn.close()


@app.delete("/api/watchlist/<path:symbol>")
def api_watchlist_del(symbol):
    sym = symbol.strip().upper()
    conn = get_db()
    try:
        conn.execute("DELETE FROM watchlist WHERE symbol = ?", (sym,))
        conn.commit()
        return jsonify(watchlist=get_watchlist(conn))
    finally:
        conn.close()
