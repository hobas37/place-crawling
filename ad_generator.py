"""
네이버 플레이스 리뷰 기반 — 15초 광고 소재 자동 생성기

최종 목표: 15초 광고 영상 제작을 위한 소재 패키지 생성
  - 5장면 스토리보드 (장면별 자막, 비주얼 방향, 타이밍)
  - 장면별 키프레임 이미지 5장 (Gemini 이미지 생성)
  - AIDA 기반 광고 카피 (헤드라인·서브·CTA)

사용법:
  export GEMINI_API_KEY="your-api-key"
  python3 ad_generator.py /tmp/naver_place_36090522.json

출력:
  /tmp/naver_place_36090522_ad/
  ├── storyboard.json      ← 5장면 스토리보드 (영상 편집 가이드)
  ├── ad_copies.json       ← AIDA/PAS/Social Proof 광고 카피
  ├── analysis.json        ← VOC 분석 결과
  ├── scene_01.png ~ 05.png ← 장면별 키프레임 이미지
  └── ad_result.json       ← 전체 통합 결과
"""

import base64
import json
import os
import re
import sys
import time
from pathlib import Path

import google.genai as genai
from google.genai import types

# ── 모델 설정 ──────────────────────────────────────────────────
TEXT_MODEL  = "gemini-2.5-flash"
IMAGE_MODEL = "gemini-2.5-flash-image"

VIDEO_DURATION = 15          # 목표 광고 영상 길이 (초)
SCENE_COUNT    = 5           # 장면 수
SCENE_DURATION = VIDEO_DURATION / SCENE_COUNT   # 장면당 3초

MAX_REVIEWS    = 30          # 분석에 사용할 최대 리뷰 수


def _extract_json(text: str) -> str:
    """
    LLM 응답에서 유효한 JSON 객체를 추출합니다.
    - 코드 펜스(```json ... ```) 제거
    - { 부터 시작해서 중괄호 depth 추적으로 정확한 끝 탐색
    - 잘린 JSON도 최대한 복구 시도
    """
    text = text.strip()
    # 코드 펜스 제거
    text = re.sub(r'^```(?:json)?\s*', '', text)
    text = re.sub(r'\s*```$', '', text)
    text = text.strip()

    # { 시작 위치 찾기
    start = text.find('{')
    if start == -1:
        return text

    # 중괄호 depth 추적으로 JSON 끝 탐색
    depth, end = 0, -1
    in_str, escape = False, False
    for i, ch in enumerate(text[start:], start):
        if escape:
            escape = False
            continue
        if ch == '\\' and in_str:
            escape = True
            continue
        if ch == '"':
            in_str = not in_str
            continue
        if in_str:
            continue
        if ch == '{':
            depth += 1
        elif ch == '}':
            depth -= 1
            if depth == 0:
                end = i + 1
                break

    if end != -1:
        return text[start:end]

    # 잘린 경우: 마지막 완전한 필드까지만 반환하고 닫기 시도
    partial = text[start:].rstrip()
    
    # 1. 따옴표가 열려있으면 닫기
    if partial.count('"') % 2 != 0:
        partial += '"'
    
    # 2. 열린 배열/객체 닫기
    open_braces = partial.count('{') - partial.count('}')
    open_brackets = partial.count('[') - partial.count(']')
    
    # 마지막이 콤마나 불완전한 구조면 제거
    partial = re.sub(r'[,\[\{]\s*$', '', partial)
    
    partial += ']' * max(0, open_brackets) + '}' * max(0, open_braces)
    return partial


def init_client() -> genai.Client:
    api_key = os.environ.get("GEMINI_API_KEY", "")
    if not api_key:
        print("❌ GEMINI_API_KEY 환경변수가 필요합니다.")
        print("   export GEMINI_API_KEY='your-api-key'")
        print("   키 발급: https://aistudio.google.com/")
        sys.exit(1)
    return genai.Client(api_key=api_key)


