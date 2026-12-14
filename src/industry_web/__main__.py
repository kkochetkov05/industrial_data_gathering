import argparse
import errno
import signal
import sys
import tempfile
import webbrowser
from pathlib import Path

from waitress import create_server
from industry_store.source_slices import MAX_ZIP
from .app import create_app


def main():
    parser = argparse.ArgumentParser(description="Локальное приложение НИР")
    parser.add_argument("--project-dir", required=True, type=Path)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    signal.signal(signal.SIGINT, signal.default_int_handler)
    signal.signal(signal.SIGTERM, signal.default_int_handler)

    root = args.project_dir.resolve()
    app = create_app(root)
    tempfile.tempdir = str(root / "var/tmp")
    try:
        server = create_server(app, host="127.0.0.1", port=args.port, max_request_body_size=MAX_ZIP)
    except OSError as error:
        if error.errno == errno.EADDRINUSE:
            parser.exit(1, f"Порт {args.port} занят. Откройте уже запущенное приложение или укажите --port 0.\n")
        raise

    try:
        url = f"http://127.0.0.1:{server.effective_port}/"
        print(url, flush=True)
        if not args.no_browser:
            webbrowser.open(url)
        server.run()
    except KeyboardInterrupt:
        pass
    finally:
        server.close()
    print("Сервер остановлен.", file=sys.stderr, flush=True)


if __name__ == "__main__":
    main()
