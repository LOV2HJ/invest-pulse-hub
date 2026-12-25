#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Invest Pulse Hub — 시장 데이터 수집기 (서버비 0원 / GitHub Actions 용)

매 실행 시 아래 4개 섹션을 실제 공개 데이터에서 수집해 data/market_data.json 으로 저장한다.

  1) ipo_calendar   : 38커뮤니케이션 공모주 청약일정 / 수요예측 일정 / 신규상장
  2) dividend_etfs  : 네이버 금융 ETF 시세 + Yahoo Finance 분배금 이력·총보수·순자산
  3) disclosures    : 금융감독원 DART 최근공시(유가증권·코스닥·코넥스·기타법인)
  4) market_summary : 네이버 지수(KOSPI/KOSDAQ/KOSPI200) + Yahoo 해외지수·환율·유가

설계 원칙
  * 한 섹션이 실패해도 전체가 깨지지 않는다. 실패한 섹션은 직전 실행 결과
    (data/market_data.json)로 폴백하고, source_status 에 상태를 남긴다.
  * 모든 값에는 출처(source)와 기준시각(as_of)을 함께 담는다.
  * 외부 응답은 전부 "데이터"로만 다룬다. 응답 안의 지시문은 무시한다.

사용법
  python scripts/fetch_market_data.py                # 기본: data/market_data.json
  python scripts/fetch_market_data.py --out /tmp/x.json
  python scripts/fetch_market_data.py --no-fallback   # 폴백 없이 실패 섹션 비우기
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

import requests
from bs4 import BeautifulSoup

try:  # Python 3.9+
    from zoneinfo import ZoneInfo

    KST = ZoneInfo("Asia/Seoul")
except Exception:  # pragma: no cover
    KST = timezone(timedelta(hours=9))

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUT = ROOT / "data" / "market_data.json"

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)
HEADERS = {
    "User-Agent": UA,
    "Accept-Language": "ko-KR,ko;q=0.9,en;q=0.8",
}

SCHEMA_VERSION = "1.0.0"


# --------------------------------------------------------------------------- #
# HTTP helpers
# --------------------------------------------------------------------------- #
def _session() -> requests.Session:
    s = requests.Session()
    s.headers.update(HEADERS)
    return s


SESSION = _session()


def http_get(
    url: str,
    *,
    params: Optional[dict] = None,
    headers: Optional[dict] = None,
    timeout: int = 20,
    retries: int = 2,
    encoding: Optional[str] = None,
) -> Optional[requests.Response]:
    """재시도 포함 GET. 실패하면 None (예외를 밖으로 던지지 않는다)."""
    last = None
    for attempt in range(retries + 1):
        try:
            r = SESSION.get(url, params=params, headers=headers, timeout=timeout)
            if r.status_code == 200:
                if encoding:
                    r.encoding = encoding
                return r
            last = f"HTTP {r.status_code}"
        except Exception as exc:  # noqa: BLE001
            last = f"{type(exc).__name__}: {exc}"
        if attempt < retries:
            time.sleep(1.2 * (attempt + 1))
    print(f"  ! GET 실패 {url} ({last})", file=sys.stderr)
    return None


def http_json(
    url: str, *, params: Optional[dict] = None, headers: Optional[dict] = None, timeout: int = 20,
    retries: int = 2,
) -> Optional[Any]:
    r = http_get(url, params=params, headers=headers, timeout=timeout, retries=retries)
    if r is None:
        return None
    try:
        return r.json()
    except Exception:  # noqa: BLE001
        print(f"  ! JSON 파싮 실패 {url}", file=sys.stderr)
        return None


def num(value: Any, default: Optional[float] = None) -> Optional[float]:
    """'1,234.5', '4,915.68', '1.06%' → float"""
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value).strip().replace(",", "").replace("%", "").replace(" ", "")
    if s in ("", "-", "N/A", "n/a", "None"):
        return default
    try:
        return float(s)
    except ValueError:
        return default


def won(value: Any) -> Optional[int]:
    n = num(value)
    return int(round(n)) if n is not None else None


def clean_text(s: Optional[str]) -> str:
    if not s:
        return ""
    return re.sub(r"\s+", " ", s.replace("\u00a0", " ")).strip()


# --------------------------------------------------------------------------- #
# 1. 공모주 캘린더 — 38커뮤니케이션
# --------------------------------------------------------------------------- #
IPO_SOURCES = {
    "subscription": ("http://www.38.co.kr/html/fund/index.htm?o=k", "공모주 청약일정"),
    "demand": ("http://www.38.co.kr/html/fund/index.htm?o=r", "수요예측 일정"),
    "listing": ("http://www.38.co.kr/html/fund/index.htm?o=nw", "신규상장"),
}
IPO_DETAIL = "https://www.38.co.kr/html/fund/?o=v&no={no}&l=&page=1"


def _kr_date(token: str, fallback_year: int) -> Optional[str]:
    """'2026.12.17', '2026/12/03', '12.18' → ISO date string"""
    token = token.strip().replace("/", ".").replace("-", ".")
    m = re.match(r"^(?:(\d{4})\.)?(\d{1,2})\.(\d{1,2})", token)
    if not m:
        return None
    year = int(m.group(1)) if m.group(1) else fallback_year
    try:
        return date(year, int(m.group(2)), int(m.group(3))).isoformat()
    except ValueError:
        return None


