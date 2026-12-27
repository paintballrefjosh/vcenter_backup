from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine, async_sessionmaker
from sqlalchemy.orm import DeclarativeBase
from app.config import settings

engine = create_async_engine(
    settings.DATABASE_URL,
    echo=False,
    pool_pre_ping=True,
    pool_recycle=3600,
)

AsyncSessionLocal = async_sessionmaker(
    engine,
    class_=AsyncSession,
    expire_on_commit=False,
)


class Base(DeclarativeBase):
    pass


async def get_db():
    async with AsyncSessionLocal() as session:
        try:
            yield session
        finally:
            await session.close()


async def init_db():
    async with engine.begin() as conn:
        from app.models import user, vcenter, backup, settings as settings_model  # noqa
        await conn.run_sync(Base.metadata.create_all)
        # Add columns introduced after initial schema creation
        import sqlalchemy
        await conn.execute(sqlalchemy.text(
            "ALTER TABLE backup_targets "
            "ADD COLUMN IF NOT EXISTS validation_error VARCHAR(1024)"
        ))
        await conn.execute(sqlalchemy.text(
            "ALTER TABLE backup_groups "
            "ADD COLUMN IF NOT EXISTS target_id INT REFERENCES backup_targets(id) ON DELETE SET NULL"
        ))
        await conn.execute(sqlalchemy.text(
            "ALTER TABLE backup_jobs "
            "ADD COLUMN IF NOT EXISTS progress_message VARCHAR(512)"
        ))
        await conn.execute(sqlalchemy.text(
            "ALTER TABLE backup_jobs "
            "ADD COLUMN IF NOT EXISTS total_size_bytes BIGINT NOT NULL DEFAULT 0"
        ))
        await conn.execute(sqlalchemy.text(
            "ALTER TABLE backup_jobs "
            "ADD COLUMN IF NOT EXISTS speed_samples TEXT"
        ))
        await conn.execute(sqlalchemy.text(
            "INSERT IGNORE INTO general_settings (`key`, `value`, `description`) VALUES "
            "('max_concurrent_jobs', '2', "
            "'Maximum number of backup jobs to run simultaneously')"
        ))
        await conn.execute(sqlalchemy.text(
            "ALTER TABLE backup_jobs "
            "ADD COLUMN IF NOT EXISTS source_job_id INT REFERENCES backup_jobs(id) ON DELETE SET NULL"
        ))
        await conn.execute(sqlalchemy.text(
            "ALTER TABLE backup_targets MODIFY COLUMN type "
            "ENUM('local','nfs','smb','s3','ssh') NOT NULL DEFAULT 'local'"
        ))
        await conn.execute(sqlalchemy.text(
            "INSERT IGNORE INTO general_settings (`key`, `value`, `description`) VALUES "
            "('timezone', 'America/Chicago', 'Display timezone for all dates and times')"
        ))
        await conn.execute(sqlalchemy.text(
            "INSERT IGNORE INTO general_settings (`key`, `value`, `description`) VALUES "
            "('smtp_host', '', 'SMTP server hostname for email alerts (e.g. smtp.gmail.com)'), "
            "('smtp_port', '587', 'SMTP port: 587 (STARTTLS), 465 (SSL), or 25'), "
            "('smtp_from', '', 'From address for alert emails'), "
            "('smtp_username', '', 'SMTP login username'), "
            "('smtp_password', '', 'SMTP login password')"
        ))
        await conn.execute(sqlalchemy.text(
            "ALTER TABLE backup_groups "
            "ADD COLUMN IF NOT EXISTS auto_retry BOOLEAN NOT NULL DEFAULT FALSE"
        ))
        await conn.execute(sqlalchemy.text(
            "ALTER TABLE backup_jobs "
            "ADD COLUMN IF NOT EXISTS retry_count INT NOT NULL DEFAULT 0"
        ))
        await conn.execute(sqlalchemy.text(
            "ALTER TABLE backup_groups "
            "ADD COLUMN IF NOT EXISTS use_cbt BOOLEAN NOT NULL DEFAULT FALSE"
        ))
        await conn.execute(sqlalchemy.text(
            "ALTER TABLE backup_jobs "
            "ADD COLUMN IF NOT EXISTS cbt_change_ids TEXT"
        ))
        await conn.execute(sqlalchemy.text(
            "ALTER TABLE backup_jobs "
            "ADD COLUMN IF NOT EXISTS parent_job_id INT REFERENCES backup_jobs(id) ON DELETE SET NULL"
        ))
        await conn.execute(sqlalchemy.text(
            "ALTER TABLE backup_jobs "
            "ADD COLUMN IF NOT EXISTS restore_vm_name VARCHAR(255)"
        ))
        await conn.execute(sqlalchemy.text(
            "ALTER TABLE backup_jobs "
            "ADD COLUMN IF NOT EXISTS restore_datastore VARCHAR(255)"
        ))
        await conn.execute(sqlalchemy.text(
            "ALTER TABLE backup_jobs "
            "ADD COLUMN IF NOT EXISTS verified BOOLEAN NOT NULL DEFAULT FALSE"
        ))
        await conn.execute(sqlalchemy.text(
            "ALTER TABLE backup_jobs "
            "ADD COLUMN IF NOT EXISTS restore_power_on BOOLEAN NOT NULL DEFAULT FALSE"
        ))
        # Databases created before restores existed reject type='restore'
        await conn.execute(sqlalchemy.text(
            "ALTER TABLE backup_jobs MODIFY COLUMN type "
            "ENUM('full','incremental','restore') NOT NULL"
        ))
        await conn.execute(sqlalchemy.text(
            "ALTER TABLE users "
            "ADD COLUMN IF NOT EXISTS token_version INT NOT NULL DEFAULT 0"
        ))
        await conn.execute(sqlalchemy.text(
            "ALTER TABLE users "
            "ADD COLUMN IF NOT EXISTS notifications_read_id INT NOT NULL DEFAULT 0"
        ))
        # One row per alert type; the settings page edits these
        await conn.execute(sqlalchemy.text(
            "INSERT IGNORE INTO alert_configs (type, enabled, threshold_percent) VALUES "
            "('backup_complete', FALSE, 80), ('backup_failed', TRUE, 80), "
            "('storage_warning', TRUE, 80), ('vcenter_disconnected', TRUE, 80)"
        ))
        await conn.execute(sqlalchemy.text(
            "ALTER TABLE backup_jobs "
            "ADD COLUMN IF NOT EXISTS stop_requested BOOLEAN NOT NULL DEFAULT FALSE"
        ))
        await conn.execute(sqlalchemy.text(
            "ALTER TABLE vcenter_servers "
            "ADD COLUMN IF NOT EXISTS ca_certificate TEXT"
        ))
        await conn.execute(sqlalchemy.text(
            "ALTER TABLE backup_groups "
            "ADD COLUMN IF NOT EXISTS window_start INT"
        ))
        await conn.execute(sqlalchemy.text(
            "ALTER TABLE backup_groups "
            "ADD COLUMN IF NOT EXISTS window_end INT"
        ))
        await conn.execute(sqlalchemy.text(
            "ALTER TABLE backup_groups "
            "ADD COLUMN IF NOT EXISTS auto_add BOOLEAN NOT NULL DEFAULT FALSE"
        ))
        await conn.execute(sqlalchemy.text(
            "ALTER TABLE backup_jobs "
            "ADD COLUMN IF NOT EXISTS scheduled BOOLEAN NOT NULL DEFAULT FALSE"
        ))
        await conn.execute(sqlalchemy.text(
            "ALTER TABLE backup_jobs "
            "ADD COLUMN IF NOT EXISTS has_checksums BOOLEAN NOT NULL DEFAULT FALSE"
        ))
        await conn.execute(sqlalchemy.text(
            "ALTER TABLE backup_jobs "
            "ADD COLUMN IF NOT EXISTS checked_at DATETIME"
        ))
        await conn.execute(sqlalchemy.text(
            "ALTER TABLE backup_jobs "
            "ADD COLUMN IF NOT EXISTS damage VARCHAR(1024)"
        ))
        await conn.execute(sqlalchemy.text(
            "INSERT IGNORE INTO general_settings (`key`, `value`, `description`) VALUES "
            "('backup_check_days', '7', "
            "'Check stored backups for damage every this many days (0 = never)')"
        ))
        await conn.execute(sqlalchemy.text(
            "ALTER TABLE backup_targets "
            "ADD COLUMN IF NOT EXISTS host_key TEXT"
        ))
        await conn.execute(sqlalchemy.text(
            "ALTER TABLE backup_targets "
            "ADD COLUMN IF NOT EXISTS app_backup_at DATETIME"
        ))
        await conn.execute(sqlalchemy.text(
            "ALTER TABLE backup_targets "
            "ADD COLUMN IF NOT EXISTS app_backup_error VARCHAR(1024)"
        ))
        await conn.execute(sqlalchemy.text(
            "INSERT IGNORE INTO general_settings (`key`, `value`, `description`) VALUES "
            "('app_backup_keep', '30', "
            "'Daily copies of this application''s own database to keep on each backup target (0 = make none)')"
        ))
        for column in ("last_full_start", "last_full_end"):
            await conn.execute(sqlalchemy.text(
                "ALTER TABLE vm_backup_assignments "
                f"ADD COLUMN IF NOT EXISTS {column} DATETIME"
            ))
        await conn.execute(sqlalchemy.text(
            "INSERT IGNORE INTO general_settings (`key`, `value`, `description`) VALUES "
            "('smtp_verify_certificate', 'true', "
            "'Check the certificate of the mail server. Turn off only for your own server with a self-signed one')"
        ))
        await conn.execute(sqlalchemy.text(
            "INSERT IGNORE INTO general_settings (`key`, `value`, `description`) VALUES "
            "('daily_summary', 'true', "
            "'Email a daily summary of the backups to everyone who gets alerts by email'), "
            "('daily_summary_time', '08:00', 'Time of day to send the daily summary')"
        ))
        for column in ("restore_tested_at DATETIME", "restore_test_ok BOOLEAN",
                       "restore_test_text VARCHAR(1024)", "restore_test_job_id INT"):
            await conn.execute(sqlalchemy.text(
                f"ALTER TABLE vm_backup_assignments ADD COLUMN IF NOT EXISTS {column}"
            ))
        await conn.execute(sqlalchemy.text(
            "INSERT IGNORE INTO general_settings (`key`, `value`, `description`) VALUES "
            "('restore_test', 'false', "
            "'Test regularly that backups can be restored: into a temporary VM without a network, deleted afterwards'), "
            "('restore_test_days', '7', 'Days between restore tests. Each one tests the VM tested longest ago')"
        ))
