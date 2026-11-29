#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
대시보드 실사용 검증 스크립트 (헤드리스 Chromium)

검증 항목
  1. data/market_data.json 실제 로드 (스냅샷이 아닌 live 경로)
  2. 4개 탭 전환 + 각 탭 데이터 렌더
  3. 공모주 필터 / ETF 분류 필터·정렬 / 공시 태그 필터 동작
  4. 콘솔 에러·페이지 에러 0건
  5. 데스크톱(1440×900) / 모바일(390×844) 레이아웃 — 가로 스크롤 없음
  6. 스크린샷 저장 (downloads/invest_pulse_desktop.png, invest_pulse_mobile.png)

사용법
  python scripts/verify_dashboard.py
  python scripts/verify_dashboard.py --chrome /path/to/chrome --out-dir downloads
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REPORT = ROOT / "verify_report.json"


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class Server:
    def __init__(self, root: Path, port: int):
        self.root, self.port = root, port
        self.proc = None
        self.thread = None

    def __enter__(self):
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "http.server", str(self.port), "--bind", "127.0.0.1"],
            cwd=str(self.root), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        # 기동 대기
        for _ in range(50):
            try:
                with socket.create_connection(("127.0.0.1", self.port), timeout=0.3):
                    return self
            except OSError:
                time.sleep(0.1)
        raise RuntimeError("로컬 서버 기동 실패")

    def __exit__(self, *exc):
        if self.proc:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()


