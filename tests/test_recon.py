"""收盘对账的纯函数测试：期权代码、卡面结果、三验机器式、按卡上进法的期权倍数、机器人当天喊没喊买。"""
import json
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

from tiger_review import recon


def bar(hm, o, h, l, c):
    return {"time_key": f"2026-11-09 {hm}:00", "open": o, "high": h, "low": l, "close": c, "volume": 1}


class ReconTest(unittest.TestCase):
    def test_option_code(self):
        self.assertEqual(recon.option_code("QQQ", "2026-11-09", "CALL", 662.0), "US.QQQ261109C662000")
        self.assertEqual(recon.option_code("IREN", "2026-11-06", "PUT", 20.5), "US.IREN261106P20500")

    def test_face_result_stops_at_flat_by(self):
        rows = [bar("09:31", 4.0, 4.2, 3.9, 4.1), bar("12:00", 8.0, 9.0, 7.5, 8.5), bar("15:30", 10.0, 10.0, 9.0, 10.0),
                bar("15:45", 30.0, 40.0, 30.0, 40.0)]
        f = recon.face_result(rows, "15:30")
        self.assertEqual((f["open_px"], f["hold_mult"], f["best_mult"], f["best_at"]), (4.0, 2.5, 2.5, "15:30"))

    def test_checks_from_text(self):
        facts = {"QQQ": {"close": 679.35, "low": 660.0, "prev_close": 656.1},
                 "AMD": {"close": 250.0, "prev_close": 240.0}, "AVGO": {"close": 300.0, "prev_close": 310.0}}
        out = recon.machine_checks(["QQQ 收盘守住 $647.05", "AMD、AVGO 收红", "费半不创新低"], None, facts, {})
        self.assertEqual([x["verdict"] for x in out], ["成立", "不成立", "判不了"])

    def test_checks_from_rules(self):
        facts = {"SOXX": {"low": 301.0, "close": 305.0}}
        rules = [[{"sym": "SOXX", "field": "low", "op": ">=", "ref": 300.0}]]
        out = recon.machine_checks(["费半不创新低"], rules, facts, {})
        self.assertEqual(out[0]["verdict"], "成立")
        out = recon.machine_checks(["费半不创新低"], [[{"sym": "SOXX", "field": "low", "op": ">=", "ref": 302.0}]], facts, {})
        self.assertEqual(out[0]["verdict"], "不成立")

    def test_market_line_scores_direction_scripts_and_range(self):
        rows = [bar("09:31", 661.0, 662.8, 660.0, 660.5), bar("09:40", 657.0, 657.2, 655.9, 656.0),
                bar("10:00", 655.0, 655.5, 653.0, 654.0), bar("15:30", 659.0, 659.6, 658.8, 659.5),
                bar("16:00", 659.5, 659.9, 659.0, 659.5)]
        odte = {"bias": "偏多", "weather": {"qqq_close": 656.95}, "implied": {"pct": 0.0143, "spot": 661.49},
                "scripts": {"a": {"name": "守住", "level": 656.95, "dir": "守住", "by": "10:00", "side": "Call"},
                            "b": {"name": "吐回", "level": 656.95, "dir": "跌破", "by": "10:00", "side": "不做"}}}
        m = recon.market_line(odte, {"QQQ": rows}, "15:30")
        self.assertEqual((m["dir_right"], m["script_hit"], m["hit_at"], m["script_side"]), (False, "B", "09:40", "不做"))
        self.assertIsNone(m["script_right"])                      # 剧本写不做，不记对错
        self.assertEqual(m["after_move"], round(659.5 / 656.0 - 1, 4))
        self.assertEqual(m["move_vs_implied"], round(abs(659.5 / 661.49 - 1) / 0.0143, 2))
        self.assertIn("剧本 B 在 09:40 触发", recon.market_text(m, "15:30"))

    def test_market_line_without_scripts_or_bars(self):
        rows = [bar("09:31", 100.0, 101.0, 99.0, 100.5), bar("16:00", 101.0, 102.0, 100.0, 102.0)]
        m = recon.market_line({"bias": "偏空"}, {"QQQ": rows}, "15:30")   # 老卡没有剧本和期权定价
        self.assertEqual((m["dir_right"], m.get("script_hit"), m.get("implied")), (False, None, None))
        self.assertIsNone(recon.market_line({"bias": "偏多"}, {}, "15:30"))
        hold = {"level": 100.0, "dir": "守住", "by": "10:00"}
        self.assertIsNone(recon.script_hit(rows[:1], hold))        # 分钟线没走到截止，不判
        self.assertEqual(recon.script_hit(rows, hold), "10:00")

    def test_rule_mult_takes_half_spread_each_way(self):
        rows = [bar("10:10", 9.0, 10.0, 9.0, 10.0), bar("15:30", 19.0, 20.0, 19.0, 20.0)]
        self.assertEqual(recon.option_rule_mult(rows, "10:10", "15:30", 0.02), round(20 * 0.99 / (10 * 1.01), 2))
        self.assertIsNone(recon.option_rule_mult(rows, "10:11", "15:30", 0.02))   # 进场那一分钟没有价就不估

    def test_group_summary_strips_personal_trades_and_keeps_results(self):
        rec = {
            "summary": [
                "卡：NVDA 做空：10:12 喊了买，拿到 15:30，1.2 倍；ORCL 做空：没喊买（只到「等确认」）",
                "你：开了 2 笔——卡内 1（赚1）、卡外 1（亏1）",
                "三验：2/3 成立；每日复盘给昨天收盘的灯：绿",
            ],
            "market_text": "大盘：盘前偏多，开盘到收盘 -1.7%，方向不对",
        }
        lines = recon.group_summary(rec)
        joined = "\n".join(lines)
        self.assertEqual(len(lines), 3)
        self.assertTrue(lines[0].startswith("卡："))
        self.assertTrue(lines[1].startswith("三验："))
        self.assertTrue(lines[2].startswith("大盘："))
        for forbidden in ("你：", "开了", "没开新仓", "赚", "亏", "持仓中"):
            self.assertNotIn(forbidden, joined)


    # ---- 萬里 12-28：「就是他让买的你才买」「只保留那个喊了买的」----

    def _live(self, sent, triggers, attack_puts=None):
        """在临时目录里摆一份当天的已发清单和触发记录，读回来。"""
        day = date(2026, 12, 16)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "raw").mkdir()
            (root / "raw" / f"alerts_state_{day}.json").write_text(json.dumps(
                {"date": str(day), "sent": sent, "attack_puts": attack_puts or {}}, ensure_ascii=False), encoding="utf-8")
            (root / "v2" / "data" / str(day)).mkdir(parents=True)
            (root / "v2" / "data" / str(day) / "triggers_live.jsonl").write_text(
                "\n".join(json.dumps(t, ensure_ascii=False) for t in triggers) + "\n", encoding="utf-8")
            with mock.patch.object(recon, "DATA_DIR", root), mock.patch.object(recon, "V2_ROOT", root / "v2"):
                return recon.live_calls(day, {"ORCL": 121.47})

    def test_live_calls_reads_sent_list_and_triggers(self):
        t = lambda hm, sym, side, kind, **kw: {"at": f"2026-12-16T{hm}:06-05:00", "sym": sym, "side": side, "kind": kind,  # noqa: E731
                                                "source": "主要矛盾", **kw}
        live = self._live(
            ["startup", "lvl:AMD:arrived", "lvl:AMD:confirmed", "pb:NVDA:⑤:可以做", "atk_put:ORCL:confirmed"],
            [t("09:32", "NVDA", "做空", "等确认"), t("10:12", "NVDA", "做空", "可以做", stop=123.82),
             t("10:40", "NVDA", "做空", "可以做", stop=124.5),          # 同一只票同方向只认最早那次
             t("09:32", "CRWV", "做空", "等确认"),
             t("09:49", "NVDA", "做空", "验证节点", card_ref={"halted": ["CRWV", "LRCX"]}),
             {"at": "2026-12-16T10:35:06-05:00", "sym": "AMD", "side": "做多", "kind": "可以接", "stop": 435.8, "source": "作战卡"}],
            {"ORCL": {"confirmed_bar": "2026-12-16 10:04:00", "entry_px": 118.2}})
        self.assertTrue(live["have_state"])
        self.assertEqual(live["pins"], {"AMD"})
        self.assertEqual(live["calls"][("NVDA", "做空")], {"at": "10:12", "stop": 123.82, "stop_on": "touch", "src": "选票"})
        self.assertEqual(live["calls"][("AMD", "做多")]["src"], "接针")
        self.assertEqual(live["calls"][("ORCL", "做空")], {"at": "10:05", "stop": 121.47, "stop_on": "close", "src": "买 Put"})
        self.assertIn(("CRWV", "做空"), live["waiting"])
        self.assertEqual(live["halted"][("CRWV", "做空")], "09:49")

    def test_live_calls_without_any_record(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(recon, "DATA_DIR", Path(tmp)), \
                mock.patch.object(recon, "V2_ROOT", Path(tmp) / "v2"):
            live = recon.live_calls(date(2026, 12, 16))
        self.assertEqual((live["have_state"], live["pins"], live["calls"]), (False, set(), {}))

    def test_call_outcome_stop_and_hold(self):
        rows = [bar("10:12", 100, 100.5, 99.5, 100), bar("10:30", 100, 102.5, 100, 102), bar("15:30", 99, 99, 98, 98)]
        self.assertEqual(recon.call_outcome(rows, "10:12", 103.0, False, "15:30"), {"how": "拿到了结", "exit": "15:30"})
        self.assertEqual(recon.call_outcome(rows, "10:12", 102.0, False, "15:30"), {"how": "止损走", "exit": "10:30"})   # 做空：最高碰到止损
        self.assertEqual(recon.call_outcome(rows, "10:12", 99.0, True, "15:30"), {"how": "止损走", "exit": "15:30"})    # 做多：最低跌破止损
        self.assertEqual(recon.call_outcome(rows, "10:12", 102.3, False, "15:30", "close"), {"how": "拿到了结", "exit": "15:30"})  # 收盘没站回
        self.assertEqual(recon.call_outcome(rows[:2], "10:12", None, True, "15:30"), {"how": "拿到了结", "exit": None})   # 了结时刻附近没有线

    def test_judge_call_needs_a_real_buy_alert(self):
        none = {"have_state": True, "pins": set(), "calls": {}, "waiting": set(), "halted": {}}
        rule = {"confirmed": "10:35", "result": "进了、止损走", "exit": "11:03", "stop": 435.8}
        # 接针：回放说会喊、当天已发清单里也有 → 算喊了；清单里没有 → 不算
        call, why = recon.judge_call("AMD", True, rule, {**none, "pins": {"AMD"}}, [], "15:30")
        self.assertEqual((call["at"], call["how"], call["exit"], why), ("10:35", "止损走", "11:03", ""))
        self.assertEqual(recon.judge_call("AMD", True, rule, none, [], "15:30"), (None, "回放 10:35 该喊，盘中提醒没发出"))
        # 当天根本没留下已发清单（老日子重跑）→ 只能信回放
        self.assertEqual(recon.judge_call("AMD", True, rule, {**none, "have_state": False}, [], "15:30")[0]["at"], "10:35")
        # 做空候选：只到「等确认」不算；开关停了写明
        live = {**none, "waiting": {("ORCL", "做空")}, "halted": {("ORCL", "做空"): "09:49"}}
        self.assertEqual(recon.judge_call("ORCL", False, None, live, [], "12:30"), (None, "只到「等确认」，09:49 开关停了新进场"))
        self.assertEqual(recon.judge_call("CIEN", False, None, none, [], "15:30"), (None, ""))
        # 选票喊了「可以做」→ 算喊了，照它报的止损走
        rows = [bar("10:12", 121.7, 121.9, 121.5, 121.7), bar("15:30", 120, 120.2, 119.8, 120)]
        live = {**none, "calls": {("NVDA", "做空"): {"at": "10:12", "stop": 123.82, "stop_on": "touch", "src": "选票"}}}
        call, why = recon.judge_call("NVDA", False, None, live, rows, "15:30")
        self.assertEqual((call["at"], call["src"], call["how"], call["exit"], why), ("10:12", "选票", "拿到了结", "15:30", ""))
        # 接针没到位的票，卡面原因照写
        self.assertEqual(recon.judge_call("MU", True, {"result": "破位不接"}, none, [], "15:30"), (None, "破位不接"))

    def test_summary_only_reports_what_the_bot_called(self):
        rec = {"flat_by": "15:30", "trades": {"synced": True, "rows": []}, "checks": [], "gate0": {"color": "绿"},
               "attacks": [
                   {"sym": "AMD", "side": "Call", "face": {"hold_mult": 1.87, "best_mult": 1.9},
                    "call": {"at": "10:35", "src": "接针", "how": "止损走", "exit": "11:03"}, "call_mult": 0.31},
                   {"sym": "NVDA", "side": "Put", "call": {"at": "10:12", "src": "选票", "how": "拿到了结", "exit": "15:30"}, "call_mult": 1.16},
                   {"sym": "ORCL", "side": "Put", "face": {"hold_mult": 0.41, "best_mult": 1.4}, "call": None, "no_call": "只到「等确认」"},
                   {"sym": "CIEN", "side": "Put", "face": {"hold_mult": 1.62, "best_mult": 1.8}, "call": None, "no_call": None}]}
        line = recon.summarize(rec)[0]
        self.assertEqual(line, "卡：AMD 做多：10:35 喊了买，11:03 止损走，0.3 倍；NVDA 做空：10:12 喊了买，拿到 15:30，1.2 倍；"
                               "ORCL 做空：没喊买（只到「等确认」）；CIEN 做空：没喊买")
        for gone in ("开盘买", "最高", "0.4 倍", "1.6 倍", "1.9 倍", "赚", "亏"):   # 没喊买的候选不再报假设开盘就买的倍数
            self.assertNotIn(gone, line)
        rec["attacks"] = []
        self.assertEqual(recon.summarize(rec)[0], "卡：今天没有进攻候选")


if __name__ == "__main__":
    unittest.main()
