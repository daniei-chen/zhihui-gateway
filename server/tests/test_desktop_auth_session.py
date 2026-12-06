from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from server import config, db
from server.main import app


class DesktopSessionTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.data_dir = self.root / 'data'
        self.data_dir.mkdir()
        self.users_file = self.data_dir / 'users.json'
        self.challenge_file = self.data_dir / 'desktop-bootstrap.token'
        self.patches = [
            patch.object(config, 'DATA_DIR', self.data_dir),
            patch.object(config, 'DB_PATH', self.data_dir / 'manager.db'),
            patch.object(config, 'USERS_FILE', self.users_file),
            patch.object(db, '_conn', None),
        ]
        for item in self.patches:
            item.start()
            self.addCleanup(item.stop)
        transport = httpx.ASGITransport(app=app)
        self.client = httpx.AsyncClient(transport=transport, base_url='http://127.0.0.1:43121')
        self.addAsyncCleanup(self.client.aclose)

    async def asyncTearDown(self) -> None:
        if db._conn is not None:
            db._conn.close()
            db._conn = None
        self.temp_dir.cleanup()

    async def test_browser_origin_cannot_exchange_a_desktop_session(self) -> None:
        challenge = 'a' * 64
        self.challenge_file.write_text(challenge, encoding='ascii')

        response = await self.client.post(
            '/api/desktop/session',
            headers={
                'X-Zhihui-Desktop-Bootstrap': challenge,
                'Origin': 'https://attacker.example',
            },
        )

        self.assertEqual(response.status_code, 403)
        self.assertTrue(self.challenge_file.exists())
        self.assertNotIn(config.COOKIE_NAME, response.headers.get('set-cookie', ''))

    async def test_valid_local_challenge_creates_a_normal_admin_session_once(self) -> None:
        challenge = 'b' * 64
        self.challenge_file.write_text(challenge, encoding='ascii')

        response = await self.client.post(
            '/api/desktop/session',
            headers={'X-Zhihui-Desktop-Bootstrap': challenge},
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(self.challenge_file.exists())
        identity = await self.client.get('/api/me')
        self.assertEqual(identity.status_code, 200)
        self.assertEqual(identity.json(), {'username': 'admin', 'role': 'admin'})

        repeated = await self.client.post(
            '/api/desktop/session',
            headers={'X-Zhihui-Desktop-Bootstrap': challenge},
        )
        self.assertEqual(repeated.status_code, 403)

    async def test_remote_peer_cannot_exchange_a_desktop_session(self) -> None:
        challenge = 'c' * 64
        self.challenge_file.write_text(challenge, encoding='ascii')
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=('192.0.2.10', 4321)),
            base_url='http://127.0.0.1:43121',
        )
        self.addAsyncCleanup(client.aclose)

        response = await client.post(
            '/api/desktop/session',
            headers={'X-Zhihui-Desktop-Bootstrap': challenge},
        )

        self.assertEqual(response.status_code, 403)
        self.assertTrue(self.challenge_file.exists())


if __name__ == '__main__':
    unittest.main()
