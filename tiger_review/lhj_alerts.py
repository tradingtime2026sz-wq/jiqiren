"""盘中机械确认播报（李汉军体系 v2）→ Telegram。

方向由盘前作战卡 / 人工名单先定，本程序只在「已收盘的 5 分钟线」满足回踩+右侧确认时说一句：什么票、做多还是做空、
保护位在哪、先平一半放哪、剩下怎么走。指数一律不播（river 2026-11-24：阶段性不做指数）。

  python -m tiger_review lhj-alerts --dry-run --once          # 实时数据，只打印
  python -m tiger_review lhj-alerts --replay 2026-11-24       # 用历史 5 分钟线回放当天，只打印
  python -m tiger_review lhj-alerts                           # 实盘：只发群（chat_id 里的群/频道行）

名单来源（合并去重）：
  1) ~/Codes/reports/盘前作战卡/<日期>/odte.json 里带方向的非指数个股（attack + 进攻候选/可下/等确认），按文件改动时间热重载；
  2) data/lhj_watchlist.json（人工加的个股或全球期货，格式见 deploy/lhj_watchlist.example.json）。
"""
from __future__ import annotations

import json
import re
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib import request

import numpy as np

from .alerts import CARDS, INDEX_NO_TRADE, Telegram, log
from .config import DATA_DIR, ET, close_hm, is_trading_day
from . import lhj_quant as q

INDEX_BLOCK = frozenset(INDEX_NO_TRADE) | {"SOXX", "SMH", "XLK", "VIXY", "UVXY", "SOXL", "SOXS", "SPXL", "SPXU", "UPRO", "QLD", "QID", "PSQ", "SH", "SDS", "SSO", "TNA", "TZA", "TECL",
                                           "TECS", "QQQM", "VOO", "IVV", "VTI", "XLF", "XLE", "XLV", "XLY", "XLP", "XLI", "XLU", "XLB", "XLRE", "XLC", "IYW", "VGT", "FNGU", "FNGD", "SVXY", "VXX", "TQQQ", "SQQQ"}
WATCHLIST = DATA_DIR / "lhj_watchlist.json"
OK_TIERS = ("进攻候选", "可下", "等确认")

# 历史基准（research/李汉军体系-Bob资料核验与三市场机械量化-2026-11-25/results，2024-10~2026-10，49 只大票，5 分钟，split 出场，扣 4 bps）
BASELINE = ("历史参考（不代表未来）：两年 49 只大票回测中，方向判对时约 6 成赢、盈亏比约 1.4，判错时仅约 2 成赢；"
            "按已触发交易算方向需对约 61%、按盘前选票算（确认会拦掉约四分之一错单）需对约 54% 才打平。")
FUT_BASELINE = ("历史参考（不代表未来）：近两年期货正期望几乎全部来自黄金、白银大牛市（剔除金银后为负），震荡品种为负；"
                "只对人工已定方向的非指数品种做机械参考。")
DISCLAIMER = "（机械参考，非投资建议，不保证盈利）"
FUT_INDEX_BLOCK = frozenset({"NQ", "MNQ", "ES", "MES", "RTY", "M2K", "YM", "MYM", "NKD", "HSI", "MHI"})
FRESH_MIN = 6          # 信号超过 6 分钟才被看到＝陈旧，不播（只记日志）
_CALLPUT = re.compile(r"(?<![A-Za-z])(Call|Put|call|put)(?![A-Za-z])")


# ------------------------------------------------------------------------------------------ 名单
def _side(v) -> int | None:
    if v in (1, "long", "Call", "call", "多", "做多"):
        return 1
    if v in (-1, "short", "Put", "put", "空", "做空"):
        return -1
    return None


def card_items(day: date) -> tuple[list[dict], float | None]:
    path = CARDS / str(day) / "odte.json"
    try:
        mtime = path.stat().st_mtime
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return [], None
    seen, out = set(), []

    def add(sym, side, tier):
        sym = str(sym or "").upper()
        s = _side(side)
        if not sym or s is None or sym in INDEX_BLOCK or (sym, s) in seen:
            return
        seen.add((sym, s))
        out.append(dict(sym=sym, side=s, market="stock", source=f"作战卡·{tier}"))

    for a in raw.get("attack", []) or []:
        add(a.get("sym"), a.get("side"), "主攻")
    for r in raw.get("rows", []) or []:
        tier = r.get("tier") or r.get("state") or ""
        if str(day) >= "2026-11-18" and r.get("since") not in (str(day), None) and tier in ("已了结", "已失效"):
            continue
        if tier in OK_TIERS:
            add(r.get("sym"), r.get("side"), tier)
    return out, mtime


