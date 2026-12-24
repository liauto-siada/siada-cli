"""Reject connections except socketpair's own thread-local loopback IPC."""

import ipaddress
import socket
import threading


# Nested guards must recognize the same narrow IPC operation.
_pair_scope = threading.local()


def install_network_guard(monkeypatch, attempts=None, *, on_reject=None):
    native_pair = socket.socketpair
    native_connect = socket.socket.connect
    native_connect_ex = socket.socket.connect_ex
    scope = _pair_scope

    def pair_address(address):
        if not getattr(scope, "in_pair", False) or not isinstance(address, tuple) or len(address) < 2:
            return False
        try:
            return isinstance(address[0], str) and ipaddress.ip_address(address[0]).is_loopback
        except ValueError:
            return False

    def reject():
        if on_reject is not None:
            on_reject()
        if attempts is not None:
            attempts.append(True)
        raise RuntimeError("Session baseline must not access the network")

    def connect(sock, address):
        if pair_address(address):
            return native_connect(sock, address)
        reject()

    def connect_ex(sock, address):
        if pair_address(address):
            return native_connect_ex(sock, address)
        reject()

    def create_connection(*args, **kwargs):
        reject()

    def socketpair(*args, **kwargs):
        previous = getattr(scope, "in_pair", False)
        scope.in_pair = True
        try:
            return native_pair(*args, **kwargs)
        finally:
            scope.in_pair = previous

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
    monkeypatch.setattr(socket, "create_connection", create_connection)
    monkeypatch.setattr(socket, "socketpair", socketpair)