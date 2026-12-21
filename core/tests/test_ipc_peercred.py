"""Peer-uid check: getpeereid(2) via ctypes and getsockopt(LOCAL_PEERCRED) on real AF_UNIX sockets."""
from __future__ import annotations

import os
import socket
import sys
import threading

import pytest

from ipc_fakes import sock_path  # noqa: F401  (fixture)
from timmy_core.ipc.server import _getpeereid, _local_peercred, peer_uid

darwin = pytest.mark.skipif(sys.platform != "darwin", reason="macOS peer-credential APIs")


def _connected_pair(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(path))
    srv.listen(1)
    cli = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    t = threading.Thread(target=cli.connect, args=(str(path),))
    t.start()
    conn, _ = srv.accept()
    t.join()
    return srv, cli, conn


def test_peer_uid_of_a_real_connection_is_ours(sock_path):
    srv, cli, conn = _connected_pair(sock_path)
    try:
        assert peer_uid(conn) == os.getuid()      # server side sees the client
        assert peer_uid(cli) == os.getuid()       # and the other way round
    finally:
        for s in (conn, cli, srv):
            s.close()


@darwin
def test_getpeereid_and_local_peercred_agree(sock_path):
    srv, cli, conn = _connected_pair(sock_path)
    try:
        assert _getpeereid(conn.fileno()) == _local_peercred(conn) == os.getuid()
    finally:
        for s in (conn, cli, srv):
            s.close()


@darwin
def test_socketpair_works_too():
    a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        assert _getpeereid(a.fileno()) == os.getuid()
        assert _local_peercred(b) == os.getuid()
    finally:
        a.close(), b.close()


@darwin
def test_getpeereid_on_a_non_socket_raises():
    r, w = os.pipe()
    try:
        with pytest.raises(OSError):
            _getpeereid(r)
    finally:
        os.close(r), os.close(w)


@darwin
def test_unconnected_socket_has_no_peer():
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        with pytest.raises(OSError):
            peer_uid(s)
    finally:
        s.close()
