"""HomeCareOn 대화 엔진 API 서버 (FastAPI).

관리자·거주자 웹(frontend/defect-care)의 'AI 전화 접수'가 이 서버를 부른다.
실제 전화 연동 시에도 STT 결과 텍스트를 같은 API로 보내고, 응답 문장을 TTS로 읽으면 된다.

    .venv\\Scripts\\python -m uvicorn backend.server:app --port 8100

- POST /api/dialogue/sessions                 새 통화 시작 → 첫 인사
- POST /api/dialogue/sessions/{id}/messages   거주자 발화 {text} → 상담원 응답
- GET  /api/dialogue/sessions/{id}            통화 상태
- GET  /api/rag/search?q=...                  수선유지 RAG 검색 (확인용)
- POST /api/rag/decide                        비용 부담 판정 (확인용)
"""
from __future__ import annotations

import os
import threading
import time
import uuid
from typing import Any, Dict, Optional

from fastapi import FastAPI, HTTPException, UploadFile, File
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field

from backend import rag
from backend.dialogue.llm_client import _setting, llm_status, load_api_key
from backend.dialogue.orchestrator import DialogueOrchestrator
from backend.dialogue.state import DialogueState

app = FastAPI(title="HomeCareOn 대화 엔진", version="0.1.0")

SESSION_TTL = 2 * 60 * 60
_sessions: Dict[str, tuple[float, DialogueOrchestrator]] = {}
# 통화별 잠금: 같은 통화에 발화가 동시에 두 번 오면('네' 두 번 전송 등) 접수가 두 건 생기지 않도록 차례로 처리한다
_session_locks: Dict[str, threading.Lock] = {}

# 웹 화면이 "지금 무엇을 기다리는지" 표시할 때 쓰는 값 (defect-care 의 Awaiting 과 맞춤)
AWAITING = {
    DialogueState.INIT: "dongho",
    DialogueState.IDENTIFY_RESIDENT: "dongho",
    DialogueState.ASK_FACILITY: "issue",
    DialogueState.PROBE_CAUSE: "cause",
    DialogueState.ADVISE_COST: "confirm",
    DialogueState.COLLECT_CONTACT: "phone",
    DialogueState.TICKET_ISSUED: "done",
    DialogueState.CLOSED: "done",
}


def _view(session_id: str, orc: DialogueOrchestrator, reply: str) -> Dict[str, Any]:
    s = orc.session
    awaiting = AWAITING[orc.state]
    if orc.state == DialogueState.IDENTIFY_RESIDENT and s.building and s.unit and not s.resident_name:
        awaiting = "name"
    if orc.state == DialogueState.COLLECT_CONTACT and s.phone:
        awaiting = "apartment"
    return {
        "session_id": session_id,
        # Gemini가 실패 후 쉬는 중이면 실제로는 규칙 모드로 답하므로 화면에도 그렇게 표시
        "engine": "gemini" if orc.use_llm and llm_status()["available"] else "rules",
        "state": orc.state.value,
        "awaiting": awaiting,
        "reply": reply,
        "session": s.model_dump(),
    }


def _get(session_id: str) -> DialogueOrchestrator:
    now = time.time()
    for sid, (t, _) in list(_sessions.items()):
        if now - t > SESSION_TTL:
            _sessions.pop(sid, None)
            _session_locks.pop(sid, None)
    if session_id not in _sessions:
        raise HTTPException(404, "통화가 종료되었거나 만료되었습니다. 새 통화를 시작하세요.")
    _, orc = _sessions[session_id]
    _sessions[session_id] = (now, orc)
    return orc


class Utterance(BaseModel):
    text: str = Field(..., min_length=1, max_length=1000)


class DecideRequest(BaseModel):
    item_id: str
    cause: str = ""
    symptom: str = ""
    move_in_date: Optional[str] = None


@app.get("/", include_in_schema=False)
def root():
    # 이 서버는 화면이 없는 API 서버라, 주소창으로 열면 API 문서로 보낸다 (접수 화면은 관리자 웹 :3000)
    return RedirectResponse("/docs")


@app.get("/api/health")
def health():
    return {"ok": True, "llm": bool(load_api_key()), "gemini": llm_status(), "items": len(rag.load_items())}


