"""
네이버 플레이스 크롤러 - Apollo State 파싱 방식

핵심 원리:
  네이버 플레이스 페이지가 React/Apollo 앱으로,
  JS 실행 후 window.__APOLLO_STATE__ 에 모든 데이터를 직렬화해 넣습니다.
  이 안에 식당 정보, 메뉴, 방문자 리뷰(텍스트+이미지URL+동영상trailerUrl)가
  review ID 기준으로 이미 묶여 있어 별도 매핑 없이 동기화됩니다.

── 깨졌을 때 수리 가이드 ───────────────────────────────────────────
STEP 1) 페이지 자체가 열리지 않거나 429/403 응답
  → check_step1_page_access() 에서 감지
  → BASE_URL 변수의 도메인/경로 구조를 확인하세요.
    현재: pcmap.place.naver.com/restaurant/{id}/home
    브라우저에서 직접 열어 리다이렉트 목적지를 확인 후 BASE_URL 수정.

STEP 2) 페이지는 열리는데 Apollo State가 없음
  → check_step2_apollo_state() 에서 감지
  → 브라우저 개발자도구 > Console 에서:
      Object.keys(window).filter(k => k.includes('STATE') || k.includes('APOLLO'))
    로 새 변수명을 찾아 APOLLO_STATE_PATTERNS 리스트에 추가.

STEP 3) Apollo State는 있는데 식당/메뉴/리뷰 키가 없음
  → check_step3_key_prefixes() 에서 감지
  → 실제 키 prefix 목록을 출력해 줍니다.
    PLACE_PREFIX / MENU_PREFIX / REVIEW_PREFIX 상수를 새 값으로 수정.

STEP 4) 리뷰는 있는데 이미지/동영상 필드가 없음
  → check_step4_media_fields() 에서 감지
  → 샘플 리뷰의 전체 키를 출력해 줍니다.
    MEDIA_KEY / VIDEO_TYPE_VALUE / TRAILER_URL_KEY 상수를 수정.

STEP 5) 동영상 URL(trailerUrl)이 만료됨
  → trailer_url 의 exp= 파라미터가 현재 시각보다 과거이면 경고.
  → 재크롤링하면 새 서명 URL을 받을 수 있습니다.
─────────────────────────────────────────────────────────────────────
"""

import json
import re
import sys
import time
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlparse

from playwright.sync_api import sync_playwright

# ── 수정 포인트 상수 ─────────────────────────────────────────────
REVIEW_N  = 10


def parse_place_id(raw: str) -> str:
    """
    다양한 입력 형식에서 네이버 플레이스 ID를 추출합니다.

    지원 형식:
      - 숫자 ID           : "36090522"
      - 네이버 지도 URL   : https://map.naver.com/p/search/.../place/36090522
      - 검색 리다이렉트 URL: https://search.naver.com/...&i=36090522&u=...place/36090522...
      - pcmap URL         : https://pcmap.place.naver.com/restaurant/36090522/home
      - m.place URL       : https://m.place.naver.com/restaurant/36090522/home
    """
    raw = raw.strip()

    # 순수 숫자 ID
    if raw.isdigit():
        return raw

    # URL에서 /place/{id} 또는 /restaurant/{id} 패턴 추출
    m = re.search(r'/(?:place|restaurant|store|pharmacy|hospital)/(\d+)', raw)
    if m:
        return m.group(1)

    # 쿼리스트링 &i={id} 패턴 (search.naver.com 리다이렉트 URL)
    m = re.search(r'[?&]i=(\d+)', raw)
    if m:
        return m.group(1)

    raise ValueError(
        f"플레이스 ID를 파싱할 수 없습니다: {raw!r}\n"
        "지원 형식: 숫자 ID, 네이버 지도 URL, pcmap URL, 검색 리다이렉트 URL"
    )

# STEP 2: 변수명 변경 시 패턴 추가
APOLLO_STATE_PATTERNS = [
    r'window\.__APOLLO_STATE__\s*=\s*(\{)',
    r'window\.__PLACE_STATE__\s*=\s*(\{)',    # 대비용 후보
    r'window\.__DATA__\s*=\s*(\{)',            # 대비용 후보
]

