"""李汉军 v2 机械确认：规则、因果性、做多/做空镜像、半仓出场、名单过滤、去重与措辞。全部合成数据。"""
import json
from datetime import date, datetime, timedelta

import numpy as np
import pytest

from tiger_review import lhj_alerts as la
from tiger_review import lhj_quant as q
from tiger_review.config import ET

DAYS = [date(2026, 11, 18), date(2026, 11, 19), date(2026, 11, 20)]


def synth(seed: int, drift: float = 0.0006, vol: float = 0.0018, days=DAYS, start=100.0):
    """三天合成 5 分钟线（09:35 起到 16:00 止，K 线结束时刻标注）。"""
    rng = np.random.default_rng(seed)
    rows, px = [], start
    for d in days:
        t = datetime(d.year, d.month, d.day, 9, 35)
        for _ in range(78):
            o = px
            c = o * (1 + drift * rng.normal(0.4, 1) + vol * rng.normal())
            h = max(o, c) * (1 + abs(vol * rng.normal()) * 0.6)
            l = min(o, c) * (1 - abs(vol * rng.normal()) * 0.6)
            rows.append(dict(time_key=t.strftime("%Y-%m-%d %H:%M:%S"), open=o, high=h, low=l, close=c,
                             volume=1000 + int(rng.integers(0, 500))))
            px, t = c, t + timedelta(minutes=5)
    return rows


def day_int(d: date) -> int:
    return (d - date(1970, 1, 1)).days


def with_signal(side=1):
    for seed in range(200):
        rows = synth(seed, drift=0.0007 * side)
        b = q.bars_from_rows(rows)
        sig = q.find_signal(b, day_int(DAYS[-1]), side)
        if sig is not None:
            return rows, b, sig, seed
    raise AssertionError("没有找到能触发信号的合成序列")


def test_signal_rules_hold_on_the_signal_bar():
    rows, b, sig, _ = with_signal(1)
    i = sig["i"]
    o, h, l, c, ma, vw = b.view(1)
    assert 9 * 60 + 45 <= b.mod[i] <= 13 * 60 + 30
    assert c[i] > o[i] and c[i] > vw[i] and c[i] >= ma[i] and c[i] > h[i - 1]
    lo4 = l[i - 3:i + 1].min()
    assert lo4 <= ma[i] + 0.5 * b.atr[i] or lo4 <= vw[i] + 0.4 * b.atr[i]
    # 第一次：之前同一天没有更早满足条件的 K 线
    earlier = q.find_signal(b, day_int(DAYS[-1]), 1, upto=i - 1)
    assert earlier is None


def test_causality_future_bars_do_not_change_the_signal():
    rows, b, sig, _ = with_signal(1)
    cut = q.bars_from_rows(rows[: sig["i"] + 1])           # 只留到信号 K 线收盘
    sig2 = q.find_signal(cut, day_int(DAYS[-1]), 1)
    assert sig2 is not None and sig2["i"] == sig["i"] and sig2["lo4"] == sig["lo4"]
    cut_more = q.bars_from_rows(rows[: sig["i"] + 20])
    assert q.find_signal(cut_more, day_int(DAYS[-1]), 1)["i"] == sig["i"]


def test_short_is_exact_mirror_of_long():
    rows = synth(7)
    b = q.bars_from_rows(rows)
    neg = [dict(r, open=-r["open"], high=-r["low"], low=-r["high"], close=-r["close"]) for r in rows]
    # 价格取负不是真实行情，只用来检验镜像：做空看负价格序列应与做多看原序列一致
    bn = q.Bars(b.end.copy(), -b.o, -b.l, -b.h, -b.c, b.v.copy())
    for d in DAYS[1:]:
        s1 = q.find_signal(b, day_int(d), 1)
        s2 = q.find_signal(bn, day_int(d), -1)
        assert (s1 is None) == (s2 is None)
        if s1:
            assert s1["i"] == s2["i"]


def test_plan_stop_clip_and_targets():
    rows, b, sig, _ = with_signal(1)
    plan = q.plan_from_signal(b, sig, 1)
    atr = sig["atr"]
    assert 0.8 * atr - 1e-9 <= plan["r0"] <= 2.2 * atr + 1e-9
    assert plan["stop"] < plan["entry"] < plan["tp1"]
    assert plan["tp1"] - plan["entry"] == pytest.approx(1.5 * plan["r0"])