@app.post("/api/dialogue/sessions")
def start_session():
    orc = DialogueOrchestrator(use_llm=bool(load_api_key()))
    sid = uuid.uuid4().hex
    _sessions[sid] = (time.time(), orc)
    _session_locks[sid] = threading.Lock()
    return _view(sid, orc, orc.start_call())


@app.post("/api/dialogue/sessions/{session_id}/messages")
def send_message(session_id: str, body: Utterance):
    orc = _get(session_id)
    with _session_locks.setdefault(session_id, threading.Lock()):
        return _view(session_id, orc, orc.handle_utterance(body.text))


@app.get("/api/dialogue/sessions/{session_id}")
def get_session(session_id: str):
    orc = _get(session_id)
    last = next((h["text"] for h in reversed(orc.session.history) if h["speaker"] == "Assistant"), "")
    return _view(session_id, orc, last)


@app.get("/api/rag/search")
def rag_search(q: str, top_k: int = 5):
    return {"query": q, "candidates": rag.search_policy(q, top_k=top_k)}


@app.post("/api/rag/decide")
def rag_decide(body: DecideRequest):
    try:
        d = rag.decide(body.item_id, body.cause, body.symptom, body.move_in_date)
    except KeyError as e:
        raise HTTPException(404, str(e))
    return {**d.as_dict(), "defect_type": rag.defect_type_of(body.item_id)}


_tts_cache: Dict[tuple[str, str, str], bytes] = {}
_TTS_CACHE_MAX = 128

_TTS_DIGIT = str.maketrans("0123456789", "공일이삼사오육칠팔구")

_PREWARM_PHRASES = [
    "안녕하세요, SH 시설물 접수센터입니다.",
    "살고 계신 단지와 동, 호수, 그리고 계약자분 성함을 말씀해 주세요.",
    "안녕하세요, SH 시설물 접수센터입니다. 살고 계신 단지와 동, 호수, 그리고 계약자분 성함을 말씀해 주세요.",
    "살고 계신 단지와 동, 호수, 그리고 계약자분 성함을 함께 말씀해 주세요.",
    "거주하시는 단지 이름을 말씀해 주세요.",
    "예를 들어 한빛센트럴, 푸른숲마을처럼 말씀해 주세요.",
    "집 안에서 어떤 시설물에 문제가 있으신가요?",
    "네, 천천히 확인해 보시고 결과 말씀해 주세요. 기다리고 있겠습니다.",
    "네, 접수를 위해 몇 가지만 더 여쭤볼게요.",
    "방문 일정 문자를 받으실 휴대폰 번호를 말씀해 주세요.",
    "죄송합니다. 방문 일정 문자를 받으실 휴대폰 번호를 다시 한번 말씀해 주세요.",
    "네, 방문 점검 접수를 해드리도록 하겠습니다.",
    "담당 직원이 업체와 방문 일정을 조율한 뒤, 등록된 휴대폰 번호로 가능한 날짜를 문자 보내드릴게요.",
    "문자 속 링크에서 편하신 날짜를 골라 주시고, 참고할 수 있는 현장 사진도 함께 첨부해 주시면 방문 일정이 확정됩니다. 이용해 주셔서 감사합니다.",
    "네, 방문 점검 접수를 해드리도록 하겠습니다. 담당 직원이 업체와 방문 일정을 조율한 뒤, 등록된 휴대폰 번호로 가능한 날짜를 문자 보내드릴게요. 문자 속 링크에서 편하신 날짜를 골라 주시고, 참고할 수 있는 현장 사진도 함께 첨부해 주시면 방문 일정이 확정됩니다. 이용해 주셔서 감사합니다.",
    "네, 이해해 주셔서 감사합니다.",
    "추후 다른 시설물 문의가 있으시면 언제든 연락해 주세요. 좋은 하루 되세요.",
    "접수를 취소하였습니다.",
    "추가 문의사항이 있으시면 언제든 연락해 주세요. 좋은 하루 되세요.",
]


def _format_phone_for_tts(text: str) -> str:
    """010-2842-7339 -> '공일공 이팔사이 칠삼삼구' (숫자를 한 자리씩 읽도록 변환)."""
    import re
    return re.sub(
        r"(?<!\d)(01\d)[-\s]?(\d{3,4})[-\s]?(\d{4})(?!\d)",
        lambda m: " ".join(g.translate(_TTS_DIGIT) for g in m.groups()),
        text,
    )


