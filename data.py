"""行情数据（AKShare），带重试和备用数据源。"""
import datetime as dt
import email.utils
import json
import os
import socket
import time
from pathlib import Path
from zoneinfo import ZoneInfo

import akshare as ak
import pandas as pd
import requests

# AKShare 内部的请求大多没设超时，服务器不回数据时会一直挂着，把调度线程卡死（10-27 同花顺财报接口卡住，收盘简报没发）。
# 没指定超时的请求一律补上默认超时，超时抛异常走重试/降级。
REQUEST_TIMEOUT = 20
_session_request = requests.Session.request


def _request_with_timeout(self, method, url, **kw):
    if kw.get("timeout") is None:
        kw["timeout"] = REQUEST_TIMEOUT
    return _session_request(self, method, url, **kw)


requests.Session.request = _request_with_timeout

TZ = ZoneInfo("Asia/Shanghai")
CALENDAR_CACHE = Path(os.environ.get("DISCIPLINE_DATA") or Path(__file__).parent / "data") / "trade_calendar.json"

# 系统时钟要额外加的校正（秒）。平时是 0；只有系统时钟持续不准时，调度器才会设它（见 core.Scheduler._clock_ok）。
_clock_offset = 0.0


def now() -> dt.datetime:
    return dt.datetime.now(TZ) + dt.timedelta(seconds=_clock_offset)


def clock_skew() -> float | None:
    """网络时间 − 系统时钟（秒），只测量、不改任何状态。拿不到网络时间返回 None。

    休眠的机器刚被唤醒时，系统时钟会停在暂停那一刻，过几秒才被平台校准；这时测出来的差会很大。
    """
    for url in ("https://www.baidu.com", "https://hq.sinajs.cn"):
        try:
            before = time.time()
            r = requests.head(url, timeout=5)
            server = email.utils.parsedate_to_datetime(r.headers["Date"]).timestamp()
            return server - (before + time.time()) / 2
        except Exception:
            continue
    return None


def today() -> str:
    return now().strftime("%Y-%m-%d")


def _retry(fn, tries=3, wait=3):
    for i in range(tries):
        try:
            return fn()
        except Exception:
            if i == tries - 1:
                raise
            time.sleep(wait)


def _host_reachable(host: str, port: int = 443, timeout: float = 3.0, budget: float = 6.0) -> bool:
    """先探一下能不能连上。连不上的源（比如服务器到同花顺）解析出十几个地址，urllib3 会每个等 20 秒、
    再重试 3 遍，一次取数要挂将近 10 分钟，还一直占着全局锁（2026-12-08 实测，一次录入卡了 9 分多钟）。"""
    start = time.monotonic()
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError:
        return False
    for family, kind, proto, _, addr in infos:
        left = budget - (time.monotonic() - start)
        if left <= 0:
            break
        try:
            with socket.socket(family, kind, proto) as s:
                s.settimeout(min(timeout, left))
                s.connect(addr)
                return True
        except OSError:
            continue  # IPv6 没路由会立刻失败，不占预算，接着试下一个地址
    return False


def _sina_symbol(code: str) -> str:
    if code.startswith(("6", "9")):
        return "sh" + code
    if code.startswith(("4", "8")):
        return "bj" + code
    return "sz" + code


def _tx_symbol(code: str) -> str:
    """腾讯用的代码：6 位代码补交易所前缀，已经带前缀的（指数 sh000300 这种）原样用。
    指数不能去掉前缀再补：sh000300 会变成 sz000300（没这只票，2026-12-08 收盘简报的沪深300因此停在前一天），
    sh000001 上证指数会变成 sz000001 平安银行。"""
    return code if code[:2] in ("sh", "sz", "bj") else _sina_symbol(code)


