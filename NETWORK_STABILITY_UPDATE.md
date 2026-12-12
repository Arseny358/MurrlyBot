# MurrlyBot — Network Stability Update (webhook)

## Что меняется

В Bothost production запуск остаётся **`python start.py`**. Он больше не
использует постоянный `getUpdates`: Telegram отправляет обновления на
`POST /telegram-webhook` через HTTPS.

* Webhook принимает только запросы с секретным заголовком Telegram.
  Секрет вычисляется из уже установленного `BOT_TOKEN`, отдельно хранить
  его не нужно.
* Если Telegram Bot API временно недоступен при `setWebhook`,
  сервер Mini App остаётся поднятым; регистрация повторяется через 30 сек.
* `drop_pending_updates=False` — очередь обновлений не очищается.
* `max_connections=1` — последовательная обработка входящих updates.
* Существующие фоновые процессы раздач, браков, бэкапов, биржи сохранены.
* У удалённых групп сохраняется статистика, но раздачи туда больше не идут.
  Повторное добавление бота/его активность включает группу обратно.
* Ошибка `message is not modified` больше не засоряет логи раздач.

## Переменные окружения Bothost

Обязательные, уже используемые проектом:

```text
BOT_TOKEN=...
DATA_DIR=/app/data
```

Желательно явно задать публичный HTTPS-домен приложения:

```text
WEBHOOK_PUBLIC_URL=https://ВАШ-АКТУАЛЬНЫЙ-ДОМЕН.bothost.tech
```

Это **домен без слеша на конце и без пути**. Если переменная не задана,
используется ранее настроенный домен
`https://bot-1793029284-8604-nerstaphillka.bothost.tech`.
При смене домена обязательно обновить переменную.

Безопасность: никогда не публикуйте BOT_TOKEN; не передавайте его в URL
для проверки через сторонние сайты. Запросы к `/telegram-webhook` без
секретного заголовка получают HTTP 403.

## Обновление

1. Убедиться, что Bothost использует entrypoint `start.py` и порт 8000.
2. Обновить GitHub и запустить **Deploy/Rebuild** на Bothost
   (если автодеплой отключён — сделать вручную).
3. В логах искать `Telegram webhook registered: https://.../telegram-webhook`.
   Если API Telegram недоступен, будет `Telegram webhook registration failed`
   с повтором через 30 сек; Mini App при этом может работать.
4. Открыть `https://ВАШ-ДОМЕН/health` — должен вернуть `ok: true`.
5. Написать `/start` и `ферма` боту после успешной регистрации.

**Не запускать `main.py` параллельно с `start.py`**, поскольку
`main.py` отдельно запускает polling и конфликтует с webhook.

## Проверки

```bash
python -m compileall -q main.py start.py honey.py miniapp_server.py
python -m unittest discover -s tests -v
```

Тесты используют временную SQLite, не рабочую БД.

## Данные

Старая база `/app/data/murrlybot.sqlite3` не удаляется. В таблицу
`chats` лишь добавляется поле `is_active INTEGER NOT NULL DEFAULT 1`.
Остальные данные и балансы сохраняются.

## Если Bot API по-прежнему недоступен

Webhook устраняет постоянные исходящие вызовы `getUpdates`, но не может
устранить сетевые ошибки исходящих `sendMessage`/`setWebhook`. Если
регистрация остаётся недоступной часами, проверьте маршрутизацию API
из Bothost и актуальность HTTPS-домена.
