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

def test_playbook3_pin_uses_30m_rolling_peak_matching_spike_backtest():
    """早盘 09:31 曾拉到 120，30 分钟后回落到 110 附近再温和波动时，不应拿 09:31 的全天高点算假插针。"""
    c = a.Card(DAY, dict(a.PANIC), copy.deepcopy(a.PIN),
               [dict(sym="TEST", side="Call", prev_close=100.0, pin_depth_pct=0.04, min_score=2, best_score=4)],
               [], {"enabled": True}, ["09:30", "15:30"], "15:30", False)
    sent = []
    e = a.Engine(c, lambda ts, txt: sent.append(txt) or True, [])

    # Bar 0 (09:31): spike high=120, close=110 (not enough score/window yet or stays flat afterward)
    bars = [{"time_key": f"{DAY} 09:31:00", "open": 105.0, "high": 120.0, "low": 105.0, "close": 110.0, "volume": 1000}]
    # Bars 1..35 (09:32..10:06): flat around 110..111 (30m peak after 10:02 is 111, depth vs 110 is ~0.9% < 4%)
    for i in range(1, 36):
        tk = (at("09:31") + timedelta(minutes=i)).strftime("%Y-%m-%d %H:%M:%S")
        bars.append({"time_key": tk, "open": 110.0, "high": 111.0, "low": 109.5, "close": 110.0, "volume": 1000})

    # Only run Engine.pin at bar 35 (09:31 + 35m = 10:06): 30m rolling window is bars[5:36], peak=111 (not 120!)
    e.pin(at("10:06"), c.pins[0], {"TEST": bars})
    assert not sent
    assert e.diagnostics["TEST"]["depth"] == pytest.approx(111.0 / 110.0 - 1.0)

    # Now drop >= 4% from the recent 30m peak (111 -> 106: 111/106 - 1 = 4.72% >= 4%), triggers arrival!
    bars.append({"time_key": f"{DAY} 10:07:00", "open": 110.0, "high": 110.0, "low": 105.5, "close": 106.0, "volume": 1000})
    e.pin(at("10:07"), c.pins[0], {"TEST": bars})
    assert len(sent) == 1 and "插针了" in sent[0]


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
    # Mirror real micro_ranker into tmp v2_root (or point TOPIC_LOOP_V2_ROOT to real v2 while isolating watch/jsonl? Keep real v2 untouched!)
    # Instead, set TOPIC_LOOP_V2_ROOT to real v2 ONLY for import check, or call _load_judge_playbook_entry directly!
    monkeypatch.setenv("TOPIC_LOOP_V2_ROOT", str(_REAL_V2_ROOT))
    judge_fn = a._load_judge_playbook_entry()
    assert callable(judge_fn)

    # Identical 1m bar stream (valid OHLC, no pin during 09:31..10:06): compare Engine.pin (③) vs micro_ranker.judge_playbook_entry("③", ...)
    bars = []
    for i in range(36):
        tk = (at("09:31") + timedelta(minutes=i)).strftime("%Y-%m-%d %H:%M:%S")
        bars.append({"time_key": tk, "open": 109.5, "high": 111.0, "low": 109.5, "close": 110.0, "volume": 1000})
    # Pin dip at bar 36 (10:07): close=106.0 >= open(109.5)? Wait: use open=106.0 on bar 0 so close=106.0 >= open, low=106.0 (depth 111/106-1=4.72% > 4%) -> wait: keep bars[0] low=106.0? No, then bars[0] has low=106!
    # Use prev_close=105.0, bars[0] open=109.5 (gap +4.29% >= 3%), QQQ drops -0.5% at 10:07 (qqq_leg <= -0.004 -> +1 pt) so score = gap(1)+elapsed(1)+qqq(1) = 3 >= min_score(3)!
    bars_pin = bars + [
        {"time_key": f"{DAY} 10:07:00", "open": 110.0, "high": 110.0, "low": 105.0, "close": 106.0, "volume": 1000},
    ]
    bars_reclaim = bars_pin + [
        {"time_key": f"{DAY} 10:08:00", "open": 106.0, "high": 111.0, "low": 106.0, "close": 110.8, "volume": 1000},
    ]
    qqq_closes = [500.0] * len(bars) + [497.0, 498.0]
    qqq_bars = _rth_bars(DAY, "09:31", qqq_closes)

    c = a.Card(DAY, dict(a.PANIC), copy.deepcopy(a.PIN),
               [dict(sym="TEST", side="Call", prev_close=105.0, pin_depth_pct=0.04, min_score=3, best_score=4)],
               [], {"enabled": True}, ["09:30", "15:30"], "15:30", False)
    sent = []
    e = a.Engine(c, lambda ts, txt: sent.append(txt) or True, [])
    e.pin(at("10:06"), c.pins[0], {"TEST": bars, "QQQ": qqq_bars[:len(bars)]})
    res_pre = judge_fn("③", bars, {"prev_close": 105.0, "open": 109.5, "atr": 0.04, "qqq_bars": qqq_bars[:len(bars)], "prior_closes": []})
    assert not sent and res_pre["state"] == "等确认" and res_pre["stop"] is None

    e.pin(at("10:07"), c.pins[0], {"TEST": bars_pin, "QQQ": qqq_bars[:len(bars_pin)]})
    res_arr = judge_fn("③", bars_pin, {"prev_close": 105.0, "open": 109.5, "atr": 0.04, "qqq_bars": qqq_bars[:len(bars_pin)], "prior_closes": []})
    assert len(sent) == 1 and "插针了" in sent[0]
    assert res_arr["state"] == "等确认" and res_arr["stop"] == pytest.approx(105.0)

    e.pin(at("10:08"), c.pins[0], {"TEST": bars_reclaim, "QQQ": qqq_bars})
    res_conf = judge_fn("③", bars_reclaim, {"prev_close": 105.0, "open": 109.5, "atr": 0.04, "qqq_bars": qqq_bars, "prior_closes": []})
    assert len(sent) == 2 and "可以接了" in sent[1]
    assert res_conf["state"] == "可以做" and res_conf["entry_px"] == pytest.approx(110.8) and res_conf["stop"] == pytest.approx(105.0)


