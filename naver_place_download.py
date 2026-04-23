"""
네이버 플레이스 리뷰 미디어 다운로더
- naver_place_result.json 의 reviews 를 읽어
  리뷰어별 폴더에 이미지(원본) + 동영상(trailer mp4) 저장
"""

import json
import os
import re
import sys
import time
from pathlib import Path
from urllib.parse import urlparse

import requests

RESULT_JSON = "/tmp/naver_place_result.json"
OUT_DIR     = Path("/tmp/naver_place_media")
MAX_REVIEWS = None   # None 이면 전체, 숫자 지정 시 상위 N개만

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Referer": "https://pcmap.place.naver.com/",
}

def safe_dirname(nickname: str, rv_id: str) -> str:
    """파일시스템에 안전한 폴더명 생성."""
    clean = re.sub(r'[\\/:*?"<>|]', '_', nickname)
    return f"{clean}_{rv_id[:8]}"

def ext_from_url(url: str, fallback: str = ".jpg") -> str:
    path = urlparse(url).path.split("?")[0]
    _, ext = os.path.splitext(path)
    return ext.lower() if ext else fallback

def download(url: str, dest: Path, session: requests.Session) -> bool:
    if dest.exists():
        print(f"    [스킵] 이미 존재: {dest.name}")
        return True
    try:
        r = session.get(url, stream=True, timeout=20)
        r.raise_for_status()
        dest.parent.mkdir(parents=True, exist_ok=True)
        with open(dest, "wb") as f:
            for chunk in r.iter_content(8192):
                if chunk:
                    f.write(chunk)
        size_kb = dest.stat().st_size // 1024
        print(f"    [저장] {dest.name}  ({size_kb} KB)")
        return True
    except Exception as e:
        print(f"    [실패] {dest.name}: {e}")
        return False

def main():
    with open(RESULT_JSON, encoding="utf-8") as f:
        data = json.load(f)

    reviews = data["reviews"]
    if MAX_REVIEWS:
        reviews = reviews[:MAX_REVIEWS]

    session = requests.Session()
    session.headers.update(HEADERS)

    total_img = total_vid = ok_img = ok_vid = 0

    for rv in reviews:
        nickname = rv["author"]["nickname"] or rv["author"]["id"]
        rv_id    = rv["id"]
        folder   = OUT_DIR / safe_dirname(nickname, rv_id)
        folder.mkdir(parents=True, exist_ok=True)

        images = rv.get("images", [])
        videos = rv.get("videos", [])

        if not images and not videos:
            continue

        print(f"\n▶ {nickname}  (이미지 {len(images)}장 / 동영상 {len(videos)}개)")

        # ── 이미지 ──────────────────────────────────────────
        for i, img in enumerate(images, 1):
            url  = img.get("original") or img.get("thumbnail", "")
            if not url:
                continue
            ext  = ext_from_url(url, ".jpg")
            dest = folder / f"img_{i:03d}{ext}"
            total_img += 1
            if download(url, dest, session):
                ok_img += 1
            time.sleep(0.1)

        # ── 동영상 (trailer mp4) ─────────────────────────────
        for i, vid in enumerate(videos, 1):
            url  = vid.get("trailer_url", "")
            if not url:
                continue
            ext  = ".mp4"
            dest = folder / f"video_{i:03d}{ext}"
            total_vid += 1
            if download(url, dest, session):
                ok_vid += 1
            time.sleep(0.2)

    print(f"\n{'='*55}")
    print(f"완료  이미지 {ok_img}/{total_img}장  |  동영상 {ok_vid}/{total_vid}개")
    print(f"저장 위치: {OUT_DIR}")

if __name__ == "__main__":
    main()
