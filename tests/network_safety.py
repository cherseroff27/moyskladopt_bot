"""Network limits shared by the test runner and its regression tests."""
from contextlib import contextmanager
from contextvars import ContextVar
import socket
from unittest.mock import patch

# A synchronous socketpair call needs a loopback TCP connection on Windows.
# ContextVar keeps this short-lived permission local to its execution context.
_creating_socketpair = ContextVar("ecz_creating_test_socketpair", default=False)


@contextmanager
def network_boundary(*, database=False):
    connect = socket.socket.connect
    connect_ex = socket.socket.connect_ex
    original_socketpair = socket.socketpair

    def guarded(original):
        def call(sock, address):
            internal_pair = (
                _creating_socketpair.get()
                and sock.family in (socket.AF_INET, socket.AF_INET6)
                and isinstance(address, tuple) and len(address) >= 2
                and address[0] in {"127.0.0.1", "::1"}
            )
            test_database = (
                database and isinstance(address, tuple) and len(address) >= 2
                and address[0] in {"localhost", "127.0.0.1", "::1"}
                and address[1] == 55432
            )
            if not (internal_pair or test_database):
                raise RuntimeError("Тест попытался открыть запрещённое сетевое соединение")
            return original(sock, address)
        return call

    def internal_socketpair(*args, **kwargs):
        token = _creating_socketpair.set(True)
        try:
            return original_socketpair(*args, **kwargs)
        finally:
            _creating_socketpair.reset(token)

    with patch("socket.socket.connect", guarded(connect)), \
         patch("socket.socket.connect_ex", guarded(connect_ex)), \
         patch("socket.socketpair", internal_socketpair):
        yield
