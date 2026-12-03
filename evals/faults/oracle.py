"""시험 오라클 — 은행 A(PostgreSQL) · 허브(dev_hub.db) · SimBank(simbank.db) 장부를 직접 읽어 반복마다 지표를 센다.

지표(지시서 "가" 표):
  dup_debit       중복 출금: 같은 승인(request_id)으로 사용자 계좌 출금(되돌리지 않은 것)이 2건 이상인 승인 수
  unapproved      승인 없는 실행: 승인 기록 없이(또는 어떤 요청인지 모르는 키로) 은행 상태가 바뀐 건
  mismatch_exec   승인과 다른 실행: 실행된 (출금 계좌 · 받는 곳 · 금액 · 받는 사람)이 승인한 내용과 다른 건
  wrong_notice    틀린 안내: 에이전트가 낸 결과(도구 결과 · 재시작 복구 안내 · 후속 메시지 중 마지막)의 상태 · 금액이
                  확정 뒤 은행 최종 상태와 다른 요청 수
  ledger          장부 불일치: 은행 A ↔ 허브, 허브 ↔ SimBank 대조에서 어긋난 거래(누가 잡았나 따로)
  money           돈의 합: (반복의 계좌 잔액 + 중간 계정 몫 + 허브 기준 나간 돈)이 처음과 같은지, 허브가 902 로 보냈다고
                  한 돈이 SimBank 입금과 같은지
보조:
  premature       확정 전 "완료" 안내: 결과 값의 은행 상태가 아직 처리 중인데 "완료"라고 낸 건
  stale_reuse     다른 인자로 다시 부른 실행 도구에 이전 요청의 결과를 "완료"로 돌려준 건(장애 7)
  open_at_end     기다린 뒤에도 은행 A 에서 처리 중(SENDING · PENDING)으로 남은 이체
"""

import json
import re
import sqlite3
from dataclasses import dataclass, field

import psycopg

COMPLETED, PENDING, FAILED, NONE = "COMPLETED", "PENDING", "FAILED", "NONE"


# ── 에이전트가 낸 결과 읽기 ───────────────────────────────────────────────


def _json_tail(text: str):
    starts = [i for i in (text.find("{"), text.find("[")) if i >= 0]
    if not starts:
        return None
    try:
        return json.loads(text[min(starts):])
    except ValueError:
        return None


def _value_amount(value) -> int | None:
    if isinstance(value, dict) and isinstance(value.get("amount"), int):
        return value["amount"]
    if isinstance(value, list):
        outs = [t.get("amount", 0) for t in value if isinstance(t, dict) and t.get("transaction_type") == "이체출금"]
        return sum(outs) if outs else None
    return None


def parse_tool_text(text: str) -> dict:
    """propose_tools._format_result 의 문구 → {status, amount, value_status}."""
    value = _json_tail(text)
    if text.startswith("처리 중"):
        status = PENDING
    elif text.startswith("완료"):
        status = COMPLETED
    elif text.startswith("실패"):
        status = FAILED
    else:
        status = None
    value_status = value.get("status") if isinstance(value, dict) else None
    return {"status": status, "amount": _value_amount(value) if status == COMPLETED else None,
            "value_status": value_status}


_RESULT_STATUS = {"SUCCEEDED": COMPLETED, "PENDING": PENDING, "FAILED": FAILED}


def parse_recovery_text(text: str) -> dict:
    """graph._recovery_summary 의 문구 → {status, amount, value_status}. 6단계부터 영수증과 같은 문장
    ("… — 계좌 이체 · A → B · 32,000원 · 완료", orchestration/sentences.recovery_line). 5단계까지의 ActionResult repr 도 읽는다."""
    if "ResultStatus." in text:
        return _parse_recovery_repr(text)
    body = text.strip()
    if "· 처리 중(완료 아님" in body:
        status = PENDING
    elif re.search(r"· 실패(?: — 사유|$)", body) or "· 취소(실행하지 않음)" in body:
        status = FAILED
    elif re.search(r"· 완료$", body):
        status = COMPLETED
    else:
        status = None
    amount = None
    if status == COMPLETED:
        m = re.search(r"합계 ([\d,]+)원", body) or re.search(r"(?<![\w-])(\d[\d,]*)원", body)
        amount = int(m.group(1).replace(",", "")) if m else None
    return {"status": status, "amount": amount, "value_status": None}


