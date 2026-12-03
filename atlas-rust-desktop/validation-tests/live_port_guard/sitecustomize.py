"""Child Python processes of a test run load the socket guard through this file.

Python imports `sitecustomize` at start when this folder is on PYTHONPATH. `atlas_socket_guard.install()`
puts it there for the children of a test run. Nothing happens unless ATLAS_SOCKET_GUARD=1.
A guard that fails to load is never silent: the child says so on stderr and exits with code 1.
"""
import os
import sys

if os.environ.get("ATLAS_SOCKET_GUARD") == "1":
    try:
        import atlas_socket_guard

        atlas_socket_guard.install(patch_unittest=False)
    except BaseException as exc:  # noqa: BLE001 - a guard that did not load must not run silently
        sys.stderr.write("SOCKET GUARD NOT LOADED in this process (%s). Refusing to run.\n" % exc)
        sys.stderr.flush()
        os._exit(1)
