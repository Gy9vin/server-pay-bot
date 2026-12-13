# server-pay-bot Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Личный Telegram-бот. Хранит серверы с условиями оплаты, напоминает о сроках и считает расходы в месяц.

**Architecture:**
- Чистая логика (даты, суммы, правило напоминаний) — в `logic.py`, без I/O, покрыта pytest.
- Хранение — в `db.py` на stdlib `sqlite3`.
- Курс ЦБ — в `rates.py`.
- Telegram-часть (aiogram 3: FSM, клавиатуры, middleware доступа, фоновая задача напоминаний) — в `bot.py`.
- Запуск — в Docker.

**Tech Stack:** Python 3.12, aiogram 3.x, aiohttp-socks, sqlite3, pytest.

**Spec:** `docs/superpowers/specs/2026-10-19-server-pay-bot-design.md`

## Global Constraints

- Доступ только `ADMIN_ID`. Любые апдейты (сообщения, callback-и, inline и т. д.) от других ID отбрасываются outer-middleware на `dp.update`, без ответа.
- Telegram только через прокси: `AiohttpSession(proxy=TELEGRAM_PROXY)`, `TELEGRAM_PROXY=socks5://user:pass@host:port`. Курс ЦБ запрашивается без прокси.
- Период оплаты в ДНЯХ: кнопки 30/90/180/365 и «Другое» (1–3650). Следующая дата = `due + period_days`.
- Месяц = 30 дней: месячная сумма = `amount / period_days * 30`.
- Деньги — `Decimal`. В SQLite хранятся строкой.
- Время — МСК (`zoneinfo("Europe/Moscow")`). Напоминания с 10:00 МСК.
- Напоминать при `days_left ∈ {3,1,0}` или `< 0`, если `last_notified != today`. `last_notified` ставится только после успешной отправки.
- Валюты: `RUB`, `USD`, `EUR`. Символы: ₽ $ €.
- Секреты только в `.env` (в `.gitignore`). В коде, README и тестах реальных токенов и паролей нет. В `.env.example` — заглушки.
- Коммиты без trailer'ов Claude (так требует хук владельца).

## Review Focus

1. Чужой ID нажимает callback-кнопку из пересланного сообщения → бот ничего не делает и не раскрывает данные. Тест на middleware.
2. Сумма «1 500,50» / «1500.5» / «abc» / «-5» / «0» → первые две принимаются как 1500.50, остальные — повтор шага. Тест `parse_amount`.
3. Дата «5.11.2026» / «05.11.26» / «31.02.2026» → первая принимается, две другие — повтор шага. Тест `parse_date`.
4. Прокси или Telegram недоступен во время напоминания → `last_notified` не ставится, на следующем цикле отправка повторяется. Тест `run_reminders` с падающим `send`.
5. Сервер удалён → история платежей остаётся, а «оплачено за месяц» её учитывает. Тест в `test_db`.

---

### Task 1: logic.py — расчёты и разбор ввода

**Files:**
- Create: `logic.py`, `tests/test_logic.py`, `requirements.txt`, `requirements-dev.txt`

**Interfaces — Produces:**
- `CURRENCIES: dict[str,str] = {"RUB":"₽","USD":"$","EUR":"€"}`
- `next_due(due: date, period_days: int) -> date`
- `monthly(amount: Decimal, period_days: int) -> Decimal` (округление до 0.01, ROUND_HALF_UP)
- `sum_by_currency(items: Iterable[tuple[Decimal,str]]) -> dict[str, Decimal]`
- `to_rub(totals: dict[str,Decimal], rates: dict[str,Decimal] | None) -> Decimal | None` (`rates` — курс за 1 единицу; RUB = 1; отсутствует нужная валюта или `rates is None` → `None`)
- `days_left(due: date, today: date) -> int`
- `needs_reminder(due: date, today: date, last_notified: date | None) -> bool`
- `parse_amount(text: str) -> Decimal | None` (убрать пробелы, `,`→`.`, > 0, ≤ 2 знаков после точки)
- `parse_date(text: str) -> date | None` (только `ДД.ММ.ГГГГ`, день/месяц могут быть одной цифрой)
- `parse_period(text: str) -> int | None` (целое 1–3650)

