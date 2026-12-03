"""약관 검색 평가 — 전략 × 청킹별 recall@3 · recall@5 · MRR(LLM 없음).

    uv run python -m evals.terms.run                       # bm25 × (fixed · article). 임베딩 칸은 비움
    uv run python -m evals.terms.run --embedder gemini     # + similarity · hybrid(임베딩 캐시 필요 — 먼저
                                                           #   uv run python -m langgraph_mini.terms.index --embed)
    uv run python -m evals.terms.run --detail              # 질문별 첫 맞힘 순위

질문 · 정답 근거: evals/terms/questions.json(청킹 · 검색을 만들기 전에 커밋 b42fa98).
맞힘: 검색된 조각의 문서가 정답 근거의 문서와 같고, 조각 글자(공백 모두 지움)가 근거 인용(공백 지움)을 포함.
근거가 여럿이면 하나라도 맞히면 그 질문을 맞힘. 답이 없는 질문(answerable=false)은 지표에서 뺀다.
recall@k = 위 k 개 안에 맞힌 조각이 있는 질문 수 / 답할 수 있는 질문 수. MRR = 첫 맞힘 순위의 역수 평균(위 FETCH 개까지, 없으면 0).
결과 JSON 은 evals/terms/results/(커밋 안 함), 표는 평가/metrics.md 로 옮긴다.
"""

import argparse
import json
import re
import sys
import time
from datetime import datetime
from pathlib import Path

from langgraph_mini.terms.documents import CHUNKINGS
from langgraph_mini.terms.search import STRATEGIES, GeminiEmbedder, HashingEmbedder, build_index

HERE = Path(__file__).resolve().parent
QUESTIONS = HERE / "questions.json"
FETCH = 10


def norm(text: str) -> str:
    return re.sub(r"\s+", "", text or "")


def load_questions(path: Path = QUESTIONS) -> list[dict]:
    return json.loads(path.read_text(encoding="utf-8"))["questions"]


def is_relevant(chunk, gold: list[dict]) -> bool:
    body = norm(chunk.text)
    return any(chunk.doc.file == g["doc"] and norm(g["quote"]) in body for g in gold)


def first_hit_rank(hits, gold: list[dict]) -> int | None:
    for hit in hits:
        if is_relevant(hit.chunk, gold):
            return hit.rank
    return None


def score(index, strategy: str, questions: list[dict]) -> dict:
    answerable = [q for q in questions if q["answerable"]]
    ranks: dict[str, int | None] = {}
    started = time.perf_counter()
    for q in answerable:
        ranks[q["id"]] = first_hit_rank(index.search(q["question"], strategy, FETCH), q["gold"])
    elapsed = time.perf_counter() - started
    n = len(answerable)
    return {
        "n": n,
        "recall@3": sum(1 for r in ranks.values() if r and r <= 3),
        "recall@5": sum(1 for r in ranks.values() if r and r <= 5),
        "mrr": round(sum(1 / r for r in ranks.values() if r) / n, 3) if n else 0.0,
        "ranks": ranks,
        "seconds_per_query": round(elapsed / max(n, 1), 4),
    }


def run(embedder_name: str | None, folder: Path | None = None) -> list[dict]:
    questions = load_questions()
    embedder = None
    if embedder_name == "gemini":
        embedder = GeminiEmbedder()
    elif embedder_name == "fake":
        embedder = HashingEmbedder()
    rows = []
    for chunking in CHUNKINGS:
        index = build_index(chunking, folder=folder, embedder=embedder, require_embeddings=embedder is not None)
        for strategy in STRATEGIES:
            row = {"chunking": chunking, "strategy": strategy, "chunks": len(index.chunks)}
            if strategy != "bm25" and not index.has_embeddings:
                row["skipped"] = "임베딩 없음 — --embedder gemini 로(사용자가 돌림)"
            else:
                row.update(score(index, strategy, questions))
                row["embedder"] = None if strategy == "bm25" else embedder.name
            rows.append(row)
    return rows


def table(rows: list[dict]) -> str:
    lines = ["| 청킹 | 전략 | 조각 수 | recall@3 | recall@5 | MRR | 임베딩 |", "|---|---|---|---|---|---|---|"]
    for r in rows:
        if "skipped" in r:
            lines.append(f"| {r['chunking']} | {r['strategy']} | {r['chunks']} | | | | (비움 — 임베딩 필요) |")
        else:
            n = r["n"]
            lines.append(
                f"| {r['chunking']} | {r['strategy']} | {r['chunks']} | {r['recall@3']}/{n} | {r['recall@5']}/{n} | "
                f"{r['mrr']} | {r.get('embedder') or '-'} |"
            )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--embedder", choices=["gemini", "fake"], help="similarity · hybrid 도 잼(gemini 는 캐시 필요)")
    parser.add_argument("--dir", type=Path, default=None, help="PDF 폴더(기본 TERMS_DIR 또는 data/terms)")
    parser.add_argument("--detail", action="store_true", help="질문별 첫 맞힘 순위")
    args = parser.parse_args(argv)
    if args.embedder == "gemini":
        from dotenv import load_dotenv

        load_dotenv(HERE.parents[1] / ".env")

    rows = run(args.embedder, args.dir)
    print(table(rows))
    if args.detail:
        questions = {q["id"]: q for q in load_questions()}
        for r in rows:
            if "ranks" in r:
                print(f"\n[{r['chunking']} · {r['strategy']}]")
                for qid, rank in r["ranks"].items():
                    print(f"  {qid} {rank or '-':>2}  {questions[qid]['question']}")
    out = HERE / "results"
    out.mkdir(exist_ok=True)
    path = out / f"{datetime.now():%Y%m%d_%H%M%S}_{args.embedder or 'bm25'}.json"
    path.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n결과: {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
