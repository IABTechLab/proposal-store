"""Sending email, for sign-in codes and a buyer's copy of a deal. Plain text over the publisher's own SMTP."""

from __future__ import annotations

import asyncio
import smtplib
import ssl
from collections.abc import Awaitable, Callable
from email.message import EmailMessage

from .config import Settings

SendMail = Callable[[str, str, str], Awaitable[None]]  # to, subject, text
LOCAL = ("localhost", "127.0.0.1")


def smtp(settings: Settings) -> SendMail | None:
    """None when no mail server is set."""
    host = settings.smtp_host
    if not host:
        return None
    if not settings.mail_from:
        raise ValueError("mail_from must be set to send email")

    def send(to: str, subject: str, text: str) -> None:
        message = EmailMessage()
        message["From"], message["To"], message["Subject"] = settings.mail_from, to, subject
        message.set_content(text)
        secure = ssl.create_default_context()
        if settings.smtp_port == 465:
            server: smtplib.SMTP = smtplib.SMTP_SSL(host, 465, timeout=15, context=secure)
        else:
            server = smtplib.SMTP(host, settings.smtp_port, timeout=15)
        with server:
            if settings.smtp_port != 465 and host not in LOCAL:
                server.starttls(context=secure)  # raises rather than send a code in the clear
            if settings.smtp_user:
                server.login(settings.smtp_user, settings.smtp_password)
            server.send_message(message, to_addrs=[to])  # never whoever the header can be read to name

    async def later(to: str, subject: str, text: str) -> None:
        await asyncio.to_thread(send, to, subject, text)

    return later
