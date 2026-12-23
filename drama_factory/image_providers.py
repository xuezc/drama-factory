"""多渠道生图接入层（除默认 Agnes 外的两个外部生图方式）。

统一封装为与 AgnesClient.generate_image 相同的调用签名：

    generate(prompt, reference_images=None, aspect_ratio=None, size=None) -> bytes

- gptimg:  api.haovio.com  gpt-image-2（OpenAI images API 风格）
           文生图 POST /images/generations；图生图 POST /images/edits（multipart）
           同步返回，data[0].b64_json（或 url）
- aixoras: api.aixoras.com  异步任务接口（默认 doubao-seedream-4.0，也支持 gpt-image-2）
           本地参考图走 POST /images/edits/async（multipart，image / image[]）
           其余走 POST /images/generations/async（JSON，input_images 为 URL 或 data URI）
           轮询 GET /images/tasks/{task_id} 直到 completed

Key 单独存放在项目根目录 image_providers.json（与 agnes.config.json 分离），
缺失时回退环境变量 GPTIMG_API_KEY / AIXORAS_API_KEY。
"""
from __future__ import annotations

import base64
import json
import mimetypes
import os
import time
from pathlib import Path
from typing import Any, Callable, Optional

import requests

from .agnes import NETWORK_ERRORS, RETRY_STATUS, _jitter

ROOT = Path(__file__).resolve().parent.parent
PROVIDERS_CONFIG_PATH = ROOT / "image_providers.json"

# gpt-image 系列支持的尺寸；其余画幅就近映射
GPTIMG_SIZES = {"1024x1024", "1536x1024", "1024x1536"}
GPTIMG_RATIO_MAP = {
    "16:9": "1536x1024",
    "4:3": "1536x1024",
    "3:2": "1536x1024",
    "21:9": "1536x1024",
    "9:16": "1024x1536",
    "3:4": "1024x1536",
    "2:3": "1024x1536",
    "1:1": "1024x1024",
}

DEFAULT_CONFIG: dict[str, dict[str, Any]] = {
    "gptimg": {
        "base_url": "https://api.haovio.com/v1",
        "api_key": "",
        "model": "gpt-image-2",
        "size": "auto",  # auto=按画幅映射 / 1024x1024 / 1536x1024 / 1024x1536
    },
    "aixoras": {
        "base_url": "https://api.aixoras.com/v1",
        "api_key": "",
        "model": "doubao-seedream-4.0",
        "size": "2048x2048",  # WxH；运行时画幅仍以 aspect_ratio 参数优先传递
    },
}

ENV_KEYS = {"gptimg": "GPTIMG_API_KEY", "aixoras": "AIXORAS_API_KEY"}


def load_provider_config(name: str) -> dict[str, Any]:
    """读取 image_providers.json（key 单独存放），合并默认值；环境变量兜底。"""
    name = name.lower()
    cfg = dict(DEFAULT_CONFIG.get(name, {}))
    if PROVIDERS_CONFIG_PATH.exists():
        try:
            data = json.loads(PROVIDERS_CONFIG_PATH.read_text(encoding="utf-8-sig"))
            cfg.update(data.get(name) or {})
        except Exception:
            pass
    env_key = ENV_KEYS.get(name)
    if env_key and not (cfg.get("api_key") or "").strip():
        cfg["api_key"] = os.environ.get(env_key, "").strip()
    return cfg


def to_data_url(image: str) -> str:
    """本地文件 -> data URI；http(s)/data: 原样返回。"""
    if image.startswith(("http://", "https://", "data:")):
        return image
    p = Path(image)
    mime = mimetypes.guess_type(str(p))[0] or "image/jpeg"
    return f"data:{mime};base64,{base64.b64encode(p.read_bytes()).decode()}"


