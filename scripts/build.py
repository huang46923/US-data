"""美股資料：名單（標普500 + 那斯達克100 + 羅素3000＝羅素1000＋羅素2000）+ SEC 季財報 → data/universe.json、data/fundamentals.json、data/fundamentals_hist.json
股價不在這裡抓（Apps Script 直接抓 Yahoo 日線）。
環境變數 SEC_UA：SEC 要求的「名稱 + email」User-Agent，例如  GuGuJi Research name@example.com
"""
import csv, io, json, os, re, sys, threading, time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta

import requests

SEC_UA = os.environ.get("SEC_UA", "").strip()
WEB_UA = "Mozilla/5.0 (compatible; gugu-us-data)"
BROWSER_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"   # iShares 對非瀏覽器 UA 可能回網頁而不是 CSV
KEEP, HIST_KEEP = 40, 68     # 網頁用 40 季；回測用 68 季（約 2010 起，SEC XBRL 大約從 2009～2011 開始有）
OUT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")

# ---- 要抓的欄位：key -> (us-gaap 概念優先順序, 單位, 是否為「期間流量」) ----
METRICS = {
    "rev": (["RevenueFromContractWithCustomerExcludingAssessedTax", "Revenues",
             "RevenueFromContractWithCustomerIncludingAssessedTax", "SalesRevenueNet", "SalesRevenueGoodsNet",
             "RevenuesNetOfInterestExpense", "SalesRevenueServicesNet", "RealEstateRevenueNet", "OperatingLeasesIncomeStatementLeaseRevenue",
             "InterestAndDividendIncomeOperating", "PremiumsEarnedNet"], "USD"),
    "gp":  (["GrossProfit"], "USD"),
    "oi":  (["OperatingIncomeLoss", "IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest",
             "IncomeLossFromContinuingOperationsBeforeIncomeTaxesMinorityInterestAndIncomeLossFromEquityMethodInvestments"], "USD"),
    "ni":  (["NetIncomeLoss", "ProfitLoss", "NetIncomeLossAvailableToCommonStockholdersBasic", "IncomeLossFromContinuingOperations"], "USD"),
    "eps": (["EarningsPerShareDiluted"], "USD/shares"),
    "ocf": (["NetCashProvidedByUsedInOperatingActivities"], "USD"),
    "cap": (["PaymentsToAcquirePropertyPlantAndEquipment", "PaymentsToAcquireProductiveAssets"], "USD"),
    "da":  (["DepreciationDepletionAndAmortization", "DepreciationAndAmortization", "DepreciationAmortizationAndAccretionNet",
             "DepreciationAmortizationAndOther"], "USD"),   # 折舊＋攤銷合併列示的概念（EBITDA = 營業利益 + 折舊攤銷；現金流量表累計數，同樣用累計相減推單季）
    "dep": (["Depreciation"], "USD"),                                               # 有些公司把折舊、無形資產攤銷分開列 → 沒有合併概念的季度，用兩者相加
    "gw":  (["GoodwillImpairmentLoss", "GoodwillAndIntangibleAssetImpairment"], "USD"),   # 商譽（及無形資產）減損：一次性非現金費用，EBITDA 加回
    "tx":  (["IncomeTaxExpenseBenefit"], "USD"),                                    # 所得稅（算 ROIC 的稅率用）
    "pt":  (["IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest",
             "IncomeLossFromContinuingOperationsBeforeIncomeTaxesMinorityInterestAndIncomeLossFromEquityMethodInvestments"], "USD"),
    "amo": (["AmortizationOfIntangibleAssets", "AmortizationOfAcquiredIntangibleAssets"], "USD"),
}


def days(a, b):
    return (datetime.fromisoformat(b) - datetime.fromisoformat(a)).days


