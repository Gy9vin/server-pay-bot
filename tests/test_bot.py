import asyncio
from datetime import date, datetime
from decimal import Decimal as D
from types import SimpleNamespace
from aiogram import Bot
from aiogram.types import CallbackQuery, Update, User
from db import DB
from bot import AdminOnly, build_dispatcher, run_reminders, router
import texts

def test_admin_only_blocks_strangers():
    mw = AdminOnly(42)
    called = []
    async def handler(event, data):
        called.append(1); return "ok"
    run = lambda uid: asyncio.run(mw(handler, object(), {"event_from_user": SimpleNamespace(id=uid) if uid else None}))
    assert run(42) == "ok"
    assert run(7) is None
    assert run(None) is None
    assert called == [1]

def test_stranger_callback_does_nothing(tmp_path):
    # Реальный Dispatcher: чужой ID жмёт paid:{id} из пересланного сообщения.
    db = DB(str(tmp_path / "t.db"))
    i = db.add_server("1.2.3.4", "KZ", db.add_hoster("NLS", "example.com"), date(2026,10,20), 30, D("10"), "USD")
    async def go():
        bot = Bot("123456:test-token")
        router._parent_router = None  # module-level router: отцепить от прошлого теста
        dp = build_dispatcher(db, 42)
        stranger = User(id=7, is_bot=False, first_name="x")
        cb = CallbackQuery(id="1", from_user=stranger, chat_instance="c", data=f"paid:{i}")
        res = await dp.feed_update(bot, Update(update_id=1, callback_query=cb))
        await bot.session.close()
        return res
    asyncio.run(go())
    assert db.get(i).next_due == date(2026,10,20)
    assert db.payments_between(date(2020,1,1), date(2100,1,1)) == []

def test_run_reminders_retry_on_failure(tmp_path):
    db = DB(str(tmp_path / "t.db"))
    today = date(2026,10,19)
    i = db.add_server("1.2.3.4", "KZ", db.add_hoster("NLS", "example.com"), date(2026,10,20), 30, D("10"), "USD")
    async def fail(s, t): raise ConnectionError("proxy down")
    assert asyncio.run(run_reminders(db, fail, today)) == 0
    assert db.get(i).last_notified is None
    sent = []
    async def ok(s, t): sent.append(t)
    assert asyncio.run(run_reminders(db, ok, today)) == 1
    assert db.get(i).last_notified == today
    assert asyncio.run(run_reminders(db, ok, today)) == 0
    assert "KZ" in sent[0] and "example.com" in sent[0]

def _srv(**kw):
    a = dict(id=1, ip="1.2.3.4", name="KZ", hoster="NLS", hoster_url="example.com",
             next_due=date(2026,10,25), period_days=30, amount=D("10"), currency="USD", last_notified=None,
             kind="server", billing="period")
    a.update(kw)
    return SimpleNamespace(**a)

def test_texts_expenses_without_rates():
    out = texts.expenses([_srv()], [], None, date(2026,10,19))
    assert "$" in out and "10" in out

def test_texts_expenses_with_rates_and_paid():
    rates = {"USD": D("90")}
    out = texts.expenses([_srv()], [(D("1500.5"), "RUB")], rates, date(2026,10,19))
    assert "900.00" in out        # 10 $ * 90
    assert "1 500.50 ₽" in out    # оплачено

def test_texts_expenses_empty():
    assert texts.expenses([], [], None, date(2026,10,19)) == "Серверов пока нет"

def test_texts_reminder_wording():
    t = date(2026,10,19)
    assert "сегодня" in texts.reminder(_srv(next_due=t), t)
    assert "просрочено на 3" in texts.reminder(_srv(next_due=date(2026,10,16)), t)
    assert "Через 3 дн." in texts.reminder(_srv(next_due=date(2026,10,22)), t)

def test_texts_escape_html():
    assert "<b>x</b>" not in texts.card(_srv(name="<b>x</b>"))

def test_texts_upcoming_filters_far_and_includes_overdue():
    t = date(2026,10,19)
    out = texts.upcoming([_srv(name="NEAR"), _srv(name="FAR", next_due=date(2027,3,1)),
                          _srv(name="LATE", next_due=date(2026,10,1))], t)
    assert "NEAR" in out and "LATE" in out and "FAR" not in out


