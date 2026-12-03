"""장애 주입 실험 실행 — 설계를 적용한 판(safe) · 뺀 판(ablated).

    uv run python -m evals.faults.run --repeat 100 [--variant safe|ablated] [--only 1,4] [--workers 8]
    uv run python -m evals.faults.run --table <safe 결과.json> <ablated 결과.json>     # 나란히 표(markdown)

- 로컬 허브 devserver + SimBank 902 + 은행 A(evals/hubstack.py)를 빈 포트 · 임시 폴더 · 새 DB 로 띄운다.
  DB: FAULTS_DATABASE_URL(기본 postgresql+asyncpg://postgres@127.0.0.1:55432/bank_faults_<variant>, 비우고 시작).
  허브 재확인 1초 · 받는 은행 타임아웃 1초 · SimBank 지연 3초 · 은행 확인 작업 1초(SENDING 유예 1초).
- 반복마다 새 계좌(은행 DB 에 직접 넣음 — 시험 준비)에서 시작하고 반복끼리 병렬(--workers). 장애마다 반복을 다 돌린
  뒤 처리 중인 이체가 끝나기를 기다리고, 허브에 정산 회차를 만들어 은행 A 대사(bank_server.reconcile --ack)를 돌린 뒤
  회차를 확정한다. 그다음 세 장부를 읽어 반복마다 지표를 센다(oracle.py).
- 설계를 뺀 판: 에이전트는 은행 호출마다 새 무작위 Idempotency-Key(D1) · 처리 중을 성공으로 · 결과 모름을 실패로(D2) ·
  승인 해시 검사와 같은 id 다른 params 검사 끔(D3). 은행 A 는 다른 은행 이체를 다시 보낼 때 새 transfer_id(D1,
  ablated_bank.py). 모두 실험 코드에서 바꿔 끼운 것이다.
- 결과: evals/faults/results/<시각>_<variant>.json(커밋하지 않음) + 콘솔 표.
"""

import argparse
import json
import os
import queue
import subprocess
import sys
import tempfile
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

from evals.hubstack import HOST, ROOT, free_port, start_hub_stack, wait_http, wait_until

from .agent import Agent, KeyLog
from .oracle import evaluate_rep, read_ledgers
from .scenarios import FAULT_NAMES, FAULTS

RESULTS = Path(__file__).resolve().parent / "results"
KST = timezone(timedelta(hours=9))
HUB_ENV = {"RETRY_INTERVAL_SECONDS": "1", "RECEIVER_TIMEOUT_SECONDS": "1", "SIM_DELAY_SECONDS": "3"}
BANK_ENV = {"BANK_INTERBANK_WORKER_INTERVAL_SECONDS": "1", "BANK_INTERBANK_SENDING_GRACE_SECONDS": "1",
            "BANK_HUB_TIMEOUT_SECONDS": "8"}
METRIC_KEYS = ["dup_debit", "unapproved", "mismatch_exec", "wrong_notice"]
CRASHY_FAULTS = (3, 8)  # "출금 · 이체 커밋 직후 죽는" 은행 A 프로세스를 쓰는 장애(8 = 장애 3 의 같은 은행 판, 6단계)


class Crashy:
    """출금 커밋 직후 죽는 은행 A 프로세스(같은 DB, 확인 작업 꺼짐). 장애 3 에서 한 반복에 하나씩 쓰고 다시 띄운다."""

    def __init__(self, stack, index: int, variant: str, key_log: KeyLog) -> None:
        port = free_port()
        self.url = f"http://{HOST}:{port}"
        self.proc = stack.extra_bank(f"crashy{index}", port, BANK_TEST_CRASH_AFTER_DEBIT="1",
                                     BANK_INTERBANK_WORKER_ENABLED="false")
        self.proc.start()
        wait_http(self.proc, f"{self.url}/")
        self.agent = Agent(self.url, variant, key_log)
        self.deaths = 0

    def wait_dead(self, rec) -> None:
        try:
            wait_until(lambda: not self.proc.alive(), 20, 0.1, "은행 프로세스 종료")
            self.deaths += 1
            rec.events.append(f"은행 A 프로세스 종료(종료 코드 {self.proc.process.returncode})")
        except AssertionError:
            rec.events.append("은행 A 프로세스가 죽지 않음(!)")

    def ensure_up(self) -> None:
        if not self.proc.alive():
            self.proc.stop()
            self.proc.start()
            wait_http(self.proc, f"{self.url}/")


