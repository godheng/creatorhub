"""Durable, customer-scoped AI video records."""
from datetime import datetime, timezone
from uuid import uuid4

from sqlmodel import Field, SQLModel


def uid() -> str:
    return uuid4().hex


def now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class VideoOptimization(SQLModel, table=True):
    id: str = Field(default_factory=uid, primary_key=True)
    owner: str = Field(index=True)
    platform: str
    mode: str
    description: str
    prompt: str
    template_version: str
    reference: bytes = b""
    created_at: datetime = Field(default_factory=now)


class VideoGeneration(SQLModel, table=True):
    id: str = Field(default_factory=uid, primary_key=True)
    owner: str = Field(index=True)
    platform: str
    optimization_id: str
    retry_of: str = ""
    mode: str
    title: str
    prompt: str
    template_version: str
    model: str
    points: int
    status: str = Field(default="queued", index=True)
    error: str = ""
    upstream_status: str = ""
    created_at: datetime = Field(default_factory=now)
    updated_at: datetime = Field(default_factory=now)


class VideoLedgerEntry(SQLModel, table=True):
    key: str = Field(primary_key=True)
    owner: str = Field(index=True)
    task_id: str = ""
    kind: str
    points: int
    available_delta: int = 0
    frozen_delta: int = 0
    created_at: datetime = Field(default_factory=now)


class VideoPublication(SQLModel, table=True):
    id: str = Field(default_factory=uid, primary_key=True)
    owner: str = Field(index=True)
    task_id: str = Field(index=True)
    platform: str
    account_id: str
    account_name: str
    title: str
    caption: str
    visibility: str
    status: str = Field(default="queued", index=True)
    error: str = ""
    receipt: str = ""
    created_at: datetime = Field(default_factory=now)
    updated_at: datetime = Field(default_factory=now)
