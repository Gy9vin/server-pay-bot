import asyncio
from contextlib import suppress
import logging
import os
import sys
from datetime import date, datetime
from decimal import Decimal
from typing import Awaitable, Callable

from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton, Message,
    ReplyKeyboardMarkup,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder

import logic
import rates
import texts
from db import DB, Server

log = logging.getLogger("server-pay-bot")

MSK = texts.MSK
REMIND_FROM_HOUR = 10
LOOP_SLEEP = 900

BTN_ADD = "➕ Добавить"
BTN_LIST = "📋 Серверы"
BTN_UPCOMING = "📅 Ближайшие оплаты"
BTN_EXPENSES = "💰 Расходы"
BTN_HOSTERS = "🏢 Хостеры"
BTN_CANCEL = "Отмена"

FIELD_TITLES = {
    "kind": "Тип", "ip": "IP", "name": "Название", "hoster_id": "Хостер",
    "billing": "Оплата", "next_due": "Дата оплаты", "period_days": "Период", "amount": "Сумма",
    "currency": "Валюта",
}
PROMPTS = {
    "kind": "Что добавляем?",
    "ip": "IP сервера (или домен):",
    "name": "Название:",
    "hoster_id": "Хостер (поставщик):",
    "new_hoster_name": "Название хостера:",
    "new_hoster_url": "Сайт хостера (домен):",
    "next_due": "Дата следующей оплаты в формате ДД.ММ.ГГГГ:",
    "period_days": "Период оплаты:",
    "amount": "Сумма за период в {cur} (например 1500 или 1500,50):",
    "amount_daily": "Цена за сутки в {cur}:",
    "billing": "Как оплачивается?",
    "currency": "Валюта:",
}
HINTS = {
    "ip": "непустая строка (до 120 символов)",
    "name": "непустая строка (до 120 символов)",
    "next_due": "ДД.ММ.ГГГГ, например 05.11.2026",
    "period_days": "число дней от 1 до 3650",
    "amount": "число больше нуля, до двух знаков после запятой",
}


def now_msk() -> datetime:
    return datetime.now(MSK)


class AdminOnly(BaseMiddleware):
    """Outer-middleware на dp.update: любые апдейты не от админа молча отбрасываются."""

    def __init__(self, admin_id: int):
        self.admin_id = admin_id

    async def __call__(self, handler, event, data):
        user = data.get("event_from_user")
        if user is None or user.id != self.admin_id:
            return None
        return await handler(event, data)


async def run_reminders(db: DB, send: Callable[[Server, str], Awaitable[None]], today: date) -> int:
    sent = 0
    for s in db.list_servers():
        if s.billing == "daily" or not logic.needs_reminder(s.next_due, today, s.last_notified):
            continue
        try:
            await send(s, texts.reminder(s, today))
        except Exception:
            log.exception("reminder for server %s failed, will retry", s.id)
            continue
        db.set_notified(s.id, today)
        sent += 1
    return sent


class AddServer(StatesGroup):
    kind = State()
    ip = State()
    name = State()
    hoster = State()
    next_due = State()
    period = State()
    period_custom = State()
    amount = State()
    currency = State()


class EditField(StatesGroup):
    value = State()
    period_custom = State()


class SwitchBilling(StatesGroup):
    price = State()
    period = State()
    period_custom = State()
    due = State()
    amount = State()


class NewHoster(StatesGroup):
    name = State()
    url = State()


class HosterEdit(StatesGroup):
    value = State()


ADD_ORDER = ["kind", "ip", "name", "hoster_id", "period_days", "next_due", "currency", "amount"]


def edit_order(s) -> list[str]:
    """Поля для «Изменить»: у посуточной записи нет периода и даты."""
    dated = [] if s.billing == "daily" else ["period_days", "next_due"]
    return ["kind", "ip", "name", "hoster_id", "billing", *dated, "currency", "amount"]
ADD_STATES = {
    "kind": AddServer.kind, "ip": AddServer.ip, "name": AddServer.name,
    "hoster_id": AddServer.hoster, "next_due": AddServer.next_due,
    "period_days": AddServer.period, "amount": AddServer.amount, "currency": AddServer.currency,
}


def _parse_int(raw: str) -> int | None:
    try:
        return int(raw)
    except ValueError:
        return None


def parse_field(field: str, text: str):
    """Разбор текстового ввода для поля; None, если ввод неверный."""
    if field in ("ip", "name"):
        s = text.strip()
        return s if 0 < len(s) <= 120 else None
    if field == "next_due":
        return logic.parse_date(text)
    if field in ("period_days", "period_custom"):
        return logic.parse_period(text)
    if field == "amount":
        return logic.parse_amount(text)
    return None


