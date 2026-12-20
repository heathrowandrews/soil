"""Unit and HTTP MCP integration tests for standalone Soil."""
import json
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from soil import server, store


class SoilStoreAndServerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='soil-test-')
        self.db = Path(self.tmp.name) / 'soil.db'
        self.init = store.init_db(self.db, owner_name='Test Owner', room_name='Soil')
        self.rid = self.init['room_id']
        self.writer = store.create_agent(self.db, name='Builder', handle='builder', role_name='collaborator', days=30)
        self.reader = store.create_agent(self.db, name='Reader', handle='reader', role_name='reader', days=30)

    def tearDown(self):
        self.tmp.cleanup()

    def _start_server(self, enable_ui=False):
        srv = server.serve(self.db, port=0, enable_ui=enable_ui)
        port = srv.server_address[1]
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return f'http://127.0.0.1:{port}'

    def _rpc(self, base_url, token, method, params=None, req_id=1):
        payload = {'jsonrpc': '2.0', 'method': method, 'params': params or {}}
        if req_id is not None:
            payload['id'] = req_id
        req = urllib.request.Request(
            base_url + '/mcp',
            data=json.dumps(payload).encode('utf-8'),
            headers={'Content-Type': 'application/json', 'Authorization': f'Bearer {token}'},
            method='POST',
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            body = resp.read().decode('utf-8')
            return resp.status, json.loads(body) if body else None

    def test_raw_token_is_not_stored_in_sqlite(self):
        con = sqlite3.connect(self.db)
        rows = con.execute('SELECT token_hash FROM agent_tokens').fetchall()
        con.close()
        stored = [r[0] for r in rows]
        self.assertNotIn(self.writer['token'], stored)
        self.assertNotIn(self.reader['token'], stored)
        self.assertTrue(all(len(h) == 64 for h in stored))

    def test_save_get_search_and_revision_conflict(self):
        token = self.writer['token']
        res = store.save_agent(token, {
            'room_id': self.rid,
            'key': 'project.db',
            'kind': 'decision',
            'evidence': 'result',
            'text': 'Use SQLite WAL mode for local concurrent reads.',
            'source_note': 'Architecture note',
        }, self.db)
        self.assertFalse(res['replayed'])
        self.assertEqual(res['memory']['revision'], 1)

        # Idempotent retry returns replayed=True without incrementing revision
        retry = store.save_agent(token, {
            'room_id': self.rid,
            'key': 'project.db',
            'kind': 'decision',
            'evidence': 'result',
            'text': 'Use SQLite WAL mode for local concurrent reads.',
            'source_note': 'Architecture note',
        }, self.db)
        self.assertTrue(retry['replayed'])
        self.assertEqual(retry['memory']['revision'], 1)

        # Wrong expected_revision raises 409 conflict
        with self.assertRaises(store.Error) as ctx:
            store.save_agent(token, {
                'room_id': self.rid,
                'key': 'project.db',
                'kind': 'decision',
                'evidence': 'result',
                'text': 'Changed text without reading latest.',
                'source_note': 'Update note',
                'expected_revision': 0,
            }, self.db)
        self.assertEqual(ctx.exception.status, 409)

        # Valid update bumps revision
        updated = store.save_agent(token, {
            'room_id': self.rid,
            'key': 'project.db',
            'kind': 'decision',
            'evidence': 'result',
            'text': 'Use SQLite WAL mode with busy timeout.',
            'source_note': 'Update note',
            'expected_revision': 1,
        }, self.db)
        self.assertEqual(updated['memory']['revision'], 2)

        # Search ranks matching record
        found = store.search_agent(token, {'room_id': self.rid, 'query': 'SQLite WAL'}, None, self.db)
        self.assertEqual(found['backend'], 'words')
        self.assertEqual(found['items'][0]['key'], 'project.db')

        # Exact key read
        got = store.get_agent_memory(token, {'room_id': self.rid, 'key': 'project.db'}, self.db)
        self.assertTrue(got['found'])
        self.assertEqual(got['memory']['revision'], 2)

    def test_secret_guard_rejects_tokens_and_keys(self):
        token = self.writer['token']
        for bad in (
            'sk_' + 'test' + '_1234567890abcdef',
            'ghp_' + '1234567890abcdef1234',
            '-----BEGIN ' + 'PRIVATE KEY-----\nabc',
            'Authorization: Bearer secret123',
        ):
            with self.assertRaises(store.Error) as ctx:
                store.save_agent(token, {
                    'room_id': self.rid,
                    'key': 'bad.secret',
                    'kind': 'fact',
                    'evidence': 'guess',
                    'text': bad,
                    'source_note': 'leak test',
                }, self.db)
            self.assertEqual(ctx.exception.code, 'bad_memory')

    def test_reader_role_cannot_save(self):
        with self.assertRaises(store.Error) as ctx:
            store.save_agent(self.reader['token'], {
                'room_id': self.rid,
                'key': 'reader.write',
                'kind': 'fact',
                'evidence': 'guess',
                'text': 'Readers must not write.',
                'source_note': 'test',
            }, self.db)
        self.assertEqual(ctx.exception.status, 403)

    def test_http_mcp_lifecycle_and_ui_overview(self):
        base = self._start_server(enable_ui=True)

        with urllib.request.urlopen(base + '/health', timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            self.assertTrue(json.loads(resp.read())['up'])

        status, init_res = self._rpc(base, self.writer['token'], 'initialize', {'protocolVersion': '2025-11-25'})
        self.assertEqual(status, 200)
        self.assertEqual(init_res['result']['serverInfo']['name'], 'soil')

        status, notif_res = self._rpc(base, self.writer['token'], 'notifications/initialized', {}, req_id=None)
        self.assertEqual(status, 202)
        self.assertIsNone(notif_res)

        _, writer_tools = self._rpc(base, self.writer['token'], 'tools/list')
        writer_names = {t['name'] for t in writer_tools['result']['tools']}
        self.assertIn('save_memory', writer_names)

        _, reader_tools = self._rpc(base, self.reader['token'], 'tools/list')
        reader_names = {t['name'] for t in reader_tools['result']['tools']}
        self.assertNotIn('save_memory', reader_names)

        _, saved = self._rpc(base, self.writer['token'], 'tools/call', {
            'name': 'save_memory',
            'arguments': {
                'room_id': self.rid,
                'key': 'mcp.check',
                'kind': 'fact',
                'evidence': 'result',
                'text': 'HTTP MCP save verified.',
                'source_note': 'test_soil.py',
            },
        })
        self.assertFalse(saved['result']['isError'])

        with urllib.request.urlopen(base + '/api/overview?q=mcp', timeout=5) as resp:
            overview = json.loads(resp.read())
            self.assertEqual(overview['counts']['memories'], 1)
            self.assertEqual(overview['memories'][0]['key'], 'mcp.check')
            self.assertNotIn(self.writer['token'], json.dumps(overview))

        # Invalid token gets HTTP 401
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._rpc(base, 'soil_invalid_token_value', 'ping')
        self.assertEqual(ctx.exception.code, 401)

    def test_seed_demo_populates_sample_records(self):
        demo_db = Path(self.tmp.name) / 'demo.db'
        store.seed_demo(demo_db)
        data = store.overview(demo_db)
        self.assertGreaterEqual(data['counts']['memories'], 6)
        self.assertEqual(data['counts']['agents'], 2)


if __name__ == '__main__':
    unittest.main()
