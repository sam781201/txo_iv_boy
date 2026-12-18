#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
台指選擇權盤中 IV 分析 -> Telegram (GitHub Actions 版)

資料來源：
  1. 主要：期交所行情資訊網 mis.taifex.com.tw 公開 API (getQuoteList)
  2. 備援：期交所 OpenAPI 每日行情 (openapi.taifex.com.tw)，僅為前一交易日資料，
     訊息中會明確標示資料日期，不會假裝是即時報價。

訊號定義（2026-12-16 盤中反轉研究，單日樣本，有過度配適風險）：
  A 底部背離（一級預警）：價格創區間新低，但 Put IV 低於 10 分鐘前，
     Call 成交活動增加、Put 成交活動減少。
  B 筆數轉折（二級反轉確認）：C/P 比由 <1 轉為 >=1，期貨上漲且 Put IV 下降。
  C 上漲加速（三級加速確認）：C/P >=2 且前一期 >=1，期貨上漲並突破前兩區間高點。

重要：即時來源只能取得累計成交量，無法取得成交筆數，因此 C/P 使用
「成交量增量」近似成交活動，並在訊息中明確標註。成交活動不是主動買賣方向。
IV 不是方向指標：雙邊 IV 下降也可伴隨強勢反彈，Call IV 急升不是多方必要條件。
訊號在區間結束後才可得知。

環境變數：
  TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID  (GitHub Secrets)
  DRY_RUN=1   只印訊息不傳送
  FORCE_SEND=1 無論訊號/時間都傳送（手動觸發測試用）
