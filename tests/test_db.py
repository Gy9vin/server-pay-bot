from datetime import date
from decimal import Decimal as D
import pytest
from db import DB

@pytest.fixture
def db(tmp_path):
    return DB(str(tmp_path / "t.db"))

def add(db, **kw):
    if "hoster_id" not in kw:
        kw["hoster_id"] = db.add_hoster("NLS", "example.com")
    a = dict(ip="1.2.3.4", name="KZ", hoster_id=None,
             next_due=date(2026,11,5), period_days=30, amount=D("1500.50"), currency="RUB")
    a.update(kw)
    return db.add_server(**a)

def test_add_get_list_sorted(db):
    a = add(db, name="B", next_due=date(2026,12,1))
    b = add(db, name="A", next_due=date(2026,11,1))
    s = db.get(a)
    assert s.amount == D("1500.50") and s.currency == "RUB" and s.next_due == date(2026,12,1)
    assert [x.id for x in db.list_servers()] == [b, a]

def test_mark_paid_shifts_and_logs(db):
    i = add(db)
    db.set_notified(i, date(2026,11,5))
    s = db.mark_paid(i, date(2026,11,4))
    assert s.next_due == date(2026,12,5) and s.last_notified is None
    assert db.payments_between(date(2026,11,1), date(2026,12,1)) == [(D("1500.50"), "RUB")]

def test_history_survives_delete(db):
    i = add(db)
    db.mark_paid(i, date(2026,11,4))
    db.delete(i)
    assert db.get(i) is None
    assert db.payments_between(date(2026,11,1), date(2026,12,1)) == [(D("1500.50"), "RUB")]

def test_update_field(db):
    i = add(db)
    db.set_notified(i, date(2026,11,5))
    db.update_field(i, "next_due", date(2026,11,20))
    s = db.get(i)
    assert s.next_due == date(2026,11,20) and s.last_notified is None
    db.update_field(i, "amount", D("10"))
    assert db.get(i).amount == D("10")
    with pytest.raises(ValueError):
        db.update_field(i, "id", 5)


OLD_SCHEMA = """
CREATE TABLE servers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ip TEXT NOT NULL, name TEXT NOT NULL, hoster TEXT NOT NULL, hoster_url TEXT NOT NULL,
    next_due TEXT NOT NULL, period_days INTEGER NOT NULL, amount TEXT NOT NULL,
    currency TEXT NOT NULL, last_notified TEXT, created_at TEXT NOT NULL
);
CREATE TABLE payments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    server_id INTEGER REFERENCES servers(id) ON DELETE SET NULL,
    server_name TEXT NOT NULL, paid_at TEXT NOT NULL, due_date TEXT NOT NULL,
    amount TEXT NOT NULL, currency TEXT NOT NULL
);
"""


