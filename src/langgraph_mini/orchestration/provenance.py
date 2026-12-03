"""값 출처 검사(6단계) — 실행형 제안(propose)의 돈 · 받는 곳 값이 어디서 왔는지 본다.

왜: LLM 이 사용자가 말하지 않은 값을 지어내 승인 카드까지 갔다(평가/metrics.md 2절 — 계좌번호 없이 "902은행 김철수님께
5만 원" → 받는 계좌 "철수", "돈 좀 보내 줘" → 잔액 전부 500,000원). 승인 카드가 마지막 방어선이면 "응"만 누르는 사용자의
돈이 나간다. 그래서 Orchestration 이 제안을 받을 때 값마다 출처를 확인하고, 출처가 없으면 승인 카드를 만들지 않고
구조화된 "확인 필요"(UnsourcedValueError)를 돌려 LLM 이 사용자에게 되묻게 한다. 특정 문구 · 사례를 따로 두지 않는다.

검사하는 값(액션마다 ActionSpec.sourced 가 뽑는다 — actions.py)
  금액          이체 · 나눠 이체의 금액, 다른 은행 이체 금액, 조건부 이체(남길 금액 또는 옮길 금액 중 하나)
  받는 계좌      같은 은행 내부 계좌 id(to_id · 나눠 이체 계좌) 또는 계좌번호(to_account — 다른 은행 · 같은 은행 계좌번호)
  받는 은행      다른 은행 이체의 은행 코드
  출금 계좌(from_id)는 보지 않는다 — 사용자 계좌 목록에서 고르는 값이고 소유권 검사(verify_owner)가 이미 막는다.
  카드 · 청구서 id 도 보지 않는다(돈 · 받는 곳 값이 아니고, 남의 것은 소유권 검사가 막는다).

출처(Evidence — 이 대화에서 모은 것)
  (1) 사용자 말: 이 대화의 사용자 말 전부.
  (2) 도구 결과: 계좌 목록 · 잔액 · 청구서 · 수취 조회 등. 두 가지로 나눈다.
      - 보인 결과: 사용자의 마지막 말보다 앞의 도구 결과(사용자가 본 뒤 말했다고 보는 것 — "잔액 조회 뒤 그거 다 옮겨 줘").
      - 이번 차례 결과: 마지막 말 뒤의 도구 결과(사용자는 아직 못 봄).
      도구가 입력으로 받은 값을 되돌려 준 것(수취 조회가 받은 계좌번호를 그대로 돌려줌 등)은 출처가 아니다 — LLM 이 지어낸
      값을 도구에 넣어 되받으면 출처가 되는 고리를 끊는다. "실패 · 확인 필요" 결과도 출처가 아니다.
  (3) 승인 카드에서 사용자가 고친 말("아니 3만 원으로") — revise 때 그 답을 사용자 말에 더한다.

규칙
  금액      (1) · (3) 의 금액(amounts.py 로 읽음) 또는 (2)의 보인 결과의 숫자. 이번 차례 결과의 숫자는 안 됨 — "돈 좀 보내
            줘" 뒤 LLM 이 조회한 잔액 500,000원을 사용자는 본 적이 없다.
  계좌번호   형식(숫자 · 하이픈 · 공백, 숫자 6 ~ 20자리)이 맞고, 숫자만 견줘 (1) · (3) 또는 보인 결과에 있어야 함. "철수"는
            사용자 말에 글자로 있어도 계좌번호가 아니다.
  내부 id    요청자 본인 계좌이거나(출금 계좌와 같은 원칙 — 돈이 사용자 밖으로 나가지 않음), (2) 결과(보인 · 이번 차례
            모두 — "저축"을 계좌 목록 조회로 id 로 바꾸는 것, 같은 은행 수취 조회가 돌려준 id)에 있음. (1) · (3) 사용자 말은
            출처가 아니다 — 내부 id 는 사용자가 아는 값이 아니라 시스템이 준 값이라, 사용자 말에 글자로 있다는 것("철수한테
            3만 원" → to_id "철수")은 그 계좌가 있다는 근거가 못 된다. 사용자가 id 를 그대로 말해도("demo-acc-2 로") 본인
            계좌면 통과하고, 남의 계좌면 조회 결과에 나와야 한다.
  은행 코드   숫자 3자리이고 (1) · (3) 에 따로 선 숫자로 있음.
"""

