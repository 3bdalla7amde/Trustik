"""Local structured diagnostics for the backend."""
from collections import OrderedDict
from datetime import datetime, timezone
import json
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import re
import sys


def valid_session_id(value: str | None) -> str | None:
    if value and re.fullmatch(r'[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}', value):
        return value
    return None


class EventLog:
    def __init__(self, path: str):
        self.path = Path(path) if path else None
        self.handlers = OrderedDict()

    def __call__(self, event: str, *, session_id=None, **fields):
        if self.path is None:
            return
        session_id = valid_session_id(session_id)
        target = self.path
        if session_id:
            target = target.parent / 'sessions' / f'session-{session_id}.jsonl'
            fields['session_id'] = session_id
        handler = self.handlers.get(target)
        if handler is None:
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                handler = RotatingFileHandler(
                    target, maxBytes=5 * 1024 * 1024, backupCount=3, encoding='utf-8',
                )
            except OSError:
                print('TikTrust could not open its backend log.', file=sys.stderr)
                return
            self.handlers[target] = handler
            if len(self.handlers) > 32:
                _, oldest = self.handlers.popitem(last=False)
                oldest.close()
        else:
            self.handlers.move_to_end(target)
        payload = json.dumps({
            'timestamp': datetime.now(timezone.utc).isoformat(), 'event': event, **fields,
        }, ensure_ascii=False)
        handler.handle(logging.LogRecord('tiktrust.backend', logging.INFO, '', 0, payload, (), None))

    def close(self):
        for handler in self.handlers.values():
            handler.close()
        self.handlers.clear()
