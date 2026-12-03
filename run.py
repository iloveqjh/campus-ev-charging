"""Run the campus charging service with standard-library Python."""

import argparse
from pathlib import Path
from sqlite3 import Error as SQLiteError

from server.http import DEFAULT_PORT, LOOPBACK, PROJECT_ROOT, create_server
from server.runtime import RuntimeConfig


def _port(value):
    try:
        port = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("端口须为 0 至 65535 的整数") from error
    if not 0 <= port <= 65535:
        raise argparse.ArgumentTypeError("端口须为 0 至 65535 的整数")
    return port


def main():
    parser = argparse.ArgumentParser(description="启动校园充电服务（默认本机演示）")
    parser.add_argument("--port", type=_port, default=DEFAULT_PORT, help="回环监听端口，默认 8765（0 表示自动分配）")
    parser.add_argument(
        "--db",
        type=Path,
        help="SQLite 数据库路径，默认按 EV_MODE 选择",
    )
    parser.add_argument(
        "--demo-device", choices=("instant", "delayed"), default="instant",
        help="本机模拟设备，默认即时确认，delayed 由运营工作台逐步发出模拟回执",
    )
    args = parser.parse_args()

    try:
        config = RuntimeConfig.from_env()
        delayed_demo = args.demo_device == "delayed"
        if config.mode == "school":
            filename = "campus-ev-school.sqlite3"
        elif delayed_demo:
            filename = "campus-ev-delayed.sqlite3"
        else:
            filename = "campus-ev.sqlite3"
        db_path = args.db if args.db is not None else PROJECT_ROOT / ".data" / filename
        server = create_server(db_path, args.port, config=config, delayed_demo=delayed_demo)
    except (OSError, SQLiteError, ValueError) as error:
        parser.exit(1, f"启动本机服务失败：{error}\n")
    with server:
        print(f"校园充电本地服务 http://{LOOPBACK}:{server.server_port}", flush=True)
        if config.mode == "school":
            print("校方运行模式 · 充电设备尚未接入", flush=True)
        elif delayed_demo:
            print("分步设备模拟 · 在运营工作台发出设备回执", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
