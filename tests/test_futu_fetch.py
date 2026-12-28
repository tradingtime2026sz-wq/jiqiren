"""富途取数：代码解析、时间换算、挑账户、成交 → 老虎格式订单 → Fill。不连 OpenD。"""
import socket
from datetime import date, datetime

import pytest

from tiger_review import fetch
from tiger_review.config import ET
from tiger_review.futu_fetch import (FutuFetcher, mark_pre_window_closes, opend_up, parse_code,
                                     pick_account, to_ms, to_orders)
from tiger_review.ledger import orders_to_fills


def order_row(oid="111", code="US.MSFT261218P400000", side="SELL", qty=2, px=1.5,
              created="2026-12-16 11:00:30.970", updated="2026-12-16 12:03:48.599", **kw):
    row = {"order_id": oid, "code": code, "trd_side": side, "qty": qty, "price": px, "dealt_qty": qty,
           "dealt_avg_price": px, "create_time": created, "updated_time": updated, "order_status": "FILLED_ALL",
           "order_type": "NORMAL", "time_in_force": "DAY", "strategy_type": "N/A", "combo_legs": []}
    row.update(kw)
    return row


def deal_row(oid="111", code="US.MSFT261218P400000", side="SELL", qty=1, px=1.5,
             at="2026-12-16 12:03:48.599", did="d1"):
    return {"deal_id": did, "order_id": oid, "code": code, "trd_side": side, "qty": qty, "price": px,
            "create_time": at, "status": "OK"}


def test_parse_option_and_stock_code():
    c = parse_code("US.MSFT261218P400000")
    assert (c["symbol"], c["sec_type"], c["expiry"], c["strike"], c["put_call"], c["multiplier"]) == \
        ("MSFT", "OPT", "20261218", 400.0, "PUT", 100)
    c = parse_code("US.SPY261231C682500")
    assert (c["symbol"], c["strike"], c["put_call"]) == ("SPY", 682.5, "CALL")
    s = parse_code("US.KO")
    assert (s["symbol"], s["sec_type"], s["multiplier"]) == ("KO", "STK", 1)


def test_time_is_read_as_eastern():
    ms = to_ms("2026-12-16 11:00:30.970")
    assert datetime.fromtimestamp(ms / 1000, tz=ET) == datetime(2026, 12, 16, 11, 0, 30, 970000, tzinfo=ET)
    assert to_ms("") == 0 and to_ms("N/A") == 0 and to_ms(None) == 0


def test_pick_account_wants_exactly_one_real_active_us_account():
    rows = [{"acc_id": 1000001, "trd_env": "REAL", "acc_status": "ACTIVE", "trdmarket_auth": ["HK", "US"]},
            {"acc_id": 2000002, "trd_env": "SIMULATE", "acc_status": "ACTIVE", "trdmarket_auth": ["US"]},
            {"acc_id": 3000003, "trd_env": "REAL", "acc_status": "DISABLED", "trdmarket_auth": ["US"]}]
    assert pick_account(rows) == 1000001
    two = rows + [{"acc_id": 4000004, "trd_env": "REAL", "acc_status": "ACTIVE", "trdmarket_auth": ["US"]}]
    with pytest.raises(RuntimeError):
        pick_account(two)
    assert pick_account(two, tail="0004") == 4000004
    with pytest.raises(RuntimeError):
        pick_account(rows[1:])


def test_deals_become_one_tiger_style_order_and_fill():
    orders = to_orders([order_row()],
                       [deal_row(qty=1, px=1.4, at="2026-12-16 11:30:00.000", did="d1"),
                        deal_row(qty=1, px=1.6, at="2026-12-16 12:03:48.599", did="d2")], {"111": 2.6})
    assert len(orders) == 1
    o = orders[0]
    assert o["id"] == "futu-111" and o["action"] == "SELL" and o["filled"] == 2
    assert o["avg_fill_price"] == pytest.approx(1.5) and o["commission"] == pytest.approx(2.6)
    assert o["trade_time"] == to_ms("2026-12-16 12:03:48.599") and o["contract"]["sec_type"] == "OPT"
    f = orders_to_fills(orders)[0]
    assert (f.underlying, f.sec_type, f.expiry, f.strike, f.right) == ("MSFT", "OPT", date(2026, 12, 18), 400.0, "P")
    assert f.qty == -2 and f.price == pytest.approx(1.5) and f.multiplier == 100 and f.fee == pytest.approx(2.6)
    assert f.ts == datetime(2026, 12, 16, 12, 3, 48, 599000, tzinfo=ET)