- [ ] **Step 1: requirements**

`requirements.txt`:
```
aiogram>=3.13,<4
aiohttp-socks>=0.9
```
`requirements-dev.txt`:
```
-r requirements.txt
pytest>=8
```

- [ ] **Step 2: Написать падающие тесты** `tests/test_logic.py`:

```python
from datetime import date
from decimal import Decimal as D
import logic as L

def test_next_due_plain_and_feb_and_year():
    assert L.next_due(date(2026,1,31), 30) == date(2026,3,2)
    assert L.next_due(date(2026,12,20), 30) == date(2027,1,19)
    assert L.next_due(date(2026,10,19), 365) == date(2027,10,19)
    assert L.next_due(date(2026,10,19), 7) == date(2026,10,26)

def test_monthly():
    assert L.monthly(D("1500"), 30) == D("1500.00")
    assert L.monthly(D("3650"), 365) == D("300.00")
    assert L.monthly(D("100"), 90) == D("33.33")

def test_sum_by_currency_and_to_rub():
    t = L.sum_by_currency([(D("10"),"USD"),(D("5"),"USD"),(D("100"),"RUB")])
    assert t == {"USD": D("15"), "RUB": D("100")}
    assert L.to_rub(t, {"USD": D("90"), "EUR": D("100")}) == D("1450.00")
    assert L.to_rub(t, None) is None
    assert L.to_rub({"EUR": D("1")}, {"USD": D("90")}) is None
    assert L.to_rub({"RUB": D("5")}, None) == D("5.00")

def test_needs_reminder():
    t = date(2026,10,19)
    assert L.needs_reminder(date(2026,10,22), t, None)   # 3
    assert L.needs_reminder(date(2026,10,20), t, None)   # 1
    assert L.needs_reminder(t, t, None)                  # 0
    assert L.needs_reminder(date(2026,10,10), t, None)   # просрочка
    assert not L.needs_reminder(date(2026,10,21), t, None)  # 2
    assert not L.needs_reminder(date(2026,11,19), t, None)
    assert not L.needs_reminder(date(2026,10,20), t, t)  # уже слали сегодня

def test_parse_amount():
    assert L.parse_amount("1 500,50") == D("1500.50")
    assert L.parse_amount("1500.5") == D("1500.5")
    for bad in ("abc", "-5", "0", "", "1.234", "1,2,3"):
        assert L.parse_amount(bad) is None, bad

def test_parse_date():
    assert L.parse_date("5.11.2026") == date(2026,11,5)
    assert L.parse_date("05.11.2026") == date(2026,11,5)
    for bad in ("05.11.26", "31.02.2026", "2026-11-05", "abc"):
        assert L.parse_date(bad) is None, bad

def test_parse_period():
    assert L.parse_period("45") == 45
    for bad in ("0", "-1", "3651", "abc", "1.5"):
        assert L.parse_period(bad) is None, bad
```

- [ ] **Step 3:** `python3 -m pytest tests/test_logic.py -q` → FAIL (нет модуля `logic`).

- [ ] **Step 4: Реализация** `logic.py`:

```python
import re
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Iterable

CURRENCIES = {"RUB": "₽", "USD": "$", "EUR": "€"}
REMIND_DAYS = {3, 1, 0}
_C = Decimal("0.01")

def next_due(due: date, period_days: int) -> date:
    return due + timedelta(days=period_days)

def monthly(amount: Decimal, period_days: int) -> Decimal:
    return (amount / period_days * 30).quantize(_C, ROUND_HALF_UP)

def sum_by_currency(items: Iterable[tuple[Decimal, str]]) -> dict[str, Decimal]:
    out: dict[str, Decimal] = {}
    for amount, cur in items:
        out[cur] = out.get(cur, Decimal(0)) + amount
    return out

def to_rub(totals: dict[str, Decimal], rates: dict[str, Decimal] | None) -> Decimal | None:
    total = Decimal(0)
    for cur, v in totals.items():
        if cur == "RUB":
            total += v
        elif rates and cur in rates:
            total += v * rates[cur]
        else:
            return None
    return total.quantize(_C, ROUND_HALF_UP)

def days_left(due: date, today: date) -> int:
    return (due - today).days

def needs_reminder(due: date, today: date, last_notified: date | None) -> bool:
    if last_notified == today:
        return False
    d = days_left(due, today)
    return d < 0 or d in REMIND_DAYS

def parse_amount(text: str) -> Decimal | None:
    s = re.sub(r"\s+", "", text).replace(",", ".")
    if not re.fullmatch(r"\d+(\.\d{1,2})?", s):
        return None
    try:
        v = Decimal(s)
    except InvalidOperation:
        return None
    return v if v > 0 else None

def parse_date(text: str) -> date | None:
    m = re.fullmatch(r"(\d{1,2})\.(\d{1,2})\.(\d{4})", text.strip())
    if not m:
        return None
    try:
        return date(int(m[3]), int(m[2]), int(m[1]))
    except ValueError:
        return None

def parse_period(text: str) -> int | None:
    s = text.strip()
    if not s.isdigit():
        return None
    n = int(s)
    return n if 1 <= n <= 3650 else None
```