def _flow(tmp_path, texts_in):
    """Прогон диалога через реальный Dispatcher с фейковой сессией; возвращает (db, отправленные тексты)."""
    from aiogram.client.session.base import BaseSession
    from aiogram.types import Chat, Message

    class Sent(list):
        calls = None

    sent = Sent()
    sent.calls = []

    class Fake(BaseSession):
        async def close(self): pass
        async def stream_content(self, *a, **k): yield b""
        async def make_request(self, bot, method, timeout=None):
            sent.calls.append(method)
            sent.append(getattr(method, "text", None) or getattr(method, "callback_query_id", None))
            return True

    db = DB(str(tmp_path / "t.db"))

    async def go():
        bot = Bot("123456:test-token", session=Fake())
        router._parent_router = None  # module-level router: отцепить от прошлого теста
        dp = build_dispatcher(db, 42)
        admin = User(id=42, is_bot=False, first_name="a")
        chat = Chat(id=42, type="private")
        for n, item in enumerate(texts_in, 1):
            if item.startswith("cb:"):
                msg = Message(message_id=n, date=datetime.now(), chat=chat, from_user=admin, text="x")
                cb = CallbackQuery(id=str(n), from_user=admin, chat_instance="c", data=item[3:], message=msg)
                upd = Update(update_id=n, callback_query=cb)
            else:
                msg = Message(message_id=n, date=datetime.now(), chat=chat, from_user=admin, text=item)
                upd = Update(update_id=n, message=msg)
            await dp.feed_update(bot, upd)

    asyncio.run(go())
    return db, sent


def test_add_dialog_happy_path_and_retry_on_bad_input(tmp_path):
    # хостеров ещё нет -> сразу ввод нового хостера (название, сайт)
    db, sent = _flow(tmp_path, [
        "➕ Добавить", "cb:k:server", "1.2.3.4", "KZ", "NLS", "example.com",
        "cb:per:other", "0", "45",       # неверный период -> повтор
        "31.02.2026", "05.11.2026",      # неверная дата -> повтор шага
        "cb:cur:USD",                    # валюта спрашивается до суммы
        "abc", "1 500,50",               # неверная сумма -> повтор
    ])
    assert sum("Не понял" in (t or "") for t in sent) == 3
    asks = [t for t in sent if t and "Сумма за период в" in t]
    assert len(asks) == 2 and all("в $" in t for t in asks)   # запрос + повтор, с символом валюты
    assert sent.index(next(t for t in sent if t == "Валюта:")) < sent.index(asks[0])
    (s,) = db.list_servers()
    assert (s.ip, s.name, s.hoster, s.hoster_url, s.kind) == ("1.2.3.4", "KZ", "NLS", "example.com", "server")
    assert [(h.name, n) for h, n in db.list_hosters()] == [("NLS", 1)]
    assert s.next_due == date(2026, 11, 5) and s.period_days == 45
    assert s.amount == D("1500.50") and s.currency == "USD"


def test_add_dialog_existing_hoster_skips_site_step(tmp_path):
    hid = DB(str(tmp_path / "t.db")).add_hoster("NLS", "example.com")
    db, sent = _flow(tmp_path, [
        "➕ Добавить", "cb:k:server", "1.2.3.4", "KZ", f"cb:h:{hid}",
        "cb:per:30", "05.11.2026", "cb:cur:RUB", "100",
    ])
    assert "Сайт хостера (домен):" not in sent and "Название хостера:" not in sent
    (s,) = db.list_servers()
    assert s.hoster_id == hid and len(db.list_hosters()) == 1


def test_add_dialog_new_hoster_when_others_exist(tmp_path):
    DB(str(tmp_path / "t.db")).add_hoster("NLS", "example.com")
    db, sent = _flow(tmp_path, [
        "➕ Добавить", "cb:k:server", "1.2.3.4", "KZ", "cb:h:new", "Zeta", "z.example.com",
        "cb:per:30", "05.11.2026", "cb:cur:RUB", "100",
    ])
    (s,) = db.list_servers()
    assert (s.hoster, s.hoster_url) == ("Zeta", "z.example.com") and len(db.list_hosters()) == 2


