"""Public stand-in: the development cycle is not available.

The real module is not part of the public build. Standard library only.
"""

STUB = True
_NO = {"ok": False, "cycle": None, "error": "The development cycle is not included in the public build"}


def get_agent_context():
    return ""


def get_status():
    return dict(_NO)


def start_cycle():
    return dict(_NO)


def submit_feedback(payload):
    return dict(_NO)
