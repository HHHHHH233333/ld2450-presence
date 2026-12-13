"""CLI entry point for the HLK-LD2450 Indoor Human Presence Monitoring Server."""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

from ld2450_presence.serial_worker import PresenceMonitorService
from ld2450_presence.server import PresenceHTTPServer


def run_server(
    host: str = "127.0.0.1",
    port: int = 8765,
    serial_port: str = "AUTO",
    baud: int = 256000,
    simulate: bool = False,
) -> int:
    data_dir = Path(__file__).resolve().parent / "data"
    service = PresenceMonitorService(
        data_dir=data_dir,
        mode="simulator" if simulate else "hardware",
        preferred_port=serial_port,
        baudrate=baud,
    )
    service.start()

    server = PresenceHTTPServer((host, port), service)
    print(
        f"HLK-LD2450 Presence Monitor listening on http://{host}:{port} "
        f"(mode={service.mode}, serial={service.preferred_port}@{service.baudrate})",
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        service.stop()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="HLK-LD2450 + CH340E Indoor Human Presence Monitor"
    )
    parser.add_argument("--host", default="127.0.0.1", help="HTTP bind host")
    parser.add_argument("--port", type=int, default=8765, help="HTTP listen port")
    parser.add_argument(
        "--serial-port",
        default="AUTO",
        help="Serial port (e.g., COM8 or AUTO for CH340 auto-detection)",
    )
    parser.add_argument(
        "--baud", type=int, default=256000, help="UART baud rate (default: 256000)"
    )
    parser.add_argument(
        "--simulate",
        action="store_true",
        help="Start in simulator mode instead of live CH340 hardware",
    )
    args = parser.parse_args()
    return run_server(
        host=args.host,
        port=args.port,
        serial_port=args.serial_port,
        baud=args.baud,
        simulate=args.simulate,
    )


if __name__ == "__main__":
    sys.exit(main())
