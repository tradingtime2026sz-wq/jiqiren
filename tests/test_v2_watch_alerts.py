"""Section 8 v2 watch.json 接入、私聊路由、单源剧本执行、跨式成本门与分钟线目录回放测试。"""
import copy
import json
import subprocess
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs

import pandas as pd
import pytest

from tiger_review import alerts as a
from tiger_review import cli

DAY = date(2026, 12, 2)
PREV_DAY = date(2026, 12, 1)


def at(hm: str, d: date = DAY) -> datetime:
    return datetime.fromisoformat(f"{d} {hm}:00").replace(tzinfo=a.ET)


def _write_odte(root: Path, day: date, pins: list[dict], underlyings: list[str] | None = None,
                qqq_close: float | None = None) -> Path:
    path = root / str(day) / "odte.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "intraday_alerts": {
            "schema": "odte-intraday-alerts.v1",
            "panic_put": {"premarket": {"enabled": True}, "underlyings": list(underlyings or [])},
            "pin_catch": {"names": pins},
            "session": {"main_window": ["09:30", "10:30"], "flat_by": "15:30"},
        }
    }
    if qqq_close is not None:
        payload["weather"] = {"plan_day": str(day), "qqq_close": qqq_close}
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


def _write_watch(v2_root: Path, day: date, playbooks: list[dict],
                 pin_names: list[dict] | None = None,
                 panic_underlyings: list[str] | None = None) -> Path:
    path = v2_root / "data" / str(day) / "watch.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema": "odte-intraday-alerts.v1",
        "source": "v2",
        "as_of": f"{day}T09:15:00-05:00",
        "pin_catch": {"rules": {}, "names": list(pin_names or [])},
        "panic_put": {"underlyings": list(panic_underlyings or []), "premarket": {"enabled": True}},
        "session": {"main_window": ["09:30", "10:30"], "flat_by": "15:30"},
        "playbooks": playbooks,
        "not_watched": [],
    }
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


def _write_fake_v2_module(v2_root: Path, body: str) -> None:
    pkg = v2_root / "intraday"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "micro_ranker.py").write_text(body, encoding="utf-8")


def _rth_bars(day: date, start_hm: str, closes: list[float], *, open_px: float | None = None,
              high_offset: float = 0.5, low_offset: float = 0.5) -> list[dict]:
    t0 = at(start_hm, day)
    out = []
    for i, c in enumerate(closes):
        tk = (t0 + timedelta(minutes=i)).strftime("%Y-%m-%d %H:%M:%S")
        o = open_px if (i == 0 and open_px is not None) else c
        out.append({
            "time_key": tk,
            "open": o,
            "high": max(o, c) + high_offset,
            "low": min(o, c) - low_offset,
            "close": c,
            "volume": 1000,
        })
    return out


# ---------------------------------------------------------------------------
# (a) Zero-diff default when TOPIC_LOOP_V2_ROOT unset or watch.json absent
# ---------------------------------------------------------------------------

