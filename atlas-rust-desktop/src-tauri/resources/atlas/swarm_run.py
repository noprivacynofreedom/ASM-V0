"""Public stand-in: /swarm is not available.

The real module is not part of the public build. Standard library only.
"""

STUB = True


def pipeline_wanted(mode):
    return False


def start(*args, **kwargs):
    raise RuntimeError("/swarm is not included in the public build")


def live_get(conversation, stage):
    return None