def find_chrome(explicit: str | None) -> str:
    if explicit:
        return explicit
    candidates = [
        os.environ.get("CHROME_PATH"),
        "/workspace/.cache/puppeteer/chrome/linux-148.0.7778.97/chrome-linux64/chrome",
        "/usr/bin/google-chrome",
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    ]
    for c in candidates:
        if c and Path(c).exists():
            return c
    raise SystemExit("Chrome 실행 파일을 찾지 못했습니다. --chrome 로 지정하세요.")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--chrome", default=None)
    ap.add_argument("--out-dir", default=str(ROOT.parent.parent / "downloads"))
    ap.add_argument("--static", action="store_true", help="서버 없이 file:// 로 검증 (스냅샷 경로 확인)")
    args = ap.parse_args(argv)

    from playwright.sync_api import sync_playwright

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    chrome = find_chrome(args.chrome)
    port = free_port()
    url = f"http://127.0.0.1:{port}/index.html"
    report = {"url": url, "chrome": chrome, "checks": {}, "console": [], "errors": []}
    ok = True

    def check(name: str, passed: bool, detail=""):
        nonlocal ok
        report["checks"][name] = {"pass": bool(passed), "detail": detail}
        if not passed:
            ok = False
        print(f"  {'PASS' if passed else 'FAIL'}  {name} {detail if not passed else ''}")

    cm = None
    if args.static:
        cm = _nullctx()
    else:
        cm = Server(ROOT, port)

    with (cm if args.static else cm):
        target = f"file://{ROOT}/index.html" if args.static else url
        report["url"] = target
        with sync_playwright() as p:
            browser = p.chromium.launch(executable_path=chrome, args=["--no-sandbox", "--disable-dev-shm-usage"])

            # ---------- 데스크톱 ----------
            ctx = browser.new_context(viewport={"width": 1440, "height": 900}, device_scale_factor=1,
                                      locale="ko-KR", timezone_id="Asia/Seoul")
            page = ctx.new_page()
            console, page_errors = [], []

            def on_console(msg):
                if msg.type in ("error", "warning"):
                    console.append({"type": msg.type, "text": msg.text})

            page.on("console", on_console)
            page.on("pageerror", lambda e: page_errors.append(str(e)))
            page.on("requestfailed", lambda r: console.append({"type": "requestfailed", "text": r.url}))

            page.goto(target, wait_until="networkidle")
            page.wait_for_timeout(700)

            stamp = page.inner_text("#stamp-text")
            check("데이터 로드(기준시각 표시)", "기준" in stamp, stamp)
            banner_on = page.locator("#banner").evaluate("el => el.classList.contains('show')")
            if args.static:
                check("file:// 스냅샷 폴백 동작", banner_on)
            else:
                check("오프라인 배너 미노출", not banner_on)

            ipo_rows = page.locator("#ipo-list .row").count()
            check("공모주 목록 렌더", ipo_rows > 3, f"{ipo_rows}건")
            check("지수 스트립 렌더", page.locator("#strip .mini").count() >= 3,
                  f"{page.locator('#strip .mini').count()}개")

            # 공모주 필터: '전체' 클릭 시 건수 증가
            before = ipo_rows
            page.click('#ipo-chips button[data-f="all"]')
            page.wait_for_timeout(250)
            after = page.locator("#ipo-list .row").count()
            check("공모주 필터(전체) 동작", after >= before, f"{before} → {after}")

            # 검색
            page.fill("#ipo-search", "스팩")
            page.wait_for_timeout(250)
            search_rows = page.locator("#ipo-list .row").count()
            page.fill("#ipo-search", "")
            page.wait_for_timeout(200)
            check("공모주 검색 동작", search_rows <= after, f"'스팩' {search_rows}건")

            # ---------- ETF 탭 ----------
            page.click("#tab-etf")
            page.wait_for_timeout(350)
            etf_rows = page.locator("#etf-body tr").count()
            check("ETF 탭 전환·렌더", etf_rows >= 10, f"{etf_rows}행")
            first_yield = page.locator("#etf-body tr").first.inner_text()
            page.click('#etf-cat button[data-v="커버드콜"]')
            page.wait_for_timeout(300)
            cov = page.locator("#etf-body tr").count()
            check("ETF 분류 필터(커버드콜)", 0 < cov < etf_rows, f"{cov}행")
            page.click('#etf-market button[data-v="미국"]')
            page.wait_for_timeout(300)
            us = page.locator("#etf-body tr").count()
            check("ETF 시장 필터(미국)", 0 < us <= cov, f"{us}행")
            page.click('#etf-market button[data-v="all"]')
            page.click('#etf-cat button[data-v="all"]')
            page.wait_for_timeout(250)
            page.click('#etf-table th [data-sort="fee"]')
            page.wait_for_timeout(300)
            fee_sorted = page.locator("#etf-body tr").first.inner_text()
            check("ETF 정렬(보수) 동작", fee_sorted != first_yield, "정렬 결과 변화")

            # ---------- 공시 탭 ----------
            page.click("#tab-disc")
            page.wait_for_timeout(350)
            disc_rows = page.locator("#disc-list .row").count()
            check("공시 탭 전환·렌더", disc_rows > 5, f"{disc_rows}건")
            tag_btn = page.locator('#disc-tags button').nth(1)
            tag_name = tag_btn.inner_text()
            tag_btn.click()
            page.wait_for_timeout(300)
            tagged = page.locator("#disc-list .row").count()
            check("공시 태그 필터", 0 < tagged <= disc_rows, f"{tag_name.strip()} → {tagged}건")
            page.locator('#disc-tags button').first.click()
            page.wait_for_timeout(200)
            page.click('#disc-dir button[data-v="호재"]')
            page.wait_for_timeout(300)
            good = page.locator("#disc-list .row").count()
            check("공시 호재 필터", 0 < good < disc_rows, f"{good}건")
            page.locator('#disc-dir button[data-v="all"]').click()
            page.wait_for_timeout(200)

            # ---------- 시장 탭 ----------
            page.click("#tab-market")
            page.wait_for_timeout(350)
            idx = page.locator("#idx-grid .idx").count()
            check("시장 탭 렌더", idx >= 8, f"{idx}개 지수")
            check("요약 카드 렌더", page.locator("#summary-kv .kv").count() >= 4)

            # 테마 토글
            page.click("#tab-ipo")
            theme_before = page.evaluate("document.documentElement.dataset.theme")
            page.click("#theme-toggle")
            page.wait_for_timeout(250)
            theme_after = page.evaluate("document.documentElement.dataset.theme")
            check("다크/라이트 토글", theme_before != theme_after, f"{theme_before} → {theme_after}")
            page.click("#theme-toggle")

            # 가로 스크롤
            overflow = page.evaluate("document.documentElement.scrollWidth - window.innerWidth")
            check("데스크톱 가로 스크롤 없음", overflow <= 1, f"overflow {overflow}px")

            # 탭별 화면 캡처(검토용) 후 기본 상태로 되돌리고 최종 스크린샷
            page.click("#tab-etf"); page.wait_for_timeout(350)
            page.screenshot(path=str(ROOT / "tmp" / "shot_etf.png"), full_page=False)
            page.click("#tab-disc"); page.wait_for_timeout(350)
            page.screenshot(path=str(ROOT / "tmp" / "shot_disc.png"), full_page=False)
            page.click("#tab-market"); page.wait_for_timeout(300)
            page.screenshot(path=str(ROOT / "tmp" / "shot_market.png"), full_page=False)

            page.click("#tab-ipo")
            page.click('#ipo-chips button[data-f="active"]')
            page.wait_for_timeout(300)
            page.evaluate("window.scrollTo(0, 0)")
            page.wait_for_timeout(200)
            page.screenshot(path=str(out_dir / "invest_pulse_desktop.png"), full_page=True)

            # OG 커버 (1200×630 히어로 영역)
            og_ctx = browser.new_context(viewport={"width": 1200, "height": 630}, locale="ko-KR")
            og = og_ctx.new_page()
            og.goto(target, wait_until="networkidle")
            og.wait_for_timeout(600)
            og.screenshot(path=str(ROOT / "assets" / "og-cover.png"))
            og_ctx.close()

            # ---------- 모바일 ----------
            mctx = browser.new_context(viewport={"width": 390, "height": 844}, device_scale_factor=1,
                                       is_mobile=True, has_touch=True, locale="ko-KR", timezone_id="Asia/Seoul")
            mp = mctx.new_page()
            mconsole, merrors = [], []
            mp.on("console", lambda m: mconsole.append(m.text) if m.type in ("error", "warning") else None)
            mp.on("pageerror", lambda e: merrors.append(str(e)))
            mp.goto(target, wait_until="networkidle")
            mp.wait_for_timeout(700)
            mrows = mp.locator("#ipo-list .row").count()
            check("모바일 공모주 렌더", mrows > 3, f"{mrows}건")
            mover = mp.evaluate("document.documentElement.scrollWidth - window.innerWidth")
            check("모바일 가로 스크롤 없음", mover <= 1, f"overflow {mover}px")
            mp.click("#tab-etf")
            mp.wait_for_timeout(350)
            check("모바일 ETF 탭", mp.locator("#etf-body tr").count() > 5)
            mp.click("#tab-ipo")
            mp.wait_for_timeout(250)
            mp.screenshot(path=str(out_dir / "invest_pulse_mobile.png"), full_page=True)

            ctx.close()
            mctx.close()
            browser.close()

            report["console"] = console + [{"type": "mobile", "text": t} for t in mconsole]
            report["errors"] = page_errors + merrors
            check("콘솔 에러 0건", len(report["console"]) == 0, json.dumps(report["console"], ensure_ascii=False)[:400])
            check("페이지 에러 0건", len(report["errors"]) == 0, json.dumps(report["errors"], ensure_ascii=False)[:400])

    report["ok"] = ok
    report["screenshots"] = {
        "desktop": str(out_dir / "invest_pulse_desktop.png"),
        "mobile": str(out_dir / "invest_pulse_mobile.png"),
        "og": str(ROOT / "assets" / "og-cover.png"),
    }
    REPORT.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\n결과: {'전체 통과' if ok else '실패 항목 있음'} · 리포트 {REPORT}")
    return 0 if ok else 1


class _nullctx:
    def __enter__(self): return self
    def __exit__(self, *a): return False


if __name__ == "__main__":
    raise SystemExit(main())
