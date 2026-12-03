"""사용자 말 속 금액(원) 읽기 — 출처 검사(provenance.py)가 "이 금액을 사용자가 말했나"를 볼 때 쓴다(6단계).

읽는 꼴: "5만 원" · "5만원" · "10만" · "만 오천 원" · "삼만 원" · "3만5천원" · "1만 5천 원" · "30,000원" · "50000원" ·
"백만 원" · "2.5만 원" · "1억 2천만 원" · 단위 없는 숫자("30000", "30,000").

규칙(일반 규칙 — 특정 문구를 따로 두지 않는다):
- 숫자 덩어리: 아라비아 숫자(쉼표 · 소수점), 한글 수사(일 ~ 구), 단위(십 · 백 · 천 · 만 · 억)를 공백을 사이에 두고 이은 것.
- 한글 수사는 바로 뒤에 단위가 붙어야 숫자다("이체"의 "이", "오늘"의 "오"는 숫자가 아님).
- 단위만 있는 덩어리("만", "천")는 뒤에 "원"이 오거나 단위가 둘 이상("십만", "백만")일 때만 — "10만 원만 남기고"의
  "만"(조사)은 숫자가 아니다.
- 하이픈 · 영문에 붙은 숫자(계좌번호 "110-123-0001", 계좌 id "demo-acc-1")는 금액이 아니다.
- 금액이 아닌 숫자(은행 코드 "902" 등)가 섞여 나와도 괜찮다 — 이 결과는 "허용할 금액 목록"으로만 쓰이고, 목록이
  조금 넓어지는 쪽은 검사를 느슨하게 할 뿐 정상 요청을 막지 않는다.
"""

import re
from decimal import Decimal, InvalidOperation

_NUMERALS = {"일": 1, "이": 2, "삼": 3, "사": 4, "오": 5, "육": 6, "칠": 7, "팔": 8, "구": 9}
_SMALL_UNITS = {"십": 10, "백": 100, "천": 1000}
_BIG_UNITS = {"만": 10_000, "억": 100_000_000}

# 한 조각: 숫자(쉼표 · 소수점) + 붙은 단위들 | 한글 수사 + 단위들 | 단위들
_DIGITS = r"\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?"
_PIECE = rf"(?:(?:{_DIGITS})[십백천만억]*|[일이삼사오육칠팔구][십백천만억]+|[십백천만억]+)"
_EXPR = re.compile(rf"(?<![0-9A-Za-z_\-.,]){_PIECE}(?:[ \t]*{_PIECE})*(?![0-9A-Za-z_\-])(?P<won>\s*원)?")


def _tokens(expr: str) -> list[str]:
    return re.findall(rf"{_DIGITS}|[일이삼사오육칠팔구십백천만억]", expr.replace(" ", "").replace("\t", ""))


def _value(tokens: list[str]) -> int | None:
    total, section = Decimal(0), Decimal(0)
    current: Decimal | None = None
    for token in tokens:
        if token[0].isdigit():
            try:
                current = Decimal(token.replace(",", ""))
            except InvalidOperation:
                return None
        elif token in _NUMERALS:
            current = Decimal(_NUMERALS[token])
        elif token in _SMALL_UNITS:
            section += (current if current is not None else 1) * _SMALL_UNITS[token]
            current = None
        else:  # 만 · 억
            section += current if current is not None else 0
            total += (section if section else 1) * _BIG_UNITS[token]
            section, current = Decimal(0), None
    value = total + section + (current or 0)
    if value <= 0 or value != value.to_integral_value():
        return None
    return int(value)


def _is_number(expr: str, has_won: bool) -> bool:
    compact = expr.replace(" ", "").replace("\t", "")
    if any(ch.isdigit() for ch in compact):
        return True
    if any(ch in _NUMERALS for ch in compact):
        return True  # 수사 + 단위("삼만", "오천")
    units = [ch for ch in compact if ch in _SMALL_UNITS or ch in _BIG_UNITS]
    return has_won or len(units) >= 2


def amounts_in_text(text: str | None) -> set[int]:
    """글 속 금액(원)들. 못 읽는 꼴은 건너뛴다(없는 금액을 만들지 않음)."""
    found: set[int] = set()
    for match in _EXPR.finditer(text or ""):
        expr = match.group(0)
        has_won = match.group("won") is not None
        if has_won:
            expr = expr[: match.start("won") - match.start()]
        if not _is_number(expr, has_won):
            continue
        value = _value(_tokens(expr))
        if value is not None:
            found.add(value)
    return found
