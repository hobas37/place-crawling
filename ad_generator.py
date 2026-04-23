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


# ════════════════════════════════════════════════════════════════
# STEP 1: 리뷰 VOC 분석
# ════════════════════════════════════════════════════════════════

def analyze_reviews(client: genai.Client, data: dict) -> dict:
    """리뷰에서 광고 소재 제작에 필요한 핵심 인사이트 추출."""
    r = data["restaurant"]
    reviews = data["reviews"][:MAX_REVIEWS]
    menus   = data["menus"]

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

    total_reviews = r.get('total_reviews') or ''
    prompt = f"""당신은 F&B 광고 전문 마케팅 분석가입니다.
아래 식당의 고객 리뷰를 분석해 15초 광고 영상 제작에 필요한 인사이트를 JSON으로 추출하세요.

## 식당
이름: {r['name']} | 카테고리: {r['category']} | 평점: {r['rating']} ({total_reviews}개)
주소: {r['address']}

## 메뉴
{menu_lines}

## 리뷰 ({len(review_texts)}개)
{chr(10).join(review_texts)}

## 출력 형식 (순수 JSON만 출력, 코드블록 없이)
{{
  "brand_essence": "이 식당을 한 문장으로 (20자 이내)",
  "usp": ["핵심 소구점 1", "소구점 2", "소구점 3"],
  "popular_menus": ["대표 메뉴 1", "메뉴 2", "메뉴 3"],
  "mood_keywords": ["분위기 키워드 1", "키워드 2", "키워드 3"],
  "taste_keywords": ["맛 키워드 1", "키워드 2", "키워드 3"],
  "emotion_keywords": ["감성 키워드 1", "키워드 2"],
  "pain_points": ["고객 고민 1", "고민 2"],
  "best_quotes": ["광고 인용용 리뷰 1", "리뷰 2", "리뷰 3"],
  "target_audience": "타겟 고객 설명",
  "recommended_tone": "광고 톤앤매너 (예: 프리미엄, 캐주얼, 감성적)",
  "visual_concept": "광고 비주얼 컨셉 설명 (50자 이내)",
  "color_palette": "추천 색상 컨셉 (예: 따뜻한 황금빛과 다크 브라운)"
}}"""

    print("\n🔍 [STEP 1] 리뷰 VOC 분석 중...")
    resp = client.models.generate_content(
        model=TEXT_MODEL,
        contents=prompt,
        config=types.GenerateContentConfig(temperature=0.3, max_output_tokens=4000),
    )
    raw = _extract_json(resp.text or "")
    try:
        result = json.loads(raw)
    except json.JSONDecodeError:
        print(f"  ⚠️  JSON 파싱 실패, 기본값 사용\n  원본: {raw[:300]}")
        result = {"brand_essence": r["name"], "usp": [], "error": "parse_failed"}

    print(f"  ✅ 브랜드 에센스: {result.get('brand_essence')}")
    print(f"  ✅ 톤앤매너: {result.get('recommended_tone')}")
    return result


# ════════════════════════════════════════════════════════════════
# STEP 2: 15초 스토리보드 + 광고 카피 생성
# ════════════════════════════════════════════════════════════════