def load_data(json_path: str) -> dict:
    with open(json_path, encoding="utf-8") as f:
        data = json.load(f)
    r = data["restaurant"]
    print(f"✅ 데이터 로드: {r['name']}  (리뷰 {len(data['reviews'])}개, 메뉴 {len(data['menus'])}개)")
    return data


def _extract_available_media(data: dict) -> list:
    reviews = data.get("reviews", [])
    videos = []
    images = []
    for i, rv in enumerate(reviews):
        # 리뷰어별 고유 ID (인덱스) 부여하여 나중에 텍스트와 미디어 매칭에 사용
        reviewer_id = f"Reviewer_{i}"
        for vid in rv.get("videos", []):
            url = vid.get("trailer_url") or vid.get("url")
            if url:
                videos.append({
                    "type": "video", 
                    "url": url, 
                    "review": rv.get("text", "")[:100],
                    "reviewer_id": reviewer_id
                })
        for img in rv.get("images", []):
            if img.get("original"):
                images.append({
                    "type": "image", 
                    "url": img["original"], 
                    "review": rv.get("text", "")[:100],
                    "reviewer_id": reviewer_id
                })
    
    # 동영상을 앞쪽으로 배치하여 AI가 우선적으로 선택하게 함
    media = videos + images
    return media[:40]


def analyze_reviews(client: genai.Client, data: dict) -> dict:
    """리뷰에서 광고 소재 제작에 필요한 핵심 인사이트 추출."""
    r = data["restaurant"]
    reviews = data["reviews"][:MAX_REVIEWS]
    menus   = data["menus"]
    available_media = _extract_available_media(data)

    review_texts = []
    for rv in reviews:
        text = (rv.get("text") or "").strip()
        kws  = rv.get("keywords", [])
        if text:
            review_texts.append(text + (f" [#{', #'.join(kws)}]" if kws else ""))

    menu_lines = "\n".join(
        f"- {m['name']}" + (f" {m['price']}원" if m.get("price") else "")
        + ("  ★추천" if m.get("recommend") else "")
        for m in menus
    )

    prompt = f"""아래 식당의 리뷰와 정보를 분석해 광고 제작용 인사이트를 JSON으로 추출하세요.

## 식당: {r['name']} ({r['category']}) | 평점: {r['rating']}
## 메뉴
{menu_lines}

## 활용 가능한 미디어
{json.dumps(available_media, ensure_ascii=False, indent=2)}

## 고객 리뷰 (일부)
{chr(10).join(review_texts[:20])}
"""

    print("\n🔍 [STEP 1] 리뷰 VOC 분석 중...")
    resp = client.models.generate_content(
        model=TEXT_MODEL,
        contents=prompt,
        config=types.GenerateContentConfig(
            system_instruction="당신은 F&B 광고 전문 마케팅 분석가입니다.",
            response_mime_type="application/json",
            response_schema={
                "type": "OBJECT",
                "properties": {
                    "brand_essence": {"type": "STRING"},
                    "usp": {"type": "ARRAY", "items": {"type": "STRING"}},
                    "popular_menus": {"type": "ARRAY", "items": {"type": "STRING"}},
                    "mood_keywords": {"type": "ARRAY", "items": {"type": "STRING"}},
                    "taste_keywords": {"type": "ARRAY", "items": {"type": "STRING"}},
                    "emotion_keywords": {"type": "ARRAY", "items": {"type": "STRING"}},
                    "pain_points": {"type": "ARRAY", "items": {"type": "STRING"}},
                    "best_quotes": {"type": "ARRAY", "items": {"type": "STRING"}},
                    "target_audience": {"type": "STRING"},
                    "recommended_tone": {"type": "STRING"},
                    "visual_concept": {"type": "STRING"},
                    "color_palette": {"type": "STRING"}
                },
                "required": ["brand_essence", "usp", "popular_menus", "best_quotes"]
            },
            temperature=0.2,
        ),
    )
    return json.loads(resp.text)


