import unittest
import tempfile
import os
from pathlib import Path
import radar_v4
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
import radar_v5 as v5
import main

TZ = timezone(timedelta(hours=8))
def row(clock, price, *, op=39500, ref=38537, night=40075, c=None, p=None, high=None, low=None, expiry="2026-12-18T13:30:00+08:00", contract="202701", session="2026-12-18/day"):
    ts = datetime.fromisoformat("2026-12-18T"+clock+":00+08:00").isoformat()
    return dict(ts=ts, session_id=session, fut_month=contract, fut_id="TXFA7-F",
                fut=price, open=op, ref=ref, night_close=night, night_source="official",
                high=high, low=low, expiry=expiry, call15=c, put15=p, ratio=None)

class V5Tests(unittest.TestCase):
    def test_today_gap_gives_warning_before_intraday_decline(self):
        a = v5.assess(row("08:45",39500), [])
        self.assertEqual(a["level"],1)
        self.assertEqual(a["direction"],"down")
        self.assertAlmostEqual(a["giveback_pct"],37.3862,places=2)
        self.assertEqual(a["available"]["iv"],False)

    def test_mirrored_gap_down(self):
        a = v5.assess(row("08:45",39000,op=39000,ref=40000,night=38400), [])
        self.assertEqual((a["level"],a["direction"]), (1,"up"))
        self.assertAlmostEqual(a["giveback_pct"],37.5)

    def test_price_only_does_not_claim_confirmed_reversal(self):
        a = v5.assess(row("09:05",39250,high=39600,low=39250),
                      [row("09:00",39500,high=39600,low=39450)])
        self.assertEqual((a["level"],a["direction"]), (2,"down"))
        self.assertIn("range_break",a["evidence"]["down"])
        self.assertFalse(a["available"]["iv"])

    def test_iv_divergence_is_warning_not_confirmation(self):
        past=row("08:50",39500,c=.40,p=.42)
        cur=row("08:55",39600,c=.40,p=.46)
        a=v5.assess(cur,[past])
        self.assertEqual((a["level"],a["direction"]),(2,"down"))
        self.assertIn("iv_divergence",a["evidence"]["down"])
        self.assertNotIn("range_break",a["evidence"]["down"])

    def test_actual_price_break_and_iv_confirmation(self):
        past=row("09:00",39500,c=.43,p=.44,high=39700,low=39400)
        cur=row("09:05",39250,c=.41,p=.49,high=39700,low=39250)
        a=v5.assess(cur,[past])
        self.assertEqual((a["level"],a["direction"]),(3,"down"))
        self.assertIn("iv_reprice",a["evidence"]["down"])

    def test_mirrored_price_and_iv_confirmation(self):
        past=row("09:00",39000,op=39000,ref=40000,night=38400,c=.43,p=.44,high=39100,low=38900)
        cur=row("09:05",39250,op=39000,ref=40000,night=38400,c=.49,p=.41,high=39250,low=38900)
        a=v5.assess(cur,[past])
        self.assertEqual((a["level"],a["direction"]),(3,"up"))

    def test_no_iv_comparison_across_expiry_or_gap(self):
        cur=row("09:05",39250,c=.41,p=.49,high=39700,low=39250)
        for old in [row("09:00",39500,c=.43,p=.44,high=39700,low=39400,expiry="2026-12-23T13:30:00+08:00"),
                    row("08:20",39500,c=.43,p=.44,high=39700,low=39400)]:
            a=v5.assess(cur,[old])
            self.assertNotEqual(a["level"],3)
            self.assertFalse(a["available"]["iv"])

    def test_no_lookahead_or_cross_contract_range(self):
        cur=row("09:05",39250,op=None,ref=None,night=None)
        a=v5.assess(cur,[row("09:00",39500,high=39700,low=39400,contract="202702"),
                         row("09:10",39200,high=39700,low=39200)])
        self.assertEqual(a["level"],-1)

    def test_near_close_reference_date_and_month(self):
        data=[{"Date":"20261218","Contract":"TX","ContractMonth(Week)":"202701","TradingSession":"盤後","Last":"40,075"},
              {"Date":"20261217","Contract":"TX","ContractMonth(Week)":"202701","TradingSession":"盤後","Last":"99999"},
              {"Date":"20261218","Contract":"TX","ContractMonth(Week)":"202702","TradingSession":"盤後","Last":"88888"},
              {"Date":"20261218","Contract":"TX","ContractMonth(Week)":"202701","TradingSession":"一般","Last":"38757"}]
        self.assertEqual(v5.official_night_close(data,"2026-12-18","202701"),40075)
        self.assertIsNone(v5.official_night_close(data,"2026-12-21","202701"))
        self.assertEqual(v5.contract_month("TXFA7-M",2026),"202701")
        self.assertEqual(v5.contract_month("TXFA7-F",2027),"202701")

    def test_no_repeat_same_level_alert(self):
        history=[]
        for clock in ["08:45","08:50"]:
            r=row(clock,39500)
            r["radar"]=v5.assess(r, history)
            r["event"]=v5.event(r,history)
            history.append(r)
        self.assertTrue(history[0]["event"])
        self.assertFalse(history[1]["event"])

    def test_backtest_missing_future_not_a_miss_and_no_cross_session(self):
        a=row("08:45",39500); a["radar"]=v5.assess(a,[]); a["event"]=True
        b=row("08:50",39280); b["radar"]=v5.assess(b,[a]); b["event"]=False
        c=row("09:00",39000,contract="202702")
        result=v5.backtest([a,b,c])
        first=next(x for x in result if x["direction"]=="down" and x["level"]==1 and x["minutes"]==5)
        self.assertEqual((first["valid"],first["hits"],first["missing_future"]),(1,1,0))
        later=next(x for x in result if x["direction"]=="down" and x["level"]==1 and x["minutes"]==15)
        self.assertEqual((later["valid"],later["hits"],later["missing_future"]),(0,0,1))

    def test_v51_bearish_pressure_acceleration_and_sync(self):
        past=[row("11:55",39200,c=.45,p=.40),row("12:00",39170,c=.445,p=.405),
              row("12:05",39150,c=.44,p=.41)]
        cur=row("12:10",39030,c=.42,p=.44)
        a=v5.pressure_assess(cur,past)
        self.assertEqual((a["direction"],a["signal"],a["accelerating"]),("down","sync",True))
        self.assertAlmostEqual(a["window5"]["rr_pp"],-5)
        self.assertAlmostEqual(a["window15"]["rr_pp"],-7)
        self.assertAlmostEqual(a["short_rate_ppm"],1)
        self.assertAlmostEqual(a["prior_rate_ppm"],.2)

    def test_v51_bullish_pressure_is_symmetric(self):
        past=[row("11:55",39000,c=.40,p=.45),row("12:00",39030,c=.405,p=.445),
              row("12:05",39050,c=.41,p=.44)]
        a=v5.pressure_assess(row("12:10",39170,c=.44,p=.42),past)
        self.assertEqual((a["direction"],a["signal"],a["accelerating"]),("up","sync",True))

    def test_v51_price_stabilizes_but_iv_pressure_keeps_rising(self):
        past=[row("11:55",39300,c=.45,p=.40),row("12:00",39220,c=.445,p=.405),
              row("12:05",39150,c=.44,p=.41)]
        cur=row("12:10",39165,c=.42,p=.44)
        a=v5.pressure_assess(cur,past)
        self.assertEqual((a["direction"],a["signal"],a["after_fade"]),("down","divergence",True))
        cur["pressure"]=a
        text="\n".join(v5.pressure_lines(cur))
        self.assertIn("暫穩",text)
        self.assertIn("不是總C／總P籌碼",text)

    def test_v51_single_wing_or_both_iv_rising_not_signed_pressure(self):
        for c,p in ((.40,.44),(.41,.44),(.39,.39)):
            a=v5.pressure_assess(row("12:10",39000,c=c,p=p),[row("12:05",39100,c=.40,p=.40)])
            self.assertIsNone(a["direction"])

    def test_v51_no_cross_expiry_session_or_contract_and_no_gap_fill(self):
        cur=row("12:10",39000,c=.42,p=.44)
        old=row("11:55",39200,c=.45,p=.40)
        for middle in [row("12:05",39150,c=.44,p=.41,expiry="2026-12-23T13:30:00+08:00"),
                       row("12:05",39150,c=.44,p=.41,contract="202702"),
                       row("12:05",39150,c=.44,p=.41,session="2026-12-18/night"),
                       dict(row("12:05",39150,c=.44,p=.41),option_error="bad")]:
            a=v5.pressure_assess(cur,[old,row("12:00",39180,c=.445,p=.405),middle])
            self.assertIsNone(a["window5"])
            self.assertIsNone(a["window15"])
        a=v5.pressure_assess(cur,[old])
        self.assertIsNone(a["window15"])

    def test_v51_missing_5min_night_only_15min_no_acceleration(self):
        old=row("16:00",39150,c=.44,p=.41,session="2026-12-18/night")
        cur=row("16:15",39000,c=.42,p=.44,session="2026-12-18/night")
        a=v5.pressure_assess(cur,[old])
        self.assertEqual((a["direction"],a["basis"],a["accelerating"]),("down",15,False))
        self.assertIsNone(a["window5"])

    def test_v51_alert_state_change_not_repeated(self):
        old=row("12:00",39150,c=.44,p=.41)
        cur=row("12:05",39000,c=.42,p=.44)
        cur["pressure"]=v5.pressure_assess(cur,[old])
        self.assertTrue(v5.pressure_event(cur,[old]))
        next_row=row("12:10",38850,c=.40,p=.47)
        next_row["pressure"]=v5.pressure_assess(next_row,[old,cur])
        self.assertFalse(v5.pressure_event(next_row,[old,cur]))
        unclear=row("12:15",38850,c=None,p=None)
        unclear["pressure"]=v5.pressure_assess(unclear,[old,cur,next_row])
        self.assertTrue(v5.pressure_event(unclear,[old,cur,next_row]))
        self.assertIsNone(unclear["pressure"]["direction"])

    def test_v51_export_retains_old_rows_and_distinct_backtest(self):
        import csv,json
        a=row("12:00",39150,c=.44,p=.41)
        a["radar"]=v5.assess(a,[])
        b=row("12:05",39000,c=.42,p=.44)
        b["radar"]=v5.assess(b,[a]);b["pressure"]=v5.pressure_assess(b,[a])
        b["pressure_event"]=True
        with tempfile.TemporaryDirectory() as tmp:
            directory=Path(tmp)
            v5.export([a,b],directory)
            with (directory/"v5_snapshots.csv").open(encoding="utf-8-sig") as f:
                records=list(csv.DictReader(f))
            self.assertEqual(records[0]["pressure_direction"],"")
            self.assertEqual(records[1]["pressure_direction"],"down")
            self.assertIn("rr_pp",records[1]["pressure_window5"])
            report=json.loads((directory/"v5_backtest.json").read_text())
            self.assertIn("results",report)
            self.assertIn("v51_iv_pressure_results",report)

    def test_live_run_saves_price_only_radar_and_reports_quality(self):
        now=datetime(2026,12,18,8,45,10,tzinfo=TZ)
        data={"fut_last":39500,"fut_open":39500,"fut_high":39500,"fut_low":39500,
              "fut_ref":38537,"fut_volume":42,"fut_id":"TXFA7-F","quote_date":"20261218",
              "quote_time":"084508","option_error":"報價時間不合格"}
        with tempfile.TemporaryDirectory() as tmp:
            directory=Path(tmp)
            with patch.object(radar_v4,"DATA",directory),patch.object(radar_v4,"STATE",directory/"state.json"), \
                 patch.object(main,"now_taipei",return_value=now),patch.object(main,"fetch_live",return_value=data), \
                 patch.object(main,"fetch_night_close",return_value=40075,create=True), \
                 patch.object(radar_v4,"deliver") as send,patch.dict(os.environ,{"FORCE_SEND":"1","TELEGRAM_TEST_ONLY":"0"}):
                self.assertEqual(radar_v4.run(main),0)
                state=radar_v4.load()
                self.assertEqual(state["rows"],[])
                self.assertEqual(state["market_rows"][0]["radar"]["level"],1)
                self.assertEqual(state["market_rows"][0]["radar"]["direction"],"down")
                self.assertIn("IV暫停",send.call_args.args[1])
                self.assertIn("偏空｜",send.call_args.args[1])
                self.assertNotIn("15Δ",send.call_args.args[1])
                self.assertIsNone(state["market_rows"][0]["pressure"]["direction"])
                self.assertTrue((directory/"v5_backtest.csv").exists())

    def test_stale_futures_suppresses_price_and_iv(self):
        now=datetime(2026,12,18,8,45,10,tzinfo=TZ)
        data={"fut_last":39500,"fut_open":39500,"fut_high":39500,"fut_low":39500,
              "fut_ref":38537,"fut_id":"TXFA7-F","quote_date":"20261217",
              "quote_time":"084508","option_error":"報價時間不合格"}
        with tempfile.TemporaryDirectory() as tmp:
            directory=Path(tmp)
            with patch.object(radar_v4,"DATA",directory),patch.object(radar_v4,"STATE",directory/"state.json"), \
                 patch.object(main,"now_taipei",return_value=now),patch.object(main,"fetch_live",return_value=data), \
                 patch.object(radar_v4,"deliver") as send,patch.dict(os.environ,{"FORCE_SEND":"1","TELEGRAM_TEST_ONLY":"0"}):
                self.assertEqual(radar_v4.run(main),1)
                self.assertEqual(radar_v4.load().get("market_rows",[]),[])
                self.assertIn("暫停",send.call_args.args[1])

    def test_opening_watch_is_bounded_and_only_samples_during_trade_window(self):
        import opening_watch
        start=datetime(2026,12,21,8,44,30,tzinfo=TZ)
        clock=[start];observed=[]
        def sleep(seconds):clock[0]+=timedelta(seconds=seconds)
        def sample():observed.append(clock[0]);clock[0]+=timedelta(seconds=12);return 0
        opening_watch.watch(lambda:clock[0],sleep,sample)
        self.assertEqual(len(observed),31)
        self.assertEqual(observed[0].strftime("%H:%M:%S"),"08:45:00")
        self.assertEqual(observed[-1].strftime("%H:%M:%S"),"09:15:00")

    def test_opening_watch_delayed_after_window_runs_once(self):
        import opening_watch
        clock=datetime(2026,12,21,9,24,10,tzinfo=TZ)
        calls=[]
        opening_watch.watch(lambda:clock,lambda seconds:None,lambda: calls.append(clock) or 0)
        self.assertEqual(len(calls),1)

    def test_future_quote_survives_failed_option_acquisition(self):
        quote={"SymbolID":"TXFA7-F","CLastPrice":"39500","COpenPrice":"39500","CHighPrice":"39667","CLowPrice":"39500","CRefPrice":"38537","CTotalVolume":"14","CDate":"20261218","CTime":"084500"}
        with patch.object(main,"now_taipei",return_value=datetime(2026,12,18,8,45,tzinfo=TZ)), \
             patch.object(main,"mis_quote_list",return_value=[quote]), \
             patch.object(main,"fetch_option_chain",side_effect=RuntimeError("選擇權來源暫時失效")):
            out=main.fetch_live()
        self.assertEqual(out["fut_last"],39500)
        self.assertEqual(out["fut_open"],39500)
        self.assertEqual(out["fut_ref"],38537)
        self.assertIn("option_error",out)
        self.assertNotIn("chain",out)

if __name__=="__main__":
    unittest.main()

