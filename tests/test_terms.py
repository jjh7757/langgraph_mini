"""5단계 약관 검색(terms) — 청킹 · 검색 전략 · 임베딩 없을 때 bm25 · search_terms 도구 · 그래프에서 은행 API 0번.

API 호출 없음(가짜 임베딩). 실제 PDF(data/terms, 커밋 안 함)가 있으면 그것으로도 확인하고, 없으면 그 시험만 건너뛴다.
"""

from pathlib import Path

import pytest
from langchain_core.messages import AIMessage, HumanMessage

from langgraph_mini.agent.graph import build_graph
from langgraph_mini.agent.propose_tools import TERMS_NOTICE, build_tools
from langgraph_mini.terms.catalog import TERMS_DOCS, TermsDoc
from langgraph_mini.terms.documents import Page, chunk_article, chunk_fixed, make_chunks, pages_in, parse_heading
from langgraph_mini.terms.fetch import check
from langgraph_mini.terms.search import (
    HashingEmbedder,
    TermsIndex,
    TermsSearch,
    TermsUnavailableError,
    build_index,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
REAL_DIR = PROJECT_ROOT / "data" / "terms"
HAS_REAL = REAL_DIR.exists() and any(REAL_DIR.glob("*.pdf"))
DOC = TermsDoc("x.pdf", "시험 약관", "2026.1", "https://example.invalid/x.pdf", "0" * 64)
PRODUCT = TermsDoc("p.pdf", "시험 상품설명서", "2026.1", "https://example.invalid/p.pdf", "0" * 64)

ARTICLE_PAGES = [
    Page(DOC, 1, "시험 약관\n이 약관은 시험용이다.\n목 차\n제1조(목적)\n제2조(분실 신고)\n"),
    Page(
        DOC,
        2,
        "제1조(목적)\n이 약관은 예금 거래의 기본 사항을 정한다.\n"
        "제2조(분실 신고)\n① 거래처는 통장을 잃어버리면 곧바로 은행에 신고하여야 한다.\n"
        "② 제1조 ①항의 사유로 신고하면 은행은 지급을 멈춘다.\n",
    ),
    Page(DOC, 3, "제3조 이자\n이자는 매월 계산한다.\n<부칙>\n제1조 (시행일)\n이 약관은 2026년부터 시행한다.\n"),
]


def _ws(text: str) -> list[str]:
    return text.replace("?", " ").split()


def test_catalog_lists_five_docs_with_sha256():
    assert len(TERMS_DOCS) == 5
    assert all(len(doc.sha256) == 64 and doc.url.startswith("https://") for doc in TERMS_DOCS)


def test_parse_heading_accepts_forms_and_rejects_sentences():
    assert parse_heading("제1조 적용범위").article == "제1조"
    assert parse_heading("제2조(용어의 정의) ").title == "용어의 정의"
    assert parse_heading("제 8 조 (자금이체한도) ").article == "제8조"
    assert parse_heading("제9조의2 휴면예금 및 출연").article == "제9조의2"
    assert parse_heading("제 14 조 ①항 2 호의 사유로 이용 중지되었을 경우에는") is None


def test_article_chunking_keeps_articles_and_skips_toc_and_marks_addenda():
    chunks = chunk_article(ARTICLE_PAGES)
    by_article = {c.article: c for c in chunks if c.article}
    assert set(by_article) == {"제1조", "제2조", "제3조", "부칙 제1조"}
    assert "잃어버리면" in by_article["제2조"].text and "②" in by_article["제2조"].text  # 본문 속 "제1조 ①항"은 머리줄 아님
    assert by_article["제2조"].pages == (2,) and by_article["제2조"].article_title == "분실 신고"
    kinds = [c.kind for c in chunks]
    assert "toc" in kinds and kinds.count("article") == 4


def test_fixed_chunking_sets_effective_article_and_page():
    chunks = chunk_fixed(ARTICLE_PAGES, size=60, overlap=10)
    assert all(len(c.text) <= 60 for c in chunks)
    hit = [c for c in chunks if "잃어버리면" in c.text][0]
    assert hit.page == 2 and hit.article == "제2조"


def test_table_document_groups_label_with_its_rows():
    page = Page(PRODUCT, 1, "일 부 해 지\n■만기해지 포함 총 3회 일부해지 가능\n■일부해지 금액은 중도해지금리\n"
                            "통 장 발 행 ■통장 미발행 가능\n")
    chunks = make_chunks([page], "article")
    assert chunks and all(c.kind == "table" and c.article is None for c in chunks)
    assert "일 부 해 지" in chunks[0].text and "총 3회" in chunks[0].text


def test_bm25_hybrid_similarity_with_fake_embedding():
    chunks = chunk_article(ARTICLE_PAGES)
    index = TermsIndex(chunks, embedder=HashingEmbedder(), vectors=HashingEmbedder().embed_documents([c.text for c in chunks]),
                       tokenize=_ws)
    top = index.search("통장을 잃어버리면 어떻게", "bm25", 3)
    assert top[0].chunk.article == "제2조" and top[0].rank == 1
    for strategy in ("similarity", "hybrid"):
        hits = index.search("통장을 잃어버리면", strategy, 3)
        assert len(hits) == 3 and [h.rank for h in hits] == [1, 2, 3]
    plain = TermsIndex(chunks, tokenize=_ws)
    with pytest.raises(TermsUnavailableError):
        plain.search("통장", "hybrid")
    with pytest.raises(ValueError):
        plain.search("통장", "mmr")


class _NoCallEmbedder:
    """API 를 부르면 실패하는 임베딩 — 실행 중 조각 임베딩을 만들지 않는지 확인용."""

    name = "no-call"

    def embed_documents(self, texts):
        raise AssertionError("조각 임베딩 API 를 불렀음")

    def embed_query(self, text):
        raise AssertionError("질문 임베딩 API 를 불렀음")


@pytest.mark.skipif(not HAS_REAL, reason="data/terms 에 약관 PDF 없음 — python -m langgraph_mini.terms.fetch")
def test_auto_strategy_falls_back_to_bm25_without_key_or_cache(monkeypatch, tmp_path):
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    search = TermsSearch(folder=REAL_DIR, strategy="auto")
    assert search.search("통장 잃어버리면 어떻게 해?") and search.strategy == "bm25"
    # 키가 있어도 임베딩 캐시가 없으면 bm25 — 조각 임베딩을 몰래 만들지 않는다
    monkeypatch.setenv("GOOGLE_API_KEY", "test-not-a-real-key")
    search = TermsSearch(folder=REAL_DIR, strategy="auto", embedder=_NoCallEmbedder(), cache_dir=tmp_path)
    assert search.search("적금 해지") and search.strategy == "bm25"
    with pytest.raises(TermsUnavailableError):
        TermsSearch(folder=REAL_DIR, strategy="hybrid", embedder=_NoCallEmbedder(), cache_dir=tmp_path).search("x")


def test_missing_pdfs_give_structured_failure(tmp_path):
    with pytest.raises(TermsUnavailableError):
        build_index("article", folder=tmp_path)
    tools = {t.name: t for t in build_tools(None, None, terms_search=TermsSearch(folder=tmp_path, strategy="bm25"))}
    out = tools["search_terms"].invoke({"query": "통장"})
    assert out.startswith("실패(TermsUnavailableError)") and "terms.fetch" in out


class _StubSearch:
    def __init__(self, chunks):
        self.index = TermsIndex(chunks, tokenize=_ws)
        self.queries = []

    def search(self, query, k=5):
        self.queries.append(query)
        return self.index.search(query, "bm25", k)


def test_search_terms_tool_output_has_source_and_notice():
    stub = _StubSearch(chunk_article(ARTICLE_PAGES))
    tools = {t.name: t for t in build_tools(None, None, terms_search=stub)}
    assert "search_terms" in tools and len(tools) == 23
    out = tools["search_terms"].invoke({"query": "통장을 잃어버리면"})
    assert out.startswith(TERMS_NOTICE) and "가상 은행" in out
    assert '"문서": "시험 약관"' in out and '"쪽": "2쪽"' in out and '"조항": "제2조(분실 신고)"' in out
    none = tools["search_terms"].invoke({"query": "대출금리"})  # 겹치는 낱말 없음(점수 0) → 조각 안 줌
    assert none.startswith("찾은 조각 없음")


class _FakeLLM:
    def __init__(self, responses):
        self._responses = list(responses)

    def bind_tools(self, tools):
        self.tools = tools
        return self

    def invoke(self, messages):
        return self._responses.pop(0)


class _CountingOrchestration:
    """은행 쪽(Orchestration)을 부르면 센다 — 약관 질문에서는 0번이어야 한다."""

    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        def record(*args, **kwargs):
            self.calls.append(name)
            return []

        return record


def test_graph_terms_question_calls_no_bank_api():
    stub = _StubSearch(chunk_article(ARTICLE_PAGES))
    orchestration = _CountingOrchestration()
    llm = _FakeLLM([
        AIMessage(content="", tool_calls=[{"name": "search_terms", "id": "s1", "args": {"query": "통장을 잃어버리면"}}]),
        AIMessage(content="곧바로 은행에 신고해야 합니다(하나은행 시험 약관 2쪽 제2조). 이 은행(901)은 가상 은행입니다."),
    ])
    app = build_graph(llm, orchestration, object(), terms_search=stub)
    config = {"configurable": {"thread_id": "t-terms", "requester_id": "u1"}}
    result = app.invoke({"messages": [HumanMessage(content="통장 잃어버리면 어떻게 해?")]}, config=config)
    assert stub.queries == ["통장을 잃어버리면"]
    tool_text = [m.content for m in result["messages"] if getattr(m, "tool_call_id", None) == "s1"][0]
    assert "제2조" in tool_text
    # 은행 쪽 호출은 재시작 복구 확인(get_pending) 하나뿐 — 조회 · 실행(query · propose · approve)은 0번
    # (note_* 는 운영자 추적 기록 — 은행을 부르지 않음)
    assert [c for c in orchestration.calls if c != "get_pending" and not c.startswith("note_")] == []
    assert "search_terms" in [t.name for t in llm.tools]


@pytest.mark.skipif(not HAS_REAL, reason="data/terms 에 약관 PDF 없음")
def test_real_pdfs_match_catalog_and_every_gold_quote_is_in_some_chunk():
    from evals.terms.run import is_relevant, load_questions

    assert all(status == "ok" for _, status in check(REAL_DIR))
    pages = pages_in(REAL_DIR)
    questions = [q for q in load_questions() if q["answerable"]]
    assert len(questions) == 12
    for chunking in ("fixed", "article"):
        chunks = make_chunks(pages, chunking)
        assert len({c.doc.file for c in chunks}) == 5
        for q in questions:
            assert any(is_relevant(c, q["gold"]) for c in chunks), (chunking, q["id"])


@pytest.mark.skipif(not HAS_REAL, reason="data/terms 에 약관 PDF 없음")
def test_eval_runner_bm25_and_fake_embedding_rows():
    from evals.terms.run import run, table

    rows = run(None, REAL_DIR)
    assert [(r["chunking"], r["strategy"]) for r in rows if "skipped" not in r] == [("fixed", "bm25"), ("article", "bm25")]
    assert "(비움 — 임베딩 필요)" in table(rows)
    fake = run("fake", REAL_DIR)
    assert all("recall@5" in r for r in fake) and all(r["n"] == 12 for r in fake)
