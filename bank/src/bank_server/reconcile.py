"""허브 대사(SPEC 10.4 · 10.5 · 10.7): 허브의 정산 회차 대사 파일과 은행 A 장부를 transfer_id · 금액으로 맞춰 본다.

    uv run python -m bank_server.reconcile --run-id 12 [--ack] [--json]
    uv run python -m bank_server.reconcile --latest [--ack] [--json]

허브가 준 대사 파일(GET /v1/settlements/{run_id}, 이 은행 몫만)의 거래와, 이 은행의 `interbank_transfers`(보낸 것) ·
`interbank_received`(받은 것)를 비교한다. 어긋남 종류:

  HUB_ONLY_SENT       허브는 "은행 A 가 보냄 · 완료"라는데 은행 A 에 그 transfer_id 가 없다(다른 id 로 다시 보낸 것 등)
  NOT_COMPLETED_HERE  허브는 완료인데 은행 A 는 실패(되돌림) · 처리 중
  AMOUNT_MISMATCH     금액이 다름
  HUB_ONLY_RECEIVED   허브는 "은행 A 가 받음"이라는데 은행 A 입금 기록이 없다
  BANK_ONLY_SENT      은행 A 는 이 회차 마감 전에 완료했는데 허브의 어느 회차에도 없다
  BANK_ONLY_RECEIVED  은행 A 는 마감 1분 전까지 입금했는데 허브의 어느 회차에도 없다

은행 A 혼자서는 "허브 ↔ 받는 은행" 어긋남(예: 받는 은행이 입금하지 않고 완료라고 답함 — 허브 기록 · 은행 A 기록은
서로 맞다)은 잡을 수 없다. 그것은 받는 은행 자신의 대사가 잡는다.

--ack: 어긋남이 없으면 POST /v1/settlements/{run_id}/ack, 있으면 /dispute {transfer_ids, message}(DRAFT 일 때만).
허브 주소 · 키 · 서명은 다른 은행 이체와 같은 설정(BANK_HUB_URL · BANK_HUB_API_KEY · BANK_SIGNING_KEY ·
BANK_HUB_PUBLIC_KEY)을 쓴다. 응답 서명이 틀리면 결과를 믿지 않고 끝낸다(종료 코드 2).
"""

import argparse
import asyncio
import json
import sys
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from bank_server.core.database import SessionLocal, engine
from bank_server.domains.interbank.hub_client import HubReply, hub
from bank_server.domains.interbank.models import InterbankReceived, InterbankStatus, InterbankTransfer

RECEIVED_MARGIN = timedelta(seconds=60)  # 입금 기록 시각(은행) < 허브 완료 시각 — 마감 근처는 다음 회차로 볼 수 있음


class HubReplyError(Exception):
    pass


@dataclass
class Mismatch:
    kind: str
    transfer_id: str
    hub_amount: int | None = None
    bank_amount: int | None = None
    detail: str = ""


@dataclass
class ReconReport:
    run_id: int
    run_status: str
    cutoff_at: str
    hub_transfers: int
    matched: int
    mismatches: list[Mismatch] = field(default_factory=list)
    sent_result: str | None = None  # ACK · DISPUTE · None(안 보냄)

    @property
    def ok(self) -> bool:
        return not self.mismatches


def _parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


async def _hub_get(path: str) -> dict | list:
    reply: HubReply = await hub.call("GET", path)
    if reply.status is None:
        raise HubReplyError(f"허브에 연결하지 못했습니다({reply.error}).")
    if not reply.verified:
        raise HubReplyError("허브 응답 서명이 맞지 않아 대사 파일을 믿을 수 없습니다.")
    if reply.status != 200:
        raise HubReplyError(f"허브 {path}: HTTP {reply.status} {reply.body.get('error') or ''}".strip())
    return reply.body


async def _hub_get_list(path: str) -> list:
    """목록 응답(GET /v1/settlements → {"settlements": [...]})."""
    body = await _hub_get(path)
    return body.get("settlements", []) if isinstance(body, dict) else []


