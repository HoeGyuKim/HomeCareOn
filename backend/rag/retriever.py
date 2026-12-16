"""시설물 항목 검색 (BM25, 한글 글자 n-gram).

거주자 발화("보일러 온수가 안 나와요")를 기준표 457개 항목 중 후보로 좁힌다.
형태소 분석기 없이 글자 2·3-gram을 쓰므로 조사·띄어쓰기 차이에 강하고 의존성이 없다.

검색 문서 = 중분류 + 항목 경로 + 별칭. 별칭(aliases.csv)은 거주자 표현이라 가중치를 더 준다.
부담 원인 원문은 넣지 않는다. "파손", "노후" 같은 말은 거의 모든 항목에 있어 검색을 흐리기 때문이다.
"""
from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass

from .store import Item, load_items

K1, B = 1.2, 0.75
ALIAS_WEIGHT = 2        # 별칭 n-gram을 몇 번 반복해 넣을지
COMMON_PENALTY = 0.6    # 공용 단서가 없는 발화에서 공용부분 항목 점수 배율

# 발화에 이런 말이 있으면 공용부분을 말하는 것으로 본다
COMMON_HINT = re.compile(
    r"복도|계단|엘리베이터|승강기|주차장|놀이터|경비실|관리사무소|공용|단지|옥상|외벽|"
    r"현관\s?자동문|공동\s?[현형]관|우편[함한]|게시판|조경|나무|보안등|가로등|CCTV|씨씨티비|소화전"
)

_STT_TYPO_MAP = (
    (re.compile(r"공동\s?형관"), "공동현관"),
    (re.compile(r"우편한"), "우편함"),
    (re.compile(r"전들"), "전등"),
    (re.compile(r"(욕실|화장실|거실|안방|작은\s?방)[,\s]+찬장"), r"\1 천장"),
    (re.compile(r"미다\s?지문"), "미닫이문"),
    (re.compile(r"문착"), "문짝"),
    (re.compile(r"렌즈\s?후드"), "렌지후드"),
    (re.compile(r"타이이"), "타일이"),
    (re.compile(r"작은\s?빵"), "작은방"),
    (re.compile(r"남방"), "난방"),
    (re.compile(r"연풍"), "연통"),
    (re.compile(r"배관해서"), "배관에서"),
    (re.compile(r"물이\s?세요|물이세요"), "물이 새요"),
    (re.compile(r"안\s?올려요"), "안 울려요"),
)


def _normalize_stt_query(query: str) -> str:
    for pat, repl in _STT_TYPO_MAP:
        query = pat.sub(repl, query)
    return query

# 검색에 도움이 안 되는 말 (n-gram을 흐림)
NOISE = re.compile(
    r"고장|안\s?돼|안\s?되|문제|이상|있어요|있습니다|했어요|해요|하는데|그런데|근데|"
    r"갑자기|좀|너무|계속|자꾸|요즘|어제|오늘|부터|저희|우리|집에|집|댁|세대|"
    r"안녕하세요|전화|연락|문의|말씀|접수|수리|고쳐|봐\s?주|와\s?주|해\s?주"
)


# 방 이름(화장실 제외)을 말했는데 화장실 항목이 뽑히지 않게 한다. "거실 천장 누수" → 화장실 천정 항목 X
ROOM_HINT = re.compile(r"거실|안방|작은\s?방|큰\s?방|아이\s?방|침실|드레스룸|주방|부엌|(?<![가-힣])방\s?(?:천|벽|바닥)")
BATH_HINT = re.compile(r"화장실|욕실|욕조|변기|세면|샤워")
ROOM_MISMATCH_PENALTY = 0.05

# 천장·벽에서 물이 샌다는 말이면 '천정,벽체' 항목 중 임대인 칸에 '누수'가 있는 항목(도배지, 화장실 석고보드 등)을 앞으로.
# 글자 n-gram만으로는 '거실 천장에서 물이 떨어져요'가 천장 에어컨·전등과 헷갈린다.
LEAK_HINT = re.compile(r"누수|새요|새는|샌다|새서|새고|물이?\s?(?:떨어|흘러|흐르|스며|번져|고여)|젖|축축")
SURFACE_HINT = re.compile(r"천[장정]|벽(?!지)")
# 천장에 달린 설비를 말하면('천장 에어컨에서 물이 떨어져요') 그 설비 문제이므로 천장·벽 누수로 보지 않는다
CEILING_DEVICE = re.compile(r"에어컨|전등|형광등|조명|(?<![가-힣])등(?:이|에서|이요)?(?![가-힣])|환풍기|환기|팬|스프링클러|감지기|점검구|등기구")
SURFACE_LEAK_BOOST = 3.0

