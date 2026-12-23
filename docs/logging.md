# Логирование

Используется тот же файл `packages/atol_logging-0.0.1-py3-none-any.whl`, что и в `o3go_wa`, без изменений библиотеки. В `src/core/logger.py` скопированы `EVENT_MAP`, `setup_logger`, `RequestIdFilter` и `E = Event(EVENT_MAP)` из WA. Обёртка `configure_logging` также вызывается сигналом Celery `setup_logging`; Uvicorn запускается с `log_config=None`.

В коде приложения импортируются только общий логер и дерево событий:

```python
from core.logger import logger, E

logger.info(event=E.EXTERNAL.SERVICE.REQUEST, extra={"campaign_id": campaign_id})
logger.exception("Не удалось обработать задачу", event=E.SCHEDULER.JOB.FAILURE)
```

У каждого вызова должен быть явный `event=E.…`, существующий лист дерева `EVENT_MAP`. Проверка всех Python-файлов в `src` находится в `tests/test_logging_json.py`. Она запрещает отдельные `logging.getLogger`, вызовы стандартного логера и события, отсутствующие в реестре. Сообщения сторонних библиотек обрабатываются самим `atol_logging`, как в WA.

Настройки `.env`:

```dotenv
LOG_NAME=o3go_campaigner
LOG_LEVEL=INFO
LOG_STDOUT=on
LOG_PATH=log/app.log
LOG_ROTATION_TYPE=time
LOG_ROTATION_MAX_BYTES=10485760
LOG_ROTATION_WHEN=midnight
LOG_ROTATION_INTERVAL=1
LOG_BACKUP_COUNT=30
LOG_ENABLED_LOGGERS={"uvicorn.error":"INFO","uvicorn.access":"INFO","sqlalchemy":"WARNING","celery":"INFO"}
```

Ротация и JSON-формат предоставляются библиотекой WA: `TimedRotatingFileHandler`, раз в сутки в полночь по часам процесса, 30 архивов — как в текущем `.env` WA. `LOG_ROTATION_MAX_BYTES` применяется только при `LOG_ROTATION_TYPE=size`. Метаданные сервиса берутся из `PROJECT_NAME`, `PROJECT_VERSION`, `PROJECT_ENVIRONMENT`, `PROJECT_INSTANCE_ID`.

Compose задаёт каждому Python-сервису собственные `LOG_PATH` и `PROJECT_INSTANCE_ID`. На хосте файлы находятся в `./log/app.log`, `./log/celery-beat.log`, `./log/worker-*.log`.

При обновлении старого окружения замените блок `LOG_*` указанным выше, сохранив нужные уровни логирования и путь файла. Старые `LOG_FORMAT`, `LOG_LEVEL_DEFAULT`, `LOG_LEVEL_ACCESS`, `LOG_LEVEL_SQLALCHEMY`, `LOG_COMPONENT` больше не используются. Локальные `.env` и `.env.test` обновлены; секреты и остальные настройки сохранены.

После доставки кода и wheel на сервер:

```bash
docker compose up -d --no-deps --build api celery-beat worker-critical worker-normal worker-background worker-phone-check worker-link-processing worker-ai-rewrite
```

Тесты в окружении с установленным `requirements.txt`:

```bash
python -m pytest -q tests/test_logging_json.py
```