class BaseImageProvider:
    """外部生图渠道基类：统一重试 / 会话 / 下载。"""

    name = "base"

    def __init__(self, cfg: dict[str, Any], log: Optional[Callable[[str], None]] = None):
        self.cfg = cfg
        self.log = log or (lambda msg: print(f"[{self.name}] {msg}"))
        self.api_key: str = (cfg.get("api_key") or "").strip()
        if not self.api_key:
            raise ValueError(
                f"生图渠道 {self.name} 缺少 API Key："
                f"请在 {PROVIDERS_CONFIG_PATH} 的 {self.name}.api_key 填入，"
                f"或设置环境变量 {ENV_KEYS.get(self.name)}"
            )
        self.base_url: str = (cfg.get("base_url") or "").rstrip("/")
        self.model: str = cfg.get("model") or ""
        self.session = requests.Session()
        self.session.trust_env = False
        self.session.headers.update({"Authorization": f"Bearer {self.api_key}"})

    # ── 带重试的 JSON POST / multipart POST ──
    def _post(self, url: str, *, json_body: Optional[dict] = None, files=None, data=None, timeout: int = 300) -> dict:
        delay = 5.0
        last_err: Optional[str] = None
        for attempt in range(6):
            try:
                resp = self.session.post(url, json=json_body, files=files, data=data, timeout=timeout)
            except NETWORK_ERRORS as e:
                last_err = f"网络异常 {type(e).__name__}: {str(e)[:200]}"
                self.log(f"{self.name} 请求网络异常（第{attempt + 1}次）：{last_err}，退避重试…")
                time.sleep(_jitter(min(60.0, delay)))
                delay *= 1.5
                continue
            if resp.status_code == 200:
                return resp.json()
            last_err = f"HTTP {resp.status_code}: {resp.text[:300]}"
            if resp.status_code in RETRY_STATUS:
                self.log(f"{self.name} 请求 {resp.status_code}（第{attempt + 1}次）：退避重试…")
                time.sleep(_jitter(min(60.0, delay)))
                delay *= 1.5
                continue
            raise RuntimeError(f"{self.name} 请求失败 {url} -> {last_err}")
        raise RuntimeError(f"{self.name} 请求重试耗尽 {url} -> {last_err}")

    def _download(self, url: str, timeout: int = 120) -> bytes:
        for attempt in range(6):
            try:
                resp = self.session.get(url, timeout=timeout, headers={"User-Agent": "Mozilla/5.0"})
                if resp.status_code == 200 and resp.content:
                    return resp.content
            except Exception:
                pass
            time.sleep(_jitter(3.0 + attempt * 2))
        raise RuntimeError(f"{self.name} 下载图片失败: {url}")

    def generate(self, prompt: str, reference_images: Optional[list[str]] = None,
                 aspect_ratio: Optional[str] = None, size: Optional[str] = None) -> bytes:
        raise NotImplementedError


