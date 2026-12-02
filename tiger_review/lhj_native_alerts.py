"""李汉军体系·原版三周期全自动播报（native 模式）。

系统自己判方向（宏观 30 分钟 / 日线 → 中观 5 分钟 → 微观 1 分钟），出四价（进场参考 / 当笔保护 / 上级失效位 / 第一障碍），
随微观新摆点上移保护，到第一障碍看反应（站稳升级、刺破收回主动平），10 根没展开且转弱就认错。
规则全文见 lhj_native.py（与研究目录 lhj_native_v3.py 逐行一致）。回测结论见 reports 里的《原版三周期全自动量化》页：
整体扣成本后是负的，所以默认只做影子运行（--dry-run），不当交易指令。

  python -m tiger_review lhj-alerts --mode native --replay 2026-11-24 --syms NVDA,TSLA   # 回放（Yahoo 2 分钟线），只打印
  python -m tiger_review lhj-alerts --mode native --dry-run                            # 实时影子
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

import numpy as np
import pandas as pd

from . import lhj_native as nat
from .alerts import log
from .config import ET
from . import lhj_alerts as la

CLS_NAME = {1: "一类", 2: "二类", 3: "三类", 4: "四类"}
STOCK_BASELINE = ("历史参考（不代表未来）：这套全自动版在两年 49 只大票上回测，扣成本后每笔平均约 −0.14R、胜率约 31%、"
                  "整体是亏的；赚钱全靠少数走到第一障碍的大单。Bob 人工台账在两段个案（13 笔、19 笔）里更好，但那是事后读图标注、未经实盘验证。当前只做影子观察。")
FUT_BASELINE_NATIVE = ("历史参考（不代表未来）：期货两年 60 分钟回测整体小幅为正，但几乎全部来自黄金白银；"
                       "近三个月 5 分钟版整体为负。当前只做影子观察，指数期货不播。")


def _rows_to_frame(rows: list[dict]) -> dict:
    df = pd.DataFrame(rows)
    df.index = pd.to_datetime(df.time_key)
    df = df.sort_index()
    return nat.frame_from_df(df.rename(columns={"open": "open", "high": "high", "low": "low", "close": "close"}))


def build_frames(micro_rows: list[dict], meso_rows: list[dict], cutoff: datetime) -> dict | None:
    """micro/meso 行：time_key=K 线结束时刻（美东）。macro(30 分钟) 由 5 分钟线聚合，未走完的 30 分钟桶丢掉。"""
    cut = cutoff.strftime("%Y-%m-%d %H:%M:%S")
    start = (cutoff - timedelta(days=25)).strftime("%Y-%m-%d")        # 约 17 个交易日：够 30 分钟 MA60 / EMA26 预热，回放快 3 倍

    def keep(rows):
        out = [r for r in rows if start <= r["time_key"][:10] and r["time_key"] <= cut and "09:30:00" < r["time_key"][11:19] <= "16:00:00"]
        return out

    mi, me = keep(micro_rows), keep(meso_rows)
    if len(mi) < 200 or len(me) < 150:
        return None
    f_mi, f_me = _rows_to_frame(mi), _rows_to_frame(me)
    macro = nat.agg_bins(f_me["o"], f_me["h"], f_me["l"], f_me["c"], f_me["v"], f_me["end"], 30)
    cut_m = int(pd.Timestamp(cutoff.replace(tzinfo=None)).value // 60_000_000_000)
    ok = macro["end"] <= cut_m
    macro = {k: v[ok] for k, v in macro.items()}
    return dict(micro=f_mi, meso=f_me, macro=macro)


def _hm(end_min: int) -> str:
    return (datetime(1970, 1, 1) + timedelta(minutes=int(end_min))).strftime("%H:%M")


def _px(x: float) -> str:
    return f"{x:,.2f}"


def msg_entry(sym: str, t: dict, side: int, source: str) -> str:
    word = "做多" if side == 1 else "做空"
    cross = "跌破" if side == 1 else "涨回"
    risk = t["risk_bps"] / 100
    return "\n".join([
        f"【三周期确认·{word}】{sym}（{CLS_NAME.get(t['cls'], '')}）{_hm(t['entry_end'])} 美东 {la.DISCLAIMER}",
        f"刚发生：宏观（30 分钟）{'支持' if t['macro_sup'] == 2 else '相容'}{word}；中观（5 分钟）回调刚结束；微观（分钟线）回踩后收盘越过前三根的极值，下一根开盘已进。方向由系统自己判（{source}）。",
        f"四价：参考进场 {_px(t['entry'])}｜当笔保护 {_px(t['stop0'])}（约 {risk:.2f}% 的风险）｜上级失效位 {_px(t['upper_invalid'])}（5 分钟收盘{cross}它，整个想法作废）｜第一障碍 {_px(t['obstacle'])}（空间约 {t['room_r']:.1f} 倍风险）。",
        "怎么管（参考）：保护随微观新摆点往有利方向上移；到第一障碍，连续两根收在它外面就升级拿更大一段，刺破后收回就主动平仓；"
        "10 根以内没走开、5 分钟收盘转弱就认错。",
        STOCK_BASELINE,
    ])


def msg_trail(sym: str, side: int, tend: int, stop: float, prev: float, r0: float) -> str:
    word = "做多" if side == 1 else "做空"
    return f"【保护移位】{sym}（{word}）{_hm(tend)} 美东：出现新的微观摆点，保护位 {_px(prev)} → {_px(stop)}。{la.DISCLAIMER}"


_EXIT_TXT = {
    "stop": "保护位被碰，平仓", "stop_gap": "开盘直接跳过保护位，平仓", "obstacle_exit": "到第一障碍后刺破收回，主动平仓",
    "stall_exit": "10 根没走开且 5 分钟转弱，认错平仓", "eod": "到收盘前强平", "be": "保护抬到进场价后被碰，平仓",
}


def msg_exit(sym: str, side: int, t: dict) -> str:
    word = "做多" if side == 1 else "做空"
    px_txt = f"成交参考约 {_px(t['exit_px'])}，" if t.get("exit_px") else ""
    return (f"【平仓】{sym}（{word}）{_hm(t['exit_end'])} 美东：{_EXIT_TXT.get(t['kind'], t['kind'])}，{px_txt}约 {t['r']:+.2f} 倍风险。{la.DISCLAIMER}")


def _late(now_naive: datetime, ev_dt: datetime) -> str:
    m = int((now_naive - ev_dt).total_seconds() // 60)
    return f"（延迟 {m} 分钟）" if m > la.FRESH_MIN else ""


def native_step(day: date, now: datetime, syms: list[str], get_micro, get_meso, state, send, source: str, allow=None,
                micro_min: float = 1.0, is_live: bool = False, blocked=la.INDEX_BLOCK) -> int:
    """对每只票评估一次，只报今天的新进场 / 保护移位 / 平仓。返回发出条数。"""
    n = 0
    now_naive = now.replace(tzinfo=None)
    cutoff = now_naive - timedelta(seconds=10) if is_live else now_naive
    dk = int((datetime(day.year, day.month, day.day) - datetime(1970, 1, 1)).days)
    for sym in syms:
        if sym in blocked:
            continue
        try:
            fr = build_frames(get_micro(sym), get_meso(sym), cutoff)
            if fr is None:
                continue
            hh, mm = la.close_hm(day).split(":")
            cm = int(hh) * 60 + int(mm)             # 半日市 13:00 收盘时，强平/最后进场/机会窗口跟着提前
            cfg = nat.Cfg(micro_min=micro_min, eod_clock=cm - 1, micro_hi=cm - 25, tod_hi=cm - 45, micro_after=True, sig_low=True, split_cons=True)
            eng = nat.Engine(fr, cfg)
            trades = [t for t in eng.run(policy="full", sym=sym, allow=(None if allow is None else (lambda d, s, sym=sym: allow(sym, d, s)))) if t["day_int"] == dk]
            for t in trades:
                side = t["side"]
                ekey = f"nat:{sym}:{day}:{t['sig_end']}:{side}"
                entry_dt = datetime(1970, 1, 1) + timedelta(minutes=int(t["entry_end"]))
                if not state.seen(ekey):
                    if state.seen(ekey + ":stale") or state.dirs.get(sym) not in (None, side):
                        continue
                    age = now_naive - entry_dt
                    if age > timedelta(minutes=la.FRESH_MIN) or age < timedelta(0):
                        log(f"native {sym} 跳过陈旧进场 {_hm(t['entry_end'])}，不播")
                        state.mark(ekey + ":stale", now)
                        continue
                    text = msg_entry(sym, t, side, source)
                    if la._gate(text) and send(now, text):
                        state.plans[ekey] = dict(stop=t["stop0"], r0=t["r0"])
                        state.dirs[sym] = side
                        state.mark(ekey, now)
                        n += 1
                    continue
                plan = state.plans.get(ekey) or dict(stop=t["stop0"], r0=t["r0"])
                for tend, stop in t["trail"]:
                    if tend > int(pd.Timestamp(now_naive).value // 60_000_000_000):
                        continue
                    tk = f"{ekey}:trail:{tend}"
                    if state.seen(tk):
                        continue
                    prev = plan["stop"]
                    if abs(stop - prev) >= 0.4 * plan["r0"]:
                        text = msg_trail(sym, side, tend, stop, prev, plan["r0"]) + _late(now_naive, datetime(1970, 1, 1) + timedelta(minutes=int(tend)))
                        if la._gate(text) and send(now, text):
                            plan["stop"] = stop
                            state.plans[ekey] = plan
                            state.mark(tk, now)
                            n += 1
                    else:
                        state.mark(tk, now)
                if t["kind"] != "open" and not state.seen(ekey + ":exit"):
                    text = msg_exit(sym, side, dict(t, exit_px=None)) + _late(now_naive, datetime(1970, 1, 1) + timedelta(minutes=int(t["exit_end"])))
                    if la._gate(text) and send(now, text):
                        state.mark(ekey + ":exit", now)
                        state.dirs.pop(sym, None)
                        n += 1
            # 已播进场但这一轮重算里不见了（数据源回退/行情修订）：连续 3 轮缺席就发「信号撤销」并释放方向锁
            alive = {f"nat:{sym}:{day}:{t['sig_end']}:{t['side']}" for t in trades}
            for key in [k for k in list(state.sent) if k.startswith(f"nat:{sym}:{day}:") and len(k.split(":")) == 5]:
                if state.seen(key + ":exit") or state.seen(key + ":void") or key in alive:
                    state.plans.get(key, {}).pop("miss", None)
                    continue
                pl = state.plans.setdefault(key, {})
                pl["miss"] = pl.get("miss", 0) + 1
                if pl["miss"] >= 3:
                    text = f"【信号撤销】{sym} 早先播的进场在重新核对行情后不成立（数据修订），机械跟踪停止，已有仓位请自行处理。{la.DISCLAIMER}"
                    if la._gate(text) and send(now, text):
                        state.mark(key + ":void", now)
                        state.dirs.pop(sym, None)
                        n += 1
        except Exception as exc:  # noqa: BLE001
            log(f"native {sym} 本轮跳过：{type(exc).__name__}：{exc}")
    return n


# ---------------------------------------------------------------------------------------- 回放 / 实时
def replay_native(day: date, syms: list[str], allow=None) -> list[str]:
    """用 Yahoo 2 分钟线（微观）+ 5 分钟线（中观）把当天逐 2 分钟走一遍，只返回会发出的消息。"""
    cache = {}

    def micro(sym):
        if sym not in cache:
            cache[sym] = (la.yahoo_rows(sym, "2m", "60d"), la.yahoo_rows(sym, "5m", "60d"))
        return cache[sym][0]

    def meso(sym):
        micro(sym)
        return cache[sym][1]

    state, out = la.State(day, persistent=False), []
    t = datetime(day.year, day.month, day.day, 9, 46, tzinfo=ET)
    end = datetime(day.year, day.month, day.day, 16, 0, tzinfo=ET)
    while t <= end:
        native_step(day, t, syms, micro, meso, state, lambda at, text: out.append(f"[{at:%H:%M} 美东]\n{text}") or True,
                    "回放", allow=allow, micro_min=2.0)
        t += timedelta(minutes=2)
    return out
