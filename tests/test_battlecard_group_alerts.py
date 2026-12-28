"""作战卡大盘开关 A/B、可下 Put 破位、以及主要矛盾选票明确信号同步发群（防刷屏）测试。"""
import json
import sys

import pytest
from datetime import date, datetime, timedelta
from pathlib import Path

from tiger_review import alerts as a

DAY = date(2026, 12, 15)


def at(hm: str) -> datetime:
    h, m = map(int, hm.split(":"))
    return datetime(DAY.year, DAY.month, DAY.day, h, m, tzinfo=a.ET)


def _bar(hm: str, o: float, h: float, l: float, c: float, v: float = 1000.0) -> dict:
    return {"time_key": f"{DAY} {hm}:00", "open": o, "high": h, "low": l, "close": c, "volume": v}


def _bars_from(start_hm: str, rows: list[tuple[float, float, float, float, float]]) -> list[dict]:
    t = at(start_hm)
    out = []
    for i, (o, h, l, c, v) in enumerate(rows):
        cur = t + timedelta(minutes=i)
        out.append(_bar(cur.strftime("%H:%M"), o, h, l, c, v))
    return out


def _write_odte(root: Path, scripts: dict | None = None, attack: list[dict] | None = None) -> Path:
    d = root / str(DAY)
    d.mkdir(parents=True, exist_ok=True)
    doc = {
        "intraday_alerts": {
            "schema": "odte-intraday-alerts.v1",
            "panic_put": {"premarket": {"enabled": None}, "underlyings": []},
            "pin_catch": {"names": []},
            "session": {"main_window": ["09:30", "10:30"], "flat_by": "15:30"},
        },
        "scripts": scripts or {},
        "attack": attack or [],
    }
    p = d / "odte.json"
    p.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    return p


def _write_mc_watch(v2_root: Path, playbooks: list[dict]) -> Path:
    d = v2_root / "data" / str(DAY)
    d.mkdir(parents=True, exist_ok=True)
    p = d / "main_contradiction_watch.json"
    p.write_text(json.dumps({"schema": "main-contradiction-watch.v1", "playbooks": playbooks}, ensure_ascii=False), encoding="utf-8")
    return p


def test_market_scripts_require_two_consecutive_closes_and_fire_once_to_group(tmp_path, monkeypatch):
    monkeypatch.setattr(a, "MARKET_SWITCH", True)   # 12-28 起默认关，这里测打开时的老行为
    monkeypatch.setattr(a, "CARDS", tmp_path / "cards")
    monkeypatch.delenv("TOPIC_LOOP_V2_ROOT", raising=False)
    _write_odte(tmp_path / "cards", scripts={
        "a": {"name": "站上昨开", "level": 641.58, "dir": "站上", "by": "15:00", "side": "Call"},
        "b": {"name": "跌破三日低", "level": 631.66, "dir": "跌破", "by": "15:00", "side": "Put"},
    })
    c = a.load_card(DAY)
    assert set(c.market_scripts) == {"a", "b"}
    group, priv = [], []
    e = a.Engine(c, lambda ts, txt: group.append(txt) or True, [], send_private=lambda ts, txt: priv.append(txt) or True)

    # Single-bar dip below 631.66 then bounce -> MUST NOT trigger
    qqq = [
        _bar("10:10", 633.0, 633.5, 632.5, 632.8),
        _bar("10:11", 632.8, 632.9, 631.4, 631.50),  # 1st close below
        _bar("10:12", 631.5, 632.2, 631.5, 632.00),  # bounced back -> streak reset
    ]
    for i in range(1, len(qqq) + 1):
        e.step(at(qqq[i - 1]["time_key"][11:16]), {}, {"QQQ": qqq[:i]})
    assert not group and not priv

    # Two consecutive closes below 631.66 -> triggers ONCE to group
    qqq += [
        _bar("10:14", 632.0, 632.1, 631.3, 631.57),
        _bar("10:15", 631.5, 631.6, 631.2, 631.46),
        _bar("10:16", 631.4, 631.5, 630.6, 631.10),
    ]
    for i in range(4, len(qqq) + 1):
        e.step(at(qqq[i - 1]["time_key"][11:16]), {}, {"QQQ": qqq[:i]})
    assert len(group) == 1 and not priv
    assert "「作战卡 · 大盘开关 B」 QQQ 跌破 631.66（偏空开关触发）" in group[0]
    assert "不开指数仓" in group[0]


