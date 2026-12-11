"""
한글 음성 수사(숫자 표현)를 아라비아 숫자로 변환하는 유틸리티 모듈

예시:
  - "백삼 동 천이백사 호" -> 103동, 1204호
  - "일공삼 동 일이공사 호" -> 103동, 1204호
  - "에러 공삼이 떠요" -> 에러 03
"""
import re
from typing import Optional, Tuple

DIGIT_MAP = {
    '영': 0, '공': 0, '일': 1, '이': 2, '삼': 3, '사': 4,
    '오': 5, '육': 6, '칠': 7, '팔': 8, '구': 9
}

UNIT_MAP = {
    '십': 10, '백': 100, '천': 1000, '만': 10000
}


def parse_korean_number(text: str) -> Optional[int]:
    """
    한글 수사 문자열을 정수로 변환합니다.
    형태 1: 자리수 조합형 ("백삼" -> 103, "천이백사" -> 1204)
    형태 2: 낱자리 연속형 ("일공삼" -> 103, "일이공사" -> 1204)
    """
    text = text.strip()
    if not text:
        return None

    # 이미 아라비아 숫자인 경우
    if text.isdigit():
        return int(text)

    # 1. 낱자리 연속형 검사 (예: 일공삼, 공삼, 일칠공오)
    if all(ch in DIGIT_MAP for ch in text):
        val_str = "".join(str(DIGIT_MAP[ch]) for ch in text)
        return int(val_str)

    # 2. 자리수 조합형 계산 (예: 백삼, 천이백사, 십삼)
    total = 0
    temp = 0
    has_digit = False

    for ch in text:
        if ch in DIGIT_MAP:
            temp = DIGIT_MAP[ch]
            has_digit = True
        elif ch in UNIT_MAP:
            unit = UNIT_MAP[ch]
            if temp == 0:
                temp = 1
            total += temp * unit
            temp = 0
            has_digit = True
        else:
            return None

    total += temp
    return total if has_digit else None


def _number(token: str) -> Optional[int]:
    return int(token) if token.isdigit() else parse_korean_number(token)


def full_dong_number(dong: int, danji: Optional[int] = None) -> int:
    """SH 동 번호 규칙: 3자리 동 번호의 첫 자리는 단지, 나머지는 동 (102동 = 1단지 2동, 512동 = 5단지 12동).
    거주자가 단지 없이 '2동', '24동'처럼 짧게 말하면 1단지로 보고 102동, 124동으로 바꾼다.
    '5단지 12동'처럼 단지를 말하면 512동."""
    if dong >= 100:
        return dong
    return (danji or 1) * 100 + dong