def manual_items(day: date) -> list[dict]:
    try:
        raw = json.loads(WATCHLIST.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    out = []
    for kind, key in (("stock", "stocks"), ("futures", "futures")):
        for it in raw.get(key, []) or []:
            s = _side(it.get("side"))
            exp = it.get("expires")
            if s is None or not it.get("sym") or (exp and str(day) > exp) or it.get("enabled") is False:
                continue
            sym = str(it["sym"]).upper()
            ysym = str(it.get("yahoo") or "").upper().split("=")[0]
            if sym in INDEX_BLOCK or sym in FUT_INDEX_BLOCK or (ysym and (ysym in INDEX_BLOCK or ysym in FUT_INDEX_BLOCK)):
                continue            # 阶段性不做指数开仓（river 2026-11-24，R-0070），期货指数同样不播
            out.append(dict(sym=sym, side=s, market=kind, yahoo=it.get("yahoo"), source="人工名单", note=it.get("note", "")))
    return out


def merged_items(day: date) -> tuple[list[dict], float | None]:
    items, mtime = card_items(day)
    keys = {(i["sym"], i["side"]) for i in items}
    items += [m for m in manual_items(day) if (m["sym"], m["side"]) not in keys]
    return items, mtime


# ------------------------------------------------------------------------------------------ 行情
def yahoo_rows(symbol: str, interval: str = "5m", rng: str = "60d", cache: bool = True, ttl: int = 600) -> list[dict]:
    """Yahoo 免费线（K 线开始时间 → 转成结束时间）。UA 必须是短的 Mozilla/5.0，长 UA 会被 429。"""
    path = DATA_DIR / "cache" / "yahoo" / f"{symbol.replace('=', '_')}_{interval}_{rng}.json"
    if cache and path.exists() and time.time() - path.stat().st_mtime < ttl:
        return json.loads(path.read_text())
    last = None
    for host in ("query1", "query2"):
        try:
            req = request.Request(f"https://{host}.finance.yahoo.com/v8/finance/chart/{symbol}?interval={interval}&range={rng}&includePrePost=false",
                                  headers={"User-Agent": "Mozilla/5.0"})
            with request.urlopen(req, timeout=30) as r:
                j = json.loads(r.read())["chart"]["result"][0]
            break
        except Exception as e:  # noqa: BLE001
            last = e
    else:
        raise RuntimeError(f"Yahoo 取数失败 {symbol}：{type(last).__name__}")
    mins = {"1m": 1, "2m": 2, "5m": 5, "15m": 15, "60m": 60}[interval]
    qt = j["indicators"]["quote"][0]
    rows = []
    for k, ts in enumerate(j["timestamp"]):
        if qt["close"][k] is None:
            continue
        end = datetime.fromtimestamp(ts, ET).replace(tzinfo=None) + timedelta(minutes=mins)
        rows.append(dict(time_key=end.strftime("%Y-%m-%d %H:%M:%S"), open=qt["open"][k], high=qt["high"][k],
                         low=qt["low"][k], close=qt["close"][k], volume=qt["volume"][k] or 0))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(rows))
    return rows


class FutuFeed:
    """OpenD 5 分钟线（Mac Studio 上 OpenD 常驻）。订阅额度按代码数算，名单上多少只订多少只。"""

    def __init__(self, syms: list[str], kinds: tuple = ("5m",)):
        from futu import KLType, OpenQuoteContext, RET_OK, SubType
        self.ok = RET_OK
        self.kl = {"5m": KLType.K_5M, "1m": KLType.K_1M}
        self.k = self.kl["5m"]
        self.ctx = OpenQuoteContext(host="127.0.0.1", port=11111)
        codes = [f"US.{s}" for s in syms]
        ret, msg = self.ctx.subscribe(codes, [{"5m": SubType.K_5M, "1m": SubType.K_1M}[k] for k in kinds])
        if ret != RET_OK:
            self.ctx.close()
            raise RuntimeError("OpenD 5 分钟线订阅失败（行情权限或订阅额度）")

    def rows(self, sym: str, kind: str = "5m") -> list[dict]:
        ret, frame = self.ctx.get_cur_kline(f"US.{sym}", 1000, self.kl[kind])
        if ret != self.ok:
            raise RuntimeError(f"{sym} 5 分钟线读取失败")
        return frame.to_dict(orient="records")

    def close(self) -> None:
        self.ctx.close()


