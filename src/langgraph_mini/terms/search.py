"""약관 조각 검색 — bm25(Kiwi) · similarity(임베딩) · hybrid, rag-web(`rag.py`)과 같은 뜻으로.

- bm25        Kiwi 형태소(명사 · 용언 · 수식언 · 어미 계열 + 외국어 · 숫자, 소문자)로 토큰화 → BM25Okapi
              (rank_bm25 — LangChain BM25Retriever 가 쓰는 것과 같은 구현 · 기본값).
- similarity  질문 임베딩과 조각 임베딩의 코사인 유사도 상위 k(rag-web 은 Chroma 기본 거리 — 정규화된 벡터면 순서 같음).
- hybrid      bm25 상위 FETCH_K 와 similarity 상위 FETCH_K 를 가중 RRF(가중치 0.5/0.5, 상수 60)로 합침 —
              rag-web 의 EnsembleRetriever(weights=[0.5, 0.5]) 와 같은 식.

임베딩은 Gemini(`TERMS_EMBEDDING_MODEL`, 기본 rag-web 과 같은 gemini-embedding-2). 조각 임베딩은 조각 글의 해시별로
`data/terms_index/embeddings_<모델>.json` 에 한 번만 만들어 둔다 — **명시적으로 만드는 명령**
(`python -m langgraph_mini.terms.index --embed`)에서만 API 를 부르고, 에이전트 실행 중에는 조각 임베딩을 만들지 않는다.
검색 전략 `TERMS_STRATEGY`: auto(기본) · bm25 · similarity · hybrid. auto 는 임베딩 캐시가 모든 조각에 있고
Gemini 키가 있으면 similarity, 아니면 bm25(12-03 검색 평가: article 청킹 similarity 가
recall@3 11/12 로 hybrid 5/12 · bm25 4/12 보다 나음 — 평가/metrics.md 3절) — 키가 없거나 시험이면 bm25 로 돈다.
"""

import hashlib
import json
import math
import os
import re
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Protocol

from .catalog import index_dir, terms_dir
from .documents import CHUNKINGS, Chunk, make_chunks, pages_in

STRATEGIES = ("bm25", "similarity", "hybrid")
TOP_K = 5
FETCH_K = 20
HYBRID_WEIGHTS = (0.5, 0.5)
RRF_C = 60
DEFAULT_EMBEDDING_MODEL = "gemini-embedding-2"
DEFAULT_CHUNKING = "article"

STRATEGY_ENV = "TERMS_STRATEGY"
CHUNKING_ENV = "TERMS_CHUNKING"
EMBEDDING_MODEL_ENV = "TERMS_EMBEDDING_MODEL"


class TermsUnavailableError(Exception):
    """약관 문서가 없음(PDF 를 받지 않음) — fetch 스크립트 안내."""


class Embedder(Protocol):
    name: str

    def embed_documents(self, texts: list[str]) -> list[list[float]]: ...

    def embed_query(self, text: str) -> list[float]: ...


# ── 토큰화 ─────────────────────────────────────────────────────────

_kiwi_lock = threading.Lock()
_kiwi = None


def kiwi_tokenize(text: str) -> list[str]:
    """rag-web 의 _kiwi_tokenize_factory 와 같은 규칙. Kiwi 는 스레드 안전을 보장하지 않아 잠금으로 묶는다."""
    global _kiwi
    with _kiwi_lock:
        if _kiwi is None:
            from kiwipiepy import Kiwi

            _kiwi = Kiwi()
        tokens = _kiwi.tokenize(text)
    return [
        token.form.lower()
        for token in tokens
        if token.tag.startswith(("N", "V", "M", "X")) or token.tag in {"SL", "SN"}
    ]


# ── 임베딩 ─────────────────────────────────────────────────────────


def text_key(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class EmbeddingCache:
    """조각 글 해시 → 벡터. 모델마다 파일 하나."""

    def __init__(self, folder: Path, model: str) -> None:
        safe = re.sub(r"[^A-Za-z0-9._-]", "_", model)
        self.path = Path(folder) / f"embeddings_{safe}.json"
        self.model = model
        self._vectors: dict[str, list[float]] = {}
        if self.path.exists():
            data = json.loads(self.path.read_text(encoding="utf-8"))
            self._vectors = data.get("vectors", {})

    def get(self, text: str) -> list[float] | None:
        return self._vectors.get(text_key(text))

    def missing(self, texts: list[str]) -> list[str]:
        return [t for t in dict.fromkeys(texts) if text_key(t) not in self._vectors]

    def fill(self, embedder: Embedder, texts: list[str], *, batch: int = 50) -> int:
        """없는 것만 임베딩해 저장(API 호출). 만든 수."""
        todo = self.missing(texts)
        for start in range(0, len(todo), batch):
            part = todo[start : start + batch]
            for text, vector in zip(part, embedder.embed_documents(part)):
                self._vectors[text_key(text)] = list(vector)
            self.save()
        return len(todo)

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps({"model": self.model, "vectors": self._vectors}), encoding="utf-8")