- [ ] **Step 5:** `python3 -m pytest tests/test_logic.py -q` → PASS.
- [ ] **Step 6:** `git add -A && git commit -m "feat: logic — даты, суммы, правило напоминаний, разбор ввода"`

---

### Task 2: db.py — хранилище SQLite

**Files:** Create `db.py`, `tests/test_db.py`

**Interfaces:**
- Consumes: `logic.next_due`
- Produces: `@dataclass Server(id:int, ip:str, name:str, hoster:str, hoster_url:str, next_due:date, period_days:int, amount:Decimal, currency:str, last_notified:date|None)` и класс `DB(path: str)` с методами:
  - `add_server(ip, name, hoster, hoster_url, next_due: date, period_days: int, amount: Decimal, currency: str) -> int`
  - `get(server_id) -> Server | None`
  - `list_servers() -> list[Server]` (по `next_due`, затем `name`)
  - `update_field(server_id, field: str, value) -> None` (`field` ∈ `EDITABLE = {"ip","name","hoster","hoster_url","next_due","period_days","amount","currency"}`, иначе `ValueError`; изменение `next_due` сбрасывает `last_notified`)
  - `delete(server_id) -> None`
  - `mark_paid(server_id, paid_at: date) -> Server` (пишет `payments` с `due_date=текущий next_due`, сдвигает `next_due` через `logic.next_due`, `last_notified=NULL`; возвращает обновлённый сервер)
  - `set_notified(server_id, day: date) -> None`
  - `payments_between(start: date, end: date) -> list[tuple[Decimal,str]]` (`paid_at` в `[start, end)`)

- [ ] **Step 1: Падающие тесты** `tests/test_db.py`:

```python
from datetime import date
from decimal import Decimal as D
import pytest
from db import DB

@pytest.fixture
def db(tmp_path):
    return DB(str(tmp_path / "t.db"))

def add(db, **kw):
    a = dict(ip="1.2.3.4", name="KZ", hoster="NLS", hoster_url="example.com",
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
```

- [ ] **Step 2:** `python3 -m pytest tests/test_db.py -q` → FAIL.

- [ ] **Step 3: Реализация** `db.py`:
  - `sqlite3.connect(path)`, `PRAGMA foreign_keys=ON`.
  - Схема `CREATE TABLE IF NOT EXISTS` по спеку: `servers` (`amount` TEXT, даты TEXT ISO) и `payments` (`server_id INTEGER REFERENCES servers(id) ON DELETE SET NULL`, `server_name`, `paid_at`, `due_date`, `amount` TEXT, `currency`).
  - Конвертация в `Decimal` и `date` при чтении (`date.fromisoformat`).
  - Имя поля в `update_field` подставляется в SQL только после проверки по `EDITABLE`.
  - Значения `date` и `Decimal` пишутся через `str()` и `.isoformat()`.

- [ ] **Step 4:** `python3 -m pytest tests/ -q` → PASS.
- [ ] **Step 5:** `git add -A && git commit -m "feat: db — серверы и история платежей в SQLite"`

---

### Task 3: rates.py — курс ЦБ с кешем

**Files:** Create `rates.py`, `tests/test_rates.py`

