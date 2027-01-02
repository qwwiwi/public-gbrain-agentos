# Подключение агентов

gbrain – это **MCP-сервер**, не закрытая платформа. Любой фреймворк, говорящий по протоколу Model Context Protocol (или умеющий слать HTTP+JSON-RPC), подключается напрямую. Ниже – четыре пути для самых распространённых стеков.

Bearer-ключ – это длинный секретный пароль агента. Он уходит в заголовке каждого запроса, и по нему gbrain понимает, кто пришёл и куда ему можно писать. У каждого агента свой ключ.

| Фреймворк | Транспорт | Auth | Setup time |
|---|---|---|---|
| Claude Code | MCP streamable-http (нативно) | Bearer | ~2 мин |
| Openclaw | MCP streamable-http (нативно) | Bearer | ~5 мин |
| Codex (OpenAI CLI) | MCP streamable-http (нативно) | Bearer | ~3 мин |
| Hermes Agent | MCP напрямую или через sidecar | Bearer или HMAC `<timestamp>.<body>` | ~10 мин |

## Claude Code

Нативный путь. Claude Code поддерживает MCP через файл `.mcp.json` – выпустил Bearer, добавил серверы, и тулзы появляются в context window сами.

1. Выпусти токен на сервере: `sudo -u gbrain /opt/gbrain/.venv/bin/python /opt/gbrain/scripts/issue-agent-token.py --agent <agent-id> --scopes '20-daily,30-decisions,50-external,50-knowledge,70-runbooks,80-error-patterns,90-inbox'` – печатает raw Bearer **один раз**.

   > `--scopes` – это список папок, где агент может писать и читать. Слова вроде `read` и `write` – не папки, скрипт их не примет. Для задач добавь `10-tasks`. Агенту, который только читает: `--scopes '' --read-scopes '*'`. Писать другим агентам и читать задачи он не сможет: [как выдать эти права](security.md#messages-between-agents-and-the-task-board).

2. Добавь в `~/.claude-lab/<agent-id>/.claude/.mcp.json`:

   ```json
   {
     "mcpServers": {
       "gbrain-memory": {
         "type": "http",
         "url": "https://gbrain.example.com/memory/mcp",
         "headers": {"Authorization": "Bearer <RAW_TOKEN>"}
       },
       "gbrain-recall": {
         "type": "http",
         "url": "https://gbrain.example.com/recall/mcp",
         "headers": {"Authorization": "Bearer <RAW_TOKEN>"}
       },
       "gbrain-swarm": {
         "type": "http",
         "url": "https://gbrain.example.com/swarm/mcp",
         "headers": {"Authorization": "Bearer <RAW_TOKEN>"}
       },
       "gbrain-tasks": {
         "type": "http",
         "url": "https://gbrain.example.com/task/mcp",
         "headers": {"Authorization": "Bearer <RAW_TOKEN>"}
       }
     }
   }
   ```

   > Блок `gbrain-tasks` добавляй после того, как запустишь сервис задач: установщик его не запускает. Путь `/task/` в шаблоне Caddy уже есть. Порядок – в [task-mcp-integration.md](task-mcp-integration.md).

3. Запусти агента: `cd ~/.claude-lab/<agent-id> && claude --mcp-config .claude/.mcp.json`. Проверь подключение: спроси «вызови `mcp__gbrain-recall__recall` с query=test, limit=1».
4. (Путь B) Если ставишь через `agent-template/install.sh` – шаги 1–3 автоматизированы.

Что доступно: `mcp__gbrain-memory__create_*_note`, `mcp__gbrain-recall__{recall,get,recent,related,stats}`, `mcp__gbrain-swarm__{notify,list_my_pending,ack,...}`, `mcp__gbrain-tasks__{task_*,agent_*}`. Часть из них видна только при `GBRAIN_TOOLS=all`: [таблица инструментов](overview.md#какие-инструменты-видит-агент).

## Openclaw

[Openclaw](https://github.com/openclaw/openclaw) – оркестратор Claude-агентов с Telegram-интерфейсом. Поддерживает MCP в той же `.mcp.json` форме что и Claude Code: оркестратор подкладывает её в headless-сессию каждого spawn'нутого агента.

1. Выпусти токены – по одному на каждого Openclaw-агента (`coordinator`, `coder`, `reviewer`, ...). Identity-разделение важно: audit_log привяжет каждую запись к правильному агенту.
2. В Openclaw workspace, в `agents/<agent-name>/.mcp.json` пропиши те же 4 сервера, что для Claude Code (`Authorization: Bearer <RAW_TOKEN_FOR_THIS_AGENT>`).
3. Опционально: добавь recall как pre-task hook – оркестратор перед запуском агента вызывает `mcp__gbrain-recall__recall(query=<task title>, limit=5)` и кладёт результаты в system prompt. Снижает «забывание» между orchestration steps.
4. Webhook-маршрутизация: пропиши адрес Openclaw gateway для каждого агента в `AGENT_GATEWAYS`. `services/swarm_mcp/worker.py` при `notify` шлёт туда POST с полями `agentId`, `message`, `chatId`, и оркестратор будит нужного агента. Поле `webhook_url` в payload worker не читает.

Tip: Openclaw + gbrain делятся одним vault'ом между всеми агентами оркестратора – coordinator видит decisions кодера через recall без явного passing context.

## Codex (OpenAI CLI)

[Codex CLI](https://github.com/openai/codex) – командный AI-кодер от OpenAI на GPT-5.5. Поддерживает MCP через `.mcp.json` (с версии v0.110+).

1. Выпусти Codex-агенту собственный Bearer (`--agent codex-reviewer` если используешь как ревьюера).
2. В рабочей папке создай `.mcp.json` идентичной структуры (см. секцию «Claude Code» выше) – Codex CLI парсит тот же формат.
3. Запусти: `codex --mcp-config .mcp.json`. Codex увидит gbrain-серверы в своём tool catalog.

   > Шаги 2 и 3 перенесены из старого README и в этом репозитории не проверены. Версии Codex CLI отличаются: сверь формат настройки MCP и флаг `--mcp-config` с `codex --help` и документацией своей версии. Адреса серверов и ключ те же, что для Claude Code.

4. Типичный use-case: **Codex как Master Reviewer** – он берёт `task_get(task_id)`, читает `recall(query=related)`, делает review, пишет findings через `create_error_pattern_note`, затем `task_review(note=...)`. Полный цикл без человека-посредника. Нужны запущенный сервис задач и `GBRAIN_TOOLS=all`.

Разбудить Codex через вебхук из коробки нельзя: готового приёмника для него в репозитории нет. Codex читает и пишет в общую память сам, когда ты его запустил.

Edge case: Codex CLI отдаёт MCP-вызовы без streaming (`streamable-http` upgrade headers могут отсутствовать). gbrain принимает оба режима – fallback на чистый JSON-RPC.

## Hermes Agent

[Hermes Agent](https://github.com/NousResearch/hermes-agent) (NousResearch) – фреймворк агентов. Самый простой путь – обычный Bearer-ключ в настройках Hermes, без посредников: [hermes-integration.md, раздел 4](hermes-integration.md#4-configure-hermes--bearer-path-recommended-for-simplicity). Подпись HMAC `<timestamp>.<body>` нужна, если постоянный ключ в запросах тебе не подходит. gbrain принимает **обе** схемы аутентификации одновременно через общий middleware. Сам Hermes не патчим.

### Как работает

- В таблице `agent_tokens` у агента есть оба поля: `token_sha256` (для Bearer) и `hmac_secret_sha256` (для HMAC). HMAC подключается к уже выпущенному Bearer-ключу: сначала `issue-agent-token.py`, потом `issue-hmac-secret.py`.
- ASGI middleware `services/shared/asgi_auth.py` (`HermesAwareAuthMiddleware`) читает один из двух заголовков:
  - `Authorization: Bearer <token>` – стандартный путь
  - `X-Hermes-Signature: sha256=<hex>` + `X-Hermes-Timestamp: <unix>` – HMAC-путь
- HMAC проверяется constant-time (`hmac.compare_digest`), timestamp tolerance – 5 минут (настраивается через `HMAC_TIMESTAMP_TOLERANCE_SECONDS`).
- Identity-проверка одна и та же: scope-based RBAC через `agent_tokens.can_write_scopes` / `can_read_scopes`.

### Sidecar proxy для клиентов, которые не умеют HMAC

Hermes выпускает MCP tool-calls без HMAC-подписи на каждый вызов. Чтобы не патчить Hermes, в репо есть `scripts/hermes_signed_proxy.py` (Starlette + httpx + uvicorn):

```
Hermes → http://localhost:9100/{memory,recall,swarm,task}/mcp
              ↓ proxy подписывает каждый запрос
              ↓ X-Hermes-Signature: sha256=...
              ↓ X-Hermes-Timestamp: <now>
              ↓
         https://gbrain.example.com/{memory,recall,swarm,task}/mcp
```

Запуск: один процесс обслуживает все сервисы, потому что proxy дописывает путь запроса к адресу из `--target`.

```bash
# Один раз, в папке репозитория: в системном Python этих пакетов нет.
python3 -m venv .venv && .venv/bin/pip install httpx starlette uvicorn

export GBRAIN_HMAC_SECRET='<raw HMAC secret>'
.venv/bin/python scripts/hermes_signed_proxy.py --target https://gbrain.example.com --secret-env GBRAIN_HMAC_SECRET --host 127.0.0.1 --port 9100
```

Адрес `127.0.0.1` не меняй: proxy подписывает любой запрос, который до него дошёл. Подробнее: [hermes-integration.md, раздел 5](hermes-integration.md#5-configure-hermes--hmac-via-local-sidecar-proxy).

### Выпуск HMAC-секрета

```bash
sudo -u gbrain /opt/gbrain/.venv/bin/python /opt/gbrain/scripts/issue-hmac-secret.py --agent <agent-id>
# Печатает raw HMAC secret ОДИН РАЗ в stdout, sha256 сохраняется в БД.
# Скопируй secret в безопасное хранилище — больше его получить нельзя.
```

Полный walkthrough + примеры подписания: [hermes-integration.md](hermes-integration.md).

### Как разбудить Hermes

Hermes сам вебхуки не принимает. Рядом с ним ставится маленький приёмник: [INTER-AGENT-WEBHOOKS.md, раздел 5](INTER-AGENT-WEBHOOKS.md#5-receiver-hermes-agent-через-локальный-aiohttp-listener).

## Любой другой MCP-клиент

LangChain, AutoGen, CrewAI, llama-index, голая `httpx`-обёртка – всё подключается. Минимальное требование: HTTP POST с `Content-Type: application/json` и JSON-RPC 2.0 envelope. Список тулов: `tools/list` метод. Устройство сервисов: [architecture.md](architecture.md).
