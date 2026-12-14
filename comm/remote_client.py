"""Compatibility shim — use ``comm.ssh`` instead.

Kept so older imports and DUT uploads of ``remote_client.py`` still work.
"""
try:
    from .ssh import *  # noqa: F401,F403
    from .ssh import SSHClient, ssh_client  # noqa: F401
except ImportError:  # DUT flat layout: /home/remote_client.py
    from ssh import *  # noqa: F401,F403
    from ssh import SSHClient, ssh_client  # noqa: F401
