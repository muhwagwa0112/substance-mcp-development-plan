"""Painter client interface backed by the shared authenticated transport."""

from substance_mcp_common.client import BridgeClient as _BridgeClient


class BridgeClient(_BridgeClient):
    def __init__(self, session=None):
        super().__init__("painter", session)
