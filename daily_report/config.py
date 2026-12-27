"""Configuration and safety guards for the daily report.

Environment variables always win over the repository root ``.env``.  Secrets
and recipient addresses are never logged; logs use masked values or hashes.
"""

from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

PACKAGE_DIR = Path(__file__).resolve().parent
REPO_ROOT = PACKAGE_DIR.parent
ROOT_ENV_FILE = REPO_ROOT / ".env"

DEFAULT_MAIL_TO: tuple[str, ...] = ()


def _truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in ("1", "true", "yes", "on")


def _load_root_dotenv() -> None:
    """Load root .env as a fallback only (env vars take precedence)."""
    if _truthy(os.environ.get("DAILY_REPORT_SKIP_DOTENV")):
        return
    if not ROOT_ENV_FILE.is_file():
        return
    try:
        from dotenv import load_dotenv
    except ImportError:  # pragma: no cover - optional at runtime
        return
    load_dotenv(ROOT_ENV_FILE, override=False)


def env_value(key: str, default: str | None = None) -> str | None:
    val = os.environ.get(key)
    if val is None or val == "":
        return default
    return val


def env_bool(key: str, default: bool = False) -> bool:
    val = os.environ.get(key)
    if val is None or val == "":
        return default
    return _truthy(val)


_EMAIL_RE = re.compile(r"([A-Za-z0-9._%+-])[A-Za-z0-9._%+-]*@([A-Za-z0-9.-]+\.[A-Za-z]{2,})")


def redact_sensitive(text: Any, settings: "Settings | None" = None) -> str:
    """Redact email addresses and configured secrets from logs/errors."""
    out = "" if text is None else str(text)
    if settings is not None:
        for secret in (settings.smtp_pass, settings.smtp_user):
            if secret:
                out = out.replace(str(secret), "***")
    out = _EMAIL_RE.sub(lambda m: f"{m.group(1)}***@{m.group(2)}", out)
    return out


def mask_email(address: str) -> str:
    """Return a log-safe mask such as ``a***@example.com``."""
    if not address or "@" not in address:
        return "***"
    local, domain = address.split("@", 1)
    return f"{local[:1]}***@{domain}"


def recipient_hash(recipients: list[str] | tuple[str, ...]) -> str:
    """Non-sensitive stable hash used for per-report-date send dedupe."""
    norm = sorted({r.strip().lower() for r in recipients if r.strip()})
    return hashlib.sha256("\n".join(norm).encode("utf-8")).hexdigest()[:32]


@dataclass
class Settings:
    data_dir: Path
    smtp_host: str = "smtp.qq.com"
    smtp_port: int = 465
    smtp_user: str | None = None
    smtp_pass: str | None = None
    smtp_security: str = "ssl"
    mail_from: str | None = None
    mail_to: tuple[str, ...] = field(default_factory=tuple)
    enable_send: bool = False
    disable_send: bool = False
    allow_multi_recipients: bool = False
    persistence: str = "local"
    private_repo: str | None = None
    skip_dotenv: bool = False
    fixture_dir: Path | None = None
    http_timeout: float = 20.0
    http_retries: int = 2
    smtp_timeout: float = 30.0
    smtp_retries: int = 2
    archive_dir_name: str = "archive"
    wait_max_seconds: float = 900.0
    ai_enabled: bool = False
    log_level: str = "INFO"
    simulated_time: bool = False
    state_branch: str = "daily-report-state"
    state_path: str = "state.json"

    @property
    def archive_dir(self) -> Path:
        # Monthly archives live directly under ~/DailyReport/YYYY-MM/.
        return self.data_dir

    @property
    def db_path(self) -> Path:
        return self.data_dir / "daily_report.sqlite3"

    @property
    def latest_path(self) -> Path:
        return self.data_dir / "latest.html"

    @property
    def index_path(self) -> Path:
        return self.data_dir / "index.html"

    @property
    def lock_dir(self) -> Path:
        return self.data_dir / ".locks"

    @property
    def log_path(self) -> Path:
        return self.data_dir / "run.log"

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.archive_dir.mkdir(parents=True, exist_ok=True)
        self.lock_dir.mkdir(parents=True, exist_ok=True)

    def masked_recipients(self) -> str:
        if not self.mail_to:
            return "(none)"
        return ", ".join(mask_email(a) for a in self.mail_to)

    def recipient_hash(self) -> str:
        return recipient_hash(self.mail_to)

    def to_public_dict(self) -> dict[str, Any]:
        """Safe diagnostic snapshot (no secrets / addresses)."""
        return {
            "data_dir": str(self.data_dir),
            "smtp_host": self.smtp_host,
            "smtp_port": self.smtp_port,
            "smtp_security": self.smtp_security,
            "smtp_user_set": bool(self.smtp_user),
            "smtp_pass_set": bool(self.smtp_pass),
            "mail_from_set": bool(self.mail_from),
            "recipient_count": len(self.mail_to),
            "enable_send": self.enable_send,
            "disable_send": self.disable_send,
            "persistence": self.persistence,
            "private_repo_configured": bool(self.private_repo),
            "in_github_actions": in_github_actions(),
        }