def test_add_channel_without_ip(tmp_path):
    hid = DB(str(tmp_path / "t.db")).add_hoster("NLS", "example.com")
    db, sent = _flow(tmp_path, [
        "➕ Добавить", "cb:k:channel", "cb:ip:skip", "Link1", f"cb:h:{hid}",
        "cb:per:30", "05.11.2026", "cb:cur:RUB", "100",
    ])
    (s,) = db.list_servers()
    assert (s.kind, s.ip, s.name) == ("channel", "—", "Link1")


def test_ip_required_for_server(tmp_path):
    db, sent = _flow(tmp_path, ["➕ Добавить", "cb:k:server", "cb:ip:skip"])
    assert db.list_servers() == [] and not any("Можно пропустить" in (t or "") for t in sent)


def test_add_dialog_cancel(tmp_path):
    db, sent = _flow(tmp_path, ["➕ Добавить", "cb:k:server", "1.2.3.4", "Отмена", "KZ"])
    assert db.list_servers() == []
    assert "Отменено" in sent


def test_edit_and_paid_and_missing_server(tmp_path):
    from datetime import date as d
    # сервер добавляем заранее тем же файлом БД
    db0 = DB(str(tmp_path / "t.db"))
    i = db0.add_server("1.2.3.4", "KZ", db0.add_hoster("NLS", "example.com"), d(2026, 11, 5), 30, D("10"), "USD")
    db, sent = _flow(tmp_path, [f"cb:ef:{i}:amount", "abc", "20,5", f"cb:paid:{i}:2026-11-05", "cb:s:999"])
    assert sum("Сумма за период в $" in (t or "") for t in sent) == 2   # запрос + повтор
    s = db.get(i)
    assert s.amount == D("20.5") and s.next_due == d(2026, 12, 5)
    assert db.payments_between(d(2000, 1, 1), d(2100, 1, 1)) == [(D("20.5"), "USD")]


def test_double_paid_press_pays_once(tmp_path):
    from datetime import date as d
    db0 = DB(str(tmp_path / "t.db"))
    i = db0.add_server("1.2.3.4", "KZ", db0.add_hoster("NLS", "example.com"), d(2026, 11, 5), 30, D("10"), "USD")
    db, sent = _flow(tmp_path, [f"cb:paid:{i}:2026-11-05", f"cb:paid:{i}:2026-11-05"])
    assert db.get(i).next_due == d(2026, 12, 5)
    assert db.payments_between(d(2000, 1, 1), d(2100, 1, 1)) == [(D("10"), "USD")]
    assert any("Уже отмечено, следующая оплата 05.12.2026" in (t or "") for t in sent)


def test_old_paid_format_does_not_pay(tmp_path):
    from datetime import date as d
    db0 = DB(str(tmp_path / "t.db"))
    i = db0.add_server("1.2.3.4", "KZ", db0.add_hoster("NLS", "example.com"), d(2026, 11, 5), 30, D("10"), "USD")
    db, _ = _flow(tmp_path, [f"cb:paid:{i}"])
    assert db.get(i).next_due == d(2026, 11, 5)
    assert db.payments_between(d(2000, 1, 1), d(2100, 1, 1)) == []


def test_texts_hoster_header_and_card():
    h = SimpleNamespace(id=1, name="N<L>S", url="example.com")
    servers = [_srv(), _srv(amount=D("90"), period_days=90), _srv(amount=D("100"), currency="RUB")]
    out = texts.hoster_header(h, servers)
    assert "серверов 3" in out and "40.00 $" in out and "100.00 ₽" in out
    assert "N<L>S" not in out and "N&lt;L&gt;S" in texts.hoster_card(h, servers)
    assert "в месяц: —" in texts.hoster_header(h, [])


