#!/usr/bin/env bash
# 한 줄 배포 — 로컬에서 빌드해 서버로 실어 보내고 블루그린으로 교체한다 (2026-09-05).
#
#   bash scripts/deploy/ship.sh                 # main 에서 · 태그 = v<pyproject 버전> (예: v1.0.0)
#   bash scripts/deploy/ship.sh v1.0.1-rc1      # 태그 지정 (드물게)
#   SWAP=stop_first bash scripts/deploy/ship.sh # 블루그린 대신 옛 슬롯 먼저 내리고 바꾸기(1 GB · 2026-10-15)
#
# ⭐ 4단계(교체)는 **봉 마감 근처를 피해** 시작한다 — 매시 :05 ~ :45 UTC 사이가 아니면 기다린다(SAFE_WINDOW=0 이면 끔).
#    교체에 걸린 마감 봉은 아무도 판정하지 않을 수 있다(1.27.0 · 2026-09-30 실측 · 1H · 4H 마감은 모두 정시).
#
# 왜 레지스트리 없이: 1 GB 서버는 빌드가 안 되고(T47), GHCR 는 private 라 서버에 PAT 가 필요하다.
# `docker save | ssh docker load` 는 둘 다 필요 없다 — 3분쯤 걸리고, 이미지가 서버에 있으면
# `bluegreen.sh` 가 pull 을 건너뛴다. 나중에 PAT 를 두면 `release-images` 워크플로 + pull 로 바꿀 수 있다.
#
# ⛔ .env.live 의 **값**은 건드리지 않는다 (LIVE_ORDERS · 키). IMAGE_TAG 한 줄만 바꾼다.
set -euo pipefail
cd "$(dirname "$0")/../.." || exit 1

# 서버 주소·도메인은 저장소에 두지 않는다 (퍼블릭 저장소 · 2026-09-06) — scripts/ops/host.env 에서 읽는다.
[ -f scripts/ops/host.env ] && . scripts/ops/host.env
HOST="${DEPLOY_HOST:?scripts/ops/host.env 에 DEPLOY_HOST 가 없다 — host.env.example 을 복사해 채운다}"
KEY="${DEPLOY_KEY:-$HOME/.ssh/lightsail-tokyo.pem}"
REMOTE_DIR="${DEPLOY_DIR:-~/updown}"
IMG="ghcr.io/ericsj1998/up_and_down_invest"
SSH="ssh -i $KEY -o BatchMode=yes $HOST"

# 🔴 배포는 main 에서만 (1.0.0 · 2026-09-06). 개발은 dev 에서 갈라 하고 main 으로 합친 뒤 배포한다.
BRANCH="$(git rev-parse --abbrev-ref HEAD)"
if [ "$BRANCH" != "main" ] && [ "${ALLOW_BRANCH:-0}" != "1" ]; then
  echo "ERROR: 배포는 main 에서만 한다 (지금 $BRANCH). 정말 필요하면 ALLOW_BRANCH=1"; exit 1
fi

# 태그 = 버전 (semver · CHANGELOG.md). pyproject.toml 의 version 이 단일 출처다.
# 같은 태그가 이미 있으면 거절한다 — 배포 = 버전을 올린 커밋 (무엇이 떠 있는지 = 태그).
TAG="${1:-}"
if [ -z "$TAG" ]; then
  TAG="v$(grep -m1 -E '^version = ' pyproject.toml | sed -E 's/version = "(.*)"/\1/')"
fi
if git rev-parse -q --verify "refs/tags/$TAG" >/dev/null; then
  echo "ERROR: 태그 $TAG 가 이미 있다 — pyproject.toml 의 version 을 올리고 CHANGELOG.md 에 적는다"; exit 1
fi
echo "=== ship $TAG → $HOST"

echo "=== 0) 작업 트리가 깨끗한가 (배포 = 커밋된 것만)"
# 추적 파일의 변경만 본다 — 추적 안 된 파일(예: 루트에 둔 이미지)은 .dockerignore 화이트리스트 밖이라 이미지에 안 들어간다.
if [ -n "$(git status --porcelain --untracked-files=no)" ]; then
  echo "ERROR: 커밋 안 된 변경이 있다 — 배포는 커밋된 상태에서만 한다"; git status --short --untracked-files=no | head; exit 1
fi