def brute_follow(b, sig, plan, s):
    """逐根慢速重写 split 出场，和向量版对照。"""
    o, h, l, c, ma, vw = b.view(s)
    ent, stop, tp1, r0, slip = plan["entry_s"], plan["stop_s"], plan["tp1_s"], plan["r0"], plan["slip"]
    i = sig["i"]
    k0 = i + 1
    half = False
    for j in range(k0, len(b.c)):
        if b.day[j] != b.day[i]:
            break
        if not half:
            if l[j] <= stop:
                fill = o[j] if o[j] <= stop else stop
                return "stopped", (fill - slip - ent) / r0
            if h[j] >= tp1:
                half = True
                continue
            if b.mod[j] >= q.EOD_MIN:
                return "eod", (c[j] - slip - ent) / r0
        else:
            lv1 = tp1 - slip
            if l[j] <= ent:
                fill = o[j] if o[j] <= ent else ent
                return "tp1_then_be", 0.5 * (lv1 - ent) / r0 + 0.5 * (fill - slip - ent) / r0
            if c[j] < ma[j]:
                return "tp1_then_ma20", 0.5 * (lv1 - ent) / r0 + 0.5 * (c[j] - slip - ent) / r0
            if b.mod[j] >= q.EOD_MIN:
                return "tp1_then_eod", 0.5 * (lv1 - ent) / r0 + 0.5 * (c[j] - slip - ent) / r0
    return ("tp1_holding" if half else "holding"), None


def test_follow_matches_bruteforce_for_many_paths():
    seen = set()
    for seed in range(60):
        for side in (1, -1):
            rows = synth(seed, drift=0.0007 * side)
            b = q.bars_from_rows(rows)
            sig = q.find_signal(b, day_int(DAYS[-1]), side)
            if sig is None:
                continue
            plan = q.plan_from_signal(b, sig, side)
            st = q.follow(b, sig, plan, side)
            state, r = brute_follow(b, sig, plan, side)
            assert st["state"] == state
            if r is not None:
                assert st["r"] == pytest.approx(r)
            seen.add(state)
    assert len(seen) >= 3          # 几种不同的结局都被覆盖


def test_follow_does_not_announce_eod_before_the_close():
    rows, b, sig, _ = with_signal(1)
    cut = q.bars_from_rows(rows[: sig["i"] + 3])
    plan = q.plan_from_signal(cut, sig, 1)
    st = q.follow(cut, sig, plan, 1)
    assert st["state"] not in ("eod", "tp1_then_eod")


def test_card_items_filter_index_and_direction(tmp_path, monkeypatch):
    day = date(2026, 11, 24)
    card = {"attack": [{"sym": "QQQ", "side": "Call"}, {"sym": "nvda", "side": "Call"}, {"sym": "AMD", "side": None}],
            "rows": [{"sym": "SNDK", "side": "Put", "tier": "等确认", "since": "2026-11-24"},
                     {"sym": "HPE", "side": "Put", "tier": "只观察", "since": "2026-11-24"},
                     {"sym": "NVDA", "side": "Call", "tier": "已了结", "since": "2026-11-23"},
                     {"sym": "SPY", "side": "Call", "tier": "进攻候选"}]}
    (tmp_path / str(day)).mkdir()
    (tmp_path / str(day) / "odte.json").write_text(json.dumps(card), encoding="utf-8")
    monkeypatch.setattr(la, "CARDS", tmp_path)
    items, mtime = la.card_items(day)
    assert mtime is not None
    assert {(i["sym"], i["side"]) for i in items} == {("NVDA", 1), ("SNDK", -1)}


def test_manual_watchlist_blocks_index_and_expired(tmp_path, monkeypatch):
    p = tmp_path / "lhj_watchlist.json"
    p.write_text(json.dumps({"stocks": [{"sym": "QQQ", "side": "long"}, {"sym": "AMD", "side": "short"}],
                             "futures": [{"sym": "GC", "side": "long", "yahoo": "GC=F"},
                                         {"sym": "CL", "side": "short", "expires": "2026-11-01"}]}), encoding="utf-8")
    monkeypatch.setattr(la, "WATCHLIST", p)
    out = la.manual_items(date(2026, 11, 24))
    assert {(i["sym"], i["side"], i["market"]) for i in out} == {("AMD", -1, "stock"), ("GC", 1, "futures")}


def sig_now(sig, mins=0):
    return (datetime(1970, 1, 1) + timedelta(minutes=int(sig["signal_end"]) + mins)).replace(tzinfo=ET)