# STEP 3: 키 prefix 변경 시 수정
PLACE_PREFIX  = 'PlaceDetailBase:'
MENU_PREFIX   = 'Menu:'
REVIEW_PREFIX = 'VisitorReview:'
AUTHOR_PREFIX = 'VisitorReviewAuthor:'

# STEP 4: 미디어 필드명 변경 시 수정
MEDIA_KEY        = 'media'
VIDEO_TYPE_VALUE = 'video'
TRAILER_URL_KEY  = 'trailerUrl'
IMAGE_THUMB_KEY  = 'thumbnail'

UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)


# ════════════════════════════════════════════════════════════════
# 진단 함수들
# ════════════════════════════════════════════════════════════════

def check_step1_page_access(html: str, url: str) -> bool:
    """STEP 1: 페이지 접근 가능 여부 확인."""
    # 네이버 봇 차단 페이지 특징 문자열
    blocked_signals = [
        '서비스 이용이 제한되었습니다',
        '비정상적인 접근',
        '과도한 접근',
    ]
    for sig in blocked_signals:
        if sig in html:
            print(f"\n❌ [STEP 1 실패] 네이버가 요청을 차단했습니다.")
            print(f"   감지 문자열: '{sig}'")
            print(f"   → 잠시 후 재시도하거나 User-Agent를 변경하세요.")
            print(f"   → 또는 BASE_URL 구조가 바뀌었는지 브라우저에서 직접 확인하세요: {url}")
            return False

    if len(html) < 2000:
        print(f"\n❌ [STEP 1 실패] HTML이 너무 짧습니다 ({len(html)}자).")
        print(f"   → 페이지가 정상 로드되지 않았을 수 있습니다.")
        print(f"   → 브라우저에서 직접 열어 확인: {url}")
        return False

    print(f"  ✅ STEP 1 OK  HTML {len(html):,}자 수신")
    return True


def check_step2_apollo_state(html: str, state: dict) -> bool:
    """STEP 2: Apollo State 추출 성공 여부 확인."""
    if state:
        print(f"  ✅ STEP 2 OK  Apollo State 키 {len(state)}개")
        return True

    print(f"\n❌ [STEP 2 실패] window.__APOLLO_STATE__ 를 찾지 못했습니다.")

    # 현재 HTML에 있는 window.* 변수 후보 탐색
    candidates = re.findall(r'window\.(__\w+__)\s*=\s*\{', html)
    if candidates:
        print(f"   → HTML에서 발견된 window 변수 후보: {list(set(candidates))}")
        print(f"   → APOLLO_STATE_PATTERNS 리스트에 해당 패턴을 추가하세요.")
    else:
        print(f"   → HTML에 window.__*__ 형태의 변수가 없습니다.")
        print(f"   → 네이버가 SSR 방식을 변경했을 수 있습니다.")
        print(f"   → 브라우저 개발자도구 Console에서 실행:")
        print(f"       Object.keys(window).filter(k => k.includes('STATE') || k.includes('APOLLO'))")
    return False


def check_step3_key_prefixes(state: dict) -> bool:
    """STEP 3: 필수 키 prefix 존재 여부 확인."""
    from collections import Counter
    prefixes = Counter(k.split(':')[0] for k in state)

    has_place  = any(k.startswith(PLACE_PREFIX)  for k in state)
    has_menu   = any(k.startswith(MENU_PREFIX)   for k in state)
    has_review = any(k.startswith(REVIEW_PREFIX) for k in state)

    all_ok = has_place and has_review
    status = "✅" if all_ok else "❌"

    print(f"\n  {status} STEP 3  키 prefix 현황:")
    print(f"    {PLACE_PREFIX}  → {'있음' if has_place  else '❌ 없음'}")
    print(f"    {MENU_PREFIX}   → {'있음' if has_menu   else '⚠️  없음 (메뉴 탭 미로드)'}")
    print(f"    {REVIEW_PREFIX} → {'있음' if has_review else '❌ 없음'}")

    if not all_ok:
        print(f"\n   실제 존재하는 prefix 목록 (상위 15개):")
        for prefix, cnt in prefixes.most_common(15):
            print(f"    {prefix}: {cnt}개")
        print(f"\n   → PLACE_PREFIX / MENU_PREFIX / REVIEW_PREFIX 상수를 위 목록 기준으로 수정하세요.")
        return False
    return True


