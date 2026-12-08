"""数据层：新浪直取 / 腾讯备用源的解析和降级顺序。全部不联网（requests.get 被禁用）。"""
import datetime as dt
import json
import socket
import sys
import types
from pathlib import Path

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
import analysis  # noqa: E402
import checkup  # noqa: E402
import data  # noqa: E402
import rules  # noqa: E402

# 2026-12-07 一只沪市股票的腾讯分时真实片段（代码换成了 600000；累计量单位手、累计额单位元；15:00 之后腾讯会补到 15:30）
TX_MIN = ["0930 16.70 49 81830.00", "0931 16.83 617 1033749.00", "0932 16.87 1081 1815679.00",
          "1500 16.69 16702 27984565.10", "1501 16.69 16702 27984565.10", "1530 16.69 16702 27984565.10"]
TX_DAY = [["2026-12-04", "17.800", "16.830", "17.800", "16.700", "19124.000"],
          ["2026-12-07", "16.700", "16.690", "17.020", "16.490", "16702.000", {}, "0.93"]]


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def no_network(*a, **kw):
        raise AssertionError("测试里不该联网")
    monkeypatch.setattr(data.requests, "get", no_network)
    monkeypatch.setattr(data, "_retry", lambda fn, tries=3, wait=3: fn())


def at(monkeypatch, when: str):
    t = dt.datetime.fromisoformat(when).replace(tzinfo=data.TZ)
    monkeypatch.setattr(data, "now", lambda: t)
    monkeypatch.setattr(data, "today", lambda: t.strftime("%Y-%m-%d"))


def test_tencent_minutes_units_and_after_close_padding_dropped():
    m = data.parse_tencent_minutes(TX_MIN, "2026-12-07")
    assert list(m["time"]) == ["2026-12-07 09:30:00", "2026-12-07 09:31:00",
                               "2026-12-07 09:32:00", "2026-12-07 15:00:00"]
    assert m["volume"].iloc[1] == (617 - 49) * 100            # 累计手数相减再换成股
    assert m["volume"].sum() == 16702 * 100
    assert abs(m["amount"].sum() - 27984565.10) < 1e-6
    r = rules.check_recovery(m, 16.00)                         # 和 14:40 检查接得上：分时均价 = 累计额 / 累计量
    assert r.vwap == 16.755 and r.price == 16.69 and r.above_support and not r.above_vwap and not r.recovered


def test_tencent_daily_columns_and_units():
    df = data.parse_tencent_daily(TX_DAY)
    assert list(df.columns) == data.DAILY_COLS
    last = df.iloc[-1]
    assert (last["open"], last["high"], last["low"], last["close"]) == (16.70, 17.02, 16.49, 16.69)
    assert last["volume"] == 1670200 and df["amount"].isna().all()


def test_daily_bars_falls_back_to_tencent_and_drops_half_bar_intraday(monkeypatch):
    at(monkeypatch, "2026-12-08 10:30:00")

    def sina_down(*a):
        raise TimeoutError("新浪连不上")
    monkeypatch.setattr(data, "_daily_sina", sina_down)
    monkeypatch.setattr(data, "_tencent_kline", lambda code, count, fq="": TX_DAY + [
        ["2026-12-08", "16.60", "16.40", "16.70", "16.30", "5000"]])
    monkeypatch.setattr(data, "_daily_em", lambda *a: pytest.fail("腾讯拿到了就不该再试东财"))
    df = data.daily_bars("600000", days=30)
    assert list(df["date"]) == ["2026-12-04", "2026-12-07"]  # 盘中的半截K线不要
    assert df["volume"].iloc[-1] == 1670200


def test_daily_bars_after_close_appends_today_from_tencent(monkeypatch):
    at(monkeypatch, "2026-12-07 15:10:00")
    sina = pd.DataFrame({"date": ["2026-12-03", "2026-12-04"], "open": [17.45, 17.8], "high": [17.93, 17.8],
                         "low": [17.25, 16.7], "close": [17.8, 16.83], "volume": [1753680, 1912400],
                         "amount": [30877804, 32801657]})
    monkeypatch.setattr(data, "_daily_sina", lambda *a: sina)
    monkeypatch.setattr(data, "_minutes_tencent", lambda code, d: data.parse_tencent_minutes(TX_MIN, "2026-12-07"))
    monkeypatch.setattr(data, "_tencent_kline", lambda code, count, fq="": TX_DAY)
    monkeypatch.setattr(data, "_today_bar_sina", lambda s: pytest.fail("腾讯拿到了就不该再试新浪分钟线"))
    last = data.daily_bars("600000", days=30).iloc[-1]
    assert last["date"] == "2026-12-07" and last["close"] == 16.69 and last["volume"] == 1670200
    assert abs(last["amount"] - 27984565.10) < 1e-6


