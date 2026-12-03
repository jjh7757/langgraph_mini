"""약관 PDF 읽기 → 조각(chunk) 나누기.

청킹 두 가지(검색 평가 `evals/terms` 에서 나란히 비교):

- fixed   rag-web(`rag.py`)과 같은 기준선 — 쪽마다 RecursiveCharacterTextSplitter(500/50, 구분자 "\\n\\n" "\\n" " ").
          조항 칸은 그 조각이 시작하는 곳에서 효력이 있는 조항(바로 앞 조 제목)을 적는다.
- article 약관 짜임을 따른 조각 — "제N조(제목)" 머리줄부터 다음 머리줄 전까지가 한 조각(쪽을 넘어도 이어 붙임).
          너무 길면(ARTICLE_MAX 넘음) ①②… 항 경계로 나누고 나눈 조각마다 조 머리줄을 앞에 붙인다.
          첫 조 앞의 머리말은 따로 한 조각, 목차(“목 차” 줄부터 그 쪽 끝)는 한 조각으로 묶는다.
          조항이 없는 문서(상품설명서 — 표)는 "표 묶음": 표의 칸 이름 줄 + 그 칸의 ■ 항목 줄들을 한 단위로
          보고, 단위를 TABLE_MAX 글자까지 쪽 안에서 이어 담는다.

조각 메타데이터: 문서 파일 · 문서 이름 · 판 · 은행 · 쪽(시작 쪽, 걸친 쪽들) · 조항(있으면) · 조각 id.
"""

import re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from .catalog import DOCS_BY_FILE, TermsDoc

CHUNKINGS = ("fixed", "article")
FIXED_SIZE, FIXED_OVERLAP = 500, 50  # rag-web 기본값
FIXED_SEPARATORS = ["\n\n", "\n", " "]
ARTICLE_MAX = 1200
TABLE_MAX = 600

# 조 머리줄: "제1조 적용범위" · "제2조(용어의 정의)" · "제 8 조 (자금이체한도)" · "제9조의2 휴면예금 및 출연".
# 본문 속 "제14조 ①항 2호의 사유로 …" 처럼 이어지는 문장은 머리줄이 아니다(제목 자리가 괄호 · 짧은 한글 낱말).
_HEADING = re.compile(
    r"^\s*제\s*(\d+)\s*조(?:\s*의\s*(\d+))?\s*(?:\(([^()]{1,30})\)|([가-힣][가-힣ㆍ·,\s]{0,29}))?\s*$"
)
_ITEM = re.compile(r"^\s*[①②③④⑤⑥⑦⑧⑨⑩⑪⑫⑬⑭⑮]")
_ADDENDA = re.compile(r"^\s*[<〈(\[]?\s*부\s*칙\s*[>〉)\]]?\s*$")
_TOC = re.compile(r"^\s*목\s*차\s*$")


class _Scanner:
    """줄을 차례로 보며 조 머리줄을 가려낸다. 목차(“목 차” 줄부터 그 쪽 끝까지)의 머리줄은 조가 아니고,
    부칙 줄 뒤의 조는 '부칙 제N조'로 적는다."""

    def __init__(self) -> None:
        self.in_addenda = False
        self.toc_page: int | None = None

    def heading(self, page: int, line: str) -> "_Heading | None":
        if self.toc_page is not None and page != self.toc_page:
            self.toc_page = None
        if _TOC.match(line):
            self.toc_page = page
            return None
        if _ADDENDA.match(line):
            self.in_addenda = True
            return None
        if self.toc_page is not None:
            return None
        found = parse_heading(line)
        if found and self.in_addenda:
            found = _Heading("부칙 " + found.article, found.title)
        return found

    def in_toc(self, page: int) -> bool:
        return self.toc_page == page


@dataclass(frozen=True)
class Page:
    doc: TermsDoc
    number: int  # 1부터
    text: str


@dataclass(frozen=True)
class Chunk:
    chunk_id: str
    doc: TermsDoc
    text: str
    pages: tuple[int, ...]
    article: str | None = None
    article_title: str | None = None
    kind: str = "text"  # text · article · preamble · toc · table

    @property
    def page(self) -> int:
        return self.pages[0]

    @property
    def page_label(self) -> str:
        return f"{self.pages[0]}쪽" if len(self.pages) == 1 else f"{self.pages[0]}~{self.pages[-1]}쪽"