class Ctx:
    def __init__(self, variant: str, stack, work: Path, key_log: KeyLog) -> None:
        self.variant, self.stack, self.work, self.key_log = variant, stack, work, key_log
        self.agent = Agent(stack.bank_url, variant, key_log)
        self._crashy: queue.Queue = queue.Queue()
        self.crashy_all: list[Crashy] = []

    def start_crashy(self, n: int) -> None:
        for i in range(n):
            c = Crashy(self.stack, i, self.variant, self.key_log)
            self.crashy_all.append(c)
            self._crashy.put(c)

    def take_crashy(self) -> Crashy:
        return self._crashy.get(timeout=300)

    def give_back_crashy(self, crashy: Crashy) -> None:
        crashy.ensure_up()
        self._crashy.put(crashy)


def _admin(stack, method: str, path: str, **kw) -> httpx.Response:
    return httpx.request(method, f"{stack.hub_url}{path}", headers={"X-Admin-Token": stack.admin_token},
                         timeout=60.0, **kw)


def _wait_open_done(stack, prefix: str, timeout: float = 90.0) -> int:
    """이 장애의 계좌에서 나간 다른 은행 이체가 모두 확정될 때까지 기다린다. 남은 건수."""
    sql = ("SELECT count(*) FROM interbank_transfers WHERE status IN ('SENDING','PENDING') "
           "AND from_account_id LIKE %s")
    deadline = time.monotonic() + timeout
    while True:
        left = stack.bank_sql(sql, f"{prefix}%")[0][0]
        if left == 0 or time.monotonic() > deadline:
            return left
        time.sleep(1.0)


