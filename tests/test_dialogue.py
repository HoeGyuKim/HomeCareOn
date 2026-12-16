"""대화 엔진 + 수선유지 RAG 통합 시나리오 (LLM 없이 규칙 모드, 관리자 웹 등록 없이)."""
import pytest

from backend.dialogue import tools
from backend.dialogue.orchestrator import DialogueOrchestrator
from backend.dialogue.state import DialogueState


@pytest.fixture(autouse=True)
def no_web(monkeypatch):
    monkeypatch.setattr(tools, "WEB_URL", "")


def talk(*lines):
    orc = DialogueOrchestrator(use_llm=False)
    replies = [orc.start_call()]
    for line in lines:
        replies.append(orc.handle_utterance(line))
    return orc, replies


def test_boiler_aging_is_sh_and_ticket_issued():
    orc, replies = talk(
        "103동 1204호 홍길동입니다.",
        "보일러에서 온수가 갑자기 안 나와서요.",
        "어제 저녁부터 그랬고요, 충격 주거나 만진 적은 없고 그냥 갑자기 안 나와요.",
        "네, 방문 접수해 주세요.",
    )
    s = orc.session
    assert s.is_resident_verified and s.resident_name == "홍길동"
    assert s.apartment_name == "한빛센트럴"
    assert s.facility_item_id == "1-9-11"
    assert s.defect_type == "HVAC"
    assert s.liability_verdict == "SH_REPAIR"
    assert "SH 부담" in replies[3]
    # 웹 주소를 비웠으므로 내부적으로는 임시 접수번호가 생성되고, 고객 통화 멘트에는 접수번호를 읽지 않는다
    assert orc.state == DialogueState.TICKET_ISSUED and s.ticket_id and s.ticket_error
    assert "방문 점검 접수를 해드리도록 하겠습니다" in replies[4] and s.ticket_id not in replies[4]


def test_name_in_separate_turn():
    orc, replies = talk("백삼 동 천이백사 호요", "홍길동이요")
    assert orc.session.building == "103동" and orc.session.unit == "1204호"
    assert orc.state == DialogueState.ASK_FACILITY


def test_damage_is_tenant_and_decline_closes_call():
    orc, replies = talk(
        "103동 1204호 홍길동입니다",
        "창문 유리가 깨졌어요",
        "거실이요",
        "애가 공 던지다가 깨뜨렸어요",
        "아니요, 제가 직접 고칠게요",
    )
    assert "어느 공간" in replies[2]            # 창문은 방마다 있으니 어느 공간인지 먼저 묻는다
    assert orc.session.liability_verdict == "TENANT_PAY"
    assert "거주자 부담" in replies[4]
    assert orc.state == DialogueState.CLOSED
    assert orc.session.ticket_id is None


def test_unknown_facility_asks_again():
    orc, replies = talk("103동 1204호 홍길동입니다", "그냥 좀 이상해서 전화했어요")
    assert orc.state == DialogueState.ASK_FACILITY
    assert "시설물" in replies[2]
    orc.handle_utterance("변기가 막혔어요")
    assert orc.state == DialogueState.PROBE_CAUSE
    assert orc.session.facility_item_id == "1-4-23"


def test_recent_move_in_malfunction_is_sh():
    orc, replies = talk(
        "105동 1501호 김민수입니다",
        "현관 열쇠 도어록이 고장났어요",
        "그냥 갑자기 안 돼요",
    )
    assert orc.session.liability_verdict == "SH_REPAIR"


def test_consent_registers_complaint_and_ends(monkeypatch):
    """접수 동의 → 관리자 웹에 민원 바로 등록 → '직원이 업체와 일정 조율 후 문자 안내'로 통화 종료 (문자는 아직 안 보냄)."""
    sent = {}

    def fake_create(session):
        sent["payload"] = session
        return {"registered": True, "ticket_id": "MW-20261126-0001", "complaint_id": "c1", "contractor_name": "바른배관설비"}

    monkeypatch.setattr("backend.dialogue.orchestrator.create_ticket", fake_create)
    orc, replies = talk(
        "103동 1204호 홍길동입니다",
        "세면대 밑 배관에서 물이 새요",
        "오래돼서 그런 것 같아요",
        "네 진행해 주세요",
    )
    s = orc.session
    assert orc.state == DialogueState.TICKET_ISSUED and s.ticket_registered
    assert s.ticket_id == "MW-20261126-0001" and s.complaint_id == "c1" and s.contractor_name == "바른배관설비"
    r = replies[4]
    assert "방문 점검 접수를 해드리도록 하겠습니다" in r and "업체와 방문 일정을 조율" in r
    assert "MW-20261126-0001" not in r and "010-****" not in r
    assert not r.rstrip().endswith("?")                       # 통화를 끝내는 문장 (다시 묻지 않음)
    assert "업체와 방문 일정을 조율" in orc.handle_utterance("네?")   # 종료 후 말을 걸어도 같은 안내


# ── Gemini 호출 줄이기: 규칙으로 충분하면 LLM 정보 추출·후보 선택을 건너뛴다 ──

