"""盘中提醒 v0：实盘与回放共用 Engine，不下单。

规则快照来自 info-heat-card/scripts/odte_card.py 的 PANIC、PIN（2026-10-23）；
当天 intraday_alerts 字段覆盖默认值。VIXY 三个日涨幅门槛采用任务指定的代理口径。
"""
from __future__ import annotations

import csv
import importlib
import io
import json
import math
import os
import re
import socket
import statistics
import sys
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib import parse, request

from .config import DATA_DIR, ET, close_hm, default_flat_by, grab_hm, is_trading_day
from .market import Prices

MINUTES = DATA_DIR / "cache" / "futu" / "1m"
CARDS = Path.home() / "Codes" / "reports" / "盘前作战卡"
PANIC = dict(
    vixy_to_vix=0.47, trigger_vixy_30m_accel_min=0.025,
    tail_min_met=1, tail_recommended_met=2, tail_breadth_below_vwap_min=0.85,
    tail_qqq_ret5_max=-0.03, tail_gap_up_then_red=True,
)
PIN = dict(ma=20, min_score=3, best_score=4, score=[
    dict(id="above_open", points=2), dict(id="gap_up_ge", threshold=0.03, points=1),
    dict(id="minutes_after_open_ge", threshold=30, points=1),
    dict(id="qqq_same_window_drop_ge", threshold=0.004, points=1),
])
VIXY_TRIGGER, VIXY_TRIGGER_MAX, VIXY_EXCLUDE = 0.020, 0.042, 0.061
# river 2026-11-24：阶段性不做指数开仓，盘中提醒不再推送 QQQ/SPY 等指数的接多或恐慌做空开仓提示；QQQ/VIXY 仍保留作大盘天气读数。
INDEX_NO_TRADE = frozenset({"QQQ", "SPY", "IWM", "DIA", "TQQQ", "SQQQ", "SPX", "XSP", "NDX"})
# 萬里 2026-12-28：群里复杂的信息太多，盯盘单（主要矛盾选票的「可以做」「剧本破了」「验证节点」）先不发群，
# 只发私聊；群里只留作战卡自己的提醒（买 Put、接针、恐慌）。
# 要恢复发群：给盘中提醒设环境变量 TIGER_WATCH_SIGNALS_TO_GROUP=1。
WATCH_SIGNALS_TO_GROUP = os.environ.get("TIGER_WATCH_SIGNALS_TO_GROUP") == "1"
# 萬里 2026-12-28：大盘只当背景，不再管单子。作战卡大盘开关 A / B 不发群，也不再因为 QQQ 站上某价就停掉买 Put。
# 停之前的成绩（大盘账本 11-19 至 12-24）：触发 23 次，对 15 次平均 +0.63%，错 8 次平均 -1.63%，合计 -3.55%。
# 要恢复：给盘中提醒设环境变量 TIGER_MARKET_SWITCH=1，并让判断表重新写 scripts。
MARKET_SWITCH = os.environ.get("TIGER_MARKET_SWITCH") == "1"
CBOE_UA ={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) Chrome/130 Safari/537.36"}


def _http(url: str, timeout: int = 12) -> str:
    with request.urlopen(request.Request(url, headers=CBOE_UA), timeout=timeout) as r:
        return r.read().decode()


def cboe_quote(sym: str) -> tuple[float, float | None] | None:
    """Cboe 官网延迟报价（约 15 分钟）：(现价, 昨收)。富途不提供美股指数，这是免费的 VIX/VIX3M 来源。"""
    try:
        d = json.loads(_http(f"https://cdn.cboe.com/api/global/delayed_quotes/quotes/_{sym}.json")).get("data") or {}
        cur = number(d.get("current_price"))
        return (cur, number(d.get("prev_day_close"))) if cur else None
    except Exception:
        return None


def cboe_closes(sym: str, n: int = 15) -> list[tuple[str, float]]:
    """Cboe 日线 CSV 最近 n 个收盘（只有昨收，没有今天）。"""
    try:
        rows = list(csv.reader(io.StringIO(_http(f"https://cdn.cboe.com/api/global/us_indices/daily_prices/{sym}_History.csv", 20))))
        return [(r[0], float(r[4])) for r in rows[1:] if len(r) >= 5 and r[4]][-n:]
    except Exception:
        return []


def vix_stage(vix: float | None, vix3m: float | None, ratios: list[float] | None = None, delayed: bool = False) -> dict:
    """把 VIX 与三个月 VIX 的关系说成人话（口径来自 10-23 的 VIX/VIX3M 收窄检验：
    收窄未倒挂=恐慌前段、之后 5 天偏弱；一过 1（倒挂）不分加深回落都是反弹先验）。"""
    if not vix or not vix3m:
        return dict(text="恐慌指数 VIX 的数据没取到，先按盘前裁定。", inverted=None, narrowing=None)
    r = vix / vix3m
    tag = "（约 15 分钟延迟）" if delayed else "（昨收）"
    if r >= 1.0:
        return dict(text=f"VIX {vix:.1f} 已经高过三个月 VIX {vix3m:.1f}（倒挂）{tag}。按回放，倒挂之后多半是反弹，恐慌 Put 不做。",
                    inverted=True, narrowing=False, ratio=r)
    narrowing = None
    if ratios and len(ratios) >= 6:
        narrowing = (ratios[-1] - ratios[-6] >= 0.03) and ratios[-1] >= 0.92
    base = f"VIX {vix:.1f} 比三个月 VIX {vix3m:.1f} 低（比值 {r:.2f}，没倒挂）{tag}"
    if narrowing is True:
        text = base + "，而且差距最近 5 天在收窄＝恐慌前半段的样子，之后几天偏弱，是做 Put 的窗口。"
    elif narrowing is False:
        text = base + "，差距没在收窄＝还算平静，恐慌 Put 要等盘中 VIX 自己冲起来。"
    else:
        text = base + "。"
    return dict(text=text, inverted=False, narrowing=narrowing, ratio=r)


# VIX 期限结构看板（research/期权/VIX期限结构…/live/server.py，字段约定见其文件头与 README）。
# 看板搬到 Mac Studio 后，用环境变量 VIXLIVE_URL 指过去（launchd plist 的 EnvironmentVariables 里加），本机默认 localhost。
VIXLIVE = os.environ.get("VIXLIVE_URL", "http://127.0.0.1:8765/api/state")
TALK_TITLE = {"CALM": "市场平静", "RISE_A": "恐慌在升温，还没到最急的时候", "RISE_B": "恐慌到了最急的时候",
              "INV": "恐慌还在最急的区域", "MID": "恐慌在高位来回", "ROLL_A": "最急的时候过去了", "ROLL_B": "恐慌没起来就退了"}


def vixlive_state() -> dict | None:
    """优先读本机 VIX 看板的状态（同一套说法）；看板没开就返回 None，由 Cboe 兜底。"""
    try:
        d = json.loads(_http(VIXLIVE, 3))
    except Exception:
        d = {}
    if d.get("status") != "ok" or not d.get("vix") or not d.get("vix3m"):
        # 看板进程没开：读它逐分钟落盘的最后一行（10 分钟内才算数）
        tick = Path.home() / "Codes" / "reports" / "VIX盘中看板" / "ticks" / f"{datetime.now(ET).date()}.jsonl"
        try:
            last = json.loads(tick.read_text(encoding="utf-8").strip().splitlines()[-1])
            age = datetime.now(ET) - datetime.now(ET).replace(hour=int(last["t"][:2]), minute=int(last["t"][3:5]), second=0, microsecond=0)
            if not 0 <= age.total_seconds() <= 600 or not last.get("vix") or not last.get("vix3m"):
                return None
            d = dict(status="ok", vix=dict(price=last["vix"]), vix3m=dict(price=last["vix3m"]), r=last.get("r"),
                     group="MID", name="", now=last["t"])
        except Exception:
            return None
    r, g = number(d.get("r")), d.get("group")
    k = "INV" if g == "MID" and r and r >= 1 else g
    title = TALK_TITLE.get(k) or str(d.get("name") or "") or ("VIX 已高过三个月 VIX（倒挂）" if r and r >= 1 else "VIX 还低于三个月 VIX（没倒挂）")
    vix, vix3m = number(d["vix"].get("price")), number(d["vix3m"].get("price"))
    if not vix or not vix3m:
        return None
    return dict(vix=vix, vix3m=vix3m, vix_prev=number(d["vix"].get("prev")), ratio=r, inverted=bool(r and r >= 1),
                title=title, text=f"VIX 看板现在的读数：{title}（VIX {vix:.1f}，三个月 VIX {vix3m:.1f}）。",
                source="vixlive", stale=bool(d.get("v3m_stale")), asof=d.get("now"))


def fetch_vix(card: "Card") -> dict:
    """开盘前取一次：延迟报价 + 日线算收窄；取不到就退回日内卡盘前的 VIX 数字。"""
    pm = card.premarket
    live_state = vixlive_state()
    if live_state:
        return live_state
    q, q3 = cboe_quote("VIX"), cboe_quote("VIX3M")
    hist, hist3 = cboe_closes("VIX"), cboe_closes("VIX3M")
    closes3 = dict(hist3)
    ratios = [c / closes3[d] for d, c in hist if d in closes3 and closes3[d]]
    if q and q3:
        info = vix_stage(q[0], q3[0], ratios, delayed=True)
        info.update(vix=q[0], vix3m=q3[0], vix_prev=q[1] or pm.get("vix"), source="Cboe 延迟报价")
    else:
        info = vix_stage(number(pm.get("vix")), number(pm.get("vix3m")), ratios)
        info.update(vix=number(pm.get("vix")), vix3m=number(pm.get("vix3m")), vix_prev=number(pm.get("vix")), source="日内卡盘前")
    info["asof"] = datetime.now(ET).isoformat()
    return info


def log(message: str) -> None:
    path = DATA_DIR / "logs" / "alerts.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(f"{datetime.now(ET):%Y-%m-%d %H:%M:%S %Z} {message}\n")



def playbook_observe_only(pb: dict) -> bool:
    """剧本盯盘单里这一条是否仍是「仅观察」：看 status。⑥ 自 river 2026-12-03 拍板计入后，status 为「在用」就不再标。"""
    return "仅观察" in str((pb or {}).get("status") or "")

def number(value) -> float | None:
    try:
        n = float(value)
        return n if math.isfinite(n) else None
    except (TypeError, ValueError):
        return None


def pct(value: float | None) -> str:
    return f"{value:+.2%}" if value is not None else "缺数据"


def ratio(current, previous) -> float | None:
    a, b = number(current), number(previous)
    return a / b - 1 if a is not None and b is not None and b > 0 else None


def symbols_pool(minutes_dir: Path | None = None) -> list[str]:
    base = minutes_dir or MINUTES
    return sorted(p.name for p in base.iterdir() if p.is_dir() and p.name not in {"QQQ", "VIXY"}) if base.exists() else []


def _v2_root() -> Path | None:
    raw = os.environ.get("TOPIC_LOOP_V2_ROOT", "").strip()
    return Path(raw).expanduser() if raw else None


def _watch_path(day: date) -> Path | None:
    root = _v2_root()
    return (root / "data" / str(day) / "watch.json") if root is not None else None


LEVEL_CODE = "位"
MC_SIDE_CODES = {"做多": ("①", "②", "④", LEVEL_CODE), "做空": ("⑤", "⑥", LEVEL_CODE)}
LEVEL_BREAK_BARS = 5
LEVEL_STOP_PAD = 0.002
LEVEL_LAST_ENTRY = "15:00"
# 验证节点开关（萬里 12-16「接上」）：早上写的「如果 X 站稳 / 跌穿某价 → 某边全停」，
# 连续 SWITCH_BARS 根 1 分钟收在线外才算走到这一支（和「到位」作废同一口径）。
SWITCH_BARS = 5
SWITCH_DIRS = ("站上", "跌破")
SWITCH_SIDES = ("做多", "做空", "全部")


def _level_zone(pb: dict) -> tuple[float, float] | None:
    z = pb.get("zone")
    if not isinstance(z, (list, tuple)) or len(z) != 2:
        return None
    lo, hi = number(z[0]), number(z[1])
    if lo is None or hi is None or not 0 < lo < hi:
        return None
    return lo, hi


def _rth_bars(bars: list[dict]) -> list[dict]:
    return [b for b in bars if "09:30" <= str(b.get("time_key", ""))[11:16] < "16:00"]


def _running_vwap(bars: list[dict]) -> list[float]:
    pv = vol = 0.0
    out = []
    for b in bars:
        v = float(b.get("volume") or 0)
        tp = (float(b["high"]) + float(b["low"]) + float(b["close"])) / 3
        pv += tp * v
        vol += v
        out.append(pv / vol if vol > 0 else tp)
    return out


def _market_note(qqq_bars: list[dict], short: bool) -> str:
    rth = _rth_bars(qqq_bars or [])
    if not rth:
        return "大盘：QQQ 分钟线没取到。"
    vw = _running_vwap(rth)[-1]
    c = float(rth[-1]["close"])
    gap = (c - vw) / vw
    where = "上" if gap >= 0 else "下"
    good = (gap < 0) if short else (gap >= 0)
    return f"大盘：QQQ {c:.2f} 在均价线{where} {abs(gap):.1%}（{'顺风' if good else '逆风，自己掂量'}）。"


def judge_level_entry(pb: dict, bars: list[dict], ctx: dict) -> dict:
    """主要矛盾选票「到位」（萬里 12-15）：方向先由基本面推出的主要矛盾定死，技术面只管在哪进场。

    做空（受损侧）：反抽碰到压力区 → 之后 1 分钟收回当天均价线下、且跌回压力区下沿下 = 受阻，可以做；
        止损放碰区以来最高点上方。碰区后、进场前连续 5 根 1 分钟收在压力区上沿上 = 压力被站上，作废。
    做多（受益侧）：回踩碰到支撑区 → 之后 1 分钟收回均价线上、且站回支撑区上沿上 = 企稳，可以做；
        止损放碰区以来最低点下方。连续 5 根收在支撑区下沿下 = 支撑被打穿，作废。
    进场后碰止损也报「剧本破了」。15:00 后不再给新的「可以做」。大盘只标顺风逆风，不拦。"""
    zone = _level_zone(pb)
    rth = _rth_bars(bars)
    if zone is None or not rth:
        return {"state": ""}
    lo, hi = zone
    short = str(pb.get("side") or "") == "做空"
    vw = _running_vwap(rth)
    where = "压力区" if short else "支撑区"
    zone_txt = f"{where} {lo:.2f}–{hi:.2f}" + (f"（{pb.get('level_note')}）" if pb.get("level_note") else "")
    state, touch_hm, ext, streak, entry, stop, entry_hm = "", "", None, 0, None, None, ""
    for i, b in enumerate(rth):
        h, l, c = float(b["high"]), float(b["low"]), float(b["close"])
        hm = str(b["time_key"])[11:16]
        if state == "可以做":
            if (h >= stop) if short else (l <= stop):
                return {"state": "剧本破了", "entry_px": entry, "stop": stop, "rule_id": "MC_LEVEL",
                        "reason": f"{hm} 碰到止损 {stop:.2f}（{entry_hm} {entry:.2f} 进的），这一笔结束。"}
            continue
        beyond = (c > hi) if short else (c < lo)
        streak = streak + 1 if beyond else 0
        if streak >= LEVEL_BREAK_BARS:
            return {"state": "剧本破了", "rule_id": "MC_LEVEL",
                    "reason": f"{hm} 已连续 {LEVEL_BREAK_BARS} 根 1 分钟收在{zone_txt}{'上方' if short else '下方'}，这个位今天不算数了。"}
        if state == "":
            if (h >= lo) if short else (l <= hi):
                state, touch_hm, ext = "等确认", hm, (h if short else l)
            continue
        ext = max(ext, h) if short else min(ext, l)
        ok = (c < vw[i] and c < lo) if short else (c > vw[i] and c > hi)
        if ok and hm < LEVEL_LAST_ENTRY:
            state, entry, entry_hm = "可以做", c, hm
            stop = round(ext * (1 + LEVEL_STOP_PAD), 2) if short else round(ext * (1 - LEVEL_STOP_PAD), 2)
    mkt = _market_note(ctx.get("qqq_bars") or [], short)
    if state == "等确认":
        act = (f"等 1 分钟收回均价线下、跌回 {lo:.2f} 下再空；连续 {LEVEL_BREAK_BARS} 根收在 {hi:.2f} 上就作废。" if short else
               f"等 1 分钟收回均价线上、站回 {hi:.2f} 上再多；连续 {LEVEL_BREAK_BARS} 根收在 {lo:.2f} 下就作废。")
        return {"state": "等确认", "rule_id": "MC_LEVEL", "action": act,
                "reason": f"{touch_hm} {'反抽' if short else '回踩'}碰到{zone_txt}，到目前{'最高' if short else '最低'} {ext:.2f}。{mkt}"}
    if state == "可以做":
        risk = abs(stop - entry) / entry
        return {"state": "可以做", "entry_px": entry, "stop": stop, "rule_id": "MC_LEVEL",
                "reason": (f"{touch_hm} {'反抽' if short else '回踩'}碰到{zone_txt}，{'最高' if short else '最低'} {ext:.2f}；"
                           f"{entry_hm} 收 {entry:.2f}，{'回到均价线下、跌回压力区下沿下：受阻确认' if short else '回到均价线上、站回支撑区上沿上：企稳确认'}。"
                           f"止损距离 {risk:.1%}。{mkt}")}
    return {"state": ""}


