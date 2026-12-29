"""V4 snapshot radar. No orders; no claims of continuous ticks or verified dealer GEX."""
import csv
import json
import math
import os
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path
from statistics import median
import radar_v5 as v5
import flow_v52 as flow

VERSION = 4
DATA = Path("v4_data")
STATE = DATA / "state.json"
TARGETS = (.10, .15, .25)
HORIZONS = (5, 10, 15, 30)
NAMES = {"A":"底部背離", "B":"多方轉折", "C":"上漲加速",
         "D":"頂部背離", "E":"空方轉折", "F":"下跌加速"}
COST = 100.0  # TWD round trip, configurable assumption, includes estimated fees/tax only
MAX_SPREAD = .35
MAX_AGE = 180
RELEASE = "V5.4"
PARITY_BAND = 1000
MAX_PARITY_PAIRS = 7
MAX_ROWS = 9000

def number(v):
    return isinstance(v, (int, float)) and math.isfinite(v)

def stamp(date, clock, now):
    # Exchange time, never silently substitute the job time.
    ds = re.sub(r"[^0-9]", "", str(date or ""))
    cs = re.sub(r"[^0-9]", "", str(clock or ""))
    if len(ds) != 8 or len(cs) < 6:
        return None
    try:
        return datetime.strptime(ds + cs[:6], "%Y%m%d%H%M%S").replace(tzinfo=now.tzinfo)
    except ValueError:
        return None

def exchange_stamp(date, clock, now, session):
    """Allow only the night-session start-date convention after midnight.
    Missing/invalid dates are never replaced by the job date.
    """
    raw = stamp(date, clock, now)
    if raw is None:
        return None, False
    if (session == "night" and 1 <= now.weekday() <= 5
            and now.hour < 5 and raw.date() == now.date()-timedelta(days=1)
            and raw.hour < 5):
        candidate = raw+timedelta(days=1)
        if fresh(candidate, now):
            return candidate, True
    return raw, False

def minutes(a,b):
    return (datetime.fromisoformat(a["ts"]) - datetime.fromisoformat(b["ts"])).total_seconds()/60

def fresh(t, now, max_age=MAX_AGE):
    return t is not None and -10 <= (now-t).total_seconds() <= max_age

def same(a,b):
    return all(a.get(k)==b.get(k) for k in ("session_id","expiry","fut_id"))

def wing_iv(chain, F, T, legacy, now, exchange_time, session=None):
    quotes, vols, parity = {}, {}, []
    bad_spread = bad_time = bad_book = 0
    for p in chain:
        k = p["strike"]
        side = "C" if p["is_call"] else "P"
        key = side + str(int(k))
        if number(p.get("volume")):
            vols[key] = p["volume"]
        b,a = p.get("bid"),p.get("ask")
        if not (number(b) and number(a) and 0 < b <= a):
            bad_book += 1
            continue
        mid = (a+b)/2
        if (a-b)/mid > MAX_SPREAD:
            bad_spread += 1
            continue
        qt, corrected = exchange_stamp(p.get("quote_date"),p.get("quote_time"),now,session)
        # A last-trade time is not necessarily a quote update time. Require recent reported time;
        # report that quote timestamps are only proxies when the source does not identify bid/ask time.
        if not fresh(qt, now) or abs((qt-exchange_time).total_seconds()) > MAX_AGE:
            bad_time += 1
            continue
        quotes[key] = {"k":k,"side":side,"bid":b,"ask":a,"mid":mid}
    # Find genuinely paired, fresh books first, then use up to seven nearest ATM pairs.
    # Do not let single-sided strikes crowd paired strikes out, and never widen the time limit.
    paired = sorted((q["k"] for q in quotes.values()
                     if q["side"]=="C" and abs(q["k"]-F)<=PARITY_BAND
                     and "P"+str(int(q["k"])) in quotes),key=lambda k:abs(k-F))
    for k in paired[:MAX_PARITY_PAIRS]:
        c,p = quotes["C"+str(int(k))],quotes["P"+str(int(k))]
        parity.append(k+c["mid"]-p["mid"])
    # Same-expiry synthetic forward, r=0; suppress IV if no usable parity or dispersion is excessive.
    dispersion = max(parity)-min(parity) if parity else None
    print(f"IV quality: chain={len(chain)}, valid_books={len(quotes)}, no_book={bad_book}, wide_spread={bad_spread}, stale_time={bad_time}, eligible_pairs={len(paired)}, parity_pairs={len(parity)}, strikes={paired[:MAX_PARITY_PAIRS]}, dispersion={dispersion}")
    summary = (f"期貨 {F:,.0f}；選擇權有效報價 {len(quotes)}/{len(chain)}，"
               f"時間不合格 {bad_time}、價差過大 {bad_spread}、缺雙邊 {bad_book}；"
               f"價平±{PARITY_BAND}點有效C/P配對 {len(paired)}組")
    if len(parity)<2:
        raise ValueError(f"選擇權有效配對不足（至少2組）。{summary}")
    if dispersion>max(100,F*.004):
        raise ValueError(f"選擇權平價推估離散過大（{dispersion:.1f}點）。{summary}")
    forward = median(parity)
    if abs(forward-F)>F*.03 or T<=0:
        raise ValueError(f"選擇權推估遠期與期貨偏離過大，或契約已到期。{summary}")
    for key,q in quotes.items():
        iv=legacy.implied_vol(q["mid"],forward,q["k"],T,q["side"]=="C")
        if iv is None:
            continue
        d1=(math.log(forward/q["k"])+.5*iv*iv*T)/(iv*math.sqrt(T))
        delta=legacy._ncdf(d1)-(q["side"]=="P")
        q.update(iv=iv,delta=delta,gamma=math.exp(-.5*d1*d1)/(math.sqrt(2*math.pi)*forward*iv*math.sqrt(T)))
    wings={}
    for side in ("C","P"):
        wing=sorted((q for q in quotes.values() if "iv" in q and
                     ((side=="C" and q["k"]>=forward) or (side=="P" and q["k"]<=forward))
                     and q["side"]==side),key=lambda q:abs(q["delta"]))
        for target in TARGETS:
            label=side+str(round(target*100))
            lo=[q for q in wing if abs(q["delta"])<=target]
            hi=[q for q in wing if abs(q["delta"])>=target]
            if not lo or not hi: continue
            x,y=lo[-1],hi[0]
            dx,dy=abs(x["delta"]),abs(y["delta"])
            if max(target-dx,dy-target)>.10: continue
            iv=x["iv"] if dy==dx else x["iv"]+(y["iv"]-x["iv"])*(target-dx)/(dy-dx)
            nearest=min((x,y),key=lambda q:abs(abs(q["delta"])-target))
            wings[label]={"iv":iv,"contract":side+str(int(nearest["k"])),"delta":nearest["delta"]}
    # Retain quoted same-expiry strikes for executable-side snapshot research.
    return wings, {k:q for k,q in quotes.items() if abs(q["k"]-forward)<=2500}, vols, forward

