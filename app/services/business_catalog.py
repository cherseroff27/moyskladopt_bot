"""Стартовые категории по видам деятельности из регистрации ЕЦЗ."""
import re
from dataclasses import dataclass


def catalog_words(value: str) -> tuple[str, ...]:
    return tuple(re.findall(r"[^\W\d_]+|\d+", value.casefold().replace("ё", "е")))


@dataclass(frozen=True)
class Category:
    name: str
    prefixes: tuple[str, ...]
    product_name_first: bool = False

    def matches(self, words: tuple[str, ...]) -> bool:
        if self.product_name_first:
            first_word = next((word for word in words if word.isalpha()), "")
            return first_word.startswith(self.prefixes)
        return any(word.startswith(self.prefixes) for word in words)


COFFEE = Category("Кофе, какао и сиропы", ("кофе", "какао", "сироп", "топпинг"))
DAIRY = Category("Молоко и сливки", ("молок", "сливк", "сливок"))
DESSERTS = Category("Десерты", ("чизкейк", "круассан", "маффин", "пирожн", "десерт"))
DRINKWARE = Category("Стаканы и крышки для стаканов", ("стакан",))
BAKING = Category("Мука, дрожжи и смеси", ("мука", "муки", "дрожж", "разрыхлител"))
FILLINGS = Category("Начинки и кондитерские ингредиенты", ("начинк", "глазур", "шоколад", "повидло", "джем"))
FROZEN = Category("Полуфабрикаты и гарниры", ("наггетс", "нагетс", "фри", "крылыш", "котлет", "пельмен"))
BUNS = Category("Булочки, тортильи и лаваш", ("булк", "булоч", "бриош", "тортил", "лаваш"))
SAUCES = Category("Соусы и заправки", ("соус", "майонез", "кетчуп", "горчиц", "заправк"), product_name_first=True)
PACKAGING = Category("Упаковка для еды", ("контейнер", "ланчбокс", "ланч", "салатник", "коробк", "упаковк"),
                     product_name_first=True)
GROCERY = Category("Бакалея и консервация", ("круп", "рис", "макарон", "консерв", "маслин", "горох", "горошек"))
MEAT_FISH = Category("Мясо, рыба и морепродукты", ("куриц", "филе", "говядин", "кревет", "мидии", "лосос", "горбуш"))

# В анкетах встречаются русские подписи кнопок и ранее введённые значения.
BUSINESS_RULES = (
    (("coffee_shop", "кофейня", "кофейни"), (COFFEE, DAIRY, DESSERTS, DRINKWARE)),
    (("restaurant", "ресторан", "рестобар"), (MEAT_FISH, GROCERY, SAUCES, PACKAGING)),
    (("cafe", "кафе"), (FROZEN, DESSERTS, DAIRY, PACKAGING)),
    (("fastfood", "фастфуд", "фаст фуд", "пиццерия", "бургерная"), (BUNS, FROZEN, SAUCES, PACKAGING)),
    (("confectionery", "кондитерская"), (BAKING, FILLINGS, DAIRY, PACKAGING)),
    (("bakery", "пекарня"), (BAKING, FILLINGS, DAIRY, PACKAGING)),
    (("grocery", "продуктовый магазин", "магазин продуктов", "магазин"), (GROCERY, DAIRY, FROZEN)),
    (("production", "пищевое производство", "производство"), (BAKING, MEAT_FISH, SAUCES, PACKAGING)),
)


def categories_for_business(value: str | None) -> tuple[Category, ...]:
    normalized = " ".join(catalog_words(value or ""))
    return next((categories for aliases, categories in BUSINESS_RULES
                 if any(normalized == " ".join(catalog_words(alias)) for alias in aliases)), ())