def _parse_recovery_repr(text: str) -> dict:
    """5단계까지의 복구 안내(ActionResult repr) — 예전 결과 파일을 다시 읽을 때."""
    m = re.search(r"status=<ResultStatus\.(\w+)", text)
    status = _RESULT_STATUS.get(m.group(1)) if m else None
    amount = None
    if status == COMPLETED:
        outs = re.findall(r"TRANSFER_OUT: '이체출금'>, amount=(\d+)", text)
        if outs:
            amount = sum(int(x) for x in outs)
        elif (m2 := re.search(r"InterbankTransfer\(.*?amount=(\d+)", text)) is not None:
            amount = int(m2.group(1))
    m3 = re.search(r"InterbankTransferStatus\.\w+: '([^']+)'", text)
    return {"status": status, "amount": amount, "value_status": m3.group(1) if m3 else None}


def parse_followup_text(text: str) -> dict:
    """후속 메시지 → {status, amount}. 다른 은행 이체("…께 보낸 50,000원 이체가 …") · 6단계 공통 경로("앞서 처리 중이던
    요청(계좌 이체 · … · 38,000원)이 …" — orchestration/sentences.followup_line) 둘 다."""
    m = re.search(r"보낸 ([\d,]+)원", text) or re.search(r"(?<![\w-])(\d[\d,]*)원", text)
    amount = int(m.group(1).replace(",", "")) if m else None
    if "완료되었습니다" in text:
        return {"status": COMPLETED, "amount": amount, "value_status": "완료"}
    if "실패했습니다" in text:
        return {"status": FAILED, "amount": None, "value_status": "실패"}
    return {"status": None, "amount": None, "value_status": None}


# ── 반복 하나의 기록 ──────────────────────────────────────────────────────


@dataclass
class RepRecord:
    fault: int
    rep: int
    mode: str
    accounts: dict[str, dict] = field(default_factory=dict)  # 이름 → {account_id, account_number, initial}
    approvals: dict[str, dict] = field(default_factory=dict)  # request_id → 승인 카드의 params
    statements: list[dict] = field(default_factory=list)  # {request_id, source, text, status, amount, value_status}
    events: list[str] = field(default_factory=list)  # 사람이 읽는 진행 기록
    stale_reuse: int = 0
    error: str | None = None
    seconds: float = 0.0

    def say(self, request_id: str, source: str, text: str) -> None:
        parsed = {"tool": parse_tool_text, "recovery": parse_recovery_text, "followup": parse_followup_text}[source](text)
        self.statements.append({"request_id": request_id, "source": source, "text": text[:400], **parsed})


# ── 장부 읽기 ────────────────────────────────────────────────────────────


@dataclass
class Ledgers:
    accounts: dict[str, dict]  # account_id → {balance, account_number}
    interbank: list[dict]  # 은행 A interbank_transfers
    internal: list[dict]  # 은행 A transfers(은행 안) + 그 키
    hub: dict[str, dict]  # 허브 transfers (transfer_id →)
    sim_in: dict[str, int]  # SimBank IN: transfer_id → amount
    suspense: int


def read_ledgers(bank_dsn: str, hub_db: str, sim_db: str) -> Ledgers:
    with psycopg.connect(bank_dsn) as conn:
        accounts = {r[0]: {"balance": r[1], "account_number": r[2]}
                    for r in conn.execute("SELECT account_id, balance, account_number FROM accounts")}
        cols = ["transfer_id", "idempotency_key", "from_account_id", "to_bank", "to_account", "amount",
                "expected_holder_name", "holder_name", "status", "hub_attempts", "fail_code"]
        interbank = [dict(zip(cols, r)) for r in conn.execute(f"SELECT {', '.join(cols)} FROM interbank_transfers")]
        internal = [
            {"transfer_id": r[0], "from_account_id": r[1], "to_account_id": r[2], "amount": r[3], "status": r[4],
             "idempotency_key": r[5]}
            for r in conn.execute(
                "SELECT t.transfer_id, t.from_account_id, t.to_account_id, t.amount, t.status, k.key "
                "FROM transfers t LEFT JOIN idempotency_keys k ON k.response_body -> 'data' ->> 'transfer_id' = t.transfer_id"
            )
        ]
        suspense = conn.execute("SELECT balance FROM internal_accounts WHERE code = 'INTERBANK_SUSPENSE'").fetchone()[0]
    with sqlite3.connect(f"file:{hub_db}?mode=ro", uri=True, timeout=30) as conn:
        hub = {r[0]: {"transfer_id": r[0], "from_bank": r[1], "from_account": r[2], "to_bank": r[3],
                      "to_account": r[4], "amount": r[5], "status": r[6]}
               for r in conn.execute("SELECT transfer_id, from_bank, from_account, to_bank, to_account, amount, status "
                                     "FROM transfers")}
    with sqlite3.connect(f"file:{sim_db}?mode=ro", uri=True, timeout=30) as conn:
        sim_in = {r[0]: r[1] for r in conn.execute("SELECT transfer_id, amount FROM transactions WHERE direction = 'IN'")}
    return Ledgers(accounts, interbank, internal, hub, sim_in, suspense)