# ---------------- 日K ----------------
# 2026-12-07 发现：服务器连不上 stock.finance.sina.com.cn 和 quotes.sina.cn（TCP 连接直接卡住），东财也一连就断。
# AKShare 的 stock_zh_a_daily 取完日K还要去 stock.finance.sina.com.cn 拿流通股本，于是整条新浪路卡死：
# 取不到日K、录不了持仓；分钟线也全挂，14:40 检查会把“取不到数据”当成停牌，一直观察、不出清仓信号。
# 现在：日K自己取新浪的K线文件（finance.sina.com.cn 能连），腾讯兜底，东财最后；分钟线腾讯优先。
TX_BASE = "https://web.ifzq.gtimg.cn/appstock/app"
TX_HEADERS = {"User-Agent": "Mozilla/5.0"}
DAILY_COLS = ["date", "open", "high", "low", "close", "volume", "amount"]
BAR_COLS = ["open", "high", "low", "close", "volume", "amount"]


def _ymd(s: str) -> str:
    """'20261207' → '2026-12-07'。"""
    return f"{s[:4]}-{s[4:6]}-{s[6:8]}"


def _daily_sina(code: str, start: str, end: str) -> pd.DataFrame:
    """新浪日K（不复权，volume 单位股）。只取K线文件本身，不像 AKShare 那样再去拿流通股本（那个域名连不上）。"""
    from akshare.stock.cons import hk_js_decode, zh_sina_a_stock_hist_url
    import py_mini_racer

    r = requests.get(zh_sina_a_stock_hist_url.format(_sina_symbol(code)), timeout=REQUEST_TIMEOUT)
    r.raise_for_status()
    js = py_mini_racer.MiniRacer()
    js.eval(hk_js_decode)
    df = pd.DataFrame(js.call("d", r.text.split("=")[1].split(";")[0].replace('"', "")))
    df["date"] = df["date"].astype(str).str[:10]
    return df[(df["date"] >= _ymd(start)) & (df["date"] <= _ymd(end))][DAILY_COLS]


def _tencent_kline(code: str, count: int, fq: str = "") -> list:
    """腾讯日K原始行。fq="" 不复权，"qfq" 前复权。code 是 6 位代码或带前缀的代码。"""
    sym = _tx_symbol(code)
    r = requests.get(f"{TX_BASE}/fqkline/get?param={sym},day,,,{count},{fq}", timeout=REQUEST_TIMEOUT, headers=TX_HEADERS)
    r.raise_for_status()
    d = r.json()["data"][sym]
    return d.get(f"{fq}day") or d.get("day") or []


def parse_tencent_daily(rows: list) -> pd.DataFrame:
    """腾讯日K行 [日期, 开, 收, 高, 低, 量(手), ...] → 统一列，volume 换成股。

    腾讯日K不带成交额，amount 留空：日K的 amount 机器人没用到（分时均价用的是分钟线的成交额）。
    """
    df = pd.DataFrame([r[:6] for r in rows], columns=["date", "open", "close", "high", "low", "volume"])
    df[["open", "close", "high", "low", "volume"]] = df[["open", "close", "high", "low", "volume"]].astype(float)
    df["volume"] = df["volume"] * 100
    df["amount"] = float("nan")
    return df[DAILY_COLS]


def _daily_tencent(code: str, start: str, end: str) -> pd.DataFrame:
    days = (dt.date.fromisoformat(_ymd(end)) - dt.date.fromisoformat(_ymd(start))).days
    df = parse_tencent_daily(_tencent_kline(code, min(640, days + 10)))
    return df[(df["date"] >= _ymd(start)) & (df["date"] <= _ymd(end))]


def _daily_em(code: str, start: str, end: str) -> pd.DataFrame:
    df = ak.stock_zh_a_hist(symbol=code, period="daily", start_date=start, end_date=end, adjust="")
    df = df.rename(columns={"日期": "date", "开盘": "open", "收盘": "close", "最高": "high",
                            "最低": "low", "成交量": "volume", "成交额": "amount"})
    df["volume"] = df["volume"].astype(float) * 100  # 东财单位是手，统一成股（和新浪、分钟线一致）
    return df


