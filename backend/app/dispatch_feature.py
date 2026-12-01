"""Durable handoff queue. Each acquisition and acknowledgement is a single transaction.

回执协议第二版：领取可按班次（shift）与场次（session）声明，回执除 token 外
可携带通知编号（reference）与班次，服务端按领取记录（claims 表）核对。仅含
token 的第一版回执继续可用，新旧客户端在分阶段上线与回滚期间并行不悖：
旧 token 只核销原通知，已送达通知的重复回执返回原回执，不重置状态、不重复登记。
"""

from contextlib import contextmanager
import os
from pathlib import Path
import sqlite3
import time
from uuid import uuid4

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

router = APIRouter(prefix="/api/dispatch", tags=["投递"])

LEASE_SECONDS = 60

DELIVERIES_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS deliveries ("
    "id INTEGER PRIMARY KEY, "
    "reference TEXT UNIQUE NOT NULL, "
    "message TEXT NOT NULL, "
    "worker TEXT, "
    "token TEXT, "
    "expires REAL, "
    "done INTEGER NOT NULL DEFAULT 0, "
    "session TEXT, "
    "shift TEXT, "
    "version INTEGER NOT NULL DEFAULT 1, "
    "acked REAL)"
)

CLAIMS_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS claims ("
    "id INTEGER PRIMARY KEY, "
    "delivery_id INTEGER NOT NULL, "
    "reference TEXT NOT NULL, "
    "session TEXT, "
    "shift TEXT NOT NULL, "
    "token TEXT NOT NULL, "
    "version INTEGER NOT NULL, "
    "expires REAL NOT NULL, "
    "claimed_at REAL NOT NULL, "
    "ack_version INTEGER, "
    "acked_at REAL)"
)

# 第一版 deliveries 表升级到第二版所需补的列；已有数据保留原班次归属。
DELIVERY_MIGRATIONS = {
    "session": "ALTER TABLE deliveries ADD COLUMN session TEXT",
    "shift": "ALTER TABLE deliveries ADD COLUMN shift TEXT",
    "version": "ALTER TABLE deliveries ADD COLUMN version INTEGER NOT NULL DEFAULT 1",
    "acked": "ALTER TABLE deliveries ADD COLUMN acked REAL",
}


class Delivery(BaseModel):
    reference: str = Field(min_length=1, max_length=100, pattern=r"\S")
    message: str = Field(min_length=1, max_length=2000, pattern=r"\S")
    session: str | None = Field(default=None, min_length=1, max_length=100, pattern=r"\S")


class Lease(BaseModel):
    worker: str = Field(min_length=1, max_length=100, pattern=r"\S")
    shift: str | None = Field(default=None, min_length=1, max_length=100, pattern=r"\S")
    session: str | None = Field(default=None, min_length=1, max_length=100, pattern=r"\S")


class Receipt(BaseModel):
    token: str = Field(min_length=1, max_length=100)
    reference: str | None = Field(default=None, min_length=1, max_length=100)
    shift: str | None = Field(default=None, min_length=1, max_length=100, pattern=r"\S")


@contextmanager
def database():
    path = Path(os.environ.get("DISPATCH_DB", "runtime/dispatch.sqlite3"))
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        with conn:
            conn.execute(DELIVERIES_SCHEMA)
            conn.execute(CLAIMS_SCHEMA)
            migrate(conn)
            conn.execute("BEGIN IMMEDIATE")
            yield conn
    finally:
        conn.close()


def migrate(conn):
    """把第一版 deliveries 表原地升级到第二版结构，重启后旧数据仍可核对。"""
    columns = {row[1] for row in conn.execute("PRAGMA table_info(deliveries)")}
    for name, statement in DELIVERY_MIGRATIONS.items():
        if name not in columns:
            conn.execute(statement)


def public(row):
    state = (
        "已完成"
        if row["done"]
        else "执行中"
        if (row["expires"] or 0) > time.time()
        else "待领取"
    )
    return dict(
        id=row["id"],
        reference=row["reference"],
        message=row["message"],
        state=state,
        worker=row["worker"],
        session=row["session"],
        shift=row["shift"],
        version=row["version"],
        acked=row["acked"],
    )


def completing_claim(conn, row):
    """完成该通知的领取记录；升级前完成的通知按 deliveries 行合成，保留原班次归属。"""
    record = conn.execute(
        "SELECT * FROM claims WHERE delivery_id=? AND acked_at IS NOT NULL "
        "ORDER BY id DESC LIMIT 1",
        (row["id"],),
    ).fetchone()
    if record is None and row["done"]:
        record = {
            "reference": row["reference"],
            "session": row["session"],
            "shift": row["shift"] or row["worker"],
            "token": row["token"],
            "version": row["version"] or 1,
            "ack_version": None,
            "acked_at": row["acked"],
        }
    return record


def receipt_view(row, record):
    """续领判定回执：赛程时间线按它核实该场通知已送达，无需续领。"""
    return dict(
        id=row["id"],
        reference=row["reference"],
        session=row["session"],
        shift=record["shift"],
        version=record["ack_version"] or record["version"],
        token=record["token"],
        state="已完成",
        delivered=True,
        renewal="无需续领",
        acked=record["acked_at"],
    )