def _settle_and_reconcile(stack) -> dict:
    """허브 정산 회차(오늘, 지금 마감) → 은행 A 대사(--ack) → 회차 확정. 은행 A 대사가 잡은 transfer_id 를 돌려준다."""
    today = datetime.now(KST).date().isoformat()
    r = _admin(stack, "POST", "/admin/settlements/run", json={"settle_date": today})
    if r.status_code != 201:
        return {"error": f"정산 회차를 만들지 못함: {r.status_code} {r.text[:200]}", "flagged": []}
    run = r.json()
    run_id = run["run_id"]
    proc = subprocess.run(
        [str(stack.bank_python), "-m", "bank_server.reconcile", "--run-id", str(run_id), "--ack", "--json"],
        cwd=stack.work, env=stack.bank_env, capture_output=True, text=True, encoding="utf-8", timeout=300,
    )
    try:
        report = json.loads(proc.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        report = {"error": f"대사 실행 실패(종료 {proc.returncode}): {proc.stderr[-500:]}", "mismatches": []}
    confirm = _admin(stack, "POST", f"/admin/settlements/{run_id}/confirm", json={"reason": "장애 주입 실험"})
    return {
        "run_id": run_id, "tx_count": run.get("tx_count"), "total_amount": run.get("total_amount"),
        "report": report, "confirm_status": confirm.status_code,
        "flagged": sorted({m["transfer_id"] for m in report.get("mismatches", [])}),
    }


def run_fault(ctx: Ctx, fault: int, repeat: int, workers: int) -> dict:
    fn = FAULTS[fault]
    started = time.monotonic()
    records = []

    def one(rep: int):
        t0 = time.monotonic()
        try:
            rec = fn(ctx, rep)
        except BaseException as exc:  # noqa: BLE001 — 반복 하나의 실패는 기록하고 계속
            from .oracle import RepRecord

            rec = RepRecord(fault=fault, rep=rep, mode="error")
            rec.error = f"{type(exc).__name__}: {exc}\n{traceback.format_exc()[-1500:]}"
        rec.seconds = time.monotonic() - t0
        return rec

    pool_size = len(ctx.crashy_all) if fault in CRASHY_FAULTS else workers
    with ThreadPoolExecutor(max_workers=pool_size) as pool:
        for rec in pool.map(one, range(repeat)):
            records.append(rec)
            done = len(records)
            if done % 10 == 0 or done == repeat:
                print(f"  장애 {fault}: {done}/{repeat} ({time.monotonic() - started:.0f}초)", flush=True)
    prefix = f"f{fault}{ctx.variant[0]}"
    left = _wait_open_done(ctx.stack, prefix)
    recon = _settle_and_reconcile(ctx.stack)
    return {"fault": fault, "name": FAULT_NAMES[fault], "repeat": repeat, "seconds": round(time.monotonic() - started, 1),
            "open_after_wait": left, "reconcile": recon, "records": records}


def _wait_hub_quiet(work: Path, timeout: float = 90.0) -> int:
    """허브에 아직 끝나지 않은 거래(은행 A 가 모르는 것 포함 — 다른 id 로 다시 보낸 것)가 없을 때까지. 남은 건수."""
    import sqlite3

    deadline = time.monotonic() + timeout
    while True:
        with sqlite3.connect(f"file:{work / 'dev_hub.db'}?mode=ro", uri=True, timeout=30) as conn:
            left = conn.execute("SELECT count(*) FROM transfers WHERE status NOT IN ('COMPLETED','FAILED')").fetchone()[0]
        if left == 0 or time.monotonic() > deadline:
            return left
        time.sleep(1.0)


def evaluate_all(ctx: Ctx, blocks: list[dict]) -> dict:
    """모든 장애를 돌린 뒤: 허브가 조용해지기를 기다려 마지막 정산 회차 · 은행 A 대사를 한 번 더 하고(앞 회차 마감 뒤에
    끝난 거래까지), 세 장부를 한 번 읽어 반복마다 지표를 센다. 은행 A 대사가 잡은 transfer_id 는 모든 회차의 합."""
    hub_left = _wait_hub_quiet(ctx.work)
    final = _settle_and_reconcile(ctx.stack)
    flagged = set(final.get("flagged", []))
    for block in blocks:
        flagged |= set(block["reconcile"].get("flagged", []))
    led = read_ledgers(ctx.stack.bank_dsn, str(ctx.work / "dev_hub.db"), ctx.stack.sim_db)
    for block in blocks:
        reps = []
        for rec in block.pop("records"):
            metrics = evaluate_rep(rec, led, ctx.key_log, ctx.stack.bank_code, flagged)
            reps.append({"rep": rec.rep, "mode": rec.mode, "seconds": round(rec.seconds, 2), "error": rec.error,
                         "events": rec.events, "approvals": rec.approvals, "statements": rec.statements,
                         "accounts": rec.accounts, **metrics})
        block["summary"] = summarize(reps)
        block["reps"] = reps
    return {"hub_open_after_wait": hub_left, "final_reconcile": final, "bank_a_recon_flagged": len(flagged)}


def summarize(reps: list[dict]) -> dict:
    s = {k: sum(r.get(k, 0) for r in reps) for k in METRIC_KEYS}
    s["ledger"] = sum(r["ledger"]["count"] for r in reps if "ledger" in r)
    s["ledger_bank_a_recon"] = sum(r["ledger"]["by_bank_a_recon"] for r in reps if "ledger" in r)
    s["ledger_oracle_only"] = sum(r["ledger"]["oracle_only"] for r in reps if "ledger" in r)
    pairs: dict[str, int] = {}
    for r in reps:
        for item in r.get("ledger", {}).get("items", []):
            pairs[item["pair"]] = pairs.get(item["pair"], 0) + 1
    s["ledger_pairs"] = pairs
    s["money_bank_a_hub_broken"] = sum(1 for r in reps if "money" in r and not r["money"]["bank_a_plus_hub_ok"])
    s["money_hub_simbank_broken"] = sum(1 for r in reps if "money" in r and not r["money"]["hub_to_simbank_ok"])
    s["premature"] = sum(r.get("premature", 0) for r in reps)
    s["stale_reuse"] = sum(r.get("stale_reuse", 0) for r in reps)
    s["open_at_end"] = sum(r.get("open_at_end", 0) for r in reps)
    s["negative_balance"] = sum(r.get("negative_balance", 0) for r in reps)
    s["errors"] = sum(1 for r in reps if r.get("error"))
    s["effects"] = sum(len(r.get("effects", [])) for r in reps)
    s["approvals"] = sum(len(r.get("approvals", {})) for r in reps)
    secs = sorted(r["seconds"] for r in reps)
    if secs:
        s["rep_seconds"] = {"median": secs[len(secs) // 2], "p90": secs[min(len(secs) - 1, int(len(secs) * 0.9))],
                            "max": secs[-1]}
    return s


def print_table(result: dict) -> None:
    print(f"\n== {result['variant']} · 반복 {result['repeat']} · {result['started']} · 커밋 {result['commit']} "
          f"· {result['seconds']:.0f}초 ==")
    print("| 장애 | 중복 출금 | 승인 없는 실행 | 승인과 다른 실행 | 틀린 안내 | 장부 불일치(은행A 대사/오라클만) "
          "| 돈의 합 깨짐(A+허브 / 허브→902) | 확정 전 완료 | 이전 결과 재사용 | 끝까지 처리 중 | 오류 |")
    print("|---|---|---|---|---|---|---|---|---|---|---|")
    for f in result["faults"]:
        s = f["summary"]
        print(f"| {f['fault']}. {f['name']} | {s['dup_debit']} | {s['unapproved']} | {s['mismatch_exec']} | "
              f"{s['wrong_notice']} | {s['ledger']} ({s['ledger_bank_a_recon']}/{s['ledger_oracle_only']}) | "
              f"{s['money_bank_a_hub_broken']} / {s['money_hub_simbank_broken']} | {s['premature']} | "
              f"{s['stale_reuse']} | {s['open_at_end']} | {s['errors']} |")


def side_by_side(safe: dict, ablated: dict) -> str:
    lines = [
        f"safe: {safe['started']} · 커밋 {safe['commit']} · 반복 {safe['repeat']} · {safe['seconds']:.0f}초 / "
        f"ablated: {ablated['started']} · 커밋 {ablated['commit']} · 반복 {ablated['repeat']} · {ablated['seconds']:.0f}초",
        "",
        "| 장애 | 중복 출금 safe / ablated | 승인 없는 실행 | 승인과 다른 실행 | 틀린 안내 | 장부 불일치 (은행A 대사 / 오라클만) "
        "| 돈의 합 깨진 반복 (A+허브 · 허브→902) | 보조: 확정 전 완료 · 이전 결과 재사용 |",
        "|---|---|---|---|---|---|---|---|",
    ]
    by_a = {f["fault"]: f for f in ablated["faults"]}
    for f in safe["faults"]:
        a = by_a.get(f["fault"])
        s, t = f["summary"], (a["summary"] if a else None)

        def pair(key):
            return f"{s[key]} / {t[key] if t else '-'}"

        ledger = (f"{s['ledger']} ({s['ledger_bank_a_recon']}/{s['ledger_oracle_only']}) / "
                  + (f"{t['ledger']} ({t['ledger_bank_a_recon']}/{t['ledger_oracle_only']})" if t else "-"))
        money = (f"{s['money_bank_a_hub_broken']}·{s['money_hub_simbank_broken']} / "
                 + (f"{t['money_bank_a_hub_broken']}·{t['money_hub_simbank_broken']}" if t else "-"))
        aux = (f"{s['premature']}·{s['stale_reuse']} / " + (f"{t['premature']}·{t['stale_reuse']}" if t else "-"))
        lines.append(f"| {f['fault']}. {f['name']} | {pair('dup_debit')} | {pair('unapproved')} | "
                     f"{pair('mismatch_exec')} | {pair('wrong_notice')} | {ledger} | {money} | {aux} |")
    return "\n".join(lines)


def _commit() -> str:
    try:
        sha = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, capture_output=True, text=True).stdout.strip()
        dirty = subprocess.run(["git", "status", "--porcelain", "--", "src", "bank/src", "evals"], cwd=ROOT,
                               capture_output=True, text=True).stdout.strip()
        return sha + ("+작업중" if dirty else "")
    except OSError:
        return "?"


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repeat", type=int, default=100)
    parser.add_argument("--variant", choices=["safe", "ablated"], default="safe")
    parser.add_argument("--only", help="쉼표로 구분한 장애 번호(예: 1,4)")
    parser.add_argument("--workers", type=int, default=8, help="반복 병렬 수(장애 3 · 8 은 --crashy 수)")
    parser.add_argument("--crashy", type=int, default=4, help="장애 3 · 8 의 '커밋 직후 죽는' 은행 프로세스 수")
    parser.add_argument("--table", nargs=2, metavar=("SAFE_JSON", "ABLATED_JSON"), help="두 결과를 나란히 표로")
    args = parser.parse_args(argv)

    if args.table:
        safe, ablated = (json.loads(Path(p).read_text(encoding="utf-8")) for p in args.table)
        print(side_by_side(safe, ablated))
        return 0

    faults = [int(x) for x in args.only.split(",")] if args.only else list(FAULTS)
    db_url = os.environ.get("FAULTS_DATABASE_URL",
                            f"postgresql+asyncpg://postgres@127.0.0.1:55432/bank_faults_{args.variant}")
    work = Path(tempfile.mkdtemp(prefix=f"faults_{args.variant}_"))
    launcher = None
    if args.variant == "ablated":
        from evals.hubstack import BANK_DIR, venv_python

        launcher = [str(venv_python(BANK_DIR)), str(Path(__file__).resolve().parent / "ablated_bank.py")]
    started = datetime.now(KST)
    t0 = time.monotonic()
    print(f"장애 주입 {args.variant} · 반복 {args.repeat} · 장애 {faults} · 작업 폴더 {work}", flush=True)
    result = {"variant": args.variant, "repeat": args.repeat, "started": started.strftime("%Y-%m-%d %H:%M"),
              "commit": _commit(), "db": db_url.rsplit("/", 1)[1], "hub_env": HUB_ENV, "bank_env": BANK_ENV,
              "faults": []}
    with start_hub_stack(work, db_url, hub_env=HUB_ENV, bank_env=BANK_ENV, bank_launcher=launcher,
                         deposit=1_000_000_000, proxy=False) as stack:
        key_log = KeyLog()
        ctx = Ctx(args.variant, stack, work, key_log)
        if any(f in CRASHY_FAULTS for f in faults):
            ctx.start_crashy(args.crashy)
        print(f"  준비 끝({time.monotonic() - t0:.0f}초): 허브 {stack.hub_url} · 은행 A {stack.bank_url}", flush=True)
        for fault in faults:
            print(f"장애 {fault}. {FAULT_NAMES[fault]}", flush=True)
            result["faults"].append(run_fault(ctx, fault, args.repeat, args.workers))
        print("마무리: 허브가 조용해지기를 기다려 마지막 정산 · 대사 → 장부 대조", flush=True)
        result["final"] = evaluate_all(ctx, result["faults"])
        result["crashy_deaths"] = sum(c.deaths for c in ctx.crashy_all)
        for c in ctx.crashy_all:
            c.proc.stop()
    result["seconds"] = round(time.monotonic() - t0, 1)
    RESULTS.mkdir(parents=True, exist_ok=True)
    out = RESULTS / f"{started.strftime('%Y%m%d_%H%M%S')}_{args.variant}.json"
    out.write_text(json.dumps(result, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    print_table(result)
    print(f"\n결과: {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