class CountingLLM:
    """Gemini 대신 호출 횟수만 세는 가짜 LLM (응답은 비워서 규칙 문장이 쓰이게 함)."""

    def __init__(self):
        self.calls = {"extract": 0, "choose": 0, "reply": 0}

    def extract_information(self, **kw):
        self.calls["extract"] += 1
        return {}

    def choose_facility(self, *a, **kw):
        self.calls["choose"] += 1
        return None

    def generate_natural_reply(self, **kw):
        self.calls["reply"] += 1
        return ""


def llm_orc():
    orc = DialogueOrchestrator(use_llm=False)
    orc.use_llm, orc.llm = True, CountingLLM()
    orc.start_call()
    return orc


def test_identify_skips_extraction_when_rules_find_everything():
    orc = llm_orc()
    orc.handle_utterance("103동 1204호 홍길동입니다")
    assert orc.llm.calls["extract"] == 0 and orc.state == DialogueState.ASK_FACILITY


def test_identify_name_in_later_turn_skips_extraction():
    orc = llm_orc()
    orc.handle_utterance("103동 1204호요")       # 이름이 없으니 LLM 추출 1번
    assert orc.llm.calls["extract"] == 1
    orc.handle_utterance("홍길동이요")            # 이름을 규칙으로 찾았으니 건너뜀
    assert orc.llm.calls["extract"] == 1 and orc.state == DialogueState.ASK_FACILITY


def test_identify_uses_llm_when_rules_miss():
    orc = llm_orc()
    orc.handle_utterance("저 여기 백삼동 사는 사람인데요")
    assert orc.llm.calls["extract"] == 1


def test_probe_cause_never_extracts():
    orc = llm_orc()
    for t in ["103동 1204호 홍길동입니다", "보일러에서 온수가 안 나와요"]:
        orc.handle_utterance(t)
    before = orc.llm.calls["extract"]
    orc.handle_utterance("오래돼서 그런 것 같아요")
    assert orc.llm.calls["extract"] == before and orc.state == DialogueState.ADVISE_COST


def test_clear_candidate_skips_choose_facility():
    orc = llm_orc()
    orc.handle_utterance("103동 1204호 홍길동입니다")
    orc.handle_utterance("렌지후드가 안 돌아가요")   # 1순위 68.6 vs 2순위 28.6
    assert orc.llm.calls["choose"] == 0 and orc.session.facility_item_id == "1-3-17"


def test_ambiguous_candidate_asks_llm():
    orc = llm_orc()
    assert orc._is_ambiguous([{"score": 10.0}, {"score": 9.0}])
    assert not orc._is_ambiguous([{"score": 10.0}, {"score": 5.0}])


@pytest.mark.parametrize("text,intent", [
    ("네 진행해 주세요", "affirmative"),
    ("ㅇㅇ 진행해줘", "affirmative"),
    ("네", "affirmative"),
    ("아니요, 제가 직접 고칠게요", "negative"),
    ("아니요 접수는 안 할게요", "negative"),
    ("어떻게 해야 할지 모르겠네요", "unknown"),   # '네'가 말끝에 있어도 동의 아님
    ("비용이 얼마나 나올까요", "unknown"),
])
def test_rule_intent(text, intent):
    assert DialogueOrchestrator(use_llm=False)._rule_intent(text) == intent


def test_advise_cost_skips_extraction_when_answer_is_clear(monkeypatch):
    monkeypatch.setattr("backend.dialogue.orchestrator.create_ticket",
                        lambda s: {"registered": True, "ticket_id": "MW-1", "complaint_id": "c1", "contractor_name": None})
    orc = llm_orc()
    for t in ["103동 1204호 홍길동입니다", "렌지후드가 안 돌아가요", "갑자기 멈췄어요"]:
        orc.handle_utterance(t)
    before = orc.llm.calls["extract"]
    orc.handle_utterance("네 진행해 주세요")
    assert orc.llm.calls["extract"] == before and orc.state == DialogueState.TICKET_ISSUED


def test_advise_cost_uses_llm_when_answer_is_unclear():
    orc = llm_orc()
    for t in ["103동 1204호 홍길동입니다", "렌지후드가 안 돌아가요", "갑자기 멈췄어요"]:
        orc.handle_utterance(t)
    before = orc.llm.calls["extract"]
    orc.handle_utterance("음 글쎄요 생각 좀 해볼게요")   # 네/아니요도 질문도 아님 → LLM이 의도 판단
    assert orc.llm.calls["extract"] == before + 1 and orc.state == DialogueState.ADVISE_COST



# ── 접수 의사를 물었을 때 거주자가 되묻는 질문 ──

def to_advise(*lines):
    orc = DialogueOrchestrator(use_llm=False)
    orc.start_call()
    for t in ("103동 1204호 홍길동입니다", *lines):
        orc.handle_utterance(t)
    assert orc.state == DialogueState.ADVISE_COST
    return orc


def test_how_question_explains_inspection_and_asks_again(monkeypatch):
    called = []
    monkeypatch.setattr("backend.dialogue.orchestrator.create_ticket", lambda s: called.append(s))
    orc = to_advise("변기가 깨졌어요", "몰라 그냥 오늘 앉았는데 부셔졌어 몸무게는 120키로야")
    reply = orc.handle_utterance("파손인지 자연적 실크랙인지 어떻게 알아")
    assert "기사님이 방문해" in reply and "SH 담당 직원이 점검 결과를 검토" in reply
    assert "자연적 실크랙으로 확인되면 SH 부담" in reply and "파손, 깨짐으로 확인되면 거주자 부담" in reply
    assert reply.rstrip().endswith("진행해 드릴까요?")
    assert orc.state == DialogueState.ADVISE_COST and not called   # 질문은 접수 동의가 아님


