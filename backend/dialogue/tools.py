"""대화 엔진이 부르는 도구 API.

- lookup_household : 세대 DB 조회 (아직 목업)
- search_facility  : 수선유지 RAG 검색 — 거주자 말 → 기준표 항목 후보 (backend.rag)
- decide_cost      : 비용 부담 판정 — 항목·경위·입주일 → 부담 주체와 근거 (backend.rag, 규칙 코드)
- create_ticket    : 접수 등록 — 관리자 웹(frontend/defect-care) POST /api/complaints 로 민원 등록 + 업체 자동 배정.
                     방문 일정은 관리자가 업체와 조율해 거주자에게 문자로 보냄. 웹이 꺼져 있으면 임시 접수번호 발급.
"""
from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional

from backend import rag

# 관리자 웹 주소. 비우면 웹에 등록하지 않는다.
WEB_URL = os.getenv("HOMECAREON_WEB_URL", "http://127.0.0.1:3000")

# ── 세대 DB (목업) ─────────────────────────────
# apartment_name 은 관리자 웹의 등록 단지(src/lib/mock-data.ts APARTMENTS) 중 하나여야 업체 자동 배정이 된다.
MOCK_HOUSEHOLDS = {
    ("103동", "1204호"): {
        "resident_name": "홍길동",
        "phone": "010-5678-1234",
        "apartment_name": "한빛센트럴",
        "move_in_date": "2021-04-10",
        "devices": {
            "보일러": {"category": "개별보일러", "model": "경동나비엔 NCB353-20K", "year": 2017},
            "렌지후드": {"category": "주방기구", "model": "하츠 RHD-60", "year": 2017},
            "도어록": {"category": "현관문", "model": "밀레 디지털도어록", "year": 2020},
        },
    },
    ("101동", "501호"): {
        "resident_name": "이영희",
        "phone": "010-1111-2222",
        "apartment_name": "푸른숲마을",
        "move_in_date": "2023-01-15",
        "devices": {"보일러": {"category": "개별보일러", "model": "귀뚜라미 거꾸로 콘덴싱", "year": 2022}},
    },
    ("105동", "1501호"): {  # 입주 1개월 이내 세대: "입주후 1개월내" 기준 시험용
        "resident_name": "김민수",
        "phone": "010-3333-4444",
        "apartment_name": "새솔타운",
        "move_in_date": datetime.now().strftime("%Y-%m-%d"),
        "devices": {},
    },
}


def lookup_household(building: str, unit: str) -> Optional[Dict[str, Any]]:
    """[C 파트] 세대 DB 조회. 등록되지 않은 세대는 시연용 기본값을 돌려준다.

    미등록 세대의 계약자 성함은 비워 둔다(resident_name=None). 대화 엔진은 거주자가 말한 성함을 그대로 쓰고,
    접수에 '세대 DB 미등록·본인 확인 필요'를 남겨 직원이 확인한다. (예전에는 '홍길동'으로 채워서
    다른 이름을 말한 거주자를 홍길동으로 부르거나 불일치로 막는 문제가 있었다)
    """
    data = MOCK_HOUSEHOLDS.get((building, unit))
    if data is None:
        # 연락처·단지는 모르므로 비워 두고, 접수에 동의하면 거주자에게 물어 채운다 (가짜 값으로 접수하지 않음)
        data = {
            "resident_name": None,
            "phone": None,
            "apartment_name": None,
            "move_in_date": None,  # 모름: '입주후 1개월내' 기준은 판정에서 '점검 후 결정'으로 남긴다
            "devices": {},
            "registered": False,
        }
    else:
        data = {**data, "registered": True}
    return {**data, "building": building, "unit": unit}


# ── 등록 단지 ──────────────────────────────────
# 관리자 웹의 등록 단지(GET /api/meta)를 쓰고, 웹이 꺼져 있으면 아래 목록(src/lib/mock-data.ts APARTMENTS 사본)을 쓴다.
FALLBACK_APARTMENTS = [
    "한빛센트럴", "푸른숲마을", "새솔타운", "하늘채움", "행복드림", "누리파크", "솔빛마을", "강변리버뷰", "여의파크",
    "서리풀하임", "노들마을", "아차뜰", "디지털힐스", "망우숲", "이촌하늘", "도봉숲채", "고덕그린", "가산하이츠",
    "인왕마루", "정릉솔뫼",
]
try:
    from pathlib import Path
    _sh_path = Path(__file__).resolve().parents[2] / "knowledge" / "sh_apartments.json"
    if _sh_path.exists():
        _seen = set(FALLBACK_APARTMENTS)
        for _item in json.loads(_sh_path.read_text(encoding="utf-8")):
            _n = (_item.get("name") or "").strip()
            if _n and _n not in _seen:
                _seen.add(_n)
                FALLBACK_APARTMENTS.append(_n)
