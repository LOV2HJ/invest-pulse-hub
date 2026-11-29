# 📈 인베스트 펄스 (Invest Pulse Hub)

공모주 청약 일정 · 고배당/커버드콜 ETF 분배율 · DART 주요 공시를 **매일 자동으로 갱신**하는 정적 투자 대시보드입니다.
서버 비용 0원 — **GitHub Pages(호스팅) + GitHub Actions(수집·배포)** 만으로 동작합니다.

- 라이브: https://lov2hj.github.io/invest-pulse-hub/
- 갱신 시각: 매일 **08:00 / 16:00 (KST)** + 수동 실행(`workflow_dispatch`)
- 외부 라이브러리·CDN 없음 (HTML/CSS/JS 단일 파일, 오프라인에서도 열림)

## 화면 구성

| 탭 | 내용 | 필터 |
| --- | --- | --- |
| ① 공모주 청약 캘린더 | 청약일, 수요예측 일정, 희망 공모가 밴드·확정 공모가, 청약 경쟁률, 주간사, 상장일·공모가 대비 수익률 | 청약 예정·진행 / 수요예측 진행 / 이번 주 / 이번 달 / 최근 상장 / 전체 + 검색 |
| ② 고배당 ETF 비교 | 국내 12 + 미국 10종의 **TTM 분배율**(최근 1년 실제 분배금 ÷ 현재가), 배당주기, 총보수, 최근 분배금, 현재가, 30일 추세 | 시장(국내/미국), 분류(고배당/배당성장/커버드콜), 검색, 컬럼 정렬 |
| ③ 주요 공시 레이더 | 유상증자, CB·BW, 자사주 취득/소각/처분, 무상증자·감자, 최대주주, 수주, 합병·분할, 리스크 공시 | 호재/주의/중립, 태그, 검색 |
| ④ 관심 시장 요약 | KOSPI·KOSDAQ·KOSPI200, S&P500·나스닥·다우, 원/달러, 미 10년물, WTI, 금 + 광고·제휴 슬롯 | – |

다크/라이트 토글, 모바일 반응형, 키보드 접근(탭 이동) 지원.

## 데이터 출처

| 섹션 | 출처 | 방식 |
| --- | --- | --- |
| 공모주 | [38커뮤니케이션](https://www.38.co.kr/html/fund/?o=k) 청약일정 · 수요예측 일정 · 신규상장 | HTML 파싱(EUC-KR) |
| ETF 시세 | [네이버금융 ETF 전종목](https://finance.naver.com/sise/etf.naver) | JSON API |
| ETF 분배금·보수 | Yahoo Finance chart(배당 이벤트) · quoteSummary(총보수) | JSON API |
| 공시 | [금융감독원 DART 최근공시](https://dart.fss.or.kr/dsac001/mainAll.do) | HTML 파싱(최근 5영업일) |
| 국내 지수 | 네이버금융 지수 API + fchart(30일 추세) | JSON / XML |
| 해외 지수·환율·금리 | Yahoo Finance | JSON API |

> 국내 상장 ETF의 **총보수**는 운용사 공시 값(2026-11 확인)을 `scripts/fetch_market_data.py` 의 `KR_ETFS` 설정에 넣어 두었습니다.
> 보수가 바뀌면 그 값만 수정하면 됩니다. 해외 ETF 보수는 Yahoo fundamentals 에서 매 실행 시 가져옵니다.

## 구조

```
invest-pulse-hub/
├─ index.html                     대시보드 (CSS/JS 인라인, 내장 오프라인 스냅샷 포함)
├─ 404.html · robots.txt · sitemap.xml · ads.txt · .nojekyll
├─ assets/og-cover.png            OG 이미지 (1200×630)
├─ data/market_data.json          수집 결과 (Actions 가 자동 커밋)
├─ scripts/
│  ├─ fetch_market_data.py        수집기 (4개 섹션 + 폴백)
│  ├─ embed_fallback.py           index.html 내장 스냅샷 갱신
│  └─ verify_dashboard.py         헤드리스 Chromium 검증 (탭·필터·콘솔에러·스크린샷)
├─ requirements.txt
└─ .github/workflows/update-market-data.yml
```

## 로컬 실행

```bash
pip install -r requirements.txt
python scripts/fetch_market_data.py        # data/market_data.json 생성
python scripts/embed_fallback.py           # index.html 내장 스냅샷 갱신(선택)
python -m http.server 8000                 # http://localhost:8000
```

검증(Chromium 필요):

```bash
python scripts/verify_dashboard.py --chrome /path/to/chrome --out-dir ../downloads
```

## 데이터 스키마 (요약)

```jsonc
{
  "schema_version": "1.0.0",
  "generated_at": "2026-11-29T23:57:51+09:00",
  "source_status": { "ipo_calendar": {"status": "ok", "count": 35}, "...": {} },
  "market_summary": [{"id":"KOSPI","label":"코스피","value":4915.68,"change_pct":4.34,"spark":[...]}],
  "ipo_calendar":   [{"name":"...","subscription_start":"2026-12-17","demand_start":"2026-12-08",
                      "price_confirmed":null,"price_band_low":22800,"price_band_high":28000,"underwriters":["NH투자증권"]}],
  "dividend_etfs":  [{"code":"279530","market":"KR","yield_ttm_pct":5.19,"dist_frequency":"월배당","fee_pct":0.3}],
  "disclosures":    [{"corp":"...","report":"주요사항보고서(유상증자결정)","tags":["유상증자"],"sentiment":"주의","url":"..."}],
  "stats": {"ipo_upcoming":15,"etf_count":22,"disclosure_count":140,"all_ok":true}
}
```

## 장애 대응(폴백) 설계

1. 섹션별로 수집을 격리 — 한 사이트가 막히거나 구조가 바뀌어도 나머지는 정상 갱신.
2. 실패한 섹션은 **직전 실행의 실측 데이터**로 대체하고 `source_status.status = "fallback"` + `fallback_from` 을 남김.
3. `index.html` 에는 마지막 성공 데이터의 축약본이 내장되어 있어, `data/market_data.json` 을 못 읽어도(file://, Pages 장애, 네트워크 없음) 화면이 그대로 뜨고 상단에 스냅샷 안내 배너가 나옴.
4. 모든 값에 출처와 기준시각을 함께 저장 — 화면 상단 "데이터 기준" 배지와 섹션별 출처 배지로 표시.

## 수익화 슬롯

- 상단 배너 / ETF 표 하단 / 시장 탭 사이드 — 3개 광고 슬롯
- 시장 탭 제휴 카드(증권사 계좌 개설 등)
- AdSense 승인 후 `index.html` 의 `CONFIG.adsense` 에 `client`(ca-pub-…)와 슬롯 ID를 넣으면 스크립트가 자동 삽입됩니다. 값이 비어 있으면 아무 요청도 보내지 않아 콘솔 에러가 없습니다.
- `ads.txt` 의 주석을 풀고 게시자 ID를 채워 주세요.

## 배포

1. GitHub 에 `invest-pulse-hub` 공개 저장소 생성 후 push
2. **Settings → Pages → Source: GitHub Actions** 로 설정
3. Actions 탭에서 `시장 데이터 자동 갱신 · GitHub Pages 배포` 워크플로를 한 번 수동 실행
4. 이후 매일 08:00 / 16:00(KST) 자동 갱신 · 자동 배포

## 면책

정보 제공 목적의 대시보드이며 투자 권유가 아닙니다. 공모주 일정·공시 원문은 38커뮤니케이션과 DART에서 최종 확인하세요. 분배율·수익률은 과거 데이터입니다.

## 라이선스

MIT