def check_step4_media_fields(reviews_raw: list) -> bool:
    """STEP 4: 미디어 필드 존재 여부 확인."""
    if not reviews_raw:
        print(f"\n❌ [STEP 4 실패] 리뷰 항목이 0개입니다.")
        return False

    sample = reviews_raw[0]
    has_media = MEDIA_KEY in sample
    media_items = sample.get(MEDIA_KEY) or []

    video_items = [m for m in media_items if m.get('type') == VIDEO_TYPE_VALUE]
    has_trailer = any(m.get(TRAILER_URL_KEY) for m in video_items)

    if not has_media:
        print(f"\n❌ [STEP 4 실패] 리뷰에 '{MEDIA_KEY}' 필드가 없습니다.")
        print(f"   샘플 리뷰의 전체 키: {list(sample.keys())}")
        print(f"   → MEDIA_KEY 상수를 위 키 중 미디어를 담은 것으로 변경하세요.")
        return False

    if media_items and not has_trailer:
        # 동영상은 있는데 trailerUrl 키가 바뀐 경우
        if video_items:
            print(f"\n⚠️  [STEP 4 경고] 동영상 media는 있으나 '{TRAILER_URL_KEY}' 필드가 비어있습니다.")
            print(f"   샘플 동영상 media 키: {list(video_items[0].keys())}")
            print(f"   → TRAILER_URL_KEY 상수를 위 키 중 mp4 URL을 담은 것으로 변경하세요.")

    print(f"  ✅ STEP 4 OK  media 필드 확인 완료")
    return True


def check_step5_url_expiry(reviews: list):
    """STEP 5: trailerUrl 만료 여부 경고."""
    now_ts = int(time.time())
    expired = []
    for rv in reviews:
        for vid in rv.get('videos', []):
            url = vid.get('trailer_url', '')
            qs  = parse_qs(urlparse(url).query)
            # hdnts=exp=1234~acl=...~hmac=... 형태 파싱
            hdnts = qs.get('hdnts', [''])[0]
            m = re.search(r'exp=(\d+)', hdnts)
            if m and int(m.group(1)) < now_ts:
                expired.append(rv['author'].get('nickname', ''))

    if expired:
        print(f"\n⚠️  [STEP 5] 만료된 동영상 URL이 {len(expired)}개 있습니다.")
        print(f"   해당 리뷰어: {list(set(expired))}")
        print(f"   → 재크롤링하면 새 서명 URL을 받을 수 있습니다.")
    else:
        print(f"  ✅ STEP 5 OK  동영상 URL 유효 (미만료)")


# ════════════════════════════════════════════════════════════════
# 핵심 로직
# ════════════════════════════════════════════════════════════════

def extract_apollo_state(html: str) -> dict:
    """APOLLO_STATE_PATTERNS 순서대로 시도해 첫 번째 성공한 State 반환."""
    for pattern in APOLLO_STATE_PATTERNS:
        m = re.search(pattern, html, re.S)
        if not m:
            continue
        # '{' 시작 위치부터 중괄호 depth 추적으로 정확한 끝 탐색
        start = m.start(1)
        depth, end = 0, 0
        for i, ch in enumerate(html[start:], start):
            if ch == '{':
                depth += 1
            elif ch == '}':
                depth -= 1
                if depth == 0:
                    end = i + 1
                    break
        raw = html[start:end]
        try:
            return json.loads(raw)
        except Exception as e:
            print(f"  [JSON 파싱 오류] pattern={pattern!r}: {e}", file=sys.stderr)
    return {}


def resolve_ref(obj, state: dict, depth=0):
    if depth > 5:
        return obj
    if isinstance(obj, dict):
        if '__ref' in obj:
            return resolve_ref(state.get(obj['__ref'], {}), state, depth + 1)
        return {k: resolve_ref(v, state, depth + 1) for k, v in obj.items()}
    if isinstance(obj, list):
        return [resolve_ref(v, state, depth + 1) for v in obj]
    return obj