def quarterly(facts, concepts, unit):
    """回傳 {期末日: (數值, 申報日, 是否推算)}。
    1) 直接的單季（80~100 天）。
    2) 現金流量表等只報累計數：同一會計年度起點的 3/6/9/12 個月累計，相鄰相減得單季（Q2=6M-3M、Q3=9M-6M、Q4=FY-9M）。
    3) 還缺第4季時：全年 - 已有的前三個單季。
    第 4 季推算（旗標 1）；Q2/Q3 由累計推算者旗標 0（視為一般單季）。"""
    gaap = (facts.get("facts") or {}).get("us-gaap") or {}
    out = {}
    for name in concepts:                     # 概念依優先順序，前面的先佔位
        items = {}
        for x in (gaap.get(name, {}).get("units", {}).get(unit) or []):
            if not x.get("start") or not x.get("end"):
                continue
            k = (x["start"], x["end"])
            if k not in items or x["filed"] > items[k]["filed"]:
                items[k] = x                  # 同期間取申報日最新（含更正）
        direct, ytd = {}, {}
        for (st, en), x in items.items():
            d = days(st, en)
            if 80 <= d <= 100:
                direct[en] = x
            for m in (3, 6, 9, 12):
                if abs(d - m * 30.4375) <= 12:
                    ytd.setdefault(st, {})[m] = x
        cur = {e: (x["val"], x["filed"], False) for e, x in direct.items()}
        for st, g in ytd.items():             # 累計相減
            for m in (6, 9, 12):
                if g.get(m) and g.get(m - 3):
                    e = g[m]["end"]
                    if e not in cur:
                        cur[e] = (g[m]["val"] - g[m - 3]["val"], g[m]["filed"], m == 12)
        for st, g in ytd.items():             # 仍缺第4季：全年 - 前三個單季
            y = g.get(12)
            if y and y["end"] not in cur:
                parts = [x for x in direct.values() if x["start"] >= y["start"] and x["end"] < y["end"]]
                if len(parts) == 3:
                    cur[y["end"]] = (y["val"] - sum(p["val"] for p in parts), y["filed"], True)
        for e, v in cur.items():
            out.setdefault(e, v)
    return out


def instant(facts, concepts):
    """資產負債表（時點數）：回傳 {期末日: 數值}。概念依優先順序，同一期末日取申報日最新。"""
    gaap = (facts.get("facts") or {}).get("us-gaap") or {}
    out = {}
    for name in concepts:
        best = {}
        for x in (gaap.get(name, {}).get("units", {}).get("USD") or []):
            if x.get("start") or not x.get("end"):
                continue
            if x["end"] not in best or x["filed"] > best[x["end"]]["filed"]:
                best[x["end"]] = x
        for e, x in best.items():
            out.setdefault(e, x["val"])
    return out


def first_filed(facts):
    """每個期末日「第一次出現在財報」的申報日（回測用的公告日）。
    掃過全部 us-gaap 概念：同一季的數字之後會在下一年的 10-Q／10-K 當比較數重複出現，公司也可能改用新概念重報舊季，
    只看單一概念、或取最新申報日，都會把公告日往後推一年以上（舊版的錯誤）。"""
    gaap = (facts.get("facts") or {}).get("us-gaap") or {}
    ff = {}
    for c in gaap.values():
        for arr in (c.get("units") or {}).values():
            for x in arr:
                e, f = x.get("end"), x.get("filed")
                if e and f and f >= e and (e not in ff or f < ff[e]):
                    ff[e] = f
    return ff


