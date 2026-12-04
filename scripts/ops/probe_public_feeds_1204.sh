#!/usr/bin/env bash
# 서버에서 공개 자료 주소(키 없음)의 응답 · 크기만 확인한다(읽기만 · 앱 · DB 안 건드림 · 임시 파일 지움).
# 엔진 작업들이 받는 공개 주소(공지 목록 · 선물 종목 정보 · 1H 봉 · 정산 펀딩 · 공급 일정 · 코인 목록)를 하나씩 · 끝에 호스트 메모리.
#   bash scripts/ops/remote.sh scripts/ops/probe_public_feeds_1204.sh
set -u
hit() {  # 이름 · 주소 · 셀 낱말
  local name=$1 url=$2 word=${3:-}
  local f=/tmp/probe_feed_$$.out code n=""
  code=$(curl -s -o "$f" -w '%{http_code}' --max-time 25 "$url")
  [ -n "$word" ] && n=" · '$word' $(grep -o "$word" "$f" | wc -l) 건"
  echo "$name · http $code · 바이트 $(wc -c < "$f")$n"
  rm -f "$f"
}
hit "공지 목록(바이낸스 CMS 161)" "https://www.binance.com/bapi/composite/v1/public/cms/article/list/query?type=1&pageNo=1&pageSize=3&catalogId=161" '"releaseDate"'
hit "선물 종목 정보(fapi exchangeInfo)" "https://fapi.binance.com/fapi/v1/exchangeInfo" '"onboardDate"'
hit "선물 1H 봉(fapi klines BTCUSDT)" "https://fapi.binance.com/fapi/v1/klines?symbol=BTCUSDT&interval=1h&limit=3" '\],\['
hit "정산 펀딩(fapi fundingRate BTCUSDT)" "https://fapi.binance.com/fapi/v1/fundingRate?symbol=BTCUSDT&limit=3" '"fundingRate"'
hit "펀딩 보관 목록(data.binance.vision S3)" "https://s3-ap-northeast-1.amazonaws.com/data.binance.vision?delimiter=/&prefix=data/futures/um/monthly/fundingRate/" '<CommonPrefixes>'
hit "공급 일정 목록(DefiLlama datasets)" "https://defillama-datasets.llama.fi/emissionsProtocolsList" '"'
hit "코인 목록(CoinGecko coins/list)" "https://api.coingecko.com/api/v3/coins/list" '"id"'
echo "메모리(호스트) · $(free -m | awk '/^Mem:/ {print "쓴 "$3" MB · 남은 "$7" MB / "$2" MB"}') · 스왑 $(free -m | awk '/^Swap:/ {print $3" / "$2" MB"}')"
TZ=Asia/Seoul date '+%m-%d %H:%M KST'
