"""V5 reversal radar: auditable snapshot research, not a trading probability."""
import csv
import json
import math
import re
from datetime import datetime, timedelta
from statistics import median

HORIZONS=(5,10,15,30)
GAP_MIN=.01
GIVEBACK_MIN=.30
RR_CHANGE=.02
IV_CONFIRM=.03
LEVELS={-1:"灰燈｜資料不足",0:"綠燈｜暫無反轉預警",1:"黃燈｜結構異常",
        2:"橘燈｜轉折風險升高",3:"紅燈｜價格與IV轉折條件成立"}
NAMES={"gap_retrace":"夜盤漲跌幅回吐","open_failure":"開盤方向失守",
       "range_break":"關鍵區間突破","iv_divergence":"價格與IV背離",
       "iv_reprice":"IV相對溢價轉向","extreme_fade":"衝高／探低回吐"}
DIRECTION={"down":"開高走低／空方轉折","up":"開低走高／多方轉折","mixed":"多空證據衝突",None:"尚無方向確認"}

def num(value):
    return isinstance(value,(int,float)) and not isinstance(value,bool) and math.isfinite(value)
def positive(value):
    return num(value) and value>0
def parsed_number(value):
    try:
        n=float(str(value).replace(",","").strip())
        return n if positive(n) else None
    except (ValueError,TypeError):
        return None
def ts(row):
    return datetime.fromisoformat(row["ts"])
def elapsed(cur,old):
    return (ts(cur)-ts(old)).total_seconds()/60
def same_market(a,b):
    return bool(a.get("fut_month") and a.get("fut_month")==b.get("fut_month") and a.get("session_id")==b.get("session_id"))
def contract_month(fut_id, year):
    match=re.fullmatch(r"TXF([A-L])(\d)(?:-[FM])?",str(fut_id or ""))
    if not match:return None
    letter,digit=match.groups()
    years=[y for y in range(year-1,year+3) if y%10==int(digit)]
    return f"{years[0]}{ord(letter)-64:02d}" if len(years)==1 else None
def official_night_close(data,day,month):
    """Exact trade date, futures month and night-session record only."""
    if not month or not isinstance(data,list):return None
    norm=str(day).replace("-","").replace("/","")
    values=set()
    for q in data:
        if not isinstance(q,dict):continue
        if (str(q.get("Date","")).replace("-","").replace("/","")==norm and
            q.get("Contract")=="TX" and str(q.get("ContractMonth(Week)","")).strip()==month and
            str(q.get("TradingSession","")).strip() in ("盤後","盤後交易時段")):
            last=parsed_number(q.get("Last"))
            if last is not None:values.add(last)
    return values.pop() if len(values)==1 else None
def approximate_night_close(history,cur):
    """Strict near-close fallback. Never label a snapshot the official close."""
    if not cur["session_id"].endswith("/day") or not cur.get("fut_month"):return None
    now=ts(cur)
    expected=now.date() if now.weekday()!=0 else now.date()-timedelta(days=2)
    options=[]
    for q in history:
        t=ts(q)
        if (q.get("fut_month")==cur["fut_month"] and q.get("session_id","").endswith("/night")
            and t.date()==expected and (t.hour,t.minute)>=(4,55) and (t.hour,t.minute)<=(5,0)
            and t<now and positive(q.get("fut"))):
            options.append(q)
    if not options:return None
    q=max(options,key=ts)
    return {"price":q["fut"],"source":"near_close_snapshot","time":q["ts"]}

