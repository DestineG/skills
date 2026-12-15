import os

from mcp import StdioServerParameters
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="WOS_", extra="ignore")

    chrome_command: str = "cmd" if os.name == "nt" else "npx"
    chrome_args: list[str] = Field(
        default_factory=lambda: (
            (["/c", "npx"] if os.name == "nt" else [])
            + [
                "-y",
                "chrome-devtools-mcp@1.13.0",
                "--autoConnect",
                "--no-usage-statistics",
                "--no-performance-crux",
            ]
        )
    )
    page_id: int | None = None
    timeout_seconds: float = Field(default=60, ge=5, le=300)
    request_timeout_seconds: float = Field(default=40, ge=5, le=240)
    min_interval_seconds: float = Field(default=1.1, ge=0)
    cache_ttl_seconds: float = Field(default=120, ge=0)
    cache_size: int = Field(default=64, ge=0, le=1000)
    search_ttl_seconds: float = Field(default=1800, ge=1)
    max_searches: int = Field(default=128, ge=1, le=1000)

    def downstream(self) -> StdioServerParameters:
        return StdioServerParameters(command=self.chrome_command, args=self.chrome_args)