# 🔴 플레이북 버전 = 배포 버전 (사용자 2026-11-20 "배포될 때마다 플레이북 갱신 · 버전 관리").
#    마스터 매매법 문서 첫 줄에 "(<태그> · …)" 가 있고 문서의 판 기록 표에 "| <태그> |" 줄이 있어야 한다.
#    문서는 비공개 저장소에만 있다 — 없으면(공개본) 건너뛴다. 급할 때만 PLAYBOOK_CHECK=0(그때도 배포 뒤 바로 고친다).
PLAYBOOK=docs/strategy/live_trading_logic.md
if [ "${PLAYBOOK_CHECK:-1}" = "1" ] && [ -f "$PLAYBOOK" ]; then
  if ! head -1 "$PLAYBOOK" | grep -qF "($TAG "; then
    echo "ERROR: 플레이북 첫 줄 버전이 $TAG 가 아니다 — $PLAYBOOK 머리 · 판 기록을 이 배포로 갱신한다(CLAUDE.md 배포 규칙)"; head -1 "$PLAYBOOK"; exit 1
  fi
  if ! grep -qF "| $TAG |" "$PLAYBOOK"; then
    echo "ERROR: 플레이북 판 기록 표에 $TAG 줄이 없다 — 무엇이 바뀌었나 · 근거 · 옛 판을 한 줄로 적는다"; exit 1
  fi
fi

# ⛔ Docker Desktop 연동이 끊기면 WSL 의 `docker` 는 안내문만 찍고 **0 을 돌려준다** — 빌드가 된 척
#    스크립트가 조용히 끝난다 (2026-09-05 실측). 데몬에 실제로 붙는지 먼저 본다.
docker info >/dev/null 2>&1 || { echo "ERROR: docker 데몬에 붙을 수 없다 — Docker Desktop 이 꺼져 있거나 WSL 연동이 끊겼다"; exit 1; }

# 🔴 두 엔진의 갭 관문 (T233 · 2026-09-09). 세션 저장소 vs 연구 저장소(E1) 부호가 다르거나 크기 승수가 죽어 있으면(🔴) 배포하지 않는다 —
#    채택 매매법이 실계좌 엔진에서 반대 부호로 도는 것을 화면에 얹은 채 내보낸 사고(T232)의 재발 방지. 저장소가 없으면 도구가 건너뛴다.
if [ "${SKIP_GAP_CHECK:-0}" != "1" ]; then
  # 파이프 뒤의 종료 코드는 grep 의 것이라 변수에 받아서 본다.
  if ! GAP_OUT=$(uv run python scripts/build/engine_gap.py --strict 2>&1); then
    echo "$GAP_OUT" | grep -v registry; echo "ERROR: 엔진 갭 🔴 — T232/T233 을 보고 원인을 적은 뒤 SKIP_GAP_CHECK=1 로만 넘긴다"; exit 1
  fi
  echo "$GAP_OUT" | grep -v registry
fi
echo "=== 0b) 자료 출처 키 동기화 (허용 목록 · 서버에 없을 때만 · 값은 안 찍는다)"
# 사용자 2026-09-14 "배포할 때 자동으로". 덮어쓰기 없음 · LIVE_ORDERS·거래소 키는 여전히 사람이.
bash scripts/ops/sync_env_keys.sh

echo "=== 1) 빌드 (app · web — web 은 라벨 탭 없음)"
docker build -q -t "$IMG/app:$TAG" . >/dev/null
docker build -q -t "$IMG/web:$TAG" web >/dev/null

echo "=== 2) 배포 파일 동기화 (compose · scripts/deploy · Makefile)"
rsync -az -e "ssh -i $KEY -o BatchMode=yes" --exclude ".env*" docker/ "$HOST:$REMOTE_DIR/docker/"
rsync -az -e "ssh -i $KEY -o BatchMode=yes" scripts/deploy/ "$HOST:$REMOTE_DIR/scripts/deploy/"
rsync -az -e "ssh -i $KEY -o BatchMode=yes" Makefile "$HOST:$REMOTE_DIR/"

echo "=== 3) 이미지 전송"
docker save "$IMG/app:$TAG" "$IMG/web:$TAG" | gzip -1 | $SSH "nice -n 19 gunzip | nice -n 19 docker load" | tail -2