def assess(row,history):
    """Current and previously observed data only. Risk levels are uncalibrated rules."""
    F=row.get("fut")
    out={"level":-1,"direction":None,"evidence":{"up":[],"down":[]},"giveback_pct":None,
         "gap_pct":None,"night_gap_pct":None,"iv_horizon":None,"price_move":None,
         "rr_change_pp":None,"call_change_pp":None,"put_change_pp":None,"opening_range":None,
         "recent_range":None,"available":{"price":False,"open":False,"night":False,"iv":False,"range":False}}
    if not positive(F) or not row.get("fut_month"):return out
    out["available"]["price"]=True
    is_day=row["session_id"].endswith("/day")
    hist=sorted([q for q in history if same_market(row,q) and elapsed(row,q)>0 and positive(q.get("fut"))],key=ts)
    recent=[q for q in hist if elapsed(row,q)<= (15 if is_day else 30)]
    ev=out["evidence"]
    add=lambda direction,reason: ev[direction].append(reason) if reason not in ev[direction] else None
    op,ref,night=row.get("open"),row.get("ref"),row.get("night_close")
    if is_day and positive(op) and positive(ref):
        out["available"]["open"]=True
        gap=(op-ref)/ref
        out["gap_pct"]=100*gap
        if positive(night):
            out["available"]["night"]=True
            overnight=(night-ref)/ref
            out["night_gap_pct"]=overnight*100
            if abs(overnight)>=GAP_MIN and gap*overnight>0:
                giveback=(night-op)/(night-ref)
                out["giveback_pct"]=100*giveback
                # Opening warning only while its price structure remains relevant.
                early=(ts(row).hour,ts(row).minute)<=(10,30)
                if early and giveback>=GIVEBACK_MIN and abs(gap)>=GAP_MIN:
                    if overnight>0 and F<night:add("down","gap_retrace")
                    if overnight<0 and F>night:add("up","gap_retrace")
        fade=max(100,op*.003)
        if gap>=GAP_MIN and F<=op-fade:add("down","open_failure")
        if gap<=-GAP_MIN and F>=op+fade:add("up","open_failure")
    # Opening range only if exchange cumulative extremes were actually observed
    # at approximately 09:00, not inferred from a single late price.
    if is_day:
        anchors=[q for q in hist if (ts(q).hour,ts(q).minute) in ((8,59),(9,0))
                 and positive(q.get("high")) and positive(q.get("low")) and q["high"]>=q["low"]]
        if (ts(row).hour,ts(row).minute) in ((8,59),(9,0)) and positive(row.get("high")) and positive(row.get("low")) and row["high"]>=row["low"]:
            anchors.append(row)
        if anchors:
            q=max(anchors,key=ts)
            out["opening_range"]={"low":q["low"],"high":q["high"],"time":q["ts"]}
    # Sampled range from >=3 prior quotes with no large timestamp gap. This
    # cannot be described as a true high/low candle.
    cap=8 if is_day else 20
    if len(recent)>=3 and all(elapsed(b,a)<=cap for a,b in zip(recent,recent[1:]+[row])):
        out["recent_range"]={"low":min(q["fut"] for q in recent),"high":max(q["fut"] for q in recent)}
    buffer=max(25,F*.0005)
    for bounds in (out["opening_range"],out["recent_range"]):
        if bounds:
            out["available"]["range"]=True
            if F<bounds["low"]-buffer:add("down","range_break")
            if F>bounds["high"]+buffer:add("up","range_break")
    # IV comparisons require matched expiry, contract, session and recent time.
    current_valid=bool(row.get("expiry")) and all(positive(row.get(k)) for k in ("call15","put15"))
    candidates=[q for q in hist if q.get("expiry")==row.get("expiry") and
                (3 if is_day else 10)<=elapsed(row,q)<=(17 if is_day else 25) and
                all(positive(q.get(k)) for k in ("call15","put15"))]
    if current_valid and candidates:
        old=min(candidates,key=lambda q:abs(elapsed(row,q)-(5 if is_day else 15)))
        move=F-old["fut"];dc=row["call15"]-old["call15"];dp=row["put15"]-old["put15"];rr=dc-dp
        out.update(iv_horizon=round(elapsed(row,old),2),price_move=move,rr_change_pp=100*rr,
                   call_change_pp=100*dc,put_change_pp=100*dp)
        out["available"]["iv"]=True
        threshold=max(60,F*.002)
        if move>=threshold and dp>=RR_CHANGE and rr<=-RR_CHANGE:add("down","iv_divergence")
        if move<=-threshold and dc>=RR_CHANGE and rr>=RR_CHANGE:add("up","iv_divergence")
        if move<=-threshold and rr<=-IV_CONFIRM and dp>=RR_CHANGE:add("down","iv_reprice")
        if move>=threshold and rr>=IV_CONFIRM and dc>=RR_CHANGE:add("up","iv_reprice")
        # Truly new observed session extreme + fade from it; never use end-of-day extrema before they exist.
        if positive(row.get("high")) and positive(old.get("high")) and row["high"]>old["high"] and row["high"]-F>=threshold and rr<=-RR_CHANGE:
            add("down","extreme_fade")
        if positive(row.get("low")) and positive(old.get("low")) and row["low"]<old["low"] and F-row["low"]>=threshold and rr>=RR_CHANGE:
            add("up","extreme_fade")
    # Correlated price rules count as a single group; C/P activity is context only.
    scores={}
    for direction,reasons in ev.items():
        groups=sum(bool(set(reasons)&g) for g in ({"gap_retrace"},{"open_failure","range_break"},
                    {"iv_divergence","iv_reprice","extreme_fade"}))
        confirmed="range_break" in reasons and "iv_reprice" in reasons
        scores[direction]=3 if confirmed else 2 if groups>=2 else 1 if groups else 0
    if scores["down"] and scores["up"]:
        out.update(level=min(2,max(scores.values())),direction="mixed")
    elif max(scores.values())>0:
        direction=max(scores,key=scores.get)
        out.update(level=scores[direction],direction=direction)
    elif out["available"]["iv"] and (out["available"]["range"] or out["available"]["open"]):
        out.update(level=0)
    return out

