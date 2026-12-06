"""CLI entrypoint for workbench-gateway."""

from __future__ import annotations

import argparse
import os
from collections.abc import Sequence

import uvicorn

from workbench_gateway.app import create_app
from workbench_gateway.config import load_gateway_config


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="workbench-gateway",
        description="Run the AI Workbench (Local-First Edition) stateless HTTPS gateway.",
    )
    parser.add_argument(
        "--config",
        default=None,
        help="Path to gateway.yaml (defaults to WORKBENCH_CONFIG_PATH or ./config/gateway.yaml).",
    )
    parser.add_argument(
        "--host",
        default=None,
        help="Override server bind host.",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="Override server bind port.",
    )
    parser.add_argument(
        "--log-level",
        default=None,
        help="Override log level (DEBUG, INFO, WARNING, ERROR).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.config:
        os.environ["WORKBENCH_CONFIG_PATH"] = args.config

    cfg = load_gateway_config(args.config)
    host = args.host or cfg.server.host
    port = args.port if args.port is not None else cfg.server.port
    log_level = (args.log_level or cfg.server.log_level).lower()

    app = create_app(config=cfg)
    uvicorn.run(app, host=host, port=port, log_level=log_level)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
