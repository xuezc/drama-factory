"""Agnes AI 客户端。

按 agnes-ai-models 技能实现：
- 文本/工具调用：agnes-2.5-flash  ->  POST /v1/chat/completions（OpenAI 兼容）
- 图像生成/编辑：agnes-image-2.1-flash -> POST /v1/images/generations（或 images/edits）
- 视频生成：agnes-video-v2.0  ->  POST /v1/videos + 轮询 GET /agnesapi?video_id=<VIDEO_ID>
- 408/429/5xx 指数退避重试
"""
from __future__ import annotations

import base64
import io
import json
import mimetypes
import random
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any, Callable, Optional

import requests

from .config import load_agnes_config

RETRY_STATUS = {408, 429, 500, 502, 503, 504, 520, 522, 524}
# 503 往往是"image queue is full / video queue full"排队限流，等待较长
QUEUE_FULL_WAIT = 45.0
# 多 key 轮转：命中 429 free-tier 限流的 key 冷却时长（用户指令 2026-10-07：每个 key 都是 2 分钟）
KEY_COOLDOWN_429 = 120.0
NETWORK_ERRORS = (
    requests.exceptions.ConnectionError,
    requests.exceptions.Timeout,
    requests.exceptions.ChunkedEncodingError,
)


def _jitter(base: float) -> float:
    """退避等待加 0~30% 抖动，避免并发重试同时打到网关。"""
    return base * (1.0 + random.random() * 0.3)


def _is_queue_full(resp) -> bool:
    try:
        body = resp.text or ""
        low = body.lower()
        return "queue is full" in low or "queue full" in low or "busy" in low
    except Exception:
        return False


def _compress_img_bytes(raw_bytes: bytes, max_side: int = 768, quality: int = 85) -> bytes:
    try:
        from PIL import Image
        import io
        img = Image.open(io.BytesIO(raw_bytes))
        w, h = img.size
        if max(w, h) > max_side:
            if w >= h:
                new_w = max_side
                new_h = int(h * (max_side / w))
            else:
                new_h = max_side
                new_w = int(w * (max_side / h))
            img = img.resize((new_w, new_h), Image.Resampling.LANCZOS)
        if img.mode != "RGB":
            img = img.convert("RGB")
        out = io.BytesIO()
        img.save(out, format="JPEG", quality=quality)
        return out.getvalue()
    except Exception:
        return raw_bytes


def _to_data_url(image: str) -> str:
    """把本地路径 / http url / 裸 base64 统一转成 data URL。"""
    if image.startswith("data:"):
        return image
    if image.startswith("http://") or image.startswith("https://"):
        sess = requests.Session()
        sess.trust_env = False
        for attempt in range(3):
            resp = sess.get(image, timeout=60)
            if resp.status_code == 200:
                raw = resp.content
                if len(raw) > 150 * 1024:
                    raw = _compress_img_bytes(raw, max_side=768, quality=85)
                    mime = "image/jpeg"
                else:
                    mime = resp.headers.get("Content-Type", "image/jpeg").split(";")[0]
                b64 = base64.b64encode(raw).decode()
                return f"data:{mime};base64,{b64}"
            time.sleep(1 + attempt)
        raise RuntimeError(f"下载参考图失败: {image}")
    p = Path(image)
    if p.exists():
        raw = p.read_bytes()
        if len(raw) > 150 * 1024:
            raw = _compress_img_bytes(raw, max_side=768, quality=85)
            mime = "image/jpeg"
        else:
            mime = mimetypes.guess_type(str(p))[0] or "image/jpeg"
        b64 = base64.b64encode(raw).decode()
        return f"data:{mime};base64,{b64}"
    # 视为裸 base64
    return f"data:image/jpeg;base64,{image}"


