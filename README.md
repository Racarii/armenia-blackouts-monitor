# Мониторинг отключений ЖКХ в Ереване (`t.me/ArmeniaBlackouts`)

Скрипт на Python 3 для запуска по `cron`, который отслеживает новые публикации в Telegram-канале [`@ArmeniaBlackouts`](https://t.me/ArmeniaBlackouts), анализирует их через **DeepSeek API** на предмет попадания вашего адреса и отправляет уведомление в Telegram-бот.

В канале часто не указывают конкретный номер дома — пишут только улицу целиком, диапазон домов (`15–18`) или административный район. LLM-анализ корректно разбирает такие формулировки и отсекает ложные совпадения (например, одноимённые улицы в других городах и сёлах или другие конкретные дома на той же улице).

## Особенности
- **Без сторонних зависимостей** — используется только стандартная библиотека Python 3 (`urllib`, `json`, `re`, `html`, `fcntl`).
- **Чтение канала без userbot/MTProto** — парсится публичный веб-превью канала `https://t.me/s/ArmeniaBlackouts` (с пагинацией `?before=...`).
- **Экономия токенов**:
  - каждый пост анализируется один раз (`last_post_id` сохраняется в `state.json`), поэтому частота `cron` не влияет на расход;
  - локальный предфильтр отбрасывает посты без упоминания Еревана / района / улицы;
  - системный промпт фиксирован, поэтому на DeepSeek API срабатывает автокэширование (`prompt_cache_hit_tokens`).
- **Защита от наложений `cron`** — `flock`-блокировка на Linux (`monitor.lock`).
- **Безопасный повтор при сбоях** — при ошибке сети, DeepSeek или Telegram курсор `last_post_id` останавливается перед проблемным постом, чтобы обработать его при следующем запуске.

## Быстрый старт

1. Скопируйте шаблон конфигурации и заполните ключи:
   ```bash
   cp .env.example .env
   ```
   Укажите `TELEGRAM_BOT_TOKEN` (от `@BotFather`) и `DEEPSEEK_API_KEY`.

2. Отправьте боту `/start` в Telegram и узнайте свой `TELEGRAM_CHAT_ID`:
   ```bash
   python3 monitor.py --get-chat-id
   ```
   Запишите полученный ID в `.env`.

3. Проверьте отправку сообщения и анализ на историческом посте:
   ```bash
   python3 monitor.py --send-test
   python3 monitor.py --dry-run --test-post 41869 41895
   ```

4. Инициализируйте состояние на текущем посте канала (без спама старыми постами):
   ```bash
   python3 monitor.py
   ```
   *(Или проверьте несколько последних постов при первом запуске: `python3 monitor.py --init-lookback 5`.)*

## Настройка под другой адрес
Целевой адрес и правила классификации задаются в `SYSTEM_PROMPT` и `PREFILTER_RE` в начале [`monitor.py`](monitor.py).

## Параметры `.env`
| Переменная | Описание | По умолчанию |
| :--- | :--- | :--- |
| `TELEGRAM_BOT_TOKEN` | Токен Telegram-бота | — |
| `TELEGRAM_CHAT_ID` | ID чата для уведомлений | — |
| `DEEPSEEK_API_KEY` | API-ключ DeepSeek | — |
| `DEEPSEEK_MODEL` | Модель DeepSeek | `deepseek-flash` |
| `DEEPSEEK_BASE_URL` | Базовый URL API | `https://api.deepseek.com` |
| `CHANNEL_USERNAME` | Имя публичного Telegram-канала | `ArmeniaBlackouts` |
| `PREFILTER_ENABLED` | Локальный предфильтр по ключевым словам | `true` |
| `NOTIFY_WHOLE_DISTRICT` | Уведомлять при отключении всего района | `true` |
| `NOTIFY_NEARBY_HOUSES` | Уведомлять, если указаны другие дома на той же улице | `false` |
| `MAX_PAGES` | Максимум страниц при догрузке пропущенных постов | `3` |

## Запуск по `cron` (Linux)

Пример запуска каждые 30 минут:
```cron
*/30 * * * * /usr/bin/python3 /opt/zhkh-monitor/monitor.py >/dev/null 2>>/opt/zhkh-monitor/cron.err.log
```

Рекомендуемые права для `.env`:
```bash
chmod 600 /opt/zhkh-monitor/.env
```
