"""李汉军体系·原版三周期全自动引擎（v3.3 live shadow：修复 full 出场停滞问题）。
基于 v3.2 因果底座（仅靠当前钟点收盘、按时间顺推处理重叠窗口），并将 full 出场升级为与 Bob 正本一致的微观管理：
1) 不再冻结到 +0.8R 才移保护，只要 1 分钟收盘创顺向新高且越过此前波峰（中间夹 >=1 根回撤 K），下一根起保护即收紧到回撤极值；
2) 第一障碍处「盘中刺破障碍、收盘退回障碍内」时，下一根开盘立即主动平仓。
注：研究目录里的 lhj_native_v3.py 冻结保留作 v3.2 审计基准，不再改动。

All prices are handled in a signed "view": long view = raw prices, short view = -raw (high' = -low), so one code path.
Causality: a micro bar i may only use meso/macro bars whose end <= end of bar i; swings are confirmed 2 bars late;
entries / active exits fill at the NEXT micro open; protection is checked stop-first (gap -> open).
"""
from __future__ import annotations
from dataclasses import dataclass, field
import numpy as np
import pandas as pd


@dataclass
class Cfg:
    kind: str = "stock"            # "stock" | "futures"
    micro_min: float = 1.0
    slip_bps: float = 2.0          # adverse slippage per side (bps of price); ignored when slip_abs is set
    slip_abs: float | None = None  # price units per side
    extra_bps: float = 0.0         # extra round-trip cost (stress)
    extra_abs: float = 0.0         # extra round-trip cost in price units (commission)
    day_shift: int = 0             # minutes added to end stamp before //1440 (futures: 360)
    tod_lo: int = 580              # meso close clock window (stock)
    tod_hi: int = 915
    micro_hi: int = 935            # last micro trigger bar clock (stock)
    eod_clock: int | None = 959
    win_min: float = 40.0          # opportunity window after meso close
    gap_thr: float = 1e9           # micro gap (minutes) that forces exit (futures sessions)
    lb_meso: int = 780             # obstacle swing look-back in meso bars (~10 days)
    lb_macro: int = 130
    min_r0_pct: float = 0.0012
    max_attempts: int = 2
    max_day_trades: int = 3
    stall_n: int = 10
    max_hold: int = 10 ** 9
    room_mult: float = 1.6
    micro_after: bool = False      # v3.1: keep micro swing stop-tightening after 'upgrade' (audit H1/M1)
    sig_low: bool = False          # v3.1: protection also below the signal bar's own low (audit L4)
    split_cons: bool = False       # v3.1: split policy -> same-bar breakeven + MA20 exit at next open (audit L1/L2)


# ----------------------------------------------------------------------------- frame helpers
def _roll_min(x, n, shift=1):
    return pd.Series(x).rolling(n, min_periods=n).min().shift(shift).to_numpy()


def _roll_max(x, n, shift=1):
    return pd.Series(x).rolling(n, min_periods=n).max().shift(shift).to_numpy()


def _sh(x, k):
    out = np.full(len(x), np.nan)
    if k > 0:
        out[k:] = x[:-k]
    else:
        out[:] = x
    return out


