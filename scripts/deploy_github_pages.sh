#!/usr/bin/env bash
# GitHub 공개 저장소 생성 + Pages 배포 (한 번만 실행)
#
# 사전 조건
#   1) gh CLI 로그인 상태:  gh auth status
#   2) 토큰에 "repo" 범위가 있어야 저장소 생성이 됩니다.
#      (Pickle 의 GitHub 연결은 저장소 생성 권한이 없어 대신 만들어 드릴 수 없습니다)
#
# 사용법
#   bash scripts/deploy_github_pages.sh              # 저장소 이름: invest-pulse-hub
#   REPO=my-dashboard bash scripts/deploy_github_pages.sh
set -euo pipefail

REPO="${REPO:-invest-pulse-hub}"
OWNER="${OWNER:-$(gh api user --jq .login)}"
DESC="공모주 청약 일정·고배당 ETF 분배율·DART 주요 공시 자동 갱신 대시보드 (서버비 0원, GitHub Pages)"

echo "▸ 대상: ${OWNER}/${REPO}"

if gh repo view "${OWNER}/${REPO}" >/dev/null 2>&1; then
  echo "▸ 저장소가 이미 있습니다. 원격만 연결합니다."
  git remote get-url origin >/dev/null 2>&1 || git remote add origin "https://github.com/${OWNER}/${REPO}.git"
else
  echo "▸ 저장소 생성 + push"
  gh repo create "${REPO}" --public --source=. --remote=origin --push --description "${DESC}"
fi

echo "▸ GitHub Pages 소스를 'GitHub Actions' 로 전환"
if gh api -X POST "repos/${OWNER}/${REPO}/pages" -f build_type=workflow >/dev/null 2>&1; then
  echo "  - Pages 신규 활성화 완료"
else
  gh api -X PUT "repos/${OWNER}/${REPO}/pages" -f build_type=workflow >/dev/null 2>&1 \
    || gh api -X PUT "repos/${OWNER}/${REPO}/pages" -f "source[branch]=main" -f "source[path]=/" >/dev/null
fi

echo "▸ 워크플로 수동 실행 (데이터 수집 + 배포)"
gh workflow run update-market-data.yml -R "${OWNER}/${REPO}" || true

echo
echo "완료 후 1~2분 내 다음 주소에서 열립니다:"
echo "  https://$(echo "${OWNER}" | tr '[:upper:]' '[:lower:]').github.io/${REPO}/"
echo "  Actions: https://github.com/${OWNER}/${REPO}/actions"