def _mc_watch_path(day: date) -> Path | None:
    """主要矛盾选票（萬里 12-14）写的当天剧本：v2 当天目录下单独一个文件，v2 不写它。"""
    root = _v2_root()
    return (root / "data" / str(day) / "main_contradiction_watch.json") if root is not None else None


def _load_mc_watch(day: date) -> list[dict]:
    """读主要矛盾选票给的剧本：方向由主要矛盾定，剧本必须和方向一致；读不出返回空表。"""
    path = _mc_watch_path(day)
    if path is None or not path.exists():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(raw, dict) or raw.get("schema") != "main-contradiction-watch.v1":
        return []
    out: list[dict] = []
    for i, pb in enumerate(raw.get("playbooks") or []):
        if not isinstance(pb, dict):
            continue
        sym = str(pb.get("sym") or "").upper().strip()
        code = str(pb.get("playbook") or "").strip()
        side = str(pb.get("side") or "").strip()
        if not sym or sym in INDEX_NO_TRADE or code not in MC_SIDE_CODES.get(side, ()):
            continue
        if code == LEVEL_CODE and _level_zone(pb) is None:
            continue
        out.append({**pb, "sym": sym, "playbook": code, "side": side, "source": "主要矛盾", "rank": -1000 + i})
    return out


def _load_mc_switches(day: date) -> list[dict]:
    """读主要矛盾选票早上写的验证节点「停」分支：某只票站上 / 跌破某价 → 停掉一边的新进场；读不出返回空表。"""
    path = _mc_watch_path(day)
    if path is None or not path.exists():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(raw, dict) or raw.get("schema") != "main-contradiction-watch.v1":
        return []
    out: dict[str, dict] = {}
    for sw in raw.get("switches") or []:
        if not isinstance(sw, dict):
            continue
        sym = str(sw.get("sym") or "").upper().strip()
        how = str(sw.get("dir") or "").strip()
        level = number(sw.get("level"))
        stop_side = str(sw.get("stop_side") or "").strip()
        if not sym or how not in SWITCH_DIRS or level is None or level <= 0 or stop_side not in SWITCH_SIDES:
            continue
        key = f"{sym}:{how}:{level:g}"
        out[key] = {"key": key, "sym": sym, "dir": how, "level": float(level),
                    "stop_side": stop_side, "note": str(sw.get("note") or "").strip()}
    return list(out.values())


def watch_mtime(day: date) -> float | None:
    """当天 v2 watch.json 与主要矛盾选票剧本文件里较新的改动时间；都没有返回 None。"""
    times = []
    for path in (_watch_path(day), _mc_watch_path(day)):
        if path is None:
            continue
        try:
            times.append(path.stat().st_mtime)
        except OSError:
            pass
    return max(times) if times else None


def _load_judge_playbook_entry():
    root = _v2_root()
    if root is None:
        return None
    target = root / "intraday" / "micro_ranker.py"
    if not target.is_file():
        log(f"无法导入 intraday.micro_ranker.judge_playbook_entry：缺少 {target}")
        return None
    resolved = str(root.resolve())
    existing = sys.modules.get("intraday.micro_ranker")
    if existing is not None:
        mod_file = getattr(existing, "__file__", None)
        if mod_file and str(Path(mod_file).resolve()).startswith(resolved):
            fn = getattr(existing, "judge_playbook_entry", None)
            return fn if callable(fn) else None
        for name in list(sys.modules):
            if name == "intraday" or name.startswith("intraday."):
                sys.modules.pop(name, None)
    if resolved not in sys.path:
        sys.path.insert(0, resolved)
    elif sys.path[0] != resolved:
        sys.path.remove(resolved)
        sys.path.insert(0, resolved)
    try:
        mod = importlib.import_module("intraday.micro_ranker")
        fn = getattr(mod, "judge_playbook_entry", None)
        if not callable(fn):
            log("intraday.micro_ranker 缺少 judge_playbook_entry，跳过 ①②④⑤⑥ 剧本判定")
            return None
        return fn
    except Exception as exc:  # noqa: BLE001
        log(f"无法导入 intraday.micro_ranker.judge_playbook_entry：{type(exc).__name__}: {exc}")
        return None


def _append_trigger_jsonl(day: date, record: dict) -> None:
    root = _v2_root()
    if root is None:
        return
    path = root / "data" / str(day) / "triggers_live.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def _format_cost_gate(cost_gate: dict) -> str:
    gate = number(cost_gate.get("gate"))
    st = number(cost_gate.get("straddle"))
    verdict = cost_gate.get("是否过门", "没取到")
    if st is None:
        return f"跨式成本门：没取到（门 {gate:.2f}R）" if gate is not None else "跨式成本门：没取到"
    if gate is not None:
        return f"跨式成本门：{st:.2f}R / 门 {gate:.2f}R（{verdict}）"
    return f"跨式成本门：{st:.2f}R（{verdict}）"


def parse_pins(value: str | None) -> list[dict] | None:
    if value is None:
        return None
    out = {}
    for item in value.split(","):
        sym, sep, depth = item.strip().upper().partition(":")
        if not re.fullmatch(r"[A-Z][A-Z0-9.-]*", sym):
            raise ValueError(f"接针代码不合法：{sym}")
        n = number(depth.rstrip("%")) if sep and depth else None
        if sep and depth and (n is None or n <= 0):
            raise ValueError(f"{sym} 的接针百分数必须大于零")
        out[sym] = dict(sym=sym, side="Call", pin_depth_pct=n / 100 if n is not None else None,
                        no_catch_if=None)
    return list(out.values())


def _parse_market_scripts(raw: dict) -> dict[str, dict]:
    """从 odte.json 的 scripts 解析大盘开关 A / B（QQQ 只当开关、不开指数仓）。"""
    scripts = raw.get("scripts") if isinstance(raw, dict) else None
    if not isinstance(scripts, dict):
        return {}
    out: dict[str, dict] = {}
    for key in ("a", "b"):
        s = scripts.get(key)
        if not isinstance(s, dict):
            continue
        lvl = number(s.get("level"))
        how = str(s.get("dir") or "").strip()
        if lvl is None or lvl <= 0 or how not in ("站上", "跌破", "守住", "压住"):
            continue
        out[key] = {
            "key": key.upper(),
            "name": str(s.get("name") or ""),
            "dir": how,
            "level": float(lvl),
            "by": str(s.get("by") or "15:00")[:5],
            "side": str(s.get("side") or "").strip(),
        }
    return out


def _parse_attack_puts(raw: dict, mc_side: dict[str, str] | None = None) -> list[dict]:
    """从 odte.json 的 attack 解析作战卡「可下」买 Put 标的（只盯明确破位/反抽受阻信号）。"""
    attacks = raw.get("attack") if isinstance(raw, dict) else None
    if not isinstance(attacks, list):
        return []
    out: list[dict] = []
    seen: set[str] = set()
    for a in attacks:
        if not isinstance(a, dict):
            continue
        sym = str(a.get("sym") or "").upper().strip()
        if not sym or sym in seen or sym in INDEX_NO_TRADE:
            continue
        if str(a.get("side") or "").strip() != "Put" or str(a.get("state") or "").strip() != "可下":
            continue
        if mc_side and mc_side.get(sym) == "做多":
            continue
        entry_lvl = number(a.get("entry_level"))
        if entry_lvl is None or entry_lvl <= 0:
            continue
        seen.add(sym)
        out.append({
            "sym": sym,
            "side": "Put",
            "entry_level": float(entry_lvl),
            "wrong_level": number(a.get("wrong_level")),
            "prev_close": number(a.get("prev_close")),
            "entry": str(a.get("entry") or ""),
            "wrong": str(a.get("wrong") or ""),
            "expiry": str(a.get("expiry") or ""),
            "put_basis": str(a.get("put_basis") or ""),
        })
    return out


@dataclass
class Card:
    day: date
    panic: dict
    rules: dict
    pins: list[dict]
    underlyings: list[str]
    premarket: dict
    main_window: list[str]
    flat_by: str
    missing: bool
    ret5: float | None = None
    v2_playbooks: list[dict] = field(default_factory=list)
    v2_only_pins: set[str] = field(default_factory=set)
    v2_only_underlyings: set[str] = field(default_factory=set)
    v2_k1m_syms: list[str] = field(default_factory=list)
    v2_panic_meta: dict[str, dict] = field(default_factory=dict)
    v2_active: bool = False
    odte_qqq_close: float | None = None
    watch_invalid: bool = False
    market_scripts: dict[str, dict] = field(default_factory=dict)
    attack_puts: list[dict] = field(default_factory=list)
    mc_switches: list[dict] = field(default_factory=list)


