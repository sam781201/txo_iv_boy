import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from pathlib import Path
import flow_v52 as f
import radar_v4
import main

TZ=timezone(timedelta(hours=8))
def clock(s):
    return datetime.fromisoformat("2026-12-22T"+s+":00+08:00")
def data(now,price=39000,cb=100,cs=100,pb=100,ps=100):
    # Synthetic source schema based on the actual site JSON, not market data.
    return dict(session="日盤",tdate="2026-12-22",expiry="2026-12-23",prefix="TX4",
                updated=now.strftime("%H:%M:%S"),fut=price,oi_date="2026/12/21",
                rows=[{"strike":float(k),"C":{"buy":cb,"sell":cs,"net":cb-cs,"cum":cb-cs+50,"oi":100},
                       "P":{"buy":pb,"sell":ps,"net":pb-ps,"cum":pb-ps-30,"oi":80}}
                      for k in range(38750,39250,50)])
def record(t,**kwargs):
    now=clock(t)
    q=f.parse(data(now,**kwargs),now,"day","2026-12-22/day")
    return {"at":now.isoformat(),"bucket":f.bucket(now,"day"),"snapshot":q,"error":None}

class V52Tests(unittest.TestCase):
    def test_net_totals_and_source_oi(self):
        q=record("12:00",cb=100,cs=125,pb=115,ps=100)["snapshot"]
        self.assertEqual((q["c"],q["p"],q["c"]-q["p"]),(-250,150,-400))
        self.assertEqual(q["oi_date"],"2026-12-21")
        self.assertEqual(len(q["strikes"]),10)

    def test_source_date_time_and_invalid_row(self):
        now=clock("12:00")
        for patch_value in ({"tdate":"2026-12-21"},{"updated":"11:50:00"},
                            {"session":"夜盤"},{"expiry":"2026-12-21"}):
            with self.assertRaises(ValueError):
                f.parse(dict(data(now),**patch_value),now,"day","2026-12-22/day")
        payload=data(now);payload["rows"][0]["C"]["net"]=999
        with self.assertRaises(ValueError):f.parse(payload,now,"day","2026-12-22/day")

    def test_same_time_delta_is_not_total(self):
        a=record("12:00",price=39300,cs=100,pb=100)
        b=record("12:05",price=39250,cs=110,pb=110)
        c=record("12:10",price=39200,cs=120,pb=120)
        d=record("12:15",price=39050,cs=160,pb=160)
        out=f.assess(d["snapshot"],[a,b,c])
        self.assertEqual((out["w5"]["c"],out["w5"]["p"],out["w5"]["bias"]),(-400,400,-800))
        self.assertEqual((out["direction"],out["signal"],out["accelerating"]),("down","sync",True))

    def test_bull_mirror_and_price_divergence(self):
        a=record("12:00",price=39000)
        b=record("12:05",price=38990,cb=130,ps=130)
        out=f.assess(b["snapshot"],[a])
        self.assertEqual((out["direction"],out["signal"]),("up","divergence"))

    def test_gap_expiry_or_counter_reset_never_compares(self):
        a=record("12:00",cs=140,pb=140)
        b=record("12:05",cs=100,pb=160)
        self.assertIsNone(f.window(b["snapshot"],[a],5))
        b=record("12:05",cs=160,pb=160)
        b["snapshot"]["expiry"]="2026-12-25"
        self.assertIsNone(f.window(b["snapshot"],[a],5))
        c=record("12:15",cs=180,pb=180)
        self.assertIsNone(f.window(c["snapshot"],[a],15))

    def test_moving_strike_range_not_false_total_increase(self):
        a=record("12:00"); b=record("12:05",cs=120,pb=120)
        del b["snapshot"]["strikes"]["38750"]
        b["snapshot"]["strikes"]["39300"]=[100,90000,90000,100,0,0,1,1]
        w=f.window(b["snapshot"],[a],5)
        self.assertEqual((w["matched"],w["union"],w["bias"]),(9,11,-360))
        del b["snapshot"]["strikes"]["38800"]
        self.assertIsNone(f.window(b["snapshot"],[a],5))

    def test_rate_limit_and_bucket_dedupe(self):
        s={};now=clock("12:00")
        with patch.dict(os.environ,{"TXO_FLOW_API_URL":"https://example.test/data"}),patch.object(f,"fetch",side_effect=f.RateLimit(1200)) as fetch:
            f.poll(s,now,"day","2026-12-22/day",f.bucket(now,"day"))
            f.poll(s,now+timedelta(minutes=1),"day","2026-12-22/day",f.bucket(now,"day"))
            f.poll(s,now+timedelta(minutes=5),"day","2026-12-22/day",f.bucket(now+timedelta(minutes=5),"day"))
            self.assertEqual(fetch.call_count,1)
            self.assertIn("限流",s["flow_history"][-1]["error"])

    def test_homepage_url_is_normalized_to_data_endpoint(self):
        self.assertEqual(f.api_endpoint("https://example.test/"),
                         ("https://example.test/data?v=txo_iv_bot","homepage->data"))
        self.assertEqual(f.api_endpoint("https://example.test"),
                         ("https://example.test/data?v=txo_iv_bot","homepage->data"))
        self.assertEqual(f.api_endpoint("https://example.test/data?v=abc"),
                         ("https://example.test/data?v=abc","data"))
        self.assertEqual(f.api_endpoint("https://example.test/custom?key=abc"),
                         ("https://example.test/custom?key=abc","custom"))
        with self.assertRaises(ValueError):
            f.api_endpoint("http://example.test/data")

    def test_fetch_diagnostics_do_not_expose_url_and_send_one_request(self):
        import io
        import requests
        from contextlib import redirect_stdout
        out=io.StringIO()
        with patch.object(f.requests,"get",side_effect=requests.exceptions.ReadTimeout("https://example.test/secret")) as get, redirect_stdout(out):
            with self.assertRaises(requests.exceptions.ReadTimeout):
                f.fetch("https://example.test/",clock("12:00"),"day","2026-12-22/day")
        self.assertEqual(get.call_count,1)
        self.assertEqual(get.call_args.args[0],"https://example.test/data?v=txo_iv_bot")
        self.assertIn("phase=headers",out.getvalue())
        self.assertNotIn("example.test",out.getvalue())
        self.assertNotIn("secret",out.getvalue())

    def test_network_failure_has_diagnostic_but_no_secret(self):
        import requests
        s={};now=clock("12:00")
        with patch.dict(os.environ,{"TXO_FLOW_API_URL":"https://example.test/secret"}),patch.object(f,"fetch",side_effect=requests.exceptions.ConnectTimeout("https://example.test/secret")) as fetch:
            rec=f.poll(s,now,"day","2026-12-22/day",f.bucket(now,"day"))
            self.assertIn("連線逾時",rec["error"])
            self.assertNotIn("example.test",rec["error"])
            f.poll(s,now+timedelta(minutes=1),"day","2026-12-22/day",f.bucket(now,"day"))
            self.assertEqual(fetch.call_count,1)

    def test_new_secret_can_retry_missing_configuration_in_same_bucket(self):
        s={};now=clock("12:00");b=f.bucket(now,"day")
        with patch.dict(os.environ,{"TXO_FLOW_API_URL":""}),patch.object(f,"fetch",return_value=record("12:00")["snapshot"]) as fetch:
            f.poll(s,now,"day","2026-12-22/day",b)
            self.assertEqual(fetch.call_count,0)
            os.environ["TXO_FLOW_API_URL"]="https://example.test/data"
            rec=f.poll(s,now+timedelta(minutes=1),"day","2026-12-22/day",b)
            self.assertIsNotNone(rec["snapshot"])
            f.poll(s,now+timedelta(minutes=1),"day","2026-12-22/day",b)
            self.assertEqual(fetch.call_count,1)

    def test_day_and_night_summary_buckets(self):
        self.assertEqual(f.bucket(clock("08:45"),"day"),f.bucket(clock("08:49"),"day"))
        self.assertNotEqual(f.bucket(clock("08:45"),"day"),f.bucket(clock("08:50"),"day"))
        self.assertEqual(f.bucket(clock("15:00"),"night"),f.bucket(clock("15:14"),"night"))
        self.assertNotEqual(f.bucket(clock("15:00"),"night"),f.bucket(clock("15:15"),"night"))

    def test_periodic_summary_sent_without_new_signal(self):
        now=clock("12:00")
        source={"fut_last":39000,"fut_open":39000,"fut_high":39015,"fut_low":38990,
                "fut_ref":39000,"fut_volume":42,"fut_id":"TXFA7-F","quote_date":"20261222",
                "quote_time":"120000","option_error":"synthetic IV unavailable"}
        with tempfile.TemporaryDirectory() as tmp:
            directory=Path(tmp)
            with patch.object(radar_v4,"DATA",directory),patch.object(radar_v4,"STATE",directory/"state.json"), \
                 patch.object(main,"now_taipei",return_value=now),patch.object(main,"fetch_live",return_value=source), \
                 patch.object(main,"fetch_night_close",return_value=None),patch.object(radar_v4,"deliver") as send, \
                 patch.dict(os.environ,{"FORCE_SEND":"0","DRY_RUN":"0","TXO_FLOW_API_URL":"https://example.test/data"}), \
                 patch.object(f,"fetch",return_value=record("12:00")["snapshot"]) as fetch:
                self.assertEqual(radar_v4.run(main),0)
                self.assertIn("定期分析",send.call_args.args[1])
                self.assertIn("籌碼：",send.call_args.args[1])
                self.assertNotIn("15Δ",send.call_args.args[1])
                self.assertTrue(send.call_args.kwargs["private"])
                self.assertEqual(fetch.call_count,1)
                # Opening-watch-like repeat in same bucket: no second periodic analysis.
                now=clock("12:01")
                source["quote_time"]="120100"
                main.now_taipei.return_value=now
                self.assertEqual(radar_v4.run(main),0)
                self.assertEqual(send.call_count,1)
                self.assertEqual(fetch.call_count,1)
                self.assertEqual(radar_v4.load()["last_summary_bucket"],f.bucket(now,"day"))

    def test_valid_external_flow_can_report_when_exchange_futures_fail(self):
        now=clock("12:00")
        source={"fut_last":39000,"fut_id":"TXFA7-F","quote_date":"20261221",
                "quote_time":"120000","option_error":"stale exchange quote"}
        with tempfile.TemporaryDirectory() as tmp:
            directory=Path(tmp)
            with patch.object(radar_v4,"DATA",directory),patch.object(radar_v4,"STATE",directory/"state.json"), \
                 patch.object(main,"now_taipei",return_value=now),patch.object(main,"fetch_live",return_value=source), \
                 patch.object(radar_v4,"deliver") as send, \
                 patch.dict(os.environ,{"FORCE_SEND":"0","DRY_RUN":"0","TXO_FLOW_API_URL":"https://example.test/data"}), \
                 patch.object(f,"fetch",return_value=record("12:00")["snapshot"]):
                self.assertEqual(radar_v4.run(main),1)
                self.assertIn("資料不足，暫不判方向",send.call_args.args[1])
                self.assertIn("籌碼來源大台",send.call_args.args[1])
                self.assertTrue(send.call_args.kwargs["private"])
                self.assertEqual(radar_v4.load().get("market_rows",[]),[])

    def test_brief_plain_language_and_matched_flow_conflict(self):
        a=record("12:00")
        b=record("12:05",price=38900,cs=130,pb=130)
        m=dict(expiry="2026-12-23T13:30:00+08:00",ts=b["snapshot"]["ts"],fut=38900,
            session_id="2026-12-22/day",low=38800,high=39100,open=39000,
            radar={"direction":"up","evidence":{"up":["range_break"],"down":[]},
                   "available":{"iv":True}},pressure={"direction":"up","signal":"sync"})
        msg=radar_v4.brief_report(clock("12:05"),m,b,[a,b],due=True)
        self.assertIn("多空訊號衝突",msg)
        self.assertIn("買權淨賣增加",msg)
        self.assertIn("38,900",msg)
        self.assertNotIn("15Δ",msg)
        self.assertLess(len(msg),500)
        m["expiry"]="2026-12-25T13:30:00+08:00"
        msg=radar_v4.brief_report(clock("12:05"),m,b,[a,b],due=True)
        self.assertIn("偏多｜",msg)
        self.assertIn("分開觀察",msg)
        self.assertNotIn("多空訊號衝突",msg)

    def test_brief_missing_flow_does_not_invent_direction(self):
        m=dict(expiry=None,ts=clock("12:05").isoformat(),fut=38900,
            session_id="2026-12-22/day",low=38800,high=39100,open=39000,
            radar={"direction":None,"evidence":{"up":[],"down":[]},
                   "available":{"iv":False}},pressure={},option_error="invalid")
        msg=radar_v4.brief_report(clock("12:05"),m,{"error":"籌碼來源讀取逾時"},[],due=True)
        self.assertIn("籌碼未判讀（連線逾時）",msg)
        self.assertIn("方向未確認",msg)
        self.assertIn("IV暫停",msg)
        self.assertNotIn("偏空｜",msg)

    def test_v54_delayed_samples_still_report_real_iv_without_short_signal(self):
        def observation(time,price,c,p,**kw):
            return dict(dict(ts=clock(time).isoformat(),session_id="2026-12-22/day",
                fut_month="202701",fut=price,expiry="2026-12-23T13:30:00+08:00",
                call15=c,put15=p,open=38720,low=38301,high=39279,option_error=None),
                **kw)
        old=observation("09:10",38547,.4311,.4916)
        cur=observation("11:18",39230,.4050,.4375,wings={
            "C10":{"contract":"C40150","iv":.4054},"P10":{"contract":"P37800","iv":.4492},
            "C15":{"contract":"C39950","iv":.4050},"P15":{"contract":"P38050","iv":.4375}})
        cur["pressure"]=radar_v4.v5.pressure_assess(cur,[old])
        cur["radar"]={"direction":None,"evidence":{"up":[],"down":[]},"available":{"iv":False}}
        self.assertIsNone(cur["pressure"]["window5"])
        self.assertIsNone(cur["pressure"]["window15"])
        self.assertIsNone(cur["pressure"]["direction"])
        msg=radar_v4.brief_report(clock("11:18"),cur,{"error":"籌碼來源 HTTP 401"},[],
            due=True,previous=old,market_history=[old])
        for frag in ("128.0 分","40,150","37,800","15Δ偏斜","+683","-2.61","-5.41",
                     "接近本盤高點","端點比較，非短線警訊","HTTP 401","短線方向未確認"):
            self.assertIn(frag,msg)
        self.assertNotIn("連續可比IV變化",msg)
        self.assertNotIn("偏多｜",msg)
        # Expiry, session, contract and future timestamps cannot be used as a baseline.
        for other in (dict(old,expiry="2026-12-25T13:30:00+08:00"),
                      dict(old,session_id="2026-12-21/day"),dict(old,fut_month="202702"),
                      dict(old,ts=clock("11:19").isoformat()),dict(old,option_error="invalid")):
            lines=radar_v4.observed_iv_lines(cur,[other])
            self.assertIn("尚無本盤同契約有效IV基準；本次已保存",lines)
            self.assertFalse(any("上次有效比較" in x for x in lines))
        self.assertEqual(radar_v4.observed_iv_lines(dict(cur,option_error="bad"),[old]),[])

    def test_v54_continuous_windows_and_latest_observation_are_separate(self):
        def obs(t):
            return dict(ts=clock(t).isoformat(),session_id="2026-12-22/day",
                fut_month="202701",expiry="2026-12-23T13:30:00+08:00",
                fut=39000,call15=.4,put15=.45)
        old=[obs(t) for t in ("11:30","11:35","11:40","11:45","11:50","11:55")]
        cur=obs("12:00")
        lines=radar_v4.observed_iv_lines(cur,old)
        self.assertTrue(any(all(f"{n}分（實際" in s for n in (5,10,15,30)) for s in lines))
        self.assertTrue(any("實際隔 5.0 分" in s for s in lines))
        old[-1]["option_error"]="bad"
        lines=radar_v4.observed_iv_lines(cur,old)
        self.assertTrue(any("實際隔 10.0 分" in s for s in lines))
        self.assertFalse(any("連續可比IV變化" in s for s in lines))

    def test_v54_every_distinct_opening_execution_saves_full_wings_and_csv(self):
        import csv
        now=clock("09:00")
        source={"fut_last":39000,"fut_open":39000,"fut_high":39015,"fut_low":38990,
                "fut_ref":39000,"fut_volume":42,"fut_id":"TXFA7-F","quote_date":"20261222",
                "quote_time":"090000","expiry":datetime.fromisoformat("2026-12-23T13:30:00+08:00"),
                "chain":[]}
        wings={side+str(d):{"contract":side+str(39000+(100 if side=="C" else -100)*d),
                            "iv":.42,"delta":d/100*(1 if side=="C" else -1)}
               for side in ("C","P") for d in (10,15,25)}
        with tempfile.TemporaryDirectory() as tmp:
            directory=Path(tmp)
            with patch.object(radar_v4,"DATA",directory),patch.object(radar_v4,"STATE",directory/"state.json"), \
                 patch.object(main,"now_taipei",return_value=now),patch.object(main,"fetch_live",return_value=source), \
                 patch.object(main,"fetch_night_close",return_value=None),patch.object(radar_v4,"deliver"), \
                 patch.object(radar_v4,"wing_iv",return_value=(wings,{}, {},39000)), \
                 patch.dict(os.environ,{"FORCE_SEND":"0","DRY_RUN":"0","TXO_FLOW_API_URL":"","V5_OPENING_WATCH":"1"}):
                self.assertEqual(radar_v4.run(main),0)
                main.now_taipei.return_value=clock("09:01")
                source["quote_time"]="090100"
                self.assertEqual(radar_v4.run(main),0)
                self.assertEqual(radar_v4.run(main),0) # repeated timestamp is not a new observation
                state=radar_v4.load()
                self.assertEqual(len(state["market_rows"]),2)
                self.assertEqual(len(state["rows"]),1) # original A-F cadence stays unchanged
                self.assertEqual(state["market_rows"][-1]["wings"],wings)
                with (directory/"v5_snapshots.csv").open(encoding="utf-8-sig") as handle:
                    saved=list(csv.DictReader(handle))
                self.assertEqual(len(saved),2)
                self.assertEqual(saved[-1]["C10_contract"],wings["C10"]["contract"])
                self.assertEqual(saved[-1]["P25_iv"],"0.42")

    def test_render_never_cross_confirms_wrong_expiry(self):
        a=record("12:00");b=record("12:05",price=38900,cs=130,pb=130)
        m={"expiry":"2026-12-25T13:30:00+08:00","ts":b["snapshot"]["ts"],
           "fut":38900,"pressure":{"direction":"down"}}
        text=f.render(b,[a,b],m)
        self.assertNotIn("三重條件同向",text)
        self.assertIn("未能匹配",text)

if __name__=="__main__":
    unittest.main()