def test_today_bar_needs_the_full_day(monkeypatch):
    at(monkeypatch, "2026-12-07 15:02:00")
    monkeypatch.setattr(data, "_minutes_tencent", lambda code, d: data.parse_tencent_minutes(TX_MIN[:3], "2026-12-07"))
    monkeypatch.setattr(data, "_today_bar_sina", lambda s: None)
    assert data.today_bar_from_minutes("sh600000") is None


def test_index_today_bar_keeps_exchange_prefix(monkeypatch):
    """2026-12-08：腾讯这条路把 sh000300 去掉前缀再补，查成了 sz000300（没这只票），收盘简报的沪深300停在前一天。"""
    at(monkeypatch, "2026-12-08 15:35:00")
    asked = []

    class Resp:
        def __init__(self, payload):
            self.payload = payload

        def raise_for_status(self):
            pass

        def json(self):
            return self.payload

    def fake_get(url, **kw):  # 2026-12-08 腾讯沪深300的真实数据（分时只留首尾两行）
        asked.append(url)
        if "minute/query" in url:
            return Resp({"data": {"sh000300": {"data": {"date": "20261208", "data": [
                "0930 3994.35 1209694 2503409604.00", "1500 4013.84 174472626 397348678083.20"]}}}})
        return Resp({"data": {"sh000300": {"day": [
            ["2026-12-07", "3994.770", "3994.110", "4007.480", "3968.620", "176212158.000"],
            ["2026-12-08", "3994.350", "4013.840", "4025.920", "3969.470", "174472626.000"]]}}})
    monkeypatch.setattr(data.requests, "get", fake_get)
    monkeypatch.setattr(data, "_today_bar_sina", lambda s: pytest.fail("腾讯拿到了就不该再试新浪分钟线"))
    bar = data.today_bar_from_minutes("sh000300")
    assert bar["date"] == "2026-12-08" and bar["close"] == 4013.84
    assert bar["volume"] == 17447262600 and abs(bar["amount"] - 397348678083.2) < 1  # 新浪收盘后的日K也是这个量
    assert len(asked) == 2 and all("sh000300" in u for u in asked)
    assert data._tx_symbol("000001") == "sz000001" and data._tx_symbol("sh000001") == "sh000001"


def test_today_minutes_uses_fresh_tencent_without_trying_others(monkeypatch):
    at(monkeypatch, "2026-12-07 14:40:30")
    monkeypatch.setattr(data, "_minutes_tencent", lambda code, d: data.parse_tencent_minutes(
        ["0930 16.70 49 81830.00", "1440 16.69 15000 25100000.00"], "2026-12-07"))
    monkeypatch.setattr(data, "_minutes_sina", lambda *a: pytest.fail("腾讯够新就不用新浪"))
    monkeypatch.setattr(data, "_minutes_em", lambda *a: pytest.fail("腾讯够新就不用东财"))
    m = data.today_minutes("600000")
    assert m["time"].iloc[-1] == "2026-12-07 14:40:00" and m["close"].iloc[-1] == 16.69


def test_today_minutes_falls_back_when_tencent_down_or_stale(monkeypatch):
    at(monkeypatch, "2026-12-07 14:40:30")

    def down(*a):
        raise ConnectionError("腾讯挂了")
    monkeypatch.setattr(data, "_minutes_tencent", down)
    sina = pd.DataFrame({"time": ["2026-12-07 14:40:00"], "close": [16.6], "volume": [100.0], "amount": [1660.0]})
    monkeypatch.setattr(data, "_minutes_sina", lambda code, d: sina)
    monkeypatch.setattr(data, "_minutes_em", lambda *a: pytest.fail("新浪够新就不用东财"))
    assert data.today_minutes("600000")["close"].iloc[-1] == 16.6

    # 腾讯只给到昨天（日期对不上）→ 视为没数据，继续往后试
    monkeypatch.setattr(data, "_minutes_tencent", lambda code, d: data.parse_tencent_minutes(TX_MIN, "2026-12-04"))
    assert data.today_minutes("600000")["close"].iloc[-1] == 16.6


def test_exright_factor_from_tencent():
    raw = [["2026-09-15", "0", "10.00"], ["2026-09-16", "0", "10.00"], ["2026-09-17", "0", "9.95"]]
    qfq = [["2026-09-15", "0", "9.90"], ["2026-09-16", "0", "9.90"], ["2026-09-17", "0", "9.95"]]
    assert abs(data.factor_from_tencent(raw, qfq, "2026-09-16") - 0.99) < 1e-9   # 之后除过权
    assert data.factor_from_tencent(raw, qfq, "2026-09-17") == 1.0                 # 之后没有除权
    assert abs(data.factor_from_tencent(raw, qfq, "2026-09-13") - 0.99) < 1e-9   # 周末 → 下一个交易日
    assert data.factor_from_tencent(raw, qfq[1:], "2026-09-15") is None          # 两边对不上 → 交给备用源


