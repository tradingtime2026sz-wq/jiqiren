"""从富途 OpenD 拉真实账户的成交订单和持仓，转成和老虎订单同一种 dict，落成本地 JSON。

只读：本模块只调用查询接口（账户列表、历史订单、历史成交、订单费用、持仓），
不调用下单 / 改单 / 撤单，也不解锁交易——交易密码只能由本人在 OpenD 里输入。

萬里 2026-12-28：「后面不要看 tiger 了，看 futu 的 openD」。下游（ledger、复盘、对账）只认老虎那种
订单 dict，所以这里把富途的成交按「订单 × 合约」合成同样的 dict，下游一行不用改。
"""
from __future__ import annotations

import os
import re
import socket
import time
from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Any

from .config import ET

WINDOW_DAYS = 89          # 和老虎一样按 89 天切窗，单次查询不拉太长
MIN_INTERVAL_SEC = 3.2    # 富途交易查询限流：同一账户 30 秒内最多 10 次
FEE_BATCH = 100           # 订单费用一次查多少张
OPTION_CODE = re.compile(r"^US\.(?P<sym>.+?)(?P<exp>\d{6})(?P<right>[CP])(?P<strike>\d+)$")
FILLED_STATUS = ("FILLED_ALL", "FILLED_PART", "CANCELLED_PART")
BUY_SIDES = ("BUY", "BUY_BACK")


def parse_code(code: str) -> dict:
    """富途代码 → 老虎那种合约 dict。期权如 US.MSFT261218P400000（行权价 ×1000），其余按正股算。"""
    m = OPTION_CODE.match(code or "")
    if m:
        return {"symbol": m["sym"], "sec_type": "OPT", "currency": "USD", "expiry": "20" + m["exp"],
                "strike": int(m["strike"]) / 1000, "put_call": "CALL" if m["right"] == "C" else "PUT",
                "multiplier": 100, "identifier": code, "market": "US", "local_symbol": code}
    sym = (code or "").split(".", 1)[-1]
    return {"symbol": sym, "sec_type": "STK", "currency": "USD", "expiry": None, "strike": None,
            "put_call": None, "multiplier": 1, "identifier": code, "market": "US", "local_symbol": code}


