"""SQLite Run Lease：单机多进程执行权与 fencing token。"""
from __future__ import annotations

import os
import socket
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Callable

from .models import LeaseConflict, LeaseLost


@dataclass(frozen=True)
class RunLease:
    run_id: str
    owner_id: str
    fencing_token: int
    acquired_at: float
    expires_at: float

    @property
    def expired(self) -> bool:
        return self.expires_at <= time.time()


def make_owner_id() -> str:
    return (
        f"{socket.gethostname()}:{os.getpid()}:"
        f"{uuid.uuid4().hex[:12]}"
    )


class LeaseManager:
    """短事务 Lease 存储；所有写操作使用 BEGIN IMMEDIATE。"""

    def __init__(self, store):
        self.store = store

    def acquire(
        self,
        run_id: str,
        owner_id: str,
        *,
        ttl: float = 300.0,
        now: float | None = None,
    ) -> RunLease | None:
        if ttl <= 0:
            raise ValueError("lease ttl 必须大于 0")
        now = time.time() if now is None else now
        with self.store._transaction() as conn:
            row = conn.execute(
                "SELECT * FROM run_leases WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            if row is None:
                token = 1
                acquired = now
                conn.execute(
                    "INSERT INTO run_leases "
                    "(run_id, owner_id, fencing_token, acquired_at, "
                    "expires_at, heartbeat_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (run_id, owner_id, token, acquired, now + ttl, now),
                )
            else:
                active = float(row["expires_at"]) > now
                same_owner = row["owner_id"] == owner_id
                if active and not same_owner:
                    return None
                token = int(row["fencing_token"]) + 1
                acquired = now
                conn.execute(
                    "UPDATE run_leases SET owner_id = ?, "
                    "fencing_token = ?, acquired_at = ?, "
                    "expires_at = ?, heartbeat_at = ? "
                    "WHERE run_id = ?",
                    (
                        owner_id, token, acquired, now + ttl, now, run_id,
                    ),
                )
        return RunLease(run_id, owner_id, token, acquired, now + ttl)

    def renew(
        self,
        run_id: str,
        owner_id: str,
        fencing_token: int,
        *,
        ttl: float = 300.0,
        now: float | None = None,
    ) -> RunLease | None:
        now = time.time() if now is None else now
        with self.store._transaction() as conn:
            cursor = conn.execute(
                "UPDATE run_leases SET expires_at = ?, heartbeat_at = ? "
                "WHERE run_id = ? AND owner_id = ? "
                "AND fencing_token = ? AND expires_at > ?",
                (
                    now + ttl, now, run_id, owner_id,
                    int(fencing_token), now,
                ),
            )
            if cursor.rowcount != 1:
                return None
        return RunLease(
            run_id, owner_id, int(fencing_token), now, now + ttl
        )

    def validate(
        self,
        run_id: str,
        owner_id: str,
        fencing_token: int,
        *,
        now: float | None = None,
    ) -> bool:
        now = time.time() if now is None else now
        with self.store._connect() as conn:
            row = conn.execute(
                "SELECT owner_id, fencing_token, expires_at "
                "FROM run_leases WHERE run_id = ?",
                (run_id,),
            ).fetchone()
        return bool(
            row is not None
            and row["owner_id"] == owner_id
            and int(row["fencing_token"]) == int(fencing_token)
            and float(row["expires_at"]) > now
        )

    def current(self, run_id: str) -> RunLease | None:
        with self.store._connect() as conn:
            row = conn.execute(
                "SELECT * FROM run_leases WHERE run_id = ?",
                (run_id,),
            ).fetchone()
        if row is None:
            return None
        return RunLease(
            run_id=row["run_id"],
            owner_id=row["owner_id"],
            fencing_token=int(row["fencing_token"]),
            acquired_at=float(row["acquired_at"]),
            expires_at=float(row["expires_at"]),
        )

    def release(
        self,
        run_id: str,
        owner_id: str,
        fencing_token: int,
    ) -> bool:
        with self.store._transaction() as conn:
            cursor = conn.execute(
                "UPDATE run_leases SET expires_at = 0, heartbeat_at = ? "
                "WHERE run_id = ? AND owner_id = ? "
                "AND fencing_token = ?",
                (time.time(), run_id, owner_id, int(fencing_token)),
            )
            return cursor.rowcount == 1


class LeaseKeeper:
    """后台续租；续租失败设置 lost，执行入口必须检查。"""

    def __init__(
        self,
        manager: LeaseManager,
        lease: RunLease,
        *,
        ttl: float,
        on_error: Callable[[Exception], None] | None = None,
    ):
        self.manager = manager
        self.lease = lease
        self.ttl = ttl
        self.on_error = on_error
        self._stop = threading.Event()
        self._lost = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def lost(self) -> bool:
        return self._lost.is_set()

    def assert_valid(self) -> None:
        if self.lost or not self.manager.validate(
            self.lease.run_id,
            self.lease.owner_id,
            self.lease.fencing_token,
        ):
            self._lost.set()
            raise LeaseLost(
                f"Run {self.lease.run_id} 执行权已丢失"
            )

    def start(self) -> None:
        interval = max(0.05, self.ttl / 3)

        def loop() -> None:
            while not self._stop.wait(interval):
                try:
                    renewed = self.manager.renew(
                        self.lease.run_id,
                        self.lease.owner_id,
                        self.lease.fencing_token,
                        ttl=self.ttl,
                    )
                    if renewed is None:
                        self._lost.set()
                        return
                    self.lease = renewed
                except Exception as exc:
                    self._lost.set()
                    if self.on_error is not None:
                        self.on_error(exc)
                    return

        self._thread = threading.Thread(
            target=loop, name="repomedic-lease", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)
