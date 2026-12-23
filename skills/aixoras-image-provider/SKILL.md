---
name: aixoras-image-provider
description: AIXORAS async image generation skill for task-based image workflows. Use when generating or editing images through the api.aixoras.com gateway (doubao-seedream-4.0 by default, gpt-image-2 also supported), submitting async tasks to /images/generations/async or /images/edits/async (multipart), polling GET /images/tasks/{task_id} until completed, passing local vs remote reference images, or integrating the drama-factory pipeline's aixoras channel.
---

# AIXORAS Image Provider (async task API)

Use this skill to generate or edit images through the aixoras gateway. Unlike
OpenAI-style synchronous image APIs, aixoras is **task-based**: submit an async
task, then poll until it completes.

## Core Facts

- Base URL: `https://api.aixoras.com/v1`
- Auth header: `Authorization: Bearer <api_key>`
- Models: `doubao-seedream-4.0` (default), `gpt-image-2` also supported
- Endpoints:
  - Text-to-image (no local reference images): `POST /v1/images/generations/async` (JSON)
  - Image-to-image with **local** reference files: `POST /v1/images/edits/async` (multipart form;
    single image in field `image`, multiple in `image[]`)
  - Poll: `GET /v1/images/tasks/{task_id}`
- Task submit response contains `task_id` (or `id`).
- Poll result: `status` in `completed | succeeded | success` -> read `data[0].url`
  (download it) or `data[0].b64_json`; `failed | error` -> raise with `fail_reason`.
- Size: explicit `WxH` string (e.g. `1024x768`, `2048x2048`); an explicit `size`
  takes priority over `aspect_ratio`. drama-factory default config: `1024x768`.
- Optional `aspect_ratio` field (e.g. `16:9`) may be sent alongside `size`.
- Remote reference images (http/https/data-URI) can be passed in the JSON body as
  `input_images: [data_uri_or_url, ...]` even when using the multipart edits endpoint.

## Credentials

Stored separately in the project root `image_providers.json`:

```json
{
  "aixoras": {
    "base_url": "https://api.aixoras.com/v1",
    "api_key": "...",
    "model": "doubao-seedream-4.0",
    "size": "1024x768"
  }
}
```

- Environment variable fallback: `AIXORAS_API_KEY`.
- Never hardcode keys in code or docs.

## Minimal Python Pattern

```python
import base64, json, mimetypes, time
from pathlib import Path
import requests

BASE = "https://api.aixoras.com/v1"
KEY = "..."  # read from image_providers.json or AIXORAS_API_KEY
HEADERS = {"Authorization": f"Bearer {KEY}"}

def generate(prompt, ref_path=None, size="1024x768", model="doubao-seedream-4.0"):
    payload = {"model": model, "prompt": prompt, "size": size}
    if ref_path:  # local reference -> multipart edits/async
        p = Path(ref_path)
        mime = mimetypes.guess_type(str(p))[0] or "image/jpeg"
        form = {k: str(v) for k, v in payload.items()}
        with open(p, "rb") as f:
            r = requests.post(f"{BASE}/images/edits/async", timeout=300,
                              headers=HEADERS, data=form,
                              files={"image": (p.name, f, mime)})
    else:         # text-to-image -> JSON generations/async
        r = requests.post(f"{BASE}/images/generations/async", timeout=300,
                          headers=HEADERS, json=payload)
    r.raise_for_status()
    task_id = r.json().get("task_id") or r.json().get("id")

    deadline = time.time() + 600
    while time.time() < deadline:
        d = requests.get(f"{BASE}/images/tasks/{task_id}", timeout=30,
                         headers=HEADERS).json()
        status = str(d.get("status", "")).lower()
        if status in ("completed", "succeeded", "success"):
            item = (d.get("data") or (d.get("result") or {}).get("data"))[0]
            return base64.b64decode(item["b64_json"]) if item.get("b64_json") \
                else requests.get(item["url"], timeout=120).content
        if status in ("failed", "error"):
            raise RuntimeError(f"task failed: {d.get('fail_reason')}")
        time.sleep(3)
    raise TimeoutError(task_id)
```

## Retry / Polling Policy

- Poll every ~3s with a max timeout of ~600s; tolerate up to 3 consecutive poll
  errors (non-200 or network) before giving up.
- Retry task submission with exponential backoff + jitter on
  `408, 429, 500, 502, 503, 504, 520, 522, 524` and network errors.
- Task-level `failed` status is final — surface `fail_reason`, do not re-poll.

## Drama Factory Integration

- Channel selection: `--image-provider aixoras` on `scripts/pipeline_master_run.py`.
- Connectivity test: `python scripts/test_image_provider.py --provider aixoras --prompt "..." --aspect-ratio 16:9 --out out.png`
  (add `--refs img.jpg` to exercise the async edits path).
- Implementation reference: `drama_factory/image_providers.py` (`AixorasImageProvider`).