class GeminiEmbedder:
    """rag-web 과 같은 GoogleGenerativeAIEmbeddings(문서 = RETRIEVAL_DOCUMENT, 질문 = RETRIEVAL_QUERY)."""

    def __init__(self, model: str | None = None) -> None:
        self.name = model or os.environ.get(EMBEDDING_MODEL_ENV) or DEFAULT_EMBEDDING_MODEL
        self._client = None

    def _embeddings(self):
        if self._client is None:
            from langchain_google_genai import GoogleGenerativeAIEmbeddings

            self._client = GoogleGenerativeAIEmbeddings(model=self.name)
        return self._client

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return self._embeddings().embed_documents(texts)

    def embed_query(self, text: str) -> list[float]:
        return self._embeddings().embed_query(text)


class HashingEmbedder:
    """시험용 가짜 임베딩(API 없음) — 글자 2-gram 을 해시해 고정 차원에 더한 뒤 정규화. 뜻을 알지 못한다."""

    def __init__(self, dim: int = 256, name: str = "fake-hashing") -> None:
        self.dim = dim
        self.name = name

    def _vector(self, text: str) -> list[float]:
        compact = re.sub(r"\s+", "", text)
        vec = [0.0] * self.dim
        for i in range(len(compact) - 1):
            h = int(hashlib.md5(compact[i : i + 2].encode("utf-8")).hexdigest()[:8], 16)
            vec[h % self.dim] += 1.0
        norm = math.sqrt(sum(v * v for v in vec)) or 1.0
        return [v / norm for v in vec]

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [self._vector(t) for t in texts]

    def embed_query(self, text: str) -> list[float]:
        return self._vector(text)


def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a)) or 1.0
    nb = math.sqrt(sum(y * y for y in b)) or 1.0
    return dot / (na * nb)


# ── 검색 ───────────────────────────────────────────────────────────


@dataclass(frozen=True)
class TermsHit:
    rank: int
    chunk: Chunk
    score: float

    def as_dict(self) -> dict:
        c = self.chunk
        return {
            "순위": self.rank,
            "은행": c.doc.bank,
            "문서": c.doc.title,
            "판": c.doc.edition,
            "쪽": c.page_label,
            "조항": (f"{c.article}({c.article_title})" if c.article and c.article_title else c.article),
            "본문": c.text,
        }


class TermsIndex:
    """조각 목록 하나(청킹 하나)에 대한 검색기. 임베딩이 필요한 전략은 embedder · 조각 벡터가 있어야 한다."""

    def __init__(
        self,
        chunks: list[Chunk],
        *,
        embedder: Embedder | None = None,
        vectors: list[list[float]] | None = None,
        tokenize: Callable[[str], list[str]] = kiwi_tokenize,
    ) -> None:
        from rank_bm25 import BM25Okapi

        if not chunks:
            raise TermsUnavailableError("약관 조각이 없습니다.")
        self.chunks = chunks
        self.tokenize = tokenize
        self._bm25 = BM25Okapi([tokenize(c.text) for c in chunks])
        self.embedder = embedder
        self.vectors = vectors
        self._lock = threading.Lock()

    @property
    def has_embeddings(self) -> bool:
        return self.embedder is not None and self.vectors is not None

    def _bm25_ranked(self, query: str, k: int) -> list[tuple[int, float]]:
        scores = self._bm25.get_scores(self.tokenize(query))
        order = sorted(range(len(self.chunks)), key=lambda i: (-scores[i], i))
        return [(i, float(scores[i])) for i in order[:k]]

    def _similarity_ranked(self, query: str, k: int) -> list[tuple[int, float]]:
        if not self.has_embeddings:
            raise TermsUnavailableError("임베딩이 없어 similarity · hybrid 를 쓸 수 없습니다(bm25 로).")
        q = self.embedder.embed_query(query)
        scores = [_cosine(q, v) for v in self.vectors]
        order = sorted(range(len(self.chunks)), key=lambda i: (-scores[i], i))
        return [(i, scores[i]) for i in order[:k]]

    def _hybrid_ranked(self, query: str, k: int) -> list[tuple[int, float]]:
        fused: dict[int, float] = {}
        for weight, ranked in zip(
            HYBRID_WEIGHTS, (self._similarity_ranked(query, FETCH_K), self._bm25_ranked(query, FETCH_K))
        ):
            for rank, (i, _) in enumerate(ranked, start=1):
                fused[i] = fused.get(i, 0.0) + weight / (rank + RRF_C)
        order = sorted(fused, key=lambda i: (-fused[i], i))
        return [(i, fused[i]) for i in order[:k]]

    def search(self, query: str, strategy: str = "bm25", k: int = TOP_K) -> list[TermsHit]:
        if strategy not in STRATEGIES:
            raise ValueError(f"모르는 검색 전략: {strategy!r} (가능: {STRATEGIES})")
        ranked_fn = {"bm25": self._bm25_ranked, "similarity": self._similarity_ranked, "hybrid": self._hybrid_ranked}[
            strategy
        ]
        with self._lock:
            ranked = ranked_fn(query, k)
        return [TermsHit(rank, self.chunks[i], score) for rank, (i, score) in enumerate(ranked, start=1)]


