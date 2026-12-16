"""
HomeCareOn 대화 오케스트레이터(Dialogue Orchestrator) 개선 모듈

반영된 설계 요구사항:
1. 동·호수뿐만 아니라 SH 등록 세대 DB와 계약자 성함 대조 확인
2. '에러코드' 같은 기술 용어 배제 ➔ "어떤 시설물에 문제가 있으신가요?"로 직관적 질문
3. 전화상으로 고장 경위 및 사용 부주의/동파 여부를 자연스럽게 사전 청취 후 비용 판정
4. 팩트 기반 비용 부담 안내 및 방문 접수 의사 확인 후 티켓 발행
"""
from typing import Dict, Any, Optional
import json
import re

from backend import rag
from backend.rag import causes as C
from backend.rag.liability import is_recent, speak_name
from .state import DialogueState, SessionData
from .korean_number import (extract_dong_ho, extract_error_code, extract_name, extract_phone, is_short_dong,
                            danji_of, parse_korean_number, similar_korean_name)
from .tools import (lookup_household, search_facility, decide_cost, create_ticket, mask_phone, inspection_note,
                    find_apartment, urgency_of, defect_type_of)
from .llm_client import GeminiClient


class DialogueOrchestrator:
    def __init__(self, use_llm: bool = True):
        self.state = DialogueState.INIT
        self.session = SessionData()
        self.use_llm = use_llm
        self.llm = GeminiClient() if use_llm else None

    def start_call(self) -> str:
        """통화 연결 시 첫 안내 멘트: 단지·동·호수 및 계약자 성함 질문"""
        self.state = DialogueState.IDENTIFY_RESIDENT
        welcome_msg = "안녕하세요, SH 시설물 접수센터입니다. 살고 계신 단지와 동, 호수, 그리고 계약자분 성함을 말씀해 주세요."
        self._record_history("Assistant", welcome_msg)
        return welcome_msg

    def handle_utterance(self, user_text: str) -> str:
        """거주자의 음성 텍스트를 받아 단계별로 처리합니다."""
        user_text = user_text.strip()
        self._record_history("User", user_text)

        if self.state == DialogueState.TICKET_ISSUED:
            return ("접수는 완료되었습니다. 담당 직원이 업체와 방문 일정을 조율한 뒤 가능한 날짜를 문자로 보내드릴게요. "
                    "다른 문의가 있으시면 새로 전화해 주세요.")
        if self.state == DialogueState.CLOSED:
            return "이미 처리가 끝난 통화입니다. 추가 문의가 있으시면 새로 전화해 주세요."

        # 1. LLM 자연어 파싱 (엔티티 및 의도 추출) — 규칙으로 충분하면 건너뛰어 응답을 빠르게 한다
        nlu_result = {}
        if self.use_llm and self.llm and self._needs_llm_extraction(user_text):
            nlu_result = self.llm.extract_information(
                state=self.state.value,
                user_utterance=user_text,
                current_session=self.session.model_dump(exclude={"history"})
            )

        # 2. 상태별 핸들러 실행
        if self.state == DialogueState.IDENTIFY_RESIDENT:
            return self._handle_identify_resident(user_text, nlu_result)

        elif self.state == DialogueState.ASK_FACILITY:
            return self._handle_ask_facility(user_text, nlu_result)

        elif self.state == DialogueState.PROBE_CAUSE:
            return self._handle_probe_cause(user_text, nlu_result)

        elif self.state == DialogueState.ADVISE_COST:
            return self._handle_advise_cost(user_text, nlu_result)

        elif self.state == DialogueState.COLLECT_CONTACT:
            return self._handle_collect_contact(user_text)

        return "말씀을 잘 이해하지 못했습니다. 다시 한번 말씀해 주시겠어요?"

    # 접수 의사 표현 (규칙). '아니요, 접수는 안 할게요'처럼 거절 표현이 있으면 '접수'가 있어도 거절
    YES_KEYWORDS = ["접수", "해주세요", "해 주세요", "부탁", "진행", "해줘", "도와줘", "도와 줘", "도와주세요", "도와 주세요", "맞아", "신청", "좋아요", "그렇게 해"]
    # "네/예/응/어"는 '모르겠네요'처럼 말끝에도 나오므로 단독으로 쓰였을 때만 동의로 본다
    YES_SHORT = re.compile(r"(^|\s)(네|예|응|어|ㅇㅇ|넵|예예|네네)([\s,.!~]|$)")
    NO_KEYWORDS = [
        "아니", "안해", "안 해", "괜찮", "취소", "제가 직접", "직접 할", "직접 고칠", "됐어요", "필요 없",
        "갈아볼게", "갈아 볼게", "사서 갈", "고쳐볼게", "제가 할게", "제가 청소", "제가 뚫",
        "제가 처리", "직접 처리", "알아서 할", "제가 알아서",
    ]
    # '접수는 안 할게요', '신청 안 할래요', '접수하지 마세요', '하지 말아 주세요', '싫어요'처럼
    # 거절 어미가 붙은 경우. '접수'가 들어 있어도 동의로 보면 안 된다.
    NO_PATTERN = re.compile(r"안\s?(할|해|하겠|하고|함|받을|받고)|하지\s?(마|말|않)|말아\s?주|싫")

    def _rule_intent(self, user_text: str) -> str:
        """'affirmative' | 'negative' | 'unknown'"""
        if any(k in user_text for k in self.NO_KEYWORDS) or self.NO_PATTERN.search(user_text):
            return "negative"
        if self.YES_SHORT.search(user_text) or any(k in user_text for k in self.YES_KEYWORDS):
            return "affirmative"
        return "unknown"

    # 2순위 점수가 1순위의 이 비율 이상이면 '헷갈림'으로 보고 LLM에 고르게 한다.
    # 시험 문장들에서 확실한 경우는 2순위가 1순위의 0.4~0.75 정도였다.
    AMBIGUOUS_RATIO = 0.8

    def _is_ambiguous(self, candidates: list) -> bool:
        if len(candidates) < 2 or not candidates[0].get("score"):
            return False
        return candidates[1]["score"] / candidates[0]["score"] >= self.AMBIGUOUS_RATIO

    def _needs_llm_extraction(self, user_text: str) -> bool:
        """이번 발화에 LLM 정보 추출이 필요한지. Gemini 호출은 1~2초(혼잡하면 10초 이상)라 꼭 필요할 때만 부른다."""
        if self.state == DialogueState.IDENTIFY_RESIDENT:
            if self.session.dong_check:
                return False  # 단지·동 확인 답("3단지요", "네 맞아요")은 규칙으로 처리
            # 동·호수·이름을 규칙으로 (이번 발화 + 앞서 들은 것) 모두 얻었으면 불필요
            dong, ho = extract_dong_ho(user_text)
            s = self.session
            return not ((s.building or dong) and (s.unit or ho) and (s.resident_name or extract_name(user_text)))
        if self.state == DialogueState.PROBE_CAUSE:
            # 경위 단계는 발화 원문을 그대로 판정에 쓰므로 추출 결과를 쓰지 않는다
            return False
        if self.state == DialogueState.ADVISE_COST:
            # "네 / 아니요"가 분명하거나 질문임이 분명하면 불필요, 애매할 때만 LLM이 의도를 판단
            return self._question_kind(user_text) is None and self._rule_intent(user_text) == "unknown"
        if self.state == DialogueState.ASK_FACILITY:
            # 위치를 되물을 차례이거나, 지금까지 들은 말로 RAG 후보가 잡히면 LLM 추출을 건너뛴다
            text = f"{self.session.facility_text} {user_text}".strip()
            if self._narrow_question(text) is not None:
                return False
            return not bool(search_facility(text))
        if self.state == DialogueState.COLLECT_CONTACT:
            return False  # 전화번호·단지명은 규칙으로 뽑는다
        return True

    # 접수 의사를 물었는데 거주자가 되묻는 질문 (규칙으로 종류만 가린다)
    QUESTION_PATTERNS = [
        ("how", re.compile(
            r"어떻게\s?(알|판단|결정|구분|확인|정해|가려)|누가\s?(정|판단|결정|확인)|뭘로|무엇으로|"
            r"기준이\s?뭐|어떤\s?기준|확실(해|한가|하냐)|맞는지|억울|왜\s?(제가|내가|저한테|나한테)|제\s?(잘못|탓)|내\s?(잘못|탓)")),
        ("cost", re.compile(r"얼마|비용이|돈이|가격|금액|수리비|청구|내야")),
        ("schedule", re.compile(r"언제|며칠|몇\s?시|날짜|(?:빨리|급하게|오늘|내일|당장)\s*(?:올\s?수|오실\s?수|가능|되나|될까|오나요|와요)")),
    ]

    def _question_kind(self, user_text: str) -> Optional[str]:
        for kind, pat in self.QUESTION_PATTERNS:
            if pat.search(user_text):
                return kind
        return None

    MOVE_IN_CLAIM_PATTERN = re.compile(
        r"입주\s*(할|했을|전|당시|초|때|부터)|올\s*때\s*부터|들어올\s*때|이사\s*(왔을|올|들어올)\s*때|처음\s*부터|원래\s*(그랬|있었|부터)"
    )
    PERSIST_COMPLAINT_PATTERN = re.compile(
        r"그랬다니까|진짜|억울|너무하|해\s?줘요|해\s?달라|어떻게\s?좀|말이\s?안|답답|짜증|화나|안\s?된다고|왜\s?안|왜\s?내|책임|억지"
    )

    def _claims_since_move_in(self, user_text: str) -> bool:
        return bool(self.MOVE_IN_CLAIM_PATTERN.search(user_text))

    def _is_persisting_complaint(self, user_text: str) -> bool:
        return bool(self.PERSIST_COMPLAINT_PATTERN.search(user_text))

    def _answer_question(self, kind: str, user_text: str) -> str:
        """거주자 질문에 대한 답. 원인·부담을 단정하지 않고 '방문 점검 + SH 직원 검토 후 결정'으로 안내한 뒤 접수 여부를 다시 묻는다."""
        note = inspection_note(self.session.facility_item_id, self.session.move_in_date)
        if kind == "cost":
            facts = ("정확한 수리비는 기사님이 방문해 원인과 수리 범위를 확인한 뒤 담당 직원이 안내해 드립니다. "
                     + ("지금 기준으로는 SH 부담이라, 점검 결과도 같다면 거주자분이 내실 비용은 없습니다. "
                        if self.session.liability_verdict == "SH_REPAIR" else "")
                     + note)
        elif kind == "schedule":
            facts = ("방문 날짜는 접수 후 담당 직원이 업체와 조율해서 정합니다. 조율된 가능한 날짜를 문자로 보내드리면, "
                     "문자 속 링크에서 편하신 날짜를 골라 주시면 방문 일정이 확정됩니다.")
        elif kind == "how":
            facts = note
        else:
            facts = "말씀하신 내용은 접수 내용에 함께 적어 담당 직원에게 전달하겠습니다. " + note
        ask = " 기사님 방문 점검 접수를 진행해 드릴까요?"

        guidance = (
            f"거주자가 방금 질문함. 아래 사실만으로 답할 것: {facts} "
            + ("'기사님 방문 점검 후 SH 담당 직원이 검토해 최종 결정한다'는 절차와, "
               "'점검에서 ~로 확인되면 SH 부담, ~로 확인되면 거주자 부담'이라는 결과별 부담 안내를 "
               "항목 이름 그대로 반드시 포함할 것. " if kind in ("how", "other", "cost") else "")
            + "원인이나 부담 주체를 단정하지 말고, 없는 절차·비용·일정을 지어내지 말 것. "
            "마지막에 기사님 방문 점검 접수를 진행할지 한 번만 물어볼 것."
        )
        reply = self._generate_llm_reply(guidance, user_text)
        return reply or (facts + ask)

    def _handle_identify_resident(self, user_text: str, nlu_result: Dict[str, Any]) -> str:
        """1단계: 동, 호수 및 거주자 성함 확인 (SH DB 대조)"""
        dong = nlu_result.get("dong")
        ho = nlu_result.get("ho")
        apt_in_text = find_apartment(user_text)
        if not apt_in_text:
            _APT_SUFFIX = r"(?:마을|센트럴|아파트|타운|파크|힐스|자이|래미안|푸르지오|캐슬|아이파크|휴먼시아|행복주택)"
            _APT_STOP = {
                "나는", "내가", "저는", "제가", "여기는", "여긴", "거기는", "거긴",
                "저희는", "저희", "우리", "지금", "현재", "그냥", "이름은", "사는",
            }
            m_apt = re.search(rf"(?:([가-힣0-9]{{1,8}})\s+)?([가-힣0-9]{{0,10}}{_APT_SUFFIX})", user_text)
            if m_apt:
                prev_w, main_w = m_apt.group(1), m_apt.group(2)
                if prev_w and prev_w not in _APT_STOP and not prev_w.endswith(("이고", "고", "은", "는", "이", "가")):
                    apt_in_text = f"{prev_w}{main_w}"
                elif len(main_w) >= 3:
                    apt_in_text = main_w
            else:
                m_pref_danji = re.search(r"([가-힣]{2,})\s*(\d+|[일이삼사오육칠팔구십]+)\s*단지", user_text)
                if m_pref_danji and m_pref_danji.group(1) not in (
                    "나는", "내가", "저는", "제가", "여기는", "여긴", "거기는", "거긴", "저희는", "저희", "우리", "지금", "현재", "그냥",
                ):
                    p_num = m_pref_danji.group(2)
                    p_danji = int(p_num) if p_num.isdigit() else parse_korean_number(p_num)
                    if p_danji:
                        apt_in_text = f"{m_pref_danji.group(1)}{p_danji}단지"
        name_text = user_text
        if apt_in_text:
            # 단지명이 이름("한빛" 등)으로 오인식되지 않도록 단지명 토큰(괄호 제외 표기 포함) 제거 후 이름 추출
            for cand_apt in {apt_in_text, re.sub(r"\([^)]*\)", "", apt_in_text)}:
                cand_apt = cand_apt.strip()
                if cand_apt:
                    apt_pat = r"\s*".join(re.escape(ch) for ch in cand_apt.replace(" ", ""))
                    name_text = re.sub(apt_pat, " ", name_text)
        # LLM이 없거나 못 뽑으면 규칙으로 이름 추출 ("103동 1204호 홍길동입니다" → 홍길동)
        name = nlu_result.get("resident_name") or extract_name(name_text)
        if name and ((apt_in_text and name in apt_in_text) or name in ("안녕", "여보세요", "사람")):
            name = None

        # 규칙 기반 수사 변환 우선 적용 (LLM이 '백일동'처럼 한글 그대로 돌려줘도 '101동'으로 정규화)
        rule_dong, rule_ho = extract_dong_ho(user_text)
        norm_dong = extract_dong_ho(str(dong))[0] if dong else None
        norm_ho = extract_dong_ho(str(ho))[1] if ho else None
        short = is_short_dong(user_text) if rule_dong else bool(dong and is_short_dong(str(dong)))
        # LLM 값은 'NNN동', 'NNN호'로 정리된 것만 쓴다 ('3단지' 같은 값이 동으로 들어가지 않게)
        dong = rule_dong or norm_dong
        ho = rule_ho or norm_ho

        s = self.session
        # '2동'처럼 단지 없이 말하면 몇 단지인지 묻고(dong_check='danji'), 단지를 들으면 완성된 동·호수가 맞는지
        # 다시 확인받는다(dong_check='confirm'). 아니라고 하면 단지와 함께 다시 말해 달라고 한다(dong_check='redo').
        checking = s.dong_check
        intent = self._rule_intent(user_text)
        danji_m = re.search(r"(\d+|[일이삼사오육칠팔구십]+)\s*단지", user_text)
        danji_no = None
        if danji_m:
            num = danji_m.group(1)
            danji_no = int(num) if num.isdigit() else parse_korean_number(num)

        if dong and short:
            # 단지 없이 말한 동: 1단지로 추정하지 않고 몇 단지인지 묻는다
            s.short_dong = int(re.sub(r"\D", "", dong)) % 100
            s.building = None
            s.dong_check = "danji"
        elif dong:
            s.building = dong
            s.short_dong = None
            # 단지·동을 되묻는 중에 들은 동이면 맞는지 한 번 더 확인
            s.dong_check = "confirm" if checking else None
        elif checking == "danji" and danji_no and 0 < danji_no < 10 and s.short_dong:
            # "3단지예요" → 앞서 들은 동 번호와 합친다 (3단지 + 2동 → 302동)
            s.building = f"{danji_no * 100 + s.short_dong}동"
            s.dong_check = "confirm"
        elif checking == "confirm" and not ho:
            if intent == "affirmative":
                s.dong_check = None
            elif intent == "negative":
                s.building = s.unit = None
                s.short_dong = None
                s.dong_check = "redo"
        if ho:
            self.session.unit = ho
            if checking == "confirm" and not dong:
                s.dong_check = "confirm"  # 호수를 고쳐 말하면 고친 동·호수로 다시 확인

        asking_danji_only = bool(s.building and s.unit and s.resident_name and not s.apartment_name and not checking)
        if name and not (asking_danji_only and not dong and not ho):
            self.session.resident_name = name
        apt = apt_in_text
        if not apt and danji_no:
            apt = f"{danji_no}단지"
        if not apt and asking_danji_only and not dong and not ho and intent == "unknown":
            if re.search(r"[가-힣]{2,}", user_text) and len(user_text.strip()) <= 25:
                cand = re.sub(r"(입니다|이에요|예요|이요|이야|야|요|\.)+$", "", user_text.strip()).strip()
                if len(cand) >= 2:
                    apt = cand
        if apt:
            self.session.apartment_name = apt

        if s.dong_check:
            reply = self._dong_check_question(intent)
            self._record_history("Assistant", reply)
            return reply

        # 동·호수가 확보되면 DB 조회 (동·호수를 고쳐 말하면 다시 조회)
        key = f"{self.session.building} {self.session.unit}"
        if self.session.building and self.session.unit and self.session.household_key != key:
            household = lookup_household(self.session.building, self.session.unit)
            if household:
                self.session.household_key = key
                self.session.household_registered = household.get("registered", True)
                self.session.db_resident_name = household.get("resident_name")
                self.session.phone = household.get("phone")
                if not self.session.apartment_name or household.get("registered", True):
                    self.session.apartment_name = household.get("apartment_name") or self.session.apartment_name
                self.session.move_in_date = household.get("move_in_date")

        # 발화문 속에 등록된 계약자 성함이 직접 언급되었으면 최우선 일치 인정
        if self.session.db_resident_name and self.session.db_resident_name in user_text:
            self.session.resident_name = self.session.db_resident_name
            name = self.session.db_resident_name

        # 성함이 아직 없는 경우 ➔ 성함(및 미확인 시 단지) 질문
        if not self.session.resident_name:
            if self.session.building and self.session.unit:
                if not self.session.apartment_name:
                    reply = f"{self.session.building} {self.session.unit} 확인되었습니다. 살고 계신 단지 이름과 계약자분 성함을 말씀해 주세요."
                else:
                    reply = f"{self.session.building} {self.session.unit} 확인되었습니다. 계약자분 성함이 어떻게 되시나요?"
            else:
                reply = "살고 계신 단지와 동, 호수, 그리고 계약자분 성함을 함께 말씀해 주세요."
            self._record_history("Assistant", reply)
            return reply

        # 동, 호수, 성함이 모두 파악된 경우 ➔ DB 비교 검증 + 단지명 확인 후 불편사항 청취
        if self.session.building and self.session.unit and self.session.resident_name:
            db_name = self.session.db_resident_name
            # 성함 일치 여부 확인 (STT 음운 오인식 '이영희'↔'이형이' 허용). 미등록 세대는 말한 성함으로 진행
            if not db_name or similar_korean_name(self.session.resident_name, db_name) or any(
                similar_korean_name(tok, db_name) for tok in re.findall(r"[가-힣]{2,4}", user_text)
            ):
                if db_name:
                    self.session.resident_name = db_name
                self.session.is_resident_verified = bool(db_name)

                if not self.session.apartment_name:
                    reply = "거주하시는 단지 이름을 말씀해 주세요. 예를 들어 한빛센트럴, 푸른숲마을처럼 말씀해 주세요."
                    self._record_history("Assistant", reply)
                    return reply

                self.state = DialogueState.ASK_FACILITY

                fact_guidance = (
                    f"{self.session.building} {self.session.unit} {self.session.resident_name} 고객님 본인 확인 완료. "
                    "고객님께 확인 인사를 드리고, '어떤 시설물에 문제가 있으신가요?'라고만 편안하게 여쭤볼 것. "
                    "절대 에러코드나 모델명 같은 어려운 용어는 꺼내지 말 것."
                )
                reply = self._generate_llm_reply(fact_guidance, user_text)
                if not reply:
                    reply = f"{self.session.resident_name} 고객님 확인되셨습니다. 댁내 어떤 시설물에 문제가 있으신가요?"
                self._record_history("Assistant", reply)
                return reply
            else:
                # 불일치 시. 등록된 계약자 성함은 개인정보라 통화 중에 읽어 주지 않는다
                reply = (f"말씀해 주신 {self.session.resident_name} 님은 {self.session.building} {self.session.unit}에 "
                         "등록된 계약자 성함과 일치하지 않습니다. 동, 호수와 계약자분 성함을 다시 한번 말씀해 주시겠어요?")
                self._record_history("Assistant", reply)
                return reply

        if self.session.resident_name:
            reply = f"{self.session.resident_name} 고객님, 살고 계신 단지와 동, 호수를 말씀해 주세요."
        else:
            reply = "살고 계신 단지와 동, 호수, 그리고 성함을 다시 말씀해 주세요."
        self._record_history("Assistant", reply)
        return reply

    def _dong_check_question(self, intent: str) -> str:
        s = self.session
        if s.dong_check == "danji":
            return (f"{s.short_dong}동이라고 하셨는데, 몇 단지이신가요? "
                    "예를 들어 '3단지'처럼 말씀해 주세요.")
        if s.dong_check == "redo" or not s.building:
            return "죄송합니다. 정확한 동과 호수를 '3단지 2동 104호'처럼 단지와 함께 다시 말씀해 주세요."
        where = s.building  # '4단지 2동'으로 풀어 말하지 않고 '402동'으로 바로 확인한다
        if s.unit:
            return f"확인 차 여쭤볼게요. {where} {s.unit}가 맞으신가요?"
        return f"확인 차 여쭤볼게요. {where}이 맞으신가요? 호수도 함께 말씀해 주세요."

    PERSONAL_ITEM = re.compile(
        r"(컴퓨터|피씨|PC|노트북|데스크탑|모니터|프린터|휴대폰|핸드폰|스마트폰|태블릿|아이패드|"
        r"티비|TV|텔레비전|청소기|공기청[정전]기|전자레인지|밥솥|가습기|선풍기)",
        re.IGNORECASE,
    )
    PERSONAL_OWNER = re.compile(r"(내\s*꺼|내꺼|제\s*꺼|제꺼|개인|직접\s*산|직접\s*구매|사비|제가\s*산|내가\s*산)")

    def _reject_personal_item(self) -> str:
        self.state = DialogueState.CLOSED
        reply = (
            "죄송하지만 개인적으로 구매하신 물품이나 가전제품은 SH 임대주택 시설물 수선 대상이 아니어서 "
            "접수가 어렵습니다. 해당 제품 제조사 고객센터나 수리점을 이용해 주시길 부탁드립니다. 감사합니다."
        )
        self._record_history("Assistant", reply)
        return reply

    def _handle_ask_facility(self, user_text: str, nlu_result: Dict[str, Any]) -> str:
        """2단계: 고장 시설물 및 증상 청취 ➔ (위치·범위가 모호하면 되물어 좁힘) ➔ 수선유지 RAG로 기준표 항목 검색 ➔ 3단계 고장 경위 질문"""
        compact = re.sub(r"\s+", "", user_text)
        if not re.search(r"빌트인|옵션|관리사무소|공용", compact) and (
            self.PERSONAL_ITEM.search(compact)
            or (self.PERSONAL_OWNER.search(compact) and re.search(r"냉장고|세탁기|건조기|가전", compact))
        ):
            return self._reject_personal_item()

        device = nlu_result.get("device")
        s = self.session
        # 범위를 좁혀 가며 들은 말("물이 새요" → "안방이요" → "천장이요")을 모두 합쳐서 판단한다
        s.facility_text = f"{s.facility_text} {user_text}".strip()
        text = rag.retriever._normalize_stt_query(s.facility_text)

        narrow = self._narrow_question(text)
        if narrow is not None:
            s.narrow_count += 1
            guidance, fallback = narrow
            reply = self._generate_llm_reply(guidance, user_text) or fallback
            self._record_history("Assistant", reply)
            return reply

        symptom = text
        query = text
        if self.POWER_VAGUE.search(text) and not self.POWER_DEVICE.search(text) and self.WHOLE_HOUSE.search(text):
            query += " 세대분전반"  # 집 전체 전기가 안 들어오면 세대 분전반(차단기) 문제

        # [도구 API 호출] 수선유지 RAG 검색: 거주자 표현 → 기준표 항목 후보
        found = self._select_facility(query, device)
        if not found:
            self.session.facility_retry += 1
            if self.session.facility_retry <= 2:
                loc_m = self.LOCATION.search(text)
                if loc_m:
                    reply = (
                        f"{loc_m.group(0)}의 어느 시설물이나 부위에 문제가 있으신가요? "
                        "천장, 벽, 바닥, 수전, 변기, 전등처럼 구체적으로 말씀해 주시면 정확히 안내해 드릴게요."
                    )
                else:
                    reply = (
                        "죄송하지만 어떤 시설물인지 잘 못 알아들었어요. "
                        "보일러, 변기, 창문, 전등처럼 고장 난 물건 이름과 어떻게 안 되는지 함께 말씀해 주시겠어요?"
                    )
                self._record_history("Assistant", reply)
                return reply
            # 두 번 넘게 못 찾으면 항목 없이 진행 (판정은 '점검 후 결정')

        self.session.symptom = symptom
        self.session.error_code = nlu_result.get("error_code") or extract_error_code(text)
        if self._claims_since_move_in(text):
            self.session.claims_since_move_in = True

        # 다음 단계: 전화상으로 노후/부주의 여부 확인 질문
        self.state = DialogueState.PROBE_CAUSE
        reply = self._ask_cause_question(text)
        self._record_history("Assistant", reply)
        return reply

    # 거주자가 말한 방 이름. '공통' 항목(천정·벽체, 바닥 등)은 어느 방인지 붙여 말해야 알아듣기 쉽다
    ROOM_WORD = re.compile(r"거실|안방|작은\s?방|큰\s?방|아이\s?방|침실|드레스룸|주방|부엌|현관|발코니|베란다")

    # ── 위치·범위 좁히기 ("물이 새요" → 어느 공간? → 천장·벽·바닥인지 수전·배관인지?) ──────────
    # 고장 위치(공간). 화장실·공용부분 포함
    LOCATION = re.compile(
        r"거실|안방|작은\s?방|큰\s?방|아이\s?방|침실|드레스룸|주방|부엌|현관|발코니|베란다|화장실|욕실|다용도실|세탁실|"
        r"(?<![가-힣])방\s?(?:[0-9]|하나|두|세)|복도|계단|엘리베이터|승강기|주차장|옥상|외벽"
    )
    # 이름만으로 위치가 정해지는 설비 (보일러, 변기, 도어록 등)
    SELF_LOCATED = re.compile(
        r"보일러|변기|세면|욕조|샤워|싱크|씽크|개수대|렌지|후드|가스|쿡탑|인덕션|도어\s?[록락]|현관문|인터폰|비디오폰|월패드|"
        r"분전반|두꺼비집|차단기|세탁기|환풍기|배기팬|분배기|계량기"
    )
    LEAK = re.compile(
        r"누수|새요|새는|샌다|새서|새고|새네|새는데|자꾸\s?새|(?<![가-힣])새(?:$|[\s,.!?~])|"
        r"물이?\s?(?:새|세|떨어|흘러|흐르|스며|번져|고여)|젖|축축"
    )
    # 누수 지점: 천장·벽·바닥 같은 면인지, 수전·배관 같은 설비인지
    LEAK_SPOT = re.compile(
        r"천[장정]|벽|바닥|수전|수도\s?꼭지|꼭지|배관|파이프|호스|변기|세면|싱크|씽크|욕조|샤워|보일러|분배기|창|샷시|에어컨|배수|하수구|트랩"
    )
    POWER_VAGUE = re.compile(r"불이?\s?(?:안|꺼|나가|나갔|깜빡)|전기|전원|정전")
    POWER_DEVICE = re.compile(
        r"전등|형광등|조명|등기구|전구|램프|LED|스위치|콘센트|플러그|분전반|두꺼비집|차단기|인터폰|비디오폰|월패드|환풍기|배기팬|"
        r"렌지|후드|보일러|도어\s?[록락]|에어컨|가스|쿡탑|인덕션|(?<![가-힣])등(?:이|에서|이요)?(?![가-힣])"
    )
    WHOLE_HOUSE = re.compile(r"집\s?전체|전체|온\s?집|전부|모든|싹\s?다|다\s?(?:안|나갔|꺼)")
    PART_HOUSE = re.compile(r"한\s?(?:곳|군데|방)|(?:방|곳|쪽|데)만|일부|특정")
    # 어느 방인지 알아야 하는 시설물 (전등·콘센트·문·창·벽·바닥 등은 방마다 따로 있음)
    LOCATION_DEPENDENT = re.compile(
        r"전등|형광등|조명|등기구|스위치|콘센트|창문|창틀|창호|샷시|방충망|(?<!현관)문(?![제의자])|벽지|도배|장판|마루|바닥|"
        r"천[장정]|벽|타일|몰딩|걸레받이|(?<![가-힣])등(?:이|에서|이요)?(?![가-힣])"
    )
    MAX_NARROW = 3  # 되묻기는 최대 3번. 그 뒤로는 들은 말로 검색해 진행한다
    ROOMS_EXAMPLE = "안방, 작은방, 거실, 주방, 화장실, 현관, 발코니"

    def _narrow_question(self, text: str) -> Optional[tuple]:
        """위치·범위가 모호하면 (LLM 지침, 규칙 문장)을 돌려준다. 충분하면 None."""
        if self.session.narrow_count >= self.MAX_NARROW:
            return None
        loc = self.LOCATION.search(text)
        room = loc.group(0) if loc else None
        located = bool(loc or self.SELF_LOCATED.search(text))
        common = ("어느 공간인지 먼저 여쭤볼 것. 시설물 이름이나 비용 부담은 아직 단정하지 말 것. "
                  "질문은 이것 하나만 할 것.")

        # 1) 누수: 어느 공간인지 → 천장·벽·바닥인지, 수전·배관 같은 설비인지
        if self.LEAK.search(text):
            if not located:
                return (
                    f"거주자가 물이 샌다고 함('{text}'). 불편함에 공감한 뒤, 정확한 위치를 알기 위해 어느 공간에서 물이 새는지 "
                    f"({self.ROOMS_EXAMPLE} 등) 물어볼 것. " + common,
                    "물이 새고 있으시군요, 많이 불편하시겠습니다. 정확한 위치를 확인하려고 여쭤볼게요. "
                    f"어느 공간에서 물이 새나요? {self.ROOMS_EXAMPLE} 중에 말씀해 주세요.",
                )
            if not self.LEAK_SPOT.search(text):
                where = room or "그 공간"
                return (
                    f"거주자가 {where}에서 물이 샌다고 함('{text}'). 천장·벽·바닥에서 새는지, 아니면 수도꼭지(수전)·배관·변기 같은 "
                    "설비에서 새는지 물어볼 것. 시설물을 단정하지 말고 질문은 이것 하나만 할 것.",
                    f"{where}에서 정확히 어디서 물이 새나요? 천장이나 벽, 바닥에서 새는지, "
                    "아니면 수도꼭지(수전)나 배관, 변기 같은 설비에서 새는지 말씀해 주세요.",
                )
            return None

        # 2) 전기·불이 안 들어옴: 집 전체인지 일부인지(차단기 확인) → 어느 공간 → 전등·콘센트·스위치 중 무엇인지
        if self.POWER_VAGUE.search(text) and not self.POWER_DEVICE.search(text):
            if self.WHOLE_HOUSE.search(text):
                return None  # 집 전체 → 세대 분전반으로 검색
            if not loc and not self.PART_HOUSE.search(text):
                return (
                    f"거주자가 전기·불이 안 들어온다고 함('{text}'). 원인을 좁히기 위해 집 전체가 안 되는지 특정 공간만 안 되는지 묻고, "
                    "현관 근처 세대 분전반(두꺼비집)에 내려간 차단기가 있는지 확인해 보시라고 안내할 것. 질문은 이것 하나만 할 것.",
                    "전기가 안 들어오시는군요. 원인을 먼저 좁혀 볼게요. 집 전체가 다 안 되나요, 아니면 특정 공간만 안 되나요? "
                    "현관 근처 세대 분전반(두꺼비집)을 열어 내려간 차단기가 있는지도 함께 봐 주세요.",
                )
            if not loc:
                return (
                    f"거주자가 일부 공간만 전기·불이 안 들어온다고 함('{text}'). 어느 공간인지({self.ROOMS_EXAMPLE} 등) 물어볼 것. " + common,
                    f"어느 공간이 안 되나요? {self.ROOMS_EXAMPLE} 중에 말씀해 주세요.",
                )
            return (
                f"거주자가 {room}에 전기·불이 안 들어온다고 함('{text}'). 전등이 안 켜지는지, 콘센트나 스위치가 안 되는지 묻고, "
                "다른 공간의 전등·콘센트는 정상인지도 함께 물어볼 것. 질문은 이것 하나만 할 것.",
                f"{room}에서 전등이 안 켜지나요, 아니면 콘센트나 스위치가 안 되나요? 다른 공간 전등이나 콘센트는 괜찮은지도 말씀해 주세요.",
            )

        # 3) 방마다 있는 시설물(전등·문·창·벽 등)인데 어느 방인지 말하지 않음
        m = self.LOCATION_DEPENDENT.search(text)
        if m and not located:
            thing = m.group(0)
            return (
                f"거주자가 '{text}'라고 함. {thing}은(는) 방마다 있으니 어느 공간의 {thing}인지({self.ROOMS_EXAMPLE} 등) 물어볼 것. " + common,
                f"어느 공간의 {thing}인가요? {self.ROOMS_EXAMPLE} 중에 말씀해 주세요.",
            )
        return None

    # ── 원인을 모를 때: 집에서 해 볼 수 있는 확인 방법 (기준표 소모품·부주의 여부를 가르는 것 위주) ──
    UNKNOWN_CAUSE = re.compile(r"모르|몰라|글쎄|잘\s?모|이유를|왜\s?그런지|원인을")
    SELF_CHECKS = [
        (re.compile(r"등기구|전등|형광등|조명|전구|램프|(?<![가-힣])등(?:이|에서)?(?![가-힣])"),
         "먼저 전구나 램프를 새것으로 바꿔 보셨는지, 같은 공간의 다른 전등이나 다른 방 불은 켜지는지 확인해 주세요. "
         "전구는 소모품이라 갈아서 해결되면 따로 접수하지 않으셔도 됩니다."),
        (re.compile(r"분전반|차단기|두꺼비집|정전"),
         "현관 근처 세대 분전반(두꺼비집)에서 내려간 차단기를 올려 보시고, 올리자마자 다시 내려가는지 봐 주세요. "
         "이웃 세대도 전기가 안 들어오는지도 확인해 주세요."),
        (re.compile(r"콘센트|스위치"),
         "같은 기기를 다른 콘센트에 꽂아 보시고, 세대 분전반(두꺼비집)에서 내려간 차단기나 누전차단기가 있는지 확인해 주세요."),
        (re.compile(r"보일러|온수|난방"),
         "보일러 전원 플러그가 꽂혀 있는지, 보일러 아래 가스 밸브가 열려 있는지, 실내 조절기 화면이 켜져 있고 표시가 뜨는지 확인해 주세요."),
        (re.compile(r"도어\s?[록락]|현관문\s?잠금|번호키"),
         "도어록 건전지를 새것으로 바꿔 보셨는지 확인해 주세요. 건전지는 소모품이라 갈아서 해결되면 접수하지 않으셔도 됩니다."),
        (re.compile(r"렌지후드|후드|환풍기|배기팬"),
         "전원 플러그와 스위치를 확인해 보시고, 기름 필터가 많이 막혀 있지 않은지 봐 주세요."),
        (re.compile(r"인터폰|비디오폰|월패드"),
         "전원 플러그가 빠져 있지 않은지, 화면이 아예 안 켜지는지 아니면 소리만 안 나는지 확인해 주세요."),
        (re.compile(r"막혀|막혔|막힘|안\s?내려|배수|물이?\s?안\s?빠|역류"),
         "다른 배수구(세면대, 싱크대)도 물이 잘 안 빠지는지, 최근 휴지나 음식물 같은 이물질을 많이 버린 적이 있는지 확인해 주세요."),
        (re.compile(r"수전|수도|꼭지|물이?\s?안\s?나"),
         "다른 수도꼭지에서는 물이 잘 나오는지, 온수와 냉수 모두 안 나오는지 확인해 주세요."),
    ]

    def _self_check_tip(self) -> Optional[str]:
        ctx = f"{self.session.facility_name or ''} {self.session.facility_text or ''} {self.session.symptom or ''}"
        return next((tip for pat, tip in self.SELF_CHECKS if pat.search(ctx)), None)

    def _select_facility(self, user_text: str, device: Optional[str] = None) -> bool:
        """RAG로 기준표 항목을 골라 세션에 넣는다. 찾으면 True."""
        # LLM이 '욕실', '거실'처럼 공간 이름만 device로 뽑은 경우 설비명으로 쓰지 않는다
        if device and self.LOCATION.fullmatch(device.strip()):
            device = None
        query = " ".join(filter(None, [device, user_text]))
        candidates = search_facility(query)
        chosen = candidates[0] if candidates else None
        # 공간 이름만 있고 구체적 부위·설비 단서가 없는 저신뢰 매칭은 억지로 확정하지 않는다
        if chosen and chosen.get("score", 0) < 6.0 and not (
            self.LEAK_SPOT.search(query) or self.SELF_LOCATED.search(query) or self.LOCATION_DEPENDENT.search(query)
        ):
            chosen = None
            candidates = []
        if chosen and self._is_ambiguous(candidates) and self.use_llm and self.llm:
            # 1·2순위가 비슷해 헷갈릴 때만 LLM이 검색 후보 중에서 고른다 (없는 항목을 지어내지 못함)
            idx = self.llm.choose_facility(user_text, candidates)
            if idx is not None and 0 <= idx < len(candidates):
                chosen = candidates[idx]

        self.session.facility_candidates = candidates
        self.session.facility_item_id = chosen["id"] if chosen else None
        self.session.facility_name = chosen["name"] if chosen else None
        item_obj = (
            next((x for x in rag.load_items() if x.id == chosen["id"]), None)
            if chosen else None
        )
        label = speak_name(item_obj) if item_obj else "시설물"
        room = self.ROOM_WORD.search(user_text)
        if item_obj and item_obj.minor == "공통" and room:
            # '천정·벽체 도배지' → '거실 천정·벽체' (거주자가 말한 위치로 안내)
            label = f"{room.group(0)} {re.sub(r'[(][^)]*[)]', '', item_obj.path[0]).strip().replace(',', '·')}"
        self.session.device_category = device or label
        return chosen is not None

    def _ask_cause_question(self, user_text: str) -> str:
        """3단계 질문: 시설물에 맞춰 고장 경위(언제부터, 충격·동파·소모품 등)를 묻는다."""

        water_related = bool(
            re.search(
                r"보일러|배관|수전|수도|세면|변기|욕조|샤워|싱크|씽크|누수|온수|난방",
                f"{self.session.facility_name or ''} {user_text}",
            )
        )
        # 천장·벽에서 물이 새는 경우: 충격·동파가 아니라 언제부터, 어디서 새는지를 묻는다
        ceiling_leak = bool(
            re.search(r"천[장정]|벽", f"{self.session.facility_name or ''} {user_text}")
            and re.search(r"누수|새|물이?\s?(떨어|흘러|흐르|스며|번져)|젖|축축|얼룩", user_text)
        )
        if ceiling_leak:
            fact_guidance = (
                f"고객이 '{self.session.symptom}'(위치: {self.session.device_category}) 누수 문제를 겪고 있음. "
                "불편함에 공감한 뒤, 언제부터 물이 샜는지와 위층에서 내려오는 것 같은지 등 어디서 새는 것 같은지, "
                "지금도 물이 떨어지는지를 부담 없이 물어볼 것. 충격이나 동파 이야기는 꺼내지 말 것."
            )
            fallback = (
                f"{self.session.device_category}에서 물이 새고 있으시군요, 많이 불편하시겠습니다. "
                "혹시 언제부터 물이 샜는지, 위층에서 내려오는 것 같은지 말씀해 주시겠어요?"
            )
        elif water_related:
            fact_guidance = (
                f"고객이 '{self.session.symptom}'(시설물: {self.session.device_category}) 문제를 겪고 있음. "
                "불편함에 공감한 뒤, 전화상으로 고장 경위를 자연스럽게 물어볼 것: "
                "언제부터 그랬는지, 혹시 사용 중 충격이나 최근 추위로 동파 가능성은 없었는지 부담 없이 질문할 것."
            )
            fallback = (
                f"{self.session.device_category}에 문제가 있으시군요, 많이 불편하시겠습니다. "
                "혹시 언제부터 그러셨나요? 사용 중 충격이나 추위로 얼어붙은 적(동파)이 있으신지 말씀해 주시겠어요?"
            )
        else:
            fact_guidance = (
                f"고객이 '{self.session.symptom}'(시설물: {self.session.device_category}) 문제를 겪고 있음. "
                "불편함에 공감한 뒤, 해당 시설물에 맞는 고장 경위(언제부터 그랬는지, 외부 충격·파손이나 소모품 교체 여부 등)를 "
                "자연스럽고 부담 없게 물어볼 것. 물과 무관한 시설물에 동파 이야기는 절대 꺼내지 말 것."
            )
            fallback = (
                f"{self.session.device_category}에 문제가 있으시군요, 많이 불편하시겠습니다. "
                "혹시 언제부터 이런 증상이 있으셨는지, 사용 중 외부 충격이나 파손이 있었는지 편하게 말씀해 주시겠어요?"
            )

        return self._generate_llm_reply(fact_guidance, user_text) or fallback

    WAIT_CHECK = re.compile(
        r"(잠시만|잠깐만|기다려|확인\s*(?:해\s*볼|해볼|하고|좀\s*할|중)|가서\s*볼|알아볼게|찾아볼게)"
    )

    def _handle_probe_cause(self, user_text: str, nlu_result: Dict[str, Any]) -> str:
        """3단계: 고장 경위 답변 청취 ➔ LLM 세부 원인 파악(필요 시 추가 질문) ➔ 4단계 RAG 비용 판정"""
        if self.PERSONAL_OWNER.search(user_text) and self.PERSONAL_ITEM.search(
            f"{self.session.symptom or ''} {user_text}"
        ):
            return self._reject_personal_item()

        # "화장실이 아니라 안방이에요"처럼 시설물을 정정하면 경위로 받지 않고 시설물부터 다시 잡는다
        corrected = self._extract_correction(user_text, strict=True)
        if corrected is not None:
            return self._handle_correction(corrected)

        # "잠시만 확인해볼게", "잠깐만 기다려"처럼 확인하러 가는 중이면 단계를 넘기지 않고 기다린다
        if self.WAIT_CHECK.search(user_text) and not re.search(
            r"(봤는데|봤더니|확인했|안\s?돼|안\s?나|들어와|켜져|괜찮|정상)", user_text
        ):
            reply = "네, 천천히 확인해 보시고 결과 말씀해 주세요. 기다리고 있겠습니다."
            self._record_history("Assistant", reply)
            return reply

        self.session.cause_detail = (
            f"{self.session.cause_detail} / {user_text}" if self.session.cause_detail else user_text
        )
        if self._claims_since_move_in(user_text):
            self.session.claims_since_move_in = True

        # 대화 중 새로운 구체적 부위·설비('욕실 천장', '싱크대 배관' 등)가 나오면 누적 발화로 RAG를 재검증해 오매칭을 자동 교정한다
        if (
            self.LEAK_SPOT.search(user_text)
            or self.SELF_LOCATED.search(user_text)
            or self.LOCATION_DEPENDENT.search(user_text)
        ):
            combined_fac = rag.retriever._normalize_stt_query(f"{self.session.facility_text} {user_text}".strip())
            re_cands = search_facility(combined_fac)
            cur_score = self.session.facility_candidates[0]["score"] if self.session.facility_candidates else 0.0
            if re_cands and re_cands[0]["id"] != self.session.facility_item_id and (
                not self.session.facility_item_id or re_cands[0]["score"] >= cur_score * 1.25
            ):
                self.session.facility_text = combined_fac
                self.session.symptom = f"{self.session.symptom or ''} {user_text}".strip()
                self._select_facility(combined_fac)

        # 원인을 모른다고 직접 말하면 바로 판정하지 않고, 집에서 해 볼 수 있는 확인 방법을 먼저 안내한 뒤 결과를 듣는다 (1회).
        # 이미 확인 질문(LLM 추가 질문 또는 확인 방법 안내)을 한 뒤의 답("응", "네 해봤어요")은 모른다는 말이 아니므로 안내하지 않는다.
        s = self.session
        answered_check = s.probe_count > 0 or s.check_guided
        known = C.classify_resident(f"{s.symptom or ''} {s.cause_detail}") - {C.MALFUNCTION, C.LEAK, C.WEAR}
        tip = self._self_check_tip()
        if not answered_check and not known and self.UNKNOWN_CAUSE.search(user_text) and tip:
            s.check_guided = True
            guidance = (
                f"거주자가 고장 원인을 잘 모름('{user_text}'). 괜찮다고 안심시킨 뒤, 아래 확인 방법을 그대로 안내하고 "
                f"확인해 본 결과를 말해 달라고 할 것. 비용 부담은 아직 말하지 말 것. 확인 방법: {tip}"
            )
            reply = self._generate_llm_reply(guidance, user_text) or (
                f"원인을 모르셔도 괜찮아요. 집에서 간단히 확인해 볼 수 있는 방법을 알려 드릴게요. {tip} "
                "확인해 보시고 어떠셨는지 말씀해 주세요."
            )
            self._record_history("Assistant", reply)
            return reply

        # 1차 규칙 판정으로 구체적 원인(노후·파손·동파·막힘·오염 등)과 부담 주체가 이미 명확하면
        # LLM 원인 분석 호출을 생략해 응답 속도를 높인다.
        clean_cause = self.session.cause_detail
        need_llm_probe = answered_check or not known
        if not need_llm_probe and self.session.facility_item_id:
            pre_check = decide_cost(
                item_id=self.session.facility_item_id,
                cause_detail=clean_cause,
                symptom=self.session.symptom,
                move_in_date=self.session.move_in_date,
            )
            need_llm_probe = pre_check["verdict"] == "SITE_CHECK"

        # LLM을 활용해 원인 파악이 충분한지 판단하고, 부족하면 한 번 더 묻는다.
        # 확인 질문에 이미 답했으면 더 캐묻지 않고 바로 비용 부담·방문 점검 절차를 안내한다.
        # LLM에는 상담원 질문도 함께 준다 ("응"만으로는 무엇에 대한 답인지 알 수 없음). 판정 규칙에는 거주자 말만 쓴다.
        last_q = next((h["text"] for h in reversed(s.history[:-1]) if h["speaker"] == "Assistant"), "")
        qa_history = f"{s.cause_detail} (직전 상담원 질문: {last_q} / 거주자 답: {user_text})" if answered_check else s.cause_detail
        analyze_fn = getattr(self.llm, "analyze_cause_and_probe", None) if (self.use_llm and self.llm) else None
        if need_llm_probe and analyze_fn and self.session.facility_item_id:
            item = next((x for x in rag.load_items() if x.id == self.session.facility_item_id), None)
            criteria = (
                f"임대인(SH) 부담: {item.landlord_raw or '없음'} / 임차인(거주자) 부담: {item.tenant_raw or '없음'}"
                if item else "기준표 항목 미정"
            )
            probe = analyze_fn(
                symptom=self.session.symptom or "",
                facility_name=self.session.facility_name or self.session.device_category or "시설물",
                facility_criteria=criteria,
                cause_history=qa_history,
                user_utterance=user_text,
                probe_count=2 if answered_check else self.session.probe_count,
            )
            if (not answered_check and probe.get("need_more_info") and self.session.probe_count < 2
                    and probe.get("follow_up_question")):
                self.session.probe_count += 1
                reply = probe["follow_up_question"].strip()
                self._record_history("Assistant", reply)
                return reply
            # 비용 부담은 LLM이 정하지 않는다: LLM이 고른 원인 범주는 거주자가 실제로 말한(또는 상담원 확인 질문에
            # '네'로 답한) 원인 중 하나일 때만 판정 입력을 좁히는 데 쓴다. 그 밖에는 거주자 말 그대로 규칙 판정한다.
            suspected = probe.get("suspected_category")
            if suspected and suspected != "불명" and suspected in self._resident_stated_causes(last_q, user_text, answered_check):
                clean_cause = suspected

        return self._decide_and_advise(user_text, clean_cause)

    def _resident_stated_causes(self, last_q: str, user_text: str, answered_check: bool) -> set:
        """거주자 본인 말로 확인된 원인 범주. 확인 질문("부딪히신 적 있나요?")에 동의했으면 질문 속 원인도 포함한다."""
        s = self.session
        stated = C.classify_resident(f"{s.symptom or ''} {s.cause_detail or ''}")
        if answered_check and last_q and self._rule_intent(user_text) == "affirmative":
            stated |= C.classify_resident(last_q)
        return stated

    def _decide_and_advise(self, user_text: str, clean_cause: str, lead: str = "") -> str:
        """4단계: 기준표 규칙으로 비용 부담을 판정하고 안내한다.
        lead: 안내 앞에 붙일 말 (예: 시설물을 정정했을 때의 사과)"""
        # [도구 API 호출] 수선유지 기준 비용 판정 (규칙 코드: 항목·경위·입주일 → 부담 주체)
        if self.session.facility_item_id:
            policy_result = decide_cost(
                item_id=self.session.facility_item_id,
                cause_detail=clean_cause,
                symptom=self.session.symptom,
                move_in_date=self.session.move_in_date,
            )
        else:
            policy_result = {
                "verdict": "SITE_CHECK",
                "liability_party": "점검 후 결정",
                "resident_cost_possible": True,
                "basis_text": "기준표에서 해당 시설물을 특정하지 못함 / P12: 명기되지 않은 사항은 종합적으로 고려·협의",
                "explanation": "말씀하신 시설물은 바로 기준을 특정하기 어려워, 담당 직원이 확인한 뒤 비용 부담을 안내해 드리겠습니다.",
                "defect_type": "ETC",
            }

        explanation = policy_result["explanation"]
        # 기준표 이름('천정·벽체 도배지')보다 거주자가 말한 위치('거실 천정·벽체')로 안내해야 제대로 알아들었다고 느낀다
        item_obj = next((x for x in rag.load_items() if x.id == self.session.facility_item_id), None)
        spoken = speak_name(item_obj) if item_obj else None
        if spoken and self.session.device_category and self.ROOM_WORD.match(self.session.device_category):
            explanation = explanation.replace(spoken, self.session.device_category, 1)

        self.session.liability_verdict = policy_result["verdict"]
        self.session.liability_party = policy_result["liability_party"]
        self.session.liability_reason = policy_result["basis_text"]
        self.session.liability_explanation = explanation
        self.session.resident_cost_possible = policy_result["resident_cost_possible"]
        self.session.defect_type = defect_type_of(policy_result.get("defect_type", "ETC"), self.session.facility_text)
        self.session.urgency = urgency_of(f"{self.session.facility_text} {self.session.cause_detail or ''}")

        self.state = DialogueState.ADVISE_COST

        if (
            self.session.liability_verdict == "TENANT_PAY"
            and self.session.claims_since_move_in
            and (not self.session.move_in_date or is_recent(self.session.move_in_date))
        ):
            self.session.liability_verdict = "SH_REPAIR"
            self.session.liability_party = "임대인(SH)"
            self.session.visit_offered = True
            if self.session.move_in_date:
                move_in = self.session.move_in_date
                fact_guidance = (
                    f"고객이 입주할 때부터 발생한 문제라고 말씀하셨고, 확인된 입주일({move_in})이 "
                    "입주 초기(1개월 이내)로 확인됨. 입주 초기 하자에 해당해 SH 부담으로 도와드릴 수 있다고 안내하고, "
                    "점검 기사님 방문 접수를 진행해 드릴지 정중히 물어볼 것."
                )
                fallback = (
                    f"확인해 보니 입주하신 지 얼마 되지 않으셔서({move_in} 입주), "
                    "입주 초기 하자로 SH 부담 처리가 가능합니다.\n기사님 방문 점검 접수를 진행해 드릴까요?"
                )
            else:
                fact_guidance = (
                    "고객이 입주할 때부터 발생한 문제라고 말씀하심(현재 입주일 미등록 세대). "
                    "입주 초기 하자에 해당할 수 있어 우선 SH 부담으로 안내해 드리되, "
                    "실제 입주일 확인 및 현장 점검 결과에 따라 부담 주체가 달라질 수 있음을 알기 쉽게 설명하고 "
                    "점검 기사님 방문 접수를 진행해 드릴지 정중히 물어볼 것."
                )
                fallback = (
                    "입주하실 때부터 발생한 문제로 말씀해 주셔서 우선 SH 부담으로 안내해 드립니다. "
                    "다만 실제 입주일 확인 및 현장 점검 결과에 따라 비용 부담이 달라질 수 있습니다.\n"
                    "기사님 방문 점검 접수를 진행해 드릴까요?"
                )
        elif self.session.liability_verdict == "TENANT_PAY":
            # 거주자 부담이 명확한 사안은 무분별한 방문 점검 접수 대신 고객이 납득하고 직접 처리하도록 안내한다
            self.session.visit_offered = False
            # 입주일을 모르는 세대(DB 미등록)에는 '입주한 지 오래됐다'고 단정하지 않는다
            if (self.session.claims_since_move_in and self.session.move_in_date
                    and not is_recent(self.session.move_in_date)):
                move_in = self.session.move_in_date
                fact_guidance = (
                    f"고객이 입주할 때부터 그랬다고 주장하나, 확인된 입주일({move_in})로부터 시간이 오래 경과하여 "
                    f"아쉽지만 입주 초기 하자로 인정해 드리기는 어렵고, {explanation} 점을 공감하며 차분히 납득시켜 드릴 것. "
                    "불필요한 방문 점검 접수를 먼저 권하지 말고, 직접 청소·처리하셔야 함을 안내한 뒤 안내가 이해되셨는지 물어볼 것."
                )
                fallback = (
                    f"확인해 보니 고객님 입주일({move_in})로부터 시간이 오래 지나, "
                    f"아쉽지만 입주 초기 하자로 처리해 드리기는 어렵습니다. {explanation} "
                    "번거로우시겠지만 직접 청소·관리해 주셔야 하는 부분인데, 안내해 드린 내용이 이해되셨을까요?"
                )
            else:
                fact_guidance = (
                    f"고객의 고장 경위 설명: '{self.session.cause_detail}'. "
                    f"수선유지 기준 판정 결과: {explanation} "
                    "비용 부담의 경우 거주자 부담에 해당하므로 불필요한 방문 접수를 권하지 말고, 고객이 내용을 납득하고 "
                    "직접 수리·관리하실 수 있도록 정중히 설명한 뒤 추가로 궁금한 점이 있는지 물어볼 것."
                )
                fallback = (
                    f"{explanation} 안내해 드린 내용처럼 거주자 부담에 해당하여 직접 수리·관리해 주셔야 합니다. "
                    "혹시 추가로 궁금하신 점이 있으실까요?"
                )
        else:
            self.session.visit_offered = True
            fact_guidance = (
                f"고객의 고장 경위 설명: '{self.session.cause_detail}'. "
                f"수선유지 기준 판정 결과: {explanation} "
                "판정 결과에 따라 비용 부담(SH부담 또는 자부담 가능성)을 알기 쉽게 설명하고, "
                "점검 기사님 방문 접수를 진행해 드릴지 정중히 물어볼 것."
            )
            fallback = f"{explanation}\n기사님 방문 점검 접수를 진행해 드릴까요?"

        if lead:
            fact_guidance = (f"고객이 시설물을 정정함('{user_text}'). 먼저 잘못 이해한 점을 짧게 사과하고, "
                             f"정정된 {self.session.device_category} 기준으로 안내할 것. ") + fact_guidance
            fallback = lead + fallback
        reply = self._generate_llm_reply(fact_guidance, user_text)
        if not reply:
            reply = fallback
        self._record_history("Assistant", reply)
        return reply

    # ── 시설물 정정 ("화장실이 아니라 안방 천정 누수야") ─────────────────
    CORRECTION_SPLIT = re.compile(
        r"(?P<before>[가-힣\s]{0,20}?)\s*(?:이|가|은|는)?\s*(?:아니라|아니고|아니야|아니에요|아닌데|말고)\s*[,.!~]?\s*(?P<after>.*)"
    )
    GENERIC_CORRECTION = re.compile(
        r"잘못\s?(알아|들|이해|아셨|말)|그게\s?아니|그거\s?아니|그런\s?게\s?아니|틀렸|다른\s?(곳|데|거)(?:예요|에요|야|요)?"
    )
    JOSA = re.compile(r"(이|가|은|는|을|를|에|에서|쪽|의)$")

    def _extract_correction(self, user_text: str, strict: bool = False) -> Optional[str]:
        """시설물·위치를 정정하는 말이면 정정된 내용(뒤쪽 말, 없으면 "")을 돌려준다. 정정이 아니면 None.

        strict=True(경위 단계): "파손은 아니고 그냥 오래돼서요"처럼 원인을 부정하는 말과 헷갈리지 않도록,
        부정한 말이 지금 잡힌 시설물·위치이거나 뒤쪽에 다른 위치(방 이름)가 나올 때만 정정으로 본다.
        """
        m = self.CORRECTION_SPLIT.search(user_text)
        if m:
            before_words = m.group("before").split()
            negated = self.JOSA.sub("", before_words[-1]) if before_words else ""
            after = m.group("after").strip()
            context = f"{self.session.facility_name or ''} {self.session.device_category or ''}"
            names_current = len(negated) >= 2 and (negated in context or negated.replace("천장", "천정") in context)
            names_place = bool(self.ROOM_WORD.search(after) or re.search(r"화장실|욕실", after))
            if names_current or names_place:
                return after
            if strict:
                return None
            # 접수 여부를 묻는 단계: '아니라/말고' 뒤에 다른 시설물을 말하면 정정
            if after and search_facility(after):
                return after
        if not strict and self.GENERIC_CORRECTION.search(user_text):
            return ""
        return None

    def _handle_correction(self, corrected: str) -> str:
        """정정된 시설물로 다시 판정한다. 무엇이 문제인지 알 수 없으면 다시 묻는다 (접수를 취소하지 않는다)."""
        s = self.session
        s.probe_count = 0
        s.advise_retry = 0
        s.visit_offered = True
        s.liability_verdict = s.liability_party = s.liability_reason = s.liability_explanation = None
        s.narrow_count = 0
        s.facility_text = corrected  # 정정한 말부터 다시 위치·시설물을 잡는다

        if corrected and self._select_facility(corrected):
            s.symptom = corrected
            if s.cause_detail:
                # 경위는 이미 들었으므로 정정된 시설물로 바로 다시 판정
                return self._decide_and_advise(corrected, s.cause_detail, lead="제가 잘못 이해했네요, 죄송합니다. ")
            self.state = DialogueState.PROBE_CAUSE
            reply = "제가 잘못 이해했네요, 죄송합니다. " + self._ask_cause_question(corrected)
            self._record_history("Assistant", reply)
            return reply

        # 정정 내용만으로 시설물을 특정하지 못하면 어디가 문제인지 다시 묻는다
        s.facility_item_id = s.facility_name = None
        s.facility_candidates = []
        s.facility_retry = 0
        self.state = DialogueState.ASK_FACILITY
        reply = ("제가 잘못 이해했네요, 죄송합니다. 어느 곳의 어떤 시설물에 문제가 있으신지 다시 한번 말씀해 주시겠어요? "
                 "예를 들어 '안방 천장에서 물이 새요'처럼 말씀해 주시면 됩니다.")
        self._record_history("Assistant", reply)
        return reply

    def _handle_advise_cost(self, user_text: str, nlu_result: Dict[str, Any]) -> str:
        """4단계: 방문 접수 희망 여부 확인 및 최종 티켓 발행"""
        # 안내한 시설물이 틀렸다고 하면 ("화장실이 아니라 안방 천정 누수야") 접수 취소가 아니라 시설물을 다시 잡는다
        corrected = self._extract_correction(user_text)
        if corrected is not None:
            return self._handle_correction(corrected)

        # 규칙으로 분명하면 규칙대로, 애매해서 LLM을 불렀으면 LLM 판단을 쓴다
        kind = self._question_kind(user_text)
        intent = self._rule_intent(user_text) if kind is None else "unknown"
        if intent == "unknown" and kind is None:
            intent = nlu_result.get("intent", "unknown")
        is_protest = bool(re.search(r"(?:아닌데|안\s*했|없는데|억울|말이\s*안|왜\s*제가|왜\s*거주자|다니까|라니까)", user_text))
        is_negative = intent == "negative" and not is_protest
        is_affirmative = intent == "affirmative" and not is_protest

        wants_visit = any(k in user_text for k in ("방문", "접수", "기사", "점검", "신청"))
        has_more_question = (
            not self.session.visit_offered
            and not wants_visit
            and not is_protest
            and bool(re.search(r"(?:있어|있습|있네|궁금|질문|물어볼|여쭤볼|여쭐)", user_text))
            and not re.search(r"없어|없습|없네|괜찮", user_text)
        )
        if has_more_question:
            reply = "네, 어떤 점이 궁금하신가요? 편하게 말씀해 주세요."
            self._record_history("Assistant", reply)
            return reply

        acknowledged_tenant_pay = (
            not self.session.visit_offered
            and not wants_visit
            and not is_protest
            and (is_affirmative or any(k in user_text for k in ("알겠", "이해했", "이해됐", "납득")))
        )
        if acknowledged_tenant_pay:
            # 거주자 부담 안내를 납득하고 "네 알겠습니다" 등으로 답한 경우 → 불필요한 방문 접수 없이 종료
            self.state = DialogueState.CLOSED
            reply = "네, 이해해 주셔서 감사합니다. 추후 다른 시설물 문의가 있으시면 언제든 연락해 주세요. 좋은 하루 되세요."
            self._record_history("Assistant", reply)
            return reply

        if is_affirmative:
            # 세대 DB에 없는 연락처·단지명은 접수 양식 필수 항목이라, 접수 전에 거주자에게 묻는다
            if self._missing_contact():
                self.state = DialogueState.COLLECT_CONTACT
                reply = "네, 접수를 위해 몇 가지만 더 여쭤볼게요. " + self._contact_question()
                self._record_history("Assistant", reply)
                return reply
            return self._issue_ticket()

        return self._handle_advise_other(user_text, kind, is_negative)

    # ── 접수 양식의 빈 항목(연락처·단지명) 채우기 ─────────────────────
    def _missing_contact(self) -> list:
        s = self.session
        return [k for k, v in (("phone", s.phone), ("apartment", s.apartment_name)) if not v]

    def _contact_question(self) -> str:
        missing = self._missing_contact()
        if "phone" in missing:
            return "방문 일정 문자를 받으실 휴대폰 번호를 말씀해 주세요."
        return "거주하시는 단지 이름을 말씀해 주세요. 예를 들어 한빛센트럴, 푸른숲마을처럼 말씀해 주시면 됩니다."

    def _handle_collect_contact(self, user_text: str) -> str:
        s = self.session
        phone = extract_phone(user_text)
        apt = find_apartment(user_text)
        intent = self._rule_intent(user_text)

        if s.phone_pending:
            if phone:
                s.phone_pending = phone
                reply = f"말씀해 주신 번호가 {phone} 맞으신가요?"
            elif intent == "affirmative":
                s.phone = s.phone_pending
                s.phone_pending = None
                lead = f"{s.phone}로 확인했습니다. "
                if not self._missing_contact():
                    return self._issue_ticket(lead)
                reply = lead + self._contact_question()
            elif intent == "negative":
                s.phone_pending = None
                reply = "죄송합니다. 방문 일정 문자를 받으실 휴대폰 번호를 다시 한번 말씀해 주세요."
            else:
                reply = f"말씀해 주신 번호가 {s.phone_pending} 맞으신가요? 맞으시면 네, 다르면 번호를 다시 말씀해 주세요."
            self._record_history("Assistant", reply)
            return reply

        if not phone and not apt and intent == "negative" and not re.search(r"\d|[공일이삼사오육칠팔구]{3,}", user_text):
            self.state = DialogueState.CLOSED
            reply = "접수를 취소하였습니다. 추가 문의사항이 있으시면 언제든 연락해 주세요. 좋은 하루 되세요."
            self._record_history("Assistant", reply)
            return reply

        if apt and not s.apartment_name:
            s.apartment_name = apt

        if phone and not s.phone:
            s.phone_pending = phone
            reply = f"말씀해 주신 번호가 {phone} 맞으신가요?"
            self._record_history("Assistant", reply)
            return reply

        lead = f"{apt} 단지로 확인했습니다. " if apt and s.apartment_name == apt else ""
        saved = bool(lead)

        if not self._missing_contact():
            return self._issue_ticket(lead)

        if not saved:
            s.contact_retry += 1
            if s.contact_retry > 2:
                # 계속 알아듣지 못하면 빈 항목은 담당 직원이 확인하도록 넘기고 접수한다
                return self._issue_ticket()
            hint = ("010으로 시작하는 번호를 '공일공 일이삼사 오육칠팔'처럼 한 자리씩 말씀해 주세요."
                    if "phone" in self._missing_contact() else self._contact_question())
            reply = "죄송하지만 잘 알아듣지 못했어요. " + hint
        else:
            reply = lead + self._contact_question()
        self._record_history("Assistant", reply)
        return reply

    def _issue_ticket(self, lead: str = "") -> str:
        """[도구 API 호출] 접수 등록: 관리자 웹에 민원 등록 + 업체 자동 배정.
        방문 일정은 관리자가 민원 상세에서 업체와 조율한 뒤 거주자에게 일정 선택 문자를 보낸다."""
        if self.session.ticket_id:  # 이미 접수함: 같은 통화에서 민원을 두 번 등록하지 않는다
            self.state = DialogueState.TICKET_ISSUED
            reply = f"{lead}이미 접수되었습니다. 담당 직원이 업체와 방문 일정을 조율한 뒤 가능한 날짜를 문자로 보내드릴게요."
            self._record_history("Assistant", reply)
            return reply
        res = create_ticket(self.session.model_dump())
        self.session.ticket_id = res["ticket_id"]
        self.session.complaint_id = res.get("complaint_id")
        self.session.contractor_name = res.get("contractor_name")
        self.session.ticket_registered = bool(res.get("registered"))
        self.session.ticket_error = res.get("error")
        self.session.call_summary = (
            f"{self.session.building} {self.session.unit} ({self.session.resident_name}) "
            f"{self.session.facility_name or self.session.device_category} — {self.session.symptom}"
        )
        self.state = DialogueState.TICKET_ISSUED
        # 마무리 멘트는 전화 통화 상황에 맞게 접수번호나 마스킹 번호(010-****-0000)는 읽지 않고 자연스럽게 안내한다
        # (접수번호 self.session.ticket_id 는 SH 관리자 화면용으로 내부에만 기록)
        if self.session.ticket_registered:
            reply = (
                lead + "네, 방문 점검 접수를 해드리도록 하겠습니다. "
                "담당 직원이 업체와 방문 일정을 조율한 뒤, 등록된 휴대폰 번호로 가능한 날짜를 문자 보내드릴게요. "
                "문자 속 링크에서 편하신 날짜를 골라 주시고, 참고할 수 있는 현장 사진도 함께 첨부해 주시면 방문 일정이 확정됩니다. 이용해 주셔서 감사합니다."
            )
        else:
            reply = (
                lead + "네, 방문 점검 접수를 해드리도록 하겠습니다. "
                "담당 직원이 내용을 확인한 뒤 직접 연락드려 방문 일정을 안내해 드리겠습니다. "
                "이용해 주셔서 감사합니다."
            )
        self._record_history("Assistant", reply)
        return reply

    def _handle_advise_other(self, user_text: str, kind: Optional[str], is_negative: bool) -> str:
        """접수 동의가 아닌 답: 지속 항의 → 직원 연결 후 종료, 거절 → 종료, 질문 → 답한 뒤 다시 묻기"""
        # 이미 입주일 경과/거주자 부담 안내를 했는데도 계속 항의하거나 억울해하면 담당 직원 확인 후 연락 안내 후 통화 종료
        # ('아니 진짜 올 때부터...'처럼 '아니'로 시작하는 항의도 접수 거절이 아닌 항의로 우선 처리)
        if (self.session.claims_since_move_in or self.session.advise_retry >= 1) and (
            self._is_persisting_complaint(user_text) or self._claims_since_move_in(user_text)
        ):
            self.state = DialogueState.CLOSED
            guidance = (
                "고객이 계속 항의하거나 입주 때부터 그랬다고 재차 말씀하심. "
                "더 이상 되묻지 말고, '불편을 드려 죄송하며 말씀하신 내용은 담당 직원이 직접 확인한 뒤 연락드려 도와드리겠다'고 "
                "정중히 안내한 뒤 인사를 건네고 통화를 마무리할 것."
            )
            reply = self._generate_llm_reply(guidance, user_text)
            if not reply:
                reply = (
                    "불편을 드려 죄송합니다. 말씀해 주신 내용은 담당 직원에게 전달하여 "
                    "입주 기록과 현장 상황을 확인한 후 다시 연락드려 도와드리겠습니다. 이용해 주셔서 감사합니다."
                )
            self._record_history("Assistant", reply)
            return reply

        elif is_negative:
            self.state = DialogueState.CLOSED
            reply = "접수를 취소하였습니다. 추가 문의사항이 있으시면 언제든 연락해 주세요. 좋은 하루 되세요."
            self._record_history("Assistant", reply)
            return reply

        # 거주자가 되물으면 ("파손인지 실크랙인지 어떻게 알아?") 접수 동의로 보지 않고 질문에 답한 뒤 다시 묻는다
        self.session.advise_retry += 1
        self.session.visit_offered = True
        if kind:
            reply = self._answer_question(kind, user_text)
            self._record_history("Assistant", reply)
            return reply

        # 네/아니요도, 정해진 질문 종류도 아니면: 일반 질문·하소연으로 보고 점검 절차를 안내한 뒤 다시 묻는다
        reply = self._answer_question("other", user_text)
        self._record_history("Assistant", reply)
        return reply

    def _generate_llm_reply(self, fact_guidance: str, user_utterance: str) -> str:
        if self.use_llm and self.llm:
            return self.llm.generate_natural_reply(
                state=self.state.value,
                session=self.session.model_dump(exclude={"history"}),
                fact_guidance=fact_guidance,
                user_utterance=user_utterance
            )
        return ""

    def _record_history(self, speaker: str, text: str):
        self.session.history.append({"speaker": speaker, "text": text})

    def get_summary(self) -> Dict[str, Any]:
        return {
            "state": self.state.value,
            "session": self.session.model_dump()
        }