def menu_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=BTN_ADD), KeyboardButton(text=BTN_LIST)],
            [KeyboardButton(text=BTN_UPCOMING), KeyboardButton(text=BTN_EXPENSES)],
            [KeyboardButton(text=BTN_HOSTERS)],
        ],
        resize_keyboard=True,
    )


def cancel_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text=BTN_CANCEL)]], resize_keyboard=True)


def period_kb(allow_daily: bool = False) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    for n in (30, 90, 180, 365):
        b.button(text=f"{n} дн.", callback_data=f"per:{n}")
    b.button(text="Другое", callback_data="per:other")
    if allow_daily:
        b.button(text="📆 Посуточно", callback_data="per:daily")
    b.adjust(4, 1, 1)
    return b.as_markup()


def currency_kb() -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    for code, sym in logic.CURRENCIES.items():
        b.button(text=sym, callback_data=f"cur:{code}")
    b.adjust(3)
    return b.as_markup()


def paid_data(s: Server) -> str:
    return f"paid:{s.id}:{s.next_due.isoformat()}"


def billing_kb() -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="Периодами", callback_data="bl:period")
    b.button(text="📆 Посуточно", callback_data="bl:daily")
    b.adjust(2)
    return b.as_markup()


def kind_kb() -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="🖥 Сервер", callback_data="k:server")
    b.button(text="🔌 Канал связи", callback_data="k:channel")
    b.adjust(2)
    return b.as_markup()


def skip_ip_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="Пропустить", callback_data="ip:skip")]]
    )


def card_kb(s: Server) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    if s.billing != "daily":
        b.button(text="✅ Оплатил", callback_data=paid_data(s))
    b.button(text="✏️ Изменить", callback_data=f"edit:{s.id}")
    b.button(text="🗑 Удалить", callback_data=f"del:{s.id}")
    b.adjust(3)
    return b.as_markup()


def paid_kb(s: Server) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="✅ Оплатил", callback_data=paid_data(s))]]
    )


router = Router()


def prompt(field: str, cur: str | None = None, daily: bool = False) -> str:
    key = "amount_daily" if field == "amount" and daily else field
    return PROMPTS[key].format(cur=logic.CURRENCIES.get(cur, ""))


def retry_text(field: str, cur: str | None = None, daily: bool = False) -> str:
    if field == "amount":
        return f"Не понял, введи ещё раз. {prompt(field, cur, daily)}"
    return f"Не понял, введи ещё раз: {HINTS[field]}"


async def ask(message: Message, field: str, cur: str | None = None, *,
              daily: bool = False, allow_daily: bool = False):
    """Задать вопрос по полю: текстовый ввод или inline-кнопки."""
    text = prompt(field, cur, daily)
    if field == "billing":
        await message.answer(text, reply_markup=billing_kb())
    elif field == "period_days":
        await message.answer(text, reply_markup=period_kb(allow_daily))
    elif field == "currency":
        await message.answer(text, reply_markup=currency_kb())
    elif field == "kind":
        await message.answer(text, reply_markup=kind_kb())
    else:
        await message.answer(text)


async def to_menu(message: Message, state: FSMContext, text: str = "Меню"):
    await state.clear()
    await message.answer(text, reply_markup=menu_kb())


# --- Отмена, меню, /start ---------------------------------------------------

@router.message(Command("cancel"))
@router.message(F.text == BTN_CANCEL)
async def cancel(message: Message, state: FSMContext):
    await to_menu(message, state, "Отменено")


@router.message(CommandStart())
async def start(message: Message, state: FSMContext):
    await to_menu(message, state)


def server_buttons(b: InlineKeyboardBuilder, servers, today: date) -> None:
    for s in servers:
        tail = "посуточно" if s.billing == "daily" else f"{logic.days_left(s.next_due, today)} дн."
        b.button(text=f"{texts.KIND_ICON[s.kind]} {s.name} — {tail}", callback_data=f"s:{s.id}")


def build_list(db: DB, hoster_id: int | None = None, kind: str | None = None, no_hoster: bool = False):
    """Список кнопок-серверов с фильтрами; сортировка по next_due. Возвращает (текст, разметка)."""
    today = now_msk().date()
    title = "Серверы:"
    if hoster_id is not None:
        h = db.get_hoster(hoster_id)
        servers = db.servers_by_hoster(hoster_id)
        title = texts.hoster_header(h, servers) if h else "Хостер не найден"
    elif no_hoster:
        servers = [s for s in db.list_servers() if s.hoster_id is None]
        title = "Без хостера:"
    else:
        servers = db.list_servers()
        if kind:
            servers = [s for s in servers if s.kind == kind]
            title = "Серверы:" if kind == "server" else "Каналы связи:"
    b = InlineKeyboardBuilder()
    b.button(text="🔎 По хостеру", callback_data="fh:menu")
    b.button(text="Только серверы", callback_data="fk:server")
    b.button(text="Только каналы", callback_data="fk:channel")
    server_buttons(b, servers, today)
    b.adjust(1, 2, 1)
    return title, b.as_markup()