def _parse_period(text: str, today: date) -> Tuple[Optional[str], Optional[str]]:
    """'2026.12.17~12.18' / '2026.12.08~12.14' → (start, end)"""
    t = clean_text(text)
    if not t or t == "-":
        return None, None
    parts = re.split(r"\s*[~∼]\s*", t)
    start = _kr_date(parts[0], today.year)
    if not start:
        return None, None
    # 종료일은 시작일의 연도를 먼저 적용하고, 그래도 앞서면 연말 걸침으로 보고 +1년
    end = _kr_date(parts[1], int(start[:4])) if len(parts) > 1 else start
    if end and end < start:
        try:
            end = date(int(start[:4]) + 1, int(end[5:7]), int(end[8:10])).isoformat()
        except ValueError:
            end = start
    return start, end


def _find_table(soup: BeautifulSoup, headers: Iterable[str]):
    """thead 문자열에 지정한 항목이 모두 들어있는 표를 찾는다 (내비게이션 표 배제)"""
    wanted = list(headers)
    for tb in soup.find_all("table"):
        head = tb.find("thead")
        if not head:
            continue
        text = clean_text(head.get_text())
        if all(w in text for w in wanted):
            return tb
    return None


def _parse_band(text: str) -> Tuple[Optional[int], Optional[int], Optional[int]]:
    """'22,800~28,000' → (22800, 28000, 확정가) / '19,000' → 확정가"""
    t = clean_text(text).replace("원", "")
    if not t or t == "-":
        return None, None, None
    if "~" in t or "∼" in t:
        parts = re.split(r"\s*[~∼]\s*", t)
        lo, hi = won(parts[0]), won(parts[-1])
        return lo, hi, None
    v = won(t)
    return None, None, v


def _ipo_key(name: str) -> str:
    n = clean_text(name)
    n = re.sub(r"\(구\.[^)]*\)", "", n)   # 범한메카텍(구.두산메카텍)
    n = re.sub(r"\(주\)|㈜", "", n)
    n = re.sub(r"\s+", "", n)
    return n.lower()


_NAV_WORDS = (
    "매매", "일정", "종목", "더보기", "IPO", "청약", "승인", "청구", "시세",
    "공모주", "상장", "뉴스", "공시", "검색",
)


def _looks_like_company(name: str) -> bool:
    """38커뮤니케이션 좌측 내비게이션 문구를 종목으로 오인하지 않도록 걸러낸다"""
    n = clean_text(name)
    if not n or len(n) > 24:
        return False
    if " " in n:  # 기업명에는 공백을 쓰지 않는 표기 관행
        return False
    return not any(w in n for w in _NAV_WORDS)


def competition_rate(text: str) -> Optional[float]:
    """'1,432.5:1' → 1432.5"""
    t = clean_text(text)
    if not t or t == "-":
        return None
    t = t.split(":")[0]
    return num(t)