# V5.1: 15-delta IV relative pressure, NOT signed option flow or open interest.
PRESSURE_NAMES={"pressure":"雙側IV壓力","sync":"價格與IV同步",
                "divergence":"價格與IV背離"}
PRESSURE_SIDE={"down":"偏空","up":"偏多"}

def pressure_valid(row):
    return (bool(row.get("expiry")) and not row.get("option_error") and
            all(positive(row.get(k)) for k in ("fut","call15","put15")))

def pressure_window(row,history,horizon):
    """Matched expiry and consecutive observed data; no interpolation or gap fill."""
    if not pressure_valid(row):return None
    day=row["session_id"].endswith("/day")
    # Ordinary night polling is every 15 minutes; no invented 5-minute sample.
    tolerance=2 if horizon==5 else 3
    cap=8 if day else 20
    timeline=sorted([q for q in history if same_market(row,q) and elapsed(row,q)>0],key=ts)
    candidates=[q for q in timeline if abs(elapsed(row,q)-horizon)<=tolerance
                and pressure_valid(q) and q.get("expiry")==row["expiry"]]
    if not candidates:return None
    old=min(candidates,key=lambda q:abs(elapsed(row,q)-horizon))
    path=sorted([q for q in history if ts(old)<=ts(q)<ts(row)],key=ts)+[row]
    if any(not same_market(row,q) or not pressure_valid(q) or q["expiry"]!=row["expiry"] for q in path):return None
    if any(not 0<elapsed(b,a)<=cap for a,b in zip(path,path[1:])):return None
    dc=100*(row["call15"]-old["call15"])
    dp=100*(row["put15"]-old["put15"])
    return {"minutes":elapsed(row,old),"price":row["fut"]-old["fut"],
            "call_pp":dc,"put_pp":dp,"rr_pp":dc-dp}

def pressure_direction(w):
    # Require both wings, not a one-sided IV jump or a general volatility change.
    if w is None:return None
    dc,dp,rr=w["call_pp"],w["put_pp"],w["rr_pp"]
    eps=1e-8
    if dc<=-1+eps and dp>=1-eps and rr<=-2+eps:return "down"
    if dc>=1-eps and dp<=-1+eps and rr>=2-eps:return "up"
    return None