# ------------------------------------------------------------------------------------------ 文案
def _hm(end_minutes: int) -> str:
    t = datetime(1970, 1, 1) + timedelta(minutes=int(end_minutes))
    return t.strftime("%H:%M")


def _px(x: float) -> str:
    return f"{x:,.2f}"


def msg_signal(item: dict, sig: dict, plan: dict) -> str:
    s = item["side"]
    word = "做多" if s == 1 else "做空"
    ref = s * sig["close_s"]
    risk_pct = plan["risk_bps"] / 100
    cross = "跌破均线" if s == 1 else "涨回均线上方"
    lines = [
        f"【机械确认·{word}】{item['sym']}  {_hm(sig['signal_end'])} 美东 {DISCLAIMER}",
        f"刚发生：盘前方向是{word}（{item['source']}）。5 分钟线先回踩均线/均价，刚收出顺方向的 K 线并越过上一根的极值，确认站稳。",
        f"参考计划（机械规则，非投资建议，不保证盈利）：现价约 {_px(ref)}。保护位 {_px(plan['stop'])}（约 {risk_pct:.2f}% 的风险），价格碰到就平。"
        f"走到 {_px(plan['tp1'])} 先平一半，剩下一半把保护移到进场价，之后 5 分钟收盘{cross}或到 15:55 就平。",
        "为什么：这套只管「什么时候进、保护放哪」，方向来自盘前判断；每票每天只播第一次确认。",
        BASELINE,
    ]
    return "\n".join(lines)


_FOLLOW_TXT = {
    "stopped": "保护位被碰，全部平仓",
    "eod": "到 15:55 收盘价，全部平仓",
    "tp1_then_be": "先平的一半已落袋，剩下一半回到进场价被保护单平掉",
    "tp1_then_ma20": "先平的一半已落袋，剩下一半因 5 分钟收盘跌破均线平仓",
    "tp1_then_eod": "先平的一半已落袋，剩下一半到 15:55 收盘平仓",
}


def msg_follow(item: dict, sig: dict, st: dict) -> str | None:
    word = "做多" if item["side"] == 1 else "做空"
    if st["state"] in _FOLLOW_TXT:
        r = st["r"]
        why = _FOLLOW_TXT[st["state"]]
        if item["side"] == -1:
            why = why.replace("跌破均线", "涨回均线上方")
        return (f"【平仓】{item['sym']}（{word}）{_hm(st['exit_end'])} 美东：{why}，"
                f"成交参考 {_px(st['exit_px'])}，约 {r:+.2f} 倍风险。{DISCLAIMER}")
    if st["state"] == "tp1_holding" and st.get("tp1_end"):
        return (f"【先平一半】{item['sym']}（{word}）{_hm(st['tp1_end'])} 美东：到第一目标，先落袋一半；"
                f"剩下一半保护已移到进场价，现在均线防守线 {_px(st['ma_floor'])}。{DISCLAIMER}")
    return None