class V:
    """One timeframe in one directional view."""

    def __init__(self, o, h, l, c, end, sgn, day_shift):
        if sgn == 1:
            self.o, self.h, self.l, self.c = o.astype(float), h.astype(float), l.astype(float), c.astype(float)
        else:
            self.o, self.h, self.l, self.c = -o.astype(float), -l.astype(float), -h.astype(float), -c.astype(float)
        self.end = end
        n = len(c)
        cs = pd.Series(self.c)
        self.sma20 = cs.rolling(20).mean().to_numpy()
        self.sma60 = cs.rolling(60).mean().to_numpy()
        cp = np.r_[self.c[:1], self.c[:-1]]
        tr = np.maximum(self.h - self.l, np.maximum(np.abs(self.h - cp), np.abs(self.l - cp)))
        self.atr = pd.Series(tr).rolling(14).mean().to_numpy()
        e12, e26 = cs.ewm(span=12, adjust=False).mean(), cs.ewm(span=26, adjust=False).mean()
        dif = e12 - e26
        self.hist = (dif - dif.ewm(span=9, adjust=False).mean()).to_numpy()
        a = np.where(self.atr > 0, self.atr, np.nan)
        self.s20 = (self.sma20 - _sh(self.sma20, 3)) / a
        self.s60 = (self.sma60 - _sh(self.sma60, 3)) / a
        c_ = self.c
        self.long_dir = np.where((self.s60 > 0.04) & (c_ >= self.sma60 - 0.5 * self.atr), 1,
                                 np.where((self.s60 < -0.04) & (c_ <= self.sma60 + 0.5 * self.atr), -1, 0)).astype(np.int8)
        self.med_dir = np.where((self.s20 > 0.06) & (c_ >= self.sma20 - 0.3 * self.atr), 1,
                                np.where((self.s20 < -0.06) & (c_ <= self.sma20 + 0.3 * self.atr), -1, 0)).astype(np.int8)
        # confirmed 2-bar swings, indexed by confirmation bar j (value of bar j-2)
        l2, l3, l4, l1 = _sh(self.l, 2), _sh(self.l, 3), _sh(self.l, 4), _sh(self.l, 1)
        h2, h3, h4, h1 = _sh(self.h, 2), _sh(self.h, 3), _sh(self.h, 4), _sh(self.h, 1)
        with np.errstate(invalid="ignore"):
            self.slc = np.where((l2 <= l3) & (l2 <= l4) & (l1 >= l2) & (self.l >= l2), l2, np.nan)
            self.shc = np.where((h2 >= h3) & (h2 >= h4) & (h1 <= h2) & (self.h <= h2), h2, np.nan)
        # day structure
        dk = (end + day_shift) // 1440
        self.dayk = dk
        ud, inv = np.unique(dk, return_inverse=True)
        self.inv = inv
        dh = np.full(len(ud), -np.inf)
        dl = np.full(len(ud), np.inf)
        np.maximum.at(dh, inv, self.h)
        np.minimum.at(dl, inv, self.l)
        prev = inv - 1
        self.pdh = np.where(prev >= 0, dh[np.clip(prev, 0, None)], np.nan)
        self.pdl = np.where(prev >= 0, dl[np.clip(prev, 0, None)], np.nan)
        starts = np.r_[0, np.flatnonzero(np.diff(inv)) + 1]
        self.dstart = starts[inv]


@dataclass
class Opp:
    m: int
    cls: int
    act: int            # first micro index allowed
    upper_invalid: float
    atr5: float
    inval_i: int        # micro index from which the opportunity is void
    win_i: int
    macro_sup: int