# 2026-12-08 东财数据中心 RPT_F10_FINANCE_MAINFINADATA 里一只沪市股票的真实片段（代码换成了 600000；东财按报告期倒序给）
EM_SAMPLE = [
    {"REPORT_DATE": "2026-09-30 00:00:00", "PARENTNETPROFIT": 77592042.68, "PARENTNETPROFITTZ": -2.9727,
     "KCFJCXSYJLR": 68788142.41, "KCFJCXSYJLRTZ": -0.1382, "TOTALOPERATEREVE": 186864981.21, "TOTALOPERATEREVETZ": -9.3055,
     "EPSJB": 0.43, "MGJYXJJE": 0.4037, "XSJLL": 41.5187, "XSMLL": 59.4532, "ROEJQ": 5.08, "CHZZL": 3.176, "LD": 4.3759,
     "ZCFZL": 5.6837},
    {"REPORT_DATE": "2025-12-31 00:00:00", "PARENTNETPROFIT": 121282250.75, "PARENTNETPROFITTZ": -5.2197,
     "KCFJCXSYJLR": 104464445.76, "KCFJCXSYJLRTZ": -9.735, "TOTALOPERATEREVE": 289073522.6, "TOTALOPERATEREVETZ": -10.0555,
     "EPSJB": 0.68, "MGJYXJJE": 0.6699, "XSJLL": 41.9685, "XSMLL": 60.5627, "ROEJQ": 9.48, "CHZZL": 4.7248, "LD": 3.9784,
     "ZCFZL": 5.0721},
    {"REPORT_DATE": "2025-09-30 00:00:00", "PARENTNETPROFIT": 79969301.8, "PARENTNETPROFITTZ": -16.9418,
     "KCFJCXSYJLR": 68883363.45, "KCFJCXSYJLRTZ": -22.083, "TOTALOPERATEREVE": 206037760.5, "TOTALOPERATEREVETZ": -11.2253,
     "EPSJB": 0.45, "MGJYXJJE": 0.4265, "XSJLL": 38.8287, "XSMLL": 58.1553, "ROEJQ": 6.26, "CHZZL": 3.5268, "LD": 3.4757,
     "ZCFZL": 4.9304},
    {"REPORT_DATE": "2024-12-31 00:00:00", "PARENTNETPROFIT": 127961474.59, "PARENTNETPROFITTZ": 10.5384,
     "KCFJCXSYJLR": 115730788.23, "KCFJCXSYJLRTZ": 7.1763, "TOTALOPERATEREVE": 321391099.68, "TOTALOPERATEREVETZ": 2.0498,
     "EPSJB": 0.71, "MGJYXJJE": 0.8565, "XSJLL": 39.8149, "XSMLL": 60.2071, "ROEJQ": 10.51, "CHZZL": 5.6302, "LD": 4.8461,
     "ZCFZL": 6.3665},
]


def test_em_financials_read_like_ths_and_checkup_scores_them():
    df = data.parse_em_financials(EM_SAMPLE)
    assert list(df.columns) == ["报告期"] + [col for col, _, _ in data.EM_FIN_FIELDS]
    assert list(df["报告期"]) == ["2024-12-31", "2025-09-30", "2025-12-31", "2026-09-30"]   # 排成升序
    last = df.iloc[-1]
    assert (last["净利润"], last["净利润同比增长率"], last["基本每股收益"], last["资产负债率"]) == ("7759.20万", "-2.97%", "0.43", "5.68%")
    assert df["净利润"].iloc[2] == "1.21亿"
    sig, vetoes, period = checkup.f_score(df)
    assert period == "2026-09-30" and vetoes == []
    assert {s.name for s in sig if s.passed} == {"盈利", "经营现金流为正", "没有增发稀释", "流动性改善", "毛利率改善"}
    assert len(sig) == 11   # 5/11，和用同花顺数据算的一样
    f = analysis.fundamentals(df)
    assert f["rev_yoy"] == -9.31 and f["roe"] == 5.08 and f["roe_ly"] == 6.26 and f["kf_yoy"] == [-9.73, -0.14]


def test_em_value_formats():
    assert data._em_value(None, "pct") == "--" and data._em_value(float("nan"), "num") == "--"
    assert analysis.pct(data._em_value(None, "pct")) is None   # 缺的值体检跳过，不当成 0
    assert data._em_value(-53000, "amount") == "-5.30万" and data._em_value(123.456, "amount") == "123.46"
    assert checkup.amount(data._em_value(3.5e12, "amount")) == 3.5e12
    assert data._em_value(3.17600012275, "num") == "3.176"


