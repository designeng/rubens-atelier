# Виртуальные сотрудники

Сотрудник — это агент с ролью, который выполняет задачи проекта без репозитория: готовит ответы
клиентам, разбирает обращения, собирает коммерческие предложения. Сейчас сотрудники работают
только внутри команды. Есть два способа дать им работу:

- **задача** на доске: сотрудник готовит результат, коллега его принимает или возвращает;
- **чат в Telegram**: коллега пишет сотруднику и там же получает ответ.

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

## Чат в Telegram

1. Создайте бота у @BotFather и задайте `HARNESS_TELEGRAM_TOKEN`. Подойдёт бот, который уже шлёт
   уведомления, если у него не настроен webhook.
2. Запустите процесс чата: `make chat` или `docker compose --profile chat up -d`. Ему нужны те же
   переменные, что worker'у, включая ключ модели и настройки коннекторов. Публичный адрес не нужен:
   бот сам забирает сообщения.
3. Создайте приглашение и отправьте ссылку коллеге лично:

   ```bash
   api -X POST localhost:8000/employees/<id>/invites
   # {"command": "/start ...", "url": "https://t.me/<бот>?start=...", "expires_at": "..."}
   ```

Приглашение одноразовое и действует сутки: внутрь попадает тот, кто первым его откроет. Остальным
бот не отвечает, в группах тоже. Один чат связан с одним сотрудником; приглашение к другому
переключает чат на него.

- Сообщения, написанные во время работы над ответом, сотрудник прочитает следующим ходом.
- `/new` начинает новую тему: прежнюю переписку сотрудник больше не учитывает.
- Понимает бот только текст: файлы, фото и голосовые он пока не читает.
- Чат не ждёт в очереди за story: у него свой предел, `HARNESS_CHAT_MAX_AGENTS`. Пауза планировщика
  и лимиты подписки действуют и на него: тогда бот просит написать позже.
- Стоимость ответов входит в расходы проекта. Когда бюджет проекта исчерпан, бот сообщает об этом.
- Переписка хранится в Postgres, пока её не удалят вручную.

| Метод | Путь | |
|---|---|---|
| `POST` | `/employees/{id}/invites` | Приглашение в чат |
| `GET` | `/projects/{slug}/conversations` | Диалоги проекта |
| `GET` | `/conversations/{id}/messages` | Переписка |
| `POST` | `/conversations/{id}/close` | Закрыть доступ; вернуться можно только по новому приглашению |

Процесс чата должен быть один, второй ждёт, пока первый остановится. В Helm-чарт он пока не входит.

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
