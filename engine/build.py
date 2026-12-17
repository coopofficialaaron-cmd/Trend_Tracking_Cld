"""
build.py — fetch daily OHLCV (free, no API key) and compute the model.

Data source: Yahoo Finance chart API (primary) with Stooq as fallback. Both are
free and need no key. A dot in a ticker becomes a dash (MOG.A -> MOG-A). Yahoo is
used first because Stooq blocks cloud/CI IPs.

config.csv only needs:  ticker, exchange, major, sub
  - the company name is fetched automatically
  - risk ($25) and breakout (1%) use global defaults below
    (you may still add `risk` / `breakout` columns to override per stock)

Usage:
  python engine/build.py            # fetch live, write docs/data/latest.json
  python engine/build.py --seed     # use bundled engine/seed_prices.json (offline)
"""
import csv, json, os, sys, time, urllib.request
from datetime import datetime, timezone, timedelta, time as dtime
try:
    from zoneinfo import ZoneInfo
    ET = ZoneInfo("America/New_York")
except Exception:
    ET = None
from indicators import compute_benchmark, compute_stock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
CONFIG = os.path.join(ROOT, "config.csv")
DATA_DIR = os.path.join(ROOT, "docs", "data")
INDEX_OUT = os.path.join(DATA_DIR, "index.json")        # small: summaries + market
STOCK_DIR = os.path.join(DATA_DIR, "stocks")            # one small file per ticker
OUT = os.path.join(DATA_DIR, "latest.json")             # legacy (no longer written)
HISTORY_DIR = os.path.join(DATA_DIR, "history")         # permanent daily signal log (one CSV per month)
SEED = os.path.join(HERE, "seed_prices.json")

def safe_name(t):
    return "".join(ch if ch.isalnum() else "_" for ch in t)

def rnd(o, nd=4):
    """Recursively round floats to keep the JSON small."""
    if isinstance(o, float):
        return round(o, nd)
    if isinstance(o, list):
        return [rnd(x, nd) for x in o]
    if isinstance(o, dict):
        return {k: rnd(v, nd) for k, v in o.items()}
    return o

HISTORY_FIELDS = [
    "date", "ticker", "name", "major", "sub", "benchmark",
    "close", "signal", "entry_pct", "minentry", "maxentry", "stop",
    "atrpct", "dev", "selfvol", "er22", "er55", "r0", "mult", "buf",
]

def append_history_log(stocks):
    """Permanent, ever-growing daily signal archive — independent of the rolling
    290-day window in docs/data/stocks/*.json. One CSV per calendar month
    (docs/data/history/YYYY-MM.csv), keyed by (date, ticker): re-running the
    workflow the same day upserts that day's row instead of duplicating it,
    so retries/self-heal reruns stay clean. Designed to be pointed at directly
    from Power BI (Get Data > Web, or a Folder query over docs/data/history/)."""
    by_month = {}
    for s in stocks:
        summ = s.get("summary") or {}
        d = summ.get("date")
        if not d or not summ.get("signal"):
            continue  # no data for this ticker on this run — nothing to log
        row = {
            "date": d, "ticker": s["ticker"], "name": s.get("name", ""),
            "major": s.get("major", ""), "sub": s.get("sub", ""),
            "benchmark": s.get("benchmark", ""),
            "close": summ.get("close"), "signal": summ.get("signal"),
            "entry_pct": summ.get("entry_pct"), "minentry": summ.get("minentry"),
            "maxentry": summ.get("maxentry"), "stop": summ.get("stop"),
            "atrpct": summ.get("atrpct"), "dev": summ.get("dev"),
            "selfvol": summ.get("selfvol"), "er22": summ.get("er22"),
            "er55": summ.get("er55"), "r0": summ.get("r0"),
            "mult": summ.get("mult"), "buf": summ.get("buf"),
        }
        by_month.setdefault(d[:7], {})[(d, s["ticker"])] = rnd(row)

    if not by_month:
        return
    os.makedirs(HISTORY_DIR, exist_ok=True)
    for month, new_rows in by_month.items():
        path = os.path.join(HISTORY_DIR, f"{month}.csv")
        existing = {}
        if os.path.exists(path):
            with open(path, newline="", encoding="utf-8") as f:
                for r in csv.DictReader(f):
                    existing[(r["date"], r["ticker"])] = r
        existing.update(new_rows)  # today's fresh values win over any earlier retry
        ordered = sorted(existing.values(), key=lambda r: (r["date"], r["ticker"]))
        with open(path, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=HISTORY_FIELDS)
            w.writeheader()
            for r in ordered:
                w.writerow({k: r.get(k, "") for k in HISTORY_FIELDS})