@router.message(F.text == BTN_LIST)
async def list_servers(message: Message, state: FSMContext, db: DB):
    await state.clear()
    if not db.list_servers():
        await message.answer("Серверов пока нет", reply_markup=menu_kb())
        return
    title, kb = build_list(db)
    await message.answer(title, reply_markup=kb)


@router.callback_query(F.data == "fh:menu")
async def filter_hoster_menu(cb: CallbackQuery, db: DB):
    b = InlineKeyboardBuilder()
    for h, n in db.list_hosters():
        if n:
            b.button(text=f"{h.name} — {n} серв.", callback_data=f"fh:{h.id}")
    if any(s.hoster_id is None for s in db.list_servers()):
        b.button(text="Без хостера", callback_data="fh:none")
    b.button(text="Все", callback_data="fh:all")
    b.adjust(1)
    await cb.answer()
    await cb.message.answer("Хостер:", reply_markup=b.as_markup())


@router.callback_query(F.data.startswith("fh:"))
async def filter_hoster(cb: CallbackQuery, db: DB):
    val = cb.data.split(":", 1)[1]
    await cb.answer()
    if val == "none":
        title, kb = build_list(db, no_hoster=True)
    elif val == "all":
        title, kb = build_list(db)
    else:
        hid = _parse_int(val)
        if hid is None:
            return
        title, kb = build_list(db, hoster_id=hid)
    await cb.message.answer(title, reply_markup=kb)


@router.callback_query(F.data.startswith("fk:"))
async def filter_kind(cb: CallbackQuery, db: DB):
    kind = cb.data.split(":", 1)[1]
    await cb.answer()
    if kind not in texts.KIND_ICON:
        return
    title, kb = build_list(db, kind=kind)
    await cb.message.answer(title, reply_markup=kb)


@router.message(F.text == BTN_UPCOMING)
async def upcoming(message: Message, state: FSMContext, db: DB):
    await state.clear()
    await message.answer(texts.upcoming(db.list_servers(), now_msk().date()), reply_markup=menu_kb())


@router.message(F.text == BTN_EXPENSES)
async def expenses(message: Message, state: FSMContext, db: DB):
    await state.clear()
    today = now_msk().date()
    start_m = today.replace(day=1)
    end_m = date(start_m.year + (start_m.month == 12), start_m.month % 12 + 1, 1)
    servers = db.list_servers()
    out = texts.expenses(servers, db.payments_between(start_m, end_m), await rates.get_rates(), today)
    kb = None
    if servers:
        kb = InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="🏢 По хостерам", callback_data="exh")]])
    await message.answer(out, reply_markup=kb or menu_kb())


@router.callback_query(F.data == "exh")
async def expenses_by_hoster(cb: CallbackQuery, db: DB):
    await cb.answer()
    await cb.message.answer(texts.expenses_by_hoster(db.list_servers(), await rates.get_rates()))


# --- Выбор / создание хостера (общее для добавления и изменения) -------------

async def start_new_hoster(message: Message, state: FSMContext, ctx: str):
    await state.update_data(ctx=ctx)
    await state.set_state(NewHoster.name)
    await message.answer(PROMPTS["new_hoster_name"])


async def hoster_optional(state: FSMContext, db: DB, ctx: str) -> bool:
    """Хостер можно не указывать только у канала связи."""
    d = await state.get_data()
    if ctx == "add":
        return d.get("kind") == "channel"
    s = db.get(d["edit_id"])
    return (d.get("pending_kind") or (s.kind if s else None)) == "channel"


async def ask_hoster(message: Message, state: FSMContext, db: DB, ctx: str):
    hosters = db.list_hosters()
    optional = await hoster_optional(state, db, ctx)
    if not hosters and not optional:
        await start_new_hoster(message, state, ctx)
        return
    b = InlineKeyboardBuilder()
    for h, _ in hosters:
        b.button(text=h.name, callback_data=f"h:{h.id}")
    b.button(text="➕ Новый хостер", callback_data="h:new")
    if optional:
        b.button(text="Пропустить" if ctx == "add" else "Без хостера", callback_data="h:none")
    b.adjust(1)
    await message.answer(PROMPTS["hoster_id"], reply_markup=b.as_markup())


@router.message(NewHoster.name, F.text)
async def new_hoster_name(message: Message, state: FSMContext):
    name = parse_field("name", message.text)
    if name is None:
        await message.answer(f"Не понял, введи ещё раз: {HINTS['name']}")
        return
    await state.update_data(new_hoster_name=name)
    await state.set_state(NewHoster.url)
    await message.answer(PROMPTS["new_hoster_url"])


