#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
index.html 안의 내장 스냅샷(FALLBACK_DATA) 블록을 data/market_data.json 최신 내용으로 갱신한다.

용도: GitHub Pages 가 내려가거나, 파일을 직접 열어(file://) fetch 가 막히는 경우에도
      대시보드가 최근 실측 데이터로 그려지도록 하기 위한 장치.

사용법
  python scripts/embed_fallback.py                 # 기본 index.html 갱신
  python scripts/embed_fallback.py --html path     # 다른 파일 지정
  python scripts/embed_fallback.py --dry-run       # 결과만 확인
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DATA = ROOT / "data" / "market_data.json"
DEFAULT_HTML = ROOT / "index.html"
START = "<!-- FALLBACK_DATA_START -->"
END = "<!-- FALLBACK_DATA_END -->"

MAX_IPO = 24
MAX_DISC = 40


def trim(payload: dict) -> dict:
    """파일 크기를 줄이기 위해 스냅샷에는 핵심만 담는다."""
    ipo = payload.get("ipo_calendar", []) or []
    active = [x for x in ipo if x.get("status") in ("upcoming", "open", "awaiting_price", "closed")]
    listed = [x for x in ipo if x.get("status") == "listed"]
    listed.sort(key=lambda x: x.get("listing_date") or "", reverse=True)
    picked = (active + listed)[:MAX_IPO]

    disc = (payload.get("disclosures", []) or [])[:MAX_DISC]

    etfs = []
    for e in payload.get("dividend_etfs", []) or []:
        e = dict(e)
        e.pop("spark", None)  # 스냅샷에서는 추세선 생략 (용량)
        etfs.append(e)

    out = {
        "schema_version": payload.get("schema_version"),
        "generated_at": payload.get("generated_at"),
        "generated_at_utc": payload.get("generated_at_utc"),
        "generator": payload.get("generator"),
        "snapshot": True,
        "stats": payload.get("stats"),
        "source_status": payload.get("source_status"),
        "market_summary": payload.get("market_summary", []),
        "ipo_calendar": picked,
        "dividend_etfs": etfs,
        "disclosures": disc,
    }
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default=str(DEFAULT_DATA))
    ap.add_argument("--html", default=str(DEFAULT_HTML))
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)

    data_path, html_path = Path(args.data), Path(args.html)
    if not data_path.exists():
        print(f"! 데이터 파일이 없습니다: {data_path}", file=sys.stderr)
        return 1
    payload = json.loads(data_path.read_text(encoding="utf-8"))
    snap = trim(payload)
    blob = json.dumps(snap, ensure_ascii=False, separators=(",", ":"))

    html = html_path.read_text(encoding="utf-8")
    if START not in html or END not in html:
        print("! index.html 에서 FALLBACK_DATA 마커를 찾지 못했습니다.", file=sys.stderr)
        return 1
    pattern = re.compile(re.escape(START) + r".*?" + re.escape(END), re.S)
    new_block = f"{START}\n{blob}\n{END}"
    new_html = pattern.sub(lambda m: new_block, html, count=1)

    if args.dry_run:
        print(f"dry-run: {len(blob)/1024:.1f} KB 스냅샷, {len(snap['ipo_calendar'])} IPO / "
              f"{len(snap['dividend_etfs'])} ETF / {len(snap['disclosures'])} 공시")
        return 0

    html_path.write_text(new_html, encoding="utf-8")
    print(f"내장 스냅샷 갱신: {html_path.name} ({len(blob)/1024:.1f} KB, "
          f"IPO {len(snap['ipo_calendar'])} / ETF {len(snap['dividend_etfs'])} / 공시 {len(snap['disclosures'])})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
