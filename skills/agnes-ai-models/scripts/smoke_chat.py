#!/usr/bin/env python3
"""Smoke test for Agnes AI chat completions.

Set your API key in the JSON config file (agnes.config.json in the
current working directory):

    {
      "api_key": "your_api_key_here",
      "base_url": "https://apihub.agnes-ai.com/v1"
    }

Optionally select a regional route by editing "base_url", e.g. the
China service:

    "base_url": "https://api.agnes-ai.cn/v1"

Then run:

    python scripts/smoke_chat.py

Environment variables AGNES_API_KEY / AGNES_BASE_URL still take
precedence when set.
"""

import sys
from pathlib import Path

from openai import OpenAI

sys.path.insert(0, str(Path(__file__).resolve().parent))
from agnes_config import CONFIG_PATH, load_config  # noqa: E402


def main() -> int:
    try:
        config = load_config()
    except FileNotFoundError:
        print(f"Config file not found: {CONFIG_PATH}", file=sys.stderr)
        return 2
    except ValueError as exc:
        print(f"Invalid config file: {exc}", file=sys.stderr)
        return 2

    if not config["api_key"]:
        print(
            f'Agnes API key is not configured. Edit "{CONFIG_PATH}" '
            'and set "api_key".',
            file=sys.stderr,
        )
        return 2

    print(f"Using config file: {CONFIG_PATH}", file=sys.stderr)
    print(f"Using base_url={config['base_url']}", file=sys.stderr)

    client = OpenAI(
        api_key=config["api_key"],
        base_url=config["base_url"],
    )

    response = client.chat.completions.create(
        model="agnes-2.5-flash",
        messages=[
            {
                "role": "user",
                "content": "Reply with one short sentence confirming the Agnes AI API works.",
            }
        ],
    )
    print(response.choices[0].message.content)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
