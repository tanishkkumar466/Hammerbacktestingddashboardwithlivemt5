"""SMTP trade reports. No GUI dependencies and no embedded credentials.

Deployment defaults may use HAMMER_SMTP_HOST, PORT, SECURITY (STARTTLS or
SSL/TLS), USERNAME, PASSWORD, SENDER and RECIPIENT. Client settings are kept
in the existing QSettings store, outside strategy presets and Git.
"""

from __future__ import annotations

import os
import smtplib
import ssl
from dataclasses import dataclass, field
from email.headerregistry import Address
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

DEFAULT_RECIPIENT = "tanishkkumar466@gmail.com"
DEFAULT_SMTP_HOST = "smtp.gmail.com"


@dataclass
class SMTPSettings:
    host: str = ""
    port: int = 587
    security: str = "STARTTLS"
    username: str = ""
    password: str = field(default="", repr=False)
    sender: str = ""
    recipient: str = DEFAULT_RECIPIENT

    def __post_init__(self):
        if self.host.strip().lower() == DEFAULT_SMTP_HOST:
            # Google displays app passwords in groups separated by spaces.
            self.password = "".join(self.password.split())

    def validate(self) -> None:
        if not self.host.strip() or any(c in self.host for c in "\r\n /\\"):
            raise ValueError("Enter a valid SMTP server hostname.")
        if not isinstance(self.port, int) or not 1 <= self.port <= 65535:
            raise ValueError("SMTP port must be between 1 and 65535.")
        if self.security not in ("STARTTLS", "SSL/TLS"):
            raise ValueError("Choose STARTTLS or SSL/TLS for SMTP security.")
        for label, value in (("Sender", self.sender), ("Recipient", self.recipient)):
            try:
                address = Address(addr_spec=value.strip())
                if not address.username or not address.domain or any(c in value for c in "\r\n"):
                    raise ValueError()
            except (ValueError, TypeError, IndexError):
                raise ValueError(f"{label} must be one valid email address.") from None
        if self.host.strip().lower() == DEFAULT_SMTP_HOST and (not self.username or not self.password):
            raise ValueError("Enter your Google App Password once in Notifications → Trade report email settings.")
        if bool(self.username) != bool(self.password):
            raise ValueError("Enter both SMTP username and password, or leave both blank for an authenticated relay.")


def load_settings(settings, cached_password: str = "") -> SMTPSettings:
    """Read per-installation QSettings; environment variables can supply deployment defaults."""
    from API.secret_store import unprotect

    def value(name, default=""):
        return str(settings.value("trade_report_email/" + name,
                                  os.environ.get("HAMMER_SMTP_" + name.upper(), default)) or "")
    try:
        port = int(value("port", "587"))
    except ValueError:
        port = 587
    password = cached_password or os.environ.get("HAMMER_SMTP_PASSWORD", "") or unprotect(value("password_encrypted"))
    host = value("host") or DEFAULT_SMTP_HOST
    sender = value("sender") or DEFAULT_RECIPIENT
    gmail = host.strip().lower() == DEFAULT_SMTP_HOST
    username = value("username") or (sender if gmail else "")
    return SMTPSettings(host=host, port=port, security=value("security", "STARTTLS"),
                        username=username, password=password,
                        sender=sender, recipient=value("recipient", DEFAULT_RECIPIENT))


def save_settings(settings, config: SMTPSettings) -> None:
    """Passwords are saved only through Windows DPAPI, never as plaintext."""
    from API.secret_store import protect
    config.validate()
    for name in ("host", "port", "security", "username", "sender", "recipient"):
        settings.setValue("trade_report_email/" + name, getattr(config, name))
    encrypted = protect(config.password)
    if encrypted:
        settings.setValue("trade_report_email/password_encrypted", encrypted)
    else:
        settings.remove("trade_report_email/password_encrypted")
    settings.sync()


def build_trade_report(config: SMTPSettings, details: str, *, note: str = "", summary: str = "",
                       app_version: str = "") -> EmailMessage:
    config.validate()
    if not details.strip():
        raise ValueError("Trade details are unavailable. Reload the trade before reporting it.")
    message = EmailMessage()
    message["From"] = config.sender.strip()
    message["To"] = config.recipient.strip()
    safe_summary = " ".join(summary.split())[:160]
    message["Subject"] = "Hammer trade report" + (" — " + safe_summary if safe_summary else "")
    message["Date"] = formatdate(localtime=True)
    message["Message-ID"] = make_msgid()
    body = f"Hammer trade inspection report\nApp version: {app_version or 'unknown'}\n"
    if safe_summary:
        body += f"Trade: {safe_summary}\n"
    if note.strip():
        body += "\nClient note:\n" + note.strip()
    body += "\n\nTRADE DETAILS — captured when the email button was clicked\n\n" + details
    message.set_content(body)
    return message


def send_trade_report(config: SMTPSettings, details: str, *, note: str = "", summary: str = "",
                      app_version: str = "", timeout: float = 15.0) -> tuple[bool, str]:
    """Send once. Never retry automatically: an uncertain SMTP response can duplicate mail."""
    try:
        message = build_trade_report(config, details, note=note, summary=summary, app_version=app_version)
        context = ssl.create_default_context()
        if config.security == "SSL/TLS":
            server = smtplib.SMTP_SSL(config.host.strip(), config.port, timeout=timeout, context=context)
        else:
            server = smtplib.SMTP(config.host.strip(), config.port, timeout=timeout)
        with server:
            server.ehlo()
            if config.security == "STARTTLS":
                server.starttls(context=context)
                server.ehlo()
            if config.username:
                server.login(config.username, config.password)
            refused = server.send_message(message)
            if refused:
                return False, "SMTP rejected the report recipient. Check the recipient address and relay permissions."
        return True, "Report accepted by the SMTP server. Inbox delivery may take a moment."
    except smtplib.SMTPAuthenticationError:
        return False, "SMTP authentication failed. Check the username and app password."
    except smtplib.SMTPRecipientsRefused:
        return False, "SMTP rejected the recipient. Check the report email address."
    except ssl.SSLError:
        return False, "SMTP TLS verification failed. Check the server name and security mode."
    except (OSError, smtplib.SMTPException):
        return False, "SMTP connection or sending failed. Delivery is unconfirmed; check the connection and recipient inbox before retrying."
    except ValueError as exc:
        return False, str(exc)