def test_buy_side_and_stock_order():
    orders = to_orders([order_row(oid="9", code="US.KO", side="BUY", qty=100, px=3.2)],
                       [deal_row(oid="9", code="US.KO", side="BUY", qty=100, px=3.2)], {})
    f = orders_to_fills(orders)[0]
    assert (f.underlying, f.sec_type, f.qty, f.multiplier, f.fee) == ("KO", "STK", 100, 1, 0)


def test_order_without_deals_falls_back_to_order_fields():
    orders = to_orders([order_row(oid="7", qty=3, px=2.0)], [], {"7": 1.5})
    assert orders[0]["filled"] == 3 and orders[0]["avg_fill_price"] == 2.0
    assert orders[0]["trade_time"] == to_ms("2026-12-16 12:03:48.599")


def test_unfilled_and_cancelled_deals_are_dropped():
    rows = [order_row(oid="5", dealt_qty=0)]
    assert to_orders(rows, [], {}) == []
    bad = dict(deal_row(oid="6"), status="CANCELLED")
    out = to_orders([order_row(oid="6", qty=1)], [bad], {})
    assert out[0]["filled"] == 1 and out[0]["avg_fill_price"] == 1.5   # 作废的成交不算，退回订单自己的数


def test_expiry_cleanup_records_are_not_real_fills():
    """到期后的清算记录：价格为 0 的丢掉，价格大于 0 的记在到期日 16:00。"""
    worthless = order_row(oid="20", code="US.IWM261204C250000", side="SELL", qty=1, px=0,
                          created="2026-12-05 00:34:00.000", updated="2026-12-05 00:34:00.000")
    assert to_orders([worthless], [deal_row(oid="20", code="US.IWM261204C250000", qty=1, px=0,
                                            at="2026-12-05 00:34:00.000")], {}) == []
    settled = order_row(oid="21", code="US.IWM261204C250000", side="SELL", qty=1, px=2.5,
                        created="2026-12-05 00:34:00.000", updated="2026-12-05 00:34:00.000")
    out = to_orders([settled], [], {})
    assert out[0]["trade_time"] == to_ms("2026-12-04 16:00:00") and out[0]["order_time"] <= out[0]["trade_time"]
    same_day = order_row(oid="22", code="US.IWM261204C250000", side="SELL", qty=1, px=0.01,
                         created="2026-12-04 15:59:00.000", updated="2026-12-04 15:59:30.000")
    assert to_orders([same_day], [], {})[0]["trade_time"] == to_ms("2026-12-04 15:59:30.000")


def test_sell_of_a_position_opened_before_the_window_is_marked_as_close():
    """未到期合约：区间里只有卖、现在又没持仓，说明卖的是区间前买的仓。"""
    today = date(2026, 12, 28)
    old = to_orders([order_row(oid="30", code="US.MSFT280121C500000", side="SELL", qty=1, px=9.0,
                               created="2026-11-30 09:31:00.000", updated="2026-11-30 09:31:05.000")], [], {})
    mark_pre_window_closes(old, [], today)
    assert old[0]["is_open"] is False
    # 区间内自己开自己平：不标
    rt = to_orders([order_row(oid="31", code="US.MSFT280121C500000", side="BUY", qty=1, px=8.0,
                              created="2026-11-30 09:31:00.000", updated="2026-11-30 09:31:05.000"),
                    order_row(oid="32", code="US.MSFT280121C500000", side="SELL", qty=1, px=9.0,
                              created="2026-12-01 09:31:00.000", updated="2026-12-01 09:31:05.000")], [], {})
    mark_pre_window_closes(rt, [], today)
    assert [o["is_open"] for o in rt] == [None, None]
    # 区间内买了、现在还拿着：不标
    held = to_orders([order_row(oid="33", code="US.MSFT280121C500000", side="BUY", qty=2, px=8.0,
                                created="2026-12-01 09:31:00.000", updated="2026-12-01 09:31:05.000")], [], {})
    mark_pre_window_closes(held, [{"contract": parse_code("US.MSFT280121C500000"), "quantity": 2}], today)
    assert held[0]["is_open"] is None
    # 已到期的合约不动（到期怎么了结由下游推断）
    gone = to_orders([order_row(oid="34", code="US.IWM261204C250000", side="BUY", qty=1, px=1.0,
                                created="2026-12-03 15:33:00.000", updated="2026-12-03 15:33:05.000")], [], {})
    mark_pre_window_closes(gone, [], today)
    assert gone[0]["is_open"] is None