def in_github_actions() -> bool:
    return _truthy(os.environ.get("GITHUB_ACTIONS"))


def _parse_recipients(raw: str | None) -> tuple[str, ...]:
    if not raw:
        return DEFAULT_MAIL_TO
    return tuple(a.strip() for a in raw.split(",") if a.strip())


def _smtp_security(port: int) -> str:
    explicit = (env_value("SMTP_SECURITY", "") or "").strip().lower()
    if explicit in ("ssl", "starttls", "plain"):
        return explicit
    return "ssl" if port == 465 else "starttls"


def load_settings(
    data_dir: str | Path | None = None,
    *,
    skip_dotenv: bool | None = None,
    fixture_dir: str | Path | None = None,
    simulated_time: bool = False,
) -> Settings:
    if skip_dotenv is None:
        skip_dotenv = _truthy(os.environ.get("DAILY_REPORT_SKIP_DOTENV"))
    if not skip_dotenv:
        _load_root_dotenv()

    raw_data_dir = data_dir or env_value("DAILY_REPORT_DATA_DIR") or "~/DailyReport"
    resolved_data_dir = Path(str(raw_data_dir)).expanduser().resolve()
    port = int(env_value("SMTP_PORT", "465") or "465")
    smtp_user = env_value("SMTP_USER")
    mail_from = env_value("MAIL_FROM", smtp_user)
    fixture_raw = fixture_dir or env_value("DAILY_REPORT_FIXTURE_DIR")
    persistence = (env_value("DAILY_REPORT_PERSISTENCE", "local") or "local").strip().lower()
    settings = Settings(
        data_dir=resolved_data_dir,
        smtp_host=env_value("SMTP_HOST", "smtp.qq.com") or "smtp.qq.com",
        smtp_port=port,
        smtp_user=smtp_user,
        smtp_pass=env_value("SMTP_PASS"),
        smtp_security=_smtp_security(port),
        mail_from=mail_from,
        mail_to=_parse_recipients(env_value("MAIL_TO")),
        enable_send=env_bool("DAILY_REPORT_ENABLE_SEND", False),
        disable_send=env_bool("DAILY_REPORT_DISABLE_SEND", False),
        allow_multi_recipients=env_bool("DAILY_REPORT_ALLOW_MULTI_RECIPIENTS", False),
        persistence=persistence,
        private_repo=env_value("DAILY_REPORT_PRIVATE_REPO"),
        skip_dotenv=skip_dotenv,
        fixture_dir=Path(fixture_raw).expanduser().resolve() if fixture_raw else None,
        http_timeout=float(env_value("DAILY_REPORT_HTTP_TIMEOUT", "20") or "20"),
        http_retries=int(env_value("DAILY_REPORT_HTTP_RETRIES", "2") or "2"),
        smtp_timeout=float(env_value("SMTP_TIMEOUT", "30") or "30"),
        smtp_retries=int(env_value("DAILY_REPORT_SMTP_RETRIES", "2") or "2"),
        wait_max_seconds=float(env_value("DAILY_REPORT_WAIT_MAX_SECONDS", "900") or "900"),
        ai_enabled=env_bool("DAILY_REPORT_AI_ENABLED", False),
        log_level=(env_value("DAILY_REPORT_LOG_LEVEL", "INFO") or "INFO").upper(),
        simulated_time=bool(simulated_time),
        state_branch=env_value("DAILY_REPORT_STATE_BRANCH", "daily-report-state") or "daily-report-state",
        state_path=env_value("DAILY_REPORT_STATE_PATH", "state.json") or "state.json",
    )
    return settings