def daily_bars(code: str, days: int = 200) -> pd.DataFrame:
    """不复权日K（价格和你在软件里看到的一致）。新浪 → 腾讯 → 东财，谁先拿到用谁。

    盘中（15:01 前）不带今天那根：腾讯、东财盘中会给半截K线，这里统一去掉，和新浪的行为一致。
    """
    end = now().strftime("%Y%m%d")
    start = (now() - dt.timedelta(days=days * 1.6)).strftime("%Y%m%d")
    df, last_error = None, None
    for source in (_daily_sina, _daily_tencent, _daily_em):
        try:
            df = _retry(lambda: source(code, start, end), tries=2, wait=2)
            if not df.empty:
                break
        except Exception as e:
            last_error = e
    if df is None or df.empty:
        if last_error:
            raise last_error
        return pd.DataFrame(columns=DAILY_COLS)
    df = df.copy()
    df["date"] = pd.to_datetime(df["date"]).dt.strftime("%Y-%m-%d")
    df = df[DAILY_COLS]
    df[BAR_COLS] = df[BAR_COLS].astype(float)
    if now().time() < dt.time(15, 1):
        df = df[df["date"] < today()]
    return _with_today_bar(df.sort_values("date"), _sina_symbol(code)).tail(days).reset_index(drop=True)


def _today_bar_tencent(sina_symbol: str) -> dict | None:
    """腾讯：今天的日K（开高低收量）+ 分钟线累计成交额。分钟线要走到 15:00 才算收完。
    带着前缀去查：指数和个股的 6 位代码会重号（见 _tx_symbol）。"""
    d = today()
    m = _minutes_tencent(sina_symbol, d)
    if m.empty or not str(m["time"].iloc[-1]).startswith(d) or str(m["time"].iloc[-1])[11:16] < "15:00":
        return None
    day = parse_tencent_daily(_tencent_kline(sina_symbol, 3))
    day = day[day["date"] == d]
    if day.empty:
        return None
    b = day.iloc[-1]
    return {"date": d, "open": b["open"], "high": b["high"], "low": b["low"], "close": b["close"],
            "volume": b["volume"], "amount": float(m["amount"].sum())}


def _today_bar_sina(sina_symbol: str) -> dict | None:
    d = today()
    m = _retry(lambda: ak.stock_zh_a_minute(symbol=sina_symbol, period="1", adjust=""))
    m = m[m["day"].astype(str).str.startswith(d)]
    if m.empty or str(m["day"].iloc[-1])[11:16] < "15:00":
        return None
    m = m.astype({c: float for c in BAR_COLS})
    return {"date": d, "open": m["open"].iloc[0], "high": m["high"].max(), "low": m["low"].min(),
            "close": m["close"].iloc[-1], "volume": m["volume"].sum(), "amount": m["amount"].sum()}


def today_bar_from_minutes(sina_symbol: str) -> dict | None:
    """收盘后补今天的日K。新浪日K要到 16:30 左右才更新，腾讯和分钟线 15:00 收盘后马上就有。

    只有拿到完整的一天（分钟线最后一根是 15:00）才返回，盘中不合成半截K线。腾讯优先，新浪分钟线备用。
    """
    for source in (_today_bar_tencent, _today_bar_sina):
        try:
            bar = source(sina_symbol)
        except Exception:
            bar = None
        if bar:
            return bar
    return None


def _with_today_bar(df: pd.DataFrame, sina_symbol: str) -> pd.DataFrame:
    """收盘后（15:01 起）日K还没有今天那根，就补上。"""
    if df.empty or df["date"].iloc[-1] >= today() or now().time() < dt.time(15, 1):
        return df
    bar = today_bar_from_minutes(sina_symbol)
    return pd.concat([df, pd.DataFrame([bar])], ignore_index=True) if bar else df


def factor_from_tencent(raw_rows: list, qfq_rows: list, since: str) -> float | None:
    """since 当天（或之后第一个交易日）的 前复权收盘 / 不复权收盘。两边对不上日期返回 None。"""
    raw = {r[0]: float(r[2]) for r in raw_rows if r[0] >= since}
    qfq = {r[0]: float(r[2]) for r in qfq_rows if r[0] >= since}
    both = sorted(set(raw) & set(qfq))
    if not both or both[0] != min(raw):
        return None
    return qfq[both[0]] / raw[both[0]]


