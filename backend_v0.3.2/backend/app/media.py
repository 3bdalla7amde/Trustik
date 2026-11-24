"""Authenticated loopback-only extraction. Raw inputs exist only during a request."""
import asyncio
import os
import re
from secrets import compare_digest
import sys

from fastapi import HTTPException, Request
from fastapi.responses import StreamingResponse

MAX_BYTES = 16 * 1024 * 1024


async def media_result(mode, source):
    try:
        async with asyncio.timeout(115):
            process = await asyncio.create_subprocess_exec(
                sys.executable, '-m', 'app.media_worker', mode,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=None if mode == 'asr' else asyncio.subprocess.DEVNULL)
            output = asyncio.create_task(process.communicate(source))
            try:
                while not output.done():
                    await asyncio.wait({output}, timeout=3)
                    if not output.done():
                        # Flush headers and keep long CPU inference from idling the extension worker.
                        yield b'\n'
                data, _ = output.result()
                if process.returncode == 0 and 0 < len(data) <= 200000:
                    yield data
                    return
            finally:
                if process.returncode is None:
                    process.kill()
                    await process.wait()
                if not output.done():
                    await output
    except (TimeoutError, OSError):
        pass
    yield b'{"status":"unavailable"}'


class MediaResponse(StreamingResponse):
    def __init__(self, mode, source, slot):
        self.slot = slot
        super().__init__(media_result(mode, source), media_type='application/json',
                         headers={'Cache-Control': 'no-store'})

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            try:
                await self.body_iterator.aclose()
            finally:
                self.slot.release()


def install_media(app):
    token = os.getenv('TIKTRUST_MEDIA_TOKEN', '')
    origin = os.getenv('TIKTRUST_MEDIA_ORIGIN', '')
    primary_slot = asyncio.Semaphore(1)
    optional_slot = asyncio.Semaphore(1)

    @app.post('/v1/local-media/{mode}')
    async def extract(mode: str, request: Request):
        if (len(token) < 24 or not re.fullmatch(r'chrome-extension://[a-p]{32}', origin)
                or request.headers.get('origin') != origin
                or not request.client or request.client.host not in ('127.0.0.1', '::1')
                or not request.scope.get('server')
                or request.scope['server'][0] not in ('127.0.0.1', 'localhost', '::1')
                or request.url.hostname not in ('127.0.0.1', 'localhost', '::1')
                or not compare_digest(request.headers.get('authorization', ''), 'Bearer ' + token)):
            raise HTTPException(403, 'Media extraction unavailable')
        if mode not in ('asr', 'slide', 'frames', 'visual-slide') or request.headers.get('content-type') != 'application/octet-stream':
            raise HTTPException(415, 'Unsupported media request')
        slots = optional_slot if mode in ('frames', 'visual-slide') else primary_slot
        worker_mode = 'slide' if mode == 'visual-slide' else mode
        if slots.locked():
            raise HTTPException(429, 'Local extraction busy')
        await slots.acquire()
        limit = 3 * 1024 * 1024 if worker_mode == 'slide' else MAX_BYTES
        source = bytearray()
        try:
            try:
                async with asyncio.timeout(10):
                    async for chunk in request.stream():
                        if len(source) + len(chunk) > limit:
                            raise HTTPException(413, 'Media too large')
                        source.extend(chunk)
            except TimeoutError as error:
                raise HTTPException(408, 'Media upload timed out') from error
            if not source:
                raise HTTPException(422, 'Empty media')
        except BaseException:
            slots.release()
            raise
        return MediaResponse(worker_mode, source, slots)