def _seed(tmp_path):
    """Два хостера: A (2 сервера, 1 канал) и B (1 сервер)."""
    db0 = DB(str(tmp_path / "t.db"))
    ha, hb = db0.add_hoster("HostA", "a.example.com"), db0.add_hoster("HostB", "b.example.com")
    ids = {}
    for key, hid, kind, due in (("a1", ha, "server", 5), ("a2", ha, "server", 7),
                                ("a3", ha, "channel", 9), ("b1", hb, "server", 6)):
        ids[key] = db0.add_server("1.1.1.1", key, hid, date(2099, 1, due), 30, D("10"), "USD", kind)
    return ha, hb, ids


def _server_buttons(call):
    kb = call.reply_markup
    return [b.callback_data for row in kb.inline_keyboard for b in row if b.callback_data.startswith("s:")]


def test_filter_by_hoster_lists_only_its_servers(tmp_path):
    ha, hb, ids = _seed(tmp_path)
    db, sent = _flow(tmp_path, ["📋 Серверы", f"cb:fh:{ha}"])
    full, filtered = [c for c in sent.calls if getattr(c, "reply_markup", None) and _server_buttons(c)]
    assert _server_buttons(full) == [f"s:{ids[k]}" for k in ("a1", "b1", "a2", "a3")]   # по next_due
    assert _server_buttons(filtered) == [f"s:{ids[k]}" for k in ("a1", "a2", "a3")]
    assert "Хостер: HostA, серверов 3, в месяц: 30.00 $" in filtered.text


def test_filter_hoster_menu_and_kind(tmp_path):
    ha, hb, ids = _seed(tmp_path)
    db0 = DB(str(tmp_path / "t.db"))
    empty = db0.add_hoster("Empty", "e.example.com")
    db, sent = _flow(tmp_path, ["📋 Серверы", "cb:fh:menu", "cb:fk:channel"])
    menu = next(c for c in sent.calls if getattr(c, "reply_markup", None) and any(
        b.callback_data == "fh:all" for r in c.reply_markup.inline_keyboard for b in r))
    datas = [b.callback_data for r in menu.reply_markup.inline_keyboard for b in r]
    assert f"fh:{ha}" in datas and f"fh:{hb}" in datas and f"fh:{empty}" not in datas
    chan = [c for c in sent.calls if getattr(c, "reply_markup", None) and _server_buttons(c)][-1]
    assert _server_buttons(chan) == [f"s:{ids['a3']}"] and chan.text == "Каналы связи:"
    assert "🔌" in chan.reply_markup.inline_keyboard[-1][0].text


def test_change_server_hoster_existing_and_new(tmp_path):
    ha, hb, ids = _seed(tmp_path)
    db, _ = _flow(tmp_path, [f"cb:ef:{ids['a1']}:hoster_id", f"cb:h:{hb}"])
    assert db.get(ids["a1"]).hoster == "HostB"
    db, _ = _flow(tmp_path, [f"cb:ef:{ids['a1']}:hoster_id", "cb:h:new", "Zeta", "z.example.com"])
    s = db.get(ids["a1"])
    assert (s.hoster, s.hoster_url) == ("Zeta", "z.example.com")


def test_change_kind(tmp_path):
    ha, hb, ids = _seed(tmp_path)
    db, _ = _flow(tmp_path, [f"cb:ef:{ids['a1']}:kind", "cb:k:channel"])
    assert db.get(ids["a1"]).kind == "channel"


def test_hosters_menu_delete_rules_and_rename(tmp_path):
    ha, hb, ids = _seed(tmp_path)
    db0 = DB(str(tmp_path / "t.db"))
    empty = db0.add_hoster("Empty", "e.example.com")
    db, sent = _flow(tmp_path, ["🏢 Хостеры", f"cb:hs:{ha}", f"cb:hd:{ha}", f"cb:hdok:{ha}",
                                f"cb:hd:{empty}", f"cb:hdok:{empty}"])
    assert any(t and "У хостера ещё 3 серверов, сначала переназначь их" in t for t in sent)
    assert db.get_hoster(ha) is not None and db.get_hoster(empty) is None
    assert any(t == "Хостеры:" for t in sent)
    # переименование и смена сайта видны у всех серверов хостера
    db, sent = _flow(tmp_path, [f"cb:hu:{ha}", "new.example.com", f"cb:hn:{ha}", "<b>X</b>"])
    assert {db.get(ids[k]).hoster_url for k in ("a1", "a2", "a3")} == {"new.example.com"}
    assert db.get(ids["a1"]).hoster == "<b>X</b>"
    assert not any(t and "<b>X</b>" in t for t in sent)   # в тексте экранировано