def test_cost_question_when_sh_pays():
    orc = to_advise("보일러에서 온수가 안 나와요", "오래돼서 그런 것 같아요")
    reply = orc.handle_utterance("수리비는 얼마나 나와요?")
    assert "정확한 수리비는" in reply and "내실 비용은 없습니다" in reply


def test_schedule_question_even_with_yes_word(monkeypatch):
    called = []
    monkeypatch.setattr("backend.dialogue.orchestrator.create_ticket", lambda s: called.append(s))
    orc = to_advise("보일러에서 온수가 안 나와요", "오래돼서 그런 것 같아요")
    reply = orc.handle_utterance("네 근데 언제 와요?")
    assert "업체와 조율" in reply and orc.state == DialogueState.ADVISE_COST and not called


def test_question_skips_llm_extraction():
    orc = llm_orc()
    for t in ["103동 1204호 홍길동입니다", "변기가 깨졌어요", "모르겠어요"]:
        orc.handle_utterance(t)
    before = dict(orc.llm.calls)
    reply = orc.handle_utterance("파손인지 실크랙인지 어떻게 알아요?")
    assert orc.llm.calls["extract"] == before["extract"]          # 질문 종류는 규칙으로 판별
    assert orc.llm.calls["reply"] == before["reply"] + 1           # 답변 문장만 LLM이 다듬음 (가짜 LLM은 빈 답 → 규칙 문장)
    assert "점검" in reply


def test_negated_damage_not_classified_as_damage():
    from backend import rag
    d = rag.decide(
        "1-4-11",
        "파손은 없어. 그냥 올때부터 때가 끼어있었어",
        "화장실 타일에 때가 끼어 있는데, 나 입주할 때부터 그랬어",
        "2020-01-01",
    )
    assert "파손" not in d.causes and "오염" in d.causes and d.decided_by == "오염"


def test_since_move_in_old_date_and_persisting_complaint_closes():
    orc = DialogueOrchestrator(use_llm=False)
    orc.start_call()
    orc.handle_utterance("한빛센트럴 103동 1204호 홍길동입니다")  # 세대 DB 입주일 2021-04-10
    orc.handle_utterance("화장실 타일에 때가 끼어 있는데, 나 입주할 때부터 그랬어")
    reply = orc.handle_utterance("파손은 없어. 그냥 올때부터 때가 끼어있었어")
    assert "2021-04-10" in reply and "오래" in reply
    assert "방문 점검 접수를 진행해 드릴까요" not in reply
    assert orc.state == DialogueState.ADVISE_COST

    # 계속 항의하면 담당 직원 확인 후 연락 안내 후 통화 종료 (방문 티켓 발행 안 함)
    close_reply = orc.handle_utterance("아니 진짜 올 때부터 그랬다니까요 너무하네 어떻게 좀 해줘요")
    assert "담당 직원" in close_reply and "확인" in close_reply
    assert orc.state == DialogueState.CLOSED
    assert orc.session.ticket_id is None


def test_tenant_pay_acknowledged_closes_without_ticket():
    orc = DialogueOrchestrator(use_llm=False)
    orc.start_call()
    orc.handle_utterance("한빛센트럴 103동 1204호 홍길동입니다")
    orc.handle_utterance("화장실 타일에 때가 끼어 있는데, 나 입주할 때부터 그랬어")
    orc.handle_utterance("파손은 없어. 그냥 올때부터 때가 끼어있었어")
    close_reply = orc.handle_utterance("네 알겠어요 제가 청소할게요")
    assert orc.state == DialogueState.CLOSED
    assert orc.session.ticket_id is None
    assert "감사합니다" in close_reply


def test_negated_freeze_and_damage_is_sh_repair():
    from backend import rag
    d = rag.decide(
        "1-9-11",
        "최근에 동파나 충격은 없었어. 그냥 갑작스럽게 그렇게 되었어.",
        "보일러가 돌아가는 소리는 나는데 온수가 안나와",
        "2021-04-10",
    )
    assert "동파" not in d.causes and "파손" not in d.causes
    assert d.verdict == "SH_REPAIR"


def test_fluorescent_light_and_bathroom_door_aliases():
    from backend import rag
    light = rag.search_policy("거실 천장에 있는 형광등이 자꾸 깜빡거리다가 안 켜져요")[0]
    assert light["id"] == "1-7-04"
    door = rag.search_policy("아니 화장실 문짝이 뻑뻑해가지고 잘 안 닫혀. 밑에가 바닥에 질질 끌려")[0]
    assert door["id"] == "1-1-13"


def test_doorlock_battery_already_replaced_and_urgent_consent(monkeypatch):
    monkeypatch.setattr(
        "backend.dialogue.orchestrator.create_ticket",
        lambda s: {"registered": True, "ticket_id": "MW-99", "complaint_id": "c99", "contractor_name": "열쇠업체"},
    )
    orc = DialogueOrchestrator(use_llm=False)
    orc.start_call()
    orc.handle_utterance("103동 1204호 홍길동입니다")
    orc.handle_utterance("현관 디지털 도어록이 갑자기 먹통이라 문이 안 잠겨요")
    orc.handle_utterance("새 건전지로 다 갈아 끼워 봤는데도 아예 불도 안 들어오고 소리도 안 나요. 충격 준 적도 없고요")
    assert orc.session.liability_verdict == "SH_REPAIR"
    orc.handle_utterance("네 빨리 기사님 접수 부탁드려요")
    assert orc.state == DialogueState.TICKET_ISSUED