@dataclass
class _Heading:
    article: str
    title: str | None


def parse_heading(line: str) -> _Heading | None:
    m = _HEADING.match(line)
    if not m:
        return None
    number, sub, paren, plain = m.groups()
    title = (paren or plain or "").strip() or None
    if plain and plain.strip().endswith(("다", "다.")):
        return None  # 문장
    article = f"제{number}조" + (f"의{sub}" if sub else "")
    return _Heading(article, title)


def load_pages(folder: Path) -> list[Page]:
    """catalog 에 있는 문서 중 폴더에 있는 것만 읽는다(쪽 순서)."""
    from pypdf import PdfReader

    pages: list[Page] = []
    for path in sorted(folder.glob("*.pdf")):
        doc = DOCS_BY_FILE.get(path.name)
        if doc is None:
            continue
        reader = PdfReader(str(path))
        for number, page in enumerate(reader.pages, start=1):
            pages.append(Page(doc, number, page.extract_text() or ""))
    return pages


# ── fixed ──────────────────────────────────────────────────────────


def _article_marks(pages: list[Page]) -> dict[tuple[str, int], list[tuple[int, _Heading]]]:
    """(문서, 쪽) → [(쪽 안 글자 위치, 머리줄)]. 부칙 뒤의 조는 '부칙 제N조'."""
    marks: dict[tuple[str, int], list[tuple[int, _Heading]]] = {}
    for doc_file, doc_pages in _by_doc(pages).items():
        scanner = _Scanner()
        for page in doc_pages:
            offset = 0
            found = []
            for line in page.text.splitlines(keepends=True):
                heading = scanner.heading(page.number, line)
                if heading:
                    found.append((offset, heading))
                offset += len(line)
            marks[(doc_file, page.number)] = found
    return marks


def _by_doc(pages: list[Page]) -> dict[str, list[Page]]:
    out: dict[str, list[Page]] = {}
    for page in pages:
        out.setdefault(page.doc.file, []).append(page)
    return out


def chunk_fixed(pages: list[Page], size: int = FIXED_SIZE, overlap: int = FIXED_OVERLAP) -> list[Chunk]:
    from langchain_text_splitters import RecursiveCharacterTextSplitter

    splitter = RecursiveCharacterTextSplitter(chunk_size=size, chunk_overlap=overlap, separators=FIXED_SEPARATORS)
    marks = _article_marks(pages)
    chunks: list[Chunk] = []
    for doc_file, doc_pages in _by_doc(pages).items():
        current: _Heading | None = None
        index = 0
        for page in doc_pages:
            page_marks = marks.get((doc_file, page.number), [])
            search_from = 0
            for piece in splitter.split_text(page.text):
                start = page.text.find(piece[:40], search_from)
                if start < 0:
                    start = search_from
                search_from = start + 1
                effective = current
                for offset, heading in page_marks:
                    if offset <= start + 2:
                        effective = heading
                chunks.append(
                    Chunk(
                        f"fixed:{doc_file}:{index}",
                        page.doc,
                        piece,
                        (page.number,),
                        effective.article if effective else None,
                        effective.title if effective else None,
                    )
                )
                index += 1
            if page_marks:
                current = page_marks[-1][1]
    return chunks


# ── article ────────────────────────────────────────────────────────


@dataclass
class _Block:
    heading: _Heading | None
    lines: list[tuple[int, str]] = field(default_factory=list)  # (쪽, 줄)
    kind: str = "article"