def volume_delta(cur,prev):
    # Compare exact matching strikes from a band anchored on the PREVIOUS snapshot.
    # Never subtract totals of two changing sets.
    common=set(cur["vols"]) & set(prev["vols"])
    out=[]
    for side in ("C","P"):
        expected={k for k in prev["vols"] if k.startswith(side) and abs(int(k[1:])-prev["fut"])<=1000}
        keys=expected & common
        if len(expected)<3 or len(keys)<.9*len(expected):
            return None,None
        increments=[cur["vols"][k]-prev["vols"][k] for k in keys]
        if any(x<0 for x in increments): return None,None
        out.append(sum(increments))
    return tuple(out)

def iv(row,side):
    return row.get("wings",{}).get(side+"15",{}).get("iv")

def signals(rows):
    s={k:False for k in NAMES}
    if len(rows)<2:return s
    c,p=rows[-1],rows[-2]
    if not same(c,p) or not 3<=minutes(c,p)<=8:return s
    ci,pi=iv(c,"C"),iv(c,"P")
    pc,pp=iv(p,"C"),iv(p,"P")
    cr,pr=c.get("ratio"),p.get("ratio")
    if None not in (cr,pr,pi,pp):
        s["B"]=pr<1<=cr and c["fut"]>p["fut"] and pi<pp
    if None not in (cr,pr,ci,pc):
        s["E"]=pr>1>=cr and c["fut"]<p["fut"] and ci<pc
    if len(rows)>=3:
        t=rows[-3]
        if same(c,t) and 7<=minutes(c,t)<=13 and None not in (cr,pr):
            s["C"]=cr>=2 and pr>=1 and c["fut"]>max(p["fut"],t["fut"])
            s["F"]=cr<=.5 and pr<=1 and c["fut"]<min(p["fut"],t["fut"])
    if len(rows)>=4:
        t=rows[-3]
        if same(c,t) and 7<=minutes(c,t)<=13:
            vals=(c.get("call_act"),c.get("put_act"),t.get("call_act"),t.get("put_act"))
            if None not in vals:
                ca,pa,ta,tb=vals
                # Actual NEW session extreme from exchange cumulative high/low, not invented 5m OHLC.
                s["A"]=bool(number(c.get("low")) and number(p.get("low")) and c["low"]<p["low"]
                     and None not in (pi,iv(t,"P")) and pi<iv(t,"P") and ca>ta and pa<tb)
                s["D"]=bool(number(c.get("high")) and number(p.get("high")) and c["high"]>p["high"]
                     and None not in (ci,iv(t,"C")) and ci<iv(t,"C") and pa>tb and ca<ta)
    return s

def load():
    try:
        s=json.loads(STATE.read_text(encoding="utf-8"))
        if s.get("version")==VERSION:return s
    except (OSError,ValueError):pass
    return {"version":VERSION,"rows":[],"fail":0,"notified":[]}

def save(s):
    DATA.mkdir(exist_ok=True)
    tmp=STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(s,ensure_ascii=False,allow_nan=False,separators=(",",":")),encoding="utf-8")
    tmp.replace(STATE)

def session_id(now, session):
    day=now.date()-(timedelta(days=1) if session=="night" and now.hour<8 else timedelta())
    return str(day)+"/"+session

def next_sample(rows,i,h):
    a=rows[i]
    for j in range(i+1,min(len(rows),i+20)):
        b=rows[j]
        if not same(a,b):return None
        dt=minutes(b,a)
        if h<=dt<=h+3:return j
        if dt>h+3:return None
    return None

def backtest(rows):
    # Fixed rules, all rising edges, no hindsight-selected entry. Directional outcomes
    # use signal time; option outcomes use next sampled ask and same-contract later bid.
    result=[]
    for name in NAMES:
        direction=1 if name in "ABC" else -1
        for h in HORIZONS:
            valid=hits=miss=missing=0
            moves=[]; pnls=[]; multiples=[]; noquote=0
            for i,a in enumerate(rows):
                if not a.get("signals",{}).get(name):continue
                if i and same(a,rows[i-1]) and minutes(a,rows[i-1])<=8 and rows[i-1].get("signals",{}).get(name):continue
                j=next_sample(rows,i,h)
                if j is None:
                    missing+=1;continue
                move=direction*(rows[j]["fut"]-a["fut"]);moves.append(move)
                valid+=1;hits+=move>=200;miss+=move<200
                e=next_sample(rows,i,5)
                x=next_sample(rows,e,h) if e is not None else None
                key=a.get("wings",{}).get(("C" if direction==1 else "P")+"15",{}).get("contract")
                entry=rows[e].get("quotes",{}).get(key) if e is not None else None
                exitq=rows[x].get("quotes",{}).get(key) if x is not None else None
                if not entry or not exitq or entry["ask"]<=0:
                    noquote+=1;continue
                pnl=(exitq["bid"]-entry["ask"])*50-COST
                pnls.append(pnl);multiples.append(exitq["bid"]/entry["ask"])
            equity=peak=drawdown=0;streak=maxstreak=0
            for pnl in pnls:
                equity+=pnl;peak=max(peak,equity);drawdown=max(drawdown,peak-equity)
                streak=streak+1 if pnl<0 else 0;maxstreak=max(maxstreak,streak)
            result.append(dict(signal=name,minutes=h,valid=valid,hits=hits,miss=miss,
              missing_future=missing,hit_rate=hits/valid if valid else None,
              avg_directional_points=sum(moves)/valid if valid else None,
              option_n=len(pnls),missing_option_quote=noquote,option_net_twd=sum(pnls) if pnls else None,
              option_avg_twd=sum(pnls)/len(pnls) if pnls else None,
              option_win_rate=sum(p>0 for p in pnls)/len(pnls) if pnls else None,
              max_drawdown_twd=drawdown if pnls else None,max_loss_streak=maxstreak if pnls else None,
              x10=sum(m>=10 for m in multiples),x20=sum(m>=20 for m in multiples),x50=sum(m>=50 for m in multiples)))
    return result

