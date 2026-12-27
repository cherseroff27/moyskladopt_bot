"""Exercise Windows' TCP socketpair fallback on every test platform."""
import asyncio
import socket
import unittest
from unittest.mock import ANY, Mock, patch

from run_tests import network_boundary


class WindowsNetworkBoundaryTests(unittest.TestCase):
    def test_fallback_socketpair_passes_data(self):
        for database in (False, True):
            with self.subTest(database=database), \
                 patch.object(socket, "socketpair", socket._fallback_socketpair), \
                 network_boundary(database=database):
                left, right = socket.socketpair()
                with left, right:
                    left.settimeout(2)
                    right.settimeout(2)
                    left.sendall(b"asyncio-wakeup")
                    self.assertEqual(right.recv(32), b"asyncio-wakeup")
                    right.sendall(b"response")
                    self.assertEqual(left.recv(32), b"response")

    def test_asyncio_starts_and_closes_with_windows_socketpair(self):
        async def operation():
            await asyncio.sleep(0)
            return 42

        for database in (False, True):
            with self.subTest(database=database), \
                 patch.object(socket, "socketpair", socket._fallback_socketpair), \
                 network_boundary(database=database):
                self.assertEqual(asyncio.run(operation()), 42)

    def test_ordinary_loopback_connections_stay_blocked_after_pair_creation(self):
        for database in (False, True):
            with self.subTest(database=database), \
                 patch.object(socket, "socketpair", socket._fallback_socketpair), \
                 network_boundary(database=database):
                left, right = socket.socketpair()
                left.close()
                right.close()
                for method in ("connect", "connect_ex"):
                    with socket.socket() as sock, self.assertRaisesRegex(RuntimeError, "сетевое"):
                        getattr(sock, method)(("127.0.0.1", 443))

    def test_socketpair_exception_does_not_leave_loopback_permission_enabled(self):
        with patch.object(socket, "socketpair", side_effect=OSError("pair failed")), network_boundary():
            with self.assertRaisesRegex(OSError, "pair failed"):
                socket.socketpair()
            with socket.socket() as sock, self.assertRaisesRegex(RuntimeError, "сетевое"):
                sock.connect(("127.0.0.1", 443))

    def test_external_connection_is_blocked_even_inside_pair_creation(self):
        def pair_attempts_external_connection():
            with socket.socket() as sock:
                sock.connect(("198.51.100.1", 443))

        with patch.object(socket, "socketpair", pair_attempts_external_connection), network_boundary():
            with self.assertRaisesRegex(RuntimeError, "сетевое"):
                socket.socketpair()

    def test_nested_boundaries_restore_all_socket_functions(self):
        original = (socket.socket.connect, socket.socket.connect_ex, socket.socketpair)
        with patch.object(socket, "socketpair", socket._fallback_socketpair):
            with network_boundary(), network_boundary(database=True):
                left, right = socket.socketpair()
                left.close()
                right.close()
        self.assertEqual((socket.socket.connect, socket.socket.connect_ex, socket.socketpair), original)

    def test_database_allowlist_is_not_expanded(self):
        connect = Mock(return_value=0)
        connect_ex = Mock(return_value=0)
        with patch.object(socket.socket, "connect", connect), \
             patch.object(socket.socket, "connect_ex", connect_ex), \
             network_boundary(database=True):
            for method in ("connect", "connect_ex"):
                with socket.socket() as sock:
                    getattr(sock, method)(("127.0.0.1", 55432))
                    for address in (("127.0.0.1", 5432), ("127.0.0.1", 443), ("198.51.100.1", 55432)):
                        with self.subTest(method=method, address=address), self.assertRaises(RuntimeError):
                            getattr(sock, method)(address)
        connect.assert_called_once_with(ANY, ("127.0.0.1", 55432))
        connect_ex.assert_called_once_with(ANY, ("127.0.0.1", 55432))