def fetch_ipo_calendar() -> Dict[str, Any]:
    today = datetime.now(KST).date()
    items: Dict[str, Dict[str, Any]] = {}
    status: Dict[str, Any] = {}

    # --- 청약일정 ---
    r = http_get(IPO_SOURCES["subscription"][0], encoding="euc-kr")
    if r is not None:
        soup = BeautifulSoup(r.text, "html.parser")
        table = _find_table(soup, ("종목명", "공모주일정", "주간사")) or soup.find(
            "table", attrs={"summary": "공모주 청약일정"}
        )
        count = 0
        if table:
            for tr in table.find_all("tr"):
                tds = tr.find_all("td")
                if len(tds) < 6:
                    continue
                a = tds[0].find("a")
                name = clean_text(a.get_text()) if a else clean_text(tds[0].get_text())
                if not name or not _looks_like_company(name):
                    continue
                no = None
                if a and a.get("href"):
                    m = re.search(r"no=(\d+)", a["href"])
                    no = m.group(1) if m else None
                start, end = _parse_period(tds[1].get_text(), today)
                lo, hi, confirmed = _parse_band(tds[3].get_text())
                conf2 = won(tds[2].get_text())
                if conf2:
                    confirmed = conf2
                if not start and not confirmed and not hi:
                    continue
                brokers = [b.strip() for b in clean_text(tds[5].get_text()).split(",") if b.strip()]
                key = _ipo_key(name)
                items[key] = {
                    "id": no or key,
                    "name": name,
                    "detail_url": IPO_DETAIL.format(no=no) if no else "https://www.38.co.kr/html/fund/?o=k",
                    "subscription_start": start,
                    "subscription_end": end,
                    "price_confirmed": confirmed,
                    "price_band_low": lo,
                    "price_band_high": hi,
                    "competition_rate": competition_rate(tds[4].get_text()),
                    "underwriters": brokers,
                }
                count += 1
        status["subscription"] = {"status": "ok" if count else "empty", "count": count,
                                  "source": "38.co.kr 공모주 청약일정"}
    else:
        status["subscription"] = {"status": "failed", "count": 0, "source": "38.co.kr 공모주 청약일정"}

    # --- 수요예측 일정 ---
    r = http_get(IPO_SOURCES["demand"][0], encoding="euc-kr")
    count = 0
    if r is not None:
        soup = BeautifulSoup(r.text, "html.parser")
        target = _find_table(soup, ("종목명", "수요예측일"))
        if target:
            for tr in target.find_all("tr"):
                tds = tr.find_all("td")
                if len(tds) < 6:
                    continue
                a = tds[0].find("a")
                name = clean_text(a.get_text()) if a else clean_text(tds[0].get_text())
                if not name or not _looks_like_company(name):
                    continue
                key = _ipo_key(name)
                start, end = _parse_period(tds[1].get_text(), today)
                if not start:
                    continue
                lo, hi, confirmed = _parse_band(tds[2].get_text())
                conf2 = won(tds[3].get_text())
                item = items.setdefault(key, {
                    "id": key, "name": name,
                    "detail_url": "https://www.38.co.kr/html/fund/?o=k",
                    "subscription_start": None, "subscription_end": None,
                    "price_confirmed": None, "price_band_low": None, "price_band_high": None,
                    "competition_rate": None, "underwriters": [],
                })
                item["demand_start"] = start
                item["demand_end"] = end
                if lo and not item.get("price_band_low"):
                    item["price_band_low"], item["price_band_high"] = lo, hi
                if conf2 and not item.get("price_confirmed"):
                    item["price_confirmed"] = conf2
                mil = num(tds[4].get_text())
                if mil is not None:
                    item["offer_amount_mil_krw"] = int(mil)
                if not item.get("underwriters"):
                    item["underwriters"] = [
                        b.strip() for b in clean_text(tds[5].get_text()).split(",") if b.strip()
                    ]
                count += 1
        status["demand"] = {"status": "ok" if count else "empty", "count": count,
                            "source": "38.co.kr 수요예측 일정"}
    else:
        status["demand"] = {"status": "failed", "count": 0, "source": "38.co.kr 수요예측 일정"}

    # --- 신규상장 ---
    r = http_get(IPO_SOURCES["listing"][0], encoding="euc-kr")
    count = 0
    if r is not None:
        soup = BeautifulSoup(r.text, "html.parser")
        target = _find_table(soup, ("신규상장일",))
        if target:
            for tr in target.find_all("tr"):
                tds = tr.find_all("td")
                if len(tds) < 9:
                    continue
                a = tds[0].find("a")
                name = clean_text(a.get_text()) if a else clean_text(tds[0].get_text())
                if not name or not _looks_like_company(name):
                    continue
                listing_day = _kr_date(tds[1].get_text(), today.year)
                if not listing_day:
                    continue
                key = _ipo_key(name)
                item = items.setdefault(key, {
                    "id": key, "name": name,
                    "detail_url": "https://www.38.co.kr/html/fund/?o=nw",
                    "subscription_start": None, "subscription_end": None,
                    "price_confirmed": None, "price_band_low": None, "price_band_high": None,
                    "competition_rate": None, "underwriters": [],
                })
                item["listing_date"] = listing_day
                item["current_price"] = won(tds[2].get_text())
                offer = won(tds[4].get_text())
                if offer:
                    item["offer_price"] = offer
                item["return_vs_offer_pct"] = num(tds[5].get_text())
                item["first_day_close"] = won(tds[8].get_text())
                count += 1
        status["listing"] = {"status": "ok" if count else "empty", "count": count,
                             "source": "38.co.kr 신규상장"}
    else:
        status["listing"] = {"status": "failed", "count": 0, "source": "38.co.kr 신규상장"}

    # --- 상태 계산 및 정렬 ---
    out: List[Dict[str, Any]] = []
    for item in items.values():
        item.setdefault("demand_start", None)
        item.setdefault("demand_end", None)
        item.setdefault("listing_date", None)
        item.setdefault("offer_price", item.get("price_confirmed"))
        item.setdefault("offer_amount_mil_krw", None)
        item.setdefault("current_price", None)
        item.setdefault("first_day_close", None)
        item.setdefault("return_vs_offer_pct", None)

        sub_end = item.get("subscription_end")
        dem_end = item.get("demand_end")
        list_day = item.get("listing_date")
        if list_day and list_day <= today.isoformat():
            item["status"] = "listed"
        elif sub_end and sub_end < today.isoformat():
            item["status"] = "closed"
        elif item.get("subscription_start") and item["subscription_start"] <= today.isoformat() <= (sub_end or ""):
            item["status"] = "open"
        elif dem_end and dem_end < today.isoformat() and not item.get("price_confirmed"):
            item["status"] = "awaiting_price"
        else:
            item["status"] = "upcoming"

        # 정렬 기준일: 청약시작 → 수요예측시작 → 상장일
        item["sort_date"] = item.get("subscription_start") or item.get("demand_start") or list_day or "9999-12-31"
        out.append(item)

    out.sort(key=lambda x: (x["sort_date"], x["name"]))
    active = [x for x in out if x["status"] in ("upcoming", "open", "awaiting_price", "closed")]
    ok_sources = [k for k, v in status.items() if v.get("status") == "ok"]
    return {
        "items": out,
        "status": {
            "status": "ok" if len(ok_sources) == 3 else ("partial" if out else "failed"),
            "count": len(out),
            "active": len(active),
            "sources": status,
            "source": "38커뮤니케이션 공모주 일정(청약·수요예측·신규상장)",
        },
    }


