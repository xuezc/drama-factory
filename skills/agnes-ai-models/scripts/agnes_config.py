#!/usr/bin/env python3
"""Shared config loader for Agnes AI skill scripts.

Configuration is stored in a JSON config file instead of relying on
environment variables. Default location: ``agnes.config.json`` in the
current working directory (scripts must be run from the directory that
contains the file). An absolute or relative path can be selected with
the ``AGNES_CONFIG`` environment variable.

File format:

    {
      "api_key": "your_api_key_here",
      "base_url": "https://apihub.agnes-ai.com/v1"
    }

Resolution order (highest first):

1. ``AGNES_API_KEY`` / ``AGNES_BASE_URL`` environment variables
2. The JSON config file (``AGNES_CONFIG`` overrides the default path)
3. Built-in default base URL

Usage from other scripts in this directory:

    from agnes_config import load_config

    config = load_config()
    client = OpenAI(api_key=config["api_key"], base_url=config["base_url"])
"""

import json
import os
from pathlib import Path

DEFAULT_BASE_URL = "https://apihub.agnes-ai.com/v1"

CONFIG_PATH = (
    Path(os.environ.get("AGNES_CONFIG"))
    if os.environ.get("AGNES_CONFIG")
    else Path("agnes.config.json")
)


def load_config() -> dict:
    """Return {"api_key", "base_url", "source"} for the Agnes API.

    ``source`` names where each value came from: ``env``, ``config``,
    or ``default``. Raises FileNotFoundError if a config file is
    referenced but missing, and ValueError if it is not valid JSON.
    """
    file_values = {}
    if CONFIG_PATH.exists():
        with open(CONFIG_PATH, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError(f"Config file must contain a JSON object: {CONFIG_PATH}")
        file_values = data

    api_key = os.environ.get("AGNES_API_KEY") or file_values.get("api_key") or ""
    base_url = (
        os.environ.get("AGNES_BASE_URL")
        or file_values.get("base_url")
        or DEFAULT_BASE_URL
    )

    return {
        "api_key": api_key,
        "base_url": base_url.rstrip("/"),
        "source": {
            "api_key": "env" if os.environ.get("AGNES_API_KEY") else "config",
            "base_url": "env" if os.environ.get("AGNES_BASE_URL") else "config",
        },
    }


def require_api_key() -> dict:
    """load_config() that fails with a readable message when no key is set."""
    config = load_config()
    if not config["api_key"]:
        print(
            "Agnes API key is not configured.\n"
            f"Edit the config file and set \"api_key\": {CONFIG_PATH}",
            file=sys.stderr,
        )
        raise SystemExit(2)
    return config


if __name__ == "__main__":
    import sys

    try:
        current = load_config()
    except FileNotFoundError:
        print(f"Config file not found: {CONFIG_PATH}", file=sys.stderr)
        raise SystemExit(2)
    except json.JSONDecodeError as exc:
        print(f"Config file is not valid JSON: {CONFIG_PATH} ({exc})", file=sys.stderr)
        raise SystemExit(2)

    print(f"config file : {CONFIG_PATH}")
    print(f"base_url    : {current['base_url']} (from {current['source']['base_url']})")
    key = current["api_key"]
    print(f"api_key     : {key[:4]}...{key[-4:]} (from {current['source']['api_key']})" if key else "api_key     : NOT SET")