def _split_long(block: _Block, limit: int) -> list[list[tuple[int, str]]]:
    """긴 조를 ①② 항 경계로 나눈다. 첫 줄(머리줄)은 조각마다 앞에 다시 붙인다(호출하는 쪽에서)."""
    total = sum(len(text) for _, text in block.lines)
    if total <= limit:
        return [block.lines]
    head, body = block.lines[:1], block.lines[1:]
    parts: list[list[tuple[int, str]]] = []
    current: list[tuple[int, str]] = []
    size = 0
    for item in body:
        starts_item = bool(_ITEM.match(item[1]))
        if current and (starts_item and size >= limit // 3 or size + len(item[1]) > limit):
            parts.append(current)
            current, size = [], 0
        current.append(item)
        size += len(item[1])
    if current:
        parts.append(current)
    return [head + part for part in parts]


def _table_units(lines: list[tuple[int, str]]) -> list[list[tuple[int, str]]]:
    """표 묶음 단위: 칸 이름 줄(■로 시작하지 않는 짧은 줄 · [제목] · ￭ 줄) + 이어지는 ■ · 이어짐 줄."""
    units: list[list[tuple[int, str]]] = []
    current: list[tuple[int, str]] = []
    label_mode = False
    for page, line in lines:
        text = line.strip()
        if not text:
            continue
        is_label = (
            text.startswith(("[", "￭"))
            or (not text.startswith(("■", "※", "-", "(", "*")) and len(text.replace(" ", "")) <= 12)
        )
        if is_label and not label_mode and current:
            units.append(current)
            current = []
        label_mode = is_label
        current.append((page, line))
    if current:
        units.append(current)
    return units


def _pack(units: list[list[tuple[int, str]]], limit: int) -> list[list[tuple[int, str]]]:
    packs: list[list[tuple[int, str]]] = []
    current: list[tuple[int, str]] = []
    for unit in units:
        unit_size = sum(len(t) for _, t in unit)
        if current and sum(len(t) for _, t in current) + unit_size > limit:
            packs.append(current)
            current = []
        current = current + unit
    if current:
        packs.append(current)
    return packs


def chunk_article(pages: list[Page], article_max: int = ARTICLE_MAX, table_max: int = TABLE_MAX) -> list[Chunk]:
    chunks: list[Chunk] = []
    for doc_file, doc_pages in _by_doc(pages).items():
        lines = [(page.number, line) for page in doc_pages for line in page.text.splitlines()]
        has_articles = any(parse_heading(line) for _, line in lines)
        index = 0

        def emit(doc, part_lines, heading, kind):
            nonlocal index
            text = "\n".join(line for _, line in part_lines).strip()
            if not text:
                return
            pages_used = tuple(sorted({p for p, line in part_lines if line.strip()})) or (part_lines[0][0],)
            chunks.append(
                Chunk(
                    f"article:{doc_file}:{index}",
                    doc,
                    text,
                    pages_used,
                    heading.article if heading else None,
                    heading.title if heading else None,
                    kind,
                )
            )
            index += 1

        doc = doc_pages[0].doc
        if not has_articles:
            for page in doc_pages:
                page_lines = [(page.number, line) for line in page.text.splitlines()]
                for pack in _pack(_table_units(page_lines), table_max):
                    emit(doc, pack, None, "table")
            continue

        blocks: list[_Block] = [_Block(None, kind="preamble")]
        scanner = _Scanner()
        for page_no, line in lines:
            heading = scanner.heading(page_no, line)
            if heading:
                blocks.append(_Block(heading))
            elif scanner.in_toc(page_no) and blocks[-1].kind != "toc":
                blocks.append(_Block(None, kind="toc"))
            elif not scanner.in_toc(page_no) and blocks[-1].kind == "toc":
                blocks.append(_Block(None, kind="preamble"))
            blocks[-1].lines.append((page_no, line))

        for block in blocks:
            if block.kind in ("preamble", "toc"):
                for pack in _pack([[item] for item in block.lines], article_max):
                    emit(doc, pack, None, block.kind)
                continue
            for part in _split_long(block, article_max):
                emit(doc, part, block.heading, "article")
    return chunks


def make_chunks(pages: list[Page], chunking: str) -> list[Chunk]:
    if chunking == "fixed":
        return chunk_fixed(pages)
    if chunking == "article":
        return chunk_article(pages)
    raise ValueError(f"모르는 청킹: {chunking!r} (가능: {CHUNKINGS})")


@lru_cache(maxsize=8)
def _cached_pages(folder: str) -> tuple[Page, ...]:
    return tuple(load_pages(Path(folder)))


def pages_in(folder: Path) -> list[Page]:
    """같은 폴더는 한 번만 읽는다(프로세스 안)."""
    return list(_cached_pages(str(Path(folder).resolve())))
