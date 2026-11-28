"""世界の株価ボード: data.json を更新する（GitHub Actions から1時間ごとに実行）

- 市場銘柄: Yahoo Finance の日足から 現在値 / 年初来リターン / 最高値(終値ベース) / 最高値からの乖離
- 投信: マネックス証券・みんかぶの基準価額、楽天証券の設定来高値、Yahoo Finance の日足（取れれば）
"""
import json, re, html, unicodedata, urllib.request, urllib.parse, datetime, time, traceback

JST = datetime.timezone(datetime.timedelta(hours=9))
NOW = datetime.datetime.now(JST)
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36"

MARKETS = {
    "ACWI":   ["ACWI"],
    "SPX":    ["^GSPC"],
    "NDX":    ["^NDX"],
    "QLD":    ["QLD"],
    "TQQQ":   ["TQQQ"],
    "TOPIX":  ["1306.T"],   # Yahoo に TOPIX 指数がないため TOPIX連動ETF(1306)で代用
    "N225":   ["^N225"],
    "GOLD":   ["GC=F"],
    "WTI":    ["CL=F"],
    "BTC":    ["BTC-USD"],
    "USDJPY": ["JPY=X"],
    "EURJPY": ["EURJPY=X"],
}

FUNDS = {
    "0331418A": {"name": "eMAXIS Slim 全世界株式(オール・カントリー)", "isin": "JP90C000H1T1", "src": ["minkabu"],
                 "seed_ath": [39019, "2026/08/14"], "seed_ybase": None},
    "03311187": {"name": "eMAXIS Slim 米国株式(S&P500)", "isin": "JP90C000GKC6", "src": ["minkabu"],
                 "seed_ath": [45727, "2026/08/14"], "seed_ybase": None},
    "9I314241": {"name": "楽天・プラス・NASDAQ-100インデックス・ファンド", "isin": "JP90C000QF22", "src": ["minkabu"],
                 "seed_ath": [19877, "2026/10/07"], "seed_ybase": None},
    "AY311247": {"name": "auAMレバレッジNASDAQ100為替ヘッジ無し", "isin": None, "src": ["minkabu"],
                 "seed_ath": [22784, "2026/10/07"], "seed_ybase": None},
}


def get(url, tries=2):
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "ja,en;q=0.8"})
            with urllib.request.urlopen(req, timeout=30) as r:
                raw = r.read()
            for enc in ("utf-8", "cp932", "euc_jp"):
                try:
                    return raw.decode(enc)
                except UnicodeDecodeError:
                    pass
            return raw.decode("utf-8", "ignore")
        except Exception as e:
            last = e
            time.sleep(2)
    raise last


def text_of(doc):
    doc = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", doc)
    doc = re.sub(r"<[^>]+>", " ", doc)
    doc = unicodedata.normalize("NFKC", html.unescape(doc))
    doc = doc.replace("−", "-").replace("‐", "-")
    return re.sub(r"\s+", " ", doc)


num = lambda s: float(s.replace(",", ""))
ymd = lambda d: d.strftime("%Y/%m/%d")
r4 = lambda x: None if x is None else round(x, 6)


# ---------- Yahoo Finance 日足 ----------
def yahoo(sym):
    url = ("https://query2.finance.yahoo.com/v8/finance/chart/" + urllib.parse.quote(sym)
           + f"?period1=0&period2={int(time.time())}&interval=1d&includePrePost=false&events=div%2Csplit")
    j = json.loads(get(url))
    res = j["chart"]["result"][0]
    meta = res["meta"]
    off = datetime.timedelta(seconds=meta.get("gmtoffset", 0))
    ts = res.get("timestamp") or []
    closes = res["indicators"]["quote"][0].get("close") or []
    series = [((datetime.datetime.fromtimestamp(t, datetime.timezone.utc) + off).date(), c)
              for t, c in zip(ts, closes) if c is not None]
    if not series:
        raise ValueError("no data")
    # 株式分割の調整（Yahoo側で未調整の場合のみ：分割日前後で値が分割比率ぶん飛んでいたら過去分を割り戻す）
    splits = (res.get("events") or {}).get("splits") or {}
    for sp in sorted(splits.values(), key=lambda x: x["date"]):
        ratio = sp["numerator"] / sp["denominator"]
        if ratio <= 0 or abs(ratio - 1) < 1e-9:
            continue
        sd = (datetime.datetime.fromtimestamp(sp["date"], datetime.timezone.utc) + off).date()
        before = [c for d, c in series if d < sd]
        after = [c for d, c in series if d >= sd]
        if not before or not after:
            continue
        jump = before[-1] / after[0]
        if abs(jump / ratio - 1) < 0.25:
            series = [(d, c / ratio if d < sd else c) for d, c in series]
            print(f"  split-adjusted {sym} {sd} ratio {ratio}")
    # 念のため: 1日で3倍以上/3分の1以下の飛びは未調整の分割とみなして過去分を割り戻す
    fixed = list(series)
    for i in range(len(fixed) - 1, 0, -1):
        r = fixed[i - 1][1] / fixed[i][1]
        if r >= 3 or r <= 1 / 3:
            k = round(r) if r >= 3 else 1 / round(1 / r)
            fixed = [(d, c / k) for d, c in fixed[:i]] + fixed[i:]
            print(f"  jump-adjusted {sym} at {fixed[i][0]} factor {k}")
    series = fixed
    price = meta.get("regularMarketPrice") or series[-1][1]
    ptime = meta.get("regularMarketTime")
    pdate = (datetime.datetime.fromtimestamp(ptime, datetime.timezone.utc) + off).date() if ptime else series[-1][0]
    return series, float(price), pdate


