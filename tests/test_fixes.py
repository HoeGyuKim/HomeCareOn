"""검토에서 찾은 대화·판정 버그 재발 방지 테스트 (26.12.10)."""
from datetime import date

import pytest

from backend import rag
from backend.dialogue import orchestrator as orc_mod
from backend.dialogue import tools
from backend.dialogue.korean_number import extract_dong_ho, is_short_dong, similar_korean_name
from backend.dialogue.orchestrator import DialogueOrchestrator
from backend.dialogue.state import DialogueState
from backend.rag import SH_REPAIR, SITE_CHECK, TENANT_PAY
from backend.rag.causes import DISASTER, OLD, classify_resident


@pytest.fixture(autouse=True)
def no_web(monkeypatch):
    monkeypatch.setattr(tools, "WEB_URL", "")


# 1. 거절 어미가 붙으면 '접수'가 들어 있어도 동의가 아니다
@pytest.mark.parametrize("text", [
    "접수는 안 할게요", "접수 안 할래요", "신청 안 할게요", "접수하지 마세요", "접수 하지 말아 주세요", "싫어요",
])
def test_refusal_is_negative(text):
    assert DialogueOrchestrator(use_llm=False)._rule_intent(text) == "negative"


@pytest.mark.parametrize("text", ["네", "네, 접수해 주세요", "방문 접수 부탁드려요", "진행해 주세요"])
def test_consent_is_affirmative(text):
    assert DialogueOrchestrator(use_llm=False)._rule_intent(text) == "affirmative"


def test_refusal_in_advise_cost_issues_no_ticket():
    orc = DialogueOrchestrator(use_llm=False)
    orc.start_call()
    for t in ["103동 1204호 홍길동입니다", "보일러에서 온수가 갑자기 안 나와요",
              "충격 준 적은 없고 그냥 갑자기 안 나와요"]:
        orc.handle_utterance(t)
    assert orc.state == DialogueState.ADVISE_COST
    orc.handle_utterance("접수는 안 할게요")
    assert orc.session.ticket_id is None and orc.state != DialogueState.TICKET_ISSUED


# 2. 천재지변·노후를 부정하면 원인에서 뺀다
@pytest.mark.parametrize("text, absent", [
    ("태풍 때문은 아니고 그냥 고장났어요", DISASTER),
    ("침수된 적은 없어요", DISASTER),
    ("오래된 건 아니에요", OLD),
])
def test_negated_disaster_and_old_are_dropped(text, absent):
    assert absent not in classify_resident(text)


@pytest.mark.parametrize("text, present", [
    ("태풍 때문에 창문이 깨졌어요", DISASTER),
    ("오래돼서 녹슬었어요", OLD),
])
def test_stated_disaster_and_old_are_kept(text, present):
    assert present in classify_resident(text)


def test_denied_typhoon_is_not_sh_by_disaster():
    item_id = rag.search_policy("보일러 온수가 안 나와요")[0]["id"]
    d = rag.decide(item_id, "태풍 때문은 아니고 그냥 고장났어요", move_in_date="2021-04-10")
    assert d.decided_by != DISASTER


# 3. LLM이 추정한 원인은 거주자가 말하지 않았으면 판정에 쓰지 않는다
class GuessingLLM:
    """거주자가 말하지 않은 '파손'을 원인으로 추정하는 가짜 LLM."""

    def extract_information(self, **kw):
        return {}

    def choose_facility(self, *a, **kw):
        return None

    def generate_natural_reply(self, **kw):
        return ""

    def analyze_cause_and_probe(self, **kw):
        return {"need_more_info": False, "suspected_category": "파손", "clean_cause": "파손"}


def test_llm_guess_cannot_change_liability():
    orc = DialogueOrchestrator(use_llm=False)
    orc.use_llm, orc.llm = True, GuessingLLM()
    orc.start_call()
    for t in ["103동 1204호 홍길동입니다", "보일러에서 온수가 안 나와요", "어제부터 갑자기 안 나와요"]:
        orc.handle_utterance(t)
    assert orc.session.liability_verdict != TENANT_PAY


# 4·5. 동·호수 파싱
@pytest.mark.parametrize("text, expected", [
    ("제 이름은 이동훈입니다", (None, None)),
    ("지금 이동 중이라서요", (None, None)),
    ("사호선 타고 왔어요", (None, None)),
    ("백 삼 동 천 이백 사 호", ("103동", "1204호")),
    ("백삼동천이백사호", ("103동", "1204호")),
    ("이동 중이에요 백삼동 천이백사호", ("103동", "1204호")),
    ("이 동 천이백사 호예요", ("102동", "1204호")),
    ("삼단지 이동 백일호", ("302동", "101호")),
    ("이동이요", ("102동", None)),
])
def test_extract_dong_ho(text, expected):
    assert extract_dong_ho(text) == expected


def test_name_with_dong_is_not_short_dong():
    assert not is_short_dong("제 이름은 이동훈입니다")


# 6. 이름 일부만으로는 본인 확인이 안 된다
def test_partial_name_does_not_verify():
    assert not similar_korean_name("길동", "홍길동")
    assert similar_korean_name("홍길동", "홍길동")
    assert similar_korean_name("홍길동입", "홍길동")   # 조사가 붙은 토큰
    assert similar_korean_name("이형이", "이영희")     # STT 음운 오인식은 계속 허용


# 7. 입주일을 모르면 '입주후 1개월내' 기준은 점검 후 결정
def test_unregistered_household_has_no_move_in_date():
    assert tools.lookup_household("999동", "999호")["move_in_date"] is None


@pytest.mark.parametrize("move_in, verdict", [
    (None, SITE_CHECK),
    ("2021-04-10", TENANT_PAY),
    (date.today().isoformat(), SH_REPAIR),
])
def test_timing_rule_depends_on_known_move_in(move_in, verdict):
    # 1-2-06 도어록: 작동불량(입주후 1개월내)은 SH, 그 뒤 작동불량은 거주자
    assert rag.decide("1-2-06", "도어록이 작동이 안 돼요", move_in_date=move_in).verdict == verdict


# 11. 같은 통화에서 접수를 두 번 등록하지 않는다
def test_ticket_is_created_once(monkeypatch):
    calls = []

    def fake_create(session):
        calls.append(session)
        return {"ticket_id": "TMP-1", "registered": False, "error": "test"}

    monkeypatch.setattr(orc_mod, "create_ticket", fake_create)
    orc = DialogueOrchestrator(use_llm=False)
    orc._issue_ticket()
    reply = orc._issue_ticket()
    assert len(calls) == 1 and "이미 접수" in reply
