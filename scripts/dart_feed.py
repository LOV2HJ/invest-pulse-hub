#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Invest Pulse Hub — DART 공시 수집기 (0원 / 12회차 패치판).

운영 `work/invest-pulse-hub/scripts/fetch_market_data.py` 의 `fetch_disclosures()` 를
그대로 대체할 수 있는 드롭인 모듈이다. 출력 스키마(item 키 집합)와 status 키를
운영과 100% 동일하게 유지한다.

왜 필요한가
-----------
운영 코드는 `https://dart.fss.or.kr/dsac001/mainAll.do` 를 5영업일 × (재시도 3회 × 25초)
동안 두드린다. 해외 egress(GitHub Actions 러너 등)에서 DART 는 TCP 자체를 응답하지 않아
매 회차 125~375초를 버리고 0건으로 끝난다(실측: 이 컨테이너 4회 연속 SYN 타임아웃).

설계
----
* 백엔드 체인: direct(DART 포털) → opendart(무료 API, 키 있을 때) → gtproxy(경유 수집).
* 서킷 브레이커: 한 백엔드가 첫 페이지에서 죽으면 나머지 날짜를 재시도하지 않고 즉시 넘어간다.
  (원본은 같은 호스트에 5번 × 재시도 3회 = 최대 375초를 쓴다)
* 파서는 운영 정규식·태그 규칙을 그대로 재사용해 정합성을 보장한다(fixtures/orig_fetch_market_data.py).
* 모든 외부 응답은 데이터로만 취급한다.

사용
----
  python3 src/dart_feed.py                 # 5영업일 수집 → out/disclosures.json
  python3 src/dart_feed.py --days 1
  python3 src/dart_feed.py --backend gtproxy
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import requests
from bs4 import BeautifulSoup

try:
    from zoneinfo import ZoneInfo

    KST = ZoneInfo("Asia/Seoul")
except Exception:  # pragma: no cover
    KST = timezone(timedelta(hours=9))

HERE = Path(__file__).resolve().parent
LAB = HERE.parent

# 운영과 같은 UA (일부 사이트는 UA 없으면 봇 차단 페이지를 준다)
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)
HEADERS = {"User-Agent": UA, "Accept-Language": "ko-KR,ko;q=0.9,en;q=0.8"}

DART_MAIN_ALL = "https://dart.fss.or.kr/dsac001/mainAll.do"
DART_VIEW = "https://dart.fss.or.kr/dsaf001/main.do?rcpNo={rcp}"
# Google 웹사이트 번역 경유(무키·무계정). 해외 egress 에서 DART 원본 HTML 을 그대로 받아온다.
GT_PROXY = "https://dart-fss-or-kr.translate.goog{path}"
GT_PARAMS = {"_x_tr_sl": "ko", "_x_tr_tl": "en", "_x_tr_hl": "en"}
OPENDART_LIST = "https://opendart.fss.or.kr/api/list.json"

# 운영 `fetch_market_data.py` 와 동일한 분류 규칙 (복사본에서 그대로 가져와 쓴다)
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

MARKET_FROM_CORP_CLS = {"Y": "유가증권", "K": "코스닥", "N": "코넥스", "E": "기타"}


# --------------------------------------------------------------------------- #
# 운영과 동일한 파서/분류기 (스키마 정합성의 기준)
# --------------------------------------------------------------------------- #
def clean_text(s: Optional[str]) -> str:
    if not s:
        return ""
    return re.sub(r"\s+", " ", s.replace("\u00a0", " ")).strip()


def classify(report: str) -> Tuple[List[str], str]:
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
    if len(tags) > 1 and "주요사항" in tags:
        tags.remove("주요사항")
    return tags, direction


def parse_dart_rows(html: str) -> List[Dict[str, Any]]:
    """운영 `_parse_dart_rows()` 와 동일한 결과를 내는 파서(로그 규칙 그대로)."""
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


# --------------------------------------------------------------------------- #
# 백엔드
# --------------------------------------------------------------------------- #
@dataclass
class Attempt:
    backend: str
    day: str
    ok: bool
    rows: int
    seconds: float
    error: Optional[str] = None


@dataclass
class BackendOutcome:
    name: str
    ok: bool
    rows: List[Dict[str, Any]] = field(default_factory=list)
    pages_ok: int = 0
    pages_tried: int = 0
    seconds: float = 0.0
    error: Optional[str] = None
    attempts: List[Attempt] = field(default_factory=list)


def _session() -> requests.Session:
    s = requests.Session()
    s.headers.update(HEADERS)
    return s


