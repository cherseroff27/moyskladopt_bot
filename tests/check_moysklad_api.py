import asyncio

import httpx

from app.integrations.moysklad.client import (
    search_counterparties,
)


async def main():

    query = input(
        "Введите название контрагента для поиска: "
    ).strip()

    try:
        counterparties = await search_counterparties(
            query=query,
            limit=5,
        )



    except httpx.HTTPStatusError as error:

        response = error.response

        print(f"\nHTTP-статус: {response.status_code}")

        print(f"Путь запроса: {error.request.url.path}")

        try:

            details = response.json()

        except ValueError:

            print(

                "Ответ API не является JSON:",

                response.text[:500],

            )

            return

        if isinstance(details, dict):

            errors = details.get("errors", [])

            if errors:

                for item in errors:
                    print("\nОшибка:", item.get("error"))

                    print("Код API:", item.get("code"))

                    print("Параметр:", item.get("parameter"))

                    print("Документация:", item.get("moreInfo"))

            else:

                print("Описание ошибки:", details)

        else:

            print("Ответ API:", str(details)[:500])

        return

    except httpx.RequestError:
        print(
            "Не удалось подключиться к API. "
            "Проверьте интернет и доступность сервиса."
        )
        return

    except (ValueError, RuntimeError) as error:
        print(error)
        return

    if not counterparties:
        print("Контрагенты не найдены.")
        return

    print("\nНайденные контрагенты:")

    for counterparty in counterparties:
        print(
            f"Название: {counterparty['name']}\n"
            f"ID: {counterparty['id']}\n"
        )


if __name__ == "__main__":
    asyncio.run(main())