# ------------------------------------------------------------------------------------------ 期货（15 分钟回踩确认，方向人工定）
def fut_signal(rows15: list[dict], s: int) -> dict | None:
    """和研究里的 swing() 同一套进场条件，只看最新一根已收盘的 15 分钟线。"""
    if len(rows15) < 70:
        return None
    c = np.array([r["close"] for r in rows15], float)
    o = np.array([r["open"] for r in rows15], float)
    h = np.array([r["high"] for r in rows15], float)
    l = np.array([r["low"] for r in rows15], float)
    import pandas as pd
    ma20 = pd.Series(c).rolling(20).mean().to_numpy()
    ma60 = pd.Series(c).rolling(60).mean().to_numpy()
    cp = np.r_[c[:1], c[:-1]]
    atr = pd.Series(np.maximum(h - l, np.maximum(np.abs(h - cp), np.abs(l - cp)))).rolling(14).mean().to_numpy()
    i = len(c) - 1
    if not np.isfinite(atr[i]) or atr[i] <= 0:
        return None
    if s == 1:
        if not (ma20[i] > ma60[i] and ma20[i] > ma20[i - 3]):
            return None
        pl = l[i - 3:i + 1].min()
        if not (pl <= ma20[i] + 0.35 * atr[i] and c[i] > ma20[i] and c[i] > o[i] and c[i] > h[i - 1]):
            return None
        ent = c[i]
        r0 = float(np.clip(ent - (pl - 0.2 * atr[i]), 0.8 * atr[i], 2.2 * atr[i]))
        return dict(entry=ent, stop=ent - r0, tp=ent + 2.5 * r0, r0=r0, time_key=rows15[i]["time_key"])
    if not (ma20[i] < ma60[i] and ma20[i] < ma20[i - 3]):
        return None
    ph = h[i - 3:i + 1].max()
    if not (ph >= ma20[i] - 0.35 * atr[i] and c[i] < ma20[i] and c[i] < o[i] and c[i] < l[i - 1]):
        return None
    ent = c[i]
    r0 = float(np.clip((ph + 0.2 * atr[i]) - ent, 0.8 * atr[i], 2.2 * atr[i]))
    return dict(entry=ent, stop=ent + r0, tp=ent - 2.5 * r0, r0=r0, time_key=rows15[i]["time_key"])


def to15(rows5: list[dict], now_naive: datetime | None = None) -> list[dict]:
    """5 分钟线聚成 15 分钟线。只保留「凑满 3 根且已收盘」的桶，半根 15 分钟线不进信号。"""
    import pandas as pd
    if not rows5:
        return []
    df = pd.DataFrame(rows5)
    df["end"] = pd.to_datetime(df.time_key)
    st = df.end - pd.Timedelta(minutes=5)
    g = df.groupby(st.dt.floor("15min"))
    out = pd.DataFrame({"open": g.open.first(), "high": g.high.max(), "low": g.low.min(), "close": g.close.last(), "cnt": g.close.count()})
    out.index = out.index + pd.Timedelta(minutes=15)
    out = out[out.cnt == 3]
    if now_naive is not None:
        out = out[out.index <= pd.Timestamp(now_naive)]
    return [dict(time_key=t.strftime("%Y-%m-%d %H:%M:%S"), open=r.open, high=r.high, low=r.low, close=r.close) for t, r in out.iterrows()]


def msg_fut(item: dict, f: dict) -> str:
    s = item["side"]
    word = "做多" if s == 1 else "做空"
    sym = item["sym"]
    return "\n".join([
        f"【机械确认·{word}】{sym}（期货）{f['time_key'][11:16]} 美东 {DISCLAIMER}",
        f"刚发生：盘前/人工方向是{word}。15 分钟线回踩均线后收出顺方向的确认 K 线。",
        f"参考计划（机械规则，非投资建议，不保证盈利）：参考价 {_px(f['entry'])}，初始保护位 {_px(f['stop'])}；"
        "浮盈满一倍风险后，15 分钟收盘反向穿过 20 均线就平；最长持 35 根 15 分钟线（约 8.75 小时）。本程序期货只播进场，平仓请人工跟踪。",
        FUT_BASELINE,
    ])


# ------------------------------------------------------------------------------------------ 主循环
class State:
    def __init__(self, day: date, persistent: bool):
        self.path = DATA_DIR / "raw" / f"lhj_sent_{day}.json"
        self.persistent = persistent
        self.sent: dict[str, str] = {}
        self.plans: dict[str, dict] = {}      # 首次播出的保护位/目标位，后续跟踪一律用它
        self.dirs: dict[str, int] = {}        # 每票每天只认一个方向
        if persistent and self.path.exists():
            try:
                raw = json.loads(self.path.read_text())
                if "sent" in raw and isinstance(raw["sent"], dict):
                    self.sent, self.plans, self.dirs = raw["sent"], raw.get("plans", {}), raw.get("dirs", {})
                else:
                    self.sent = raw       # 旧格式
            except ValueError:
                pass

    def _save(self) -> None:
        if self.persistent:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(dict(sent=self.sent, plans=self.plans, dirs=self.dirs), ensure_ascii=False, indent=1))

    def seen(self, key: str) -> bool:
        return key in self.sent

    def mark(self, key: str, at: datetime) -> None:
        self.sent[key] = at.isoformat()
        self._save()

    def set_plan(self, sym: str, s: int, plan: dict) -> None:
        self.plans[sym] = {k: v for k, v in plan.items()}
        self.dirs[sym] = s
        self._save()

    def get_plan(self, sym: str) -> dict | None:
        return self.plans.get(sym)


