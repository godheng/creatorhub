"""Paginated admin records and ledger-neutral exception reconciliation."""
import hashlib
import json

from fastapi import HTTPException, Query, Request
from pydantic import Field

from .video import KEY, Review
from .video_lock import creation_guard


class Reconcile(Review):
    request_id: str = Field(pattern=KEY)
    action: str = Field(pattern=r'^(followup|close|release|delivery_return)$')
    result: str = Field(pattern=r'^(investigating|platform_cost|released|no_charge)$')
    confirmed_customer: str = ''
    confirmed_points: float | None = None
    confirmed_billing: str = ''


def add_records(app, video, auth):
    @app.get('/api/video/records')
    def records(request: Request, q: str = Query('', max_length=128), customer: str = '',
                start: float | None = None, end: float | None = None, status: str = '',
                billing: str = '', exception: str = '', review_state: str = 'pending',
                page: int = Query(1, ge=1, le=1000000), limit: int = Query(20, ge=1, le=100)):
        auth(request)
        clauses, params = ['1=1'], []
        for clause, values in [
            ("(j.id LIKE ? ESCAPE '\\' OR c.id LIKE ? ESCAPE '\\' OR c.note LIKE ? ESCAPE '\\')",
             ['%' + q.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%'] * 3) if q else ('', []),
            ('j.customer_id=?', [customer]) if customer else ('', []),
            ('j.created>=?', [start]) if start is not None else ('', []),
            ('j.created<?', [end]) if end is not None else ('', []),
            ('j.status=?', [status]) if status else ('', []),
            ("CASE WHEN r.id IS NOT NULL THEN 'refunded' ELSE COALESCE(l.kind,'frozen') END=?", [billing]) if billing else ('', []),
            ("j.exception_kind!='' AND j.review_state=?", [review_state]) if exception else ('', []),
            ('j.exception_kind=?', [exception]) if exception not in ('', 'all') else ('', []),
        ]:
            if clause:
                clauses.append(clause)
                params.extend(values)
        where = ' AND '.join(clauses)
        source = "FROM video_jobs j JOIN video_customers c ON c.id=j.customer_id LEFT JOIN video_ledger l ON l.id=j.id||':settled' LEFT JOIN video_ledger r ON r.id=j.id||':refund'"
        with video.store.connect() as db:
            total = db.execute(f'SELECT COUNT(*) {source} WHERE {where}', params).fetchone()[0]
            rows = db.execute(f'''SELECT j.id,j.customer_id,j.title,j.platform,j.points,j.status,j.error,j.duration,j.ratio,j.resolution,j.delivery_problem,j.updated,j.created,j.exception_kind,j.review_state,json_extract(j.input,'$.mode') AS mode,c.note {source} WHERE {where}
                ORDER BY j.created DESC,j.id DESC LIMIT ? OFFSET ?''',
                (*params, limit, (page - 1) * limit)).fetchall()
            pending = db.execute("SELECT COUNT(*) FROM video_jobs WHERE exception_kind!='' AND review_state='pending'").fetchone()[0]
            return {'total': total, 'page': page, 'limit': limit, 'pending': pending,
                    'jobs': [{**video.summary(db, row), 'customer_id': row['customer_id'],
                              'note': row['note'], 'exception_kind': row['exception_kind'],
                              'review_state': row['review_state']} for row in rows]}

    @app.get('/api/video/tasks/{task_id}')
    def detail(task_id: str, request: Request):
        auth(request)
        with creation_guard(video.store.path) as free:
            with video.store.connect() as db:
                row = db.execute('SELECT * FROM video_jobs WHERE id=?', (task_id,)).fetchone()
                if not row:
                    raise HTTPException(404, '任务不存在')
                reason = video.release_reason(db, row)
                if not free:
                    reason = '仍有创建或查询请求执行中'
                if row['exception_kind'] != 'release_error':
                    reason = '仅自动解冻执行异常可重试原解冻'
                ledger = [dict(r) for r in db.execute('SELECT id,kind,points,available_delta,frozen_delta,actor,reason,created FROM video_ledger WHERE task_id=? ORDER BY created,rowid', (task_id,))]
                history = [dict(r) for r in db.execute('SELECT * FROM video_operations WHERE task_id=? ORDER BY created,rowid', (task_id,))]
                events = [dict(r) for r in db.execute('SELECT * FROM video_events WHERE task_id=? ORDER BY created,id', (task_id,))]
                data = json.loads(row['input'])
                retries = [r[0] for r in db.execute("SELECT id FROM video_jobs WHERE json_extract(input,'$.retry_id')=? ORDER BY created,id", (task_id,))]
                return {**video.summary(db, row), 'customer_id': row['customer_id'],
                        'note': video.customer(db, row['customer_id'])['note'],
                        'upstream_id': row['upstream_id'], 'upstream_status': row['upstream_status'],
                        'exception_kind': row['exception_kind'], 'review_state': row['review_state'],
                        'retry_id': data.get('retry_id', ''), 'retries': retries,
                        'delivery_reported': bool(row['delivery_receipt']),
                        'legacy_review': row['review'], 'events': events, 'ledger': ledger, 'history': history,
                        'release_allowed': not reason, 'release_reason': reason}

    @app.post('/api/video/tasks/{task_id}/operations')
    def operation(task_id: str, body: Reconcile, request: Request):
        auth(request)
        actor, reason = body.operator.strip(), body.reason.strip()
        if not actor or not reason:
            raise HTTPException(422, '操作人和核对依据必填')
        if body.action == 'close' and body.result == 'investigating':
            raise HTTPException(422, '请选择明确的可结案结果')
        if body.action in ('release', 'delivery_return') and body.result != 'released':
            raise HTTPException(422, '重试原解冻请选择确认积分释放')
        # Preserve pre-upgrade request fingerprints for pending original operations.
        excluded = {'confirmed_customer', 'confirmed_points', 'confirmed_billing'} if body.action != 'delivery_return' else set()
        fingerprint = hashlib.sha256(body.model_dump_json(exclude=excluded).encode()).hexdigest()
        with creation_guard(video.store.path) as free:
            with video.store.connect() as db:
                db.execute('BEGIN IMMEDIATE')
                previous = db.execute('SELECT * FROM video_operations WHERE request_id=?', (body.request_id,)).fetchone()
                if previous:
                    if previous['task_id'] != task_id or previous['fingerprint'] != fingerprint:
                        raise HTTPException(409, '原操作内容不一致')
                    return {'ok': True, 'request_id': body.request_id, 'replayed': True}
                row = db.execute('SELECT * FROM video_jobs WHERE id=?', (task_id,)).fetchone()
                if not row:
                    raise HTTPException(404, '任务不存在')
                if not row['exception_kind'] or row['review_state'] != 'pending':
                    raise HTTPException(409, '任务已处理或无需人工核对，请刷新状态')
                if body.action == 'close' and row['exception_kind'] == 'release_error' and video.state(db, row)['billing'] == 'frozen':
                    raise HTTPException(409, '原积分仍冻结，请先重试原解冻')
                billing = video.state(db, row)['billing']
                if body.action == 'close':
                    if row['exception_kind'] == 'delivery_error' and not (
                            row['status'] == 'unavailable' and billing in ('release', 'refunded')
                            or row['status'] == 'ready' and not row['delivery_problem'] and billing == 'consume'):
                        raise HTTPException(409, '交付异常尚未解决，请继续核查或确认原成片不可用并退回积分')
                    if body.result == 'released' and billing not in ('release', 'refunded'):
                        raise HTTPException(409, '原积分尚未释放或返还，请核对真实流水')
                if body.action == 'delivery_return':
                    if not free:
                        raise HTTPException(409, '仍有创建或查询请求执行中')
                    if row['exception_kind'] != 'delivery_error':
                        raise HTTPException(409, '仅交付异常可确认原成片不可用')
                    if (body.confirmed_customer != row['customer_id'] or body.confirmed_points != row['points']
                            or body.confirmed_billing != billing):
                        raise HTTPException(409, '客户、金额或积分状态已变化，请刷新并重新确认')
                    video.return_delivery(db, row, actor, reason)
                if body.action == 'release':
                    if not free:
                        raise HTTPException(409, '仍有创建或查询请求执行中')
                    if row['exception_kind'] != 'release_error':
                        raise HTTPException(409, '仅自动解冻执行异常可重试')
                    video.auto_release(db, row, actor, reason)
                if body.action in ('close', 'release'):
                    db.execute("UPDATE video_jobs SET review_state='processed' WHERE id=?", (task_id,))
                db.execute('INSERT INTO video_operations VALUES (?,?,?,?,?,?,?,?)',
                           (body.request_id, task_id, fingerprint, body.action, body.result, actor, reason, video.store.clock()))
                return {'ok': True, 'request_id': body.request_id}