_HOST_CACHE: Dict[Tuple[str, int], Tuple[bool, float]] = {}


def host_reachable(host: str, port: int = 443, timeout: float = 2.0) -> bool:
    """TCP 3-way handshake 만으로 도달 가능성 판단(2초 예산). 결과는 프로세스 내 캐시.

    운영 원본은 죽은 호스트에 25초×3회×5일을 썼다. SYN 이 죽으면 HTTP 를 시도할 이유가 없다.
    """
    key = (host, port)
    if key in _HOST_CACHE:
        return _HOST_CACHE[key][0]
    import socket

    t0 = time.time()
    try:
        s = socket.create_connection((host, port), timeout=timeout)
        s.close()
        ok = True
    except Exception:  # noqa: BLE001
        ok = False
    _HOST_CACHE[key] = (ok, round(time.time() - t0, 2))
    return ok


def business_days(n: int, today: Optional[date] = None) -> List[date]:
    d = today or datetime.now(KST).date()
    out: List[date] = []
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d -= timedelta(days=1)
    return out


def _fetch_html(sess: requests.Session, url: str, *, params: Optional[dict] = None,
                timeout: float = 8.0) -> str:
    r = sess.get(url, params=params, timeout=timeout)
    if r.status_code >= 400:
        raise RuntimeError(f"HTTP {r.status_code}")
    r.encoding = "utf-8"
    return r.text


def inspect_page(html: str, ymd: str) -> Dict[str, Any]:
    """DART 최근공시 목록 페이지인지 판정한다.

    빈 날(휴장·장 시작 전)은 정상 응답이다 — `<td class="no_data">검색된 자료가 없습니다.</td>`
    가 오고 rcpNo 가 0건이다. 차단·점검·번역 오류 페이지와 구분해야 폴백 체인이
    "정상적인 빈 결과"에 다른 백엔드를 낭비하지 않는다.
    """
    html = html or ""
    rows = len(set(re.findall(r"rcpNo=(\d+)", html)))
    valid = (len(html) > 20000 and "selectDate" in html and "회사명" in html)
    # 요청일 대조: <input id="selectDate" ... value="YYYYMMDD"> 마커로만 판정한다.
    # 페이지 본문에는 달력 위젯·링크 때문에 다른 날짜 문자열이 섞여 있다(실측: 20261216 1회 출현).
    m = re.search(r'id="selectDate"[^>]*value="(\d{8})"', html) or \
        re.search(r'name="selectDate"[^>]*value="(\d{8})"', html)
    return {
        "valid": valid,
        "rows": rows,
        "empty": valid and rows == 0 and "no_data" in html,
        "date_match": bool(m and m.group(1) == ymd),
    }


# --- 1) DART 포털 직접 ----------------------------------------------------- #
def backend_direct(days: Sequence[date], *, timeout: float, gap: float,
                   sess: requests.Session) -> BackendOutcome:
    out = BackendOutcome("direct", False)
    t0 = time.time()
    if not host_reachable("dart.fss.or.kr", 443, timeout=min(1.2, timeout)):
        out.error = "TCP 443 도달 불가(해외 egress 차단) — 시도 생략"
        out.seconds = round(time.time() - t0, 2)
        return out
    for i, day in enumerate(days):
        ymd = day.strftime("%Y%m%d")
        out.pages_tried += 1
        a0 = time.time()
        try:
            html = _fetch_html(sess, DART_MAIN_ALL, params={"selectDate": ymd}, timeout=timeout)
            info = inspect_page(html, ymd)
            if not info["valid"]:
                raise RuntimeError("공시 목록 페이지 아님(차단/점검 의심)")
            rows = parse_dart_rows(html)
            out.rows.extend(rows)
            out.pages_ok += 1
            out.attempts.append(Attempt("direct", day.isoformat(), True, len(rows),
                                        round(time.time() - a0, 2)))
        except Exception as exc:  # noqa: BLE001
            out.attempts.append(Attempt("direct", day.isoformat(), False, 0,
                                        round(time.time() - a0, 2),
                                        f"{type(exc).__name__}: {exc}"[:160]))
            # 서킷 브레이커: 같은 호스트가 죽었으므로 남은 날짜는 시도하지 않는다
            out.error = out.attempts[-1].error
            break
        if i < len(days) - 1 and gap:
            time.sleep(gap)
    out.ok = out.pages_ok > 0
    out.seconds = round(time.time() - t0, 2)
    return out


