import calendar
from datetime import date, datetime
from decimal import Decimal
from html import escape
from zoneinfo import ZoneInfo

import logic

UPCOMING_DAYS = 30
MSK = ZoneInfo("Europe/Moscow")

KIND_ICON = {"server": "🖥", "channel": "🔌"}
KIND_TITLE = {"server": "Сервер", "channel": "Канал связи"}
KIND_PAY = {"server": "оплата сервера", "channel": "оплата канала"}


def money(amount: Decimal, cur: str) -> str:
    return f"{amount:,.2f}".replace(",", " ") + " " + logic.CURRENCIES[cur]


def _by_cur(totals: dict[str, Decimal]) -> str:
    if not totals:
        return "—"
    return "\n".join("  " + money(v, c) for c, v in sorted(totals.items()))


def _when(s, today: date) -> str:
    d = logic.days_left(s.next_due, today)
    if d < 0:
        return f"просрочено на {-d} дн."
    if d == 0:
        return "сегодня"
    return f"через {d} дн."


NO_HOSTER = "без хостера"


def _hoster_label(s) -> str:
    return f"{escape(s.hoster)} ({escape(s.hoster_url)})" if s.hoster else NO_HOSTER


def card(s) -> str:
    today = datetime.now(MSK).date()
    if s.billing == "daily":
        monthly = money(logic.monthly(s.amount, 1), s.currency)
        pay = (f"Оплата: посуточно, {money(s.amount, s.currency)}/сут (≈ {monthly}/мес)")
        return (
            f"<b>{escape(s.name)}</b>\n"
            f"Тип: {KIND_ICON[s.kind]} {KIND_TITLE[s.kind]}\n"
            f"IP: {escape(s.ip)}\n"
            f"Хостер: {_hoster_label(s)}\n"
            f"{pay}"
        )
    return (
        f"<b>{escape(s.name)}</b>\n"
        f"Тип: {KIND_ICON[s.kind]} {KIND_TITLE[s.kind]}\n"
        f"IP: {escape(s.ip)}\n"
        f"Хостер: {_hoster_label(s)}\n"
        f"Следующая оплата: {s.next_due:%d.%m.%Y} ({_when(s, today)})\n"
        f"Период: {s.period_days} дн.\n"
        f"Сумма за период: {money(s.amount, s.currency)}\n"
        f"В месяц: {money(logic.monthly(s.amount, s.period_days), s.currency)}"
    )


def reminder(s, today: date) -> str:
    d = logic.days_left(s.next_due, today)
    pay = KIND_PAY[s.kind]
    if d < 0:
        when = f"просрочено на {-d} дн., {pay}"
    elif d == 0:
        when = f"сегодня {pay}"
    else:
        when = f"Через {d} дн. {pay}"
    return (
        f"⚠️ {when}: {escape(s.name)} "
        f"({escape(s.hoster) + ', ' + escape(s.hoster_url) if s.hoster else NO_HOSTER}), "
        f"{money(s.amount, s.currency)}"
    )


def expenses(servers, paid_items, rates, today: date) -> str:
    if not servers:
        return "Серверов пока нет"
    def month_block(items) -> str:
        month = logic.sum_by_currency(
            (logic.monthly(s.amount, s.period_days), s.currency) for s in items
        )
        rub = logic.to_rub(month, rates)
        out = _by_cur(month)
        if rub is not None and set(month) - {"RUB"}:
            out += f"\n  ≈ {money(rub, 'RUB')} по курсу ЦБ"
        return out

    avg = ""
    for kind, title in (("server", "Серверы"), ("channel", "Каналы")):
        items = [s for s in servers if s.kind == kind]
        if items:
            avg += f"{KIND_ICON[kind]} {title}:\n{month_block(items)}\n"
    avg += f"Всего:\n{month_block(servers)}"
    due = logic.sum_by_currency(
        (s.amount, s.currency)
        for s in servers
        if s.billing != "daily" and (s.next_due.year, s.next_due.month) == (today.year, today.month)
    )
    days_left_in_month = calendar.monthrange(today.year, today.month)[1] - today.day + 1
    daily_due = logic.sum_by_currency(
        (s.amount * days_left_in_month, s.currency) for s in servers if s.billing == "daily"
    )
    due_text = _by_cur(due) if due or not daily_due else ""
    if daily_due:
        daily_line = "  посуточно: " + ", ".join(money(v, c) for c, v in sorted(daily_due.items()))
        due_text = f"{due_text}\n{daily_line}" if due_text else daily_line
    paid = logic.sum_by_currency(paid_items)
    return (
        f"<b>В среднем в месяц</b>\n{avg}\n\n"
        f"<b>К оплате в этом месяце</b>\n{due_text}\n\n"
        f"<b>Оплачено в этом месяце</b>\n{_by_cur(paid)}"
    )


def upcoming(servers, today: date) -> str:
    rows = [s for s in servers
            if s.billing != "daily" and logic.days_left(s.next_due, today) <= UPCOMING_DAYS]
    if not rows:
        return "Ближайших оплат нет"
    rows.sort(key=lambda s: s.next_due)
    lines = [
        f"{s.next_due:%d.%m.%Y} — {escape(s.name)}: {money(s.amount, s.currency)} ({_when(s, today)})"
        for s in rows
    ]
    return "<b>Ближайшие оплаты</b>\n" + "\n".join(lines)


def hoster_header(h, servers) -> str:
    month = logic.sum_by_currency(
        (logic.monthly(s.amount, s.period_days), s.currency) for s in servers
    )
    per_month = ", ".join(money(v, c) for c, v in sorted(month.items())) or "—"
    return f"Хостер: {escape(h.name)}, серверов {len(servers)}, в месяц: {per_month}"


def hoster_card(h, servers) -> str:
    return f"<b>{escape(h.name)}</b>\nСайт: {escape(h.url)}\n{hoster_header(h, servers)}"


def _records(n: int) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return f"{n} запись"
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return f"{n} записи"
    return f"{n} записей"


def expenses_by_hoster(servers, rates) -> str:
    """Месячные расходы по хостерам (daily = цена × 30); «Без хостера» — отдельной строкой в конце."""
    if not servers:
        return "Серверов пока нет"

    def month(items):
        return logic.sum_by_currency((logic.monthly(s.amount, s.period_days), s.currency) for s in items)

    def line(title: str, items, count: bool = True) -> tuple[Decimal | None, str]:
        totals = month(items)
        rub = logic.to_rub(totals, rates)
        amounts = ", ".join(money(v, c) for c, v in sorted(totals.items()))
        text = f"{title}{f' — {_records(len(items))}' if count else ''}: {amounts}"
        if rates and rub is not None and set(totals) != {"RUB"}:
            text += f" (≈ {money(rub, 'RUB')})"
        return (rub if rates else None), text

    groups: dict[int, list] = {}
    for s in servers:
        if s.hoster_id is not None:
            groups.setdefault(s.hoster_id, []).append(s)
    rows = [(items[0].hoster, *line(f"<b>{escape(items[0].hoster)}</b>", items)) for items in groups.values()]
    if all(rub is not None for _, rub, _ in rows):
        rows.sort(key=lambda r: (-r[1], r[0]))
    else:
        rows.sort(key=lambda r: r[0])
    out = [text for _, _, text in rows]
    nohoster = [s for s in servers if s.hoster_id is None]
    if nohoster:
        out.append(line("Без хостера", nohoster)[1])
    out.append("\n" + line("<b>Всего в месяц</b>", servers, count=False)[1])
    return "<b>Расходы по хостерам</b>\n" + "\n".join(out)
