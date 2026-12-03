"""약관 문서 목록 — 저장 이름 · 문서 이름 · 판 · 내려받을 곳 · sha256.

PDF 는 저장소에 넣지 않는다(.gitignore 의 data/). `python -m langgraph_mini.terms.fetch` 가 이 목록대로 받아
sha256 을 확인한다. sha256 은 2026-12-03 에 사용자 승인으로 받아 둔 파일에서 계산했다.

이 문서들은 **실제 은행(하나은행)의 공개 약관**이다. 이 프로젝트의 은행 A(901)는 가상 은행이고, 약관은
"이런 질문에 근거를 찾아 답하는가"를 보이기 위한 참고 자료일 뿐이다(에이전트도 그렇게 밝힌다).
"""

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class TermsDoc:
    file: str
    title: str
    edition: str
    url: str
    sha256: str
    bank: str = "하나은행"


TERMS_DOCS: tuple[TermsDoc, ...] = (
    TermsDoc(
        "hana_deposit_basic_2023.pdf",
        "예금거래 기본약관",
        "2023.3 심의",
        "https://biz.hanabank.com/cont/download/file/pdf_230411_1.pdf",
        "09826f449ddb092f3799960272db2c2287760697f38bc6647c9ba45026363db6",
    ),
    TermsDoc(
        "hana_installment_deposit_2016.pdf",
        "적립식예금 약관",
        "2016",
        "https://www.hanabank.com/kebhana/news/1431410_104.pdf",
        "93a125d400d1b4933f72406479d6ca931b38745a9561c2fe695231b7fb8d1cd1",
    ),
    TermsDoc(
        "hana_savings_installment_product.pdf",
        "정기적금 요약 상품설명서",
        "2025.9 현재",
        "https://biz.kebhana.com/cont/pdf/terms/m_saving_installment.pdf",
        "d373d67146d5460c7229c0902b539849d9b5bde48b6eabf6e8c005d04c43607b",
    ),
    TermsDoc(
        "hana_efinance_basic_2016.pdf",
        "전자금융거래 기본약관",
        "2016",
        "https://www.hanabank.com/kebhana/news/1431421_501.pdf",
        "748ae2c59ffe79bd5d71b50c1e766bfb76cb67169ef3b29a0d57f19bb7c4a7c1",
    ),
    TermsDoc(
        "hana_efinance_service_2023.pdf",
        "전자금융서비스 이용약관",
        "2023.9",
        "https://image.kebhana.com/cont/common/img/email/email_20230802_01.pdf",
        "e2c6e2b6d0c00ef46356238200cb940b0487b42e9b29831e527ceeea05022733",
    ),
)

DOCS_BY_FILE = {doc.file: doc for doc in TERMS_DOCS}

TERMS_DIR_ENV = "TERMS_DIR"
TERMS_INDEX_DIR_ENV = "TERMS_INDEX_DIR"


def terms_dir() -> Path:
    """PDF 폴더 — TERMS_DIR(기본 data/terms, 현재 폴더 기준)."""
    return Path(os.environ.get(TERMS_DIR_ENV) or "data/terms")


def index_dir() -> Path:
    """임베딩 캐시 폴더 — TERMS_INDEX_DIR(기본 data/terms_index)."""
    return Path(os.environ.get(TERMS_INDEX_DIR_ENV) or "data/terms_index")