@router.post("/jobs")
def enqueue(item: Delivery):
    with database() as conn:
        conn.execute(
            "INSERT INTO deliveries(reference,message,session) VALUES (?,?,?) "
            "ON CONFLICT(reference) DO NOTHING",
            (item.reference, item.message, item.session),
        )
        row = conn.execute(
            "SELECT * FROM deliveries WHERE reference=?", (item.reference,)
        ).fetchone()
        if row["message"] != item.message:
            raise HTTPException(409, "该业务编号已用于另一条消息")
        # 重复投递返回原记录，不改写既有通知的场次、班次与回执版本归属
        return public(row)


@router.get("/jobs")
def jobs():
    with database() as conn:
        return [
            public(row)
            for row in conn.execute(
                "SELECT * FROM deliveries ORDER BY id DESC LIMIT 100"
            )
        ]


@router.post("/claim")
def claim(item: Lease):
    with database() as conn:
        now = time.time()
        shift = item.shift or item.worker
        version = 2 if (item.shift is not None or item.session is not None) else 1
        if item.session is not None:
            row = conn.execute(
                "SELECT * FROM deliveries WHERE done=0 AND COALESCE(expires,0)<=? "
                "AND session=? ORDER BY id LIMIT 1",
                (now, item.session),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT id, reference, session FROM deliveries "
                "WHERE done=0 AND COALESCE(expires,0)<=? ORDER BY id LIMIT 1",
                (now,),
            ).fetchone()
        if row is None:
            raise HTTPException(409, "暂时没有可领取的投递")
        token = uuid4().hex
        expires = now + LEASE_SECONDS
        conn.execute(
            "UPDATE deliveries SET worker=?,token=?,expires=?,shift=?,version=? WHERE id=?",
            (item.worker, token, expires, shift, version, row["id"]),
        )
        conn.execute(
            "INSERT INTO claims(delivery_id,reference,session,shift,token,version,"
            "expires,claimed_at) VALUES (?,?,?,?,?,?,?,?)",
            (row["id"], row["reference"], row["session"], shift, token, version,
             expires, now),
        )
        return dict(
            id=row["id"],
            token=token,
            expires=expires,
            reference=row["reference"],
            session=row["session"],
            shift=shift,
            version=version,
        )


@router.post("/jobs/{job_id}/ack")
def acknowledge(job_id: int, receipt: Receipt):
    with database() as conn:
        row = conn.execute("SELECT * FROM deliveries WHERE id=?", (job_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "投递不存在")
        now = time.time()
        record = conn.execute(
            "SELECT * FROM claims WHERE delivery_id=? AND token=? "
            "ORDER BY id DESC LIMIT 1",
            (job_id, receipt.token),
        ).fetchone()
        # 第二版回执：核对通知编号、班次与领取记录一致
        if receipt.reference is not None and receipt.reference != row["reference"]:
            raise HTTPException(409, "回执的通知编号与领取记录不符")
        if receipt.shift is not None:
            expected = (
                record["shift"]
                if record is not None
                else (row["shift"] or row["worker"] or "")
            )
            if receipt.shift != expected:
                raise HTTPException(409, "回执的班次与领取记录不符")
        if row["token"] != receipt.token or (
            not row["done"] and row["expires"] <= now
        ):
            raise HTTPException(409, "租约已失效，重新领取后确认")
        if not row["done"]:
            ack_version = (
                2
                if (receipt.reference is not None or receipt.shift is not None)
                else 1
            )
            conn.execute(
                "UPDATE deliveries SET done=1, acked=? WHERE id=?", (now, job_id)
            )
            if record is not None:
                conn.execute(
                    "UPDATE claims SET acked_at=?, ack_version=? WHERE id=?",
                    (now, ack_version, record["id"]),
                )
            row = conn.execute(
                "SELECT * FROM deliveries WHERE id=?", (job_id,)
            ).fetchone()
        # 已送达通知的重复回执（含跨版本）：返回原回执，不重置状态、不重复登记
        return receipt_view(row, completing_claim(conn, row))


@router.get("/jobs/{job_id}/receipt")
def receipt(job_id: int):
    """查询通知的送达回执：切换前送达的通知仍返回原班次与回执版本。"""
    with database() as conn:
        row = conn.execute("SELECT * FROM deliveries WHERE id=?", (job_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "投递不存在")
        record = completing_claim(conn, row)
        if record is None:
            raise HTTPException(404, "该通知尚未送达，暂无回执")
        return receipt_view(row, record)


def verify_delivery_receipt(*, reference, token, shift=None, session=None):
    """供赛程时间线核实续领判定回执。

    仅当通知已送达、回执属于该场次且未失去领取资格时返回回执记录，
    否则返回 (None, 原因)。
    """
    with database() as conn:
        row = conn.execute(
            "SELECT * FROM deliveries WHERE reference=?", (reference,)
        ).fetchone()
        if row is None:
            return None, f"检录通知「{reference}」不存在"
        if session and (row["session"] or "") != session:
            return None, (
                f"回执属于场次「{row['session'] or '未指定'}」，"
                f"不能确认「{session}」节点"
            )
        record = completing_claim(conn, row)
        if not row["done"] or record is None:
            return None, f"检录通知「{reference}」尚未送达"
        if record["token"] != token:
            return None, "回执已失去领取资格，不能推进该节点"
        if shift is not None and record["shift"] != shift:
            return None, f"回执班次「{shift}」与领取记录「{record['shift']}」不符"
        return receipt_view(row, record), ""
