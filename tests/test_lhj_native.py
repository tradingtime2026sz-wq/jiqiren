"""原版三周期引擎：因果性（截断不改变已发生的事）、镜像、措辞、指数拦截。全部合成数据。"""
from datetime import date, datetime, timedelta

import numpy as np
import pytest

from tiger_review import lhj_native as nat
from tiger_review import lhj_native_alerts as na
from tiger_review import lhj_alerts as la
from tiger_review.config import ET


def synth_1m(seed: int, days: int = 14, vol: float = 0.0006, drift: float = 0.00004):
    rng = np.random.default_rng(seed)
    ends, o, h, l, c, v = [], [], [], [], [], []
    px = 100.0
    base = int((datetime(2026, 11, 2) - datetime(1970, 1, 1)).days)
    d = 0
    n_day = 0
    while n_day < days:
        dayi = base + d
        d += 1
        if (datetime(1970, 1, 1) + timedelta(days=dayi)).weekday() >= 5:
            continue
        n_day += 1
        trend = rng.normal(0, 1) * drift * 6
        for m in range(571, 961):
            op = px
            cl = op * (1 + trend + vol * rng.normal())
            hi = max(op, cl) * (1 + abs(vol * rng.normal()) * 0.5)
            lo = min(op, cl) * (1 - abs(vol * rng.normal()) * 0.5)
            ends.append(dayi * 1440 + m)
            o.append(op); h.append(hi); l.append(lo); c.append(cl); v.append(1000.0)
            px = cl
    a = lambda x: np.array(x, float)
    return a(o), a(h), a(l), a(c), a(v), np.array(ends, dtype=np.int64)


def frames_at(raw, cut=None):
    o, h, l, c, v, end = raw
    if cut is not None:
        k = end <= cut
        o, h, l, c, v, end = o[k], h[k], l[k], c[k], v[k], end[k]
    micro = dict(o=o, h=h, l=l, c=c, v=v, end=end)
    meso = nat.agg_bins(o, h, l, c, v, end, 5)
    macro = nat.agg_bins(o, h, l, c, v, end, 30)
    if cut is not None:
        meso = {k: x[meso["end"] <= cut] for k, x in meso.items()}
        macro = {k: x[macro["end"] <= cut] for k, x in macro.items()}
    return dict(micro=micro, meso=meso, macro=macro)


def run_all(raw, cut=None, policy="full"):
    eng = nat.Engine(frames_at(raw, cut), nat.Cfg())
    return eng.run(policy=policy, sym="T")


def find_raw_with_trades(min_trades=6):
    for seed in range(60):
        raw = synth_1m(seed)
        tr = run_all(raw)
        if len([t for t in tr if t["kind"] != "open"]) >= min_trades:
            return raw, tr
    raise AssertionError("合成数据里没有足够的交易")


def same(a, b):
    for k in ("side", "cls", "sig_end", "entry_end", "entry", "stop0", "upper_invalid", "obstacle", "r0"):
        assert a[k] == pytest.approx(b[k]), k


def test_engine_produces_four_prices_and_obeys_geometry():
    raw, trades = find_raw_with_trades()
    for t in trades:
        assert t["entry"] > 0 and t["r0"] > 0 and t["room_r"] >= nat.Cfg().room_mult - 1e-6
        assert t["sig_end"] < t["entry_end"] <= t["exit_end"]
        if t["side"] == 1:
            assert t["stop0"] < t["entry"] < t["obstacle"]
            assert t["upper_invalid"] < t["entry"]
        else:
            assert t["stop0"] > t["entry"] > t["obstacle"]
            assert t["upper_invalid"] > t["entry"]


def test_truncation_does_not_change_entries_or_exits():
    raw, trades = find_raw_with_trades()
    closed = [t for t in trades if t["kind"] != "open"][:6]
    for t in closed:
        # 只看到进场那一根：进场、四价必须一模一样，此时还没平仓
        part = run_all(raw, cut=t["entry_end"])
        match = [p for p in part if p["sig_end"] == t["sig_end"] and p["side"] == t["side"]]
        assert match, "截断后丢了一笔已发生的进场"
        same(match[0], t)
        assert match[0]["kind"] == "open"
        # 看到平仓那一根：结局必须一致
        full_cut = run_all(raw, cut=t["exit_end"])
        m2 = [p for p in full_cut if p["sig_end"] == t["sig_end"] and p["side"] == t["side"]]
        assert m2 and m2[0]["kind"] == t["kind"] and m2[0]["exit_end"] == t["exit_end"]
        assert m2[0]["r"] == pytest.approx(t["r"])


