---
name: gptimg-image-provider
description: GPTIMG (haovio gpt-image-2) image generation skill for OpenAI-compatible images API workflows. Use when generating or editing images through the api.haovio.com gateway with the gpt-image-2 model, writing Python/curl examples for /images/generations and /images/edits (multipart), choosing supported sizes (1024x1024, 1536x1024, 1024x1536), handling sync b64_json/url responses, safety moderation errors, or integrating the drama-factory pipeline's gptimg channel.
---

# GPTIMG Image Provider (haovio gpt-image-2)

Use this skill to generate or edit images through the haovio OpenAI-images-compatible gateway with the `gpt-image-2` model.

## Core Facts

- Base URL: `https://api.haovio.com/v1`
- Auth header: `Authorization: Bearer <api_key>`
- Model: `gpt-image-2`
- API style: OpenAI Images API (synchronous)
  - Text-to-image: `POST /v1/images/generations` (JSON body)
  - Image-to-image (with reference images): `POST /v1/images/edits` (multipart form)
- Response: `data[0].b64_json` (preferred) or `data[0].url` — handle both.
- Supported sizes: `1024x1024`, `1536x1024` (landscape), `1024x1536` (portrait)
- Aspect-ratio mapping used by drama-factory:
  - `16:9` / `4:3` / `3:2` / `21:9` -> `1536x1024`
  - `9:16` / `3:4` / `2:3` -> `1024x1536`
  - `1:1` -> `1024x1024`

## Credentials

Keys are stored separately from code, in the project root `image_providers.json`:

```json
{
  "gptimg": {
    "base_url": "https://api.haovio.com/v1",
    "api_key": "sk-...",
    "model": "gpt-image-2",
    "size": "auto"
  }
}
```

- `size: "auto"` maps from the requested aspect ratio (table above); a fixed `WxH` overrides it.
- Environment variable fallback: `GPTIMG_API_KEY`.
- Never hardcode keys in code or docs.

## Known Behaviors (verified in drama-factory production use)

1. **Size occasionally ignored on edits**: with reference images attached, the gateway
   sometimes follows the first reference image's orientation and returns a portrait
   image even when `size=1536x1024` was sent. Defensive pattern: check the returned
   image orientation, retry once with an explicit hard constraint appended to the
   prompt (e.g. "画面必须是横屏宽幅构图，宽度必须明显大于高度，严禁竖版构图"),
   then fall back to a center-crop/resize to the target size.
2. **Safety moderation**: the gateway can reject edits with
   `HTTP 400 {"error":{"code":"moderation_blocked", ... "safety_violations":[...]}}`.
   Treat as non-retryable for the same prompt; soften/adjust the prompt instead.
3. **Multi-reference fallback**: if a multi-image `image[]` submission is rejected
   with an HTTP 4xx, retry with only the first reference image in the `image` field.

## Minimal Python Pattern

```python
import base64
import requests

BASE = "https://api.haovio.com/v1"
KEY = "..."  # read from image_providers.json or GPTIMG_API_KEY
HEADERS = {"Authorization": f"Bearer {KEY}"}

# Text-to-image (sync)
r = requests.post(f"{BASE}/images/generations", timeout=300,
                  headers=HEADERS,
                  json={"model": "gpt-image-2", "prompt": "一只玻璃质感的蓝色机械鸟",
                        "size": "1536x1024"})
r.raise_for_status()
item = r.json()["data"][0]
img = base64.b64decode(item["b64_json"]) if item.get("b64_json") else \
      requests.get(item["url"], timeout=120).content

# Image-to-image (multipart, single reference)
files = {"image": ("ref.jpg", open("ref.jpg", "rb"), "image/jpeg")}
r = requests.post(f"{BASE}/images/edits", timeout=300, headers=HEADERS,
                  files=files,
                  data={"model": "gpt-image-2", "prompt": "保持画风，改成夜景",
                        "size": "1536x1024"})
```

## Retry Policy

Retry with exponential backoff + jitter on `408, 429, 500, 502, 503, 504, 520, 522, 524`
and network errors (ConnectionError / Timeout / ChunkedEncodingError).
Do not retry `400 moderation_blocked`.

## Drama Factory Integration

- Channel selection: `--image-provider gptimg` on `scripts/pipeline_master_run.py`.
- Connectivity test: `python scripts/test_image_provider.py --provider gptimg --prompt "..." --aspect-ratio 16:9 --out out.png`
  (add `--refs img.jpg` to exercise the edits path).
- Implementation reference: `drama_factory/image_providers.py` (`GptImageProvider`),
  which includes the orientation guard (retry + center-crop fallback) described above.