def qlabel(end):
    """期末日 → 日曆季標籤（52/53 週會計年度期末日常落在月初，先往前推 10 天）。"""
    d = datetime.fromisoformat(end) - timedelta(days=10)
    return "%dQ%d" % (d.year, (d.month - 1) // 3 + 1)


def build_company(facts, keep=40):
    series = {k: quarterly(facts, c, u) for k, (c, u) in METRICS.items()}
    base = series["rev"]
    if not base:
        return None
    ends = sorted(base)[-keep:]
    ff = first_filed(facts)                            # 數值用最新申報（含更正），公告日用第一次申報
    o = {"e": ends, "ql": [qlabel(e) for e in ends], "fd": [min(ff.get(e, base[e][1]), base[e][1]) for e in ends],
         "d4": [1 if base[e][2] else 0 for e in ends]}
    da = dict(series.pop("da"))
    dep, amo = series.pop("dep"), series.pop("amo")
    for e in set(dep) | set(amo):                      # 該季沒有合併列示 → 折舊＋無形資產攤銷（有哪項加哪項）
        if e not in da:
            da[e] = ((dep[e][0] if e in dep else 0) + (amo[e][0] if e in amo else 0), None, 0)
    series["da"] = da
    for k, s in series.items():
        o[k] = [s[e][0] if e in s else None for e in ends]
    # 資產負債表：股東權益、有息負債、現金（算 ROE／ROIC 用）
    eq = instant(facts, ["StockholdersEquity", "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest"])
    ltd = instant(facts, ["LongTermDebt", "DebtAndCapitalLeaseObligations"])
    nc, cu = instant(facts, ["LongTermDebtNoncurrent"]), instant(facts, ["LongTermDebtCurrent", "DebtCurrent", "ShortTermBorrowings"])
    dbt = {e: ltd[e] if e in ltd else nc.get(e, 0) + cu.get(e, 0) for e in set(ltd) | set(nc) | set(cu)}
    cash = instant(facts, ["CashAndCashEquivalentsAtCarryingValue", "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents"])
    o["eq"], o["dbt"], o["cash"] = [eq.get(e) for e in ends], [dbt.get(e) for e in ends], [cash.get(e) for e in ends]
    return o


# ---------------- 名單 ----------------
def norm(t):
    return re.sub(r"[^A-Z0-9\-]", "", t.upper().replace(".", "-"))


def wiki_table(page, want):
    import pandas as pd
    r = requests.get("https://en.wikipedia.org/wiki/" + page, headers={"User-Agent": WEB_UA}, timeout=60)
    r.raise_for_status()
    best = []
    for t in pd.read_html(io.StringIO(r.text)):
        cols = {str(c): c for c in t.columns}
        for name, c in cols.items():
            if re.match(want, name, re.I):
                v = [norm(str(x)) for x in t[c].tolist() if re.match(r"^[A-Za-z][A-Za-z.\-]{0,5}$", str(x).strip())]
                if len(v) > len(best):
                    best = v
    return best


def nasdaq100():
    try:
        r = requests.get("https://api.nasdaq.com/api/quote/list-type/nasdaq100", headers={"User-Agent": WEB_UA, "Accept": "application/json"}, timeout=60)
        rows = r.json()["data"]["data"]["rows"]
        v = [norm(x["symbol"]) for x in rows]
        if len(v) >= 90:
            return v
    except Exception as e:
        print("Nasdaq API 失敗，改用維基百科：", e)
    return wiki_table("Nasdaq-100", r"^(Ticker|Symbol)")


ISHARES = {   # 羅素1000＋羅素2000＝羅素3000；用 iShares ETF 每日持股 CSV 取得成分股
    "r1000": ("https://www.ishares.com/us/products/239707/ishares-russell-1000-etf/1467271812596.ajax?fileType=csv&fileName=IWB_holdings&dataType=fund", 900),
    "r2000": ("https://www.ishares.com/us/products/239710/ishares-russell-2000-etf/1467271812596.ajax?fileType=csv&fileName=IWM_holdings&dataType=fund", 1800),
}


def russell(tag, prev):
    """抓不到或數量低於下限 → 沿用上一版 universe.json 裡標同一個 tag 的名單。"""
    url, need = ISHARES[tag]
    r = None
    try:
        r = requests.get(url, headers={"User-Agent": BROWSER_UA, "Accept": "text/csv,*/*"}, timeout=60)
        r.raise_for_status()
        lines = r.text.lstrip("\ufeff").splitlines()
        # 表頭前面有幾行基金說明；欄名可能帶引號（"Ticker","Name",…），比對前先去掉引號與 BOM
        h0 = next((i for i, L in enumerate(lines) if L.lstrip("\ufeff").replace('"', "").startswith("Ticker,")), None)
        if h0 is None:
            raise ValueError("找不到表頭 Ticker，回應開頭：" + r.text[:200].replace("\n", " | "))
        v = []
        for row in csv.DictReader(lines[h0:]):
            t, ac = (row.get("Ticker") or "").strip(), (row.get("Asset Class") or "").strip()
            if ac == "Equity" and re.match(r"^[A-Za-z][A-Za-z.\-]{0,5}$", t):
                v.append(norm(t))
        if len(v) >= need:
            return sorted(set(v))
        print("%s 只抓到 %d 檔，視為異常" % (tag, len(v)))
    except Exception as e:
        print("%s（iShares）抓取失敗：%s %s（HTTP %s）" % (tag, type(e).__name__, e, r.status_code if r is not None else "無回應"))
    old = [u["t"] for u in prev if tag in (u.get("idx") or [])]
    print("沿用上一版 %s 名單 %d 檔" % (tag, len(old)))
    return old


class Rate:
    """多執行緒共用的節流器：SEC 上限 10 次/秒，這裡抓 8 次/秒"""
    def __init__(self, per_sec):
        self.gap, self.next, self.lock = 1.0 / per_sec, 0.0, threading.Lock()

    def wait(self):
        with self.lock:
            now = time.time()
            t = max(now, self.next)
            self.next = t + self.gap
        time.sleep(max(0.0, t - now))


def main():
    if not SEC_UA or "@" not in SEC_UA:
        sys.exit("缺少環境變數 SEC_UA（需為「名稱 + email」）")
    os.makedirs(OUT, exist_ok=True)
    try:
        prev = json.load(open(os.path.join(OUT, "universe.json")))["list"]
    except Exception:
        prev = []
    sp = wiki_table("List_of_S%26P_500_companies", r"^(Symbol|Ticker)")
    nq = nasdaq100()
    r1, r2 = russell("r1000", prev), russell("r2000", prev)
    print("標普500 %d 檔、那斯達克100 %d 檔、羅素1000 %d 檔、羅素2000 %d 檔" % (len(sp), len(nq), len(r1), len(r2)))
    if len(sp) < 480 or len(nq) < 90:
        sys.exit("名單數量異常，停止（避免寫入殘缺資料）")
    big = set(sp) | set(nq)
    tickers = sorted(big | set(r1) | set(r2))

    h = {"User-Agent": SEC_UA, "Accept-Encoding": "gzip, deflate"}
    tk = requests.get("https://www.sec.gov/files/company_tickers.json", headers=h, timeout=60)
    tk.raise_for_status()
    cik = {norm(v["ticker"]): "%010d" % v["cik_str"] for v in tk.json().values()}
    title = {norm(v["ticker"]): v.get("title", "") for v in tk.json().values()}
    sets = (("sp500", set(sp)), ("nq100", set(nq)), ("r1000", set(r1)), ("r2000", set(r2)))
    uni = [{"t": t, "n": title.get(t, ""), "cik": cik.get(t), "idx": [i for i, L in sets if t in L]} for t in tickers]
    nocik = [u["t"] for u in uni if not u["cik"]]
    print("對得到 CIK：%d / %d；對不到：%s" % (len(uni) - len(nocik), len(uni), ",".join(nocik[:40])))

    funds, hist, fail, nodata = {}, {}, [], []
    rate, sess, done = Rate(8), requests.Session(), [0]
    sess.headers.update(h)

    def one(u):
        for attempt in range(4):
            try:
                rate.wait()
                r = sess.get("https://data.sec.gov/api/xbrl/companyfacts/CIK%s.json" % u["cik"], timeout=60)
                if r.status_code in (429, 403, 503):
                    time.sleep(2 + attempt * 3); continue
                if r.status_code == 404:
                    return "nodata", None                 # SEC 沒有 XBRL 財報（舊版這裡會默默漏掉）
                r.raise_for_status()
                c = build_company(r.json(), keep=HIST_KEEP)
                return ("ok", c) if c else ("nodata", None)
            except Exception:
                time.sleep(1 + attempt)
        return "fail", None

    todo = [u for u in uni if u["cik"]]
    with ThreadPoolExecutor(max_workers=6) as ex:
        for u, (st, c) in zip(todo, ex.map(one, todo)):
            if st == "ok":
                funds[u["t"]] = {k: v[-KEEP:] for k, v in c.items()}   # 每個欄位都是等長陣列，取最後 40 季
                if u["t"] in big:
                    hist[u["t"]] = c                     # 回測只用大型股（羅素2000 的 68 季會讓檔案太大）
            else:
                (nodata if st == "nodata" else fail).append(u["t"])
            done[0] += 1
            if done[0] % 200 == 0:
                print("進度 %d / %d" % (done[0], len(todo)))
    print("季財報完成 %d 檔；連線失敗 %d 檔：%s" % (len(funds), len(fail), ",".join(fail[:30])))
    print("找不到營收序列 %d 檔（外國公司用 IFRS 申報、尚無營收的生技股，或營收科目不在清單內）：%s" % (len(nodata), ",".join(nodata[:60])))
    if len(fail) > len(todo) * 0.1 or len(funds) < len(big) * 0.8:
        sys.exit("失敗比例太高，停止（不覆蓋舊資料）")

    stamp = date.today().isoformat()
    json.dump({"updated": stamp, "list": uni}, open(os.path.join(OUT, "universe.json"), "w"), separators=(",", ":"))
    json.dump({"updated": stamp, "q": funds}, open(os.path.join(OUT, "fundamentals.json"), "w"), separators=(",", ":"))
    json.dump({"updated": stamp, "q": hist}, open(os.path.join(OUT, "fundamentals_hist.json"), "w"), separators=(",", ":"))   # 只給回測（UsBacktest.gs）用


if __name__ == "__main__":
    main()