def test_wait_while_checking_stays_in_probe_cause():
    orc = DialogueOrchestrator(use_llm=False)
    orc.start_call()
    orc.handle_utterance("103동 1204호 홍길동입니다")
    orc.handle_utterance("보일러 온도조절기에 불이 안 들어와요")
    reply = orc.handle_utterance("잠시만 확인해볼게.")
    assert orc.state == DialogueState.PROBE_CAUSE
    assert "기다리" in reply or "확인해 보시고" in reply
    assert orc.session.cause_detail is None


def test_personal_computer_rejected_immediately():
    orc = DialogueOrchestrator(use_llm=False)
    welcome = orc.start_call()
    assert "단지" in welcome
    orc.handle_utterance("푸른숲마을 101동 1103호 권승민이야")
    assert orc.session.apartment_name == "푸른숲마을"
    reply = orc.handle_utterance("여기 내꺼 컴퓨터 고쳐줄 수 있어?")
    assert orc.state == DialogueState.CLOSED
    assert "대상" in reply or "제조사" in reply
    assert orc.session.ticket_id is None


def test_phone_number_formatted_for_tts():
    from backend.server import _format_phone_for_tts
    assert _format_phone_for_tts("휴대폰 번호 010-2842-7339로 저장했습니다.") == "휴대폰 번호 공일공 이팔사이 칠삼삼구로 저장했습니다."




# ── 동 번호 규칙: 첫 자리는 단지, 뒤는 동 (102동 = 1단지 2동, 512동 = 5단지 12동) ──────────

@pytest.mark.parametrize("text,dong,ho", [
    ("2동 104호고 김철수야", "102동", "104호"),        # 단지를 빼고 말하면 1단지
    ("24동 501호", "124동", "501호"),
    ("5단지 12동 302호", "512동", "302호"),
    ("오단지 십이동 삼백이호", "512동", "302호"),
    ("103동 1204호", "103동", "1204호"),               # 이미 3자리면 그대로
    ("백삼 동 천이백사 호요", "103동", "1204호"),
])
def test_dong_uses_danji_rule(text, dong, ho):
    from backend.dialogue.korean_number import extract_dong_ho
    assert extract_dong_ho(text) == (dong, ho)


def test_unregistered_household_uses_spoken_name():
    """세대 DB에 없는 세대는 말한 성함으로 진행하고(다른 이름으로 부르지 않음), 접수에 본인 확인 필요를 남긴다."""
    orc, replies = talk("2동 104호고 김철수야", "1단지요", "네 맞아요")
    s = orc.session
    assert (s.building, s.unit, s.resident_name) == ("102동", "104호", "김철수")
    assert orc.state == DialogueState.ASK_FACILITY
    assert all("홍길동" not in r for r in replies)
    assert s.household_registered is False and not s.is_resident_verified
    assert tools._complaint_payload(s.model_dump())["aiSummary"].startswith("[세대 DB 미등록")


def test_name_mismatch_does_not_reveal_registered_name():
    orc, replies = talk("103동 1204호 김철수")
    assert orc.state == DialogueState.IDENTIFY_RESIDENT
    assert "홍길동" not in replies[1] and "일치하지 않습니다" in replies[1]


# ── 천장 누수 / 시설물 정정 ───────────────────────────────

def test_living_room_ceiling_leak_is_sh():
    orc, replies = talk("103동 1204호 홍길동", "거실 천정 누수", "어제부터요, 위층에서 물이 새는 것 같아요")
    s = orc.session
    assert s.facility_item_id == "1-1-02" and s.liability_verdict == "SH_REPAIR"
    assert "화장실" not in replies[2] and "화장실" not in replies[3]
    assert "거실" in replies[3] and "SH 부담" in replies[3]


def test_correcting_facility_rejudges_instead_of_cancelling():
    orc, replies = talk(
        "103동 1204호 홍길동", "화장실 천장 합판이 처졌어요", "어제부터 그랬어요",
        "화장실이 아니라 안방 천정 누수야",
    )
    s = orc.session
    assert orc.state == DialogueState.ADVISE_COST          # 접수 취소(CLOSED)가 아님
    assert s.facility_item_id == "1-1-02" and s.liability_verdict == "SH_REPAIR"
    assert "취소" not in replies[-1] and "안방" in replies[-1]
    # 정정 후에도 접수할 수 있다
    orc.handle_utterance("네 접수해 주세요")
    assert orc.state == DialogueState.TICKET_ISSUED


def test_vague_correction_asks_again():
    orc, replies = talk("103동 1204호 홍길동", "화장실 천장 합판이 처졌어요", "어제부터 그랬어요", "그게 아니라요")
    assert orc.state == DialogueState.ASK_FACILITY
    assert "다시" in replies[-1] and "취소" not in replies[-1]


