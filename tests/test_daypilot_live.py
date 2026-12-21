"""No network or real credentials. A fake broker acknowledges only explicit writes."""
from datetime import datetime,timedelta
from decimal import Decimal as D
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from bot import daypilot_live as l
from bot import daypilot as d

OP=datetime(2026,12,21,9,30,tzinfo=d.NY)
END=OP+timedelta(minutes=390)
NOW=OP+timedelta(minutes=45)
ENV=dict(GITHUB_EVENT_NAME="workflow_dispatch",GITHUB_REF="refs/heads/main",GITHUB_REPOSITORY=l.REPO,
         GITHUB_ACTOR="JudgetNow",GITHUB_TRIGGERING_ACTOR="JudgetNow",GITHUB_RUN_ID="999",
         GITHUB_RUN_ATTEMPT="1",CONFIRM="JA-EKTE-PENGER",ENABLE="true",MODE="live",REVIEW="10")
ACCOUNT=dict(status="ACTIVE",currency="USD",cash="95",equity="95",last_equity="95",
             buying_power="95",account_blocked=False,trading_blocked=False)
Q={s:(100.,100.03) for s in d.TICKERS}
F={s:dict(open=99.,close=100.,vwap=99.7,high=99.9,trend15=.002,volume=1.5,
          trend_open=.007,setup="breakout",width=.002) for s in d.TICKERS}


class FakeBroker:
    def __init__(self):
        self.orders={}
        self.holdings={}
        self.acct=ACCOUNT.copy()
        self.calls=[]
        self.reject_stop=self.unknown=self.partial=self.race=False

    def fill(self,row,qty):
        s=row["symbol"]
        qty=D(qty)
        if qty:
            self.holdings[s]=self.holdings.get(s,D(0))+(qty if row["side"]=="buy" else -qty)
            if self.holdings[s]==0:
                del self.holdings[s]
        row.update(status="filled" if qty==D(row["qty"]) else "canceled",filled_qty=str(qty),
                   filled_avg_price="100",filled_at=d.utc(d.now()),updated_at=d.utc(d.now()))

    def __call__(self,path,method="GET",payload=None,**params):
        if method=="POST":
            self.calls.append(payload)
            if self.reject_stop and payload["type"]=="stop":
                raise l.Rejected("rejected")
            row=dict(payload,id=str(uuid4()),status="new",filled_qty="0")
            cid=row["client_order_id"]
            assert cid not in self.orders
            self.orders[cid]=row
            if payload["type"]!="stop":
                if self.partial and payload["side"]=="buy":
                    row.update(status="partially_filled")
                else:
                    self.fill(row,row["qty"])
            if self.unknown:
                raise l.Uncertain("timeout")
            return row.copy()
        if method=="DELETE":
            row=next(r for r in self.orders.values() if r["id"]==path.split("/")[-1])
            if self.race:
                self.fill(row,row["qty"])
                raise l.Rejected("fill race")
            self.fill(row,"0.123" if row["side"]=="buy" else "0")
            return None
        if path=="account":
            return self.acct.copy()
        if path=="clock":
            return {"timestamp":d.utc(d.now()),"next_close":d.utc(END),"is_open":True}
        if path.startswith("assets/"):
            return dict(symbol=path.split("/")[1],status="active",tradable=True,
                        fractionable=True,**{"class":"us_equity"})
        if path=="orders:by_client_order_id":
            return self.orders[params["client_order_id"]].copy()
        if path=="orders":
            return [r.copy() for r in self.orders.values() if
                    (params["status"]=="all" or r["status"] in l.WORKING)
                    and r["symbol"]==params.get("symbols",r["symbol"])]
        if path=="positions":
            return [dict(symbol=s,side="long",qty=str(q)) for s,q in self.holdings.items()]
        raise AssertionError(path)