def send_guard(
    settings: Settings,
    *,
    send_requested: bool,
    fixture_dir: str | Path | None = None,
    smtp_factory: Any = None,
    now_utc: Any = None,
    report_date: Any = None,
) -> tuple[bool, str]:
    """Return (allowed, reason) for a real SMTP send.

    Default is preview.  Sending requires BOTH an explicit CLI ``--send`` and
    the environment switch ``DAILY_REPORT_ENABLE_SEND=1``.  Several guards
    prevent accidental delivery when reusing a personal mailbox, running in an
    ephemeral public CI runner without private persistence, or running offline
    fixture/simulated-time paths.  Injected fake SMTP factories are allowed for
    tests without touching real network/SMTP.
    """
    if not send_requested:
        return False, "未显式请求发送(--send),按预览处理"
    if settings.disable_send:
        return False, "DAILY_REPORT_DISABLE_SEND 已开启,禁止发送"
    if not settings.enable_send:
        return False, "未设置 DAILY_REPORT_ENABLE_SEND=1,默认预览不发送"
    if (settings.smtp_security or "").lower() not in ("ssl", "starttls"):
        return False, "拒绝不安全 SMTP 模式(禁止 plain/无加密)"
    if not settings.smtp_user:
        return False, "缺少 SMTP_USER,拒绝发送"
    if not (settings.mail_from and settings.smtp_user and settings.smtp_pass and settings.mail_to):
        return False, "邮件配置不全(SMTP_USER/SMTP_PASS/MAIL_FROM/MAIL_TO),拒绝发送"
    if len(settings.mail_to) > 1 and not settings.allow_multi_recipients:
        return (
            False,
            "MAIL_TO 含多个收件人,为防误发默认拒绝;如确需群发请显式设置 "
            "DAILY_REPORT_ALLOW_MULTI_RECIPIENTS=1(将使用密送)",
        )
    if smtp_factory is None and (
        fixture_dir or settings.fixture_dir or settings.simulated_time
    ):
        return False, "离线夹具/模拟时间/预览模式禁止真实网络与SMTP"
    if now_utc is not None and report_date is not None:
        from daily_report.calendar import schedule_times_utc

        if now_utc < schedule_times_utc(report_date)["deliver"]:
            return False, "08:00(北京时间)前禁止对外发送"
    if in_github_actions():
        cloud_ok = (
            settings.persistence == "github_branch"
            and bool(os.environ.get("GITHUB_TOKEN"))
            and bool(os.environ.get("GITHUB_REPOSITORY"))
            and bool(settings.state_branch)
        )
        private_ok = settings.persistence == "private_git" and bool(settings.private_repo)
        if not (cloud_ok or private_ok):
            return (
                False,
                "GitHub Actions 未配置云端最小去重状态分支(需 DAILY_REPORT_PERSISTENCE=github_branch、"
                "内建 GITHUB_TOKEN 与 GITHUB_REPOSITORY)或私有持久化，拒绝发送",
            )
    return True, "允许发送"


def setup_logging(settings: Settings) -> None:
    import logging

    settings.ensure_dirs()
    root = logging.getLogger("daily_report")
    root.setLevel(getattr(logging, settings.log_level, logging.INFO))
    root.handlers.clear()
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
    stream = logging.StreamHandler()
    stream.setFormatter(fmt)
    file_handler = logging.FileHandler(settings.log_path, encoding="utf-8")
    file_handler.setFormatter(fmt)
    root.addHandler(stream)
    root.addHandler(file_handler)
    root.propagate = False
