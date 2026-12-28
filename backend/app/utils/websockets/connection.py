from urllib.parse import urlsplit

from fastapi import HTTPException, WebSocket, status


def ensure_same_origin(websocket: WebSocket) -> None:
    """Refuses a connection opened by a page of another site than the API's. A
    browser sends the session cookie along with one from a neighbouring
    subdomain, where a deployed application may be served, and lets the page read
    what it receives. A client other than a browser names no origin and passes."""
    origin = websocket.headers.get("origin")
    if origin is not None and urlsplit(origin).netloc != websocket.headers.get("host"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Connections from another site are refused",
        )


async def wait_for_disconnect(websocket: WebSocket) -> None:
    """Returns once the client has left or the API is stopping, ignoring whatever
    the client sends until then."""
    while (await websocket.receive())["type"] != "websocket.disconnect":
        pass
