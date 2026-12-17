"""Eltek Flatpack2 CAN protocol codec (pure: no IO, no clock).

See docs/ARCHITECTURE.md section 3.1 and docs/PROTOCOL.md.
"""
from dataclasses import dataclass


@dataclass(frozen=True)
class Frame:
    """A 29-bit extended CAN frame."""

    can_id: int
    data: bytes