class LiveTests(unittest.TestCase):
    def setUp(self):
        self.fake=FakeBroker()
        self.at=NOW
        for p in [patch.dict(os.environ,ENV,clear=True),patch.object(l,"api",side_effect=self.fake),
                  patch.object(d,"now",side_effect=lambda:self.at),patch.object(d,"quotes",return_value=Q),
                  patch.object(l.time,"sleep"),patch.object(d,"report"),patch("sys.stdout",new=io.StringIO())]:
            p.start()
            self.addCleanup(p.stop)

    def buy(self):
        l.enter("NVDA",OP,END,F,self.at)

    def test_manual_guard(self):
        for k,v in dict(MODE="dag",CONFIRM="",ENABLE="false",GITHUB_ACTOR="other",GITHUB_RUN_ATTEMPT="2",
                        GITHUB_EVENT_NAME="schedule",GITHUB_TRIGGERING_ACTOR="other",GITHUB_REPOSITORY="fork",
                        GITHUB_REF="refs/heads/other").items():
            with patch.dict(os.environ,{k:v}),self.assertRaises(l.Halt):
                l.order("NVDA","buy",D(".1"),D("100"))
        self.assertFalse(self.fake.calls)

    def test_read_only(self):
        with patch.dict(os.environ,MODE="live-sjekk",CONFIRM=""),patch.object(d,"hours",
                return_value=[dict(date=str(OP.date()),open="09:30",close="16:00")]):
            l.run("first")
            with self.assertRaises(l.Halt):
                l.order("NVDA","buy",D(".1"),D(100))
        self.assertFalse(self.fake.calls)

    def test_existing_account(self):
        self.fake.holdings["NVDA"]=D(".12")
        with self.assertRaises(l.Halt):
            l.clean_start(OP)
        self.assertFalse(self.fake.calls)

    def test_daily_reentry_blocked(self):
        self.buy()
        l.protect(OP,END,{},Q,flatten=True)
        with self.assertRaises(l.Halt):
            l.clean_start(OP)

    def test_ambiguous_post_no_duplicate(self):
        self.fake.unknown=True
        self.buy()
        self.assertEqual([o["type"] for o in self.fake.calls],["limit","stop"])

    def test_stop_rejected_immediate_exit(self):
        self.fake.reject_stop=True
        with self.assertRaises(l.Halt):
            self.buy()
        self.assertFalse(self.fake.holdings)
        self.assertEqual(self.fake.calls[-1]["type"],"market")

    def test_partial_entry(self):
        self.fake.partial=True
        self.buy()
        self.assertEqual(self.fake.calls[-1]["qty"],"0.123")
        self.assertEqual(l.reconcile(OP)[1]["NVDA"]["q"],D(".123"))

    def test_stop_race(self):
        self.buy()
        self.fake.race=True
        l.protect(OP,END,{},Q,flatten=True)
        self.assertFalse(self.fake.holdings)
        self.assertEqual(len(self.fake.calls),2)

    def test_spent_cash_and_risk(self):
        for cash,gross in [("20","0"),("95","88.50"),("95","0")]:
            q,limit,gap=l.size(dict(ACCOUNT,cash=cash),D(gross),642.11,.011,D(0))
            self.assertLessEqual(q*limit,min(D(45),90-D(gross),D(cash)))
            self.assertLessEqual(q*gap,D(".35"))

    def test_exits_and_halt(self):
        self.buy()
        self.fake.acct["equity"]="93.40"
        self.assertTrue(l.protect(OP,END,{},Q)[0])
        self.assertFalse(self.fake.holdings)
        self.buy()
        self.assertEqual(len(self.fake.calls),3)

    def test_skip_bad_data_and_expired_decisions(self):
        l.enter("NVDA",OP,END,F,self.at-timedelta(minutes=1))
        l.enter("NVDA",OP,END,{},self.at)
        self.fake.acct["trading_blocked"]=True
        with self.assertRaises(l.Halt):
            self.buy()
        self.assertFalse(self.fake.calls)

    def test_automatic_stop_and_manual_order(self):
        self.buy()
        st=self.fake.orders[l.tag("NVDA","stop")]
        self.fake.fill(st,st["qty"])
        self.assertFalse(l.reconcile(OP)[1])
        self.fake.orders["outside"]=dict(st,client_order_id="outside")
        with self.assertRaises(l.Halt):
            l.reconcile(OP)

    def test_no_private_model_input(self):
        answer={s:dict(action="BUY",reason="positive_catalyst") for s in d.TICKERS}
        with patch.object(d,"request",return_value={"choices":[{"message":{"content":json.dumps(answer)}}]}) as req:
            self.assertEqual(l.opinions(dict(calls=0,tokens=0),F,[]),{})
            sent=json.loads(req.call_args.kwargs["messages"][1]["content"])
            self.assertEqual(set(sent),{"prices","news"})
            self.assertNotIn("held",str(sent))

    def test_full_day(self):
        self.at=OP-timedelta(minutes=15)
        def jump(t):
            self.at+=timedelta(seconds=t)
        with tempfile.TemporaryDirectory() as td,patch.dict(os.environ,GITHUB_OUTPUT=td+"/resume"), \
             patch.object(d,"hours",return_value=[dict(date=str(OP.date()),open="09:30",close="16:00")]), \
             patch.object(d,"prices",return_value=F),patch.object(d,"headlines",return_value=[]), \
             patch.object(l,"opinions",return_value={"NVDA":"BUY"}),patch.object(l.time,"sleep",side_effect=jump), \
             patch.object(d,"request",return_value=dict(bars={})):
            l.run("first")
            self.assertIn("NVDA",self.fake.holdings)
            state=Path(td+"/resume").read_text().strip().split("=",1)[1]
            self.assertNotIn("NVDA",state)
            os.environ["CONTINUE_SESSION"]=state
            l.run("second")
        self.assertFalse(self.fake.holdings)
        self.assertEqual((self.at.hour,self.at.minute),(15,50))
        self.assertEqual(len(self.fake.calls),3)