def export(s):
    rows=s["rows"]
    result=backtest(rows)
    (DATA/"backtest.json").write_text(json.dumps({"cost_twd":COST,"rows":len(rows),"results":result,
       "limitations":"Snapshot-only, no intrainterval stop/zero-fill, overlapping trades; missing quotes excluded and counted; no validated profitability."},ensure_ascii=False,indent=2),encoding="utf-8")
    with (DATA/"backtest.csv").open("w",encoding="utf-8-sig",newline="") as f:
        w=csv.DictWriter(f,fieldnames=list(result[0]));w.writeheader();w.writerows(result)
    fields=["ts","session_id","expiry","fut_id","fut","low","high","forward","call_act","put_act","ratio","raw_quote_date","raw_quote_time","night_date_normalized"]
    wingcols=[side+str(round(t*100)) for side in ("C","P") for t in TARGETS]
    with (DATA/"snapshots.csv").open("w",encoding="utf-8-sig",newline="") as f:
        w=csv.DictWriter(f,fieldnames=fields+wingcols+[k+"_strike" for k in wingcols]+[k+"_actual_delta" for k in wingcols]+["RR15","signals"]);w.writeheader()
        for a in rows:
            line={k:a.get(k) for k in fields}
            line.update({k:a.get("wings",{}).get(k,{}).get("iv") for k in wingcols})
            for k in wingcols:
                wing=a.get("wings",{}).get(k,{})
                contract=wing.get("contract") or ""
                line[k+"_strike"]=int(contract[1:]) if isinstance(contract,str) and re.fullmatch(r"[CP]\d+",contract) else None
                line[k+"_actual_delta"]=wing.get("delta")
            c,p=iv(a,"C"),iv(a,"P")
            line["RR15"]=c-p if None not in (c,p) else None
            line["signals"]=",".join(k for k,v in a.get("signals",{}).items() if v)
            w.writerow(line)

def format_iv(x):
    return f"{100*x:.1f}%" if number(x) else "缺值"

def analysis_lines(row, prior, active):
    """Explain observed evidence, not a forecast or a calibrated trading score."""
    history=[p for p in prior if same(row,p) and minutes(row,p)>0]
    hist=sorted(history,key=lambda p:p["ts"])
    ref={}
    for h in HORIZONS:
        eligible=[p for p in hist if abs(minutes(row,p)-h)<=2]
        if eligible:ref[h]=min(eligible,key=lambda p:abs(minutes(row,p)-h))
    c,p=iv(row,"C"),iv(row,"P")
    rr=c-p if None not in (c,p) else None
    horizon=next((h for h in (15,10,5,30) if h in ref),None)
    old=ref.get(horizon)
    move=row["fut"]-old["fut"] if old else None
    dc=c-iv(old,"C") if old and None not in (c,iv(old,"C")) else None
    dp=p-iv(old,"P") if old and None not in (p,iv(old,"P")) else None
    dr=dc-dp if None not in (dc,dp) else None
    ratio=row.get("ratio")
    prev=hist[-1] if hist else None
    prev_ratio=prev.get("ratio") if prev and minutes(row,prev)<=20 else None
    lines=["【盤勢分析】"]
    # Signal priority is explicit, not probability; simultaneous conflict is never hidden.
    bull=any(k in active for k in "ABC"); bear=any(k in active for k in "DEF")
    price_up=move is not None and move>=100
    price_down=move is not None and move<=-100
    up_activity=number(ratio) and ratio>=1.5
    down_activity=number(ratio) and ratio<=2/3
    if bull and bear:
        outlook="多空訊號互相衝突，方向未確認"
    elif "C" in active:outlook="多方加速條件成立"
    elif "F" in active:outlook="空方加速條件成立"
    elif "B" in active:outlook="多方轉折條件成立"
    elif "E" in active:outlook="空方轉折條件成立"
    elif "A" in active:outlook="出現底部背離候選，反轉仍待確認"
    elif "D" in active:outlook="出現頂部背離候選，反轉仍待確認"
    elif not old:outlook="歷史樣本不足，尚不能確認趨勢"
    elif price_up and up_activity:outlook="短線偏強，Call成交活動同步偏高"
    elif price_down and down_activity:outlook="短線偏弱，Put成交活動同步偏高"
    elif price_up:outlook="期貨短線上漲，成交活動未充分確認"
    elif price_down:outlook="期貨短線下跌，成交活動未充分確認"
    else:outlook="短線方向未明，尚無明顯加速確認"
    lines.append("結論："+outlook+"。")
    if old:
        actual=minutes(row,old)
        lines.append(f"價格：近{actual:.1f}分鐘 {move:+.0f}點（參考門檻±100點），"+("向上" if move>0 else "向下" if move<0 else "持平")+"。")
    else:lines.append("價格：尚無可比較的5/10/15/30分鐘同契約快照。")
    if rr is None:lines.append("IV偏斜：15Δ雙邊資料不足，無法判讀。")
    elif rr<=-.03:lines.append(f"IV偏斜：Put較Call高{abs(rr)*100:.1f}pp，下跌風險溢價較高；不等於即將下跌。")
    elif rr>=.03:lines.append(f"IV偏斜：Call較Put高{rr*100:.1f}pp，上漲風險溢價較高；不等於即將上漲。")
    else:lines.append(f"IV偏斜：雙邊差{rr*100:+.1f}pp，相對溢價接近。")
    if None not in (dc,dp):
        if dc>=.03 and dp>=.03:desc="雙邊IV升溫，波動溢價增加，方向未定"
        elif dc<=-.03 and dp<=-.03:desc="雙邊IV降溫，恐慌或事件溢價消退；仍可能有趨勢行情"
        elif dr>=.03:desc="Call相對溢價增加，留意向上風險重新定價"
        elif dr<=-.03:desc="Put相對溢價增加，留意向下風險重新定價"
        else:desc="IV變化未達明顯異動門檻"
        lines.append(f"IV動態：近{minutes(row,old):.1f}分鐘 C {dc*100:+.1f}／P {dp*100:+.1f}pp，{desc}。")
    else:lines.append("IV動態：歷史雙邊IV不足，不能將目前偏斜當作IV正在上升。")
    if number(ratio):
        activity="Call較活絡" if up_activity else "Put較活絡" if down_activity else "雙邊活動相對接近"
        shift=f"，前次{prev_ratio:.2f}→目前{ratio:.2f}" if number(prev_ratio) else ""
        lines.append(f"成交活動：{activity}（C/P {ratio:.2f}{shift}）；不能判定主動買入或賣出。")
    else:lines.append("成交活動：缺少有效增量或分母為零，暫不判讀。")
    # Pre-warning conditions only; don't call a bottom before price confirms.
    if prev and minutes(row,prev)<=8:
        if number(row.get("low")) and number(prev.get("low")) and row["low"]<prev["low"]:
            lines.append("低點觀察："+("創新低且Put IV較早期下降，留意空方衰竭；仍可能再破底。" if dp is not None and dp<0 else "交易時段低點再下移，尚無止跌確認。"))
        if number(row.get("high")) and number(prev.get("high")) and row["high"]>prev["high"]:
            lines.append("高點觀察："+("創新高且Call IV較早期下降，留意多方衰竭；仍可能再創高。" if dc is not None and dc<0 else "交易時段高點上移，尚無見頂確認。"))
    # Only observed levels; not claims of support/resistance or future targets.
    recent=[x["fut"] for x in hist if minutes(row,x)<=15]
    if len(recent)>=2:
        lo,hi=min(recent),max(recent)
        lines.append(f"近15分已觀測取樣區間：{lo:,.0f}～{hi:,.0f}（不是真實5分K高低）。")
        lines.append(f"後續觀察：站上{hi:,.0f}且C/P≥2，留意上攻加速；跌破{lo:,.0f}且C/P≤0.5，留意下跌加速。單次突破不保證延續。")
    else:
        lines.append("後續觀察：累積同契約快照後，檢查前高低突破及成交活動是否同步。")
    if bull and not bear:lines.append("失效觀察：再創低且Put IV回升、Put活動增加，需重新評估多方訊號。")
    elif bear and not bull:lines.append("失效觀察：再創高且Call IV回升、Call活動增加，需重新評估空方訊號。")
    if row.get("session_id","").endswith("/night"):
        lines.append("夜盤模式：僅觀察急動及IV異動，A～F日盤訊號未啟用。")
    lines.append("研究門檻尚未多日驗證；不是方向機率或交易指令。")
    return lines