**Interfaces — Produces:** `async get_rates() -> dict[str, Decimal] | None` — `{"USD":…, "EUR":…}` из `https://www.cbr-xml-daily.ru/daily_json.js` (`Valute.USD.Value / Nominal`). Кеш в модуле на 6 часов. Ошибка сети или JSON → вернуть прошлый кеш, если есть, иначе `None`. HTTP через `aiohttp.ClientSession` без прокси, timeout 10 с. Функция `parse_cbr(data: dict) -> dict[str, Decimal]` вынесена отдельно для теста.

- [ ] **Step 1: Тест**
```python
from decimal import Decimal as D
from rates import parse_cbr

def test_parse_cbr():
    data = {"Valute": {"USD": {"Value": 81.5, "Nominal": 1}, "EUR": {"Value": 95.25, "Nominal": 1}, "JPY": {"Value": 55, "Nominal": 100}}}
    assert parse_cbr(data) == {"USD": D("81.5"), "EUR": D("95.25")}
```
- [ ] **Step 2:** FAIL → реализовать (`Decimal(str(v["Value"])) / v["Nominal"]` для USD и EUR) → PASS.
- [ ] **Step 3:** `git commit -am "feat: rates — курс ЦБ с кешем"` (сначала `git add rates.py tests/test_rates.py`).

---

### Task 4: bot.py — доступ, меню, диалоги, напоминания

**Files:** Create `bot.py`, `texts.py` (форматирование карточек и сводок — чистые функции), `tests/test_bot.py`

**Interfaces:**
- Consumes: всё из Task 1–3.
- Produces:
  - `class AdminOnly(BaseMiddleware)(admin_id: int)` — outer-middleware на `dp.update`. Пропускает апдейт, только если `data["event_from_user"].id == admin_id`, иначе `return None`.
  - `async run_reminders(db: DB, send: Callable[[Server, str], Awaitable[None]], today: date) -> int` — для каждого сервера с `needs_reminder` вызывает `send(server, text)`. При успехе ставит `db.set_notified(id, today)`. Исключение `send` логируется, `last_notified` не ставится, цикл идёт дальше. Возвращает число отправленных.
  - `texts.card(s: Server) -> str`, `texts.reminder(s: Server, today: date) -> str`, `texts.expenses(servers, paid_items, rates, today) -> str`, `texts.upcoming(servers, today) -> str`.

- [ ] **Step 1: Тесты** `tests/test_bot.py`:

```python
import asyncio
from datetime import date
from decimal import Decimal as D
from types import SimpleNamespace
from db import DB
from bot import AdminOnly, run_reminders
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

def test_run_reminders_retry_on_failure(tmp_path):
    db = DB(str(tmp_path / "t.db"))
    today = date(2026,10,19)
    i = db.add_server("1.2.3.4","KZ","NLS","example.com", date(2026,10,20), 30, D("10"), "USD")
    async def fail(s, t): raise ConnectionError("proxy down")
    assert asyncio.run(run_reminders(db, fail, today)) == 0
    assert db.get(i).last_notified is None
    sent = []
    async def ok(s, t): sent.append(t)
    assert asyncio.run(run_reminders(db, ok, today)) == 1
    assert db.get(i).last_notified == today
    assert asyncio.run(run_reminders(db, ok, today)) == 0
    assert "KZ" in sent[0] and "example.com" in sent[0]

def test_texts_expenses_without_rates():
    s = SimpleNamespace(id=1, ip="1.2.3.4", name="KZ", hoster="NLS", hoster_url="example.com",
                        next_due=date(2026,10,25), period_days=30, amount=D("10"), currency="USD", last_notified=None)
    out = texts.expenses([s], [], None, date(2026,10,19))
    assert "$" in out and "10" in out
```