@router.message(NewHoster.url, F.text)
async def new_hoster_url(message: Message, state: FSMContext, db: DB):
    url = parse_field("name", message.text)
    if url is None:
        await message.answer(f"Не понял, введи ещё раз: {HINTS['name']}")
        return
    d = await state.get_data()
    hid = db.add_hoster(d["new_hoster_name"], url)
    if d.get("ctx") == "edit":
        await edit_save(message, state, db, hid)
    else:
        await state.update_data(hoster_id=hid)
        await add_next(message, state, "hoster_id", db)


# --- Добавление -------------------------------------------------------------

@router.message(F.text == BTN_ADD)
async def add_start(message: Message, state: FSMContext):
    await state.clear()
    await state.set_state(AddServer.kind)
    await message.answer("Добавляем запись. «Отмена» — выйти.", reply_markup=cancel_kb())
    await ask(message, "kind")


async def add_next(message: Message, state: FSMContext, field: str, db: DB):
    """Перейти к шагу после `field`, а после последнего — сохранить."""
    idx = ADD_ORDER.index(field) + 1
    d = await state.get_data()
    daily = d.get("billing") == "daily"
    if idx < len(ADD_ORDER) and ADD_ORDER[idx] == "next_due" and daily:
        idx += 1   # посуточная оплата: даты нет
    if idx < len(ADD_ORDER):
        nxt = ADD_ORDER[idx]
        await state.set_state(ADD_STATES[nxt])
        if nxt == "hoster_id":
            await ask_hoster(message, state, db, "add")
        elif nxt == "ip" and d.get("kind") == "channel":
            await message.answer(PROMPTS["ip"] + " Можно пропустить.", reply_markup=skip_ip_kb())
        else:
            await ask(message, nxt, d.get("currency"), daily=daily, allow_daily=True)
        return
    sid = db.add_server(d["ip"], d["name"], d["hoster_id"],
                        None if daily else date.fromisoformat(d["next_due"]), d["period_days"],
                        Decimal(d["amount"]), d["currency"], d["kind"], "daily" if daily else "period")
    await state.clear()
    await message.answer("Сохранено.", reply_markup=menu_kb())
    saved = db.get(sid)
    await message.answer(texts.card(saved), reply_markup=card_kb(saved))


def _store_value(field: str, value):
    return value.isoformat() if field == "next_due" else str(value) if field == "amount" else value


async def add_text_step(message: Message, state: FSMContext, db: DB, field: str):
    value = parse_field(field, message.text or "")
    if value is None:
        d = await state.get_data()
        await message.answer(retry_text(field, d.get("currency"), d.get("billing") == "daily"))
        return
    await state.update_data({field: _store_value(field, value)})
    await add_next(message, state, field, db)


for _field, _state in ADD_STATES.items():
    if _field in ("kind", "hoster_id", "period_days", "currency"):
        continue

    def _make(field):
        async def handler(message: Message, state: FSMContext, db: DB):
            await add_text_step(message, state, db, field)
        return handler

    router.message.register(_make(_field), _state, F.text)


@router.callback_query(AddServer.period, F.data.startswith("per:"))
async def add_period_cb(cb: CallbackQuery, state: FSMContext, db: DB):
    val = cb.data.split(":", 1)[1]
    await cb.answer()
    if val == "other":
        await state.set_state(AddServer.period_custom)
        await cb.message.answer(f"Число дней: {HINTS['period_days']}")
        return
    if val == "daily":
        await state.update_data(billing="daily", period_days=1)
    else:
        n = logic.parse_period(val)
        if n is None:
            return
        await state.update_data(billing="period", period_days=n)
    await add_next(cb.message, state, "period_days", db)


@router.message(AddServer.period_custom, F.text)
async def add_period_custom(message: Message, state: FSMContext, db: DB):
    n = logic.parse_period(message.text)
    if n is None:
        await message.answer(f"Не понял, введи ещё раз: {HINTS['period_days']}")
        return
    await state.update_data(billing="period", period_days=n)
    await add_next(message, state, "period_days", db)


@router.callback_query(AddServer.currency, F.data.startswith("cur:"))
async def add_currency_cb(cb: CallbackQuery, state: FSMContext, db: DB):
    code = cb.data.split(":", 1)[1]
    await cb.answer()
    if code not in logic.CURRENCIES:
        return
    await state.update_data(currency=code)
    await add_next(cb.message, state, "currency", db)


@router.callback_query(AddServer.kind, F.data.startswith("k:"))
async def add_kind_cb(cb: CallbackQuery, state: FSMContext, db: DB):
    kind = cb.data.split(":", 1)[1]
    await cb.answer()
    if kind not in texts.KIND_ICON:
        return
    await state.update_data(kind=kind)
    await add_next(cb.message, state, "kind", db)


