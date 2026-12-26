"""Runtime settings read from environment variables (see .env.example)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

DEFAULT_LLM_BASE_URL = "https://router.huggingface.co/v1"
DEFAULT_LLM_MODEL = "deepseek-ai/DeepSeek-V4.1-Flash"


def _load_dotenv(path: Path = Path(".env")) -> None:
    """Minimal .env loader (no extra dependency). Existing environment variables win."""
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


@dataclass(frozen=True)
class Settings:
    llm_base_url: str
    llm_model: str
    llm_api_key: str | None
    llm_timeout_seconds: float
    checkpoint_db_path: Path
    chroma_db_path: Path
    runbooks_dir: Path
    gateway_api_token: str
    max_steps_per_run: int = 6
    max_llm_calls_per_run: int = 2
    max_daily_llm_calls: int = 50
    max_daily_budget_usd: float = 1.00
    llm_price_input_per_mtok: float = 0.20
    llm_price_output_per_mtok: float = 0.80


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    return default if raw is None or raw.strip() == "" else int(raw)


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    return default if raw is None or raw.strip() == "" else float(raw)


def load_settings() -> Settings:
    _load_dotenv()
    api_key = os.getenv("HF_TOKEN") or os.getenv("LLM_API_KEY") or None
    return Settings(
        llm_base_url=os.getenv("LLM_BASE_URL", DEFAULT_LLM_BASE_URL).strip() or DEFAULT_LLM_BASE_URL,
        llm_model=os.getenv("LLM_MODEL", DEFAULT_LLM_MODEL).strip() or DEFAULT_LLM_MODEL,
        llm_api_key=api_key.strip() if api_key else None,
        llm_timeout_seconds=float(os.getenv("LLM_TIMEOUT_SECONDS", "60")),
        checkpoint_db_path=Path(os.getenv("CHECKPOINT_DB_PATH", "data/checkpoints.db")),
        chroma_db_path=Path(os.getenv("CHROMA_DB_PATH", "data/chroma")),
        runbooks_dir=Path(os.getenv("RUNBOOKS_DIR", "runbooks")),
        # Placeholder default for local runs; override through the environment.
        gateway_api_token=os.getenv("GATEWAY_API_TOKEN", "change-me-local-token"),
        max_steps_per_run=_env_int("MAX_STEPS_PER_RUN", 6),
        max_llm_calls_per_run=_env_int("MAX_LLM_CALLS_PER_RUN", 2),
        max_daily_llm_calls=_env_int("MAX_DAILY_LLM_CALLS", 50),
        max_daily_budget_usd=_env_float("MAX_DAILY_BUDGET_USD", 1.00),
        llm_price_input_per_mtok=_env_float("LLM_PRICE_INPUT_PER_MTOK", 0.20),
        llm_price_output_per_mtok=_env_float("LLM_PRICE_OUTPUT_PER_MTOK", 0.80),
    )