# 거주자가 구체적 설비('변기', '세면대', '보일러' 등)를 직접 말한 경우 일반 표면/거름망 별칭의 우연한 글자 겹침보다 우선한다
_EXPLICIT_FIXTURES = (
    (re.compile(r"변기"), re.compile(r"양변기|변기")),
    (re.compile(r"세면"), re.compile(r"세면")),
    (re.compile(r"욕조"), re.compile(r"욕조")),
    (re.compile(r"샤워"), re.compile(r"샤워")),
    (re.compile(r"보일러"), re.compile(r"보일러")),
    (re.compile(r"싱크|씽크|개수대"), re.compile(r"씽크|싱크|주방기구")),
    (re.compile(r"렌지\s?후드|레인지\s?후드|후드"), re.compile(r"렌지후드|레인지후드|후드")),
    (re.compile(r"도어\s?[록락]|번호키"), re.compile(r"도어록|디지털도어록|현관문")),
    (re.compile(r"인터폰|비디오폰|월패드"), re.compile(r"인터폰|비디오폰|월패드|홈네트워크")),
    (re.compile(r"환풍기|배기팬"), re.compile(r"배기팬|환풍기|환기")),
)
FIXTURE_BOOST = 1.6


def _clean(text: str) -> str:
    text = re.sub(r"\([^)]*\)", " ", text)
    text = re.sub(r"(?:에서는|에서도|에서|으로는|으로)(?=[\s,.!?]|$)", " ", text)
    # 기준표는 '천정', 거주자는 주로 '천장'이라고 말한다. 글자 n-gram이 서로 안 맞으므로 한쪽으로 통일
    text = text.replace("천장", "천정")
    return re.sub(r"[^가-힣A-Za-z0-9]", "", text)


def ngrams(text: str) -> list[str]:
    t = _clean(text)
    grams = [t[i:i + 2] for i in range(len(t) - 1)]
    grams += [t[i:i + 3] for i in range(len(t) - 2)]
    if len(t) == 1:
        grams.append(t)
    return grams


def document(item: Item) -> list[str]:
    base = " ".join([item.minor, *item.path])
    toks = ngrams(base)
    for alias in item.aliases:
        toks += ngrams(alias) * ALIAS_WEIGHT
    return toks


@dataclass
class Candidate:
    item: Item
    score: float

    def as_dict(self) -> dict:
        return {"id": self.item.id, "name": self.item.name, "zone": self.item.zone, "score": round(self.score, 3)}


class Retriever:
    def __init__(self, items: tuple[Item, ...] | None = None):
        self.items = items if items is not None else load_items()
        self.docs = [Counter(document(i)) for i in self.items]
        self.lengths = [sum(d.values()) for d in self.docs]
        self.avgdl = sum(self.lengths) / len(self.lengths)
        df = Counter()
        for d in self.docs:
            df.update(d.keys())
        n = len(self.docs)
        self.idf = {g: math.log(1 + (n - c + 0.5) / (c + 0.5)) for g, c in df.items()}

    def search(self, query: str, top_k: int = 5, zone: str | None = None) -> list[Candidate]:
        query = _normalize_stt_query(query)
        q = Counter(ngrams(NOISE.sub(" ", query)))
        if not q:
            return []
        common_hint = bool(COMMON_HINT.search(query))
        other_room = bool(ROOM_HINT.search(query)) and not BATH_HINT.search(query)
        surface_leak = bool(
            LEAK_HINT.search(query) and SURFACE_HINT.search(query) and not CEILING_DEVICE.search(query)
        )
        matched_fixtures = [item_pat for q_pat, item_pat in _EXPLICIT_FIXTURES if q_pat.search(query)]
        scored = []
        for item, doc, dl in zip(self.items, self.docs, self.lengths):
            if zone and item.zone != zone:
                continue
            s = 0.0
            for g, qtf in q.items():
                tf = doc.get(g)
                if not tf:
                    continue
                s += self.idf[g] * tf * (K1 + 1) / (tf + K1 * (1 - B + B * dl / self.avgdl)) * qtf
            if s <= 0:
                continue
            if item.zone == "공용" and not common_hint:
                s *= COMMON_PENALTY
            if other_room and item.minor == "화장실":
                s *= ROOM_MISMATCH_PENALTY
            if surface_leak and "천정,벽체" in item.path and "누수" in item.landlord_raw:
                s *= SURFACE_LEAK_BOOST
            if matched_fixtures and any(p.search(item.name) for p in matched_fixtures):
                s *= FIXTURE_BOOST
            scored.append(Candidate(item, s))
        scored.sort(key=lambda c: c.score, reverse=True)
        return scored[:top_k]


_default: Retriever | None = None


def get_retriever() -> Retriever:
    global _default
    if _default is None:
        _default = Retriever()
    return _default
