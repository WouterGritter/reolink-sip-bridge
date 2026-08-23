# SPDX-FileCopyrightText: 2026 Wouter Gritter
# SPDX-License-Identifier: GPL-3.0-or-later
"""Thin wrapper around the Reolink HTTP CGI API.

reolink-aio does this too, but for probing and for the handful of commands the
bridge needs it is clearer to talk to /cgi-bin/api.cgi directly.
"""
from __future__ import annotations

import logging
from typing import Any

import requests

_LOGGER = logging.getLogger(__name__)


class ReolinkApiError(RuntimeError):
    pass


class ReolinkApi:
    def __init__(self, host: str, username: str, password: str, port: int = 80,
                 timeout: float = 10.0):
        self.base = f"http://{host}:{port}/cgi-bin/api.cgi"
        self.username, self.password = username, password
        self.timeout = timeout
        self.token = ""
        self._session = requests.Session()

    def login(self) -> str:
        body = [{
            "cmd": "Login",
            "action": 0,
            "param": {"User": {"userName": self.username, "password": self.password}},
        }]
        data = self._post("Login", body, authenticated=False)
        try:
            self.token = data[0]["value"]["Token"]["name"]
        except (KeyError, IndexError, TypeError) as exc:
            raise ReolinkApiError(f"login failed: {data}") from exc
        _LOGGER.debug("logged in, token=%s", self.token)
        return self.token

    def logout(self) -> None:
        if not self.token:
            return
        try:
            self._post("Logout", [{"cmd": "Logout", "action": 0, "param": {}}])
        except Exception:
            pass
        self.token = ""

    def command(self, cmd: str, action: int = 0, param: dict | None = None) -> Any:
        body = [{"cmd": cmd, "action": action, "param": param or {}}]
        return self._post(cmd, body)

    def _post(self, cmd: str, body: list[dict], authenticated: bool = True) -> Any:
        params = {"cmd": cmd}
        if authenticated:
            if not self.token:
                self.login()
            params["token"] = self.token
        response = self._session.post(self.base, params=params, json=body,
                                      timeout=self.timeout)
        response.raise_for_status()
        data = response.json()
        if isinstance(data, list) and data and data[0].get("code", 0) != 0:
            detail = data[0].get("error", data[0])
            raise ReolinkApiError(f"{cmd} failed: {detail}")
        return data

    def __enter__(self) -> "ReolinkApi":
        self.login()
        return self

    def __exit__(self, *exc) -> None:
        self.logout()