def build_index(
    chunking: str = DEFAULT_CHUNKING,
    *,
    folder: Path | None = None,
    embedder: Embedder | None = None,
    cache_dir: Path | None = None,
    require_embeddings: bool = False,
) -> TermsIndex:
    """폴더의 PDF → 조각 → 검색기. embedder 를 주면 캐시에서 조각 벡터를 찾고, 하나라도 없으면 임베딩 없이(bm25 만)
    — require_embeddings 면 오류. 여기서는 조각 임베딩 API 를 부르지 않는다(index --embed 가 만든다).
    HashingEmbedder 처럼 API 가 아닌 가짜는 바로 계산한다."""
    if chunking not in CHUNKINGS:
        raise ValueError(f"모르는 청킹: {chunking!r} (가능: {CHUNKINGS})")
    folder = Path(folder or terms_dir())
    if not folder.exists() or not any(folder.glob("*.pdf")):
        raise TermsUnavailableError(
            f"약관 PDF 가 없습니다({folder}). `uv run python -m langgraph_mini.terms.fetch` 로 받으세요."
        )
    chunks = make_chunks(pages_in(folder), chunking)
    vectors = None
    if embedder is not None:
        if isinstance(embedder, HashingEmbedder):
            vectors = embedder.embed_documents([c.text for c in chunks])
        else:
            cache = EmbeddingCache(cache_dir or index_dir(), embedder.name)
            found = [cache.get(c.text) for c in chunks]
            if all(v is not None for v in found):
                vectors = found
            elif require_embeddings:
                missing = sum(v is None for v in found)
                raise TermsUnavailableError(
                    f"임베딩 캐시에 조각 {missing}/{len(chunks)}개가 없습니다({cache.path}). "
                    "`uv run python -m langgraph_mini.terms.index --embed` 로 만드세요(Gemini API 호출)."
                )
    return TermsIndex(chunks, embedder=embedder if vectors is not None else None, vectors=vectors)


def _has_gemini_key() -> bool:
    return bool(os.environ.get("GOOGLE_API_KEY") or os.environ.get("GEMINI_API_KEY"))


class TermsSearch:
    """에이전트 도구가 쓰는 검색기 — 처음 부를 때 문서를 읽어 색인(게으른 준비), 이후 재사용.

    strategy: auto · bm25 · similarity · hybrid(생략하면 TERMS_STRATEGY, 기본 auto).
    """

    def __init__(
        self,
        *,
        folder: Path | None = None,
        chunking: str | None = None,
        strategy: str | None = None,
        embedder: Embedder | None = None,
        cache_dir: Path | None = None,
    ) -> None:
        self.folder = folder
        self.chunking = chunking or os.environ.get(CHUNKING_ENV) or DEFAULT_CHUNKING
        self.requested_strategy = (strategy or os.environ.get(STRATEGY_ENV) or "auto").strip().lower()
        self._embedder = embedder
        self.cache_dir = cache_dir
        self._index: TermsIndex | None = None
        self._lock = threading.Lock()
        self.strategy: str | None = None

    def _ensure(self) -> TermsIndex:
        with self._lock:
            if self._index is not None:
                return self._index
            wanted = self.requested_strategy
            if wanted not in ("auto", *STRATEGIES):
                raise ValueError(f"{STRATEGY_ENV}={wanted!r} 는 모르는 값입니다(auto · bm25 · similarity · hybrid).")
            embedder = self._embedder
            if embedder is None and wanted != "bm25" and _has_gemini_key():
                embedder = GeminiEmbedder()
            index = build_index(
                self.chunking,
                folder=self.folder,
                embedder=embedder if wanted != "bm25" else None,
                cache_dir=self.cache_dir,
                require_embeddings=wanted in ("similarity", "hybrid"),
            )
            self.strategy = wanted if wanted != "auto" else ("similarity" if index.has_embeddings else "bm25")
            self._index = index
            return index

    def search(self, query: str, k: int = TOP_K) -> list[TermsHit]:
        index = self._ensure()
        return index.search(query, self.strategy, k)


_default: TermsSearch | None = None
_default_lock = threading.Lock()


def default_terms_search() -> TermsSearch:
    """프로세스에 하나(색인을 한 번만 만든다). 설정은 환경 변수(TERMS_DIR · TERMS_CHUNKING · TERMS_STRATEGY)."""
    global _default
    with _default_lock:
        if _default is None:
            _default = TermsSearch()
        return _default
