"""Describe the exit status of a child process for error messages."""

import signal


def exit_status(returncode: int | None) -> str:
    """Return ``" (exit code N)"`` or ``" (signal NAME)"`` for a failed process, and ``""`` otherwise.

    A process that a signal ends has no standard error of its own about the cause, so the
    status is the only cause in the message.
    """
    if not returncode:
        return ""
    if returncode > 0:
        return f" (exit code {returncode})"
    try:
        return f" (signal {signal.Signals(-returncode).name})"
    except ValueError:
        return f" (signal {-returncode})"
