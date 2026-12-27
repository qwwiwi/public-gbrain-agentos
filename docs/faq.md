# Частые вопросы

**Зачем мне общий мозг, если у Claude Code есть memory tool?**
Встроенная память живёт у одного агента на одной машине. Общий мозг – на сервере, не зависит от сессии, делится между агентами, поддерживает поиск (semantic+lexical), backup, версионирование (vault – это git-friendly markdown).

**Можно без Telegram?**
Да. Telegram inbox – опциональный путь наполнения. Без него мозг работает как recall-API: агенты пишут decisions/runbooks через `memory_mcp` и достают через `recall_mcp`.

**Можно ли мозг без vault'а?**
Нет. Заметка всегда пишется и файлом в vault, и в Postgres. Сообщения и задачи живут только в Postgres.

**Что если я не знаю Postgres / Linux / VPS?**
Установка автоматизирована – Claude Code агент по `AGENT.md` сам выполнит SSH-команды, миграции, выпуск токенов. Тебе нужны: SSH-ключ, доступ к Ubuntu 22.04 VPS (4 vCPU / 8 GB RAM, например Hetzner CPX42), и Claude Code локально.

**Hermes интеграция обязательна?**
Нет. Если не нужен Hermes – пропусти. Bearer-аутентификации хватит для Claude Code.

**Можно использовать с другими AI-фреймворками (LangChain, AutoGen)?**
Да, любой MCP-совместимый клиент может ходить в `memory_mcp` / `recall_mcp` / `swarm_mcp` / `task_mcp`. Для non-MCP клиентов есть HTTP JSON-RPC endpoint.

**Сколько стоит держать?**
VPS Hetzner CPX42 ~16€/мес: это ориентир, цену сверь у хостера. Telegram-бот бесплатный. Опциональные API (Groq Whisper, Loore, Perplexity) – по своим тарифам, и нужны только если включишь соответствующий ingestion skill.

**Я могу форкать и менять под себя?**
Apache 2.0 license. Форкай, меняй, переделывай. Если найдёшь баг или сделаешь полезный feature – PR в upstream приветствуется.

Не нашёл ответ? Ошибки установки и работы разобраны в [troubleshooting.md](troubleshooting.md).