def pressure_assess(row,history):
    """Independent V5.1 warning; never promotes original V5 red confirmation."""
    w5=pressure_window(row,history,5)
    w15=pressure_window(row,history,15)
    out={"window5":w5,"window15":w15,"direction":None,"signal":None,
         "accelerating":False,"short_rate_ppm":None,"prior_rate_ppm":None,
         "after_fade":False,"basis":None}
    w=w5 if w5 is not None else w15
    direction=pressure_direction(w)
    if direction is None:return out
    out.update(direction=direction,basis=5 if w5 is not None else 15,signal="pressure")
    sign=-1 if direction=="down" else 1
    F=row["fut"]
    aligned=sign*w["price"]
    if aligned>=max(60,F*.0015):out["signal"]="sync"
    elif aligned<=max(25,F*.00075):out["signal"]="divergence"
    # Compare the recent slope to the NON-overlapping preceding interval.
    # Full-window agreement prevents labeling a minor rebound as sustained pressure.
    if w5 is not None and w15 is not None and w15["minutes"]-w5["minutes"]>=5:
        short=sign*w5["rr_pp"]/w5["minutes"]
        prior=sign*(w15["rr_pp"]-w5["rr_pp"])/(w15["minutes"]-w5["minutes"])
        out.update(short_rate_ppm=short,prior_rate_ppm=prior)
        out["accelerating"]=(pressure_direction(w15)==direction and
                              prior>=-1e-8 and short>=.4-1e-8 and short>=1.5*prior-1e-8)
        out["after_fade"]=(out["signal"]=="divergence" and
                            sign*(w15["price"]-w5["price"])>=max(60,F*.0015))
    return out

def pressure_signature(p):
    if not p or not p.get("direction"):return None
    return (p["direction"],p["signal"],p["accelerating"],p["after_fade"])

def pressure_event(row,history):
    """Notify on state change only, including losing comparability/clearing."""
    current=pressure_signature(row.get("pressure"))
    cap=8 if row["session_id"].endswith("/day") else 20
    prev=next((q for q in reversed(history) if same_market(row,q) and 0<elapsed(row,q)),None)
    previous=pressure_signature(prev.get("pressure")) if prev and elapsed(row,prev)<=cap else None
    return (current is not None or previous is not None) and current!=previous

def pressure_lines(row):
    p=row.get("pressure") or {}
    lines=["【V5.1 IV壓力／加速雷達】"]
    for h in (5,15):
        w=p.get("window"+str(h))
        if w is None:lines.append(f"近{h}分：無同到期、連續可比快照");continue
        lines.append(f"近{w['minutes']:.1f}分｜期貨 {w['price']:+.0f}點｜C IV {w['call_pp']:+.1f}、P IV {w['put_pp']:+.1f}、RR {w['rr_pp']:+.1f}pp")
    if not p.get("direction"):
        lines.append("雙側IV壓力：未達研究門檻" if p.get("window5") or p.get("window15") else "雙側IV壓力：資料不足，不判方向")
        if row.get("pressure_event"):lines.append("原IV壓力警示解除／資料不足，非反向確認。")
    else:
        side=PRESSURE_SIDE[p["direction"]]
        signal=PRESSURE_NAMES[p["signal"]]
        lines.append(f"⚠️ {side}｜{signal}（以約{p['basis']}分鐘資料為準）")
        if p["signal"]=="sync":lines.append("價格與雙側IV同方向變化，留意延續風險。")
        elif p["signal"]=="divergence":
            lines.append(("原方向急動後暫穩／反彈，" if p["after_fade"] else "價格尚未同步，")+f"但{side}IV壓力仍在增加，留意後續突破或背離失效。")
        if p["short_rate_ppm"] is not None:
            lines.append(f"RR方向速度：近段 {p['short_rate_ppm']:+.2f} vs 前段 {p['prior_rate_ppm']:+.2f} pp/分"+("｜加速警示" if p["accelerating"] else "｜未達加速門檻"))
        else:lines.append("加速判斷：缺少獨立前段快照")
    lines.append("IV是相對溢價代理，不是總C／總P籌碼、主動買賣差或OI；第三方籌碼在V5.2另列。")
    return lines

