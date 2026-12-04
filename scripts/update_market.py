#!/usr/bin/env python3
"""시장 모니터 데이터를 받아 data/market.json 을 갱신한다.

깃허브 액션이 주기적으로 실행한다. 표준 라이브러리만 쓴다.
지표마다 출처를 순서대로 시도하고, 전부 실패하면 그 지표는 기존 값을 그대로 둔다.

  나스닥 종합   Yahoo Finance(^IXIC) → FRED(NASDAQCOM)
  앤트로픽      Yahoo Finance(ANT)   → Stooq(ant.us)
  미 10년물     미국 재무부 일별 금리 → FRED(DGS10)
  B200 임대료   Compute Census 업체 공시가 중간값 (CC BY 4.0)
"""
import csv
import datetime as dt
import io
import json
import math
import pathlib
import sys
import time
import urllib.parse
import urllib.request

OUT = pathlib.Path(__file__).resolve().parent.parent / "data" / "market.json"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; junxoo-market-monitor/1.0; +https://junxoo.com)",
    "Accept": "application/json,text/csv,text/plain,*/*",
}
TODAY = dt.datetime.now(dt.timezone.utc).date()
ANT_IPO_PRICE = 83  # 2026-11-18 공모가


def get(url, tries=3):
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=25) as r:
                return r.read().decode("utf-8-sig", "replace")
        except Exception as e:  # noqa: BLE001 - 어떤 실패든 다음 시도로 넘긴다
            last = e
            time.sleep(2 + 3 * i)
    raise last


def since(days):
    return (TODAY - dt.timedelta(days=days)).isoformat()


# ───── 출처별 수집기: [["YYYY-MM-DD", 값], ...] 를 날짜순으로 돌려준다 ─────

def yahoo(symbol, expect=None):
    url = ("https://query1.finance.yahoo.com/v8/finance/chart/"
           + urllib.parse.quote(symbol) + "?range=3mo&interval=1d")
    res = json.loads(get(url))["chart"]["result"][0]
    meta = res["meta"]
    name = (meta.get("longName") or meta.get("shortName") or "")
    if expect and expect.lower() not in name.lower():
        raise ValueError(f"{symbol} 이(가) 기대한 종목이 아님: {name!r}")
    offset = meta.get("gmtoffset", 0)
    closes = res["indicators"]["quote"][0]["close"]
    out = {}
    for ts, c in zip(res["timestamp"], closes):
        if c is None:
            continue
        day = dt.datetime.fromtimestamp(ts + offset, dt.timezone.utc).date().isoformat()
        out[day] = c
    return sorted(out.items())


def stooq(symbol):
    text = get("https://stooq.com/q/d/l/?s=" + urllib.parse.quote(symbol) + "&i=d")
    if not text.lstrip().lower().startswith("date"):
        raise ValueError("Stooq 응답이 CSV가 아님: " + text[:60].replace("\n", " "))
    cut = since(100)
    rows = csv.DictReader(io.StringIO(text))
    return [(r["Date"], float(r["Close"])) for r in rows if r.get("Close") and r["Date"] >= cut]


def fred(series_id):
    text = get(f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={series_id}&cosd={since(100)}")
    out = []
    for row in list(csv.reader(io.StringIO(text)))[1:]:
        if len(row) >= 2 and row[1] not in ("", "."):
            out.append((row[0], float(row[1])))
    return out


def treasury_10y():
    out = {}
    years = {TODAY.year, (TODAY - dt.timedelta(days=100)).year}
    for year in sorted(years):
        url = ("https://home.treasury.gov/resource-center/data-chart-center/interest-rates/"
               f"daily-treasury-rates.csv/{year}/all?type=daily_treasury_yield_curve"
               f"&field_tdr_date_value={year}&page&_format=csv")
        for r in csv.DictReader(io.StringIO(get(url))):
            if r.get("Date") and r.get("10 Yr"):
                day = dt.datetime.strptime(r["Date"], "%m/%d/%Y").date().isoformat()
                out[day] = float(r["10 Yr"])
    cut = since(100)
    return sorted((d, v) for d, v in out.items() if d >= cut)


def compute_census(slug):
    data = json.loads(get("https://computecensus.com/data/gpu-prices.json"))
    if "creativecommons.org/licenses/by/4.0" not in data.get("license", ""):
        raise ValueError("Compute Census 라이선스 표기가 바뀜: " + str(data.get("license")))
    model = next(m for m in data["models"] if m.get("slug") == slug)
    out = {h["date"]: h["median"] for h in model.get("history", []) if h.get("median") is not None}
    now = (model.get("onDemand") or {}).get("median")
    if now is not None and data.get("updated"):
        out[data["updated"]] = now
    cut = since(150)
    return sorted((d, v) for d, v in out.items() if d >= cut)


SERIES = {
    "nasdaq": dict(lo=1000, hi=500000, min_points=20,
                   sources=[("yahoo", lambda: yahoo("^IXIC")),
                            ("fred", lambda: fred("NASDAQCOM"))]),
    "ant":    dict(lo=1, hi=100000, min_points=3, extra={"ipo": ANT_IPO_PRICE},
                   sources=[("yahoo", lambda: yahoo("ANT", expect="Anthropic")),
                            ("stooq", lambda: stooq("ant.us"))]),
    "us10y":  dict(lo=0, hi=25, min_points=20,
                   sources=[("treasury", treasury_10y),
                            ("fred", lambda: fred("DGS10"))]),
    "b200":   dict(lo=0.1, hi=1000, min_points=3,
                   sources=[("computecensus", lambda: compute_census("b200"))]),
}


def clean(points, cfg):
    out = []
    for day, value in points:
        v = float(value)
        dt.date.fromisoformat(day)
        if not math.isfinite(v) or not (cfg["lo"] < v < cfg["hi"]):
            raise ValueError(f"범위를 벗어난 값 {day} {v}")
        out.append([day, round(v, 2)])
    if len(out) < cfg["min_points"]:
        raise ValueError(f"자료가 너무 적음 ({len(out)}개)")
    if out[-1][0] < since(21):
        raise ValueError(f"마지막 날짜가 너무 오래됨 ({out[-1][0]})")
    return out[-95:]


def main():
    try:
        current = json.loads(OUT.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        current = {"series": {}}
    series = dict(current.get("series", {}))
    ok = 0

    for key, cfg in SERIES.items():
        for name, fetch in cfg["sources"]:
            try:
                points = clean(fetch(), cfg)
            except Exception as e:  # noqa: BLE001
                print(f"[{key}] {name} 실패: {type(e).__name__}: {e}")
                continue
            series[key] = {**cfg.get("extra", {}), "source": name, "points": points}
            print(f"[{key}] {name} 성공: {len(points)}개, 마지막 {points[-1]}")
            ok += 1
            break
        else:
            print(f"[{key}] 모든 출처 실패. 기존 값을 유지합니다.")

    if series != current.get("series"):
        stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        OUT.parent.mkdir(parents=True, exist_ok=True)
        OUT.write_text(json.dumps({"updated": stamp, "series": series},
                                  ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
        print("data/market.json 갱신:", stamp)
    else:
        print("바뀐 값이 없습니다.")

    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
