"""Общие ограничения offline-тестов."""

import socket
import os

import pytest


@pytest.fixture(autouse=True)
def block_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Запретить подключения и DNS в процессе pytest; сеть нужно мокировать."""

    def fail(*args: object, **kwargs: object) -> None:
        raise AssertionError("Реальная сеть запрещена в offline-тестах")

    original_connect = socket.socket.connect
    if os.name == "nt":
        def local_socketpair():
            # asyncio на Windows использует TCP для собственного socketpair.
            # Разрешён только этот внутренний канал к созданному здесь listener;
            # любые обычные connect/DNS, включая loopback, остаются запрещены.
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
                listener.bind(("127.0.0.1", 0))
                listener.listen(1)
                listener.settimeout(5)
                client = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                try:
                    client.settimeout(5)
                    original_connect(client, listener.getsockname())
                    server, _ = listener.accept()
                    client.settimeout(None)
                    return server, client
                except BaseException:
                    client.close()
                    raise
        monkeypatch.setattr(socket, "socketpair", local_socketpair)
    monkeypatch.setattr(socket.socket, "connect", fail)
    monkeypatch.setattr(socket.socket, "connect_ex", fail)
    monkeypatch.setattr(socket, "create_connection", fail)
    monkeypatch.setattr(socket, "getaddrinfo", fail)