def test_texts_expenses_breakdown_by_kind():
    rates = {"USD": D("90")}
    servers = [_srv(), _srv(kind="channel", amount=D("5"))]
    out = texts.expenses(servers, [], rates, date(2026, 10, 19))
    assert "🖥 Серверы:\n  10.00 $\n  ≈ 900.00 ₽" in out
    assert "🔌 Каналы:\n  5.00 $\n  ≈ 450.00 ₽" in out
    assert "Всего:\n  15.00 $\n  ≈ 1 350.00 ₽" in out
    only = texts.expenses([_srv()], [], None, date(2026, 10, 19))
    assert "Каналы" not in only and "Всего" in only


def test_texts_reminder_and_card_kind():
    t = date(2026, 10, 19)
    assert "оплата канала" in texts.reminder(_srv(kind="channel"), t)
    assert "оплата сервера" in texts.reminder(_srv(), t)
    assert "🔌 Канал связи" in texts.card(_srv(kind="channel"))


def _hoster_kb_datas(call):
    return [b.callback_data for r in call.reply_markup.inline_keyboard for b in r]


def _all_callbacks(sent):
    return [c for c in sent.calls if getattr(c, "reply_markup", None) and hasattr(c.reply_markup, "inline_keyboard")]


def test_channel_without_hoster_in_dialog(tmp_path):
    # хостеров нет вовсе: для канала всё равно показываем выбор с «Пропустить»
    db, sent = _flow(tmp_path, [
        "➕ Добавить", "cb:k:channel", "cb:ip:skip", "Link1", "cb:h:none",
        "cb:per:30", "05.11.2026", "cb:cur:RUB", "100",
    ])
    (s,) = db.list_servers()
    assert (s.kind, s.hoster_id, s.hoster) == ("channel", None, None)
    assert "без хостера" in texts.card(s)


def test_server_cannot_skip_hoster(tmp_path):
    hid = DB(str(tmp_path / "t.db")).add_hoster("NLS", "example.com")
    db, sent = _flow(tmp_path, ["➕ Добавить", "cb:k:server", "1.2.3.4", "KZ", "cb:h:none"])
    hoster_step = next(c for c in _all_callbacks(sent) if f"h:{hid}" in _hoster_kb_datas(c))
    assert "h:none" not in _hoster_kb_datas(hoster_step)
    assert "Для сервера хостер обязателен" in sent and db.list_servers() == []
    # у канала кнопка есть
    db, sent = _flow(tmp_path, ["➕ Добавить", "cb:k:channel", "cb:ip:skip", "L"])
    step = next(c for c in _all_callbacks(sent) if f"h:{hid}" in _hoster_kb_datas(c))
    assert "h:none" in _hoster_kb_datas(step)


def test_texts_without_hoster():
    s = _srv(hoster=None, hoster_url=None, kind="channel")
    assert "без хостера" in texts.card(s) and "None" not in texts.card(s)
    r = texts.reminder(s, date(2026, 10, 19))
    assert "без хостера" in r and "None" not in r
    assert "example.com" in texts.card(_srv())


def _seed_channel(tmp_path, with_hoster=False):
    db0 = DB(str(tmp_path / "t.db"))
    hid = db0.add_hoster("NLS", "example.com")
    ch = db0.add_server("—", "Link", hid if with_hoster else None, date(2099, 1, 5), 30, D("5"), "RUB", "channel")
    sv = db0.add_server("1.1.1.1", "S", hid, date(2099, 1, 6), 30, D("5"), "RUB")
    return hid, ch, sv


