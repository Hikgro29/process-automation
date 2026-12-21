"""What the commands of the simulator share.

positive_int lived in simulator.backfill. The partner history and the live
mode need it too, and simulator.backfill imports the Players history, which
imports the partner history: here nobody imports a command module for it.
"""

from __future__ import annotations

import argparse


def positive_int(text: str) -> int:
    """argparse type: a whole number of 1 or more."""
    try:
        value = int(text)
    except ValueError:
        value = 0
    if value < 1:
        raise argparse.ArgumentTypeError(
            f"must be a whole number of 1 or more, got {text!r}"
        )
    return value