def test_em_request_uses_exchange_suffix(monkeypatch):
    seen = []

    class Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"result": {"data": EM_SAMPLE[:1]}}

    def fake_get(url, params=None, **kw):
        seen.append(params["filter"])
        assert url == data.EM_DATACENTER and kw["timeout"] == data.REQUEST_TIMEOUT
        return Resp()
    monkeypatch.setattr(data.requests, "get", fake_get)
    for code in ("600000", "000333", "830799"):
        assert data._financials_em(code)["报告期"].iloc[-1] == "2026-09-30"
    assert seen == ['(SECUCODE="600000.SH")', '(SECUCODE="000333.SZ")', '(SECUCODE="830799.BJ")']


def test_financial_abstract_tries_em_then_ths_then_stale_cache(monkeypatch, tmp_path):
    monkeypatch.setattr(data, "CALENDAR_CACHE", tmp_path / "trade_calendar.json")
    cache = tmp_path / "financials" / "600000.json"
    at(monkeypatch, "2026-12-08 15:35:00")
    monkeypatch.setattr(data, "_financials_em", lambda code: data.parse_em_financials(EM_SAMPLE))
    monkeypatch.setattr(data, "_financials_ths", lambda code: pytest.fail("东财拿到了就不该再试同花顺"))
    assert data.financial_abstract("600000")["报告期"].iloc[-1] == "2026-09-30"
    saved = json.loads(cache.read_text())
    assert saved["date"] == "2026-12-08" and saved["rows"][-1]["净利润"] == "7759.20万"
    monkeypatch.setattr(data, "_financials_em", lambda code: pytest.fail("当天有缓存就不该再取"))
    assert data.financial_abstract("600000")["净利润"].iloc[-1] == "7759.20万"

    at(monkeypatch, "2026-12-09 15:35:00")   # 东财没这只票（空表）→ 同花顺
    monkeypatch.setattr(data, "_financials_em", lambda code: data.parse_em_financials([]))
    monkeypatch.setattr(data, "_financials_ths", lambda code: pd.DataFrame([{"报告期": "2026-09-30", "净利润": "7759.20万"}]))
    assert list(data.financial_abstract("600000")["报告期"]) == ["2026-09-30"]

    at(monkeypatch, "2026-12-10 15:35:00")   # 两边都拿不到 → 旧缓存

    def em_down(code):
        raise ConnectionError("东财挂了")
    monkeypatch.setattr(data, "_financials_em", em_down)
    monkeypatch.setattr(data, "_financials_ths", lambda code: None)
    assert list(data.financial_abstract("600000")["报告期"]) == ["2026-09-30"]
    cache.unlink()
    assert data.financial_abstract("600000") is None


def test_ths_is_skipped_fast_when_unreachable(monkeypatch):
    monkeypatch.setattr(data, "_host_reachable", lambda host, **kw: False)
    monkeypatch.setattr(data.ak, "stock_financial_abstract_ths", lambda **kw: pytest.fail("连不上就不该去等同花顺"))
    assert data._financials_ths("600000") is None


def test_host_reachable_skips_dead_ipv6_and_stays_within_budget(monkeypatch):
    v6 = (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2408:871a::5", 443, 0, 0))
    v4 = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (f"221.194.164.{i}", 443)) for i in range(107, 112)]
    monkeypatch.setattr(data.socket, "getaddrinfo", lambda *a, **kw: [v6] + v4)
    clock, tried, alive = [0.0], [], set()

    class FakeSock:
        def __init__(self, family, kind, proto):
            self.family = family

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def settimeout(self, t):
            self.t = t

        def connect(self, addr):
            tried.append(addr[0])
            if self.family == socket.AF_INET6:
                raise OSError("Network is unreachable")  # 没 IPv6 路由：立刻失败
            if addr[0] in alive:
                return
            clock[0] += self.t
            raise TimeoutError("timed out")

    monkeypatch.setattr(data.socket, "socket", FakeSock)
    monkeypatch.setattr(data, "time", types.SimpleNamespace(monotonic=lambda: clock[0]))
    assert data._host_reachable("basic.10jqka.com.cn") is False
    assert tried == ["2408:871a::5", "221.194.164.107", "221.194.164.108"] and clock[0] == 6.0  # 最多等 6 秒

    clock[0], tried[:], alive = 0.0, [], {"221.194.164.107"}
    assert data._host_reachable("basic.10jqka.com.cn") is True
    assert tried == ["2408:871a::5", "221.194.164.107"]
