"""Generate ONLY synthetic browser-demo fixtures in a new, isolated database.

Run from the repository root: python tools/build_demo_seed.py
No live URL, data directory or credentials are accepted as inputs.
"""
from __future__ import annotations

import os
from pathlib import Path
import secrets
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

# The application runs on Linux; this offline fixture tool also supports Windows.
if sys.platform == 'win32':
    import msvcrt
    import types

    def flock(file, operation):
        fd = file if isinstance(file, int) else file.fileno()
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK if operation & 4 else msvcrt.LK_LOCK, 1)

    sys.modules['fcntl'] = types.SimpleNamespace(flock=flock, LOCK_EX=2, LOCK_NB=4)

os.environ['DEMO_MODE'] = 'true'
password = secrets.token_urlsafe(24)
os.environ['DEMO_PASSWORD'] = password

from fastapi.testclient import TestClient
from kwattson.config import Runtime, stamp
from kwattson.control import commissioning_hash
from kwattson.web.app import create_app
import json


def main():
    with tempfile.TemporaryDirectory(prefix='kwattson-public-demo-') as directory:
        app = create_app(Runtime(data_dir=Path(directory), app_url='http://localhost', dev_http=True, worker=False))
        db, engine = app.state.db, app.state.engine
        settings = db.settings()
        assert all(s.plugin == 'simulator' for s in settings.systems)
        assert all(v.plugin == 'simulator_vehicle' for v in settings.vehicles)
        settings.mode = 'automatic'
        db.save_settings(settings, 'synthetic-demo')
        db.set_meta('control_commissioned', {'hash': commissioning_hash(settings)})
        with TestClient(app, base_url='http://localhost', headers={'Origin': 'http://localhost'}) as client:
            response = client.post('/api/auth/login', json={'username': 'demo', 'password': password})
            response.raise_for_status()
            client.portal.call(engine.poll)
            engine.hourly(settings)
            client.portal.call(engine.replan)
            endpoints = (
                'status', 'settings', 'plan', 'history?days=21', 'live?hours=24', 'outcomes?days=30',
                'forecast/accuracy?all_runs=true', 'forecast/comparison?days=7', 'decisions?all_runs=true',
                'overrides', 'holidays', 'notifications', 'notification-rules', 'notification-groups',
                'channels', 'tokens', 'audit?limit=100', 'annotations', 'exclusions', 'commands', 'users',
                'settings/history',
            )
            docs = {}
            for endpoint in endpoints:
                response = client.get('/api/' + endpoint)
                response.raise_for_status()
                docs['/api/' + endpoint.split('?')[0]] = response.json()
            for decision in docs['/api/decisions']:
                response = client.get(f"/api/decisions/{decision['id']}")
                response.raise_for_status()
                doc = response.json()
                doc.pop('inputs', None)
                docs[f"/api/decisions/{decision['id']}"] = doc
            # Do not ship credential/token/user/audit records, even synthetic ones.
            docs['/api/settings'].pop('schema', None)
            docs['/api/settings']['configured_secrets'] = {}
            for endpoint in ('tokens', 'users', 'audit', 'settings/history'):
                docs['/api/' + endpoint] = []
            snapshot = {'synthetic': True, 'generated_at': stamp(), 'docs': docs}
            target = ROOT / 'frontend/src/demo/seed.json'
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(json.dumps(snapshot, ensure_ascii=False, separators=(',', ':')) + '\n', encoding='utf-8')
            print(f'Synthetic demo fixture: {target.stat().st_size:,} bytes; no live accounts used.')


if __name__ == '__main__':
    main()
