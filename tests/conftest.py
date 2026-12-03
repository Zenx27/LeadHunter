"""Общие ограничения offline-тестов."""

import socket

import pytest


@pytest.fixture(autouse=True)
def block_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Запретить подключения и DNS в процессе pytest; сеть нужно мокировать."""

    def fail(*args: object, **kwargs: object) -> None:
        raise AssertionError("Реальная сеть запрещена в offline-тестах")

    monkeypatch.setattr(socket.socket, "connect", fail)
    monkeypatch.setattr(socket.socket, "connect_ex", fail)
    monkeypatch.setattr(socket, "create_connection", fail)
    monkeypatch.setattr(socket, "getaddrinfo", fail)
