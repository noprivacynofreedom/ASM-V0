"""Public stand-in: headless development is not available.

The real module is not part of the public build. Standard library only.
"""

STUB = True
_NO = {"ok": False, "error": "Headless development is not included in the public build"}


def _no(*args, **kwargs):
    return dict(_NO)


status = preflight = start = stop = save_settings = add_item = set_item = _no
decide_package = dismiss_queued = start_update = _no


def package_text(package_id, name):
    return None


def load_settings():
    return {}


def find_repo(settings):
    return None


def backlog(repo, reseed=True):
    return []


def chat_started():
    pass


def chat_finished():
    pass
