"""冷链口岸放行台：扎根轻量本地库 sqlite3，自管布控标与保税冷库位。

数据全部落本地文件（默认 :memory:），上游只提供“已经尾摘要核平”的运单。
放行证一旦开具即冻结——SQL 触发器禁止 UPDATE/DELETE，任何改写尝试直接
报错，保证回查拿到的永远是发证当时的温控快照与裁定。
"""

from __future__ import annotations

import enum
import sqlite3
from typing import Any, Dict, List, Optional


class ReleaseDecision(enum.Enum):
    RELEASED = "released"                    # 准予通关
    TEMP_HOLD = "temp_excursion_hold"       # 超温漂移扣留
    INSPECTION_HOLD = "inspection_hold"     # 海关抽检布控扣检
    STORAGE_PENDING = "storage_pending"     # 保税冷库位不足，暂缓入库


_SCHEMA = """
CREATE TABLE waybill_state (
    waybill_id   TEXT PRIMARY KEY,
    shipment_id  TEXT NOT NULL,
    max_temp     REAL NOT NULL,
    temp_limit   REAL NOT NULL,
    digest       TEXT NOT NULL,
    seq          INTEGER NOT NULL
);
CREATE TABLE shipment_latest (
    shipment_id  TEXT PRIMARY KEY,
    waybill_id   TEXT NOT NULL,
    max_temp     REAL NOT NULL,
    temp_limit   REAL NOT NULL,
    digest       TEXT NOT NULL,
    seq          INTEGER NOT NULL
);
CREATE TABLE inspection_flags (
    shipment_id TEXT PRIMARY KEY,
    reason      TEXT NOT NULL
);
CREATE TABLE cold_zones (
    zone       TEXT PRIMARY KEY,
    capacity   INTEGER NOT NULL,
    occupied   INTEGER NOT NULL CHECK (occupied >= 0 AND occupied <= capacity)
);
CREATE TABLE release_certs (
    cert_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    shipment_id TEXT NOT NULL,
    waybill_id  TEXT NOT NULL,
    decision    TEXT NOT NULL,
    max_temp    REAL NOT NULL,
    temp_limit  REAL NOT NULL,
    digest      TEXT NOT NULL,
    issued_at   TEXT NOT NULL DEFAULT (datetime('now'))
);
-- 放行证防改写：更新与删除一律拒绝
CREATE TRIGGER trg_cert_no_update BEFORE UPDATE ON release_certs
BEGIN
    SELECT RAISE(ABORT, 'release certificates are immutable');
END;
CREATE TRIGGER trg_cert_no_delete BEFORE DELETE ON release_certs
BEGIN
    SELECT RAISE(ABORT, 'release certificates are immutable');
END;
"""


