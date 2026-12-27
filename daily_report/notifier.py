"""Email delivery for the daily report.

Uses the existing SMTP_* / MAIL_FROM / MAIL_TO environment conventions, but
does NOT reuse daily_holdings.notifier (which fixes CSV attachments).  The
full report is attached as a self-contained HTML file; the email body is a
static Chinese overview with a plain-text alternative.  Recipients and secrets
are never logged in clear text.  Plain/unencrypted SMTP is refused, SMTP_USER
is required, and an ambiguous failure during/after ``send_message`` is raised
as :class:`AmbiguousSendError` so callers do not blindly retry and duplicate
mail.
"""

from __future__ import annotations

import html
import logging
import smtplib
import ssl
import time
from email.message import EmailMessage
from email.utils import make_msgid
from pathlib import Path
from typing import Any, Callable

from daily_report.config import Settings, redact_sensitive

logger = logging.getLogger("daily_report")


class AmbiguousSendError(RuntimeError):
    """The SMTP send may have been accepted (lost response/timeout/disconnect)."""


def build_message(
    settings: Settings,
    *,
    subject: str,
    html_body: str,
    text_body: str,
    attachment_path: str | Path | None = None,
) -> EmailMessage:
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = settings.mail_from or ""
    recipients = list(settings.mail_to)
    if len(recipients) > 1:
        # Avoid exposing the recipient list to each recipient.
        msg["To"] = settings.mail_from or ""
        msg["Bcc"] = ", ".join(recipients)
    else:
        msg["To"] = ", ".join(recipients)
    msg["Auto-Submitted"] = "auto-generated"
    msg["X-Auto-Response-Suppress"] = "All"
    msg["Message-ID"] = make_msgid(domain="daily-report.local")

    msg.set_content(text_body or "本邮件请使用支持HTML的客户端查看。")
    msg.add_alternative(html_body, subtype="html")

    if attachment_path:
        path = Path(attachment_path)
        data = path.read_bytes()
        msg.add_attachment(
            data,
            maintype="text",
            subtype="html",
            filename=path.name,
            params={"charset": "utf-8"},
        )
    return msg


def _is_ambiguous_send_error(exc: BaseException) -> bool:
    """Errors during send_message that may occur after server acceptance.

    A definite SMTP reply (recipients refused / data rejected / auth error) is
    a safe failure; a disconnect/timeout/connection reset may happen after the
    server accepted DATA, so it must not be retried blindly.
    """
    if isinstance(exc, smtplib.SMTPException):
        return isinstance(exc, smtplib.SMTPServerDisconnected)
    return isinstance(exc, (TimeoutError, ConnectionError, OSError))


def _close_client(client: Any) -> None:
    try:
        if hasattr(client, "quit"):
            client.quit()
        elif hasattr(client, "close"):
            client.close()
        elif hasattr(client, "__exit__"):
            client.__exit__(None, None, None)
    except Exception:  # noqa: BLE001 - closing after success must not fail send
        pass


def _smtp_send(
    msg: EmailMessage,
    settings: Settings,
    smtp_factory: Callable[..., Any] | None,
) -> None:
    security = (settings.smtp_security or "").lower()
    if security not in ("ssl", "starttls"):
        raise RuntimeError("拒绝不安全SMTP模式(禁止plain/无加密)")
    if not (settings.smtp_user and settings.smtp_pass):
        raise RuntimeError("缺少SMTP_USER/SMTP_PASS，拒绝发送")
    if smtp_factory is None and (settings.simulated_time or settings.fixture_dir):
        raise RuntimeError("离线夹具/模拟时间禁止真实SMTP")

    context = ssl.create_default_context()
    if smtp_factory is not None:
        client = smtp_factory(
            settings.smtp_host, settings.smtp_port, timeout=settings.smtp_timeout
        )
    elif security == "ssl":
        client = smtplib.SMTP_SSL(
            settings.smtp_host,
            settings.smtp_port,
            context=context,
            timeout=settings.smtp_timeout,
        )
    else:
        client = smtplib.SMTP(
            settings.smtp_host, settings.smtp_port, timeout=settings.smtp_timeout
        )

    entered = client
    try:
        if hasattr(client, "__enter__"):
            candidate = client.__enter__()
            if candidate is not None:
                entered = candidate
        if security == "starttls":
            entered.starttls(context=context)
        entered.login(settings.smtp_user, settings.smtp_pass)
        try:
            entered.send_message(msg)
        except Exception as exc:  # noqa: BLE001
            if _is_ambiguous_send_error(exc):
                raise AmbiguousSendError(
                    f"发送响应丢失/状态不确定: {type(exc).__name__}"
                ) from exc
            raise
    finally:
        _close_client(entered)