def review_sort_key(rv: dict):
    dt_str = rv.get('representativeVisitDateTime') or rv.get('created') or ''
    try:
        return datetime.fromisoformat(dt_str.replace('Z', '+00:00'))
    except Exception:
        return datetime.min.replace(tzinfo=timezone.utc)


def load_page(page, url: str, wait_ms: int = 3000) -> str:
    print(f"  탐색: {url}")
    page.goto(url, wait_until="domcontentloaded", timeout=30000)
    try:
        page.wait_for_load_state("networkidle", timeout=10000)
    except Exception:
        pass
    page.wait_for_timeout(wait_ms)
    return page.content()


def parse(state: dict) -> dict:
    # 식당 기본 정보
    place_raw = next(
        (v for k, v in state.items() if k.startswith(PLACE_PREFIX)), {}
    )
    restaurant = {
        'name':          place_raw.get('name', ''),
        'address':       place_raw.get('roadAddress') or place_raw.get('address', ''),
        'phone':         place_raw.get('phone') or place_raw.get('virtualPhone', ''),
        'category':      place_raw.get('category', ''),
        'rating':        place_raw.get('visitorReviewsScore', ''),
        'total_reviews': place_raw.get('visitorReviewsTotal', ''),
        'conveniences':  place_raw.get('conveniences', []),
    }

    # 메뉴
    menu_keys = sorted(
        (k for k in state if k.startswith(MENU_PREFIX)),
        key=lambda k: state[k].get('index', 999)
    )
    menus = [
        {
            'name':        m.get('name', ''),
            'price':       m.get('price', ''),
            'description': m.get('description', ''),
            'recommend':   m.get('recommend', False),
            'images':      m.get('images', []),
        }
        for k in menu_keys
        for m in [state[k]]
    ]

    # 방문자 리뷰
    reviews_raw = [
        resolve_ref(v, state)
        for k, v in state.items()
        if k.startswith(REVIEW_PREFIX)
    ]
    reviews_raw.sort(key=review_sort_key, reverse=True)

    reviews = []
    for rv in reviews_raw:
        author_obj = rv.get('author') or {}
        author = {
            'id':          author_obj.get('id') or author_obj.get('userIdno') or '',
            'nickname':    author_obj.get('nickname') or rv.get('nickname') or '',
            'profile_img': author_obj.get('imageUrl') or '',
        }

        images, videos = [], []
        for media in (rv.get(MEDIA_KEY) or []):
            if media.get('type') == VIDEO_TYPE_VALUE:
                videos.append({
                    'thumbnail':   media.get(IMAGE_THUMB_KEY, ''),
                    'trailer_url': media.get(TRAILER_URL_KEY, ''),
                    'video_id':    media.get('videoId', ''),
                })
            else:
                img_url = media.get(IMAGE_THUMB_KEY, '')
                images.append({
                    'thumbnail': img_url,
                    'original':  img_url.split('?')[0],  # 원본 크기
                })

        reviews.append({
            'id':          rv.get('id', ''),
            'author':      author,
            'rating':      rv.get('rating'),
            'visited':     rv.get('visited', ''),
            'created':     rv.get('created', ''),
            'visit_count': rv.get('visitCount'),
            'text':        rv.get('body', ''),
            'keywords':    [kw.get('name', '') for kw in (rv.get('votedKeywords') or [])],
            'images':      images,
            'videos':      videos,
        })

    return {'restaurant': restaurant, 'menus': menus, 'reviews': reviews}


