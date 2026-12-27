"""Подписанный вход, локальный одноразовый вход и HTTP-граница операций."""
import hashlib
import hmac
import json
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlencode


from app.web.classification_app import build_app
from app.web.classification_auth import Sessions, verify_init_data
from app.services import product_classification_service as service


def signed(token, actor=7001, when=None):
    fields = {'auth_date': str(int(time.time()) if when is None else when),
              'user': json.dumps({'id': actor}, separators=(',', ':'))}
    secret = hmac.new(b'WebAppData', token.encode(), hashlib.sha256).digest()
    data = '\n'.join(f'{key}={value}' for key, value in sorted(fields.items()))
    fields['hash'] = hmac.new(secret, data.encode(), hashlib.sha256).hexdigest()
    return urlencode(fields)


class AuthTests(unittest.TestCase):
    def test_staff_members_can_classify_without_bot_admin_permissions(self):
        from types import SimpleNamespace
        with patch.object(service, 'settings', SimpleNamespace(classification_staff=frozenset({7002}))), \
                patch.object(service, 'is_admin', return_value=False):
            service.require_classification_admin(7002)
            with self.assertRaises(PermissionError):
                service.require_classification_admin(7003)

    def test_telegram_signature_expiry_duplicate_and_permission(self):
        with patch('app.web.classification_auth.require_classification_admin', side_effect=lambda actor: None if actor == 7001 else (_ for _ in ()).throw(PermissionError())):
            raw = signed('unit-only', when=1000)
            self.assertEqual(verify_init_data(raw, 'unit-only', now=1050), 7001)
            for bad in [raw.replace('7001', '7002'), raw + '&user=x', signed('other', when=1000)]:
                with self.subTest(bad=bad), self.assertRaises(PermissionError):
                    verify_init_data(bad, 'unit-only', now=1050)
            with self.assertRaises(PermissionError):
                verify_init_data(raw, 'unit-only', now=1700)
            with self.assertRaises(PermissionError):
                verify_init_data(signed('unit-only', actor=8001, when=1000), 'unit-only', now=1050)


class SessionAndRoutesTests(unittest.TestCase):
    def test_one_time_session_expiry_and_routes(self):
        with patch('app.web.classification_auth.require_classification_admin', return_value=None):
            sessions = Sessions()
            token = sessions.issue(7001)
            self.assertEqual(sessions.get(token), 7001)
            self.assertEqual(len(token) >= 32, True)
            with self.assertRaises(PermissionError):
                sessions.get('unknown')
            with patch('app.web.classification_auth.time.time', return_value=time.time() + 9 * 3600):
                with self.assertRaises(PermissionError):
                    sessions.get(token)
        app = build_app(sessions=sessions, token='unit-only')
        paths = {resource.canonical for resource in app.router.resources()}
        self.assertIn('/api/login', paths)
        self.assertIn('/api/items/{item_id}', paths)
        self.assertIn('/api/items/{item_id}/history', paths)
