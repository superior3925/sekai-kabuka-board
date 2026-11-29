"""世界の株価ボード: data.json を更新する（GitHub Actions から1時間ごとに実行）

- 市場銘柄: Yahoo Finance の日足から 現在値 / 年初来リターン / 最高値(終値ベース) / 最高値からの乖離
- 投信: マネックス証券・みんかぶの基準価額、楽天証券の設定来高値、Yahoo Finance の日足（取れれば）
"""
import csv, io, json, re, html, unicodedata, urllib.request, urllib.parse, datetime, time, traceback

JST = datetime.timezone(datetime.timedelta(hours=9))
NOW = datetime.datetime.now(JST)
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36"

MARKETS = {
    "ACWI":   ["ACWI"],
    "SPX":    ["^GSPC"],
    "NDX":    ["^NDX"],
    "QLD":    ["QLD"],
    "TQQQ":   ["TQQQ"],
    "N225":   ["^N225"],
    "GOLD":   ["GC=F"],
    "WTI":    ["CL=F"],
    "BTC":    ["BTC-USD"],
    "USDJPY": ["JPY=X"],
    "EURJPY": ["EURJPY=X"],
    "VIX":    ["^VIX"],
}

# 個別株（キー: Yahooシンボル）。ipo: 今年上場した銘柄の公開価格（上場来の計算用）
STOCKS = {
    "NVDA": "NVDA", "AVGO": "AVGO", "AMD": "AMD", "INTC": "INTC",
    "MSFT": "MSFT", "PLTR": "PLTR", "ANT": "ANT",
    "GOOGL": "GOOGL", "META": "META", "AMZN": "AMZN", "NFLX": "NFLX",
    "AAPL": "AAPL", "TSLA": "TSLA", "SPCX": "SPCX",
    "6857": "6857.T", "285A": "285A.T", "6758": "6758.T", "6701": "6701.T",
    "4755": "4755.T", "7203": "7203.T", "9983": "9983.T", "4661": "4661.T",
    "TSM": "TSM", "005930": "005930.KS", "ASML": "ASML",
}
IPO = {"ANT": [83.0, "2026/11/19"], "SPCX": [135.0, "2026/06/12"]}

WINDOW = {"USDJPY": 365, "EURJPY": 365, "VIX": 365}   # 為替・VIXは直近1年の高値

# TOPIX は Yahoo に指数がないため別途取得（2025年末・最高値は公表値）
TOPIX_SEED = {"ybase": [3408.97, "2025/12/30"], "ath": [4183.56, "2026/10/06"]}