def test_zero_diff_when_v2_unset_or_watch_missing(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("TOPIC_LOOP_V2_ROOT", raising=False)
    monkeypatch.setattr(a, "CARDS", tmp_path / "cards")
    monkeypatch.setattr(a, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(a, "MINUTES", tmp_path / "minutes")
    monkeypatch.setattr(a.Path, "home", lambda: tmp_path)

    _write_odte(tmp_path / "cards", DAY, [dict(sym="NVDA", side="Call", prev_close=150.0, pin_depth_pct=0.03)],
                underlyings=["QQQ", "META"])

    # 1. load_card without TOPIC_LOOP_V2_ROOT
    c1 = a.load_card(DAY)
    assert not c1.v2_active
    assert c1.v2_playbooks == []
    assert c1.v2_only_pins == set()
    assert c1.v2_only_underlyings == set()
    assert [p["sym"] for p in c1.pins] == ["NVDA"]
    assert c1.underlyings == ["META"]

    # 2. load_card with TOPIC_LOOP_V2_ROOT set, but watch.json absent
    v2_root = tmp_path / "v2"
    v2_root.mkdir()
    monkeypatch.setenv("TOPIC_LOOP_V2_ROOT", str(v2_root))
    c2 = a.load_card(DAY)
    assert c2 == c1
    assert a.watch_mtime(DAY) is None

    # 3. Telegram sends ONLY to group destinations, never private DM
    cfg = tmp_path / ".config" / "telegram"
    cfg.mkdir(parents=True)
    (cfg / "bot_token").write_text("tok-secret")
    (cfg / "chat_id").write_text("999001\n-100222\n")
    posts = []

    class FakeResp:
        def read(self): return b'{"ok": true}'
        def __enter__(self): return self
        def __exit__(self, *args): return False

    def fake_urlopen(req, timeout=15):
        posts.append(parse_qs(req.data.decode()))
        return FakeResp()

    monkeypatch.setattr(a.request, "urlopen", fake_urlopen)
    tg = a.Telegram(False)
    assert tg.send(at("10:00"), "作战卡提醒")
    assert posts == [{"chat_id": ["-100222"], "text": ["作战卡提醒"]}]

    # 4. replay writes NO triggers_live.jsonl when watch.json absent
    for sym, px in (("QQQ", 500.0), ("NVDA", 150.0)):
        d = tmp_path / "minutes" / sym
        d.mkdir(parents=True)
        (d / f"{DAY}.json").write_text(json.dumps(_rth_bars(DAY, "09:31", [px, px])))
    res = tmp_path / "data" / "research"
    res.mkdir(parents=True)
    (res / "vixy_1m.csv").write_text(
        "time_key,open,high,low,close,volume\n"
        f"{PREV_DAY} 16:00:00,20,20,20,20,100\n"
        f"{DAY} 09:31:00,20,20,20,20,100\n"
    )
    a.replay(c2, {"QQQ": [dict(close=500.0)], "VIXY": [], "NVDA": [dict(close=150.0)]}, [])
    assert not (v2_root / "data" / str(DAY) / "triggers_live.jsonl").exists()
    assert not (tmp_path / "data" / "raw").exists()
    assert "当日无触发" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# (b) watch.json load, <=12 subscription cap by rank, hot reload via watch_mtime
# ---------------------------------------------------------------------------

def test_watch_merge_odte_priority_12_cap_and_livefeed_subs(tmp_path, monkeypatch):
    monkeypatch.setattr(a, "CARDS", tmp_path / "cards")
    v2_root = tmp_path / "v2"
    monkeypatch.setenv("TOPIC_LOOP_V2_ROOT", str(v2_root))

    # 10 odte pins + QQQ = 11 slots used -> only 1 slot left for v2!
    odte_pins = [dict(sym=f"P{i}", side="Call", prev_close=100.0, pin_depth_pct=0.03) for i in range(1, 11)]
    _write_odte(tmp_path / "cards", DAY, odte_pins)

    # Playbooks with out-of-order rank: V_LOW rank=20, V_TOP rank=1, V_DUP=P1 rank=2
    _write_watch(v2_root, DAY, playbooks=[
        dict(sym="V_LOW", playbook="①", rule_id="M_L1_OPEN_VWAP_LEAD", side="做多", rank=20, cost_gate_atr=1.2),
        dict(sym="P1", playbook="③", rule_id="M_L3_PIN_MA20_RECLAIM", side="做多", rank=2, cost_gate_atr=1.0),
        dict(sym="V_TOP", playbook="②", rule_id="M_L2_GAP_BREAK_HOLD", side="做多", rank=1, cost_gate_atr=1.3),
    ])

    c = a.load_card(DAY)
    assert c.v2_active is True
    assert len(c.v2_k1m_syms) == 12
    assert "V_TOP" in c.v2_k1m_syms
    assert "V_LOW" not in c.v2_k1m_syms
    assert [pb["sym"] for pb in c.v2_playbooks] == ["V_TOP"]
    assert "P1" not in c.v2_only_pins  # odte has priority

    # LiveFeed subscribes QQQ + 10 odte pins + V_TOP = 12 codes
    subscribed_calls = []

    class Conn:
        def __enter__(self): return self
        def __exit__(self, *args): pass

    class Ctx:
        def __init__(self, **kwargs): pass
        def subscribe(self, codes, types):
            subscribed_calls.append(codes)
            return 0, None
        def close(self): pass

    monkeypatch.setattr(a.socket, "create_connection", lambda *args, **kwargs: Conn())
    monkeypatch.setitem(sys.modules, "futu", SimpleNamespace(
        OpenQuoteContext=Ctx, SubType=SimpleNamespace(K_1M="1m"), KLType=SimpleNamespace(K_1M="1m"), RET_OK=0
    ))
    feed = a.LiveFeed(c.pins, [], extra_subs=c.v2_k1m_syms)
    feed.close()
    assert len(subscribed_calls[0]) == 12
    assert "US.V_TOP" in subscribed_calls[0]
    assert "US.V_LOW" not in subscribed_calls[0]


def test_watch_mtime_hot_reload_and_corrupt_guard(tmp_path, monkeypatch):
    monkeypatch.setattr(a, "CARDS", tmp_path / "cards")
    monkeypatch.setattr(a, "daily_context", lambda c: {})
    v2_root = tmp_path / "v2"
    monkeypatch.setenv("TOPIC_LOOP_V2_ROOT", str(v2_root))

    _write_odte(tmp_path / "cards", DAY, [dict(sym="TSLA", side="Call", prev_close=200.0, pin_depth_pct=0.03)])
    wp = _write_watch(v2_root, DAY, playbooks=[
        dict(sym="NVDA", playbook="①", rule_id="M_L1_OPEN_VWAP_LEAD", side="做多", rank=1, cost_gate_atr=1.2)
    ])
    assert a.watch_mtime(DAY) == wp.stat().st_mtime

    group_msgs, priv_msgs = [], []
    e = a.Engine(a.load_card(DAY), lambda ts, txt: group_msgs.append(txt) or True, [],
                 send_private=lambda ts, txt: priv_msgs.append(txt) or True)
    e.state["pending"]["pb:NVDA:①:等确认"] = {"at": at("09:40").isoformat(), "lines": ["pending"]}

    # Corrupt/half-written watch.json keeps old card
    wp.write_text("{", encoding="utf-8")
    assert a.refresh_card(e, DAY, at("09:45"), 1000.0) is False
    assert [pb["sym"] for pb in e.card.v2_playbooks] == ["NVDA"]

    # Valid update swaps NVDA -> AMD without leaking v2 symbols to group chat
    _write_watch(v2_root, DAY, playbooks=[
        dict(sym="AMD", playbook="④", rule_id="M_L4_OVERSOLD_RECLAIM", side="做多", rank=1, cost_gate_atr=1.6)
    ])
    assert a.refresh_card(e, DAY, at("09:46"), 1001.0) is True
    assert [pb["sym"] for pb in e.card.v2_playbooks] == ["AMD"]
    assert "pb:NVDA:①:等确认" not in e.state["pending"]
    assert not group_msgs  # odte didn't change -> zero group leakage!


# ---------------------------------------------------------------------------
# (c) Private DM routing, prefixes (incl. ⑥ 待定，仅观察), straddle cost-gate
# (d) triggers_live.jsonl append-only + 当天没触发
# ---------------------------------------------------------------------------

def test_private_dm_routing_prefixes_straddle_and_jsonl(tmp_path, monkeypatch):
    monkeypatch.setattr(a, "CARDS", tmp_path / "cards")
    monkeypatch.setattr(a, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(a.Path, "home", lambda: tmp_path)
    v2_root = tmp_path / "v2"
    monkeypatch.setenv("TOPIC_LOOP_V2_ROOT", str(v2_root))

    # Telegram config: private DM (first non-group line) + group
    cfg = tmp_path / ".config" / "telegram"
    cfg.mkdir(parents=True)
    (cfg / "bot_token").write_text("secret-token-xyz")
    (cfg / "chat_id").write_text("55512345\n55599999\n-100777888\n")
    posts = []

    class FakeResp:
        def read(self): return b'{"ok": true}'
        def __enter__(self): return self
        def __exit__(self, *args): return False

    def fake_urlopen(req, timeout=15):
        posts.append(parse_qs(req.data.decode()))
        return FakeResp()

    monkeypatch.setattr(a.request, "urlopen", fake_urlopen)

    # Fake micro_ranker.judge_playbook_entry
    _write_fake_v2_module(v2_root, """
def judge_playbook_entry(playbook, bars_until_now, day_ctx, cfg=None):
    assert "prev_close" in day_ctx and "open" in day_ctx and "atr" in day_ctx
    assert "qqq_bars" in day_ctx and "prior_closes" in day_ctx
    n = len(bars_until_now)
    c = float(bars_until_now[-1]["close"])
    if playbook == "①":
        if n == 1:
            return {"state": "等确认", "entry_px": None, "stop": 100.0, "reason": "等站稳VWAP", "rule_id": "M_L1_OPEN_VWAP_LEAD"}
        return {"state": "可以做", "entry_px": c, "stop": 101.0, "reason": "突破ORB5并站稳", "rule_id": "M_L1_OPEN_VWAP_LEAD"}
    if playbook == "⑥":
        return {"state": "等确认", "entry_px": None, "stop": 210.0, "reason": "撞墙等跌破均价线", "rule_id": "M_S6_RALLY_WALL_SHORT"}
    if playbook == "④":
        return {"state": "观察中", "entry_px": None, "stop": None, "reason": "未触及", "rule_id": "M_L4_OVERSOLD_RECLAIM"}
    return {"state": "剧本破了", "entry_px": c, "stop": None, "reason": "失效", "rule_id": "M_S5_UNDERWATER_REJECT"}
""")

    # odte has TSLA (③); v2 has NVDA (①), MSFT (⑥), META (④ never triggers)
    _write_odte(tmp_path / "cards", DAY, [
        dict(sym="TSLA", side="Call", prev_close=200.0, pin_depth_pct=0.03, min_score=2, best_score=4)
    ])
    _write_watch(v2_root, DAY, playbooks=[
        dict(sym="NVDA", playbook="①", rule_id="M_L1_OPEN_VWAP_LEAD", side="做多", rank=1,
             prev_close=150.0, atr=0.04, cost_gate_atr=1.2,
             card_ref={"topic_id": "T-1", "thesis": "Vera Rubin", "falsifier": "砍单"}),
        dict(sym="MSFT", playbook="⑥", rule_id="M_S6_RALLY_WALL_SHORT", side="做空", rank=2,
             prev_close=400.0, atr=0.025, cost_gate_atr=1.1, status="⑥待定仅观察",
             card_ref={"topic_id": "", "thesis": "撞墙", "falsifier": "突破"}),
        dict(sym="META", playbook="④", rule_id="M_L4_OVERSOLD_RECLAIM", side="做多", rank=3,
             prev_close=500.0, atr=0.03, cost_gate_atr=1.6,
             card_ref={"topic_id": "", "thesis": "超跌", "falsifier": "再破底"}),
    ])

    card = a.load_card(DAY)
    tg = a.Telegram(False)

    # Straddle lookup: NVDA passes gate (4.5/150 / 0.04 = 0.75 <= 1.2), MSFT fails gate (12/400 / 0.025 = 1.20 > 1.1)
    def straddle_lookup(sym, spot, day):
        return {"NVDA": 4.5, "MSFT": 12.0}.get(sym)

    e = a.Engine(card, tg.send, [], send_private=tg.send_private, straddle_lookup=straddle_lookup)

    qqq_bars = _rth_bars(DAY, "09:31", [500.0, 499.0])
    nvda_bars = _rth_bars(DAY, "09:31", [152.0, 154.0], open_px=151.0)
    msft_bars = _rth_bars(DAY, "09:31", [406.0, 405.5], open_px=406.0)
    meta_bars = _rth_bars(DAY, "09:31", [495.0, 496.0], open_px=495.0)
    # TSLA drops >= 3% from open/peak while above_open? Use high=210, close=202 (open=200) -> depth 210/202-1=3.96%, score>=2
    tsla_bars = [
        {"time_key": f"{DAY} 09:31:00", "open": 200.0, "high": 210.0, "low": 200.0, "close": 209.0, "volume": 1000},
        {"time_key": f"{DAY} 09:32:00", "open": 209.0, "high": 209.0, "low": 201.0, "close": 202.0, "volume": 1000},
    ]

    e.step(at("09:31"), {"NVDA": {"last_price": 152.0}, "MSFT": {"last_price": 406.0}},
           {"QQQ": qqq_bars[:1], "NVDA": nvda_bars[:1], "MSFT": msft_bars[:1], "META": meta_bars[:1], "TSLA": tsla_bars[:1]})
    e.step(at("09:32"), {"NVDA": {"last_price": 154.0}, "MSFT": {"last_price": 405.5}},
           {"QQQ": qqq_bars[:2], "NVDA": nvda_bars[:2], "MSFT": msft_bars[:2], "META": meta_bars[:2], "TSLA": tsla_bars[:2]})
    e.finalize_day(at("16:00"))

    group_posts = [p["text"][0] for p in posts if p["chat_id"] == ["-100777888"]]
    priv_posts = [p["text"][0] for p in posts if p["chat_id"] == ["55512345"]]
    other_posts = [p for p in posts if p["chat_id"] not in (["-100777888"], ["55512345"])]
    assert not other_posts

    # TSLA (作战卡) went ONLY to group unchanged; NVDA/MSFT went ONLY to river private DM!
    assert len(group_posts) == 1 and "TSLA 插针了" in group_posts[0]
    assert all("NVDA" not in g and "MSFT" not in g and "投研闭环" not in g for g in group_posts)

    assert len(priv_posts) == 3  # 09:31 NVDA 等确认, 09:31 MSFT 等确认, 09:32 NVDA 可以做
    assert priv_posts[0].startswith("「投研闭环·试跑 · 剧本①」 NVDA 等确认")
    assert priv_posts[1].startswith("「投研闭环·试跑 · 剧本⑥」「⑥ 待定，仅观察」 MSFT 等确认")
    assert "跨式成本门：1.18R / 门 1.10R（超门）" in priv_posts[1]
    assert priv_posts[2].startswith("「投研闭环·试跑 · 剧本①」 NVDA 可以做")
    assert "跨式成本门：0.73R / 门 1.20R（过门）" in priv_posts[2]

    # Inspect triggers_live.jsonl
    jpath = v2_root / "data" / str(DAY) / "triggers_live.jsonl"
    rows = [json.loads(line) for line in jpath.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert [(r["sym"], r["kind"], r["source"]) for r in rows] == [
        ("NVDA", "等确认", "v2"),
        ("MSFT", "等确认", "v2"),
        ("TSLA", "插针了", "作战卡"),
        ("NVDA", "可以做", "v2"),
        ("META", "当天没触发", "v2"),
    ]
    assert rows[3]["cost_gate"]["是否过门"] == "过门"
    assert rows[1]["cost_gate"]["是否过门"] == "超门"
    assert rows[4]["price"] is None and rows[4]["cost_gate"] == {"straddle": None, "gate": 1.6, "是否过门": "没取到"}


def test_straddle_price_pattern_and_error_resilience(monkeypatch):
    class Conn:
        def __enter__(self): return self
        def __exit__(self, *args): pass

    class Ctx:
        def __init__(self, **kwargs): pass
        def subscribe(self, codes, types): return 0, None
        def close(self): pass
        def get_option_expiration_date(self, code):
            return 0, pd.DataFrame([{"strike_time": str(DAY)}])
        def get_option_chain(self, code, start, end):
            return 0, pd.DataFrame([
                {"option_type": "CALL", "strike_price": 150.0, "code": "US.NVDA261202C150000"},
                {"option_type": "CALL", "strike_price": 155.0, "code": "US.NVDA261202C155000"},
                {"option_type": "PUT", "strike_price": 150.0, "code": "US.NVDA261202P150000"},
                {"option_type": "PUT", "strike_price": 155.0, "code": "US.NVDA261202P155000"},
            ])
        def get_market_snapshot(self, codes):
            if any("BROKEN" in c for c in codes):
                raise RuntimeError("boom")
            return 0, pd.DataFrame([
                {"code": "US.NVDA261202C150000", "ask_price": 2.40, "update_time": f"{DAY} 09:35:00"},
                {"code": "US.NVDA261202P150000", "ask_price": 2.10, "update_time": f"{DAY} 09:35:00"},
            ])

    monkeypatch.setattr(a.socket, "create_connection", lambda *args, **kwargs: Conn())
    monkeypatch.setitem(sys.modules, "futu", SimpleNamespace(
        OpenQuoteContext=Ctx, SubType=SimpleNamespace(K_1M="1m"), KLType=SimpleNamespace(K_1M="1m"), RET_OK=0
    ))
    feed = a.LiveFeed([], [])
    assert feed.straddle_price("NVDA", 150.2, DAY) == pytest.approx(4.5)
    # Missing/failing symbol returns None cleanly without raising
    feed.ctx.get_option_expiration_date = lambda code: (1, pd.DataFrame())
    assert feed.straddle_price("AMD", 100.0, DAY) is None
    feed.close()


def test_import_error_missing_judge_playbook_entry_handled_gracefully(tmp_path, monkeypatch):
    monkeypatch.setattr(a, "CARDS", tmp_path / "cards")
    v2_root = tmp_path / "v2_empty"
    v2_root.mkdir()
    monkeypatch.setenv("TOPIC_LOOP_V2_ROOT", str(v2_root))
    _write_watch(v2_root, DAY, playbooks=[
        dict(sym="NVDA", playbook="①", rule_id="M_L1_OPEN_VWAP_LEAD", side="做多", rank=1, cost_gate_atr=1.2)
    ])
    logs = []
    monkeypatch.setattr(a, "log", logs.append)
    c = a.load_card(DAY)
    e = a.Engine(c, lambda *_: True, [])
    e.step(at("09:35"), {}, {"QQQ": _rth_bars(DAY, "09:31", [500.0]), "NVDA": _rth_bars(DAY, "09:31", [150.0])})
    assert any("无法导入" in m for m in logs)
    assert e.count == 0


# ---------------------------------------------------------------------------
# (e) --replay + --minutes-dir + VIXY JSON + prev_close + cli.py wiring
# ---------------------------------------------------------------------------

def test_replay_with_minutes_dir_vixy_and_v2_watch_cli(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(a, "CARDS", tmp_path / "cards")
    monkeypatch.setattr(a, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(a, "MINUTES", tmp_path / "stale_minutes")
    v2_root = tmp_path / "v2"
    monkeypatch.setenv("TOPIC_LOOP_V2_ROOT", str(v2_root))

    # Stale 2026-10-22 vixy_1m.csv (no 2026-12-02 rows)
    res_dir = tmp_path / "data" / "research"
    res_dir.mkdir(parents=True)
    (res_dir / "vixy_1m.csv").write_text(
        "time_key,open,high,low,close,volume\n2026-10-22 16:00:00,19.0,19.0,19.0,19.0,100\n",
        encoding="utf-8",
    )

    _write_fake_v2_module(v2_root, """
def judge_playbook_entry(playbook, bars_until_now, day_ctx, cfg=None):
    c = float(bars_until_now[-1]["close"])
    if len(bars_until_now) >= 2:
        return {"state": "可以做", "entry_px": c, "stop": round(c - 1.5, 2), "reason": "站上开盘价", "rule_id": "M_L1_OPEN_VWAP_LEAD"}
    return {"state": "等确认", "entry_px": None, "stop": None, "reason": "首分钟观察", "rule_id": "M_L1_OPEN_VWAP_LEAD"}
""")

    _write_watch(v2_root, DAY, playbooks=[
        dict(sym="NVDA", playbook="①", rule_id="M_L1_OPEN_VWAP_LEAD", side="做多", rank=1, cost_gate_atr=1.2,
             card_ref={"topic_id": "T-2", "thesis": "需求延续", "falsifier": "跌破昨收"}),
        dict(sym="CRWV", playbook="⑤", rule_id="M_S5_UNDERWATER_REJECT", side="做空", rank=2, cost_gate_atr=1.3,
             card_ref={"topic_id": "", "thesis": "水下承压", "falsifier": "收回开盘"}),
    ])

    mdir = tmp_path / "custom_minutes"
    for sym, prev_c, today_cs in (
        ("QQQ", 670.0, [669.0, 668.0]),
        ("VIXY", 25.0, [25.2, 25.3]),
        ("NVDA", 155.0, [156.0, 157.0]),
    ):
        sdir = mdir / sym
        sdir.mkdir(parents=True)
        (sdir / f"{PREV_DAY}.json").write_text(json.dumps(_rth_bars(PREV_DAY, "15:58", [prev_c - 0.5, prev_c])))
        (sdir / f"{DAY}.json").write_text(json.dumps(_rth_bars(DAY, "09:31", today_cs)))

    # Keep Prices cache empty (stale 2026-10-22 or missing) so prev_close MUST come from mdir/prev_day
    class StalePrices:
        def __init__(self, use_futu): pass
        def ensure_daily(self, *args): pass
        def daily(self, sym):
            return [{"time_key": "2026-10-22", "high": 100.0, "low": 98.0, "close": 99.0}]
        def close(self): pass

    monkeypatch.setattr(a, "Prices", StalePrices)
    monkeypatch.setattr(sys, "argv", [
        "tiger_review", "alerts", "--replay", str(DAY), "--minutes-dir", str(mdir)
    ])
    cli.main()

    out = capsys.readouterr().out
    assert f"{DAY} 回放结束" in out
    assert "投研闭环·试跑 · 剧本①" in out
    jpath = v2_root / "data" / str(DAY) / "triggers_live.jsonl"
    rows = [json.loads(line) for line in jpath.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert [(r["sym"], r["kind"], r["source"]) for r in rows] == [
        ("NVDA", "等确认", "v2"),
        ("NVDA", "可以做", "v2"),
        ("CRWV", "当天没触发", "v2"),
    ]
    assert rows[1]["cost_gate"] == {"straddle": None, "gate": 1.2, "是否过门": "没取到"}


# ---------------------------------------------------------------------------
# (f) Playbook ③ Engine.pin 30m rolling window deterministic alignment test
# ---------------------------------------------------------------------------

def test_playbook3_pin_uses_30m_rolling_peak_matching_spike_backtest(tmp_path, monkeypatch):
    """v2 剧本③ 30 分钟滚动高点匹配 spike_backtest；未开启 v2 时保持 origin/main 全天高点口径。"""
    monkeypatch.setattr(a, "DATA_DIR", tmp_path / "data")
    monkeypatch.setenv("TOPIC_LOOP_V2_ROOT", str(tmp_path / "v2"))
    c_v2 = a.Card(
        DAY, dict(a.PANIC), copy.deepcopy(a.PIN),
        [dict(sym="TEST", side="Call", prev_close=100.0, pin_depth_pct=0.04, min_score=2, best_score=4,
              source="v2", playbook="③")],
        [], {"enabled": True}, ["09:30", "15:30"], "15:30", False,
        v2_only_pins={"TEST"}, v2_active=True,
    )
    priv_sent = []
    e = a.Engine(c_v2, lambda ts, txt: True, [], send_private=lambda ts, txt: priv_sent.append(txt) or True)

    # Bar 0 (09:31): spike high=120, close=110
    bars = [{"time_key": f"{DAY} 09:31:00", "open": 105.0, "high": 120.0, "low": 105.0, "close": 110.0, "volume": 1000}]
    # Bars 1..35 (09:32..10:06): flat around 110..111 (30m peak in [5:35] is 111, depth vs 109.5 is ~1.37% < 4%)
    for i in range(1, 36):
        tk = (at("09:31") + timedelta(minutes=i)).strftime("%Y-%m-%d %H:%M:%S")
        bars.append({"time_key": tk, "open": 110.0, "high": 111.0, "low": 109.5, "close": 110.0, "volume": 1000})

    # At bar 35 (10:06): 30m rolling window bars[5:35] has peak=111 (not 120!)
    e.pin(at("10:06"), c_v2.pins[0], {"TEST": bars})
    assert not priv_sent
    assert e.diagnostics["TEST"]["depth"] == pytest.approx(111.0 / 109.5 - 1.0)

    # Drop >= 4% from recent 30m peak (111 -> 105.5: 111/105.5 - 1 = 5.21% >= 4%), triggers v2 arrival!
    bars.append({"time_key": f"{DAY} 10:07:00", "open": 110.0, "high": 110.0, "low": 105.5, "close": 106.0, "volume": 1000})
    e.pin(at("10:07"), c_v2.pins[0], {"TEST": bars})
    assert len(priv_sent) == 1 and "插针了" in priv_sent[0]

    # Legacy mode (TOPIC_LOOP_V2_ROOT unset / v2_active=False): exact origin/main day-high behavior
    monkeypatch.delenv("TOPIC_LOOP_V2_ROOT", raising=False)
    c_legacy = a.Card(
        DAY, dict(a.PANIC), copy.deepcopy(a.PIN),
        [dict(sym="TEST", side="Call", prev_close=100.0, pin_depth_pct=0.04, min_score=2, best_score=4)],
        [], {"enabled": True}, ["09:30", "15:30"], "15:30", False,
    )
    legacy_sent = []
    e_leg = a.Engine(c_legacy, lambda ts, txt: legacy_sent.append(txt) or True, [])
    e_leg.pin(at("10:06"), c_legacy.pins[0], {"TEST": bars[:-1]})
    assert len(legacy_sent) == 1 and "120.00" in legacy_sent[0]
    assert e_leg.diagnostics["TEST"]["depth"] == pytest.approx(120.0 / 110.0 - 1.0)


def test_v2_only_playbook3_and_playbook7_route_to_private_dm_and_jsonl(tmp_path, monkeypatch):
    monkeypatch.setattr(a, "CARDS", tmp_path / "cards")
    monkeypatch.setattr(a, "DATA_DIR", tmp_path / "data")
    v2_root = tmp_path / "v2"
    monkeypatch.setenv("TOPIC_LOOP_V2_ROOT", str(v2_root))

    # odte has PLTR in panic_put; v2 adds AMD (③) and COIN (⑦)
    _write_odte(tmp_path / "cards", DAY, [], underlyings=["PLTR"])
    _write_watch(
        v2_root, DAY,
        playbooks=[
            dict(sym="AMD", playbook="③", rule_id="M_L3_PIN_MA20_RECLAIM", side="做多", rank=1,
                 prev_close=120.0, cost_gate_atr=1.0),
            dict(sym="COIN", playbook="⑦", rule_id="M_S7_PANIC_VWAP_BREAK", side="做空", rank=2,
                 cost_gate_atr=1.3),
        ],
        pin_names=[dict(sym="AMD", side="Call", prev_close=120.0, pin_depth_pct=0.03, min_score=2, best_score=4)],
        panic_underlyings=["COIN"],
    )

    card = a.load_card(DAY)
    card.ret5 = -0.04
    group_msgs, priv_msgs = [], []
    e = a.Engine(card, lambda ts, txt: group_msgs.append(txt) or True, [],
                 send_private=lambda ts, txt: priv_msgs.append(txt) or True)

    amd_bars = [
        {"time_key": f"{DAY} 09:31:00", "open": 120.0, "high": 126.0, "low": 120.0, "close": 125.0, "volume": 1000},
        {"time_key": f"{DAY} 09:32:00", "open": 125.0, "high": 125.0, "low": 121.0, "close": 121.5, "volume": 1000},
    ]
    q = {"VIXY": dict(last_price=103.0, prev_close_price=100.0),
         "QQQ": dict(last_price=99.0, prev_close_price=100.0, open_price=101.0)}
    e.step(at("10:00"), q, {"QQQ": _rth_bars(DAY, "09:31", [500.0, 499.0]), "AMD": amd_bars})

    assert len(group_msgs) == 1
    assert "PLTR" in group_msgs[0]
    assert "COIN" not in group_msgs[0] and "AMD" not in group_msgs[0]

    assert any(m.startswith("「投研闭环·试跑 · 剧本⑦」") and "COIN" in m and "PLTR" not in m for m in priv_msgs)
    assert any(m.startswith("「投研闭环·试跑 · 剧本③」") and "AMD 插针了" in m for m in priv_msgs)

    jpath = v2_root / "data" / str(DAY) / "triggers_live.jsonl"
    rows = [json.loads(line) for line in jpath.read_text(encoding="utf-8").splitlines() if line.strip()]
    kinds = {(r["sym"], r["kind"], r["source"]) for r in rows}
    assert ("PLTR", "恐慌确认", "作战卡") in kinds
    assert ("COIN", "恐慌确认", "v2") in kinds
    assert ("AMD", "插针了", "v2") in kinds


def test_live_close_finalizes_untriggered_symbols_without_reading_jsonl(tmp_path, monkeypatch):
    monkeypatch.setattr(a, "CARDS", tmp_path / "cards")
    monkeypatch.setattr(a, "DATA_DIR", tmp_path / "data")
    v2_root = tmp_path / "v2"
    monkeypatch.setenv("TOPIC_LOOP_V2_ROOT", str(v2_root))
    _write_watch(v2_root, DAY, playbooks=[
        dict(sym="NVDA", playbook="①", rule_id="M_L1_OPEN_VWAP_LEAD", side="做多", rank=1, cost_gate_atr=1.2)
    ])
    card = a.load_card(DAY)

    # Simulate live() encountering market close (16:00 ET) immediately
    class FakeDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 2, 16, 0, tzinfo=a.ET)

    monkeypatch.setattr(a, "datetime", FakeDatetime)
    a.live(card, [], dry=True, once=False)

    jpath = v2_root / "data" / str(DAY) / "triggers_live.jsonl"
    rows = [json.loads(line) for line in jpath.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(rows) == 1
    assert rows[0]["sym"] == "NVDA" and rows[0]["kind"] == "当天没触发" and rows[0]["source"] == "v2"

    # Also verify alerts.py never reads triggers_live.jsonl (source inspection)
    src = Path(a.__file__).read_text(encoding="utf-8")
    for line in src.splitlines():
        if "triggers_live.jsonl" in line:
            assert "read" not in line and '"r"' not in line


_REAL_V2_ROOT = Path.home() / "Codes" / "research" / "topic-loop-mvp" / "v2"


@pytest.mark.skipif(not (_REAL_V2_ROOT / "intraday" / "micro_ranker.py").is_file(), reason="real v2 repo not present")
def test_integration_with_real_micro_ranker_judge_playbook_entry_and_pin_alignment(tmp_path, monkeypatch):
    monkeypatch.setattr(a, "CARDS", tmp_path / "cards")
    monkeypatch.setattr(a, "DATA_DIR", tmp_path / "data")
    monkeypatch.setenv("TOPIC_LOOP_V2_ROOT", str(_REAL_V2_ROOT))
    judge_fn = a._load_judge_playbook_entry()
    assert callable(judge_fn)
    # Redirect TOPIC_LOOP_V2_ROOT to tmp_path so triggers_live.jsonl writes stay isolated from real v2/data
    v2_tmp = tmp_path / "v2_isolated"
    monkeypatch.setenv("TOPIC_LOOP_V2_ROOT", str(v2_tmp))

    bars = []
    for i in range(36):
        tk = (at("09:31") + timedelta(minutes=i)).strftime("%Y-%m-%d %H:%M:%S")
        bars.append({"time_key": tk, "open": 109.5, "high": 111.0, "low": 109.5, "close": 110.0, "volume": 1000})
    bars_pin = bars + [
        {"time_key": f"{DAY} 10:07:00", "open": 110.0, "high": 110.0, "low": 105.0, "close": 106.0, "volume": 1000},
    ]
    bars_reclaim = bars_pin + [
        {"time_key": f"{DAY} 10:08:00", "open": 106.0, "high": 111.0, "low": 106.0, "close": 110.8, "volume": 1000},
    ]
    qqq_closes = [500.0] * len(bars) + [497.0, 498.0]
    qqq_bars = _rth_bars(DAY, "09:31", qqq_closes)

    _write_watch(
        v2_tmp, DAY,
        playbooks=[dict(sym="TEST", playbook="③", rule_id="M_L3_PIN_MA20_RECLAIM", side="做多", rank=1,
                        prev_close=105.0, cost_gate_atr=1.3)],
        pin_names=[dict(sym="TEST", side="Call", prev_close=105.0, pin_depth_pct=0.04, min_score=3, best_score=4, source="v2")],
    )
    c = a.load_card(DAY)
    assert c.v2_active is True
    assert "TEST" in c.v2_only_pins and c.pins[0]["source"] == "v2"

    priv_sent = []
    e = a.Engine(c, lambda ts, txt: True, [], send_private=lambda ts, txt: priv_sent.append(txt) or True)
    e.pin(at("10:06"), c.pins[0], {"TEST": bars, "QQQ": qqq_bars[:len(bars)]})
    res_pre = judge_fn("③", bars, {"prev_close": 105.0, "open": 109.5, "atr": 0.04, "qqq_bars": qqq_bars[:len(bars)], "prior_closes": []})
    assert not priv_sent and res_pre["state"] == "等确认" and res_pre["stop"] is None

    e.pin(at("10:07"), c.pins[0], {"TEST": bars_pin, "QQQ": qqq_bars[:len(bars_pin)]})
    res_arr = judge_fn("③", bars_pin, {"prev_close": 105.0, "open": 109.5, "atr": 0.04, "qqq_bars": qqq_bars[:len(bars_pin)], "prior_closes": []})
    assert len(priv_sent) == 1 and "插针了" in priv_sent[0]
    assert res_arr["state"] == "等确认" and res_arr["stop"] == pytest.approx(105.0)

    e.pin(at("10:08"), c.pins[0], {"TEST": bars_reclaim, "QQQ": qqq_bars})
    res_conf = judge_fn("③", bars_reclaim, {"prev_close": 105.0, "open": 109.5, "atr": 0.04, "qqq_bars": qqq_bars, "prior_closes": []})
    assert len(priv_sent) == 2 and "可以接了" in priv_sent[1]
    assert res_conf["state"] == "可以做" and res_conf["entry_px"] == pytest.approx(110.8) and res_conf["stop"] == pytest.approx(105.0)


def _step_pin_vs_judge(judge_fn, bars: list[dict], qqq_bars: list[dict], *,
                       prev_close: float, atr: float, prior_closes: list[float],
                       tmp_path: Path, monkeypatch) -> list[tuple[str, str, float | None, float | None]]:
    """Run Engine._pin_v2 bar-by-bar and assert 100% minute-by-minute parity with judge_pin_entry."""
    v2_tmp = tmp_path / f"v2_{len(bars)}_{prev_close}"
    monkeypatch.setattr(a, "CARDS", tmp_path / "cards_step")
    monkeypatch.setattr(a, "DATA_DIR", tmp_path / "data_step")
    monkeypatch.setenv("TOPIC_LOOP_V2_ROOT", str(v2_tmp))
    _write_watch(
        v2_tmp, DAY,
        playbooks=[dict(sym="TST", playbook="③", rule_id="M_L3_PIN_MA20_RECLAIM", side="做多", rank=1,
                        prev_close=prev_close, cost_gate_atr=1.3)],
        pin_names=[dict(sym="TST", side="Call", prev_close=prev_close, pin_depth_pct=atr, min_score=3, best_score=4, source="v2")],
    )
    card = a.load_card(DAY)
    priv_sent = []
    eng = a.Engine(card, lambda ts, txt: True, [], send_private=lambda ts, txt: priv_sent.append(txt) or True)
    opening = float(bars[0]["open"])
    timeline = []
    for k in range(len(bars)):
        prefix = bars[:k + 1]
        q_prefix = qqq_bars[:k + 1]
        bar_dt = datetime.fromisoformat(prefix[-1]["time_key"]).replace(tzinfo=a.ET)
        eng.pin(bar_dt, card.pins[0], {"TST": prefix, "QQQ": q_prefix}, prior_closes)
        res = judge_fn("③", prefix, {
            "prev_close": prev_close, "open": opening, "atr": atr,
            "qqq_bars": q_prefix, "prior_closes": prior_closes,
        })

        pin_state = eng.state["pins"].get("TST", {})
        j_path = v2_tmp / "data" / str(DAY) / "triggers_live.jsonl"
        j_rows = [json.loads(line) for line in j_path.read_text(encoding="utf-8").splitlines() if line.strip()] if j_path.is_file() else []
        kinds = [r["kind"] for r in j_rows]

        if res["state"] == "剧本破了":
            assert "跌破针底" in kinds, f"missed broke at {prefix[-1]['time_key']}"
            eng_state = "剧本破了"
            eng_entry = round(float(j_rows[kinds.index("可以接")]["price"]), 4)
            eng_stop = round(float(j_rows[kinds.index("跌破针底")]["stop"]), 4)
        elif res["state"] == "可以做":
            assert "可以接" in kinds and "跌破针底" not in kinds, f"mismatch confirm at {prefix[-1]['time_key']}"
            eng_state = "可以做"
            conf_row = j_rows[kinds.index("可以接")]
            eng_entry = round(float(conf_row["price"]), 4)
            eng_stop = round(float(conf_row["stop"]), 4)
        else:
            assert "可以接" not in kinds and "跌破针底" not in kinds
            eng_state = "等确认"
            eng_entry = None
            eng_stop = round(float(pin_state["pin_low"]), 4) if pin_state.get("armed_at") is not None else None

        assert (eng_state, eng_entry, eng_stop) == (res["state"], res["entry_px"], res["stop"]), (
            f"bar {prefix[-1]['time_key']}: engine={(eng_state, eng_entry, eng_stop)} vs judge={(res['state'], res['entry_px'], res['stop'])}"
        )
        timeline.append((prefix[-1]["time_key"][11:16], eng_state, eng_entry, eng_stop))
    return timeline


@pytest.mark.skipif(not (_REAL_V2_ROOT / "intraday" / "micro_ranker.py").is_file(), reason="real v2 repo not present")
def test_v2_playbook3_parity_across_challenger_cases_a_b_b2_c_and_qqq_boundary(tmp_path, monkeypatch):
    """验证 v2 剧本③ 与 micro_ranker.judge_pin_entry 在 Standard、Cases A/B/B2/C、QQQ 边界与跌破针底上 100% 同口径。"""
    monkeypatch.setenv("TOPIC_LOOP_V2_ROOT", str(_REAL_V2_ROOT))
    judge_fn = a._load_judge_playbook_entry()
    assert callable(judge_fn)

    def mk_series(start_hm: str, rows: list[tuple[float, float, float, float]]) -> list[dict]:
        t0 = at(start_hm)
        return [
            {
                "time_key": (t0 + timedelta(minutes=i)).strftime("%Y-%m-%d %H:%M:%S"),
                "open": o, "high": h, "low": lo, "close": c, "volume": 1000,
            }
            for i, (o, h, lo, c) in enumerate(rows)
        ]

    # 1) Standard + post-confirmation 跌破针底 (:broke)
    std_rows = [(106.6, 107.0, 106.5, 106.8)] + [(106.8, 107.2, 106.5, 107.0)] * 29 + [
        (107.0, 108.0, 106.5, 107.5),   # 10:00 peak=108.0
        (107.5, 107.5, 104.95, 105.2),  # 10:01 arm (108/104.95-1=2.91% >= 2%, score=4)
        (105.2, 107.6, 105.1, 107.2),   # 10:02 reclaim MA20 (prior=107.0) -> confirm
        (107.2, 107.2, 104.8, 105.0),   # 10:03 low <= 104.95 -> broke
    ]
    std_qqq = mk_series("09:30", [(500.0, 500.5, 499.5, 500.0)] * 31 + [(497.0, 497.5, 496.5, 497.0)] * 3)
    tl_std = _step_pin_vs_judge(judge_fn, mk_series("09:30", std_rows), std_qqq,
                                prev_close=100.0, atr=0.02, prior_closes=[107.0] * 20,
                                tmp_path=tmp_path / "std", monkeypatch=monkeypatch)
    assert tl_std[-3:] == [("10:01", "等确认", None, 104.95), ("10:02", "可以做", 107.2, 104.95), ("10:03", "剧本破了", 107.2, 104.95)]

    # 2) Case A: Lower-wick pin bar (peak/low - 1 >= 2% while peak/close - 1 < 2%), plus exact QQQ == -0.4% boundary
    case_a_rows = [(106.0, 107.2, 105.9, 107.0)] + [(107.0, 107.2, 106.8, 107.0)] * 28 + [
        (107.0, 108.0, 106.8, 107.8),   # 09:59 peak=108.0
        (107.8, 107.8, 105.0, 106.5),   # 10:00 wick low=105.0 (108/105-1=2.86%>=2%, close=106.5 -> 1.41%<2% <= MA20)
        (106.5, 107.5, 106.4, 107.4),   # 10:01 reclaim MA20 (~107.0) -> confirm at 107.4, stop=105.0
    ]
    case_a_qqq = mk_series("09:30", [(500.0, 500.5, 499.5, 500.0)] * 30 + [(498.0, 498.5, 497.5, 498.0)] * 2)  # exact -0.004
    tl_a = _step_pin_vs_judge(judge_fn, mk_series("09:30", case_a_rows), case_a_qqq,
                              prev_close=102.0, atr=0.02, prior_closes=[106.8] * 20,
                              tmp_path=tmp_path / "case_a", monkeypatch=monkeypatch)
    assert tl_a[-2:] == [("10:00", "等确认", None, 105.0), ("10:01", "可以做", 107.4, 105.0)]

    # 3) Case B & B2: Current bar prints 30m high & drops >= 1 ATR in same bar (peak window [p0:i] excludes i)
    case_b_rows = [(104.0 + i * 0.1, 104.0 + i * 0.1, 103.9 + i * 0.1, 104.0 + i * 0.1) for i in range(31)] + [
        (107.0, 110.0, 105.9, 106.0),   # 10:01 same-bar peak 110.0 + drop 105.9: [p0:i] peak is 107.0 -> 1.04% < 2% (does NOT arm)
        (106.0, 107.5, 106.0, 106.1),   # 10:02 now [p0:i] peak is 110.0, low_leg=105.9 -> arms here (close 106.1 <= MA20)
        (106.1, 107.8, 106.1, 107.6),   # 10:03 reclaim MA20 (~106.2) -> confirms at 10:03
    ]
    case_b_qqq = mk_series("09:30", [(500.0, 500.5, 499.5, 500.0)] * 31 + [(497.0, 497.5, 496.5, 497.0)] * 3)
    tl_b = _step_pin_vs_judge(judge_fn, mk_series("09:30", case_b_rows), case_b_qqq,
                              prev_close=100.0, atr=0.02, prior_closes=[107.2] * 20,
                              tmp_path=tmp_path / "case_b", monkeypatch=monkeypatch)
    assert tl_b[-3:] == [("10:01", "等确认", None, None), ("10:02", "等确认", None, 105.9), ("10:03", "可以做", 107.6, 105.9)]

    case_b2_rows = [(104.0 + i * 0.1, 104.0 + i * 0.1, 103.9 + i * 0.1, 104.0 + i * 0.1) for i in range(31)] + [
        (107.0, 110.0, 107.0, 107.2),   # 10:01 peak 110.0
        (107.2, 107.5, 107.0, 107.4),   # 10:02 arms on 110/107 - 1 = 2.80% >= 2% with stop=107.0
    ]
    tl_b2 = _step_pin_vs_judge(judge_fn, mk_series("09:30", case_b2_rows), case_b_qqq[:33],
                               prev_close=100.0, atr=0.02, prior_closes=[107.2] * 20,
                               tmp_path=tmp_path / "case_b2", monkeypatch=monkeypatch)
    assert tl_b2[-2:] == [("10:01", "等确认", None, None), ("10:02", "等确认", None, 107.0)]

    # 4) Case C: New higher peak after arming, before MA20 reclaim -> keeps armed_at & confirms on MA20 cross
    case_c_rows = [(114.0, 114.5, 113.5, 114.0)] * 24 + [(106.8, 108.0, 106.5, 107.0)] * 8 + [
        (107.0, 107.0, 105.0, 105.5),   # 10:02 arms (108/105-1 = 2.86% >= 2%, pin_low=105.0)
        (105.5, 109.05, 105.4, 109.0),  # 10:03 new higher peak 109.05 while below MA20 (~110.9) -> stays armed!
        (109.0, 113.0, 108.9, 112.5),   # 10:04 crosses above MA20 -> confirms at 112.5 with stop=105.0
    ]
    case_c_qqq = mk_series("09:30", [(500.0, 500.5, 499.5, 500.0)] * 32 + [(497.0, 497.5, 496.5, 497.0)] * 3)
    tl_c = _step_pin_vs_judge(judge_fn, mk_series("09:30", case_c_rows), case_c_qqq,
                              prev_close=110.0, atr=0.02, prior_closes=[112.0] * 20,
                              tmp_path=tmp_path / "case_c", monkeypatch=monkeypatch)
    assert tl_c[-3:] == [("10:02", "等确认", None, 105.0), ("10:03", "等确认", None, 105.0), ("10:04", "可以做", 112.5, 105.0)]


def test_legacy_pin_matches_origin_main_when_v2_unset_or_odte_target(tmp_path, monkeypatch):
    """Iron Rule 2: 未设 TOPIC_LOOP_V2_ROOT（或 odte.json 传统标的）时，Engine.pin 行为与 origin/main (63ebe5b) 一字不差。"""
    monkeypatch.delenv("TOPIC_LOOP_V2_ROOT", raising=False)
    monkeypatch.setattr(a, "CARDS", tmp_path / "cards")
    monkeypatch.setattr(a, "DATA_DIR", tmp_path / "data")
    _write_odte(tmp_path / "cards", DAY, [
        dict(sym="ODTE", side="Call", prev_close=102.0, pin_depth_pct=0.02, min_score=3, best_score=4)
    ])
    card = a.load_card(DAY)
    assert card.v2_active is False

    def mk_series(rows):
        t0 = at("09:30")
        return [
            {"time_key": (t0 + timedelta(minutes=i)).strftime("%Y-%m-%d %H:%M:%S"),
             "open": o, "high": h, "low": lo, "close": c, "volume": 1000}
            for i, (o, h, lo, c) in enumerate(rows)
        ]

    # Case A wick-only: origin/main uses peak/close - 1 (108/106.5 - 1 = 1.41% < 2%), so legacy does NOT arm
    wick_bars = mk_series([(106.0, 107.2, 105.9, 107.0)] + [(107.0, 107.2, 106.8, 107.0)] * 28 + [
        (107.0, 108.0, 106.8, 107.8),
        (107.8, 107.8, 105.0, 106.5),
    ])
    qqq_bars = mk_series([(500.0, 500.5, 499.5, 500.0)] * 30 + [(497.0, 497.5, 496.5, 497.0)])
    sent_a = []
    e_a = a.Engine(card, lambda ts, txt: sent_a.append(txt) or True, [])
    for k in range(len(wick_bars)):
        e_a.pin(datetime.fromisoformat(wick_bars[k]["time_key"]).replace(tzinfo=a.ET),
                card.pins[0], {"ODTE": wick_bars[:k + 1], "QQQ": qqq_bars[:k + 1]})
    assert not sent_a and e_a.state["pins"]["ODTE"].get("armed_at") is None

    # Case C new peak while armed: origin/main resets armed_at=None when peak identity changes
    c_bars = mk_series([(106.8, 108.0, 106.5, 107.0)] * 32 + [
        (107.0, 107.0, 105.0, 105.5),   # close 105.5 -> 108/105.5 - 1 = 2.37% >= 2% -> arms
        (105.5, 109.05, 105.4, 109.0),  # new peak 109.05 -> origin/main resets armed_at=None!
    ])
    qqq_c = mk_series([(500.0, 500.5, 499.5, 500.0)] * 32 + [(497.0, 497.5, 496.5, 497.0)] * 2)
    sent_c = []
    e_c = a.Engine(card, lambda ts, txt: sent_c.append(txt) or True, [])
    for k in range(len(c_bars)):
        e_c.pin(datetime.fromisoformat(c_bars[k]["time_key"]).replace(tzinfo=a.ET),
                card.pins[0], {"ODTE": c_bars[:k + 1], "QQQ": qqq_c[:k + 1]}, [112.0] * 20)
    assert len(sent_c) == 1 and "插针了" in sent_c[0]
    assert e_c.state["pins"]["ODTE"].get("armed_at") is None

    # Mixed mode: TOPIC_LOOP_V2_ROOT active with odte target ODTE + v2 target V2PIN:
    # ODTE stays on exact origin/main logic while V2PIN uses aligned _pin_v2!
    v2_root = tmp_path / "v2_mix"
    monkeypatch.setenv("TOPIC_LOOP_V2_ROOT", str(v2_root))
    _write_watch(
        v2_root, DAY,
        playbooks=[dict(sym="V2PIN", playbook="③", rule_id="M_L3_PIN_MA20_RECLAIM", side="做多", rank=1,
                        prev_close=103.5, cost_gate_atr=1.3)],
        pin_names=[dict(sym="V2PIN", side="Call", prev_close=103.5, pin_depth_pct=0.02, min_score=3, best_score=4, source="v2")],
    )
    mixed_card = a.load_card(DAY)
    grp_mix, prv_mix = [], []
    e_mix = a.Engine(mixed_card, lambda ts, txt: grp_mix.append(txt) or True, [],
                     send_private=lambda ts, txt: prv_mix.append(txt) or True)
    for k in range(len(wick_bars)):
        dt_k = datetime.fromisoformat(wick_bars[k]["time_key"]).replace(tzinfo=a.ET)
        e_mix.step(dt_k, {}, {"ODTE": wick_bars[:k + 1], "V2PIN": wick_bars[:k + 1], "QQQ": qqq_bars[:k + 1]})
    assert not grp_mix  # ODTE legacy ignored wick-only bar
    assert len(prv_mix) == 1 and "V2PIN 插针了" in prv_mix[0]  # V2PIN caught wick-only bar!




def test_playbook6_in_use_has_no_observe_only_tag():
    """river 2026-12-03 拍板 ⑥ 计入：status 为「在用」不再带「仅观察」标；旧的待定状态仍会标。"""
    assert a.playbook_observe_only({"playbook": "⑥", "status": "在用"}) is False
    assert a.playbook_observe_only({"playbook": "⑥", "status": "⑥待定仅观察"}) is True
    assert a.playbook_observe_only({"playbook": "①"}) is False


# ---------------------------------------------------------------------------
# 主要矛盾选票（萬里 12-14）：方向以主要矛盾为准，CRWV 这类受损侧不再被接多
# ---------------------------------------------------------------------------
def _write_mc_watch(v2_root: Path, day: date, playbooks: list[dict]) -> Path:
    path = v2_root / "data" / str(day) / "main_contradiction_watch.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"schema": "main-contradiction-watch.v1", "playbooks": playbooks},
                               ensure_ascii=False), encoding="utf-8")
    return path


def test_main_contradiction_side_overrides_v2_and_odte(tmp_path, monkeypatch):
    monkeypatch.setattr(a, "CARDS", tmp_path / "cards")
    v2_root = tmp_path / "v2"
    monkeypatch.setenv("TOPIC_LOOP_V2_ROOT", str(v2_root))
    _write_odte(tmp_path / "cards", DAY, [dict(sym="CRWV", side="Call", prev_close=40.75, pin_depth_pct=0.09),
                                          dict(sym="TSLA", side="Call", prev_close=200.0, pin_depth_pct=0.03)])
    _write_watch(v2_root, DAY, playbooks=[
        dict(sym="CRWV", playbook="③", rule_id="M_L3_PIN_MA20_RECLAIM", side="做多", rank=1, cost_gate_atr=1.3),
        dict(sym="IREN", playbook="④", rule_id="M_L4_OVERSOLD_RECLAIM", side="做多", rank=2, cost_gate_atr=1.6),
        dict(sym="MDB", playbook="⑤", rule_id="M_S5_UNDERWATER_REJECT", side="做空", rank=3, cost_gate_atr=1.3),
    ], pin_names=[dict(sym="CRWV", side="Call", pin_depth_pct=0.09)])
    mp = _write_mc_watch(v2_root, DAY, [
        dict(sym="CRWV", playbook="⑤", side="做空"),
        dict(sym="CRWV", playbook="⑥", side="做空"),
        dict(sym="IREN", playbook="⑤", side="做空"),
        dict(sym="AVGO", playbook="①", side="做多"),
        dict(sym="AVGO", playbook="⑤", side="做多"),   # 剧本和方向对不上：丢掉
        dict(sym="QQQ", playbook="①", side="做多"),    # 指数不做：丢掉
    ])
    c = a.load_card(DAY)
    pbs = [(pb["sym"], pb["playbook"], pb["side"], pb["source"]) for pb in c.v2_playbooks]
    assert pbs[:4] == [("CRWV", "⑤", "做空", "主要矛盾"), ("CRWV", "⑥", "做空", "主要矛盾"),
                       ("IREN", "⑤", "做空", "主要矛盾"), ("AVGO", "①", "做多", "主要矛盾")]
    assert ("IREN", "④", "做多", "v2") not in pbs          # v2 反方向的剧本撤掉
    assert ("MDB", "⑤", "做空", "v2") in pbs               # 主要矛盾没说的票照旧
    assert "CRWV" not in {p["sym"] for p in c.pins}         # 作战卡和 v2 的接多都撤掉
    assert "TSLA" in {p["sym"] for p in c.pins}
    assert a.watch_mtime(DAY) >= mp.stat().st_mtime


def test_main_contradiction_alone_activates_playbooks_and_labels_alert(tmp_path, monkeypatch):
    monkeypatch.setattr(a, "CARDS", tmp_path / "cards")
    v2_root = tmp_path / "v2"
    monkeypatch.setenv("TOPIC_LOOP_V2_ROOT", str(v2_root))
    _write_odte(tmp_path / "cards", DAY, [])
    _write_mc_watch(v2_root, DAY, [dict(sym="CRWV", playbook="⑤", side="做空", prev_close=40.75)])
    _write_fake_v2_module(v2_root, (
        "def judge_playbook_entry(playbook, bars, ctx, cfg=None):\n"
        "    return {'state': '可以做', 'entry_px': 42.1, 'stop': 44.9, 'reason': 'fake', 'rule_id': 'M_S5_UNDERWATER_REJECT'}\n"
    ))
    for name in list(sys.modules):
        if name == "intraday" or name.startswith("intraday."):
            sys.modules.pop(name, None)
    c = a.load_card(DAY)
    assert [(pb["sym"], pb["playbook"]) for pb in c.v2_playbooks] == [("CRWV", "⑤")]
    priv = []
    e = a.Engine(c, lambda ts, txt: True, [], send_private=lambda ts, txt: priv.append(txt) or True)
    e.run_playbooks(at("10:05"), {"CRWV": {"last_price": 42.1}}, {"CRWV": _rth_bars(DAY, "09:30", [43.0, 44.5, 42.1])})
    e.flush(at("10:05")) if hasattr(e, "flush") else None
    sent = "\n".join(priv) + json.dumps(e.state, ensure_ascii=False, default=str)
    assert "「主要矛盾选票 · 剧本⑤」 CRWV 可以做（做空）" in sent


# ---------------------------------------------------------------------------
# 主要矛盾选票「到位」（萬里 12-15）：方向由主要矛盾定，受损侧反抽到压力位受阻做空，受益侧回踩支撑企稳做多
# ---------------------------------------------------------------------------
def _states(pb: dict, bars: list[dict]) -> list[tuple[str, str]]:
    out, seen = [], ""
    for i in range(1, len(bars) + 1):
        r = a.judge_level_entry(pb, bars[:i], {"qqq_bars": []})
        if r["state"] and r["state"] != seen:
            seen = r["state"]
            out.append((bars[i - 1]["time_key"][11:16], seen))
    return out


def test_level_short_touch_reject_then_stop():
    pb = {"sym": "CRWV", "side": "做空", "zone": [42.5, 46.1]}
    closes = [40.5, 41.0, 42.0, 43.0, 44.0, 44.5, 44.0, 43.5, 43.0, 42.5, 42.0, 41.5]
    bars = _rth_bars(DAY, "09:30", closes)
    assert _states(pb, bars) == [("09:32", "等确认"), ("09:40", "可以做")]
    r = a.judge_level_entry(pb, bars, {"qqq_bars": []})
    assert r["entry_px"] == 42.0 and r["stop"] == round(45.0 * 1.002, 2)
    up = _rth_bars(DAY, "09:42", [43.0, 44.0, 45.0])
    r = a.judge_level_entry(pb, bars + up, {"qqq_bars": []})
    assert r["state"] == "剧本破了" and "碰到止损" in r["reason"]


def test_level_short_zone_taken_out_and_long_mirror():
    pb = {"sym": "X", "side": "做空", "zone": [41.0, 41.6]}
    bars = _rth_bars(DAY, "09:30", [40.5, 41.0, 42.0, 42.2, 42.4, 42.6, 42.8, 40.0])
    assert _states(pb, bars) == [("09:30", "等确认"), ("09:36", "剧本破了")]
    pb = {"sym": "AVGO", "side": "做多", "zone": [336.0, 340.0]}
    bars = _rth_bars(DAY, "09:30", [346.0, 343.0, 340.0, 338.0, 337.0, 338.0, 339.0, 341.0, 343.0])
    st = _states(pb, bars)
    assert st[0] == ("09:32", "等确认") and st[1][1] == "可以做"
    r = a.judge_level_entry(pb, bars, {"qqq_bars": []})
    assert r["stop"] == round(336.5 * (1 - 0.002), 2) and r["entry_px"] > 340.0


def test_level_late_entry_blocked_and_bad_zone_dropped(tmp_path, monkeypatch):
    pb = {"sym": "X", "side": "做空", "zone": [42.5, 46.1]}
    bars = _rth_bars(DAY, "14:55", [41.0, 43.0, 44.0, 44.0, 43.0, 42.5, 42.0, 41.5, 41.0])
    assert _states(pb, bars) == [("14:56", "等确认")]   # 15:00 后跌回来也不再给「可以做」
    monkeypatch.setattr(a, "CARDS", tmp_path / "cards")
    v2_root = tmp_path / "v2"
    monkeypatch.setenv("TOPIC_LOOP_V2_ROOT", str(v2_root))
    _write_odte(tmp_path / "cards", DAY, [])
    _write_mc_watch(v2_root, DAY, [
        dict(sym="CRWV", playbook="位", side="做空"),                       # 没价位区：丢
        dict(sym="IREN", playbook="位", side="做空", zone=[13.9, 12.2]),    # 上下沿反了：丢
        dict(sym="AVGO", playbook="位", side="做多", zone=[336.0, 340.0]),
    ])
    assert [(pb["sym"], pb["playbook"]) for pb in a.load_card(DAY).v2_playbooks] == [("AVGO", "位")]


def test_level_alert_runs_without_v2_judge_and_labels(tmp_path, monkeypatch):
    monkeypatch.setattr(a, "CARDS", tmp_path / "cards")
    v2_root = tmp_path / "v2"
    monkeypatch.setenv("TOPIC_LOOP_V2_ROOT", str(v2_root))
    monkeypatch.setattr(a, "_load_judge_playbook_entry", lambda: (_ for _ in ()).throw(AssertionError("不该加载 v2 判定")))
    _write_odte(tmp_path / "cards", DAY, [])
    _write_mc_watch(v2_root, DAY, [dict(sym="CRWV", playbook="位", side="做空", zone=[42.5, 46.1],
                                        level_note="周五开盘与最高", mood="散户在抄底",
                                        card_ref={"thesis": "AI 基建按谁出钱重新定价"})])
    c = a.load_card(DAY)
    priv = []
    e = a.Engine(c, lambda ts, txt: True, [], send_private=lambda ts, txt: priv.append(txt) or True)
    closes = [40.5, 41.0, 42.0, 43.0, 44.0, 44.5, 44.0, 43.5, 43.0, 42.5, 42.0]
    bars = _rth_bars(DAY, "09:30", closes)
    for i in range(3, len(bars) + 1):
        e.run_playbooks(at(bars[i - 1]["time_key"][11:16]), {"CRWV": {"last_price": closes[i - 1]}}, {"CRWV": bars[:i]})
    text = "\n".join(priv)
    assert "「主要矛盾选票 · 反抽到压力位」 CRWV 等确认（做空）" in text
    assert "「主要矛盾选票 · 反抽到压力位」 CRWV 可以做（做空）" in text
    assert "方向：AI 基建按谁出钱重新定价（受损侧）" in text and "情绪：散户在抄底" in text
    assert "周五开盘与最高" in text and "跨式成本门" not in text


# ---------------------------------------------------------------------------
# 验证节点开关（萬里 12-16「接上」）：早上写的「如果 ORCL 站稳 105.5 → 空单全停」，盘中走到就停
# ---------------------------------------------------------------------------
def _run_switch_day(tmp_path, monkeypatch, switches):
    monkeypatch.setattr(a, "CARDS", tmp_path / "cards")
    v2_root = tmp_path / "v2"
    monkeypatch.setenv("TOPIC_LOOP_V2_ROOT", str(v2_root))
    monkeypatch.setattr(a, "_load_judge_playbook_entry", lambda: (_ for _ in ()).throw(AssertionError("不该加载 v2 判定")))
    _write_odte(tmp_path / "cards", DAY, [])
    path = _write_mc_watch(v2_root, DAY, [
        dict(sym="CRWV", playbook="位", side="做空", zone=[42.5, 46.1]),
        dict(sym="NVDA", playbook="位", side="做空", zone=[127.0, 129.0]),
        dict(sym="AVGO", playbook="位", side="做多", zone=[336.0, 340.0]),
    ])
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw["switches"] = switches
    path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
    c = a.load_card(DAY)
    grp, priv = [], []
    e = a.Engine(c, lambda ts, txt: grp.append(txt) or True, [], send_private=lambda ts, txt: priv.append(txt) or True)
    series = {
        "CRWV": _rth_bars(DAY, "09:30", [40.5, 41.0, 42.0, 43.0, 44.0, 44.5, 44.0, 43.5, 43.0, 42.5, 42.0, 41.5]
                          + [41.5] * 8 + [43.0, 44.0, 45.0, 46.0]),
        "ORCL": _rth_bars(DAY, "09:30", [104.0] * 12 + [106.0] * 12),
        "NVDA": _rth_bars(DAY, "09:30", [124.0] * 18 + [127.0, 128.0, 123.0, 123.0, 123.0, 123.0]),
        "AVGO": _rth_bars(DAY, "09:30", [346.0] * 24),
        "QQQ": _rth_bars(DAY, "09:30", [600.0] * 24),
    }
    for k in range(24):
        hm = series["QQQ"][k]["time_key"][11:16]
        bars = {s: [b for b in v[:k + 1] if b["time_key"][11:16] <= hm] for s, v in series.items()}
        if "ORCL" not in c.v2_k1m_syms:
            bars.pop("ORCL")
        e.step(at(hm), {}, bars)
    return c, e, grp, priv


def test_mc_switch_halts_new_entries_keeps_entered_stop(tmp_path, monkeypatch):
    c, e, grp, priv = _run_switch_day(tmp_path, monkeypatch, [
        {"sym": "ORCL", "dir": "站上", "level": 105.5, "stop_side": "做空", "note": "市场认收入，空单全停"},
        {"sym": "ORCL", "dir": "往上", "level": 105.5, "stop_side": "做空"},      # 方向写错：丢
        {"sym": "MU", "dir": "跌破", "level": 700, "stop_side": "空单"},          # 停哪边写错：丢
        {"sym": "MU", "dir": "跌破", "stop_side": "做多"},                        # 没价位：丢
    ])
    assert [(s["sym"], s["dir"], s["level"], s["stop_side"]) for s in c.mc_switches] == [("ORCL", "站上", 105.5, "做空")]
    assert "ORCL" in c.v2_k1m_syms                       # 开关要看的票自动订阅
    text = "\n".join(priv)
    head = "「主要矛盾选票 · 验证节点」 ORCL 站稳 105.50 上方：做空的新进场停了"
    assert head in text and "（NVDA）" in text and "已经进场的 CRWV 照旧按止损报" in text
    assert "09:42–09:46 连续 5 根" in text and "市场认收入，空单全停" in text
    assert sum(head in g for g in grp) == 0               # 萬里 12-28：盯盘单信号先不发群，只发私聊
    assert "NVDA 等确认" not in text and "NVDA 可以做" not in text
    assert "CRWV 可以做（做空）" in text and "CRWV 剧本破了" in text   # 已进场的照旧盯到止损
    assert e.state["mc_switches"]["ORCL:站上:105.5"]["hit_at"] == "09:46"
    rows = [json.loads(x) for x in (tmp_path / "v2" / "data" / str(DAY) / "triggers_live.jsonl").read_text().splitlines()]
    sw_rows = [r for r in rows if r["rule_id"] == "MC_SWITCH"]
    assert len(sw_rows) == 1 and sw_rows[0]["card_ref"]["halted"] == ["NVDA"]
    # 开关打开（TIGER_WATCH_SIGNALS_TO_GROUP=1）：群里也说一次
    monkeypatch.setattr(a, "WATCH_SIGNALS_TO_GROUP", True)
    _, _, grp_on, _ = _run_switch_day(tmp_path / "on", monkeypatch, [
        {"sym": "ORCL", "dir": "站上", "level": 105.5, "stop_side": "做空", "note": "市场认收入，空单全停"}])
    assert sum(head in g for g in grp_on) == 1


def test_mc_switch_absent_or_not_reached_changes_nothing(tmp_path, monkeypatch):
    _, _, _, priv = _run_switch_day(tmp_path, monkeypatch, [])
    assert "NVDA 可以做（做空）" in "\n".join(priv)          # 没开关：照常提醒
    _, e, _, priv = _run_switch_day(tmp_path / "b", monkeypatch, [
        {"sym": "ORCL", "dir": "站上", "level": 107, "stop_side": "做空"}])
    text = "\n".join(priv)
    assert "验证节点" not in text and "NVDA 可以做（做空）" in text and not e.state.get("mc_switches")