"""
import json
import math
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone

import requests

TAIPEI = timezone(timedelta(hours=8))
MIS_URL = "https://mis.taifex.com.tw/futures/api/getQuoteList"
OPENAPI_FUT = "https://openapi.taifex.com.tw/v1/DailyMarketReportFut"
OPENAPI_OPT = "https://openapi.taifex.com.tw/v1/DailyMarketReportOpt"
STATE_PATH = os.environ.get("STATE_PATH", "state.json")
SUMMARY_TIMES = ["08:50", "09:30", "10:30", "11:30", "12:30", "13:20"]


def session_of(now):
    """回傳 'day' / 'night' / None。夜盤：交易日 15:00-隔日 05:00（週五夜盤到週六 05:00）。"""
    mins = now.hour * 60 + now.minute
    wd = now.weekday()  # Mon=0
    if wd <= 4 and 8 * 60 + 45 <= mins <= 13 * 60 + 45:
        return "day"
    if wd <= 4 and mins >= 15 * 60:
        return "night"
    if 1 <= wd <= 5 and mins <= 5 * 60:
        return "night"
    return None


def evaluate_alerts(history, cur, d, session, alerted):
    """
    特別狀況警報。回傳 (new_alerts list[str], updated alerted dict)。
    同一事件只通知一次，嚴重程度升級（tier 變大）才再通知。
    夜盤門檻較高，且不跑 A/B/C。
    """
    alerts = []
    if len(history) < 2:
        return alerts, alerted
    prev = history[-2]
    night = session == "night"
    price_thr = 400 if night else 300
    iv_thr = 0.08 if night else 0.05
    interval_label = "約 15 分鐘" if night else "5 分鐘"

    def fire(key, tier, text):
        if alerted.get(key, 0) < tier:
            alerted[key] = tier
            alerts.append(text)

    d_fut = cur["fut_last"] - prev["fut_last"]
    if abs(d_fut) >= price_thr:
        fire("price_move", int(abs(d_fut) // price_thr),
             f"台指期{interval_label}{'急漲' if d_fut > 0 else '急跌'} {d_fut:+,.0f} 點"
             f"（{prev['fut_last']:,.0f} → {cur['fut_last']:,.0f}）")

    for label, key in (("CALL", "call_iv"), ("PUT", "put_iv")):
        if cur.get(key) is not None and prev.get(key) is not None:
            div = cur[key] - prev[key]
            if abs(div) >= iv_thr:
                fire(f"iv_jump_{label}", int(abs(div) // iv_thr),
                     f"{label} IV 單區間變化 {div*100:+.1f} 個百分點"
                     f"（{prev[key]*100:.1f}% → {cur[key]*100:.1f}%）")

    # IV 創當日新高/新低伴隨價格破低/破高
    prior = history[:-1]
    put_ivs = [h["put_iv"] for h in prior if h.get("put_iv") is not None]
    lows = [h["fut_low"] for h in prior if h.get("fut_low")]
    highs = [h["fut_high"] for h in prior if h.get("fut_high")]
    if put_ivs and cur.get("put_iv") is not None and lows:
        if cur["put_iv"] > max(put_ivs) and cur["fut_low"] < min(lows):
            fire("iv_high_break_low", 1,
                 f"Put IV 創當日新高 {cur['put_iv']*100:.1f}% 且價格破當日低點，恐慌未退")
        if cur["put_iv"] < min(put_ivs) and highs and cur["fut_high"] > max(highs):
            fire("iv_low_break_high", 1,
                 f"Put IV 創當日新低 {cur['put_iv']*100:.1f}% 且價格破當日高點，波動收斂中上攻")

    # Put 偏斜異常擴大
    if None not in (cur.get("put_iv"), cur.get("call_iv"), prev.get("put_iv"), prev.get("call_iv")):
        skew_now = cur["put_iv"] - cur["call_iv"]
        skew_prev = prev["put_iv"] - prev["call_iv"]
        if skew_now - skew_prev >= 0.03:
            fire("skew_expand", int((skew_now - skew_prev) // 0.03),
                 f"Put 偏斜異常擴大：{skew_prev*100:+.1f} → {skew_now*100:+.1f} 個百分點，避險需求升溫")

    # C/P 成交活動異常（夜盤需伴隨價格明顯移動）
    if cur.get("cp_ratio") is not None and (not night or abs(d_fut) >= 150):
        if cur["cp_ratio"] >= 3:
            fire("cp_high", int(cur["cp_ratio"] // 3),
                 f"C/P 成交量增量比 {cur['cp_ratio']:.2f}（≥3），Call 成交活動異常熱絡")
        elif cur["cp_ratio"] <= 0.33 and cur["cp_ratio"] > 0:
            fire("cp_low", 1,
                 f"C/P 成交量增量比 {cur['cp_ratio']:.2f}（≤0.33），Put 成交活動異常熱絡")

    # 結算日 13:00 後異常波動
    now = now_taipei()
    if (session == "day" and d["expiry"].date() == now.date()
            and (now.hour, now.minute) >= (13, 0) and abs(d_fut) >= 150):
        fire("settlement_late", int(abs(d_fut) // 150),
             f"結算日 13:00 後台指期{interval_label}移動 {d_fut:+,.0f} 點，結算波動放大")
    return alerts, alerted


# ---------- Black-76 ----------
def _ncdf(x):
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def black76_price(F, K, T, sigma, is_call, r=0.0):
    if T <= 0 or sigma <= 0:
        return max(F - K, 0.0) if is_call else max(K - F, 0.0)
    d1 = (math.log(F / K) + 0.5 * sigma * sigma * T) / (sigma * math.sqrt(T))
    d2 = d1 - sigma * math.sqrt(T)
    df = math.exp(-r * T)
    if is_call:
        return df * (F * _ncdf(d1) - K * _ncdf(d2))
    return df * (K * _ncdf(-d2) - F * _ncdf(-d1))


def implied_vol(price, F, K, T, is_call):
    """二分法反推 IV，回傳小數 (0.45 = 45%)，無法反推回 None。"""
    if price is None or F <= 0 or K <= 0 or T <= 0:
        return None
    intrinsic = max(F - K, 0.0) if is_call else max(K - F, 0.0)
    if price <= intrinsic + 1e-9:
        return None
    lo, hi = 1e-4, 5.0
    if black76_price(F, K, T, hi, is_call) < price:
        return None
    for _ in range(100):
        mid = 0.5 * (lo + hi)
        if black76_price(F, K, T, mid, is_call) > price:
            hi = mid
        else:
            lo = mid
    return 0.5 * (lo + hi)


# ---------- 工具 ----------
def fnum(v):
    try:
        if v in (None, "", "-", "--"):
            return None
        return float(str(v).replace(",", ""))
    except (ValueError, TypeError):
        return None


def now_taipei():
    return datetime.now(TAIPEI)


def nth_weekday(year, month, weekday, n):
    """該月第 n 個 weekday (Mon=0)。"""
    d = datetime(year, month, 1)
    offset = (weekday - d.weekday()) % 7
    return d + timedelta(days=offset + 7 * (n - 1))


def expiry_datetime(code, fallback_year=None):
    """
    解析到期代碼 -> 到期日時 (13:30 結算)。
    支援 202612 / 202612W3 / 202612F3 / 202612F (週五) 等格式。
    月選 = 第 3 個週三；Wn = 第 n 個週三；Fn = 第 n 個週五。
    """
    if not code:
        return None
    m = re.search(r"(20\d{2})(\d{2})([WF])?(\d)?", str(code))
    if not m:
        return None
    year, month = int(m.group(1)), int(m.group(2))
    kind, n = m.group(3), m.group(4)
    if kind == "W" and n:
        d = nth_weekday(year, month, 2, int(n))
    elif kind == "F" and n:
        d = nth_weekday(year, month, 4, int(n))
    elif kind == "F":
        d = nth_weekday(year, month, 4, 3)
    else:
        d = nth_weekday(year, month, 2, 3)
    return d.replace(hour=13, minute=30, tzinfo=TAIPEI)


# ---------- 期交所行情資訊網 ----------
def mis_quote_list(session, market_type, symbol_type, kind_id, cid, expire="", row_size="全部", page=""):
    payload = {
        "MarketType": str(market_type), "SymbolType": symbol_type, "CID": cid,
        "KindID": kind_id, "ExpireMonth": expire, "RowSize": row_size,
        "PageNo": page, "SortColumn": "", "AscDesc": "A",
    }
    last_err = None
    for attempt in range(2):
        try:
            r = session.post(MIS_URL, json=payload, timeout=12)
            if r.status_code == 200:
                data = r.json().get("RtData") or {}
                rows = data.get("QuoteList") or []
                print(f"MIS {cid}: kind={kind_id!r}, size={row_size!r}, page={page!r}, count={data.get('QuoteCount')}, rows={len(rows)}")
                return rows
            last_err = f"HTTP {r.status_code}"
        except Exception as e:
            last_err = type(e).__name__
        time.sleep(1)
    raise RuntimeError(f"mis.taifex getQuoteList 失敗 ({last_err})")



def mid_or_last(q):
    bid, ask, last = fnum(q.get("CBidPrice1")), fnum(q.get("CAskPrice1")), fnum(q.get("CLastPrice"))
    if bid and ask and ask >= bid:
        return 0.5 * (bid + ask)
    return last


def parse_native_option(sid, now):
    """TAIFEX native code: TXO/TX1/... + strike + A-L(C)/M-X(P) + year digit."""
    match = re.fullmatch(r"(TX[O1245UVXYZ])(\d{4,6})([A-X])(\d)(?:-[ON])?", sid.strip().upper())
    if not match:
        return None
    product, strike, letter, digit = match.groups()
    index = ord(letter) - ord("A")
    month, is_call = index % 12 + 1, index < 12
    years = [y for y in range(now.year-1, now.year+3) if y % 10 == int(digit)]
    if len(years) != 1:
        return None
    year = years[0]
    code = product[-1]
    if code in "UVXYZ":
        weekday, n = 4, "UVXYZ".index(code)+1
    else:
        weekday, n = 2, 3 if code == "O" else int(code)
    date = nth_weekday(year, month, weekday, n)
    if date.month != month:
        return None
    return is_call, float(strike), date.replace(hour=13, minute=30, tzinfo=TAIPEI)


def option_coverage(rows, F, now):
    """Require the earliest identified live expiry and a meaningful strike band."""
    groups = {}
    for q in rows:
        parsed = parse_native_option(str(q.get("SymbolID") or ""), now)
        if not parsed:
            continue
        call, k, exp = parsed
        if exp <= now:
            continue
        groups.setdefault(exp, {}).setdefault(k, set()).add(call)
    if not groups:
        return False, None, 0
    expiry = min(groups)
    pairs = [k for k, sides in groups[expiry].items() if len(sides) == 2]
    near = [k for k in pairs if abs(k-F)<=1000]
    ok = (len(near)>=10 and any(abs(k-F)<=150 for k in near)
          and any(k<=F-500 for k in near) and any(k>=F+500 for k in near))
    return ok, expiry, len(near)


def fetch_option_chain(session, market_type, F, now):
    """Prefer full chain; never accept first ten rows as a complete chain."""
    found = {}
    def add(rows):
        for q in rows:
            sid = str(q.get("SymbolID") or "")
            if parse_native_option(sid, now):
                found[sid] = q
    def status():
        ok, expiry, near = option_coverage(found.values(), F, now)
        print(f"MIS coverage: contracts={len(found)}, futures={F:.0f}, expiry={expiry}, paired strikes within 1000={near}")
        return ok, expiry
    for kind in ("2", "", "1"):
        try:
            add(mis_quote_list(session, market_type, "O", kind, "TXO"))
        except RuntimeError as e:
            print(str(e))
        ok, expiry = status()
        if ok:
            return list(found.values())
    # Bounded pagination; stop if the server ignores page number.
    for page in range(1,13):
        before = len(found)
        try:
            add(mis_quote_list(session, market_type, "O", "2", "TXO", row_size="100", page=str(page)))
        except RuntimeError:
            break
        ok, expiry = status()
        if ok:
            return list(found.values())
        if len(found)==before and page>1:
            break
    # Exact symbol request for the nearest discovered expiry. No invented prices;
    # nonexistent contracts are discarded and timestamps checked downstream.
    ok, expiry = status()
    if expiry is not None:
        sample = next((sid for sid in found if parse_native_option(sid,now)[2]==expiry),None)
        if sample:
            prefix = sample[:3]
            suffix = "-O" if str(market_type)=="0" else "-N"
            month = expiry.month
            codes = [chr(64+month), chr(76+month)]
            center = int(round(F/50))*50
            ids = [f"{prefix}{k}{code}{expiry.year%10}{suffix}"
                   for k in range(center-2500,center+2501,50) for code in codes]
            url = MIS_URL.replace("getQuoteList","getQuoteDetail")
            for i in range(0,len(ids),40):
                try:
                    resp=session.post(url,json={"SymbolID":ids[i:i+40]},timeout=12)
                    resp.raise_for_status()
                    rows=(resp.json().get("RtData") or {}).get("QuoteList") or []
                    # Some invalid IDs may be echoed as empty records.
                    add([q for q in rows if mid_or_last(q) is not None and (fnum(q.get("CBidPrice1")) or fnum(q.get("CAskPrice1")) or fnum(q.get("CLastPrice")))])
                    print(f"MIS detail batch {i//40+1}: rows={len(rows)}")
                except (requests.RequestException,ValueError,AttributeError) as e:
                    print("MIS detail:",type(e).__name__)
            ok, expiry=status()
            if ok:
                return list(found.values())
    raise RuntimeError("選擇權履約價覆蓋不足：未取得最近到期價平附近完整雙邊報價，停止 IV 判讀")


def fetch_live():
    """回傳 dict 或丟出例外。"""
    now = now_taipei()
    # 日盤 08:45-13:45 用 MarketType 0，其餘用夜盤 1
    market_type = "0" if (8, 30) <= (now.hour, now.minute) <= (13, 50) else "1"
    s = requests.Session()
    s.headers.update({"User-Agent": "Mozilla/5.0", "Referer": "https://mis.taifex.com.tw/futures/"})

    fut_list = mis_quote_list(s, market_type, "F", "1", "TXF")
    fut = None
    for q in fut_list:
        sid = q.get("SymbolID", "")
        if not re.fullmatch(r"TXF[A-L]\d(?:-[FM])?", sid):
            continue  # 排除現貨摘要與非單月契約
        if fnum(q.get("CLastPrice")):
            fut = q
            break
    if not fut:
        raise RuntimeError("找不到台指期報價")
    F = fnum(fut["CLastPrice"])

    base = {
        "source": "期交所行情資訊網 (mis.taifex.com.tw)",
        "data_time": f"{fut.get('CDate','')} {fut.get('CTime','')}".strip(),
        "fut_last": F, "fut_low": fnum(fut.get("CLowPrice")), "fut_high": fnum(fut.get("CHighPrice")),
        "fut_open": fnum(fut.get("COpenPrice")), "fut_ref": fnum(fut.get("CRefPrice")),
        "fut_volume": fnum(fut.get("CTotalVolume")), "fut_id": str(fut.get("SymbolID") or ""),
        "quote_date": str(fut.get("CDate") or ""), "quote_time": str(fut.get("CTime") or ""),
    }
    try:
        base.update(fetch_option_data(s, market_type, F, now))
    except Exception as exc:
        # Futures and options fail independently; do not send a fake IV.
        base["option_error"] = str(exc) if isinstance(exc,(ValueError,RuntimeError)) else type(exc).__name__
        print("選擇權資料來源不可用：",base["option_error"])
    return base


def fetch_option_data(s, market_type, F, now):
    opt_list = fetch_option_chain(s, market_type, F, now)

    # 解析選擇權序列
    parsed = []
    for q in opt_list:
        name = q.get("DispCName", "") or ""
        sid = q.get("SymbolID", "") or ""
        is_call = None
        if "買" in name or re.search(r"\bC\b|Call", name, re.I):
            is_call = True
        elif "賣" in name or re.search(r"\bP\b|Put", name, re.I):
            is_call = False
        # 履約價：名稱中 4-6 位數字且接近指數水準者
        strike = None
        for tok in re.findall(r"\d{4,6}(?:\.\d+)?", name + " " + sid):
            v = float(tok)
            if 0.5 * F < v < 1.5 * F:
                strike = v
                break
        native = parse_native_option(sid, now)
        if native:
            is_call, strike, exp = native
        else:
            exp = expiry_datetime(sid) or expiry_datetime(name)
        price = mid_or_last(q)
        if is_call is None or strike is None or exp is None or price is None:
            continue
        parsed.append({
            "is_call": is_call, "strike": strike, "expiry": exp, "price": price,
            "volume": fnum(q.get("CTotalVolume")), "name": name, "sid": sid,
            "bid": fnum(q.get("CBidPrice1")), "ask": fnum(q.get("CAskPrice1")),
            "quote_time": str(q.get("CTime") or ""), "quote_date": str(q.get("CDate") or ""),
        })
    if not parsed:
        sample = opt_list[0] if opt_list else {}
        print("MIS option diagnostic:", sorted(sample.keys()), {k:sample.get(k) for k in ("SymbolID","DispCName","CDate","CTime")})
        raise RuntimeError("選擇權報價解析失敗（欄位格式可能已變更）")

    future_exps = sorted({p["expiry"] for p in parsed if p["expiry"] > now})
    if not future_exps:
        raise RuntimeError("無未到期選擇權契約")
    expiry = future_exps[0]
    chain = [p for p in parsed if p["expiry"] == expiry]
    paired = {p["strike"] for p in chain if p["is_call"]} & {p["strike"] for p in chain if not p["is_call"]}
    if not paired:
        raise RuntimeError("最近到期無成對 CALL/PUT 報價")
    atm = min(paired, key=lambda k: abs(k - F))
    call = next((p for p in chain if p["strike"] == atm and p["is_call"]), None)
    put = next((p for p in chain if p["strike"] == atm and not p["is_call"]), None)
    if not call or not put:
        raise RuntimeError("價平 CALL/PUT 報價不齊")

    T = max((expiry - now).total_seconds(), 0) / (365 * 86400)
    call_iv = implied_vol(call["price"], F, atm, T, True)
    put_iv = implied_vol(put["price"], F, atm, T, False)
    # 成交活動：價平 ±1000 點內累計成交量（之後用增量近似筆數活動）
    near = [p for p in chain if abs(p["strike"] - F) <= 1000]
    call_vol_cum = sum(p["volume"] or 0 for p in near if p["is_call"])
    put_vol_cum = sum(p["volume"] or 0 for p in near if not p["is_call"])

    return {
        "expiry": expiry, "atm": atm, "call_price": call["price"], "put_price": put["price"],
        "call_iv": call_iv, "put_iv": put_iv,
        "call_vol_cum": call_vol_cum, "put_vol_cum": put_vol_cum,
        "chain": chain,
    }


def fetch_night_close(day, month):
    """Published same-trade-date night close only; latest API may still be yesterday."""
    from radar_v5 import official_night_close
    try:
        resp=requests.get(OPENAPI_FUT,headers={"User-Agent":"Mozilla/5.0"},timeout=6)
        resp.raise_for_status()
        price=official_night_close(resp.json(),day,month)
        print(f"V5 night reference: trade_date={day}, month={month}, official={price}")
        return price
    except (requests.RequestException,ValueError,TypeError) as exc:
        print("V5 night reference unavailable:",type(exc).__name__)
        return None


# ---------- OpenAPI 備援（前一交易日） ----------
def fetch_fallback():
    s = requests.Session()
    s.headers.update({"User-Agent": "Mozilla/5.0"})
    fut_rows = s.get(OPENAPI_FUT, timeout=60).json()
    opt_rows = s.get(OPENAPI_OPT, timeout=60).json()
    tx = [r for r in fut_rows if r.get("Contract") == "TX" and fnum(r.get("SettlementPrice"))]
    if not tx:
        raise RuntimeError("OpenAPI 無台指期資料")
    tx.sort(key=lambda r: r.get("ContractMonth(Week)", ""))
    front = tx[0]
    F = fnum(front["SettlementPrice"])
    data_date = front.get("Date", "")
    months = sorted({r.get("ContractMonth(Week)", "") for r in opt_rows
                     if r.get("Contract") == "TXO" and r.get("ContractMonth(Week)", "") >= data_date[:6]})
    if not months:
        raise RuntimeError("OpenAPI 無台指選擇權資料")
    month = months[0]
    chain = [r for r in opt_rows if r.get("Contract") == "TXO"
             and r.get("ContractMonth(Week)") == month and fnum(r.get("SettlementPrice"))]
    atm = min({fnum(r["StrikePrice"]) for r in chain}, key=lambda k: abs(k - F))
    call = next(r for r in chain if fnum(r["StrikePrice"]) == atm and r.get("CallPut") == "買權")
    put = next(r for r in chain if fnum(r["StrikePrice"]) == atm and r.get("CallPut") == "賣權")
    expiry = expiry_datetime(month)
    base = datetime.strptime(data_date, "%Y%m%d").replace(hour=13, minute=30, tzinfo=TAIPEI)
    T = max((expiry - base).total_seconds(), 3600) / (365 * 86400)
    return {
        "source": "期交所 OpenAPI 每日行情（前一交易日結算，非即時）",
        "data_time": data_date, "fut_last": F, "fut_low": fnum(front.get("Low")),
        "fut_high": fnum(front.get("High")), "fut_ref": None,
        "expiry": expiry, "atm": atm,
        "call_price": fnum(call["SettlementPrice"]), "put_price": fnum(put["SettlementPrice"]),
        "call_iv": implied_vol(fnum(call["SettlementPrice"]), F, atm, T, True),
        "put_iv": implied_vol(fnum(put["SettlementPrice"]), F, atm, T, False),
        "call_vol_cum": None, "put_vol_cum": None, "fallback": True,
    }


# ---------- 狀態與訊號 ----------
def load_state():
    try:
        with open(STATE_PATH, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:  # noqa: BLE001
        return {"date": "", "history": []}


def save_state(state):
    with open(STATE_PATH, "w", encoding="utf-8") as fh:
        json.dump(state, fh, ensure_ascii=False, indent=1)


def evaluate_signals(history):
    """
    history: 最近區間紀錄 (舊->新)，每筆含 fut_last, fut_low, put_iv,
             call_act, put_act (成交量增量), cp_ratio。
    回傳 (signals dict, notes list)
    """
    sig = {"A": False, "B": False, "C": False}
    notes = []
    if len(history) < 2:
        notes.append("歷史區間不足，訊號尚無法判斷（需累積數個 5 分鐘區間）。")
        return sig, notes
    cur, prev = history[-1], history[-2]
    # 10 分鐘前 ≈ 2 個區間前
    two_ago = history[-3] if len(history) >= 3 else None

    # A 底部背離
    if two_ago and len(history) >= 4:
        prev_lows = [h["fut_low"] for h in history[-4:-1] if h.get("fut_low")]
        new_low = bool(prev_lows) and cur.get("fut_low") and cur["fut_low"] < min(prev_lows)
        put_iv_down = (cur.get("put_iv") is not None and two_ago.get("put_iv") is not None
                       and cur["put_iv"] < two_ago["put_iv"])
        call_act_up = (cur.get("call_act") is not None and two_ago.get("call_act") is not None
                       and cur["call_act"] > two_ago["call_act"])
        put_act_down = (cur.get("put_act") is not None and two_ago.get("put_act") is not None
                        and cur["put_act"] < two_ago["put_act"])
        sig["A"] = bool(new_low and put_iv_down and call_act_up and put_act_down)

    # B 筆數轉折（以成交量增量近似）
    if (prev.get("cp_ratio") is not None and cur.get("cp_ratio") is not None
            and prev["cp_ratio"] < 1 <= cur["cp_ratio"]
            and cur["fut_last"] > prev["fut_last"]
            and cur.get("put_iv") is not None and prev.get("put_iv") is not None
            and cur["put_iv"] < prev["put_iv"]):
        sig["B"] = True

    # C 上漲加速
    if len(history) >= 3:
        prev_highs = [h["fut_high"] for h in history[-3:-1] if h.get("fut_high")]
        if (cur.get("cp_ratio") is not None and cur["cp_ratio"] >= 2
                and prev.get("cp_ratio") is not None and prev["cp_ratio"] >= 1
                and cur["fut_last"] > prev["fut_last"]
                and prev_highs and cur["fut_last"] > max(prev_highs)):
            sig["C"] = True
    return sig, notes


def build_message(d, sig, notes, cur, alerts=None, session="day"):
    now = now_taipei()
    alerts = alerts or []
    lines = []
    if alerts:
        head = "結論：特別狀況警報 — " + "；".join(alerts)
    elif sig["C"]:
        head = "結論：三級加速確認（C）— 上漲加速訊號成立"
    elif sig["B"]:
        head = "結論：二級反轉確認（B）— 成交活動轉折"
    elif sig["A"]:
        head = "結論：一級預警（A）— 底部背離警戒"
    else:
        head = "結論：無三級訊號觸發，維持觀察"
    session_label = "夜盤特別狀況" if session == "night" else "盤中"
    lines.append(f"台指選擇權{session_label} IV 分析 {now:%Y-%m-%d %H:%M} (台灣)")
    lines.append(head)
    lines.append(f"台指期：{d['fut_last']:,.0f}" + (f"（參考價 {d['fut_ref']:,.0f}）" if d.get("fut_ref") else ""))
    lines.append(f"最近到期：{d['expiry']:%Y-%m-%d}，價平履約價 {d['atm']:,.0f}")
    civ = f"{d['call_iv']*100:.1f}%" if d.get("call_iv") else "無法反推"
    piv = f"{d['put_iv']*100:.1f}%" if d.get("put_iv") else "無法反推"
    lines.append(f"價平 CALL {d['call_price']:.0f} 點 IV {civ}；PUT {d['put_price']:.0f} 點 IV {piv}")
    if d.get("call_iv") and d.get("put_iv"):
        lines.append(f"偏斜 (Put IV - Call IV)：{(d['put_iv']-d['call_iv'])*100:+.1f} 個百分點")
    straddle = d["call_price"] + d["put_price"]
    lines.append(f"跨式合計 {straddle:.0f} 點，市場隱含到期前約 ±{straddle:,.0f} 點波動")
    if cur.get("cp_ratio") is not None:
        lines.append(f"C/P 成交量增量比：{cur['cp_ratio']:.2f}"
                     f"（Call 量增 {cur['call_act']:.0f} / Put 量增 {cur['put_act']:.0f}，"
                     "以成交量增量近似成交筆數活動，非主動買賣方向）")
    if session == "night":
        lines.append("訊號判讀：夜盤只監控特別狀況，不跑 A/B/C 訊號。")
    else:
        lines.append("訊號判讀："
                     f"A 底部背離 {'成立' if sig['A'] else '未成立'}；"
                     f"B 轉折 {'成立' if sig['B'] else '未成立'}；"
                     f"C 加速 {'成立' if sig['C'] else '未成立'}")
    for n in notes:
        lines.append(n)
    lines.append("觀念提醒：IV 不是方向指標，雙邊 IV 下降也可伴隨強勢反彈，"
                 "不要把 Call IV 急升當必要多方條件；訊號在區間結束後才可得知。")
    lines.append("失效條件：指數再創新低且 Put IV 同步創新高、Put 成交活動再放大，背離判讀失效。")
    lines.append(f"資料來源：{d['source']}，資料時間 {d['data_time']}")
    lines.append("本訊息為程式自動判讀（單日樣本定義，有過度配適風險），非投資建議。")
    return "\n".join(lines)


def send_telegram(text):
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "")
    if not token or not chat_id:
        missing = [k for k, v in (("TELEGRAM_BOT_TOKEN", token), ("TELEGRAM_CHAT_ID", chat_id)) if not v]
        raise RuntimeError(f"缺少環境變數：{', '.join(missing)}（請在 GitHub Secrets 設定）")
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    r = requests.post(url, json={"chat_id": chat_id, "text": text,
                                 "disable_web_page_preview": True}, timeout=20)
    try:
        payload = r.json()
        ok = payload.get("ok") is True
        description = str(payload.get("description", ""))
    except (ValueError, AttributeError):
        ok, description = False, "non-JSON response"
    print(f"Telegram HTTP {r.status_code}, ok={ok}")
    if not ok:
        # Only print bounded diagnostic classes, never raw response/URL/credentials.
        text = description.lower()
        reason = next((label for pattern,label in (
            ("bot was blocked", "使用者封鎖 Bot"),
            ("bot can\'t initiate conversation", "尚未對 Bot 按 Start"),
            ("bot was kicked", "Bot 已被移出聊天"),
            ("bot is not a member", "Bot 不在目標聊天內"),
            ("not enough rights", "Bot 缺少發送權限"),
            ("chat not found", "找不到目標聊天"),
            ("user is deactivated", "目標帳號已停用"),
            ("unauthorized", "Token 驗證失敗"),
            ("non-json response", "非 JSON 回應，可能是網路代理拒絕"),
        ) if pattern in text), "Telegram 拒絕請求，未辨識具體原因")
        raise RuntimeError(f"Telegram 傳送失敗 HTTP {r.status_code}：{reason}")
    return ok


def main():
    if "--self-test" in sys.argv:
        iv = implied_vol(800, 36522, 36500, 3 / 252, True)
        print(f"IV self-test: F=36522 K=36500 T=3/252 CALL=800 -> IV={iv*100:.2f}% (預期約 49.65%)")
        assert iv and abs(iv - 0.4965) < 0.01, "IV 計算驗證失敗"
        print("self-test PASS")
        return 0

    now = now_taipei()
    dry = os.environ.get("DRY_RUN") == "1"
    force = os.environ.get("FORCE_SEND") == "1"

    session = session_of(now) or "day"
    state = load_state()
    today = f"{now:%Y-%m-%d}"
    if state.get("date") != today:
        state = {"date": today, "history": [], "alerted": {}, "fail_streak": 0}
    state.setdefault("alerted", {})
    state.setdefault("fail_streak", 0)

    try:
        d = fetch_live()
    except Exception as e:  # noqa: BLE001
        print(f"即時資料失敗，改用備援：{e}")
        try:
            d = fetch_fallback()
        except Exception as e2:  # noqa: BLE001
            state["fail_streak"] += 1
            save_state(state)
            print(f"備援也失敗（連續 {state['fail_streak']} 次）：{e2}")
            # 連續失敗 3 次通知監控可能中斷（Telegram 本身若正常仍可傳出）
            if state["fail_streak"] >= 3 and not state["alerted"].get("data_fail"):
                state["alerted"]["data_fail"] = 1
                save_state(state)
                msg = (f"台指選擇權監控警報 {now:%Y-%m-%d %H:%M} (台灣)\n"
                       f"結論：資料抓取連續失敗 {state['fail_streak']} 次，監控可能中斷\n"
                       "判讀：期交所即時與備援來源均無回應，訊號暫停判讀，請留意。\n"
                       "本訊息為程式自動通知，非投資建議。")
                print(msg)
                if not dry:
                    send_telegram(msg)
            return 1
    state["fail_streak"] = 0
    state["alerted"].pop("data_fail", None)
    history = state["history"]

    call_act = put_act = cp_ratio = None
    if d.get("call_vol_cum") is not None and history:
        prev = history[-1]
        if prev.get("call_vol_cum") is not None:
            call_act = max(d["call_vol_cum"] - prev["call_vol_cum"], 0.0)
            put_act = max(d["put_vol_cum"] - prev["put_vol_cum"], 0.0)
            if put_act > 0:
                cp_ratio = call_act / put_act
    cur = {
        "time": f"{now:%H:%M}", "fut_last": d["fut_last"],
        "fut_low": d.get("fut_low") or d["fut_last"],
        "fut_high": d.get("fut_high") or d["fut_last"],
        "put_iv": d.get("put_iv"), "call_iv": d.get("call_iv"),
        "call_vol_cum": d.get("call_vol_cum"), "put_vol_cum": d.get("put_vol_cum"),
        "call_act": call_act, "put_act": put_act, "cp_ratio": cp_ratio,
    }
    history.append(cur)
    state["history"] = history[-120:]

    if session == "night":
        sig, notes = {"A": False, "B": False, "C": False}, []
    else:
        sig, notes = evaluate_signals(state["history"])
    alerts, state["alerted"] = evaluate_alerts(
        state["history"], cur, d, session, state["alerted"])
    # A/B/C 訊號失效通知：上一區間成立、本區間不成立
    if session == "day":
        prev_sig = state.get("prev_sig", {})
        names = {"A": "A 底部背離", "B": "B 筆數轉折", "C": "C 上漲加速"}
        for k in ("A", "B", "C"):
            if prev_sig.get(k) and not sig[k]:
                alerts.append(f"{names[k]}訊號失效")
        state["prev_sig"] = sig
    save_state(state)
    if d.get("fallback"):
        notes.append("注意：目前為備援資料（前一交易日結算），非盤中即時，訊號判讀僅供參考。")
    msg = build_message(d, sig, notes, cur, alerts=alerts, session=session)
    print(msg)

    is_summary = session == "day" and any(
        abs((now.hour * 60 + now.minute) - (int(t[:2]) * 60 + int(t[3:]))) <= 4
        for t in SUMMARY_TIMES)
    should_send = force or bool(alerts) or (session == "day" and (any(sig.values()) or is_summary))
    if dry:
        print("\n[DRY_RUN] 不傳送 Telegram")
        return 0
    if not should_send:
        print("\n未觸發訊號且非摘要時間，不傳送（狀態已保存）")
        return 0
    send_telegram(msg)
    return 0


if __name__ == "__main__":
    from radar_v4 import run
    sys.exit(run(sys.modules[__name__]))
