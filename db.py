import os
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

import logic

EDITABLE = {"ip", "name", "hoster_id", "kind", "next_due", "period_days", "amount", "currency"}
KINDS = ("server", "channel")
BILLINGS = ("period", "daily")
HOSTER_EDITABLE = {"name", "url"}

# servers.hoster / hoster_url — устаревшие текстовые колонки (остались от старой схемы,
# NOT NULL). Читаем хостера только через hoster_id (JOIN), колонки лишь заполняются при вставке.
SCHEMA = """
CREATE TABLE IF NOT EXISTS hosters (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    url TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS servers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ip TEXT NOT NULL,
    name TEXT NOT NULL,
    hoster TEXT NOT NULL,
    hoster_url TEXT NOT NULL,
    next_due TEXT,
    period_days INTEGER NOT NULL,
    amount TEXT NOT NULL,
    currency TEXT NOT NULL,
    last_notified TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS payments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    server_id INTEGER REFERENCES servers(id) ON DELETE SET NULL,
    server_name TEXT NOT NULL,
    paid_at TEXT NOT NULL,
    due_date TEXT NOT NULL,
    amount TEXT NOT NULL,
    currency TEXT NOT NULL
);
"""


@dataclass
class Hoster:
    id: int
    name: str
    url: str


@dataclass
class Server:
    id: int
    ip: str
    name: str
    hoster: str | None
    hoster_url: str | None
    next_due: date | None
    period_days: int
    amount: Decimal
    currency: str
    last_notified: date | None
    hoster_id: int
    kind: str
    billing: str


SELECT = ("SELECT s.*, h.name AS h_name, h.url AS h_url FROM servers s"
          " LEFT JOIN hosters h ON h.id = s.hoster_id")


def _row(r: sqlite3.Row) -> Server:
    return Server(
        id=r["id"], ip=r["ip"], name=r["name"], hoster=r["h_name"],
        hoster_url=r["h_url"],
        next_due=date.fromisoformat(r["next_due"]) if r["next_due"] else None,
        period_days=r["period_days"], amount=Decimal(r["amount"]), currency=r["currency"],
        last_notified=date.fromisoformat(r["last_notified"]) if r["last_notified"] else None,
        hoster_id=r["hoster_id"], kind=r["kind"], billing=r["billing"],
    )


def _store(value):
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    return value


