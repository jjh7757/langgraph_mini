"""약관 PDF 받기 · 확인.

    uv run python -m langgraph_mini.terms.fetch            # 없는 파일만 받고 모두 sha256 확인
    uv run python -m langgraph_mini.terms.fetch --check    # 받지 않고 확인만
    uv run python -m langgraph_mini.terms.fetch --dir data/terms

받는 곳은 catalog.TERMS_DOCS 의 하나은행 공식 사이트 주소. sha256 이 다르면(판이 바뀜 등) 그 파일을 지우지 않고
오류로 알린다 — 새 판을 쓰려면 목록의 sha256 · 판 날짜를 고치고 검색 평가를 다시 돌린다.
"""

import argparse
import hashlib
import sys
from pathlib import Path

from .catalog import TERMS_DOCS, TermsDoc, terms_dir


def sha256_of(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def check(folder: Path) -> list[tuple[TermsDoc, str]]:
    """(문서, 상태) 목록. 상태: ok · missing · mismatch:<실제 sha256>."""
    out = []
    for doc in TERMS_DOCS:
        path = folder / doc.file
        if not path.exists():
            out.append((doc, "missing"))
            continue
        actual = sha256_of(path)
        out.append((doc, "ok" if actual == doc.sha256 else f"mismatch:{actual}"))
    return out


def fetch_missing(folder: Path, *, timeout: float = 60.0) -> list[str]:
    import httpx

    folder.mkdir(parents=True, exist_ok=True)
    fetched = []
    with httpx.Client(timeout=timeout, follow_redirects=True, headers={"User-Agent": "langgraph-mini-terms-fetch"}) as http:
        for doc in TERMS_DOCS:
            path = folder / doc.file
            if path.exists():
                continue
            reply = http.get(doc.url)
            reply.raise_for_status()
            path.write_bytes(reply.content)
            fetched.append(doc.file)
    return fetched


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dir", type=Path, default=None, help="PDF 폴더(기본 TERMS_DIR 또는 data/terms)")
    parser.add_argument("--check", action="store_true", help="받지 않고 sha256 만 확인")
    args = parser.parse_args(argv)
    folder = args.dir or terms_dir()
    if not args.check:
        for name in fetch_missing(folder):
            print(f"받음: {name}")
    bad = 0
    for doc, status in check(folder):
        print(f"{status.split(':')[0]:>8}  {doc.file}  {doc.bank} {doc.title}({doc.edition})")
        bad += status != "ok"
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