def generate_storyboard(client: genai.Client, data: dict, analysis: dict) -> dict:
    """15초 5장면 스토리보드 생성."""
    r = data["restaurant"]
    usp = ", ".join(analysis.get("usp", []))
    available_media = _extract_available_media(data)
    # 미디어 풀에 리뷰 문맥 및 리뷰어 ID 포함
    media_pool = [f"[{i}] {m['type']}: {m['url']} (ID: {m['reviewer_id']}, 리뷰: {m['review']})" for i, m in enumerate(available_media)]

    prompt = f"""'{r['name']}' 광고 스토리보드(5장면)를 작성하세요.

## 핵심 원칙: 중복 방지 및 화자 일치
1. **중복 사용 금지**: 5개 장면에 **동일한 URL을 절대 중복해서 사용하지 마세요.** 모든 장면은 서로 다른 미디어여야 합니다.
2. **리뷰어 일치 (Sync)**: 특정 장면에서 어떤 리뷰어의 내용(ID: Reviewer_N)을 나레이션이나 자막으로 사용한다면, 해당 장면의 `real_media_url`도 **반드시 동일한 ID의 미디어** 중에서 선택하세요.
3. **진정성 있는 카피**: 실제 리뷰의 표현(예: "입에서 살살 녹아요")을 활용하되, 선택한 미디어의 리뷰 내용과 일치해야 합니다.
4. **비디오 우선**: 조건이 맞다면 video 타입을 우선 선택하세요.

## 정보: USP={usp}, 컨셉={analysis.get('visual_concept')}
## 미디어 풀
{chr(10).join(media_pool)}
"""

    print("\n🎬 [STEP 2-1] 15초 스토리보드 생성 중...")
    resp = client.models.generate_content(
        model=TEXT_MODEL,
        contents=prompt,
        config=types.GenerateContentConfig(
            system_instruction="당신은 F&B 광고 디렉터입니다. 15초 5장면 스토리보드를 JSON으로 작성하세요.",
            response_mime_type="application/json",
            response_schema={
                "type": "OBJECT",
                "properties": {
                    "title": {"type": "STRING"},
                    "concept": {"type": "STRING"},
                    "scenes": {
                        "type": "ARRAY",
                        "items": {
                            "type": "OBJECT",
                            "properties": {
                                "scene_no": {"type": "INTEGER"},
                                "time_range": {"type": "STRING"},
                                "role": {"type": "STRING"},
                                "visual_direction": {"type": "STRING"},
                                "real_media_url": {"type": "STRING"},
                                "media_type": {"type": "STRING"},
                                "text_overlay": {"type": "STRING"},
                                "narration": {"type": "STRING"},
                                "image_prompt_en": {"type": "STRING"}
                            },
                            "required": ["scene_no", "time_range", "role", "visual_direction", "text_overlay", "narration"]
                        }
                    }
                },
                "required": ["title", "concept", "scenes"]
            },
            temperature=0.7,
        ),
    )
    return json.loads(resp.text)


def generate_ad_copies(client: genai.Client, data: dict, analysis: dict) -> dict:
    """AIDA/PAS/Social Proof 광고 카피 생성."""
    r = data["restaurant"]
    usp = ", ".join(analysis.get("usp", []))
    quotes = analysis.get("best_quotes", [])

    prompt = f"""'{r['name']}' 광고 카피 3종을 작성하세요.
USP: {usp}
리뷰: {json.dumps(quotes, ensure_ascii=False)}
"""

    print("✍️ [STEP 2-2] 광고 카피 3종 생성 중...")
    copy_schema = {
        "type": "OBJECT",
        "properties": {
            "framework": {"type": "STRING"},
            "headline": {"type": "STRING"},
            "sub_headline": {"type": "STRING"},
            "action": {"type": "STRING"},
            "hashtags": {"type": "ARRAY", "items": {"type": "STRING"}},
            "instagram_copy": {"type": "STRING"},
            "short_copy_15s": {"type": "STRING"}
        },
        "required": ["framework", "headline", "action"]
    }
    
    resp = client.models.generate_content(
        model=TEXT_MODEL,
        contents=prompt,
        config=types.GenerateContentConfig(
            system_instruction="당신은 광고 카피라이터입니다. AIDA, PAS, Social Proof 프레임워크 기반 카피를 JSON으로 작성하세요.",
            response_mime_type="application/json",
            response_schema={
                "type": "OBJECT",
                "properties": {
                    "aida": {**copy_schema, "properties": {**copy_schema["properties"], "attention": {"type": "STRING"}, "interest": {"type": "STRING"}, "desire": {"type": "STRING"}}},
                    "pas": {**copy_schema, "properties": {**copy_schema["properties"], "problem": {"type": "STRING"}, "agitation": {"type": "STRING"}, "solution": {"type": "STRING"}}},
                    "social_proof": {**copy_schema, "properties": {**copy_schema["properties"], "quote1": {"type": "STRING"}, "quote2": {"type": "STRING"}, "stats_line": {"type": "STRING"}}}
                },
                "required": ["aida", "pas", "social_proof"]
            },
            temperature=0.7,
        ),
    )
    return json.loads(resp.text)
    # ── STEP 3: 장면별 이미지 생성 ───────────────────────────────
    images = generate_scene_images(client, storyboard, analysis, out_dir)