def test_filter_no_hoster(tmp_path):
    hid, ch, sv = _seed_channel(tmp_path)
    db, sent = _flow(tmp_path, ["📋 Серверы", "cb:fh:menu", "cb:fh:none"])
    menu = next(c for c in _all_callbacks(sent) if "fh:all" in _hoster_kb_datas(c))
    assert "fh:none" in _hoster_kb_datas(menu) and f"fh:{hid}" in _hoster_kb_datas(menu)
    last = [c for c in _all_callbacks(sent) if _server_buttons(c)][-1]
    assert _server_buttons(last) == [f"s:{ch}"] and last.text == "Без хостера:"
    # у хостера без-хостерные записи не считаются
    assert [(h.name, n) for h, n in db.list_hosters()] == [("NLS", 1)]
    # «Без хостера» не предлагается, если таких записей нет
    db1 = DB(str(tmp_path / "t.db"))
    db1.update_field(ch, "hoster_id", hid)
    _, sent = _flow(tmp_path, ["cb:fh:menu"])
    menu = next(c for c in _all_callbacks(sent) if "fh:all" in _hoster_kb_datas(c))
    assert "fh:none" not in _hoster_kb_datas(menu)


def test_edit_channel_hoster_none_but_not_server(tmp_path):
    hid, ch, sv = _seed_channel(tmp_path, with_hoster=True)
    db, sent = _flow(tmp_path, [f"cb:ef:{ch}:hoster_id", "cb:h:none"])
    assert db.get(ch).hoster_id is None
    step = next(c for c in _all_callbacks(sent) if f"h:{hid}" in _hoster_kb_datas(c))
    assert "h:none" in _hoster_kb_datas(step)
    db, sent = _flow(tmp_path, [f"cb:ef:{sv}:hoster_id", "cb:h:none"])
    assert db.get(sv).hoster_id == hid and "Для сервера хостер обязателен" in sent


def test_channel_to_server_requires_hoster(tmp_path):
    hid, ch, sv = _seed_channel(tmp_path)
    db, sent = _flow(tmp_path, [f"cb:ef:{ch}:kind", "cb:k:server"])
    assert db.get(ch).kind == "channel"                     # пока хостер не выбран, тип не меняется
    assert "Хостер (поставщик):" in sent
    step = next(c for c in _all_callbacks(sent) if f"h:{hid}" in _hoster_kb_datas(c))
    assert "h:none" not in _hoster_kb_datas(step)
    db, sent = _flow(tmp_path, [f"cb:ef:{ch}:kind", "cb:k:server", "cb:h:none"])
    assert db.get(ch).kind == "channel" and db.get(ch).hoster_id is None
    db, _ = _flow(tmp_path, [f"cb:ef:{ch}:kind", "cb:k:server", f"cb:h:{hid}"])
    s = db.get(ch)
    assert (s.kind, s.hoster_id) == ("server", hid)
    # то же через нового хостера
    db0 = DB(str(tmp_path / "t.db"))
    ch2 = db0.add_server("—", "L2", None, date(2099, 1, 5), 30, D("5"), "RUB", "channel")
    db, _ = _flow(tmp_path, [f"cb:ef:{ch2}:kind", "cb:k:server", "cb:h:new", "Zeta", "z.example.com"])
    s = db.get(ch2)
    assert (s.kind, s.hoster) == ("server", "Zeta")


def _daily_seed(tmp_path, cur="RUB"):
    db0 = DB(str(tmp_path / "t.db"))
    hid = db0.add_hoster("NLS", "example.com")
    day = db0.add_server("—", "Day", None, None, 1, D("150"), cur, "channel", "daily")
    per = db0.add_server("1.1.1.1", "Per", hid, date(2026, 10, 25), 30, D("100"), "RUB")
    return hid, day, per


def test_run_reminders_ignores_daily(tmp_path):
    db = DB(str(tmp_path / "t.db"))
    day = db.add_server("—", "Day", None, None, 1, D("150"), "RUB", "channel", "daily")
    sent = []
    async def ok(s, t): sent.append(s.id)
    assert asyncio.run(run_reminders(db, ok, date(2026, 10, 19))) == 0 and sent == []
    assert db.get(day).last_notified is None


