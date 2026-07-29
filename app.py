#!/usr/bin/env python3
"""Local-first investment thesis and evidence ledger."""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
from datetime import date, datetime, timezone
from functools import partial
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote, urlparse

ROOT = Path(__file__).resolve().parent
WEB_DIR = ROOT / "web"
DEFAULT_DB = ROOT / "data" / "invested.db"
MAX_BODY_BYTES = 1_000_000

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS assets (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL CHECK(length(trim(name)) > 0),
    market_type TEXT NOT NULL CHECK(market_type IN ('primary', 'secondary')),
    investment_date TEXT NOT NULL,
    currency TEXT NOT NULL CHECK(currency IN ('CNY', 'USD', 'HKD', 'EUR', 'JPY')),
    invested_cost REAL NOT NULL CHECK(invested_cost >= 0),
    position_text TEXT NOT NULL CHECK(length(trim(position_text)) > 0),
    current_value REAL CHECK(current_value >= 0),
    next_review_date TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active', 'exited')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS theses (
    id INTEGER PRIMARY KEY,
    asset_id INTEGER NOT NULL REFERENCES assets(id) ON DELETE CASCADE,
    statement TEXT NOT NULL CHECK(length(trim(statement)) > 0),
    falsifier TEXT NOT NULL CHECK(length(trim(falsifier)) > 0),
    status TEXT NOT NULL DEFAULT 'unverified'
        CHECK(status IN ('unverified', 'supported', 'weakened', 'refuted')),
    next_check_date TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS evidence (
    id INTEGER PRIMARY KEY,
    asset_id INTEGER NOT NULL REFERENCES assets(id) ON DELETE CASCADE,
    thesis_id INTEGER REFERENCES theses(id) ON DELETE SET NULL,
    title TEXT NOT NULL CHECK(length(trim(title)) > 0),
    source_url TEXT,
    source_date TEXT NOT NULL,
    source_type TEXT NOT NULL
        CHECK(source_type IN ('official', 'regulatory', 'company', 'media', 'interview', 'model')),
    evidence_grade TEXT NOT NULL CHECK(evidence_grade IN ('A', 'B', 'C', 'D')),
    boundary TEXT NOT NULL
        CHECK(boundary IN ('fact', 'company_claim', 'inference', 'pending')),
    stance TEXT NOT NULL CHECK(stance IN ('supports', 'contradicts', 'neutral')),
    note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS snapshots (
    id INTEGER PRIMARY KEY,
    asset_id INTEGER NOT NULL REFERENCES assets(id) ON DELETE CASCADE,
    snapshot_date TEXT NOT NULL,
    value REAL NOT NULL CHECK(value >= 0),
    basis TEXT NOT NULL CHECK(length(trim(basis)) > 0),
    source_url TEXT,
    created_at TEXT NOT NULL,
    UNIQUE(asset_id, snapshot_date)
);

CREATE TABLE IF NOT EXISTS reviews (
    id INTEGER PRIMARY KEY,
    asset_id INTEGER NOT NULL REFERENCES assets(id) ON DELETE CASCADE,
    review_date TEXT NOT NULL,
    decision TEXT NOT NULL CHECK(decision IN ('hold', 'add', 'reduce', 'exit', 'wait')),
    summary TEXT NOT NULL CHECK(length(trim(summary)) > 0),
    next_review_date TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_theses_due ON theses(next_check_date, status);
CREATE INDEX IF NOT EXISTS idx_evidence_asset ON evidence(asset_id, created_at);
CREATE INDEX IF NOT EXISTS idx_snapshots_asset ON snapshots(asset_id, snapshot_date);
CREATE INDEX IF NOT EXISTS idx_reviews_asset ON reviews(asset_id, review_date);
"""

VALID_ENUMS = {
    "market_type": {"primary", "secondary"},
    "currency": {"CNY", "USD", "HKD", "EUR", "JPY"},
    "thesis_status": {"unverified", "supported", "weakened", "refuted"},
    "source_type": {"official", "regulatory", "company", "media", "interview", "model"},
    "evidence_grade": {"A", "B", "C", "D"},
    "boundary": {"fact", "company_claim", "inference", "pending"},
    "stance": {"supports", "contradicts", "neutral"},
    "decision": {"hold", "add", "reduce", "exit", "wait"},
}


class ValidationError(ValueError):
    pass


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(db_path)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def init_db(db_path: Path) -> None:
    with connect(db_path) as connection:
        connection.executescript(SCHEMA)


def required_text(payload: dict, field: str) -> str:
    value = str(payload.get(field, "")).strip()
    if not value:
        raise ValidationError(f"{field} 不能为空")
    return value


def optional_text(payload: dict, field: str) -> str | None:
    value = str(payload.get(field, "")).strip()
    return value or None


def valid_enum(payload: dict, field: str, enum_name: str | None = None) -> str:
    value = required_text(payload, field)
    if value not in VALID_ENUMS[enum_name or field]:
        raise ValidationError(f"{field} 取值无效")
    return value


def valid_date(payload: dict, field: str) -> str:
    value = required_text(payload, field)
    try:
        date.fromisoformat(value)
    except ValueError as exc:
        raise ValidationError(f"{field} 必须是有效日期") from exc
    return value


def valid_number(payload: dict, field: str, *, optional: bool = False) -> float | None:
    raw = payload.get(field)
    if optional and (raw is None or str(raw).strip() == ""):
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError) as exc:
        raise ValidationError(f"{field} 必须是数字") from exc
    if not math.isfinite(value) or value < 0:
        raise ValidationError(f"{field} 必须是非负有限数字")
    return value


def valid_id(payload: dict, field: str) -> int:
    raw = required_text(payload, field)
    if not raw.isdigit() or int(raw) <= 0:
        raise ValidationError(f"{field} 必须是有效编号")
    return int(raw)


def valid_url(payload: dict, field: str) -> str | None:
    value = optional_text(payload, field)
    if not value:
        return None
    parsed = urlparse(value)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValidationError(f"{field} 必须是 http 或 https 链接")
    return value


def ensure_asset(connection: sqlite3.Connection, asset_id: int) -> None:
    if not connection.execute("SELECT 1 FROM assets WHERE id = ?", (asset_id,)).fetchone():
        raise ValidationError("资产不存在")


def ensure_thesis_belongs_to_asset(
    connection: sqlite3.Connection, thesis_id: int, asset_id: int
) -> None:
    found = connection.execute(
        "SELECT 1 FROM theses WHERE id = ? AND asset_id = ?", (thesis_id, asset_id)
    ).fetchone()
    if not found:
        raise ValidationError("论点不存在或不属于该资产")


def create_asset(connection: sqlite3.Connection, payload: dict) -> int:
    now = utc_now()
    values = (
        required_text(payload, "name"),
        valid_enum(payload, "market_type"),
        valid_date(payload, "investment_date"),
        valid_enum(payload, "currency"),
        valid_number(payload, "invested_cost"),
        required_text(payload, "position_text"),
        valid_number(payload, "current_value", optional=True),
        valid_date(payload, "next_review_date"),
        now,
        now,
    )
    statement = required_text(payload, "core_thesis")
    falsifier = required_text(payload, "invalidation")

    with connection:
        cursor = connection.execute(
            """
            INSERT INTO assets (
                name, market_type, investment_date, currency, invested_cost,
                position_text, current_value, next_review_date, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            values,
        )
        asset_id = int(cursor.lastrowid)
        connection.execute(
            """
            INSERT INTO theses (
                asset_id, statement, falsifier, status, next_check_date, created_at, updated_at
            ) VALUES (?, ?, ?, 'unverified', ?, ?, ?)
            """,
            (asset_id, statement, falsifier, values[7], now, now),
        )
        if values[6] is not None:
            connection.execute(
                """
                INSERT INTO snapshots (
                    asset_id, snapshot_date, value, basis, source_url, created_at
                ) VALUES (?, ?, ?, ?, NULL, ?)
                """,
                (asset_id, values[2], values[6], "首次记录", now),
            )
    return asset_id


def create_thesis(connection: sqlite3.Connection, payload: dict) -> int:
    asset_id = valid_id(payload, "asset_id")
    ensure_asset(connection, asset_id)
    now = utc_now()
    with connection:
        cursor = connection.execute(
            """
            INSERT INTO theses (
                asset_id, statement, falsifier, status, next_check_date, created_at, updated_at
            ) VALUES (?, ?, ?, 'unverified', ?, ?, ?)
            """,
            (
                asset_id,
                required_text(payload, "statement"),
                required_text(payload, "falsifier"),
                valid_date(payload, "next_check_date"),
                now,
                now,
            ),
        )
    return int(cursor.lastrowid)


def update_thesis_status(connection: sqlite3.Connection, thesis_id: int, payload: dict) -> None:
    status = valid_enum(payload, "status", "thesis_status")
    with connection:
        cursor = connection.execute(
            "UPDATE theses SET status = ?, updated_at = ? WHERE id = ?",
            (status, utc_now(), thesis_id),
        )
    if not cursor.rowcount:
        raise ValidationError("论点不存在")


def create_evidence(connection: sqlite3.Connection, payload: dict) -> int:
    asset_id = valid_id(payload, "asset_id")
    ensure_asset(connection, asset_id)
    thesis_raw = payload.get("thesis_id")
    thesis_id = valid_id(payload, "thesis_id") if thesis_raw not in (None, "") else None
    if thesis_id is not None:
        ensure_thesis_belongs_to_asset(connection, thesis_id, asset_id)
    with connection:
        cursor = connection.execute(
            """
            INSERT INTO evidence (
                asset_id, thesis_id, title, source_url, source_date, source_type,
                evidence_grade, boundary, stance, note, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                asset_id,
                thesis_id,
                required_text(payload, "title"),
                valid_url(payload, "source_url"),
                valid_date(payload, "source_date"),
                valid_enum(payload, "source_type"),
                valid_enum(payload, "evidence_grade"),
                valid_enum(payload, "boundary"),
                valid_enum(payload, "stance"),
                optional_text(payload, "note") or "",
                utc_now(),
            ),
        )
    return int(cursor.lastrowid)


def create_snapshot(connection: sqlite3.Connection, payload: dict) -> int:
    asset_id = valid_id(payload, "asset_id")
    ensure_asset(connection, asset_id)
    snapshot_date = valid_date(payload, "snapshot_date")
    value = valid_number(payload, "value")
    now = utc_now()
    with connection:
        cursor = connection.execute(
            """
            INSERT INTO snapshots (
                asset_id, snapshot_date, value, basis, source_url, created_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(asset_id, snapshot_date) DO UPDATE SET
                value = excluded.value,
                basis = excluded.basis,
                source_url = excluded.source_url,
                created_at = excluded.created_at
            """,
            (
                asset_id,
                snapshot_date,
                value,
                required_text(payload, "basis"),
                valid_url(payload, "source_url"),
                now,
            ),
        )
        connection.execute(
            "UPDATE assets SET current_value = ?, updated_at = ? WHERE id = ?",
            (value, now, asset_id),
        )
    return int(cursor.lastrowid or 0)


def create_review(connection: sqlite3.Connection, payload: dict) -> int:
    asset_id = valid_id(payload, "asset_id")
    ensure_asset(connection, asset_id)
    next_review = valid_date(payload, "next_review_date")
    now = utc_now()
    with connection:
        cursor = connection.execute(
            """
            INSERT INTO reviews (
                asset_id, review_date, decision, summary, next_review_date, created_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                asset_id,
                valid_date(payload, "review_date"),
                valid_enum(payload, "decision"),
                required_text(payload, "summary"),
                next_review,
                now,
            ),
        )
        connection.execute(
            "UPDATE assets SET next_review_date = ?, updated_at = ? WHERE id = ?",
            (next_review, now, asset_id),
        )
    return int(cursor.lastrowid)


def rows(connection: sqlite3.Connection, query: str, params: tuple = ()) -> list[dict]:
    return [dict(row) for row in connection.execute(query, params).fetchall()]


def get_overview(connection: sqlite3.Connection) -> dict:
    assets = rows(
        connection,
        """
        SELECT
            a.*,
            COUNT(t.id) AS thesis_count,
            SUM(CASE WHEN t.status = 'refuted' THEN 1 ELSE 0 END) AS refuted_count,
            SUM(CASE WHEN t.status = 'weakened' THEN 1 ELSE 0 END) AS weakened_count,
            SUM(CASE WHEN t.status = 'supported' THEN 1 ELSE 0 END) AS supported_count
        FROM assets a
        LEFT JOIN theses t ON t.asset_id = a.id
        GROUP BY a.id
        ORDER BY a.status, a.next_review_date, a.name
        """,
    )
    totals = rows(
        connection,
        """
        SELECT currency, SUM(invested_cost) AS invested, SUM(current_value) AS current_value
        FROM assets WHERE status = 'active' GROUP BY currency ORDER BY currency
        """,
    )
    pending = connection.execute(
        "SELECT COUNT(*) FROM theses WHERE status IN ('unverified', 'weakened')"
    ).fetchone()[0]
    overdue = connection.execute(
        """
        SELECT
            (SELECT COUNT(*) FROM assets
             WHERE status = 'active' AND next_review_date < date('now')) +
            (SELECT COUNT(*) FROM theses
             WHERE status != 'refuted' AND next_check_date < date('now'))
        """
    ).fetchone()[0]
    due = rows(
        connection,
        """
        SELECT 'asset' AS kind, a.id AS item_id, a.name AS asset_name,
               '组合复盘' AS title, a.next_review_date AS due_date
        FROM assets a
        WHERE a.status = 'active' AND a.next_review_date <= date('now', '+7 day')
        UNION ALL
        SELECT 'thesis' AS kind, t.id AS item_id, a.name AS asset_name,
               t.statement AS title, t.next_check_date AS due_date
        FROM theses t JOIN assets a ON a.id = t.asset_id
        WHERE t.status != 'refuted' AND t.next_check_date <= date('now', '+7 day')
        ORDER BY due_date
        LIMIT 12
        """,
    )
    recent = rows(
        connection,
        """
        SELECT * FROM (
            SELECT '资产' AS category, name AS title, created_at AS happened_at
            FROM assets
            UNION ALL
            SELECT '论点', a.name || ' · ' || substr(t.statement, 1, 42), t.created_at
            FROM theses t JOIN assets a ON a.id = t.asset_id
            UNION ALL
            SELECT '证据', a.name || ' · ' || e.title, e.created_at
            FROM evidence e JOIN assets a ON a.id = e.asset_id
            UNION ALL
            SELECT '估值', a.name || ' · ' || s.snapshot_date, s.created_at
            FROM snapshots s JOIN assets a ON a.id = s.asset_id
            UNION ALL
            SELECT '复盘', a.name || ' · ' || r.review_date, r.created_at
            FROM reviews r JOIN assets a ON a.id = r.asset_id
        ) ORDER BY happened_at DESC LIMIT 8
        """,
    )
    return {
        "assets": assets,
        "totals": totals,
        "pending_theses": pending,
        "overdue": overdue,
        "due": due,
        "recent": recent,
    }


def get_theses(connection: sqlite3.Connection) -> list[dict]:
    return rows(
        connection,
        """
        SELECT t.*, a.name AS asset_name,
               COUNT(e.id) AS evidence_count,
               SUM(CASE WHEN e.stance = 'supports' THEN 1 ELSE 0 END) AS supports_count,
               SUM(CASE WHEN e.stance = 'contradicts' THEN 1 ELSE 0 END) AS contradicts_count
        FROM theses t
        JOIN assets a ON a.id = t.asset_id
        LEFT JOIN evidence e ON e.thesis_id = t.id
        GROUP BY t.id
        ORDER BY t.next_check_date, t.updated_at DESC
        """,
    )


def get_evidence(connection: sqlite3.Connection) -> list[dict]:
    return rows(
        connection,
        """
        SELECT e.*, a.name AS asset_name, t.statement AS thesis_statement
        FROM evidence e
        JOIN assets a ON a.id = e.asset_id
        LEFT JOIN theses t ON t.id = e.thesis_id
        ORDER BY e.source_date DESC, e.created_at DESC
        """,
    )


def get_reviews(connection: sqlite3.Connection) -> dict:
    return {
        "reviews": rows(
            connection,
            """
            SELECT r.*, a.name AS asset_name
            FROM reviews r JOIN assets a ON a.id = r.asset_id
            ORDER BY r.review_date DESC, r.created_at DESC
            """,
        ),
        "snapshots": rows(
            connection,
            """
            SELECT s.*, a.name AS asset_name, a.currency
            FROM snapshots s JOIN assets a ON a.id = s.asset_id
            ORDER BY s.snapshot_date DESC, s.created_at DESC
            """,
        ),
    }


def export_all(connection: sqlite3.Connection) -> dict:
    return {
        "exported_at": utc_now(),
        "assets": rows(connection, "SELECT * FROM assets ORDER BY id"),
        "theses": rows(connection, "SELECT * FROM theses ORDER BY id"),
        "evidence": rows(connection, "SELECT * FROM evidence ORDER BY id"),
        "snapshots": rows(connection, "SELECT * FROM snapshots ORDER BY id"),
        "reviews": rows(connection, "SELECT * FROM reviews ORDER BY id"),
    }


class AppHandler(SimpleHTTPRequestHandler):
    db_path = DEFAULT_DB

    def send_json(self, payload: object, status: HTTPStatus = HTTPStatus.OK) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def read_json(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError as exc:
            raise ValidationError("请求长度无效") from exc
        if length <= 0 or length > MAX_BODY_BYTES:
            raise ValidationError("请求内容为空或过大")
        try:
            payload = json.loads(self.rfile.read(length))
        except json.JSONDecodeError as exc:
            raise ValidationError("请求不是有效 JSON") from exc
        if not isinstance(payload, dict):
            raise ValidationError("请求必须是对象")
        return payload

    def do_GET(self) -> None:
        route = self.path.split("?", 1)[0]
        if not route.startswith("/api/"):
            return super().do_GET()
        try:
            with connect(self.db_path) as connection:
                if route == "/api/overview":
                    return self.send_json(get_overview(connection))
                if route == "/api/theses":
                    return self.send_json(get_theses(connection))
                if route == "/api/evidence":
                    return self.send_json(get_evidence(connection))
                if route == "/api/reviews":
                    return self.send_json(get_reviews(connection))
                if route == "/api/export":
                    payload = export_all(connection)
                    body = json.dumps(payload, ensure_ascii=False, indent=2).encode()
                    filename = f"长期账本-{date.today().isoformat()}.json"
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header(
                        "Content-Disposition",
                        f"attachment; filename*=UTF-8''{quote(filename)}",
                    )
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    return self.wfile.write(body)
            self.send_json({"error": "接口不存在"}, HTTPStatus.NOT_FOUND)
        except sqlite3.Error:
            self.send_json({"error": "数据库读取失败"}, HTTPStatus.INTERNAL_SERVER_ERROR)

    def do_POST(self) -> None:
        route = self.path.split("?", 1)[0]
        creators = {
            "/api/assets": create_asset,
            "/api/theses": create_thesis,
            "/api/evidence": create_evidence,
            "/api/snapshots": create_snapshot,
            "/api/reviews": create_review,
        }
        if route not in creators:
            return self.send_json({"error": "接口不存在"}, HTTPStatus.NOT_FOUND)
        try:
            payload = self.read_json()
            with connect(self.db_path) as connection:
                record_id = creators[route](connection, payload)
            self.send_json({"id": record_id}, HTTPStatus.CREATED)
        except ValidationError as exc:
            self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
        except (sqlite3.IntegrityError, ValueError):
            self.send_json({"error": "数据不符合约束，请检查后重试"}, HTTPStatus.BAD_REQUEST)
        except sqlite3.Error:
            self.send_json({"error": "数据库写入失败"}, HTTPStatus.INTERNAL_SERVER_ERROR)

    def do_PATCH(self) -> None:
        parts = self.path.split("?", 1)[0].strip("/").split("/")
        if len(parts) != 3 or parts[:2] != ["api", "theses"]:
            return self.send_json({"error": "接口不存在"}, HTTPStatus.NOT_FOUND)
        try:
            thesis_id = int(parts[2])
            payload = self.read_json()
            with connect(self.db_path) as connection:
                update_thesis_status(connection, thesis_id, payload)
            self.send_json({"ok": True})
        except (ValidationError, ValueError) as exc:
            self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
        except sqlite3.Error:
            self.send_json({"error": "数据库写入失败"}, HTTPStatus.INTERNAL_SERVER_ERROR)

    def log_message(self, format: str, *args: object) -> None:
        if self.path.startswith("/api/") and args and str(args[1]).startswith("4"):
            super().log_message(format, *args)


def run(port: int, db_path: Path) -> None:
    host = "127.0.0.1"
    init_db(db_path)
    class BoundAppHandler(AppHandler):
        pass

    BoundAppHandler.db_path = db_path
    handler = partial(BoundAppHandler, directory=str(WEB_DIR))
    server = ThreadingHTTPServer((host, port), handler)
    print(f"长期账本已启动：http://{host}:{port}")
    print(f"数据文件：{db_path}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
    finally:
        server.server_close()


def main() -> None:
    parser = argparse.ArgumentParser(description="长期账本：本地投资论点与证据跟踪工具")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    args = parser.parse_args()
    run(args.port, args.db.resolve())


if __name__ == "__main__":
    main()
