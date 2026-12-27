"""Единые подписи и клавиатуры клиентского интерфейса ЕЦЗ.

Без побочных эффектов: не обращается к Telegram API, БД или МойСклад.
"""
from urllib.parse import urlsplit

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton, ReplyKeyboardMarkup

BTN_SEARCH = "🔎 Найти товар"
BTN_SUBSCRIPTIONS = "🔔 Мои подписки"
BTN_WAREHOUSES = "🏬 Торговые точки"
LEGACY_BTN_WAREHOUSES = "🏬 Склады"
BTN_PROFILE = "👤 Мой профиль"
BTN_APP = "📲 Приложение ЕЦЗ"  # Поддержка ранее отправленной клавиатуры.
BTN_APP_ANDROID = "📲 Приложение для Android"
BTN_APP_IOS = "📲 Приложение для iOS"
BTN_HELP = "❓ Помощь"
BTN_REQUEST = "🛒 Заявка на поставку"
BTN_MY_REQUESTS = "📋 Мои заявки"
BTN_BUSINESS = "⭐ Для вашего бизнеса"
BTN_ADMIN_REQUESTS = "🗂 Заявки клиентов"

MENU_LABELS = frozenset({
    BTN_SEARCH, BTN_SUBSCRIPTIONS, BTN_WAREHOUSES, BTN_PROFILE, BTN_APP_ANDROID, BTN_APP_IOS,
    BTN_HELP, BTN_REQUEST, BTN_MY_REQUESTS, BTN_BUSINESS,
})
MENU_INPUTS = MENU_LABELS | {BTN_APP, LEGACY_BTN_WAREHOUSES}


def main_keyboard(is_admin: bool = False) -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=BTN_SEARCH), KeyboardButton(text=BTN_SUBSCRIPTIONS)],
            [KeyboardButton(text=BTN_BUSINESS)],
            [KeyboardButton(text=BTN_REQUEST), KeyboardButton(text=BTN_MY_REQUESTS)],
            [KeyboardButton(text=BTN_WAREHOUSES), KeyboardButton(text=BTN_PROFILE)],
            [KeyboardButton(text=BTN_APP_ANDROID), KeyboardButton(text=BTN_APP_IOS)],
            [KeyboardButton(text=BTN_HELP)],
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


def app_link_rows(app_url_android: str | None, app_url_ios: str | None, *, compact: bool = False) -> list[list[InlineKeyboardButton]]:
    rows = []
    for label, short_label, raw_url in ((BTN_APP_ANDROID, "📲 Android", app_url_android),
                                         (BTN_APP_IOS, "📲 iOS", app_url_ios)):
        if url := verified_app_url(raw_url):
            rows.append([InlineKeyboardButton(text=short_label if compact else label, url=url)])
    if compact and rows:
        return [[row[0] for row in rows]]
    return rows


def app_keyboard(app_url_android: str | None, app_url_ios: str | None = None) -> InlineKeyboardMarkup:
    rows = app_link_rows(app_url_android, app_url_ios)
    rows.append([InlineKeyboardButton(text="🏠 Главное меню", callback_data="ux:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)