def test_correction_during_cause_question():
    orc, replies = talk("103동 1204호 홍길동", "화장실 천장 합판이 처졌어요", "화장실 말고 거실 천장에서 물이 새요")
    assert orc.state == DialogueState.PROBE_CAUSE and orc.session.facility_item_id == "1-1-02"


def test_negating_a_cause_is_not_a_correction():
    """'충격은 아니고'는 원인 부정이지 시설물 정정이 아니다. '아니요'는 그대로 접수 거절."""
    orc, replies = talk("103동 1204호 홍길동", "보일러에서 온수가 안 나와요", "충격은 아니고 그냥 갑자기 안 나와요")
    assert orc.state == DialogueState.ADVISE_COST and orc.session.facility_item_id == "1-9-11"
    orc.handle_utterance("아니요 괜찮아요")
    assert orc.state == DialogueState.CLOSED


# ── 위치·범위 좁히기 / 원인 모를 때 자가 확인 안내 / 빈 접수 양식 채우기 ──────────

def test_leak_asks_room_then_spot_before_judging():
    """'물이 새요'만으로 발코니 수전 등으로 단정하지 않고, 어느 공간 → 천장·벽·바닥인지 수전·배관인지 차례로 묻는다."""
    orc, replies = talk("103동 1204호 홍길동", "물이 새요")
    assert orc.state == DialogueState.ASK_FACILITY and orc.session.facility_item_id is None
    assert "어느 공간" in replies[2]
    r = orc.handle_utterance("안방이요")
    assert orc.state == DialogueState.ASK_FACILITY and "천장" in r and "수전" in r
    orc.handle_utterance("천장에서 떨어져요")
    assert orc.state == DialogueState.PROBE_CAUSE and orc.session.facility_item_id == "1-1-02"


def test_leak_with_spot_and_room_goes_straight_to_cause():
    orc, _ = talk("103동 1204호 홍길동", "세면대 밑 배관에서 물이 새요")
    assert orc.state == DialogueState.PROBE_CAUSE


def test_power_out_narrows_scope_room_and_device():
    orc, replies = talk("103동 1204호 홍길동", "불이 안 켜져요")
    assert "집 전체" in replies[2] and "차단기" in replies[2]
    assert "어느 공간" in orc.handle_utterance("한 방만 그래요")
    r = orc.handle_utterance("작은방이요")
    assert "전등" in r and "콘센트" in r
    orc.handle_utterance("전등이요")
    assert orc.state == DialogueState.PROBE_CAUSE and orc.session.facility_item_id == "1-7-04"


def test_whole_house_power_out_is_distribution_board():
    orc, _ = talk("103동 1204호 홍길동", "집 전체 전기가 다 안 들어와요")
    assert orc.state == DialogueState.PROBE_CAUSE and orc.session.facility_item_id == "1-7-01"


def test_unknown_cause_gets_self_check_guide_first():
    orc, replies = talk("103동 1204호 홍길동", "안방 전등이 안 켜져요", "왜 그런지 모르겠어요")
    assert orc.state == DialogueState.PROBE_CAUSE and "전구" in replies[3]
    orc.handle_utterance("전구 새로 갈아 끼워 봤는데도 안 켜져요")
    assert orc.state == DialogueState.ADVISE_COST


def test_unregistered_household_collects_phone_and_apartment(monkeypatch):
    sent = {}
    monkeypatch.setattr("backend.dialogue.orchestrator.create_ticket",
                        lambda s: sent.update(s) or {"registered": True, "ticket_id": "MW-1", "complaint_id": "c1"})
    orc, replies = talk(
        "2동 104호고 김철수야", "1단지요", "네 맞아요", "보일러에서 온수가 안 나와요", "오래돼서 그런 것 같아요", "네 접수해 주세요",
    )
    assert orc.state == DialogueState.COLLECT_CONTACT and "휴대폰 번호" in replies[6]
    r_ask = orc.handle_utterance("공일공 일이삼사 오육칠팔이요")
    assert "010-1234-5678 맞으신가요" in r_ask
    r_ok = orc.handle_utterance("네 맞아요")
    assert "010-1234-5678로 확인했습니다" in r_ok
    assert orc.session.phone == "010-1234-5678"
    assert orc.state == DialogueState.TICKET_ISSUED
    assert sent["phone"] == "010-1234-5678" and sent["apartment_name"] == "1단지" and sent["urgency"] == "HIGH"


def test_phone_confirmation_reject_and_reenter(monkeypatch):
    monkeypatch.setattr("backend.dialogue.orchestrator.create_ticket",
                        lambda s: {"registered": True, "ticket_id": "MW-2", "complaint_id": "c2"})
    orc, _ = talk(
        "푸른숲마을 101동 1103호 권승민입니다", "보일러에서 온수가 안 나와요", "오래돼서 그런 것 같아요", "네 접수해 주세요",
    )
    assert orc.state == DialogueState.COLLECT_CONTACT
    r1 = orc.handle_utterance("공일공이팔사이 칠삼삼구")
    assert "010-2842-7339 맞으신가요" in r1
    r2 = orc.handle_utterance("아니요 010-1234-5678이야")
    assert "010-1234-5678 맞으신가요" in r2
    r3 = orc.handle_utterance("네 맞아요")
    assert "010-1234-5678로 확인했습니다" in r3
    assert orc.session.phone == "010-1234-5678"
    assert orc.state == DialogueState.TICKET_ISSUED