def test_add_dialog_daily_skips_date(tmp_path):
    db, sent = _flow(tmp_path, [
        "➕ Добавить", "cb:k:channel", "cb:ip:skip", "Link", "cb:h:none",
        "cb:per:daily", "cb:cur:RUB", "abc", "150",
    ])
    assert not any(t and "Дата следующей оплаты" in t for t in sent)
    assert sum(t == "Цена за сутки в ₽:" or (t or "").endswith("Цена за сутки в ₽:") for t in sent) == 2   # запрос + повтор
    (s,) = db.list_servers()
    assert (s.billing, s.next_due, s.period_days, s.amount) == ("daily", None, 1, D("150"))
    card = next(c for c in sent.calls if getattr(c, "text", "") and "посуточно" in c.text and getattr(c, "reply_markup", None))
    assert not any(b.callback_data.startswith("paid:") for r in card.reply_markup.inline_keyboard for b in r)


def test_period_kb_has_daily_only_when_adding(tmp_path):
    hid, day, per = _daily_seed(tmp_path)
    _, sent = _flow(tmp_path, ["➕ Добавить", "cb:k:server", "1.2.3.4", "KZ", f"cb:h:{hid}"])
    kb = next(c for c in _all_callbacks(sent) if "per:30" in _hoster_kb_datas(c))
    assert "per:daily" in _hoster_kb_datas(kb)
    _, sent = _flow(tmp_path, [f"cb:ef:{per}:period_days"])
    kb = next(c for c in _all_callbacks(sent) if "per:30" in _hoster_kb_datas(c))
    assert "per:daily" not in _hoster_kb_datas(kb)


def test_list_card_paid_and_edit_menu_for_daily(tmp_path):
    hid, day, per = _daily_seed(tmp_path)
    db, sent = _flow(tmp_path, ["📋 Серверы", f"cb:s:{day}", f"cb:paid:{day}:2026-10-25", f"cb:edit:{day}"])
    lst = next(c for c in _all_callbacks(sent) if _server_buttons(c))
    texts_btn = [b.text for r in lst.reply_markup.inline_keyboard for b in r if b.callback_data.startswith("s:")]
    assert texts_btn[-1] == "🔌 Day — посуточно" and texts_btn[0].startswith("🖥 Per — ")   # daily в конце
    assert "У записи посуточная оплата, отмечать нечего" in sent
    assert db.payments_between(date(2000, 1, 1), date(2100, 1, 1)) == []
    edit = [c for c in _all_callbacks(sent) if any(d.startswith("ef:") for d in _hoster_kb_datas(c))][-1]
    fields = [d.split(":")[2] for d in _hoster_kb_datas(edit)]
    assert "billing" in fields and "next_due" not in fields and "period_days" not in fields


def test_switch_period_to_daily_and_back(tmp_path):
    hid, day, per = _daily_seed(tmp_path)
    db, sent = _flow(tmp_path, [f"cb:ef:{per}:billing", "cb:bl:daily", "abc", "7,5"])
    s = db.get(per)
    assert (s.billing, s.next_due, s.period_days, s.amount) == ("daily", None, 1, D("7.5"))
    assert "Цена за сутки в ₽:" in sent
    db, sent = _flow(tmp_path, [f"cb:ef:{day}:billing", "cb:bl:period", "cb:per:other", "0", "45",
                                "31.02.2026", "05.11.2026", "abc", "1 000"])
    s = db.get(day)
    assert (s.billing, s.next_due, s.period_days, s.amount) == ("period", date(2026, 11, 5), 45, D("1000"))
    assert sum("Не понял" in (t or "") for t in sent) == 3
    # то же значение -> ничего не меняется
    db, sent = _flow(tmp_path, [f"cb:ef:{s.id}:billing", "cb:bl:period"])
    assert "Уже так оплачивается" in sent and db.get(s.id).billing == "period"


def test_edit_daily_amount_asks_price(tmp_path):
    hid, day, per = _daily_seed(tmp_path)
    db, sent = _flow(tmp_path, [f"cb:ef:{day}:amount", "200"])
    assert "Цена за сутки в ₽:" in sent and db.get(day).amount == D("200")