@router.callback_query(AddServer.ip, F.data == "ip:skip")
async def add_ip_skip(cb: CallbackQuery, state: FSMContext, db: DB):
    await cb.answer()
    if (await state.get_data()).get("kind") != "channel":
        return
    await state.update_data(ip="—")
    await add_next(cb.message, state, "ip", db)


@router.callback_query(AddServer.hoster, F.data.startswith("h:"))
async def add_hoster_cb(cb: CallbackQuery, state: FSMContext, db: DB):
    val = cb.data.split(":", 1)[1]
    if val == "new":
        await cb.answer()
        await start_new_hoster(cb.message, state, "add")
        return
    if val == "none":
        if not await hoster_optional(state, db, "add"):
            await cb.answer("Для сервера хостер обязателен", show_alert=True)
            return
        await cb.answer()
        await state.update_data(hoster_id=None)
        await add_next(cb.message, state, "hoster_id", db)
        return
    hid = _parse_int(val)
    if hid is None or db.get_hoster(hid) is None:
        await cb.answer("Хостер не найден", show_alert=True)
        return
    await cb.answer()
    await state.update_data(hoster_id=hid)
    await add_next(cb.message, state, "hoster_id", db)


@router.message(AddServer.kind)
@router.message(AddServer.hoster)
@router.message(AddServer.period)
@router.message(AddServer.currency)
async def add_need_button(message: Message):
    await message.answer("Выбери вариант кнопкой выше или нажми «Отмена».")


# --- Карточка, список -------------------------------------------------------

async def _server_or_alert(cb: CallbackQuery, db: DB) -> Server | None:
    parts = cb.data.split(":", 2)
    sid = _parse_int(parts[1]) if len(parts) > 1 else None
    s = db.get(sid) if sid is not None else None
    if s is None:
        await cb.answer("Сервер не найден", show_alert=True)
    return s


@router.callback_query(F.data.startswith("s:"))
async def show_card(cb: CallbackQuery, state: FSMContext, db: DB):
    await state.clear()
    s = await _server_or_alert(cb, db)
    if s is None:
        return
    await cb.answer()
    await cb.message.answer(texts.card(s), reply_markup=card_kb(s))


@router.callback_query(F.data.startswith("paid:"))
async def paid(cb: CallbackQuery, db: DB):
    s = await _server_or_alert(cb, db)
    if s is None:
        return
    if s.billing == "daily":
        await cb.answer("У записи посуточная оплата, отмечать нечего", show_alert=True)
        return
    parts = cb.data.split(":", 2)
    if len(parts) < 3:
        await cb.answer("Кнопка устарела, открой сервер в списке", show_alert=True)
        return
    if s.next_due.isoformat() != parts[2]:
        await cb.answer(f"Уже отмечено, следующая оплата {s.next_due:%d.%m.%Y}", show_alert=True)
        return
    s = db.mark_paid(s.id, now_msk().date())
    await cb.answer("Оплачено")
    await cb.message.answer(f"Оплачено, следующая оплата {s.next_due:%d.%m.%Y}")


@router.callback_query(F.data.startswith("del:"))
async def delete_ask(cb: CallbackQuery, db: DB):
    s = await _server_or_alert(cb, db)
    if s is None:
        return
    b = InlineKeyboardBuilder()
    b.button(text="Да, удалить", callback_data=f"delok:{s.id}")
    b.button(text="Нет", callback_data=f"s:{s.id}")
    await cb.answer()
    await cb.message.answer(f"Точно удалить {texts.escape(s.name)}?", reply_markup=b.as_markup())


@router.callback_query(F.data.startswith("delok:"))
async def delete_ok(cb: CallbackQuery, db: DB):
    s = await _server_or_alert(cb, db)
    if s is None:
        return
    db.delete(s.id)
    await cb.answer("Удалено")
    await cb.message.answer(f"Удалён: {texts.escape(s.name)}")


# --- Изменение --------------------------------------------------------------

@router.callback_query(F.data.startswith("edit:"))
async def edit_pick(cb: CallbackQuery, db: DB):
    s = await _server_or_alert(cb, db)
    if s is None:
        return
    b = InlineKeyboardBuilder()
    for field in edit_order(s):
        b.button(text=FIELD_TITLES[field], callback_data=f"ef:{s.id}:{field}")
    b.adjust(2)
    await cb.answer()
    await cb.message.answer("Что изменить?", reply_markup=b.as_markup())