if [ "${SAFE_WINDOW:-1}" = "1" ]; then
  while :; do
    m=$((10#$(date -u +%M)))
    if [ "$m" -ge 5 ] && [ "$m" -le 45 ]; then break; fi
    echo "   봉 마감 근처(:$(date -u +%M) UTC) — 교체는 :05 ~ :45 에만 · 30초 뒤 다시 본다"
    sleep 30
  done
fi

if [ "${SWAP:-bluegreen}" = "stop_first" ]; then
  # 🔴 마이그레이션을 안 돈다 — 새 revision 이 없는 배포에만 쓴다(swap_stop_first.sh 머리말).
  #    포지션이 있으면 내려가 있는 몇 분 동안 손절은 거래소 조건부 주문만 지킨다(사람이 알고 고른 것).
  echo "=== 4) IMAGE_TAG 갱신 · 멈추고 바꾸기(옛 슬롯 먼저) · $(date -u +%H:%M:%SZ)"
  OLD_TAG=$($SSH "grep -E '^IMAGE_TAG=' $REMOTE_DIR/.env.live | cut -d= -f2-")
  echo "   이전 IMAGE_TAG=$OLD_TAG (되돌림: 이 값으로 .env.live 를 고치고 swap_stop_first.sh)"
  scp -q -i "$KEY" scripts/ops/swap_stop_first.sh "$HOST:/tmp/swap_stop_first.sh"
  if ! $SSH "cd $REMOTE_DIR && sed -i \"s/^IMAGE_TAG=.*/IMAGE_TAG=$TAG/\" .env.live && bash /tmp/swap_stop_first.sh" 2>&1 | grep -vE "variable is not set|^#[0-9]+ "; then
    echo "ERROR: 멈추고 바꾸기 실패 — 서버 상태를 보고(status.sh) 이전 태그 $OLD_TAG 로 되돌린다"; exit 1
  fi
else
  echo "=== 4) IMAGE_TAG 갱신 · 블루그린"
  $SSH "cd $REMOTE_DIR && sed -i \"s/^IMAGE_TAG=.*/IMAGE_TAG=$TAG/\" .env.live && ENV=live IMAGE_TAG=$TAG bash scripts/deploy/bluegreen.sh" 2>&1 | grep -vE "variable is not set|^#[0-9]+ "
fi

echo "=== 5) 태그를 git 에 남긴다 (무엇이 떠 있는지 = 태그)"
git tag "$TAG" >/dev/null && git push -q origin "$TAG" && echo "tag $TAG pushed"

echo "=== 6) 밖에서 확인"
curl -s -o /dev/null -w "https health: %{http_code}\n" --max-time 20 "https://${PUBLIC_DOMAIN:?scripts/ops/host.env 에 PUBLIC_DOMAIN 이 없다}/api/health"
echo "✅ $TAG 배포 완료"

# 🔴 T310 R1(2026-09-26) — 옛 이미지를 남기면 배포마다 약 730 MB 씩 디스크가 찬다(89% 까지 갔다).
#    버전 태그 최신 2개(방금 판 + 되돌림용 하나)와 컨테이너가 쓰는 이미지만 남긴다 · 강제 삭제 없음.
echo "=== 7) 옛 이미지 정리 (PRUNE=1 일 때만 · 최신 2개 · 쓰는 중인 것은 남김)"
if [ "${PRUNE:-0}" = "1" ]; then
  $SSH "cd $REMOTE_DIR && KEEP=2 bash scripts/deploy/prune_images.sh" || echo "⚠️ 이미지 정리 실패 — 배포는 끝났다 · 손으로: bash scripts/ops/remote.sh scripts/deploy/prune_images.sh"
else
  echo "건너뜀 — PRUNE=1 이면 지금 · 아니면 조용한 시각에: bash scripts/ops/remote.sh scripts/deploy/prune_images.sh"
fi

# 배포 뒤 점검은 **부르는 법만 찍는다**(자동으로 안 부른다 · 사용자 결정 2026-12-07 · T1222 §9 ①) —
#    기동 직후에는 정시(:00)에만 값을 받는 입력을 아직 못 봐 통과가 반쪽이고, 점검의 ⛔ 이 배포 실패처럼
#    보이면 되돌릴지 헷갈린다. 배포 흐름 · 끝 값은 그대로다.
echo "=== 8) 배포 뒤 점검(손으로 · 읽기 전용)"
echo "지금 한 번: make post-deploy-check   (= bash scripts/ops/remote.sh scripts/ops/post_deploy_check.sh $TAG)"
echo "발동 정시(:00)가 지난 뒤(:10 쯤) 한 번 더 — 정시에만 값을 받는 입력은 그때 보인다"
