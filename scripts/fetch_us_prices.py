"""Fetch daily close prices for the US stocks/ETFs listed in data/us_groups.json.

Data source: Yahoo Finance chart API (query1/query2.finance.yahoo.com). No API
key required for the basic chart endpoint.

Output: data/us_prices.json (same shape as data/prices.json)
"""
import json
import sys
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
GROUPS_PATH = ROOT / "data" / "us_groups.json"
OUTPUT_PATH = ROOT / "data" / "us_prices.json"

RANGE = "6mo"
YAHOO_HOSTS = ["query1.finance.yahoo.com", "query2.finance.yahoo.com"]
HEADERS = {"User-Agent": "Mozilla/5.0 (ETF-Trend-Dashboard data fetcher)"}
KST = timezone(timedelta(hours=9))


def load_groups():
    with GROUPS_PATH.open("r", encoding="utf-8") as f:
        return json.load(f)


def unique_tickers(groups):
    seen = {}
    for group in groups:
        for t in group["tickers"]:
            seen[t["code"]] = t["name"]
    return seen


def open_session_date(meta):
    """장이 열려 있는 중이면 그 세션의 날짜를, 아니면 None 을 돌려준다.

    야후는 장중에도 오늘 자 일봉을 하나 끼워 보내는데, 그 close 는 종가가 아니라
    '지금 가격'이다. 이 수집기는 워크플로가 21:30 UTC(미국 마감 뒤)에 돌려 왔기
    때문에 지금껏 문제가 없었지만, 밀린 날을 사람이 장중에 손으로 메우면 장중
    가격이 종가로 박힌다. 그래서 마지막 체결 시각(regularMarketTime)이 정규장
    종료(regular.end)보다 이르면 그 세션은 아직 안 끝난 것으로 보고 날짜를 준다.
    주말·휴일에는 regular 가 '다음' 세션을 가리키는데, 그 날짜의 봉은 애초에
    없으므로 걸러도 아무것도 빠지지 않는다.
    """
    regular = (meta.get("currentTradingPeriod") or {}).get("regular") or {}
    start, end = regular.get("start"), regular.get("end")
    last = meta.get("regularMarketTime")
    if not (start and end and last) or last >= end:
        return None
    return datetime.fromtimestamp(start, tz=timezone.utc).strftime("%Y-%m-%d")


def fetch_history(code, retries=3):
    last_err = None
    for attempt in range(retries):
        host = YAHOO_HOSTS[attempt % len(YAHOO_HOSTS)]
        url = f"https://{host}/v8/finance/chart/{code}?range={RANGE}&interval=1d"
        try:
            resp = requests.get(url, headers=HEADERS, timeout=10)
            resp.raise_for_status()
            data = resp.json()
            result = data["chart"]["result"][0]
            timestamps = result["timestamp"]
            closes = result["indicators"]["quote"][0]["close"]
            skip_from = open_session_date(result.get("meta") or {})
            history = []
            for ts, close in zip(timestamps, closes):
                if close is None:
                    continue
                date_str = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")
                if skip_from and date_str >= skip_from:
                    continue        # 아직 안 끝난 장의 현재가는 종가가 아니다
                history.append({"date": date_str, "close": round(close, 4)})
            return history
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            time.sleep(1 + attempt)
    raise RuntimeError(f"failed to fetch {code}: {last_err}")


def main():
    groups = load_groups()
    tickers = unique_tickers(groups)

    result = {}
    failures = []
    for code, name in tickers.items():
        try:
            history = fetch_history(code)
            if not history:
                failures.append(code)
                continue
            result[code] = {"name": name, "history": history}
            print(f"OK   {code} {name} ({len(history)} points)")
        except Exception as exc:  # noqa: BLE001
            failures.append(code)
            print(f"FAIL {code} {name}: {exc}", file=sys.stderr)
        time.sleep(0.3)  # be polite to yahoo

    output = {
        "generated_at": datetime.now(KST).isoformat(),
        "tickers": result,
    }
    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    with OUTPUT_PATH.open("w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, indent=2)

    last_day = max((t["history"][-1]["date"] for t in result.values() if t["history"]),
                   default="-")

    print(f"\nSaved {len(result)} tickers to {OUTPUT_PATH} (최근 거래일 {last_day})")
    if failures:
        print(f"Failed tickers: {failures}", file=sys.stderr)
        if not result:
            sys.exit(1)


if __name__ == "__main__":
    main()
