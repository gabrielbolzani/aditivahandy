import argparse
import atexit
import os
import signal
import threading

from .cameras import reap_inherited_children, register_shutdown
from .engine import Engine
from .updater import align_service_unit, confirm_pending_update
from .web import serve


def main() -> None:
    reap_inherited_children()
    confirm_pending_update()
    align_service_unit()
    parser = argparse.ArgumentParser(description="AditivaHandy, sem interface gráfica")
    parser.add_argument("--host", default=os.environ.get("HANDY_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("HANDY_PORT", "8787")))
    args = parser.parse_args()
    engine = Engine()
    register_shutdown(engine.stop)

    def _shutdown(signum, _frame) -> None:
        engine.stop()
        server = getattr(serve, "server", None)
        if server is not None:
            threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)
    atexit.register(engine.stop)
    try:
        engine.start()
        serve(engine, args.host, args.port)
    finally:
        engine.stop()


if __name__ == "__main__":
    main()
