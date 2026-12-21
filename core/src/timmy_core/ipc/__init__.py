"""IPC front door: the Unix socket the Swift menu-bar app uses to talk to the core.

Protocol: docs/ipc.md. ``timmy-core serve`` runs ``IpcServer``; ``timmy-core client``
uses ``CoreClient``/``run_client``.
"""
from .brokers import IpcBroker, IpcTakeoverBroker
from .client import CoreClient, run_client
from .server import (DEFAULT_IDLE_EXIT_S, DEFAULT_SOCKET, PROTOCOL_VERSION, IpcError, IpcServer, peer_uid,
                     remove_stale_socket)

__all__ = ["IpcServer", "IpcBroker", "IpcTakeoverBroker", "CoreClient", "run_client", "IpcError",
           "PROTOCOL_VERSION", "DEFAULT_SOCKET", "DEFAULT_IDLE_EXIT_S", "peer_uid", "remove_stale_socket"]