def run_step(rows, now, item, state, sent, is_live=False):
    return la.step(DAYS[-1], now, [item], lambda it: rows, state, lambda at, text: sent.append(text) or True, is_live=is_live)


def test_messages_use_long_short_wording_and_stay_deduped(tmp_path, monkeypatch):
    rows, b, sig, _ = with_signal(1)
    monkeypatch.setattr(la, "DATA_DIR", tmp_path)
    monkeypatch.setattr(la, "_gate", lambda text: True)
    item = dict(sym="TEST", side=1, market="stock", source="作战卡·主攻")
    sent = []
    state = la.State(DAYS[-1], persistent=True)
    now = sig_now(sig)
    n1 = run_step(rows, now, item, state, sent)
    n2 = run_step(rows, now, item, state, sent)
    assert n1 == 1 and n2 == 0                       # 第二轮同一个信号不再重复
    text = "\n".join(sent)
    assert "做多" in text and "机械确认" in text and la.DISCLAIMER in text
    for bad in ("Call", "Put", "call", "put"):
        assert bad not in text
    assert (tmp_path / "raw" / f"lhj_sent_{DAYS[-1]}.json").exists()


def test_stale_signal_is_not_announced_as_just_happened(tmp_path, monkeypatch):
    rows, b, sig, _ = with_signal(1)
    monkeypatch.setattr(la, "DATA_DIR", tmp_path)
    monkeypatch.setattr(la, "_gate", lambda text: True)
    item = dict(sym="TEST", side=1, market="stock", source="x")
    sent = []
    state = la.State(DAYS[-1], persistent=False)
    assert run_step(rows, sig_now(sig, 30), item, state, sent) == 0     # 半小时后才看到：不播
    assert sent == []
    assert run_step(rows, sig_now(sig, 0), item, state, sent) == 0      # 已被记为陈旧，之后也不补播
    assert state.seen(f"stk:TEST:{DAYS[-1]}:stale")


def test_same_ticker_day_dedup_ignores_signal_time_and_feed(tmp_path, monkeypatch):
    rows, b, sig, _ = with_signal(1)
    monkeypatch.setattr(la, "DATA_DIR", tmp_path)
    monkeypatch.setattr(la, "_gate", lambda text: True)
    item = dict(sym="TEST", side=1, market="stock", source="x")
    sent, state = [], la.State(DAYS[-1], persistent=False)
    assert run_step(rows, sig_now(sig), item, state, sent) == 1
    jiggled = [dict(r, close=r["close"] * 1.0003) for r in rows]        # 换数据源后 K 线略有差异
    run_step(jiggled, sig_now(sig, 5), item, state, sent)
    assert sum("机械确认" in t for t in sent) == 1


def test_saved_plan_is_reused_for_follow_up(tmp_path, monkeypatch):
    rows, b, sig, _ = with_signal(1)
    monkeypatch.setattr(la, "DATA_DIR", tmp_path)
    monkeypatch.setattr(la, "_gate", lambda text: True)
    item = dict(sym="TEST", side=1, market="stock", source="x")
    sent, state = [], la.State(DAYS[-1], persistent=False)
    run_step(rows, sig_now(sig), item, state, sent)
    first = dict(state.get_plan("TEST"))
    run_step(rows, sig_now(sig, 400), item, state, sent)                # 收盘后：跟踪只能用首次播出的价位
    assert state.get_plan("TEST") == first
    assert any("【平仓】" in t or "【先平一半】" in t for t in sent)


def test_direction_flip_is_cancelled_not_double_announced(tmp_path, monkeypatch):
    rows, b, sig, _ = with_signal(1)
    monkeypatch.setattr(la, "DATA_DIR", tmp_path)
    monkeypatch.setattr(la, "_gate", lambda text: True)
    monkeypatch.setattr(la.q, "find_signal", lambda b_, d_, s_, upto=None: sig)      # 强制两个方向都有信号
    sent, state = [], la.State(DAYS[-1], persistent=False)
    run_step(rows, sig_now(sig), dict(sym="TEST", side=1, market="stock", source="x"), state, sent)
    # 人工把同一只票改成做空：只发一次“前单作废”，不再发做空进场
    for _ in range(3):
        run_step(rows, sig_now(sig, 5), dict(sym="TEST", side=-1, market="stock", source="x"), state, sent)
    assert sum("方向改判" in t for t in sent) == 1
    assert sum("机械确认·做空" in t for t in sent) == 0
    assert sum("机械确认·做多" in t for t in sent) == 1