def wing_display(wing, side):
    contract = wing.get("contract") or ""
    if isinstance(contract,str) and re.fullmatch(r"[CP]\d+",contract) and contract.startswith(side):
        strike = f"{int(contract[1:]):,}"
    else:
        strike = "履約價缺值"
    delta = wing.get("delta")
    actual = f"（實際Δ {abs(delta)*100:.1f}）" if number(delta) else ""
    return f"{strike} {side} {format_iv(wing.get('iv'))}{actual}"


def message(row,prior,active,new,now):
    lines=[f"TXO IV {RELEASE}｜{now:%m/%d %H:%M} 台灣",f"行情時間 {row['ts'][11:19]}｜{row['session_id']}｜到期 {row['expiry'][:10]}",
           f"台指期 {row['fut']:,.0f}｜合成遠期 {row['forward']:,.0f}" if number(row.get("forward")) else f"台指期 {row['fut']:,.0f}｜合成遠期缺值"]
    if row.get("night_date_normalized"):
        lines.append("時間註記：夜盤原始日期按開盤日跨日換算，成交時間仍採來源欄位；非獨立驗證。")
    for d in (10,15,25):
        cw,pw=(row.get("wings",{}).get(s+str(d),{}) for s in ("C","P"))
        c,p=cw.get("iv"),pw.get("iv")
        lines.append(f"{d}Δ｜"+(f"RR {100*(c-p):+.1f}pp" if None not in (c,p) else "RR 缺值"))
        lines.append("  "+wing_display(cw,"C"))
        lines.append("  "+wing_display(pw,"P"))
    lines.append("履約價為最接近目標Δ的實際契約；顯示IV為固定Δ插值，非該契約精確IV。")
    for h in HORIZONS:
        matches=[p for p in prior if same(row,p) and abs(minutes(row,p)-h)<=2]
        if matches:
            p=min(matches,key=lambda x:abs(minutes(row,x)-h))
            vals=[iv(row,s)-iv(p,s) if None not in (iv(row,s),iv(p,s)) else None for s in ("C","P")]
            lines.append(f"{h}分 15Δ C/P變化："+"/".join(f"{v*100:+.1f}pp" if v is not None else "缺值" for v in vals))
    ratio=row.get("ratio")
    lines.append(f"C/P同履約價成交口數增量比 {ratio:.2f}" if number(ratio) else "C/P成交增量缺值／零分母")
    lines.append("新訊號："+("、".join(k+" "+NAMES[k] for k in new) or "無"))
    lines.append("目前成立："+("、".join(k+" "+NAMES[k] for k in active) or "無"))
    lines.extend(analysis_lines(row,prior,active))
    lines.append("資料為行情快照，非連續5分K；成交口數非主動買賣。訊號未經多日驗證。")
    return "\n".join(lines)

def deliver(legacy,msg,dry,private=False):
    # Public Actions logs must not publish the third-party flow payload.
    print("V5.2 私人 Telegram 分析已準備（含第三方籌碼，省略公開日誌）" if private else msg)
    if dry:return
    try:
        # Telegram allows 4096 characters; split at line boundaries if necessary.
        parts=[];part=""
        for line in msg.splitlines(keepends=True):
            if len((part+line).encode("utf-16-le"))//2>3800 and part:
                parts.append(part.rstrip());part=""
            while len(line.encode("utf-16-le"))//2>3800:
                parts.append(line[:1800]);line=line[1800:]
            part+=line
        if part:parts.append(part.rstrip())
        for part in parts:legacy.send_telegram(part)
    except Exception as e:
        # requests errors can contain a URL with the bot token; never print raw error.
        raise RuntimeError("Telegram 發送失敗："+(str(e) if isinstance(e,RuntimeError) and str(e).startswith("Telegram 傳送失敗 HTTP ") else type(e).__name__)) from None

