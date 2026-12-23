"""The login tokens of one entry while several threads can renew them.

Free of Home Assistant imports. It is a module of its own because some callers
import the package a second time as ``xpeng.__init__``: state kept there would
exist twice, and so would the lock.
"""

from __future__ import annotations

import threading
from typing import Any, Callable


class LoginState:
    """The refresh lock of an entry, and the tokens the entry may not hold yet."""

    def __init__(self) -> None:
        #: Held around each token refresh and each mint. Both block on the
        #: network, so only executor and timer threads may take it.
        self.lock = threading.RLock()
        #: Called with renewed tokens, on the thread that renewed them.
        self.save: Callable[[dict[str, Any]], None] | None = None
        self._renewed: dict[str, dict[str, Any]] = {}

    def replace(self, old: dict[str, Any], new: dict[str, Any]) -> None:
        """Remember that *new* replaced *old*."""
        self._renewed.pop(new["accessToken"], None)
        if new["accessToken"] == old.get("accessToken"):
            return
        self._renewed[old.get("accessToken", "")] = new
        while len(self._renewed) > 4:
            self._renewed.pop(next(iter(self._renewed)))

    def adopt(self, tokens: dict[str, Any]) -> None:
        """Take *tokens* as they are: XPENG accepted them just now."""
        self._renewed.pop(tokens["accessToken"], None)

    def newest(self, tokens: dict[str, Any]) -> dict[str, Any]:
        """The tokens that replaced *tokens*, or *tokens* when none did."""
        while renewed := self._renewed.get(tokens.get("accessToken", "")):
            tokens = renewed
        return tokens


_STATES: dict[str, LoginState] = {}


def login_state(entry_id: str) -> LoginState:
    """The one state of this entry. It outlives a reload of the entry."""
    return _STATES.setdefault(entry_id, LoginState())


def forget_login_state(entry_id: str) -> None:
    """Drop the state of a removed entry."""
    _STATES.pop(entry_id, None)
