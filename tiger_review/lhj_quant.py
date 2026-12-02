"""李汉军体系 · 机械量化 v2（执行与风控过滤器）。

方向永远由人 / 盘前作战卡先定（做多 +1 / 做空 -1），本模块不自己选方向，只回答三件事：
什么时候进、止损放哪、怎么出。正本研究：research/李汉军体系-Bob资料核验与三市场机械量化-2026-11-25/scripts/lhj_quant_v2.py
（本文件是它的实盘版移植，规则逐条一致；tests/test_lhj_alerts.py 里有金标准用例防走样）。

规则（5 分钟线，只用已收盘的 K 线，所有指标因果）：
  窗口   ：信号 K 线收盘时刻 09:45–13:30（美东），每只票每天最多一次（第一次确认）
  回踩   ：min(L[t-3..t]) <= MA20_t + 0.5*ATR_t   或   <= VWAP_t + 0.4*ATR_t     （按方向镜像）
  确认   ：C_t > O_t，C_t > VWAP_t，C_t >= MA20_t，C_t > H_{t-1}
  进场   ：下一根 5 分钟开盘价，外加 2 bps 不利滑点
  止损   ：R0 = clip( 进场价 - (min L[t-3..t] - 0.15*ATR_t), 0.8*ATR_t, 2.2*ATR_t )，止损 = 进场价 - R0
  出场   ：split = 涨到 +1.5*R0 先平一半，剩下一半止损抬到进场价；
           之后 5 分钟收盘跌破 MA20 或到 15:55 收盘就平掉。
做空时把所有价格乘 -1（高点变低点），同一套代码。
"""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

SLIP_BPS = 2.0
W_START, W_END, EOD_MIN = 9 * 60 + 45, 13 * 60 + 30, 15 * 60 + 55
MA_N, ATR_N = 20, 14


@dataclass
class Bars:
    """5 分钟线（按“K 线结束时刻”标注，美东，tz-naive 的分钟数 / 1440 天）。"""
    end: np.ndarray       # 距 1970-01-01 的分钟数（美东墙钟）
    o: np.ndarray
    h: np.ndarray
    l: np.ndarray
    c: np.ndarray
    v: np.ndarray
    ma20: np.ndarray = field(init=False)
    atr: np.ndarray = field(init=False)
    vwap: np.ndarray = field(init=False)
    day: np.ndarray = field(init=False)
    mod: np.ndarray = field(init=False)

    def __post_init__(self):
        self.day = self.end // 1440
        self.mod = self.end % 1440
        n = len(self.c)
        csum = np.cumsum(np.insert(self.c, 0, 0.0))
        ma = np.full(n, np.nan)
        if n >= MA_N:
            ma[MA_N - 1:] = (csum[MA_N:] - csum[:-MA_N]) / MA_N
        self.ma20 = ma
        cp = np.r_[self.c[:1], self.c[:-1]]
        tr = np.maximum(self.h - self.l, np.maximum(np.abs(self.h - cp), np.abs(self.l - cp)))
        tsum = np.cumsum(np.insert(tr, 0, 0.0))
        atr = np.full(n, np.nan)
        if n >= ATR_N:
            atr[ATR_N - 1:] = (tsum[ATR_N:] - tsum[:-ATR_N]) / ATR_N
        self.atr = atr
        tp = (self.h + self.l + self.c) / 3
        w = np.where(self.v > 0, self.v, 1.0)
        vw = np.empty(n)
        cum_pv = cum_v = 0.0
        last_day = None
        for i in range(n):
            if self.day[i] != last_day:
                cum_pv = cum_v = 0.0
                last_day = self.day[i]
            cum_pv += tp[i] * w[i]
            cum_v += w[i]
            vw[i] = cum_pv / cum_v
        self.vwap = vw

    def view(self, s: int):
        if s == 1:
            return self.o, self.h, self.l, self.c, self.ma20, self.vwap
        return -self.o, -self.l, -self.h, -self.c, -self.ma20, -self.vwap


def bars_from_rows(rows: list[dict]) -> Bars:
    """rows：[{time_key 'YYYY-MM-DD HH:MM:SS'(K 线结束时刻), open, high, low, close, volume}, ...]"""
    import pandas as pd
    rows = sorted(rows, key=lambda r: r["time_key"])
    idx = pd.to_datetime([r["time_key"] for r in rows])
    end = (idx.values.astype("datetime64[m]").astype("int64"))
    f = lambda k: np.array([float(r.get(k) or 0.0) for r in rows])
    return Bars(end, f("open"), f("high"), f("low"), f("close"), f("volume"))


def _first(mask: np.ndarray) -> int:
    if mask.size == 0:
        return -1
    j = int(np.argmax(mask))
    return j if mask[j] else -1