@router.callback_query(F.data.startswith("ef:"))
async def edit_field(cb: CallbackQuery, state: FSMContext, db: DB):
    parts = cb.data.split(":")
    if len(parts) != 3:
        await cb.answer()
        return
    sid = _parse_int(parts[1])
    field = parts[2]
    srv = db.get(sid) if sid is not None else None
    if srv is None:
        await cb.answer("Сервер не найден", show_alert=True)
        return
    if field not in edit_order(srv):
        await cb.answer()
        return
    await cb.answer()
    await state.set_state(EditField.value)
    await state.update_data(edit_id=sid, edit_field=field, pending_kind=None)
    await cb.message.answer("«Отмена» — выйти.", reply_markup=cancel_kb())
    if field == "hoster_id":
        await ask_hoster(cb.message, state, db, "edit")
    else:
        await ask(cb.message, field, srv.currency, daily=srv.billing == "daily")


async def edit_save(message: Message, state: FSMContext, db: DB, value):
    d = await state.get_data()
    if db.get(d["edit_id"]) is None:
        await to_menu(message, state, "Сервер не найден")
        return
    db.update_field(d["edit_id"], d["edit_field"], value)
    if d.get("pending_kind"):
        db.update_field(d["edit_id"], "kind", d["pending_kind"])
    await state.clear()
    await message.answer("Сохранено.", reply_markup=menu_kb())
    saved = db.get(d["edit_id"])
    await message.answer(texts.card(saved), reply_markup=card_kb(saved))


@router.message(EditField.value, F.text)
async def edit_text(message: Message, state: FSMContext, db: DB):
    d = await state.get_data()
    field = d["edit_field"]
    if field in ("kind", "hoster_id", "billing", "period_days", "currency"):
        await message.answer("Выбери вариант кнопкой выше или нажми «Отмена».")
        return
    value = parse_field(field, message.text)
    if value is None:
        srv = db.get(d["edit_id"])
        await message.answer(retry_text(field, srv.currency if srv else None,
                                        bool(srv and srv.billing == "daily")))
        return
    await edit_save(message, state, db, value)


@router.callback_query(EditField.value, F.data.startswith("per:"))
async def edit_period_cb(cb: CallbackQuery, state: FSMContext, db: DB):
    val = cb.data.split(":", 1)[1]
    await cb.answer()
    if val == "other":
        await state.set_state(EditField.period_custom)
        await cb.message.answer(f"Число дней: {HINTS['period_days']}")
        return
    n = logic.parse_period(val)
    if n is None:
        return
    await edit_save(cb.message, state, db, n)


@router.message(EditField.period_custom, F.text)
async def edit_period_custom(message: Message, state: FSMContext, db: DB):
    n = logic.parse_period(message.text)
    if n is None:
        await message.answer(f"Не понял, введи ещё раз: {HINTS['period_days']}")
        return
    await edit_save(message, state, db, n)


@router.callback_query(EditField.value, F.data.startswith("bl:"))
async def edit_billing_cb(cb: CallbackQuery, state: FSMContext, db: DB):
    target = cb.data.split(":", 1)[1]
    s = db.get((await state.get_data())["edit_id"])
    if s is None or target not in ("period", "daily"):
        await cb.answer("Сервер не найден", show_alert=True)
        return
    if s.billing == target:
        await cb.answer("Уже так оплачивается", show_alert=True)
        return
    await cb.answer()
    if target == "daily":
        await state.set_state(SwitchBilling.price)
        await cb.message.answer(prompt("amount", s.currency, daily=True))
    else:
        await state.set_state(SwitchBilling.period)
        await cb.message.answer(PROMPTS["period_days"], reply_markup=period_kb())


async def switch_done(message: Message, state: FSMContext, db: DB, server_id: int):
    await state.clear()
    await message.answer("Сохранено.", reply_markup=menu_kb())
    saved = db.get(server_id)
    await message.answer(texts.card(saved), reply_markup=card_kb(saved))


@router.message(SwitchBilling.price, F.text)
async def switch_price(message: Message, state: FSMContext, db: DB):
    d = await state.get_data()
    s = db.get(d["edit_id"])
    price = logic.parse_amount(message.text)
    if s is None:
        await to_menu(message, state, "Сервер не найден")
    elif price is None:
        await message.answer(retry_text("amount", s.currency, True))
    else:
        db.set_daily(s.id, price)
        await switch_done(message, state, db, s.id)


@router.callback_query(SwitchBilling.period, F.data.startswith("per:"))
async def switch_period_cb(cb: CallbackQuery, state: FSMContext):
    val = cb.data.split(":", 1)[1]
    await cb.answer()
    if val == "other":
        await state.set_state(SwitchBilling.period_custom)
        await cb.message.answer(f"Число дней: {HINTS['period_days']}")
    elif val.isdigit():
        await state.update_data(sw_period=int(val))
        await state.set_state(SwitchBilling.due)
        await cb.message.answer(PROMPTS["next_due"])