def test_future_bars_never_change_trade_list_prefix():
    raw, trades = find_raw_with_trades()
    mid = trades[len(trades) // 2]["entry_end"]
    part = run_all(raw, cut=mid)
    full_before = [t for t in trades if t["entry_end"] <= mid]
    assert [(t["sig_end"], t["side"]) for t in part] == [(t["sig_end"], t["side"]) for t in full_before]


def test_short_view_is_mirror_of_long_view():
    o, h, l, c, v, end = synth_1m(3)
    fr = frames_at((o, h, l, c, v, end))
    fl = nat.Side(fr, 1, nat.Cfg())
    fs = nat.Side(fr, -1, nat.Cfg())
    assert np.allclose(fl.mi.c, -fs.mi.c) and np.allclose(fl.mi.h, -fs.mi.l)
    assert np.allclose(fl.mi.atr[20:], fs.mi.atr[20:])


def test_messages_have_four_prices_disclaimer_and_no_call_put():
    t = dict(cls=2, macro_sup=2, entry_end=10 * 60 + 45, entry=100.0, stop0=99.7, upper_invalid=99.2, obstacle=101.5, room_r=5.0, risk_bps=30.0,
             sig_end=10 * 60 + 44, kind="obstacle_exit", exit_end=11 * 60, r=1.8)
    for side in (1, -1):
        tt = dict(t) if side == 1 else dict(t, stop0=100.3, upper_invalid=100.8, obstacle=98.5)
        text = "\n".join([na.msg_entry("NVDA", tt, side, "作战卡票池"), na.msg_trail("NVDA", side, 11 * 60, 99.9, 99.7, 0.3), na.msg_exit("NVDA", side, tt)])
        assert la.DISCLAIMER in text and "四价" in text and "上级失效位" in text and "第一障碍" in text
        for bad in ("Call", "Put", "call", "put"):
            assert bad not in text
        assert la._gate(na.msg_entry("NVDA", tt, side, "作战卡票池")) in (True, False)  # 不抛异常


def test_native_step_blocks_index_symbols_and_dedups(tmp_path, monkeypatch):
    monkeypatch.setattr(la, "DATA_DIR", tmp_path)
    monkeypatch.setattr(la, "_gate", lambda text: True)
    raw, trades = find_raw_with_trades()
    t = [x for x in trades if x["kind"] != "open" and x["entry_end"] > raw[5][0] + 6 * 1440 + 600][0]
    day = (datetime(1970, 1, 1) + timedelta(days=t["day_int"])).date()
    rows = []
    o, h, l, c, v, end = raw
    for i in range(len(end)):
        tk = (datetime(1970, 1, 1) + timedelta(minutes=int(end[i]))).strftime("%Y-%m-%d %H:%M:%S")
        rows.append(dict(time_key=tk, open=o[i], high=h[i], low=l[i], close=c[i], volume=v[i]))
    # 5 分钟线由 1 分钟线聚合
    m5 = nat.agg_bins(o, h, l, c, v, end, 5)
    rows5 = [dict(time_key=(datetime(1970, 1, 1) + timedelta(minutes=int(m5["end"][i]))).strftime("%Y-%m-%d %H:%M:%S"), open=m5["o"][i], high=m5["h"][i],
                  low=m5["l"][i], close=m5["c"][i], volume=m5["v"][i]) for i in range(len(m5["end"]))]
    state = la.State(day, persistent=False)
    sent = []
    now = (datetime(1970, 1, 1) + timedelta(minutes=int(t["entry_end"]))).replace(tzinfo=ET)
    n1 = na.native_step(day, now, ["T", "QQQ"], lambda s: rows, lambda s: rows5, state, lambda at, text: sent.append(text) or True, "测试")
    n2 = na.native_step(day, now, ["T", "QQQ"], lambda s: rows, lambda s: rows5, state, lambda at, text: sent.append(text) or True, "测试")
    assert n1 >= 1 and n2 == 0
    assert all("QQQ" not in s for s in sent)
    assert any("三周期确认" in s for s in sent)