def find_signal(b: Bars, day_int: int, s: int, upto: int | None = None) -> dict | None:
    """该日第一次满足条件的信号 K 线（只看下标 <= upto 的已收盘 K 线）。返回信号数据，不含进场之后的事。"""
    rng = np.flatnonzero(b.day == day_int)
    if rng.size == 0:
        return None
    lo, hi = int(rng[0]), int(rng[-1]) + 1
    if upto is not None:
        hi = min(hi, upto + 1)
    o, h, l, c, ma, vw = b.view(s)
    for i in range(max(lo + 3, MA_N), hi):
        m = b.mod[i]
        if m < W_START:
            continue
        if m > W_END:
            return None
        atr = b.atr[i]
        if not np.isfinite(atr) or atr <= 0 or not np.isfinite(ma[i]):
            continue
        lo4 = l[i - 3:i + 1].min()
        if not (lo4 <= ma[i] + 0.5 * atr or lo4 <= vw[i] + 0.4 * atr):
            continue
        if not (c[i] > o[i] and c[i] > vw[i] and c[i] >= ma[i] and c[i] > h[i - 1]):
            continue
        return dict(i=i, lo4=float(lo4), atr=float(atr), close_s=float(c[i]), signal_end=int(b.end[i]))
    return None


def plan_from_signal(b: Bars, sig: dict, s: int) -> dict:
    """进场价取下一根开盘（还没出现时用信号 K 线收盘价近似），给出保护位 / 半仓目标位。"""
    i = sig["i"]
    o, h, l, c, ma, vw = b.view(s)
    has_next = i + 1 < len(b.c) and b.day[i + 1] == b.day[i]
    raw_open = abs(b.o[i + 1]) if has_next else abs(b.c[i])
    slip = SLIP_BPS / 1e4 * raw_open
    ent = (o[i + 1] if has_next else c[i]) + slip
    atr = sig["atr"]
    r0 = float(np.clip(ent - (sig["lo4"] - 0.15 * atr), 0.8 * atr, 2.2 * atr))
    return dict(entry_s=float(ent), stop_s=float(ent - r0), tp1_s=float(ent + 1.5 * r0), r0=r0, slip=float(slip),
                entry=s * float(ent), stop=s * float(ent - r0), tp1=s * float(ent + 1.5 * r0),
                entry_confirmed=bool(has_next), risk_bps=float(r0 / raw_open * 1e4))


def follow(b: Bars, sig: dict, plan: dict, s: int) -> dict:
    """信号之后已收盘的 K 线里，split 方案走到哪一步了。返回 state / 退出价 / 估算 R。"""
    i = sig["i"]
    if not plan["entry_confirmed"]:
        return dict(state="signal", r=None)
    o, h, l, c, ma, vw = b.view(s)
    ent, stop, tp1, r0, slip = plan["entry_s"], plan["stop_s"], plan["tp1_s"], plan["r0"], plan["slip"]
    k0 = i + 1
    rng = np.flatnonzero(b.day == b.day[i])
    hi = int(rng[-1]) + 1
    seg = b.mod[k0:hi]
    elig = np.flatnonzero(seg <= EOD_MIN)
    k_eod = k0 + (int(elig[-1]) if elig.size else len(seg) - 1)
    last = len(b.c) - 1
    eod_reached = bool(b.day[last] == b.day[i] and b.mod[last] >= EOD_MIN)   # 回放/实盘截到半路时，不能提前宣布收盘平仓
    stop_k = _first(l[k0:min(hi, last + 1)] <= stop)
    tp_k = _first(h[k0:min(hi, last + 1)] >= tp1)
    stop_k = -1 if stop_k < 0 else k0 + stop_k
    tp_k = -1 if tp_k < 0 else k0 + tp_k
    if stop_k >= 0 and (tp_k < 0 or stop_k <= tp_k):
        fill = o[stop_k] if o[stop_k] <= stop else stop
        return dict(state="stopped", r=(fill - slip - ent) / r0, exit_end=int(b.end[stop_k]), exit_px=s * (fill - slip))
    if tp_k < 0:
        if eod_reached and last >= k_eod:
            return dict(state="eod", r=(c[k_eod] - slip - ent) / r0, exit_end=int(b.end[k_eod]), exit_px=s * (c[k_eod] - slip))
        return dict(state="holding", r=None)
    lv1 = tp1 - slip
    for j in range(tp_k + 1, min(k_eod, last) + 1):
        if l[j] <= ent:
            fill = o[j] if o[j] <= ent else ent
            return dict(state="tp1_then_be", r=0.5 * (lv1 - ent) / r0 + 0.5 * (fill - slip - ent) / r0,
                        exit_end=int(b.end[j]), exit_px=s * (fill - slip), tp1_end=int(b.end[tp_k]))
        if c[j] < ma[j]:
            return dict(state="tp1_then_ma20", r=0.5 * (lv1 - ent) / r0 + 0.5 * (c[j] - slip - ent) / r0,
                        exit_end=int(b.end[j]), exit_px=s * (c[j] - slip), tp1_end=int(b.end[tp_k]))
    if eod_reached and last >= k_eod and tp_k <= k_eod:
        return dict(state="tp1_then_eod", r=0.5 * (lv1 - ent) / r0 + 0.5 * (c[k_eod] - slip - ent) / r0,
                    exit_end=int(b.end[k_eod]), exit_px=s * (c[k_eod] - slip), tp1_end=int(b.end[tp_k]))
    return dict(state="tp1_holding", r=None, tp1_end=int(b.end[tp_k]), ma_floor=s * float(ma[last]))