- [ ] **Step 2:** FAIL → реализовать.

  **`bot.py`:**
  - Конфиг из env: `BOT_TOKEN`, `ADMIN_ID` (int), `TELEGRAM_PROXY` (опционально), `DB_PATH` (по умолчанию `data/bot.db`). Если нет `BOT_TOKEN` или `ADMIN_ID`, бот завершается с понятной ошибкой.
  - `session = AiohttpSession(proxy=TELEGRAM_PROXY) if TELEGRAM_PROXY else None`, затем `Bot(BOT_TOKEN, session=session, default=DefaultBotProperties(parse_mode="HTML"))`. Весь пользовательский текст экранируется `html.escape`.
  - `dp.update.outer_middleware(AdminOnly(ADMIN_ID))`.
  - Reply-меню: «➕ Добавить», «📋 Серверы», «📅 Ближайшие оплаты», «💰 Расходы». На `/start` и любой неизвестный текст бот отвечает меню.
  - FSM `AddServer`: ip → name → hoster → hoster_url → next_due (`parse_date`) → period (inline 30/90/180/365/«Другое» → ввод `parse_period`) → amount (`parse_amount`) → currency (inline ₽/$/€) → сохранение, показ карточки. Неверный ввод: «Не понял, введи ещё раз: <подсказка формата>», состояние остаётся. Кнопка или команда «Отмена» на любом шаге: `state.clear()` и меню.
  - Список: inline-кнопки `"{name} — {days_left} дн."`, callback `s:{id}`.
  - Карточка: кнопки `paid:{id}`, `edit:{id}`, `del:{id}`.
  - `paid`: `db.mark_paid(id, today)`, ответ «Оплачено, следующая оплата DD.MM.YYYY».
  - `edit`: inline выбор поля (`ef:{id}:{field}`), затем FSM `EditField` с тем же парсером, что при добавлении (валюта и период — кнопками).
  - `del`: «Точно удалить <name>?» с кнопками `delok:{id}` / `s:{id}`.
  - Если сервера по callback нет (удалён), бот отвечает «Сервер не найден» через `callback.answer`.
  - Фоновая задача `reminder_loop`: `while True`; если сейчас ≥ 10:00 МСК — `await run_reminders(db, send, today_msk)`, где `send` = `bot.send_message(ADMIN_ID, text, reply_markup=кнопка paid:{id})`; затем `await asyncio.sleep(900)`. Любое исключение внутри итерации логируется, цикл продолжается.
  - Запуск: `asyncio.create_task(reminder_loop())` и `await dp.start_polling(bot)`.

  **`texts.py`:**
  - Суммы выводятся как `1 500.50 ₽`.
  - «Расходы» показывает:
    1. «В среднем в месяц»: по валютам, плюс «≈ N ₽ по курсу ЦБ», если `to_rub` не `None`;
    2. «К оплате в этом месяце»: серверы с `next_due` в текущем календарном месяце, по валютам;
    3. «Оплачено в этом месяце»: `paid_items`, по валютам.
  - Если серверов нет, бот пишет «Серверов пока нет».

- [ ] **Step 3:** `python3 -m pytest tests/ -q` → PASS, `python3 -m py_compile bot.py texts.py` → OK.
- [ ] **Step 4:** `git add -A && git commit -m "feat: bot — доступ только админу, меню, диалоги, напоминания"`

---

### Task 5: Docker и запуск

**Files:** Create `Dockerfile`, `docker-compose.yml`, `.env.example`, `README.md`

- [ ] **Step 1:** `Dockerfile`:
```dockerfile
FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY *.py .
ENV TZ=Europe/Moscow PYTHONUNBUFFERED=1
CMD ["python", "bot.py"]
```
`docker-compose.yml`:
```yaml
services:
  server-pay-bot:
    build: .
    container_name: server-pay-bot
    restart: unless-stopped
    env_file: .env
    volumes:
      - ./data:/app/data
```
`.env.example`:
```
BOT_TOKEN=123456:replace-me
ADMIN_ID=0
TELEGRAM_PROXY=socks5://user:pass@host:port
DB_PATH=data/bot.db
```
`README.md`: как заполнить `.env`, `docker compose up -d --build`, `docker logs -f server-pay-bot`, бэкап — копия `data/bot.db`.

- [ ] **Step 2:** `docker build -t server-pay-bot-test .` локально, если Docker есть. Иначе пропустить и отметить это в отчёте. `python3 -m pytest tests/ -q` → PASS.
- [ ] **Step 3:** `git add -A && git commit -m "chore: docker, README"`

Развёртывание на целевом сервере выполняется отдельно через Docker Compose.