def _gate(text: str) -> bool:
    """发出前检查（团队仓库在才查，有红灯不发）。固定模板，查了记账。"""
    if _CALLPUT.search(text):
        log("发出前检查红灯（出现 Call/Put 字样），没发")
        return False
    if DISCLAIMER not in text:
        log("发出前检查红灯（缺风险提示），没发")
        return False
    try:
        import sys
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
        import outgate
        ok, report = outgate.lint(text, "telegram", source="lhj-alerts", enforce=True)
        if not ok:
            log(f"发出前检查红灯，没发：{report[:200]}")
        return ok
    except Exception as exc:  # noqa: BLE001  检查没跑成＝不发（宁可漏播，不可乱播）
        log(f"发出前检查没跑成（{type(exc).__name__}），按安全门拦下不发")
        return False


def _rth_rows(rows: list[dict], cutoff: str) -> list[dict]:
    """只留已收盘、且在常规盘（K 线结束时刻 09:35–16:00）内的 5 分钟线，VWAP/均线才和研究口径一致。"""
    return [r for r in rows if r["time_key"] <= cutoff and "09:35:00" <= r["time_key"][11:19] <= "16:00:00"]


def step(day: date, now: datetime, items: list[dict], get_rows, state: State, send, is_live: bool = False) -> int:
    """对每个名单项评估一次，发出新信号 / 平仓消息。返回发出条数。

    is_live=True：实盘，K 线要比现在早 10 秒以上才算收盘（不读未封口的线）。
    """
    n = 0
    now_naive = now.replace(tzinfo=None)
    cutoff_dt = now_naive - timedelta(seconds=10) if is_live else now_naive
    cutoff = cutoff_dt.strftime("%Y-%m-%d %H:%M:%S")
    for item in items:
        sym, s = item["sym"], item["side"]
        try:
            if item["market"] == "futures":
                rows = [r for r in get_rows(item) if r["time_key"] <= cutoff]
                f = fut_signal(to15(rows, cutoff_dt), s)
                if f:
                    age = now_naive - datetime.fromisoformat(f["time_key"])
                    if timedelta(0) <= age <= timedelta(minutes=20):
                        key = f"fut:{sym}:{s}:{f['time_key']}"
                        if not state.seen(key):
                            text = msg_fut(item, f)
                            if _gate(text) and send(now, text):
                                state.mark(key, now)
                                n += 1
                continue
            prev = state.dirs.get(sym)
            if prev is not None and prev != s:           # 已播过进场的票，卡片/名单把方向改了：立刻说，不等新信号
                fk = f"stk:{sym}:{day}:flip"
                if not state.seen(fk):
                    old, new = ("做多" if prev == 1 else "做空"), ("做多" if s == 1 else "做空")
                    pl = state.get_plan(sym) or {}
                    stop_txt = f"，原保护位 {_px(pl['stop'])}" if pl.get("stop") else ""
                    text = (f"【方向改判】{sym} 方向由{old}改为{new}。早先播的{old}单{stop_txt}，机械跟踪已停止，"
                            f"已有仓位请自行处理；今天不再播{new}的进场。{DISCLAIMER}")
                    if _gate(text) and send(now, text):
                        state.mark(fk, now)
                        n += 1
                continue
            rows = _rth_rows(get_rows(item), cutoff)
            if len(rows) < 40:
                continue
            b = q.bars_from_rows(rows)
            di = int((datetime(day.year, day.month, day.day) - datetime(1970, 1, 1)).days)
            sig = q.find_signal(b, di, s)
            if sig is None:
                continue
            ekey = f"stk:{sym}:{day}"                       # 每票每天一条进场消息，与换数据源、信号时刻无关
            if not state.seen(ekey):
                if state.seen(ekey + ":stale"):
                    continue
                sig_dt = datetime(1970, 1, 1) + timedelta(minutes=int(sig["signal_end"]))
                if now_naive - sig_dt > timedelta(minutes=FRESH_MIN) or now_naive < sig_dt:
                    log(f"lhj {sym} 跳过陈旧信号 {_hm(sig['signal_end'])}（现在才看到），不播")
                    state.mark(ekey + ":stale", now)
                    continue
                plan = q.plan_from_signal(b, sig, s)
                text = msg_signal(item, sig, plan)
                if _gate(text) and send(now, text):
                    state.set_plan(sym, s, plan)
                    state.mark(ekey, now)
                    n += 1
                continue
            if state.dirs.get(sym) != s:
                continue
            saved = state.get_plan(sym) or q.plan_from_signal(b, sig, s)
            has_next = bool(sig["i"] + 1 < len(b.c) and b.day[sig["i"] + 1] == b.day[sig["i"]])
            st = q.follow(b, sig, dict(saved, entry_confirmed=has_next), s)
            fkey = f"{ekey}:{st['state']}"
            if st["state"] not in ("signal", "holding") and not state.seen(fkey):
                text = msg_follow(item, sig, st)
                if text and _gate(text) and send(now, text):
                    state.mark(fkey, now)
                    n += 1
        except Exception as exc:  # noqa: BLE001
            log(f"lhj {sym} 本轮跳过：{type(exc).__name__}")
    return n