def test_premarket_and_afterhours_bars_are_stripped():
    rows = synth(1)
    extra = [dict(time_key="2026-11-20 09:00:00", open=1, high=1, low=1, close=1, volume=1),
             dict(time_key="2026-11-20 16:15:00", open=1, high=1, low=1, close=1, volume=1)]
    kept = la._rth_rows(rows + extra, "2026-11-20 23:00:00")
    assert all("09:35:00" <= r["time_key"][11:19] <= "16:00:00" for r in kept)
    assert len(kept) == len(rows)
    cut = la._rth_rows(rows, "2026-11-20 10:00:00")
    assert all(r["time_key"] <= "2026-11-20 10:00:00" for r in cut)


def test_gate_is_fail_closed_and_blocks_call_put(monkeypatch):
    import sys, types
    ok_text = f"【机械确认·做多】TEST 10:00 美东 {la.DISCLAIMER}"
    assert la._gate(f"买入 Call {la.DISCLAIMER}") is False
    assert la._gate("【机械确认·做多】TEST 没有风险提示") is False
    boom = types.ModuleType("outgate")
    def lint(*a, **k):
        raise RuntimeError("检查坏了")
    boom.lint = lint
    monkeypatch.setitem(sys.modules, "outgate", boom)
    assert la._gate(ok_text) is False                   # 检查程序异常 → 不发


def test_index_futures_and_example_watchlist_are_blocked(tmp_path, monkeypatch):
    import pathlib
    p = tmp_path / "lhj_watchlist.json"
    p.write_text(json.dumps({"stocks": [{"sym": "SOXX", "side": "long"}],
                             "futures": [{"sym": "NQ", "side": "long", "yahoo": "NQ=F"}, {"sym": "ES", "side": "short"},
                                         {"sym": "MNQ", "side": "long"}, {"sym": "RTY", "side": "long", "yahoo": "RTY=F"},
                                         {"sym": "GC", "side": "long", "yahoo": "GC=F"}]}), encoding="utf-8")
    monkeypatch.setattr(la, "WATCHLIST", p)
    assert {i["sym"] for i in la.manual_items(date(2026, 11, 24))} == {"GC"}
    ex = json.loads((pathlib.Path(la.__file__).resolve().parents[1] / "deploy" / "lhj_watchlist.example.json").read_text(encoding="utf-8"))
    assert all(it.get("enabled") is False for k in ("stocks", "futures") for it in ex[k])


def test_incomplete_15m_bar_never_fires():
    t0 = datetime(2026, 11, 20, 10, 0)
    rows5 = []
    for k in range(5 * 90):                                              # 90 根完整 15 分钟线的 5 分钟线
        end = t0 + timedelta(minutes=5 * (k + 1))
        rows5.append(dict(time_key=end.strftime("%Y-%m-%d %H:%M:%S"), open=100 + k * 0.01, high=101 + k * 0.01, low=99 + k * 0.01, close=100 + k * 0.01))
    full = la.to15(rows5)
    assert len(full) == 150
    part = la.to15(rows5[:-1])                                           # 最后一桶只有 2 根 5 分钟线
    assert len(part) == len(full) - 1
    now = datetime.fromisoformat(rows5[-2]["time_key"])
    assert all(r["time_key"] <= now.strftime("%Y-%m-%d %H:%M:%S") for r in la.to15(rows5, now))


def test_futures_signal_mirror_and_message():
    rng = np.random.default_rng(3)
    base = 2000.0
    rows = []
    t = datetime(2026, 11, 1, 18, 0)
    px = base
    for _ in range(400):
        o = px
        c = o * (1 + 0.0006 + 0.002 * rng.normal())
        rows.append(dict(time_key=(t + timedelta(minutes=15)).strftime("%Y-%m-%d %H:%M:%S"), open=o,
                         high=max(o, c) * 1.0008, low=min(o, c) * 0.9992, close=c))
        px, t = c, t + timedelta(minutes=15)
    hits = 0
    for k in range(70, len(rows)):
        f = la.fut_signal(rows[:k], 1)
        if f:
            hits += 1
            assert f["stop"] < f["entry"] < f["tp"]
            text = la.msg_fut(dict(sym="GC", side=1), f)
            assert "做多" in text and "Call" not in text and "Put" not in text and la.DISCLAIMER in text
            assert "第一目标" not in text and "20 均线" in text
            break
    assert hits == 1
