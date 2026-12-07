from __future__ import annotations

import mimetypes
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from fastapi.testclient import TestClient

from server import staticmime


class StaticMimeTest(unittest.TestCase):
    def test_windows_registry_mappings_cannot_break_scripts_or_styles(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(mimetypes.types_map):
            root = Path(directory)
            expected = {'.js': 'text/javascript', '.mjs': 'text/javascript', '.css': 'text/css'}
            for extension in expected:
                mimetypes.add_type('text/plain', extension)
                (root / ('asset' + extension)).write_text('/* synthetic asset */', encoding='utf-8')
            staticmime.install()
            staticmime.install()
            app = FastAPI()
            app.mount('/_next', StaticFiles(directory=root))

            @app.get('/file/{extension}')
            def file(extension: str):
                return FileResponse(root / ('asset.' + extension))

            with TestClient(app) as client:
                for extension, media_type in expected.items():
                    for url in ('/_next/asset' + extension, '/file/' + extension[1:]):
                        with self.subTest(url=url):
                            response = client.get(url)
                            self.assertEqual(response.status_code, 200)
                            self.assertEqual(response.headers['content-type'].split(';')[0], media_type)

    def test_unrelated_platform_mapping_is_preserved(self):
        with mock.patch.dict(mimetypes.types_map):
            mimetypes.add_type('application/x-local-fixture', '.zhfixture')
            staticmime.install()
            self.assertEqual(mimetypes.guess_type('sample.zhfixture')[0], 'application/x-local-fixture')