FUNDS = {
    "0331418A": {"name": "eMAXIS Slim 全世界株式(オール・カントリー)", "isin": "JP90C000H1T1", "src": ["minkabu"],
                 "seed_ath": [39019, "2026/08/14"], "seed_ybase": [33365, "2025/12/30"]},
    "03311187": {"name": "eMAXIS Slim 米国株式(S&P500)", "isin": "JP90C000GKC6", "src": ["minkabu"],
                 "seed_ath": [45727, "2026/08/14"], "seed_ybase": [39535, "2025/12/30"]},
    "9I314241": {"name": "楽天・プラス・NASDAQ-100インデックス・ファンド", "isin": "JP90C000QF22", "src": ["minkabu"],
                 "seed_ath": [19877, "2026/10/07"], "seed_ybase": [16017, "2025/12/30"]},
    "AY311247": {"name": "auAMレバレッジNASDAQ100為替ヘッジ無し", "isin": "JP90C000QZ77", "src": ["minkabu"],
                 "seed_ath": [22784, "2026/10/07"], "seed_ybase": [16087, "2025/12/30"]},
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
    series, price, pdate, _ = yahoo_meta(sym)
    return series, price, pdate


def yahoo_meta(sym):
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
        if fixed[i - 1][1] <= 0 or fixed[i][1] <= 0:
            continue   # マイナス価格（2020/4/20のWTIなど）は分割と無関係なので飛ばす
        r = fixed[i - 1][1] / fixed[i][1]
        if r >= 3 or r <= 1 / 3:
            k = round(r) if r >= 3 else 1 / round(1 / r)
            fixed = [(d, c / k) for d, c in fixed[:i]] + fixed[i:]
            print(f"  jump-adjusted {sym} at {fixed[i][0]} factor {k}")
    series = fixed
    price = meta.get("regularMarketPrice") or series[-1][1]
    ptime = meta.get("regularMarketTime")
    pdate = (datetime.datetime.fromtimestamp(ptime, datetime.timezone.utc) + off).date() if ptime else series[-1][0]
    return series, float(price), pdate, meta


def stats(series, price, pdate, window_days=None):
    pts = list(series)
    if window_days:
        start = pdate - datetime.timedelta(days=window_days)
        pts = [p for p in pts if p[0] >= start or p[0].year < pdate.year]
    if not pts or pts[-1][0] < pdate:
        pts.append((pdate, price))
    year = pdate.year
    prev = [p for p in pts if p[0].year < year]
    base = prev[-1] if prev else None
    ath_pts = [p for p in pts if not window_days or p[0] >= pdate - datetime.timedelta(days=window_days)]
    ath = max(ath_pts, key=lambda p: p[1])
    if price > ath[1]:
        ath = (pdate, price)
    return {
        "price": price, "asof": ymd(pdate),
        "ytd": r4(price / base[1] - 1) if base else None,
        "ybase": base[1] if base else None, "ybaseDate": ymd(base[0]) if base else None,
        "ath": ath[1], "athDate": ymd(ath[0]),
        "dd": r4(price / ath[1] - 1),
    }


def chart(series, price, pdate, days=365):
    """カードの1年チャート用: 直近1年の終値（有効数字5桁）"""
    pts = [(d, c) for d, c in series if d > pdate - datetime.timedelta(days=days) and d < pdate]
    pts.append((pdate, price))
    if len(pts) < 2:
        return None
    return {"from": ymd(pts[0][0]), "to": ymd(pts[-1][0]),
            "c": [float(f"{c:.5g}") for _, c in pts]}


# ---------- 投信 ----------
def toushin(isin, code):
    """投信総合検索ライブラリーの基準価額CSV（設定来の全日足）"""
    t = get(f"https://toushin-lib.fwg.ne.jp/FdsWeb/FDST030000/csv-file-download?isinCd={isin}&associFundCd={code}")
    out = []
    for y, mo, d, v in re.findall(r"(\d{4})年(\d{2})月(\d{2})日,(\d+)", t):
        out.append((datetime.date(int(y), int(mo), int(d)), float(v)))
    if len(out) < 20:
        raise ValueError("toushin-lib: too few rows")
    return sorted(out)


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


def topix_stooq():
    t = get("https://stooq.com/q/d/l/?s=%5Etpx&i=d")
    rows = [l.split(",") for l in t.strip().splitlines()[1:]]
    series = [(datetime.datetime.strptime(r[0], "%Y-%m-%d").date(), float(r[4])) for r in rows if len(r) >= 5 and r[4] not in ("", "null")]
    if len(series) < 200:
        raise ValueError("stooq: too few rows: " + t[:120])
    return series, series[-1][1], series[-1][0]


def topix_kabutan():
    """株探の日足（直近約30営業日）: 日付 始値 高値 安値 終値 前日比"""
    t = text_of(get("https://kabutan.jp/stock/kabuka?code=0010&ashi=day"))
    rows = re.findall(r"(\d{2})/(\d{2})/(\d{2}) [\d,.]+ [\d,.]+ [\d,.]+ ([\d,.]+) [+-]?[\d,.]+", t)
    series = sorted({datetime.date(2000 + int(y), int(m), int(d)): num(c) for y, m, d, c in rows}.items())
    if len(series) < 5:
        raise ValueError("kabutan: too few rows")
    return series[-1][1], series[-1][0], series


def topix_yahoojp():
    t = text_of(get("https://finance.yahoo.co.jp/quote/998405.T"))
    m = re.search(r"998405\.T ポートフォリオに追加 ([\d,.]+) 前日比 [+-]?[\d,.]+ \( ?[+-]?[\d.]+ ?% ?\) \S+ (\d{1,2})/(\d{1,2})", t)
    if not m:
        raise ValueError("yahoo.co.jp: price not found")
    mo, d = int(m[2]), int(m[3])
    y = NOW.year if (mo, d) <= (NOW.month, NOW.day) else NOW.year - 1
    return num(m[1]), datetime.date(y, mo, d), []


def topix(prev):
    """実際のTOPIX指数で 年初来/最高値/乖離 を計算"""
    seed_y = (TOPIX_SEED["ybase"][0], parse_date(TOPIX_SEED["ybase"][1]))
    seed_a = (TOPIX_SEED["ath"][0], parse_date(TOPIX_SEED["ath"][1]))
    try:
        series, price, pdate = topix_stooq()
        s = stats(series, price, pdate)
        if seed_a[0] > s["ath"]:
            s["ath"], s["athDate"] = seed_a[0], ymd(seed_a[1]); s["dd"] = r4(price / seed_a[0] - 1)
        s["symbol"] = "TOPIX(stooq)"
        return s
    except Exception as e:
        print(f"[market] TOPIX stooq: ERROR {e}")
    price = None
    recent = []
    for name, fn in (("kabutan", topix_kabutan), ("yahoo.co.jp", topix_yahoojp)):
        try:
            price, pdate, recent = fn()
            src = f"TOPIX({name})"
            break
        except Exception as e:
            print(f"[market] TOPIX {name}: ERROR {e}")
    if price is None:
        # 最後の手段: TOPIX連動ETF(1306)の値動きから推計
        series, p1306, pdate = yahoo("1306.T")
        same_day = [c for d, c in series if d == seed_a[1]]
        ratio = seed_a[0] / same_day[0]   # 2026/10/06 の TOPIX終値 ÷ 1306終値
        price, src = p1306 * ratio, "TOPIX(1306推計)"
    cands = [seed_a, (price, pdate)] + [(c, d) for d, c in recent]
    if prev.get("ath") and prev.get("athDate"):
        cands.append((prev["ath"], parse_date(prev["athDate"])))
    athv, athd = max(cands, key=lambda c: c[0])
    prev_year = [(c, d) for d, c in recent if d.year == pdate.year - 1]
    yb = seed_y if seed_y[1].year == pdate.year - 1 else prev_year[-1] if prev_year else (
        (prev["lastPrice"], parse_date(prev["lastDate"])) if prev.get("lastDate") and parse_date(prev["lastDate"]).year == pdate.year - 1 else None)
    return {"price": round(price, 2), "asof": ymd(pdate),
            "ytd": r4(price / yb[0] - 1) if yb else None, "ybase": yb[0] if yb else None, "ybaseDate": ymd(yb[1]) if yb else None,
            "ath": athv, "athDate": ymd(athd), "dd": r4(price / athv - 1), "symbol": src,
            "lastPrice": round(price, 2), "lastDate": ymd(pdate)}


def parse_date(s):
    return datetime.datetime.strptime(s, "%Y/%m/%d").date()


# ---------- 時価総額ランキング（1日1回: ranking.json） ----------
# 日本語名（なければ英語名のまま表示）
JA_NAMES = {
    "Apple": "アップル", "Microsoft": "マイクロソフト", "NVIDIA": "エヌビディア", "Alphabet (Google)": "アルファベット(グーグル)",
    "Amazon": "アマゾン", "TSMC": "TSMC", "SpaceX": "スペースX", "Saudi Aramco": "サウジアラムコ",
    "Meta Platforms (Facebook)": "メタ", "Tesla": "テスラ", "Broadcom": "ブロードコム", "Eli Lilly": "イーライリリー",
    "Berkshire Hathaway": "バークシャー・ハサウェイ", "Anthropic": "アンソロピック", "Walmart": "ウォルマート",
    "Samsung": "サムスン電子", "JPMorgan Chase": "JPモルガン・チェース", "Visa": "ビザ", "Micron Technology": "マイクロン",
    "AMD": "AMD", "Oracle": "オラクル", "Tencent": "テンセント", "Netflix": "ネットフリックス", "Palantir": "パランティア",
    "Mastercard": "マスターカード", "Exxon Mobil": "エクソンモービル", "Johnson & Johnson": "ジョンソン・エンド・ジョンソン",
    "SK Hynix": "SKハイニックス", "ASML": "ASML", "Costco": "コストコ", "OpenAI": "オープンAI",
    "Toyota": "トヨタ自動車", "Mitsubishi UFJ Financial": "三菱UFJフィナンシャル・グループ", "Fast Retailing": "ファーストリテイリング",
    "Sony": "ソニーグループ", "Sumitomo Mitsui Financial Group": "三井住友フィナンシャルグループ", "Recruit": "リクルートHD",
    "Hitachi": "日立製作所", "Advantest": "アドバンテスト", "Mitsubishi Corporation": "三菱商事", "Tokyo Electron": "東京エレクトロン",
    "Mizuho Financial Group": "みずほフィナンシャルグループ", "Keyence": "キーエンス", "SoftBank Group Corp.": "ソフトバンクグループ",
    "Tokio Marine": "東京海上HD", "Nintendo": "任天堂", "Mitsui & Co.": "三井物産", "ITOCHU": "伊藤忠商事", "KDDI": "KDDI",
    "Nippon Telegraph & Telephone": "NTT", "Chugai Pharmaceutical": "中外製薬", "Daiichi Sankyō": "第一三共",
    "Shin-Etsu Chemical": "信越化学工業", "Honda": "本田技研工業", "Mitsubishi Heavy Industries": "三菱重工業",
    "Kioxia": "キオクシア", "SoftBank Corp.": "ソフトバンク", "Takeda Pharmaceutical": "武田薬品工業",
    "Seven & i Holdings": "セブン&アイHD", "Fujitsu": "富士通", "NEC": "NEC", "Oriental Land": "オリエンタルランド",
    "Hoya": "HOYA", "Murata Manufacturing": "村田製作所", "Denso": "デンソー", "Japan Tobacco": "日本たばこ産業",
    "Sumitomo Mitsui Trust": "三井住友トラスト", "Mitsubishi Electric": "三菱電機", "Marubeni": "丸紅",
}
# 米国ADRのシンボル → 東証コード
JP_CODES = {"TM": "7203", "MUFG": "8306", "SONY": "6758", "SMFG": "8316", "MFG": "8411", "HMC": "7267", "TAK": "4502", "NTTYY": "9432"}
COUNTRY_JA = {"United States": "米国", "Japan": "日本", "Taiwan": "台湾", "Saudi Arabia": "サウジアラビア", "South Korea": "韓国",
              "China": "中国", "Netherlands": "オランダ", "Germany": "ドイツ", "France": "フランス", "Switzerland": "スイス",
              "United Kingdom": "英国", "Denmark": "デンマーク", "India": "インド", "Canada": "カナダ", "Hong Kong": "香港"}


def market_caps():
    """companiesmarketcap.com の全上場企業CSV（時価総額順）"""
    t = get("https://companiesmarketcap.com/?download=csv")
    rows = []
    for r in csv.DictReader(io.StringIO(t)):
        try:
            rows.append({"rank": int(r["Rank"]), "name": r["Name"], "symbol": r["Symbol"],
                         "cap": float(r["marketcap"]), "price": float(r["price (USD)"]), "country": r["country"]})
        except (KeyError, ValueError):
            continue
    rows.sort(key=lambda x: x["rank"])
    if len(rows) < 1000 or rows[0]["rank"] != 1:
        raise ValueError(f"marketcap: unexpected csv ({len(rows)} rows)")
    return rows


def ranking():
    """1日1回（日本時間7時以降の最初の実行）だけ更新。前日の順位も残して順位の上下を出す"""
    try:
        with open("ranking.json", encoding="utf-8") as f:
            old = json.load(f)
    except Exception:
        old = {}
    today = ymd(NOW.date())
    if old.get("date") == today or NOW.hour < 7:
        print(f"[rank] skip (date={old.get('date')})")
        return
    rows = market_caps()
    prev = {x["name"]: x["rank"] for x in old.get("world", []) + old.get("japan", [])}

    def rec(x):
        sym = x["symbol"]
        code = JP_CODES.get(sym) or (sym[:-2] if sym.endswith(".T") else None) if x["country"] == "Japan" else None
        return {"rank": x["rank"], "name": x["name"], "ja": JA_NAMES.get(x["name"], x["name"]),
                "symbol": sym, "code": code, "country": COUNTRY_JA.get(x["country"], x["country"]),
                "cap": round(x["cap"]), "price": x["price"], "prevRank": prev.get(x["name"])}

    out = {"date": today, "updated": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
           "source": "companiesmarketcap.com", "total": len(rows),
           "world": [rec(x) for x in rows[:10]],
           "japan": [rec(x) for x in rows if x["country"] == "Japan"][:10]}
    with open("ranking.json", "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
        f.write("\n")
    print(f"[rank] updated: world #1 {out['world'][0]['name']}, japan #1 {out['japan'][0]['name']} (global {out['japan'][0]['rank']})")


def main():
    try:
        ranking()
    except Exception as e:
        print(f"[rank] ERROR {e}")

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
                series, price, pdate, meta = yahoo_meta(sym)
                s = stats(series, price, pdate, window_days=WINDOW.get(key))
                s["chart"] = chart(series, price, pdate)
                if WINDOW.get(key):
                    s["window"] = WINDOW[key]
                s["symbol"] = sym
                # 前日比と取得時刻（VIXなどTradingViewで表示できない銘柄のカードで使う）
                prevs = [c for d, c in series if d < pdate]
                if prevs:
                    s["change"] = round(price - prevs[-1], 4)
                    s["pct"] = r4(price / prevs[-1] - 1)
                if meta.get("regularMarketTime"):
                    s["time"] = (datetime.datetime.fromtimestamp(meta["regularMarketTime"], datetime.timezone.utc)
                                 .strftime("%Y-%m-%dT%H:%M:%SZ"))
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

    # TOPIX
    try:
        tp = topix(old.get("markets", {}).get("TOPIX", {}))
        out["markets"]["TOPIX"] = tp
        print(f"[market] TOPIX: {tp}")
        # チャート: TOPIX連動ETF(1306)の日足を、最新のTOPIXに合わせて倍率換算（形は指数とほぼ同じ）
        try:
            s1306, p1306, _ = yahoo("1306.T")
            k = tp["price"] / p1306
            tp["chart"] = chart([(d, c * k) for d, c in s1306], tp["price"], parse_date(tp["asof"]))
        except Exception as e:
            print(f"[market] TOPIX chart: ERROR {e}")
    except Exception as e:
        print(f"[market] TOPIX: ERROR {e}")
        out["markets"]["TOPIX"] = old.get("markets", {}).get("TOPIX", {})

    # 個別株
    out["stocks"] = {}
    for key, sym in STOCKS.items():
        try:
            series, price, pdate, meta = yahoo_meta(sym)
            st = stats(series, price, pdate)
            st["chart"] = chart(series, price, pdate)
            prevs =[c for d, c in series if d < pdate]
            prev = prevs[-1] if prevs else None
            st.update({
                "symbol": sym, "currency": meta.get("currency"),
                "change": round(price - prev, 4) if prev else None,
                "pct": r4(price / prev - 1) if prev else None,
                "time": (datetime.datetime.fromtimestamp(meta["regularMarketTime"], datetime.timezone.utc)
                         .strftime("%Y-%m-%dT%H:%M:%SZ") if meta.get("regularMarketTime") else None),
            })
            if key in IPO:
                ipo_p, ipo_d = IPO[key]
                st["listed"] = ipo_d
                st["sinceIpo"] = r4(price / ipo_p - 1)
                if parse_date(ipo_d).year == pdate.year:
                    st["ytd"] = None   # 今年上場のため年初来はなし（上場来を表示）
            out["stocks"][key] = st
            print(f"[stock] {key} {sym}: price={price} ytd={st['ytd']} ath={st['ath']} {st['athDate']}")
        except Exception as e:
            print(f"[stock] {key} {sym}: ERROR {e}")
            out["stocks"][key] = old.get("stocks", {}).get(key, {})
        time.sleep(0.5)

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
        # 設定来の日足（投信総合検索ライブラリー）: 最高値・年初来の基準・チャートに使う
        hist = []
        if info.get("isin"):
            try:
                hist = toushin(info["isin"], code)
                print(f"[fund] {code} toushin-lib: {len(hist)} rows, last {hist[-1]}")
                hmax = max(hist, key=lambda p: (p[1], -p[0].toordinal()))
                cands.append((hmax[1], hmax[0]))
            except Exception as e:
                print(f"[fund] {code} toushin-lib: ERROR {e}")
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
        if hist:
            rec["chart"] = chart(hist, nav, date)
        elif prev.get("chart"):
            # 日足が取れないときは前回のチャートに今回の値を足す
            c = dict(prev["chart"])
            if c.get("to") != ymd(date):
                c["c"] = (c["c"] + [nav])[-260:]
                c["to"] = ymd(date)
            rec["chart"] = c
        for k in ("nav", "change", "ath", "ybase", "lastNav"):
            if isinstance(rec[k], float) and rec[k].is_integer():
                rec[k] = int(rec[k])
        out["funds"][code] = rec
        print(f"[fund] {code}: {rec}")

    text = json.dumps(out, ensure_ascii=False, indent=1)
    # チャートの数値配列は1行にまとめる（ファイルの行数を抑える）
    text = re.sub(r"\[\s*([-\d.eE,\s]+?)\s*\]", lambda m: "[" + "".join(m[1].split()) + "]", text)
    with open("data.json", "w", encoding="utf-8") as f:
        f.write(text + "\n")


if __name__ == "__main__":
    main()
