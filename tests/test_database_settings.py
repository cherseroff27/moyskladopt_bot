import unittest

from sqlalchemy.engine import make_url

from app.core.config import Settings


class DatabaseSettingsTests(unittest.TestCase):
    def test_database_password_with_url_characters(self):
        password = "p@ss:/?#%word"
        settings = Settings(
            _env_file=None, DB_HOST="localhost", DB_PORT=55432, DB_NAME="bot_test",
            DB_USER="bot_user", DB_PASSWORD=password,
        )
        url = make_url(settings.database_url)
        self.assertEqual(url.password, password)
        self.assertEqual(url.host, "localhost")
        self.assertEqual(url.database, "bot_test")