class GptImageProvider(BaseImageProvider):
    """haovio gpt-image-2：OpenAI images API 风格（generate / edit，同步）。"""

    name = "gptimg"

    def _resolve_size(self, aspect_ratio: Optional[str], size: Optional[str]) -> Optional[str]:
        # 明确的 WxH 且受支持 -> 直接用；否则配置里的显式尺寸；最后按画幅映射
        for cand in (size, self.cfg.get("size")):
            if cand and str(cand).lower() in GPTIMG_SIZES:
                return str(cand).lower()
        return GPTIMG_RATIO_MAP.get(aspect_ratio or "", "1024x1024")

    def generate(self, prompt: str, reference_images: Optional[list[str]] = None,
                 aspect_ratio: Optional[str] = None, size: Optional[str] = None) -> bytes:
        refs = reference_images or []
        size_val = self._resolve_size(aspect_ratio, size)
        img = self._request_image(prompt, refs, size_val)
        # 画幅守卫：gpt-image 图生图偶发跟随参考图竖构图、忽略 size 参数，
        # 返回竖版时附加横屏硬约束重试一次；仍不符则居中裁切到目标画幅兜底
        if size_val and not self._orientation_ok(img, size_val):
            self.log(f"gptimg 返回画幅与请求 {size_val} 不符，附加横屏硬约束重试…")
            img = self._request_image(
                prompt + "\n【硬性要求】画面必须是横屏宽幅构图，宽度必须明显大于高度，严禁竖版/竖幅构图。",
                refs, size_val)
        if size_val and not self._orientation_ok(img, size_val):
            self.log("gptimg 重试后画幅仍不符，居中裁切到目标画幅兜底")
            img = self._crop_to_ratio(img, size_val)
        return img

    def _request_image(self, prompt: str, refs: list[str], size_val: Optional[str]) -> bytes:
        if not refs:
            payload: dict[str, Any] = {"model": self.model, "prompt": prompt}
            if size_val:
                payload["size"] = size_val
            data = self._post(f"{self.base_url}/images/generations", json_body=payload)
        else:
            # 图生图：multipart。单图用 image 字段；多图用 image[] 字段，
            # 若网关不支持多图再退化为仅首图
            files, used = self._build_files(refs)
            form: dict[str, str] = {"model": self.model, "prompt": prompt}
            if size_val:
                form["size"] = size_val
            try:
                data = self._post(f"{self.base_url}/images/edits", files=files, data=form)
            except RuntimeError as e:
                if len(refs) > 1 and "HTTP 4" in str(e):
                    self.log("gptimg 多图提交被拒，退化为仅使用首张参考图")
                    files, used = self._build_files(refs[:1])
                    data = self._post(f"{self.base_url}/images/edits", files=files, data=form)
                else:
                    raise
        items = data.get("data") or []
        if not items:
            raise RuntimeError(f"gptimg 返回为空: {json.dumps(data)[:300]}")
        item = items[0]
        if item.get("b64_json"):
            return base64.b64decode(item["b64_json"])
        if item.get("url"):
            return self._download(item["url"])
        raise RuntimeError("gptimg 返回中既无 b64_json 也无 url")

    @staticmethod
    def _orientation_ok(img: bytes, size_val: str) -> bool:
        """校验返回图片的宽高方向是否与请求尺寸一致（仅比方向，不比精确像素）。"""
        try:
            from io import BytesIO
            from PIL import Image
            w, h = Image.open(BytesIO(img)).size
        except Exception:
            return True  # 无法解析时不拦截，交由下游处理
        tw, th = (int(x) for x in size_val.lower().split("x"))
        return (w >= h) == (tw >= th)

    @staticmethod
    def _crop_to_ratio(img: bytes, size_val: str) -> bytes:
        """居中裁切到目标宽高比并缩放到目标尺寸（兜底，避免竖屏帧流入管线）。"""
        from io import BytesIO
        from PIL import Image
        im = Image.open(BytesIO(img))
        tw, th = (int(x) for x in size_val.lower().split("x"))
        target_ratio = tw / th
        w, h = im.size
        if w / h > target_ratio:  # 过宽 -> 裁宽
            nw = int(h * target_ratio)
            box = ((w - nw) // 2, 0, (w + nw) // 2, h)
        else:  # 过高 -> 裁高（偏上取，保住人物头部/招牌）
            nh = int(w / target_ratio)
            top = min(int((h - nh) * 0.35), max(h - nh, 0))
            box = (0, top, w, top + nh)
        im = im.crop(box).resize((tw, th), Image.LANCZOS)
        buf = BytesIO()
        im.convert("RGB").save(buf, format="JPEG", quality=92)
        return buf.getvalue()

    @staticmethod
    def _build_files(refs: list[str]) -> tuple[list[tuple], list[str]]:
        field = "image" if len(refs) == 1 else "image[]"
        files: list[tuple] = []
        used: list[str] = []
        for r in refs:
            p = Path(r)
            if p.exists():
                mime = mimetypes.guess_type(str(p))[0] or "image/jpeg"
                files.append((field, (p.name, p.read_bytes(), mime)))
                used.append(str(p))
            elif r.startswith("data:"):
                # 内联 data URI：解出二进制直传
                head, _, b64 = r.partition(",")
                mime = head[5:].split(";")[0] or "image/jpeg"
                files.append((field, ("ref.jpg", base64.b64decode(b64), mime)))
                used.append("data-uri")
            elif r.startswith(("http://", "https://")):
                # 远端图：编辑接口要求直传文件，先取回再上传
                sess = requests.Session()
                sess.trust_env = False
                resp = sess.get(r, timeout=60)
                mime = resp.headers.get("Content-Type", "image/jpeg").split(";")[0]
                files.append((field, ("ref.jpg", resp.content, mime)))
                used.append(r[:60])
        return files, used


class AixorasImageProvider(BaseImageProvider):
    """aixoras 异步任务接口：提交任务 -> 轮询 /images/tasks/{id} -> 取 URL 下载。"""

    name = "aixoras"

    def generate(self, prompt: str, reference_images: Optional[list[str]] = None,
                 aspect_ratio: Optional[str] = None, size: Optional[str] = None) -> bytes:
        refs = reference_images or []
        size_val = size if (size and "x" in str(size).lower()) else (self.cfg.get("size") or "2048x2048")
        payload: dict[str, Any] = {"model": self.model, "prompt": prompt, "size": size_val}
        if aspect_ratio:
            payload["aspect_ratio"] = aspect_ratio

        local = [r for r in refs if not r.startswith(("http://", "https://", "data:")) and Path(r).exists()]
        remote = [r for r in refs if r not in local]

        if local:
            # 本地参考图：multipart /images/edits/async（单图 image，多图 image[]）
            url = f"{self.base_url}/images/edits/async"
            field = "image" if len(local) == 1 else "image[]"
            files = []
            for r in local:
                p = Path(r)
                mime = mimetypes.guess_type(str(p))[0] or "image/jpeg"
                files.append((field, (p.name, p.read_bytes(), mime)))
            if remote:
                payload["input_images"] = [to_data_url(r) for r in remote]
            form = {k: str(v) if not isinstance(v, (dict, list)) else json.dumps(v) for k, v in payload.items()}
            task = self._post(url, files=files, data=form)
        else:
            # 纯文生图 / 远端参考图：JSON /images/generations/async
            url = f"{self.base_url}/images/generations/async"
            if remote:
                payload["input_images"] = [to_data_url(r) for r in remote]
            task = self._post(url, json_body=payload)

        task_id = task.get("task_id") or task.get("id")
        if not task_id:
            raise RuntimeError(f"aixoras 任务提交失败: {json.dumps(task)[:300]}")
        result = self._poll(task_id)

        images = result.get("data") or (result.get("result") or {}).get("data") or []
        for item in images:
            if item.get("url"):
                return self._download(item["url"])
            if item.get("b64_json"):
                return base64.b64decode(item["b64_json"])
        raise RuntimeError(f"aixoras 任务完成但未找到图片: {json.dumps(result)[:300]}")

    def _poll(self, task_id: str, interval: float = 3.0, max_timeout: float = 600.0) -> dict:
        url = f"{self.base_url}/images/tasks/{task_id}"
        headers = {"Authorization": f"Bearer {self.api_key}"}
        deadline = time.time() + max_timeout
        consecutive_errors = 0
        while time.time() < deadline:
            try:
                resp = self.session.get(url, headers=headers, timeout=30)
                if resp.status_code != 200:
                    consecutive_errors += 1
                    if consecutive_errors > 3:
                        raise RuntimeError(f"aixoras 轮询失败 HTTP {resp.status_code}: {resp.text[:200]}")
                    time.sleep(interval)
                    continue
                data = resp.json()
            except NETWORK_ERRORS:
                consecutive_errors += 1
                if consecutive_errors > 3:
                    raise
                time.sleep(interval)
                continue
            consecutive_errors = 0
            status = str(data.get("status") or "").lower()
            if status in ("completed", "succeeded", "success"):
                return data
            if status in ("failed", "error"):
                raise RuntimeError(f"aixoras 生图任务失败: {data.get('fail_reason') or json.dumps(data)[:200]}")
            time.sleep(interval)
        raise TimeoutError(f"aixoras 任务轮询超时 task_id={task_id}")


PROVIDERS = {"gptimg": GptImageProvider, "aixoras": AixorasImageProvider}


def list_providers() -> list[str]:
    return ["agnes"] + sorted(PROVIDERS)


def create_image_provider(name: str, log: Optional[Callable[[str], None]] = None) -> BaseImageProvider:
    name = (name or "").strip().lower()
    if name in ("agnes", "", None):
        raise ValueError("agnes 为默认渠道，走 AgnesClient，无需创建外部 Provider")
    cls = PROVIDERS.get(name)
    if not cls:
        raise ValueError(f"未知生图渠道: {name}，可选: {', '.join(list_providers())}")
    return cls(load_provider_config(name), log=log)