except Exception:
    pass
_apartments: Optional[List[str]] = None


def apartment_names() -> List[str]:
    global _apartments
    if _apartments is None:
        names: List[str] = []
        if WEB_URL:
            try:
                with urllib.request.urlopen(f"{WEB_URL.rstrip('/')}/api/meta", timeout=3) as res:
                    names = [a["name"] for a in json.loads(res.read().decode("utf-8")).get("apartments", [])]
            except Exception:
                names = []
        if not names:
            return FALLBACK_APARTMENTS  # 웹이 켜지면 다음 호출 때 다시 시도
        _apartments = names
    return _apartments


def _jamo_seq(s: str) -> List[int]:
    out: List[int] = []
    for ch in s:
        if "가" <= ch <= "힣":
            code = ord(ch) - 0xAC00
            cho, jung, jong = code // 588, (code % 588) // 28, code % 28
            jung = {19: 20, 1: 5, 3: 7}.get(jung, jung)
            out.extend([cho, jung, jong])
        else:
            out.append(ord(ch))
    return out


_APT_KOR_DIGIT = {"일": "1", "이": "2", "삼": "3", "사": "4", "오": "5", "육": "6", "칠": "7", "팔": "8", "구": "9"}


def _norm_apt_phonetic(s: str) -> str:
    """단지명 영문/한글·숫자·공백 변형 정규화 ('e편한세상'↔'이편한세상', 'SH-ville'↔'에스에이치빌', '오단지'↔'5단지')."""
    x = re.sub(r"\s+", "", s or "")
    x = re.sub(r"(?<![A-Za-z])[eE](?=[가-힣])", "이", x)
    x = re.sub(r"SH", "에스에이치", x, flags=re.IGNORECASE)
    x = re.sub(r"-?ville", "빌", x, flags=re.IGNORECASE)
    x = re.sub(r"([일이삼사오육칠팔구])(?=단지)", lambda m: _APT_KOR_DIGIT[m.group(1)], x)
    return x


def find_apartment(text: str) -> Optional[str]:
    """거주자 말에서 등록 단지명을 찾는다.
    - '발산지구2단지'처럼 '(임대)' 등 괄호 부가표기를 빼고 말해도 '발산지구2단지(임대)'로 매칭
    - '이 편한 세상', '상도 SH 빌', '한밑센트럴', '하게 오단지' 같은 음운/띄어쓰기 오인식 보정
    """
    t = re.sub(r"\s+", "", text or "")
    t_norm = _norm_apt_phonetic(text or "")
    if not t:
        return None

    candidates: List[tuple[str, str, str]] = []
    for n in apartment_names():
        full = re.sub(r"\s+", "", n)
        base = re.sub(r"\([^)]*\)", "", full)
        if full:
            candidates.append((full, _norm_apt_phonetic(full), n))
        if base and base != full:
            candidates.append((base, _norm_apt_phonetic(base), n))
    candidates.sort(key=lambda x: len(x[0]), reverse=True)

    for key, key_norm, canonical in candidates:
        if len(key) <= 2:
            if re.search(rf"(?<![가-힣]){re.escape(key)}(?:\s*(?:아파트|단지|\d)|에|에서|이|야|요|입니다|이에요|예요|$)", text or ""):
                return canonical
        elif key in t or (key_norm and len(key_norm) >= 3 and key_norm in t_norm):
            return canonical

    # STT 음운 오인식 보정: 1~3어절 조합 창과 자모 유사도 매칭
    words = [re.sub(r"(입니다|이에요|예요|이요|이야|에서|으로|로|의|에|은|는|이|가|을|를|야|요)$", "", w) for w in re.findall(r"[가-힣0-9A-Za-z-]+", text or "")]
    windows: List[str] = []
    for i in range(len(words)):
        for span in (1, 2, 3):
            if i + span <= len(words):
                w = _norm_apt_phonetic("".join(words[i:i + span]))
                if len(w) >= 4:
                    windows.append(w)

    best_name: Optional[str] = None
    best_score = 0.0
    for tok in windows:
        jt = _jamo_seq(tok)
        for key, key_norm, canonical in candidates:
            target = key_norm or key
            if len(target) < 4 or abs(len(tok) - len(target)) > 1:
                continue
            jk = _jamo_seq(target)
            if abs(len(jt) - len(jk)) > 3:
                continue
            matches = sum(1 for a, b in zip(jt, jk) if a == b)
            score = matches / max(len(jt), len(jk))
            thresh = 0.80 if len(target) >= 5 else 0.85
            if score >= thresh and score > best_score:
                best_score = score
                best_name = canonical
    return best_name