@router.message(SwitchBilling.period_custom, F.text)
async def switch_period_custom(message: Message, state: FSMContext):
    n = logic.parse_period(message.text)
    if n is None:
        await message.answer(f"Не понял, введи ещё раз: {HINTS['period_days']}")
        return
    await state.update_data(sw_period=n)
    await state.set_state(SwitchBilling.due)
    await message.answer(PROMPTS["next_due"])


@router.message(SwitchBilling.due, F.text)
async def switch_due(message: Message, state: FSMContext, db: DB):
    due = logic.parse_date(message.text)
    if due is None:
        await message.answer(f"Не понял, введи ещё раз: {HINTS['next_due']}")
        return
    s = db.get((await state.get_data())["edit_id"])
    await state.update_data(sw_due=due.isoformat())
    await state.set_state(SwitchBilling.amount)
    await message.answer(prompt("amount", s.currency if s else None))


@router.message(SwitchBilling.amount, F.text)
async def switch_amount(message: Message, state: FSMContext, db: DB):
    d = await state.get_data()
    s = db.get(d["edit_id"])
    amount = logic.parse_amount(message.text)
    if s is None:
        await to_menu(message, state, "Сервер не найден")
    elif amount is None:
        await message.answer(retry_text("amount", s.currency))
    else:
        db.set_periodic(s.id, date.fromisoformat(d["sw_due"]), d["sw_period"], amount)
        await switch_done(message, state, db, s.id)


@router.message(SwitchBilling.period)
async def switch_need_button(message: Message):
    await message.answer("Выбери вариант кнопкой выше или нажми «Отмена».")


@router.callback_query(EditField.value, F.data.startswith("k:"))
async def edit_kind_cb(cb: CallbackQuery, state: FSMContext, db: DB):
    kind = cb.data.split(":", 1)[1]
    await cb.answer()
    if kind not in texts.KIND_ICON:
        return
    s = db.get(int((await state.get_data())["edit_id"]))
    if s is not None and kind == "server" and s.hoster_id is None:
        # сервер без хостера недопустим: сначала выбрать хостера, тип сменится вместе с ним
        await state.update_data(edit_field="hoster_id", pending_kind="server")
        await ask_hoster(cb.message, state, db, "edit")
        return
    await edit_save(cb.message, state, db, kind)


@router.callback_query(EditField.value, F.data.startswith("h:"))
async def edit_hoster_cb(cb: CallbackQuery, state: FSMContext, db: DB):
    val = cb.data.split(":", 1)[1]
    if val == "new":
        await cb.answer()
        await start_new_hoster(cb.message, state, "edit")
        return
    if val == "none":
        if not await hoster_optional(state, db, "edit"):
            await cb.answer("Для сервера хостер обязателен", show_alert=True)
            return
        await cb.answer()
        await edit_save(cb.message, state, db, None)
        return
    hid = _parse_int(val)
    if hid is None or db.get_hoster(hid) is None:
        await cb.answer("Хостер не найден", show_alert=True)
        return
    await cb.answer()
    await edit_save(cb.message, state, db, hid)


@router.callback_query(EditField.value, F.data.startswith("cur:"))
async def edit_currency_cb(cb: CallbackQuery, state: FSMContext, db: DB):
    code = cb.data.split(":", 1)[1]
    await cb.answer()
    if code in logic.CURRENCIES:
        await edit_save(cb.message, state, db, code)


# --- Справочник хостеров ----------------------------------------------------

def hoster_kb(h, servers) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    server_buttons(b, servers, now_msk().date())
    b.button(text="✏️ Название", callback_data=f"hn:{h.id}")
    b.button(text="✏️ Сайт", callback_data=f"hu:{h.id}")
    b.button(text="🗑 Удалить", callback_data=f"hd:{h.id}")
    b.adjust(*([1] * len(servers)), 3)
    return b.as_markup()


async def show_hoster(message: Message, db: DB, h):
    servers = db.servers_by_hoster(h.id)
    await message.answer(texts.hoster_card(h, servers), reply_markup=hoster_kb(h, servers))


async def _hoster_or_alert(cb: CallbackQuery, db: DB):
    parts = cb.data.split(":", 1)
    hid = _parse_int(parts[1]) if len(parts) > 1 else None
    h = db.get_hoster(hid) if hid is not None else None
    if h is None:
        await cb.answer("Хостер не найден", show_alert=True)
    return h


@router.message(F.text == BTN_HOSTERS)
async def hosters_list(message: Message, state: FSMContext, db: DB):
    await state.clear()
    hosters = db.list_hosters()
    if not hosters:
        await message.answer("Хостеров пока нет", reply_markup=menu_kb())
        return
    b = InlineKeyboardBuilder()
    for h, n in hosters:
        b.button(text=f"{h.name} — {n} серв.", callback_data=f"hs:{h.id}")
    b.adjust(1)
    await message.answer("Хостеры:", reply_markup=b.as_markup())


