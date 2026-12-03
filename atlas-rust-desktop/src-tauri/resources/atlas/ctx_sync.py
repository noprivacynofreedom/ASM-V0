"""Public stand-in: shared project notes are not available.

The real module is not part of the public build. Standard library only.
"""

import io

STUB = True


def note(data_dir, project, text, source="", kind="note"):
    # UnsupportedOperation is both an OSError and a ValueError, so every caller handles it.
    raise io.UnsupportedOperation("Shared notes are not included in the public build")


def bridge_memory(data_dir, project, items):
    return 0


def read_log(data_dir, project):
    return []


def store(data_dir, project):
    return ""


def read_context(data_dir, project):
    return ""
