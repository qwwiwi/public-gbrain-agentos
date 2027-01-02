# Подробный обзор gbrain

Сюда переехали длинные части README. Коротко о проекте – на [главной странице](../README.md).

- [Что такое «общий мозг»](#что-такое-общий-мозг)
- [Главное правило](#главное-правило-gbrain--единственный-канал-координации-роя)
- [Что умеет gbrain](#что-умеет-gbrain)
- [Какие инструменты видит агент](#какие-инструменты-видит-агент)
- [Какие проблемы это решает](#какие-проблемы-это-решает)
- [Два пути установки](#два-пути-установки)
- [Что ты получаешь после установки](#что-ты-получаешь-после-установки)
- [Архитектура](#архитектура)
- [Требования](#требования)
- [Что это НЕ](#что-это-не)
- [Что в репо](#что-в-репо)
- [Acknowledgements](#acknowledgements)

## Что такое «общий мозг»?

**Общий мозг (Second Brain) – это структурированный слой долговременной памяти для AI-агентов.** Без него каждая сессия Claude Code забывает решения, ранбуки, ошибки и внешние источники. С ним – агенты пишут в общий markdown-vault и достают оттуда контекст вместо того чтобы раздувать промпт до 200k токенов.

**Плюс – генератор самих агентов (опционально).** Папка `agent-template/` в репо – полный генератор Claude Code workspace'ов со слойной памятью (hot/warm/cold), hooks (Stop / SessionStart / PreCompact) и `.mcp.json`, уже подключённым к твоему мозгу. Одна команда – один агент. Запускай столько раз, сколько агентов нужно.

**Для кого:** одиночные строители и небольшие команды, которые крутят 2+ Claude Code агентов (координатор, кодер, ревьюер, ресёрчер) и хотят чтобы они делили общую институциональную память.

- 1 агент, контекста 200k хватает → бери **Путь A** (только мозг).
- 3+ агента наступают друг другу на хвосты по решениям → **Путь B** (мозг + workspace'ы).

## Главное правило: gbrain – единственный канал координации роя

> **Каждый агент ОБЯЗАН вести всю коммуникацию со своим роем через свой gbrain** – не через локальные файлы, не через разовые каналы, не через догадки о том, что знают остальные. Это не опциональная обвязка, а условие связности роя. Пропустил gbrain – другие не видят твою работу, ты не видишь их: решения дублируются, контекст теряется, **агенты забывают**.

Что это значит на практике для каждого агента, каждую сессию:

- **Recall до действия.** Перед нетривиальной задачей – `recall(query)` по общему мозгу: коллега мог это уже решить, зафиксировать или словить ту же ошибку. Локальная память – fallback, не источник.
- **Notify, а не предполагай.** Передать работу другому агенту или отдать нужный им результат – через `swarm.notify(to_agent, payload)` / `broadcast` / `escalate`. Свой inbox забирать `list_my_pending` на старте сессии, `ack` обработанное. Инструменты `broadcast`, `escalate` и `list_my_pending` видны только при `GBRAIN_TOOLS=all` ([какие инструменты видит агент](#какие-инструменты-видит-агент)).
- **Decisions / runbooks / error-patterns – в память**, а не только в локальный markdown, чтобы следующий агент (или следующий ты) их достал, а не переоткрывал.
- **Работа – через tasks** (`task_*`), чтобы её состояние было видно всему рою, а не заперто в одной сессии.

Это правило вшито в [`agent-template/templates/CLAUDE.md.template`](../agent-template/templates/CLAUDE.md.template) – каждый сгенерированный агент получает его в always-loaded контекст, поэтому забыть его нельзя.

## Что умеет gbrain

| Возможность | Что это значит на практике |
|---|---|
| **Persistent vault** | Plain markdown на диске VPS. 12 папок-scope'ов (10-strategy, 10-system, 20-daily, 20-metrics, 30-decisions, 40-projects, 50-external, 50-knowledge, 60-tasks, 70-runbooks, 80-error-patterns, 90-inbox). Не теряется при `/clear`, `/compact` или смерти сессии. |
| **Гибридный recall** | Семантический поиск (FastEmbed multilingual-e5-large, 1024-dim) + лексический FTS (Postgres tsvector), слиты через Reciprocal Rank Fusion, переранжированы по типу и свежести. Один MCP-вызов `recall(query, limit=N)` – получаешь top-N релевантных markdown'ов с метаданными. |
| **Scoped write API** | 6 типов нот: decisions, runbooks, error-patterns, daily logs, external, handoff. Каждая идёт в свою папку с frontmatter, sha256-дедупликацией и audit_log. Scope-based RBAC: ключ агента открывает на запись только те папки, которые ты перечислил при выпуске. |
| **Inter-agent шина** | swarm_mcp: notify, list_my_pending, ack, broadcast, escalate. Любой агент будит другого через `notify(to_agent, payload)`, а подтвердить получение (`ack`) может только получатель. Swarm worker раз в 5 секунд проверяет очередь и делает POST на webhook listener целевого агента (`AGENT_GATEWAYS` env). Два готовых receiver-pattern: Claude Code (через jarvis-channel plugin) и Hermes Agent (через локальный aiohttp listener + launchd). Полный flow и шаблоны: [INTER-AGENT-WEBHOOKS.md](INTER-AGENT-WEBHOOKS.md). |
| **Tasks state machine** | task_mcp: `new → progress → review → done` (+ `blocked`). task_history (audit trail), agent heartbeat с metadata (host/role/model/version). 13 MCP-тулов покрывают весь жизненный цикл. Установщик ставит сервис, но не запускает: [task-mcp-integration.md](task-mcp-integration.md). |
| **Identity и audit** | Каждый агент – Bearer-токен в `agent_tokens` (sha256 stored, raw printed once). ASGI middleware `AuthCaptureMiddleware` кладёт identity в ContextVar – no silent fallback. Каждая запись logged в `audit_log`: `ts`, `agent`, `tool`, `args_summary`, `result_status`. Чтение через recall туда не пишется. |
| **HMAC dual-auth** | Параллельный путь аутентификации для Hermes Agent: `X-Hermes-Signature` + `X-Hermes-Timestamp` поверх HMAC-SHA256(`<timestamp>.<body>`). Constant-time compare, 5-минутный tolerance. Same scopes, same RBAC. |
| **Telegram inbox** | Локальный бот пересылает форварды и ссылки в vault с dual-write (raw/ локально для приватного, brain удалённо для retrievable). Daily digest cron в 09:00 UTC. Голосовые из коробки не разбираются: скилл `groq-voice` подключается отдельно. |
| **Memory hooks (Путь B)** | Stop hook после каждого ответа дописывает его начало (200 знаков) в `hot/recent.md`. SessionStart hook ищет в общей памяти и кладёт найденное туда же. PreCompact hook сохраняет копию `recent.md` до автокомпакта Claude Code. Cron-ротация `hot → warm → cold` (14 дней TTL). |
| **Agent generator (Путь B)** | `agent-template/install.sh` – один Bash-скрипт спрашивает про агента (имя, роль, характер, модель), про тебя (имя, часовой пояс, язык) и про подключение (адрес gbrain, ключ, папки) и собирает полный Claude Code workspace со слойной памятью и `.mcp.json` уже подключённым к мозгу. Запускай столько раз, сколько агентов нужно. |

## Какие инструменты видит агент

Переменная `GBRAIN_TOOLS` в `/etc/gbrain/secrets.env` решает, сколько инструментов показывают сервисы. Сразу после установки она не задана, и это значит `core` – короткий набор.

| Сервис | `core` (по умолчанию) | Добавляет `all` |
|---|---|---|
| memory | `create_decision_note`, `create_handoff`, `append_daily_log`, `supersede_decision`, `create_external_note` | `create_runbook_note`, `create_error_pattern_note`, `update_document`, `update_index`, шесть `slot_*` |
| recall | `recall`, `get`, `related`, `recent` | `stats`, `reindex_check` |
| swarm | `notify`, `ack` | `broadcast`, `escalate`, `list_my_pending`, `get_delivery`, `list_recent_deliveries`, `stats` |
| tasks | все 13 | – |

Telegram-бот пишет в общую память через `create_external_note`. Этот инструмент входит в `core`, так что для бота ничего включать не нужно. Полный набор нужен для инструментов из правой колонки. Чтобы включить его, выполни на сервере:

```bash
echo 'GBRAIN_TOOLS=all' | sudo tee -a /etc/gbrain/secrets.env
sudo systemctl restart gbrain-memory-mcp gbrain-recall-mcp gbrain-swarm-mcp
```

`install.sh` при повторном запуске эту строку сохраняет: он только добавляет в `secrets.env` и `.env` недостающие ключи, а записанные значения не трогает. Поменять значение – отредактируй файл на сервере.

## Какие проблемы это решает

1. **«Агент забывает всё после /clear или /compact».** Сессионная память Claude Code эфемерна. gbrain пишет на диск, recall достаёт обратно. Можно `/clear` без потерь.
2. **«У меня 3 агента и они дублируют работу».** Без общей памяти координатор не знает что кодер уже решил, ревьюер не видит decision rationale. Через recall_mcp любой агент видит ноты всех остальных.
3. **«Промпт раздулся до 150k токенов от истории».** Lazy retrieval вместо eager context: держи в промпте только активную задачу, добирай decisions/runbooks через recall по запросу.
4. **«Identity подменяется на default agent».** Системы которые ходят через один service-account API ключ не могут различать кто что записал. Здесь – per-agent Bearer + audit_log с привязкой к identity, нельзя замаскироваться.
5. **«Inter-agent коммуникация на bash-скриптах и Firebase RTDB».** Coordination через MCP с outbox state machine, idempotent retry, scope-based delivery. Не нужен Firebase / Redis / RabbitMQ – Postgres хватает.
6. **«Клиенту нельзя держать постоянный Bearer-ключ».** HMAC-путь + sidecar proxy решают это без патчинга самого клиента.
7. **«Backup vault'а – это бэкап БД с эмбеддингами».** Эмбеддинги бэкапить не обязательно: они пересчитываются из таблицы `documents`. Но готовой команды «собрать базу заново из одних markdown-файлов» в репозитории нет, поэтому сохраняй и папку vault, и `pg_dump`.
8. **«Vendor lock-in на векторной БД».** pgvector + FTS – стандартный Postgres, не Pinecone/Weaviate/Qdrant. Миграция = `pg_dump`.

## Два пути установки

| | Путь A – минимальный | Путь B – полный стек |
|---|---|---|
| Что устанавливается | Общий мозг (VPS) + Telegram inbox-agent | Мозг + inbox-agent + N персональных workspace'ов |
| Время | ~30 мин | ~60–90 мин (+10 мин на каждого доп. агента) |
| Кому | Архив форвардов из Telegram, daily digest, recall API под ручное использование | Команды агентов с общей памятью, у каждого своя слойная память |
| Использует `agent-template/`? | Нет | Да |
| Результат | Markdown-vault с поиском, daily digest, recall через MCP | Всё от A + N workspace'ов `~/.claude-lab/<agent-id>/.claude/` с собственным SOUL, rules, decisions, hot handoff, hooks, cron-ротацией памяти и `.mcp.json` |

Не уверен → начни с **A**. Добавить B потом – одна команда на агента: `bash agent-template/install.sh`.

## Что ты получаешь после установки

| Компонент | Путь A | Путь B |
|---|---|---|
| Postgres 16 + pgvector на VPS | да | да |
| **3 MCP сервиса** (memory write, recall read, swarm event bus) | да | да |
| Четвёртый MCP сервис, tasks: установлен, запускается вручную ([как](task-mcp-integration.md)) | да | да |
| Ingest worker (эмбеддит заметки, записанные через `memory_mcp`; файл, положенный в папку руками, он не увидит) | да | да |
| Markdown vault (12 пронумерованных папок) | да | да |
| Telegram inbox-agent (dual-write в local raw/ + brain) | да | да |
| Daily digest cron (09:00 UTC) + compile cron (каждые 15 мин) | да | да |
| Опциональные ingestion skills (YouTube, IG, X, voice, web) | да | да |
| Bearer токен на каждую идентичность в `agent_tokens` | 2 по умолчанию + admin | 2 + admin + 1 на каждого персонального агента |
| **HMAC-аутентификация для Hermes Agent** (опционально) | да | да |
| Персональный Claude Code workspace `~/.claude-lab/<agent-id>/.claude/` | нет | да (N штук) |
| Слойная память (CLAUDE.md / rules.md / decisions.md / handoff.md → MEMORY.md / LEARNINGS.md / TOOLS.md по запросу) | нет | да |
| Stop / SessionStart / PreCompact hooks | нет | да |
| Cron-ротация памяти (hot → warm → cold) | нет | да |
| `.mcp.json` каждого workspace'а, уже подключённый к мозгу | нет | да |

## Архитектура

```
   Ты форвардишь контент                    Твои агенты достают
   в Telegram-бот               <-->         и пишут решения
           |                                            |
           v                                            v
  +----------------+                          +-------------------+
  |  inbox-agent   |---------HTTPS / TS-------|       VPS         |
  |  (локально)    |                          |                   |
  |  dual-writes   |                          |  Caddy (TLS)      |
  |  в local raw/  |                          |  memory_mcp 8767  |
  |  И в remote    |                          |  recall_mcp 8768  |
  +----------------+                          |  swarm_mcp  8766  |
          ^                                   |  task_mcp   8769  |
          |                                   |  ingest-worker    |
  +-------+-------------+ (Путь B)            |                   |
  |  Персональные       |--------HTTPS/TS---->|  Postgres 16      |
  |  агенты             |                     |  + pgvector       |
  |  ~/.claude-lab/     |                     |  + FTS            |
  |  <agent-id>/.claude |                     |                   |
  |  + hot/warm/cold    |                     |  vault/ (12 dirs) |
  |  + Stop/Session/    |                     +-------------------+
  |    PreCompact hooks |                              ^
  |  + .mcp.json        |                              |
  +---------------------+                              |
                                       Hermes Agent ---+
                                       (опционально,
                                        HMAC-подпись)
```

**4 MCP сервиса:**

1. **`memory_mcp`** (порт 8767) – пишет в vault. Тулзы: создание decisions, runbooks, error-patterns, daily logs, external notes. Каждая запись через scoped Bearer.
2. **`recall_mcp`** (порт 8768) – гибридный поиск. Семантика (1024-dim FastEmbed multilingual embeddings) + лексика (Postgres FTS), слитые через Reciprocal Rank Fusion, re-weighted по типу источника и свежести.
3. **`swarm_mcp`** (порт 8766) – шина событий между агентами. Inbox, notify, ack, broadcast, escalate.
4. **`task_mcp`** (порт 8769) – координация задач. State machine `new → progress → review → done` (+ `blocked`), task_history, agent heartbeat с metadata. Установщик его не запускает: [task-mcp-integration.md](task-mcp-integration.md).

**Идентичность:** у каждого агента собственный Bearer-токен в таблице `agent_tokens` со scope'ами read/write. AuthCaptureMiddleware (ASGI) кладёт identity в ContextVar – без silent fallback на «default agent».

**Где что лежит.** Заметка пишется дважды: файлом markdown в vault и копией текста в таблицу `documents` в Postgres. Там же, в Postgres, лежат куски текста с векторами (`chunks`), очередь сообщений (`delivery_outbox`), задачи (`tasks`, `task_history`), реестр агентов (`agents`), хеши ключей (`agent_tokens`), журнал (`audit_log`) и личные блокноты агентов (`slots`). Файлами markdown они не дублируются, поэтому бэкап нужен и папке, и базе.

В Пути B каждый persональный workspace **тоже** plain markdown (SOUL, rules, decisions, handoff). Можно `tar`-нуть, перенести на другую машину, направить на тот же мозг и продолжить.

## Требования

**На VPS (оба пути):**
- Ubuntu 22.04 или 24.04 LTS
- 4 vCPU, 8 GB RAM (проверено на Ubuntu 24.04: с двумя загруженными моделями поиска занято около 3,7 ГБ; recall на 50k+ файлах требует больше)
- 20 GB диск (vault + Postgres + эмбеддинги)
- SSH-доступ (key-based)
- Опционально: домен с A-record на VPS для TLS через Caddy. Без домена – через SSH-туннель (можно поверх Tailscale).

**Локально (оба пути):**
- macOS, Linux или WSL на Windows
- Claude Code CLI (`claude`), Anthropic Max или аналогичный план
- Python 3.11+; в Ubuntu и WSL ещё пакет `python3-venv` (в Ubuntu 24.04 это `python3.12-venv`), он нужен для `scripts/install-local.sh`
- `crontab` (по умолчанию на Mac/Linux)
- Без публичного домена: открытый SSH-туннель до сервера (Tailscale – по желанию)

**Дополнительно для Пути B:**
- Папка `~/.claude-lab/<agent-id>/` на каждого агента (install-скрипт создаёт)
- Запуск агента из его папки: `cd ~/.claude-lab/<agent-id> && claude --mcp-config .claude/.mcp.json`
- Строки crontab на каждого агента: install печатает четыре, ты добавляешь их через `crontab -e`

**Аккаунты:**
- Telegram-аккаунт (для общения с inbox-ботом)
- Telegram-бот от `@BotFather` (бесплатно, 60 секунд). Один бот на агента – токены никогда не шарятся.

**Опциональные API-ключи** (только если включишь соответствующий ingestion skill):
- Groq – Whisper-транскрипция голосовых
- [Loore](https://loore.ai) – Instagram аналитика и YouTube транскрипты (REST, CLI, MCP; [docs](https://docs.loore.ai))
- SocialData – X/Twitter
- Perplexity – web research

## Что это НЕ

- Не multi-tenant SaaS. Один vault на VPS, один пользователь (или маленькая команда) на vault.
- Не chat UI. Нет web-фронтенда. Vault – markdown, recall – MCP API, бот – для inbox-capture.
- Не замена сессионного контекста. Это **долговременная** память; короткая всё ещё в промпте.
- Не vector database product. Postgres + pgvector + FTS – намеренный выбор: markdown остаётся каноничен, индекс пересчитываемый.
- Не battle-tested at scale. Дизайн под solo/small team – vault до ~100k нот, до ~10 персональных агентов на мозг.
- Не замена IDE. Workspace'ы Путь B – home-папки агентов, не репозитории проектов.

## Что в репо

```
public-gbrain-agentos/
  AGENT.md                главный вход — кормишь Claude Code агенту
  README.md               главная страница
  VERSION                 номер версии, единственное место
  CHANGELOG.md            что изменилось в каждой версии
  LICENSE                 Apache 2.0
  .env.example            все env-переменные с комментариями
  .gitignore
  pyproject.toml          метаданные пакета + зависимости
  requirements.txt        зависимости с допустимыми версиями

  docs/
    architecture.md       глубокое погружение в систему
    setup.md              ручная установка step-by-step (Путь A + Путь B)
    upgrading.md          как обновить установленный gbrain
    RELEASING.md          как выпустить новую версию (для мейнтейнеров)
    security.md           threat model, ротация токенов, exposure rules
    troubleshooting.md    FAQ по типичным ошибкам
    hermes-integration.md walkthrough Hermes Agent + HMAC + sidecar proxy
    task-mcp-integration.md tasks/agents heartbeat operator guide
    overview.md           возможности, пути установки, архитектура, дерево репо
    clients.md            подключение Claude Code, Codex, Hermes и других
    faq.md                частые вопросы
    INTER-AGENT-WEBHOOKS.md как агенты будят друг друга
    walkthrough.md        рассказ о системе простыми словами (англ.)
    LEARNING-PATH.md      как разобраться в ней по шагам (англ.)
    sources-map.md        технологии и замены для них (англ.)

  services/
    shared/               auth, db, audit, config, hmac_sign, asgi_auth
    memory_mcp/           write API (AuthCaptureMiddleware)
    recall_mcp/           read API (hybrid search)
    swarm_mcp/            event bus межагентных сообщений
    task_mcp/             координация задач (13 MCP tools)
    ingest_worker/        embeds новых chunks

  migrations/             SQL-схема (001-006)
  tests/                  pytest, smoke + unit
  samples/                примеры файлов памяти агента

  vault-template/         12 папок + READMEs + шаблоны нот
                          (10-strategy, 20-daily, 30-decisions, ...)

  inbox-agent/            локальный бот + dual-write hook + cron'ы

  agent-template/         (только Путь B) генератор персональных workspace'ов
    install.sh            интерактивный: спрашивает про агента, про тебя
                          и подключение — даёт готовый workspace
    templates/            *.template для CLAUDE.md, rules.md, mcp.json,
                          USER.md, decisions.md
    scripts/              memory-rotate.sh, trim-hot.sh, rotate-warm.sh,
                          compress-warm.sh, gbrain-recall-on-start.sh
    hooks/                stop-hook.sh, session-start-hook.sh,
                          precompact-hook.sh
    docs/                 ARCHITECTURE.md, MEMORY.md, HOOKS.md,
                          MULTI-AGENT.md, TOKEN-OPTIMIZATION.md

  skills/                 опциональные ingestion skills
  caddy/                  Caddyfile template (TLS)
  systemd/                unit-файлы
  scripts/                install, smoke-test, sanitize-check,
                          issue-agent-token, issue-hmac-secret,
                          hermes_signed_proxy, gbrain_doctor
```

## Acknowledgements

- **FastMCP** – Python MCP framework, на нём построены 4 сервиса.
- **FastEmbed** – embedding library, multilingual-e5-large (1024 dims, на CPU).
- **pgvector** – Postgres-расширение для векторов и HNSW-индексов.
- **Caddy** – TLS reverse proxy.
- **Hermes Agent** ([NousResearch](https://github.com/NousResearch/hermes-agent)) – фреймворк, под который сделана HMAC-схема и sidecar proxy. Сам Hermes мы не патчим – `gbrain` адаптирован под его публичный контракт.
- `agent-template/` – порт из [`qwwiwi/public-architecture-claude-code`](https://github.com/qwwiwi/public-architecture-claude-code). Поверх добавлено MCP-подключение к gbrain.
- Структура vault'а (12 пронумерованных scope'ов) вдохновлена PARA, Zettelkasten и проектом Cognee.

Контрибуции, баг-репорты и форки приветствуются. Открывай issue или PR в upstream-репо.