@router.callback_query(F.data.startswith("hs:"))
async def hoster_card_cb(cb: CallbackQuery, state: FSMContext, db: DB):
    await state.clear()
    h = await _hoster_or_alert(cb, db)
    if h is None:
        return
    await cb.answer()
    await show_hoster(cb.message, db, h)


@router.callback_query(F.data.startswith(("hn:", "hu:")))
async def hoster_edit_start(cb: CallbackQuery, state: FSMContext, db: DB):
    h = await _hoster_or_alert(cb, db)
    if h is None:
        return
    field = "name" if cb.data.startswith("hn:") else "url"
    await cb.answer()
    await state.set_state(HosterEdit.value)
    await state.update_data(hid=h.id, hfield=field)
    await cb.message.answer("«Отмена» — выйти.", reply_markup=cancel_kb())
    await cb.message.answer(PROMPTS["new_hoster_name"] if field == "name" else PROMPTS["new_hoster_url"])


@router.message(HosterEdit.value, F.text)
async def hoster_edit_value(message: Message, state: FSMContext, db: DB):
    d = await state.get_data()
    value = parse_field("name", message.text)
    if value is None:
        await message.answer(f"Не понял, введи ещё раз: {HINTS['name']}")
        return
    h = db.get_hoster(d["hid"])
    if h is None:
        await to_menu(message, state, "Хостер не найден")
        return
    db.update_hoster(h.id, d["hfield"], value)
    await state.clear()
    await message.answer("Сохранено.", reply_markup=menu_kb())
    await show_hoster(message, db, db.get_hoster(h.id))


def _has_servers_text(n: int) -> str:
    return f"У хостера ещё {n} серверов, сначала переназначь их"


@router.callback_query(F.data.startswith("hd:"))
async def hoster_delete_ask(cb: CallbackQuery, db: DB):
    h = await _hoster_or_alert(cb, db)
    if h is None:
        return
    n = len(db.servers_by_hoster(h.id))
    if n:
        await cb.answer(_has_servers_text(n), show_alert=True)
        return
    b = InlineKeyboardBuilder()
    b.button(text="Да, удалить", callback_data=f"hdok:{h.id}")
    b.button(text="Нет", callback_data=f"hs:{h.id}")
    await cb.answer()
    await cb.message.answer(f"Точно удалить хостера {texts.escape(h.name)}?", reply_markup=b.as_markup())


@router.callback_query(F.data.startswith("hdok:"))
async def hoster_delete_ok(cb: CallbackQuery, db: DB):
    h = await _hoster_or_alert(cb, db)
    if h is None:
        return
    if not db.delete_hoster(h.id):
        await cb.answer(_has_servers_text(len(db.servers_by_hoster(h.id))), show_alert=True)
        return
    await cb.answer("Удалено")
    await cb.message.answer(f"Хостер удалён: {texts.escape(h.name)}")


# --- Всё остальное ----------------------------------------------------------

@router.message()
async def fallback(message: Message, state: FSMContext):
    await to_menu(message, state)


@router.callback_query()
async def stale_callback(cb: CallbackQuery):
    await cb.answer()


# --- Фон и запуск -----------------------------------------------------------

async def reminder_loop(bot: Bot, db: DB, admin_id: int):
    async def send(s: Server, text: str):
        await bot.send_message(admin_id, text, reply_markup=paid_kb(s))

    while True:
        try:
            now = now_msk()
            if now.hour >= REMIND_FROM_HOUR:
                await run_reminders(db, send, now.date())
        except Exception:
            log.exception("reminder loop iteration failed")
        await asyncio.sleep(LOOP_SLEEP)


def build_dispatcher(db: DB, admin_id: int) -> Dispatcher:
    dp = Dispatcher(db=db)
    dp.update.outer_middleware(AdminOnly(admin_id))
    dp.include_router(router)
    return dp


async def main():
    token = os.environ.get("BOT_TOKEN")
    admin_raw = os.environ.get("ADMIN_ID")
    if not token or not admin_raw:
        sys.exit("BOT_TOKEN и ADMIN_ID должны быть заданы в окружении (.env)")
    try:
        admin_id = int(admin_raw)
    except ValueError:
        sys.exit("ADMIN_ID должен быть целым числом")
    proxy = os.environ.get("TELEGRAM_PROXY")
    db_path = os.environ.get("DB_PATH", "data/bot.db")
    os.makedirs(os.path.dirname(db_path) or ".", exist_ok=True)

    db = DB(db_path)
    session = AiohttpSession(proxy=proxy) if proxy else None
    bot = Bot(token, session=session, default=DefaultBotProperties(parse_mode="HTML"))
    dp = build_dispatcher(db, admin_id)

    task = asyncio.create_task(reminder_loop(bot, db, admin_id))
    try:
        await dp.start_polling(bot)
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        db.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