@pytest.mark.parametrize("text,phone", [
    ("010-1234-5678", "010-1234-5678"),
    ("공일공 일이삼사 오육칠팔", "010-1234-5678"),
    ("제 번호는 010 9876 5432예요", "010-9876-5432"),
    ("몰라요", None),
])
def test_extract_phone(text, phone):
    from backend.dialogue.korean_number import extract_phone
    assert extract_phone(text) == phone


# ── 단지 없이 짧게 말한 동은 정확한 동을 다시 확인 / 접수 내용에 단지 표시 ──────────

def test_short_dong_asks_danji_then_confirms_dongho():
    """'2동'이라고 하면 1단지로 추정하지 않고 몇 단지인지 묻고, 들은 동·호수가 맞는지 다시 확인한다."""
    orc, replies = talk("2동 104호 김철수예요")
    assert orc.state == DialogueState.IDENTIFY_RESIDENT and orc.session.building is None
    assert "몇 단지" in replies[1]
    r = orc.handle_utterance("3단지요")
    assert orc.session.building == "302동" and "302동 104호가 맞으신가요" in r and "3단지 2동" not in r
    orc.handle_utterance("네 맞아요")
    assert orc.state == DialogueState.ASK_FACILITY and orc.session.building == "302동"


def test_short_dong_answered_with_full_dong_is_confirmed():
    orc, replies = talk("2동 104호 김철수예요", "5단지 2동이에요")
    assert orc.session.building == "502동" and "맞으신가요" in replies[2]
    orc.handle_utterance("네")
    assert orc.state == DialogueState.ASK_FACILITY


def test_confirm_no_asks_dongho_again():
    orc, replies = talk("2동 104호 김철수예요", "3단지요", "아니요")
    assert orc.state == DialogueState.IDENTIFY_RESIDENT and "단지와 함께 다시" in replies[3]
    r = orc.handle_utterance("4단지 2동 105호요")
    assert orc.session.building == "402동" and orc.session.unit == "105호" and "402동 105호가 맞으신가요" in r
    orc.handle_utterance("네 맞아요")
    assert orc.state == DialogueState.ASK_FACILITY


def test_confirm_with_corrected_unit_asks_again():
    orc, replies = talk("2동 104호 김철수예요", "3단지요", "아니요 1104호예요")
    assert orc.session.unit == "1104호" and "302동 1104호가 맞으신가요" in replies[3]


def test_korean_danji_answer():
    orc, replies = talk("이동 백사호 김철수예요", "삼단지요")
    assert orc.session.building == "302동" and "맞으신가요" in replies[2]


def test_three_digit_dong_not_asked_again():
    orc, _ = talk("103동 1204호 홍길동")
    assert orc.state == DialogueState.ASK_FACILITY


def test_payload_has_danji():
    assert tools._complaint_payload({"building": "512동", "unit": "302호"})["description"].startswith("[5단지 12동]")


# ── 확인 질문에 "응"이라고 답하면 다시 안내하지 않고 바로 절차(비용 부담·방문 점검)를 안내 ──────────

class ProbingLLM(CountingLLM):
    """경위를 들으면 확인 질문을 한 번 하고, 그 뒤에도 계속 더 묻고 싶어 하는 가짜 LLM."""

    def analyze_cause_and_probe(self, **kw):
        self.calls.setdefault("probe", []).append(kw["probe_count"])
        return {"need_more_info": True, "follow_up_question": "후드 콘센트에 다른 가전을 꽂으면 전기가 들어오나요?",
                "suspected_category": "작동불량", "clean_cause": "작동불량"}


def test_yes_to_check_question_goes_straight_to_procedure():
    orc = DialogueOrchestrator(use_llm=False)
    orc.use_llm, orc.llm = True, ProbingLLM()
    orc.start_call()
    for t in ["103동 1204호 홍길동입니다", "렌지후드가 안 켜져요"]:
        orc.handle_utterance(t)
    q = orc.handle_utterance("어제부터 전원이 안 켜져")
    assert "콘센트" in q and orc.state == DialogueState.PROBE_CAUSE     # LLM 확인 질문 1번
    r = orc.handle_utterance("응")
    assert orc.state == DialogueState.ADVISE_COST                     # 더 묻지 않고 바로 판정
    assert "모르" not in r and "괜찮아요" not in r
    assert "비용 부담" in r and "방문 점검 접수" in r


def test_short_answer_is_not_treated_as_unknown_cause():
    orc, replies = talk("103동 1204호 홍길동", "안방 전등이 안 켜져요", "어제부터요")
    assert orc.state == DialogueState.ADVISE_COST and "괜찮아요" not in replies[3]   # '모른다'고 하지 않았으면 바로 판정


# ── STT 오인식 보정 테스트 ──────────

def test_stt_phonetic_resident_name():
    orc, _ = talk("101동 501호 이형이 입니다.")
    assert orc.session.building == "101동"
    assert orc.session.unit == "501호"
    assert orc.session.resident_name == "이영희"
    assert orc.state == DialogueState.ASK_FACILITY


def test_stt_dong_ho_typo_normalization():
    orc, _ = talk("105동 1500이로 김민수입니다.")
    assert orc.session.building == "105동"
    assert orc.session.unit == "1501호"
    assert orc.session.resident_name == "김민수"
    assert orc.state == DialogueState.ASK_FACILITY


