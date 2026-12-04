"""Isolated SQLite + simulated provider acceptance for auto release and admin v3."""
import asyncio
import hashlib
import json
import threading

from fastapi.testclient import TestClient
import pytest

from license_service.admin import create_admin_app
from license_service.video import VideoService
from license_service.video_lock import creation_guard
from test_ai_video import env, get, snapshot
from test_ai_video_managed import rig, create_job


def test_process_exit_releases_guard(tmp_path):
    import subprocess
    import sys
    database = tmp_path / 'isolated.sqlite3'
    child = subprocess.Popen([sys.executable, '-u', '-c',
        'import sys,os; from license_service.video_lock import creation_guard; '
        'guard=creation_guard(sys.argv[1]); print(guard.__enter__(),flush=True); sys.stdin.read(1); os._exit(0)', str(database)],
        stdout=subprocess.PIPE, stdin=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline().strip() == 'True'
        with creation_guard(database) as acquired:
            assert not acquired
    finally:
        child.communicate(input='x', timeout=5)
    with creation_guard(database) as acquired:
        assert acquired


@pytest.mark.asyncio
async def test_historical_delivery_exception_is_migrated(env, rig, tmp_path):
    client, *_ = env
    task = (await create_job(client, 5)).json()['id']
    rig.poll(1)
    with rig.store.connect() as db:
        db.execute("UPDATE video_jobs SET status='review',exception_kind='' WHERE id=?", (task,))
    rig.restart_cloud()
    admin = admin_client(rig, tmp_path)
    assert admin.get('/api/video/records?exception=all').json()['total'] == 1
    detail = admin.get('/api/video/tasks/' + task).json()
    assert detail['exception_kind'] == 'delivery_error' and not detail['release_allowed']
    assert (await snapshot(client))['frozen'] == 7


def admin_client(rig, tmp_path):
    salt = b'isolated-test'
    password = 'isolated-password'
    (tmp_path / 'admin-password.json').write_text(json.dumps({'salt': salt.hex(), 'hash': hashlib.scrypt(
        password.encode(), salt=salt, n=16384, r=8, p=1).hex()}))
    client = TestClient(create_admin_app(rig.store, tmp_path, rig.video))
    assert client.get('/api/video/records').status_code == 401
    assert client.post('/login', json={'password': password}, headers={'x-admin-login': '1'}).status_code == 200
    client.headers['x-csrf-token'] = client.get('/api/licenses').json()['csrf']
    return client


@pytest.mark.asyncio
@pytest.mark.parametrize('billing', ['frozen', 'consume', 'release', 'refunded'])
async def test_delivery_return_uses_original_ledger(env, rig, tmp_path, monkeypatch, billing):
    client, *_ = env
    monkeypatch.setitem(rig.video.prices, 5, 2.5)
    task = (await create_job(client, 5)).json()['id']
    rig.poll(1)
    # Simulated provider accepted 5 seconds but delivered 10 seconds.
    for key, (identifier, spec) in rig.sim.jobs.items():
        rig.sim.jobs[key] = (identifier, {**spec, 'duration': 10})
    rig.poll(1)
    with rig.store.connect() as db:
        row = rig.video.job(db, rig.owner, task)
        assert row['status'] == 'review'
        if billing != 'frozen':
            rig.video.settle(db, row, 'release' if billing == 'release' else 'consume')
        if billing == 'refunded':
            rig.video.entry(db, rig.owner, task + ':refund', 'refund', 2.5, 2.5, 0,
                            task=task, reverses=task + ':settled')
    admin = admin_client(rig, tmp_path)
    path = '/api/video/tasks/' + task
    body = dict(request_id='delivery-followup-01', action='followup', result='investigating',
                operator='QA', reason='核查原成片及原流水')
    before = await get(client, '/ledger')
    assert admin.post(path + '/operations', json=body).status_code == 200
    # Older clients' outstanding requests must keep their original fingerprint.
    from license_service.video import Review
    legacy_json = {**Review(operator=body['operator'], reason=body['reason']).model_dump(),
                   'request_id': body['request_id'], 'action': body['action'], 'result': body['result']}
    legacy_fingerprint = hashlib.sha256(json.dumps(legacy_json, separators=(',', ':'), ensure_ascii=False).encode()).hexdigest()
    with rig.store.connect() as db:
        assert db.execute('SELECT fingerprint FROM video_operations WHERE request_id=?', (body['request_id'],)).fetchone()[0] == legacy_fingerprint
    assert admin.post(path + '/operations', json=body).json()['replayed']
    assert await get(client, '/ledger') == before
    assert admin.get(path).json()['review_state'] == 'pending'
    for result in ('released', 'platform_cost', 'no_charge'):
        assert admin.post(path + '/operations', json={**body, 'request_id': 'delivery-close-' + result,
                         'action': 'close', 'result': result}).status_code == 409
    assert admin.get('/api/video/records?exception=all').json()['total'] == 1
    operation = {**body, 'request_id': 'delivery-return-01', 'action': 'delivery_return',
                 'result': 'released', 'confirmed_customer': rig.owner,
                 'confirmed_points': 2.5, 'confirmed_billing': billing}
    assert admin.post(path + '/operations', json={**operation, 'confirmed_points': 10}).status_code == 409
    with creation_guard(rig.store.path):
        assert admin.post(path + '/operations', json=operation).status_code == 409
    assert admin.post(path + '/operations', json=operation).status_code == 200
    # Ignore the response and resend the exact request, then try a new request ID.
    assert admin.post(path + '/operations', json=operation).json()['replayed']
    assert admin.post(path + '/operations', json={**operation, 'request_id': 'delivery-return-02'}).status_code == 409
    detail = admin.get(path).json()
    assert detail['status'] == 'unavailable' and detail['review_state'] == 'processed'
    assert detail['billing'] == ('release' if billing in ('frozen', 'release') else 'refunded')
    assert len(detail['ledger']) == 2 + (billing in ('consume', 'refunded'))
    with rig.store.connect() as db:
        refund = db.execute('SELECT * FROM video_ledger WHERE id=?', (task + ':refund',)).fetchone()
        if refund:
            assert refund['reverses'] == task + ':settled'
    assert (await snapshot(client))['frozen'] == 0
    assert (await get(client, f'/jobs/{task}/inputs'))['prompt'].strip() == 'edited exact prompt'


@pytest.mark.asyncio
async def test_delivery_return_rechecks_state_and_rolls_back(env, rig, tmp_path, monkeypatch):
    client, *_ = env
    task = (await create_job(client, 5)).json()['id']
    rig.poll(3)
    with rig.store.connect() as db:
        db.execute("UPDATE video_jobs SET delivery_problem='unreachable',exception_kind='delivery_error',review_state='pending' WHERE id=?", (task,))
    admin = admin_client(rig, tmp_path)
    path = '/api/video/tasks/' + task
    body = dict(request_id='delivery-race-0001', action='delivery_return', result='released',
                operator='QA', reason='确认不可恢复', confirmed_customer=rig.owner,
                confirmed_points=7, confirmed_billing='frozen')
    with rig.store.connect() as db:
        rig.video.settle(db, rig.video.job(db, rig.owner, task), 'consume')
        db.execute("UPDATE video_jobs SET status='ready',delivery_problem='' WHERE id=?", (task,))
    before = await get(client, '/ledger')
    assert admin.post(path + '/operations', json=body).status_code == 409
    body['confirmed_billing'] = 'consume'
    assert admin.post(path + '/operations', json=body).status_code == 409
    with rig.store.connect() as db:
        db.execute("UPDATE video_jobs SET delivery_problem='unreachable' WHERE id=?", (task,))
    original = rig.video.event
    monkeypatch.setattr(rig.video, 'event', lambda *a, **k: (_ for _ in ()).throw(RuntimeError('audit unavailable')))
    with pytest.raises(RuntimeError, match='audit unavailable'):
        admin.post(path + '/operations', json=body)
    assert await get(client, '/ledger') == before
    assert admin.get(path).json()['review_state'] == 'pending'
    monkeypatch.setattr(rig.video, 'event', original)
    assert admin.post(path + '/operations', json=body).status_code == 200


@pytest.mark.asyncio
async def test_concurrent_delivery_returns_only_one_entry(env, rig, tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    client, *_ = env
    task = (await create_job(client, 5)).json()['id']
    rig.poll(3)
    with rig.store.connect() as db:
        db.execute("UPDATE video_jobs SET exception_kind='delivery_error',review_state='pending',delivery_problem='unreachable' WHERE id=?", (task,))
    admin = admin_client(rig, tmp_path)
    path = '/api/video/tasks/' + task + '/operations'
    body = dict(action='delivery_return', result='released', operator='QA', reason='确认不可恢复',
                confirmed_customer=rig.owner, confirmed_points=7, confirmed_billing='frozen')
    barrier = threading.Barrier(2)
    def submit(number):
        barrier.wait(timeout=5)
        return admin.post(path, json={**body, 'request_id': f'concurrent-return-{number}'}).status_code
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(submit, (1, 2)))
    assert sorted(responses) == [200, 409]
    with rig.store.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM video_ledger WHERE task_id=? AND kind='release'", (task,)).fetchone()[0] == 1
        assert db.execute('SELECT COUNT(*) FROM video_operations WHERE task_id=?', (task,)).fetchone()[0] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('image', [False, True])
async def test_window_restart_late_and_regenerate(env, rig, tmp_path, image):
    client, *_ = env
    task = (await create_job(client, 5, image=image)).json()['id']
    rig.sim.lost_once = True
    rig.poll(1)
    with rig.store.connect() as db:
        previous = dict(rig.video.job(db, rig.owner, task))
        db.execute('UPDATE video_jobs SET next_poll=? WHERE id=?', (rig.now + 86400, task))
    rig.now += 890
    rig.restart_cloud()
    assert not rig.video.process_next()
    assert (await snapshot(client))['frozen'] == 7
    rig.now += 10
    rig.video.process_next()
    rig.video.process_next()
    assert (await snapshot(client))['frozen'] == 0
    restored = await get(client, f'/jobs/{task}/inputs')
    assert restored['prompt'].strip() == 'edited exact prompt'
    admin = admin_client(rig, tmp_path)
    assert admin.get('/api/video/records?exception=all').json()['total'] == 0
    rig.video.record_poll(previous, 'generating', upstream_id='late-upstream')
    rig.video.record_poll(previous, 'delivery', result={'status': 'succeeded', 'receipt': 'late-result'})
    detail = admin.get('/api/video/tasks/' + task).json()
    assert detail['billing'] == 'release' and detail['exception_kind'] == 'late_receipt'
    assert len([e for e in detail['events'] if e['kind'] == 'late_receipt']) == 2
    assert detail['release_allowed'] is False
    assert admin.get('/api/video/records?exception=all').json()['pending'] == 1
    assert bool(restored['reference_url']) == image
    if image:
        assert (await client.get(restored['reference_url'])).content.startswith(b'\xff\xd8\xff')
    second = await create_job(client, 5, number=2, retry_id=task)
    assert second.status_code == 202 and second.json()['id'] != task
    with rig.store.connect() as db:
        new = rig.video.job(db, rig.owner, second.json()['id'])
        assert json.loads(new['input'])['retry_id'] == task
        assert new['request_key'] != previous['request_key']


@pytest.mark.asyncio
async def test_live_request_protects_across_service_instances(env, rig, monkeypatch):
    client, *_ = env
    task = (await create_job(client, 5)).json()['id']
    entered, resume = threading.Event(), threading.Event()
    original = rig.video.provider.create

    def create(*args):
        entered.set()
        assert resume.wait(10)
        return original(*args)

    monkeypatch.setattr(rig.video.provider, 'create', create)
    worker = asyncio.create_task(asyncio.to_thread(rig.video.process_next))
    assert await asyncio.to_thread(entered.wait, 5)
    other = VideoService(rig.store, rig.video.provider, rig.video.prices)
    try:
        rig.now += 1000
        assert not other.process_next()
        assert (await snapshot(client))['frozen'] == 7
    finally:
        resume.set()
        await worker
    other.process_next()
    with rig.store.connect() as db:
        assert rig.video.job(db, rig.owner, task)['upstream_id']
        assert rig.video.balance(db, rig.owner)['frozen'] == 7


@pytest.mark.asyncio
async def test_release_failure_retry_audit_filters_and_permissions(env, rig, tmp_path, monkeypatch):
    client, *_ = env
    task = (await create_job(client, 5)).json()['id']
    rig.sim.lost_once = True
    rig.poll(1)
    rig.now += 901
    original = rig.video.settle
    monkeypatch.setattr(rig.video, 'settle', lambda *a, **k: (_ for _ in ()).throw(RuntimeError('offline')))
    rig.video.process_next()
    monkeypatch.setattr(rig.video, 'settle', original)
    admin = admin_client(rig, tmp_path)
    path = '/api/video/tasks/' + task
    d = admin.get(path).json()
    assert d['release_allowed'] and d['billing'] == 'frozen'
    body = dict(request_id='isolated-operation-1', action='followup', result='investigating', operator='QA', reason='查原单')
    assert admin.post(path + '/operations', json=body, headers={'x-csrf-token': ''}).status_code == 403
    assert admin.post(path + '/operations', json={**body, 'operator': ' '}).status_code == 422
    assert admin.post(path + '/operations', json=body).status_code == 200
    assert admin.post(path + '/operations', json=body).json()['replayed']
    assert admin.get(path).json()['review_state'] == 'pending'
    assert (await snapshot(client))['frozen'] == 7
    release = {**body, 'request_id': 'isolated-operation-2', 'action': 'release', 'result': 'released'}
    with creation_guard(rig.store.path):
        assert admin.post(path + '/operations', json=release).status_code == 409
    with rig.store.connect() as db:
        db.execute('UPDATE video_jobs SET upstream_id=? WHERE id=?', ('now-accepted', task))
    assert admin.post(path + '/operations', json=release).status_code == 409
    with rig.store.connect() as db:
        db.execute('UPDATE video_jobs SET upstream_id=NULL WHERE id=?', (task,))
    assert admin.post(path + '/operations', json=release).status_code == 200
    assert admin.post(path + '/operations', json=release).json()['replayed']
    d = admin.get(path).json()
    assert d['billing'] == 'release' and d['review_state'] == 'processed' and len(d['history']) == 2
    assert sum(e['kind'] == 'release' for e in d['ledger']) == 1
    rig.video.record_poll({'id': task, 'customer_id': rig.owner, 'upstream_id': None}, 'generating', upstream_id='late')
    close = {**body, 'action': 'close', 'request_id': 'isolated-operation-3', 'result': 'platform_cost'}
    before = await get(client, '/ledger')
    assert admin.post(path + '/operations', json=close).status_code == 200
    assert await get(client, '/ledger') == before
    rig.video.record_poll({'id': task, 'customer_id': rig.owner, 'upstream_id': None}, 'generating', upstream_id='late')
    assert admin.get(path).json()['review_state'] == 'processed'
    assert admin.get('/api/video/records?exception=all').json()['total'] == 0
    assert admin.get('/api/video/records?exception=all&review_state=processed').json()['total'] == 1
    for n in range(25):
        with rig.store.connect() as db:
            row = dict(rig.video.job(db, rig.owner, task))
            row.update(id=f'{n:032x}', request_key=f'page-{n}', upstream_key=f'page-{n}')
            db.execute('INSERT INTO video_jobs (' + ','.join(row) + ') VALUES (' + ','.join('?' * len(row)) + ')', tuple(row.values()))
    first = admin.get('/api/video/records?limit=20').json()
    second = admin.get('/api/video/records?limit=20&page=2').json()
    assert first['total'] == 26 and len(first['jobs']) == 20 and len(second['jobs']) == 6
    assert not {j['id'] for j in first['jobs']} & {j['id'] for j in second['jobs']}
    assert admin.get('/api/video/records?customer=' + rig.other_owner).json()['total'] == 0
    assert admin.get('/api/video/records?q=' + task).json()['total'] == 1
    assert admin.get('/api/video/records?billing=frozen').json()['total'] == 25
    assert admin.get('/api/video/records?start=' + str(rig.now + 1)).json()['total'] == 0
    assert admin.get('/api/video/records?status=ready').json()['total'] == 0