RISK_DEFAULT = 25.0          # 可亏限额 $
BREAKOUT_DEFAULT = 0.01      # 突破确认 +1%
LOOKBACK_DAYS = 290          # ~400 calendar days, matching the original sheet window
DATA_GAPS = {}               # 重试后仍有缺口的股票 -> 缺失日期，供收尾汇总
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

NAMES = {}  # ticker -> fetched company name
EXCH = {}   # ticker -> fetched exchange (cleaned)

# Yahoo exchange codes -> friendly names
EXCH_MAP = {"NMS": "NASDAQ", "NGM": "NASDAQ", "NCM": "NASDAQ", "NAS": "NASDAQ",
            "NYQ": "NYSE", "NYS": "NYSE", "PCX": "NYSE Arca", "ASE": "NYSE American",
            "BATS": "BATS", "OPR": "OTC", "PNK": "OTC"}


def yahoo_symbol(t): return t.strip().upper().replace(".", "-")
def stooq_symbol(t): return t.strip().lower().replace(".", "-") + ".us"


def _get(url, timeout=30):
    req = urllib.request.Request(url, headers={
        "User-Agent": UA, "Accept": "application/json,text/plain,*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", "replace")


def _f(v, fallback): return float(v) if v is not None else float(fallback)


def _is_partial_today(date_iso):
    """True if date_iso is the current US trading date and the session hasn't
    finalized yet (before ~16:05 ET) — i.e. an in-progress intraday bar."""
    if ET is not None:
        now = datetime.now(ET)
        return date_iso == now.date().isoformat() and now.time() < dtime(16, 5)
    # fallback without tz db: US close 16:00 ET ≈ 20:00–21:00 UTC
    now = datetime.now(timezone.utc)
    return date_iso == now.date().isoformat() and now.hour < 21


def _finalize(rows):
    """Drop any in-progress current-day bar, then keep the lookback window."""
    rows.sort(key=lambda r: r[0])
    while rows and _is_partial_today(rows[-1][0]):
        rows.pop()
    return rows[-LOOKBACK_DAYS:]


def fetch_yahoo(ticker):
    """Return [[date,o,h,l,c,v], ...] ascending, or []. Also caches the name."""
    sym = yahoo_symbol(ticker)
    p2 = int(time.time()) + 86400               # tomorrow, to be sure today is included
    p1 = p2 - 760 * 86400                        # ~2 years back
    for host in ("query1.finance.yahoo.com", "query2.finance.yahoo.com"):
        url = (f"https://{host}/v8/finance/chart/{sym}"
               f"?period1={p1}&period2={p2}&interval=1d&includePrePost=false")
        try:
            data = json.loads(_get(url))
            res = (data.get("chart", {}).get("result") or [None])[0]
            if not res:
                continue
            nm = (res.get("meta") or {}).get("shortName") or (res.get("meta") or {}).get("longName")
            if nm and ticker not in NAMES:
                NAMES[ticker] = nm
            ex = (res.get("meta") or {}).get("fullExchangeName") or (res.get("meta") or {}).get("exchangeName")
            if ex and ticker not in EXCH:
                EXCH[ticker] = EXCH_MAP.get(ex, ex)
            ts = res.get("timestamp") or []
            q = (res.get("indicators", {}).get("quote") or [{}])[0]
            o, h, l, c, v = (q.get("open"), q.get("high"), q.get("low"),
                             q.get("close"), q.get("volume"))
            rows = []
            for i, t in enumerate(ts):
                if not c or c[i] is None:
                    continue
                d = datetime.fromtimestamp(t, tz=(ET or timezone.utc)).date().isoformat()
                rows.append([d, _f(o[i], c[i]), _f(h[i], c[i]), _f(l[i], c[i]),
                             float(c[i]), v[i]])
            if rows:
                return _finalize(rows)
        except Exception as e:
            sys.stderr.write(f"[warn] yahoo {ticker} ({host}): {e}\n")
    return []


def fetch_stooq(ticker):
    url = f"https://stooq.com/q/d/l/?s={stooq_symbol(ticker)}&i=d"
    try:
        text = _get(url)
        lines = text.strip().splitlines()
        if not lines or not lines[0].lower().startswith("date"):
            raise ValueError(f"non-CSV response: {text[:60]!r}")
        rows = []
        for ln in lines[1:]:
            p = ln.split(",")
            if len(p) < 6 or p[1] in ("", "N/D"):
                continue
            rows.append([p[0], float(p[1]), float(p[2]), float(p[3]),
                         float(p[4]), float(p[5]) if p[5] not in ("", "N/D") else None])
        return _finalize(rows)
    except Exception as e:
        sys.stderr.write(f"[warn] stooq {ticker}: {e}\n")
    return []


def fetch_name(ticker):
    """Best-effort company name via Yahoo search (no key)."""
    if ticker in NAMES:
        return NAMES[ticker]
    try:
        url = f"https://query1.finance.yahoo.com/v1/finance/search?q={yahoo_symbol(ticker)}"
        data = json.loads(_get(url))
        for q in data.get("quotes", []):
            if (q.get("symbol") or "").upper() == yahoo_symbol(ticker):
                nm = q.get("shortname") or q.get("longname")
                if nm:
                    NAMES[ticker] = nm
                    return nm
    except Exception as e:
        sys.stderr.write(f"[warn] name {ticker}: {e}\n")
    return ticker


def fetch(ticker, retries=2):
    for attempt in range(retries):
        rows = fetch_yahoo(ticker) or fetch_stooq(ticker)
        if rows:
            return rows
        time.sleep(1.5 * (attempt + 1))
    return []


def fetch_earnings_window(back_days=8, fwd_days=12):
    """Map TICKER -> {"d": "YYYY-MM-DD", "t": "pre"|"post"|""} for earnings that fall
    in a small window around today.

    We only ever warn about earnings a few trading days out (gap risk) or a couple of
    days past (ATR14 hasn't absorbed the gap yet, so R0/stop are understated), so a
    short window is enough — that keeps this to ~14 cheap requests instead of one per
    ticker. Nasdaq's per-date calendar is used because it also covers PAST dates,
    which the Yahoo "next earnings date" field cannot.
    """
    out = {}
    today = datetime.now(timezone.utc).date()
    pages = 0
    for off in range(-back_days, fwd_days + 1):
        day = today + timedelta(days=off)
        if day.weekday() >= 5:          # skip weekends
            continue
        url = f"https://api.nasdaq.com/api/calendar/earnings?date={day.isoformat()}"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA,
                                                       "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=20) as r:
                j = json.loads(r.read().decode("utf-8", "replace"))
        except Exception as e:
            sys.stderr.write(f"[earn] {day} failed: {type(e).__name__}\n")
            continue
        pages += 1
        rows = ((j.get("data") or {}) or {}).get("rows") or []
        for row in rows:
            sym = (row.get("symbol") or "").strip().upper()
            if not sym:
                continue
            t = (row.get("time") or "")
            slot = "pre" if "pre" in t else ("post" if ("after" in t or "post" in t) else "")
            # first occurrence wins; window is small so collisions are rare
            out.setdefault(sym, {"d": day.isoformat(), "t": slot})
        time.sleep(0.35)
    sys.stderr.write(f"[earn] {pages} calendar pages, {len(out)} tickers with earnings in window\n")
    return out


def read_config():
    out, seen = [], set()
    with open(CONFIG, newline="", encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            t = (row.get("ticker") or "").strip()
            if not t:
                continue
            key = t.upper()
            if key in seen:        # skip duplicate tickers (first one wins)
                sys.stderr.write(f"[dedup] skipping duplicate ticker {t}\n")
                continue
            seen.add(key)
            out.append({
                "ticker": t,
                "exchange": (row.get("exchange") or "").strip(),
                "major": (row.get("major") or row.get("大类") or "国防航空航天").strip(),
                "sub": (row.get("sub") or row.get("小类") or "").strip(),
                "benchmark": (row.get("benchmark") or row.get("对标") or "").strip().upper(),
                "name": (row.get("name") or "").strip(),          # blank -> auto fetch
                "risk": float(row.get("risk") or RISK_DEFAULT),
                "breakout": float(row.get("breakout") or BREAKOUT_DEFAULT),
            })
    return out


def meta(c, name):
    exch = c["exchange"] or EXCH.get(c["ticker"], "")
    return {"ticker": c["ticker"], "name": name, "exchange": exch,
            "major": c["major"], "sub": c["sub"],
            "benchmark": c.get("benchmark", ""), "risk": c["risk"], "breakout": c["breakout"]}


def keep_newer_existing(stocks, market):
    """倒退保护：本次抓到的数据如果比仓库里已有的更旧（或干脆没抓到），
    就沿用已有数据，不覆盖。

    起因（2026-12-16）：上午改 config.csv 触发重建，Yahoo 当时只返回到 12-14，
    把前一晚已正确拿到的 12-15 数据整批覆盖回 12-14。抓取失败的股票原本还会被
    当作"无数据"、连带删掉它的 stocks/*.json（持仓页的止损也跟着丢）。

    规则（逐只股票、逐个对标独立判断）：
      - 旧数据最新日期 > 新数据最新日期（含新数据为空）→ 保留旧的 rows + summary
      - 日期相同或新数据更新 → 正常用新数据
    名称/板块/对标等元信息始终取当前 config；被沿用的只有行情与指标。
    返回 (沿用旧数据的股票说明列表, 沿用旧数据的对标列表)。"""
    try:
        with open(INDEX_OUT, encoding="utf-8") as f:
            old = json.load(f)
    except Exception:
        return [], []                      # 首次运行 / 旧 index 不可读：无从比较
    old_sum = {s.get("ticker"): (s.get("summary") or {}) for s in old.get("stocks", [])}
    old_mkt = old.get("market") or {}

    kept = []
    for s in stocks:
        t = s["ticker"]
        new_last = s["rows"][-1]["date"] if s.get("rows") else ""
        osum = old_sum.get(t) or {}
        odate = osum.get("date") or ""
        if not odate or odate <= new_last:
            continue
        try:
            with open(os.path.join(STOCK_DIR, safe_name(t) + ".json"), encoding="utf-8") as f:
                orows = json.load(f).get("rows") or []
        except Exception:
            continue                       # 旧文件缺失/损坏：不冒险，照常用新数据
        if not orows or orows[-1].get("date") != odate:
            continue                       # 旧 index 与旧文件对不上：不信任旧数据
        s["rows"], s["summary"] = orows, osum
        s.pop("error", None)
        DATA_GAPS.pop(t, None)             # 缺口报告针对的是被丢弃的新数据，不再适用
        kept.append(f"{t}({new_last or '无数据'}→沿用{odate})")

    kept_b = []
    for b in list(market):
        m, om = market[b], old_mkt.get(b)
        if om and om.get("date") and (not m or om["date"] > (m.get("date") or "")):
            market[b] = om
            kept_b.append(b)
    return kept, kept_b


def main():
    use_seed = "--seed" in sys.argv
    cfg = read_config()

    # ---- config 前置校验：在任何抓取之前失败，代价最小 ----
    # 缺对标曾被静默兜底成 SPY，会让该股票的 regime filter 名不副实且难以察觉。
    # 这属于配置错误（自己填漏了），不是运行时波动，所以直接退出而不是继续。
    no_bench = [c["ticker"] for c in cfg if not c["benchmark"]]
    seen, dup = set(), []
    for c in cfg:
        if c["ticker"] in seen:
            dup.append(c["ticker"])
        seen.add(c["ticker"])

    if no_bench or dup:
        if no_bench:
            sys.stderr.write(
                f"[FATAL] config.csv 有 {len(no_bench)} 只股票未填 benchmark: "
                f"{', '.join(no_bench)}\n")
        if dup:
            sys.stderr.write(
                f"[FATAL] config.csv 有重复 ticker: {', '.join(sorted(set(dup)))}\n")
        sys.stderr.write("[FATAL] 已中止，未抓取任何行情。请修正 config.csv 后重跑。\n")
        sys.exit(1)

    # SPY / QQQ 作为全市场与科技大盘的参照，始终抓取并显示在大盘条上，
    # 即使没有任何股票以它们为对标（benches 原本只从 config 现算，会导致它们消失）。
    ALWAYS_ON = {"SPY", "QQQ"}
    benches = sorted({c["benchmark"] for c in cfg if c["benchmark"]} | ALWAYS_ON)

    if use_seed:
        seed = json.load(open(SEED, encoding="utf-8"))
        NAMES.update(seed.get("names", {}))
        get_ohlcv = lambda t: seed["prices"].get(t, [])
        get_bench = lambda b: seed["benchmarks"].get(b, [])
    else:
        cache = {}
        def get_ohlcv(t):
            if t not in cache:
                cache[t] = fetch(t)
                time.sleep(0.2)   # be polite to Yahoo across hundreds of tickers
            return cache[t]
        def get_bench(b):
            return [[x[0], x[4]] for x in get_ohlcv(b)]

    market, bench_ok = {}, {}
    bench_users = {}
    for c in cfg:
        bench_users[c["benchmark"]] = bench_users.get(c["benchmark"], 0) + 1

    bench_dead, bench_stale = [], []
    for b in benches:
        raw = get_bench(b)
        series = compute_benchmark(raw) if raw else []
        bench_ok[b] = {r["date"]: r["ok"] for r in series if r["ok"] is not None}
        market[b] = series[-1] if series else None
        # 防护 1：对标完全无行情（代码拼错 / 已退市 / 抓取失败）
        # bench_ok 为空 -> mktok 恒为 None -> indicators 判 Bad Market，且不会报错
        if not bench_ok[b]:
            bench_dead.append(b)
            sys.stderr.write(
                f"[ERROR] benchmark {b}: 无行情数据，挂靠其下的 {bench_users.get(b, 0)} "
                f"只股票将全部静默判为 Bad Market，永不出信号。请检查代码是否有效。\n")

    # 防护 2：对标行情滞后。bench_ok 按日期查表，对标缺的那几天同样落进 Bad Market
    latest = max((market[b]["date"] for b in benches if market[b]), default=None)
    for b in benches:
        m = market[b]
        if m and latest and m["date"] < latest:
            bench_stale.append(b)
            sys.stderr.write(
                f"[warn] benchmark {b}: 数据滞后（最新 {m['date']}，全池 {latest}），"
                f"其下 {bench_users.get(b, 0)} 只股票在滞后日期上会判为 Bad Market\n")

    stocks = []
    for c in cfg:
        ohlcv = get_ohlcv(c["ticker"])
        name = c["name"] or NAMES.get(c["ticker"]) or (fetch_name(c["ticker"]) if not use_seed else c["ticker"])
        if not ohlcv:
            sys.stderr.write(f"[skip] no data for {c['ticker']}\n")
            stocks.append({**meta(c, name), "summary": {}, "rows": [], "error": "no_data"})
            continue
        rows, summary = compute_stock(ohlcv, bench_ok.get(c["benchmark"], {}),
                                      risk=c["risk"], breakout=c["breakout"])
        stocks.append({**meta(c, name), "summary": summary, "rows": rows})

    # Self-heal: some tickers fall a day behind when their first fetch fell back to
    # Stooq (slower EOD). Re-fetch the stragglers via Yahoo to pull them level with
    # the freshest date the rest of the universe reached.
    #
    # 同样重要的是"中间缺口"：偶发的抓取会漏掉几根中间的 K 线，而末尾日期仍是最新，
    # 所以只查末端发现不了。又因为输出被截断成固定 290 行，缺几天就会往前多补几天老数据，
    # 行数永远正常 —— 完全无法从文件本身看出异常。但 MA20/ATR14 是窗口和递归指标，
    # 缺几天会算出不同的 atr14 → 止损价和 R0 都跟着偏（实测差过 5%）。
    if not use_seed:
        cfg_by = {c["ticker"]: c for c in cfg}
        dated = [s for s in stocks if s.get("rows")]
        if dated:
            target = max(s["rows"][-1]["date"] for s in dated)

            # 交易日历：优先用 SPY（本就常驻抓取），否则退回所有对标日期的并集
            cal_src = bench_ok.get("SPY") or {}
            if not cal_src:
                cal_src = {d: True for v in bench_ok.values() for d in v}
            cal = sorted(cal_src)
            recent = set(cal[-60:])

            def missing(s):
                """该股最近 60 个交易日里缺了哪些（只算它自己已覆盖到的日期之前）"""
                if not recent or not s.get("rows"):
                    return []
                last = s["rows"][-1]["date"]
                have = {r["date"] for r in s["rows"]}
                return sorted(d for d in recent if d <= last and d not in have)

            lag = {s["ticker"] for s in stocks if s.get("rows") and s["rows"][-1]["date"] < target}
            gap = {s["ticker"]: missing(s) for s in stocks
                   if s.get("rows") and s["ticker"] not in lag and missing(s)}

            if lag:
                sys.stderr.write(f"[heal] retrying {len(lag)} tickers behind {target}\n")
            if gap:
                sample = ", ".join(f"{t}(缺{len(v)}天)" for t, v in list(gap.items())[:8])
                sys.stderr.write(f"[heal] retrying {len(gap)} tickers with mid-series gaps: {sample}\n")

            suspect = [s for s in stocks if s["ticker"] in lag or s["ticker"] in gap]
            for s in suspect[:150]:
                t = s["ticker"]
                rows2 = fetch_yahoo(t)
                time.sleep(0.15)
                if not rows2:
                    continue
                # 接受新序列的条件：末端更新，或对最近 60 个交易日的覆盖更完整
                have_old = len(recent & {r["date"] for r in s["rows"]})
                have_new = len(recent & {r[0] for r in rows2})
                if rows2[-1][0] > s["rows"][-1]["date"] or have_new > have_old:
                    c = cfg_by[t]
                    r2, sm2 = compute_stock(rows2, bench_ok.get(c["benchmark"], {}),
                                            risk=c["risk"], breakout=c["breakout"])
                    s["rows"], s["summary"] = r2, sm2

            # 重试后仍有缺口的，明确报出来 —— 这些股票的止损价与股数不可信
            still = {s["ticker"]: missing(s) for s in stocks if missing(s)}
            if still:
                sys.stderr.write(
                    f"[WARN] {len(still)} tickers still have gaps after retry "
                    f"(止损价/R0 可能偏差): "
                    + ", ".join(f"{t}{v}" for t, v in list(still.items())[:10]) + "\n")
            DATA_GAPS.update(still)

    have = sum(1 for s in stocks if s.get("rows"))
    if have == 0 and not use_seed:
        sys.stderr.write("[keep] no data fetched this run; existing files left unchanged\n")
        return

    # 倒退保护：必须在写任何文件之前做（要读的正是上一次的 index.json 和 stocks/*.json）
    kept_old, kept_bench = ([], []) if use_seed else keep_newer_existing(stocks, market)
    if kept_old or kept_bench:
        sys.stderr.write(
            f"[guard] 本次抓到的数据比已有的旧，沿用旧数据：{len(kept_old)} 只股票、"
            f"{len(kept_bench)} 个对标\n")

    os.makedirs(STOCK_DIR, exist_ok=True)
    gen = datetime.now(timezone.utc).isoformat(timespec="seconds")
    src = "seed" if use_seed else "yahoo/stooq"

    # earnings calendar for the warning window (skipped in offline seed mode)
    earn = {} if use_seed else fetch_earnings_window()

    # 1) small index.json — meta + summary for every stock (NO history rows)
    index = {
        "generated_at": gen, "source": src, "market": rnd(market),
        "stocks": [{
            "ticker": s["ticker"], "name": s["name"], "exchange": s["exchange"],
            "benchmark": s.get("benchmark", ""), "major": s.get("major", ""),
            "sub": s.get("sub", ""), "risk": s.get("risk"), "breakout": s.get("breakout"),
            "file": safe_name(s["ticker"]) if s.get("rows") else None,
            "earn": earn.get(s["ticker"].upper()),
            "summary": rnd(s.get("summary", {})),
        } for s in stocks],
    }
    json.dump(index, open(INDEX_OUT, "w", encoding="utf-8"),
              ensure_ascii=False, separators=(",", ":"))

    # 1b) permanent daily signal archive (survives beyond the 290-day rolling window)
    append_history_log(stocks)

    # 2) one compact file per stock — just the history rows (lazy-loaded on demand)
    keep = set()
    for s in stocks:
        if not s.get("rows"):
            continue
        fn = safe_name(s["ticker"]); keep.add(fn + ".json")
        json.dump({"ticker": s["ticker"], "rows": rnd(s["rows"])},
                  open(os.path.join(STOCK_DIR, fn + ".json"), "w", encoding="utf-8"),
                  ensure_ascii=False, separators=(",", ":"))
    # prune stale per-stock files (tickers removed from config)
    for f in os.listdir(STOCK_DIR):
        if f.endswith(".json") and f not in keep:
            try: os.remove(os.path.join(STOCK_DIR, f))
            except OSError: pass
    # drop the old monolithic file if present
    if os.path.exists(OUT):
        try: os.remove(OUT)
        except OSError: pass

    enter = sum(1 for s in stocks if s.get("summary", {}).get("signal") == "Enter")
    print(f"wrote {INDEX_OUT} + {len(keep)} stock files: "
          f"{have}/{len(stocks)} with data, {enter} ENTER, source={src}")

    if kept_old or kept_bench:
        print(f"!! GUARD: 数据源返回的数据比已有的旧，已沿用旧数据未覆盖 -> "
              f"{len(kept_old)} 只股票, 对标 {', '.join(kept_bench) or '无'}; 例: "
              + ", ".join(kept_old[:8]))
    else:
        print("guard: none (无倒退)")

    # 对标健康度汇总：放在最后一行，Actions 日志里最显眼
    if DATA_GAPS:
        print(f"!! DATA GAPS: {len(DATA_GAPS)} tickers incomplete after retry "
              f"-> {', '.join(sorted(DATA_GAPS))}")
    else:
        print("data gaps: none")

    print(f"benchmarks: {len(benches)} total, "
          f"{len(benches) - len(bench_dead)} ok, {len(bench_dead)} dead, {len(bench_stale)} stale")
    if bench_dead:
        affected = sum(bench_users.get(b, 0) for b in bench_dead)
        print(f"!! DEAD BENCHMARKS: {', '.join(bench_dead)} "
              f"-> {affected} 只股票信号失效（全部 Bad Market）")


if __name__ == "__main__":
    main()
