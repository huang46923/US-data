"""美股資料：名單（標普500 + 那斯達克100）+ SEC 季財報 → data/universe.json、data/fundamentals.json
股價不在這裡抓（Apps Script 直接抓 Yahoo 日線）。
環境變數 SEC_UA：SEC 要求的「名稱 + email」User-Agent，例如  GuGuJi Research name@example.com
"""
import io, json, os, re, sys, time
from datetime import date, datetime, timedelta

import requests

SEC_UA = os.environ.get("SEC_UA", "").strip()
WEB_UA = "Mozilla/5.0 (compatible; gugu-us-data)"
OUT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")

# ---- 要抓的欄位：key -> (us-gaap 概念優先順序, 單位, 是否為「期間流量」) ----
METRICS = {
    "rev": (["RevenueFromContractWithCustomerExcludingAssessedTax", "Revenues",
             "RevenueFromContractWithCustomerIncludingAssessedTax", "SalesRevenueNet", "SalesRevenueGoodsNet"], "USD"),
    "gp":  (["GrossProfit"], "USD"),
    "oi":  (["OperatingIncomeLoss"], "USD"),
    "ni":  (["NetIncomeLoss", "ProfitLoss"], "USD"),
    "eps": (["EarningsPerShareDiluted"], "USD/shares"),
    "ocf": (["NetCashProvidedByUsedInOperatingActivities"], "USD"),
    "cap": (["PaymentsToAcquirePropertyPlantAndEquipment", "PaymentsToAcquireProductiveAssets"], "USD"),
}


def days(a, b):
    return (datetime.fromisoformat(b) - datetime.fromisoformat(a)).days


def quarterly(facts, concepts, unit):
    """回傳 {期末日: (數值, 申報日, 是否推算Q4)}。單季 80~100 天；第4季＝全年(350~380天)－前三季。"""
    gaap = (facts.get("facts") or {}).get("us-gaap") or {}
    q, y = {}, {}                       # 各自以「期末日」為鍵；同一期間取申報日最新者（含更正）
    for name in concepts:               # 概念依優先順序：前面的概念先佔位，後面的只補沒有的期末日
        qq, yy = {}, {}
        for x in (gaap.get(name, {}).get("units", {}).get(unit) or []):
            if not x.get("start") or not x.get("end"):
                continue
            d = days(x["start"], x["end"])
            box = qq if 80 <= d <= 100 else yy if 350 <= d <= 380 else None
            if box is None:
                continue
            if x["end"] not in box or x["filed"] > box[x["end"]]["filed"]:
                box[x["end"]] = x
        for k, v in qq.items():
            q.setdefault(k, v)
        for k, v in yy.items():
            y.setdefault(k, v)
    out = {k: (v["val"], v["filed"], False) for k, v in q.items()}
    for e, yv in y.items():
        if e in out:
            continue
        parts = [x for x in q.values() if x["start"] >= yv["start"] and x["end"] < yv["end"]]
        if len(parts) == 3:
            out[e] = (yv["val"] - sum(p["val"] for p in parts), yv["filed"], True)
    return out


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
    o = {"e": ends, "ql": [qlabel(e) for e in ends], "fd": [base[e][1] for e in ends], "d4": [1 if base[e][2] else 0 for e in ends]}
    for k, s in series.items():
        o[k] = [s[e][0] if e in s else None for e in ends]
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


def main():
    if not SEC_UA or "@" not in SEC_UA:
        sys.exit("缺少環境變數 SEC_UA（需為「名稱 + email」）")
    os.makedirs(OUT, exist_ok=True)
    sp = wiki_table("List_of_S%26P_500_companies", r"^(Symbol|Ticker)")
    nq = nasdaq100()
    print("標普500 %d 檔、那斯達克100 %d 檔" % (len(sp), len(nq)))
    if len(sp) < 480 or len(nq) < 90:
        sys.exit("名單數量異常，停止（避免寫入殘缺資料）")
    tickers = sorted(set(sp) | set(nq))

    h = {"User-Agent": SEC_UA, "Accept-Encoding": "gzip, deflate"}
    tk = requests.get("https://www.sec.gov/files/company_tickers.json", headers=h, timeout=60)
    tk.raise_for_status()
    cik = {norm(v["ticker"]): "%010d" % v["cik_str"] for v in tk.json().values()}
    uni = [{"t": t, "cik": cik.get(t), "idx": [i for i, L in (("sp500", sp), ("nq100", nq)) if t in L]} for t in tickers]
    print("對得到 CIK：%d / %d" % (sum(1 for u in uni if u["cik"]), len(uni)))

    funds, fail = {}, []
    for i, u in enumerate(uni):
        if not u["cik"]:
            fail.append(u["t"]); continue
        for attempt in range(4):
            try:
                r = requests.get("https://data.sec.gov/api/xbrl/companyfacts/CIK%s.json" % u["cik"], headers=h, timeout=60)
                if r.status_code in (429, 403, 503):
                    time.sleep(2 + attempt * 3); continue
                if r.status_code == 404:
                    break
                r.raise_for_status()
                c = build_company(r.json())
                if c:
                    funds[u["t"]] = c
                break
            except Exception as e:
                time.sleep(1 + attempt)
        else:
            fail.append(u["t"])
        time.sleep(0.15)                      # SEC 上限約 10 次/秒，這裡約 6 次/秒
        if i % 100 == 99:
            print("進度 %d / %d" % (i + 1, len(uni)))
    print("季財報完成 %d 檔；失敗/缺資料 %d 檔：%s" % (len(funds), len(fail), ",".join(fail[:30])))
    if len(funds) < len(uni) * 0.8:
        sys.exit("成功比例太低，停止（不覆蓋舊資料）")

    stamp = date.today().isoformat()
    json.dump({"updated": stamp, "list": uni}, open(os.path.join(OUT, "universe.json"), "w"), separators=(",", ":"))
    json.dump({"updated": stamp, "q": funds}, open(os.path.join(OUT, "fundamentals.json"), "w"), separators=(",", ":"))


if __name__ == "__main__":
    main()
