"""접수 긴급도 분류 (관리자 웹 URGENCY_CRITERIA와 같은 기준)"""
import pytest

from backend.dialogue.tools import urgency_of

CASES = [
    # 천장·윗집에서 새는 물, 전기 설비 근처 누수, 큰 누수 → 긴급
    ("천장에서 물이 뚝뚝 떨어져 어제 비 올 때부터", "EMERGENCY"),
    ("천장에서 물이 새요", "EMERGENCY"),
    ("윗집에서 물이 새는 것 같아요", "EMERGENCY"),
    ("욕실 전등 쪽으로 물이 떨어져요", "EMERGENCY"),
    ("싱크대 밑에서 물이 계속 새요", "EMERGENCY"),
    ("물이 쏟아져요", "EMERGENCY"),
    ("가스 냄새가 나요", "EMERGENCY"),
    # 그 밖의 누수, 난방·온수, 잠금 → 높음
    ("싱크대 수전에서 물이 새요", "HIGH"),
    ("세면대 밑에서 물이 세요", "HIGH"),  # STT가 '새요'를 '세요'로 적는 경우
    ("베란다에 물이 고여 있어요", "HIGH"),
    ("변기 쪽 누수가 있어요", "HIGH"),
    ("보일러 온수가 안 나와요", "HIGH"),
    ("도어록이 안 열려요", "HIGH"),
    ("변기가 막혔어요", "HIGH"),
    # 즉시 위험 없는 일반 수선 → 보통
    ("방문 손잡이가 빠졌어요", "NORMAL"),
    ("형광등이 안 켜져요", "NORMAL"),
    ("천장 도배지가 들떴어요", "NORMAL"),
    ("누수는 아니고 벽지가 들떴어요", "NORMAL"),
    ("물이 새로 나온 수전이 헐거워요", "NORMAL"),
    ("세면대 물이 잘 안 빠져요", "NORMAL"),
]


@pytest.mark.parametrize("text,expected", CASES)
def test_urgency_of(text, expected):
    assert urgency_of(text) == expected


def test_ceiling_leak_call_is_emergency():
    from backend.dialogue import tools
    from backend.dialogue.orchestrator import DialogueOrchestrator

    tools.WEB_URL = ""
    o = DialogueOrchestrator(use_llm=False)
    o.start_call()
    for line in ["한빛센트럴 103동 1204호 홍길동입니다", "거실 천장에서 물이 뚝뚝 떨어져요", "어제 비 올 때부터요"]:
        o.handle_utterance(line)
    assert o.session.urgency == "EMERGENCY"
