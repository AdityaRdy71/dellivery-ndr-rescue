from __future__ import annotations

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    tms_base_url: str = "https://em6eedf3kv.ap-south-1.awsapprunner.com"
    tms_api_key: str = ""
    enable_eval_hooks: bool = True
    database_url: str = "sqlite:///./ndr_rescue.db"

    llm_provider: str = "gemini"
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.5-flash-lite"
    gemini_rpm_limit: int = 12

    # Approximate token pricing used only for G1 cost estimation (override in .env).
    llm_input_cost_per_1m_usd: float = 0.10
    llm_output_cost_per_1m_usd: float = 0.40
    usd_to_inr: float = 86.0

    log_level: str = "INFO"

    def estimate_cost_inr(self, prompt_tokens: int, completion_tokens: int) -> float:
        usd = (
            (prompt_tokens / 1_000_000) * self.llm_input_cost_per_1m_usd
            + (completion_tokens / 1_000_000) * self.llm_output_cost_per_1m_usd
        )
        return round(usd * self.usd_to_inr, 6)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