import json
import re
from dataclasses import dataclass, field

from .amounts import amounts_in_text

ACCOUNT_DIGITS_MIN, ACCOUNT_DIGITS_MAX = 6, 20
_ACCOUNT_FORMAT = re.compile(r"^\d+(?:[- ]\d+)*$")
_ACCOUNT_IN_TEXT = re.compile(r"(?<![0-9A-Za-z_\-])\d+(?:-\d+)*(?![0-9A-Za-z_\-])")
_BANK_CODE = re.compile(r"^\d{3}$")
_NOT_EVIDENCE_PREFIXES = ("실패", "확인 필요")


def is_account_number(value) -> bool:
    """계좌번호 형식: 숫자 · 하이픈 · 공백만, 숫자로 시작 · 끝, 숫자 6 ~ 20자리."""
    if not isinstance(value, str):
        return False
    text = value.strip()
    if not _ACCOUNT_FORMAT.match(text):
        return False
    digits = sum(ch.isdigit() for ch in text)
    return ACCOUNT_DIGITS_MIN <= digits <= ACCOUNT_DIGITS_MAX


def account_digits(value: str) -> str:
    return "".join(ch for ch in value if ch.isdigit())


def account_numbers_in_text(text: str | None) -> set[str]:
    """글 속 계좌번호 후보(숫자만). 하이픈으로 이은 덩어리 하나, 또는 공백으로 떨어진 덩어리 2 ~ 4개를 이은 것."""
    groups = [m.group(0) for m in _ACCOUNT_IN_TEXT.finditer(text or "")]
    spans = [(m.start(), m.end()) for m in _ACCOUNT_IN_TEXT.finditer(text or "")]
    found: set[str] = set()
    for i in range(len(groups)):
        joined = groups[i]
        found.add(account_digits(joined))
        for j in range(i + 1, min(i + 4, len(groups))):
            between = (text or "")[spans[j - 1][1]:spans[j][0]]
            if between.strip():
                break
            joined += groups[j]
            found.add(account_digits(joined))
    return {d for d in found if ACCOUNT_DIGITS_MIN <= len(d) <= ACCOUNT_DIGITS_MAX}


def bank_codes_in_text(text: str | None) -> set[str]:
    return {m.group(0) for m in re.finditer(r"(?<![0-9\-])\d{3}(?![0-9\-])", text or "")}


# ── 도구 결과 ───────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Observed:
    """도구 결과 하나에서 뽑은 값(입력으로 받은 값은 뺌)."""

    numbers: frozenset[int] = frozenset()
    strings: frozenset[str] = frozenset()


def _walk(value, numbers: set[int], strings: set[str]) -> None:
    if isinstance(value, bool) or value is None:
        return
    if isinstance(value, int):
        numbers.add(value)
    elif isinstance(value, float):
        if value == int(value):
            numbers.add(int(value))
    elif isinstance(value, str):
        strings.add(value)
    elif isinstance(value, dict):
        for item in value.values():
            _walk(item, numbers, strings)
    elif isinstance(value, (list, tuple, set, frozenset)):
        for item in value:
            _walk(item, numbers, strings)


def _json_part(text: str):
    starts = [i for i in (text.find("{"), text.find("[")) if i >= 0]
    for start in sorted(starts):
        try:
            return json.loads(text[start:])
        except ValueError:
            continue
    return None


