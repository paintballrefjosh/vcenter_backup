from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    DATABASE_URL: str = "mysql+aiomysql://vcbackup:changeme@db:3306/vcenter_backup"
    SECRET_KEY: str = "change-this-to-a-random-secret-key-at-least-32-chars"
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 30
    REFRESH_TOKEN_EXPIRE_DAYS: int = 30
    VCENTER_POLL_INTERVAL: int = 30
    WS_HEARTBEAT_INTERVAL: int = 15

    # Don't re-queue a scheduled backup for a VM whose most recent attempt failed
    # within this window. Prevents a tight failure loop (e.g. destination
    # unreachable) from creating a new failed job every scheduler cycle.
    FAILED_RETRY_COOLDOWN_MINUTES: int = 60
    # Retention for failed jobs (successful jobs are governed by the group's
    # retention_days / max_backups). Prune failed jobs older than this...
    FAILED_JOB_RETENTION_DAYS: int = 7
    # ...and never keep more than this many failed jobs per VM+group.
    MAX_FAILED_JOBS_PER_VM: int = 50

    class Config:
        env_file = ".env"
        extra = "ignore"


settings = Settings()
