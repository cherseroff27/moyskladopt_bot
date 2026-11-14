"""Публичные ссылки ЕЦЗ и переопределения для тестового бота."""

ANDROID_APP_URL = "https://play.google.com/store/apps/details?id=saleskit.sk101x"
IOS_APP_URL = (
    "https://apps.apple.com/ru/app/"
    "%D0%B7%D0%B0%D0%BA%D1%83%D0%BF%D0%BA%D0%B8-%D0%B4%D0%BB%D1%8F-"
    "%D0%B1%D0%B8%D0%B7%D0%BD%D0%B5%D1%81%D0%B0/id6761771664"
)


def manual_app_links_environment(main_env: dict, manual_env: dict) -> dict[str, str]:
    return {
        name: (manual_env.get(name) or "").strip() or (main_env.get(name) or "").strip() or default
        for name, default in (
            ("ECZ_APP_URL_ANDROID", ANDROID_APP_URL),
            ("ECZ_APP_URL_IOS", IOS_APP_URL),
        )
    }
