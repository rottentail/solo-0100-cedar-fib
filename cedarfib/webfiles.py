from pathlib import Path

WEB = Path(__file__).resolve().parent.parent / "web"
TYPES = {".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8",
         ".js": "text/javascript; charset=utf-8"}


def asset(path):
    name = "index.html" if path == "/" else path.removeprefix("/cedar-ui/")
    file = WEB / name
    if (path == "/" or path.startswith("/cedar-ui/")) and len(Path(name).parts) == 1 and file.suffix in TYPES and file.is_file():
        return TYPES[file.suffix], file.read_bytes()
    return None
