"""Console safety for every CLI entry point (Windows and Linux).

A Windows console often uses a legacy code page (cp1252), and printing a character it can't encode
(for example "τ" in the calibration report) raises UnicodeEncodeError and kills the command after
the work is done. Imported by the `app`, `evals`, `seeds` and `discovery` packages: an unencodable
character is replaced instead. The encoding itself is left alone, so pipes and files are unchanged.
"""

from __future__ import annotations

import contextlib
import sys


def make_console_safe() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        # a closed or detached stream (e.g. under some test runners) is left as it is
        with contextlib.suppress(ValueError, OSError):
            reconfigure(errors="replace")