def load_card(day: date, manual: list[dict] | None = None, source: Path | None = None) -> Card:
    path = source or CARDS / str(day) / "odte.json"   # source：收盘对账回放用留底那版卡
    raw = {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        data = raw.get("intraday_alerts")
        valid = (isinstance(data, dict) and data.get("schema") == "odte-intraday-alerts.v1"
                 and all(isinstance(data.get(k), dict) for k in ("panic_put", "pin_catch", "session")))
        if valid:
            valid = (isinstance(data["panic_put"].get("underlyings"), list)
                     and isinstance(data["panic_put"].get("premarket"), dict)
                     and isinstance(data["pin_catch"].get("names"), list)
                     and isinstance(data["session"].get("main_window"), list)
                     and bool(data["session"].get("flat_by")))
        if not valid:
            data = {}
    except (OSError, ValueError, AttributeError):
        data = {}
    missing = not data
    odte_qqq_close = None
    weather = raw.get("weather") if isinstance(raw, dict) else None
    if isinstance(weather, dict) and weather.get("plan_day") == str(day):
        odte_qqq_close = number(weather.get("qqq_close"))
    panic = {**PANIC, **data.get("panic_put", {})}
    catch = data.get("pin_catch", {})
    rules = {**PIN, **catch.get("rules", {})}
    pins = manual if manual is not None else catch.get("names", [])
    pins = [{**p, "sym": p["sym"].upper()} for p in pins if p.get("side") == "Call" and p.get("sym")]
    if manual is None:
        pins = [p for p in pins if p["sym"] not in INDEX_NO_TRADE]
    pins = list({p["sym"]: p for p in pins}.values())
    if len({"QQQ", *(p["sym"] for p in pins)}) > 12:
        raise ValueError("接针票加 QQQ 超过 12 个，请缩减名单")
    session = data.get("session", {})
    underlyings = list(dict.fromkeys(
        str(s).upper() for s in panic.get("underlyings", [])
        if str(s).strip() and str(s).upper() not in INDEX_NO_TRADE
    ))
    default_flat = default_flat_by(day)

    watch_data = None
    watch_invalid = False
    wp = _watch_path(day)
    if wp is not None and wp.exists():
        try:
            w_raw = json.loads(wp.read_text(encoding="utf-8"))
            if isinstance(w_raw, dict) and w_raw.get("schema") == "odte-intraday-alerts.v1":
                watch_data = w_raw
            else:
                watch_invalid = True
        except (OSError, ValueError):
            watch_invalid = True

    # 主要矛盾选票（萬里 12-14）：同一只票方向以主要矛盾为准——它说做空的票，作战卡和 v2 的接多都撤掉
    mc_pbs = _load_mc_watch(day) if manual is None else []
    mc_side = {pb["sym"]: pb["side"] for pb in mc_pbs}
    mc_switches = _load_mc_switches(day) if mc_pbs else []
    market_scripts = _parse_market_scripts(raw) if manual is None and MARKET_SWITCH else {}
    attack_puts = _parse_attack_puts(raw, mc_side) if manual is None else []
    if mc_pbs:
        pins = [p for p in pins if mc_side.get(p["sym"]) != "做空"]
        if watch_data is None:
            watch_data = {"schema": "odte-intraday-alerts.v1", "playbooks": [], "pin_catch": {}, "panic_put": {}, "session": {}}
            watch_invalid = False

    if watch_data is None:
        return Card(day, panic, rules, pins, underlyings,
                    panic.get("premarket") or {}, session.get("main_window", ["09:30", "10:30"]),
                    min(session.get("flat_by", default_flat), default_flat), missing,
                    odte_qqq_close=odte_qqq_close, watch_invalid=watch_invalid,
                    market_scripts=market_scripts, attack_puts=attack_puts)

    w_panic = watch_data.get("panic_put") if isinstance(watch_data.get("panic_put"), dict) else {}
    w_catch = watch_data.get("pin_catch") if isinstance(watch_data.get("pin_catch"), dict) else {}
    w_sess = watch_data.get("session") if isinstance(watch_data.get("session"), dict) else {}
    if missing:
        panic = {**PANIC, **w_panic}
        rules = {**PIN, **(w_catch.get("rules") or {})}
        if w_sess:
            session = w_sess
    elif not panic.get("premarket") and isinstance(w_panic.get("premarket"), dict):
        panic = {**panic, "premarket": w_panic["premarket"]}

    odte_pin_syms = {p["sym"] for p in pins}
    odte_attack_put_syms = {p["sym"] for p in attack_puts}
    odte_all_syms = odte_pin_syms | odte_attack_put_syms | set(underlyings)
    k1m_syms = {"QQQ"} | odte_pin_syms | odte_attack_put_syms
    w_pin_by_sym = {}
    for p in (w_catch.get("names") or []):
        if isinstance(p, dict) and p.get("sym") and p.get("side", "Call") == "Call":
            s_u = str(p["sym"]).upper().strip()
            if s_u and s_u not in INDEX_NO_TRADE and mc_side.get(s_u) != "做空":
                w_pin_by_sym[s_u] = p

    kept_switches: list[dict] = []
    for sw in mc_switches:          # 验证节点开关要看的票先占订阅位，排在剧本前面
        if sw["sym"] not in k1m_syms:
            if len(k1m_syms) >= 12:
                log(f"验证节点开关没盯（已达 12 只上限）：{sw['sym']} {sw['dir']} {sw['level']:g}")
                continue
            k1m_syms.add(sw["sym"])
        kept_switches.append(sw)

    raw_playbooks = [p for p in (watch_data.get("playbooks") or []) if isinstance(p, dict) and p.get("sym")]
    if mc_side:
        raw_playbooks = mc_pbs + [
            p for p in raw_playbooks
            if mc_side.get(str(p.get("sym") or "").upper().strip()) in (None, str(p.get("side") or "").strip())
        ]
    indexed_playbooks = sorted(
        enumerate(raw_playbooks),
        key=lambda kv: (number(kv[1].get("rank")) if number(kv[1].get("rank")) is not None else 9999.0, kv[0]),
    )
    v2_playbooks: list[dict] = []
    v2_only_pins: set[str] = set()
    v2_only_underlyings: set[str] = set()
    v2_panic_meta: dict[str, dict] = {}
    v2_card_refs: dict[str, dict] = {}
    seen_v2_pb: set[tuple[str, str]] = set()

    for _, pb in indexed_playbooks:
        sym = str(pb.get("sym") or "").upper().strip()
        pb_code = str(pb.get("playbook") or "").strip()
        if not sym or sym in INDEX_NO_TRADE:
            continue
        if sym not in k1m_syms:
            if len(k1m_syms) >= 12:
                log(f"v2 盯盘超额没盯（已达 12 只上限）：{sym}（{pb_code}）")
                continue
            k1m_syms.add(sym)
        card_ref = pb.get("card_ref") if isinstance(pb.get("card_ref"), dict) else {}
        v2_card_refs[sym] = card_ref
        if pb_code == "③":
            if sym not in odte_pin_syms and not any(p["sym"] == sym for p in pins):
                w_pin = dict(w_pin_by_sym.get(sym) or {"sym": sym, "side": "Call", "pin_depth_pct": None})
                w_pin["sym"] = sym
                w_pin.setdefault("side", "Call")
                w_pin["source"] = "v2"
                w_pin["playbook"] = "③"
                w_pin["rule_id"] = pb.get("rule_id") or "spike.pin_catch"
                w_pin["cost_gate_atr"] = number(pb.get("cost_gate_atr"))
                w_pin["card_ref"] = card_ref
                if number(pb.get("prev_close")) is not None and number(w_pin.get("prev_close")) is None:
                    w_pin["prev_close"] = number(pb.get("prev_close"))
                pins.append(w_pin)
                if sym not in odte_all_syms:
                    v2_only_pins.add(sym)
        elif pb_code == "⑦":
            if sym not in underlyings:
                underlyings.append(sym)
            if sym not in odte_all_syms:
                v2_only_underlyings.add(sym)
            v2_panic_meta[sym] = {
                "rule_id": pb.get("rule_id") or "panic.two_stage",
                "cost_gate_atr": number(pb.get("cost_gate_atr")),
                "card_ref": card_ref,
            }
        elif pb_code in ("①", "②", "④", "⑤", "⑥") or (pb_code == LEVEL_CODE and pb.get("source") == "主要矛盾"):
            if (sym, pb_code) in seen_v2_pb:
                continue
            seen_v2_pb.add((sym, pb_code))
            entry = dict(pb)
            entry["sym"] = sym
            entry["playbook"] = pb_code
            entry["source"] = pb.get("source") or "v2"
            entry["cost_gate_atr"] = number(pb.get("cost_gate_atr"))
            entry["card_ref"] = card_ref
            v2_playbooks.append(entry)

    for sym, w_pin in w_pin_by_sym.items():
        if any(p["sym"] == sym for p in pins):
            continue
        if sym not in k1m_syms:
            if len(k1m_syms) >= 12:
                log(f"v2 接针超额没盯（已达 12 只上限）：{sym}")
                continue
            k1m_syms.add(sym)
        wp_copy = dict(w_pin)
        wp_copy["sym"] = sym
        wp_copy.setdefault("side", "Call")
        wp_copy["source"] = "v2"
        wp_copy.setdefault("playbook", "③")
        wp_copy.setdefault("rule_id", "spike.pin_catch")
        pins.append(wp_copy)
        if sym not in odte_all_syms:
            v2_only_pins.add(sym)

    for raw_u in (w_panic.get("underlyings") or []):
        sym = str(raw_u).upper().strip()
        if not sym or sym in INDEX_NO_TRADE:
            continue
        if sym not in underlyings:
            underlyings.append(sym)
        if sym not in odte_all_syms:
            v2_only_underlyings.add(sym)
        v2_panic_meta.setdefault(sym, {
            "rule_id": "panic.two_stage",
            "cost_gate_atr": None,
            "card_ref": v2_card_refs.get(sym, {}),
        })

    return Card(
        day, panic, rules, pins, underlyings,
        panic.get("premarket") or {}, session.get("main_window", ["09:30", "10:30"]),
        min(session.get("flat_by", default_flat), default_flat), missing,
        v2_playbooks=v2_playbooks,
        v2_only_pins=v2_only_pins,
        v2_only_underlyings=v2_only_underlyings,
        v2_k1m_syms=sorted(k1m_syms),
        v2_panic_meta=v2_panic_meta,
        v2_active=True,
        odte_qqq_close=odte_qqq_close,
        watch_invalid=False,
        market_scripts=market_scripts,
        attack_puts=attack_puts,
        mc_switches=kept_switches,
    )


def daily_context(card: Card) -> dict[str, list[dict]]:
    """只读 Prices 日线缓存；提醒器永不消耗历史 K 线额度，也不读取当天日线。"""
    prices = Prices(use_futu=False)
    daily = {}
    syms = {"QQQ", "VIXY", *(p["sym"] for p in card.pins), *(p["sym"] for p in card.attack_puts)}
    if card.v2_playbooks:
        syms.update(pb["sym"] for pb in card.v2_playbooks)
    try:
        for sym in syms:
            prices.ensure_daily(sym, card.day - timedelta(days=60), card.day - timedelta(days=1))
            daily[sym] = sorted((r for r in prices.daily(sym) if r["time_key"][:10] < str(card.day)),
                                key=lambda r: r["time_key"])
    finally:
        prices.close()
    card.ret5 = number(card.premarket.get("qqq_ret5"))
    q = daily["QQQ"]
    if card.ret5 is None and len(q) >= 6:
        card.ret5 = ratio(q[-1]["close"], q[-6]["close"])
    for pin in card.pins:
        rows = daily[pin["sym"]]
        if number(pin.get("prev_close")) is None and rows:
            pin["prev_close"] = float(rows[-1]["close"])
        if pin.get("pin_depth_pct") is None and len(rows) >= 15:
            ranges = [(float(rows[i]["high"]) - float(rows[i]["low"])) / float(rows[i - 1]["close"])
                      for i in range(len(rows) - 14, len(rows))]
            pin["pin_depth_pct"] = sum(ranges) / 14
        pin.setdefault("min_score", card.rules["min_score"])
        pin.setdefault("best_score", card.rules["best_score"])
    for pb in card.v2_playbooks:
        rows = daily.get(pb["sym"], [])
        if number(pb.get("prev_close")) is None and rows:
            pb["prev_close"] = float(rows[-1]["close"])
        if number(pb.get("atr")) is None and len(rows) >= 15:
            ranges = [(float(rows[i]["high"]) - float(rows[i]["low"])) / float(rows[i - 1]["close"])
                      for i in range(len(rows) - 14, len(rows))]
            pb["atr"] = sum(ranges) / 14
    return daily


CARD_SETTLE_SECONDS = 5   # 文件刚写（5 秒内）先不读，等 odte_card 写完整


def card_mtime(day: date) -> float | None:
    """当天 odte.json 的改动时间；没有文件返回 None。"""
    try:
        return (CARDS / str(day) / "odte.json").stat().st_mtime
    except OSError:
        return None


def refresh_card(engine: "Engine", day: date, at: datetime, mtime: float) -> bool:
    """river 盘中改判 → odte_card 重画了日内卡 → 这里重读（river 11-10：作战卡、日内卡、盘中提醒用同一版判断）。

    名单没变：静默换卡（阈值可能变了），不发消息。名单变了：清掉被撤票的待发提醒，群里说一行，返回 True 让调用方重建订阅。
    新卡读不出字段（文件坏了/写到一半）而旧卡是好的：不换，留旧卡。
    """
    try:
        new = load_card(day)
        daily_context(new)
    except (OSError, ValueError) as exc:
        log(f"日内卡重读失败，继续用旧卡：{type(exc).__name__}: {exc}")
        return False
    old = engine.card
    if new.watch_invalid and old.v2_active:
        log("v2 盯盘单重读：watch.json 读不出有效字段，继续用旧卡")
        return False
    if new.missing and not old.missing and not new.v2_active:
        log("日内卡重读：新文件读不出 intraday_alerts，继续用旧卡")
        return False
    old_odte_pins = {p["sym"] for p in old.pins if p["sym"] not in old.v2_only_pins}
    new_odte_pins = {p["sym"] for p in new.pins if p["sym"] not in new.v2_only_pins}
    old_odte_u = set(old.underlyings) - old.v2_only_underlyings
    new_odte_u = set(new.underlyings) - new.v2_only_underlyings
    old_all_subs = set(old.v2_k1m_syms) if old.v2_active else ({"QQQ"} | {p["sym"] for p in old.pins} | {p["sym"] for p in old.attack_puts})
    new_all_subs = set(new.v2_k1m_syms) if new.v2_active else ({"QQQ"} | {p["sym"] for p in new.pins} | {p["sym"] for p in new.attack_puts})
    old_v2_pbs = {(pb["sym"], pb["playbook"]) for pb in old.v2_playbooks}
    new_v2_pbs = {(pb["sym"], pb["playbook"]) for pb in new.v2_playbooks}
    old_puts = {p["sym"] for p in old.attack_puts}
    new_puts = {p["sym"] for p in new.attack_puts}

    engine.card = new
    odte_changed = (old_odte_pins != new_odte_pins) or (old_odte_u != new_odte_u) or (old_puts != new_puts)
    v2_changed = (
        old_all_subs != new_all_subs
        or old.v2_only_pins != new.v2_only_pins
        or old.v2_only_underlyings != new.v2_only_underlyings
        or old_v2_pbs != new_v2_pbs
    )
    if not odte_changed and not v2_changed:
        log("日内卡重读：名单没变，只换阈值")
        return False

    gone_pins = sorted({p["sym"] for p in old.pins} - {p["sym"] for p in new.pins})
    gone_pbs = sorted({pb["sym"] for pb in old.v2_playbooks} - {pb["sym"] for pb in new.v2_playbooks})
    for key in list(engine.state["pending"]):
        if key.startswith("pin:") and key.split(":")[1] in gone_pins:
            engine.state["pending"].pop(key)
        elif key.startswith("pb:") and key.split(":")[1] in gone_pbs:
            engine.state["pending"].pop(key)

    if odte_changed:
        gone, added = sorted(old_odte_pins - new_odte_pins), sorted(new_odte_pins - old_odte_pins)
        lines = ["日内卡更新了（改判后重画），我按新卡盯"]
        if gone:
            lines.append(f"不再盯接针：{'、'.join(gone)}。之前说过的「插针了 / 可以接」对这几只不再提醒。")
        if added:
            lines.append(f"新增盯接针：{'、'.join(added)}。")
        if old_odte_u != new_odte_u:
            lines.append(f"恐慌 Put 的标的现在是：{'、'.join(sorted(new_odte_u))}。")
        if old_puts != new_puts:
            lines.append(f"作战卡买 Put 标的现在是：{'、'.join(sorted(new_puts)) or '无'}。")
        engine.emit(f"reload:{int(mtime)}", at, lines)
    if v2_changed:
        log(f"v2 盯盘单重读：订阅 {sorted(old_all_subs)} → {sorted(new_all_subs)}")
    engine.save()
    if odte_changed:
        log(f"日内卡重读：接针 {sorted(old_odte_pins)} → {sorted(new_odte_pins)}")
    return True


class Telegram:
    def __init__(self, dry: bool):
        self.dry = dry
        self._key, self._destinations = "", []
        self._private_destinations: list[str] = []
        if not dry:
            try:
                self._key = (Path.home() / ".config/telegram/bot_token").read_text().strip()
                # 一行一个目的地：正数 = 私聊，负数或 @ 开头 = 群/频道。
                # WQ 2026-10-24 定：盘中提醒只发群，不发私聊——所以只取群/频道那几行；
                # v2 投研闭环试跑私聊另存在 _private_destinations（scripts/tg_send.py:28 同口径）。
                rows = [x.strip() for x in (Path.home() / ".config/telegram/chat_id").read_text().splitlines()
                        if x.strip() and not x.strip().startswith("#")]
                self._destinations = [x for x in rows if x.startswith(("-", "@"))]
                self._private_destinations = [x for x in rows if not x.startswith(("-", "@"))][:1]
                if rows and not self._destinations:
                    log("chat_id 里没有群/频道，盘中提醒不会发出（按 WQ 要求不发私聊）")
            except OSError:
                log("Telegram 配置文件缺失或不可读，只记录提醒")

    def _post(self, dests: list[str], at: datetime, message: str, *, label: str = "") -> bool:
        if self.dry:
            tag = f" {label}" if label else ""
            print(f"[{at:%Y-%m-%d %H:%M} 美东{tag}]\n{message}", flush=True)
            return True
        log(message.replace("\n", " | "))
        if not self._key or not dests:
            return False
        ok_all = True
        for dest in dests:
            try:
                body = parse.urlencode({"chat" + "_id": dest, "text": message}).encode()
                req = request.Request(f"https://api.telegram.org/bot{self._key}/sendMessage", data=body, method="POST")
                with request.urlopen(req, timeout=15) as response:
                    ok = json.loads(response.read()).get("ok") is True
                if not ok:
                    log(f"Telegram 目的地 {dest[:4]}… 未确认发送成功，将重试")
                    ok_all = False
            except Exception:  # URL/异常对象可能含凭据，绝不格式化或输出它。
                log(f"Telegram 目的地 {dest[:4]}… 发送失败，将重试")
                ok_all = False
        return ok_all

    def send(self, at: datetime, message: str) -> bool:
        return self._post(self._destinations, at, message)

    def send_private(self, at: datetime, message: str) -> bool:
        return self._post(self._private_destinations, at, message, label="· 私聊")


class Engine:
    """快照负责恐慌，已收盘分钟线负责接针；状态只在真实推送时落盘。"""
    def __init__(self, card: Card, send, pool: list[str], persistent: bool = False, note=None,
                 send_private=None, straddle_lookup=None):
        self.card, self.send, self.pool = card, send, pool
        if send_private is not None:
            self.send_private = send_private
        elif hasattr(getattr(send, "__self__", None), "send_private"):
            self.send_private = send.__self__.send_private
        else:
            self.send_private = send
        self.straddle_lookup = straddle_lookup
        self.note = note or log   # 只留底、不发群的话写到哪（实盘写日志，试跑和回放打印）
        self.path = DATA_DIR / "raw" / f"alerts_state_{card.day}.json" if persistent else None
        self.state = {"date": str(card.day), "sent": [], "pins": {}, "vixy": [], "pending": {}}
        if self.path and self.path.exists():
            saved = json.loads(self.path.read_text(encoding="utf-8"))
            if saved.get("date") != str(card.day) or not isinstance(saved.get("sent"), list):
                raise ValueError("提醒状态文件格式不正确，请检查后重试")
            self.state.update(saved)
            if not all(isinstance(self.state[k], t) for k, t in (("pins", dict), ("vixy", list), ("pending", dict))):
                raise ValueError("提醒状态文件格式不正确，请检查后重试")
        self.count = 0
        self.diagnostics = {}
        self.vix: dict = {}
        self._judge_fn = None
        self._judge_checked = False

    def update_vix(self, info: dict | None) -> None:
        if info:
            self.vix = info

    def save(self) -> None:
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temp = self.path.with_suffix(".tmp")
            temp.write_text(json.dumps(self.state, ensure_ascii=False, indent=2), encoding="utf-8")
            temp.replace(self.path)

    def _get_judge_fn(self):
        if not self._judge_checked:
            self._judge_checked = True
            self._judge_fn = _load_judge_playbook_entry()
        return self._judge_fn

    def _eval_cost_gate(self, sym: str, spot: float | None, atr: float | None,
                        gate: float | None, today: date) -> dict:
        gate_val = number(gate)
        if self.straddle_lookup is None or spot is None or spot <= 0 or atr is None or atr <= 0:
            return {"straddle": None, "gate": gate_val, "是否过门": "没取到"}
        try:
            st_dollars = number(self.straddle_lookup(sym, spot, today))
        except Exception:  # noqa: BLE001
            st_dollars = None
        if st_dollars is None or st_dollars <= 0:
            return {"straddle": None, "gate": gate_val, "是否过门": "没取到"}
        st_atr = round((st_dollars / spot) / atr, 4)
        verdict = ("过门" if st_atr <= gate_val else "超门") if gate_val is not None else "没取到"
        return {"straddle": st_atr, "gate": gate_val, "是否过门": verdict}

    def _record_trigger(self, dedup_key: str, *, at: datetime, sym: str, playbook: str,
                        rule_id: str, side: str, kind: str, price: float | None,
                        stop: float | None, cost_gate: dict, source: str, card_ref: dict) -> None:
        if not self.card.v2_active:
            return
        jsonl_sent = self.state.setdefault("jsonl_sent", [])
        if dedup_key in jsonl_sent:
            return
        jsonl_sent.append(dedup_key)
        if kind != "当天没触发":
            trig = self.state.setdefault("triggered", [])
            tag = f"{sym}:{playbook}"
            if tag not in trig:
                trig.append(tag)
            if sym not in trig:
                trig.append(sym)
        _append_trigger_jsonl(self.card.day, {
            "at": at.isoformat(),
            "sym": sym,
            "playbook": playbook,
            "rule_id": rule_id,
            "side": side,
            "kind": kind,
            "price": price,
            "stop": stop,
            "cost_gate": cost_gate,
            "source": source,
            "card_ref": card_ref,
        })

    def emit(self, key: str, at: datetime, lines: list[str], *, private: bool = False) -> bool:
        if key in self.state["sent"]:
            return False
        # 原话保留内容，换行折叠为一个事实。
        message = "\n".join(" ".join(str(s).splitlines()) for s in lines)
        pending_entry: dict = {"at": at.isoformat(), "lines": lines}
        if private:
            pending_entry["private"] = True
        self.state["pending"][key] = pending_entry
        self.save()
        sender = self.send_private if private else self.send
        if sender(at, message):
            self.state["sent"].append(key)
            self.state["pending"].pop(key, None)
            self.count += key != "startup"
            self.save()
            return True
        return False

    def startup(self, at: datetime) -> None:
        """开盘前这段话只留底、不发群（river 11-18：每天几乎一样，触发了再提醒就够）。"""
        if "startup" in self.state["sent"]:
            return
        c = self.card
        enabled = c.premarket.get("enabled")
        stage = (self.vix.get("text") if self.vix else None) or vix_stage(number(c.premarket.get("vix")), number(c.premarket.get("vix3m")))["text"]
        r5 = c.ret5
        panic_line = (
            "1. 指数阶段性不做：QQQ 与 VIX 仅作大盘天气参考，不发指数开仓提醒。" if not c.underlyings else
            f"1. 恐慌买 Put，标的 {'、'.join(c.underlyings)}。" + ("盘前 VIX 已经高过三个月 VIX，今天不做。" if enabled is False else
            "怎么做：盘中 VIX 比昨天涨 5% 到 9%、QQQ 又跌到昨收下方，我再提醒；提醒了就小仓位买当天到期、略虚值的 Put，拿到收盘。")
        )
        lines = ["开盘前：今天盯两件事", panic_line]
        if c.pins:
            parts, skipped, levels = [], [], []
            for p_ in c.pins:
                ent = p_.get("entry") or {}
                if ent.get("mode") == "level":
                    hold = number(ent.get("hold_level")) or number(p_.get("prev_close"))
                    levels.append(f"{p_['sym']}（守住 {hold:.2f}）" if hold else p_["sym"])
                    continue
                dp = number(p_.get("pin_depth_pct"))
                if dp and p_.get("prev_close"):
                    parts.append(f"{p_['sym']} 约 {dp:.1%}、${dp * float(p_['prev_close']):.1f}")
                elif dp:
                    parts.append(f"{p_['sym']} 约 {dp:.1%}")
                else:
                    skipped.append(p_["sym"])
            if parts:
                lines.append(f"2. 接针买 Call：{'、'.join(x.split(' ')[0] for x in parts)}。怎么做：从今天最高点跌下来超过它平时一天的波动（{'；'.join(parts)}）"
                             "我提醒「插针了」；等 1 分钟 K 线收盘重新站上 1 分钟 MA20 我再提醒「可以接」；针底跌破就走。")
            if levels:
                lines.append(f"{'3' if parts else '2'}. 按剧本接 Call：{'、'.join(levels)}。怎么做：价格回到 VWAP 附近、守住那个价位，我提醒「准备接」；"
                             "等 1 分钟 K 线收盘重新站上 1 分钟 MA20 我再提醒「可以接」；跌破那个价位当天不接。今天的剧本是浅回落，不等深针。")
            if skipped:
                lines.append(f"{'、'.join(skipped)} 的平时波动算不出来，今天不盯。")
            if not parts and not levels and not skipped:
                lines.append("2. 接针买 Call：今天没有进攻票。")
        else:
            lines.append("2. 接针买 Call：今天没有进攻票。")
        why = "为什么：" + stage
        if r5 is not None and r5 < c.panic["tail_qqq_ret5_max"]:
            why += f" QQQ 最近 5 天已经跌了 {abs(r5):.1%}，这种时候 VIX 再冲往往是恐慌前半段。"
        why += " VIX 涨过 13%，或高过三个月 VIX，就不追，那多半要反弹了。"
        lines.append(why)
        if c.missing:
            lines.append("今天没有日内卡；指数不做，不发开仓提醒" + ("，接针用手工名单。" if c.pins else "，不盯接针。"))
        self.note("开盘前（只留底，不发群）：" + " | ".join(" ".join(str(x).splitlines()) for x in lines[1:]))
        self.state["sent"].append("startup")
        self.save()

    def step(self, at: datetime, quotes: dict[str, dict], bars: dict[str, list[dict]],
             prior_closes: dict[str, list[float]] | None = None) -> None:
        hm = at.strftime("%H:%M")
        for key, item in list(self.state["pending"].items()):
            if (key.startswith("pin:") or key.startswith("pb:") or key.startswith("grp:pb:") or key.startswith("atk_put:")) and not "09:30" <= hm <= self.card.flat_by:
                self.state["pending"].pop(key)
                continue
            if key in {"panic_weak", "panic_strong", "v2:panic_weak", "v2:panic_strong"}:
                v, q = quotes.get("VIXY", {}), quotes.get("QQQ", {})
                change = ratio(v.get("last_price"), v.get("prev_close_price"))
                qchange = ratio(q.get("last_price"), q.get("prev_close_price"))
                if change is None or qchange is None:
                    continue
                strong_key = "v2:panic_strong" if key.startswith("v2:") else "panic_strong"
                weak_key = "v2:panic_weak" if key.startswith("v2:") else "panic_weak"
                if (not "09:45" <= hm <= "15:00" or self.card.premarket.get("enabled") is False
                        or not VIXY_TRIGGER - 1e-12 <= change < VIXY_TRIGGER_MAX - 1e-12 or qchange >= 0
                        or (key == weak_key and strong_key in self.state["sent"])):
                    self.state["pending"].pop(key)
                    continue
            self.emit(key, datetime.fromisoformat(item["at"]), item["lines"], private=bool(item.get("private")))
        v = number(quotes.get("VIXY", {}).get("last_price"))
        if v is not None and v > 0:
            stamp = at.isoformat()
            hist = self.state["vixy"]
            hist[:] = [x for x in hist if x[0] >= (at - timedelta(minutes=35)).isoformat() and x[0] != stamp]
            hist.append([stamp, v])
        if (self.card.underlyings and self.vix.get("inverted") and self.vix.get("source") != "vixlive"
                and "09:30" <= hm <= "16:00" and self.card.premarket.get("enabled") is not False):
            odte_u = [u for u in self.card.underlyings if u not in self.card.v2_only_underlyings]
            v2_u = [u for u in self.card.underlyings if u in self.card.v2_only_underlyings]
            inv_lines = ["VIX 刚高过了三个月 VIX：恐慌 Put 不再加",
                         "怎么做：已有的 Put 拿到收盘或见好就收，新的不开。",
                         "为什么：VIX 高过三个月 VIX（倒挂）之后，十次里约六七次是反弹，不是继续恐慌。",
                         f"现在：VIX {self.vix.get('vix'):.1f}，三个月 VIX {self.vix.get('vix3m'):.1f}。"]
            if odte_u:
                self.emit("vix_inverted", at, inv_lines)
            if v2_u:
                self.emit("v2:vix_inverted", at, [f"「投研闭环·试跑 · 剧本⑦」 {inv_lines[0]}", *inv_lines[1:]], private=True)
        if "09:45" <= hm <= "15:00" and self.card.underlyings:
            self.panic(at, quotes)
        if "09:30" <= hm <= "16:00" and self.card.market_scripts:
            self.check_market_scripts(at, bars)
        if "09:30" <= hm <= "16:00" and self.card.mc_switches:
            self.check_mc_switches(at, bars)
        if "09:30" <= hm <= self.card.flat_by:
            if self.card.attack_puts:
                self.check_attack_puts(at, bars, prior_closes)
            for pin in self.card.pins:
                self.pin(at, pin, bars, (prior_closes or {}).get(pin["sym"]))
            if self.card.v2_playbooks:
                self.run_playbooks(at, quotes, bars, prior_closes)
        self.save()

    def _mc_halted(self, side: str) -> bool:
        """主要矛盾选票这一边是否已被验证节点开关停掉新进场。"""
        return any(v.get("stop_side") in ("全部", side) for v in (self.state.get("mc_switches") or {}).values())

    def check_mc_switches(self, at: datetime, bars: dict[str, list[dict]]) -> None:
        """主要矛盾选票的验证节点开关（萬里 12-16「接上」）：早上写的「如果 X 站稳某价 → 某边全停」。

        连续 SWITCH_BARS 根 1 分钟收在线外才算走到这一支。走到后：主要矛盾选票里这一边还没进场的票
        不再给新信号，已进场的照旧按各自止损报；私聊和群各说一次，开关当天不复原。
        """
        sw_state = self.state.setdefault("mc_switches", {})
        for sw in self.card.mc_switches:
            if sw["key"] in sw_state:
                continue
            sb = _rth_bars(bars.get(sw["sym"]) or [])
            level, up = sw["level"], sw["dir"] == "站上"
            streak, first_hm, hit = 0, "", None
            for b in sb:
                c = float(b["close"])
                if (c >= level) if up else (c < level):
                    streak += 1
                    if streak == 1:
                        first_hm = str(b["time_key"])[11:16]
                    if streak >= SWITCH_BARS:
                        hit = (first_hm, str(b["time_key"])[11:16], c)
                        break
                else:
                    streak = 0
            if hit is None:
                continue
            stop_side = sw["stop_side"]
            sw_state[sw["key"]] = {"hit_at": hit[1], "close": hit[2], "stop_side": stop_side}
            hit_pbs = [pb for pb in self.card.v2_playbooks
                       if pb.get("source") == "主要矛盾" and stop_side in ("全部", pb.get("side"))]
            entered = sorted({pb["sym"] for pb in hit_pbs
                              if f"pb:{pb['sym']}:{pb['playbook']}:可以做" in self.state["sent"]})
            halted = sorted({pb["sym"] for pb in hit_pbs} - set(entered))
            for pb in hit_pbs:
                if pb["sym"] in entered:
                    continue
                for st in ("等确认", "可以做"):
                    for pre in ("pb:", "grp:pb:"):
                        self.state["pending"].pop(f"{pre}{pb['sym']}:{pb['playbook']}:{st}", None)
            side_txt = "做多和做空" if stop_side == "全部" else stop_side
            where = "上方" if up else "下方"
            head = f"{sw['sym']} 站稳 {level:.2f} 上方" if up else f"{sw['sym']} 跌穿 {level:.2f}"
            act = (f"怎么做：主要矛盾选票里{side_txt}的票今天不再给新进场"
                   + (f"（{'、'.join(halted)}）" if halted else "") + "；"
                   + (f"已经进场的 {'、'.join(entered)} 照旧按止损报，要不要提前走自己掂量。" if entered
                      else "目前没有已进场的单子。"))
            why = (f"为什么：{hit[0]}–{hit[1]} 连续 {SWITCH_BARS} 根 1 分钟收在 {level:.2f} {where}（最新 {hit[2]:.2f}），"
                   "走到了早上写的「停」那一支" + (f"：{sw['note']}" if sw["note"] else "。"))
            lines = [f"「主要矛盾选票 · 验证节点」 {head}：{side_txt}的新进场停了", act, why]
            self.emit(f"mcsw:{sw['key']}", at, lines, private=True)
            if WATCH_SIGNALS_TO_GROUP:
                self.emit(f"grp:mcsw:{sw['key']}", at, lines, private=False)
            if self.card.v2_active:
                jsonl_sent = self.state.setdefault("jsonl_sent", [])
                if f"mcsw:{sw['key']}" not in jsonl_sent:
                    jsonl_sent.append(f"mcsw:{sw['key']}")
                    _append_trigger_jsonl(self.card.day, {
                        "at": at.isoformat(), "sym": sw["sym"], "playbook": "开关", "rule_id": "MC_SWITCH",
                        "side": stop_side, "kind": "验证节点", "price": hit[2], "stop": None, "cost_gate": {},
                        "source": "主要矛盾", "card_ref": {"note": sw["note"], "dir": sw["dir"], "level": level,
                                                       "halted": halted, "entered": entered}})

    def check_market_scripts(self, at: datetime, bars: dict[str, list[dict]]) -> None:
        """作战卡大盘开关 A / B（萬里 12-16；12-28 起默认关，见 MARKET_SWITCH）：每条开关每天最多发群 1 次。

        站上 / 跌破：在截止时间前连续 2 根 1 分钟收盘越过价位才发（过滤开盘单根毛刺）。
        守住 / 压住：走到截止时刻且全程未越过才发 1 次。
        """
        qqq_bars = _rth_bars(bars.get("QQQ") or [])
        if not qqq_bars:
            return
        sc_state = self.state.setdefault("scripts", {})
        last_hm = str(qqq_bars[-1]["time_key"])[11:16]
        for key, spec in sorted(self.card.market_scripts.items()):
            dedup_key = f"script:{key}"
            if dedup_key in self.state["sent"] or dedup_key in self.state["pending"]:
                continue
            level, how, by, side, name = spec["level"], spec["dir"], spec["by"], spec["side"], spec["name"]
            win = [b for b in qqq_bars if str(b["time_key"])[11:16] <= by]
            if not win:
                continue
            hit_hm, hit_close, why = None, None, ""
            if how in ("站上", "跌破"):
                streak = 0
                prev_hm = ""
                for b in win:
                    c = float(b["close"])
                    bhm = str(b["time_key"])[11:16]
                    ok = (c >= level) if how == "站上" else (c < level)
                    if ok:
                        streak += 1
                        if streak == 1:
                            prev_hm = bhm
                        if streak >= 2:
                            hit_hm, hit_close = bhm, c
                            why = (f"{prev_hm}–{bhm} 连续两根 1 分钟收盘{how} {level:.2f}（最新 {c:.2f}"
                                   + (f"，{name}）。" if name else "）。"))
                            break
                    else:
                        streak = 0
            elif how in ("守住", "压住") and last_hm >= by:
                ok = all((float(b["close"]) >= level) if how == "守住" else (float(b["close"]) <= level) for b in win)
                if ok:
                    hit_hm, hit_close = by, float(win[-1]["close"])
                    why = (f"截至 {by} 所有 1 分钟收盘都{how} {level:.2f}（{by} 收 {hit_close:.2f}"
                           + (f"，{name}）。" if name else "）。"))
            if hit_hm is None:
                continue
            sc_state[key] = {"hit_at": hit_hm, "side": side, "close": hit_close}
            bias_txt = "偏空" if side == "Put" else ("偏多" if side == "Call" else "切换")
            if side == "Put":
                act = "怎么做：QQQ 只当开关、不开指数仓；作战卡上的买 Put 标的满足进场条件可接，在等的买 Call 暂停。"
            elif side == "Call":
                act = "怎么做：QQQ 只当开关、不开指数仓；作战卡上的买 Call 标的满足进场条件可接，买 Put 不接。"
            else:
                act = "怎么做：QQQ 只当大盘开关、不开指数仓，按作战卡对应方向执行个股。"
            lines = [f"「作战卡 · 大盘开关 {spec['key']}」 QQQ {how} {level:.2f}（{bias_txt}开关触发）", act, f"为什么：{why}"]
            self.emit(dedup_key, at, lines, private=False)

    def check_attack_puts(self, at: datetime, bars: dict[str, list[dict]],
                          prior_closes: dict[str, list[float]] | None = None) -> None:
        """作战卡「可下」个股买 Put（萬里 12-16）：只发群明确信号，不发「等确认」。

        进场条件：09:35 后、已出现上方破位或低开反抽靠近 VWAP/MA20 受阻，随后 1 分钟收盘同时低于
        entry_level、VWAP 与 1 分钟 MA20，创近 15 分钟收盘新低且放量（≥ 近 10 根中位量 1.2 倍）。
        大盘开关打开时（MARKET_SWITCH），偏多开关已触发则暂停不发；进场后若 1 分钟收盘站回认错线 wrong_level 补发 1 条止损。
        """
        qqq_bars = bars.get("QQQ") or []
        sc_state = self.state.get("scripts") or {}
        call_switch_hit = any(isinstance(v, dict) and v.get("side") == "Call" for v in sc_state.values())
        cutoff = min(self.card.flat_by, "15:00")
        period = int(self.card.rules.get("ma", 20))
        ap_root = self.state.setdefault("attack_puts", {})

        for spec in self.card.attack_puts:
            sym = spec["sym"]
            sym_bars = _rth_bars(bars.get(sym) or [])
            if not sym_bars:
                continue
            st = ap_root.setdefault(sym, {})
            last_tk = sym_bars[-1]["time_key"]
            if st.get("last_bar", "") >= last_tk:
                continue
            st["last_bar"] = last_tk

            entry_lvl = float(spec["entry_level"])
            wrong_lvl = number(spec.get("wrong_level"))
            conf_key = f"atk_put:{sym}:confirmed"
            stop_key = f"atk_put:{sym}:stopped"

            if conf_key in self.state["sent"] or conf_key in self.state["pending"]:
                if wrong_lvl is not None and stop_key not in self.state["sent"] and stop_key not in self.state["pending"]:
                    conf_bar = str(st.get("confirmed_bar") or "")
                    for b in sym_bars:
                        if b["time_key"] <= conf_bar:
                            continue
                        c = float(b["close"])
                        if c >= wrong_lvl:
                            hm = str(b["time_key"])[11:16]
                            epx = number(st.get("entry_px"))
                            orig = f"（原进场提醒约 {epx:.2f}）" if epx is not None else ""
                            lines = [
                                f"「作战卡 · 买 Put 认错」 {sym} 站回 {wrong_lvl:.2f}：止损离场",
                                f"怎么做：1 分钟收盘站回盘前认错线 {wrong_lvl:.2f}，按纪律止损不重进。",
                                f"为什么：{hm} 收在 {c:.2f} ≥ {wrong_lvl:.2f}{orig}。",
                            ]
                            self.emit(stop_key, at, lines, private=False)
                            break
                continue

            if call_switch_hit:
                continue

            vw = _running_vwap(sym_bars)
            seed = list((prior_closes or {}).get(sym) or [])[-period:]
            ring = list(seed)
            seen_retest = False
            for i, b in enumerate(sym_bars):
                h, c = float(b["high"]), float(b["close"])
                v = float(b.get("volume") or 0)
                ring.append(c)
                win_ma = ring[-period:]
                ma = sum(win_ma) / len(win_ma)
                hm = str(b["time_key"])[11:16]
                if h >= entry_lvl or (i >= 1 and h >= min(vw[i], ma) * 0.998):
                    seen_retest = True
                if hm < "09:35" or hm >= cutoff or i < 2 or not seen_retest:
                    continue
                if not (c < entry_lvl and c < vw[i] and c < ma):
                    continue
                prev_low = min(float(x["low"]) for x in sym_bars[max(0, i - 15):i])
                if c >= prev_low:
                    continue
                prev_vols = [float(x.get("volume") or 0) for x in sym_bars[max(1, i - 10):i] if float(x.get("volume") or 0) > 0]
                vol_ratio = None
                if prev_vols:
                    med = statistics.median(prev_vols)
                    if med > 0 and v < 1.2 * med:
                        continue
                    vol_ratio = (v / med) if med > 0 else None

                st["confirmed_bar"] = b["time_key"]
                st["entry_px"] = c
                sig_tag = f"{sym}:做空"
                gs = self.state.setdefault("group_signaled", [])
                if sig_tag not in gs:
                    gs.append(sig_tag)
                exp_txt = f"{spec['expiry'][5:]} 到期" if len(spec.get("expiry") or "") >= 10 else "近期"
                wrong_txt = f"认错线 {wrong_lvl:.2f}（1 分钟收盘站回止损不重进）；" if wrong_lvl is not None else ""
                vol_txt = f"放量（{vol_ratio:.1f} 倍均量）" if vol_ratio is not None else "破位"
                lines = [
                    f"「作战卡 · 买 Put」 {sym} 可以做（做空）",
                    f"怎么做：进场价约 {c:.2f}；{wrong_txt}买 {exp_txt}平值 Put，固定小门票，{self.card.flat_by} 前了结。",
                    f"为什么：{hm} {vol_txt}跌破 {entry_lvl:.2f} 且反抽受阻，收在均价线 {vw[i]:.2f} 与 1 分钟 MA20 {ma:.2f} 下方并创近 15 分钟新低。",
                    _market_note(qqq_bars, short=True),
                ]
                self.emit(conf_key, at, lines, private=False)
                break

    def run_playbooks(self, at: datetime, quotes: dict[str, dict], bars: dict[str, list[dict]],
                      prior_closes: dict[str, list[float]] | None = None) -> None:
        judge_fn = self._get_judge_fn() if any(pb.get("playbook") != LEVEL_CODE for pb in self.card.v2_playbooks) else None
        qqq_bars = bars.get("QQQ", [])
        for pb in self.card.v2_playbooks:
            sym = pb["sym"]
            pb_code = str(pb.get("playbook") or "")
            sym_bars = bars.get(sym, [])
            if not sym_bars:
                continue
            fn = judge_level_entry if pb_code == LEVEL_CODE else (lambda code, b, ctx: judge_fn(code, b, ctx))
            if pb_code != LEVEL_CODE and judge_fn is None:
                continue
            pb_state = self.state.setdefault("playbooks", {}).setdefault(f"{sym}:{pb_code}", {})
            last_tk = sym_bars[-1]["time_key"]
            if pb_state.get("last_bar", "") >= last_tk:
                continue
            pb_state["last_bar"] = last_tk
            if pb_state.get("broken"):
                continue
            if (pb.get("source") == "主要矛盾" and self._mc_halted(str(pb.get("side") or ""))
                    and f"pb:{sym}:{pb_code}:可以做" not in self.state["sent"]):
                continue   # 验证节点走到「停」那一支：没进场的不再给新信号，已进场的照旧盯止损
            prev_close = number(pb.get("prev_close"))
            if prev_close is None:
                prev_close = number(quotes.get(sym, {}).get("prev_close_price"))
            day_ctx = {
                "sym": sym,
                "prev_close": prev_close,
                "open": float(sym_bars[0]["open"]),
                "atr": number(pb.get("atr")),
                "qqq_bars": qqq_bars,
                "prior_closes": (prior_closes or {}).get(sym, []),
                "vix_reading": self.vix,
                "rule_id": pb.get("rule_id"),
                "side": pb.get("side"),
                "status": pb.get("status"),
                "stop_hint": pb.get("stop"),
            }
            try:
                res = fn(pb if pb_code == LEVEL_CODE else pb_code, sym_bars, day_ctx)
            except Exception as exc:  # noqa: BLE001
                log(f"{sym} 剧本{pb_code} 判定出错：{type(exc).__name__}: {exc}")
                continue
            if not isinstance(res, dict):
                continue
            res_state = str(res.get("state") or "")
            side = str(pb.get("side") or "")
            if res_state not in ("等确认", "可以做", "剧本破了"):
                continue
            trans_key = f"pb:{sym}:{pb_code}:{res_state}"
            if trans_key in self.state["sent"] or trans_key in self.state["pending"]:
                continue
            if res_state == "剧本破了":
                pb_state["broken"] = True
            entry_px = number(res.get("entry_px"))
            stop_px = number(res.get("stop"))
            reason = str(res.get("reason") or "")
            rule_id = str(res.get("rule_id") or pb.get("rule_id") or "")
            spot = number(quotes.get(sym, {}).get("last_price")) or entry_px or float(sym_bars[-1]["close"])
            cost_gate = self._eval_cost_gate(sym, spot, number(pb.get("atr")), pb.get("cost_gate_atr"), at.date())
            cg_line = _format_cost_gate(cost_gate) if (pb_code != LEVEL_CODE or pb.get("cost_gate_atr") is not None) else ""
            is_s6_pending = playbook_observe_only(pb)
            pb_label = "主要矛盾选票" if pb.get("source") == "主要矛盾" else "投研闭环·试跑"
            pb_name = ("反抽到压力位" if side == "做空" else "回踩到支撑位") if pb_code == LEVEL_CODE else f"剧本{pb_code}"
            prefix_tag = f"「{pb_label} · {pb_name}」" + ("「⑥ 待定，仅观察」" if is_s6_pending else "")
            if res_state == "可以做":
                headline = f"{prefix_tag} {sym} 可以做（{side}）"
            elif res_state == "剧本破了":
                headline = f"{prefix_tag} {sym} 剧本破了"
            else:
                headline = f"{prefix_tag} {sym} 等确认（{side}）"
            lines = [headline]
            if entry_px is not None or stop_px is not None:
                px_part = f"进场价约 {entry_px:.2f}" if entry_px is not None else "进场按触发价"
                st_part = f"止损 {stop_px:.2f}" if stop_px is not None else f"止损参考 {pb.get('stop') or '见剧本'}"
                lines.append(f"怎么做：{px_part}；{st_part}。")
            elif res.get("action"):
                lines.append(f"怎么做：{res['action']}")
            elif pb.get("entry_action") or pb.get("stop"):
                lines.append(f"怎么做：{pb.get('entry_action', '')}；止损 {pb.get('stop', '')}。")
            if reason:
                lines.append(f"为什么：{reason}")
            if pb.get("source") == "主要矛盾" and (pb.get("card_ref") or {}).get("thesis"):
                lines.append(f"方向：{pb['card_ref']['thesis']}（{'受损侧' if side == '做空' else '受益侧'}）")
            if pb.get("mood"):
                lines.append(f"情绪：{pb['mood']}")
            if cg_line:
                lines.append(cg_line)
            self.emit(trans_key, at, lines, private=True)
            # 明确信号同步发群（萬里 12-16）：只发「主要矛盾选票」且未超跨式门、非仅观察的「可以做」，
            # 以及已发进群后的触及止损「剧本破了」；绝不发「等确认」或未进场的过窗失效，避免刷屏。
            # 萬里 12-28：盯盘单信号先不发群（WATCH_SIGNALS_TO_GROUP 默认关），这一段整段跳过，私聊照发。
            if (WATCH_SIGNALS_TO_GROUP and pb.get("source") == "主要矛盾" and not is_s6_pending
                    and cost_gate.get("是否过门") != "超门"):
                pb_tag = f"{sym}:{pb_code}"
                sig_tag = f"{sym}:{side}"
                gs = self.state.setdefault("group_signaled", [])
                ge = self.state.setdefault("group_pb_entered", [])
                if res_state == "可以做":
                    if sig_tag not in gs:
                        if self.emit(f"grp:{trans_key}", at, lines, private=False):
                            gs.append(sig_tag)
                            if pb_tag not in ge:
                                ge.append(pb_tag)
                elif res_state == "剧本破了" and pb_tag in ge:
                    self.emit(f"grp:{trans_key}", at, lines, private=False)
            self._record_trigger(
                trans_key,
                at=at,
                sym=sym,
                playbook=pb_code,
                rule_id=rule_id,
                side=side,
                kind=res_state,
                price=entry_px if entry_px is not None else float(sym_bars[-1]["close"]),
                stop=stop_px,
                cost_gate=cost_gate,
                source=pb.get("source") or "v2",
                card_ref=pb.get("card_ref") or {},
            )

    def panic(self, at: datetime, quotes: dict[str, dict]) -> None:
        c = self.card
        v, q = quotes.get("VIXY", {}), quotes.get("QQQ", {})
        change = ratio(v.get("last_price"), v.get("prev_close_price"))
        qchange = ratio(q.get("last_price"), q.get("prev_close_price"))
        if change is None or qchange is None:
            return
        odte_u = [u for u in c.underlyings if u not in c.v2_only_underlyings]
        v2_u = [u for u in c.underlyings if u in c.v2_only_underlyings]
        vix_chg = change / c.panic["vixy_to_vix"]
        now = f"现在：VIX 比昨天涨约 {vix_chg:.0%}，QQQ 比昨收{'低' if qchange < 0 else '高'} {abs(qchange):.1%}。"
        board = (" " + self.vix["text"]) if self.vix.get("source") == "vixlive" else ""
        if change >= VIXY_EXCLUDE - 1e-12:
            excl_lines = ["VIX 今天已经涨过 13%：Put 不追了",
                          "怎么做：没拿的不追；已经拿着的按计划拿到收盘或见好就收。",
                          "为什么：涨到这个程度之后，十次里约六次是先反弹。", now + board]
            if odte_u or not v2_u:
                self.emit("panic_excluded", at, excl_lines)
            if v2_u:
                self.emit("v2:panic_excluded", at, [f"「投研闭环·试跑 · 剧本⑦」 {excl_lines[0]}", *excl_lines[1:]], private=True)
            return
        if not (VIXY_TRIGGER - 1e-12 <= change < VIXY_TRIGGER_MAX - 1e-12 and qchange < 0):
            return
        if c.premarket.get("enabled") is False:
            dis_lines = ["今天不做恐慌 Put：VIX 盘前就高过了三个月 VIX",
                         "怎么做：只看不动。",
                         "为什么：VIX 高过三个月 VIX（倒挂）之后，十次里约六七次是反弹，不是继续恐慌。", now + board]
            if odte_u or not v2_u:
                self.emit("panic_disabled", at, dis_lines)
            if v2_u:
                self.emit("v2:panic_disabled", at, [f"「投研闭环·试跑 · 剧本⑦」 {dis_lines[0]}", *dis_lines[1:]], private=True)
            return
        if self.vix.get("inverted"):
            return  # 已倒挂：看板（或兜底提醒）已经说了不做，这里不再喊买
        target = at - timedelta(minutes=30)
        history = [(datetime.fromisoformat(t), p) for t, p in self.state["vixy"]]
        old = [p for t, p in history if target - timedelta(seconds=90) <= t <= target]
        accel = ratio(v.get("last_price"), old[-1]) if old else None
        valid = below = 0
        for sym in self.pool:
            row = quotes.get(sym, {})
            vol, turnover, price = (number(row.get(k)) for k in ("volume", "turnover", "last_price"))
            if vol is not None and turnover is not None and price is not None and vol > 0 and turnover > 0:
                valid += 1
                below += price < turnover / vol
        breadth = below / len(self.pool) if self.pool and valid else None
        tails, missing = [], []
        if accel is not None and accel >= c.panic["trigger_vixy_30m_accel_min"]:
            tails.append("最近 30 分钟 VIX 还在加速")
        else:
            missing.append("最近 30 分钟没再加速")
        if breadth is not None and breadth >= c.panic["tail_breadth_below_vwap_min"]:
            tails.append(f"热门股 85% 以上跌破了今天的均价（{breadth:.0%}）")
        else:
            missing.append(f"跌破今天均价的热门股只有 {breadth:.0%}" if breadth is not None else "热门股的广度没算出来")
        if c.ret5 is not None and c.ret5 < c.panic["tail_qqq_ret5_max"]:
            tails.append(f"QQQ 前 5 天已经跌了 {abs(c.ret5):.1%}")
        else:
            missing.append("QQQ 前 5 天跌得不够 3%")
        gap = ratio(q.get("open_price"), q.get("prev_close_price"))
        if c.panic["tail_gap_up_then_red"] and gap is not None and gap > 0 and qchange < 0:
            tails.append("今天高开后翻绿")
        else:
            missing.append("不是高开翻绿")
        strong = len(tails) >= c.panic["tail_recommended_met"]
        if len(tails) < c.panic["tail_min_met"]:
            return
        kind = "恐慌确认" if strong else "恐慌触发"

        def _panic_lines(targets: list[str], prefix: str = "") -> list[str]:
            if strong:
                return [
                    f"{prefix}恐慌来了：可以小仓位买 {'、'.join(targets)} 的 Put",
                    "怎么做：买当天到期、略虚值的 Put，仓位按能全亏的钱算，拿到收盘，中途小反弹不走；VIX 涨过 13% 或高过三个月 VIX 就不再加。",
                    f"为什么：{'；'.join(tails)}——这几种情况一起出现，像恐慌刚开始。",
                    "历史：这种时候 QQQ 到收盘再跌 1.5% 以上的日子十次里约一到两次（平时十次不到半次），赚的就是这一两次。",
                    now + board,
                ]
            return [
                f"{prefix}恐慌有苗头，还不够：先别动",
                "怎么做：先不买。再出现一条像恐慌刚开始的情况，我再提醒。",
                f"为什么：现在只有「{tails[0]}」这一条；还差：{'、'.join(missing)}。",
                now + board,
            ]

        if odte_u:
            key = "panic_strong" if strong else "panic_weak"
            if not (not strong and "panic_strong" in self.state["sent"]):
                self.emit(key, at, _panic_lines(odte_u))
                if self.card.v2_active:
                    for u in odte_u:
                        spot = number(quotes.get(u, {}).get("last_price"))
                        cg = self._eval_cost_gate(u, spot, None, None, at.date())
                        self._record_trigger(f"{key}:{u}", at=at, sym=u, playbook="⑦",
                                             rule_id="panic.two_stage", side="做空", kind=kind,
                                             price=spot, stop=None, cost_gate=cg, source="作战卡", card_ref={})

        if v2_u:
            v2_key = "v2:panic_strong" if strong else "v2:panic_weak"
            if not (not strong and "v2:panic_strong" in self.state["sent"]):
                self.emit(v2_key, at, _panic_lines(v2_u, prefix="「投研闭环·试跑 · 剧本⑦」 "), private=True)
                for u in v2_u:
                    meta = c.v2_panic_meta.get(u) or {}
                    spot = number(quotes.get(u, {}).get("last_price"))
                    cg = self._eval_cost_gate(u, spot, None, meta.get("cost_gate_atr"), at.date())
                    self._record_trigger(f"{v2_key}:{u}", at=at, sym=u, playbook="⑦",
                                         rule_id=meta.get("rule_id") or "panic.two_stage", side="做空",
                                         kind=kind, price=spot, stop=None, cost_gate=cg, source="v2",
                                         card_ref=meta.get("card_ref") or {})

    def pin(self, at: datetime, spec: dict, all_bars: dict[str, list[dict]],
            prior_closes: list[float] | None = None) -> None:
        sym = spec["sym"]
        bars = all_bars.get(sym, [])
        if not bars:
            return
        bar = bars[-1]
        state = self.state["pins"].setdefault(sym, {})
        if state.get("last_bar", "") >= bar["time_key"]:
            return
        state["last_bar"] = bar["time_key"]
        if (spec.get("entry") or {}).get("mode") == "level":
            return self.pin_level(at, spec, bars, state, prior_closes)
        is_v2_pin = self.card.v2_active and (spec.get("source") == "v2" or sym in self.card.v2_only_pins)
        if is_v2_pin:
            return self._pin_v2(at, spec, bars, state, all_bars, prior_closes)
        peak_i = max(range(len(bars)), key=lambda i: float(bars[i]["high"]))
        peak = float(bars[peak_i]["high"])
        identity = f"{bars[peak_i]['time_key']}:{peak}"
        if identity != state.get("peak"):
            state.update(peak=identity, armed_at=None)
        low = min(float(b["low"]) for b in bars[peak_i:])
        close, opening = float(bar["close"]), float(bars[0]["open"])
        depth = peak / close - 1
        prev = spec.get("prev_close")
        q = {b["time_key"]: float(b["close"]) for b in all_bars.get("QQQ", [])}
        leg = ratio(q.get(bar["time_key"]), q.get(bars[peak_i]["time_key"]))
        bar_at = datetime.fromisoformat(bar["time_key"]).replace(tzinfo=ET)
        elapsed = (bar_at - bar_at.replace(hour=9, minute=30, second=0)).total_seconds() / 60
        rules = {r["id"]: r for r in self.card.rules["score"]}
        gap = ratio(opening, prev)
        pts = {"仍在开盘价上方": rules["above_open"]["points"] if close >= opening else 0,
               "高开≥3%": rules["gap_up_ge"]["points"] if gap is not None and gap >= rules["gap_up_ge"]["threshold"] else 0,
               "开盘30分钟后": rules["minutes_after_open_ge"]["points"] if elapsed >= rules["minutes_after_open_ge"]["threshold"] else 0,
               "QQQ同期跌>0.4%": rules["qqq_same_window_drop_ge"]["points"] if leg is not None and leg < -rules["qqq_same_window_drop_ge"]["threshold"] else 0}
        score = min(sum(pts.values()), 4)  # spike.reading 的总分上限。
        diag = self.diagnostics.setdefault(sym, {"depth": -1, "max_score": 0})
        diag["max_score"] = max(diag["max_score"], score)
        if depth > diag["depth"]:
            diag.update(depth=depth, score=score, at=bar["time_key"][11:16])
        threshold = number(spec.get("pin_depth_pct"))
        if threshold is None or threshold <= 0:
            return
        prefix = f"pin:{sym}:{identity}"
        arrival = prefix + ":arrived"
        outside = (f"现在已过 {self.card.main_window[1]} 的主要时段，只当提示。"
                   if not self.card.main_window[0] <= bar_at.strftime("%H:%M") <= self.card.main_window[1] else "")
        if state.get("armed_at") is None and depth >= threshold and score >= spec.get("min_score", self.card.rules["min_score"]):
            state["armed_at"] = bar["time_key"]
        if state.get("armed_at") is None:
            return
        if arrival not in self.state["sent"]:
            good = {"仍在开盘价上方": "还在开盘价上方", "高开≥3%": "今天高开 3% 以上", "开盘30分钟后": "开盘已过半小时", "QQQ同期跌>0.4%": "大盘也一起在跌"}
            reasons = "、".join(good[k] for k, v in pts.items() if v)
            hist = ("历史：这种针（跌得够深、条件全齐），30 分钟内先弹 2% 的十次里约七次。" if score >= spec.get("best_score", self.card.rules["best_score"])
                    else "历史：这种针等站回均线再接，十次里约五次先涨 2%，约两次先跌破针底，仓位放小。")
            lines = [f"{sym} 插针了：准备接（买 Call）",
                     f"怎么做：先别进。等 1 分钟 K 线收盘重新站上 1 分钟 MA20 我再提醒「可以接」；进了之后针底 {low:.2f} 跌破就走。",
                     f"为什么：从今天最高点 {peak:.2f} 跌到 {close:.2f}，跌了 {depth:.1%}，超过它平时一天的波动（{threshold:.1%}）"
                     + (f"，而且{reasons}。" if reasons else "。"), hist]
            if spec.get("no_catch_if"):
                lines.append(f"盘前写的不接情况：{spec['no_catch_if']}")
            if outside:
                lines.append(outside)
            self.emit(arrival, at, lines)
            if self.card.v2_active:
                cg = self._eval_cost_gate(sym, close, threshold, spec.get("cost_gate_atr"), at.date())
                self._record_trigger(arrival, at=at, sym=sym, playbook="③",
                                     rule_id=spec.get("rule_id") or "spike.pin_catch",
                                     side="做多", kind="插针了", price=close, stop=low,
                                     cost_gate=cg, source="作战卡", card_ref=spec.get("card_ref") or {})
            return  # 确认必须来自之后的一根已收盘分钟线。
        period = int(self.card.rules["ma"])
        closes = ((prior_closes or [])[-20:] + [float(b["close"]) for b in bars])[-period - 1:]
        if bar["time_key"] <= state["armed_at"] or len(closes) < period + 1:
            return
        ma = sum(closes[-period:]) / period
        before = sum(closes[:-1]) / period
        if closes[-2] <= before and close > ma:
            lines = [f"{sym} 可以接了：1 分钟收盘站回 1 分钟 MA20 了",
                     f"怎么做：买当天到期、略虚值的 Call，进场价约 {close:.2f}；针底 {low:.2f} 跌破就走，{self.card.flat_by} 前全部了结。",
                     f"为什么：这一分钟收在 {close:.2f}，重新站上了 1 分钟 MA20 {ma:.2f}。"]
            if spec.get("no_catch_if"):
                lines.append(f"盘前写的不接情况：{spec['no_catch_if']}")
            if outside:
                lines.append(outside)
            self.emit(prefix + ":confirmed", at, lines)
            if self.card.v2_active:
                cg = self._eval_cost_gate(sym, close, threshold, spec.get("cost_gate_atr"), at.date())
                self._record_trigger(prefix + ":confirmed", at=at, sym=sym, playbook="③",
                                     rule_id=spec.get("rule_id") or "spike.pin_catch",
                                     side="做多", kind="可以接", price=close, stop=low,
                                     cost_gate=cg, source="作战卡", card_ref=spec.get("card_ref") or {})

    def _pin_v2(self, at: datetime, spec: dict, bars: list[dict], state: dict,
                all_bars: dict[str, list[dict]], prior_closes: list[float] | None = None) -> None:
        """v2 ③（M_L3_PIN_MA20_RECLAIM）专用插针判定：100% 对齐 spike_backtest.py / spike.py / judge_pin_entry。"""
        sym = spec["sym"]
        bar = bars[-1]
        close = float(bar["close"])
        opening = float(bars[0]["open"])
        is_v2_only = sym in self.card.v2_only_pins
        source_tag = "v2" if (spec.get("source") == "v2" or is_v2_only) else "作战卡"
        rule_id = spec.get("rule_id") or "spike.pin_catch"
        card_ref = spec.get("card_ref") or {}
        threshold = number(spec.get("pin_depth_pct"))

        if state.get("confirmed_at"):
            conf_prefix = state.get("confirmed_prefix") or f"pin:{sym}:{state.get('armed_identity') or state.get('peak')}"
            if bar["time_key"] > state["confirmed_at"] and (conf_prefix + ":broke") not in self.state["sent"]:
                conf_low = number(state.get("confirmed_low"))
                if conf_low is not None and (float(bar["low"]) <= conf_low or close < conf_low):
                    head = f"「投研闭环·试跑 · 剧本③」 {sym} 跌破针底 {conf_low:.2f}：止损出局" if is_v2_only else f"{sym} 跌破针底 {conf_low:.2f}：止损出局"
                    blines = [head, f"怎么做：针底 {conf_low:.2f} 已跌破，按纪律止损。"]
                    cg = self._eval_cost_gate(sym, close, threshold, spec.get("cost_gate_atr"), at.date())
                    self.emit(conf_prefix + ":broke", at, blines, private=is_v2_only)
                    self._record_trigger(conf_prefix + ":broke", at=at, sym=sym, playbook="③", rule_id=rule_id,
                                         side="做多", kind="跌破针底", price=close, stop=conf_low,
                                         cost_gate=cg, source=source_tag, card_ref=card_ref)
            return

        if len(bars) < 2:
            return

        # 对齐 spike_backtest.py:98-99 / spike.py:64-67 / judge_pin_entry:2074-2081：30m 滚动高点窗口 [p0:i]（不含当前柱 i）
        p0 = max(0, len(bars) - 31)
        peak_i = max(range(p0, len(bars) - 1), key=lambda i: float(bars[i]["high"]))
        peak = float(bars[peak_i]["high"])
        identity = f"{bars[peak_i]['time_key']}:{peak}"
        low_leg = min(float(b["low"]) for b in bars[peak_i:])
        depth = (peak / low_leg - 1.0) if low_leg > 0 else 0.0

        prev = spec.get("prev_close")
        q = {b["time_key"]: float(b["close"]) for b in all_bars.get("QQQ", [])}
        leg = ratio(q.get(bar["time_key"]), q.get(bars[peak_i]["time_key"]))
        bar_at = datetime.fromisoformat(bar["time_key"]).replace(tzinfo=ET)
        elapsed = (bar_at - bar_at.replace(hour=9, minute=30, second=0)).total_seconds() / 60
        rules = {r["id"]: r for r in self.card.rules["score"]}
        gap = ratio(opening, prev)
        pts = {"仍在开盘价上方": rules["above_open"]["points"] if close >= opening else 0,
               "高开≥3%": rules["gap_up_ge"]["points"] if gap is not None and gap >= rules["gap_up_ge"]["threshold"] else 0,
               "开盘30分钟后": rules["minutes_after_open_ge"]["points"] if elapsed >= rules["minutes_after_open_ge"]["threshold"] else 0,
               "QQQ同期跌>0.4%": rules["qqq_same_window_drop_ge"]["points"] if leg is not None and leg <= -rules["qqq_same_window_drop_ge"]["threshold"] else 0}
        score = min(sum(pts.values()), 4)
        diag = self.diagnostics.setdefault(sym, {"depth": -1, "max_score": 0})
        diag["max_score"] = max(diag["max_score"], score)
        if depth > diag["depth"]:
            diag.update(depth=depth, score=score, at=bar["time_key"][11:16])
        if threshold is None or threshold <= 0:
            return

        if state.get("armed_at") is None:
            state.update(peak=identity, peak_px=peak)
            if depth >= threshold and score >= spec.get("min_score", self.card.rules["min_score"]):
                state["armed_at"] = bar["time_key"]
                state["armed_identity"] = identity
                state["pin_low"] = low_leg
            else:
                return
        else:
            prev_pin_low = number(state.get("pin_low"))
            state["pin_low"] = min(prev_pin_low if prev_pin_low is not None else low_leg, float(bar["low"]))

        active_identity = state.get("armed_identity") or state.get("peak") or identity
        pin_low = float(state["pin_low"])
        prefix = f"pin:{sym}:{active_identity}"
        arrival = prefix + ":arrived"
        outside = (f"现在已过 {self.card.main_window[1]} 的主要时段，只当提示。"
                   if not self.card.main_window[0] <= bar_at.strftime("%H:%M") <= self.card.main_window[1] else "")

        if arrival not in self.state["sent"]:
            good = {"仍在开盘价上方": "还在开盘价上方", "高开≥3%": "今天高开 3% 以上", "开盘30分钟后": "开盘已过半小时", "QQQ同期跌>0.4%": "大盘也一起在跌"}
            reasons = "、".join(good[k] for k, v in pts.items() if v)
            hist = ("历史：这种针（跌得够深、条件全齐），30 分钟内先弹 2% 的十次里约七次。" if score >= spec.get("best_score", self.card.rules["best_score"])
                    else "历史：这种针等站回均线再接，十次里约五次先涨 2%，约两次先跌破针底，仓位放小。")
            head = f"「投研闭环·试跑 · 剧本③」 {sym} 插针了：准备接（买 Call）" if is_v2_only else f"{sym} 插针了：准备接（买 Call）"
            lines = [head,
                     f"怎么做：先别进。等 1 分钟 K 线收盘重新站上 1 分钟 MA20 我再提醒「可以接」；进了之后针底 {pin_low:.2f} 跌破就走。",
                     f"为什么：从最近高点 {peak:.2f} 最低跌到 {low_leg:.2f}，回落 {depth:.1%}，超过它平时一天的波动（{threshold:.1%}）"
                     + (f"，而且{reasons}。" if reasons else "。"), hist]
            if spec.get("no_catch_if"):
                lines.append(f"盘前写的不接情况：{spec['no_catch_if']}")
            if outside:
                lines.append(outside)
            cg = self._eval_cost_gate(sym, close, threshold, spec.get("cost_gate_atr"), at.date())
            if is_v2_only or spec.get("cost_gate_atr") is not None:
                lines.append(_format_cost_gate(cg))
            self.emit(arrival, at, lines, private=is_v2_only)
            self._record_trigger(arrival, at=at, sym=sym, playbook="③", rule_id=rule_id,
                                 side="做多", kind="插针了", price=close, stop=round(pin_low, 4),
                                 cost_gate=cg, source=source_tag, card_ref=card_ref)
            return  # 确认必须来自之后的一根已收盘分钟线。

        period = int(self.card.rules["ma"])
        closes = ((prior_closes or [])[-period:] + [float(b["close"]) for b in bars])[-period - 1:]
        if bar["time_key"] <= state["armed_at"] or len(closes) < period + 1:
            return
        ma = sum(closes[-period:]) / period
        before = sum(closes[:-1]) / period
        if closes[-2] <= before and close > ma:
            entry_px = round(close, 4)
            stop_px = round(pin_low, 4)
            head = f"「投研闭环·试跑 · 剧本③」 {sym} 可以接了：1 分钟收盘站回 1 分钟 MA20 了" if is_v2_only else f"{sym} 可以接了：1 分钟收盘站回 1 分钟 MA20 了"
            lines = [head,
                     f"怎么做：买当天到期、略虚值的 Call，进场价约 {close:.2f}；针底 {pin_low:.2f} 跌破就走，{self.card.flat_by} 前全部了结。",
                     f"为什么：这一分钟收在 {close:.2f}，重新站上了 1 分钟 MA20 {ma:.2f}。"]
            if spec.get("no_catch_if"):
                lines.append(f"盘前写的不接情况：{spec['no_catch_if']}")
            if outside:
                lines.append(outside)
            cg = self._eval_cost_gate(sym, close, threshold, spec.get("cost_gate_atr"), at.date())
            if is_v2_only or spec.get("cost_gate_atr") is not None:
                lines.append(_format_cost_gate(cg))
            self.emit(prefix + ":confirmed", at, lines, private=is_v2_only)
            state["confirmed_at"] = bar["time_key"]
            state["confirmed_low"] = stop_px
            state["confirmed_identity"] = active_identity
            state["confirmed_prefix"] = prefix
            self._record_trigger(prefix + ":confirmed", at=at, sym=sym, playbook="③", rule_id=rule_id,
                                 side="做多", kind="可以接", price=entry_px, stop=stop_px,
                                 cost_gate=cg, source=source_tag, card_ref=card_ref)

    def pin_level(self, at: datetime, spec: dict, bars: list[dict], state: dict,
                  prior_closes: list[float] | None = None) -> None:
        """按剧本进（WQ 2026-11-09）：守住位 + 回到 VWAP 附近 + 1 分钟收盘重新站上 1 分钟 MA20。
        三条提醒各一天一次：破位不接 / 到位准备接 / 可以接。和日内卡、决策面板用同一份 entry。"""
        sym, entry = spec["sym"], spec.get("entry") or {}
        hold = number(entry.get("hold_level")) or number(spec.get("prev_close"))
        wrong = number(entry.get("wrong_level"))
        bar = bars[-1]
        close, low = float(bar["close"]), float(bar["low"])
        vol = sum(float(b.get("volume") or 0) for b in bars)
        tov = sum(float(b.get("turnover") or 0) for b in bars)
        vwap = (tov / vol) if vol > 0 and tov > 0 else (
            sum((float(b["high"]) + float(b["low"]) + float(b["close"])) / 3 * float(b.get("volume") or 1) for b in bars)
            / max(1.0, sum(float(b.get("volume") or 1) for b in bars)))
        bar_at = datetime.fromisoformat(bar["time_key"]).replace(tzinfo=ET)
        outside = (f"现在已过 {self.card.main_window[1]} 的主要时段，只当提示。"
                   if not self.card.main_window[0] <= bar_at.strftime("%H:%M") <= self.card.main_window[1] else "")
        is_v2_only = sym in self.card.v2_only_pins
        source_tag = "v2" if is_v2_only else "作战卡"
        rule_id = spec.get("rule_id") or "spike.pin_catch"
        card_ref = spec.get("card_ref") or {}
        threshold = number(spec.get("pin_depth_pct"))
        prefix = f"lvl:{sym}"
        if (wrong and close < wrong) or (not wrong and hold and close < hold):
            broken = wrong or hold
            if prefix + ":broke" not in self.state["sent"]:
                head = f"「投研闭环·试跑 · 剧本③」 {sym} 跌破 {broken:.2f} 了：今天不接" if is_v2_only else f"{sym} 跌破 {broken:.2f} 了：今天不接"
                lines = [head,
                         "怎么做：不买；已经拿着的按止损走。",
                         f"为什么：盘前写的进法是守住 {broken:.2f} 再接，这一分钟收在 {close:.2f}，守不住就是剧本破了。"]
                if spec.get("no_catch_if"):
                    lines.append(f"盘前写的不接情况：{spec['no_catch_if']}")
                self.emit(prefix + ":broke", at, lines, private=is_v2_only)
                cg = self._eval_cost_gate(sym, close, threshold, spec.get("cost_gate_atr"), at.date())
                self._record_trigger(prefix + ":broke", at=at, sym=sym, playbook="③", rule_id=rule_id,
                                     side="做多", kind="剧本破了", price=close, stop=broken,
                                     cost_gate=cg, source=source_tag, card_ref=card_ref)
            state["armed_at"] = None
            return
        if prefix + ":broke" in self.state["sent"]:
            return   # 破过位，当天不再喊接
        if wrong and hold and close < hold:
            state["armed_at"] = None
            return
        if state.get("armed_at") is None and len(bars) >= 2 and low <= vwap * 1.0015 and (not hold or close >= hold):
            state["armed_at"], state["pull_low"] = bar["time_key"], low
            head = f"「投研闭环·试跑 · 剧本③」 {sym} 回到 VWAP 附近了：准备接（买 Call）" if is_v2_only else f"{sym} 回到 VWAP 附近了：准备接（买 Call）"
            lines = [head,
                     f"怎么做：先别进。等 1 分钟 K 线收盘重新站上 1 分钟 MA20 我再提醒「可以接」；跌破 {hold:.2f} 就不做。" if hold else
                     "怎么做：先别进。等 1 分钟 K 线收盘重新站上 1 分钟 MA20 我再提醒「可以接」。",
                     f"为什么：价格回到 VWAP {vwap:.2f} 附近" + (f"、还守着 {hold:.2f}" if hold else "") + "，这是盘前写的进法：剧本里回落本来就该浅，不等深针。"]
            if entry.get("text"):
                lines.append(f"盘前原话：{entry['text']}")
            if outside:
                lines.append(outside)
            self.emit(prefix + ":arrived", at, lines, private=is_v2_only)
            cg = self._eval_cost_gate(sym, close, threshold, spec.get("cost_gate_atr"), at.date())
            self._record_trigger(prefix + ":arrived", at=at, sym=sym, playbook="③", rule_id=rule_id,
                                 side="做多", kind="插针了", price=close, stop=low,
                                 cost_gate=cg, source=source_tag, card_ref=card_ref)
            return
        if state.get("armed_at") is None:
            return
        state["pull_low"] = min(float(state.get("pull_low") or low), low)
        period = int(self.card.rules["ma"])
        closes = ((prior_closes or [])[-20:] + [float(b["close"]) for b in bars])[-period - 1:]
        if bar["time_key"] <= state["armed_at"] or len(closes) < period + 1:
            return
        ma = sum(closes[-period:]) / period
        before = sum(closes[:-1]) / period
        if closes[-2] <= before and close > ma and close >= vwap and prefix + ":confirmed" not in self.state["sent"]:
            stop = float(state["pull_low"])
            head = f"「投研闭环·试跑 · 剧本③」 {sym} 可以接了：1 分钟收盘站回 1 分钟 MA20 和 VWAP 了" if is_v2_only else f"{sym} 可以接了：1 分钟收盘站回 1 分钟 MA20 和 VWAP 了"
            lines = [head,
                     f"怎么做：买当天到期、略虚值的 Call，进场价约 {close:.2f}；回踩低点 {stop:.2f} 跌破就走，{self.card.flat_by} 前全部了结。",
                     f"为什么：这一分钟收在 {close:.2f}，重新站上 1 分钟 MA20 {ma:.2f} 和 VWAP {vwap:.2f}" + (f"，也站回了 {hold:.2f}。" if hold else "。")]
            if spec.get("no_catch_if"):
                lines.append(f"盘前写的不接情况：{spec['no_catch_if']}")
            if outside:
                lines.append(outside)
            self.emit(prefix + ":confirmed", at, lines, private=is_v2_only)
            cg = self._eval_cost_gate(sym, close, threshold, spec.get("cost_gate_atr"), at.date())
            self._record_trigger(prefix + ":confirmed", at=at, sym=sym, playbook="③", rule_id=rule_id,
                                 side="做多", kind="可以接", price=close, stop=stop,
                                 cost_gate=cg, source=source_tag, card_ref=card_ref)

    def finalize_day(self, at: datetime) -> None:
        if not self.card.v2_active:
            return
        triggered = set(self.state.get("triggered", []))
        watched: list[tuple[str, str, str, str, float | None, str, dict]] = []
        seen_pairs: set[tuple[str, str]] = set()
        for pb in self.card.v2_playbooks:
            sym = pb["sym"]
            pb_code = str(pb.get("playbook") or "")
            if (sym, pb_code) not in seen_pairs:
                seen_pairs.add((sym, pb_code))
                watched.append((sym, pb_code, str(pb.get("rule_id") or ""), str(pb.get("side") or ""),
                                number(pb.get("cost_gate_atr")), pb.get("source") or "v2", pb.get("card_ref") or {}))
        for pin in self.card.pins:
            sym = pin["sym"]
            if (sym, "③") not in seen_pairs:
                seen_pairs.add((sym, "③"))
                src = "v2" if sym in self.card.v2_only_pins else "作战卡"
                watched.append((sym, "③", str(pin.get("rule_id") or "spike.pin_catch"), "做多",
                                number(pin.get("cost_gate_atr")), src, pin.get("card_ref") or {}))
        for u in self.card.underlyings:
            if (u, "⑦") not in seen_pairs:
                seen_pairs.add((u, "⑦"))
                src = "v2" if u in self.card.v2_only_underlyings else "作战卡"
                meta = self.card.v2_panic_meta.get(u) or {}
                watched.append((u, "⑦", str(meta.get("rule_id") or "panic.two_stage"), "做空",
                                number(meta.get("cost_gate_atr")), src, meta.get("card_ref") or {}))
        for sym, pb_code, rule_id, side, gate, src, card_ref in watched:
            if f"{sym}:{pb_code}" in triggered or sym in triggered:
                continue
            cg = {"straddle": None, "gate": gate, "是否过门": "没取到"}
            self._record_trigger(
                f"notrig:{sym}:{pb_code}",
                at=at,
                sym=sym,
                playbook=pb_code,
                rule_id=rule_id,
                side=side,
                kind="当天没触发",
                price=None,
                stop=None,
                cost_gate=cg,
                source=src,
                card_ref=card_ref,
            )
        self.save()


def rth(rows: list[dict], day: date, before: str | None = None) -> list[dict]:
    start, end = f"{day} 09:30:00", f"{day} {close_hm(day)}:00"
    return sorted((r for r in rows if start < r["time_key"] <= end and (before is None or r["time_key"] < before)),
                  key=lambda r: r["time_key"])


def _latest_prior_day_close(sym: str, day: date, mdir: Path) -> float | None:
    sym_dir = mdir / sym
    if not sym_dir.is_dir():
        return None
    day_str = str(day)
    candidates = sorted(
        p for p in sym_dir.iterdir()
        if p.is_file() and re.fullmatch(r"\d{4}-\d{2}-\d{2}\.json", p.name) and p.stem < day_str
    )
    if not candidates:
        return None
    prev_path = candidates[-1]
    try:
        rows = sorted(json.loads(prev_path.read_text(encoding="utf-8")), key=lambda r: r["time_key"])
    except (OSError, ValueError, TypeError, KeyError):
        return None
    if not rows:
        return None
    prev_d = date.fromisoformat(prev_path.stem)
    rth_rows = rth(rows, prev_d)
    target_rows = rth_rows or rows
    return number(target_rows[-1].get("close"))


def _atr_from_minutes_dir(sym: str, day: date, mdir: Path) -> float | None:
    sym_dir = mdir / sym
    if not sym_dir.is_dir():
        return None
    day_str = str(day)
    candidates = sorted(
        p for p in sym_dir.iterdir()
        if p.is_file() and re.fullmatch(r"\d{4}-\d{2}-\d{2}\.json", p.name) and p.stem < day_str
    )[-15:]
    if len(candidates) < 2:
        return None
    daily_stats: list[tuple[float, float, float]] = []
    for p in candidates:
        try:
            rows = sorted(json.loads(p.read_text(encoding="utf-8")), key=lambda r: r["time_key"])
        except (OSError, ValueError, TypeError, KeyError):
            continue
        prev_d = date.fromisoformat(p.stem)
        target = rth(rows, prev_d) or rows
        if not target:
            continue
        hi = max(float(r["high"]) for r in target)
        lo = min(float(r["low"]) for r in target)
        cl = float(target[-1]["close"])
        daily_stats.append((hi, lo, cl))
    if len(daily_stats) < 2:
        return None
    ranges = [
        (daily_stats[i][0] - daily_stats[i][1]) / daily_stats[i - 1][2]
        for i in range(1, len(daily_stats))
        if daily_stats[i - 1][2] > 0
    ]
    return (sum(ranges) / len(ranges)) if ranges else None


def _is_recent_daily(rows: list[dict], day: date) -> bool:
    if not rows:
        return False
    tk = str(rows[-1].get("time_key") or "")[:10]
    if not tk:
        return True  # 合成单测里无 time_key 的条目视作有效昨收
    try:
        return (day - date.fromisoformat(tk)).days <= 7
    except ValueError:
        return False


def replay(card: Card, daily: dict[str, list[dict]], pool: list[str],
           minutes_dir: Path | None = None) -> None:
    mdir = minutes_dir or MINUTES
    v2_mode = bool(minutes_dir is not None or card.v2_active)
    watch_syms = {"QQQ", *pool, *(p["sym"] for p in card.pins), *(p["sym"] for p in card.attack_puts)}
    if card.v2_active:
        watch_syms.update(pb["sym"] for pb in card.v2_playbooks)
        watch_syms.update(sw["sym"] for sw in card.mc_switches)
        watch_syms.update(card.underlyings)
    series, prior_closes = {}, {}
    premarket_closes: dict[str, float] = {}
    for sym in watch_syms:
        path = mdir / sym / f"{card.day}.json"
        rows = sorted(json.loads(path.read_text()), key=lambda r: r["time_key"]) if path.exists() else []
        pre_rows = [r for r in rows if r["time_key"] < f"{card.day} 09:30:00"]
        prior_closes[sym] = [float(r["close"]) for r in pre_rows[-20:]]
        if pre_rows:
            c_pre = number(pre_rows[-1].get("close"))
            if c_pre is not None:
                premarket_closes[sym] = c_pre
        series[sym] = rth(rows, card.day)

    vixy, prior = [], []
    vixy_csv = DATA_DIR / "research" / "vixy_1m.csv"
    if vixy_csv.exists():
        with vixy_csv.open() as fh:
            for row in csv.DictReader(fh):
                stamp = row["time_key"]
                if "09:30:00" <= stamp[11:19] <= "16:00:00":
                    if stamp[:10] == str(card.day):
                        vixy.append({k: v if k == "time_key" else float(v) for k, v in row.items()})
                    elif stamp[:10] < str(card.day) and (not prior or stamp > prior[0]):
                        prior = [stamp, float(row["close"])]
    elif not v2_mode:
        vixy_csv.open()  # 保持未传 --minutes-dir 且未启用 v2 时缺文件的原报错

    if not vixy and v2_mode:
        vixy_json = mdir / "VIXY" / f"{card.day}.json"
        if vixy_json.exists():
            vixy_rows = sorted(json.loads(vixy_json.read_text()), key=lambda r: r["time_key"])
            pre_v = [r for r in vixy_rows if r["time_key"] < f"{card.day} 09:30:00"]
            if pre_v and number(pre_v[-1].get("close")) is not None:
                premarket_closes["VIXY"] = float(pre_v[-1]["close"])
            series["VIXY"] = rth(vixy_rows, card.day)
        else:
            series["VIXY"] = []
    else:
        series["VIXY"] = rth(vixy, card.day)

    if not v2_mode:
        previous = {s: float(rows[-1]["close"]) for s, rows in daily.items() if rows}
        if "VIXY" not in previous and prior:
            previous["VIXY"] = prior[1]
    else:
        previous = {}
        pb_prev = {pb["sym"]: number(pb.get("prev_close")) for pb in card.v2_playbooks if number(pb.get("prev_close")) is not None}
        pin_prev = {p["sym"]: number(p.get("prev_close")) for p in card.pins if number(p.get("prev_close")) is not None}
        all_prev_syms = set(series) | set(daily) | set(pb_prev) | set(pin_prev) | {"QQQ", "VIXY"}
        for sym in all_prev_syms:
            d_rows = daily.get(sym, [])
            if _is_recent_daily(d_rows, card.day):
                previous[sym] = float(d_rows[-1]["close"])
                continue
            prev_file_close = _latest_prior_day_close(sym, card.day, mdir)
            if prev_file_close is not None:
                previous[sym] = prev_file_close
                continue
            if sym == "VIXY" and prior and _is_recent_daily([{"time_key": prior[0]}], card.day):
                previous[sym] = prior[1]
                continue
            if sym in premarket_closes:
                previous[sym] = premarket_closes[sym]
                continue
            if sym in pb_prev:
                previous[sym] = float(pb_prev[sym])
                continue
            if sym in pin_prev:
                previous[sym] = float(pin_prev[sym])
                continue
            if sym == "QQQ" and card.odte_qqq_close is not None:
                previous[sym] = float(card.odte_qqq_close)
                continue
            if d_rows:
                previous[sym] = float(d_rows[-1]["close"])
            elif sym == "VIXY" and prior:
                previous[sym] = prior[1]

    if not series["VIXY"] or not series["QQQ"] or any(s not in previous for s in ("QQQ", "VIXY")):
        raise ValueError("回放缺少 VIXY、QQQ 当日分钟线或昨收，无法可靠判断")
    for p in card.pins:
        if p.get("prev_close") and (not v2_mode or _is_recent_daily(daily.get(p["sym"], []), card.day)):
            previous[p["sym"]] = p["prev_close"]
        elif p.get("prev_close") is None and p["sym"] in previous:
            p["prev_close"] = previous[p["sym"]]
        elif p.get("prev_close") is not None and p["sym"] not in previous:
            previous[p["sym"]] = p["prev_close"]
        if v2_mode and p.get("pin_depth_pct") is None:
            atr_m = _atr_from_minutes_dir(p["sym"], card.day, mdir)
            if atr_m is not None:
                p["pin_depth_pct"] = atr_m
    for pb in card.v2_playbooks:
        if number(pb.get("prev_close")) is None and pb["sym"] in previous:
            pb["prev_close"] = previous[pb["sym"]]
        if number(pb.get("atr")) is None and v2_mode:
            atr_m = _atr_from_minutes_dir(pb["sym"], card.day, mdir)
            if atr_m is not None:
                pb["atr"] = atr_m

    events = {}
    for sym, rows in series.items():
        for row in rows:
            events.setdefault(row["time_key"], {})[sym] = row
    seen = {s: [] for s in series}
    totals = {s: [0.0, 0.0] for s in series}
    tg = Telegram(True)
    engine = Engine(card, tg.send, pool, note=lambda m: print(m, flush=True), send_private=tg.send_private)
    engine.startup(datetime.combine(card.day, datetime.min.time(), ET).replace(hour=9, minute=25))
    last_dt = datetime.combine(card.day, datetime.min.time(), ET).replace(hour=16, minute=0)
    for stamp, changes in sorted(events.items()):
        quotes = {}
        for sym, row in changes.items():
            seen[sym].append(row)
            volume = float(row["volume"])
            totals[sym][0] += volume
            totals[sym][1] += (float(row["high"]) + float(row["low"]) + float(row["close"])) / 3 * volume
            quotes[sym] = dict(last_price=row["close"], prev_close_price=previous.get(sym),
                               open_price=series[sym][0]["open"], volume=totals[sym][0], turnover=totals[sym][1])
        last_dt = datetime.fromisoformat(stamp).replace(tzinfo=ET)
        engine.step(last_dt, quotes,
                    {s: rows for s, rows in seen.items() if rows and rows[-1]["time_key"] == stamp}, prior_closes)
    engine.finalize_day(last_dt)
    if not engine.count:
        print("当日无触发")
    vmax = max(float(b["high"]) for b in series["VIXY"]) / previous["VIXY"] - 1
    qmin = min(float(b["low"]) for b in series["QQQ"]) / previous["QQQ"] - 1
    print(f"{card.day} 回放结束：提醒 {engine.count} 条；当天 VIXY 最大涨幅 {pct(vmax)}；QQQ 最低相对昨收 {pct(qmin)}")
    for p in card.pins:
        d = engine.diagnostics.get(p["sym"])
        detail = (f"最大回落 {d['depth']:.2%}（{d['at']}，当时 {d['score']}/4 分），最高 {d['max_score']}/4 分"
                  if d else "缺少当日分钟线")
        print(f"接针判断 {p['sym']}：阈值 {pct(number(p.get('pin_depth_pct')))}，门槛 {p.get('min_score', card.rules['min_score'])} 分；{detail}")


class LiveFeed:
    def __init__(self, pins: list[dict], pool: list[str], extra_subs: list[str] | None = None):
        self.ctx = None
        sub_syms = sorted({"QQQ", *(p["sym"] for p in pins), *(extra_subs or ())})
        self.subscribed = [f"US.{s}" for s in sub_syms]
        self.codes = [f"US.{s}" for s in sorted({"QQQ", "VIXY", *pool, *sub_syms})]
        self._straddle_cache: dict[tuple[str, date], tuple[float, float | None]] = {}
        try:
            with socket.create_connection(("127.0.0.1", 11111), timeout=3):
                pass
        except OSError as exc:
            raise RuntimeError(f"无法连接 OpenD 127.0.0.1:11111（{type(exc).__name__}）；请检查 OpenD 与本机网络权限") from None
        from futu import OpenQuoteContext, SubType, KLType, RET_OK
        self.ok, self.ktype = RET_OK, KLType.K_1M
        try:
            self.ctx = OpenQuoteContext(host="127.0.0.1", port=11111)
            ret, _ = self.ctx.subscribe(self.subscribed, [SubType.K_1M])
            if ret != RET_OK:
                raise RuntimeError("OpenD 一分钟线订阅失败，请检查行情权限或订阅额度")
        except Exception:
            self.close()
            raise

    def close(self) -> None:
        if self.ctx is not None:
            self.ctx.close()
            self.ctx = None

    def straddle_price(self, sym: str, spot: float, today: date) -> float | None:
        """按 odds.py:52-78, 217-219 取当期平值跨式卖价（call_ask + put_ask），带单标的缓存与异常兜底。"""
        if self.ctx is None or spot <= 0:
            return None
        key = (sym, today)
        now_m = time.monotonic()
        cached = self._straddle_cache.get(key)
        if cached is not None and now_m - cached[0] < 60.0:
            return cached[1]
        val: float | None = None
        try:
            today_str = today.isoformat()
            ret, ex = self.ctx.get_option_expiration_date(f"US.{sym}")
            if ret == self.ok and ex is not None and not ex.empty:
                dates = sorted(x for x in ex["strike_time"] if str(x) >= today_str)
                if dates:
                    exp = str(dates[0])
                    ret_c, ch = self.ctx.get_option_chain(f"US.{sym}", start=exp, end=exp)
                    if ret_c == self.ok and ch is not None and not ch.empty:
                        picked: dict[str, str] = {}
                        for kind in ("CALL", "PUT"):
                            sub = ch[ch["option_type"] == kind]
                            ks = sorted(set(sub["strike_price"]))
                            if ks:
                                k_atm = min(ks, key=lambda x: abs(float(x) - spot))
                                picked[kind] = str(sub[sub["strike_price"] == k_atm]["code"].iloc[0])
                        if "CALL" in picked and "PUT" in picked:
                            ret_q, qdf = self.ctx.get_market_snapshot([picked["CALL"], picked["PUT"]])
                            if ret_q == self.ok and qdf is not None and not qdf.empty:
                                qmap = {r["code"]: r for r in qdf.to_dict(orient="records")}
                                c_row = qmap.get(picked["CALL"], {})
                                p_row = qmap.get(picked["PUT"], {})
                                fresh_from = f"{today_str} 07:30"
                                c_upd = str(c_row.get("update_time") or "")
                                p_upd = str(p_row.get("update_time") or "")
                                stale = (bool(c_upd) and c_upd < fresh_from) or (bool(p_upd) and p_upd < fresh_from)
                                c_ask = number(c_row.get("ask_price"))
                                p_ask = number(p_row.get("ask_price"))
                                if not stale and c_ask is not None and p_ask is not None and c_ask > 0 and p_ask > 0:
                                    val = float(c_ask + p_ask)
        except Exception:  # noqa: BLE001
            val = None
        self._straddle_cache[key] = (now_m, val)
        return val

    def poll(self, at: datetime) -> tuple[dict, dict, dict]:
        quotes, bars, prior_closes = {}, {}, {}
        for offset in range(0, len(self.codes), 400):
            ret, frame = self.ctx.get_market_snapshot(self.codes[offset:offset + 400])
            if ret != self.ok:
                raise RuntimeError("OpenD 快照失败，本轮跳过；请检查行情权限和连接")
            quotes.update({r["code"].removeprefix("US."): r for r in frame.to_dict(orient="records")})
        if any(s not in quotes for s in ("QQQ", "VIXY")):
            raise RuntimeError("OpenD 快照缺少 QQQ 或 VIXY，本轮跳过")
        for code in self.subscribed:
            ret, frame = self.ctx.get_cur_kline(code, 400, self.ktype)
            if ret != self.ok:
                raise RuntimeError(f"{code} 一分钟线读取失败，本轮跳过")
            sym = code.removeprefix("US.")
            rows = sorted(frame.to_dict(orient="records"), key=lambda r: r["time_key"])
            prior_closes[sym] = [float(r["close"]) for r in rows if r["time_key"] < f"{at.date()} 09:30:00"][-20:]
            bars[sym] = rth(rows, at.date(), before=at.strftime("%Y-%m-%d %H:%M:00"))
        return quotes, bars, prior_closes


def _grab_in_background(day: date) -> None:
    """趁期权还没到期，把卡上用到的期权和标的的一分钟线存下来。放后台线程、自己开连接：卡住或失败都不影响提醒这一轮。"""
    import threading

    def work() -> None:
        try:
            from . import recon
            recon.grab(day)
        except Exception as exc:  # noqa: BLE001
            log(f"收盘前取数没成（{type(exc).__name__}），收盘对账的期权倍数可能留空")

    threading.Thread(target=work, name="recon-grab", daemon=True).start()


def live(card: Card, pool: list[str], dry: bool, once: bool) -> None:
    tg = Telegram(dry)
    feed = None
    engine = Engine(
        card, tg.send, pool, persistent=not dry,
        note=(lambda m: print(m, flush=True)) if dry else None,
        send_private=tg.send_private,
        straddle_lookup=lambda sym, spot, d: feed.straddle_price(sym, spot, d) if feed is not None else None,
    )
    vix_at = None
    seen_mtime = card_mtime(card.day)
    seen_wmtime = watch_mtime(card.day)
    recon_done = {"freeze": dry or once, "grab": dry or once}   # 收盘对账的两件顺手活：开盘留底、收盘前存分钟线
    c_hm, g_hm = close_hm(card.day), grab_hm(card.day)          # 全天市 16:00 / 15:54，半日市 13:00 / 12:54
    try:
        while True:
            now = datetime.now(ET)
            hm = now.strftime("%H:%M")
            if not once and (now.date() != card.day or hm >= c_hm):
                engine.finalize_day(now)
                return
            if not once and hm < "09:25":
                time.sleep(min(60, (now.replace(hour=9, minute=25, second=0, microsecond=0) - now).total_seconds()))
                continue
            started = time.monotonic()
            # river 11-10：改判后 odte_card 重画了日内卡 → 按文件改动时间重读；名单变了换订阅并在群里说一行
            mtime = card_mtime(card.day)
            wmtime = watch_mtime(card.day)
            need_reload = False
            reload_ts = 0.0
            if mtime is not None and mtime != seen_mtime and time.time() - mtime >= CARD_SETTLE_SECONDS:
                seen_mtime = mtime
                need_reload = True
                reload_ts = mtime
            if wmtime is not None and wmtime != seen_wmtime and time.time() - wmtime >= CARD_SETTLE_SECONDS:
                seen_wmtime = wmtime
                need_reload = True
                reload_ts = max(reload_ts, wmtime)
            elif wmtime is None and seen_wmtime is not None:
                seen_wmtime = None
                need_reload = True
                reload_ts = max(reload_ts, time.time())
            if need_reload:
                if refresh_card(engine, card.day, now, reload_ts) and feed is not None:
                    feed.close()
                    feed = None
                card = engine.card
            live_state = vixlive_state()          # 本机 VIX 看板：每轮都读（便宜），说法与看板一致
            if live_state:
                engine.update_vix(live_state)
                vix_at = now
            elif vix_at is None or (now - vix_at).total_seconds() >= 300:
                if vix_at is None:
                    engine.update_vix(fetch_vix(card))
                else:
                    q, q3 = cboe_quote("VIX"), cboe_quote("VIX3M")
                    if q and q3:
                        info = vix_stage(q[0], q3[0], None, delayed=True)
                        info.update(vix=q[0], vix3m=q3[0], vix_prev=q[1], source="Cboe 延迟报价", asof=now.isoformat(),
                                    narrowing=engine.vix.get("narrowing"))
                        engine.update_vix(info)
                vix_at = now
            engine.startup(now)
            if not recon_done["freeze"] and hm >= "09:30":
                try:   # 把开盘这一刻的卡留一份；卡还没出就下一轮再试；失败不影响提醒
                    from . import recon
                    recon_done["freeze"] = recon.freeze(card.day) is not None
                except Exception as exc:  # noqa: BLE001
                    recon_done["freeze"] = True
                    log(f"开盘留底没成（{type(exc).__name__}），收盘对账会用盘上那版卡")
            try:
                if feed is None:
                    extra_subs = card.v2_k1m_syms if card.v2_active else [p["sym"] for p in card.attack_puts]
                    feed = LiveFeed(card.pins, pool, extra_subs=extra_subs) if extra_subs else LiveFeed(card.pins, pool)
                quotes, bars, prior_closes = feed.poll(now)
                if not recon_done["grab"] and hm >= g_hm:
                    recon_done["grab"] = True
                    _grab_in_background(card.day)
                summary = f"一轮快照 {now:%Y-%m-%d %H:%M:%S %Z}：" + "；".join(
                    f"{s} {quotes[s]['last_price']}（相对昨收 {pct(ratio(quotes[s]['last_price'], quotes[s].get('prev_close_price')))}）"
                    for s in ("VIXY", "QQQ"))
                print(summary, flush=True)
                log(summary)
                engine.step(now, quotes, bars, prior_closes)
            except Exception as exc:
                # Telegram 的异常已在其内部吞掉；此处仅输出本模块生成的行情错误。
                message = str(exc) if isinstance(exc, RuntimeError) else f"数据轮询失败（{type(exc).__name__}），本轮跳过"
                log(message)
                print(message, flush=True)
                if once:
                    raise SystemExit(1) from None
                if feed:
                    feed.close()
                    feed = None
            if once:
                return
            remaining = max(0, 60 - (time.monotonic() - started))
            until_close = (now.replace(hour=int(c_hm[:2]), minute=int(c_hm[3:5]), second=0, microsecond=0) - datetime.now(ET)).total_seconds()
            time.sleep(max(0, min(remaining, until_close)))
    finally:
        if feed:
            feed.close()


def cmd_alerts(args) -> None:
    try:
        if args.pins is not None and not args.replay:
            raise ValueError("--pins 只用于离线回放")
        if getattr(args, "minutes_dir", None) is not None and not args.replay:
            raise ValueError("--minutes-dir 只用于离线回放")
        if not args.replay and not args.once and not is_trading_day(datetime.now(ET).date()):
            log("美股休市，盘中提醒今天不启动")
            print("美股休市，盘中提醒今天不启动")
            return
        if not args.replay and not args.once:
            # 提前启动时到 09:25 才读卡，避免把早晨尚未生成的日内卡判为全天缺失。
            while datetime.now(ET).strftime("%H:%M") < "09:25":
                now = datetime.now(ET)
                time.sleep(min(60, (now.replace(hour=9, minute=25, second=0, microsecond=0) - now).total_seconds()))
        day = date.fromisoformat(args.replay) if args.replay else datetime.now(ET).date()
        card = load_card(day, parse_pins(args.pins))
        daily = daily_context(card)
        minutes_dir = Path(args.minutes_dir).expanduser() if getattr(args, "minutes_dir", None) else None
        pool = symbols_pool(minutes_dir=minutes_dir)
        if args.replay:
            replay(card, daily, pool, minutes_dir=minutes_dir)
        else:
            live(card, pool, args.dry_run, args.once)
    except (OSError, ValueError) as exc:
        message = f"盘中提醒无法启动：{type(exc).__name__}；请检查输入文件、参数和状态文件"
        if isinstance(exc, ValueError):
            message += f"（{exc}）"
        print(message)
        log(message)
        raise SystemExit(1) from None
