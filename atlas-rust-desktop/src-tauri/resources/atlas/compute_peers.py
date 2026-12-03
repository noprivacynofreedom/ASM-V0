"""Public stand-in: model requests always go to the local llama-swap.

The real module is not part of the public build. Standard library only.
"""

STUB = True
_NO = "Compute sharing is not included in the public build"


def headers_for(host, port, headers):
    return dict(headers)


def route(model):
    return None, None, None


def mark_peer_ok(host, port):
    pass


def mark_peer_failed(host, port):
    pass


def list_peers():
    return []


def unload_all():
    return []


def peers_status():
    return {"ok": True, "peers": [], "note": _NO}


def test_url(url, name="", api_key=""):
    raise ValueError(_NO)


def remove_peer(name):
    raise ValueError(_NO)


def save_swarm_model_routes(routes):
    raise ValueError(_NO)


def save_peer(name, url, models, api_key=""):
    raise ValueError(_NO)