def observe_tool_result(content, args: dict | None = None) -> Observed:
    """도구 결과(문자열 — JSON 이거나 "완료: {json}" 꼴)에서 숫자 · 문자열을 뽑고, 그 도구 호출의 입력값은 뺀다.
    실패 · 확인 필요 결과는 출처가 아니다(빈 값)."""
    text = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False, default=str)
    if text.lstrip().startswith(_NOT_EVIDENCE_PREFIXES):
        return Observed()
    numbers: set[int] = set()
    strings: set[str] = set()
    data = _json_part(text)
    if data is not None:
        _walk(data, numbers, strings)
    else:
        numbers |= {int(m.group(0).replace(",", "")) for m in re.finditer(r"\d[\d,]*", text)}
        strings |= set(re.findall(r"[0-9A-Za-z가-힣_\-]+", text))
    echo_numbers: set[int] = set()
    echo_strings: set[str] = set()
    _walk(args or {}, echo_numbers, echo_strings)
    echo_digits = {account_digits(s) for s in echo_strings if is_account_number(s)}
    strings = {s for s in strings if s not in echo_strings and not (is_account_number(s) and account_digits(s) in echo_digits)}
    return Observed(frozenset(numbers - echo_numbers), frozenset(strings))


# ── 대화의 출처 ──────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Evidence:
    """이 대화에서 모은 출처. user_texts = 사용자 말(승인 카드에 답한 말 포함), seen = 마지막 사용자 말보다 앞의 도구 결과,
    turn = 그 뒤(이번 차례)의 도구 결과."""

    user_texts: tuple[str, ...] = ()
    seen: tuple[Observed, ...] = ()
    turn: tuple[Observed, ...] = ()

    def with_reply(self, reply: str | None) -> "Evidence":
        """승인 카드에 사용자가 답한 말("아니 3만 원으로")을 사용자 말로 더한다."""
        if not reply:
            return self
        return Evidence(self.user_texts + (reply,), self.seen, self.turn)

    # 계산해 둔 것(같은 Evidence 로 여러 값을 볼 때)
    def user_amounts(self) -> set[int]:
        found: set[int] = set()
        for text in self.user_texts:
            found |= amounts_in_text(text)
        return found

    def seen_numbers(self) -> set[int]:
        return {n for o in self.seen for n in o.numbers}

    def user_account_digits(self) -> set[str]:
        found: set[str] = set()
        for text in self.user_texts:
            found |= account_numbers_in_text(text)
        return found

    def seen_account_digits(self) -> set[str]:
        return {account_digits(s) for o in self.seen for s in o.strings if is_account_number(s)}

    def tool_strings(self) -> set[str]:
        return {s for o in (*self.seen, *self.turn) for s in o.strings}

    def user_bank_codes(self) -> set[str]:
        found: set[str] = set()
        for text in self.user_texts:
            found |= bank_codes_in_text(text)
        return found


# ── 액션이 내는 값 ───────────────────────────────────────────────────────


@dataclass(frozen=True)
class AmountClaim:
    label: str
    alternatives: tuple[int, ...]  # 하나라도 출처가 있으면 된다(조건부 이체: 남길 금액 · 옮길 금액)


@dataclass(frozen=True)
class AccountClaim:
    label: str
    value: str
    kind: str  # "number"(계좌번호) | "id"(같은 은행 내부 계좌 id)


@dataclass
class Sourced:
    amounts: list[AmountClaim] = field(default_factory=list)
    accounts: list[AccountClaim] = field(default_factory=list)
    banks: list[tuple[str, str]] = field(default_factory=list)  # (label, code)


@dataclass(frozen=True)
class Problem:
    field: str
    value: object
    reason: str

    def text(self) -> str:
        shown = f"{self.value:,}원" if isinstance(self.value, int) and not isinstance(self.value, bool) else f"'{self.value}'"
        return f"{self.field} {shown}: {self.reason}"


class UnsourcedValueError(Exception):
    """실행형 제안의 돈 · 받는 곳 값 중 출처가 없는 것이 있음 — 승인 카드를 만들지 않았다. LLM 은 사용자에게 물어야 한다."""

    def __init__(self, problems: list[Problem]) -> None:
        self.problems = problems
        details = "; ".join(p.text() for p in problems)
        self.message = (
            f"승인 카드를 만들지 않았습니다 — {details}. 이 값을 지어내지 말고 사용자에게 물어볼 것"
            "(사용자가 말한 값 · 사용자에게 보인 조회 결과의 값만 쓸 수 있음)"
        )
        super().__init__(self.message)


