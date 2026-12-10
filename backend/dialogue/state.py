"""
HomeCareOn 대화 엔진 상태 및 세션 데이터 정의 모듈 (개선 버전)
"""
from enum import Enum
from typing import Optional, List, Dict, Any
from pydantic import BaseModel, Field


class DialogueState(str, Enum):
    """대화 오케스트레이터의 단계(State) 정의"""
    INIT = "INIT"                           # 초기 상태
    IDENTIFY_RESIDENT = "IDENTIFY_RESIDENT" # 동·호수 및 계약자 성함 확인
    ASK_FACILITY = "ASK_FACILITY"           # 어떤 시설물에 문제가 있는지 질문 (에러코드 등 기술 용어 제외)
    PROBE_CAUSE = "PROBE_CAUSE"             # 고장 발생 경위 및 노후/부주의/상태 확인 질문
    ADVISE_COST = "ADVISE_COST"             # 수선비용 부담 기준 안내 및 기사 방문 접수 여부 확인
    COLLECT_CONTACT = "COLLECT_CONTACT"     # 접수 동의 후 세대 DB에 없는 연락처·단지명을 물어 접수 양식을 채움
    TICKET_ISSUED = "TICKET_ISSUED"         # 접수 완료 → 통화 종료 (방문 일정은 관리자가 업체와 조율 후 문자 발송)
    CLOSED = "CLOSED"                       # 통화 종료 (접수 안 함)


class SessionData(BaseModel):
    """1회 통화 세션 동안 수집/유지되는 민원 데이터 모델"""
    # 1. 세대 정보 (김회규 파트 DB 연동 및 본인 확인)
    building: Optional[str] = Field(None, description="동 (예: 103동)")
    unit: Optional[str] = Field(None, description="호수 (예: 1204호)")
    resident_name: Optional[str] = Field(None, description="발화된 고객 성함")
    db_resident_name: Optional[str] = Field(None, description="SH DB 상의 계약자 성함")
    is_resident_verified: bool = Field(False, description="DB 상의 이름과 일치 여부")
    dong_check: Optional[str] = Field(None, description="동 확인 단계: danji(몇 단지인지 물음) | confirm(동·호수가 맞는지 물음) | redo(다시 말해 달라고 함)")
    short_dong: Optional[int] = Field(None, description="'2동'처럼 단지 없이 말한 동 번호 (단지를 들으면 302동처럼 합침)")
    household_key: Optional[str] = Field(None, description="마지막으로 세대 DB를 조회한 '동 호' (동·호수를 고쳐 말하면 다시 조회)")
    household_registered: Optional[bool] = Field(None, description="세대 DB 등록 여부 (False면 직원 본인 확인 필요)")
    phone: Optional[str] = Field(None, description="연락처")
    apartment_name: Optional[str] = Field(None, description="단지명 (관리자 웹 등록 단지)")
    move_in_date: Optional[str] = Field(None, description="입주일 (YYYY-MM-DD)")

    # 2. 설비 및 고장 내용
    device_category: Optional[str] = Field(None, description="설비 분류 (예: 개별보일러, 렌지후드 등)")
    device_model: Optional[str] = Field(None, description="설비 모델명")
    symptom: Optional[str] = Field(None, description="고장 증상 요약")
    cause_detail: Optional[str] = Field(None, description="전화로 파악한 고장 경위/부주의 여부 답변")
    error_code: Optional[str] = Field(None, description="에러코드 (고객이 자발적으로 말한 경우에만 수집)")
    facility_item_id: Optional[str] = Field(None, description="RAG로 찾은 기준표 항목 id (예: 1-9-11)")
    facility_name: Optional[str] = Field(None, description="기준표 항목 이름 (예: 개별보일러 > 기타부품)")
    facility_candidates: List[Dict[str, Any]] = Field(default_factory=list, description="RAG 검색 후보")
    defect_type: Optional[str] = Field(None, description="관리자 웹 하자 유형 코드 (HVAC 등)")
    facility_retry: int = Field(0, description="시설물을 못 찾아 다시 물어본 횟수")
    facility_text: str = Field("", description="시설물·위치를 설명한 거주자 말 누적 (범위를 좁혀 가며 들은 내용 전체)")
    narrow_count: int = Field(0, description="위치·범위를 좁히려고 되물은 횟수")
    check_guided: bool = Field(False, description="원인을 모를 때 자가 확인 방법을 안내했는지")
    urgency: Optional[str] = Field(None, description="긴급도 코드 (EMERGENCY | HIGH | NORMAL)")

    # 3. 비용 부담 판정 정보 (수선유지 RAG)
    liability_verdict: Optional[str] = Field(None, description="SH_REPAIR | MGMT_FEE | SITE_CHECK | TENANT_PAY")
    liability_party: Optional[str] = Field(None, description="부담 주체: 임대인(SH) / 관리비(공동부담) / 점검 후 결정 / 임차인(거주자)")
    liability_reason: Optional[str] = Field(None, description="판정 근거 (기준표 원문)")
    liability_explanation: Optional[str] = Field(None, description="거주자에게 안내한 판정 설명")
    resident_cost_possible: bool = Field(False, description="사용자 부주의 시 거주자 비용 발생 가능성 여부")
    claims_since_move_in: bool = Field(False, description="입주할 때부터 있었던 하자라고 주장했는지")
    advise_retry: int = Field(0, description="비용 안내 후 추가 응대/항의 횟수")
    probe_count: int = Field(0, description="원인/경위 세부 확인 질문 횟수")
    visit_offered: bool = Field(True, description="현재 턴에서 기사 방문 점검 접수를 제안했는지")

    contact_retry: int = Field(0, description="연락처·단지명을 다시 물어본 횟수")
    phone_pending: Optional[str] = Field(None, description="확인 대기 중인 휴대폰 번호")

    # 4. 접수 (관리자 웹에 민원 등록. 방문 일정은 관리자가 업체와 조율해 거주자에게 문자로 보냄)
    ticket_id: Optional[str] = Field(None, description="접수번호 (관리자 웹 등록 시 웹의 접수번호, 실패 시 임시 번호)")
    complaint_id: Optional[str] = Field(None, description="관리자 웹 민원 id")
    contractor_name: Optional[str] = Field(None, description="자동 배정된 업체")
    ticket_registered: bool = Field(False, description="관리자 웹에 등록되었는지")
    ticket_error: Optional[str] = Field(None, description="관리자 웹 등록 실패 사유")
    call_summary: Optional[str] = Field(None, description="통화 1줄 요약")
    
    # 대화 기록 (User / Assistant)
    history: List[Dict[str, str]] = Field(default_factory=list, description="대화 로그")
