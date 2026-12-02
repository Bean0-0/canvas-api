import logging
import socket

import uvicorn

from .app import create_app, route_by_port
from .config import Settings


def _bind(host: str, port: int) -> socket.socket:
    family, kind, proto, _, address = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM,
                                                         flags=socket.AI_PASSIVE)[0]
    sock = socket.socket(family, kind, proto)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(address)
    return sock


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    settings = Settings.from_env()
    app = create_app(settings)
    sockets = [_bind(settings.host, settings.port)]
    if settings.public_port:
        # The public listener (MCP + OAuth only) is meant for a local HTTPS proxy such as Tailscale Funnel.
        sockets.append(_bind(settings.public_host, settings.public_port))
        app = route_by_port(app, app.state.public_app, settings.public_port)
        logging.getLogger(__name__).info("MCP endpoint: %s/mcp on %s:%s", settings.public_url,
                                         settings.public_host, settings.public_port)
    uvicorn.Server(uvicorn.Config(app, proxy_headers=False)).run(sockets=sockets)


if __name__ == "__main__":
    main()
