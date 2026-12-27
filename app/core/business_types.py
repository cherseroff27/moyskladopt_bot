"""Стабильные коды анкеты и ручной классификации."""
BUSINESS_TYPES = {
    "restaurant": "Ресторан", "cafe": "Кафе", "coffee_shop": "Кофейня",
    "fastfood": "Фастфуд", "bakery": "Пекарня",
    "grocery": "Продуктовый магазин", "production": "Пищевое производство",
    "confectionery_production": "Кондитерское производство",
    "confectioners": "Кондитеры-любители", "pizzeria": "Пиццерия",
    "supermarket": "Супермаркет", "sushi_asian": "Суши и азиатская кухня",
    "other": "Другое",
}
ASSIGNABLE_BUSINESS_TYPES = frozenset(BUSINESS_TYPES) - {"other"}