def exright_factor(code: str, since: str) -> float:
    """since 之后发生的分红送转累计因子（<1 表示除过权）。since 当天的 前复权价/不复权价。腾讯优先，新浪备用。"""
    try:
        f = factor_from_tencent(_tencent_kline(code, 640), _tencent_kline(code, 640, "qfq"), since)
        if f is not None:
            return f
    except Exception:
        pass
    start = since.replace("-", "")
    end = now().strftime("%Y%m%d")
    sym = _sina_symbol(code)
    raw = _retry(lambda: ak.stock_zh_a_daily(symbol=sym, start_date=start, end_date=end, adjust=""))
    qfq = _retry(lambda: ak.stock_zh_a_daily(symbol=sym, start_date=start, end_date=end, adjust="qfq"))
    return float(qfq["close"].astype(float).iloc[0]) / float(raw["close"].astype(float).iloc[0])


MAX_LAG = 180  # 分钟线最新一根落后现在超过 3 分钟，算数据延迟


def minutes_lag(df: pd.DataFrame) -> float:
    """分钟线最新一根距离现在多少秒。空表返回无穷大。"""
    if df.empty:
        return float("inf")
    last = dt.datetime.fromisoformat(str(df["time"].iloc[-1])).replace(tzinfo=TZ)
    return max(0.0, (now() - last).total_seconds())


def _minutes_sina(code: str, d: str) -> pd.DataFrame:
    df = _retry(lambda: ak.stock_zh_a_minute(symbol=_sina_symbol(code), period="1", adjust=""))
    return df.rename(columns={"day": "time"})


def parse_tencent_minutes(lines: list, date: str) -> pd.DataFrame:
    """腾讯分时 'HHMM 价格 累计量(手) 累计额(元)' → 每分钟 close / volume(股) / amount(元)。

    只留 15:00 及以前（腾讯会把主板一直补到 15:30）。累计值相减得到每分钟的量和额。
    """
    rows, prev_v, prev_a = [], 0.0, 0.0
    for line in lines:
        hhmm, price, vol, amt = str(line).split()[:4]
        if hhmm > "1500":
            continue
        v, a = float(vol) * 100, float(amt)
        rows.append({"time": f"{date} {hhmm[:2]}:{hhmm[2:]}:00", "close": float(price),
                     "volume": v - prev_v, "amount": a - prev_a})
        prev_v, prev_a = v, a
    return pd.DataFrame(rows, columns=["time", "close", "volume", "amount"])


def _minutes_tencent(code: str, d: str) -> pd.DataFrame:
    sym = _tx_symbol(code)
    r = requests.get(f"{TX_BASE}/minute/query?code={sym}", timeout=REQUEST_TIMEOUT, headers=TX_HEADERS)
    r.raise_for_status()
    x = r.json()["data"][sym]["data"]
    return parse_tencent_minutes(x["data"], _ymd(str(x["date"])))


def _minutes_em(code: str, d: str) -> pd.DataFrame:
    df = _retry(lambda: ak.stock_zh_a_hist_min_em(symbol=code, period="1", start_date=f"{d} 09:30:00",
                                                   end_date=f"{d} 15:00:00", adjust=""))
    df = df.rename(columns={"时间": "time", "收盘": "close", "成交量": "volume", "成交额": "amount"})
    df["volume"] = df["volume"].astype(float) * 100  # 东财单位是手
    return df


def today_minutes(code: str) -> pd.DataFrame:
    """当天1分钟线，volume 单位统一为股。腾讯优先；出错或延迟超过 MAX_LAG 就依次试新浪、东财，取最新的那份。

    （新浪分钟线和东财从服务器经常连不上，每个要超时重试一分多钟，所以放在后面。）
    没有数据（停牌等）返回空表。用 minutes_lag() 看数据新不新鲜。
    """
    d = today()
    best = pd.DataFrame(columns=["time", "close", "volume", "amount"])
    for source in (_minutes_tencent, _minutes_sina, _minutes_em):
        try:
            df = source(code, d)
        except Exception:
            continue
        df = df[df["time"].astype(str).str.startswith(d)][["time", "close", "volume", "amount"]].copy()
        df[["close", "volume", "amount"]] = df[["close", "volume", "amount"]].astype(float)
        df = df.reset_index(drop=True)
        if minutes_lag(df) < minutes_lag(best):
            best = df
        if minutes_lag(best) <= MAX_LAG:
            break
    return best