def test_stt_space_stripped_personal_item():
    orc, _ = talk("한빛센트럴 101동 1103호 홍길동입니다", "개인적으로 구매한 공기청 전기가 고장 났어요")
    assert orc.state == DialogueState.CLOSED


def test_stt_rag_typo_normalization_gongdong_hyeonggwan():
    orc, _ = talk("한빛센트럴 101동 1103호 홍길동입니다", "1층 공동형관 자동문이 안 열려요")
    assert orc.session.facility_item_id == "2-1-15"


def test_stt_self_handle_closing_without_ticket():
    orc, _ = talk(
        "한빛센트럴 101동 1103호 홍길동입니다",
        "거실, 천장 형광 등이 깜빡거려요.",
        "정구 수명이 다 된 것 같아요. 안 갈아 봤어요.",
        "네 알겠어요. 제가 처리할게요.",
    )
    assert orc.state == DialogueState.CLOSED
    assert orc.session.ticket_id is None


def test_require_danji_when_name_then_dongho():
    orc, replies = talk("안녕 난 권승민이이ㅑ", "101동 1103호야")
    assert orc.state == DialogueState.IDENTIFY_RESIDENT
    assert "단지" in replies[1]
    assert "단지" in replies[2]
    orc.handle_utterance("푸른숲마을이야")
    assert orc.state == DialogueState.ASK_FACILITY
    assert orc.session.apartment_name == "푸른숲마을"
    assert orc.session.resident_name == "권승민"


def test_require_danji_when_dongho_then_name():
    orc, replies = talk("101동 1103호야", "권승민이야")
    assert orc.state == DialogueState.IDENTIFY_RESIDENT
    assert "단지" in replies[2]
    orc.handle_utterance("푸른숲마을")
    assert orc.state == DialogueState.ASK_FACILITY
    assert orc.session.apartment_name == "푸른숲마을"


def test_greeting_and_danji_not_treated_as_name():
    orc, replies = talk("안녕 난 101동 1103호 살아", "한빛 센트럴이야")
    assert orc.state == DialogueState.IDENTIFY_RESIDENT
    assert orc.session.apartment_name == "한빛센트럴"
    assert orc.session.resident_name is None
    assert "성함" in replies[2]
    orc.handle_utterance("권승민이야")
    assert orc.state == DialogueState.ASK_FACILITY
    assert orc.session.resident_name == "권승민"


def test_real_sh_apartments_recognized():
    orc, _ = talk("하계5단지 101동 1103호 권승민입니다")
    assert orc.state == DialogueState.ASK_FACILITY
    assert orc.session.apartment_name == "하계5단지"
    orc2, _ = talk("성산 아파트 101동 1103호 권승민입니다")
    assert orc2.state == DialogueState.ASK_FACILITY
    assert orc2.session.apartment_name == "성산"


def test_sh_apartments_without_parens_and_fuzzy_match():
    import re
    orc, _ = talk("난 발산지구2단지 101동 102호 사는 권승민이야")
    assert orc.state == DialogueState.ASK_FACILITY
    assert orc.session.apartment_name == "발산지구2단지(임대)"
    assert orc.session.resident_name == "권승민"

    orc2, _ = talk("한밑센트럴 101동 102호 권승민입니다")
    assert orc2.state == DialogueState.ASK_FACILITY
    assert orc2.session.apartment_name == "한빛센트럴"

    # DB 내 모든 단지(괄호 생략 발화 포함)가 인식되는지 전수 확인
    for apt in tools.FALLBACK_APARTMENTS:
        spoken = re.sub(r"\([^)]*\)", "", apt).strip()
        matched = tools.find_apartment(f"난 {spoken} 101동 102호 사는 권승민이야")
        assert matched is not None, f"{apt} ({spoken}) 인식 실패"


def test_prefixed_danji_name_preserved():
    orc, _ = talk("나 가산1단지 살고 백일동 천백삼호에 살아.", "권승민이야")
    assert orc.state == DialogueState.ASK_FACILITY
    assert orc.session.apartment_name == "가산1단지"
    assert orc.session.building == "101동"
    assert orc.session.unit == "1103호"
    assert orc.session.resident_name == "권승민"


def test_informal_bathroom_leak_narrows_to_ceiling():
    orc, _ = talk("한빛센트럴 101동 1103호 권승민입니다", "욕실에 물이 자꾸새")
    assert orc.state == DialogueState.ASK_FACILITY
    orc.handle_utterance("어제부터 욕실 천장에서 물이 뚝뚝 떨어져")
    assert orc.session.facility_item_id == "1-4-04"
    assert orc.state == DialogueState.PROBE_CAUSE


def test_probe_cause_regrounds_facility_on_specific_spot():
    orc, _ = talk("한빛센트럴 101동 1103호 권승민입니다")
    orc.state = DialogueState.PROBE_CAUSE
    orc.session.facility_item_id = "1-4-29"
    orc.session.facility_text = "욕실에 물이 자꾸새"
    orc.session.facility_candidates = [{"id": "1-4-29", "score": 8.0}]
    orc.handle_utterance("어제부터 욕실 천장에서 물이 뚝뚝 떨어져")
    assert orc.session.facility_item_id == "1-4-04"