def replay(day: date, items: list[dict]) -> list[str]:
    """用历史 5 分钟线把当天按 5 分钟一步走一遍，返回会发出的全部消息。"""
    cache = {}

    def get_rows(item):
        sym = item["yahoo"] if item["market"] == "futures" and item.get("yahoo") else item["sym"]
        if sym not in cache:
            cache[sym] = yahoo_rows(sym, "5m", "60d")
        return cache[sym]

    state, out = State(day, persistent=False), []
    t = datetime(day.year, day.month, day.day, 9, 45, tzinfo=ET)
    end = datetime(day.year, day.month, day.day, 15, 55, tzinfo=ET)
    while t <= end:
        step(day, t, items, get_rows, state, lambda at, text: out.append(f"[{at:%H:%M} 美东]\n{text}") or True)
        t += timedelta(minutes=5)
    return out


def live(day: date, dry: bool, once: bool) -> None:
    tg = Telegram(dry)
    state = State(day, persistent=not dry)
    items, seen_mtime = merged_items(day)
    feed, cache = None, {}
    c_hm = close_hm(day)
    log(f"lhj-alerts 启动：{len(items)} 项 {[(i['sym'], i['side']) for i in items]}")
    try:
        while True:
            now = datetime.now(ET)
            hm = now.strftime("%H:%M")
            if not once and (now.date() != day or hm >= c_hm):
                return
            if not once and hm < "09:45":
                time.sleep(30)
                continue
            mt = None
            try:
                mt = (CARDS / str(day) / "odte.json").stat().st_mtime
            except OSError:
                pass
            if mt and mt != seen_mtime and time.time() - mt >= 5:
                seen_mtime = mt
                items, _ = merged_items(day)
                log(f"lhj 名单热重载：{[(i['sym'], i['side']) for i in items]}")
                feed = None
            else:
                items = merged_items(day)[0] if not items else items
            stocks = sorted({i["sym"] for i in items if i["market"] == "stock"})

            def get_rows(item):
                nonlocal feed
                if item["market"] == "futures":
                    sym = item.get("yahoo") or item["sym"] + "=F"
                    return yahoo_rows(sym, "5m", "5d", cache=True, ttl=55)
                try:
                    if feed is None:
                        feed = FutuFeed(stocks)
                    return feed.rows(item["sym"])
                except Exception:  # noqa: BLE001  OpenD 不在就退到 Yahoo（延迟 / 可能被限流，下一轮再试）
                    return yahoo_rows(item["sym"], "5m", "5d", cache=True, ttl=55)

            started = time.monotonic()
            step(day, now, items, get_rows, state, tg.send, is_live=True)
            if once:
                return
            time.sleep(max(5, 60 - (time.monotonic() - started)))
    finally:
        if feed:
            feed.close()


