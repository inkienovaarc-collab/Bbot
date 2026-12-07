"""Best-effort, privacy-limited timing of sequential campaign work.

Events never include URLs, exception text, form values, or buyer data. Timers
can nest; their durations overlap and must not be added together.
"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import wraps
import re
import time

from . import db


@dataclass
class _Clock:
    paused: float = 0.0
    pause_started: float | None = None

    def paused_at(self, now):
        return self.paused + (max(0.0, now - self.pause_started) if self.pause_started is not None else 0.0)


@dataclass
class _Context:
    campaign_id: str
    supplier_id: int | None
    clock: _Clock


_context = ContextVar('bbot_timing_context', default=None)


def _safe_status(value):
    if isinstance(value, dict): value = value.get('status')
    if isinstance(value, str) and re.fullmatch(r'[A-Z][A-Z_]{1,60}', value): return value
    return None


class measure:
    """Log one overlapping span; logging failures must never alter automation."""
    def __init__(self, label, campaign_id=None, supplier_id=None):
        self.label, self.campaign_id, self.supplier_id = label, campaign_id, supplier_id
        self.result = None

    def __enter__(self):
        parent = _context.get()
        cid = self.campaign_id or (parent.campaign_id if parent else None)
        sid = self.supplier_id if self.supplier_id is not None else (parent.supplier_id if parent else None)
        self.ctx = _Context(cid, sid, parent.clock if parent and parent.campaign_id == cid else _Clock()) if cid else None
        self.token = _context.set(self.ctx) if self.ctx else None
        self.start = time.monotonic()
        self.pause_start = self.ctx.clock.paused_at(self.start) if self.ctx else 0.0
        return self

    def status(self, value):
        self.result = _safe_status(value)

    def supplier_status(self):
        try:
            if self.ctx and self.ctx.supplier_id is not None:
                self.status(db.get_supplier(self.ctx.supplier_id))
        except Exception:
            pass

    def __exit__(self, exc_type, exc, tb):
        try:
            if self.ctx:
                end = time.monotonic()
                wall = max(0.0, end - self.start)
                paused = max(0.0, min(wall, self.ctx.clock.paused_at(end) - self.pause_start))
                outcome = 'cancelled' if exc_type and issubclass(exc_type, asyncio.CancelledError) else ('error' if exc_type else 'returned')
                suffix = f' | status {self.result}' if self.result else ''
                db.log_timing(self.ctx.campaign_id, self.ctx.supplier_id,
                              f'Timing: {self.label} | active {wall - paused:.2f} s | checkpoint pause {paused:.2f} s | {outcome}{suffix}')
        except Exception:
            pass
        finally:
            if self.token is not None: _context.reset(self.token)
        return False


@contextmanager
def checkpoint_pause():
    """Exclude observed pause checkpoint time from active nested spans."""
    ctx = _context.get()
    clock = ctx.clock if ctx else None
    owns = bool(clock and clock.pause_started is None)
    if owns: clock.pause_started = time.monotonic()
    try:
        yield
    finally:
        if owns:
            clock.paused += max(0.0, time.monotonic() - clock.pause_started)
            clock.pause_started = None


def timed(label, *, campaign_arg=None, supplier_arg=None, result_hint=None):
    """Instrument a coroutine while preserving its signature and behavior."""
    def decorate(func):
        positional_names = func.__code__.co_varnames[:func.__code__.co_argcount]
        def arg_at(index, args, kwargs):
            return args[index] if index < len(args) else kwargs.get(positional_names[index])

        @wraps(func)
        async def wrapped(*args, **kwargs):
            cid = sid = None
            try:
                if campaign_arg is not None: cid = arg_at(campaign_arg, args, kwargs)
                if supplier_arg is not None:
                    value = arg_at(supplier_arg, args, kwargs)
                    if isinstance(value, dict):
                        sid = value.get('id'); cid = cid or value.get('campaign_id')
                    else:
                        sid = value
                    parent = _context.get()
                    if sid is not None and not cid and not parent:
                        supplier = db.get_supplier(sid)
                        cid = supplier.get('campaign_id') if supplier else None
            except Exception:
                pass
            with measure(label, cid, sid) as span:
                result = await func(*args, **kwargs)
                if result_hint == 'found':
                    span.status('FOUND' if result is not None else 'NOT_FOUND')
                elif result_hint == 'advance':
                    span.status('ADVANCED' if result else 'NO_NEXT_PAGE')
                elif result_hint == 'resolved':
                    span.status('RESOLVED' if result else 'NOT_RESOLVED')
                else:
                    span.status(result)
                return result
        return wrapped
    return decorate
