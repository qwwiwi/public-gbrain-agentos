# Inter-agent webhooks — full reference

Когда агент A автономно будит агента B с задачей, между ними должен быть машинный канал. У gbrain это **webhook поверх `swarm_mcp`**. Этот документ — полная reference на обе стороны: как отправлять (`swarm.notify` + worker) и как принимать (listener на стороне агента-получателя).

Самое короткое объяснение с картинкой – в [README](../README.md#как-агент-будит-другого). Здесь – глубже: code, env, debugging.

---

## Коротко: зачем и как подключить

**Зачем это.** Если ты гоняешь 2+ агентов и хочешь чтобы они работали как команда, а не как набор изолированных терминалов – нужен механизм когда агент A автономно будит агента B с задачей. Иначе каждый trigger требует человека-посредника, и тебе придётся самому пересылать «координатор сказал, кодер сделай вот это» – это убивает смысл многоагентной системы.

**gbrain делает это через webhook-доставку поверх swarm_mcp.** Один MCP-вызов – и доставка происходит автоматически без участия человека: worker раз в 5 секунд проверяет очередь и отправляет готовое. Принцип agent-native: API между агентами, не GUI.

### Схема

```
Агент A (любой runtime)
    │
    │ mcp__gbrain-swarm__notify(to_agent="B", payload={...})
    ▼
swarm_mcp server (VPS)
    │
    │ enqueue в outbox (state machine: pending → acked|failed)
    ▼
swarm_mcp worker (VPS)
    │
    │ читает AGENT_GATEWAYS["B"] → POST на этот адрес
    │ + Authorization: Bearer ИЛИ X-Hermes-Signature + X-Hermes-Timestamp
    │ + JSON body с payload
    ▼
Webhook listener агента B (его runtime)
    │
    │ verify auth → парсит payload → инжектит в активную сессию
    ▼
Сессия агента B получает trigger
    │
    │ читает task из gbrain → выполняет → mcp__gbrain-swarm__ack(task_id)
    ▼
outbox запись помечена acked, цикл закрыт
```

Статус `acked` worker ставит сам, как только listener ответил 2xx. Он значит «доставлено», а не «сделано». Вызов `ack` из агента нужен, если он забрал сообщение сам, через `list_my_pending`.

### Два готовых receiver-pattern

**1. Claude Code через jarvis-channel plugin** – для агентов которые живут в `claude` CLI сессии.

Plugin [`qwwiwi/dashi-plugin-claude-code`](https://github.com/qwwiwi/dashi-plugin-claude-code) поднимает HTTP listener (typically `:8089`), принимает webhook от swarm worker, инжектит payload как сообщение прямо в активную Claude Code сессию. Та обрабатывает как обычный пользовательский ввод, видит tools, отвечает. Deploy: один `npm install` + systemd unit (Linux) или launchd plist (macOS). Reverse SSH tunnel если listener за NAT.

**2. Hermes Agent через локальный aiohttp listener** – для агентов на [Hermes Agent](https://github.com/NousResearch/hermes-agent) фреймворке.

Hermes – это Telegram polling-bot, у него нет native webhook endpoint. Pattern: отдельный Python aiohttp/FastAPI listener стоит рядом с Hermes daemon (typically `127.0.0.1:8091`), принимает POST `/webhook`, верифицирует Bearer или HMAC, пишет payload в `~/.hermes/inbox/{timestamp}.json`. Hermes daemon забирает inbox через свой message handler. launchd plist обеспечивает KeepAlive после reboot. Шаблон listener: [`agent-template/scripts/webhook_listener.py`](../agent-template/scripts/webhook_listener.py).

**Кастомный runtime?** Любой HTTP-listener поверх любого фреймворка подойдёт. Требования: POST `/webhook`, verify Bearer/HMAC, inject в твою runtime сессию. См. [раздел 6](#6-receiver-кастомный-runtime).

### Setup нового агента – 3 шага

1. **Deploy listener** для своего runtime (jarvis-channel ИЛИ Hermes ИЛИ кастом). Listener держит порт на localhost, верифицирует Bearer/HMAC, инжектит payload в сессию.
2. **Зарегистрируй URL** в swarm worker на VPS – drop-in env `AGENT_GATEWAYS` в `/etc/systemd/system/gbrain-swarm-worker.service.d/webhook.conf`:
   ```
   AGENT_GATEWAYS={"alice":"http://127.0.0.1:8089/webhook","bob":"http://127.0.0.1:8091/webhook"}
   ```
   Опционально `AGENT_GATEWAY_AUTH` для per-agent secrets (см. §7 в [hermes-integration.md](hermes-integration.md)). Затем `sudo systemctl restart gbrain-swarm-worker`. Чтобы строка попала в службу, положи её под `[Service]` как `Environment=...`: полный пример в [разделе 3](#3-worker-setup--agent_gateways-env).
3. **Smoke test**:
   ```python
   mcp__gbrain-swarm__notify(to_agent="alice", payload={"type":"ping","from":"tester"})
   mcp__gbrain-swarm__get_delivery(task_id="<returned>")  # ожидаем status=acked
   ```

`get_delivery` виден только при `GBRAIN_TOOLS=all`: [таблица инструментов](overview.md#какие-инструменты-видит-агент).

---

## 1. Полный flow

```
Агент A (любой runtime: Claude Code, Hermes, кастом)
    │
    │ MCP-вызов: notify(to_agent="B", payload={"type":"task_assigned",...})
    ▼
swarm_mcp (FastAPI/FastMCP на VPS, :8766)
    │
    │ INSERT в delivery_outbox
    │ status=pending, attempts=0
    │ task_id="A::B::<hex>"
    ▼
swarm_mcp worker (отдельный systemd unit, тот же VPS)
    │
    │ poll'ит outbox каждые 5s
    │ берёт next pending → читает AGENT_GATEWAYS["B"] env
    ▼
HTTP POST {AGENT_GATEWAYS["B"]}  (адрес целиком, вместе с /webhook)
    │
    │ Headers:
    │   Content-Type: application/json
    │   Authorization: Bearer <token>           (если AGENT_GATEWAY_AUTH=bearer:env:...)
    │   X-Hermes-Signature: sha256=<hex>        (если AGENT_GATEWAY_AUTH=hmac:env:...)
    │   X-Hermes-Timestamp: <unix>
    │ Body: JSON {agentId, message, chatId}; task_id, отправитель и payload – внутри текста message
    ▼
Webhook listener на стороне агента B
    │
    │ verify auth (Bearer hash compare ИЛИ HMAC compare_digest)
    │ парсит body
    │ инжектит payload в runtime агента B
    ▼
Сессия агента B получает trigger как новое сообщение
    │
    │ обработка → ack: notify back ИЛИ task_review() ИЛИ swarm.ack(task_id)
    ▼
worker помечает outbox: status=acked, цикл закрыт
```

**Retry policy.** Worker делает до `max_attempts=5` попыток с exponential backoff (10s, 20s, 40s, 80s между попытками; потолок 300s). У `escalate` попыток 10. Ответ 4xx, кроме 429, – сразу `status=failed`, без повторов. Если адреса агента нет в `AGENT_GATEWAYS`, попытки тоже расходуются. После 5 failures — `status=failed`. Manual replay через ручное `notify` с тем же payload (idempotent по task_id если передан).

**Failure alerting (важно — иначе провалы тихие).** По умолчанию `status=failed` виден только в БД и логах — доставка может молча встать, и ты узнаешь об этом, только когда что-то важное не сработает. Опасный режим: один раз gateway-конфиг разъехался и **11 доставок умерли незаметно за ~2 часа**. Лечится опциональным алертом. **В этом репозитории его пока нет**: `worker.py` не читает `ALERT_BOT_TOKEN` и `ALERT_CHAT_ID`. Ниже – описание схемы, если захочешь добавить сам: при каждом permanent-fail (4xx ИЛИ исчерпаны попытки) worker шлёт короткое Telegram-сообщение оператору. Конфиг — `ALERT_BOT_TOKEN` (отдельный бот, например мониторинговый) + `ALERT_CHAT_ID`. Реализация best-effort: алерты собираются внутри транзакции и шлются **после commit** (нет ложных алертов на rollback), параллельно с коротким таймаутом (не блокирует polling), с `html.escape` на тексте ошибки (тело gateway-ответа с `<` иначе ломает Telegram parse, и алерт теряется ровно там, где он нужен). Сбой самого алерта никогда не валит worker-цикл.

---

## 2. Sender side — как агент A отправляет

### MCP-вызов

```python
result = mcp__gbrain-swarm__notify(
    to_agent="bob",  # canonical agent id, без префиксов sa-/agent-
    payload={
        "type": "task_assigned",   # или ping, content_request, escalation, etc
        "task_id": 42,
        "title": "Напиши пост про X",
        "from_agent": "alice",
        "priority": "high",
    },
    max_attempts=5,  # default
    task_id=None,    # auto-generated если не передан; свой – до 128 знаков
)
# returns: {"task_id": "alice::bob::abc123", "status": "pending"}
```

### Что worker делает дальше

Сразу после `notify` — запись в `delivery_outbox` со `status=pending`. В течение ~5s worker подбирает её, читает `AGENT_GATEWAYS` env, делает POST. Если POST вернул 2xx — `status=acked`. Если 4xx (кроме 429) — сразу `status=failed`. Если 5xx, 429 или timeout (10s) — `attempts++`, ставит `next_retry_at`, попадёт в следующий цикл.

### Debugging доставки

```python
delivery = mcp__gbrain-swarm__get_delivery(task_id="alice::bob::abc123")
# returns:
# {
#   "task_id": "...",
#   "from_agent": "alice",
#   "to_agent": "bob",
#   "status": "pending" | "acked" | "failed",
#   "attempts": 3,
#   "max_attempts": 5,
#   "payload": {...},
#   "created_at": "...",
#   "updated_at": "...",
#   "next_retry_at": "...",
# }
```

Текст ошибки `get_delivery` не возвращает: в базе он не хранится, смотри `last_error` в логах worker'а (`journalctl -u gbrain-swarm-worker`). Тело ответа listener'а туда не пишется, только код: в ответе могут оказаться ключи. Чужую доставку `get_delivery` не покажет (вернёт `null`), нужно право `swarm-all`: [security.md](security.md#messages-between-agents-and-the-task-board). `status=failed` = либо listener мёртв, либо AGENT_GATEWAYS не указывает на правильный URL, либо auth не сходится. См. секцию «Debugging» ниже.

---

## 3. Worker setup — AGENT_GATEWAYS env

Worker — это systemd unit `gbrain-swarm-worker.service` на VPS (или эквивалент). Конфиг через drop-in:

```bash
sudo install -d /etc/systemd/system/gbrain-swarm-worker.service.d
sudoedit /etc/systemd/system/gbrain-swarm-worker.service.d/webhook.conf
```

Содержимое:

```ini
[Service]
Environment="AGENT_GATEWAYS={\"alice\":\"http://127.0.0.1:8089/webhook\",\"bob\":\"http://127.0.0.1:8091/webhook\",\"carol\":\"http://carol.example.internal:8089/webhook\"}"
Environment="AGENT_GATEWAY_AUTH={\"alice\":\"bearer:env:ALICE_WEBHOOK_TOKEN\",\"bob\":\"hmac:env:BOB_WEBHOOK_HMAC\",\"carol\":\"none\"}"
Environment="ALICE_WEBHOOK_TOKEN=<raw_token>"
Environment="BOB_WEBHOOK_HMAC=<raw_hmac_secret>"
Environment="GBRAIN_HMAC_OUTBOUND_ENABLED=1"
```

Затем:

```bash
sudo systemctl daemon-reload
sudo systemctl restart gbrain-swarm-worker
journalctl -u gbrain-swarm-worker -f  # tail для verify
```

### AGENT_GATEWAY_AUTH формат

| Mode | Пример | Поведение |
|---|---|---|
| `bearer:env:VAR_NAME` | `bearer:env:ALICE_WEBHOOK_TOKEN` | Worker берёт raw token из env, шлёт `Authorization: Bearer <raw>` |
| `hmac:env:VAR_NAME` | `hmac:env:BOB_WEBHOOK_HMAC` | Worker берёт raw secret из env, подписывает `<timestamp>.<body>` через HMAC-SHA256, шлёт `X-Hermes-Signature` + `X-Hermes-Timestamp` |
| `none` | `none` | Без auth headers. **Только** для localhost-only listeners с firewall'ом, где исключён сторонний доступ. |

Глобальный kill-switch для HMAC: `GBRAIN_HMAC_OUTBOUND_ENABLED=0` отключает HMAC-подписание всех outbound webhook (Bearer продолжает работать). Используй для аварийного rollback.

---

## 4. Receiver: Claude Code через jarvis-channel plugin

[`qwwiwi/dashi-plugin-claude-code`](https://github.com/qwwiwi/dashi-plugin-claude-code) — готовый plugin, который превращает Claude Code сессию в webhook receiver. Содержит:

- HTTP listener на configurable порту (default `:8089`)
- Bearer auth через `WEBHOOK_TOKEN` env
- Inject mechanism: пишет payload через [Claude Code CLI](https://docs.claude.com/en/docs/claude-code) plugin protocol → user-facing message в активной сессии
- Telegram bot для outbound: каждый агент имеет свой бот через `BotFather`, ответы идут в Telegram чат принцу
- systemd unit (Linux) + launchd plist (macOS) шаблоны

**Setup (TL;DR):**

```bash
git clone https://github.com/qwwiwi/dashi-plugin-claude-code.git plugin
cd plugin && npm install
# Backup current workspace .mcp.json + settings.json
# Edit channel.env: bot token, webhook port, workspace path
sudo cp examples/channel-forge.service /etc/systemd/system/  # пример, переименуй под agent-id
sudo systemctl daemon-reload && sudo systemctl enable --now channel-<agent>
```

Полный мануал: [docs/02-where-to-place-plugin.md](https://github.com/qwwiwi/dashi-plugin-claude-code/blob/main/docs/02-where-to-place-plugin.md) и [docs/03-installation.md](https://github.com/qwwiwi/dashi-plugin-claude-code/blob/main/docs/03-installation.md) в plugin репо.

---

## 5. Receiver: Hermes Agent через локальный aiohttp listener

[Hermes Agent](https://github.com/NousResearch/hermes-agent) (NousResearch) запускается как `python -m hermes_cli.main gateway run` и long-poll'ит Telegram API. У него **нет native HTTP endpoint** на inbound webhook. Pattern — отдельный sidecar listener рядом с Hermes daemon.

Hermes – это Telegram polling-bot, у него **нет native webhook endpoint**. Чтобы другие агенты могли триггерить Hermes через `mcp__gbrain-swarm__notify(to_agent="<hermes-agent-id>", ...)`, рядом с Hermes daemon ставится отдельный Python aiohttp listener:

```
swarm worker (VPS)                         Hermes host (Mac mini / Linux)
    │                                              │
    │  POST http://<host>:8091/webhook             │
    │  Authorization: Bearer <token>               │
    │  body: {"type":"task_assigned",...}          │
    ├─────────────reverse SSH tunnel──────────────►│
    │  -R 8091:127.0.0.1:8091                      │
    │                                              ▼
    │                                       webhook_listener.py
    │                                       (aiohttp, :8091)
    │                                              │
    │                                              │ verify Bearer / HMAC
    │                                              │ write ~/.hermes/inbox/{ts}.json
    │                                              ▼
    │                                       Hermes daemon
    │                                       читает inbox/ → trigger
```

Шаблон listener'а: [`agent-template/scripts/webhook_listener.py`](../agent-template/scripts/webhook_listener.py) – минимальный aiohttp на ~80 строк с Bearer/HMAC verify и inbox dispatch. Запускается через launchd (macOS) или systemd (Linux), `KeepAlive=true` для рестарта после reboot.

После запуска listener'а – зарегистрируй URL в swarm worker `AGENT_GATEWAYS` (см. [раздел 3](#3-worker-setup--agent_gateways-env)) и сделай smoke `notify` для проверки.

### Reference implementation

См. [`agent-template/scripts/webhook_listener.py`](../agent-template/scripts/webhook_listener.py) — минимальный aiohttp listener (~80 строк) который:

1. Слушает `POST /webhook` на `127.0.0.1:8091` (configurable через `WEBHOOK_PORT` env)
2. Верифицирует Bearer (токен из файла, путь в `WEBHOOK_BEARER_FILE`) ИЛИ HMAC (секрет из файла, путь в `WEBHOOK_HMAC_SECRET_FILE`) — в зависимости от того что задано
3. Парсит JSON body, добавляет `received_at` timestamp; `task_id` попадает в имя файла, поэтому принимаются только 1–128 символов из `A-Z a-z 0-9 _ . : -`, на остальное ответ `400` с этим же правилом
4. Пишет в `~/.hermes/inbox/{timestamp}_{from_agent}_{task_id}.json` (папку меняет `INBOX_DIR`)
5. Возвращает `200 OK` (idempotent — повторный POST с тем же task_id безопасен)

Hermes daemon забирает inbox через свой native message handler (или через cron-pickup-script, в зависимости от твоей версии). Если у тебя кастомная версия Hermes — настрой свой pickup в зависимости от того как у тебя интегрируется внешний message source.

### Setup на macOS (launchd)

```bash
# 1. Сохрани token (chmod 600):
mkdir -p ~/.secrets
echo "<raw_webhook_token>" > ~/.secrets/atlas-webhook.token
chmod 600 ~/.secrets/atlas-webhook.token

# Listener'у нужен aiohttp, в системном python3 его нет:
python3 -m venv ~/hermes-agents/atlas/.venv
~/hermes-agents/atlas/.venv/bin/pip install aiohttp

# 2. launchd plist:
cat > ~/Library/LaunchAgents/ai.gbrain.hermes-webhook.plist <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key><string>ai.gbrain.hermes-webhook</string>
    <key>ProgramArguments</key>
    <array>
        <string>/Users/YOU/hermes-agents/atlas/.venv/bin/python</string>
        <string>/Users/YOU/hermes-agents/atlas/scripts/webhook_listener.py</string>
    </array>
    <key>EnvironmentVariables</key>
    <dict>
        <key>WEBHOOK_PORT</key><string>8091</string>
        <key>WEBHOOK_BEARER_FILE</key><string>/Users/YOU/.secrets/atlas-webhook.token</string>
        <key>INBOX_DIR</key><string>/Users/YOU/.hermes/inbox</string>
    </dict>
    <key>KeepAlive</key><true/>
    <key>RunAtLoad</key><true/>
    <key>StandardOutPath</key><string>/Users/YOU/.hermes/logs/webhook-listener.log</string>
    <key>StandardErrorPath</key><string>/Users/YOU/.hermes/logs/webhook-listener.err</string>
</dict>
</plist>
PLIST

launchctl load ~/Library/LaunchAgents/ai.gbrain.hermes-webhook.plist
# Verify:
curl -X POST http://127.0.0.1:8091/webhook \
    -H "Authorization: Bearer $(cat ~/.secrets/atlas-webhook.token)" \
    -H "Content-Type: application/json" \
    -d '{"type":"ping","from_agent":"smoke"}'
# Expect: 200 OK, ls ~/.hermes/inbox/ показывает новый JSON
```

### Setup на Linux (systemd)

```ini
# Сначала, от пользователя hermes: listener'у нужен aiohttp, в системном python3 его нет
#   python3 -m venv /home/hermes/hermes-agents/atlas/.venv
#   /home/hermes/hermes-agents/atlas/.venv/bin/pip install aiohttp
# /etc/systemd/system/hermes-webhook.service
[Unit]
Description=Hermes inbound webhook listener
After=network-online.target
Requires=network-online.target

[Service]
Type=simple
User=hermes
WorkingDirectory=/home/hermes/hermes-agents/atlas
ExecStart=/home/hermes/hermes-agents/atlas/.venv/bin/python /home/hermes/hermes-agents/atlas/scripts/webhook_listener.py
EnvironmentFile=/etc/hermes/webhook.env
Restart=on-failure
RestartSec=10

[Install]
WantedBy=multi-user.target
```

`/etc/hermes/webhook.env` (chmod 600 root:hermes):

```
WEBHOOK_PORT=8091
WEBHOOK_BEARER_FILE=/etc/hermes/webhook.token
INBOX_DIR=/home/hermes/.hermes/inbox
```

### Reverse SSH tunnel (если worker НЕ может достучаться напрямую)

Если worker живёт на VPS, а listener на ноутбуке/Mac mini за NAT — туннель в обратную сторону:

```bash
# autossh keeps the tunnel up:
autossh -M 0 -f -N -o "ServerAliveInterval 60" -o "ServerAliveCountMax 3" \
    -R 127.0.0.1:8091:127.0.0.1:8091 \
    user@gbrain.example.com
```

После туннеля worker может ходить на `http://127.0.0.1:8091/webhook` на VPS, который форвардится через SSH на твой Mac mini. В `AGENT_GATEWAYS` укажи `"alice":"http://127.0.0.1:8091/webhook"` — это URL с точки зрения worker'а на VPS.

**Альтернатива: Tailscale.** Если у тебя Tailscale, listener bind на Tailscale IP (`100.x.x.x:8091`), worker ходит через Tailscale ACL. Не нужен SSH tunnel.

---

## 6. Receiver: кастомный runtime

Любой HTTP-listener подойдёт. Требования:

- `POST /webhook` принимает JSON body
- Verify Bearer (sha256 в `agent_tokens` ИЛИ HMAC если используешь HMAC-mode)
- Inject payload в свою runtime сессию (специфично для твоего фреймворка)
- Вернуть `200 OK` после успешной inject (или `4xx`/`5xx` для retry от worker'а)

Reference: [`agent-template/scripts/webhook_listener.py`](../agent-template/scripts/webhook_listener.py) — copy и адаптируй inject шаг под свой runtime.

---

## 7. Security

### Auth — обязателен

Никаких `none` mode listeners в публичный интернет. Допустимо только для:

- Bind на `127.0.0.1` + worker на той же машине (worker делает loopback POST)
- Bind на Tailscale IP + worker в той же Tailscale tailnet (ACL изолирует доступ)

Для всех остальных случаев — Bearer или HMAC mandatory.

### Listener не выставляй наружу

**Listener bind на 127.0.0.1**, не `0.0.0.0`. Если worker на VPS, а listener на ноутбуке – используй reverse SSH tunnel (`autossh -R 8091:127.0.0.1:8091`) или Tailscale. Не выставляй listener в публичный интернет: webhook без auth, открытый всем, = открытый RCE.

### Bot isolation hard rule

Если у твоих агентов есть Telegram-боты — каждый агент использует **ТОЛЬКО** свой бот. Worker НЕ должен иметь возможность отправлять Telegram сообщения через чужие bot tokens как обходной путь. Это правило защищает от:

- Spoofing (агент A пишет от имени агента B)
- Token leakage (компрометация одного агента не даёт доступа к другим)
- Audit confusion (нельзя восстановить кто реально отправил)

В webhook flow alternative — escape через Telegram Bot API на чужой бот **запрещён**. Если webhook не доходит — фикси webhook, не обходи.

### Payload содержит секреты?

Нет. Payload — это координационный trigger («у тебя задача N»), не данные. Если нужны secrets (API ключи, токены) — они лежат в файлах с `chmod 600` на стороне receiver'а, payload только указывает path или env var name.

Если ты НЕНАМЕРЕННО положил secret в payload (например, API ключ внешнего сервиса для немедленного использования) — он попадёт в `delivery_outbox.payload` JSONB column в БД и в worker logs. Это не secure path. Перенеси secret в side-channel (env, файл, vault).

### Output filter

Логирование payload — через redact pattern:

```python
import re
TOXIC = re.compile(r'(Bearer\s+\S+|sk-[A-Za-z0-9_-]+|hmac_[A-Za-z0-9]+|password=\S+)', re.IGNORECASE)
def safe_log(payload_str: str) -> str:
    return TOXIC.sub('<REDACTED>', payload_str)
```

Применяй в listener'е перед `logger.info(...)` и в worker'е перед `journalctl`. Без этого Bearer токены попадут в logs → потенциальный leak через log shipping.

### Replay protection

HMAC pattern бьёт по `<timestamp>.<body>`. Server проверяет `abs(now - ts) < HMAC_TIMESTAMP_TOLERANCE_SECONDS` (default 300s). Внутри окна — replay возможен (нет server-side nonce cache by design). Для write-heavy endpoints — ужесточи tolerance до 60s.

Bearer pattern не имеет replay protection. Если боишься replay — поверх Bearer прикрути TLS (Caddy/nginx с HTTPS) и rate-limiting.

---

## 8. Debugging

### Быстрая проверка

```python
# Куда делась доставка?
mcp__gbrain-swarm__get_delivery(task_id="<id>")
# → status: pending|acked|failed, attempts, next_retry_at (текст ошибки – в логах worker'а)

# Worker логи на VPS:
journalctl -u gbrain-swarm-worker --since "10 min ago" | grep <agent-name>

# Retries: 5 attempts с exponential backoff, потом status=failed (нужен ручной replay).
```

### Доставка зависла в pending

```python
# Проверь delivery status
delivery = mcp__gbrain-swarm__get_delivery(task_id="...")
print(delivery)  # status, attempts
```

Если `status=pending, attempts=0` дольше 30s → worker не подбирает (либо worker умер, либо outbox lock). Проверь worker:

```bash
ssh root@<vps> 'systemctl status gbrain-swarm-worker --no-pager | head -10'
ssh root@<vps> 'journalctl -u gbrain-swarm-worker --since "5 min ago" --no-pager | tail -30'
```

### Доставка failed с `last_error`

| `last_error` начинается с... | Причина | Фикс |
|---|---|---|
| `http_error: ConnectError` | Listener мёртв | `ssh <listener-host> 'curl http://127.0.0.1:<port>/webhook'` — проверь что listener бинд. Если за SSH tunnel — `ps aux \| grep autossh` |
| `http_404` | Path ≠ `/webhook` | Проверь `AGENT_GATEWAYS` URL — listener может слушать `/inbox` или другой path |
| `http_401` | Auth mismatch | Сверь Bearer/HMAC secret между worker env (`AGENT_GATEWAY_AUTH` value) и listener env. После rotate'а одного — rotate второго. Частая причина при флоте: worker шлёт ОДИН общий токен, а у каждого listener-плагина свой — нужна per-agent token-map (worker берёт токен по `to_agent`, fallback на общий) |
| `http_404` + listener жив | Listener привязан к своему `agent_id` и отвергает чужой | Многие плагины-receiver'ы принимают только СВОЙ настроенный `agent_id` в теле POST (или поле вообще опущено), а чужое значение возвращают 404. Worker должен либо опускать `agentId`, либо слать значение, которое listener ждёт. Делай это per-agent — у legacy-listener'ов (напр. Hermes) поведение обратное: они матчат на реальное имя агента |
| `timeout` (10s) | Listener inject шаг слишком долгий | Listener должен возвращать 200 БЫСТРО (≤2s), inject делать async в background. Иначе worker считает доставку failed |
| `http_502` | reverse SSH tunnel оборван | autossh должен пересоздать, но проверь `ServerAliveInterval`. Если NAT режет — поставь Tailscale |
| `wrong address ... in AGENT_GATEWAYS` | Адрес записан с ошибкой: нет `http://`, не тот порт, лишний знак | Исправь строку агента в `AGENT_GATEWAYS` и перезапусти worker. Остальные агенты продолжают получать сообщения |
| `http_error: ConnectError: ... Name or service not known` | AGENT_GATEWAYS URL содержит hostname который VPS не резолвит | Используй IP или Tailscale hostname |

### Listener получает POST но inject не работает

Логи listener'а — первый шаг:

```bash
# macOS launchd:
tail -100 ~/.hermes/logs/webhook-listener.log
tail -100 ~/.hermes/logs/webhook-listener.err

# Linux systemd:
journalctl -u hermes-webhook -f
```

Если в logs: «verify failed» — auth mismatch (см. таблицу выше). Если «inject failed: <runtime error>» — баг в твоей inject-логике, специфично для runtime.

### Сессия агента не реагирует на инжект

Зависит от runtime:

- **Claude Code через jarvis-channel:** проверь что Claude session жива (tmux pane активен, нет «Waiting for prompt»). Если зависла — рестарт unit (`systemctl restart channel-<agent>`)
- **Hermes:** проверь что `~/.hermes/inbox/` пополняется новыми JSON. Если да — Hermes daemon не подхватывает, проверь его inbox handler (cron-pickup, native polling, etc)
- **Custom runtime:** specific to your inject mechanism

---

## 9. Идемпотентность и replay

`swarm.notify` без `task_id` каждый раз создаёт новую запись. Если передать свой `task_id`, повтор того же сообщения (тот же отправитель, получатель и payload) ничего не добавит и вернёт тот же id. Другое сообщение с уже занятым `task_id` не отправится: придёт ошибка с объяснением, выбери новый id.

Для ручного replay failed delivery:

```python
# Опция 1: новый notify с тем же payload (новый task_id)
new = mcp__gbrain-swarm__notify(to_agent=delivery.to_agent, payload=delivery.payload)

# Опция 2: вручную через psql (для админа)
# UPDATE delivery_outbox SET status='pending', attempts=0, next_retry_at=NOW()
# WHERE task_id='<id>' AND status='failed';
```

Listener должен быть idempotent — если worker делает retry после failed timeout, тот же payload может прийти повторно. Inject должен detect duplicates по `task_id` если это критично для runtime.

**Idempotency-header.** Чтобы receiver мог дедупить, не парся payload, worker может слать стабильный ключ в заголовке (напр. `X-Delivery-Id: <outbox row id>`). Классический race: listener успел inject и вернуть 200, но worker не дочитал ответ до своего таймаута и сделал retry → тот же payload инжектится дважды. Receiver, который помнит последние N `X-Delivery-Id`, отбрасывает дубль. Worker-сторона ключа дешёвая (заголовок), receiver-сторона дедупа — отдельная фича на стороне плагина.

---

## 10. Cross-references

- Корневой README, раздел: [«Как агент будит другого»](../README.md#как-агент-будит-другого)
- jarvis-channel plugin (Claude Code receiver): [`qwwiwi/dashi-plugin-claude-code`](https://github.com/qwwiwi/dashi-plugin-claude-code)
- Hermes outgoing HMAC + sidecar proxy: [`docs/hermes-integration.md`](hermes-integration.md)
- Worker AGENT_GATEWAYS spec: [`docs/hermes-integration.md` §7](hermes-integration.md#7-outbound-hmac-swarm-worker)
- Reference listener: [`agent-template/scripts/webhook_listener.py`](../agent-template/scripts/webhook_listener.py)
- Architecture overview: [`docs/architecture.md`](architecture.md)
- Security model: [`docs/security.md`](security.md)
- Troubleshooting общий: [`docs/troubleshooting.md`](troubleshooting.md)