def test_market_scripts_hold_and_cap_trigger_once_at_by(tmp_path, monkeypatch):
    monkeypatch.setattr(a, "MARKET_SWITCH", True)   # 12-28 起默认关，这里测打开时的老行为
    monkeypatch.setattr(a, "CARDS", tmp_path / "cards")
    monkeypatch.delenv("TOPIC_LOOP_V2_ROOT", raising=False)
    _write_odte(tmp_path / "cards", scripts={
        "a": {"name": "低开压住", "level": 650.0, "dir": "压住", "by": "10:30", "side": "Put"},
    })
    c = a.load_card(DAY)
    group = []
    e = a.Engine(c, lambda ts, txt: group.append(txt) or True, [])
    bars = [_bar("09:31", 648, 649, 647, 648.5), _bar("10:29", 648, 649, 647, 649.0)]
    e.step(at("10:29"), {}, {"QQQ": bars})
    assert not group  # before 10:30 cutoff
    bars.append(_bar("10:30", 649, 649.5, 648, 648.8))
    e.step(at("10:30"), {}, {"QQQ": bars})
    assert len(group) == 1 and "压住 650.00" in group[0]


def test_attack_put_triggers_on_volume_breakdown_blocks_on_call_switch_and_stops_on_wrong_level(tmp_path, monkeypatch):
    monkeypatch.setattr(a, "MARKET_SWITCH", True)   # 12-28 起默认关，这里测打开时的老行为
    monkeypatch.setattr(a, "CARDS", tmp_path / "cards")
    monkeypatch.delenv("TOPIC_LOOP_V2_ROOT", raising=False)
    _write_odte(
        tmp_path / "cards",
        scripts={"a": {"name": "站上昨开", "level": 641.58, "dir": "站上", "by": "15:00", "side": "Call"}},
        attack=[{
            "sym": "NVDA", "side": "Put", "state": "可下",
            "entry_level": 123.54, "wrong_level": 124.75, "prev_close": 123.62, "expiry": "2026-12-16",
        }],
    )
    c = a.load_card(DAY)
    assert [p["sym"] for p in c.attack_puts] == ["NVDA"]
    group, priv = [], []
    e = a.Engine(c, lambda ts, txt: group.append(txt) or True, [], send_private=lambda ts, txt: priv.append(txt) or True)

    # Low-open below 123.54, bounce to retest VWAP/MA20, low-volume dip (no trigger), then 3x-volume breakdown -> triggers ONCE
    nvda = _bars_from("09:31", [
        (123.18, 123.56, 122.02, 122.34, 4000),  # 09:31 open chop (ignored < 09:35)
        (122.36, 123.10, 122.30, 122.88, 1000),  # 09:32
        (122.90, 123.30, 122.60, 123.15, 1000),  # 09:33 bounce above VWAP/MA20
        (123.15, 123.40, 122.70, 122.80, 900),   # 09:34 rejected below 123.54
        (122.80, 122.85, 122.40, 122.50, 900),   # 09:35 still above prev_low 122.02
        (122.50, 122.60, 121.95, 121.98, 950),   # 09:36 weak volume (<1.2x median 950) -> MUST NOT trigger
        (121.98, 122.10, 121.40, 121.50, 2800),  # 09:37 volume surge (2.9x) + new low below VWAP/MA20/123.54 -> TRIGGER!
        (121.50, 121.60, 120.80, 120.90, 2500),  # 09:38 follow-through -> NO duplicate
        (121.00, 124.90, 121.00, 124.80, 2000),  # 09:39 reclaim wrong_level 124.75 -> stop-loss alert ONCE
        (124.80, 125.10, 124.70, 125.00, 1500),  # 09:40 stay above -> NO duplicate stop alert
    ])
    qqq = [_bar(b["time_key"][11:16], 636, 636.5, 634, 634.5, 1000) for b in nvda]
    for i in range(1, len(nvda) + 1):
        hm = nvda[i - 1]["time_key"][11:16]
        e.step(at(hm), {}, {"NVDA": nvda[:i], "QQQ": qqq[:i]})
    assert not priv
    assert len(group) == 2
    assert "「作战卡 · 买 Put」 NVDA 可以做（做空）" in group[0]
    assert "09:37" in group[0] and "124.75" in group[0]
    assert "「作战卡 · 买 Put 认错」 NVDA 站回 124.75：止损离场" in group[1]

    # Verify Call switch A blocks attack_put when triggered first
    e2 = a.Engine(c, lambda ts, txt: group.append(txt) or True, [])
    group.clear()
    qqq_bull = [_bar(b["time_key"][11:16], 641.0, 642.5, 641.0, 642.0, 1000) for b in nvda]
    for i in range(1, 8):
        hm = nvda[i - 1]["time_key"][11:16]
        e2.step(at(hm), {}, {"NVDA": nvda[:i], "QQQ": qqq_bull[:i]})
    assert len(group) == 1 and "大盘开关 A" in group[0]  # Only Call switch fired; NVDA Put blocked!