def self_test(legacy):
    F,K,T,vol=36000,36500,.002,.5
    price=legacy.black76_price(F,K,T,vol,True)
    assert abs(legacy.implied_vol(price,F,K,T,True)-vol)<1e-6
    now=legacy.now_taipei().replace(hour=10,minute=0,second=0,microsecond=0)
    assert fresh(stamp(now.strftime("%Y%m%d"),"100000",now),now)
    assert not fresh(stamp(now.strftime("%Y%m%d"),"090000",now),now)
    night=now.replace(year=2026,month=12,day=17,hour=3,minute=39)
    assert exchange_stamp("20261216","033855",night,"night")[1]
    assert fresh(exchange_stamp("20261216","033850",night,"night")[0],night)
    assert not fresh(exchange_stamp("20261216","033000",night,"night")[0],night)
    assert not fresh(exchange_stamp("20261215","033850",night,"night")[0],night)
    assert not fresh(exchange_stamp("20261216","233850",night,"night")[0],night)
    assert not exchange_stamp("20261217","033850",night,"night")[1]
    assert exchange_stamp("","033850",night,"night")[0] is None
    assert not exchange_stamp("20261216","033850",night,"day")[1]
    # Regression: seven closer single-sided quotes must not hide good pairs.
    def book(k,call,clock="100000"):
        mid=legacy.black76_price(F,k,T,vol,call)
        return dict(strike=float(k),is_call=call,bid=mid*.99,ask=mid*1.01,
                    volume=10,quote_date=now.strftime("%Y%m%d"),quote_time=clock)
    singles=[book(F+j*50,True) for j in range(-3,4)]
    matched=[book(k,side) for k in (F-200,F+200) for side in (True,False)]
    _,_,_,synthetic=wing_iv(singles+matched,F,T,legacy,now,now,"day")
    assert abs(synthetic-F)<.001
    try:
        wing_iv(singles+matched[:2]+[book(F+200,True),book(F+200,False,"095659")],
                F,T,legacy,now,now,"day")
    except ValueError as e:
        assert "有效配對不足" in str(e) and "時間不合格 1" in str(e)
    else:
        raise AssertionError("stale quote must not enter parity")
    try:
        wing_iv(singles+[book(k,side) for k in (F+1050,F+1100) for side in (True,False)],
                F,T,legacy,now,now,"day")
    except ValueError as e:
        assert "有效配對不足" in str(e)
    else:
        raise AssertionError("far pairs must not enter ATM parity")
    example=now.replace(year=2026,month=12,day=16)
    assert legacy.parse_native_option("TXO36500L6",example)[2].day==16
    assert legacy.parse_native_option("TXX36500X6",example)[2].day==18
    assert legacy.parse_native_option("TXX36500X6-N",example)==(False,36500.0,legacy.nth_weekday(2026,12,4,3).replace(hour=13,minute=30,tzinfo=legacy.TAIPEI))
    assert legacy.parse_native_option("TXO36500L6-O",example)[0] is True
    assert legacy.parse_native_option("TXO-R",example) is None
    partial=[{"SymbolID":f"TXX{k}{side}6-N"} for k in range(32400,32900,100) for side in ("L","X")]
    full=[{"SymbolID":f"TXX{k}{side}6-N"} for k in range(35000,37100,100) for side in ("L","X")]
    assert not legacy.option_coverage(partial,36000,example)[0]
    assert legacy.option_coverage(full,36000,example)[0]
    assert legacy.parse_native_option("TX215700A4-O",example.replace(year=2024,month=1,day=8))[2].day==10
    def row(i,fut,low,high,c,p,ca,pa):
        return dict(ts=(now+timedelta(minutes=i*5)).isoformat(),session_id="test/day",expiry="test",fut_id="TX",
          fut=fut,low=low,high=high,wings={"C15":{"iv":c},"P15":{"iv":p}},call_act=ca,put_act=pa,ratio=ca/pa)
    rows=[row(0,35000,34900,35100,.8,.9,10,30),row(1,34900,34890,35100,.7,.8,12,25),
          row(2,34890,34880,35100,.65,.75,15,20),row(3,35000,34870,35100,.6,.7,30,15)]
    assert signals(rows)["A"] and signals(rows)["B"]
    assert "39,500 C" in wing_display({"contract":"C39500","iv":.49,"delta":.102},"C")
    assert "履約價缺值" in wing_display({},"P")
    assert "歷史樣本不足" in "\n".join(analysis_lines(rows[0],[],[]))
    assert "多方轉折條件成立" in "\n".join(analysis_lines(rows[-1],rows[:-1],["A","B"]))
    assert "互相衝突" in "\n".join(analysis_lines(rows[-1],rows[:-1],["A","D"]))
    assert "IV動態" in "\n".join(analysis_lines(rows[-1],rows[:-1],[]))
    mirrored=[]
    for a in rows:
        b=dict(a,fut=72000-a["fut"],low=72000-a["high"],high=72000-a["low"],call_act=a["put_act"],put_act=a["call_act"],ratio=1/a["ratio"],
               wings={"C15":a["wings"]["P15"],"P15":a["wings"]["C15"]})
        mirrored.append(b)
    assert signals(mirrored)["D"] and signals(mirrored)["E"]
    assert volume_delta({"vols":{"C35000":12,"C35100":12,"C35200":12,"P35000":15,"P35100":15,"P35200":15}},
       {"fut":35100,"vols":{s+str(k):10 for s in ("C","P") for k in (35000,35100,35200)}})==(6,15)
    rows[-1]["signals"]={"A":True}
    assert backtest(rows)[0]["missing_future"]==1
    print("V4 self-test PASS: IV, quote time, symmetric signals, matched volume, missing future")
    return 0

def periodic_context(s,now,session,sid,force=False):
    b=flow.bucket(now,session)
    due=s.get("last_summary_bucket")!=b
    rec=flow.poll(s,now,session,sid,b) if due or force else None
    return b,due,rec

def observed_iv_lines(m, market_history):
    """Informational comparison only; never changes strict radar/pressure signals."""
    if m.get("option_error") or not m.get("expiry"):
        return []
    wings=m.get("wings") or {}
    lines=[]
    for delta in (10,15,25):
        items=[]
        for side,field in (("C","call15"),("P","put15")):
            wing=wings.get(side+str(delta),{})
            value=wing.get("iv",m.get(field) if delta==15 else None)
            if not v5.positive(value):continue
            contract=wing.get("contract") or ""
            strike=f"{int(contract[1:]):,}" if re.fullmatch(side+r"\d+",contract) else "履約價缺值"
            items.append(f"{side} {strike} {value*100:.1f}%")
        if items:lines.append(f"{delta}Δ｜"+"／".join(items))
    if wings and lines:lines.append("履約價為最接近目標Δ的契約；IV為目標Δ估值")
    if not v5.pressure_valid(m):
        if lines:lines.append("15Δ雙側IV不足，僅顯示有效單側數據")
        return lines
    c,p=m["call15"],m["put15"]
    skew=100*(p-c)
    lines.append(f"15Δ偏斜：Put－Call {skew:+.2f}百分點"
                 +("（下跌風險溢價較高）" if skew>0 else "（上漲風險溢價較高）" if skew<0 else "（雙側相同）"))
    comparable=[q for q in market_history if v5.same_market(m,q)
                and q.get("expiry")==m["expiry"] and v5.pressure_valid(q)
                and v5.elapsed(m,q)>0]
    if comparable:
        old=max(comparable,key=v5.ts)
        dt=v5.elapsed(m,old)
        dc,dp=100*(c-old["call15"]),100*(p-old["put15"])
        change=dp-dc
        lines.append(f"上次有效比較（{old['ts'][11:16]}，實際隔 {dt:.1f} 分）："
                     f"期貨 {m['fut']-old['fut']:+,.0f}點，C IV {dc:+.2f}／P IV {dp:+.2f}百分點")
        if dc<0 and dp<0:desc="雙邊IV降溫"
        elif dc>0 and dp>0:desc="雙邊IV升溫"
        else:desc="雙側IV變化不同"
        if change<-.000001:desc+="；Put相對風險溢價縮小"
        elif change>.000001:desc+="；Put相對風險溢價擴大"
        lines.append(desc+"（端點比較，非短線警訊）")
    else:
        lines.append("尚無本盤同契約有效IV基準；本次已保存")
    windows=[]
    for h in HORIZONS:
        w=v5.pressure_window(m,market_history,h)
        if w:windows.append(f"{h}分（實際{w['minutes']:.1f}）C{w['call_pp']:+.2f}/P{w['put_pp']:+.2f}")
    if windows:lines.append("連續可比IV變化（百分點）："+"；".join(windows))
    return lines