def _normalize_text_for_tts(text: str) -> str:
    """구어 낭독을 위한 마크다운·괄호·영문 약어(SH→에스에이치)·휴대폰 번호 정제."""
    import re
    clean_text = text.strip()
    clean_text = re.sub(r"\([^)]*\)", "", clean_text)
    clean_text = re.sub(r"\*\*([^*]+)\*\*", r"\1", clean_text)
    clean_text = re.sub(r"TKT-[A-Za-z0-9-]+", "접수 번호", clean_text)
    clean_text = re.sub(r"https?://\S+", "", clean_text)
    clean_text = re.sub(r"(?<![A-Za-z])SH(?![A-Za-z])", "에스에이치", clean_text)
    clean_text = _format_phone_for_tts(clean_text)
    return re.sub(r"\s+", " ", clean_text).strip()


@app.get("/api/tts")
async def get_tts(text: str, voice: str = "ko-KR-InJoonNeural", rate: str = "+12%"):
    """자연스러운 한국어 신경망(Neural) 음성 합성 실시간 스트리밍 (edge-tts + 자주 쓰는 멘트 캐싱)"""
    import edge_tts
    from fastapi.responses import Response, StreamingResponse

    clean_text = _normalize_text_for_tts(text)
    if not clean_text:
        raise HTTPException(400, "Empty text")

    safe_voice = voice if voice in ("ko-KR-InJoonNeural", "ko-KR-SunHiNeural") else "ko-KR-InJoonNeural"
    cache_key = (clean_text, safe_voice, rate)
    cached = _tts_cache.get(cache_key)
    if cached is not None:
        return Response(content=cached, media_type="audio/mpeg")

    async def audio_stream():
        chunks = []
        async for chunk in edge_tts.Communicate(clean_text, safe_voice, rate=rate).stream():
            if chunk["type"] == "audio" and chunk["data"]:
                chunks.append(chunk["data"])
                yield chunk["data"]
        if chunks:
            if len(_tts_cache) >= _TTS_CACHE_MAX:
                _tts_cache.pop(next(iter(_tts_cache)))
            _tts_cache[cache_key] = b"".join(chunks)

    return StreamingResponse(audio_stream(), media_type="audio/mpeg")


_whisper_model = None
_whisper_lock = threading.Lock()

# 신경망 STT 모델 크기 (.env 또는 환경변수 WHISPER_MODEL). 26.11.26 같은 문장 비교(노트북 CPU):
#   base  : 6초 분량 0.5초, '네 접수해 주세요'→'내 접수해 주세요', '배수관에서'→'배수가 내서' 등 오인식
#   small : 6초 분량 1.5초, 위 문장 모두 정확 → 기본값
WHISPER_MODEL = _setting("WHISPER_MODEL", "small")
# 상담 분야 표기 예시. 없으면 '백삼동 천이백사호'를 '130,204호'로 적는 등 동·호수 인식이 흔들림
# 로컬 음성 인식에 쓸 CPU 스레드 수 (.env 또는 환경변수 WHISPER_THREADS). 기본은 CPU 코어 수(최대 8).
# 26.12.11 같은 5초 문장을 번갈아 반복 측정한 중앙값(18코어 PC, small int8, 인식 결과 모두 동일):
#   라이브러리 기본값 4.7초 / 6~12스레드 3.7~3.9초 / 16스레드 4.3초 (너무 많으면 오히려 느려짐)
WHISPER_THREADS = int(_setting("WHISPER_THREADS", str(min(os.cpu_count() or 4, 8))))
WHISPER_PROMPT = "SH 시설물 민원 접수 상담. 103동 1204호 홍길동입니다. 보일러, 세면대, 변기, 누수, 접수해 주세요."


def _get_whisper_model():
    global _whisper_model
    with _whisper_lock:
        if _whisper_model is None:
            from faster_whisper import WhisperModel
            _whisper_model = WhisperModel(
                WHISPER_MODEL,
                device="cpu",
                compute_type="int8",
                cpu_threads=WHISPER_THREADS,
            )
    return _whisper_model