def event(row,history):
    a=row["radar"]
    if a["level"]<1:return False
    prev=next((q for q in reversed(history) if same_market(row,q) and elapsed(row,q)>0 and "radar" in q),None)
    if not prev:return True
    p=prev["radar"]
    return a["direction"]!=p["direction"] or a["level"]>p["level"] or p["level"]<1

def backtest(rows):
    """Observed forward endpoints, no future sample = missing, not a miss."""
    result=[]
    for direction in ("down","up"):
        sign=-1 if direction=="down" else 1
        for level in (1,2,3):
            for h in HORIZONS:
                valid=hits=missing=0;moves=[];lead=[];adverse=[]
                for i,a in enumerate(rows):
                    if not a.get("event") or a.get("radar",{}).get("direction")!=direction or a["radar"]["level"]!=level:continue
                    candidates=[]
                    for b in rows[i+1:i+100]:
                        if not same_market(a,b):break
                        dt=elapsed(b,a)
                        if dt>h+3:break
                        if dt>0 and positive(b.get("fut")):candidates.append((dt,sign*(b["fut"]-a["fut"])))
                    endpoint=next(((dt,move) for dt,move in candidates if h<=dt<=h+3),None)
                    if endpoint is None:missing+=1;continue
                    valid+=1;moves.append(endpoint[1]);hits+=endpoint[1]>=200
                    adverse.append(min([0]+[x[1] for x in candidates if x[0]<=endpoint[0]]))
                    first=next((dt for dt,move in candidates if dt<=endpoint[0] and move>=200),None)
                    if first is not None:lead.append(first)
                result.append(dict(direction=direction,level=level,minutes=h,valid=valid,hits=hits,
                    misses=valid-hits,missing_future=missing,hit_rate=hits/valid if valid else None,
                    avg_move_points=sum(moves)/valid if valid else None,
                    reached_200_samples=len(lead),median_minutes_to_200=median(lead) if lead else None,
                    avg_sampled_adverse_points=sum(adverse)/valid if valid else None))
    return result

def render(row):
    a=row["radar"];fmt=lambda x:f"{x:,.0f}" if positive(x) else "缺值"
    lines=[f"【V5 多空反轉雷達】{LEVELS[a['level']]}",
           f"方向：{DIRECTION[a['direction']]}（研究規則，非交易指令）",
           f"期貨 {fmt(row.get('fut'))}｜開盤 {fmt(row.get('open'))}｜參考價 {fmt(row.get('ref'))}"]
    if a["gap_pct"] is not None:lines.append(f"開盤相對參考價 {a['gap_pct']:+.2f}%")
    if a["night_gap_pct"] is not None:
        source="期交所盤後日行情" if row.get("night_source")=="official" else "04:55～05:00附近快照，非正式收盤"
        lines.append(f"夜盤參考 {fmt(row.get('night_close'))}（{source}）｜相對參考價 {a['night_gap_pct']:+.2f}%")
        if a["giveback_pct"] is not None:lines.append(f"開盤回吐夜盤漲跌幅 {a['giveback_pct']:.1f}%")
    else:lines.append("夜盤收盤參考缺值／非日盤：不估算回吐")
    if a["opening_range"]:
        q=a["opening_range"];lines.append(f"開盤約15分觀測累計高低 {q['low']:,.0f}～{q['high']:,.0f}（{q['time'][11:19]}）")
    elif row["session_id"].endswith("/day"):lines.append("開盤區間缺值：未取得09:00附近累計高低")
    if a["recent_range"]:
        q=a["recent_range"];lines.append(f"近期觀測價區間 {q['low']:,.0f}～{q['high']:,.0f}（快照，非K線）")
    if a["iv_horizon"] is not None:
        lines.append(f"近{a['iv_horizon']:.1f}分：期貨 {a['price_move']:+.0f}點｜C IV {a['call_change_pp']:+.1f}、P IV {a['put_change_pp']:+.1f}、RR {a['rr_change_pp']:+.1f}pp")
    else:lines.append("IV變化缺少同到期近期雙邊可比快照")
    for direction in ("down","up"):
        if a["evidence"][direction]:lines.append(("偏空" if direction=="down" else "偏多")+"證據："+ "、".join(NAMES[x] for x in a["evidence"][direction]))
    lines.extend(pressure_lines(row))
    if num(row.get("ratio")):lines.append(f"C/P成交增量比 {row['ratio']:.2f}（非主動買賣方向）")
    lines.append("VWAP／CVD／真實盤中GEX／期現貨價差：未接入可靠資料，不納入燈號。")
    if a["level"]==3:lines.append("確認指規則成立，不代表下一段必跌／必漲；仍可能失效。")
    lines.append("門檻暫定，待多日樣本回測；不顯示未驗證機率。")
    return "\n".join(lines)