def brief_report(now, m, rec, history, *, due=False, previous=None, active=(),
                 ended=(), extra=(), downgrade=False, recovery=False,
                 exchange_status="期貨／IV資料暫停", market_history=()):
    """Translate the existing research rules into a concise, quality-gated report."""
    side_name={"up":"偏多","down":"偏空"}
    reasons=[]; directions=set(); levels=[]; notes=[]; observations=[]
    q=rec.get("snapshot") if rec else None
    if m:
        price=m["fut"]
        price_line=f"台指期 {price:,.0f} 點"
        if previous and v5.same_market(m,previous):
            dt=v5.elapsed(m,previous)
            if dt>0:
                price_line+=f"｜距上次 {dt:.1f}分 {price-previous['fut']:+,.0f} 點"
        if v5.positive(m.get("open")):
            price_line+=f"｜較開盤 {price-m['open']:+,.0f} 點"
        low,high=m.get("low"),m.get("high")
        if v5.positive(low) and v5.positive(high) and low<high and low<=price<=high:
            pos=(price-low)/(high-low)
            desc="接近本盤高點" if pos>=.8 else "接近本盤低點" if pos<=.2 else "位於本盤區間中段"
            observations.append(f"價格：{desc}，距低點 {price-low:,.0f}／距高點 {high-price:,.0f} 點")
        a=m["radar"]; p=m.get("pressure") or {}
        if a["direction"]=="mixed":directions.update(("up","down"))
        elif a["direction"] in side_name:directions.add(a["direction"])
        radar_words={"gap_retrace":"開盤已回吐夜盤漲跌幅",
                     "open_failure":"開盤原方向失守","range_break":"價格突破前段區間",
                     "iv_divergence":"選擇權風險變化與價格不同步",
                     "iv_reprice":"選擇權相對風險轉向","extreme_fade":"盤中急漲／急跌後回吐"}
        for d in ("down","up"):
            ev=a["evidence"][d]
            if ev:reasons.append(side_name[d]+"："+ "、".join(radar_words[k] for k in ev))
        if p.get("direction") in side_name:
            d=p["direction"];directions.add(d)
            iv_words="下跌保護變貴、上漲選擇權相對降溫" if d=="down" else "上漲選擇權變貴、下跌保護相對降溫"
            if p["signal"]=="divergence":iv_words+="；價格尚未同步"
            elif p["signal"]=="sync":iv_words+="；價格同步"
            if p.get("accelerating"):iv_words+="，變化加快"
            reasons.append("IV："+iv_words)
        elif m.get("option_error"):
            notes.append("IV暫停（報價品質不足）")
        elif not v5.pressure_valid(m):
            notes.append("IV雙側資料不足（部分有效值仍顯示）")
        elif not (p.get("window5") or p.get("window15")):
            notes.append("本次IV有效；缺連續5/15分鐘快照，短線警訊未確認")
        else:notes.append("IV無明顯異動")
        observations.extend(observed_iv_lines(m,market_history))
        if active:
            directions.update(d for d,keys in (("up","ABC"),("down","DEF")) if any(k in keys for k in active))
            reasons.append("其他警訊："+"、".join(NAMES[k] for k in active))
        r=a.get("recent_range") or a.get("opening_range")
        if r:levels.append(f"前段高低 {r['low']:,.0f}～{r['high']:,.0f}")
        elif v5.positive(m.get("low")) and v5.positive(m.get("high")):
            levels.append(f"本盤高低 {m['low']:,.0f}～{m['high']:,.0f}")
    else:
        price_line="期交所行情未採用"
        notes.append(exchange_status)
    if q:
        prior=[r for r in history if r.get("bucket")!=rec["bucket"]]
        f=flow.assess(q,prior)
        matching=bool(m and m.get("expiry") and m["expiry"][:10]==q["expiry"]
                      and abs((datetime.fromisoformat(m["ts"])-flow.time(q)).total_seconds())<=90
                      and abs(m["fut"]-q["fut"])<=max(50,m["fut"]*.0015))
        if f["direction"]:
            d=f["direction"]
            if matching:directions.add(d)
            desc="買權淨賣增加、賣權淨買增加" if d=="down" else "買權淨買增加、賣權淨賣增加"
            if f["signal"]=="divergence":desc+="；價格尚未同步"
            elif f["signal"]=="sync":desc+="；來源價格同步"
            if f["accelerating"]:desc+="、速度加快"
            reasons.append("籌碼："+desc+("（獨立訊號）" if not matching else ""))
        else:
            bias=q["c"]-q["p"]
            desc=f"本盤多空力道 {bias:+,} 口（"+("偏多" if bias>0 else "偏空" if bias<0 else "持平")+"）"
            desc+="；近期雙側訊號未達門檻" if f["w5"] or f["w15"] else "；近期變化待累積"
            reasons.append("籌碼："+desc)
        call=flow.top(q,"C","sell",True); put=flow.top(q,"P","sell",False)
        if call:levels.append(f"上方買權賣量集中 {call[0]:,}")
        if put:levels.append(f"下方賣權賣量集中 {put[0]:,}")
        notes.append("籌碼"+q["ts"][11:19]+("，與期交所到期日／時間／價格未能匹配，分開觀察" if m and not matching else ""))
        if not m:notes.append(f"籌碼來源大台 {q['fut']:,.0f}，無法交叉確認")
    elif rec:
        error=rec.get("error") or ""
        why=("連線逾時" if "逾時" in error else "限流／服務暫停" if "限流" in error
             else "HTTP 401（授權失敗）" if "HTTP 401" in error
             else "HTTP 403（權限不足）" if "HTTP 403" in error
             else "尚未設定" if "尚未設定" in error else "資料未取得或不合格")
        notes.append("籌碼未判讀（"+why+"）")
    else:notes.append("本輪未更新籌碼")
    if len(directions)>1:
        outlook="🟡 多空訊號衝突"; watch="先看價格突破後，各項訊號是否轉為同向"
    elif directions:
        d=next(iter(directions));outlook=("🟢 偏空｜留意下跌風險" if d=="down" else "🔴 偏多｜留意上漲風險")
        watch=("留意前低是否失守；若價格回穩且空方警訊消退，需重新評估" if d=="down"
               else "留意前高是否突破；若價格回落且多方警訊消退，需重新評估")
    elif not m:
        outlook="⚪ 資料不足，暫不判方向";watch="等待期交所行情恢復，不以單一來源推斷"
    elif not (a["available"]["iv"] or (p.get("window5") or p.get("window15"))):
        outlook="⚪ 短線方向未確認";watch="觀察價格位置及IV端點變化；等待連續短線快照"
    else:
        outlook="🟡 暫無明確轉折訊號";watch="觀察前高低突破及選擇權風險是否同步"
    lines=[f"TXO IV {RELEASE}｜{now:%m/%d %H:%M}｜"+("定期分析" if due else "異動更新"),
           outlook,price_line,"原因："]
    lines.extend("・"+reason for reason in reasons or ["目前沒有足夠的同向警訊"])
    if observations:lines.extend(observations)
    if extra:lines.append("異動："+"；".join(extra))
    if downgrade or ended:lines.append("原警訊部分消退，並非反向確認")
    if recovery:lines.append("✅ 行情或IV資料已恢復")
    if levels:lines.append("觀察價位："+"；".join(levels))
    if m:
        notes.insert(0,"行情"+m["ts"][11:19]+(" 到期"+m["expiry"][:10] if m.get("expiry") else ""))
    lines += ["接下來："+watch,"資料："+"；".join(notes),"研究警訊，非預測保證；集中價位不等於支撐壓力。"]
    return "\n".join(lines)

