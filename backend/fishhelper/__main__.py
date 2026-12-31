import asyncio
import sys

import uvicorn


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    server = uvicorn.Server(uvicorn.Config(
        "fishhelper.app:create_app", factory=True, host="127.0.0.1", port=8765,
    ))
    asyncio.run(server.serve())
