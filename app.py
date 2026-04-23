"""
AD Studio 로컬 웹 서버

네이버 플레이스 URL/ID를 입력하면 크롤링 → VOC 분석 → 스토리보드 → 이미지 생성까지
전체 파이프라인을 실행하고 실시간으로 진행 상황을 표시합니다.

사용법:
  .env 파일에 GEMINI_API_KEY 설정 후 실행:
  python3 app.py
  → 브라우저에서 http://localhost:5001 열기
"""

import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

from flask import Flask, Response, jsonify, request, send_file, send_from_directory

# ── .env 자동 로드 (환경변수 우선, .env는 부가제) ─────────────────
def _load_dotenv():
    env_path = Path(__file__).parent / ".env"
    if not env_path.exists():
        return
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key and key not in os.environ:   # 환경변수가 이미 있으면 우선
            os.environ[key] = val

_load_dotenv()

app = Flask(__name__, static_folder="static")

BASE_DIR   = Path(__file__).parent
STATIC_DIR = BASE_DIR / "static"
STATIC_DIR.mkdir(exist_ok=True)

# 진행 상황을 클라이언트에 스트리밍하기 위한 큐 (job_id → queue)
_job_queues: dict[str, queue.Queue] = {}
_job_results: dict[str, dict] = {}


def parse_place_id(raw: str) -> str:
    """다양한 형식에서 네이버 플레이스 ID 추출."""
    raw = raw.strip()
    if raw.isdigit():
        return raw
    m = re.search(r'/(?:place|restaurant|store|pharmacy|hospital)/(\d+)', raw)
    if m:
        return m.group(1)
    m = re.search(r'[?&]i=(\d+)', raw)
    if m:
        return m.group(1)
    raise ValueError(f"플레이스 ID를 파싱할 수 없습니다: {raw!r}")


def run_pipeline(job_id: str, place_id: str, gemini_key: str):
    """백그라운드 스레드에서 전체 파이프라인 실행."""
    q = _job_queues[job_id]

    def emit(msg: str, type_: str = "log"):
        q.put({"type": type_, "message": msg})

    try:
        json_path = f"/tmp/naver_place_{place_id}.json"
        ad_dir    = f"/tmp/naver_place_{place_id}_ad"

        # ── STEP 1: 크롤링 ────────────────────────────────────────
        emit("🕷  크롤링 시작...", "step")
        crawl_cmd = [sys.executable, str(BASE_DIR / "naver_place_crawl.py"), place_id]
        proc = subprocess.Popen(
            crawl_cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        for line in proc.stdout:
            emit(line.rstrip())
        proc.wait()
        if proc.returncode != 0:
            emit(f"❌ 크롤링 실패 (exit {proc.returncode})", "error")
            q.put({"type": "done", "success": False})
            return

        if not Path(json_path).exists():
            emit(f"❌ 크롤링 결과 파일이 없습니다: {json_path}", "error")
            q.put({"type": "done", "success": False})
            return

        emit("✅ 크롤링 완료", "success")

        # ── STEP 2: 광고 소재 생성 ────────────────────────────────
        emit("🤖  Gemini 광고 소재 생성 시작...", "step")
        env = os.environ.copy()
        env["GEMINI_API_KEY"] = gemini_key

        ad_cmd = [sys.executable, str(BASE_DIR / "ad_generator.py"), json_path]
        proc = subprocess.Popen(
            ad_cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            env=env,
        )
        for line in proc.stdout:
            emit(line.rstrip())
        proc.wait()
        if proc.returncode != 0:
            emit(f"❌ 광고 생성 실패 (exit {proc.returncode})", "error")
            q.put({"type": "done", "success": False})
            return

        emit("✅ 광고 소재 생성 완료!", "success")

        # 결과 로드
        result_path = Path(ad_dir) / "ad_result.json"
        if result_path.exists():
            with open(result_path, encoding="utf-8") as f:
                result = json.load(f)
            _job_results[job_id] = result
            q.put({"type": "done", "success": True, "result_path": str(result_path)})
        else:
            emit("⚠️  ad_result.json 파일을 찾을 수 없습니다.", "error")
            q.put({"type": "done", "success": False})

    except Exception as e:
        emit(f"❌ 예외 발생: {e}", "error")
        q.put({"type": "done", "success": False})


# ── API 엔드포인트 ─────────────────────────────────────────────

@app.route("/")
def index():
    return send_file(BASE_DIR / "app.html")


@app.route("/api/run", methods=["POST"])
def api_run():
    data       = request.json or {}
    raw_input  = (data.get("place_input") or "").strip()
    gemini_key = (data.get("gemini_key") or os.environ.get("GEMINI_API_KEY", "")).strip()

    if not raw_input:
        return jsonify({"error": "플레이스 ID 또는 URL을 입력하세요."}), 400
    if not gemini_key:
        return jsonify({"error": "Gemini API 키를 입력하세요."}), 400

    try:
        place_id = parse_place_id(raw_input)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400

    job_id = f"{place_id}_{int(time.time())}"
    _job_queues[job_id] = queue.Queue()

    t = threading.Thread(target=run_pipeline, args=(job_id, place_id, gemini_key), daemon=True)
    t.start()

    return jsonify({"job_id": job_id, "place_id": place_id})


@app.route("/api/stream/<job_id>")
def api_stream(job_id: str):
    """SSE 스트림으로 파이프라인 로그 실시간 전송."""
    if job_id not in _job_queues:
        return jsonify({"error": "job not found"}), 404

    def generate():
        q = _job_queues[job_id]
        while True:
            try:
                item = q.get(timeout=60)
                yield f"data: {json.dumps(item, ensure_ascii=False)}\n\n"
                if item.get("type") == "done":
                    break
            except queue.Empty:
                yield "data: {\"type\":\"ping\"}\n\n"

    return Response(generate(), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.route("/api/result/<job_id>")
def api_result(job_id: str):
    result = _job_results.get(job_id)
    if not result:
        return jsonify({"error": "결과 없음"}), 404
    return jsonify(result)


@app.route("/api/image")
def api_image():
    """로컬 절대경로 이미지를 제공 (웹 뷰어용)."""
    path = request.args.get("path", "")
    p = Path(path)
    if not p.exists() or not p.is_file():
        return "not found", 404
    # /tmp 또는 /private/tmp 하위 파일만 허용 (macOS 대응)
    resolved_path = str(p.resolve())
    if not (resolved_path.startswith("/tmp/") or resolved_path.startswith("/private/tmp/")):
        return "forbidden", 403
    return send_file(p)


if __name__ == "__main__":
    print("=" * 55)
    print("  🎬  AD Studio 로컬 서버")
    print("  http://localhost:5001 을 브라우저에서 여세요")
    print("=" * 55)
    app.run(host="0.0.0.0", port=5001, debug=False, threaded=True)