def export(rows,directory):
    fields=["ts","session_id","fut_month","fut_id","fut","open","ref","night_close","night_source","high","low","fut_volume","expiry","call15","put15","ratio","option_error"]
    extra=["level","direction","event","gap_pct","night_gap_pct","giveback_pct","iv_horizon","price_move","call_change_pp","put_change_pp","rr_change_pp","down_evidence","up_evidence","opening_range","recent_range"]
    pressure_fields=["pressure_direction","pressure_signal","pressure_basis","pressure_accelerating","pressure_after_fade","pressure_short_rate_ppm","pressure_prior_rate_ppm","pressure_window5","pressure_window15","pressure_event"]
    wing_keys=[side+str(d) for side in ("C","P") for d in (10,15,25)]
    wing_fields=[k+suffix for k in wing_keys for suffix in ("_iv","_contract","_delta")]
    with (directory/"v5_snapshots.csv").open("w",encoding="utf-8-sig",newline="") as f:
        w=csv.DictWriter(f,fieldnames=fields+extra+pressure_fields+wing_fields);w.writeheader()
        for q in rows:
            a=q["radar"];line={k:q.get(k) for k in fields}
            line.update({k:a.get(k) for k in extra});line["event"]=q.get("event")
            line.update(down_evidence=",".join(a["evidence"]["down"]),up_evidence=",".join(a["evidence"]["up"]))
            for k in ("opening_range","recent_range"):
                if line[k] is not None:line[k]=json.dumps(line[k],ensure_ascii=False)
            pressure=q.get("pressure") or {}
            for name in pressure_fields:
                key=name.removeprefix("pressure_")
                val=q.get(name) if key=="event" else pressure.get(key)
                if key in ("window5","window15") and val is not None:val=json.dumps(val,ensure_ascii=False)
                line[name]=val
            for key in wing_keys:
                wing=(q.get("wings") or {}).get(key,{})
                line[key+"_iv"]=wing.get("iv",q.get("call15" if key=="C15" else "put15") if key in ("C15","P15") else None)
                line[key+"_contract"]=wing.get("contract")
                line[key+"_delta"]=wing.get("delta")
            w.writerow(line)
    report=backtest(rows)
    with (directory/"v5_backtest.csv").open("w",encoding="utf-8-sig",newline="") as f:
        w=csv.DictWriter(f,fieldnames=list(report[0]));w.writeheader();w.writerows(report)
    # Independent V5.1 research series: level encodes pressure tier, not original V5 lights.
    pressure_rows=[]
    for q in rows:
        p=q.get("pressure") or {}
        level=3 if p.get("accelerating") else 2 if p.get("signal") in ("sync","divergence") else 1
        pressure_rows.append(dict(q,event=bool(q.get("pressure_event") and p.get("direction")),
                                  radar={"direction":p.get("direction"),"level":level}))
    (directory/"v5_backtest.json").write_text(json.dumps({"rows":len(rows),"results":report,
        "v51_iv_pressure_results":backtest(pressure_rows),
        "v51_tiers":{"1":"雙側IV壓力","2":"價格同步或背離","3":"IV壓力加速；非V5紅燈"},
        "limitations":"研究門檻未驗證；快照端點方向200點，不是交易獲利。缺未來樣本另列；到200點時間只代表觀測快照，非真實首次達標。"},ensure_ascii=False,indent=2),encoding="utf-8")