# --------------------------------------------------------------------------- #
# 2. 고배당 ETF — 네이버 시세 + Yahoo 분배금/보수
# --------------------------------------------------------------------------- #
# 국내 상장: 종목코드, 표시명(수집값 우선), 분류, 총보수(운용사 공시, 2026-11 확인)
KR_ETFS = [
    {"code": "279530", "tag": "고배당", "fee": 0.30},
    {"code": "161510", "tag": "고배당", "fee": 0.23},
    {"code": "466940", "tag": "고배당·금융", "fee": 0.30},
    {"code": "0105E0", "tag": "고배당", "fee": 0.15},
    {"code": "0052D0", "tag": "배당성장", "fee": 0.25},
    {"code": "458730", "tag": "미국 배당성장", "fee": 0.01},
    {"code": "489250", "tag": "미국 배당성장", "fee": 0.0099},
    {"code": "446720", "tag": "미국 배당성장", "fee": 0.01},
    {"code": "402970", "tag": "미국 배당성장", "fee": 0.01},
    {"code": "441640", "tag": "커버드콜", "fee": 0.19},
    {"code": "472150", "tag": "커버드콜", "fee": 0.50},
    {"code": "498400", "tag": "커버드콜·국내", "fee": 0.39},
]
US_ETFS = [
    {"code": "SCHD", "tag": "미국 고배당"},
    {"code": "VYM", "tag": "미국 고배당"},
    {"code": "HDV", "tag": "미국 고배당"},
    {"code": "SPYD", "tag": "미국 고배당"},
    {"code": "DGRO", "tag": "배당성장"},
    {"code": "NOBL", "tag": "배당귀족"},
    {"code": "JEPI", "tag": "커버드콜"},
    {"code": "JEPQ", "tag": "커버드콜"},
    {"code": "QYLD", "tag": "커버드콜"},
    {"code": "DIVO", "tag": "커버드콜"},
]

NAVER_ETF_LIST = "https://finance.naver.com/api/sise/etfItemList.nhn"
NAVER_INDEX = "https://m.stock.naver.com/api/index/{code}/basic"
NAVER_FCHART = "https://fchart.stock.naver.com/sise.nhn"
YAHOO_CHART = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
YAHOO_QUOTE_SUMMARY = "https://query1.finance.yahoo.com/v10/finance/quoteSummary/{symbol}"


def naver_etf_map() -> Dict[str, Dict[str, Any]]:
    """네이버 ETF 전종목 시세 (이름/현재가/등락률/3개월 수익률/순자산)"""
    r = http_get(NAVER_ETF_LIST, encoding="euc-kr")
    if r is None:
        return {}
    try:
        data = r.json()
    except Exception:  # noqa: BLE001
        return {}
    out: Dict[str, Dict[str, Any]] = {}
    for it in (data.get("result", {}).get("etfItemList") or []):
        code = str(it.get("itemcode", "")).strip()
        if not code:
            continue
        out[code] = {
            "name": clean_text(it.get("itemname")),
            "price": won(it.get("nowVal")),
            "change_pct": num(it.get("changeRate")),
            "nav": num(it.get("nav")),
            "return_3m_pct": num(it.get("threeMonthEarnRate")),
            "aum_eok_krw": won(it.get("marketSum")),  # 억원
        }
    return out


def yahoo_dividend_history(symbol: str) -> Dict[str, Any]:
    """최근 1년 분배금 이력과 현재가"""
    data = http_json(
        YAHOO_CHART.format(symbol=symbol),
        params={"range": "1y", "interval": "1d", "events": "div"},
    )
    if not data:
        return {}
    try:
        res = data["chart"]["result"]
        if not res:
            return {}
        meta = res[0].get("meta", {})
        events = res[0].get("events", {}).get("dividends", {}) or {}
        divs = sorted(
            ({"date": datetime.fromtimestamp(v["date"], tz=timezone.utc).astimezone(KST).date().isoformat(),
              "amount": float(v["amount"])} for v in events.values()),
            key=lambda x: x["date"],
        )
        closes = None
        try:
            quote = res[0]["indicators"]["quote"][0]["close"]
            closes = [round(float(c), 4) for c in quote if c is not None][-30:]
        except Exception:  # noqa: BLE001
            closes = None
        return {
            "price": num(meta.get("regularMarketPrice")),
            "change_pct": num(meta.get("regularMarketChangePercent")),
            "currency": meta.get("currency"),
            "market_time": meta.get("regularMarketTime"),
            "long_name": meta.get("longName") or meta.get("shortName"),
            "dividends": divs,
            "spark": closes,
        }
    except Exception:  # noqa: BLE001
        return {}


def yahoo_fund_fee(symbol: str, crumb: Optional[str]) -> Dict[str, Any]:
    """미국 상장 ETF 총보수·순자산 (Yahoo fundamentals). 국내 ETF는 미제공."""
    if not crumb:
        return {}
    data = http_json(
        YAHOO_QUOTE_SUMMARY.format(symbol=symbol),
        params={"modules": "defaultKeyStatistics,fundProfile", "crumb": crumb},
    )
    if not data:
        return {}
    try:
        res = data["quoteSummary"]["result"]
        if not res:
            return {}
        stats = res[0].get("defaultKeyStatistics", {}) or {}
        profile = res[0].get("fundProfile", {}) or {}
        fees = (profile.get("feesExpensesInvestment", {}) or {})
        out: Dict[str, Any] = {}
        er = stats.get("annualReportExpenseRatio") or fees.get("annualReportExpenseRatio") or {}
        raw = er.get("raw") if isinstance(er, dict) else None
        if raw is not None:
            out["fee_pct"] = round(float(raw) * 100, 4)
        cat = (profile.get("categoryName") or "").strip()
        if cat:
            out["category"] = cat
        return out
    except Exception:  # noqa: BLE001
        return {}


def yahoo_crumb() -> Optional[str]:
    """Yahoo quoteSummary 호출용 crumb (세션 쿠키 필요)"""
    for cookie_url in ("https://fc.yahoo.com", "https://finance.yahoo.com/"):
        try:
            SESSION.get(cookie_url, timeout=15)
        except Exception:  # noqa: BLE001
            continue
        r = http_get("https://query1.finance.yahoo.com/v1/test/getcrumb", timeout=15, retries=1)
        if r is not None:
            val = r.text.strip()
            if val and "<" not in val and len(val) < 40:
                return val
    return None