def test_texts_daily():
    d = _srv(billing="daily", kind="channel", next_due=None, period_days=1, amount=D("150"), currency="RUB",
             hoster=None, hoster_url=None)
    card = texts.card(d)
    assert "Оплата: посуточно, 150.00 ₽/сут (≈ 4 500.00 ₽/мес)" in card
    assert "None" not in card and "Следующая оплата" not in card and "Период" not in card
    t = date(2026, 10, 19)       # до конца октября включая сегодня: 13 дней
    out = texts.expenses([d, _srv(amount=D("10"), currency="RUB")], [], None, t)
    assert "посуточно: 1 950.00 ₽" in out and "10.00 ₽" in out and "None" not in out
    assert "4 510.00 ₽" in out   # в среднем в месяц, всего
    only = texts.expenses([d], [], None, t)
    assert "К оплате в этом месяце</b>\n  посуточно: 1 950.00 ₽" in only
    assert "Day" not in texts.upcoming([d], t) and texts.upcoming([d], t) == "Ближайших оплат нет"
    assert "None" not in texts.hoster_header(SimpleNamespace(name="H"), [d])


def _hoster_servers():
    return [
        _srv(id=1, hoster="A<b>", hoster_url="a.example.com", hoster_id=1),                    # 10 $/мес
        _srv(id=2, hoster="B", hoster_url="b.example.com", hoster_id=2, amount=D("300"), currency="RUB"),
        _srv(id=3, hoster="B", hoster_url="b.example.com", hoster_id=2, amount=D("5"), currency="RUB",
             billing="daily", period_days=1, next_due=None),                                    # 150 ₽/мес
        _srv(id=4, hoster=None, hoster_url=None, hoster_id=None, kind="channel", amount=D("100"), currency="RUB"),
    ]


def test_expenses_by_hoster_with_rates_sorted_by_rub_desc():
    out = texts.expenses_by_hoster(_hoster_servers(), {"USD": D("90")})
    lines = out.split("\n")
    assert lines[1] == "<b>A&lt;b&gt;</b> — 1 запись: 10.00 $ (≈ 900.00 ₽)"
    assert lines[2] == "<b>B</b> — 2 записи: 450.00 ₽"
    assert lines[3] == "Без хостера — 1 запись: 100.00 ₽"
    assert out.endswith("<b>Всего в месяц</b>: 550.00 ₽, 10.00 $ (≈ 1 450.00 ₽)")
    assert "A<b>" not in out and "None" not in out


def test_expenses_by_hoster_without_rates_sorted_by_name_no_rub():
    out = texts.expenses_by_hoster(list(reversed(_hoster_servers())), None)
    lines = out.split("\n")
    assert lines[1].startswith("<b>A&lt;b&gt;</b> — 1 запись: 10.00 $") and "≈" not in out
    assert lines[2].startswith("<b>B</b>") and lines[3].startswith("Без хостера")
    assert out.endswith("<b>Всего в месяц</b>: 550.00 ₽, 10.00 $")


def test_expenses_by_hoster_order_by_rub_not_name_and_empty():
    servers = [_srv(id=1, hoster="Aaa", hoster_id=1, amount=D("10"), currency="RUB"),
               _srv(id=2, hoster="Zzz", hoster_id=2, amount=D("500"), currency="RUB")]
    out = texts.expenses_by_hoster(servers, {"USD": D("90")})
    assert out.index("Zzz") < out.index("Aaa")
    assert "Без хостера" not in out
    assert texts.expenses_by_hoster([], None) == "Серверов пока нет"


def test_expenses_button_and_by_hoster_callback(tmp_path, monkeypatch):
    import rates as rates_mod
    async def fake(): return None
    monkeypatch.setattr(rates_mod, "get_rates", fake)
    DB(str(tmp_path / "t.db")).add_hoster("Unused", "u.example.com")   # без записей — не показывается
    _seed(tmp_path)
    db, sent = _flow(tmp_path, ["💰 Расходы", "cb:exh"])
    exp = next(c for c in _all_callbacks(sent) if "exh" in _hoster_kb_datas(c))
    assert "🏢 По хостерам" in [b.text for r in exp.reply_markup.inline_keyboard for b in r]
    last = next(t for t in sent if t and t.startswith("<b>Расходы по хостерам"))
    assert "HostA" in last and "HostB" in last and "Unused" not in last
