# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-PackageHomePage: https://github.com/noon92/pushraker
# SPDX-FileCopyrightText: Copyright (c) 2026 @noon92

"""Who may change something: Pushraker's own page, a program, never a page
of another site open in the same browser.

A browser sends a request to any address a page asks it to, from the user's
trusted network: another site's page can post a form to a printer's
Moonraker (older Moonrakers answer it; current ones refuse it themselves).
It can't read an answer. So:

- Pushraker's page sends a key with every request that changes something
  (the "pk" argument). It is made anew at each start and handed out only in
  an answer the other site can't read (status).
- A request without the key is taken where the browser itself says it is
  from this address (Origin), and from a program that isn't a browser
  (curl, a script): so a page opened before an update, and whatever was
  written against the endpoints, keep working.
- Anything else is refused with 428; the page then reads the key again and
  repeats the request (Moonraker started again since: a new key).

G-code and the incoming webhooks have their own ways in."""

from __future__ import annotations

import hmac
import secrets
import sys
from typing import Any, Mapping, Optional, Tuple

ARG = "pk"
KEY = secrets.token_urlsafe(24)
REFUSED = 428       # (403 is Moonraker's "log in": the page asks for a key)
READS = ("GET", "HEAD", "OPTIONS")


def has_key(value: Any) -> bool:
    return isinstance(value, str) and hmac.compare_digest(
        value.encode("utf-8", "replace"), KEY.encode("ascii"))


def _host(value: Any) -> str:
    return str(value or "").split("://", 1)[-1].strip().lower()


def from_here(headers: Mapping[str, Any], host: Any = None) -> bool:
    """Whether a request without the key may change something, by what
    its browser says of it: sent by a page of this same address, or not by
    a browser at all. host: the address it was sent to (else its Host)."""
    origin = headers.get("Origin")
    site = str(headers.get("Sec-Fetch-Site") or "").strip().lower()
    if site == "cross-site":
        return False
    if origin:
        # ("null": a page that hides where it's from, as a sandboxed
        # frame on any site does; never one of ours)
        # (X-Forwarded-Host: behind a web server that puts its own name
        # in Host. A form or a plain request of another site can't set it)
        here = {_host(host if host is not None else headers.get("Host")),
                _host(headers.get("X-Forwarded-Host"))} - {""}
        return origin != "null" and _host(origin) in here
    if site:
        return site in ("same-origin", "none")
    # Neither: a program, or a browser too old to say where a request is
    # from. A browser isn't taken at its word
    # (PowerShell calls itself Mozilla too)
    agent = str(headers.get("User-Agent") or "").lower()
    return "mozilla" not in agent or "powershell/" in agent


# Moonraker's own ways in that no browser has: another part of Moonraker,
# and its MQTT client. Their requests look like HTTP ones, so each is known
# by the object up the calls that handles it
NOT_BROWSERS = ("InternalTransport", "MQTTClient")


def _found() -> Tuple[Optional[Any], bool]:
    """The HTTP request (tornado's, with its headers) behind the call
    Moonraker is making, and whether it came one of the NOT_BROWSERS ways.
    Moonraker hands an endpoint the arguments only, so both are looked for
    up the calls that led here (the same in every Moonraker from 2021 on:
    tests/test_security.py). A websocket's is the GET that opened it."""
    inside = False
    try:
        frame = sys._getframe(1)
        for _ in range(64):
            frame = frame.f_back        # type: ignore[assignment]
            if frame is None:
                break
            owner = frame.f_locals.get("self")
            if type(owner).__name__ in NOT_BROWSERS:
                inside = True
            req = getattr(owner, "request", None)
            if req is not None and hasattr(req, "headers") \
                    and hasattr(req, "method"):
                return req, inside
    except Exception:
        return None, False
    return None, inside


def _came_by(action: str) -> Tuple[Optional[Any], bool]:
    """How a request came to the endpoint Moonraker is calling: the HTTP
    request, or whether it came one of the NOT_BROWSERS ways. (None,
    False): its websocket or Unix socket, or not to be found."""
    req, inside = _found()
    if req is None:
        return None, inside
    # (a websocket's own request is the GET that opened it; Moonraker
    # checks where that is from itself)
    if str(req.method).upper() == "GET" != action:
        return None, inside
    return req, False


def allowed(web_request: Any) -> bool:
    """Whether Moonraker's request may change something (on a printer).
    Takes the key out of its arguments."""
    try:
        action = str(web_request.get_action()).upper()
        args = web_request.get_args()
    except AttributeError:
        action, args = "", None
    key = args.pop(ARG, None) if isinstance(args, dict) else None
    if action in READS or has_key(key):
        return True
    req, inside = _came_by(action)
    if req is not None:
        return from_here(req.headers)
    if inside:
        return True
    # Not over HTTP as far as can be seen: Moonraker's websocket has a
    # connection; without one it is HTTP all the same, and unseen.
    # (get_connection: its name before 2023)
    connection = getattr(web_request, "get_client_connection", None) or \
        getattr(web_request, "get_connection", None)
    try:
        return connection is not None and connection() is not None
    except Exception:
        return False