class PortDesk:
    def __init__(self, db_path: str = ":memory:") -> None:
        self._db = sqlite3.connect(db_path)
        self._db.execute("PRAGMA foreign_keys = ON")
        self._db.executescript(_SCHEMA)
        self._seq = 0
        self._db.commit()

    def close(self) -> None:
        self._db.close()

    # ---------- 上游核平运单接入 ----------
    def ingest_cleared_waybill(self, record: Dict[str, Any]) -> None:
        """接收一张已通过尾摘要核平的运单，登记其最高温漂快照。"""
        self._seq += 1
        cur = self._db.cursor()
        cur.execute(
            "INSERT OR REPLACE INTO waybill_state VALUES (?,?,?,?,?,?)",
            (
                record["waybill_id"],
                record["shipment_id"],
                float(record["max_temp"]),
                float(record["temp_limit"]),
                record["digest"],
                self._seq,
            ),
        )
        cur.execute(
            """
            INSERT INTO shipment_latest VALUES (?,?,?,?,?,?)
            ON CONFLICT(shipment_id) DO UPDATE SET
                waybill_id=excluded.waybill_id, max_temp=excluded.max_temp,
                temp_limit=excluded.temp_limit, digest=excluded.digest,
                seq=excluded.seq
            WHERE excluded.seq > shipment_latest.seq
            """,
            (
                record["shipment_id"],
                record["waybill_id"],
                float(record["max_temp"]),
                float(record["temp_limit"]),
                record["digest"],
                self._seq,
            ),
        )
        self._db.commit()

    def latest_snapshot(self, shipment_id: str) -> Optional[Dict[str, Any]]:
        row = self._db.execute(
            "SELECT waybill_id, max_temp, temp_limit, digest, seq "
            "FROM shipment_latest WHERE shipment_id=?",
            (shipment_id,),
        ).fetchone()
        if row is None:
            return None
        return {
            "waybill_id": row[0],
            "max_temp": row[1],
            "temp_limit": row[2],
            "digest": row[3],
            "seq": row[4],
        }

    # ---------- 口岸本地管控 ----------
    def flag_inspection(self, shipment_id: str, reason: str = "random") -> None:
        self._db.execute(
            "INSERT OR REPLACE INTO inspection_flags VALUES (?,?)",
            (shipment_id, reason),
        )
        self._db.commit()

    def clear_inspection(self, shipment_id: str) -> None:
        self._db.execute(
            "DELETE FROM inspection_flags WHERE shipment_id=?", (shipment_id,)
        )
        self._db.commit()

    def add_cold_zone(self, zone: str, capacity: int) -> None:
        self._db.execute(
            "INSERT INTO cold_zones VALUES (?, ?, 0)", (zone, int(capacity))
        )
        self._db.commit()

    def occupy_slots(self, zone: str, n: int) -> None:
        """占用库位；容量不足时抛 IntegrityError（CHECK 约束兜底）。"""
        self._db.execute(
            "UPDATE cold_zones SET occupied = occupied + ? WHERE zone=?",
            (int(n), zone),
        )
        self._db.commit()

    def free_slots(self, zone: str, n: int) -> None:
        self._db.execute(
            "UPDATE cold_zones SET occupied = occupied - ? WHERE zone=?",
            (int(n), zone),
        )
        self._db.commit()

    def free_capacity(self) -> int:
        row = self._db.execute(
            "SELECT COALESCE(SUM(capacity - occupied), 0) FROM cold_zones"
        ).fetchone()
        return int(row[0])

    # ---------- 四向验算裁定 ----------
    def evaluate(self, shipment_id: str) -> ReleaseDecision:
        snap = self.latest_snapshot(shipment_id)
        if snap is None:
            raise KeyError(f"no cleared waybill for shipment {shipment_id}")
        flagged = self._db.execute(
            "SELECT 1 FROM inspection_flags WHERE shipment_id=?", (shipment_id,)
        ).fetchone()
        # 优先级：超温 > 布控扣检 > 库位暂缓 > 放行
        if snap["max_temp"] > snap["temp_limit"]:
            return ReleaseDecision.TEMP_HOLD
        if flagged is not None:
            return ReleaseDecision.INSPECTION_HOLD
        if self.free_capacity() <= 0:
            return ReleaseDecision.STORAGE_PENDING
        return ReleaseDecision.RELEASED

    def issue_certificate(self, shipment_id: str) -> Dict[str, Any]:
        """按当前最新温控快照开具放行证；证书此后不可改写。"""
        snap = self.latest_snapshot(shipment_id)
        if snap is None:
            raise KeyError(f"no cleared waybill for shipment {shipment_id}")
        decision = self.evaluate(shipment_id)
        cur = self._db.execute(
            """
            INSERT INTO release_certs
                (shipment_id, waybill_id, decision, max_temp, temp_limit, digest)
            VALUES (?,?,?,?,?,?)
            """,
            (
                shipment_id,
                snap["waybill_id"],
                decision.value,
                snap["max_temp"],
                snap["temp_limit"],
                snap["digest"],
            ),
        )
        self._db.commit()
        return self.get_certificate(cur.lastrowid)

    def get_certificate(self, cert_id: int) -> Dict[str, Any]:
        row = self._db.execute(
            "SELECT cert_id, shipment_id, waybill_id, decision, max_temp, "
            "temp_limit, digest, issued_at FROM release_certs WHERE cert_id=?",
            (cert_id,),
        ).fetchone()
        if row is None:
            raise KeyError(f"certificate {cert_id} not found")
        return {
            "cert_id": row[0],
            "shipment_id": row[1],
            "waybill_id": row[2],
            "decision": ReleaseDecision(row[3]),
            "max_temp": row[4],
            "temp_limit": row[5],
            "digest": row[6],
            "issued_at": row[7],
        }

    def list_certificates(self, shipment_id: str) -> List[Dict[str, Any]]:
        rows = self._db.execute(
            "SELECT cert_id FROM release_certs WHERE shipment_id=? ORDER BY cert_id",
            (shipment_id,),
        ).fetchall()
        return [self.get_certificate(r[0]) for r in rows]

    def attempt_tamper_certificate(self, cert_id: int) -> str:
        """供验收调用：尝试改写旧证，必须被触发器拒绝并返回错误信息。"""
        try:
            self._db.execute(
                "UPDATE release_certs SET decision='released' WHERE cert_id=?",
                (cert_id,),
            )
            self._db.commit()
        except sqlite3.IntegrityError as exc:
            self._db.rollback()
            return str(exc)
        raise AssertionError("immutability trigger failed to fire")
