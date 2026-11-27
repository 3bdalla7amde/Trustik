"""Bounded, opt-in caches for provider-independent stage reuse."""
import asyncio
from collections import OrderedDict
from copy import deepcopy
from hashlib import sha256
import json
import time


class StageCache:
    def __init__(self, categories, *, maximum=128, ttl=120, ttls=()):
        self.ttls = dict(ttls)
        self.categories = frozenset(category for category in categories if self.ttls.get(category, ttl))
        self.maximum, self.ttl = maximum, ttl
        self.entries = OrderedDict()
        self.pending = {}

    async def get(self, category, inputs, operation):
        if category not in self.categories:
            return await operation()
        key = (category, sha256(json.dumps(inputs, sort_keys=True, ensure_ascii=False).encode()).digest())
        now = time.monotonic()
        saved = self.entries.get(key)
        if saved and saved[0] > now:
            self.entries.move_to_end(key)
            return deepcopy(saved[1])
        if saved:
            self.entries.pop(key, None)

        if key not in self.pending:
            if len(self.pending) >= self.maximum:
                return await operation()

            async def load():
                value = await operation()
                self.entries[key] = (time.monotonic() + self.ttls.get(category, self.ttl), deepcopy(value))
                self.entries.move_to_end(key)
                if len(self.entries) > self.maximum:
                    self.entries.popitem(last=False)
                return value

            task = asyncio.create_task(load())
            self.pending[key] = [task, 0]
        entry = self.pending[key]
        entry[1] += 1
        try:
            return deepcopy(await asyncio.shield(entry[0]))
        finally:
            entry[1] -= 1
            if not entry[1]:
                self.pending.pop(key, None)
                if not entry[0].done():
                    entry[0].cancel()