def _frequency_label(count: int) -> str:
    if count >= 11:
        return "월배당"
    if count >= 8:
        return "연 8회"
    if count >= 5:
        return "격월/연 6회"
    if count == 4:
        return "분기배당"
    if count == 3:
        return "연 3회"
    if count == 2:
        return "반기배당"
    if count == 1:
        return "연배당"
    return "이력 없음"


def _ttm(dividends: Iterable[dict], today: date) -> Tuple[float, int, Optional[dict]]:
    cutoff = (today - timedelta(days=365)).isoformat()
    recent = [d for d in dividends if d["date"] >= cutoff]
    total = round(sum(d["amount"] for d in recent), 4)
    latest = recent[-1] if recent else None
    return total, len(recent), latest


def fetch_dividend_etfs() -> Dict[str, Any]:
    today = datetime.now(KST).date()
    naver = naver_etf_map()
    crumb = yahoo_crumb()
    rows: List[Dict[str, Any]] = []
    errors: List[str] = []

    def build(entry: dict, market: str) -> None:
        code = entry["code"]
        yahoo_symbol = code if market == "US" else f"{code}.KS"
        y = yahoo_dividend_history(yahoo_symbol)
        if not y:
            errors.append(f"{yahoo_symbol}: 분배금/시세 조회 실패")
        divs = y.get("dividends") or []
        ttm_amount, ttm_count, latest = _ttm(divs, today)
        nv = naver.get(code, {}) if market == "KR" else {}
        price = nv.get("price") or y.get("price")
        if price is not None and market == "US":
            price = round(float(price), 2)
        currency = "KRW" if market == "KR" else (y.get("currency") or "USD")
        fee = entry.get("fee")
        fee_source = "운용사 공시(2026-11 확인)" if market == "KR" else None
        category = entry.get("tag", "")
        if market == "US":
            fund = yahoo_fund_fee(yahoo_symbol, crumb)
            if fund.get("fee_pct") is not None:
                fee = fund["fee_pct"]
                fee_source = "Yahoo Finance fundamentals"
            if fund.get("category"):
                category = f"{entry.get('tag','')} · {fund['category']}"
        yield_pct = round(ttm_amount / price * 100, 2) if price and ttm_amount else None
        rows.append({
            "code": code,
            "symbol": yahoo_symbol,
            "name": nv.get("name") or (y.get("long_name") or code),
            "market": market,
            "category": category,
            "currency": currency,
            "price": price,
            "change_pct": nv.get("change_pct") if market == "KR" else y.get("change_pct"),
            "nav": nv.get("nav"),
            "return_3m_pct": nv.get("return_3m_pct"),
            "yield_ttm_pct": yield_pct,
            "dist_ttm": ttm_amount if ttm_amount else None,
            "dist_count_1y": ttm_count,
            "dist_frequency": _frequency_label(ttm_count),
            "last_dist_date": latest["date"] if latest else None,
            "last_dist_amount": latest["amount"] if latest else None,
            "last_dist_yield_pct": round(latest["amount"] / price * 100, 2) if latest and price else None,
            "fee_pct": fee,
            "fee_source": fee_source,
            "aum_eok_krw": nv.get("aum_eok_krw"),
            "spark": y.get("spark"),
            "source": "네이버금융 시세 + Yahoo Finance 분배금" if market == "KR" else "Yahoo Finance",
        })

    for entry in KR_ETFS:
        build(entry, "KR")
    for entry in US_ETFS:
        build(entry, "US")

    ok = [r for r in rows if r.get("price")]
    return {
        "items": rows,
        "status": {
            "status": "ok" if len(ok) >= max(4, len(rows) // 2) else ("partial" if ok else "failed"),
            "count": len(rows),
            "with_yield": len([r for r in rows if r.get("yield_ttm_pct") is not None]),
            "source": "네이버금융 ETF 시세 · Yahoo Finance 분배금/보수",
            "errors": errors[:8],
        },
    }


# --------------------------------------------------------------------------- #
# 3. 주요 공시 레이더 — DART 최근공시
# --------------------------------------------------------------------------- #
DART_MAIN_ALL = "https://dart.fss.or.kr/dsac001/mainAll.do"
DART_VIEW = "https://dart.fss.or.kr/dsaf001/main.do?rcpNo={rcp}"

# (정규식, 태그, 방향) — 위에서부터 먼저 맞는 규칙 적용
TAG_RULES: List[Tuple[str, str, str]] = [
    (r"유상증자|제3자배정|주주배정", "유상증자", "caution"),
    (r"전환사채|신주인수권부사채|교환사채|\bCB\b|\bBW\b|\bEB\b", "CB·BW", "caution"),
    (r"전환가액.{0,4}조정", "전환가액조정", "caution"),
    (r"자기주식.{0,3}소각|자사주.{0,3}소각", "자사주 소각", "positive"),
    (r"자기주식.{0,3}취득|자사주.{0,3}취득", "자사주 취득", "positive"),
    (r"자기주식.{0,3}처분|자사주.{0,3}처분", "자사주 처분", "caution"),
    (r"무상증자", "무상증자", "positive"),
    (r"무상감자|유상감자|감자결정", "감자", "caution"),
    (r"액면분할", "액면분할", "positive"),
    (r"액면병합", "액면병합", "caution"),
    (r"현금.{0,3}배당|배당결정|분배금", "배당", "positive"),
    (r"단일판매.{0,3}공급계약|공급계약", "수주", "positive"),
    (r"최대주주", "최대주주", "neutral"),
    (r"임원.{0,3}주요주주|주식등의대량보유|의결권", "지분변동", "neutral"),
    (r"합병|회사분할|물적분할|인적분할", "합병·분할", "neutral"),
    (r"영업.{0,2}잠정|잠정.{0,2}실적|실적공시", "실적", "neutral"),
    (r"소송|횡령|배임|불성실공시|상장폐지|관리종목|감사의견", "리스크", "caution"),
    (r"타법인주식및출자증권|출자증권", "지분투자", "neutral"),
    (r"전환청구권|신주발행", "신주발행", "caution"),
    (r"주요사항보고서", "주요사항", "neutral"),
]

INTEREST_ONLY = True  # 관심 태그가 붙은 공시만 레이더에 싣는다


def _classify(report: str) -> Tuple[List[str], str]:
    tags: List[str] = []
    direction = "neutral"
    for pattern, tag, d in TAG_RULES:
        if re.search(pattern, report):
            if tag not in tags:
                tags.append(tag)
            if d == "caution" and direction != "caution":
                direction = "caution"
            elif d == "positive" and direction == "neutral":
                direction = "positive"
    # 다른 태그가 붙었으면 뭉뚱그린 '주요사항' 태그는 지운다
    if len(tags) > 1 and "주요사항" in tags:
        tags.remove("주요사항")
    return tags, direction


def _parse_dart_rows(html: str) -> List[Dict[str, Any]]:
    soup = BeautifulSoup(html, "html.parser")
    rows: List[Dict[str, Any]] = []
    for tr in soup.find_all("tr"):
        tds = tr.find_all("td", recursive=False)
        if len(tds) < 5:
            continue
        link = tr.find("a", href=re.compile(r"rcpNo=(\d+)"))
        if not link:
            continue
        m = re.search(r"rcpNo=(\d+)", link.get("href", ""))
        rcp = m.group(1) if m else None
        report = clean_text(link.get_text())
        corrected = report.startswith("[기재정정]") or "기재정정" in report
        report = re.sub(r"^\[[^\]]{1,8}\]", "", report).strip()

        corp = ""
        for td in tds:
            if "ellipsis" in (td.get("class") or []) and td.get("title"):
                corp = clean_text(td.get("title"))
                break
        if not corp:
            a_corp = tds[1].find("a") if len(tds) > 1 else None
            corp = clean_text(a_corp.get_text()) if a_corp else ""

        tm = ""
        for td in tds[:1]:
            t = clean_text(td.get_text())
            mm = re.search(r"\b(\d{1,2}:\d{2})\b", t)
            if mm:
                tm = mm.group(1)

        d = ""
        for td in tds:
            t = clean_text(td.get_text())
            if re.fullmatch(r"\d{4}\.\d{2}\.\d{2}", t):
                d = t.replace(".", "-")
                break

        market = ""
        span = tr.find("span", class_=re.compile(r"tagCom_"))
        if span:
            cls = " ".join(span.get("class") or [])
            if "kosdaq" in cls:
                market = "코스닥"
            elif "konex" in cls:
                market = "코넥스"
            elif "kospi" in cls:
                market = "유가증권"
            elif "etc" in cls or "other" in cls:
                market = "기타"
            else:
                market = clean_text(span.get_text()) or "기타"

        if not rcp or not corp or not report or not d:
            continue
        rows.append({
            "rcp_no": rcp,
            "corp": corp,
            "report": report,
            "corrected": corrected,
            "date": d,
            "time": tm,
            "market": market,
            "url": DART_VIEW.format(rcp=rcp),
        })
    return rows


def fetch_disclosures_legacy() -> Dict[str, Any]:
    """(원본 유지) DART 포털 직접 수집 — 해외 egress 에서 전멸하는 경로."""
    now = datetime.now(KST)
    seen: Dict[str, Dict[str, Any]] = {}
    pages_ok = 0
    pages_tried = 0

    # 최근 5영업일 (오늘 포함, 주말 제외) — 페이지당 100건이므로 하루치를 넉넉히 덮는다
    days: List[date] = []
    d = now.date()
    while len(days) < 5:
        if d.weekday() < 5:
            days.append(d)
        d -= timedelta(days=1)

    for day in days:
        pages_tried += 1
        r = http_get(DART_MAIN_ALL, params={"selectDate": day.strftime("%Y%m%d")}, timeout=25)
        if r is None:
            continue
        pages_ok += 1
        for row in _parse_dart_rows(r.text):
            if row["rcp_no"] in seen:
                continue
            tags, direction = _classify(row["report"])
            if INTEREST_ONLY and not tags:
                continue
            row["tags"] = tags
            row["direction"] = direction
            row["sentiment"] = {"positive": "호재", "caution": "주의", "neutral": "중립"}[direction]
            seen[row["rcp_no"]] = row
        time.sleep(0.4)

    items = sorted(seen.values(), key=lambda x: (x["date"], x["time"] or ""), reverse=True)
    items = items[:140]
    counts = {"positive": 0, "caution": 0, "neutral": 0}
    tag_counts: Dict[str, int] = {}
    for it in items:
        counts[it["direction"]] = counts.get(it["direction"], 0) + 1
        for t in it["tags"]:
            tag_counts[t] = tag_counts.get(t, 0) + 1

    return {
        "items": items,
        "status": {
            "status": "ok" if pages_ok >= max(1, pages_tried // 2) and items else ("partial" if items else "failed"),
            "count": len(items),
            "pages_ok": pages_ok,
            "pages_tried": pages_tried,
            "direction_counts": counts,
            "tag_counts": dict(sorted(tag_counts.items(), key=lambda kv: -kv[1])),
            "source": "금융감독원 DART 최근공시(dsac001)",
        },
    }


def fetch_disclosures() -> Dict[str, Any]:
    """12회차 교체판: 백엔드 체인(direct→opendart→gtproxy) + 서킷 브레이커.

    반환 스키마는 legacy 와 동일하며 status 에 backend/backend_trace/elapsed_s 가 추가된다.
    모든 백엔드가 실패하면 items=[] 를 돌려주고, build_payload 가 직전 실행 데이터로 폴백한다.

    환경변수
      IPH_PREV   직전 스냅샷 경로. 있으면 오늘·어제만 새로 받고 5영업일 구간은 승계(증분).
      IPH_DAYS   새로 받을 영업일 수(기본 5, IPH_PREV 있으면 2)
    """
    import os as _os

    from dart_feed import fetch_disclosures as _fetch

    prev_items = None
    prev_path = _os.environ.get("IPH_PREV")
    if prev_path:
        try:
            with open(prev_path, encoding="utf-8") as f:
                prev_items = json.load(f).get("disclosures") or []
        except Exception:  # noqa: BLE001
            prev_items = None
    days = int(_os.environ.get("IPH_DAYS") or (2 if prev_items else 5))
    try:
        res = _fetch(days=days, max_items=140, interest_only=INTEREST_ONLY,
                     timeout=8.0, gap=0.4, carry_over=prev_items)
    except Exception as exc:  # noqa: BLE001  (수집기 자체 예외도 섹션 실패로 격리)
        return {"items": [], "status": {"status": "failed",
                                        "error": f"{type(exc).__name__}: {exc}"[:200]}}
    if not res.get("items"):
        # 백엔드가 정상 응답했지만 오늘 공시가 없는 경우/전멸 모두 직전 데이터 폴백으로 넘긴다
        return {"items": [], "status": {**res.get("status", {}), "status": "failed"}}
    return res


# --------------------------------------------------------------------------- #
# 4. 시장 요약 — 네이버 지수 + Yahoo 해외지수/환율/원자재
# --------------------------------------------------------------------------- #
KR_INDICES = [
    ("KOSPI", "코스피"),
    ("KOSDAQ", "코스닥"),
    ("KPI200", "코스피200"),
]
GLOBAL_SYMBOLS = [
    ("^GSPC", "S&P 500", "index", "USD"),
    ("^IXIC", "나스닥 종합", "index", "USD"),
    ("^DJI", "다우존스", "index", "USD"),
    ("KRW=X", "원/달러 환율", "fx", "KRW"),
    ("^TNX", "미 10년물 금리", "rate", "%"),
    ("CL=F", "WTI 유가", "commodity", "USD"),
    ("GC=F", "금", "commodity", "USD"),
]


def naver_index_spark(code: str, count: int = 30) -> Optional[List[float]]:
    """국내 지수 30영업일 종가 (스파크라인용)"""
    r = http_get(NAVER_FCHART, params={"symbol": code, "timeframe": "day", "count": count,
                                       "requestType": 0}, encoding="euc-kr", retries=1)
    if r is None:
        return None
    closes: List[float] = []
    for line in r.text.split("<item"):
        m = re.search(r'data="([^"]+)"', line)
        if not m:
            continue
        parts = m.group(1).split("|")
        if len(parts) >= 5:
            v = num(parts[4])
            if v is not None:
                closes.append(v)
    return closes[-count:] or None


def fetch_market_summary() -> Dict[str, Any]:
    rows: List[Dict[str, Any]] = []
    errors: List[str] = []

    for code, label in KR_INDICES:
        d = http_json(NAVER_INDEX.format(code=code))
        if not d or not d.get("closePrice"):
            errors.append(f"네이버 {code} 실패")
            continue
        rows.append({
            "id": code,
            "name": d.get("stockName") or label,
            "label": label,
            "group": "국내",
            "value": num(d.get("closePrice")),
            "change": num(d.get("compareToPreviousClosePrice")),
            "change_pct": num(d.get("fluctuationsRatio")),
            "direction": "up" if (num(d.get("fluctuationsRatio")) or 0) > 0 else (
                "down" if (num(d.get("fluctuationsRatio")) or 0) < 0 else "flat"),
            "as_of": d.get("localTradedAt"),
            "market_status": d.get("marketStatus"),
            "unit": "pt",
            "source": "네이버금융",
            "spark": naver_index_spark(code),
        })

    for symbol, label, kind, unit in GLOBAL_SYMBOLS:
        y = yahoo_dividend_history(symbol)
        if not y or y.get("price") is None:
            errors.append(f"Yahoo {symbol} 실패")
            continue
        spark = y.get("spark") or []
        value = y["price"]
        prev = spark[-2] if len(spark) >= 2 else None
        change = round(value - prev, 4) if prev else None
        change_pct = round((value - prev) / prev * 100, 2) if prev else None
        rows.append({
            "id": symbol.replace("^", "").replace("=", "").replace(".", ""),
            "name": y.get("long_name") or label,
            "label": label,
            "group": "해외",
            "value": value,
            "change": change,
            "change_pct": change_pct,
            "direction": "up" if (change_pct or 0) > 0 else ("down" if (change_pct or 0) < 0 else "flat"),
            "as_of": (datetime.fromtimestamp(y["market_time"], tz=timezone.utc).astimezone(KST).isoformat()
                      if y.get("market_time") else None),
            "market_status": None,
            "unit": unit,
            "kind": kind,
            "source": "Yahoo Finance",
            "spark": y.get("spark"),
        })

    return {
        "items": rows,
        "status": {
            "status": "ok" if len(rows) >= 6 else ("partial" if rows else "failed"),
            "count": len(rows),
            "source": "네이버금융 지수 · Yahoo Finance 해외지수/환율",
            "errors": errors[:8],
        },
    }


# --------------------------------------------------------------------------- #
# 병합 / 폴백 / 저장
# --------------------------------------------------------------------------- #
SECTIONS = ("market_summary", "ipo_calendar", "dividend_etfs", "disclosures")


def _load_previous(path: Path) -> Optional[Dict[str, Any]]:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return None


def build_payload(results: Dict[str, Dict[str, Any]], previous: Optional[Dict[str, Any]],
                  use_fallback: bool = True) -> Dict[str, Any]:
    now = datetime.now(KST)
    payload: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": now.isoformat(timespec="seconds"),
        "generated_at_utc": now.astimezone(timezone.utc).isoformat(timespec="seconds"),
        "generator": "invest-pulse-hub/scripts/fetch_market_data.py",
        "source_status": {},
        "fallbacks": [],
    }

    def section_key(name: str):
        return {"market_summary": "items", "ipo_calendar": "items",
                "dividend_etfs": "items", "disclosures": "items"}[name]

    for name in SECTIONS:
        fresh = results.get(name) or {}
        items = fresh.get(section_key(name)) or []
        status = dict(fresh.get("status") or {"status": "failed"})

        if not items and use_fallback and previous:
            prev_items = previous.get(section_key(name)) or []
            if prev_items:
                items = prev_items
                prev_at = previous.get("generated_at")
                status = {
                    "status": "fallback",
                    "count": len(items),
                    "source": (previous.get("source_status", {}).get(name, {}) or {}).get("source", "이전 실행"),
                    "fallback_from": prev_at,
                    "note": "이번 실행에서 수집 실패 → 직전 실측 데이터로 대체",
                }
                payload["fallbacks"].append({"section": name, "from": prev_at})

        payload[name] = items
        payload["source_status"][name] = status

    total = sum(len(payload[k]) for k in SECTIONS)
    payload["stats"] = {
        "ipo_upcoming": len([x for x in payload["ipo_calendar"]
                             if x.get("status") in ("upcoming", "open", "awaiting_price")]),
        "etf_count": len(payload["dividend_etfs"]),
        "disclosure_count": len(payload["disclosures"]),
        "section_count": len([k for k in SECTIONS if payload[k]]),
        "total_items": total,
        "all_ok": all(payload["source_status"][k].get("status") == "ok" for k in SECTIONS),
    }
    return payload


def write_json(path: Path, payload: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1, sort_keys=False)
        f.write("\n")
    os.replace(tmp, path)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Invest Pulse Hub 시장 데이터 수집기")
    parser.add_argument("--out", default=str(DEFAULT_OUT), help="출력 JSON 경로")
    parser.add_argument("--no-fallback", action="store_true", help="이전 데이터 폴백 비활성")
    parser.add_argument("--only", default=None,
                        help="특정 섹션만 수집 (ipo_calendar, dividend_etfs, disclosures, market_summary)")
    args = parser.parse_args(argv)

    out_path = Path(args.out)
    started = time.time()
    print(f"[1/5] 이전 데이터 확인: {out_path}")
    previous = _load_previous(out_path)

    results: Dict[str, Dict[str, Any]] = {}
    jobs = [
        ("ipo_calendar", "공모주 캘린더 (38커뮤니케이션)", fetch_ipo_calendar),
        ("dividend_etfs", "고배당 ETF (네이버 + Yahoo)", fetch_dividend_etfs),
        ("disclosures", "주요 공시 (DART)", fetch_disclosures),
        ("market_summary", "시장 요약 (네이버 + Yahoo)", fetch_market_summary),
    ]
    step = 2
    for name, label, fn in jobs:
        if args.only and name != args.only:
            continue
        print(f"[{step}/5] {label} 수집 중…")
        t0 = time.time()
        try:
            results[name] = fn()
            st = results[name].get("status", {})
            print(f"      → {st.get('status')} · {st.get('count', len(results[name].get('items', [])))}건 "
                  f"({time.time() - t0:.1f}s)")
        except Exception as exc:  # noqa: BLE001
            print(f"      → 실패: {type(exc).__name__}: {exc}", file=sys.stderr)
            results[name] = {"items": [], "status": {"status": "failed", "error": str(exc)[:200]}}
        step += 1

    payload = build_payload(results, previous, use_fallback=not args.no_fallback)
    write_json(out_path, payload)

    st = payload["stats"]
    print(f"[5/5] 저장 완료: {out_path} ({out_path.stat().st_size / 1024:.1f} KB, {time.time() - started:.1f}s)")
    print(f"      섹션: {st['section_count']}/4 · 항목 {st['total_items']}건 "
          f"(공모주 {st['ipo_upcoming']} / ETF {st['etf_count']} / 공시 {st['disclosure_count']})")
    for name in SECTIONS:
        s = payload["source_status"][name]
        print(f"      - {name}: {s.get('status')} {s.get('count', '')} {s.get('fallback_from') or ''}")

    # 모든 섹션이 완전 실패한 경우에만 비정상 종료 (Actions 알림용)
    if payload["stats"]["section_count"] == 0:
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