# --- 2) OpenDART 무료 API (키 필요) ---------------------------------------- #
def backend_opendart(days: Sequence[date], *, timeout: float, gap: float,
                     sess: requests.Session, api_key: Optional[str]) -> BackendOutcome:
    out = BackendOutcome("opendart", False)
    t0 = time.time()
    if not api_key:
        out.error = "OPENDART_API_KEY 없음"
        return out
    for day in days:
        out.pages_tried += 1
        a0 = time.time()
        try:
            got: List[Dict[str, Any]] = []
            page = 1
            while page <= 3:
                r = sess.get(OPENDART_LIST, timeout=timeout, params={
                    "crtfc_key": api_key,
                    "bgn_de": day.strftime("%Y%m%d"),
                    "end_de": day.strftime("%Y%m%d"),
                    "page_no": page, "page_count": 100,
                    "sort": "date", "sort_mth": "desc",
                })
                data = r.json()
                st = str(data.get("status"))
                if st == "013":  # 조회된 데이터 없음 = 정상적인 빈 결과(휴일)
                    break
                if st != "000":
                    raise RuntimeError(f"OpenDART status={st} {data.get('message')}")
                got.extend(data.get("list") or [])
                if page >= int(data.get("total_page") or 1):
                    break
                page += 1
                if gap:
                    time.sleep(gap / 2)
            rows = [_map_opendart(x) for x in got]
            rows = [r for r in rows if r]
            out.rows.extend(rows)
            if rows or not got:
                out.pages_ok += 1
            out.attempts.append(Attempt("opendart", day.isoformat(), True, len(rows),
                                        round(time.time() - a0, 2)))
        except Exception as exc:  # noqa: BLE001
            out.attempts.append(Attempt("opendart", day.isoformat(), False, 0,
                                        round(time.time() - a0, 2),
                                        f"{type(exc).__name__}: {exc}"[:160]))
            out.error = out.attempts[-1].error
            break  # 키 오류·한도 초과는 다른 날짜도 같은 결과
        if gap:
            time.sleep(gap)
    out.ok = out.pages_ok > 0
    out.seconds = round(time.time() - t0, 2)
    return out


def _map_opendart(it: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    rcp = clean_text(it.get("rcept_no"))
    corp = clean_text(it.get("corp_name"))
    raw = clean_text(it.get("report_nm"))
    dt = clean_text(it.get("rcept_dt"))
    if not (rcp and corp and raw and re.fullmatch(r"\d{8}", dt)):
        return None
    corrected = "기재정정" in raw
    report = re.sub(r"^\[[^\]]{1,8}\]", "", raw).strip()
    return {
        "rcp_no": rcp,
        "corp": corp,
        "report": report,
        "corrected": corrected,
        "date": f"{dt[:4]}-{dt[4:6]}-{dt[6:]}",
        "time": "",  # OpenDART 는 접수 시각을 주지 않는다
        "market": MARKET_FROM_CORP_CLS.get(clean_text(it.get("corp_cls")).upper(), "기타"),
        "url": DART_VIEW.format(rcp=rcp),
    }


# --- 3) 번역 경유(dart-fss-or-kr.translate.goog) ---------------------------- #
def backend_gtproxy(days: Sequence[date], *, timeout: float, gap: float,
                    sess: requests.Session, workers: int = 1,
                    budget_s: float = 5.5) -> BackendOutcome:
    """Google 번역 경유 수집. 병렬 1차 → 실패분 직렬 재시도(총 예산 budget_s)."""
    out = BackendOutcome("gtproxy", False)
    t0 = time.time()
    deadline = t0 + budget_s
    url = GT_PROXY.format(path="/dsac001/mainAll.do")

    def one(day: date, tries: int = 2, backoff: float = 0.8) -> Attempt_rows:
        ymd = day.strftime("%Y%m%d")
        a0 = time.time()
        last = ""
        for attempt in range(tries):
            try:
                s = _session()  # 스레드별 세션(requests.Session 은 스레드 안전하지 않다)
                html = _fetch_html(s, url, params={**GT_PARAMS, "selectDate": ymd}, timeout=timeout)
                info = inspect_page(html, ymd)
                if not info["valid"]:
                    raise RuntimeError("공시 목록 페이지 아님")
                if not info["date_match"]:
                    raise RuntimeError(f"요청일({ymd})과 다른 페이지")
                rows = parse_dart_rows(html)
                return day, rows, Attempt("gtproxy", day.isoformat(), True, len(rows),
                                          round(time.time() - a0, 2))
            except Exception as exc:  # noqa: BLE001
                last = f"{type(exc).__name__}: {exc}"[:160]
                if attempt < tries - 1 and time.time() + backoff < deadline:
                    time.sleep(backoff + 0.2 * attempt)  # 429/400 레이트리밋 완화
        return day, None, Attempt("gtproxy", day.isoformat(), False, 0,
                                  round(time.time() - a0, 2), last)

    results: List[Attempt_rows] = []
    if workers > 1 and len(days) > 1:
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=min(workers, len(days))) as ex:
            results = list(ex.map(one, days))
    else:
        for i, day in enumerate(days):
            results.append(one(day))
            if i < len(days) - 1 and gap:
                time.sleep(gap)

    # 2차: 실패한 날짜를 직렬로 다시 시도(예산이 남아 있을 때만)
    retry = [(i, r[0]) for i, r in enumerate(results) if r[1] is None]
    for i, day in retry:
        if time.time() >= deadline:
            break
        results[i] = one(day, tries=1)
        time.sleep(0.5)

    for day, rows, att in results:
        out.pages_tried += 1
        out.attempts.append(att)
        if rows is None:
            out.error = out.error or att.error
            continue
        out.rows.extend(rows)
        out.pages_ok += 1
    if out.pages_ok == 0:
        out.error = out.error or "모든 날짜 실패"
    out.ok = out.pages_ok > 0
    out.seconds = round(time.time() - t0, 2)
    return out