def danji_of(building: Optional[str]) -> Optional[Tuple[int, int]]:
    """'102동' → (1, 2): 1단지 2동. 3자리 동 번호가 아니면 None."""
    m = re.search(r"\d+", building or "")
    n = int(m.group(0)) if m else 0
    return (n // 100, n % 100) if 100 <= n <= 999 else None


K_NUM = "영공일이삼사오육칠팔구십백천"
# STT가 띄어 쓴 수사 ("백 삼 동 천 이백 사 호") → 붙여 쓰기 ("백삼 동 천이백사 호")
_SPACED_NUM = re.compile(rf"(?<![가-힣])((?:[{K_NUM}]+\s+)+[{K_NUM}]+)(?=\s*[동호](?![가-힣])|\s*[동호](?:이|은|는|에|요|이요|이고|이에요|입니다|인데))")
# 한글 수사 + 동/호. 앞뒤가 다른 한글이면 단어의 일부('이동훈', '사호선')이므로 제외한다 (조사는 허용)
_PARTICLE = r"(?:이|은|는|에|요|이요|이고|고|이에요|예요|입니다|인데|이라|라)"
# 앞은 한글이 아니거나 '단지'·'동' 바로 뒤('삼단지 이동', '백삼동천이백사호')
_K_START = r"(?:(?<![가-힣])|(?<=지)|(?<=동))"
K_DONG = re.compile(rf"{_K_START}([{K_NUM}]+)\s*동(?:(?![가-힣])|(?={_PARTICLE})|(?=[{K_NUM}]+\s*호))")
K_HO = re.compile(rf"{_K_START}([{K_NUM}]+)\s*호(?:(?![가-힣])|(?={_PARTICLE}))")


# 한 글자 수사 동·호('이동', '사호')를 인정할 다른 단서
_HO_HINT = rf"\d\s*호|호(?:(?![가-힣])|(?={_PARTICLE}))|단지"
_DONG_HINT = rf"\d\s*동|동(?:(?![가-힣])|(?={_PARTICLE}))|단지"


def _join_spaced_numerals(text: str) -> str:
    return _SPACED_NUM.sub(lambda m: re.sub(r"\s+", "", m.group(1)), text)


def _k_match(pattern: re.Pattern, text: str, hint: str) -> Optional[str]:
    """한글 수사 동/호 토큰. 여러 글자 수사('백삼')를 먼저 쓴다. 한 글자 수사('이동', '사호')는 일상어와 겹치므로
    같은 발화에 다른 단서(hint: 호수·동·단지)가 있거나, 발화 전체가 '이동이요'처럼 그 답 하나일 때만 인정한다."""
    toks = [m.group(1) for m in pattern.finditer(text)]
    multi = next((t for t in toks if len(t) > 1), None)
    if multi:
        return multi
    for tok in toks:
        if re.search(hint, text) or re.fullmatch(rf"\s*{tok}\s*[동호]{_PARTICLE}?\s*[.!?~]?\s*", text):
            return tok
    return None


def _normalize_stt_dong_ho(text: str) -> str:
    """STT 흔한 동·호수 오인식 보정 ('100일동'→'101동', '400이동'→'402동', '400기동'→'401동', '1500이로'→'1501호', '10105호'→'1105호')."""
    norm = re.sub(
        r"(\d+)0\s*([일이삼사오육칠팔구])\s*동",
        lambda m: f"{m.group(1)}{DIGIT_MAP[m.group(2)]}동",
        text,
    )
    norm = re.sub(r"(\d+)0\s*기\s*동", lambda m: f"{m.group(1)}1동", norm)
    norm = re.sub(r"(\d+)0\s*이\s*로", lambda m: f"{m.group(1)}1호", norm)
    norm = re.sub(r"(?<!\d)([1-9])0([1-9]\d{2})\s*호", r"\1\2호", norm)
    norm = re.sub(r"(?<!\d)([1-9]\d)0(0[1-9])\s*호", r"\1\2호", norm)
    return norm


def is_short_dong(text: str) -> bool:
    """'1동', '24동'처럼 단지 없이 짧게 말한 동인지. 이때는 몇 단지인지 몰라 정확한 동을 다시 확인해야 한다."""
    text = _normalize_stt_dong_ho(text)
    if re.search(r"단지", text):
        return False
    m = re.search(r"(\d+)\s*동", text)
    if m:
        return int(m.group(1)) < 100
    tok = _k_match(K_DONG, _join_spaced_numerals(text), _HO_HINT)
    if tok:
        n = parse_korean_number(tok)
        return n is not None and n < 100
    return False


def extract_dong_ho(text: str) -> Tuple[Optional[str], Optional[str]]:
    """
    사용자 발화에서 동과 호수를 추출합니다.
    반환값: ("103동", "1204호") 형태의 튜플. 동은 단지 규칙(full_dong_number)을 적용한 3자리 번호.
    단지 없이 짧게 말한 동은 1단지로 추정하므로, 대화 엔진이 is_short_dong()으로 확인 질문을 한다.
    """
    norm = _normalize_stt_dong_ho(text)
    norm = _join_spaced_numerals(norm)

    danji_match = re.search(r'(\d+|[영공일이삼사오육칠팔구십]+)\s*단지', norm)
    danji = _number(danji_match.group(1)) if danji_match else None

    # 1. 아라비아 숫자 형태 먼저 탐색 (예: 103동 1204호)
    dong_match = re.search(r'(\d+)\s*동', norm)
    ho_match = re.search(r'(\d+)\s*호', norm)

    dong_num = int(dong_match.group(1)) if dong_match else None
    ho = f"{ho_match.group(1)}호" if ho_match else None

    # 2. 한글 수사 형태 탐색 (예: 백삼 동, 천이백사 호 / 일공삼 동)
    if dong_num is None:
        tok = _k_match(K_DONG, norm, _HO_HINT)
        if tok:
            dong_num = parse_korean_number(tok)

    dong = f"{full_dong_number(dong_num, danji)}동" if dong_num else None

    if not ho:
        tok = _k_match(K_HO, norm, _DONG_HINT)
        if tok:
            val = parse_korean_number(tok)
            if val is not None:
                ho = f"{val}호"

    return dong, ho


def extract_error_code(text: str) -> Optional[str]:
    """
    발화에서 에러코드를 추출합니다 (예: "에러 03", "에러 공삼이 떠요", "E03" 등)
    """
    # 1. 아라비아 숫자 패턴: "에러 03", "코드 12", "E-03", "E03"
    match = re.search(r'(?:에러|코드|알람|E)\s*[-_]?\s*([0-9]{1,3})', text, re.IGNORECASE)
    if match:
        code_num = int(match.group(1))
        return f"{code_num:02d}"

    # 2. 한글 수사 패턴: "에러 공삼", "에러 삼번", "에러 공삼이 떠요"
    k_match = re.search(r'(?:에러|코드|알람)\s*([영공일이삼사오육칠팔구십]+)', text)
    if k_match:
        cand = k_match.group(1)
        # 한국어 조사 '이' 처리 (예: "공삼이" -> "공삼" + 조사 "이")
        # 단, "이" 자체만 있는 경우("에러 2번")는 유지
        if len(cand) > 1 and cand.endswith('이'):
            # "공삼이" -> 앞부분 "공삼"이 유효한 숫자인지 확인
            sub_val = parse_korean_number(cand[:-1])
            if sub_val is not None:
                return f"{sub_val:02d}"

        val = parse_korean_number(cand)
        if val is not None:
            return f"{val:02d}"

    return None


def extract_phone(text: str) -> Optional[str]:
    """'공일공 일이삼사 오육칠팔', '010-1234-5678', '010 1234 5678' → '010-1234-5678'. 못 찾으면 None.
    전화번호는 숫자를 한 자리씩 읽으므로 '일/이/삼…'을 낱자리 숫자로 바꾼 뒤 010으로 시작하는 10~11자리를 찾는다."""
    for run in re.findall(r"[0-9영공일이삼사오육칠팔구\s\-.]{10,}", text):
        digits = "".join(str(DIGIT_MAP[ch]) if ch in DIGIT_MAP else ch for ch in run if ch.isdigit() or ch in DIGIT_MAP)
        m = re.search(r"01[016789]\d{7,8}", digits)
        if m:
            d = m.group(0)
            return f"{d[:3]}-{d[3:-4]}-{d[-4:]}"
    return None


# ── 이름 추출 (규칙 기반 명시적 패턴 + 수식어/조사 제거) ──────────────
SURNAMES = set(
    "김이박최정강조윤장임한오서신권황안송류유전홍고문양손배백허남심노하곽성차주우구민나진지엄채원천방공현함변염여추도소석선설마길연위표명기반왕금옥육인맹제모탁국어은편용예봉경사부황보"
)
NAME_PATTERNS = [
    re.compile(r"(?:이름은|이름이|성함은|성함이)\s*([가-힣]+)"),
    re.compile(r"([가-힣]+)(?:이라고|라고)\s*(?:해|해요|합니다|함)"),
    re.compile(r"(?:저|제|내)\s+([가-힣]+)\s*(?:인데요|입니다|이에요|예요|이요)"),
]
NAME_STOPWORDS = {
    "안녕", "안녕하세요", "안녕하십니까", "여보세요", "저기요", "잠시만", "잠시만요",
    "계약자", "계약자는", "계약자분", "성함", "성함은", "이름", "이름은", "이름이",
    "저는", "제가", "저", "제", "나는", "내가", "나", "내", "난", "날", "너", "너는", "네가",
    "그", "그는", "그녀", "그녀는", "우리", "우리는", "저희", "저희는",
    "여기", "거기", "저기", "맞아요", "맞습니다", "맞지요", "맞죠", "네", "예", "응", "아니요", "아닙니다",
    "본인", "본인이에요", "본인입니다", "어머니", "아버지", "남편", "아내", "세입자", "입주자", "거주자", "주민",
    "살고", "살고있어", "살고있어요", "살아요", "살고요", "살아", "사는데", "있어", "있어요",
    "문짝", "경첩", "고마워", "나와", "사람", "한빛", "푸른", "푸른숲", "센트럴", "마을", "단지", "아파트",
}
NAME_SUFFIX = re.compile(
    r"(입니다|이에요|예요|이요|이고요|이고|고요|인데요|인데|이야|야|이라서|라서|이라고\s?합니다|라고\s?합니다|씨|님|은|는|이|가|요)$"
)
VERB_ENDINGS = ("어요", "해요", "했어요", "네요", "는데", "해서", "어서", "워요", "돼요", "까요", "게요", "세요", "니다만", "있어", "살아", "살고")


def extract_name(text: str) -> Optional[str]:
    """'내 이름은 홍길동이고', '103동 1204호 홍길동입니다', '홍길동이요', '제 이름은 김민수예요' → 이름. 못 찾으면 None."""
    # 1. '이름은 홍길동이고', '홍길동이라고 합니다' 등 명시적 구문 우선 탐색
    for pat in NAME_PATTERNS:
        m = pat.search(text)
        if m:
            cand = m.group(1)
            cand = NAME_SUFFIX.sub("", cand)
            if 2 <= len(cand) <= 4 and cand[0] in SURNAMES and cand not in NAME_STOPWORDS:
                return cand

    # 2. 토큰별 후방 탐색 (조사/서술어 및 불용어 제거)
    t = re.sub(r"[0-9]+\s*(동|호)", " ", text)
    t = re.sub(r"[영공일이삼사오육칠팔구십백천]+\s*(동|호)\b", " ", t)
    for token in reversed(re.findall(r"[가-힣]+", t)):
        if token in NAME_STOPWORDS or token.endswith(VERB_ENDINGS):
            continue
        name = NAME_SUFFIX.sub("", token)
        if len(name) == 4 and name.endswith(("이", "야", "요")):
            name = name[:-1]
        if (2 <= len(name) <= 4 and name[0] in SURNAMES and name not in NAME_STOPWORDS
                and not re.fullmatch(r"[영공일이삼사오육칠팔구십백천만]+", name)):
            return name
    return None


def similar_korean_name(spoken: str, db_name: str) -> bool:
    """STT 음운 오인식('이영희' -> '이형이', '이영이')을 허용하는 한글 자모 유사도 비교."""
    if not spoken or not db_name:
        return False
    # 이름 일부('길동')만으로는 본인 확인이 되지 않게 한다. 뒤에 조사가 붙은 경우('홍길동입')만 허용
    if spoken == db_name or (len(db_name) >= 2 and spoken.startswith(db_name)):
        return True
    if len(spoken) != len(db_name) or spoken[0] != db_name[0]:
        return False

    def jamo(s: str) -> list[int]:
        out = []
        for ch in s:
            if "가" <= ch <= "힣":
                code = ord(ch) - 0xAC00
                cho, jung, jong = code // 588, (code % 588) // 28, code % 28
                # 한국어 발음 동화 보정: ㅢ→ㅣ(19→20), ㅐ→ㅔ(1→5), ㅒ→ㅖ(3→7)
                jung = {19: 20, 1: 5, 3: 7}.get(jung, jung)
                out.extend([cho, jung, jong])
            else:
                out.append(ord(ch))
        return out

    ja, jb = jamo(spoken), jamo(db_name)
    matches = sum(1 for x, y in zip(ja, jb) if x == y)
    return matches / len(ja) >= 0.75

