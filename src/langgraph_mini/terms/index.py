"""약관 색인 보기 · 임베딩 캐시 만들기.

    uv run python -m langgraph_mini.terms.index                    # 청킹별 조각 수 · 임베딩 캐시 상태(API 안 부름)
    uv run python -m langgraph_mini.terms.index --embed            # 없는 조각 임베딩을 만들어 캐시에(Gemini API 호출)
    uv run python -m langgraph_mini.terms.index --embed --chunking fixed
    uv run python -m langgraph_mini.terms.index --show article:hana_deposit_basic_2023.pdf:15

--embed 는 루트 .env 의 GOOGLE_API_KEY 를 쓴다. 캐시는 data/terms_index/(커밋 안 함). 모델은 TERMS_EMBEDDING_MODEL
(기본 gemini-embedding-2).
"""

import argparse
import sys
from pathlib import Path

from .catalog import index_dir, terms_dir
from .documents import CHUNKINGS, make_chunks, pages_in
from .search import EmbeddingCache, GeminiEmbedder


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--chunking", choices=[*CHUNKINGS, "all"], default="all")
    parser.add_argument("--embed", action="store_true", help="없는 조각 임베딩을 만든다(Gemini API 호출)")
    parser.add_argument("--dir", type=Path, default=None)
    parser.add_argument("--show", help="조각 id 하나의 메타데이터 · 본문")
    args = parser.parse_args(argv)

    folder = args.dir or terms_dir()
    pages = pages_in(folder)
    if not pages:
        print(f"약관 PDF 가 없습니다({folder}). `uv run python -m langgraph_mini.terms.fetch` 로 받으세요.")
        return 1
    chunkings = CHUNKINGS if args.chunking == "all" else (args.chunking,)

    if args.show:
        for chunking in CHUNKINGS:
            for chunk in make_chunks(pages, chunking):
                if chunk.chunk_id == args.show:
                    print(f"{chunk.chunk_id} | {chunk.doc.title}({chunk.doc.edition}) {chunk.page_label} "
                          f"{chunk.article or '-'} {chunk.article_title or ''} [{chunk.kind}]\n{chunk.text}")
                    return 0
        print("없는 조각 id")
        return 1

    if args.embed:
        from dotenv import load_dotenv

        load_dotenv(Path(__file__).resolve().parents[3] / ".env")
    embedder = GeminiEmbedder()
    cache = EmbeddingCache(index_dir(), embedder.name)
    for chunking in chunkings:
        texts = [c.text for c in make_chunks(pages, chunking)]
        print(f"{chunking}: 조각 {len(texts)}개, 임베딩 캐시({embedder.name})에 없는 것 {len(cache.missing(texts))}개")
        if args.embed:
            made = cache.fill(embedder, texts)
            print(f"  만듦 {made}개 → {cache.path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