def send_periodic(legacy,s,b,due,rec,msg,dry,m=None,brief=None):
    if brief is not None and os.getenv("TXO_REPORT_STYLE","").lower()!="detail":
        msg=brief_report(m=m,rec=rec,history=s.get("flow_history",[]),due=due,**brief)
    elif rec is not None:
        msg += "\n\n"+flow.render(rec,s.get("flow_history",[]),m)
    if rec is not None:
        # Explicit redacted health verdict lets the owner verify integration
        # through public Actions logs without disclosing the source payload.
        print("V5.2 external flow validation PASS (payload redacted)" if rec.get("snapshot")
              else "V5.2 external flow validation unavailable")
    # Save source request/backoff even when Telegram fails.
    save(s)
    deliver(legacy,msg,dry,private=bool(rec and rec.get("snapshot")))
    if due and not dry:
        s["last_summary_bucket"]=b;save(s)

def run(legacy):
    if "--self-test" in sys.argv:return self_test(legacy)
    now=legacy.now_taipei()
    dry=os.getenv("DRY_RUN")=="1";force=os.getenv("FORCE_SEND")=="1"
    if force and os.getenv("TELEGRAM_TEST_ONLY")=="1":
        deliver(legacy,f"TXO IV {RELEASE} Telegram 測試成功（不依賴行情）",dry);return 0
    session=legacy.session_of(now)
    if not session:
        if force:deliver(legacy,f"TXO IV {RELEASE}：目前非監控時段，無即時訊號。",dry)
        return 0
    s=load();sid=session_id(now,session)
    market=s.setdefault("market_rows",[])
    # First validate FUTURES independently. Unusable futures suspend all market analysis.
    try:
        d=legacy.fetch_live()
        now=legacy.now_taipei()
        raw_date,raw_clock=d.get("quote_date"),d.get("quote_time")
        qt,corrected=exchange_stamp(raw_date,raw_clock,now,session)
        age=(now-qt).total_seconds() if qt is not None else None
        print(f"Futures clock: contract={d.get('fut_id')!r}, raw_date={raw_date!r}, raw_time={raw_clock!r}, now={now.isoformat()}, normalized={qt}, age_sec={age}, night_date_adjusted={corrected}")
        month=v5.contract_month(d.get("fut_id"),now.year)
        if not month or not v5.positive(d.get("fut_last")):raise ValueError("期貨契約或價格無效")
        if qt is None:raise ValueError(f"期貨行情時間缺失或無法解析（來源 {raw_date!r} {raw_clock!r}）")
        if not fresh(qt,now):raise ValueError(f"期貨報價時間不合格（來源 {raw_date} {raw_clock}，時間差 {age:.0f} 秒，允許 -10～180 秒）")
        if legacy.session_of(now)!=session or session_id(now,session)!=sid:raise ValueError("交易時段已切換")
        if legacy.session_of(qt)!=session or session_id(qt,session)!=sid:raise ValueError("期貨來源時間不屬於目前交易時段")
    except Exception as e:
        s["futures_fail"]=s.get("futures_fail",0)+1;save(s)
        detail=str(e) if isinstance(e,(ValueError,RuntimeError)) else type(e).__name__
        print("V5.2 期交所期貨即時資料不可用，暫停期貨／IV訊號："+detail)
        # External net flow may still be usable even when the exchange futures quote fails.
        if legacy.session_of(now)!=session or session_id(now,session)!=sid:return 1
        b,due,rec=periodic_context(s,now,session,sid,force)
        usable=bool(rec and rec.get("snapshot"))
        if force or s["futures_fail"] in (1,3) or (due and usable):
            send_periodic(legacy,s,b,due,rec,
                f"TXO IV {RELEASE} 資料品質警報｜{now:%m/%d %H:%M:%S} 台灣\n{detail}。期交所期貨／IV判讀暫停（連續 {s['futures_fail']} 次）。",dry,brief={"now":now,"exchange_status":f"期貨／IV資料暫停（連續{s['futures_fail']}次）"})
        else:save(s)
        # Failed source does not produce a market signal; valid independent flow still delivered.
        return 1
    futures_recovered=s.get("futures_fail",0)>0
    s["futures_fail"]=0
    if market and qt<=datetime.fromisoformat(market[-1]["ts"]):
        print("V5 重複或倒序行情，不新增訊號")
        b,due,rec=periodic_context(s,now,session,sid,force)
        if force or (due and rec and rec.get("snapshot")):
            send_periodic(legacy,s,b,due,rec,f"TXO IV {RELEASE}：期交所重複或倒序行情時間，不新增訊號。",dry,brief={"now":now,"exchange_status":"期貨行情時間重複／倒序，暫停判讀"})
        else:save(s)
        return 0
    rows=s["rows"]
    expiry=None;wings={};quotes={};vols={};forward=None;option_error=None
    # The legacy quality gate remains strict and is now isolated from futures.
    try:
        if d.get("option_error"):raise ValueError(d["option_error"])
        expiry=d["expiry"];T=(expiry-qt).total_seconds()/(365*86400)
        if T<=0:raise ValueError("選擇權已到期")
        wings,quotes,vols,forward=wing_iv(d["chain"],d["fut_last"],T,legacy,now,qt,session)
        if not number(forward):raise ValueError("選擇權推估遠期無效")
    except Exception as e:
        option_error=str(e) if isinstance(e,(RuntimeError,ValueError)) else type(e).__name__
        print("V5 IV資料不可用，僅保留期貨價格分析："+option_error)
        expiry=None;wings={};quotes={};vols={};forward=None
    old_option_fail=s.get("option_fail",0)
    if option_error:s["option_fail"]=old_option_fail+1
    else:s["option_fail"]=0
    option_recovered=old_option_fail>0 and option_error is None
    active=[];new=[];ended=[];extra=[];ratio=None;prior=[];row=None;record_legacy=False
    if option_error is None:
        row=dict(ts=qt.isoformat(),session_id=sid,expiry=expiry.isoformat(),fut_id=d["fut_id"],
             fut=d["fut_last"],low=d.get("fut_low"),high=d.get("fut_high"),forward=forward,
             raw_quote_date=raw_date,raw_quote_time=raw_clock,night_date_normalized=corrected,
             wings=wings,quotes=quotes,vols=vols,call_act=None,put_act=None,ratio=None)
        record_legacy=not rows or (qt>datetime.fromisoformat(rows[-1]["ts"]) and
            (os.getenv("V5_OPENING_WATCH")!="1" or not same(row,rows[-1]) or minutes(row,rows[-1])>=4.5))
        if record_legacy:
            prev=rows[-1] if rows and same(row,rows[-1]) else None
            # Do not bridge a known failed IV sample. Old V4 state remains readable.
            if market and market[-1].get("option_error"):prev=None
            if prev and (3 if session=="day" else 10)<=minutes(row,prev)<=(8 if session=="day" else 20):
                ca,pa=volume_delta(row,prev);row.update(call_act=ca,put_act=pa,ratio=ca/pa if ca is not None and pa else None)
            ratio=row.get("ratio")
            prior=[p for p in rows[-120:] if same(row,p)]
            row["signals"]=signals(prior+[row]) if session=="day" and prev else {k:False for k in NAMES}
            active=[k for k,v in row["signals"].items() if v]
            old=prev.get("signals",{}) if prev and minutes(row,prev)<=8 else {}
            new=[k for k in active if not old.get(k)]
            ended=[k for k,v in old.items() if v and not row["signals"].get(k)]
            if prev and 3<=minutes(row,prev)<=(8 if session=="day" else 20):
                for side in ("C","P"):
                    a,b=iv(row,side),iv(prev,side)
                    if None not in (a,b) and abs(a-b)>=(.05 if session=="day" else .08):extra.append(f"{side}15 IV {100*(a-b):+.1f}pp")
            s["rows"]=(rows+[row])[-MAX_ROWS:]
        # Intermediate one-minute observations still contribute IV to V5, not duplicate V4 events.
    # V5 price observations continue even when the IV quality gate fails.
    m=dict(ts=qt.isoformat(),session_id=sid,fut_id=d["fut_id"],fut_month=month,
           fut=d["fut_last"],open=d.get("fut_open"),ref=d.get("fut_ref"),
           high=d.get("fut_high"),low=d.get("fut_low"),fut_volume=d.get("fut_volume"),
           expiry=expiry.isoformat() if expiry else None,wings=wings,call15=iv(row,"C") if row else None,
           put15=iv(row,"P") if row else None,ratio=ratio,option_error=option_error,
           night_close=None,night_source=None)
    # Source opening price must be positive and consistent with observed cumulative extremes.
    if not v5.positive(m["open"]) or (v5.positive(m["low"]) and m["open"]<m["low"]) or (v5.positive(m["high"]) and m["open"]>m["high"]):
        m["open"]=None
    print(f"V5 futures source fields: month={month}, open={m['open']}, ref={m['ref']}, high={m['high']}, low={m['low']}, volume={m['fut_volume']}")
    if session=="day":
        key=now.date().isoformat()+"/"+month
        cache=s.setdefault("night_reference",{})
        saved=cache.get(key,{})
        if not v5.positive(saved.get("price")) and (not saved.get("attempt") or (now-datetime.fromisoformat(saved["attempt"])).total_seconds()>=900):
            # The endpoint provides latest daily data, never assume it is today's night report.
            try:price=legacy.fetch_night_close(now.date().isoformat(),month)
            except Exception as exc:
                print("V5 night reference error:",type(exc).__name__);price=None
            saved={"attempt":now.isoformat(),"price":price}
            cache.clear();cache[key]=saved
        if v5.positive(saved.get("price")):
            m.update(night_close=saved["price"],night_source="official")
        else:
            fallback=v5.approximate_night_close(market,m)
            if fallback:m.update(night_close=fallback["price"],night_source=fallback["source"])
    m["pressure"]=v5.pressure_assess(m,market)
    m["pressure_event"]=v5.pressure_event(m,market)
    m["radar"]=v5.assess(m,market)
    m["event"]=v5.event(m,market)
    previous=next((q for q in reversed(market) if v5.same_market(m,q)),None)
    if previous and 0<v5.elapsed(m,previous)<=(8 if session=="day" else 20):
        delta=m["fut"]-previous["fut"]
        if abs(delta)>=(300 if session=="day" else 400):extra.append(f"期貨急動 {delta:+.0f}點")
    downgrade=bool(previous and previous.get("radar",{}).get("level",0)>0 and
                   m["radar"]["level"]<previous["radar"]["level"])
    s["market_rows"]=(market+[m])[-MAX_ROWS:]
    save(s);export(s);v5.export(s["market_rows"],DATA)
    print(f"V5.4 snapshot saved: ts={m['ts']}; market_rows={len(s['market_rows'])}; "
          f"valid_IV={v5.pressure_valid(m)}; wings={len(wings)}; "
          f"previous_gap_min={v5.elapsed(m,previous):.2f}" if previous else
          f"V5.4 snapshot saved: ts={m['ts']}; market_rows={len(s['market_rows'])}; "
          f"valid_IV={v5.pressure_valid(m)}; wings={len(wings)}; no prior session sample")
    title=f"TXO IV {RELEASE}｜{now:%m/%d %H:%M} 台灣\n行情時間 {m['ts'][11:19]}｜{sid}｜{month}"
    msg=title+"\n"+v5.render(m)
    if option_error:
        msg+=f"\n⚠️ IV暫停：{option_error}（連續{s['option_fail']}次；僅期貨價格判讀）"
    elif row and record_legacy:
        # Preserve detailed V4 report without repeating the headline.
        msg+="\n\n【原有IV與A～F分析】\n"+"\n".join(message(row,prior,active,new,now).splitlines()[2:])
    elif row:
        msg+="\n\n【IV快照；原A～F每約5分鐘評估】"
        for delta in (10,15,25):
            msg+=f"\n{delta}Δ｜"+ "／".join(wing_display(wings.get(side+str(delta),{}),side) for side in ("C","P"))
    if row:
        msg+="\n\n【本盤有效IV比較（非額外警訊）】\n"+"\n".join(observed_iv_lines(m,market))
    if downgrade:msg+="\n預警降級：原條件不再完整成立／資料不足，非自動停損。"
    if ended:msg+="\n原A～F不再成立："+",".join(ended)+"（非自動停損）"
    if extra:msg+="\n異動："+"；".join(extra)
    if futures_recovered:msg="✅ 期貨行情恢復\n"+msg
    if option_recovered:msg="✅ IV資料品質恢復\n"+msg
    report_now=legacy.now_taipei()
    b,due,rec=(periodic_context(s,report_now,session,sid,force)
               if legacy.session_of(report_now)==session and session_id(report_now,session)==sid
               else (None,False,None))
    # Each scheduled 5-minute day / 15-minute night bucket returns analysis
    # even without a newly triggered signal. Opening polling stays ~1 minute,
    # but only periodic summaries fetch the external API. Existing event alerts remain.
    notify_quality=bool(option_error and s["option_fail"] in (1,3))
    if force or due or futures_recovered or option_recovered or notify_quality or m["event"] or m["pressure_event"] or downgrade or (session=="day" and previous is None) or new or ended or extra:
        if due:msg+="\n定期分析："+("日盤約5分鐘" if session=="day" else "夜盤約15分鐘")
        send_periodic(legacy,s,b,due,rec,msg,dry,m,brief=dict(now=report_now,previous=previous,active=active,ended=ended,extra=extra,downgrade=downgrade,recovery=futures_recovered or option_recovered,market_history=market))
    else:print(msg)
    return 0

