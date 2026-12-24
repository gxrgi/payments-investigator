"""Run the API with a private Postgres kept in backend/.localdb (nothing to install)."""
import os
from pathlib import Path

import pgserver
import uvicorn

if __name__ == "__main__":
    env_file = Path(__file__).parent / ".env"
    if env_file.exists():
        for line in env_file.read_text().splitlines():
            name, sep, value = line.partition("=")
            if sep and not name.lstrip().startswith("#"):
                os.environ.setdefault(name.strip(), value.strip().strip("\"'"))
    server = pgserver.get_server(Path(__file__).parent / ".localdb")
    os.environ["DATABASE_URL"] = server.get_uri()
    uvicorn.run("app.main:app", host="127.0.0.1", port=8000, timeout_graceful_shutdown=3,
                app_dir=str(Path(__file__).parent))
