"""Socketpair IPC stays usable while ordinary and other-thread connections fail."""

import socket
import threading

import pytest

from tests.session.baseline.network_guard import install_network_guard


def tcp_pair():
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    client = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        client.connect(listener.getsockname())
        server, _ = listener.accept()
        return server, client
    except BaseException:
        client.close()
        raise
    finally:
        listener.close()


def test_socketpair_fallback_uses_real_loopback_without_general_allowance(monkeypatch):
    attempts = []
    monkeypatch.setattr(socket, "socketpair", tcp_pair)
    install_network_guard(monkeypatch, attempts)
    server, client = socket.socketpair()
    try:
        client.sendall(b"ipc")
        assert server.recv(3) == b"ipc"
    finally:
        server.close()
        client.close()
    assert not attempts
    with socket.socket() as ordinary:
        with pytest.raises(RuntimeError, match="must not access the network"):
            ordinary.connect(("127.0.0.1", 1))
        with pytest.raises(RuntimeError, match="must not access the network"):
            ordinary.connect_ex(("198.51.100.1", 443))
    with pytest.raises(RuntimeError, match="must not access the network"):
        socket.create_connection(("127.0.0.1", 1))
    assert len(attempts) == 3


def test_socketpair_scope_never_allows_connections_from_another_thread(monkeypatch):
    errors = []

    def pair_with_worker():
        def attempt():
            try:
                with socket.socket() as ordinary:
                    ordinary.connect(("127.0.0.1", 1))
            except RuntimeError as error:
                errors.append(type(error).__name__)
        worker = threading.Thread(target=attempt)
        worker.start()
        worker.join(2)
        assert not worker.is_alive()
        return tcp_pair()

    attempts = []
    monkeypatch.setattr(socket, "socketpair", pair_with_worker)
    install_network_guard(monkeypatch, attempts)
    server, client = socket.socketpair()
    server.close()
    client.close()
    assert errors == ["RuntimeError"] and len(attempts) == 1


def test_failed_socketpair_restores_the_connection_block(monkeypatch):
    def fail_pair():
        raise OSError("synthetic socketpair failure")
    attempts = []
    monkeypatch.setattr(socket, "socketpair", fail_pair)
    install_network_guard(monkeypatch, attempts)
    with pytest.raises(OSError):
        socket.socketpair()
    with socket.socket() as ordinary:
        with pytest.raises(RuntimeError):
            ordinary.connect(("127.0.0.1", 1))
    assert attempts == [True]


def test_nested_guards_share_only_socketpair_permission(monkeypatch):
    outer, inner = [], []
    install_network_guard(monkeypatch, outer)
    with monkeypatch.context() as patch:
        patch.setattr(socket, "socketpair", tcp_pair)
        install_network_guard(patch, inner)
        server, client = socket.socketpair()
        server.close()
        client.close()
        assert not outer and not inner
    with socket.socket() as ordinary:
        with pytest.raises(RuntimeError):
            ordinary.connect(("127.0.0.1", 1))
    assert outer == [True]