class Side:
    """Everything the engine needs for one direction."""

    def __init__(self, fr, sgn, cfg: Cfg):
        self.s, self.cfg = sgn, cfg
        mi, me, ma = fr["micro"], fr["meso"], fr["macro"]
        self.mi = V(mi["o"], mi["h"], mi["l"], mi["c"], mi["end"], sgn, cfg.day_shift)
        self.me = V(me["o"], me["h"], me["l"], me["c"], me["end"], sgn, cfg.day_shift)
        self.ma = V(ma["o"], ma["h"], ma["l"], ma["c"], ma["end"], sgn, cfg.day_shift)
        mi_, me_, ma_ = self.mi, self.me, self.ma
        self.Mi = np.searchsorted(ma_.end, me_.end, side="right") - 1          # latest macro bar closed by meso close
        self.mj = np.searchsorted(me_.end, mi_.end, side="right") - 1          # latest meso bar closed by micro end
        # micro trigger arrays
        a1 = np.where(mi_.atr > 0, mi_.atr, np.nan)
        self.minL5 = _roll_min(mi_.l, 5)
        minL12_5 = _roll_min(_sh(mi_.l, 5), 7, shift=0)                          # min of l[i-11..i-5]... close enough: older swing low
        minL12_5 = pd.Series(mi_.l).rolling(7, min_periods=7).min().shift(6).to_numpy()   # l[i-12..i-6]
        minL3 = _roll_min(mi_.l, 3)
        maxH3 = _roll_max(mi_.h, 3)
        sma_prev = _sh(mi_.sma20, 1)
        with np.errstate(invalid="ignore"):
            hl = self.minL5 >= minL12_5 - 0.1 * a1
            tested = (minL3 <= sma_prev + 0.1 * a1) & (minL3 >= sma_prev - 0.5 * a1)
            T = (hl | tested) & (mi_.c > maxH3) & (mi_.c > mi_.o) & (mi_.c >= mi_.sma20)
        self.T = np.where(np.isnan(T.astype(float)), False, T)
        self.trig_idx = np.flatnonzero(self.T)
        # lists for the position simulator
        self._lists = None
        # macro support per meso bar
        M = np.clip(self.Mi, 0, None)
        ld, md = ma_.long_dir[M], ma_.med_dir[M]
        sup2 = ((ld == 1) & (md >= 0)) | ((ld == 0) & (md == 1))
        comp = (ld == 1) & (md == -1) & (ma_.c[M] >= ma_.sma60[M] - 0.8 * ma_.atr[M])
        rng = ma_.h[M] - ma_.l[M]
        with np.errstate(invalid="ignore", divide="ignore"):
            body = (ma_.c[M] - ma_.l[M]) / rng
        m04 = (ma_.l[M] < ma_.pdl[M]) & (body >= 0.6) & (ma_.c[M] > ma_.o[M])
        sup = np.where(sup2, 2, np.where(comp | m04, 1, 0))
        sup = np.where(self.Mi >= 0, sup, 0)
        self.sup = sup
        self.m04 = m04 & (self.Mi >= 0)
        # meso classes
        e = me_
        at, s20, s60 = e.atr, e.s20, e.s60
        h1, h2 = _sh(e.h, 1), _sh(e.h, 2)
        mL4, mL6, mL10, mL16 = _roll_min(e.l, 4), _roll_min(e.l, 6), _roll_min(e.l, 10), _roll_min(e.l, 16)
        mL12_6 = pd.Series(e.l).rolling(6, min_periods=6).min().shift(7).to_numpy()
        with np.errstate(invalid="ignore"):
            c01 = (e.long_dir == 1) & (e.med_dir == 1) & (mL4 <= e.sma20 + 0.6 * at) & (mL4 >= e.sma20 - 0.4 * at) & (e.c > e.o) & (e.c > h1)
            c02 = (s60 >= -0.02) & (e.med_dir == 1) & (mL10 <= e.sma20 + 0.5 * at) & (mL10 >= e.sma60 - 0.6 * at) & (e.c > h1) & (e.c >= e.sma20)
            c03 = (e.long_dir == 1) & (s20 <= 0.06) & (mL16 <= e.sma60 + 0.8 * at) & (mL16 >= e.sma60 - 1.0 * at) & (e.hist > _sh(e.hist, 1)) & (e.c > np.maximum(h1, h2))
            c04 = (e.long_dir == -1) & (s20 > 0.08) & (mL6 <= e.sma20 + 0.35 * at) & (mL6 >= e.sma20 - 0.35 * at) & (mL6 > mL12_6) & (e.c > h1) & ((e.sma60 - e.c) >= 1.8 * at)
        ok12 = self.sup >= 1
        ok4 = (self.sup == 2) | self.m04
        cls = np.zeros(len(e.c), dtype=np.int8)
        cls = np.where(c04 & ok4, 4, cls)
        cls = np.where(c03 & ok12, 3, cls)
        cls = np.where(c02 & ok12, 2, cls)
        cls = np.where(c01 & ok12, 1, cls)
        clock = e.end % 1440
        if cfg.kind == "stock":
            cls = np.where((clock >= cfg.tod_lo) & (clock <= cfg.tod_hi), cls, 0)
        self.cls = cls
        self.upper = pd.Series(e.l).rolling(9, min_periods=1).min().to_numpy() - 0.10 * at
        self.lag_bars = max(1, int(np.ceil(15.0 / max(1.0, float(np.median(np.diff(e.end[:2000])))))))

    # ----------------------------------------------------------------------------------------------- opportunities
    def opportunities(self):
        cfg, e, mi_ = self.cfg, self.me, self.mi
        idx = np.flatnonzero(self.cls > 0)
        out = []
        end_i = mi_.end
        for m in idx:
            if not np.isfinite(e.atr[m]) or not np.isfinite(self.upper[m]):
                continue
            t = e.end[m]
            act = int(np.searchsorted(end_i, t, side="right"))
            if act >= len(end_i):
                continue
            win_i = int(np.searchsorted(end_i, t + cfg.win_min, side="right")) - 1
            # void time: first later meso close <= upper_invalid within the window
            inval_i = win_i + 1
            mm = m + 1
            while mm < len(e.end) and e.end[mm] <= t + cfg.win_min:
                if e.c[mm] <= self.upper[m]:
                    inval_i = int(np.searchsorted(end_i, e.end[mm], side="left"))
                    break
                mm += 1
            out.append(Opp(int(m), int(self.cls[m]), act, float(self.upper[m]), float(e.atr[m]), inval_i, min(win_i, inval_i - 1), int(self.sup[m])))
        return out

    def obstacles(self, m):
        e, ma = self.me, self.ma
        cfg = self.cfg
        price, atr5 = e.c[m], e.atr[m]
        lo = price + 0.3 * atr5
        cands = []
        v = e.pdh[m]
        if np.isfinite(v) and v > lo:
            cands.append(v)
        ds, hi_idx = e.dstart[m], m - self.lag_bars
        if hi_idx >= ds:
            v = float(np.max(e.h[ds:hi_idx + 1]))
            if v > lo:
                cands.append(v)
        for v in (e.sma60[m],):
            if np.isfinite(v) and v > lo:
                cands.append(float(v))
        Mi = self.Mi[m]
        if Mi >= 0:
            v = ma.sma60[Mi]
            if np.isfinite(v) and v > lo:
                cands.append(float(v))
            sw = ma.shc[max(0, Mi - cfg.lb_macro):Mi + 1]
            sw = sw[np.isfinite(sw)]
            cands += list(sw[sw > lo])
            v = ma.pdh[Mi]
            if np.isfinite(v) and v > lo:
                cands.append(float(v))
        sw = e.shc[max(0, m - cfg.lb_meso):m + 1]
        sw = sw[np.isfinite(sw)]
        cands += list(sw[sw > lo])
        if not cands:
            first = price + 3.0 * atr5
        else:
            first = float(min(cands))
        sec = [x for x in cands if x >= first + 0.8 * atr5]
        second = float(min(sec)) if sec else first + 3.0 * atr5
        return first, second

    def lists(self):
        if self._lists is None:
            mi_, e = self.mi, self.me
            clock = mi_.end % 1440
            n = len(mi_.c)
            fe = np.zeros(n, dtype=bool)
            if self.cfg.eod_clock is not None:
                fe |= clock >= self.cfg.eod_clock
            if self.cfg.kind != "stock":
                fe |= clock == 1020          # v3.2 causal: bar ending 17:00 ET is the last bar before the CME maintenance break
            self._lists = dict(o=mi_.o.tolist(), h=mi_.h.tolist(), l=mi_.l.tolist(), c=mi_.c.tolist(), atr=mi_.atr.tolist(),
                               sma=mi_.sma20.tolist(), slc=mi_.slc.tolist(), mj=self.mj.tolist(), fe=fe.tolist(), end=mi_.end.tolist(),
                               mc=e.c.tolist(), msma=e.sma20.tolist(), matr=e.atr.tolist(), mslc=e.slc.tolist())
        return self._lists

    # ----------------------------------------------------------------------------------------------- position simulation
    def simulate(self, k, ent, stop0, r0, obs, obs2, policy, atr5_0):
        L = self.lists()
        cfg = self.cfg
        o, h, l, c, atr, sma, slc, mjl, fe = L["o"], L["h"], L["l"], L["c"], L["atr"], L["sma"], L["slc"], L["mj"], L["fe"]
        mc, msma, matr, mslc = L["mc"], L["msma"], L["matr"], L["mslc"]
        n = len(c)
        slip_of = (lambda p: cfg.slip_abs) if cfg.slip_abs is not None else (lambda p: cfg.slip_bps * 1e-4 * abs(p))
        live = stop0
        mx_close, maxh = -1e30, -1e30
        run_ext, ext_bar = None, k
        upg, acc, moves = False, 0, 0
        last_mj = mjl[k]
        half, r_acc = False, 0.0
        tp1 = ent + 1.5 * r0
        pend = None
        trail = []
        exit_kind, exit_px, jx = None, None, None
        j = k
        while j < n:
            sl = slip_of(o[j])
            if pend is not None:
                exit_kind, exit_px, jx = pend, o[j] - sl, j
                break
            # protection (stop-first)
            if j > k and o[j] <= live:
                exit_kind, exit_px, jx = ("be" if half else "stop_gap"), o[j] - sl, j
                break
            if l[j] <= live:
                exit_kind, exit_px, jx = ("be" if half else "stop"), live - sl, j
                break
            if policy == "split" and not half and h[j] >= tp1:
                half = True
                r_acc = 0.5 * (tp1 - slip_of(tp1) - ent) / r0
                live = max(live, ent)
                moves += 1
                trail.append((j, live))
                if cfg.split_cons and l[j] <= ent:
                    exit_kind, exit_px, jx = "be", ent - sl, j
                    break
                if fe[j]:
                    exit_kind, exit_px, jx = "eod", c[j] - sl, j
                    break
                last_mj = mjl[j]
                j += 1
                continue
            if fe[j] or (j - k) >= cfg.max_hold:
                exit_kind, exit_px, jx = "eod", c[j] - sl, j
                break
            mj = mjl[j]
            new_m = mj != last_mj
            last_mj = mj
            cj = c[j]
            if cj > mx_close:
                mx_close = cj
            if h[j] > maxh:
                maxh = h[j]
            if policy == "split":
                if half and new_m and mj >= 0 and msma[mj] == msma[mj] and mc[mj] < msma[mj]:
                    if cfg.split_cons:
                        pend = "ma20"
                    else:
                        exit_kind, exit_px, jx = "ma20", cj - sl, j
                        break
            elif policy == "full":
                gain = cj - ent
                if run_ext is None:
                    run_ext = h[j]
                    ext_bar = j
                elif h[j] > run_ext:
                    if cj > run_ext and j - ext_bar >= 2 and ((not upg) or cfg.micro_after):
                        nv = min(l[ext_bar + 1 : j])
                        if nv > live:
                            live = nv
                            moves += 1
                            trail.append((j, live))
                    run_ext = h[j]
                    ext_bar = j
                if upg and new_m and mj >= 0:
                    s5 = mslc[mj]
                    if s5 == s5 and gain >= 2.5 * r0:
                        nv = s5 - 0.05 * matr[mj]
                        if gain >= 3.5 * r0 and msma[mj] == msma[mj]:
                            nv = max(nv, msma[mj] - 0.15 * matr[mj])
                        if nv > live:
                            live = nv
                            moves += 1
                            trail.append((j, live))
                if h[j] >= obs and cj < obs:
                    pend = "obstacle_exit"
                elif maxh >= obs - 0.2 * r0 and j - k >= 1:
                    if cj >= obs + 0.2 * atr[j]:
                        acc += 1
                    else:
                        acc = 0
                    if acc >= 2:
                        upg = True
                        if ent + 0.2 * r0 > live:
                            live = ent + 0.2 * r0
                            moves += 1
                            trail.append((j, live))
                        obs = obs2
                        obs2 = obs + 3.0 * atr5_0
                        acc = 0
                if pend is None and (j - k) >= cfg.stall_n and maxh - ent < 0.7 * r0 and new_m and sma[j] == sma[j] and cj < sma[j] and j >= 4 and cj < min(l[j - 4:j]):
                    pend = "stall_exit"
            j += 1
        if exit_kind is None:                 # data ended while still holding (live truncation)
            jx = n - 1
            exit_kind, exit_px = "open", c[jx]
        if half:
            r = r_acc + 0.5 * (exit_px - ent) / r0
        else:
            r = (exit_px - ent) / r0
        r -= (cfg.extra_bps * 1e-4 * abs(ent) + cfg.extra_abs) / r0
        return r, exit_kind, int(jx), moves, bool(upg), float((maxh - ent) / r0 if maxh > -1e29 else 0.0), float(exit_px), trail, float(live)


