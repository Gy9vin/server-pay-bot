# server-pay-bot

Личный Telegram-бот: хранит арендованные серверы с условиями оплаты, напоминает о сроках (за 3 дня, за 1 день, в день оплаты и каждый день при просрочке, с 10:00 МСК) и считает расходы в месяц. Месяц = 30 дней. Доступ только у `ADMIN_ID`, остальные апдейты игнорируются.

## Настройка

```
cp .env.example .env
```

Заполни `.env`:

- `BOT_TOKEN` — токен бота от @BotFather;
- `ADMIN_ID` — числовой Telegram ID владельца;
- `TELEGRAM_PROXY` — SOCKS5-прокси для доступа к Telegram (`socks5://user:pass@host:port`); если Telegram доступен напрямую, строку можно удалить;
- `DB_PATH` — путь к базе SQLite (по умолчанию `data/bot.db`).

`.env` в git не попадает.

## Запуск

```
docker compose up -d --build
docker logs -f server-pay-bot
```

## Бэкап

Вся база — один файл `data/bot.db`. Для бэкапа достаточно скопировать его.

## Разработка

```
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest tests/ -q
```