def to_ms(text: Any) -> int:
    """富途时间串（美股按美东，形如 2026-12-22 11:00:30.970）→ 毫秒时间戳；空值给 0。"""
    s = str(text or "").strip()
    if len(s) < 19 or s in ("N/A",):
        return 0
    dt = datetime.strptime(s[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=ET)
    frac = s[20:23] if len(s) > 20 and s[19] == "." else ""
    return int(dt.timestamp()) * 1000 + (int(frac.ljust(3, "0")) if frac.isdigit() else 0)


def expiry_close_ms(contract: dict) -> int:
    """期权到期日美东 16:00 的毫秒时间戳；不是期权给 0。"""
    exp = contract.get("expiry")
    if contract.get("sec_type") != "OPT" or not exp:
        return 0
    return int(datetime(int(exp[:4]), int(exp[4:6]), int(exp[6:8]), 16, 0, tzinfo=ET).timestamp() * 1000)


def pick_account(rows: list[dict], tail: str | None = None) -> int:
    """从账户列表里挑复盘用的那个：真实环境、状态正常、有美股权限；多个时用尾号指定。"""
    ok = [r for r in rows if str(r.get("trd_env")) == "REAL" and str(r.get("acc_status")) == "ACTIVE"
          and "US" in (r.get("trdmarket_auth") or [])]
    if tail:
        ok = [r for r in ok if str(r.get("acc_id")).endswith(str(tail))]
    if len(ok) != 1:
        raise RuntimeError(f"富途名下可用的真实美股账户有 {len(ok)} 个，要正好 1 个；"
                           "多个时设环境变量 FUTU_REVIEW_ACC_TAIL=账号尾号四位 来指定")
    return int(ok[0]["acc_id"])


def to_orders(order_rows: list[dict], deal_rows: list[dict], fees: dict[str, float]) -> list[dict]:
    """富途的订单、成交、费用 → 老虎格式的订单 dict 列表（按成交时间排序）。

    一张订单在成交表里只有一个合约，就合成一张；有多个合约（组合单），每个合约各成一张，
    编号加序号，费用按张数分摊。成交表里找不到的订单，退回用订单自己的成交量和均价。
    反过来，订单表里找不到的成交也要留：富途的订单表按下单日筛、成交表按成交日筛，
    隔几天才成交的挂单，短区间里只有成交、没有订单。

    费用没查到的，fee_known 记 False，合并时不拿 0 去盖掉以前查到的费用。

    到期之后才出现的期权记录是富途的到期清算，不是真成交：价格为 0 的（作废）丢掉，
    交给下游按到期日收盘价自己推断，和老虎的口径一致；价格大于 0 的（按内在价值了结）
    保留，成交时间记在到期日 16:00。
    """
    deals: dict[str, dict[tuple, list[dict]]] = defaultdict(lambda: defaultdict(list))
    for d in deal_rows:
        if str(d.get("status", "OK")) != "OK" or float(d.get("qty") or 0) <= 0:
            continue
        deals[str(d["order_id"])][(d["code"], str(d.get("trd_side")))].append(d)
    known = {str(o["order_id"]) for o in order_rows}
    late = [{"order_id": oid, "order_type": "", "order_status": "FILLED_ALL", "time_in_force": "",
             "strategy_type": "", "deals_only": True} for oid in deals if oid not in known]
    out: list[dict] = []
    for o in [*order_rows, *late]:
        oid = str(o["order_id"])
        if float(o.get("dealt_qty") or 0) <= 0 and oid not in deals:
            continue
        groups = deals.get(oid) or {(o["code"], str(o.get("trd_side"))): []}
        units = sum(sum(float(x["qty"]) for x in g) for g in groups.values()) or float(o.get("dealt_qty") or 0) or 1.0
        fee_total = float(fees.get(oid) or 0)
        for i, ((code, side), g) in enumerate(sorted(groups.items())):
            if g:
                qty = sum(float(x["qty"]) for x in g)
                price = sum(float(x["qty"]) * float(x["price"]) for x in g) / qty
                traded = max(to_ms(x.get("create_time")) for x in g)
            else:
                qty, price = float(o.get("dealt_qty") or 0), float(o.get("dealt_avg_price") or 0)
                traded = to_ms(o.get("updated_time"))
            contract = parse_code(code)
            traded = traded or to_ms(o.get("updated_time"))
            closed_at = expiry_close_ms(contract)
            if closed_at and traded > closed_at:
                if price <= 0:
                    continue
                traded = closed_at
            out.append({
                "account": None, "id": f"futu-{oid}" + (f"-{i + 1}" if len(groups) > 1 else ""), "order_id": oid,
                "parent_id": None, "action": "BUY" if side in BUY_SIDES else "SELL",
                "order_type": str(o.get("order_type")), "quantity": float(o.get("qty") or qty), "filled": qty,
                "avg_fill_price": price, "commission": round(fee_total * qty / units, 4), "gst": 0.0,
                "limit_price": o.get("price"), "time_in_force": str(o.get("time_in_force")),
                "order_time": min(to_ms(o.get("create_time")) or traded, traded), "trade_time": traded,
                "update_time": to_ms(o.get("updated_time")) or traded, "fee_known": oid in fees,
                "deals_only": bool(o.get("deals_only")), "status": str(o.get("order_status")),
                "source": "futu", "is_open": None, "combo_type": None if len(groups) == 1 else str(o.get("strategy_type")),
                "contract": contract, "contract_legs": []})
    return sorted(out, key=lambda d: d.get("trade_time") or d.get("order_time") or 0)


def mark_pre_window_closes(orders: list[dict], positions: list[dict], today: date) -> None:
    """给「平掉取数区间之前的仓」的成交标 is_open=False（就地改），下游据此不把它当新开仓。

    富途订单不带开仓 / 平仓标记。未到期的期权合约，用当前持仓减去区间内净买入，倒推区间之前
    的持仓；和它反向的成交先算在平这部分旧仓上。已到期的合约不动，交给下游按到期推断。
    """
    held: dict[str, float] = defaultdict(float)
    for p in positions or []:
        c = p.get("contract") or {}
        if c.get("sec_type") == "OPT":
            held[c.get("identifier")] += float(p.get("quantity") or 0)
    by_code: dict[str, list[dict]] = defaultdict(list)
    for o in orders:
        c = o.get("contract") or {}
        if c.get("sec_type") == "OPT" and str(c.get("expiry") or "") >= today.strftime("%Y%m%d"):
            by_code[c.get("identifier")].append(o)
    for code, rows in by_code.items():
        signed = [(1 if o.get("action") == "BUY" else -1) * float(o.get("filled") or 0) for o in rows]
        before = held.get(code, 0.0) - sum(signed)
        left = abs(before)
        for o, q in zip(rows, signed):
            if left > 1e-9 and q * before < 0:
                o["is_open"] = False
                left -= abs(q)


def opend_up(host: str = "127.0.0.1", port: int = 11111, wait: float = 3.0) -> bool:
    """本机 OpenD 的端口通不通。不通就别建连接：富途的连接对象会一直重试，把整个进程卡住。"""
    try:
        with socket.create_connection((host, port), timeout=wait):
            return True
    except OSError:
        return False


class FutuFetcher:
    """封装富途真实账户的只读查询。连本机 OpenD（默认 127.0.0.1:11111）。"""

    token_refreshed = False   # 和 TigerFetcher 对齐：富途没有要续期的 token

    def __init__(self, host: str = "127.0.0.1", port: int = 11111, acc_tail: str | None = None) -> None:
        if not opend_up(host, port):
            raise RuntimeError(f"富途 OpenD 没开或连不上（{host}:{port}），账户订单取不到")
        from futu import OpenSecTradeContext, TrdMarket

        self._ctx = OpenSecTradeContext(filter_trdmarket=TrdMarket.US, host=host, port=port)
        self._last_call = 0.0
        self._positions: list[dict] | None = None
        try:
            rows = self._frame(self._ctx.get_acc_list())
            self.acc_id = pick_account(rows, acc_tail or os.environ.get("FUTU_REVIEW_ACC_TAIL"))
        except Exception:
            self.close()
            raise
        self.account = str(self.acc_id)

    def close(self) -> None:
        """断开 OpenD 连接（不关的话进程退不干净）。"""
        try:
            self._ctx.close()
        except Exception:  # noqa: BLE001
            pass

    @staticmethod
    def _frame(result: tuple) -> list[dict]:
        """富途接口的 (ret, data) → 行 dict 列表；查询失败直接报错，不重试。"""
        from futu import RET_OK

        ret, data = result
        if ret != RET_OK:
            raise RuntimeError(f"富途查询失败：{data}")
        return data.to_dict("records")

    def _query(self, fn, **kw) -> list[dict]:
        """带限流的真实账户查询。"""
        from futu import TrdEnv

        wait = MIN_INTERVAL_SEC - (time.monotonic() - self._last_call)
        if wait > 0:
            time.sleep(wait)
        self._last_call = time.monotonic()
        return self._frame(fn(trd_env=TrdEnv.REAL, acc_id=self.acc_id, **kw))

    def orders(self, start: date, end: date) -> list[dict]:
        """拉 [start, end] 区间所有有成交的订单，转成老虎格式。"""
        o_rows: dict[str, dict] = {}
        d_rows: dict[str, dict] = {}
        cur = start
        while cur <= end:
            win_end = min(cur + timedelta(days=WINDOW_DAYS - 1), end)
            span = {"start": f"{cur} 00:00:00", "end": f"{win_end} 23:59:59"}
            for r in self._query(self._ctx.history_order_list_query, status_filter_list=list(FILLED_STATUS), **span):
                if float(r.get("dealt_qty") or 0) > 0:
                    o_rows[str(r["order_id"])] = r
            for r in self._query(self._ctx.history_deal_list_query, **span):
                d_rows[str(r["deal_id"])] = r
            cur = win_end + timedelta(days=1)
        ids = list(dict.fromkeys([*o_rows, *(str(r["order_id"]) for r in d_rows.values())]))
        fees: dict[str, float] = {}
        for i in range(0, len(ids), FEE_BATCH):
            try:
                for r in self._query(self._ctx.order_fee_query, order_id_list=ids[i:i + FEE_BATCH]):
                    fees[str(r["order_id"])] = float(r.get("fee_amount") or 0)
            except RuntimeError as e:   # 费用查不到不挡复盘：以前查到过的沿用，没查到过的按 0 算
                print(f"富途订单费用有 {len(ids[i:i + FEE_BATCH])} 张没查到，这次沿用旧数或按 0 算：{e}")
        out = to_orders(list(o_rows.values()), list(d_rows.values()), fees)
        mark_pre_window_closes(out, self.positions(), datetime.now(tz=ET).date())
        return out

    def positions(self) -> list[dict]:
        """美股持仓快照（期权 + 正股），形状同老虎：contract + quantity。"""
        from futu import TrdMarket

        if self._positions is not None:
            return self._positions
        out = []
        for r in self._query(self._ctx.position_list_query, position_market=TrdMarket.US):
            qty = float(r.get("qty") or 0)
            if qty == 0:
                continue
            sign = -1 if str(r.get("position_side")) == "SHORT" and qty > 0 else 1
            out.append({"contract": parse_code(r["code"]), "quantity": sign * qty, "position_qty": sign * qty,
                        "average_cost": r.get("cost_price"), "source": "futu"})
        self._positions = out
        return out
