from functools import lru_cache

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """환경변수(접두어 BANK_) 또는 bank/.env 에서 읽는다."""

    database_url: str = Field(min_length=1)  # postgresql+asyncpg://...
    jwt_secret_key: SecretStr = Field(min_length=32)
    jwt_expire_minutes: int = Field(default=60, gt=0)
    db_echo: bool = False
    db_pool_size: int = Field(default=10, gt=0)
    db_max_overflow: int = Field(default=20, ge=0)
    bank_code: str = "901"
    # 시험 전용 엔드포인트(/v1/_test/*: DB 초기화 · 시나리오 시드 · 상태 요약). 기본 꺼짐.
    # langgraph_mini 결정적 시험 · golden set 평가에서만 BANK_ENABLE_TEST_ENDPOINTS=1 로 켠다.
    # 운영에서는 절대 켜지 않는다(인증 없이 DB 전체를 지운다).
    enable_test_endpoints: bool = False

    # ── 3단계: 은행 간 중계 허브(ClearingHub) 연결 ─────────────────────────────
    # 값은 셀프 등록(`python -m bank_server.hub_register`)이 출력한다. 넷 중 하나라도 비면 다른 은행
    # 이체 · 수취 조회는 503 INTERBANK_NOT_CONFIGURED, 허브가 부르는 /interbank/* 는 503.
    # 개인키 · API 키는 저장소에 커밋하지 않는다(bank/.env 또는 서버 환경 변수에만).
    hub_url: str | None = None  # 예: http://127.0.0.1:8000 (`/v1` 은 붙이지 않는다)
    hub_api_key: SecretStr | None = None  # 등록 응답의 api_key (X-Api-Key)
    signing_key: SecretStr | None = None  # 이 은행의 Ed25519 개인키(raw 32바이트 base64, 44자)
    hub_public_key: str | None = None  # 허브 공개키(지문을 맞춰 본 것)
    hub_timeout_seconds: float = Field(default=10.0, gt=0)  # 은행 → 허브 호출 하나의 타임아웃(SPEC 1절 권장 10초)
    hub_post_retries: int = Field(default=2, ge=0)  # 5xx · 연결 오류면 같은 transfer_id 로 바로 다시 보내는 횟수
    hub_retry_backoff_seconds: float = Field(default=0.3, ge=0)
    # 확인 작업(워커): PENDING · SENDING 다른 은행 이체를 허브 3.4 로 확인해 마무리(SPEC 6절 4-1 · 5)
    interbank_worker_enabled: bool = True
    interbank_worker_interval_seconds: float = Field(default=30.0, gt=0)
    # SENDING(허브에 보냈는지 모름)이 이만큼 오래되면 워커가 같은 transfer_id 로 다시 보낸다(처리 중인 요청과 겹치지 않게)
    interbank_sending_grace_seconds: float = Field(default=15.0, ge=0)
    # 이 시간이 지나도 결과를 모르면 "확인 필요"로 표시하고 확인 간격을 늦춘다(SPEC 6절: 30분 · 10분)
    interbank_review_after_seconds: float = Field(default=1800.0, gt=0)
    interbank_slow_interval_seconds: float = Field(default=600.0, gt=0)
    # ── 5단계: 운영자 추적(D5) ─────────────────────────────────────────────
    # GET /v1/admin/trace/{idempotency_key} 의 관리자 토큰(X-Admin-Token). 사용자 JWT 와 따로다.
    # 비어 있으면 관리자 API 는 늘 403(꺼짐). 저장소에 커밋하지 않는다(환경 변수 · 볼륨의 파일).
    admin_token: SecretStr | None = None
    # 시험 전용: 출금을 커밋한 직후 허브를 부르기 전에 프로세스를 죽인다(장애 흉내). 6단계부터 같은 은행 이체
    # (POST /v1/transfers)도 이체를 커밋한 직후 · 응답 전에 죽는다(장애 주입 3 의 같은 은행 판).
    # enable_test_endpoints 가 함께 켜져 있을 때만 듣는다. 운영에서는 절대 켜지 않는다.
    test_crash_after_debit: bool = False

    @property
    def hub_configured(self) -> bool:
        return bool(self.hub_url and self.hub_api_key and self.signing_key and self.hub_public_key)

    model_config = SettingsConfigDict(
        env_prefix="BANK_", env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )


@lru_cache
def get_settings() -> Settings:
    return Settings()
