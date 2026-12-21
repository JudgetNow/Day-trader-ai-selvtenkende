"""Offline, deterministic intraday and two-runner integration tests."""
import contextlib
import io
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from bot import daypilot as d

OP = datetime(2026,12,21,9,30,tzinfo=d.NY)
END = OP.replace(hour=16,minute=0)
AT = OP + timedelta(minutes=30)
F = dict(close=100., vwap=99.7, high=99.9, trend15=.002, volume=1.5,
         trend_open=.007, setup="breakout", width=.002)
TAPE = {s:F.copy() for s in d.TICKERS}
Q = {s:(100.,100.03) for s in d.TICKERS}


def view(action="BUY", s="NVDA", reason="price_volume"):
    return {k:dict(action=action if k==s else "WAIT", reason=reason) for k in d.TICKERS}


def fresh():
    st = d.initial(AT.date())
    d.protect(st, AT, Q)
    return st


def opened():
    st = fresh()
    d.decide(st, AT, END, TAPE, Q, view(), ["NVDA"])
    return st


def candle(i, px):
    return dict(t=d.utc(OP+timedelta(minutes=5*i)), o=px-.04, h=px+.04, l=px-.09, c=px, v=1000)


class PilotTests(unittest.TestCase):
    def setUp(self):
        # Do not show trades from artificial price fixtures in the Actions log.
        output = contextlib.redirect_stdout(io.StringIO())
        output.__enter__()
        self.addCleanup(output.__exit__, None, None, None)

    def test_completed_bars_only(self):
        rows = [candle(i,x) for i,x in enumerate([99.6,99.7,99.8,100.])]
        t = OP+timedelta(minutes=20,seconds=5)
        f = d.features(rows,OP,t)
        self.assertEqual(f["setup"],"breakout")
        self.assertEqual(d.features(rows+[candle(4,301)],OP,t), f)
        self.assertIsNone(d.features(rows[1:],OP,t))
        self.assertIsNone(d.features(rows+rows[:1],OP,t))
        self.assertIsNone(d.features(rows,OP,OP+timedelta(minutes=16)))

    def test_partial_iex_history_and_ai_context(self):
        rows = [candle(i,x) for i,x in enumerate([99.6,99.7,99.8,100.])]
        bars = {s:rows for s in d.TICKERS}
        bars["NVDA"] = rows[:1]+rows[2:]
        diag=[]
        with patch.object(d,"request",return_value={"bars":bars}):
            feats=d.prices(OP,OP+timedelta(minutes=20),diag)
        self.assertEqual(len(feats),3)
        self.assertNotIn("NVDA",feats)
        self.assertEqual(diag,["NVDA mangler 1 av 4 intervaller (første 09:35 ET)"])
        reply={"choices":[{"message":{"content":json.dumps(view("HOLD"))}}]}
        with patch.object(d,"request",return_value=reply) as req:
            d.advise(opened(),feats,[],[])
            msg=json.loads(req.call_args.kwargs["messages"][1]["content"])
            self.assertEqual(msg["prices"]["NVDA"],
                             {"held":True,"eligible":False,"missing_bars":True})

    def test_no_incomplete_quotes(self):
        response = {s:dict(latestQuote=dict(bp=100,ap=100.02,t=d.utc(AT))) for s in d.TICKERS}
        response["NVDA"]["latestQuote"]["ap"]=99
        response["QQQ"]["latestQuote"]["t"]=d.utc(AT-timedelta(seconds=90))
        response["SPY"]["latestQuote"]["t"]=d.utc(AT+timedelta(seconds=10))
        with patch.object(d,"request",return_value=response),patch.object(d,"now",return_value=AT):
            self.assertEqual(set(d.quotes()),{"SMH"})

    def test_risk_gates(self):
        st = fresh()
        self.assertIn("NVDA", d.allowed(st,AT,END,TAPE,Q))
        self.assertFalse(d.allowed(st,AT,END,TAPE,{}))
        self.assertFalse(d.allowed(st,END-timedelta(minutes=60),END,TAPE,Q))
        self.assertNotIn("NVDA",d.allowed(st,AT,END,TAPE,{**Q,"NVDA":(100,101)}))
        self.assertFalse(d.allowed(st,AT,END,TAPE,{**Q,"SPY":(99.,99.01)}))
        self.assertNotIn("SMH",d.allowed(opened(),AT,END,TAPE,Q))
        st["used"]=["NVDA","QQQ","SPY"]
        self.assertFalse(d.allowed(st,AT,END,TAPE,Q))

    def test_size_and_order_count(self):
        st=opened()
        p=st["pos"]["NVDA"]
        self.assertLessEqual(p["qty"]*(p["entry"]-p["stop"]*(1-d.COST)), d.RISK)
        self.assertLessEqual(p["qty"]*p["entry"], 45.)
        d.decide(st,AT,END,TAPE,Q,view("BUY","QQQ"),["QQQ"])
        self.assertEqual(len(st["pos"]),2)
        self.assertLessEqual(d.exposure(st),90.)
        self.assertGreaterEqual(st["cash"],5.)
        self.assertFalse(d.allowed(st,AT,END,TAPE,Q))

    def test_gap_and_daily_halt(self):
        st=opened()
        d.protect(st,AT,{**Q,"NVDA":(90,90.01)})
        self.assertFalse(st["pos"])
        self.assertLess(d.nav(st), d.START-d.MAX_LOSS)
        self.assertTrue(st["halted"])
        self.assertFalse(d.allowed(st,AT+timedelta(hours=1),END,TAPE,Q))

    def test_trailing_stop_without_groq(self):
        st=opened()
        d.protect(st,AT,{**Q,"NVDA":(102,102.02)})
        self.assertGreater(st["pos"]["NVDA"]["stop"],101)
        d.protect(st,AT,{**Q,"NVDA":(101,101.02)})
        self.assertGreater(d.nav(st),d.START)
        self.assertFalse(st["pos"])
        self.assertFalse(d.allowed(st,AT,END,TAPE,Q))

    def test_news_exit_and_wait(self):
        st=opened()
        d.decide(st,AT,END,TAPE,Q,view("EXIT",reason="risk_news"),[])
        self.assertFalse(st["pos"])
        st=fresh()
        d.decide(st,AT,END,TAPE,Q,view("WAIT"),["NVDA"])
        self.assertFalse(st["pos"])
        d.decide(st,AT,END,TAPE,{**Q,"NVDA":(104,104.02)},view(),["NVDA"])
        self.assertFalse(st["pos"])

    def test_no_fake_catalysts_and_budget(self):
        st=fresh()
        reply={"usage":{"total_tokens":610},"choices":[{"message":{"content":
               json.dumps(view("BUY",reason="positive_catalyst"))}}]}
        with patch.object(d,"request",return_value=reply) as req:
            self.assertEqual(d.advise(st,TAPE,["NVDA"],[])["NVDA"]["action"],"WAIT")
            self.assertEqual(st["tokens"],610)
            st["tokens"]=d.TOKEN_LIMIT-1
            with self.assertRaises(d.Unavailable):
                d.advise(st,TAPE,["NVDA"],[])
            self.assertEqual(req.call_count,1)
        self.assertNotIn("cash",req.call_args.kwargs["messages"][1]["content"])

    def test_headline_age_symbols_and_duplicates(self):
        item=dict(created_at=d.utc(AT),symbols=["NVDA"],headline="Example")
        data=[item,item,dict(item,created_at=d.utc(AT-timedelta(hours=7)),headline="old"),
              dict(item,symbols=["OTHER"],headline="other"),dict(item,created_at=d.utc(END),headline="future")]
        with patch.object(d,"request",return_value={"news":data}):
            self.assertEqual(d.headlines(AT),[[["NVDA"],0,"Example"]])

    def test_news_or_groq_error_never_buys(self):
        for unavailable in ("headlines","advise"):
            st=fresh()
            with patch.object(d,"now",return_value=AT),patch.object(d,"prices",return_value=TAPE), \
                 patch.object(d,"quotes",return_value=Q),patch.object(d,"headlines",return_value=[]), \
                 patch.object(d,unavailable,side_effect=d.Unavailable("unavailable")):
                with self.assertRaises(d.Unavailable):
                    d.review(st,OP,END)
            self.assertFalse(st["pos"])

    def test_no_orders_and_no_live_keys(self):
        self.assertEqual(set(d.ENDPOINTS),{"calendar","quotes","bars","news","groq"})
        with patch.dict(os.environ,{"PAPER_KEY":"AK_example","PAPER_SECRET":"example"}):
            for route in ("calendar","quotes","bars","news"):
                with self.assertRaises(d.Unavailable):
                    d.request(route)

    def test_full_session_including_handover(self):
        day=[dict(date=str(OP.date()),open="09:30",close="16:00")]
        ts=[OP-timedelta(minutes=15)]
        def sleep(seconds):
            ts[0]+=timedelta(seconds=seconds)
        summaries=[]
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"GITHUB_OUTPUT":tmp+"/state","REVIEW":"10"}), \
             patch.object(d,"now",side_effect=lambda:ts[0]), patch.object(d.clock,"sleep",side_effect=sleep), \
             patch.object(d,"hours",return_value=day), patch.object(d,"report",side_effect=summaries.append), \
             patch.object(d,"quotes",return_value=Q),patch.object(d,"prices",return_value=TAPE), \
             patch.object(d,"headlines",return_value=[]),patch.object(d,"advise",return_value=view()), \
             contextlib.redirect_stdout(io.StringIO()):
            d.run("first")
            data=Path(tmp+"/state").read_text().split("=",1)[1]
            self.assertIn("NVDA",json.loads(data)["pos"])
            self.assertEqual(ts[0].hour,12)
            os.environ["BOOK"]=data
            d.run("second")
        self.assertEqual(ts[0].hour,15)
        self.assertEqual(ts[0].minute,50)
        self.assertIn("SIM SELL NVDA",summaries[-1])
        self.assertIn("Modellposisjoner ingen",summaries[-1])
        self.assertIn("Kjøp 1/3",summaries[-1])

    def test_early_close_and_holiday(self):
        self.assertEqual(d.times(dict(date="2026-12-24",open="09:30",close="13:00"))[1].hour,13)
        with patch.object(d,"hours",return_value=[]),patch.object(d,"report") as report:
            d.run("first")
            self.assertIn("Ingen børsøkt",report.call_args.args[0])
