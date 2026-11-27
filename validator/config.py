"""Конфигурация агента: .env + переопределения из командной строки."""
import os
from dataclasses import dataclass

from dotenv import load_dotenv


@dataclass
class Config:
    provider: str = "gemini"
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.5-flash"
    ollama_host: str = "http://localhost:11434"
    ollama_model: str = "qwen2.5:14b"
    delay: float = 2.0
    batch_size: int = 6
    fallback: str = ""  # резервный провайдер (например, gemini), вызывается только при сбое основного

    @property
    def model_label(self) -> str:  # noqa: D401
        if self.provider == "ollama":
            return f"ollama:{self.ollama_model}"
        return f"gemini:{self.gemini_model}"


def load_config(provider=None, model=None, delay=None, batch_size=None, fallback=None) -> Config:
    load_dotenv(override=True)
    cfg = Config(
        provider=(provider or os.getenv("LLM_PROVIDER", "gemini")).lower(),
        gemini_api_key=os.getenv("GEMINI_API_KEY", ""),
        gemini_model=os.getenv("GEMINI_MODEL", "gemini-3.5-flash"),
        ollama_host=os.getenv("OLLAMA_HOST", "http://localhost:11434"),
        ollama_model=os.getenv("OLLAMA_MODEL", "qwen2.5:14b"),
        delay=float(os.getenv("REQUEST_DELAY_SEC", "2")),
        batch_size=int(os.getenv("BATCH_SIZE", "6")),
        fallback=(fallback if fallback is not None else os.getenv("FALLBACK_PROVIDER", "")).lower(),
    )
    if model:
        if cfg.provider == "ollama":
            cfg.ollama_model = model
        else:
            cfg.gemini_model = model
    if delay is not None:
        cfg.delay = delay
    if batch_size is not None:
        cfg.batch_size = batch_size
    return cfg