def generate_storyboard_and_copies(client: genai.Client, data: dict, analysis: dict) -> dict:
    """
    15초 5장면 스토리보드와 AIDA/PAS/Social Proof 광고 카피를 한 번에 생성.
    """
    r    = data["restaurant"]
    tone = analysis.get("recommended_tone", "프리미엄")
    usp  = ", ".join(analysis.get("usp", []))
    menus = ", ".join(analysis.get("popular_menus", []))
    mood  = ", ".join(analysis.get("mood_keywords", []))
    taste = ", ".join(analysis.get("taste_keywords", []))
    quotes = analysis.get("best_quotes", [])
    palette = analysis.get("color_palette", "")
    visual  = analysis.get("visual_concept", "")

    prompt = f"""당신은 한국 최고의 F&B 광고 크리에이티브 디렉터입니다.
'{r['name']}' ({r['category']}) 식당의 15초 광고 영상 제작을 위한 스토리보드와 광고 카피를 작성하세요.

## 식당 분석
- 브랜드 에센스: {analysis.get('brand_essence')}
- 핵심 소구점: {usp}
- 대표 메뉴: {menus}
- 분위기: {mood}
- 맛 키워드: {taste}
- 비주얼 컨셉: {visual}
- 색상 컨셉: {palette}
- 톤앤매너: {tone}
- 타겟: {analysis.get('target_audience')}
- 리뷰 인용: {json.dumps(quotes, ensure_ascii=False)}

## 출력 형식 (순수 JSON만, 코드블록 없이)
{{
  "storyboard": {{
    "title": "광고 영상 제목",
    "total_seconds": 15,
    "concept": "전체 광고 영상 컨셉 한 줄 설명",
    "scenes": [
      {{
        "scene_no": 1,
        "time_range": "0~3초",
        "role": "오프닝 — 시선 강탈",
        "visual_direction": "카메라 앵글, 피사체, 조명, 움직임 등 촬영/이미지 생성 지시 (영어로, 상세하게)",
        "text_overlay": "화면에 표시할 자막 텍스트 (짧게, 15자 이내)",
        "text_style": "자막 스타일 설명 (폰트 컬러, 위치 등)",
        "narration": "나레이션/보이스오버 텍스트 (없으면 빈 문자열)",
        "sound_direction": "배경음악/효과음 방향",
        "image_prompt_en": "이 장면의 이미지 생성용 영어 프롬프트 (Gemini/DALL-E용, 상세하게)"
      }},
      {{ "scene_no": 2, "time_range": "3~6초", "role": "핵심 메뉴 클로즈업", ... }},
      {{ "scene_no": 3, "time_range": "6~9초", "role": "분위기/공간 쇼케이스", ... }},
      {{ "scene_no": 4, "time_range": "9~12초", "role": "사회적 증거/리뷰 하이라이트", ... }},
      {{ "scene_no": 5, "time_range": "12~15초", "role": "클로징 CTA", ... }}
    ]
  }},
  "ad_copies": {{
    "aida": {{
      "framework": "AIDA",
      "headline": "헤드라인 (15자 이내)",
      "sub_headline": "서브 헤드라인 (30자 이내)",
      "attention": "주의 문구",
      "interest": "관심 유발 문구",
      "desire": "욕망 자극 문구",
      "action": "CTA 문구",
      "hashtags": ["태그1", "태그2", "태그3", "태그4", "태그5"],
      "instagram_copy": "인스타그램용 전체 카피 (이모지 포함, 200자 이내)",
      "short_copy_15s": "15초 영상 자막 전체 흐름 요약 (나레이션 가이드)"
    }},
    "pas": {{
      "framework": "PAS",
      "headline": "헤드라인 (15자 이내)",
      "sub_headline": "서브 헤드라인 (30자 이내)",
      "problem": "문제 제시",
      "agitation": "공감/선동",
      "solution": "해결책 제시",
      "action": "CTA 문구",
      "hashtags": ["태그1", "태그2", "태그3", "태그4", "태그5"],
      "instagram_copy": "인스타그램용 전체 카피 (이모지 포함, 200자 이내)",
      "short_copy_15s": "15초 영상 자막 전체 흐름 요약"
    }},
    "social_proof": {{
      "framework": "Social Proof",
      "headline": "헤드라인 (15자 이내)",
      "sub_headline": "서브 헤드라인 (30자 이내)",
      "quote1": "리뷰 인용 1",
      "quote2": "리뷰 인용 2",
      "stats_line": "수치 강조 문구",
      "action": "CTA 문구",
      "hashtags": ["태그1", "태그2", "태그3", "태그4", "태그5"],
      "instagram_copy": "인스타그램용 전체 카피 (이모지 포함, 200자 이내)",
      "short_copy_15s": "15초 영상 자막 전체 흐름 요약"
    }}
  }}
}}

작성 규칙:
1. storyboard scenes 배열은 정확히 5개
2. image_prompt_en 은 Gemini 이미지 생성 모델에 바로 사용할 수 있도록 매우 상세하게 (100자 이상)
3. 카피는 자연스러운 한국어, 과장 없이 리뷰 근거 기반
4. 스토리보드는 실제 영상 편집자가 보고 바로 작업할 수 있을 정도로 구체적으로"""

    print("\n🎬 [STEP 2] 15초 스토리보드 & 광고 카피 생성 중...")
    resp = client.models.generate_content(
        model=TEXT_MODEL,
        contents=prompt,
        config=types.GenerateContentConfig(temperature=0.7, max_output_tokens=8000),
    )
    raw = _extract_json(resp.text or "")
    try:
        result = json.loads(raw)
    except json.JSONDecodeError:
        print(f"  ⚠️  JSON 파싱 실패\n  원본 앞부분: {raw[:400]}")
        result = {"error": "parse_failed", "raw": raw}

    # 미리보기
    sb = result.get("storyboard", {})
    print(f"  ✅ 영상 컨셉: {sb.get('concept', 'N/A')}")
    for sc in sb.get("scenes", []):
        print(f"     장면 {sc.get('scene_no')} [{sc.get('time_range')}] {sc.get('role')} — 자막: \"{sc.get('text_overlay')}\"")

    copies = result.get("ad_copies", {})
    for fw_key in ["aida", "pas", "social_proof"]:
        fw = copies.get(fw_key, {})
        if fw:
            print(f"  ✅ [{fw.get('framework')}] {fw.get('headline')}")

    return result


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

    # ── STEP 2: 스토리보드 + 카피 ────────────────────────────────
    combined = generate_storyboard_and_copies(client, data, analysis)
    storyboard = combined.get("storyboard", {})
    ad_copies  = combined.get("ad_copies", {})

    (out_dir / "storyboard.json").write_text(
        json.dumps(storyboard, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (out_dir / "ad_copies.json").write_text(
        json.dumps(ad_copies, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    # ── STEP 3: 장면별 이미지 ─────────────────────────────────────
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