# ════════════════════════════════════════════════════════════════
# STEP 3: 장면별 키프레임 이미지 생성
# ════════════════════════════════════════════════════════════════

def generate_scene_images(
    client: genai.Client,
    storyboard: dict,
    analysis: dict,
    out_dir: Path,
) -> list[dict]:
    """스토리보드 각 장면의 키프레임 이미지를 Gemini로 생성."""
    scenes = storyboard.get("scenes", [])
    palette = analysis.get("color_palette", "warm cinematic tones")
    results = []

    print(f"\n🎨 [STEP 3] 장면별 키프레임 이미지 생성 중... ({len(scenes)}장)")

    for scene in scenes:
        no     = scene.get("scene_no", 0)
        role   = scene.get("role", "")
        real_url = scene.get("real_media_url", "")
        
        # 실제 미디어가 있으면 AI 생성 스킵 (단, 나중에 오버레이 등 필요할 수 있으니 구조는 유지)
        if real_url:
            print(f"  [{no}/{len(scenes)}] 장면 {no}: 고객 미디어 활용 ({scene.get('media_type')})")
            results.append({
                "scene_no": no,
                "role": role,
                "time_range": scene.get("time_range"),
                "filename": None,
                "path": real_url,
                "is_real": True,
                "media_type": scene.get("media_type"),
                "text_overlay": scene.get("text_overlay"),
                "narration": scene.get("narration"),
            })
            continue

        base_p = scene.get("image_prompt_en", "")
        fname  = f"scene_{no:02d}.png"

        # 스토리보드의 image_prompt_en 에 색상/품질 보강
        full_prompt = (
            f"{base_p}. "
            f"Color palette: {palette}. "
            f"Cinematic quality, sharp focus, 4K, professional commercial photography or digital art. "
            f"No watermarks, no text overlays."
        )

        print(f"  [{no}/{len(scenes)}] 장면 {no}: {role}")

        try:
            resp = client.models.generate_content(
                model=IMAGE_MODEL,
                contents=full_prompt,
                config=types.GenerateContentConfig(
                    response_modalities=["IMAGE", "TEXT"],
                ),
            )

            saved = False
            for part in resp.candidates[0].content.parts:
                if part.inline_data and part.inline_data.data:
                    raw_bytes = part.inline_data.data
                    if isinstance(raw_bytes, str):
                        raw_bytes = base64.b64decode(raw_bytes)
                    img_path = out_dir / fname
                    img_path.write_bytes(raw_bytes)
                    size_kb = img_path.stat().st_size // 1024
                    print(f"    ✅ {fname} ({size_kb} KB)")
                    results.append({
                        "scene_no": no,
                        "role": role,
                        "time_range": scene.get("time_range"),
                        "filename": fname,
                        "path": str(img_path),
                        "size_kb": size_kb,
                        "text_overlay": scene.get("text_overlay"),
                        "narration": scene.get("narration"),
                        "prompt_used": full_prompt,
                    })
                    saved = True
                    break

            if not saved:
                print(f"    ⚠️  이미지 없음 (응답에 이미지 파트 미포함)")
                results.append({"scene_no": no, "role": role, "path": None, "error": "no_image"})

        except Exception as e:
            print(f"    ❌ 실패: {e}")
            results.append({"scene_no": no, "role": role, "path": None, "error": str(e)})

        # 마지막 장면이 아닐 때만 sleep (enumerate idx 기준)
        if scene is not scenes[-1]:
            time.sleep(2)

    return results


