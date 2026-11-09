from substance_mcp_common.client import BridgeClient as CommonBridgeClient


class BridgeClient(CommonBridgeClient):
    def __init__(self, session=None):
        super().__init__("sampler", session=session)