class Engine:
    def __init__(self, fr, cfg: Cfg, day_dir=None, regime_short=None):
        self.fr, self.cfg = fr, cfg
        self.day_dir = day_dir or {}
        self.regime_short = regime_short or {}
        self.sides = {1: Side(fr, 1, cfg), -1: Side(fr, -1, cfg)}
        self.opps = []
        for s, sd in self.sides.items():
            for op in sd.opportunities():
                self.opps.append((op.act, s, op))
        self.opps.sort(key=lambda x: (x[0], x[1]))

    def run(self, policy="full", htf=0, regime=0, sym="", allow=None, born_busy="skip"):
        """v3.2: strictly chronological over all active opportunities (a late signal of an earlier window can no longer
        pre-empt an earlier signal of another window).  born_busy="skip": an opportunity born while a position is open is dropped."""
        cfg = self.cfg
        trig = {1: set(map(int, self.sides[1].trig_idx)), -1: set(map(int, self.sides[-1].trig_idx))}
        all_trigs = sorted(trig[1] | trig[-1])
        opps = []
        for act, s, op in self.opps:
            sd = self.sides[s]
            dk = int(sd.mi.dayk[act]) if act < len(sd.mi.dayk) else -1
            if allow is not None and not allow(dk, s):
                continue
            if htf and self.day_dir.get(dk, 0) == -s:
                continue
            if regime and s == -1 and not self.regime_short.get(dk, True):
                continue
            opps.append(dict(act=act, s=s, op=op, dk=dk, attempts=0, pos=act, obs=None, dead=False))
        trades, busy, day_cnt, ptr, active = [], -1, {}, 0, []
        for i in all_trigs:
            while ptr < len(opps) and opps[ptr]["act"] <= i:
                st = opps[ptr]
                ptr += 1
                if born_busy == "skip" and st["act"] <= busy:
                    continue
                active.append(st)
            if i <= busy or not active:
                continue
            active = [st for st in active if not st["dead"] and st["attempts"] < cfg.max_attempts and i <= st["op"].win_i and i < st["op"].inval_i]
            for st in active:
                s, op, dk = st["s"], st["op"], st["dk"]
                if i < st["pos"] or i not in trig[s]:
                    continue
                sd = self.sides[s]
                mi_ = sd.mi
                if day_cnt.get(dk, 0) >= cfg.max_day_trades:
                    st["dead"] = True
                    continue
                if i + 1 >= len(mi_.c):
                    continue
                clk = mi_.end[i] % 1440
                if cfg.kind == "stock" and clk > cfg.micro_hi:
                    st["dead"] = True
                    continue
                if cfg.kind != "stock" and clk == 1020:
                    continue
                if mi_.dayk[i + 1] != mi_.dayk[i] or (mi_.end[i + 1] - mi_.end[i]) > cfg.gap_thr:
                    continue
                a1 = mi_.atr[i]
                rl = sd.minL5[i]
                if cfg.sig_low and np.isfinite(rl):
                    rl = min(rl, mi_.l[i])
                if not (np.isfinite(a1) and np.isfinite(rl)) or a1 <= 0:
                    continue
                if rl <= op.upper_invalid or mi_.c[i] <= op.upper_invalid:
                    continue
                stop0 = rl - 0.05 * a1
                raw = abs(mi_.c[i])
                slip_est = cfg.slip_abs if cfg.slip_abs is not None else cfg.slip_bps * 1e-4 * raw
                ent_est = mi_.c[i] + slip_est
                r0_est = ent_est - stop0
                min_r0 = max(cfg.min_r0_pct * raw, 0.6 * a1)
                if r0_est < min_r0:
                    stop0 = ent_est - min_r0
                    r0_est = min_r0
                if r0_est > min(3.2 * a1, 1.2 * op.atr5):
                    continue
                if st["obs"] is None:
                    st["obs"] = sd.obstacles(op.m)
                o1, o2 = st["obs"]
                if mi_.c[i] > o1 + 0.15 * a1:
                    o1, o2 = o2, o2 + 3.0 * op.atr5
                if (o1 - ent_est) < cfg.room_mult * r0_est:
                    continue
                k = i + 1
                slip_k = cfg.slip_abs if cfg.slip_abs is not None else cfg.slip_bps * 1e-4 * abs(mi_.o[k])
                ent = mi_.o[k] + slip_k
                r0 = ent - stop0
                if mi_.o[k] <= stop0 or r0 <= 0.25 * r0_est:
                    continue
                r, kind, jx, moves, upg, mfe, xpx, trail, live_end = sd.simulate(k, ent, stop0, r0, o1, o2, policy, op.atr5)
                trades.append(dict(sym=sym, side=s, cls=op.cls, day_int=dk, macro_sup=op.macro_sup,
                                   opp_end=int(sd.me.end[op.m]), sig_end=int(mi_.end[i]), entry_end=int(mi_.end[k]), exit_end=int(mi_.end[jx]),
                                   entry=float(abs(ent)), stop0=float(abs(stop0)), r0=float(r0), risk_bps=float(r0 / abs(ent) * 1e4),
                                   upper_invalid=float(abs(op.upper_invalid)), obstacle=float(abs(o1)), room_r=float((o1 - ent) / r0),
                                   r=float(r), ret_bps=float(r * r0 / abs(ent) * 1e4), kind=kind, moves=moves, upg=upg, mfe_r=mfe,
                                   bars=int(jx - k), policy=policy, live_stop=float(abs(live_end)),
                                   trail=[(int(mi_.end[a_]), float(abs(b_))) for a_, b_ in trail], obstacle2=float(abs(o2)),
                                   daily_dir=int(self.day_dir.get(dk, 0)), attempt=st["attempts"] + 1))
                busy = jx if kind != "open" else 10 ** 12
                day_cnt[dk] = day_cnt.get(dk, 0) + 1
                st["attempts"] += 1
                if kind in ("stop", "stop_gap") and st["attempts"] < cfg.max_attempts and day_cnt[dk] < cfg.max_day_trades:
                    st["pos"] = jx + 1
                else:
                    st["attempts"] = cfg.max_attempts
                break
        return trades


