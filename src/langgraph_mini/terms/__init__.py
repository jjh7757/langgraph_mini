"""약관 검색(RAG의 검색 부분) — 사용 장면 1.

rag-web(https://github.com/jjh7757/rag-web, `rag.py`)의 청킹 · 검색(bm25 · similarity · hybrid, Kiwi 토큰화)을 에이전트
안으로 옮긴 것. 답변 생성은 에이전트 LLM 이 `search_terms` 도구 결과를 보고 한다(이 패키지는 검색만).

    catalog.py    문서 목록(저장 이름 · 문서 이름 · 판 · URL · sha256)
    fetch.py      PDF 받기 · sha256 확인(python -m langgraph_mini.terms.fetch)
    documents.py  PDF 읽기 · 청킹(fixed 500/50 · article 조항 단위)
    search.py     검색기(TermsIndex · TermsSearch), 임베딩 캐시, 가짜 임베딩
    index.py      색인 보기 · 임베딩 캐시 만들기(python -m langgraph_mini.terms.index --embed)
"""