# 东财数据中心「主要指标」（服务器连得上）→ 同花顺财务摘要的列名和写法。体检、收盘简报都按同花顺的列来读，
# 口径一样：年初至今累计，净利润是归母净利润，净资产收益率是加权 ROE。
EM_DATACENTER = "https://datacenter.eastmoney.com/securities/api/data/v1/get"
EM_FIN_FIELDS = [
    ("净利润", "PARENTNETPROFIT", "amount"), ("净利润同比增长率", "PARENTNETPROFITTZ", "pct"),
    ("扣非净利润", "KCFJCXSYJLR", "amount"), ("扣非净利润同比增长率", "KCFJCXSYJLRTZ", "pct"),
    ("营业总收入", "TOTALOPERATEREVE", "amount"), ("营业总收入同比增长率", "TOTALOPERATEREVETZ", "pct"),
    ("基本每股收益", "EPSJB", "num"), ("每股经营现金流", "MGJYXJJE", "num"),
    ("销售净利率", "XSJLL", "pct"), ("销售毛利率", "XSMLL", "pct"), ("净资产收益率", "ROEJQ", "pct"),
    ("存货周转率", "CHZZL", "num"), ("流动比率", "LD", "num"), ("资产负债率", "ZCFZL", "pct"),
]


def _em_value(v, kind: str) -> str:
    """数字 → 同花顺的写法：'7759.20万'、'-2.97%'、'0.43'；缺的值写 '--'（体检会跳过这一项，不会当成 0）。"""
    try:
        v = float(v)
    except (TypeError, ValueError):
        return "--"
    if v != v:  # NaN
        return "--"
    if kind == "pct":
        return f"{v:.2f}%"
    if kind == "amount":
        for unit, div in (("亿", 1e8), ("万", 1e4)):
            if abs(v) >= div:
                return f"{v / div:.2f}{unit}"
        return f"{v:.2f}"
    return str(round(v, 4))


def parse_em_financials(rows: list[dict]) -> pd.DataFrame:
    recs = [{"报告期": str(x["REPORT_DATE"])[:10], **{col: _em_value(x.get(key), kind) for col, key, kind in EM_FIN_FIELDS}}
            for x in rows if x.get("REPORT_DATE")]
    if not recs:
        return pd.DataFrame(columns=["报告期"] + [col for col, _, _ in EM_FIN_FIELDS])
    return pd.DataFrame(recs).drop_duplicates("报告期").sort_values("报告期").reset_index(drop=True)


def _financials_em(code: str) -> pd.DataFrame:
    params = {"reportName": "RPT_F10_FINANCE_MAINFINADATA", "columns": "ALL", "quoteColumns": "",
              "filter": f'(SECUCODE="{code}.{_sina_symbol(code)[:2].upper()}")', "pageNumber": 1, "pageSize": 24,
              "sortTypes": -1, "sortColumns": "REPORT_DATE", "source": "HSF10", "client": "PC"}

    def fetch():
        r = requests.get(EM_DATACENTER, params=params, headers={"User-Agent": "Mozilla/5.0"}, timeout=REQUEST_TIMEOUT)
        r.raise_for_status()
        return parse_em_financials((r.json().get("result") or {}).get("data") or [])
    return _retry(fetch, tries=2, wait=2)


def _financials_ths(code: str) -> pd.DataFrame | None:
    if not _host_reachable("basic.10jqka.com.cn"):
        return None
    return _retry(lambda: ak.stock_financial_abstract_ths(symbol=code, indicator="按报告期"))


def financial_abstract(code: str) -> pd.DataFrame | None:
    """财务摘要（按报告期，同花顺的列名和写法）。先东财数据中心，再同花顺；一个季度才更新一次，按天缓存；
    都拿不到先用旧缓存，没有缓存返回 None。"""
    cache = CALENDAR_CACHE.parent / "financials" / f"{code}.json"
    if cache.exists():
        saved = json.loads(cache.read_text())
        if saved["date"] == today():
            return pd.DataFrame(saved["rows"])
    for fetch in (_financials_em, _financials_ths):
        try:
            df = fetch(code)
        except Exception:
            continue
        if df is not None and not df.empty:
            break
    else:
        return pd.DataFrame(json.loads(cache.read_text())["rows"]) if cache.exists() else None
    df = df.astype(str)
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps({"date": today(), "rows": df.to_dict("records")}, ensure_ascii=False))
    return df


