# SPDX-FileCopyrightText: 2026 Wouter Gritter
# SPDX-License-Identifier: GPL-3.0-or-later
"""Doorbell button detection over Reolink's Baichuan TCP push channel.

The camera pushes an event (cmd_id 33) whenever a motion/AI/visitor state
changes; `visitor` is the doorbell button. We watch for the rising edge of that
state and debounce it, so one press produces exactly one call.
"""
from __future__ import annotations

import asyncio
import inspect
import logging
import time
from typing import Awaitable, Callable

from reolink_aio.api import Host

from ..config import DoorbellConfig

_LOGGER = logging.getLogger(__name__)

# Baichuan push command carrying motion / AI / visitor state changes.
CMD_ID_EVENT = 33

Handler = Callable[[], None] | Callable[[], Awaitable[None]]


class DoorbellEvents:
    """Keeps a push subscription alive and reports button presses."""

    def __init__(
        self,
        cfg: DoorbellConfig,
        on_press: Handler,
        channel: int = 0,
        debounce: float = 10.0,
    ) -> None:
        self.cfg = cfg
        self.on_press = on_press
        self.channel = channel
        self.debounce = debounce
        self.host: Host | None = None
        self._last_press = 0.0
        self._visitor = False
        self._stop = asyncio.Event()

    async def start(self) -> Host:
        host = Host(
            host=self.cfg.host,
            username=self.cfg.username,
            password=self.cfg.password,
            port=self.cfg.port,
        )
        await host.get_host_data()
        self.host = host
        _LOGGER.info(
            "connected to %s (%s, fw %s)",
            host.nvr_name, host.model, host.sw_version,
        )
        if not host.is_doorbell(self.channel):
            _LOGGER.warning(
                "channel %s does not report itself as a doorbell -- button "
                "events may never arrive", self.channel,
            )
        host.baichuan.register_callback(
            "rsb-button", self._on_event, cmd_id=CMD_ID_EVENT, channel=self.channel,
        )
        await host.baichuan.subscribe_events()
        _LOGGER.info("subscribed to push events, waiting for button presses")
        return host

    async def stop(self) -> None:
        self._stop.set()
        if self.host is None:
            return
        try:
            self.host.baichuan.unregister_callback("rsb-button")
            await self.host.baichuan.unsubscribe_events()
            await self.host.logout()
        except Exception as exc:                       # best effort on shutdown
            _LOGGER.debug("error during shutdown: %s", exc)
        self.host = None

    async def run(self) -> None:
        """Subscribe and keep the subscription healthy until stopped."""
        await self.start()
        try:
            while not self._stop.is_set():
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=30)
                except asyncio.TimeoutError:
                    pass
                if self._stop.is_set():
                    break
                try:
                    assert self.host is not None
                    await self.host.baichuan.check_subscribe_events()
                except Exception as exc:
                    _LOGGER.warning("push subscription check failed: %s", exc)
        finally:
            await self.stop()

    # -- internals ----------------------------------------------------------
    def _on_event(self) -> None:
        """Called by reolink-aio (no args) after it has applied the new state."""
        assert self.host is not None
        visitor = self.host.visitor_detected(self.channel)
        if visitor and not self._visitor:
            self._fire()
        elif not visitor and self._visitor:
            _LOGGER.debug("visitor state cleared")
        self._visitor = visitor

    def _fire(self) -> None:
        now = time.monotonic()
        if now - self._last_press < self.debounce:
            _LOGGER.info("button pressed again within %.0fs, ignoring", self.debounce)
            return
        self._last_press = now
        _LOGGER.info("*** DOORBELL BUTTON PRESSED ***")
        result = self.on_press()
        if inspect.isawaitable(result):
            asyncio.get_running_loop().create_task(result)