@app.on_event("startup")
def _preload_whisper():
    """첫 음성 인식이 모델 로딩(첫 실행은 내려받기까지)으로 늦지 않게, 서버가 켜질 때 뒤에서 미리 불러 둔다."""
    def load():
        try:
            _get_whisper_model()
            print(f"[STT] faster-whisper '{WHISPER_MODEL}' 모델 준비 완료 (CPU 스레드 {WHISPER_THREADS}개)")
        except Exception as e:  # 패키지 미설치 등: 음성 인식 요청 때 다시 시도
            print(f"[STT] 모델 미리 불러오기 실패: {e}")

    def prewarm_tts():
        import asyncio
        import edge_tts

        async def run():
            for v in ("ko-KR-InJoonNeural", "ko-KR-SunHiNeural"):
                for phrase in _PREWARM_PHRASES:
                    clean_phrase = _normalize_text_for_tts(phrase)
                    key = (clean_phrase, v, "+12%")
                    if key in _tts_cache:
                        continue
                    try:
                        buf = []
                        async for chunk in edge_tts.Communicate(clean_phrase, v, rate="+12%").stream():
                            if chunk["type"] == "audio" and chunk["data"]:
                                buf.append(chunk["data"])
                        if buf:
                            _tts_cache[key] = b"".join(buf)
                    except Exception:
                        pass
            print(f"[TTS] 자주 쓰는 멘트 {len(_tts_cache)}개 사전 캐싱 완료")

        asyncio.run(run())

    threading.Thread(target=load, daemon=True).start()
    threading.Thread(target=prewarm_tts, daemon=True).start()


def _transcribe(path: str) -> Dict[str, Any]:
    model = _get_whisper_model()
    segments, info = model.transcribe(
        path,
        language="ko",
        beam_size=1,
        condition_on_previous_text=False,
        without_timestamps=True,
        vad_filter=True,
        vad_parameters=dict(min_silence_duration_ms=400),
        initial_prompt=WHISPER_PROMPT,
    )
    # segments는 지연 생성기라 실제 인식은 여기서 일어난다 (그래서 이 함수 전체를 스레드에서 돌린다)
    text = " ".join(segment.text for segment in segments).strip()
    return {
        "text": text,
        "language": info.language,
        "probability": round(float(info.language_probability), 3),
    }


@app.post("/api/stt")
async def post_stt(file: UploadFile = File(...)):
    """자연스러운 한국어 음성 인식 (GROQ_API_KEY 설정 시 Groq Whisper 우선, 없으면 로컬 faster-whisper)
    - 브라우저 녹음 파일(webm/wav/mp3/m4a) 또는 실제 전화 녹음 파일을 전송받아 텍스트로 변환
    """
    import tempfile

    content = await file.read()
    filename = file.filename or "voice.webm"

    groq_key = _setting("GROQ_API_KEY", "")
    if groq_key:
        try:
            import httpx
            async with httpx.AsyncClient(timeout=8.0) as client:
                resp = await client.post(
                    "https://api.groq.com/openai/v1/audio/transcriptions",
                    headers={"Authorization": f"Bearer {groq_key}"},
                    files={"file": (filename, content, file.content_type or "audio/webm")},
                    data={
                        "model": "whisper-large-v3-turbo",
                        "language": "ko",
                        "prompt": WHISPER_PROMPT,
                    },
                )
            if resp.status_code == 200:
                text = resp.json().get("text", "").strip()
                return {"text": text, "language": "ko", "probability": 1.0, "engine": "groq"}
            print(f"[STT] Groq 응답 {resp.status_code}, 로컬 faster-whisper로 대체")
        except Exception as e:
            print(f"[STT] Groq 호출 실패, 로컬 faster-whisper로 대체: {e}")

    suffix = os.path.splitext(filename)[1] or ".webm"
    with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
        tmp.write(content)
        tmp_path = tmp.name

    try:
        # 로컬 음성 인식은 CPU를 몇 초씩 쓰므로 별도 스레드에서 돌린다.
        # 이벤트 루프에서 바로 돌리면 인식하는 동안 TTS·대화 등 다른 요청이 모두 멈춘다.
        return await run_in_threadpool(_transcribe, tmp_path)
    except Exception as e:
        raise HTTPException(500, f"STT 처리 실패: {str(e)}")
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