@pytest.mark.parametrize("to_group", [True, False])
def test_main_contradiction_group_sync_no_spam_and_dedups_with_attack_put(tmp_path, monkeypatch, to_group):
    # 萬里 12-28：盯盘单信号先不发群（开关默认关）；打开时照 12-16 的规矩发。两种都测。
    monkeypatch.setattr(a, "WATCH_SIGNALS_TO_GROUP", to_group)
    monkeypatch.setattr(a, "CARDS", tmp_path / "cards")
    v2_root = tmp_path / "v2"
    monkeypatch.setenv("TOPIC_LOOP_V2_ROOT", str(v2_root))
    _write_odte(tmp_path / "cards", attack=[{
        "sym": "NVDA", "side": "Put", "state": "可下",
        "entry_level": 123.54, "wrong_level": 124.75, "expiry": "2026-12-16",
    }])
    _write_mc_watch(v2_root, [
        {"sym": "CRWV", "playbook": "位", "side": "做空", "zone": [42.5, 46.1], "prev_close": 41.0},
        {"sym": "ORCL", "playbook": "位", "side": "做空", "zone": [103.5, 105.5], "prev_close": 98.6},
        {"sym": "NVDA", "playbook": "⑤", "side": "做空", "prev_close": 123.62, "cost_gate_atr": 1.3},
    ])
    # Fake v2 module for NVDA ⑤ -> returns 可以做
    intraday = v2_root / "intraday"
    intraday.mkdir(parents=True, exist_ok=True)
    (intraday / "__init__.py").write_text("", encoding="utf-8")
    (intraday / "micro_ranker.py").write_text(
        "def judge_playbook_entry(pb, bars, ctx, cfg=None):\n"
        "    return {'state': '可以做', 'entry_px': float(bars[-1]['close']), 'stop': 123.82, 'reason': 'fake', 'rule_id': 'M_S5'}\n",
        encoding="utf-8",
    )
    for name in list(sys.modules):
        if name == "intraday" or name.startswith("intraday."):
            sys.modules.pop(name, None)

    c = a.load_card(DAY)
    group, priv = [], []
    e = a.Engine(c, lambda ts, txt: group.append(txt) or True, [], send_private=lambda ts, txt: priv.append(txt) or True)

    # 1) CRWV: 等确认 (private only) -> 可以做 (group + private) -> 碰止损 (group + private)
    crwv_closes = [40.5, 41.0, 42.0, 43.0, 44.0, 44.5, 44.0, 43.5, 43.0, 42.5, 42.0, 43.0, 44.0, 45.2]
    crwv = [_bar(f"09:{31 + i:02d}", px, px + 0.2, px - 0.2, px, 1000) for i, px in enumerate(crwv_closes)]
    # 2) ORCL: 等确认 -> 连续5根站上压力区直接破了（从未进场）-> NEVER sent to group!
    orcl_closes = [102.0, 104.0, 106.0, 106.2, 106.4, 106.6, 106.8, 107.0]
    orcl = [_bar(f"09:{31 + i:02d}", px, px + 0.2, px - 0.2, px, 1000) for i, px in enumerate(orcl_closes)]
    # 3) NVDA: triggers battlecard attack_put AND mc playbook ⑤ on same tick -> group gets ONLY battlecard message (no double ping!)
    nvda = _bars_from("09:31", [
        (123.18, 123.56, 122.02, 122.34, 4000),
        (122.36, 123.10, 122.30, 122.88, 1000),
        (122.90, 123.30, 122.60, 123.15, 1000),
        (123.15, 123.40, 122.70, 122.80, 900),
        (122.80, 122.85, 122.40, 122.50, 900),
        (122.50, 122.60, 121.40, 121.50, 2800),
    ])

    for i in range(1, len(crwv) + 1):
        hm = crwv[i - 1]["time_key"][11:16]
        bars = {"CRWV": crwv[:i], "QQQ": [_bar(hm, 635, 635, 634, 634.5)]}
        if i <= len(orcl):
            bars["ORCL"] = orcl[:i]
        e.step(at(hm), {"CRWV": {"last_price": crwv[i - 1]["close"]}}, bars)

    # Check CRWV + ORCL group discipline
    assert any("CRWV 等确认" in m for m in priv)
    assert not any("等确认" in m for m in group)
    assert not any("ORCL" in m for m in group)  # ORCL never entered -> pre-entry invalidation stays out of group
    crwv_group = [m for m in group if "CRWV" in m]
    if to_group:
        assert len(crwv_group) == 2
        assert "CRWV 可以做（做空）" in crwv_group[0]
        assert "CRWV 剧本破了" in crwv_group[1] and "碰到止损" in crwv_group[1]
    else:
        assert not group                                   # 关着：群里一条盯盘单信号都没有
        assert any("CRWV 可以做（做空）" in m for m in priv)   # 私聊照发
        assert any("CRWV 剧本破了" in m and "碰到止损" in m for m in priv)

    # Now step NVDA through 09:36 where attack_put triggers at same time as mc ⑤
    group.clear()
    e.step(at("09:36"), {"NVDA": {"last_price": 121.50}}, {"NVDA": nvda, "QQQ": [_bar("09:36", 635, 635, 634, 634.5)]})
    nvda_group = [m for m in group if "NVDA" in m]
    assert len(nvda_group) == 1
    assert "「作战卡 · 买 Put」 NVDA 可以做（做空）" in nvda_group[0]