class AgnesClient:
    """Agnes OpenAI 兼容网关客户端（文本 / 图像 / 视频）。"""

    def __init__(self, config: Optional[dict] = None):
        cfg = config or load_agnes_config()
        self.api_key: str = cfg["api_key"]
        self.base_url: str = cfg["base_url"].rstrip("/")
        self.settings = cfg["settings"]
        self.session = requests.Session()
        self.session.trust_env = False
        # 强制走本地代理（遵循 agnes-network-must-use-local-proxy 规范）
        self.session.proxies.update({
            "http": "http://127.0.0.1:7897",
            "https": "http://127.0.0.1:7897"
        })
        self.session.headers.update(
            {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}
        )
        # 多 key 轮转池（2026-10-07 写入框架）：cfg.api_keys 提供多把 key 时，视频阶段
        # 在 429 free-tier 限流/queue-full 时自动换 key 重试；被限流 key 冷却 120 秒
        # （用户指令：每个 key 都是 2 分钟）。单 key 配置行为与旧版完全一致。
        pool: list[str] = []
        for k in (cfg.get("api_keys") or []):
            k = (k or "").strip()
            if k and k not in pool:
                pool.append(k)
        if self.api_key and self.api_key not in pool:
            pool.insert(0, self.api_key)
        self._key_pool: list[str] = pool or [self.api_key]
        self._key_idx: int = 0
        self._busy: set = set()
        self._cooldown_until: dict = {}
        self._pool_lock = threading.Lock()
        self._key_submit_locks: dict[str, threading.Lock] = {}
        self._key_submit_locks_guard = threading.Lock()
        self._last_key_submit_times: dict[str, float] = {}

    def _get_key_submit_lock(self, key_name: str) -> threading.Lock:
        with self._key_submit_locks_guard:
            if key_name not in self._key_submit_locks:
                self._key_submit_locks[key_name] = threading.Lock()
            return self._key_submit_locks[key_name]

    # ───────────────────── key 轮转池 ─────────────────────

    def acquire_key(self) -> str:
        """从 key 池检出一把可用 key（线程安全）。

        跳过在用（busy）与冷却中的 key，轮转取用；全部忙碌/冷却时阻塞休眠，
        直到最早空闲的 key 可用（冷却上限即 KEY_COOLDOWN_429）。
        """
        while True:
            wait = 5.0
            with self._pool_lock:
                now = time.time()
                n = len(self._key_pool)
                for i in range(n):
                    k = self._key_pool[(self._key_idx + i) % n]
                    if k not in self._busy and self._cooldown_until.get(k, 0) <= now:
                        self._busy.add(k)
                        self._key_idx = (self._key_idx + i + 1) % n
                        return k
                not_busy_cooling = [self._cooldown_until.get(k, 0) for k in self._key_pool if k not in self._busy]
                if not_busy_cooling:
                    earliest = min(not_busy_cooling)
                    wait = min(30.0, max(1.0, earliest - now))
                    print(f"[pipeline] 全部 key 忙碌/冷却中，最早解锁需等待 {int(max(1, earliest - now))}s…", flush=True)
                else:
                    wait = 5.0
            time.sleep(wait)

    def release_key(self, key: str) -> None:
        """归还检出的 key。"""
        with self._pool_lock:
            self._busy.discard(key)

    def switch_key(self, old_key: str, cooldown_seconds: float) -> str:
        """释放旧 key 并标记冷却（移出 busy 并记录 cooldown），原子检出下一把可用 key。"""
        with self._pool_lock:
            self._busy.discard(old_key)
            self._cooldown_until[old_key] = time.time() + cooldown_seconds
        return self.acquire_key()

    def _mark_cooldown(self, key: str, seconds: float) -> None:
        with self._pool_lock:
            self._cooldown_until[key] = time.time() + seconds

    # ───────────────────────── 基础请求 ─────────────────────────

    def _post(self, path: str, payload: dict, timeout: int = 600, key=None) -> dict:
        """POST 请求。key 为一元素列表（holder）时启用多 key 轮转：
        429 把当前 key 冷却 120s 后立即换下一把 key 重试，queue-full 换 key 短歇；
        成功后把实际使用的 key 写回 holder[0]（视频轮询必须同账号同 key）。
        key 为 None/字符串时保持旧版单 key 重试行为。"""
        url = f"{self.base_url}{path}"
        holder = key if isinstance(key, list) else None
        current: Optional[str] = holder[0] if holder is not None else None
        delay = 5.0
        last_err: Optional[str] = None
        attempts = 200 if holder is not None else 8
        for attempt in range(attempts):
            headers = {"Authorization": f"Bearer {current}"} if current else None
            try:
                resp = self.session.post(url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                                         timeout=timeout, headers=headers)
            except NETWORK_ERRORS as e:
                # 网络层异常（超时/断连/TLS 抖动）与 5xx 同等对待：退避重试，
                # 而非直接失败。生成类 POST 重试等价于重新提交任务，无副作用。
                last_err = f"网络异常 {type(e).__name__}: {str(e)[:300]}"
                time.sleep(_jitter(min(60.0, delay)))
                delay *= 1.5
                continue
            if resp.status_code == 200:
                return resp.json()
            last_err = f"HTTP {resp.status_code}: {resp.text[:500]}"
            if resp.status_code in RETRY_STATUS:
                if holder is not None and resp.status_code == 429:
                    # 429 free-tier 限流：释放旧 key 进入冷却 120s（用户指令：每个 key 都是 2 分钟），切换到下一把可用 key
                    if current:
                        print(f"[pipeline] Key ****{current[-6:]} 命中 429 限流，进入冷却 120s，轮转切换…", flush=True)
                        holder[0] = self.switch_key(current, KEY_COOLDOWN_429)
                    else:
                        holder[0] = self.acquire_key()
                    current = holder[0]
                    continue
                if holder is not None and _is_queue_full(resp):
                    # 排队满是账号级队列：释放旧 key 冷却 10s 后换下一把 key（不同账号队列互不竞争）
                    if current:
                        print(f"[pipeline] Key ****{current[-6:]} 服务端队列满(503)，短歇 10s 换 key…", flush=True)
                        holder[0] = self.switch_key(current, 10.0)
                    else:
                        holder[0] = self.acquire_key()
                    current = holder[0]
                    time.sleep(_jitter(10.0))
                    continue
                # 429 限流与排队满（503 queue full）等待更长；其余退避，均加抖动
                if _is_queue_full(resp):
                    wait = QUEUE_FULL_WAIT
                elif resp.status_code == 429:
                    wait = 25.0
                else:
                    wait = min(60.0, delay)
                time.sleep(_jitter(wait))
                delay *= 1.5
                continue
            raise RuntimeError(f"Agnes 请求失败 {url} -> {last_err}")
        raise RuntimeError(f"Agnes 请求重试耗尽 {url} -> {last_err}")

    def _get(self, url: str, timeout: int = 60, key: Optional[str] = None) -> dict:
        """GET 轮询。视频任务的轮询必须携带提交该任务的同一把 key（任务归属账号）。"""
        headers = {"Authorization": f"Bearer {key}"} if key else None
        for attempt in range(6):
            try:
                resp = self.session.get(url, timeout=timeout, headers=headers)
                if resp.status_code == 429:
                    time.sleep(_jitter(8.0 * (attempt + 1)))
                    continue
                if resp.status_code != 200:
                    raise RuntimeError(f"Agnes GET 失败 {url} -> HTTP {resp.status_code}: {resp.text[:300]}")
                return resp.json()
            except RuntimeError:
                raise
            except Exception as e:
                if attempt == 5:
                    raise
                time.sleep(_jitter(3.0 * (attempt + 1)))
        raise RuntimeError(f"Agnes GET 失败 {url} 超出重试次数")

    # ───────────────────────── 文本 / 工具调用 ─────────────────────────

    def chat(
        self,
        messages: list[dict],
        tools: Optional[list[dict]] = None,
        model: Optional[str] = None,
        temperature: Optional[float] = None,
        max_output_tokens: Optional[int] = None,
        stream_callback: Optional[Callable[[str, str], None]] = None,
        timeout: int = 600,
        retries: int = 3,
    ) -> dict:
        """调用 chat/completions。

        stream_callback(kind, delta) 在 kind in {"reasoning","content"} 时被回调（流式增量）。
        返回 {"text", "reasoning", "tool_calls": [{id,name,arguments}], "usage"}。
        网络异常 / 429 / 5xx 自动退避重试（重新发起整次请求，丢弃上次的不完整输出）；
        短促的视觉质检类调用可通过 timeout=180 等更小超时避免长时间挂起。
        """
        payload: dict[str, Any] = {"model": model or self.settings.text_model, "messages": messages, "stream": True}
        if tools:
            payload["tools"] = [{"type": "function", "function": t} for t in tools]
            payload["tool_choice"] = "auto"
        if temperature is not None:
            payload["temperature"] = temperature
        if max_output_tokens:
            payload["max_tokens"] = max_output_tokens

        attempts = max(1, retries)
        last_err: Optional[str] = None
        for attempt in range(attempts):
            text_parts: list[str] = []
            reasoning_parts: list[str] = []
            tool_calls: dict[int, dict] = {}
            usage = None
            try:
                resp = self.session.post(f"{self.base_url}/chat/completions", data=json.dumps(payload, ensure_ascii=False).encode("utf-8"), timeout=timeout, stream=True)
                if resp.status_code != 200:
                    last_err = f"HTTP {resp.status_code}: {resp.text[:500]}"
                    if resp.status_code in RETRY_STATUS and attempt < attempts - 1:
                        if _is_queue_full(resp):
                            wait = QUEUE_FULL_WAIT
                        elif resp.status_code == 429:
                            wait = 25.0
                        else:
                            wait = 5.0 * (attempt + 1)
                        time.sleep(_jitter(wait))
                        continue
                    raise RuntimeError(f"Agnes chat 失败 -> {last_err}")

                for raw in resp.iter_lines(decode_unicode=False):
                    if not raw:
                        continue
                    line = raw.decode("utf-8", errors="replace")
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data)
                    except json.JSONDecodeError:
                        continue
                    usage = chunk.get("usage", usage)
                    for choice in chunk.get("choices", []):
                        delta = choice.get("delta") or {}
                        rc = delta.get("reasoning_content")
                        if rc:
                            reasoning_parts.append(rc)
                            if stream_callback:
                                stream_callback("reasoning", rc)
                        content = delta.get("content")
                        if content:
                            text_parts.append(content)
                            if stream_callback:
                                stream_callback("content", content)
                        for tc in delta.get("tool_calls") or []:
                            idx = tc.get("index", 0)
                            slot = tool_calls.setdefault(idx, {"id": "", "name": "", "arguments": ""})
                            if tc.get("id"):
                                slot["id"] = tc["id"]
                            fn = tc.get("function") or {}
                            if fn.get("name"):
                                slot["name"] += fn["name"]
                            if fn.get("arguments"):
                                slot["arguments"] += fn["arguments"]

                return {
                    "text": "".join(text_parts),
                    "reasoning": "".join(reasoning_parts),
                    "tool_calls": [tool_calls[i] for i in sorted(tool_calls)],
                    "usage": usage,
                }
            except NETWORK_ERRORS as e:
                # 流中途断连/超时：整次重发，丢弃上次已收集的不完整输出
                last_err = f"网络异常 {type(e).__name__}: {str(e)[:300]}"
                if attempt < attempts - 1:
                    time.sleep(_jitter(min(30.0, 5.0 * (attempt + 1))))
                    continue
                raise RuntimeError(f"Agnes chat 重试 {attempts} 次后仍失败: {last_err}")
        raise RuntimeError(f"Agnes chat 失败: {last_err}")

    # ───────────────────────── 图像 ─────────────────────────

    def generate_image(
        self,
        prompt: str,
        reference_images: Optional[list[str]] = None,
        aspect_ratio: Optional[str] = None,
        size: Optional[str] = None,
    ) -> bytes:
        """生成图片，返回图片二进制。有参考图时走图生图/多图合成。"""
        ratio = aspect_ratio or self.settings.aspect_ratio
        # 官方文档（agnes-image-2.5-flash）：size 用档位式（1K/2K/3K/4K），
        # 配合 ratio 输出预期画幅（如 9:16 -> 736x1312）。
        size_tier = (size or self.settings.image_size).upper()
        if size_tier not in ("1K", "2K", "3K", "4K"):
            size_tier = "1K"

        refs = [_to_data_url(r) for r in (reference_images or [])]
        if refs:
            # 图生图 / 多图合成（官方文档）：输入图像放 extra_body.image（数组）
            payload = {
                "model": self.settings.image_model,
                "prompt": prompt,
                "size": size_tier,
                "ratio": ratio,
                "extra_body": {"image": refs, "response_format": "b64_json"},
            }
        else:
            payload = {
                "model": self.settings.image_model,
                "prompt": prompt,
                "size": size_tier,
                "ratio": ratio,
                "extra_body": {"response_format": "url"},
            }
        holder: Optional[list] = None
        if len(self._key_pool) > 1:
            first = self.acquire_key()
            holder = [first]
        try:
            # 生图超时 (连接10s, 读60s)：2026-11-01 用户授权调低。实测正常生成约12s，
            # 读60s=5倍余量；连接10s让代理黑洞连接快速失败，替代旧默认600s长挂。
            data = self._post("/images/generations", payload, key=holder, timeout=(10, 60))
        finally:
            if holder is not None and holder[0]:
                self.release_key(holder[0])

        items = data.get("data") or []
        if not items:
            raise RuntimeError(f"Agnes 图像返回为空: {json.dumps(data)[:300]}")
        item = items[0]
        if item.get("b64_json"):
            return base64.b64decode(item["b64_json"])
        url = item.get("url")
        if url:
            for attempt in range(6):
                # 优先独立 requests（不携带网关 Authorization 请求头，避免 CDN 报 401；
                # urllib 的 TLS 栈对 Agnes 系下载主机会出现持续 SSL EOF），失败再退回 urllib
                try:
                    resp_dl = requests.get(url, timeout=120, headers={"User-Agent": "Mozilla/5.0"})
                    if resp_dl.status_code == 200 and resp_dl.content:
                        return resp_dl.content
                except Exception:
                    pass
                try:
                    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
                    with urllib.request.urlopen(req, timeout=120) as r:
                        if r.status == 200:
                            return r.read()
                except Exception:
                    pass
                time.sleep(_jitter(3.0 + attempt * 2))
            raise RuntimeError(f"下载生成图片失败: {url}")
        raise RuntimeError("Agnes 图像返回中既无 b64_json 也无 url")

    # ───────────────────────── 视频 ─────────────────────────

    def generate_video(
        self,
        prompt: str,
        reference_images: Optional[list[str]] = None,
        duration: int = 5,
        aspect_ratio: Optional[str] = None,
        resolution: Optional[str] = None,
        poll_interval: float = 5.0,
        poll_timeout: float = 1200.0,
        progress: Optional[Callable[[str], None]] = None,
    ) -> bytes:
        """提交视频生成任务并轮询直到完成，返回 mp4 二进制（多 key 轮转入口）。

        多 key 池（cfg.api_keys）时：整个「提交 + 轮询」周期持有同一把 key
        （任务归属账号，轮询必须同 key）；提交遇 429/queue-full 自动换 key。
        单 key 配置行为与旧版完全一致。
        """
        holder: Optional[list] = None
        holder: Optional[list] = None
        if len(self._key_pool) > 1:
            first = self.acquire_key()
            holder = [first]
            if progress:
                progress(f"视频任务使用 key 池（{len(self._key_pool)} 把）检出尾号 ****{first[-6:]}")
        try:
            return self._generate_video_impl(
                prompt, reference_images=reference_images, duration=duration,
                aspect_ratio=aspect_ratio, resolution=resolution,
                poll_interval=poll_interval, poll_timeout=poll_timeout,
                progress=progress, key_holder=holder)
        finally:
            if holder is not None and holder[0]:
                self.release_key(holder[0])

    def _generate_video_impl(
        self,
        prompt: str,
        reference_images: Optional[list[str]] = None,
        duration: int = 5,
        aspect_ratio: Optional[str] = None,
        resolution: Optional[str] = None,
        poll_interval: float = 5.0,
        poll_timeout: float = 1200.0,
        progress: Optional[Callable[[str], None]] = None,
        key_holder: Optional[list] = None,
    ) -> bytes:
        """提交视频生成任务并轮询直到完成，返回 mp4 二进制。

        严格对齐 agnes-video-2.5-flash 官方规范（参考 https://www.agnes-ai.com/zh-Hans/docs/agnes-video-25-flash）：
        - model: 'agnes-video-2.5-flash'
        - mode:
          - 'keyframe': 首帧驱动（参数 first_frame）或首尾帧驱动（first_frame + last_frame）
          - 'reference': 角色/场景参考图驱动（参数 images: 最多5张，提示词配合 <Picture 1>~<Picture N>）
          - 'text': 纯文本驱动
        - seconds: 字符串类型，取值范围 '4' ~ '12'（例如 '5'）
        - aspect_ratio: '16:9' / '9:16'
        - size: '720P'
        - 结果轮询: GET /agnesapi?video_id={video_id}&model_name={model}
        """
        model_name = self.settings.video_model or "agnes-video-2.5-flash"
        ratio = aspect_ratio or self.settings.aspect_ratio or "16:9"
        res_size = (resolution or self.settings.video_resolution or "720P").upper()
        if res_size not in ("720P", "1080P"):
            res_size = "720P"

        # 时长取整并限制在 4~12 秒之间（以字符串形式传递）
        sec_num = max(4, min(12, int(round(duration or 5))))
        sec_str = str(sec_num)

        payload: dict[str, Any] = {
            "model": model_name,
            "prompt": prompt,
            "aspect_ratio": ratio,
            "seconds": sec_str,
            "size": res_size,
        }

        refs = [_to_data_url(r) for r in (reference_images or [])]
        if "2.5-flash" in model_name:
            if len(refs) == 1:
                # 首帧驱动模式 (keyframe)
                payload["mode"] = "keyframe"
                payload["first_frame"] = refs[0]
            elif len(refs) == 2:
                # 首尾帧驱动模式 (keyframe)
                payload["mode"] = "keyframe"
                payload["first_frame"] = refs[0]
                payload["last_frame"] = refs[1]
            elif len(refs) > 2:
                # 参考图模式 (reference)，最多支持 5 张
                payload["mode"] = "reference"
                payload["images"] = refs[:5]
            else:
                payload["mode"] = "text"
        else:
            # 兼容其他旧版模型
            if len(refs) == 1:
                payload["image"] = refs[0]
            elif len(refs) >= 2:
                payload["image"] = refs[0]
                payload["extra_body"] = {"image": refs, "mode": "keyframes"}

        submit_key = (key_holder[0] if isinstance(key_holder, list) and key_holder else None) or self.api_key or "default"
        key_lock = self._get_key_submit_lock(submit_key)
        with key_lock:
            now = time.time()
            last_submit = self._last_key_submit_times.get(submit_key, 0.0)
            elapsed = now - last_submit
            # 单 Key 提交防抖：同 key 连续提交防抖 3.0s；不同 key 互不阻塞并发秒提
            key_debounce = 3.0
            if elapsed < key_debounce:
                time.sleep(key_debounce - elapsed)
            data = self._post("/videos", payload, timeout=120, key=key_holder)
            self._last_key_submit_times[submit_key] = time.time()
        video_id = data.get("video_id") or data.get("id")
        if not video_id:
            # 部分网关同步返回结果
            url = (data.get("data") or [{}])[0].get("url") if isinstance(data.get("data"), list) else data.get("url")
            if url:
                return requests.get(url, timeout=300).content
            raise RuntimeError(f"Agnes 视频任务创建失败: {json.dumps(data)[:300]}")

        # 官方规范：轮询带有参考图/关键帧的任务时，必须携带 model_name 参数
        api_root = self.base_url.rsplit("/v1", 1)[0]
        poll_url = f"{api_root}/agnesapi?video_id={video_id}&model_name={model_name}"
        started = time.time()
        deadline = started + poll_timeout
        # 卡死提前退出：状态与进度持续无变化超过该秒数即视为网关卡死（真实案例：
        # API 端任务早已 completed，但轮询长时间只打 in_progress），提前放弃交由上层换新任务重试
        stuck_timeout = 600.0

        # 优化：阶梯式轮询。视频生成最快需 35~45s，提交后先初始静默 30s 避免无效轮询与网关风控，随后每 5s 高频轮询
        initial_quiet = 30.0
        if progress:
            progress(f"视频任务已创建 video_id={video_id} (model={model_name}, seconds={sec_str}s, mode={payload.get('mode')})，进入 {int(initial_quiet)}s 初始静默期后开始高频轮询…")
        time.sleep(initial_quiet)

        poll_key = key_holder[0] if isinstance(key_holder, list) and key_holder else None
        last_state_key: Optional[tuple] = None
        last_change = started
        while time.time() < deadline:
            status = self._get(poll_url, timeout=60, key=poll_key)
            state = str(status.get("status", "")).lower()
            data_body = status.get("data") if isinstance(status.get("data"), dict) else {}
            out_body = status.get("output") if isinstance(status.get("output"), dict) else {}
            done_url = status.get("url") or data_body.get("url") or out_body.get("url")
            try:
                prog = int(float(status.get("progress") or 0))
            except (TypeError, ValueError):
                prog = 0
            if progress:
                progress(f"视频状态: {state or 'unknown'}（已轮询 {int(time.time() - started)}s，progress={prog}%）")
            # 完成态兜底：部分网关任务实际已完成但 state 停留非标准值，
            # 只要响应里带了下载地址一律视为完成
            if state in ("succeeded", "success", "completed", "complete", "done") or done_url:
                url = done_url
                if not url:
                    raise RuntimeError(f"视频完成但未找到下载地址: {json.dumps(status)[:300]}")
                # 下载必须有界：历史上 timeout=600×8 次重试可静默吞掉一个多小时，
                # 收紧为 120s×4 次并受总 deadline 约束
                for attempt in range(4):
                    # 独立 requests 请求（不携带网关 Authorization 请求头，避免 CDN 报 401 拦截；
                    # urllib 的 TLS 栈对该下载主机会持续 SSL EOF），失败再退回 urllib
                    try:
                        resp_dl = requests.get(url, timeout=120, headers={"User-Agent": "Mozilla/5.0"}, proxies={"http": None, "https": None})
                        if resp_dl.status_code == 200 and resp_dl.content:
                            return resp_dl.content
                        raise RuntimeError(f"HTTP {resp_dl.status_code}")
                    except RuntimeError:
                        pass
                    except Exception:
                        pass
                    if time.time() >= deadline:
                        break
                    try:
                        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
                        with urllib.request.urlopen(req, timeout=120) as r:
                            if r.status == 200:
                                return r.read()
                    except Exception:
                        pass
                    # 指数退避（5s→10s→20s→30s），抵御网络抖动
                    time.sleep(min(30, 5 * (2 ** attempt)))
                raise RuntimeError(f"下载视频失败: {url}")
            if state in ("failed", "error", "cancelled"):
                raise RuntimeError(f"视频生成失败: {json.dumps(status)[:300]}")
            # 卡死检测：state 与 progress 均长时间无变化则提前放弃
            state_key = (state, prog)
            if state_key != last_state_key:
                last_state_key = state_key
                last_change = time.time()
            elif time.time() - last_change > stuck_timeout:
                raise TimeoutError(
                    f"视频轮询状态长时间无变化（state={state or 'unknown'}，progress={prog}%，"
                    f"超过 {int(stuck_timeout)}s），疑似网关卡死 video_id={video_id}"
                )
            time.sleep(poll_interval)
        raise TimeoutError(f"视频轮询超时 video_id={video_id}")
