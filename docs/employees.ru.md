# Виртуальные сотрудники

Сотрудник — это агент с ролью, который выполняет задачи проекта без репозитория: готовит ответы
клиентам, разбирает обращения, собирает коммерческие предложения. Сейчас сотрудники работают
только внутри команды: задачу ставит коллега, результат принимает коллега.

## Быстрый старт

1. Положите документы (`.md`, `.txt`) в папку с именем проекта: `knowledge/office/prices.md`.
2. Задайте для api, worker и beat и перезапустите их, предварительно выполнив `make migrate`:

   ```bash
   HARNESS_CONNECTORS=["knowledge"]
   HARNESS_KNOWLEDGE_DIR=./knowledge
   ```

   В Docker папку нужно смонтировать во все три сервиса.
3. Создайте проект без репозитория, сотрудника и задачу:

   ```bash
   api() { curl -sS -H "Authorization: Bearer $HARNESS_API_TOKEN" -H 'content-type: application/json' "$@"; }

   api localhost:8000/projects -d '{"slug": "office"}'
   api localhost:8000/projects/office/employees \
     -d '{"slug": "anna", "name": "Анна", "role": "support", "connectors": ["knowledge"]}'
   api localhost:8000/projects/office/items \
     -d '{"title": "Ответить на вопрос о возврате", "body": "Клиент пишет: ...", "employee": "anna", "start": true}'
   ```

Результат появится на доске в колонке, где ждут человека. Его можно принять (`accept`), вернуть с
комментарием (`rework`) или отменить (`abandon`). Через MCP-сервер то же делают `create_project`,
`create_employee` и `create_item` с параметром `employee`.

## Из чего состоит сотрудник

| Поле | |
|---|---|
| `role` | Файл `prompts/employees/<role>.md`. Есть `support` и `sales`; новая роль — новый файл |
| `instructions` | Что эта команда просит именно от этого сотрудника: тон, правила, исключения |
| `connectors` | Его единственные инструменты, из списка `HARNESS_CONNECTORS` |
| `model` | По умолчанию — модель harness. Модель, выбранная у задачи, важнее. `codex/` не поддерживается |
| `active` | `false`: новые задачи не начинаются, начатые продолжаются |

| Метод | Путь | |
|---|---|---|
| `GET` | `/employees/options` | Какие есть роли и коннекторы |
| `GET`, `POST` | `/projects/{slug}/employees` | Список, создание |
| `PATCH` | `/employees/{id}` | Изменение; действует со следующего запуска агента |

**Память.** Сотрудник читает заметки проекта и свои собственные. Заметки, которые он предлагает,
остаются только у него и, как все предложенные, действуют после одобрения человеком. Чтобы написать
заметку для одного сотрудника, передайте `employee` в `POST /projects/{slug}/notes`.

## Что сотруднику доступно

- У агента нет Bash, файлов и интернета, только инструменты его коннекторов.
- Коннекторы работают в процессе worker'а: токены к агенту не попадают.
- Для какого проекта вызван инструмент, решает harness, а не агент: `knowledge` отдаёт только
  документы своего проекта.
- Инструменты, которые что-то меняют (`effect="write"`), пока не принимаются: сервис не запустится.
  Им нужны подтверждение человеком и защита от повторов после сбоя.

## Свой коннектор

Модуль с функцией `create()`, которая возвращает объект с `name`, `secret_env` и `tools`:

```python
# acme_harness/crm.py  →  HARNESS_CONNECTORS=["knowledge", "acme_harness.crm"]
import os

import httpx

from app.connectors import Tool, ToolError


class Crm:
    name = "crm"
    secret_env = ("HARNESS_CRM_TOKEN",)

    def __init__(self, token: str):
        self.token = token
        self.tools = [
            Tool(
                name="find_deal",
                description="Find a deal by the customer's company name.",
                input_schema={
                    "type": "object",
                    "properties": {"company": {"type": "string"}},
                    "required": ["company"],
                },
                run=self.find_deal,
                effect="read",
            )
        ]

    async def find_deal(self, scope, args) -> str:
        async with httpx.AsyncClient(headers={"authorization": f"Bearer {self.token}"}) as client:
            r = await client.get("https://crm.example.com/deals", params={"q": args["company"]})
        if r.status_code == 404:
            raise ToolError("no such company")  # этот текст увидит агент
        r.raise_for_status()  # от других ошибок агент видит только тип
        return r.text


def create() -> Crm:
    return Crm(os.environ["HARNESS_CRM_TOKEN"])
```

Вызов ограничен 30 секундами, ответ — 20 000 символов.
