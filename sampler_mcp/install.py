"""Install Sampler's separate Python/QML plugin and optional stdio entry."""
from substance_mcp_common.install import installer_main


def loader_files():
    from sampler_mcp_host.loader_files import loader_files as payload
    names = {"SamplerBridge.py": "MCPNext.py", "SamplerBridge.qml": "MCPNext.qml",
             "SamplerBridge.svg": "MCPNext.svg", "startup.py": "bootstrap.py"}
    return {names.get(name, name): value for name, value in payload().items()}


def main():
    installer_main("sampler", loader_files())


if __name__ == "__main__":
    main()
