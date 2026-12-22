from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    app_name: str = "Race Data API"
    database_url: str = "postgresql+psycopg://race:race-local@localhost:5432/race_data"
    s3_bucket: str = "race-data-local"
    s3_region: str = "ap-south-1"
    s3_endpoint_url: str | None = None
    s3_prefix: str = "race-data"
    s3_presign_seconds: int = 300
    frontend_origin: str = "http://localhost:5173"
    frontend_hostname: str | None = None
    fastf1_cache: Path = Path(".cache/fastf1")
    admin_username: str = "admin"
    admin_password: str = "change-me"
    cookie_secure: bool = False
    session_days: int = 7
    worker_poll_seconds: float = 1.0
    worker_min_job_interval_seconds: float = 30.0
    scheduler_poll_seconds: float = 60.0
    # Archive jobs are usually served from the local verified dump.  Keep the
    # checkpoint responsive while upstream adapters retain their own pacing.
    archive_poll_seconds: float = 0.1
    # Keep shared/root defaults available, but let backend/.env override them
    # for local development when commands are run from the backend directory.
    model_config = SettingsConfigDict(env_file=("../.env", ".env"), extra="ignore")

    @property
    def frontend_origins(self) -> list[str]:
        origins = [self.frontend_origin.rstrip("/")]
        if self.frontend_hostname:
            hostname = self.frontend_hostname.strip().strip("/")
            if hostname:
                origins.append(f"https://{hostname}")
        return list(dict.fromkeys(origins))


@lru_cache
def get_settings() -> Settings:
    return Settings()
