"""Единые подписи и клавиатуры клиентского интерфейса ЕЦЗ.

Без побочных эффектов: не обращается к Telegram API, БД или МойСклад.
"""
from urllib.parse import urlsplit

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton, ReplyKeyboardMarkup

BTN_SEARCH = "🔎 Найти товар"
BTN_SUBSCRIPTIONS = "🔔 Мои подписки"
BTN_WAREHOUSES = "🏬 Склады"
BTN_PROFILE = "👤 Мой профиль"
BTN_APP = "📲 Приложение ЕЦЗ"
BTN_HELP = "❓ Помощь"
BTN_REQUEST = "🛒 Заявка на поставку"
BTN_MY_REQUESTS = "📋 Мои заявки"
BTN_BUSINESS = "⭐ Для вашего бизнеса"
BTN_ADMIN_REQUESTS = "🗂 Заявки клиентов"

MENU_LABELS = frozenset({
    BTN_SEARCH, BTN_SUBSCRIPTIONS, BTN_WAREHOUSES, BTN_PROFILE, BTN_APP,
    BTN_HELP, BTN_REQUEST, BTN_MY_REQUESTS, BTN_BUSINESS,
})


def main_keyboard(is_admin: bool = False) -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=BTN_SEARCH), KeyboardButton(text=BTN_SUBSCRIPTIONS)],
            [KeyboardButton(text=BTN_BUSINESS)],
            [KeyboardButton(text=BTN_REQUEST), KeyboardButton(text=BTN_MY_REQUESTS)],
            [KeyboardButton(text=BTN_WAREHOUSES), KeyboardButton(text=BTN_PROFILE)],
            [KeyboardButton(text=BTN_APP), KeyboardButton(text=BTN_HELP)],
            *([[KeyboardButton(text=BTN_ADMIN_REQUESTS)]] if is_admin else []),
        ],
        resize_keyboard=True,
        is_persistent=True,
        input_field_placeholder="Выберите действие или введите товар",
    )


def navigation_keyboard(*, with_search: bool = True) -> InlineKeyboardMarkup:
    rows = []
    if with_search:
        rows.append([InlineKeyboardButton(text="🔎 Найти товар", callback_data="ux:search")])
    rows.append([InlineKeyboardButton(text="🏠 Главное меню", callback_data="ux:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def verified_app_url(raw_url: str | None) -> str | None:
    """Не допускаем ложные или небезопасные ссылки. URL задаётся владельцем ЕЦЗ."""
    if not raw_url or raw_url != raw_url.strip() or any(ch.isspace() for ch in raw_url):
        return None
    try:
        url = urlsplit(raw_url)
        if url.scheme != "https" or not url.hostname or url.username or url.password:
            return None
        if len(raw_url) > 1500:
            return None
        return raw_url
    except ValueError:
        return None


def app_keyboard(app_url_android: str | None) -> InlineKeyboardMarkup:
    rows = []
    if verified_app_url(app_url_android):
        rows.append([InlineKeyboardButton(text="📲 Открыть приложение", url=app_url_android)])
    rows.append([InlineKeyboardButton(text="🏠 Главное меню", callback_data="ux:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)