def test_parallel_negation_dongpana_shock_is_sh_repair():
    orc, _ = talk(
        "신기목련 101동 205호 사는 조현우입니다",
        "보일러가 돌아가는 소리는 나는데 난방이 전혀 안 돼요",
        "최근에 동판아 외부 충격은 없었어요. 갑자기 안 따뜻해져요",
    )
    assert orc.session.liability_verdict == "SH_REPAIR"


def test_phonetic_sh_and_epyeonhan_apartments():
    orc1, _ = talk("이 편한 세상 101동 1502호 사는 황서윤입니다")
    assert orc1.session.apartment_name == "e편한세상(보문4)"
    assert orc1.state == DialogueState.ASK_FACILITY

    orc2, _ = talk("상도 SH 빌 101동 401호 사는 임채원입니다")
    assert orc2.session.apartment_name == "상도SH-ville"
    assert orc2.state == DialogueState.ASK_FACILITY


def test_stt_dong_ho_400idong_and_10105ho():
    from backend.dialogue.korean_number import extract_dong_ho, is_short_dong
    assert not is_short_dong("400이동, 102호입니다")
    assert extract_dong_ho("400이동, 10105호") == ("402동", "1105호")


def test_danji_reask_does_not_overwrite_resident_name():
    orc, _ = talk("102동 603호 사는 송지아입니다", "녹천역 두산 위배입니다")
    assert orc.session.resident_name == "송지아"
    assert orc.state == DialogueState.ASK_FACILITY


def test_context_stt_yoksil_chanjang_maps_to_ceiling():
    orc, _ = talk("성산 아파트 102동 502호 사는 이서연입니다", "욕실, 찬장에서 물이 뚝뚝 떨어져요")
    assert orc.session.facility_item_id == "1-4-04"


def test_normal_use_glass_break_is_site_check():
    orc, _ = talk(
        "한빛센트럴 101동 1103호 권승민입니다",
        "거실 유리창이 깨졌어요",
        "따로 이유는 없었던 것 같아. 그냥 크게 충격을 주지 않았고 창문을 열었는데 창문이 깨졌어",
    )
    assert orc.session.liability_verdict == "SITE_CHECK"
    assert orc.session.visit_offered is True


def test_protest_aninde_does_not_close_as_understood():
    orc, _ = talk(
        "한빛센트럴 101동 1103호 권승민입니다",
        "거실 유리창이 깨졌어요",
        "제가 물건 옮기다가 부딪혀서 깨졌어요",
    )
    assert orc.state == DialogueState.ADVISE_COST
    assert orc.session.visit_offered is False
    reply = orc.handle_utterance("이게 내가 무리를 줘서 연것도 아닌데 깨졌다니까?")
    assert "이해해 주셔서 감사합니다" not in reply
    assert orc.state == DialogueState.ADVISE_COST


def test_danji_with_particle_and_name_preserved():
    orc, _ = talk("안녕. 내 이름은 권승민이고 나는 한미 센트럴의 백일동 백이십삼호에 살고 있어.")
    assert orc.session.apartment_name == "한빛센트럴"
    assert orc.session.building == "101동"
    assert orc.session.unit == "123호"
    assert orc.session.resident_name == "권승민"
    assert orc.state == DialogueState.ASK_FACILITY


def test_unregistered_danji_fallback_does_not_swallow_sentence():
    orc, _ = talk("안녕. 내 이름은 권승민이고 나는 미등록 센트럴의 백일동 백이십삼호에 살고 있어.")
    assert orc.session.apartment_name == "미등록센트럴"
    assert orc.session.resident_name == "권승민"
    assert orc.state == DialogueState.ASK_FACILITY


def test_toilet_floor_leak_does_not_match_wallpaper():
    orc, replies = talk(
        "한빛센트럴 101동 123호 권승민입니다",
        "어 우리 집에 욕실에서 물이 새고 있어.",
        "변기에서 변기 바닥에서 물이 새고 있어.",
    )
    assert orc.session.facility_item_id != "1-1-02"
    assert "양변기" in (orc.session.facility_name or "")
    assert "위층에서 내려오는" not in replies[-1]


def test_tenant_pay_has_more_question_does_not_close():
    orc, _ = talk(
        "한빛센트럴 101동 1103호 권승민입니다",
        "거실 전등에 불이 안 들어와요",
        "어제부터 그랬고 충격은 없었어요. 전구는 교체해봤는데 안 켜져요",
    )
    assert orc.state == DialogueState.ADVISE_COST
    assert orc.session.visit_offered is False
    reply = orc.handle_utterance("응 있어")
    assert orc.state == DialogueState.ADVISE_COST
    assert reply == "네, 어떤 점이 궁금하신가요? 편하게 말씀해 주세요."
    assert "이해해 주셔서 감사합니다" not in reply


def test_since_move_in_unregistered_switches_to_sh_repair():
    orc, replies = talk(
        "한빛센트럴 101동 1120호 권승민입니다",
        "거실 천장에 전등이 안 들어와요",
        "입주할 때부터 안 들어왔어. 전등을 교체하지 않았어.",
    )
    assert orc.state == DialogueState.ADVISE_COST
    assert orc.session.liability_verdict == "SH_REPAIR"
    assert orc.session.liability_party == "임대인(SH)"
    assert orc.session.visit_offered is True
    assert "방문 점검" in replies[-1]
