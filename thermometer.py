# -*- coding: utf-8 -*-
"""
老人基金「温度计 · 排名 · 定投模拟」

三个页签：
  ① 今日温度 —— 每个指数红黄绿三档 + 该定投多少
  ② 基金排名 —— 详细数据（PE/PB/分位/股息率/ROE）+ 吸引力评分 + 一句话「为什么」
  ③ 定投模拟 —— 过去 5 年 / 10 年每月定投这只基金，会变成多少钱（回测）

数据源：
  估值分位：蛋卷基金公开接口 danjuanfunds.com
  历史行情：腾讯行情接口 web.ifzq.gtimg.cn（前复权 ETF 月线）

用法：
    python thermometer.py            # 拉数据、生成看板、按 config 推送微信
    python thermometer.py --no-push
"""
import io
import json
import os
import sys
from datetime import datetime, timedelta, timezone

import requests

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(HERE, "config.json")
DATA_PATH = os.path.join(HERE, "data.json")
HTML_PATH = os.path.join(HERE, "dashboard.html")
HISTORY_PATH = os.path.join(HERE, "history.json")

DANJUAN_URL = "https://danjuanfunds.com/djapi/index_eva/dj"
TENCENT_KLINE = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={param},qfq"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/120 Safari/537.36",
    "Accept": "application/json,text/plain,*/*",
}

LOW_THRESHOLD = 0.30
HIGH_THRESHOLD = 0.70
SELL_THRESHOLD = 0.85  # 高于此分位开始分批止盈
BUFFER = 0.05  # 缓冲带：±5 个百分位内保持上次档位，避免临界值附近来回跳
LEVELS = {
    "低估": ("低估", 1.5, "green"),
    "合理": ("合理", 1.0, "yellow"),
    "偏高": ("偏高", 0.0, "red"),
    "高估": ("高估", 0.0, "red"),
}
SIM_YEARS = [5, 10]
BANK_RATE = 0.02  # 银行存款对比年化 2%

RISK_WARNING = "风险提示：本工具只做估值信息展示与定投纪律提醒，不构成投资建议；历史回测不代表未来收益，实际以基金为准。"


CN_TZ = timezone(timedelta(hours=8))


def now_cn():
    """北京时间。GitHub 的服务器是 UTC，直接 datetime.now() 会差 8 小时、跨日出错。"""
    return datetime.now(CN_TZ)


def derive_data_date(items, fallback):
    """从数据源的日期字段推出「数据日期」（形如 12-01），跨年自动归到上一年。"""
    base = fallback.replace(tzinfo=None) if fallback.tzinfo else fallback
    dates = []
    for it in items:
        d = (it or {}).get("date") or ""
        if len(d) == 5 and d[2] == "-":
            try:
                mm, dd = int(d[:2]), int(d[3:])
                t = datetime(base.year, mm, dd)
            except ValueError:
                continue
            if (t - base).days > 180:
                t = datetime(base.year - 1, mm, dd)
            dates.append(t)
    if not dates:
        return fallback.strftime("%Y-%m-%d")
    return max(dates).strftime("%Y-%m-%d")