def print_result(result: dict):
    r = result['restaurant']
    print("\n" + "=" * 60)
    print(f"  식당명   : {r['name']}")
    print(f"  주소     : {r['address']}")
    print(f"  전화번호 : {r['phone']}")
    print(f"  카테고리 : {r['category']}")
    print(f"  평점     : {r['rating']} (리뷰 {r['total_reviews']:,}개)")
    print(f"  편의시설 : {', '.join(r['conveniences'])}")

    print(f"\n[메뉴 {len(result['menus'])}개]")
    for m in result['menus']:
        star  = '★ ' if m['recommend'] else '  '
        price = f"{int(m['price']):,}원" if str(m['price']).isdigit() else m['price']
        print(f"  {star}{m['name']}: {price}")
        if m['description']:
            print(f"      {m['description'][:60]}")

    reviews = result['reviews']
    print(f"\n[방문자 리뷰 상위 {min(REVIEW_N, len(reviews))}개 / 전체 {len(reviews)}개 수집]")
    for i, rv in enumerate(reviews[:REVIEW_N], 1):
        media_str = f"이미지 {len(rv['images'])}장" + (f" · 동영상 {len(rv['videos'])}개" if rv['videos'] else "")
        print(f"\n  [{i}] {rv['author']['nickname']} | 방문 {rv['visited']} | {media_str}")
        print(f"       {rv['text']}")
        if rv['keywords']:
            print(f"       태그: {', '.join(rv['keywords'])}")
        for img in rv['images'][:2]:
            print(f"       이미지: {img['original']}")
        for vid in rv['videos'][:1]:
            print(f"       동영상: {vid['trailer_url'][:80]}...")


# ════════════════════════════════════════════════════════════════
# 진입점
# ════════════════════════════════════════════════════════════════

def main():
    # ── 입력 파싱 ──────────────────────────────────────────────────
    # 사용법:
    #   python naver_place_crawl.py 36090522
    #   python naver_place_crawl.py "https://map.naver.com/p/search/.../place/36090522"
    #   python naver_place_crawl.py "https://pcmap.place.naver.com/restaurant/36090522/home"
    #   python naver_place_crawl.py "https://search.naver.com/...&i=36090522&..."
    if len(sys.argv) < 2:
        print("사용법: python naver_place_crawl.py <플레이스ID 또는 네이버 플레이스 URL>")
        print("  예)  python naver_place_crawl.py 36090522")
        print("  예)  python naver_place_crawl.py \"https://map.naver.com/p/search/.../place/36090522\"")
        sys.exit(0)

    try:
        place_id = parse_place_id(sys.argv[1])
    except ValueError as e:
        print(f"❌ 입력 오류: {e}")
        sys.exit(1)

    base_url = f"https://pcmap.place.naver.com/restaurant/{place_id}"
    out_path = f"/tmp/naver_place_{place_id}.json"
    print(f"플레이스 ID: {place_id}")
    print(f"결과 저장:   {out_path}")

    state_merged: dict = {}
    pages_to_load = [
        (f"{base_url}/home",           3000),
        (f"{base_url}/menu/list",      3000),
        (f"{base_url}/review/visitor", 4000),
    ]

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        context = browser.new_context(
            viewport={'width': 1280, 'height': 900},
            user_agent=UA,
            locale='ko-KR',
            timezone_id='Asia/Seoul',
        )
        page = context.new_page()

        print("[STEP 1] 페이지 접근 확인")
        for url, wait_ms in pages_to_load:
            html = load_page(page, url, wait_ms)

            if not check_step1_page_access(html, url):
                browser.close()
                sys.exit(1)

            s = extract_apollo_state(html)
            if not check_step2_apollo_state(html, s):
                browser.close()
                sys.exit(2)

            state_merged.update(s)

        browser.close()

    print(f"\n[STEP 3] 키 구조 확인")
    if not check_step3_key_prefixes(state_merged):
        sys.exit(3)

    reviews_raw = [
        resolve_ref(v, state_merged)
        for k, v in state_merged.items()
        if k.startswith(REVIEW_PREFIX)
    ]

    print(f"\n[STEP 4] 미디어 필드 확인")
    check_step4_media_fields(reviews_raw)

    result = parse(state_merged)

    print(f"\n[STEP 5] 동영상 URL 만료 확인")
    check_step5_url_expiry(result['reviews'])

    print_result(result)

    with open(out_path, 'w', encoding='utf-8') as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    print(f"\n결과 저장: {out_path}")


if __name__ == '__main__':
    main()