# ----------------------------------------------------------------------------- loaders
def agg_bins(o, h, l, c, v, end, width_min, first_end_clock=571):
    """Aggregate END-labelled RTH 1m bars into bins of width_min minutes anchored at 09:30."""
    df = pd.DataFrame({"o": o, "h": h, "l": l, "c": c, "v": v, "end": end})
    day = df.end // 1440
    me = df.end % 1440
    bn = (me - first_end_clock) // width_min
    g = df.groupby([day, bn], sort=True)
    out = pd.DataFrame({"o": g.o.first(), "h": g.h.max(), "l": g.l.min(), "c": g.c.last(), "v": g.v.sum()})
    d = np.array([k[0] for k in out.index], dtype=np.int64)
    b = np.array([k[1] for k in out.index], dtype=np.int64)
    out_end = d * 1440 + 570 + (b + 1) * width_min
    return dict(o=out.o.to_numpy(), h=out.h.to_numpy(), l=out.l.to_numpy(), c=out.c.to_numpy(), v=out.v.to_numpy(), end=out_end)


def frame_from_df(df):
    """df indexed by END label (naive ET) with open/high/low/close(/volume)."""
    end = (df.index.values.astype("datetime64[m]").astype("int64")).astype(np.int64)
    return dict(o=df.open.to_numpy(float), h=df.high.to_numpy(float), l=df.low.to_numpy(float), c=df.close.to_numpy(float),
                v=(df.volume.fillna(0).to_numpy(float) if "volume" in df else np.zeros(len(df))), end=end)


def daily_direction(close_by_day: pd.Series):
    """Bob's day filter: previous closed day close vs MA20 and MA20 slope. Returns {day_int(of trading day): dir}."""
    c = close_by_day.sort_index()
    ma = c.rolling(20).mean()
    d = np.where((c > ma) & (ma > ma.shift(1)), 1, np.where((c < ma) & (ma < ma.shift(1)), -1, 0))
    s = pd.Series(d, index=c.index).shift(1)
    out = {}
    for ts, v in s.items():
        if v == v:
            out[int((pd.Timestamp(ts) - pd.Timestamp("1970-01-01")).days)] = int(v)
    return out


# ---------------------------------------------------------------- v3.1 switch (audit-driven fixes, pre-declared, run once)
import os as _os
V31 = bool(_os.environ.get("LHJ_V31"))
TAG = "_v31" if V31 else ""


def v31_kw():
    return dict(micro_after=True, sig_low=True, split_cons=True) if V31 else {}