# ── 수선유지 RAG ───────────────────────────────

def search_facility(query: str, top_k: int = 5) -> List[Dict[str, Any]]:
    """[B 파트] 거주자 말 → 기준표 항목 후보 (점수 순). 후보가 없으면 빈 목록."""
    return rag.search_policy(query, top_k=top_k)


def decide_cost(item_id: str, cause_detail: str = "", symptom: str = "",
                move_in_date: Optional[str] = None) -> Dict[str, Any]:
    """[B 파트] 비용 부담 판정. LLM이 아니라 기준표 규칙으로 정한다."""
    d = rag.decide(item_id, cause_text=cause_detail or "", symptom_text=symptom or "", move_in_date=move_in_date)
    return {
        "verdict": d.verdict,                       # SH_REPAIR | MGMT_FEE | SITE_CHECK | TENANT_PAY
        "liability_party": d.party,                 # 임대인(SH) | 관리비(공동부담) | 점검 후 결정 | 임차인(거주자)
        "resident_cost_possible": d.resident_cost_possible,
        "rule_id": d.item_id,
        "item_name": d.item_name,
        "basis_text": d.basis,
        "explanation": d.explanation,
        "causes": d.causes,
        "defect_type": rag.defect_type_of(d.item_id),
    }


def inspection_note(item_id: Optional[str], move_in_date: Optional[str] = None) -> str:
    """[B 파트] '원인을 어떻게 아나요?'에 대한 답: 방문 점검·SH 직원 검토 후 결정 + 점검 결과별 부담 (기준표 칸 그대로)."""
    return rag.inspection_note(item_id, move_in_date)


# ── 접수 등록 ──────────────────────────────────

# 가스·전기·화재·갇힘 등 사람이 다칠 수 있는 상황
DANGER = re.compile(r"가스\s?(냄새|새)|누전|감전|스파크|불꽃|화재|타는\s?냄새|연기|갇혔|갇힘|집\s?전체.{0,6}(정전|전기)")
# 물이 새는 상황. '물이 뚝뚝 떨어져'처럼 사이에 말이 끼어도 잡고, STT가 '새요'를 '세요'로 적는 경우도 포함
LEAK = re.compile(
    r"누수|물바다|침수"
    r"|물(?:이|방울|기)?[^.?!]{0,10}?(?:새[요어고는서네]|샌다|샙니|샜|떨어|흘러|흐르|스며|고여|고인|뚝뚝|똑똑|맺혀|쏟|넘쳐|콸콸)"
    r"|물(?:이|방울)?\s?(?:세요|세고|세는|센다|세서|세네)"
)
NOT_LEAK = re.compile(r"(누수|새는\s?(것|거))\S{0,2}\s?(아니|없)")
# 누수 중에서도 바로 출동이 필요한 경우: 양이 많거나, 위에서 떨어지거나(윗집·천장 → 등기구 누전 위험), 전기 설비 근처
BIG_WATER = re.compile(r"쏟|넘쳐|콸콸|물바다|침수|흥건|많이|계속|멈추지\s?않|안\s?멈|안\s?그쳐")
OVERHEAD_OR_ELECTRIC = re.compile(r"천장|천정|윗집|위층|위에서|전등|등기구|형광등|조명|콘센트|스위치|분전반|두꺼비집|차단기")
URGENT = re.compile(r"가스|정전|전기가?\s?(안|나갔|끊)|난방|보일러|온수|뜨거운\s?물|안\s?잠겨|잠기지|안\s?열려|열리지|변기.{0,6}막")


def urgency_of(text: str) -> str:
    """접수 양식 긴급도 (관리자 웹 URGENCY_CRITERIA와 같은 기준)
    - EMERGENCY: 가스·전기·화재·갇힘, 큰 누수(쏟아짐·계속), 천장·윗집에서 새는 물, 전기 설비 근처 누수
    - HIGH: 그 밖의 누수, 난방·온수 불량, 부분 정전, 문 잠금·열림 불량, 변기 막힘
    - NORMAL: 나머지 일반 수선"""
    t = text or ""
    if DANGER.search(t):
        return "EMERGENCY"
    leak = bool(LEAK.search(t)) and not NOT_LEAK.search(t)
    if leak and (BIG_WATER.search(t) or OVERHEAD_OR_ELECTRIC.search(t)):
        return "EMERGENCY"
    if leak or URGENT.search(t):
        return "HIGH"
    return "NORMAL"