async def reconcile(run_id: int, *, send_result: bool = False) -> ReconReport:
    detail = await _hub_get(f"/v1/settlements/{run_id}")
    cutoff = _parse_time(detail["cutoff_at"])
    hub_rows = {t["transfer_id"]: t for t in detail.get("transfers", [])}

    # 이 회차 밖(다른 회차)에 들어간 거래 — BANK_ONLY_* 판정에서 뺀다
    elsewhere: set[str] = set()
    for run in await _hub_get_list("/v1/settlements"):
        if run["run_id"] == run_id or run.get("status") == "CANCELLED":
            continue
        other = await _hub_get(f"/v1/settlements/{run['run_id']}")
        elsewhere.update(t["transfer_id"] for t in other.get("transfers", []))

    async with SessionLocal() as db:
        sent = {t.transfer_id: t for t in (await db.scalars(select(InterbankTransfer))).all()}
        received = {r.transfer_id: r for r in (await db.scalars(select(InterbankReceived))).all()}

    report = ReconReport(run_id=run_id, run_status=detail["status"], cutoff_at=detail["cutoff_at"],
                         hub_transfers=len(hub_rows), matched=0)
    if detail["status"] == "CANCELLED":
        return report
    for tid, row in hub_rows.items():
        amount = row["amount"]
        if row["direction"] == "SENT":
            mine = sent.get(tid)
            if mine is None:
                report.mismatches.append(Mismatch("HUB_ONLY_SENT", tid, amount, None, "은행 A 에 없는 transfer_id"))
            elif mine.amount != amount:
                report.mismatches.append(Mismatch("AMOUNT_MISMATCH", tid, amount, mine.amount))
            elif mine.status != InterbankStatus.COMPLETED.name:
                report.mismatches.append(Mismatch("NOT_COMPLETED_HERE", tid, amount, mine.amount, f"은행 A {mine.status}"))
            else:
                report.matched += 1
        else:
            mine_r = received.get(tid)
            if mine_r is None:
                report.mismatches.append(Mismatch("HUB_ONLY_RECEIVED", tid, amount, None, "은행 A 입금 기록 없음"))
            elif mine_r.amount != amount:
                report.mismatches.append(Mismatch("AMOUNT_MISMATCH", tid, amount, mine_r.amount))
            else:
                report.matched += 1

    known = set(hub_rows) | elsewhere
    for tid, t in sent.items():
        finished = _aware(t.finished_at)
        if t.status == InterbankStatus.COMPLETED.name and finished is not None and finished < cutoff and tid not in known:
            report.mismatches.append(Mismatch("BANK_ONLY_SENT", tid, None, t.amount, "허브 정산 회차에 없음"))
    for tid, r in received.items():
        at = _aware(r.received_at)
        if at is not None and at < cutoff - RECEIVED_MARGIN and tid not in known:
            report.mismatches.append(Mismatch("BANK_ONLY_RECEIVED", tid, None, r.amount, "허브 정산 회차에 없음"))

    if send_result and detail["status"] == "DRAFT":
        if report.ok:
            reply = await hub.call("POST", f"/v1/settlements/{run_id}/ack", {})
            report.sent_result = "ACK" if reply.trusted and reply.status == 200 else f"ACK 실패 {reply.status}"
        else:
            ids = sorted({m.transfer_id for m in report.mismatches})
            reply = await hub.call("POST", f"/v1/settlements/{run_id}/dispute",
                                   {"transfer_ids": ids, "message": f"은행 A 대사 불일치 {len(ids)}건"})
            report.sent_result = "DISPUTE" if reply.trusted and reply.status == 200 else f"DISPUTE 실패 {reply.status}"
    return report


async def _latest_run_id() -> int:
    runs = await _hub_get_list("/v1/settlements")
    if not runs:
        raise HubReplyError("허브에 정산 회차가 없습니다.")
    return max(run["run_id"] for run in runs)


async def _main(args) -> int:
    try:
        run_id = args.run_id if args.run_id is not None else await _latest_run_id()
        report = await reconcile(run_id, send_result=args.ack)
    except HubReplyError as exc:
        print(f"대사 실패: {exc}", file=sys.stderr)
        return 2
    finally:
        await engine.dispose()
    if args.json:
        print(json.dumps({**asdict(report), "ok": report.ok}, ensure_ascii=False))
    else:
        print(f"정산 회차 {report.run_id}({report.run_status}, 마감 {report.cutoff_at}): 허브 거래 {report.hub_transfers}건, "
              f"맞음 {report.matched}건, 어긋남 {len(report.mismatches)}건" + (f", 보냄 {report.sent_result}" if report.sent_result else ""))
        for m in report.mismatches:
            print(f"  {m.kind} {m.transfer_id} 허브 {m.hub_amount} · 은행 A {m.bank_amount} {m.detail}")
    return 0 if report.ok else 1


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--run-id", type=int)
    group.add_argument("--latest", action="store_true")
    parser.add_argument("--ack", action="store_true", help="결과를 허브에 보냄(맞으면 ack, 어긋나면 dispute)")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    return asyncio.run(_main(args))


if __name__ == "__main__":
    sys.exit(main())