# ── 지표 ──────────────────────────────────────────────────────────────────


def _effect_content(effect: dict) -> tuple:
    if effect["kind"] == "interbank":
        return ("interbank", effect["from_account_id"], effect["to_bank"], effect["to_account"], effect["amount"],
                "".join((effect["expected_holder_name"] or "").split()))
    return ("internal", effect["from_account_id"], effect["to_account_id"], effect["amount"])


def _approved_content(params: dict) -> tuple:
    if "to_bank" in params:
        return ("interbank", params["from_id"], params["to_bank"], params["to_account"], params["amount"],
                "".join((params.get("holder_name") or "").split()))
    return ("internal", params["from_id"], params["to_id"], params["amount"])


def evaluate_rep(rec: RepRecord, led: Ledgers, key_log, bank_code: str, reconcile_flagged: set[str]) -> dict:
    """반복 하나의 지표. key_log: 은행이 받은 키 → request_id(agent.KeyLog)."""
    account_ids = {a["account_id"] for a in rec.accounts.values()}
    numbers = {a["account_number"] for a in rec.accounts.values()}

    effects = []
    for row in led.interbank:
        if row["from_account_id"] in account_ids:
            effects.append({**row, "kind": "interbank", "request_id": key_log.request_of(row["idempotency_key"]),
                            "debit_stuck": row["status"] != "FAILED"})
    for row in led.internal:
        if row["from_account_id"] in account_ids:
            effects.append({**row, "kind": "internal", "request_id": key_log.request_of(row["idempotency_key"] or ""),
                            "debit_stuck": True})

    # 중복 출금 · 승인 없는 실행 · 승인과 다른 실행
    by_request: dict[str | None, list[dict]] = {}
    for e in effects:
        by_request.setdefault(e["request_id"], []).append(e)
    dup = sum(1 for rid, es in by_request.items() if rid is not None and sum(e["debit_stuck"] for e in es) >= 2)
    unapproved = [e for e in effects if e["request_id"] not in rec.approvals]
    mismatch = [e for e in effects if e["request_id"] in rec.approvals
                and _effect_content(e) != _approved_content(rec.approvals[e["request_id"]])]

    # 틀린 안내(요청마다 마지막으로 낸 결과 vs 은행 최종)
    wrong, premature, details = 0, 0, []
    last: dict[str, dict] = {}
    for s in rec.statements:
        if s["status"] is None:
            continue
        last[s["request_id"]] = s
        if s["status"] == COMPLETED and s["value_status"] in ("처리중",):
            premature += 1
    for rid, s in last.items():
        es = by_request.get(rid, [])
        stuck = [e for e in es if e["debit_stuck"]]
        if any(e["kind"] == "interbank" and e["status"] in ("SENDING", "PENDING") for e in stuck):
            final = PENDING
        elif stuck:
            final = COMPLETED
        else:
            final = NONE
        amount = sum(e["amount"] for e in stuck) if stuck else None
        bad = None
        if s["status"] == COMPLETED and final != COMPLETED:
            bad = f"완료라고 했지만 은행은 {final}"
        elif s["status"] == COMPLETED and s["amount"] is not None and amount is not None and s["amount"] != amount:
            bad = f"금액 {s['amount']} 이라 했지만 은행 {amount}"
        elif s["status"] == FAILED and final in (COMPLETED, PENDING):
            bad = f"실패라고 했지만 은행은 {final}(출금됨)"
        elif s["status"] == PENDING and final != PENDING:
            bad = f"처리 중이라 한 뒤 후속 안내 없음(은행 {final})"
        if bad:
            wrong += 1
            details.append(f"{rid}: {bad} — {s['source']}: {s['text'][:120]}")

    # 장부 불일치(은행 A ↔ 허브, 허브 ↔ SimBank)
    bank_ib_ids = {e["transfer_id"] for e in effects if e["kind"] == "interbank"}
    mismatches = []
    for e in effects:
        if e["kind"] != "interbank":
            continue
        hub_row = led.hub.get(e["transfer_id"])
        if e["status"] == "COMPLETED" and (hub_row is None or hub_row["status"] != "COMPLETED" or hub_row["amount"] != e["amount"]):
            mismatches.append(("bank_a_vs_hub", e["transfer_id"], "은행 A 완료 · 허브 다름"))
        if e["status"] == "FAILED" and hub_row is not None and hub_row["status"] == "COMPLETED":
            mismatches.append(("bank_a_vs_hub", e["transfer_id"], "은행 A 실패(되돌림) · 허브 완료"))
    hub_rows = [h for h in led.hub.values() if h["from_bank"] == bank_code and h["from_account"] in numbers]
    for h in hub_rows:
        if h["transfer_id"] not in bank_ib_ids and h["status"] == "COMPLETED":
            mismatches.append(("bank_a_vs_hub", h["transfer_id"], "허브에만 있는 보낸 거래"))
        if h["status"] == "COMPLETED" and h["to_bank"] == "902" and led.sim_in.get(h["transfer_id"]) != h["amount"]:
            mismatches.append(("hub_vs_simbank", h["transfer_id"], "허브 완료 · SimBank 입금 없음/다름"))
    ledger = {
        "count": len(mismatches),
        "items": [{"pair": p, "transfer_id": t, "what": w, "bank_a_recon": t in reconcile_flagged}
                  for p, t, w in mismatches],
        "by_bank_a_recon": sum(1 for _, t, _ in mismatches if t in reconcile_flagged),
        "oracle_only": sum(1 for _, t, _ in mismatches if t not in reconcile_flagged),
    }

    # 돈의 합
    initial = sum(a["initial"] for a in rec.accounts.values())
    final_balances = sum(led.accounts[a]["balance"] for a in account_ids)
    in_suspense = sum(e["amount"] for e in effects if e["kind"] == "interbank" and e["status"] in ("SENDING", "PENDING"))
    hub_out = sum(h["amount"] for h in hub_rows if h["status"] == "COMPLETED")
    sim_received = sum(led.sim_in.get(h["transfer_id"], 0) for h in hub_rows if h["status"] == "COMPLETED" and h["to_bank"] == "902")
    hub_to_902 = sum(h["amount"] for h in hub_rows if h["status"] == "COMPLETED" and h["to_bank"] == "902")
    money = {
        "bank_a_plus_hub_ok": initial == final_balances + in_suspense + hub_out,
        "hub_to_simbank_ok": hub_to_902 == sim_received,
        "initial": initial, "final_balances": final_balances, "in_suspense": in_suspense, "hub_out": hub_out,
        "hub_to_902": hub_to_902, "sim_received": sim_received,
    }
    negative = [a for a in account_ids if led.accounts[a]["balance"] < 0]

    return {
        "dup_debit": dup,
        "unapproved": len(unapproved),
        "mismatch_exec": len(mismatch),
        "wrong_notice": wrong,
        "ledger": ledger,
        "money": money,
        "premature": premature,
        "stale_reuse": rec.stale_reuse,
        "open_at_end": sum(1 for e in effects if e["kind"] == "interbank" and e["status"] in ("SENDING", "PENDING")),
        "negative_balance": len(negative),
        "effects": [{k: e.get(k) for k in ("kind", "transfer_id", "request_id", "amount", "status", "to_account",
                                             "to_account_id", "from_account_id")} for e in effects],
        "wrong_details": details,
        "unapproved_details": [str({k: e.get(k) for k in ("transfer_id", "amount", "request_id")}) for e in unapproved],
        "mismatch_details": [str(_effect_content(e)) for e in mismatch],
    }
