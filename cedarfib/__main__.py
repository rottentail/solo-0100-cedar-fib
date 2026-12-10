import argparse
import signal
import sys
from threading import Thread

from .errors import DamagedVolume
from .httpd import Server
from .jobs import Jobs
from .routes import Routes
from .schedules import Scheduler
from .volume import Volume


def main():
    parser = argparse.ArgumentParser(description="启动杉径转发表服务")
    parser.add_argument("--volume", default=".cedar-volume")
    parser.add_argument("--port", default=8741, type=int)
    parser.add_argument("--access-log", action="store_true")
    args = parser.parse_args()
    volume = None
    try:
        volume = Volume(args.volume)
        scheduler = Scheduler(volume)
    except (DamagedVolume, OSError, ValueError) as exc:
        print(f"卷启动失败：{exc}", file=sys.stderr)
        if volume is not None:
            volume.close()
        return 2
    jobs = Jobs(volume)
    scheduler.start()
    try:
        with Server(("127.0.0.1", args.port), Routes(volume, jobs, scheduler), args.access_log) as server:
            signal.signal(signal.SIGTERM, lambda *_: Thread(target=server.shutdown, daemon=True).start())
            print(f"杉径 http://127.0.0.1:{server.server_port}", flush=True)
            try:
                server.serve_forever(poll_interval=0.15)
            except KeyboardInterrupt:
                pass
    finally:
        scheduler.close()
        jobs.close()
        volume.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