def send_email(
    settings: Settings,
    *,
    subject: str,
    html_body: str,
    text_body: str,
    attachment_path: str | Path | None = None,
    smtp_factory: Callable[..., Any] | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> str:
    """Send one message and return Message-ID. Raises RuntimeError on failure."""
    if (settings.smtp_security or "").lower() not in ("ssl", "starttls"):
        raise RuntimeError("拒绝不安全SMTP模式(禁止plain/无加密)")
    if not (settings.mail_from and settings.smtp_user and settings.smtp_pass and settings.mail_to):
        raise RuntimeError("邮件配置不全(SMTP_USER/SMTP_PASS/MAIL_FROM/MAIL_TO)")
    if smtp_factory is None and (settings.simulated_time or settings.fixture_dir):
        raise RuntimeError("离线夹具/模拟时间禁止真实SMTP")
    msg = build_message(
        settings,
        subject=subject,
        html_body=html_body,
        text_body=text_body,
        attachment_path=attachment_path,
    )
    last_err: Exception | None = None
    retries = max(1, int(settings.smtp_retries))
    for attempt in range(1, retries + 1):
        try:
            logger.info(
                "发送邮件(第%d次) 收件人数=%d 目标=%s",
                attempt,
                len(settings.mail_to),
                settings.masked_recipients(),
            )
            _smtp_send(msg, settings, smtp_factory)
            logger.info("邮件发送成功 Message-ID=%s", msg.get("Message-ID"))
            return str(msg.get("Message-ID"))
        except AmbiguousSendError as exc:
            # Never blindly retry after the message may have been accepted.
            logger.warning("邮件发送结果不确定，停止重试: %s", type(exc).__name__)
            raise
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            logger.warning(
                "邮件发送失败(第%d次): %s", attempt, type(exc).__name__
            )
            if attempt < retries:
                sleep(float(attempt))
    raise RuntimeError(f"邮件最终发送失败: {type(last_err).__name__}") from last_err


def send_alert(
    settings: Settings,
    *,
    report_date: str,
    reason: str,
    smtp_factory: Callable[..., Any] | None = None,
) -> str:
    safe_reason = redact_sensitive(reason or "未知错误", settings)[:800]
    subject = f"【日报告警】{report_date} 运行异常"
    html_reason = html.escape(safe_reason)
    html_body = (
        "<html><head><meta charset='utf-8'></head><body style=\"font-family:Arial,'Microsoft YaHei',sans-serif;font-size:14px\">"
        f"<p><b>每日报告运行异常/暂停</b></p><p>报告日：{html.escape(str(report_date))}</p>"
        f"<pre style='background:#f6f6f6;padding:8px;white-space:pre-wrap'>{html_reason}</pre>"
        "<p style='color:#666;font-size:12px'>本告警按报告日去重，不包含密钥或收件人明文。</p></body></html>"
    )
    text_body = f"每日报告运行异常/暂停\n报告日：{report_date}\n\n{safe_reason}\n"
    return send_email(
        settings,
        subject=subject,
        html_body=html_body,
        text_body=text_body,
        attachment_path=None,
        smtp_factory=smtp_factory,
    )
