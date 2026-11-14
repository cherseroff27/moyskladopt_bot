"""Типы товаров и правила подбора по специализации клиента."""
import re
from dataclasses import dataclass


def catalog_words(value: str) -> tuple[str, ...]:
    return tuple(re.findall(r"[^\W\d_]+|\d+", value.casefold().replace("ё", "е")))


@dataclass(frozen=True)
class Category:
    name: str
    patterns: tuple[str, ...]

    def match_length(self, words: tuple[str, ...]) -> int:
        """Распознаём товар по началу названия, включая известные составные названия."""
        best = 0
        for pattern in self.patterns:
            parts = pattern.split()
            if len(parts) <= len(words) and all(
                word.startswith(part[:-1]) if part.endswith("*") else word == part
                for word, part in zip(words, parts)
            ):
                best = max(best, len(parts))
        return best


COFFEE = Category("Кофе, какао и сиропы", (
    "кофе", "какао", "сироп*", "топпинг*", "арабика кофе", "эспрессо кофе", "робуста кофе",
    "зерновой кофе", "молотый кофе", "растворимый кофе",
))
DAIRY = Category("Молоко и сливки", (
    "молоко", "сливки", "сливок", "растительное молоко", "ультрапастеризованное молоко",
    "кокосовое молоко", "овсяное молоко", "миндальное молоко",
))
DESSERTS = Category("Десерты", ("чизкейк*", "круассан*", "маффин*", "пирожн*", "десерт*", "донат*", "понч*"))
DRINKWARE = Category("Стаканы и крышки для стаканов", (
    "стакан*", "бумажный стакан*", "пластиковый стакан*", "крышка для стакан*", "крышка на стакан*",
))
BAKING = Category("Мука, дрожжи и смеси", (
    "мука", "пшеничная мука", "рисовая мука", "дрожж*", "разрыхлител*", "смесь для выпечк*",
    "смесь для хлеб*", "смесь для бисквит*",
))
FILLINGS = Category("Начинки и кондитерские ингредиенты", (
    "начинк*", "глазур*", "шоколад", "повидло", "джем", "кондитерская глазур*", "пектин",
))
FROZEN = Category("Полуфабрикаты и гарниры", (
    "наггетс*", "нагетс*", "картофел* фри", "крылыш*", "котлет*", "пельмен*",
    "куриные наггетс*", "куриные крылыш*", "стрепс*", "стрипс*", "сырные палоч*",
    "палочки сырные", "кольца кальмара в панировк*",
))
BUNS = Category("Булочки, тортильи и лаваш", (
    "булк*", "булоч*", "бриош*", "тортил*", "лаваш", "пшеничная тортил*",
))
SAUCES = Category("Соусы и заправки", ("соус", "соусы", "майонез*", "кетчуп*", "горчица", "заправк*"))
PACKAGING = Category("Упаковка для еды", (
    "контейнер*", "салатник*", "соусник*", "ланчбокс*", "ланч бокс*", "коробка для", "коробка гамбургер*",
    "коробка под", "коробка фри", "упаковка для", "крафт контейнер*", "алюминиевый контейнер*",
    "пластиковый контейнер*", "картонная коробка для",
))
BAKERY_PACKAGING = Category("Упаковка для выпечки и десертов", (
    "коробка для торт*", "коробка под торт*", "коробка для капкейк*", "коробка для пирожн*",
    "упаковка для торт*", "контейнер для торт*", "подложка для торт*", "коробка для выпечк*",
    "пакет для хлеб*",
))
GROCERY = Category("Бакалея и консервация", (
    "крупа", "рис", "макарон*", "консервы", "маслин*", "горох", "горошек", "соль", "сахар",
    "мука", "фасоль", "чечевица", "гречка", "кукуруза",
))
MEAT_FISH = Category("Мясо, рыба и морепродукты", (
    "курица", "говядин*", "свинин*", "кревет*", "миди*", "лосос*", "горбуш*", "кальмар*", "форель",
    "минтай", "треска", "филе кур*", "филе цыплен*", "филе бедра", "филе лосос*", "филе треск*",
    "филе минтая", "куриное филе",
))

# Тип определяется независимо от анкеты. Более длинное совпадение уточняет общий тип.
PRODUCT_CATEGORIES = (BAKERY_PACKAGING, DRINKWARE, PACKAGING, FROZEN, COFFEE, DAIRY,
                      DESSERTS, BAKING, FILLINGS, BUNS, SAUCES, MEAT_FISH, GROCERY)


def product_category(name: str) -> Category | None:
    words = catalog_words(name)
    category, strength = max(
        ((category, category.match_length(words)) for category in PRODUCT_CATEGORIES),
        key=lambda match: match[1],
    )
    return category if strength else None


# В анкетах встречаются русские подписи кнопок и ранее введённые значения.
BUSINESS_RULES = (
    (("coffee_shop", "кофейня", "кофейни"), (COFFEE, DAIRY, DESSERTS, DRINKWARE)),
    (("restaurant", "ресторан", "рестобар"), (MEAT_FISH, GROCERY, SAUCES, PACKAGING)),
    (("cafe", "кафе"), (FROZEN, DESSERTS, DAIRY, PACKAGING, DRINKWARE)),
    (("fastfood", "фастфуд", "фаст фуд", "пиццерия", "бургерная"), (BUNS, FROZEN, SAUCES, PACKAGING)),
    (("confectionery", "кондитерская"), (FILLINGS, BAKING, DAIRY, BAKERY_PACKAGING)),
    (("bakery", "пекарня"), (BAKING, FILLINGS, BAKERY_PACKAGING, DAIRY)),
    (("grocery", "продуктовый магазин", "магазин продуктов", "магазин"),
     (GROCERY, DAIRY, FROZEN, BAKING, MEAT_FISH)),
    # Без направления производства показываем универсальную упаковку для еды.
    (("production", "пищевое производство", "производство"), (PACKAGING,)),
)

BUSINESS_CATEGORIES = {
    " ".join(catalog_words(alias)): categories
    for aliases, categories in BUSINESS_RULES
    for alias in aliases
}


def categories_for_business(value: str | None) -> tuple[Category, ...]:
    return BUSINESS_CATEGORIES.get(" ".join(catalog_words(value or "")), ())