class DB:
    def __init__(self, path: str):
        if path != ":memory:" and os.path.dirname(path):
            os.makedirs(os.path.dirname(path), exist_ok=True)
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.executescript(SCHEMA)
        self._migrate_hosters()
        self._migrate_billing()
        self.conn.commit()

    def _migrate_billing(self) -> None:
        """Идемпотентно: колонка billing и nullable next_due (пересоздание таблицы, id сохраняются)."""
        c = self.conn
        cols = {r["name"]: r for r in c.execute("PRAGMA table_info(servers)")}
        if "billing" not in cols:
            c.execute("ALTER TABLE servers ADD COLUMN billing TEXT NOT NULL DEFAULT 'period'")
        if not cols["next_due"]["notnull"]:
            return
        c.commit()
        names = [r["name"] for r in c.execute("PRAGMA table_info(servers)")]
        ddl = ", ".join(
            f"{r['name']} {r['type']}" + (" PRIMARY KEY AUTOINCREMENT" if r["pk"] else "")
            + (" NOT NULL" if r["notnull"] and r["name"] != "next_due" else "")
            + (f" DEFAULT {r['dflt_value']}" if r["dflt_value"] is not None else "")
            + (" REFERENCES hosters(id)" if r["name"] == "hoster_id" else "")
            for r in c.execute("PRAGMA table_info(servers)")
        )
        col_list = ", ".join(names)
        c.execute("PRAGMA foreign_keys=OFF")   # иначе DROP TABLE обнулит payments.server_id
        try:
            c.execute("BEGIN")
            seq = c.execute("SELECT seq FROM sqlite_sequence WHERE name='servers'").fetchone()
            c.execute(f"CREATE TABLE servers_new ({ddl})")
            c.execute(f"INSERT INTO servers_new ({col_list}) SELECT {col_list} FROM servers")
            c.execute("DROP TABLE servers")
            c.execute("ALTER TABLE servers_new RENAME TO servers")
            if seq:
                c.execute("DELETE FROM sqlite_sequence WHERE name='servers'")
                c.execute("INSERT INTO sqlite_sequence (name, seq) VALUES ('servers', ?)", (seq[0],))
            c.execute("COMMIT")
        except Exception:
            c.execute("ROLLBACK")
            raise
        finally:
            c.execute("PRAGMA foreign_keys=ON")

    def _migrate_hosters(self) -> None:
        """Идемпотентно: колонка hoster_id + справочник из старых текстовых hoster/hoster_url."""
        cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(servers)")}
        if "hoster_id" not in cols:
            self.conn.execute("ALTER TABLE servers ADD COLUMN hoster_id INTEGER REFERENCES hosters(id)")
        if "kind" not in cols:
            self.conn.execute("ALTER TABLE servers ADD COLUMN kind TEXT NOT NULL DEFAULT 'server'")
        pairs = self.conn.execute(
            "SELECT DISTINCT hoster, hoster_url FROM servers"
            " WHERE hoster_id IS NULL AND hoster != '' ORDER BY id"
        ).fetchall()
        for name, url in pairs:
            r = self.conn.execute(
                "SELECT id FROM hosters WHERE name=? AND url=? ORDER BY id LIMIT 1", (name, url)
            ).fetchone()
            hid = r["id"] if r else self.conn.execute(
                "INSERT INTO hosters (name, url) VALUES (?,?)", (name, url)).lastrowid
            self.conn.execute(
                "UPDATE servers SET hoster_id=? WHERE hoster_id IS NULL AND hoster=? AND hoster_url=?",
                (hid, name, url))

    def add_hoster(self, name: str, url: str) -> int:
        cur = self.conn.execute("INSERT INTO hosters (name, url) VALUES (?,?)", (name, url))
        self.conn.commit()
        return cur.lastrowid

    def get_hoster(self, hoster_id: int) -> Hoster | None:
        r = self.conn.execute("SELECT * FROM hosters WHERE id=?", (hoster_id,)).fetchone()
        return Hoster(r["id"], r["name"], r["url"]) if r else None

    def list_hosters(self) -> list[tuple[Hoster, int]]:
        rows = self.conn.execute(
            "SELECT h.*, (SELECT COUNT(*) FROM servers s WHERE s.hoster_id=h.id) AS n"
            " FROM hosters h ORDER BY h.name, h.id").fetchall()
        return [(Hoster(r["id"], r["name"], r["url"]), r["n"]) for r in rows]

    def update_hoster(self, hoster_id: int, field: str, value: str) -> None:
        if field not in HOSTER_EDITABLE:
            raise ValueError(f"field not editable: {field}")
        self.conn.execute(f"UPDATE hosters SET {field}=? WHERE id=?", (value, hoster_id))
        self.conn.commit()

    def delete_hoster(self, hoster_id: int) -> bool:
        """False, если у хостера есть серверы (или его нет); True, если удалён."""
        n = self.conn.execute("SELECT COUNT(*) FROM servers WHERE hoster_id=?", (hoster_id,)).fetchone()[0]
        if n:
            return False
        cur = self.conn.execute("DELETE FROM hosters WHERE id=?", (hoster_id,))
        self.conn.commit()
        return cur.rowcount > 0

    def servers_by_hoster(self, hoster_id: int) -> list[Server]:
        rows = self.conn.execute(SELECT + " WHERE s.hoster_id=? ORDER BY s.next_due IS NULL, s.next_due, s.name",
                                 (hoster_id,)).fetchall()
        return [_row(r) for r in rows]

    def add_server(self, ip, name, hoster_id: int | None, next_due: date, period_days: int,
                   amount: Decimal, currency: str, kind: str = "server",
                   billing: str = "period") -> int:
        if kind not in KINDS:
            raise ValueError(f"bad kind: {kind}")
        if billing not in BILLINGS:
            raise ValueError(f"bad billing: {billing}")
        if billing == "daily":
            next_due, period_days = None, 1
        elif next_due is None:
            raise ValueError("next_due is required for period billing")
        if hoster_id is None and kind != "channel":
            raise ValueError("hoster is required for a server")
        h = self.get_hoster(hoster_id) if hoster_id is not None else Hoster(0, "", "")
        if h is None:
            raise ValueError(f"hoster not found: {hoster_id}")
        cur = self.conn.execute(
            "INSERT INTO servers (ip, name, hoster, hoster_url, hoster_id, next_due, period_days,"
            " amount, currency, created_at, kind, billing) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (ip, name, h.name, h.url, hoster_id, next_due.isoformat() if next_due else None,
             period_days, str(amount), currency, datetime.now().isoformat(timespec="seconds"),
             kind, billing),
        )
        self.conn.commit()
        return cur.lastrowid

    def get(self, server_id: int) -> Server | None:
        r = self.conn.execute(SELECT + " WHERE s.id=?", (server_id,)).fetchone()
        return _row(r) if r else None

    def list_servers(self) -> list[Server]:
        rows = self.conn.execute(SELECT + " ORDER BY s.next_due IS NULL, s.next_due, s.name").fetchall()
        return [_row(r) for r in rows]

    def update_field(self, server_id: int, field: str, value) -> None:
        if field not in EDITABLE:
            raise ValueError(f"field not editable: {field}")
        if field == "kind" and value not in KINDS:
            raise ValueError(f"bad kind: {value}")
        if field in ("hoster_id", "kind"):
            cur = self.get(server_id)
            if cur is not None:
                kind = value if field == "kind" else cur.kind
                hid = value if field == "hoster_id" else cur.hoster_id
                if kind != "channel" and hid is None:
                    raise ValueError("hoster is required for a server")
        sql = f"UPDATE servers SET {field}=?" + (", last_notified=NULL" if field == "next_due" else "")
        self.conn.execute(sql + " WHERE id=?", (_store(value), server_id))
        self.conn.commit()

    def set_daily(self, server_id: int, price: Decimal) -> None:
        """Перевести в посуточную оплату: amount = цена за сутки, без даты и напоминаний."""
        self.conn.execute(
            "UPDATE servers SET billing='daily', next_due=NULL, period_days=1, amount=?,"
            " last_notified=NULL WHERE id=?", (str(price), server_id))
        self.conn.commit()

    def set_periodic(self, server_id: int, next_due: date, period_days: int, amount: Decimal) -> None:
        self.conn.execute(
            "UPDATE servers SET billing='period', next_due=?, period_days=?, amount=?,"
            " last_notified=NULL WHERE id=?",
            (next_due.isoformat(), period_days, str(amount), server_id))
        self.conn.commit()

    def delete(self, server_id: int) -> None:
        self.conn.execute("DELETE FROM servers WHERE id=?", (server_id,))
        self.conn.commit()

    def mark_paid(self, server_id: int, paid_at: date) -> Server:
        s = self.get(server_id)
        if s is None:
            raise KeyError(server_id)
        if s.billing == "daily":
            raise ValueError("daily billing has no payments to mark")
        self.conn.execute(
            "INSERT INTO payments (server_id, server_name, paid_at, due_date, amount, currency)"
            " VALUES (?,?,?,?,?,?)",
            (s.id, s.name, paid_at.isoformat(), s.next_due.isoformat(), str(s.amount), s.currency),
        )
        self.conn.execute(
            "UPDATE servers SET next_due=?, last_notified=NULL WHERE id=?",
            (logic.next_due(s.next_due, s.period_days).isoformat(), s.id),
        )
        self.conn.commit()
        return self.get(server_id)

    def set_notified(self, server_id: int, day: date) -> None:
        self.conn.execute("UPDATE servers SET last_notified=? WHERE id=?", (day.isoformat(), server_id))
        self.conn.commit()

    def payments_between(self, start: date, end: date) -> list[tuple[Decimal, str]]:
        rows = self.conn.execute(
            "SELECT amount, currency FROM payments WHERE paid_at>=? AND paid_at<? ORDER BY paid_at, id",
            (start.isoformat(), end.isoformat()),
        ).fetchall()
        return [(Decimal(r["amount"]), r["currency"]) for r in rows]

    def close(self) -> None:
        self.conn.close()