def defect_type_of(item_defect_type: str, resident_text: str) -> str:
    """하자 유형 (업체 자동 배정·통계에 쓰임). 기본은 찾은 기준표 항목 경로로 정하지만,
    거주자가 물이 샌다고 말했으면 누수 업체가 가야 하므로 '누수 및 배관'으로 둔다.
    (예: 천장에서 물이 떨어짐 → 기준표는 '천정,벽체 > 도배지'로 판정, 배정은 누수 업체)
    보일러(HVAC)·창호(DOOR_WINDOW)에서 새는 물은 그 설비 업체가 고치므로 그대로 둔다."""
    t = resident_text or ""
    if item_defect_type in ("WALL_FLOOR", "ELECTRIC", "ETC", None, "") and LEAK.search(t) and not NOT_LEAK.search(t):
        return "LEAK_PIPE"
    return item_defect_type or "ETC"


def _digits(s: Optional[str]) -> str:
    return re.sub(r"\D", "", s or "")


def _danji_label(building: Optional[str]) -> Optional[str]:
    """'102동' → '[1단지 2동]' (동 번호 첫 자리 = 단지)"""
    from .korean_number import danji_of
    d = danji_of(building)
    return f"[{d[0]}단지 {d[1]}동]" if d else None


def _complaint_payload(s: Dict[str, Any]) -> Dict[str, Any]:
    """관리자 웹의 민원 입력 형식(ComplaintInput)으로 변환."""
    transcript = "\n".join(
        f"{'상담원(AI)' if h['speaker'] == 'Assistant' else '민원인'}: {h['text']}" for h in s.get("history", [])
    )
    text_all = " ".join(filter(None, [s.get("symptom"), s.get("cause_detail")]))
    return {
        "complainantName": s.get("resident_name") or "",
        "phone": s.get("phone") or "",
        "apartmentName": s.get("apartment_name") or "",
        "building": _digits(s.get("building")),
        "unit": _digits(s.get("unit")),
        "defectType": s.get("defect_type") or "ETC",
        "urgency": s.get("urgency") or urgency_of(text_all),
        "description": " / ".join(filter(None, [
            _danji_label(s.get("building")),
            f"[{s.get('facility_name')}]" if s.get("facility_name") else None,
            s.get("symptom"),
            f"경위: {s['cause_detail']}" if s.get("cause_detail") else None,
        ])),
        "channel": "PHONE_AI",
        "callTranscript": transcript,
        "aiSummary": (
            ("[세대 DB 미등록·본인 확인 필요] " if s.get("household_registered") is False else "")
            + f"[비용판정: {s.get('liability_party')}] {s.get('facility_name')} — "
            f"{s.get('liability_explanation') or ''} 근거: {s.get('liability_reason') or ''}"
        ),
    }


def create_ticket(session_dict: Dict[str, Any]) -> Dict[str, Any]:
    """[C 파트] 접수 등록. 관리자 웹(POST /api/complaints)에 민원으로 올리고 접수번호·자동 배정 업체를 돌려준다.

    방문 일정은 여기서 정하지 않는다. 관리자가 민원 상세에서 배정 업체와 조율한 뒤 거주자에게 일정 선택 문자를 보낸다.
    웹에 연결하지 못하면 임시 접수번호를 발급하고 실패 사유를 남긴다.
    """
    payload = _complaint_payload(session_dict)
    if WEB_URL:
        req = urllib.request.Request(
            f"{WEB_URL.rstrip('/')}/api/complaints",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=8) as res:
                body = json.loads(res.read().decode("utf-8"))
            c = body.get("complaint", {})
            a = body.get("assignment") or {}
            return {
                "registered": True,
                "ticket_id": c.get("receiptNo") or c.get("id"),
                "complaint_id": c.get("id"),
                "contractor_name": (a.get("contractor") or {}).get("name"),
            }
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")
            error = f"관리자 웹 등록 실패 ({e.code}): {detail[:200]}"
        except Exception as e:  # 웹이 꺼져 있는 경우 등
            error = f"관리자 웹 연결 실패: {e}"
    else:
        error = "관리자 웹 주소(HOMECAREON_WEB_URL)가 비어 있음"

    ticket_id = f"TKT-{datetime.now():%Y%m%d%H%M}-{uuid.uuid4().hex[:4].upper()}"
    return {"registered": False, "ticket_id": ticket_id, "error": error, "payload": payload}


def mask_phone(phone: Optional[str]) -> str:
    """010-5678-1234 → 010-****-1234 (통화 중 번호를 다 읽지 않기 위함)"""
    d = _digits(phone)
    return f"{d[:3]}-****-{d[-4:]}" if len(d) >= 10 else "등록된 번호"
