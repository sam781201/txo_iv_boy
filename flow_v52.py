"""Authorized external options net-flow snapshot adapter. No trading actions."""
from datetime import date, datetime, timedelta
from email.utils import parsedate_to_datetime
import json
import math
import os
import re
from urllib.parse import urlsplit, urlunsplit
from time import monotonic
import requests

MAX_BYTES=1_000_000
MAX_HISTORY=12  # short rolling comparisons only, not a public flow archive

def number(x):
    return isinstance(x,(int,float)) and not isinstance(x,bool) and math.isfinite(x)

def integer(x,nonnegative=False):
    if not number(x) or x!=int(x) or (nonnegative and x<0):
        raise ValueError("籌碼數量欄位不合格")
    return int(x)

def bucket(now,session):
    step=5 if session=="day" else 15
    return now.replace(minute=now.minute//step*step,second=0,microsecond=0).isoformat()

def clock_is_fresh(stamp,now):
    return -10 <= (now-stamp).total_seconds() <= 120

def parse(payload,now,session,sid):
    if not isinstance(payload,dict):raise ValueError("籌碼格式不合格")
    required="日盤" if session=="day" else "夜盤"
    if payload.get("session")!=required:raise ValueError("籌碼盤別不同")
    # Website night date convention not verified. Only accept the opening date
    # or actual calendar date, never guess a future trade date.
    dates={now.date().isoformat(),sid.split("/")[0]} if session=="night" else {now.date().isoformat()}
    if payload.get("tdate") not in dates:raise ValueError("籌碼日期不同")
    updated=payload.get("updated")
    if not isinstance(updated,str) or not re.fullmatch(r"\d{2}:\d{2}:\d{2}",updated):
        raise ValueError("籌碼時間缺值")
    try:
        t=datetime.strptime(updated,"%H:%M:%S").time()
        candidates=[datetime.combine(now.date(),t,tzinfo=now.tzinfo)]
        if session=="night" and now.hour<5:
            candidates.append(candidates[0]-timedelta(days=1))
        stamp=next((q for q in candidates if clock_is_fresh(q,now)),None)
        expiry=date.fromisoformat(payload["expiry"])
    except (ValueError,TypeError,KeyError):
        raise ValueError("籌碼時間或到期日格式不合格") from None
    if stamp is None:raise ValueError("籌碼最後成交時間過舊／超前")
    if expiry<now.date() or expiry>now.date()+timedelta(days=35):
        raise ValueError("籌碼到期日不合理")
    prefix=payload.get("prefix")
    if not isinstance(prefix,str) or not re.fullmatch(r"TX[A-Z0-9]{1,5}",prefix):
        raise ValueError("籌碼契約代號不合格")
    fut=payload.get("fut")
    if not number(fut) or fut<=0:raise ValueError("籌碼來源大台價格缺值")
    rows=payload.get("rows")
    if not isinstance(rows,list) or not 5<=len(rows)<=1000:raise ValueError("籌碼履約價覆蓋不足")
    strikes={}
    for r in rows:
        if not isinstance(r,dict):raise ValueError("籌碼履約價格式不合格")
        k=integer(r.get("strike"),True)
        if k<=0 or str(k) in strikes:raise ValueError("籌碼履約價重複或無效")
        counts=[];cums=[];ois=[]
        for side in ("C","P"):
            q=r.get(side)
            if not isinstance(q,dict):raise ValueError("籌碼雙側資料缺值")
            b=integer(q.get("buy"),True);s=integer(q.get("sell"),True)
            if integer(q.get("net"))!=b-s:raise ValueError("籌碼買賣淨額不一致")
            counts.extend([b,s]);cums.append(integer(q.get("cum")))
            oi=q.get("oi");ois.append(integer(oi,True) if oi is not None else None)
        strikes[str(k)]=counts+cums+ois
    c=sum(v[0]-v[1] for v in strikes.values())
    p=sum(v[2]-v[3] for v in strikes.values())
    ccum=sum(v[4] for v in strikes.values());pcum=sum(v[5] for v in strikes.values())
    # Display OI as historical only. Never infer dealer positions / current GEX.
    oi_date=payload.get("oi_date")
    try:
        oi_date=date.fromisoformat(str(oi_date).replace("/","-"))
        oi_date=oi_date.isoformat() if oi_date<now.date() else None
    except (ValueError,TypeError):oi_date=None
    return {"ts":stamp.isoformat(),"session_id":sid,"expiry":expiry.isoformat(),
            "prefix":prefix,"fut":fut,"c":c,"p":p,"ccum":ccum,"pcum":pcum,
            "strikes":strikes,"oi_date":oi_date}

class RateLimit(Exception):
    def __init__(self,seconds):
        self.seconds=seconds

def retry_seconds(value,now,default):
    try:return max(default,int(value))
    except (ValueError,TypeError):
        try:
            t=parsedate_to_datetime(value)
            return max(default,int((t-now).total_seconds())+1)
        except (TypeError,ValueError,OverflowError):return default

def api_endpoint(url):
    """Allow either the site home page or the known JSON endpoint."""
    parts=urlsplit(url.strip())
    if parts.scheme!="https" or not parts.hostname or parts.username or parts.password:
        raise ValueError("籌碼來源須為 HTTPS")
    if parts.path in ("","/"):
        # Resolve the already verified data route, not a redirect or a retry.
        query=parts.query or "v=txo_iv_bot"
        return urlunsplit((parts.scheme,parts.netloc,"/data",query,"")),"homepage->data"
    return urlunsplit((parts.scheme,parts.netloc,parts.path,parts.query,"")),("data" if parts.path=="/data" else "custom")

def fetch(url,now,session,sid):
    url,endpoint=api_endpoint(url)
    # Single bounded request. Only log safe phase/elapsed/status, never
    # hostname, endpoint contents, headers, response body or exception text.
    started=monotonic()
    print(f"Flow API request: endpoint={endpoint}; waiting for HTTP headers",flush=True)
    phase="headers"
    try:
        with requests.get(url,timeout=(12,15),allow_redirects=False,stream=True,
                          headers={"Accept":"application/json","User-Agent":"TXO-IV-monitor/5.2"}) as resp:
            print(f"Flow API HTTP status={resp.status_code}; headers received after {monotonic()-started:.2f}s",flush=True)
            if resp.status_code in (429,503):
                raise RateLimit(retry_seconds(resp.headers.get("Retry-After"),now,900 if resp.status_code==429 else 300))
            if resp.status_code!=200:raise ValueError(f"籌碼來源 HTTP {resp.status_code}")
            phase="body"
            body=bytearray()
            for chunk in resp.iter_content(chunk_size=16384):
                body.extend(chunk)
                if len(body)>MAX_BYTES:raise ValueError("籌碼回應過大")
            print(f"Flow API body received after {monotonic()-started:.2f}s",flush=True)
            try:payload=json.loads(body)
            except (ValueError,UnicodeError):raise ValueError("籌碼來源非有效 JSON") from None
    except requests.exceptions.RequestException as exc:
        print(f"Flow API request failed: phase={phase}; elapsed={monotonic()-started:.2f}s; {network_error(exc)}",flush=True)
        raise
    # A slow but successful response is checked against its receipt time,
    # rather than an earlier request-start clock.
    return parse(payload,datetime.now(now.tzinfo),session,sid)

def network_error(exc):
    # Categorize exception classes only; never include the URL, credentials,
    # proxy address, raw exception message or response payload.
    names=set();queue=[exc];seen=set()
    while queue and len(seen)<20:
        e=queue.pop()
        if not isinstance(e,BaseException) or id(e) in seen:continue
        seen.add(id(e));names.add(type(e).__name__)
        queue.extend(x for x in (e.__cause__,e.__context__,*e.args) if isinstance(x,BaseException))
        reason=getattr(e,"reason",None)
        if isinstance(reason,BaseException):queue.append(reason)
    if names & {"NameResolutionError","gaierror"}:return "籌碼來源 DNS 解析失敗"
    if names & {"SSLError","SSLCertVerificationError","CertificateError"}:return "籌碼來源 TLS 憑證驗證失敗"
    if names & {"ProxyError"}:return "籌碼來源代理連線失敗"
    if names & {"ConnectTimeout","ConnectTimeoutError"}:return "籌碼來源連線逾時"
    if names & {"ReadTimeout","ReadTimeoutError"}:return "籌碼來源讀取逾時"
    if names & {"ConnectionRefusedError","NewConnectionError"}:return "籌碼來源無法建立連線"
    if names & {"InvalidURL","InvalidSchema","MissingSchema"}:return "籌碼來源網址格式不合格"
    return "籌碼來源網路連線失敗"

def poll(state,now,session,sid,send_bucket):
    history=state.setdefault("flow_history",[])
    url=os.getenv("TXO_FLOW_API_URL","").strip()
    if history and history[-1].get("bucket")==send_bucket:
        last=history[-1]
        # Configuration may be added mid-bucket. Missing configuration made
        # no network request, so permit the first real request after setup.
        if url and last.get("error")=="尚未設定 TXO_FLOW_API_URL，籌碼不判讀":
            history.pop()
        else:
            snap=last.get("snapshot")
            if snap and not clock_is_fresh(datetime.fromisoformat(snap["ts"]),now):
                return {"bucket":send_bucket,"error":"本輪籌碼快照已過期","snapshot":None}
            return last
    rec={"at":now.isoformat(),"bucket":send_bucket,"snapshot":None,"error":None}
    limit=state.get("flow_retry_after")
    if not url:rec["error"]="尚未設定 TXO_FLOW_API_URL，籌碼不判讀"
    elif limit and datetime.fromisoformat(limit)>now:rec["error"]="籌碼來源暫停重試（限流／服務限制）"
    else:
        try:
            rec["snapshot"]=fetch(url,now,session,sid)
            state.pop("flow_retry_after",None)
        except RateLimit as exc:
            try:until=now+timedelta(seconds=exc.seconds)
            except OverflowError:until=datetime.max.replace(tzinfo=now.tzinfo)
            state["flow_retry_after"]=until.isoformat()
            rec["error"]="籌碼來源限流／暫停服務，依 Retry-After 等待"
        except requests.exceptions.RequestException as exc:
            rec["error"]=network_error(exc)+"（本輪不重試）"
        except ValueError as exc:
            # Only our own fixed validation messages, not requests URLs or response bodies.
            rec["error"]=str(exc) if type(exc) is ValueError else "籌碼來源資料不合格"
        except Exception:
            rec["error"]="籌碼來源連線失敗（不重試本輪）"
    history.append(rec)
    state["flow_history"]=history[-MAX_HISTORY:]
    return rec

def same(a,b):
    return all(a.get(k)==b.get(k) for k in ("session_id","expiry","prefix"))

def time(s):
    return datetime.fromisoformat(s["ts"])

def window(cur,history,h):
    # Compare net changes using identical common strikes, and cumulative buy/sell
    # counters; a reset or missing intermediate source sample invalidates the window.
    options=[]
    for i,r in enumerate(history):
        old=r.get("snapshot")
        if not old or not same(cur,old):continue
        dt=(time(cur)-time(old)).total_seconds()/60
        if abs(dt-h)<=(2 if h==5 else 3):options.append((i,old,dt))
    if not options:return None
    i,old,dt=min(options,key=lambda q:abs(q[2]-h))
    step=8 if cur["session_id"].endswith("/day") else 20
    seq=[r.get("snapshot") for r in history[i:]]+[cur]
    if any(x is None or not same(cur,x) for x in seq):return None
    if any(not 0<(time(b)-time(a)).total_seconds()/60<=step for a,b in zip(seq,seq[1:])):return None
    a,b=old["strikes"],cur["strikes"]
    common=sorted(set(a)&set(b),key=int)
    union=len(set(a)|set(b))
    if len(common)<5 or len(common)/union<.8:return None
    # Ensure counters do not reset within the comparison window.
    for left,right in zip(seq,seq[1:]):
        for k in common:
            if k not in left["strikes"] or k not in right["strikes"]:return None
            if any(y<x for x,y in zip(left["strikes"][k][:4],right["strikes"][k][:4])):return None
    dc=sum((b[k][0]-a[k][0])-(b[k][1]-a[k][1]) for k in common)
    dp=sum((b[k][2]-a[k][2])-(b[k][3]-a[k][3]) for k in common)
    return {"minutes":dt,"c":dc,"p":dp,"bias":dc-dp,"price":cur["fut"]-old["fut"],
            "matched":len(common),"union":union,"keys":common}

def direction(w):
    if w is None:return None
    if w["c"]<=-100 and w["p"]>=100 and w["bias"]<=-300:return "down"
    if w["c"]>=100 and w["p"]<=-100 and w["bias"]>=300:return "up"
    return None

def assess(cur,history):
    w5,w15=window(cur,history,5),window(cur,history,15)
    w=w5 or w15
    side=direction(w)
    out={"w5":w5,"w15":w15,"direction":side,"signal":None,"accelerating":False}
    if side:
        sign=-1 if side=="down" else 1
        aligned=sign*w["price"]
        out["signal"]="sync" if aligned>=max(60,cur["fut"]*.0015) else "divergence" if aligned<=max(25,cur["fut"]*.00075) else "flow"
        if w5 and w15 and w5["keys"]==w15["keys"] and w15["minutes"]-w5["minutes"]>=5:
            short=sign*w5["bias"]/w5["minutes"]
            prior=sign*(w15["bias"]-w5["bias"])/(w15["minutes"]-w5["minutes"])
            out.update(short_rate=short,prior_rate=prior)
            out["accelerating"]=direction(w15)==side and prior>=0 and short>=60 and short>=1.5*prior
    return out

def top(snap,side,kind,above=None):
    i=0 if side=="C" else 2
    vals=[]
    for k,v in snap["strikes"].items():
        k=int(k)
        if above is True and k<snap["fut"]:continue
        if above is False and k>snap["fut"]:continue
        n=v[i]-v[i+1] if kind!="oi" else v[6 if side=="C" else 7]
        if n is None or (kind=="sell" and n>=0) or (kind!="sell" and n<=0):continue
        vals.append((k,n))
    return (min if kind=="sell" else max)(vals,key=lambda q:q[1]) if vals else None

def label(top_item,oi=False):
    if top_item is None:return "無"
    k,n=top_item
    return f"{k:,}（{n:,}口）" if oi else f"{k:,}（{n:+,}口）"

def render(rec,history,m=None):
    lines=["【V5.2｜第三方主動買賣量】"]
    if not rec or not rec.get("snapshot"):
        return "\n".join(lines+["籌碼未判讀："+(rec.get("error") if rec else "本輪未取樣")])
    q=rec["snapshot"];prior=[r for r in history if r.get("bucket")!=rec["bucket"]]
    a=assess(q,prior)
    lines += [
        f"來源最後成交 {q['ts'][11:19]}｜{q['prefix']} {q['expiry']}｜大台 {q['fut']:,.0f}",
        f"本盤 C {q['c']:+,} / P {q['p']:+,} / 多空(C-P) {q['c']-q['p']:+,}口",
        f"累積 C {q['ccum']:+,} / P {q['pcum']:+,} / C-P {q['ccum']-q['pcum']:+,}口",
        f"上方 C 主動淨賣集中 {label(top(q,'C','sell',True))}",
        f"下方 P 主動淨賣集中 {label(top(q,'P','sell',False))}｜P 主動淨買最大 {label(top(q,'P','buy'))}",
    ]
    if q["oi_date"]:
        lines.append(f"OI ({q['oi_date']} 收盤)：C {label(top(q,'C','oi'),True)}／P {label(top(q,'P','oi'),True)}")
    for h in (5,15):
        w=a["w"+str(h)]
        if w:
            lines.append(f"近{w['minutes']:.1f}分｜C {w['c']:+,} P {w['p']:+,} C-P {w['bias']:+,}口｜期貨 {w['price']:+.0f}點（同履約價 {w['matched']}/{w['union']}）")
        else:lines.append(f"近{h}分：缺少連續可比籌碼快照")
    if a["direction"]:
        d="偏空" if a["direction"]=="down" else "偏多"
        name={"sync":"價格與籌碼同步","divergence":"價格尚未同步／籌碼背離","flow":"雙側籌碼偏向"}[a["signal"]]
        lines.append(f"⚠️ {d}｜{name}"+("｜籌碼加速" if a["accelerating"] else ""))
        if "short_rate" in a:lines.append(f"近段方向速度 {a['short_rate']:+.1f} vs 前段 {a['prior_rate']:+.1f}口/分")
    else:lines.append("未達雙側增量研究門檻／資料不足")
    if m:
        same_exp=bool(m.get("expiry")) and m["expiry"][:10]==q["expiry"]
        same_time=abs((datetime.fromisoformat(m["ts"])-time(q)).total_seconds())<=90
        near_price=abs(m["fut"]-q["fut"])<=max(50,m["fut"]*.0015)
        ivdir=(m.get("pressure") or {}).get("direction")
        if same_exp and same_time and near_price and ivdir and a["direction"]:
            if ivdir==a["direction"]:
                lines.append("三重條件同向（價格／IV／籌碼）" if a["signal"]=="sync" else "IV與籌碼同向，價格尚未確認")
            else:lines.append("IV與籌碼方向衝突，不升級預警")
        elif not same_exp or not same_time or not near_price:
            lines.append("IV與籌碼到期日／時鐘／台指期價格未能匹配，不交叉確認。")
        else:lines.append("尚無雙邊可比方向，未達交叉確認。")
    else:lines.append("交易所期貨／IV不可用，只展示第三方有效籌碼，不作交叉確認。")
    lines.append("主動成交淨量非新增持倉；集中位置非保證支撐壓力，門檻待回測。")
    return "\n".join(lines)

