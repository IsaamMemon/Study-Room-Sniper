"""A console-only sink for demonstrating email alerts locally."""

from __future__ import annotations

import sys
from typing import TextIO

from .dispatcher import EmailMessage


class ConsoleEmailSink:
    """Record and display messages without sending real email.

    The returned status is ``simulated``. It must not be counted as provider
    acceptance for QR-01 or represented to a student as a delivered email.
    """

    def __init__(self, stream: TextIO | None = None) -> None:
        self.messages: list[EmailMessage] = []
        self._stream = stream

    def send(self, message: EmailMessage) -> str:
        self.messages.append(message)
        target = sys.stdout if self._stream is None else self._stream
        print("--- SIMULATED EMAIL (not sent) ---", file=target)
        print(f"To: {message.recipient}", file=target)
        print(f"Subject: {message.subject}", file=target)
        print(file=target)
        print(message.body, file=target)
        print("--- END SIMULATED EMAIL ---", file=target)
        return "simulated"