def check(sourced: Sourced, evidence: Evidence, is_own_account=None) -> list[Problem]:
    """is_own_account(account_id) -> bool: 요청자 본인 계좌인지(Orchestration 이 소유권 검사로 준다). 없으면 안 봄."""
    problems: list[Problem] = []
    if sourced.amounts:
        allowed = evidence.user_amounts() | evidence.seen_numbers()
        for claim in sourced.amounts:
            if not any(isinstance(a, int) and a in allowed for a in claim.alternatives):
                shown = claim.alternatives[0] if claim.alternatives else None
                problems.append(Problem(claim.label, shown, "이 대화의 사용자 말 · 사용자에게 보인 조회 결과에 없음"))
    for claim in sourced.accounts:
        if claim.kind == "number":
            if not is_account_number(claim.value):
                problems.append(Problem(claim.label, claim.value,
                                        f"계좌번호 형식이 아님(숫자 · 하이픈, 숫자 {ACCOUNT_DIGITS_MIN} ~ {ACCOUNT_DIGITS_MAX}자리)"))
            elif account_digits(claim.value) not in evidence.user_account_digits() | evidence.seen_account_digits():
                problems.append(Problem(claim.label, claim.value, "사용자 말 · 사용자에게 보인 조회 결과에 없음"))
        else:
            # 내부 id: 본인 계좌이거나 이 대화의 조회 결과에 나온 id 만. 사용자 말에 글자로 있는 것은 출처가 아니다.
            value = str(claim.value)
            if value in evidence.tool_strings():
                continue
            if is_own_account is None or not is_own_account(value):
                problems.append(Problem(claim.label, value,
                                        "요청자 본인 계좌도 아니고 이 대화의 조회 결과(계좌 목록 · 수취 조회)에 나온 계좌 id 도 "
                                        "아님 — 다른 사람에게 보내려면 받는 은행 · 계좌번호를 물을 것"))
    for label, code in sourced.banks:
        if not isinstance(code, str) or not _BANK_CODE.match(code):
            problems.append(Problem(label, code, "은행 코드 형식이 아님(숫자 3자리)"))
        elif code not in evidence.user_bank_codes():
            problems.append(Problem(label, code, "사용자 말에 없음"))
    return problems


# ── 액션별로 값 뽑기(actions.py 가 ActionSpec.sourced 로 단다) ────────────────


def _amount(label: str, value) -> AmountClaim:
    return AmountClaim(label, (value,))


def _receiver(params: dict, id_key: str = "to_id") -> AccountClaim:
    """계좌번호(to_account)가 있으면 그것을(내부 id 는 은행이 그 번호로 조회한 값), 없으면 내부 id."""
    if params.get("to_account") is not None:
        return AccountClaim("받는 계좌", params["to_account"], "number")
    return AccountClaim("받는 계좌", params.get(id_key), "id")


def sourced_transfer(params: dict) -> Sourced:
    return Sourced(amounts=[_amount("금액", params.get("amount"))], accounts=[_receiver(params)])


def sourced_split(params: dict) -> Sourced:
    out = Sourced()
    for target in params.get("targets") or []:
        to_id, amount = target[0], target[1]
        out.accounts.append(AccountClaim("받는 계좌", to_id, "id"))
        out.amounts.append(_amount("금액", amount))
    return out


def sourced_conditional(params: dict) -> Sourced:
    quote = params.get("quote")
    amount = getattr(quote, "amount", None)
    snapshot = getattr(quote, "balance_snapshot", None)
    remaining = snapshot - amount if isinstance(snapshot, int) and isinstance(amount, int) else None
    return Sourced(
        amounts=[AmountClaim("남길 금액(또는 옮길 금액)", tuple(v for v in (remaining, amount) if v is not None))],
        accounts=[AccountClaim("받는 계좌", getattr(quote, "to_id", None), "id")],
    )


def sourced_interbank(params: dict) -> Sourced:
    return Sourced(
        amounts=[_amount("금액", params.get("amount"))],
        accounts=[AccountClaim("받는 계좌", params.get("to_account"), "number")],
        banks=[("받는 은행", params.get("to_bank"))],
    )