def test_real_2026_12_15_frozen_replay_clean_signal_count(monkeypatch):
    """用 2026-12-15 真实留底分钟线回放：验证 NVDA 10:11 买 Put 与 QQQ 10:15 开关 B 精准触发且不刷屏。"""
    frozen = Path("/Users/chentaotao/Codes/reports/盘前作战卡/2026-12-15/frozen")
    if not (frozen / "odte.json").exists() or not (frozen / "under_1m.json").exists():
        return
    monkeypatch.setattr(a, "MARKET_SWITCH", True)
    c = a.load_card(DAY, source=frozen / "odte.json")
    under = json.loads((frozen / "under_1m.json").read_text(encoding="utf-8"))
    nvda = a.rth(under["US.NVDA"], DAY)
    qqq = a.rth(under["US.QQQ"], DAY)
    by_tk = {}
    for sym, rows in (("NVDA", nvda), ("QQQ", qqq)):
        for r in rows:
            by_tk.setdefault(r["time_key"], {})[sym] = r
    seen = {"NVDA": [], "QQQ": []}
    group = []
    e = a.Engine(c, lambda ts, txt: group.append((ts.strftime("%H:%M"), txt)) or True, [])
    for tk, chunk in sorted(by_tk.items()):
        for sym, r in chunk.items():
            seen[sym].append(r)
        ts = datetime.fromisoformat(tk).replace(tzinfo=a.ET) + timedelta(minutes=1)
        e.check_market_scripts(ts, seen)
        e.check_attack_puts(ts, seen)
    assert len(group) == 2
    assert group[0][0] == "10:12" and "「作战卡 · 买 Put」 NVDA 可以做（做空）" in group[0][1]
    assert group[1][0] == "10:16" and "「作战卡 · 大盘开关 B」 QQQ 跌破 631.66（偏空开关触发）" in group[1][1]


def test_market_switch_off_by_default_neither_alerts_nor_blocks_puts(tmp_path, monkeypatch):
    """萬里 12-28：大盘只当背景。卡上就算写了大盘开关，也不发群、不拦个股买 Put。"""
    assert a.MARKET_SWITCH is False
    monkeypatch.setattr(a, "CARDS", tmp_path / "cards")
    monkeypatch.delenv("TOPIC_LOOP_V2_ROOT", raising=False)
    _write_odte(
        tmp_path / "cards",
        scripts={"a": {"name": "站上昨开", "level": 641.58, "dir": "站上", "by": "15:00", "side": "Call"}},
        attack=[{"sym": "NVDA", "side": "Put", "state": "可下", "entry_level": 123.54, "wrong_level": 124.75,
                 "prev_close": 123.62, "expiry": "2026-12-16"}],
    )
    c = a.load_card(DAY)
    assert c.market_scripts == {} and [p["sym"] for p in c.attack_puts] == ["NVDA"]
    nvda = _bars_from("09:31", [
        (123.18, 123.56, 122.02, 122.34, 4000), (122.36, 123.10, 122.30, 122.88, 1000),
        (122.90, 123.30, 122.60, 123.15, 1000), (123.15, 123.40, 122.70, 122.80, 900),
        (122.80, 122.85, 122.40, 122.50, 900), (122.50, 122.60, 121.95, 121.98, 950),
        (121.98, 122.10, 121.40, 121.50, 2800),
    ])
    qqq = [_bar(b["time_key"][11:16], 641.0, 642.5, 641.0, 642.0, 1000) for b in nvda]   # QQQ 一直在开关线上方
    group = []
    e = a.Engine(c, lambda ts, txt: group.append(txt) or True, [])
    for i in range(1, len(nvda) + 1):
        e.step(at(nvda[i - 1]["time_key"][11:16]), {}, {"NVDA": nvda[:i], "QQQ": qqq[:i]})
    assert len(group) == 1 and "「作战卡 · 买 Put」 NVDA 可以做（做空）" in group[0]


def test_watch_signals_to_group_is_off_by_default():
    """萬里 12-28：群里信息太多，盯盘单信号默认不发群；要发得显式设环境变量。"""
    assert a.WATCH_SIGNALS_TO_GROUP is False
