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