def stats(series, price, pdate):
    pts = list(series)
    if not pts or pts[-1][0] < pdate:
        pts.append((pdate, price))
    year = pdate.year
    prev = [p for p in pts if p[0].year < year]
    base = prev[-1] if prev else None
    ath = max(pts, key=lambda p: p[1])
    if price > ath[1]:
        ath = (pdate, price)
    return {
        "price": price, "asof": ymd(pdate),
        "ytd": r4(price / base[1] - 1) if base else None,
        "ybase": base[1] if base else None, "ybaseDate": ymd(base[0]) if base else None,
        "ath": ath[1], "athDate": ymd(ath[0]),
        "dd": r4(price / ath[1] - 1),
    }


# ---------- 投信 ----------
def monex(code):
    t = text_of(get(f"https://fund.monex.co.jp/detail/{code}"))
    m = re.search(r"基準価額 ?([\d,]+) ?円? ?\( ?基準日 ?: ?(\d{4})年(\d{1,2})月(\d{1,2})日 ?\) ?(?:前日比 ?:? ?)?([+-]?[\d,]+) ?円? ?\( ?([+-]?[\d.]+) ?%", t)
    if not m:
        i = t.find("基準日")
        raise ValueError("monex: pattern not found: " + t[max(0, i - 120):i + 160])
    return num(m[1]), num(m[5]), float(m[6]), datetime.date(int(m[2]), int(m[3]), int(m[4]))


def monex_list(code):
    """直近3か月の日足（最高値の補完用）"""
    t = text_of(get(f"https://fund.monex.co.jp/detail/{code}?type=list"))
    out = []
    for y, mo, d, v in re.findall(r"(\d{4})年(\d{2})月(\d{2})日 ([\d,]+) [+-]?[\d,]+ [+-]?[\d.]+%", t):
        out.append((datetime.date(int(y), int(mo), int(d)), num(v)))
    return out


def minkabu(code):
    t = text_of(get(f"https://itf.minkabu.jp/fund/{code}"))
    m = re.search(r"基準価額 ?\( ?(\d{1,2})/(\d{1,2}) ?\) ?([\d,]+) ?円 ?([+-]?[\d,]+) ?\( ?([+-]?[\d.]+) ?%", t)
    if not m:
        i = t.find("基準価額")
        raise ValueError("minkabu: pattern not found: " + t[max(0, i - 60):i + 200])
    mo, d = int(m[1]), int(m[2])
    y = NOW.year if (mo, d) <= (NOW.month, NOW.day) else NOW.year - 1
    return num(m[3]), num(m[4]), float(m[5]), datetime.date(y, mo, d)


def rakuten_ath(isin):
    t = text_of(get(f"https://www.rakuten-sec.co.jp/web/fund/detail/?ID={isin}"))
    m = re.search(r"設定来高値 ?([\d,]+) ?円 ?\( ?(\d{4})\.(\d{2})\.(\d{2}) ?\)", t)
    if not m:
        raise ValueError("rakuten: 設定来高値 not found")
    return num(m[1]), datetime.date(int(m[2]), int(m[3]), int(m[4]))


def parse_date(s):
    return datetime.datetime.strptime(s, "%Y/%m/%d").date()


