"""Customer ownership, AiSpaceKit ledger and durable upstream task metadata."""
import asyncio
import base64
import binascii
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
import logging
import os
import re
import secrets
import threading

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from pydantic import BaseModel, Field, field_validator, model_validator

from .video_lock import creation_guard
from .compshare import CompShare, CreateRejected, FAILED, PENDING, ResultUnknown, https_asset

DURATIONS = (5, 10, 15)
PLATFORM = r"^(douyin|xhs|rednote|kuaishou|shipinhao|tiktok|bilibili|instagram|twitter|facebook|youtube)$"
KEY = r"^[A-Za-z0-9][A-Za-z0-9._:-]{15,127}$"
TASK_ID = r"^[a-f0-9]{32}$"
POLL_LIMIT = 50
MAX_REFERENCE_BASE64_LENGTH = 25 * 1024 * 1024
JOB_STATE = "j.id, j.status, j.error, j.duration, j.ratio, j.resolution, j.delivery_problem, j.updated"
log = logging.getLogger(__name__)


def timestamp(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat()


def parse_cursor(cursor):
    try:
        value, task_id = cursor.split("/")
        created = float(value)
        timestamp(created)
        if re.fullmatch(TASK_ID, task_id):
            return created, task_id
    except (ValueError, OSError, OverflowError):
        pass
    raise HTTPException(422, "生成记录分页位置无效")


class JobInput(BaseModel):
    platform: str = Field(pattern=PLATFORM)
    optimization_id: str = Field(min_length=1, max_length=128)
    mode: str = Field(pattern=r"^(text_to_video|image_to_video)$")
    description: str = Field(max_length=4000)
    prompt: str = Field(min_length=1, max_length=8000)
    template_version: str = Field(max_length=128)
    reference: str = Field(default="", max_length=MAX_REFERENCE_BASE64_LENGTH)
    duration: int
    quote_points: int | float = Field(gt=0, le=100000, multiple_of=0.5)
    retry_id: str = Field(default="", max_length=32)
    legacy_retry_id: str = Field(default="", pattern=r"^[a-f0-9]{32}$|^$")

    @field_validator("quote_points")
    @classmethod
    def normalize_quote_points(cls, points: int | float) -> int | float:
        return int(points) if points == int(points) else points

    @model_validator(mode="after")
    def validate_input(self):
        if self.duration not in DURATIONS or not self.prompt.strip():
            raise ValueError("请填写提示词并选择 5、10 或 15 秒")
        if self.mode == "image_to_video":
            try:
                image = base64.b64decode(self.reference, validate=True)
            except binascii.Error:
                image = b""
            if not image.startswith(b"\xff\xd8\xff"):
                raise ValueError("图生视频需要 JPEG 首帧")
        elif self.reference or not self.description.strip():
            raise ValueError("文生视频须填写描述")
        return self


class Delivery(BaseModel):
    width: int
    height: int
    duration: int
    ratio: str
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    size: int = Field(gt=0)


class Review(BaseModel):
    reason: str = Field(min_length=1, max_length=500)
    operator: str = Field(min_length=1, max_length=100)
    upstream_id: str = Field(default="", max_length=128)


class Adjustment(Review):
    request_id: str = Field(pattern=KEY)
    points: int = Field(default=0, ge=0, le=1000000)
    reverse_id: str = Field(default="", max_length=128)


class VideoService:
    def __init__(self, store, provider=None, prices=None):
        self.store = store
        self.provider = provider or CompShare()
        self.prices = prices
        self._poll_lock = threading.Lock()
        with self.store.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS video_customers (
                    id TEXT PRIMARY KEY, note TEXT NOT NULL, created REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS video_license_customers (
                    license_id TEXT PRIMARY KEY REFERENCES licenses(id),
                    customer_id TEXT NOT NULL REFERENCES video_customers(id)
                );
                CREATE TABLE IF NOT EXISTS video_jobs (
                    id TEXT PRIMARY KEY, customer_id TEXT NOT NULL REFERENCES video_customers(id),
                    request_key TEXT NOT NULL, input_hash TEXT NOT NULL, upstream_key TEXT NOT NULL UNIQUE,
                    upstream_id TEXT UNIQUE, upstream_status TEXT NOT NULL DEFAULT '',
                    platform TEXT NOT NULL, input TEXT NOT NULL, title TEXT NOT NULL,
                    duration INTEGER NOT NULL, resolution TEXT NOT NULL, ratio TEXT NOT NULL,
                    points INTEGER NOT NULL, status TEXT NOT NULL, error TEXT NOT NULL DEFAULT '',
                    delivery_problem TEXT NOT NULL DEFAULT '', delivery_receipt TEXT,
                    delivery_license TEXT, delivery_device TEXT, review TEXT,
                    created REAL NOT NULL, updated REAL NOT NULL, next_poll REAL NOT NULL DEFAULT 0,
                    first_attempt REAL, UNIQUE(customer_id, request_key)
                );
                CREATE INDEX IF NOT EXISTS video_jobs_tracking ON video_jobs(status, next_poll);
                CREATE INDEX IF NOT EXISTS video_jobs_history ON video_jobs(customer_id, platform, created);
                CREATE INDEX IF NOT EXISTS video_jobs_records ON video_jobs(customer_id, platform, created DESC, id DESC);
                CREATE INDEX IF NOT EXISTS video_jobs_delivery ON video_jobs(customer_id, created DESC, id DESC)
                    WHERE status = 'delivery';
                CREATE TABLE IF NOT EXISTS video_ledger (
                    id TEXT PRIMARY KEY, customer_id TEXT NOT NULL REFERENCES video_customers(id),
                    task_id TEXT NOT NULL DEFAULT '', kind TEXT NOT NULL, points INTEGER NOT NULL,
                    available_delta INTEGER NOT NULL, frozen_delta INTEGER NOT NULL,
                    actor TEXT NOT NULL DEFAULT '', reason TEXT NOT NULL DEFAULT '',
                    reverses TEXT UNIQUE, fingerprint TEXT, created REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS video_ledger_customer ON video_ledger(customer_id, created);
                CREATE TABLE IF NOT EXISTS video_upstream_usage (
                    task_id TEXT PRIMARY KEY REFERENCES video_jobs(id), upstream_id TEXT NOT NULL,
                    resolution TEXT, usage_json TEXT NOT NULL, recorded REAL NOT NULL
                );
            """)
            db.execute("BEGIN IMMEDIATE")
            columns = {r["name"] for r in db.execute("PRAGMA table_info(video_jobs)")}
            for name, declaration in {"auto_released": "INTEGER NOT NULL DEFAULT 0",
                                      "exception_kind": "TEXT NOT NULL DEFAULT ''",
                                      "review_state": "TEXT NOT NULL DEFAULT 'pending'"}.items():
                if name not in columns:
                    db.execute(f"ALTER TABLE video_jobs ADD COLUMN {name} {declaration}")
            db.execute("""UPDATE video_jobs SET exception_kind='delivery_error'
                WHERE exception_kind='' AND ((status='review' AND COALESCE(upstream_id,'')!='')
                OR (status IN ('delivery','ready') AND delivery_problem!=''))""")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS video_events (
                    id INTEGER PRIMARY KEY, task_id TEXT NOT NULL, kind TEXT NOT NULL,
                    data TEXT NOT NULL, created REAL NOT NULL);
                CREATE INDEX IF NOT EXISTS video_events_task ON video_events(task_id,id);
                CREATE TABLE IF NOT EXISTS video_operations (
                    request_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, fingerprint TEXT NOT NULL,
                    action TEXT NOT NULL, result TEXT NOT NULL, operator TEXT NOT NULL,
                    reason TEXT NOT NULL, created REAL NOT NULL);
            """)

    def event(self, db, task, kind, data=""):
        db.execute("INSERT INTO video_events(task_id,kind,data,created) VALUES (?,?,?,?)",
                   (task, kind, data, self.store.clock()))

    def release_reason(self, db, row):
        if row["upstream_id"]:
            return "已取得上游任务号，继续查询原任务"
        if row["first_attempt"] is None or self.store.clock() - row["first_attempt"] < 900:
            return "15分钟创建重试窗口尚未结束"
        if db.execute("SELECT 1 FROM video_ledger WHERE id=?", (row["id"] + ":settled",)).fetchone():
            return "原冻结积分已结算"
        freeze = db.execute("SELECT frozen_delta FROM video_ledger WHERE id=? AND kind='freeze'",
                            (row["id"] + ":freeze",)).fetchone()
        if not freeze or freeze["frozen_delta"] != row["points"]:
            return "原任务冻结流水不匹配，请核对账本"
        if row["status"] not in {"queued", "generating", "uncertain", "review"}:
            return "原任务状态不满足解冻条件"
        return ""

    def auto_release(self, db, row, actor="system", reason="创建重试窗口结束"):
        blocked = self.release_reason(db, row)
        if blocked:
            raise HTTPException(409, blocked)
        self.settle(db, row, "release", actor=actor, reason=reason)
        db.execute("UPDATE video_jobs SET status='unavailable',auto_released=1,error=?,updated=? WHERE id=?",
                   ("本次提交未能确认成功，冻结积分已释放，可重新生成", self.store.clock(), row["id"]))
        self.event(db, row["id"], "auto_release", reason)

    def release_expired(self):
        # Caller owns the OS guard: no process can be sending a create concurrently.
        with self.store.connect() as db:
            rows = db.execute("""SELECT id,customer_id FROM video_jobs
                WHERE status IN ('queued','generating','uncertain','review')
                AND COALESCE(upstream_id,'')='' AND first_attempt<=?
                AND exception_kind!='release_error' AND auto_released=0 ORDER BY first_attempt,id LIMIT 100""",
                (self.store.clock() - 900,)).fetchall()
        for old in rows:
            try:
                with self.store.connect() as db:
                    db.execute("BEGIN IMMEDIATE")
                    row = self.job(db, old["customer_id"], old["id"])
                    blocked = self.release_reason(db, row)
                    if blocked:
                        raise HTTPException(409, blocked)
                    self.auto_release(db, row)
            except Exception as exc:
                with self.store.connect() as db:
                    db.execute("BEGIN IMMEDIATE")
                    db.execute("UPDATE video_jobs SET exception_kind='release_error',review_state='pending' WHERE id=?",
                               (old["id"],))
                    self.event(db, old["id"], "release_error", type(exc).__name__)
        return bool(rows)

    def quotes(self):
        try:
            prices = self.prices
            if prices is None:
                prices = {d: os.environ[f"AISPACE_VIDEO_POINTS_{d}S"] for d in DURATIONS}
            if set(prices) != set(DURATIONS):
                return {}
            amounts = {d: Decimal(str(prices[d])) for d in DURATIONS}
            if any(not amount.is_finite() or not 0 < amount <= 100000 or amount % Decimal("0.5")
                   for amount in amounts.values()):
                return {}
        except (KeyError, InvalidOperation):
            return {}
        # SQLite's numeric affinity preserves existing whole points. Half points are exact in binary.
        return {d: int(amount) if amount == int(amount) else float(amount) for d, amount in amounts.items()}

    def customer(self, db, customer_id):
        row = db.execute("SELECT * FROM video_customers WHERE id=?", (customer_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "客户编号不存在")
        return row

    def create_customer(self, note):
        customer_id = "AV-" + secrets.token_hex(8).upper()
        with self.store.connect() as db:
            db.execute("INSERT INTO video_customers VALUES (?,?,?)",
                       (customer_id, note, self.store.clock()))
        return customer_id

    def link_license(self, customer_id, license_id):
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self.customer(db, customer_id)
            if not db.execute("SELECT 1 FROM licenses WHERE id=?", (license_id,)).fetchone():
                raise HTTPException(404, "授权编号不存在")
            linked = db.execute("SELECT customer_id FROM video_license_customers WHERE license_id=?",
                                (license_id,)).fetchone()
            if linked and linked["customer_id"] != customer_id:
                raise HTTPException(409, "此授权已关联另一客户，请先核对归属")
            db.execute("INSERT OR IGNORE INTO video_license_customers VALUES (?,?)", (license_id, customer_id))

    def authenticate(self, db, identity):
        license_id, device, credential = identity
        row = db.execute("""
            SELECT l.*, m.customer_id FROM licenses l
            LEFT JOIN video_license_customers m ON m.license_id=l.id WHERE l.id=?
        """, (license_id,)).fetchone()
        if (not row or not row["enabled"] or row["expires"] <= self.store.clock()
                or row["device"] != device or not row["credential"]
                or not secrets.compare_digest(row["credential"].encode(), credential.encode())):
            raise HTTPException(403, "设备授权无效，请重新校验")
        if not row["customer_id"]:
            raise HTTPException(403, "授权尚未关联 AI 视频客户，请联系运营")
        return row["customer_id"]

    def balance(self, db, owner):
        return dict(db.execute("""
            SELECT COALESCE(SUM(available_delta),0) AS available, COALESCE(SUM(frozen_delta),0) AS frozen
            FROM video_ledger WHERE customer_id=?
        """, (owner,)).fetchone())

    def entry(self, db, owner, key, kind, points, available, frozen, *, task="", actor="",
              reason="", reverses=None, fingerprint=None):
        db.execute("""
            INSERT INTO video_ledger
            (id, customer_id, task_id, kind, points, available_delta, frozen_delta, actor, reason,
             reverses, fingerprint, created) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
        """, (key, owner, task, kind, points, available, frozen, actor, reason,
              reverses, fingerprint, self.store.clock()))

    def adjustment(self, owner, body):
        key = owner + ":manual:" + body.request_id
        fingerprint = hashlib.sha256(body.model_dump_json().encode()).hexdigest()
        actor, reason = body.operator.strip(), body.reason.strip()
        if not actor or not reason:
            raise HTTPException(422, "请填写操作人和原因")
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self.customer(db, owner)
            old = db.execute("SELECT fingerprint FROM video_ledger WHERE id=?", (key,)).fetchone()
            if old:
                if old["fingerprint"] != fingerprint:
                    raise HTTPException(409, "重复编号对应的入账内容不同")
                return {"id": key, **self.balance(db, owner)}
            if body.reverse_id:
                original = db.execute("SELECT * FROM video_ledger WHERE id=? AND customer_id=? AND kind='credit'",
                                      (body.reverse_id, owner)).fetchone()
                if not original or body.points:
                    raise HTTPException(422, "请选择原充值流水")
                if db.execute("SELECT 1 FROM video_ledger WHERE reverses=?", (body.reverse_id,)).fetchone():
                    raise HTTPException(409, "此笔充值已冲正")
                points = original["points"]
                self.entry(db, owner, key, "reversal", points, -points, 0, actor=actor, reason=reason,
                           reverses=body.reverse_id, fingerprint=fingerprint)
            elif body.points:
                self.entry(db, owner, key, "credit", body.points, body.points, 0, actor=actor,
                           reason=reason, fingerprint=fingerprint)
            else:
                raise HTTPException(422, "充值积分必须大于零")
            return {"id": key, **self.balance(db, owner)}

    def ledger(self, db, owner, *, admin=False):
        keys = ["id", "task_id", "kind", "points", "reverses"]
        if admin:
            keys.extend(["reason", "actor", "available_delta", "frozen_delta"])
        return [{**{k: r[k] for k in keys}, "created_at": timestamp(r["created"])}
                for r in db.execute("SELECT * FROM video_ledger WHERE customer_id=? ORDER BY rowid DESC", (owner,))]

    @staticmethod
    def job(db, owner, task_id, columns="*"):
        row = db.execute(f"SELECT {columns} FROM video_jobs WHERE id=? AND customer_id=?", (task_id, owner)).fetchone()
        if row is None:
            raise HTTPException(404, "视频记录不存在")
        return row

    @staticmethod
    def spec(row):
        return {k: row[k] for k in ("duration", "ratio", "resolution")}

    def state(self, db, row):
        settlement = db.execute("SELECT kind FROM video_ledger WHERE id=?", (row["id"] + ":settled",)).fetchone()
        billing = settlement["kind"] if settlement else "frozen"
        if db.execute("SELECT 1 FROM video_ledger WHERE id=?", (row["id"] + ":refund",)).fetchone():
            billing = "refunded"
        return {**{k: row[k] for k in ("id", "status", "error")},
                "spec": self.spec(row), "billing": billing,
                "delivery_problem": row["delivery_problem"],
                "updated_at": timestamp(row["updated"])}

    def summary(self, db, row):
        mode = row["mode"] if "mode" in row.keys() else json.loads(row["input"])["mode"]
        return {**self.state(db, row), **{k: row[k] for k in ("title", "platform", "points")},
                "mode": mode, "created_at": timestamp(row["created"])}

    def records(self, db, owner, platform, limit, before="", task_id=""):
        where = "j.customer_id=? AND j.platform=?"
        params = [owner, platform]
        if before:
            created, previous_id = parse_cursor(before)
            where += " AND (j.created, j.id) < (?, ?)"
            params += [created, previous_id]
        if task_id:
            where += " AND j.id=?"
            params.append(task_id)
        rows = db.execute(f"""
            SELECT {JOB_STATE}, j.title, j.platform, j.points, j.created,
                json_extract(j.input, '$.mode') AS mode
            FROM video_jobs j WHERE {where} ORDER BY j.created DESC, j.id DESC LIMIT ?
        """, (*params, limit))
        return [{**self.summary(db, row), "created_order": row["created"]} for row in rows]

    def submit(self, db, owner, key, body):
        data = body.model_dump_json()
        digest = hashlib.sha256(data.encode()).hexdigest()
        old = db.execute("SELECT * FROM video_jobs WHERE customer_id=? AND request_key=?", (owner, key)).fetchone()
        if old:
            if old["input_hash"] != digest:
                raise HTTPException(409, "该提交编号已用于其他内容")
            return {"id": old["id"], "status": old["status"], "replayed": True}
        price = self.quotes().get(body.duration)
        if not price or not self.provider.enabled:
            raise HTTPException(503, "AI 视频生成服务尚未配置")
        if price != body.quote_points:
            raise HTTPException(409, "报价已更新，请确认新报价后再次提交")
        if body.retry_id:
            old = self.job(db, owner, body.retry_id)
            if old["status"] not in {"failed", "unavailable"} or old["platform"] != body.platform:
                raise HTTPException(409, "请先核对原任务结果，再重新生成")
        active = db.execute("""
            SELECT 1 FROM video_jobs WHERE customer_id=? AND platform=?
            AND status IN ('queued','generating','uncertain','delivery','review')
            AND json_extract(input, '$.optimization_id')=? LIMIT 1
        """, (owner, body.platform, body.optimization_id)).fetchone()
        if active:
            raise HTTPException(409, "原任务仍在处理中，请先核对生成记录")
        if self.balance(db, owner)["available"] < price:
            raise HTTPException(409, "AI 视频积分不足",
                                headers={"X-AI-Video-Error-Code": "insufficient_points"})
        task_id = secrets.token_hex(16)
        now = self.store.clock()
        title = (body.description.strip() or body.prompt.strip()).splitlines()[0][:30]
        db.execute("""
            INSERT INTO video_jobs (id,customer_id,request_key,input_hash,upstream_key,platform,input,title,
                                    duration,resolution,ratio,points,status,created,updated)
            VALUES (?,?,?,?,?,?,?,?,?,'1080P','9:16',?,'queued',?,?)
        """, (task_id, owner, key, digest, "aispace-" + task_id, body.platform, data,
              title, body.duration, price, now, now))
        self.entry(db, owner, task_id + ":freeze", "freeze", price, -price, price, task=task_id)
        return {"id": task_id, "status": "queued"}

    def settle(self, db, row, kind, *, actor="", reason=""):
        key = row["id"] + ":settled"
        if not db.execute("SELECT 1 FROM video_ledger WHERE id=?", (key,)).fetchone():
            self.entry(db, row["customer_id"], key, kind, row["points"],
                       row["points"] if kind == "release" else 0, -row["points"],
                       task=row["id"], actor=actor, reason=reason)

    def process_next(self):
        # Keep an active worker from overlapping another local poll after the persisted lease expires.
        if not self._poll_lock.acquire(blocking=False):
            return False
        try:
            with creation_guard(self.store.path) as acquired:
                if not acquired:
                    return False
                released = self.release_expired()
                return self._process_next() or released
        finally:
            self._poll_lock.release()

    def _process_next(self):
        # Claim before outbound IO. A restarted worker reuses the persisted upstream key.
        if not self.provider.enabled:
            return False
        now = self.store.clock()
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("""
                SELECT id, customer_id, upstream_id, upstream_key, first_attempt, duration, resolution, ratio
                FROM video_jobs WHERE status IN ('queued','generating','uncertain')
                AND exception_kind!='release_error' AND next_poll<=? ORDER BY next_poll, created LIMIT 1
            """, (now,)).fetchone()
            if not row:
                return False
            # A create replay is in flight again, so review cannot attach another ID during this claim.
            db.execute("""
                UPDATE video_jobs SET next_poll=?, first_attempt=COALESCE(first_attempt,?),
                    status=CASE WHEN COALESCE(upstream_id,'')='' THEN 'generating' ELSE status END WHERE id=?
            """, (now + 60, now, row["id"]))
        try:
            if row["upstream_id"]:
                result = self.provider.query(row["upstream_id"])
                status = result.get("status")
                if status in FAILED:
                    message = "素材或提示词未通过审核" if status == "blocked" else "上游已确认任务失败，积分已解冻"
                    self.record_poll(row, "failed", message, result=result)
                elif status in PENDING:
                    self.record_poll(row, "generating", result=result)
                elif status == "succeeded":
                    matches = all(result.get(k) == v for k, v in self.spec(row).items())
                    message = "" if matches else "上游交付规格与任务不符，等待运营核对"
                    self.record_poll(row, "delivery" if matches else "review", message, result=result)
                else:
                    raise ResultUnknown()
            else:
                with self.store.connect() as db:
                    data = json.loads(self.job(db, row["customer_id"], row["id"], "input")["input"])
                upstream_id = self.provider.create(row["upstream_key"], self.spec(row),
                                                   data["prompt"], data["reference"])
                self.record_poll(row, "generating", upstream_id=upstream_id, delay=0)
        except CreateRejected:
            if row["first_attempt"] is None:
                self.record_poll(row, "failed", "上游拒绝任务，积分已解冻")
            else:
                self.record_poll(row, "uncertain", "提交结果待运营核对")
        except ResultUnknown:
            self.record_poll(row, "uncertain", "上游结果暂未确认，正在核对原任务")
        return True

    def record_poll(self, previous, status, error="", *, upstream_id=None, result=None, delay=5):
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self.job(db, previous["customer_id"], previous["id"],
                           "id, customer_id, points, status, upstream_id, upstream_status, auto_released")
            if row["auto_released"] and (upstream_id or result):
                receipt = {"upstream_id": upstream_id or previous["upstream_id"], "result": result}
                data = json.dumps(receipt, ensure_ascii=False, sort_keys=True)
                if db.execute("SELECT 1 FROM video_events WHERE task_id=? AND kind='late_receipt' AND data=?",
                              (row["id"], data)).fetchone():
                    return
                self.event(db, row["id"], "late_receipt", data)
                db.execute("UPDATE video_jobs SET exception_kind='late_receipt',review_state='pending',updated=? WHERE id=?",
                           (self.store.clock(), row["id"]))
                return
            # A repeat create receipt or a result for a superseded upstream ID changes nothing.
            if (row["status"] not in {"queued", "generating", "uncertain"}
                    or row["upstream_id"] != previous["upstream_id"]):
                return
            now = self.store.clock()
            if status != row["status"] or upstream_id:
                self.event(db, row["id"], status, json.dumps({"upstream_id": upstream_id, "error": error}, ensure_ascii=False))
            upstream_status = result.get("status", "") if result else row["upstream_status"]
            db.execute("""
                UPDATE video_jobs SET status=?,error=?,upstream_id=COALESCE(?,upstream_id),
                    upstream_status=?,updated=?,next_poll=? WHERE id=?
            """, (status, error, upstream_id, upstream_status, now, now + delay, row["id"]))
            if status == "review":
                db.execute("UPDATE video_jobs SET exception_kind='delivery_error',review_state='pending' WHERE id=?", (row["id"],))
            if status == "failed":
                self.settle(db, row, "release")
            if upstream_status == "succeeded" and result:
                db.execute("INSERT OR REPLACE INTO video_upstream_usage VALUES (?,?,?,?,?)",
                           (row["id"], row["upstream_id"], result.get("resolution"),
                            json.dumps(result.get("usage", {})), now))

    def review(self, owner, task_id, body):
        with creation_guard(self.store.path) as free:
            if not free:
                raise HTTPException(409, "仍有创建或查询请求执行中")
            return self._legacy_review(owner, task_id, body)

    def return_delivery(self, db, row, actor, reason):
        """Return only the original hold/settlement, inside the caller's transaction."""
        if row['status'] not in {'delivery', 'review', 'ready'}:
            raise HTTPException(409, '该任务目前不能人工核对')
        if row['status'] == 'ready' and not row['delivery_problem']:
            raise HTTPException(409, '任务已成功交付，请先核对交付异常')
        self.settle(db, row, 'release', actor=actor, reason=reason)
        settled = db.execute('SELECT kind,points FROM video_ledger WHERE id=?', (row['id'] + ':settled',)).fetchone()
        if settled['kind'] == 'consume':
            if not db.execute('SELECT 1 FROM video_ledger WHERE id=?', (row['id'] + ':refund',)).fetchone():
                self.entry(db, row['customer_id'], row['id'] + ':refund', 'refund', settled['points'],
                           settled['points'], 0, task=row['id'], actor=actor, reason=reason,
                           reverses=row['id'] + ':settled')
        review = json.dumps({'actor': actor, 'reason': reason, 'at': self.store.clock()}, ensure_ascii=False)
        db.execute("""UPDATE video_jobs SET status='unavailable',error=?,review=?,updated=?,
                   review_state='processed' WHERE id=?""",
                   ('运营已核对，原任务成片无法取回，积分已退回', review, self.store.clock(), row['id']))
        self.event(db, row['id'], 'legacy_review', review)

    def _legacy_review(self, owner, task_id, body):
        reason, actor = body.reason.strip(), body.operator.strip()
        if not reason or not actor:
            raise HTTPException(422, "请填写操作人和核对原因")
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self.job(db, owner, task_id)
            if row["status"] == "unavailable" and not body.upstream_id:
                return self.summary(db, row)
            review = json.dumps({"actor": actor, "reason": reason, "at": self.store.clock()}, ensure_ascii=False)
            if body.upstream_id:
                if body.upstream_id == row["upstream_id"]:
                    return self.summary(db, row)
                if row["status"] != "uncertain" or row["upstream_id"]:
                    raise HTTPException(409, "仅可为尚无上游编号的待核对任务关联原任务")
                if db.execute("SELECT 1 FROM video_jobs WHERE upstream_id=?", (body.upstream_id,)).fetchone():
                    raise HTTPException(409, "该上游编号已关联另一个任务")
                db.execute("UPDATE video_jobs SET upstream_id=?,next_poll=0,review=? WHERE id=?",
                           (body.upstream_id, review, task_id))
            else:
                self.return_delivery(db, row, actor, reason)
            if body.upstream_id:
                self.event(db, task_id, "legacy_review", review)
            return self.summary(db, self.job(db, owner, task_id))

    @asynccontextmanager
    async def lifespan(self, _):
        async def worker():
            while True:
                worked = False
                try:
                    worked = await asyncio.to_thread(self.process_next)
                except Exception as exc:
                    log.error("AI video tracking failed (%s)", type(exc).__name__)
                await asyncio.sleep(.15 if worked else 2)
        task = asyncio.create_task(worker())
        try:
            yield
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    def routes(self):
        router = APIRouter(prefix="/v1/ai-video")

        def device(x_license_id: str = Header(pattern=r"^[0-9a-f]{24}$"),
                   x_device_id: str = Header(pattern=r"^[0-9a-f]{64}$"),
                   authorization: str = Header(max_length=300)):
            if not authorization.startswith("Bearer ") or len(authorization) < 16:
                raise HTTPException(403, "设备授权无效")
            return x_license_id, x_device_id, authorization[7:]

        @router.get("/workbench")
        def workbench(platform: str = "", selected: str = "", identity=Depends(device)):
            if platform and not re.fullmatch(PLATFORM, platform):
                raise HTTPException(422, "请选择单个发布平台")
            with self.store.connect() as db:
                owner = self.authenticate(db, identity)
                prices = self.quotes()
                licenses = [row["license_id"] for row in db.execute(
                    "SELECT license_id FROM video_license_customers WHERE customer_id=?", (owner,))]
                jobs = self.records(db, owner, platform, 3) if platform else []
                if platform and selected and all(row["id"] != selected for row in jobs):
                    jobs.extend(self.records(db, owner, platform, 1, task_id=selected))
                return {"customer_id": owner, "license_ids": licenses, **self.balance(db, owner), "quotes": prices,
                        "generation_available": bool(prices and self.provider.enabled),
                        "contact": os.environ.get("AISPACE_VIDEO_RECHARGE_CONTACT", ""),
                        "jobs": jobs}

        @router.get("/records")
        def records(platform: str = Query(pattern=PLATFORM), before: str = Query("", max_length=80),
                    limit: int = Query(21, ge=1, le=21), identity=Depends(device)):
            with self.store.connect() as db:
                owner = self.authenticate(db, identity)
                return {"customer_id": owner, "jobs": self.records(db, owner, platform, limit, before)}

        @router.get("/status")
        def status(platform: str = Query(pattern=PLATFORM), id: list[str] = Query(default=[], max_length=POLL_LIMIT),
                   identity=Depends(device)):
            with self.store.connect() as db:
                owner = self.authenticate(db, identity)
                jobs = []
                if id:
                    placeholders = ",".join("?" for _ in id)
                    rows = db.execute(f"""
                        SELECT {JOB_STATE} FROM video_jobs j WHERE j.customer_id=? AND j.platform=?
                        AND j.id IN ({placeholders})
                    """, (owner, platform, *id))
                    jobs = [self.state(db, row) for row in rows]
                return {"customer_id": owner, **self.balance(db, owner), "jobs": jobs}

        @router.get("/pending")
        def pending(before: str = Query("", max_length=80), id: list[str] = Query(default=[], max_length=POLL_LIMIT),
                    identity=Depends(device)):
            with self.store.connect() as db:
                owner = self.authenticate(db, identity)
                params = [owner]
                where = "status = 'delivery'"
                if id:
                    placeholders = ",".join("?" for _ in id)
                    where = f"status IN ('delivery','ready') AND id IN ({placeholders})"
                    params.extend(id)
                elif before:
                    created, previous_id = parse_cursor(before)
                    where += " AND (created, id) < (?, ?)"
                    params.extend((created, previous_id))
                rows = db.execute(f"""
                    SELECT id, status, duration, ratio, resolution, created FROM video_jobs
                    WHERE customer_id=? AND {where} ORDER BY created DESC, id DESC LIMIT ?
                """, (*params, POLL_LIMIT)).fetchall()
                cursor = f"{rows[-1]['created']}/{rows[-1]['id']}" if len(rows) == POLL_LIMIT and not id else ""
                return {"customer_id": owner, "next_cursor": cursor,
                        "jobs": [{"id": row["id"], "status": row["status"], "spec": self.spec(row)} for row in rows]}

        @router.get("/jobs/{task_id}")
        def job(task_id: str, identity=Depends(device)):
            with self.store.connect() as db:
                owner = self.authenticate(db, identity)
                row = self.job(db, owner, task_id, "platform")
                return {"customer_id": owner, "job": self.records(db, owner, row["platform"], 1, task_id=task_id)[0]}

        @router.get("/ledger")
        def ledger(identity=Depends(device)):
            with self.store.connect() as db:
                return self.ledger(db, self.authenticate(db, identity))

        @router.post("/jobs", status_code=202)
        def submit(body: JobInput, idempotency_key: str = Header(pattern=KEY), identity=Depends(device)):
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                return self.submit(db, self.authenticate(db, identity), idempotency_key, body)

        @router.get("/jobs/{task_id}/inputs")
        def inputs(task_id: str, identity=Depends(device)):
            with self.store.connect() as db:
                row = self.job(db, self.authenticate(db, identity), task_id)
                if row["status"] not in {"failed", "unavailable"}:
                    raise HTTPException(409, "请先核对任务结果")
                return json.loads(row["input"])

        @router.get("/jobs/{task_id}/asset")
        def asset(task_id: str, identity=Depends(device)):
            with self.store.connect() as db:
                owner = self.authenticate(db, identity)
                row = self.job(db, owner, task_id, "status, upstream_id, duration, ratio, resolution")
                if row["status"] not in {"delivery", "ready"}:
                    raise HTTPException(409, "上游成片尚不可用")
            try:
                result = self.provider.query(row["upstream_id"])
            except ResultUnknown as exc:
                raise HTTPException(503, "暂时无法获取原任务成片地址") from exc
            content = result.get("content")
            url = content.get("url") if isinstance(content, dict) else None
            if (result.get("status") != "succeeded" or not https_asset(url)
                    or any(result.get(k) != v for k, v in self.spec(row).items())):
                raise HTTPException(503, "原任务暂未返回符合规格的成片地址")
            with self.store.connect() as db:
                if self.authenticate(db, identity) != owner or self.job(db, owner, task_id, "status")["status"] not in {"delivery", "ready"}:
                    raise HTTPException(409, "任务状态已变化")
            return {"url": url, "spec": self.spec(row)}

        @router.post("/jobs/{task_id}/problem")
        def problem(task_id: str, body: Problem, identity=Depends(device)):
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                row = self.job(db, self.authenticate(db, identity), task_id, "status")
                if row["status"] in {"delivery", "ready"}:
                    db.execute("UPDATE video_jobs SET delivery_problem=?,exception_kind='delivery_error',review_state='pending' WHERE id=?", (body.code, task_id))
            return {"ok": True}

        @router.post("/jobs/{task_id}/delivered")
        def delivered(task_id: str, body: Delivery, identity=Depends(device)):
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                owner = self.authenticate(db, identity)
                row = self.job(db, owner, task_id,
                               "id, customer_id, points, status, upstream_status, duration, ratio, delivery_problem")
                if row["status"] not in {"delivery", "ready"} or row["upstream_status"] != "succeeded":
                    raise HTTPException(409, "上游成功状态尚未确认")
                if (body.width, body.height, body.duration, body.ratio) != (1080, 1920, row["duration"], row["ratio"]):
                    raise HTTPException(422, "本机交付规格与任务不符")
                if row["status"] == "delivery":
                    self.settle(db, row, "consume")
                    self.event(db, task_id, "client_saved", "收到客户端保存回报，结算完成")
                    db.execute("""
                        UPDATE video_jobs SET status='ready',delivery_receipt=?,delivery_license=?,
                            delivery_device=?,delivery_problem='',updated=? WHERE id=?
                    """, (body.model_dump_json(), identity[0], identity[1], self.store.clock(), task_id))
                elif row["delivery_problem"]:
                    db.execute("UPDATE video_jobs SET delivery_problem='' WHERE id=?", (task_id,))
                db.execute("UPDATE video_jobs SET review_state='processed' WHERE id=? AND exception_kind='delivery_error'", (task_id,))
                return {"ok": True}

        return router


class Problem(BaseModel):
    code: str = Field(pattern=r"^(download|invalid_media|validation_pending|storage)$")