def valuation(code: str, indicator: str) -> pd.DataFrame | None:
    """近 5 年估值序列（百度）：indicator 为 "市盈率(TTM)" 或 "市净率"。按天缓存，拿不到返回 None。"""
    cache = CALENDAR_CACHE.parent / "valuation" / f"{code}_{indicator}.json"
    if cache.exists():
        saved = json.loads(cache.read_text())
        if saved["date"] == today():
            return pd.DataFrame(saved["rows"])
    try:
        df = _retry(lambda: ak.stock_zh_valuation_baidu(symbol=code, indicator=indicator, period="近五年"))
    except Exception:
        return None
    df = df[["date", "value"]].astype({"date": str, "value": float})
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps({"date": today(), "rows": df.to_dict("records")}, ensure_ascii=False))
    return df


def top10_holders(code: str) -> dict | None:
    """前十大股东（占总股本比例）。东财优先（数据完整），新浪备用（部分持股比例会缺，合计偏小时标为不完整）。

    返回 {"date", "total", "top1_name", "top1_pct", "complete"}；拿不到返回 None。
    """
    d = now().date()
    quarter_ends = [f"{y}{md}" for y in (d.year, d.year - 1) for md in ("1231", "0930", "0630", "0331")]
    for q in [q for q in quarter_ends if q <= d.strftime("%Y%m%d")][:4]:
        try:
            df = ak.stock_gdfx_top_10_em(symbol=_sina_symbol(code), date=q)
        except Exception:
            continue
        if len(df):
            pcts = df["占总股本持股比例"].astype(float)
            return {"date": f"{q[:4]}-{q[4:6]}-{q[6:]}", "total": round(float(pcts.sum()), 2),
                    "top1_name": str(df["股东名称"].iloc[0]), "top1_pct": float(pcts.iloc[0]), "complete": True}
    try:
        df = _retry(lambda: ak.stock_main_stock_holder(stock=code))
    except Exception:
        return None
    df = df[df["截至日期"].astype(str) == df["截至日期"].astype(str).max()].head(10)
    pcts = pd.to_numeric(df["持股比例"], errors="coerce")
    return {"date": str(df["截至日期"].iloc[0])[:10], "total": round(float(pcts.sum()), 2),
            "top1_name": str(df["股东名称"].iloc[0]), "top1_pct": float(pcts.iloc[0]) if pd.notna(pcts.iloc[0]) else None,
            "complete": bool(pcts.notna().all())}


def index_bars(symbol: str = "sh000300") -> pd.DataFrame:
    df = _retry(lambda: ak.stock_zh_index_daily(symbol=symbol))
    df["date"] = pd.to_datetime(df["date"]).dt.strftime("%Y-%m-%d")
    df = df.astype({c: float for c in ["open", "high", "low", "close", "volume"]})
    return _with_today_bar(df.sort_values("date"), symbol).tail(5).reset_index(drop=True)


def stock_name(code: str) -> str:
    try:
        r = requests.get(f"https://hq.sinajs.cn/list={_sina_symbol(code)}", timeout=10,
                         headers={"Referer": "https://finance.sina.com.cn"})
        return r.content.decode("gbk").split('"')[1].split(",")[0] or code
    except Exception:
        return code


def trading_days() -> list[str]:
    cached = json.loads(CALENDAR_CACHE.read_text()) if CALENDAR_CACHE.exists() else []
    if not cached or cached[-1] < today():
        df = _retry(ak.tool_trade_date_hist_sina)
        cached = [str(x) for x in df["trade_date"]]
        CALENDAR_CACHE.parent.mkdir(exist_ok=True)
        CALENDAR_CACHE.write_text(json.dumps(cached))
    return cached


def is_trading_day(date: str | None = None) -> bool:
    return (date or today()) in set(trading_days())


def trading_days_between(a: str, b: str) -> int:
    """a 之后到 b（含）之间有几个交易日。"""
    return sum(1 for d in trading_days() if a < d <= b)