def test_combo_order_splits_per_contract_and_shares_fee():
    legs = [deal_row(oid="8", code="US.SPY261231C680000", side="BUY", qty=1, px=3.0, did="a"),
            deal_row(oid="8", code="US.SPY261231C690000", side="SELL", qty=1, px=1.0, did="b")]
    orders = to_orders([order_row(oid="8", code="US.SPY261231C680000", side="BUY", qty=1, px=2.0,
                                  strategy_type="VERTICAL")], legs, {"8": 2.0})
    assert sorted(o["id"] for o in orders) == ["futu-8-1", "futu-8-2"]
    fills = orders_to_fills(orders)
    assert sorted((f.strike, f.qty) for f in fills) == [(680.0, 1), (690.0, -1)]
    assert sum(f.fee for f in fills) == pytest.approx(2.0)


def test_ledger_file_keeps_brokers_apart(monkeypatch):
    monkeypatch.setattr(fetch, "BROKER", "futu")
    assert fetch.ledger_file("orders") == "orders_futu.json"
    monkeypatch.setattr(fetch, "BROKER", "tiger")
    assert fetch.ledger_file("orders") == "orders.json" and fetch.ledger_file("positions") == "positions.json"


def test_deals_of_an_order_placed_before_the_window_are_kept():
    """订单表按下单日筛、成交表按成交日筛：隔几天才成交的挂单只有成交，也要留下。"""
    orders = to_orders([], [deal_row(oid="222", qty=2, px=1.5)], {"222": 3.0})
    assert len(orders) == 1
    o = orders[0]
    assert (o["id"], o["action"], o["filled"], o["avg_fill_price"], o["commission"]) == ("futu-222", "SELL", 2, 1.5, 3.0)
    assert o["order_time"] == o["trade_time"] == to_ms("2026-12-16 12:03:48.599")
    assert len(orders_to_fills(orders)) == 1


def test_partial_view_of_a_late_order_does_not_replace_the_full_one():
    full = to_orders([order_row(qty=3)], [deal_row(qty=1, did="d1", at="2026-12-16 11:30:00.000"),
                                          deal_row(qty=2, did="d2", at="2026-12-18 10:00:00.000")], {"111": 3.0})
    tail = to_orders([], [deal_row(qty=2, did="d2", at="2026-12-18 10:00:00.000")], {"111": 3.0})
    assert fetch.merge_orders(full, tail) == full
    grown = to_orders([], [deal_row(qty=5, did="d3", at="2026-12-18 10:00:00.000")], {"111": 3.0})
    assert fetch.merge_orders(full, grown)[0]["filled"] == 5


def test_missing_fee_keeps_the_fee_already_on_file():
    old = to_orders([order_row()], [deal_row(qty=2)], {"111": 3.2})
    new = to_orders([order_row()], [deal_row(qty=2)], {})
    assert new[0]["fee_known"] is False and new[0]["commission"] == 0
    assert fetch.merge_orders(old, new)[0]["commission"] == 3.2
    assert fetch.merge_orders([], new)[0]["commission"] == 0
    changed = to_orders([order_row()], [deal_row(qty=2)], {"111": 2.5})
    assert fetch.merge_orders(old, changed)[0]["commission"] == 2.5


def test_fetcher_fails_fast_when_opend_is_down():
    """OpenD 没开时马上报错，不建连接（建了会一直重试，卡住 16:20 的复盘和对账）。"""
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    assert opend_up("127.0.0.1", port, wait=1.0) is False
    with pytest.raises(RuntimeError, match="OpenD"):
        FutuFetcher(port=port)