def main():
    try:
        with open("data.json", encoding="utf-8") as f:
            old = json.load(f)
    except Exception:
        old = {}
    out = {"updated": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
           "markets": {}, "funds": {}}

    # 市場銘柄
    for key, syms in MARKETS.items():
        done = False
        for sym in syms:
            try:
                s = stats(*yahoo(sym))
                s["symbol"] = sym
                if key == "TOPIX":
                    s["proxy"] = "1306"
                out["markets"][key] = s
                print(f"[market] {key} {sym}: {s}")
                done = True
                break
            except Exception as e:
                print(f"[market] {key} {sym}: ERROR {e}")
        if not done:
            prev = old.get("markets", {}).get(key)
            out["markets"][key] = prev or {}
            print(f"[market] {key}: keep previous")
        time.sleep(1)

    # 投信
    for code, info in FUNDS.items():
        prev = old.get("funds", {}).get(code, {})
        best = None
        for src in info["src"]:
            try:
                nav, chg, pct, date = (monex if src == "monex" else minkabu)(code)
                if pct < 0 < chg:
                    chg = -chg
                cand = {"nav": nav, "change": chg, "pct": pct, "date": date, "source": src}
                print(f"[fund] {code} {src}: nav={nav} chg={chg} pct={pct} date={date}")
                if best is None or cand["date"] > best["date"]:
                    best = cand
            except Exception as e:
                print(f"[fund] {code} {src}: ERROR {e}")
        if best is None:
            out["funds"][code] = prev or {"name": info["name"], "nav": None}
            print(f"[fund] {code}: keep previous")
            continue
        if prev.get("date") and parse_date(prev["date"]) > best["date"]:
            out["funds"][code] = prev
            print(f"[fund] {code}: previous is newer, keep")
            continue

        nav, date = best["nav"], best["date"]
        # 最高値候補: 前回値, 初期値, 楽天証券の設定来高値, マネックス3か月日足, Yahoo日足, 今回値
        cands = [(nav, date)]
        if prev.get("ath"):
            cands.append((prev["ath"], parse_date(prev["athDate"])))
        sa = info.get("seed_ath")
        if sa:
            cands.append((sa[0], parse_date(sa[1])))
        if info.get("isin"):
            try:
                v, d = rakuten_ath(info["isin"]); cands.append((v, d)); print(f"[fund] {code} rakuten ath {v} {d}")
            except Exception as e:
                print(f"[fund] {code} rakuten: ERROR {e}")
        hist = []  # マネックスはGitHubからの接続を拒否、Yahooは国内投信の日足なし
        athv, athd = max(cands, key=lambda c: (c[0], -c[1].toordinal()))

        # 年初来の基準: 前年最終営業日の基準価額
        ybase = None
        prevyear = [(d, v) for d, v in hist if d.year < date.year]
        if prevyear:
            d, v = max(prevyear)
            ybase = (v, d)
        elif info.get("seed_ybase") and parse_date(info["seed_ybase"][1]).year == date.year - 1:
            ybase = (info["seed_ybase"][0], parse_date(info["seed_ybase"][1]))
        elif prev.get("ybase") and prev.get("ybaseDate") and parse_date(prev["ybaseDate"]).year == date.year - 1:
            ybase = (prev["ybase"], parse_date(prev["ybaseDate"]))
        elif prev.get("lastNavDate") and parse_date(prev["lastNavDate"]).year == date.year - 1:
            # 年をまたいだ最初の更新: 前回保存した前年最終の基準価額を使う
            ybase = (prev["lastNav"], parse_date(prev["lastNavDate"]))

        rec = {
            "name": info["name"], "nav": nav, "change": best["change"], "pct": best["pct"],
            "date": ymd(date), "source": best["source"],
            "ath": athv, "athDate": ymd(athd), "dd": r4(nav / athv - 1),
            "ytd": r4(nav / ybase[0] - 1) if ybase else None,
            "ybase": ybase[0] if ybase else None, "ybaseDate": ymd(ybase[1]) if ybase else None,
            "lastNav": nav, "lastNavDate": ymd(date),
        }
        for k in ("nav", "change", "ath", "ybase", "lastNav"):
            if isinstance(rec[k], float) and rec[k].is_integer():
                rec[k] = int(rec[k])
        out["funds"][code] = rec
        print(f"[fund] {code}: {rec}")

    with open("data.json", "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
        f.write("\n")


if __name__ == "__main__":
    main()