BackendOutcomeLike = Tuple[date, Optional[List[Dict[str, Any]]], Attempt]
Attempt_rows = Tuple[date, Optional[List[Dict[str, Any]]], Attempt]

BACKENDS: Dict[str, Callable[..., BackendOutcome]] = {
    "direct": backend_direct,
    "opendart": backend_opendart,
    "gtproxy": backend_gtproxy,
}


# --------------------------------------------------------------------------- #
# 수집기
# --------------------------------------------------------------------------- #
def merge_carry_over(new_items: List[Dict[str, Any]], prev_items: Sequence[Dict[str, Any]],
                    day_list: Sequence[date], max_items: int = 140) -> Tuple[List[Dict[str, Any]], int]:
    """직전 스냅샷의 5영업일 구간 항목을 이어 붙인다(증분 갱신).

    매 실행마다 5일치를 다 받으면 경유지 지연에 따라 5초 예산을 넘길 수 있다.
    오늘·어제만 새로 받고(2페이지) 나머지 날짜는 직전 스냅샷에서 승계하면
    공시 레이더의 5영업일 구간을 유지하면서 수집 시간을 1/3로 줄인다.
    """
    keep = {d.isoformat() for d in day_list}
    merged: Dict[str, Dict[str, Any]] = {}
    for it in prev_items or []:
        if it.get("date") in keep and it.get("rcp_no"):
            it = dict(it)
            it.setdefault("tags", [])
            it.setdefault("direction", "neutral")
            it.setdefault("sentiment", "중립")
            merged[it["rcp_no"]] = it
    carried = len(merged)
    for it in new_items:
        merged[it["rcp_no"]] = it
    rows = sorted(merged.values(), key=lambda x: (x["date"], x.get("time") or ""), reverse=True)
    return rows[:max_items], carried