def _old_db(path):
    import sqlite3
    c = sqlite3.connect(path)
    c.executescript(OLD_SCHEMA)
    rows = [("1.1.1.1", "A", "NLS", "example.com"), ("2.2.2.2", "B", "NLS", "example.com"),
            ("3.3.3.3", "C", "Other", "example.org")]
    for ip, name, h, u in rows:
        c.execute("INSERT INTO servers (ip,name,hoster,hoster_url,next_due,period_days,amount,currency,"
                  "last_notified,created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                  (ip, name, h, u, "2026-11-05", 30, "10.50", "USD", "2026-11-04", "2026-01-01T00:00:00"))
    c.execute("INSERT INTO payments (server_id,server_name,paid_at,due_date,amount,currency)"
              " VALUES (1,'A','2026-10-05','2026-10-05','10.50','USD')")
    c.execute("INSERT INTO servers (ip,name,hoster,hoster_url,next_due,period_days,amount,currency,created_at)"
              " VALUES ('9.9.9.9','gone','x','y','2026-11-05',30,'1','RUB','2026-01-01T00:00:00')")
    c.execute("DELETE FROM servers WHERE name='gone'")   # sqlite_sequence = 4: id 4 не должен переиспользоваться
    c.commit()
    c.close()


def test_migration_old_db(tmp_path):
    path = str(tmp_path / "old.db")
    _old_db(path)
    db = DB(path)
    hs = db.list_hosters()
    assert [(h.name, h.url, n) for h, n in hs] == [("NLS", "example.com", 2), ("Other", "example.org", 1)]
    servers = db.list_servers()
    assert [(s.name, s.hoster, s.hoster_url) for s in servers] == [
        ("A", "NLS", "example.com"), ("B", "NLS", "example.com"), ("C", "Other", "example.org")]
    assert [s.kind for s in servers] == ["server"] * 3   # миграция kind: старые строки -> 'server'
    assert all(s.hoster_id for s in servers) and servers[0].hoster_id == servers[1].hoster_id
    s = servers[0]
    assert (s.ip, s.amount, s.currency, s.next_due, s.period_days, s.last_notified) == (
        "1.1.1.1", D("10.50"), "USD", date(2026, 11, 5), 30, date(2026, 11, 4))
    assert db.payments_between(date(2026, 10, 1), date(2026, 11, 1)) == [(D("10.50"), "USD")]
    ids = [(h.id, n) for h, n in hs]
    db.conn.close()
    db2 = DB(path)   # повторное открытие ничего не дублирует
    assert [(h.id, n) for h, n in db2.list_hosters()] == ids
    assert len(db2.list_servers()) == 3
    # новая запись на мигрированной БД работает (старые NOT NULL-колонки)
    new_id = db2.add_server("4.4.4.4", "D", hs[0][0].id, date(2026, 12, 1), 30, D("1"), "RUB")
    assert new_id == 5   # счётчик AUTOINCREMENT пережил пересоздание таблицы
    assert db2.list_hosters()[0][1] == 3


def test_hoster_crud_and_shared_update(db):
    h = db.add_hoster("Zeta", "z.example.com")
    a = db.add_hoster("Alpha", "a.example.com")
    assert [x.name for x, _ in db.list_hosters()] == ["Alpha", "Zeta"]
    s1, s2 = add(db, hoster_id=h), add(db, name="X", hoster_id=h)
    assert dict((x.id, n) for x, n in db.list_hosters())[h] == 2
    db.update_hoster(h, "url", "new.example.com")
    db.update_hoster(h, "name", "Zeta2")
    for i in (s1, s2):
        assert (db.get(i).hoster, db.get(i).hoster_url) == ("Zeta2", "new.example.com")
    with pytest.raises(ValueError):
        db.update_hoster(h, "id", 5)
    assert db.get_hoster(h).name == "Zeta2" and db.get_hoster(9999) is None
    assert [s.id for s in db.servers_by_hoster(h)] == [s1, s2]


def test_delete_hoster_only_without_servers(db):
    h = db.add_hoster("Zeta", "z.example.com")
    i = add(db, hoster_id=h)
    assert db.delete_hoster(h) is False and db.get_hoster(h) is not None
    db.delete(i)
    assert db.delete_hoster(h) is True and db.get_hoster(h) is None


def test_change_server_hoster(db):
    i = add(db)
    h2 = db.add_hoster("Other", "o.example.com")
    db.update_field(i, "hoster_id", h2)
    s = db.get(i)
    assert (s.hoster_id, s.hoster, s.hoster_url) == (h2, "Other", "o.example.com")


def test_channel_kind(db):
    i = add(db, ip="—", kind="channel")
    assert db.get(i).kind == "channel" and db.get(i).ip == "—"
    assert db.get(add(db)).kind == "server"
    db.update_field(i, "kind", "server")
    assert db.get(i).kind == "server"
    with pytest.raises(ValueError):
        db.update_field(i, "kind", "bogus")
    with pytest.raises(ValueError):
        add(db, kind="bogus")


def test_channel_without_hoster(tmp_path):
    path = str(tmp_path / "t.db")
    db = DB(path)
    i = db.add_server("—", "Link", None, date(2026, 11, 5), 30, D("5"), "RUB", "channel")
    s = db.get(i)
    assert (s.hoster_id, s.hoster, s.hoster_url, s.kind) == (None, None, None, "channel")
    assert db.list_hosters() == []
    with pytest.raises(ValueError):
        db.add_server("1.1.1.1", "S", None, date(2026, 11, 5), 30, D("5"), "RUB")
    h = db.add_hoster("NLS", "example.com")
    sid = add(db, hoster_id=h)
    with pytest.raises(ValueError):
        db.update_field(sid, "hoster_id", None)      # у сервера хостер обязателен
    with pytest.raises(ValueError):
        db.update_field(i, "kind", "server")         # канал без хостера -> сервер нельзя
    db.update_field(i, "hoster_id", h)
    db.update_field(i, "kind", "server")
    db.update_field(i, "kind", "channel")
    db.update_field(i, "hoster_id", None)
    db.conn.close()
    db2 = DB(path)                                    # повторное открытие не создаёт пустого хостера
    assert [(x.name, n) for x, n in db2.list_hosters()] == [("NLS", 1)]
    assert db2.get(i).hoster_id is None


def test_migration_billing_nullable_next_due(tmp_path):
    path = str(tmp_path / "old.db")
    _old_db(path)
    db = DB(path)
    cols = {r["name"]: r for r in db.conn.execute("PRAGMA table_info(servers)")}
    assert cols["next_due"]["notnull"] == 0 and "billing" in cols
    servers = db.list_servers()
    assert [s.billing for s in servers] == ["period"] * 3
    assert [s.id for s in servers] == [1, 2, 3] and servers[0].next_due == date(2026, 11, 5)
    # платёж остался привязан к серверу (DROP TABLE не обнулил FK)
    assert db.conn.execute("SELECT server_id FROM payments").fetchone()[0] == 1
    assert db.conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert db.conn.execute("PRAGMA foreign_key_check").fetchall() == []
    i = db.add_server("—", "Day", None, None, 99, D("150"), "RUB", "channel", "daily")
    s = db.get(i)
    assert (s.billing, s.next_due, s.period_days, s.amount) == ("daily", None, 1, D("150"))
    db.conn.close()
    db2 = DB(path)    # повторное открытие: ничего не пересоздаётся и не теряется
    assert len(db2.list_servers()) == 4 and db2.get(i).next_due is None


def test_daily_last_in_order_and_set_helpers(db):
    h = db.add_hoster("NLS", "example.com")
    d = add(db, name="Day", billing="daily", kind="channel", next_due=None, hoster_id=h)
    p = add(db, name="Per", hoster_id=h)
    assert [s.id for s in db.list_servers()] == [p, d]
    assert [s.id for s in db.servers_by_hoster(db.get(d).hoster_id)] == [p, d]
    with pytest.raises(ValueError):
        db.mark_paid(d, date(2026, 11, 1))
    with pytest.raises(ValueError):
        add(db, next_due=None)                            # период без даты нельзя
    db.set_daily(p, D("7"))
    s = db.get(p)
    assert (s.billing, s.next_due, s.period_days, s.amount, s.last_notified) == ("daily", None, 1, D("7"), None)
    db.set_periodic(p, date(2026, 12, 1), 90, D("100"))
    s = db.get(p)
    assert (s.billing, s.next_due, s.period_days, s.amount) == ("period", date(2026, 12, 1), 90, D("100"))
