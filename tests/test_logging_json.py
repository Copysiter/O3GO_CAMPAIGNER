"""The WA logging contract, registered events and API/Celery integration."""

import ast
import os
import subprocess
import sys
import textwrap
from pathlib import Path

from atol_logging import Event


ROOT = Path(__file__).resolve().parents[1]
LEVELS = {
    'trace', 'debug', 'info', 'notice', 'warning', 'warn', 'error',
    'exception', 'critical', 'fatal', 'log',
}


def run_isolated(code, tmp_path):
    env = {
        key: value for key, value in os.environ.items()
        if not key.startswith(('LOG_', 'PROJECT_'))
    }
    env.update({
        'PYTHONPATH': os.pathsep.join([str(ROOT / 'src'), *sys.path]),
        'PYTHONDONTWRITEBYTECODE': '1',
        'ANDROID_API_URL': 'http://127.0.0.1:9',
        'POSTGRES_DSN': 'postgresql+asyncpg://test:test@127.0.0.1:9/test',
        'CELERY_BROKER_URL': 'memory://',
        'CELERY_RESULT_BACKEND': 'cache+memory://',
        'PROJECT_NAME': 'o3go-campaigner-test',
        'PROJECT_INSTANCE_ID': 'logging-test',
        'LOG_PATH': str(tmp_path / 'app.log'),
        'LOG_STDOUT': 'false',
        'LOG_ENABLED_LOGGERS': '{"celery":"INFO","uvicorn.error":"INFO"}',
    })
    result = subprocess.run(
        [sys.executable, '-c', textwrap.dedent(code)],
        cwd=tmp_path, env=env, text=True, capture_output=True, timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_all_application_log_calls_use_custom_logger_and_registered_event():
    tree = ast.parse((ROOT / 'src/core/logger.py').read_text(encoding='utf-8-sig'))
    registry = next(
        ast.literal_eval(node.value) for node in tree.body
        if isinstance(node, ast.AnnAssign)
        and isinstance(node.target, ast.Name) and node.target.id == 'EVENT_MAP'
    )
    events = Event(registry)
    checked = 0
    for path in sorted((ROOT / 'src').rglob('*.py')):
        tree = ast.parse(path.read_text(encoding='utf-8-sig'))
        imported = {
            name.asname or name.name
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.module == 'core.logger'
            for name in node.names
        }
        for node in ast.walk(tree):
            location = f'{path.relative_to(ROOT)}:{node.lineno}' if hasattr(node, 'lineno') else str(path)
            if isinstance(node, ast.Import):
                assert all(item.name not in {'logging', 'loguru', 'structlog'} for item in node.names), location
            if isinstance(node, ast.ImportFrom):
                assert not (node.module or '').startswith(('logging', 'loguru', 'structlog')), location
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                continue
            assert node.func.attr not in {'getLogger', 'basicConfig'}, location
            if node.func.attr not in LEVELS:
                continue
            assert isinstance(node.func.value, ast.Name) and node.func.value.id == 'logger', location
            assert {'logger', 'E'} <= imported, location
            keyword = next((kw for kw in node.keywords if kw.arg == 'event'), None)
            assert keyword is not None, f'{location}: missing explicit event'
            event_path = []
            value = keyword.value
            while isinstance(value, ast.Attribute):
                event_path.insert(0, value.attr)
                value = value.value
            assert isinstance(value, ast.Name) and value.id == 'E', location
            event = events
            for part in event_path:
                assert part in event.__dict__, f'{location}: unknown event {part}'
                event = event.__dict__[part]
            assert isinstance(event, Event) and 'code' in event.__dict__, f'{location}: event must be a leaf'
            assert event.code != '000000', location
            checked += 1
    assert checked > 0


def test_event_codes_are_unique():
    tree = ast.parse((ROOT / 'src/core/logger.py').read_text(encoding='utf-8-sig'))
    registry = next(
        ast.literal_eval(node.value) for node in tree.body
        if isinstance(node, ast.AnnAssign)
        and isinstance(node.target, ast.Name) and node.target.id == 'EVENT_MAP'
    )
    codes = []

    def collect(branch, prefix=''):
        for _, (segment, payload) in branch.items():
            code = prefix + str(segment).zfill(2)
            if isinstance(payload, dict):
                collect(payload, code)
            else:
                assert len(code) == 6 and payload
                codes.append(code)

    collect(registry)
    assert len(codes) == len(set(codes))


def test_json_event_extra_request_id_and_traceback(tmp_path):
    run_isolated('''
        import json
        import logging
        from pathlib import Path
        from atol_logging import AtolLogger, JSONFormatter
        from atol_logging.context import request_id
        from core.logger import E, logger

        assert isinstance(logger, AtolLogger)
        assert all(type(handler.formatter) is JSONFormatter for handler in logger.handlers)
        token = request_id.set('request-test')
        try:
            logger.info(event=E.EXTERNAL.SERVICE.REQUEST, extra={'campaign_id': 17})
            try:
                raise ValueError('test-error')
            except ValueError:
                logger.exception('Ошибка %s', 'задачи', event=E.SCHEDULER.JOB.FAILURE)
        finally:
            request_id.reset(token)
        logging.shutdown()
        rows = [json.loads(line) for line in Path('app.log').read_text().splitlines()]
        assert len(rows) == 2
        first, error = rows
        assert set(first) == {'timestamp', 'service', 'name', 'level', 'message', 'event', 'extra'}
        assert first['event'] == E.EXTERNAL.SERVICE.REQUEST.to_dict()
        assert first['message'] == E.EXTERNAL.SERVICE.REQUEST.message
        assert first['service']['name'] == 'o3go-campaigner-test'
        assert first['service']['instance_id'] == 'logging-test'
        assert first['extra']['campaign_id'] == 17
        assert first['extra']['request_id'] == 'request-test'
        assert error['message'] == 'Ошибка задачи'
        assert error['event'] == E.SCHEDULER.JOB.FAILURE.to_dict()
        assert 'ValueError: test-error' in error['extra']['traceback']
    ''', tmp_path)


def test_wa_daily_rotation_and_retention(tmp_path):
    run_isolated('''
        import json
        import logging
        import time
        from pathlib import Path
        from logging.handlers import TimedRotatingFileHandler
        from core.logger import E, logger

        handler, = logger.handlers
        assert type(handler) is TimedRotatingFileHandler
        assert handler.when == 'MIDNIGHT'
        assert handler.interval == 86400
        assert handler.backupCount == 30
        assert handler.utc is False
        logger.info('before', event=E.SYSTEM.APP.STARTUP)
        handler.backupCount = 2
        for day in range(1, 6):
            Path(f'app.log.2020-01-0{day}').write_text('old\\n')
        handler.rolloverAt = int(time.time())
        handler.doRollover()
        logger.info('after', event=E.SYSTEM.APP.SUCCESS)
        logging.shutdown()
        assert json.loads(Path('app.log').read_text())['message'] == 'after'
        archives = list(Path('.').glob('app.log.*'))
        assert len(archives) == 2
        assert any('before' in path.read_text() for path in archives)
    ''', tmp_path)


def test_celery_setup_keeps_custom_logger_and_events(tmp_path):
    run_isolated('''
        import json
        import logging
        from pathlib import Path
        import tasks
        from atol_logging import AtolLogger, JSONFormatter
        from celery.signals import setup_logging
        from core.logger import E, configure_logging, logger

        results = setup_logging.send(sender=tasks.celery, loglevel=logging.INFO)
        assert any(receiver is configure_logging and response is logger for receiver, response in results)
        assert not any(isinstance(response, Exception) for _, response in results)
        assert tasks.logger is logger and isinstance(logger, AtolLogger)
        assert all(type(handler.formatter) is JSONFormatter for handler in logger.handlers)
        logger.info('celery-check', event=E.SCHEDULER.JOB.SUCCESS)
        logging.shutdown()
        rows = [json.loads(line) for line in Path('app.log').read_text().splitlines()]
        assert len(rows) == 1
        assert rows[0]['event'] == E.SCHEDULER.JOB.SUCCESS.to_dict()
    ''', tmp_path)


def test_api_keeps_wa_uvicorn_configuration(tmp_path):
    run_isolated('''
        import runpy
        from unittest.mock import patch
        from core.logger import logger

        with patch('uvicorn.run') as run:
            runpy.run_module('main', run_name='__main__')
        assert run.call_args.kwargs['log_config'] is None
        assert logger.handlers
    ''', tmp_path)