def fetch_disclosures(
    *,
    days: int = 5,
    max_items: int = 140,
    interest_only: bool = True,
    timeout: float = 8.0,
    gap: float = 0.4,
    order: Sequence[str] = ("direct", "opendart", "gtproxy"),
    today: Optional[date] = None,
    session: Optional[requests.Session] = None,
    api_key: Optional[str] = None,
    carry_over: Optional[Sequence[Dict[str, Any]]] = None,
    carry_days: int = 5,
) -> Dict[str, Any]:
    """운영 `fetch_disclosures()` 드롭인 대체. 반환 스키마·status 키 동일."""
    sess = session or _session()
    api_key = api_key if api_key is not None else os.environ.get("OPENDART_API_KEY")
    day_list = business_days(days, today=today)

    trace: List[Dict[str, Any]] = []
    winner: Optional[BackendOutcome] = None
    for name in order:
        fn = BACKENDS.get(name)
        if fn is None:
            continue
        kw = {"days": day_list, "timeout": timeout, "gap": gap, "sess": sess}
        if name == "opendart":
            kw["api_key"] = api_key
        if name == "gtproxy":
            kw["workers"] = 3
        try:
            res = fn(**kw)
        except Exception as exc:  # noqa: BLE001  (백엔드가 예외를 새도 다음으로)
            res = BackendOutcome(name, False, error=f"{type(exc).__name__}: {exc}"[:160])
        trace.append({
            "backend": res.name, "ok": res.ok, "pages_ok": res.pages_ok,
            "pages_tried": res.pages_tried, "rows": len(res.rows),
            "seconds": res.seconds, "error": res.error,
        })
        if res.ok and res.rows:
            winner = res
            break

    seen: Dict[str, Dict[str, Any]] = {}
    if winner:
        for row in winner.rows:
            if row["rcp_no"] in seen:
                continue
            tags, direction = classify(row["report"])
            if interest_only and not tags:
                continue
            row = dict(row)
            row["tags"] = tags
            row["direction"] = direction
            row["sentiment"] = {"positive": "호재", "caution": "주의", "neutral": "중립"}[direction]
            seen[row["rcp_no"]] = row

    items = sorted(seen.values(), key=lambda x: (x["date"], x["time"] or ""), reverse=True)[:max_items]
    carried = 0
    if carry_over:
        items, carried = merge_carry_over(items, carry_over, business_days(carry_days, today=today),
                                         max_items=max_items)
    counts = {"positive": 0, "caution": 0, "neutral": 0}
    tag_counts: Dict[str, int] = {}
    for it in items:
        counts[it["direction"]] = counts.get(it["direction"], 0) + 1
        for t in it["tags"]:
            tag_counts[t] = tag_counts.get(t, 0) + 1

    pages_tried = sum(t["pages_tried"] for t in trace)
    pages_ok = sum(t["pages_ok"] for t in trace)
    if items and winner:
        status = "ok" if winner.pages_ok >= len(day_list) else "partial"
    elif items:
        status = "partial"
    else:
        status = "failed"

    return {
        "items": items,
        "status": {
            "status": status,
            "count": len(items),
            "pages_ok": pages_ok,
            "pages_tried": max(pages_tried, len(day_list)),
            "direction_counts": counts,
            "tag_counts": dict(sorted(tag_counts.items(), key=lambda kv: -kv[1])),
            "source": "금융감독원 DART 최근공시(dsac001)" if winner and winner.name == "direct"
                      else ("OpenDART 공시검색 API" if winner and winner.name == "opendart"
                            else "금융감독원 DART 최근공시(경유 수집)" if winner
                            else "금융감독원 DART 최근공시(dsac001)"),
            "backend": winner.name if winner else None,
            "backend_trace": trace,
            "elapsed_s": round(sum(t["seconds"] for t in trace), 2),
            "carried_over": carried,
            "days_fetched": len(day_list),
        },
    }


# --------------------------------------------------------------------------- #
# 클리 (선택) — 종목 단위 공시 API. 시장 전체 목록이 아니라 교차검증용.
# --------------------------------------------------------------------------- #
def fetch_naver_watchlist(codes: Sequence[str], *, timeout: float = 6.0,
                          session: Optional[requests.Session] = None) -> Dict[str, Any]:
    sess = session or _session()
    out: Dict[str, Any] = {"items": [], "errors": []}
    hdr = {"Referer": "https://m.stock.naver.com/", "Accept": "application/json"}
    for code in codes:
        try:
            r = sess.get(f"https://m.stock.naver.com/api/stock/{code}/disclosure",
                         params={"page": 1, "pageSize": 20}, timeout=timeout, headers=hdr)
            data = r.json()
            if isinstance(data, list):
                for it in data:
                    out["items"].append({
                        "code": code, "title": clean_text(it.get("title")),
                        "datetime": it.get("datetime"), "disclosure_id": it.get("disclosureId"),
                    })
        except Exception as exc:  # noqa: BLE001
            out["errors"].append(f"{code}: {type(exc).__name__}: {exc}"[:120])
    return out


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="DART 공시 수집기(격리 실험판)")
    ap.add_argument("--days", type=int, default=5)
    ap.add_argument("--backend", default=None, help="direct|opendart|gtproxy (기본: 체인)")
    ap.add_argument("--timeout", type=float, default=8.0)
    ap.add_argument("--out", default=str(LAB / "out" / "disclosures.json"))
    args = ap.parse_args(argv)
    order = (args.backend,) if args.backend else ("direct", "opendart", "gtproxy")
    t0 = time.time()
    res = fetch_disclosures(days=args.days, timeout=args.timeout, order=order)
    res["wall_s"] = round(time.time() - t0, 2)
    Path(args.out).write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    st = res["status"]
    print(f"{st['status']} · {st['count']}건 · backend={st['backend']} · "
          f"{res['wall_s']}s · {args.out}")
    for t in st["backend_trace"]:
        print(f"  - {t['backend']}: ok={t['ok']} pages {t['pages_ok']}/{t['pages_tried']} "
              f"rows={t['rows']} {t['seconds']}s {t['error'] or ''}")
    return 0 if res["items"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