# ════════════════════════════════════════════════════════════════
# 메인
# ════════════════════════════════════════════════════════════════

def main():
    if len(sys.argv) < 2:
        print("사용법: python3 ad_generator.py <크롤링결과.json>")
        print("  예)  python3 ad_generator.py /tmp/naver_place_36090522.json")
        sys.exit(0)

    json_path = sys.argv[1]
    if not os.path.exists(json_path):
        print(f"❌ 파일 없음: {json_path}")
        sys.exit(1)

    data = load_data(json_path)
    stem = Path(json_path).stem
    out_dir = Path(json_path).parent / f"{stem}_ad"
    out_dir.mkdir(parents=True, exist_ok=True)
    print(f"📁 출력 디렉토리: {out_dir}")

    client = init_client()

    # ── STEP 1: VOC 분석 ────────────────────────────────────────
    analysis = analyze_reviews(client, data)
    (out_dir / "analysis.json").write_text(
        json.dumps(analysis, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    # ── STEP 2-1: 스토리보드 생성 ───────────────────────────────
    storyboard = generate_storyboard(client, data, analysis)
    (out_dir / "storyboard.json").write_text(
        json.dumps(storyboard, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    # ── STEP 2-2: 광고 카피 생성 ───────────────────────────────
    ad_copies = generate_ad_copies(client, data, analysis)
    (out_dir / "ad_copies.json").write_text(
        json.dumps(ad_copies, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    # ── STEP 3: 장면별 이미지 생성 ───────────────────────────────
    images = generate_scene_images(client, storyboard, analysis, out_dir)

    # ── 통합 결과 ─────────────────────────────────────────────────
    result = {
        "restaurant": data["restaurant"],
        "menus": data["menus"],
        "review_count": len(data["reviews"]),
        "analysis": analysis,
        "storyboard": storyboard,
        "ad_copies": ad_copies,
        "scene_images": images,
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    result_path = out_dir / "ad_result.json"
    result_path.write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    # ── 완료 요약 ─────────────────────────────────────────────────
    ok_images = sum(1 for img in images if img.get("path"))
    print(f"\n{'='*60}")
    print(f"  🎉 광고 소재 패키지 생성 완료!")
    print(f"  📁 위치: {out_dir}")
    print(f"  📋 storyboard.json  — 5장면 스토리보드 (영상 편집 가이드)")
    print(f"  📝 ad_copies.json   — AIDA/PAS/Social Proof 카피")
    print(f"  🔍 analysis.json    — VOC 분석 결과")
    print(f"  🖼  scene_01~05.png  — 장면별 키프레임 ({ok_images}/5 생성)")
    print(f"  📄 ad_result.json   — 전체 통합 결과 (웹 뷰어용)")
    print(f"{'='*60}")

    # 스토리보드 요약 출력
    print(f"\n  🎬 15초 스토리보드 요약")
    print(f"  컨셉: {storyboard.get('concept', 'N/A')}")
    print(f"  {'─'*50}")
    for sc in storyboard.get("scenes", []):
        print(f"  [{sc.get('time_range')}] {sc.get('role')}")
        print(f"    자막: \"{sc.get('text_overlay')}\"")
        if sc.get("narration"):
            print(f"    나레이션: {sc.get('narration')[:60]}...")
    print(f"\n  💡 ad_viewer.html 을 브라우저에서 열고 ad_result.json 을 로드하세요.")


if __name__ == "__main__":
    main()