def live_native(day: date, dry: bool, once: bool, mode: str) -> None:
    from . import lhj_native_alerts as na
    tg = Telegram(dry)
    state = State(day, persistent=not dry)
    items, seen_mtime = merged_items(day)
    items = [i for i in items if i["market"] == "stock"]
    feed = None
    c_hm = close_hm(day)
    _h, _m = c_hm.split(":")
    c_grace = f"{(int(_h) * 60 + int(_m) + 2) // 60:02d}:{(int(_h) * 60 + int(_m) + 2) % 60:02d}"    # 多等 2 分钟，收完最后一根 K 线好发收盘强平
    side_of = {i["sym"]: i["side"] for i in items}
    allow = (lambda sym, d, s: side_of.get(sym) == s) if mode == "card" else None
    dk_syms = sorted(side_of)
    log(f"lhj-alerts native({mode}) 启动：{dk_syms}")
    try:
        while True:
            now = datetime.now(ET)
            hm = now.strftime("%H:%M")
            if not once and (now.date() != day or hm >= c_grace):
                return
            if not once and hm < "09:45":
                time.sleep(30)
                continue
            mt = None
            try:
                mt = (CARDS / str(day) / "odte.json").stat().st_mtime
            except OSError:
                pass
            if mt and mt != seen_mtime and time.time() - mt >= 5:
                seen_mtime = mt
                items = [i for i in merged_items(day)[0] if i["market"] == "stock"]
                side_of = {i["sym"]: i["side"] for i in items}
                dk_syms = sorted(side_of)
                feed = None
                log(f"lhj native 名单热重载：{dk_syms}")

            pair_cache = {}

            def pair(sym):
                """微观/中观必须同一个数据源：任何一个读失败，两层一起退到 Yahoo。"""
                nonlocal feed
                if sym not in pair_cache:
                    try:
                        if feed is None:
                            feed = FutuFeed(dk_syms, kinds=("1m", "5m"))
                        pair_cache[sym] = (feed.rows(sym, "1m"), feed.rows(sym, "5m"))
                    except Exception:  # noqa: BLE001
                        pair_cache[sym] = (yahoo_rows(sym, "1m", "5d", cache=True, ttl=55), yahoo_rows(sym, "5m", "60d", cache=True, ttl=55))
                return pair_cache[sym]

            get_micro = lambda sym: pair(sym)[0]
            get_meso = lambda sym: pair(sym)[1]

            started = time.monotonic()
            na.native_step(day, now, dk_syms, get_micro, get_meso, state, tg.send, "作战卡名单" if mode == "card" else "作战卡票池", allow=allow, micro_min=1.0, is_live=True)
            if once:
                return
            time.sleep(max(5, 60 - (time.monotonic() - started)))
    finally:
        if feed:
            feed.close()


def cmd_lhj_alerts(args) -> None:
    try:
        mode = getattr(args, "mode", "native")
        if args.replay and mode in ("native", "card"):
            from . import lhj_native_alerts as na
            day = date.fromisoformat(args.replay)
            items, _ = merged_items(day)
            items = [i for i in items if i["market"] == "stock"]
            if args.syms:
                items = [dict(sym=s.upper(), side=1 if args.side == "long" else -1, market="stock", source="命令行") for s in args.syms.split(",")
                         if s.upper() not in INDEX_BLOCK]
            side_of = {i["sym"]: i["side"] for i in items}
            allow = (lambda sym, d, s: side_of.get(sym) == s) if mode == "card" else None
            msgs = na.replay_native(day, sorted(side_of), allow=allow)
            print(f"回放 {day}（{mode}）：票池 {sorted(side_of)}，共 {len(msgs)} 条消息")
            for m in msgs:
                print(m + "\n")
            return
        if args.replay:
            day = date.fromisoformat(args.replay)
            items, _ = merged_items(day)
            if args.syms:
                items = [dict(sym=s.upper(), side=1 if args.side == "long" else -1, market="stock", source="命令行") for s in args.syms.split(",")
                         if s.upper() not in INDEX_BLOCK]
            msgs = replay(day, items)
            print(f"回放 {day}：名单 {[(i['sym'], '多' if i['side'] == 1 else '空') for i in items]}，共 {len(msgs)} 条消息")
            for m in msgs:
                print(m + "\n")
            return
        day = datetime.now(ET).date()
        if not args.once and not is_trading_day(day):
            print("美股休市，lhj-alerts 今天不启动")
            return
        if mode in ("native", "card"):
            live_native(day, args.dry_run, args.once, mode)
        else:
            live(day, args.dry_run, args.once)
    except (OSError, ValueError, RuntimeError) as exc:
        message = f"lhj-alerts 无法运行：{type(exc).__name__}：{exc}"
        print(message)
        log(message)
        raise SystemExit(1) from None
