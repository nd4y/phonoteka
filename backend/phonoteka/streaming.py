"""Authenticated streaming waits driven by commits and the session deadline."""
import asyncio
import time

from fastapi import HTTPException

from . import db_watch, security


async def _disconnect(receive):
    while (await receive())['type'] != 'http.disconnect':
        pass


async def changes(request, settings):
    async with db_watch.Watch(settings.db_path) as watch:
        disconnected = asyncio.create_task(_disconnect(request.receive))
        try:
            while not disconnected.done():
                try:
                    active = await asyncio.to_thread(security.require_session, request, settings, record_use=False)
                except HTTPException:
                    return
                yield
                deadlines = [active[k] for k in ('idle_expires_at', 'absolute_expires_at') if active.get(k) is not None]
                timeout = max(0, min(deadlines) - time.time()) if deadlines else None
                changed = asyncio.create_task(watch.wait(timeout))
                try:
                    done, _ = await asyncio.wait((changed, disconnected), return_when=asyncio.FIRST_COMPLETED)
                    if disconnected in done:
                        return
                    changed.result()
                finally:
                    if not changed.done():
                        changed.cancel()
                    await asyncio.gather(changed, return_exceptions=True)
        finally:
            disconnected.cancel()
            await asyncio.gather(disconnected, return_exceptions=True)