def load_config():
    with io.open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def load_history():
    if os.path.exists(HISTORY_PATH):
        try:
            with io.open(HISTORY_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {"snapshots": []}


def save_history(hist):
    with io.open(HISTORY_PATH, "w", encoding="utf-8") as f:
        json.dump(hist, f, ensure_ascii=False, indent=2)


def fetch_valuation():
    r = requests.get(DANJUAN_URL, headers=HEADERS, timeout=25)
    r.raise_for_status()
    return {it.get("index_code"): it for it in r.json()["data"]["items"]}


def fetch_hist_close(fund_code):
    """腾讯前复权月线 -> [(日期, 收盘价), ...] 升序（月线够定投回测用，单次可取全历史）"""
    if fund_code.startswith("us"):
        sym = fund_code  # 美股个股符号，如 usAAPL.OQ
    else:
        market = "sh" if fund_code.startswith("5") else "sz"
        sym = market + fund_code
    url = TENCENT_KLINE.format(param="%s,month,,,800" % sym)
    r = requests.get(url, headers=HEADERS, timeout=25)
    j = r.json()
    data = j.get("data") or {}
    if not isinstance(data, dict):
        return []
    sym_data = data.get(sym) or {}
    if not isinstance(sym_data, dict):
        return []
    rows = sym_data.get("qfqmonth") or sym_data.get("month") or []
    out = []
    for row in rows:
        # 腾讯格式：[日期, 开, 收, 高, 低, 量]
        out.append((row[0], float(row[2])))
    out.sort()
    return out


def price_percentile(closes, years=10):
    """当前价格在近 N 年区间中的分位（0~1，越小越便宜）。用于黄金等没有 PE/PB 的品种。"""
    if not closes:
        return None
    end_date = closes[-1][0]
    start = (datetime.strptime(end_date, "%Y-%m-%d") - timedelta(days=365 * years)).strftime("%Y-%m-%d")
    hist = [c for d, c in closes if d >= start]
    if len(hist) < 30:
        hist = [c for d, c in closes]
    if not hist:
        return None
    cur = closes[-1][1]
    return sum(1 for c in hist if c <= cur) / len(hist)


def classify(pct, prev=None):
    if pct <= LOW_THRESHOLD:
        level = "低估"
    elif pct <= HIGH_THRESHOLD:
        level = "合理"
    elif pct <= SELL_THRESHOLD:
        level = "偏高"
    else:
        level = "高估"
    if prev:
        lo, hi = {
            "低估": (0.0, LOW_THRESHOLD + BUFFER),
            "合理": (LOW_THRESHOLD - BUFFER, HIGH_THRESHOLD + BUFFER),
            "偏高": (HIGH_THRESHOLD - BUFFER, SELL_THRESHOLD + BUFFER),
            "高估": (SELL_THRESHOLD - BUFFER, 1.0),
        }.get(prev, (None, None))
        if lo is not None and lo <= pct <= hi:
            level = prev
    return LEVELS[level]


def fmt_money(v):
    v = float(v)
    if abs(v) >= 10000:
        return "%.1f万" % (v / 10000)
    return str(int(round(v)))


def make_reason(r):
    reasons = []
    pct = r["pct"]
    ml = r["metric_label"]
    w = "价格" if r.get("metric") == "price" else "估值"
    if r["level"] == "低估":
        reasons.append("%s便宜：%s 仅 %.1f%%，比历史上约 %.0f%% 的时间都低，是买入窗口" % (w, ml, pct, 100 - pct))
    elif r["level"] == "合理":
        reasons.append("%s适中：%s %.1f%%，不贵也不便宜，可正常定投" % (w, ml, pct))
    elif r["level"] == "偏高":
        reasons.append("%s偏贵：%s %.1f%%，停止买入，继续持有" % (w, ml, pct))
    else:
        reasons.append("%s过高：%s %.1f%%，建议分3次卖，每月卖1次" % (w, ml, pct))
    y = r.get("yield")
    if y is not None and y >= 4.0:
        reasons.append("股息率 %.2f%%，分红稳定，适合养老收利息" % y)
    elif y is not None and y >= 3.0:
        reasons.append("股息率 %.2f%%，有一定分红" % y)
    return "；".join(reasons)


def build_rows(cfg, valuation, closes_map, prev_levels=None):
    rows = []
    for idx in cfg["indices"]:
        metric = idx.get("metric", "pe")
        if metric == "price":
            it = {}
        else:
            it = valuation.get(idx["code"])
            if it is None:
                rows.append({"name": idx["name"], "found": False,
                             "note": "接口里没有这个指数（代码 %s）" % idx["code"]})
                continue
        if metric == "price":
            pct = price_percentile(closes_map.get(idx.get("fund"), []))
            ml = "价格分位"
        elif metric == "pb":
            pct = it.get("pb_percentile"); ml = "PB分位"
        else:
            pct = it.get("pe_percentile"); ml = "PE分位"
        if pct is None:
            rows.append({"name": idx["name"], "found": True, "note": "无估值数据"})
            continue

        prev = (prev_levels or {}).get(idx["name"])
        level, mult, color = classify(pct, prev)
        monthly = idx.get("monthly", 0) or 0
        invest = int(round(monthly * mult)) if mult > 0 else 0
        if mult > 1:
            action = "可以加一点"
        elif mult > 0:
            action = "正常定投"
        elif level == "偏高":
            action = "先停一停"
        else:
            action = "先停一停，分3次卖（每月1次）"

        yeild = it.get("yeild")
        yeild_pct = round(yeild * 100, 2) if yeild else None
        roe = it.get("roe")
        roe_pct = round(roe * 100, 1) if isinstance(roe, (int, float)) and roe else None

        # 吸引力评分 = 便宜程度(75%) + 股息率(25%)，0~100
        cheap = 1 - pct
        div = min(yeild / 0.05, 1.0) if yeild else 0.0
        score = int(round((cheap * 0.75 + div * 0.25) * 100))

        r = {
            "name": idx["name"], "found": True,
            "code": idx["code"], "fund": idx.get("fund", ""),
            "fund_name": idx.get("fund_name", ""),
            "level": level, "color": color,
            "pct": round(pct * 100, 1), "metric_label": ml, "metric": metric,
            "pe": round(it.get("pe"), 2) if isinstance(it.get("pe"), (int, float)) else None,
            "pb": round(it.get("pb"), 2) if isinstance(it.get("pb"), (int, float)) else None,
            "pe_pct": round(it.get("pe_percentile") * 100, 1) if it.get("pe_percentile") is not None else None,
            "pb_pct": round(it.get("pb_percentile") * 100, 1) if it.get("pb_percentile") is not None else None,
            "yield": yeild_pct, "roe": roe_pct,
            "score": score, "action": action, "invest": invest,
        }
        r["reason"] = make_reason(r)
        rows.append(r)

    ranked = [r for r in rows if r.get("found")]
    ranked.sort(key=lambda x: -x["score"])
    for i, r in enumerate(ranked, 1):
        r["rank"] = i
    return rows, ranked


def simulate_dca(closes, monthly, years):
    """每月定投 monthly 元，回测最近 years 年"""
    if not closes or monthly <= 0:
        return None
    end_date = closes[-1][0]
    start_dt = datetime.strptime(end_date, "%Y-%m-%d") - timedelta(days=365 * years)
    start_s = start_dt.strftime("%Y-%m-%d")
    hist = [(d, c) for d, c in closes if d >= start_s]
    if len(hist) < 3:
        return None

    months = {}
    for d, c in hist:
        months.setdefault(d[:7], (d, c))  # 每月第一个交易日

    total_invested = 0.0
    shares = 0.0
    points = []
    for ym in sorted(months):
        d, c = months[ym]
        shares += monthly / c
        total_invested += monthly
        points.append((d, total_invested, shares * c))

    last_close = closes[-1][1]
    final_value = shares * last_close
    points.append((end_date, total_invested, final_value))

    n_months = len(months)
    actual_years = n_months / 12.0
    profit = final_value - total_invested
    ret = profit / total_invested if total_invested else 0.0
    ann = ((final_value / total_invested) ** (1 / actual_years) - 1) if total_invested and actual_years > 0 else 0.0
    bank = bank_benchmark(monthly, n_months, BANK_RATE)

    return {
        "years": years, "actual_years": round(actual_years, 1), "n_months": n_months,
        "total_invested": round(total_invested), "final_value": round(final_value),
        "profit": round(profit), "ret": ret, "ann": ann, "bank": bank,
        "points": points, "start_date": hist[0][0], "end_date": end_date,
    }


def bank_benchmark(monthly, n_months, annual_rate):
    total = 0.0
    for m in range(n_months, 0, -1):
        total += monthly * ((1 + annual_rate) ** (m / 12.0))
    return round(total)


def chart_svg(points, color):
    if not points or len(points) < 2:
        return ""
    w, h = 640, 240
    L, R, T, B = 74, 16, 18, 40
    n = len(points)
    vals = [p[1] for p in points] + [p[2] for p in points]
    vmin, vmax = min(vals), max(vals)
    span = (vmax - vmin) or 1.0

    def X(i):
        return L + (w - L - R) * i / (n - 1)

    def Y(v):
        return T + (h - T - B) * (1 - (v - vmin) / span)

    inv = " ".join("%.1f,%.1f" % (X(i), Y(p[1])) for i, p in enumerate(points))
    val = " ".join("%.1f,%.1f" % (X(i), Y(p[2])) for i, p in enumerate(points))

    y_max = T + 4
    svg = (
        '<svg viewBox="0 0 %d %d" xmlns="http://www.w3.org/2000/svg" '
        'style="width:100%%;height:auto;background:#fff;border-radius:10px">'
        '<line x1="%d" y1="%d" x2="%d" y2="%d" stroke="#e0e0e0" stroke-width="1"/>'
        '<polyline points="%s" fill="none" stroke="#9e9e9e" stroke-width="2" stroke-dasharray="4,3"/>'
        '<polyline points="%s" fill="none" stroke="%s" stroke-width="3"/>'
        '<text x="%d" y="%d" fill="#666" font-size="12">投入 %s</text>'
        '<text x="%d" y="%d" fill="%s" font-size="13" font-weight="700">市值 %s</text>'
        '<text x="%d" y="%d" fill="#999" font-size="11">%s</text>'
        '<text x="%d" y="%d" fill="#999" font-size="11" text-anchor="end">%s</text>'
        '</svg>'
    ) % (w, h,
         L, h - B, w - R, h - B,
         inv, val, color,
         L, y_max, fmt_money(points[-1][1]),
         L, y_max + 16, color, fmt_money(points[-1][2]),
         L, h - 8, points[0][0],
         w - R, h - 8, points[-1][0])
    return svg


def build_temp_cards(rows):
    cards = []
    for r in rows:
        if not r.get("found"):
            cards.append('<div class="card gray"><div class="name">%s</div><div class="note">%s</div></div>'
                         % (r["name"], r.get("note", "")))
            continue
        extra = ('<div class="meta">股息率 %.2f%%</div>' % r["yield"]) if r["yield"] is not None else ""
        cards.append(
            '<div class="card %s"><div class="name">%s</div>'
            '<div class="level">%s</div>'
            '<div class="action">%s</div>'
            '<div class="meta">%s %.1f%%</div>'
            '<div class="meta">%s %s</div>%s</div>'
            % (r["color"], r["name"], r["level"], r["action"],
               r["metric_label"], r["pct"], r["fund"], r["fund_name"], extra))
    return "\n".join(cards)


def build_rank_cards(ranked):
    cards = []
    for r in ranked:
        metric_parts = ["%s %.1f%%" % (r["metric_label"], r["pct"])]
        if r["yield"] is not None:
            metric_parts.append("股息率 %.2f%%" % r["yield"])
        if r["roe"] is not None:
            metric_parts.append("ROE %.1f%%" % r["roe"])
        cards.append(
            '<div class="rank-card %s">'
            '<div class="rank-badge">%d</div>'
            '<div class="rank-head"><span class="name">%s</span>'
            '<span class="score">%.0f 分</span></div>'
            '<div class="rank-sub">%s %s · %s</div>'
            '<div class="rank-metrics">%s</div>'
            '<div class="rank-action">%s</div>'
            '<div class="rank-why">为什么：%s</div>'
            '</div>'
            % (r["color"], r["rank"], r["name"], float(r["score"]),
               r["fund"], r["fund_name"], r["level"],
               " · ".join(metric_parts), r["action"], r["reason"]))
    return "\n".join(cards)


def build_sim_cards(cfg, ranked, closes_map):
    cards = []
    for r in ranked:
        fund = r["fund"]
        closes = closes_map.get(fund, [])
        if not closes:
            cards.append('<div class="sim-card"><div class="name">%s</div>'
                         '<div class="note">无历史行情数据，无法模拟</div></div>' % r["name"])
            continue
        monthly = next((i.get("monthly", 0) for i in cfg["indices"] if i.get("fund") == fund), 0)
        sims = {y: simulate_dca(closes, monthly, y) for y in SIM_YEARS}

        stat_rows = []
        for y in SIM_YEARS:
            s = sims[y]
            if not s:
                stat_rows.append('<div class="sim-stat">%d年：数据不足</div>' % y)
                continue
            sign = "+" if s["profit"] >= 0 else ""
            stat_rows.append(
                '<div class="sim-stat"><b>%d年</b>：每月投 %d 元 → 投入 %s，现在 %s，'
                '%s%s（%+.1f%%），年化 %+.1f%%</div>'
                % (y, monthly, fmt_money(s["total_invested"]), fmt_money(s["final_value"]),
                   sign, fmt_money(s["profit"]), s["ret"] * 100, s["ann"] * 100))

        s10 = sims[10]
        color = "#2e7d32" if (s10 and s10["profit"] >= 0) else "#c62828"
        chart = chart_svg(s10["points"], color) if s10 else ""
        bank_line = ""
        if s10:
            bank_line = ('<div class="sim-bank">同期存银行（年化2%%）约 %s</div>' % fmt_money(s10["bank"]))

        cards.append(
            '<div class="sim-card"><div class="name">%s %s</div>'
            '<div class="sim-stats">%s</div>%s%s</div>'
            % (r["name"], r["fund"], "\n".join(stat_rows), chart, bank_line))
    return "\n".join(cards)


def build_stock_rows(cfg, closes_map):
    rows = []
    for s in cfg.get("stocks", []):
        closes = closes_map.get(s["symbol"], [])
        if not closes:
            rows.append({"name": s["name"], "ticker": s.get("ticker", ""), "found": False})
            continue
        pct = price_percentile(closes)
        if pct is None:
            rows.append({"name": s["name"], "ticker": s.get("ticker", ""), "found": False})
            continue
        cur = closes[-1][1]
        last_date = closes[-1][0]
        y1 = (datetime.strptime(last_date, "%Y-%m-%d") - timedelta(days=365)).strftime("%Y-%m-%d")
        past = [c for d, c in closes if d <= y1]
        chg = (cur - past[-1]) / past[-1] * 100 if past else None
        m1 = (datetime.strptime(last_date, "%Y-%m-%d") - timedelta(days=30)).strftime("%Y-%m-%d")
        past_m = [c for d, c in closes if d <= m1]
        chg_m = (cur - past_m[-1]) / past_m[-1] * 100 if past_m else None
        color = "green" if pct <= LOW_THRESHOLD else ("yellow" if pct <= HIGH_THRESHOLD else "red")
        rows.append({"name": s["name"], "ticker": s.get("ticker", ""), "found": True,
                     "price": cur, "pct": round(pct * 100, 1), "color": color,
                     "chg": chg, "chg_m": chg_m})
    return rows


def build_stock_cards(stocks):
    cards = []
    for s in stocks:
        if not s.get("found"):
            cards.append('<div class="stock-card"><div class="name">%s</div><div class="note">无行情数据</div></div>' % s["name"])
            continue
        chg_str = ("近1年 %+.1f%%" % s["chg"]) if s["chg"] is not None else ""
        chgm_str = ("近1月 %+.1f%%" % s["chg_m"]) if s["chg_m"] is not None else ""
        cards.append(
            '<div class="stock-card %s"><div class="name">%s <span class="ticker">%s</span></div>'
            '<div class="price">$%.2f</div>'
            '<div class="pct">价格分位 %.1f%%</div>'
            '<div class="chg">%s　%s</div></div>'
            % (s["color"], s["name"], s["ticker"], s["price"], s["pct"], chg_str, chgm_str))
    return "\n".join(cards)


RANK_URL = ("https://proxy.finance.qq.com/cgi/cgi-bin/rank/hs/getBoardRankList"
            "?_appver=11.1.0&board_code=aStock&sort_type=priceRatio&direct=down"
            "&offset={offset}&count=200")


def fetch_market_rank(stop_below=None, max_pages=40):
    """腾讯 A 股涨幅榜（降序）。抓到涨幅低于 stop_below 就停，不用翻完整市场。"""
    items = []
    for page in range(max_pages):
        r = requests.get(RANK_URL.format(offset=page * 200), headers=HEADERS, timeout=25)
        r.raise_for_status()
        data = (r.json().get("data") or {})
        lst = data.get("rank_list") or []
        if not lst:
            break
        items.extend(lst)
        if data.get("total") and len(items) >= int(data["total"]):
            break
        if stop_below is not None:
            try:
                if float(lst[-1].get("zdf") or 0) < stop_below:
                    break
            except ValueError:
                pass
    return items


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def get_screens(cfg):
    """读取筛选条件：优先 screens（可多套），兼容旧的单个 screen。"""
    scr = cfg.get("screens")
    if scr:
        return scr
    if cfg.get("screen"):
        return [cfg["screen"]]
    return []


def screen_stocks(raw, s):
    """按一套筛选条件（s）筛选：沪深、去ST、可选去科创板/创业板、市值/涨幅/量比/换手/股价。"""
    out = []
    for it in raw:
        code = (it.get("code") or "").lower()
        name = it.get("name") or ""
        if not (code.startswith("sh") or code.startswith("sz")):
            continue  # 只要沪深两市，排除北交所
        num = code[2:]
        if s.get("exclude_st", True) and ("ST" in name.upper() or "退" in name):
            continue
        if s.get("exclude_kcb") and num.startswith(("688", "689")):
            continue  # 科创板
        if s.get("exclude_cyb") and num.startswith(("300", "301")):
            continue  # 创业板
        zsz = _f(it.get("zsz"))       # 总市值（亿）
        ltsz = _f(it.get("ltsz"))     # 流通市值（亿）
        zdf = _f(it.get("zdf"))       # 涨跌幅 %
        lb = _f(it.get("lb"))         # 量比
        hsl = _f(it.get("hsl"))       # 换手率 %
        zxj = _f(it.get("zxj"))       # 现价
        if None in (zsz, zdf, lb, hsl, zxj):
            continue
        cap_min, cap_max = s.get("min_market_cap", 30), s.get("max_market_cap", 200)
        if s.get("strict_cap"):
            if not (cap_min < zsz < cap_max):
                continue
        elif not (cap_min <= zsz <= cap_max):
            continue
        if not (s.get("min_zdf", 3) <= zdf <= s.get("max_zdf", 5)):
            continue
        if not (s.get("min_lb", 2) <= lb <= s.get("max_lb", 5)):
            continue
        if not (s.get("min_hsl", 2) <= hsl <= s.get("max_hsl", 5)):
            continue
        max_price = s.get("max_price", 20)
        if s.get("strict_price"):
            if zxj >= max_price:
                continue
        elif zxj > max_price:
            continue
        out.append({
            "code": num, "prefix": code[:2], "name": name,
            "price": round(zxj, 2), "zdf": round(zdf, 2),
            "lb": round(lb, 2), "hsl": round(hsl, 2),
            "zsz": round(zsz, 1), "ltsz": round(ltsz, 1) if ltsz else None,
            "pe": round(_f(it.get("pe_ttm")) or 0, 1) or None,
            "turnover": _f(it.get("turnover")),
            "zf": round(_f(it.get("zf")) or 0, 1),
        })
    out.sort(key=lambda x: -x["zdf"])
    return out


def _criteria_text(s):
    """把一套筛选条件写成一行大白话（显示在页面上）。"""
    ex = "沪深两市"
    exclusions = []
    if s.get("exclude_st", True):
        exclusions.append("ST/退市")
    if s.get("exclude_kcb"):
        exclusions.append("科创板")
    if s.get("exclude_cyb"):
        exclusions.append("创业板")
    if exclusions:
        ex += "（不含%s）" % "、".join(exclusions)
    cap_min, cap_max = s.get("min_market_cap", 30), s.get("max_market_cap", 200)
    if s.get("strict_cap"):
        cap = "总市值 大于%s亿、小于%s亿" % (cap_min, cap_max)
    else:
        cap = "总市值 %s~%s亿" % (cap_min, cap_max)
    zdf = "涨幅 %s%%~%s%%" % (s.get("min_zdf", 3), s.get("max_zdf", 5))
    lb = "量比 %s~%s" % (s.get("min_lb", 2), s.get("max_lb", 5))
    hsl = "换手 %s%%~%s%%" % (s.get("min_hsl", 2), s.get("max_hsl", 5))
    if s.get("strict_price"):
        price = "股价 小于%s元" % s.get("max_price", 20)
    else:
        price = "股价 ≤%s元" % s.get("max_price", 20)
    return "｜".join([ex, cap, zdf, lb, hsl, price])


def _screen_table(screened):
    rows = []
    for r in screened:
        pe = ("%.1f" % r["pe"]) if r.get("pe") else "-"
        ltsz = ("%.1f" % r["ltsz"]) if r.get("ltsz") else "-"
        rows.append(
            '<tr><td class="mono">%s</td><td class="sname">%s</td><td>%.2f</td>'
            '<td class="up">+%.2f%%</td><td>%.2f</td><td>%.2f%%</td>'
            '<td>%.1f</td><td>%s</td><td>%s</td></tr>'
            % (r["code"], r["name"], r["price"], r["zdf"], r["lb"], r["hsl"], r["zsz"], ltsz, pe))
    return ('<div class="screen-wrap"><table class="screen-table">'
            '<tr><th>代码</th><th>名称</th><th>现价</th><th>涨幅</th><th>量比</th><th>换手</th>'
            '<th>总市值(亿)</th><th>流通市值(亿)</th><th>市盈率TTM</th></tr>%s</table></div>'
            % "".join(rows))


def build_screen_html(screen_results, err=None):
    """screen_results: [{"name": "条件A", "criteria": {...}, "list": [...]}, ...]"""
    if err:
        return ('<div class="card gray"><div class="note">今日行情拉取失败：%s</div></div>' % err)
    parts = []
    for item in screen_results:
        s = item.get("criteria") or {}
        name = item.get("name") or ""
        lst = item.get("list") or []
        head = ("<h2 class=\"sec-h\">%s <span class=\"sec-sub\">今日筛出 %d 只</span></h2>"
                % (name or "筛选结果", len(lst)))
        cond = '<p class="hint">筛选条件：%s</p>' % _criteria_text(s)
        if lst:
            body = _screen_table(lst)
        else:
            body = '<div class="card gray"><div class="note">今天没有符合条件的股票。</div></div>'
        parts.append(head + cond + body)
    return "".join(parts)


KLINE_URL = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={sym},day,,,120,qfq"


def fetch_stock_kline(symbol, count=120):
    """腾讯日线（前复权）：返回 [(日期, 收盘价, 成交量)]"""
    url = KLINE_URL.format(sym=symbol)
    r = requests.get(url, headers=HEADERS, timeout=25)
    r.raise_for_status()
    data = r.json().get("data") or {}
    d = data.get(symbol) or {}
    rows = d.get("qfqday") or d.get("day") or []
    out = []
    for row in rows:
        try:
            out.append((row[0], float(row[2]), float(row[5])))
        except (IndexError, ValueError, TypeError):
            continue
    return out


def _ema(vals, n):
    if not vals:
        return []
    k = 2.0 / (n + 1)
    out = [vals[0]]
    for v in vals[1:]:
        out.append(v * k + out[-1] * (1 - k))
    return out


def _first_resonance(closes, vols, opens=None, highs=None, lows=None):
    """对一只股票算四维：返回各维度是否红 + 数值描述。"""
    if len(closes) < 30:
        return None
    ma5 = sum(closes[-5:]) / 5
    ma10 = sum(closes[-10:]) / 10
    ma20 = sum(closes[-20:]) / 20
    ma20_prev = sum(closes[-25:-5]) / 20 if len(closes) >= 25 else ma20
    trend_red = closes[-1] > ma5 > ma10 > ma20 and ma20 > ma20_prev

    avg5_vol = sum(vols[-6:-1]) / 5 if len(vols) >= 6 else 0
    vol_red = bool(avg5_vol and vols[-1] > avg5_vol * 1.5)

    e12 = _ema(closes, 12)
    e26 = _ema(closes, 26)
    dif = [a - b for a, b in zip(e12, e26)]
    dea = _ema(dif, 9)
    macd_red = dif[-1] > dea[-1] and dif[-1] > 0

    gains = [max(closes[i] - closes[i - 1], 0) for i in range(1, len(closes))]
    losses = [max(closes[i - 1] - closes[i], 0) for i in range(1, len(closes))]
    n = max(1, min(14, len(gains)))
    ag = sum(gains[-n:]) / n
    al = sum(losses[-n:]) / n
    rsi = 100.0 if al == 0 else 100 - 100 / (1 + ag / al)
    rsi_red = 50 <= rsi <= 80

    dims = [
        {"name": "趋势", "red": trend_red, "val": "MA5 %.2f / MA10 %.2f / MA20 %.2f" % (ma5, ma10, ma20)},
        {"name": "量能", "red": vol_red, "val": "今量 %.1f万手 / 前5日均 %.1f万手" % (vols[-1] / 10000, avg5_vol / 10000)},
        {"name": "动量", "red": macd_red, "val": "DIF %.3f / DEA %.3f" % (dif[-1], dea[-1])},
        {"name": "强弱", "red": rsi_red, "val": "RSI14 %.1f" % rsi},
    ]
    return dims, sum(1 for d in dims if d["red"])


def build_resonance(cfg, screened, max_check=30):
    """对今日筛出的股票（最多 max_check 只）算四维共振。"""
    rows = []
    for s in screened[:max_check]:
        sym = (s.get("prefix") or "sz") + s["code"]
        try:
            kl = fetch_stock_kline(sym)
        except Exception as e:
            rows.append({"name": s["name"], "code": s["code"], "err": "%r" % e})
            continue
        res = _first_resonance([c for _, c, _ in kl], [v for _, _, v in kl])
        if not res:
            rows.append({"name": s["name"], "code": s["code"], "err": "数据不足"})
            continue
        dims, cnt = res
        rows.append({"name": s["name"], "code": s["code"], "dims": dims, "cnt": cnt,
                     "resonance": cnt == 4, "price": s["price"], "zdf": s["zdf"]})
    rows.sort(key=lambda x: -x.get("cnt", -1))
    return rows


def _code_to_symbol(code):
    c = str(code).strip().lower()
    if c.startswith(("sh", "sz", "bj")):
        return c
    if c.startswith("6"):
        return "sh" + c
    if c.startswith(("0", "3")):
        return "sz" + c
    return "bj" + c


def fetch_quote_brief(symbol):
    """腾讯行情：名称、现价、涨跌幅"""
    r = requests.get("https://qt.gtimg.cn/q=%s" % symbol, headers=HEADERS, timeout=15)
    r.encoding = "gbk"
    parts = r.text.split("~")
    if len(parts) < 33:
        return {}
    try:
        return {"name": parts[1], "price": float(parts[3]), "zdf": float(parts[32])}
    except (ValueError, IndexError):
        return {}


def build_watch_rows(cfg):
    """自选股：与筛选结果同一套四维共振标准"""
    rows = []
    for w in (cfg.get("watchlist") or []):
        code = str(w.get("code") or "").strip()
        if not code:
            continue
        sym = _code_to_symbol(code)
        name = w.get("name") or ""
        q = {}
        try:
            q = fetch_quote_brief(sym)
        except Exception:
            q = {}
        if not name:
            name = q.get("name") or sym[-6:]
        try:
            kl = fetch_stock_kline(sym)
        except Exception as e:
            rows.append({"name": name, "code": sym[-6:], "err": "%r" % e})
            continue
        res = _first_resonance([c for _, c, _ in kl], [v for _, _, v in kl])
        if not res:
            rows.append({"name": name, "code": sym[-6:], "err": "数据不足"})
            continue
        dims, cnt = res
        rows.append({"name": name, "code": sym[-6:], "dims": dims, "cnt": cnt, "resonance": cnt == 4,
                     "price": q.get("price") if q.get("price") is not None else kl[-1][1],
                     "zdf": q.get("zdf", 0.0)})
    return rows


def _res_cards(rows):
    cards = []
    for r in rows:
        if r.get("err"):
            cards.append('<div class="res-card gray"><div class="res-head"><b>%s</b> <span class="res-code">%s</span>'
                         '<span class="res-tag">数据不足</span></div></div>' % (r["name"], r["code"]))
            continue
        chips = []
        for d in r["dims"]:
            cls = "red" if d["red"] else "green"
            chips.append('<span class="chip %s">%s %s</span>' % (cls, d["name"], "红" if d["red"] else "绿"))
        tag = ('<span class="res-tag hit">四维共振 ✓</span>' if r["resonance"]
               else '<span class="res-tag">%d/4 红</span>' % r["cnt"])
        cards.append(
            '<div class="res-card %s"><div class="res-head"><b>%s</b> <span class="res-code">%s</span>'
            '<span class="res-sub">%.2f  %+.2f%%</span>%s</div>'
            '<div class="res-chips">%s</div>'
            '<div class="res-vals">%s</div></div>'
            % ("hit" if r["resonance"] else "", r["name"], r["code"], r["price"], r["zdf"], tag,
               "".join(chips),
               " · ".join("%s: %s" % (d["name"], d["val"]) for d in r["dims"])))
    return "".join(cards)


def build_resonance_html(watch_rows, res_sections):
    """res_sections: [{"name": "条件A", "rows": [...]}, ...]"""
    howto = ('<div class="guide-card">'
             '<h2>怎么看（只看，不用操作）</h2>'
             '<div class="guide-step">1. 每天收盘后打开这一页，往下看就行，<b>不用点任何按钮</b>。</div>'
             '<div class="guide-step">2. 每只股票有 4 个灯：<b>红灯 = 这个维度走强</b>，<b>绿灯 = 这个维度没达标</b>。</div>'
             '<div class="guide-step">3. 4 个全是红灯 = 「<b>四维共振</b>」，红得越多越强。</div>'
             '<div class="guide-step">4. 它只是帮你看当天的强弱，<b>不是叫你买</b>；全红也不保证明天一定涨。</div>'
             '</div>')
    desc = ('<p class="hint">四个维度：<b>趋势</b>（收盘价 &gt; MA5 &gt; MA10 &gt; MA20，且 MA20 向上）、'
            '<b>量能</b>（今日成交量 &gt; 前5日均量×1.5）、<b>动量</b>（MACD 的 DIF &gt; DEA 且 DIF 在零轴上方）、'
            '<b>强弱</b>（RSI14 在 50~80 之间）。四个都红 = 「四维共振」。</p>')
    parts = [howto, desc]
    if watch_rows:
        n_w = sum(1 for r in watch_rows if r.get("resonance"))
        parts.append('<h2 class="sec-h">我的自选股 <span class="sec-sub">%d 只，四维共振 %d 只</span></h2>' % (len(watch_rows), n_w))
        parts.append('<div class="res-list">%s</div>' % _res_cards(watch_rows))
    else:
        parts.append('<p class="hint">自选股还没有内容（让家里人把你想看的股票代码加进去即可）。</p>')
    for sec in (res_sections or []):
        rows = sec.get("rows") or []
        if not rows:
            continue
        n_res = sum(1 for r in rows if r.get("resonance"))
        nm = sec.get("name") or ""
        title = "今日筛选出的股票" + ("（%s）" % nm if nm else "")
        parts.append('<h2 class="sec-h">%s <span class="sec-sub">%d 只，四维共振 %d 只</span></h2>' % (title, len(rows), n_res))
        parts.append('<div class="res-list">%s</div>' % _res_cards(rows))
    parts.append('<p class="hint">⚠️ 技术指标只能描述过去，不能预测未来。四维共振也不代表一定上涨，不构成买卖建议。</p>')
    return "".join(parts)


def build_history_html(hist):
    snaps = hist.get("snapshots", [])[-5:]
    if len(snaps) < 2:
        return '<p class="hint">历史快照还只有一天，多跑几天后这里会显示每日对比。</p>'
    names = [r["name"] for r in snaps[-1]["rows"]]
    color_map = {"低估": "green", "合理": "yellow", "偏高": "red", "高估": "red"}
    head = '<tr><th>指数</th>' + "".join('<th>%s</th>' % s["date"][5:] for s in snaps) + '</tr>'
    body = []
    for name in names:
        cells = []
        for s in snaps:
            r = next((x for x in s["rows"] if x["name"] == name), None)
            if r:
                c = color_map.get(r["level"], "")
                cells.append('<td class="%s">%.1f%%<br><span>%s</span></td>' % (c, r["pct"], r["level"]))
            else:
                cells.append('<td>-</td>')
        body.append('<tr><th>%s</th>%s</tr>' % (name, "".join(cells)))
    return ('<table class="hist-table">%s%s</table>'
            '<p class="hint">数字是估值分位，颜色是档位。相邻两天对比，能看出数值是平稳还是跳动。</p>'
            % (head, "".join(body)))


def build_guide_html():
    return """<div class="guide-card">
  <h2>① 怎么买（第一次操作）</h2>
  <div class="guide-step">1. 手机打开 <b>支付宝</b>（或「天天基金」「微信理财通」），在搜索框搜基金名字。</div>
  <div class="guide-step">2. 分别搜这四个词：<b>沪深300</b>、<b>中证500</b>、<b>红利</b>、<b>中证1000</b>。</div>
  <div class="guide-step">3. 选「指数基金」或「ETF联接」，挑<b>规模大</b>（几十亿以上）、<b>管理费低</b>（每年低于 0.5%）的那只。</div>
  <div class="guide-step">4. 点「<b>定投</b>」→ 设每月金额（照看板说的）→ 设每月固定扣款日 → 确认。</div>
  <div class="guide-note">有股票账户的，也可直接买场内 ETF：510300（沪深300）、510500（中证500）、510880（红利）、512100（中证1000）。</div>
</div>
<div class="guide-card">
  <h2>② 怎么卖（止盈规则）</h2>
  <div class="guide-step">看板显示「<b>偏高</b>」（分位 70% 以上）：<b>停止买入</b>，继续持有，不用动。</div>
  <div class="guide-step">看板显示「<b>高估</b>」（分位 85% 以上）：开始分批卖——<b>每次卖 1/3，隔一个月卖一次</b>，三次卖完。</div>
  <div class="guide-step">卖掉的钱先放进<b>货币基金 / 债券基金</b>（保本），等它跌回低估再买回来。</div>
</div>
<div class="guide-card">
  <h2>③ 投多少钱（仓位建议）</h2>
  <div class="guide-step">只用<b>闲钱</b>（3~5 年用不上的钱），总投入别超过你可投资资产的 <b>30%</b>。</div>
  <div class="guide-step">示例配比（可按自己情况调）：沪深300 <b>30%</b> + 红利 <b>25%</b> + 中证500 <b>15%</b> + 中证1000 <b>15%</b> + 黄金 <b>15%</b>。</div>
  <div class="guide-step">黄金当作<b>保值</b>用，占小头（每月几百元）即可，别追高。</div>
</div>
<div class="guide-card">
  <h2>④ 保本的钱（债券打底）</h2>
  <div class="guide-step">把<b>至少一半</b>的钱放在保本的地方：<b>货币基金（余额宝/零钱通）</b>或<b>债券基金</b>。</div>
  <div class="guide-step">股票、黄金这些有波动的钱，只拿「亏了也不影响生活」的闲钱来投。</div>
  <div class="guide-step">这样最坏的情况：保本的钱不动，风险的钱就算跌了也不影响养老。</div>
</div>"""


def build_html(rows, ranked, cfg, closes_map, stocks, hist, today, weekday, screen_html="", resonance_html=""):
    temp = build_temp_cards(rows)
    rank = build_rank_cards(ranked)
    sim = build_sim_cards(cfg, ranked, closes_map)
    guide = build_guide_html()
    stocks_html = build_stock_cards(stocks)
    hist_html = build_history_html(hist)
    html = """<!doctype html>
<html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>指数温度 · 排名 · 定投模拟</title>
<style>
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body { font-family: "Microsoft YaHei","PingFang SC",sans-serif; background:#f5f6f8;
         color:#1a1a1a; padding: 20px; max-width: 920px; margin: 0 auto; }
  h1 { font-size: 28px; text-align:center; margin-bottom: 4px; }
  .sub { text-align:center; color:#888; font-size:15px; margin-bottom: 16px; }
  .tabs { display:flex; gap:10px; margin-bottom: 18px; }
  .tab { flex:1; font-size:22px; font-weight:700; padding:14px 6px; border:2px solid #ccc;
         background:#fff; border-radius:12px; cursor:pointer; color:#555; }
  .tab.active { background:#1565c0; color:#fff; border-color:#1565c0; }
  .panel { display:none; }
  .panel.active { display:block; }
  .cards { display:grid; grid-template-columns:1fr 1fr; gap:16px; }
  @media (max-width:640px){ .cards{grid-template-columns:1fr;} }
  .card { border-radius:16px; padding:20px 18px; border:2px solid #ccc; background:#fff; }
  .card .name { font-size:22px; font-weight:700; margin-bottom:8px; }
  .card .level { font-size:32px; font-weight:900; margin-bottom:6px; }
  .card .action { font-size:20px; font-weight:700; margin-bottom:8px; }
  .card .meta { font-size:15px; color:#555; margin-top:3px; }
  .card .note { font-size:17px; color:#777; }
  .card.green{background:#e8f5e9;border-color:#2e7d32;} .card.green .level{color:#1b5e20;}
  .card.yellow{background:#fff8e1;border-color:#f9a825;} .card.yellow .level{color:#8a6100;}
  .card.red{background:#ffebee;border-color:#c62828;} .card.red .level{color:#b71c1c;}
  .card.gray{background:#fafafa;border-color:#ddd;}

  .rank-card { position:relative; border-radius:16px; padding:20px 20px 20px 66px;
               border:2px solid #ccc; background:#fff; margin-bottom:14px; }
  .rank-badge { position:absolute; left:14px; top:16px; width:38px; height:38px; border-radius:50%;
                background:#1565c0; color:#fff; font-size:20px; font-weight:900;
                display:flex; align-items:center; justify-content:center; }
  .rank-head { display:flex; align-items:center; gap:12px; margin-bottom:6px; }
  .rank-head .name { font-size:24px; font-weight:700; }
  .rank-head .score { font-size:24px; font-weight:900; color:#1565c0; margin-left:auto; }
  .rank-sub { font-size:16px; color:#666; margin-bottom:8px; }
  .rank-metrics { font-size:17px; color:#333; margin-bottom:8px; }
  .rank-action { font-size:20px; font-weight:700; margin-bottom:8px; }
  .rank-why { font-size:16px; color:#555; background:#f5f5f5; border-radius:10px; padding:10px 12px; line-height:1.5; }
  .rank-card.green{border-color:#2e7d32;} .rank-card.yellow{border-color:#f9a825;} .rank-card.red{border-color:#c62828;}

  .sim-card { border-radius:16px; padding:20px; border:2px solid #e0e0e0; background:#fff; margin-bottom:18px; }
  .sim-card .name { font-size:22px; font-weight:700; margin-bottom:10px; }
  .sim-stat { font-size:16px; color:#333; margin-bottom:6px; line-height:1.5; }
  .sim-bank { font-size:14px; color:#888; margin-top:6px; }
  .guide-card { border-radius:16px; padding:20px; border:2px solid #e0e0e0; background:#fff; margin-bottom:16px; }
  .guide-card h2 { font-size:22px; font-weight:700; margin-bottom:12px; color:#1565c0; }
  .guide-step { font-size:17px; color:#333; line-height:1.7; margin-bottom:8px; }
  .guide-note { font-size:15px; color:#888; background:#f5f5f5; border-radius:8px; padding:10px 12px; margin-top:10px; line-height:1.5; }
  .stock-cards { display:grid; grid-template-columns:1fr 1fr; gap:14px; }
  @media (max-width:640px){ .stock-cards{grid-template-columns:1fr;} }
  .stock-card { border-radius:14px; padding:16px; border:2px solid #e0e0e0; background:#fff; }
  .stock-card .name { font-size:20px; font-weight:700; }
  .stock-card .ticker { font-size:15px; color:#999; font-weight:400; }
  .stock-card .price { font-size:28px; font-weight:900; margin:6px 0 2px; }
  .stock-card .pct { font-size:16px; color:#555; }
  .stock-card .chg { font-size:15px; color:#777; margin-top:4px; }
  .stock-card.green{border-color:#2e7d32;background:#e8f5e9;}
  .stock-card.yellow{border-color:#f9a825;background:#fff8e1;}
  .stock-card.red{border-color:#c62828;background:#ffebee;}
  .hist-table { width:100%; border-collapse:collapse; background:#fff; border-radius:12px; overflow:hidden; }
  .hist-table th, .hist-table td { padding:10px 8px; text-align:center; border:1px solid #eee; font-size:15px; }
  .hist-table th { background:#f5f6f8; font-weight:700; }
  .hist-table td span { font-size:12px; color:#888; }
  .hist-table td.green { background:#e8f5e9; }
  .hist-table td.yellow { background:#fff8e1; }
  .hist-table td.red { background:#ffebee; }
  .screen-wrap { overflow-x:auto; }
  .screen-table { width:100%; border-collapse:collapse; background:#fff; border-radius:12px; overflow:hidden; min-width:620px; }
  .screen-table th, .screen-table td { padding:9px 7px; text-align:center; border-bottom:1px solid #eee; font-size:14px; }
  .screen-table th { background:#f5f6f8; font-weight:700; white-space:nowrap; }
  .screen-table td { color:#333; }
  .screen-table td.mono { font-family:Consolas,monospace; font-size:13px; color:#666; }
  .screen-table td.sname { font-weight:700; }
  .screen-table td.up { color:#c62828; font-weight:700; }
  .res-list { display:flex; flex-direction:column; gap:12px; }
  .res-card { border:2px solid #e0e0e0; border-radius:14px; padding:14px 16px; background:#fff; }
  .res-card.hit { border-color:#e53935; background:#fff5f5; }
  .res-card.gray { opacity:.6; }
  .res-head { display:flex; align-items:center; gap:10px; flex-wrap:wrap; }
  .res-code { font-family:Consolas,monospace; color:#888; font-size:15px; }
  .res-sub { color:#666; font-size:15px; }
  .res-tag { margin-left:auto; font-size:14px; font-weight:700; color:#888; background:#f0f0f0; border-radius:8px; padding:2px 10px; }
  .res-tag.hit { color:#fff; background:#d32f2f; }
  .res-chips { margin-top:8px; display:flex; gap:8px; flex-wrap:wrap; }
  .chip { font-size:16px; font-weight:700; border-radius:8px; padding:4px 11px; }
  .chip.red { background:#ffebee; color:#c62828; }
  .chip.green { background:#e8f5e9; color:#2e7d32; }
  .res-vals { margin-top:8px; font-size:13px; color:#888; line-height:1.6; }
  .wl-box { background:#fff; border:2px solid #1565c0; border-radius:14px; padding:14px 16px; margin-bottom:14px; }
  .wl-box b { display:block; font-size:18px; margin-bottom:8px; }
  .wl-row { display:flex; gap:8px; flex-wrap:wrap; align-items:center; }
  .wl-input { font-size:20px; padding:10px 12px; border:2px solid #ccc; border-radius:10px; width:190px; }
  .wl-btn { font-size:19px; font-weight:700; padding:10px 22px; border:none; border-radius:10px; background:#1565c0; color:#fff; cursor:pointer; }
  .wl-recent { margin-top:8px; display:flex; flex-wrap:wrap; gap:8px; }
  .wl-chip { font-size:16px; padding:6px 12px; border:1px solid #ccc; border-radius:20px; background:#f5f5f5; cursor:pointer; }
  .wl-clear { background:#ffebee; border-color:#e53935; color:#c62828; font-weight:700; }
  .wl-x { margin-left:5px; color:#999; font-weight:400; font-size:18px; }
  .sec-h { font-size:20px; font-weight:700; margin:18px 0 10px; color:#1565c0; }
  .sec-sub { font-size:14px; font-weight:400; color:#888; margin-left:8px; }
  .note { font-size:16px; color:#777; }
  .hint { font-size:14px; color:#999; margin:14px 0; }
  .stale { background:#fff3cd; border:2px solid #e0a800; color:#7a5c00; border-radius:12px;
           padding:14px 16px; font-size:17px; font-weight:700; margin-bottom:16px; line-height:1.5; }
  .warn { margin-top:24px; font-size:14px; color:#999; text-align:center; line-height:1.6; }
</style></head>
<body>
  <h1>📈 指数温度 · 排名 · 定投模拟</h1>
  <div class="sub">数据日期 __DATE__（__WEEKDAY__）</div>
  <div id="stale" class="stale" style="display:none"></div>
  <div class="tabs">
    <button class="tab active" onclick="show('temp',this)">① 今日温度</button>
    <button class="tab" onclick="show('rank',this)">② 基金排名</button>
    <button class="tab" onclick="show('sim',this)">③ 定投模拟</button>
    <button class="tab" onclick="show('guide',this)">④ 怎么用</button>
    <button class="tab" onclick="show('stocks',this)">⑤ 美股个股</button>
    <button class="tab" onclick="show('hist',this)">⑥ 走势对比</button>
    <button class="tab" onclick="show('screen',this)">⑦ 选股筛选</button>
    <button class="tab" onclick="show('reso',this)">⑧ 四维共振</button>
  </div>
  <section id="temp" class="panel active"><div class="cards">__TEMP__</div></section>
  <section id="rank" class="panel">
    <p class="hint">吸引力评分 = 便宜程度(75%) + 股息率(25%)，分数越高代表现在买入的性价比越高。</p>
    __RANK__
  </section>
  <section id="sim" class="panel">
    <p class="hint">回测：过去每月按建议金额定投这只 ETF（前复权），看会变成多少钱。历史不代表未来。</p>
    __SIM__
  </section>
  <section id="guide" class="panel">
    <p class="hint">大白话操作说明：怎么买、怎么卖、投多少钱。</p>
    __GUIDE__
  </section>
  <section id="stocks" class="panel">
    <p class="hint">美股龙头股行情观察（价格分位越低越便宜）。仅作观察，不构成买卖建议。</p>
    <div class="stock-cards">__STOCKS__</div>
  </section>
  <section id="hist" class="panel">__HIST__</section>
  <section id="screen" class="panel">__SCREEN__</section>
  <section id="reso" class="panel">
    <div class="wl-box">
      <b>输入股票代码，看它的四维共振</b>
      <div class="wl-row">
        <input id="wl-code" class="wl-input" placeholder="6位代码，如 600519" maxlength="10" onkeydown="if(event.key==='Enter'){wlLookup()}">
        <button class="wl-btn" onclick="wlLookup()">查看</button>
      </div>
      <div id="wl-msg" class="hint"></div>
      <div id="wl-result" class="res-list"></div>
      <div id="wl-recent" class="wl-recent"></div>
    </div>
    __RESONANCE__
  </section>
  <p class="warn">__WARN__</p>
<script>
function show(id, btn){
  document.querySelectorAll('.panel').forEach(function(p){p.classList.remove('active');});
  document.getElementById(id).classList.add('active');
  document.querySelectorAll('.tab').forEach(function(t){t.classList.remove('active');});
  btn.classList.add('active');
}
// 数据过期自检：工作日晚上还没更新，或数据超过 3 天，就在页面顶部提示
(function(){
  var built = "__DATE__";
  var now = new Date();
  var p = function(n){ return (n<10?"0":"")+n; };
  var today = now.getFullYear()+"-"+p(now.getMonth()+1)+"-"+p(now.getDate());
  var dow = now.getDay();            // 0=周日 6=周六
  var isWorkday = dow>=1 && dow<=5;
  var gapDays = (new Date(today) - new Date(built)) / 86400000;
  var showIt = false;
  if (built !== today && isWorkday && now.getHours() >= 19) showIt = true;   // 工作日收盘后仍没更新
  if (gapDays > 3) showIt = true;                                          // 数据超过 3 天肯定出问题了
  if (showIt) {
    var el = document.getElementById("stale");
    el.style.display = "block";
    el.innerHTML = "⚠️ 这份数据是 " + built + " 的，今天（" + today + "）还没有更新。可以先按旧数据看，稍后再刷新。";
  }
})();

// ===== 输入代码 → 现算四维共振（浏览器直接取腾讯行情，不经过服务器）=====
function wlSym(code){
  code = String(code || '').trim().toLowerCase();
  if (/^(sh|sz|bj)[0-9]{6}$/.test(code)) return code;
  if (/^[0-9]{6}$/.test(code)) {
    if (code[0] === '6') return 'sh' + code;
    if (code[0] === '0' || code[0] === '3') return 'sz' + code;
    return 'bj' + code;
  }
  return '';
}
function wlEma(a, n){ var k = 2 / (n + 1), o = [a[0]]; for (var i = 1; i < a.length; i++) o.push(a[i] * k + o[i - 1] * (1 - k)); return o; }
function wlCalc(c, v){
  var n = c.length;
  if (n < 30) return null;
  var s = 0, i;
  for (i = n - 5; i < n; i++) s += c[i]; var ma5 = s / 5;
  s = 0; for (i = n - 10; i < n; i++) s += c[i]; var ma10 = s / 10;
  s = 0; for (i = n - 20; i < n; i++) s += c[i]; var ma20 = s / 20;
  s = 0; for (i = n - 25; i < n - 5; i++) s += c[i]; var ma20p = s / 20;
  var trend = c[n - 1] > ma5 && ma5 > ma10 && ma10 > ma20 && ma20 > ma20p;
  s = 0; for (i = n - 6; i < n - 1; i++) s += v[i]; var v5 = s / 5;
  var volRed = v5 > 0 && v[n - 1] > v5 * 1.5;
  var e12 = wlEma(c, 12), e26 = wlEma(c, 26);
  var dif = e12.map(function (x, j) { return x - e26[j]; });
  var dea = wlEma(dif, 9);
  var macd = dif[n - 1] > dea[n - 1] && dif[n - 1] > 0;
  var g = 0, l = 0, m = Math.min(14, n - 1);
  for (i = n - m; i < n; i++) { var d = c[i] - c[i - 1]; if (d > 0) g += d; else l -= d; }
  g /= m; l /= m;
  var rsi = l === 0 ? 100 : 100 - 100 / (1 + g / l);
  var rsiRed = rsi >= 50 && rsi <= 80;
  return [
    {n: '趋势', r: trend, v: 'MA5 ' + ma5.toFixed(2) + ' / MA10 ' + ma10.toFixed(2) + ' / MA20 ' + ma20.toFixed(2)},
    {n: '量能', r: volRed, v: '今量 ' + (v[n - 1] / 10000).toFixed(1) + '万手 / 前5日均 ' + (v5 / 10000).toFixed(1) + '万手'},
    {n: '动量', r: macd, v: 'DIF ' + dif[n - 1].toFixed(3) + ' / DEA ' + dea[n - 1].toFixed(3)},
    {n: '强弱', r: rsiRed, v: 'RSI14 ' + rsi.toFixed(1)}
  ];
}
async function wlFetch(sym){
  var out = {sym: sym, name: sym.slice(2)};
  try {
    var r = await fetch('https://qt.gtimg.cn/q=' + sym);
    var buf = await r.arrayBuffer();
    var txt = new TextDecoder('gbk').decode(buf);
    var p = txt.split('~');
    if (p.length > 32) { out.name = String(p[1] || '').replace(/^(XD|XR|DR)/, ''); out.price = parseFloat(p[3]); out.zdf = parseFloat(p[32]); }
  } catch (e) {}
  try {
    var url = 'https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param=' + sym + ',day,,,120,qfq';
    var j = await (await fetch(url)).json();
    var d = (j.data || {})[sym] || {};
    var rows = d.qfqday || d.day || [];
    var c = [], v = [];
    rows.forEach(function (x) { c.push(parseFloat(x[2])); v.push(parseFloat(x[5])); });
    var res = wlCalc(c, v);
    if (res) out.dims = res;
    else out.err = '数据不足';
  } catch (e) { out.err = String(e); }
  return out;
}
function wlCard(r){
  var code = r.sym.slice(2);
  if (!r.dims) return '<div class="res-card gray"><div class="res-head"><b>' + r.name + '</b> <span class="res-code">' + code + '</span><span class="res-tag">数据不足</span></div></div>';
  var dims = r.dims, cnt = 0;
  dims.forEach(function (d) { if (d.r) cnt++; });
  var chips = dims.map(function (d) { return '<span class="chip ' + (d.r ? 'red' : 'green') + '">' + d.n + ' ' + (d.r ? '红' : '绿') + '</span>'; }).join('');
  var vals = dims.map(function (d) { return d.n + ': ' + d.v; }).join(' · ');
  var price = (r.price != null && !isNaN(r.price)) ? r.price.toFixed(2) : '-';
  var zdf = (r.zdf != null && !isNaN(r.zdf)) ? (r.zdf >= 0 ? '+' : '') + r.zdf.toFixed(2) + '%' : '';
  return '<div class="res-card ' + (cnt === 4 ? 'hit' : '') + '"><div class="res-head"><b>' + r.name + '</b> <span class="res-code">' + code + '</span><span class="res-sub">' + price + '  ' + zdf + '</span>' + (cnt === 4 ? '<span class="res-tag hit">四维共振 ✓</span>' : '<span class="res-tag">' + cnt + '/4 红</span>') + '</div><div class="res-chips">' + chips + '</div><div class="res-vals">' + vals + '</div></div>';
}
function wlRecentGet(){ try { return JSON.parse(localStorage.getItem('wl_recent') || '[]'); } catch (e) { return []; } }
function wlRecentPush(sym){
  try {
    var a = wlRecentGet().filter(function (s) { return s !== sym; });
    a.unshift(sym); a = a.slice(0, 8);
    localStorage.setItem('wl_recent', JSON.stringify(a));
  } catch (e) {}
  wlRecentRender();
}
function wlRecentRender(){
  var box = document.getElementById('wl-recent');
  if (!box) return;
  var a = wlRecentGet();
  if (!a.length) { box.innerHTML = ''; return; }
  box.innerHTML = '<span class="hint" style="margin:0 4px 0 0">最近看过：</span>' + a.map(function (s) {
    return '<span class="wl-chip" onclick="wlLookup(\\'' + s + '\\')">' + s.slice(2) +
      '<span class="wl-x" onclick="event.stopPropagation();wlRecentRemove(\\'' + s + '\\')">×</span></span>';
  }).join('') + '<span class="wl-chip wl-clear" onclick="wlRecentClear()">清空记录</span>';
}
function wlRecentRemove(sym){
  try {
    localStorage.setItem('wl_recent', JSON.stringify(wlRecentGet().filter(function (s) { return s !== sym; })));
  } catch (e) {}
  wlRecentRender();
}
function wlRecentClear(){
  if (!confirm('清空全部「最近看过」记录？')) return;
  try { localStorage.removeItem('wl_recent'); } catch (e) {}
  var out = document.getElementById('wl-result');
  if (out) out.innerHTML = '';
  var inp = document.getElementById('wl-code');
  if (inp) inp.value = '';
  wlRecentRender();
}
async function wlLookup(code){
  var inp = document.getElementById('wl-code');
  var msg = document.getElementById('wl-msg');
  var out = document.getElementById('wl-result');
  var sym = wlSym(code || inp.value);
  if (!sym) { msg.textContent = '请输入 6 位代码，比如 600519'; return; }
  msg.textContent = '正在查 ' + sym.slice(2) + ' …';
  var r = await wlFetch(sym);
  msg.textContent = '';
  out.innerHTML = wlCard(r);
  wlRecentPush(sym);
}
wlRecentRender();
</script>
</body></html>
"""
    html = (html
            .replace("__DATE__", today)
            .replace("__WEEKDAY__", weekday)
            .replace("__TEMP__", temp)
            .replace("__RANK__", rank)
            .replace("__SIM__", sim)
            .replace("__GUIDE__", guide)
            .replace("__STOCKS__", stocks_html)
            .replace("__HIST__", hist_html)
            .replace("__SCREEN__", screen_html)
            .replace("__RESONANCE__", resonance_html)
            .replace("__WARN__", RISK_WARNING))
    return html


def build_text(rows, ranked, today):
    lines = ["【指数温度 %s】" % today]
    if ranked:
        lines.append("今日性价比排名：")
        for r in ranked:
            lines.append("%d. %s %s（%s %.1f%%）→ %s" % (
                r["rank"], r["name"], r["level"], r["metric_label"], r["pct"], r["action"]))
    else:
        for r in rows:
            lines.append("%s：%s" % (r["name"], r.get("note", "")))
    lines.append("")
    lines.append(RISK_WARNING)
    return "\n".join(lines)


def parse_tokens(raw):
    """从文本里解析 token：跳过 # 注释行，按英文逗号切分，去掉空白。"""
    items = []
    for line in (raw or "").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        items.extend(line.split(","))
    return [t.strip() for t in items if t.strip()]


def push_wechat(cfg, text, today):
    p = cfg.get("push") or {}
    channel = p.get("channel", "none")
    token = (p.get("token") or "").strip()
    if not token:
        token = os.environ.get("PUSH_TOKEN", "").strip()
        if token and channel == "none":
            channel = "pushplus"
    if not token:
        # 本地兜底：读 push_token.txt（自动跳过注释行）
        local = os.path.join(HERE, "push_token.txt")
        if os.path.exists(local):
            try:
                with io.open(local, "r", encoding="utf-8") as f:
                    token = ",".join(parse_tokens(f.read()))
                if token and channel == "none":
                    channel = "pushplus"
            except Exception:
                pass
    if not token or channel == "none":
        return "未配置推送 token，跳过微信推送（设置 GitHub Secret PUSH_TOKEN 或编辑 config.json 的 push.token）"
    tokens = parse_tokens(token)
    if not tokens:
        return "推送 token 无效（为空或全是注释行），跳过"
    title = "指数温度 · %s" % today
    results = []
    for t in tokens:
        try:
            if channel == "pushplus":
                r = requests.post("http://www.pushplus.plus/send",
                                  json={"token": t, "title": title, "content": text, "template": "txt"},
                                  timeout=25)
            elif channel == "serverchan":
                r = requests.post("https://sctapi.ftqq.com/%s.send" % t,
                                  data={"title": title, "desp": text}, timeout=25)
            else:
                return "未知推送渠道：%s" % channel
            results.append(json.dumps(r.json(), ensure_ascii=False)[:80])
        except Exception as e:
            results.append("失败:%r" % e)
    return "已推送 %d 人：%s" % (len(tokens), " | ".join(results))


def main():
    no_push = "--no-push" in sys.argv
    force_push = "--force-push" in sys.argv
    cfg = load_config()

    # 上次保存的数据日期，用来判断「这份数据是否已经推送过」
    prev_data_date = None
    if os.path.exists(DATA_PATH):
        try:
            with io.open(DATA_PATH, "r", encoding="utf-8") as f:
                prev = json.load(f)
                prev_data_date = prev.get("data_date") or prev.get("date")
        except Exception:
            pass

    hist = load_history()
    prev_levels = {}
    if hist.get("snapshots"):
        for r in hist["snapshots"][-1]["rows"]:
            prev_levels[r["name"]] = r["level"]

    try:
        valuation = fetch_valuation()
    except Exception as e:
        print("拉取估值数据失败：%r" % e)
        sys.exit(1)

    run_at = now_cn()
    data_date = derive_data_date(valuation.values(), run_at)
    pushed_today = (prev_data_date == data_date)

    closes_map = {}
    for idx in cfg["indices"]:
        fund = idx.get("fund")
        if not fund:
            continue
        try:
            closes_map[fund] = fetch_hist_close(fund)
        except Exception as e:
            print("拉取 %s 历史行情失败：%r（跳过该基金模拟）" % (fund, e))
            closes_map[fund] = []

    rows, ranked = build_rows(cfg, valuation, closes_map, prev_levels)

    stock_closes = {}
    for s in cfg.get("stocks", []):
        sym = s.get("symbol")
        if not sym:
            continue
        try:
            stock_closes[sym] = fetch_hist_close(sym)
        except Exception as e:
            print("拉取 %s 行情失败：%r" % (sym, e))
            stock_closes[sym] = []
    stocks = build_stock_rows(cfg, stock_closes)

    # 选股筛选：沪深涨幅榜 + 多套条件（失败不影响主看板）
    screens = get_screens(cfg)
    screen_results = []
    screen_err = None
    try:
        min_zdf = min([float(sc.get("min_zdf", 3)) for sc in screens] or [3])
        raw = fetch_market_rank(stop_below=min_zdf)
        for sc in screens:
            lst = screen_stocks(raw, sc)
            screen_results.append({"name": sc.get("name") or "", "criteria": sc, "list": lst})
            print("选股筛选[%s]：抓取 %d 只，命中 %d 只" % (sc.get("name") or "", len(raw), len(lst)))
    except Exception as e:
        screen_err = "%r" % e
        print("选股筛选失败：%r" % e)
    screen_html = build_screen_html(screen_results, screen_err)

    # 四维共振：对每套筛选结果算技术面四维
    res_sections = []
    for item in screen_results:
        try:
            rr = build_resonance(cfg, item["list"])
            res_sections.append({"name": item["name"], "rows": rr})
            print("四维共振[%s]：%d 只里 %d 只全红" % (item["name"], len(rr), sum(1 for r in rr if r.get("resonance"))))
        except Exception as e:
            print("四维共振[%s]计算失败：%r" % (item["name"], e))
    res_rows = res_sections[0]["rows"] if res_sections else []
    # 自选股四维共振
    watch_rows = []
    try:
        watch_rows = build_watch_rows(cfg)
        print("自选股：%d 只，四维共振 %d 只" % (len(watch_rows), sum(1 for r in watch_rows if r.get("resonance"))))
    except Exception as e:
        print("自选股计算失败：%r" % e)
    resonance_html = build_resonance_html(watch_rows, res_sections)

    # 以「数据日期」为准，而不是运行时刻（半夜跑会自动归到收盘那天）
    today = data_date
    dt = datetime.strptime(data_date, "%Y-%m-%d")
    weekday = "星期%s · 更新于 %s" % ("一二三四五六日"[dt.weekday()], run_at.strftime("%m-%d %H:%M"))

    today_snap = {"date": today, "rows": [{"name": r["name"], "metric_label": r["metric_label"], "pct": r["pct"], "level": r["level"]} for r in ranked]}
    snaps = [s for s in hist.get("snapshots", []) if s.get("date") != today]
    snaps.append(today_snap)
    snaps.sort(key=lambda s: s["date"])
    hist["snapshots"] = snaps
    save_history(hist)

    text = build_text(rows, ranked, today)
    html = build_html(rows, ranked, cfg, closes_map, stocks, hist, today, weekday, screen_html, resonance_html)

    with io.open(DATA_PATH, "w", encoding="utf-8") as f:
        json.dump({"date": today, "data_date": data_date, "rows": rows, "ranked": ranked,
                   "screened": screen_results[0]["list"] if screen_results else [],
                   "screen_results": screen_results, "resonance": res_rows, "resonance_sections": res_sections,
                   "watchlist": watch_rows}, f, ensure_ascii=False, indent=2)
    with io.open(HTML_PATH, "w", encoding="utf-8") as f:
        f.write(html)

    print(text)
    print("\n看板已生成：%s" % HTML_PATH)
    if no_push:
        pass
    elif pushed_today and not force_push:
        print("这份数据（%s）已经推送过，本次只更新数据，不重复推送（要重推加 --force-push）" % data_date)
    else:
        print(push_wechat(cfg, text, today))


if __name__ == "__main__":
    main()
