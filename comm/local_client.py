"""Compatibility shim — use ``comm.ssh_ops`` instead.

Kept so older imports and DUT uploads of ``local_client.py`` still work.
"""
try:
    from .ssh_ops import *  # noqa: F401,F403
except ImportError:  # DUT flat layout: /home/local_client.py
    from ssh_ops import *  # noqa: F401,F403
