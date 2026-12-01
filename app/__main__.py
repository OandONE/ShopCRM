"""Run ShopCRM using the settings from app/data/config.json"""

import uvicorn

from .main import (
    SERVER_HOST,
    SERVER_LOG_LEVEL,
    SERVER_PORT,
    SERVER_RELOAD,
    app,
)


if __name__ == "__main__":
    uvicorn.run(
        "app.main:app" if SERVER_RELOAD else app,
        host=SERVER_HOST,
        port=SERVER_PORT,
        reload=SERVER_RELOAD,
        log_level=SERVER_LOG_LEVEL,
    )
