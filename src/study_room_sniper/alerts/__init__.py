"""Local alert formatting and delivery adapters."""

from .dispatcher import EmailMessage, build_email
from .email_adapter import ConsoleEmailSink

__all__ = ["ConsoleEmailSink", "EmailMessage", "build_email"]
