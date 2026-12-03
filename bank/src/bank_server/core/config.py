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

    model_config = SettingsConfigDict(
        env_prefix="BANK_", env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )


@lru_cache
def get_settings() -> Settings:
    return Settings()
