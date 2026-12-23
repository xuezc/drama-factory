# -*- coding: utf-8 -*-
"""通用视频阶段驱动：多 Key 轮转生视频 + 渲染拼接 + 字幕烧录全自动化。

面向 Agnes 免费额度限流（429 free-tier rate limit / 503 queue full）的守望式驱动：

- FastFailClient：遇 429 立即抛错（零重试秒级熔断换 key），其余 5xx 短退避重试
- KeyPool：429 命中的 key 进入冷却（默认 120s）；全部冷却时按最早解冻时间动态唤醒
- N 线程并发取镜（--workers），按分镜顺序补齐盘上缺失的 sb_*.mp4
- 视频落盘前先归档备份（保底成片优先纪律），再过 check_video_style_guard 守卫
- 全部分镜完成后自动触发渲染拼接（FFmpeg 标准化 + concat 无损串联）与 Whisper 字幕烧录

用法：
    # 基本用法（自动读取 agnes.config.json 中的 api_keys 多 key 池）：
    python rotate_video.py --project_id 3

    # 指定并发与尝试次数：
    python rotate_video.py --project_id 3 --workers 3 --attempts 40

    # 跳过字幕烧录（未配置 whisper 时）：
    python rotate_video.py --project_id 3 --skip-subtitles

配合外层守望循环 loop_driver.sh 使用，崩溃后重启即可断点续跑。
"""
import argparse
import json
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import requests  # noqa: E402
from drama_factory import MediaPipeline, Workspace, load_agnes_config  # noqa: E402
from drama_factory.agnes import RETRY_STATUS, AgnesClient  # noqa: E402

ATTEMPTS_PER_SHOT = 30
KEY_COOLDOWN_429 = 120.0
FAST_RETRIES = 2


def log(msg):
    print(f"[video-driver] {msg}", flush=True)


class FastFailClient(AgnesClient):
    """提交类 POST 快速失败：
    - 遇 429 免费额度限流零重试、秒级熔断换 key；
    - 其余 RETRY_STATUS（500/502/503/504/408）至多重试 FAST_RETRIES 次，短退避。
    """

    def __init__(self, config=None):
        super().__init__(config)
        self.session.trust_env = False
        self.session.proxies = {"http": None, "https": None}

    def _post(self, path: str, payload: dict, timeout: int = 600, key=None) -> dict:
        url = f"{self.base_url}{path}"
        last_err = None
        for attempt in range(FAST_RETRIES + 1):
            try:
                resp = self.session.post(
                    url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"), timeout=timeout)
            except requests.exceptions.RequestException as e:
                last_err = f"网络异常 {type(e).__name__}: {str(e)[:200]}"
                if attempt < FAST_RETRIES:
                    time.sleep(3.0)
                continue
            if resp.status_code == 200:
                return resp.json()
            last_err = f"HTTP {resp.status_code}: {resp.text[:200]}"
            # 429 免费额度耗尽立即熔断，绝不在同一 key 上进行无效重试
            if resp.status_code == 429 or "rate_limit" in resp.text.lower():
                raise RuntimeError(f"Agnes 429限流熔断 {url} -> {last_err}")
            if resp.status_code in RETRY_STATUS and attempt < FAST_RETRIES:
                time.sleep(3.0)
                continue
            raise RuntimeError(f"Agnes 快速失败 {url} -> {last_err}")
        raise RuntimeError(f"Agnes 快速失败 {url} -> {last_err}")


class KeyPool:
    """线程安全 key 检出：429 命中的 key 进入冷却；被占用的 key 不重复派发。"""

    def __init__(self, keys):
        self._keys = list(keys)
        self._lock = threading.Lock()
        self._busy = set()
        self._cooldown_until = {}

    def acquire(self):
        with self._lock:
            now = time.time()
            for k in self._keys:
                if k in self._busy or self._cooldown_until.get(k, 0) > now:
                    continue
                self._busy.add(k)
                return k
            return None

    def release(self, key, hit_429=False):
        with self._lock:
            self._busy.discard(key)
            if hit_429:
                self._cooldown_until[key] = time.time() + KEY_COOLDOWN_429

    def all_cooling(self):
        with self._lock:
            now = time.time()
            return all(k in self._busy or self._cooldown_until.get(k, 0) > now for k in self._keys)

    def min_wait_time(self):
        with self._lock:
            now = time.time()
            for k in self._keys:
                if k not in self._busy and self._cooldown_until.get(k, 0) <= now:
                    return 0.0
            cooling = [self._cooldown_until[k] - now for k in self._keys if self._cooldown_until.get(k, 0) > now]
            if not cooling:
                return 3.0
            return max(1.0, min(cooling))


class VideoDriver:
    def __init__(self, project_id: int, workers: int = 2, attempts: int = ATTEMPTS_PER_SHOT):
        self.project_id = project_id
        self.workers = workers
        self.attempts = attempts
        self.conf = load_agnes_config()
        self.ws = Workspace(self.conf["settings"], project_id=project_id)
        project = self.ws.ensure_project()
        self.project_name = project.get("name") or f"project_{project_id}"
        self.project_base = ROOT / "projects" / str(project_id)
        self.video_dir = self.project_base / "video"
        self.prompts_path = self.project_base / "video_prompts.json"
        self.manifest_path = self.project_base / "video_manifest.json"
        self.manifest_lock = threading.Lock()

    def target_file(self, sb):
        dur = int(max(4, min(12, round(float(sb["duration"] or 5.0)))))
        return self.video_dir / f"sb_{sb['id']:03d}_{dur}s.mp4"

    def _load_manifest(self):
        if self.manifest_path.exists():
            return {int(k): v for k, v in json.loads(self.manifest_path.read_text(encoding="utf-8")).items()}
        return {}

    def _save_manifest(self, manifest):
        with self.manifest_lock:
            self.manifest_path.write_text(
                json.dumps({str(k): v for k, v in manifest.items()}, ensure_ascii=False, indent=2),
                encoding="utf-8")

    def run_video_generation(self) -> bool:
        keys = list(self.conf.get("api_keys") or [])
        primary = self.conf["api_key"]
        if primary and primary not in keys:
            keys.append(primary)
        if not keys:
            raise SystemExit("agnes.config.json 未配置 api_key / api_keys，无法驱动视频生成")
        ordered = [k for k in keys if k != primary] + [k for k in keys if k == primary]
        pool = KeyPool(ordered)
        log(f"key 池 {len(ordered)} 把，{self.workers} 线程并行驱动")

        prompts = json.loads(self.prompts_path.read_text(encoding="utf-8"))
        manifest = self._load_manifest()

        sbs = self.ws.list_storyboards(self.project_id)
        todo = [s for s in sbs
                if not (self.target_file(s).exists() and self.target_file(s).stat().st_size > 10000)
                and str(s["id"]) in prompts]
        todo.sort(key=lambda s: s["id"])
        log(f"待补跑 {len(todo)} 镜: {[s['id'] for s in todo]}")
        if not todo:
            log("全部分镜视频切片已就绪，无需补跑。")
            return True

        def role_refs(asset_ids):
            refs = []
            for aid in asset_ids:
                try:
                    a = self.ws.get_asset(int(aid))
                except Exception:
                    a = None
                if a and a.get("type") == "role":
                    rp = a.get("master_image_path") or a.get("image_path")
                    if rp and Path(rp).exists():
                        refs.append(rp)
            return refs

        def make_media(key):
            client = FastFailClient({"api_key": key, "base_url": self.conf["base_url"],
                                     "settings": self.conf["settings"]})
            return MediaPipeline(self.ws, client, self.conf["settings"], log=lambda m: None)

        def gen_one(sb):
            sb_id = sb["id"]
            dur = float(sb["duration"] or 5.0)
            final = self.target_file(sb)
            try:
                asset_ids = json.loads(sb["associate_assets_ids"] or "[]")
            except Exception:
                asset_ids = []
            track_items = [{"id": sb_id, "sources": "storyboard"}] + [
                {"id": int(i), "sources": "assets"} for i in asset_ids]
            prompt = prompts[str(sb_id)]
            refs = role_refs(asset_ids)

            for attempt in range(1, self.attempts + 1):
                while True:
                    key = pool.acquire()
                    if key is not None:
                        break
                    wait_sec = pool.min_wait_time()
                    sleep_sec = min(wait_sec, 5.0) if wait_sec > 0 else 2.0
                    if pool.all_cooling():
                        log(f"分镜 {sb_id}: 全部 key 忙碌/冷却中，休眠 {sleep_sec:.1f}s 后复查（最早解冻还需 {wait_sec:.1f}s）")
                    time.sleep(sleep_sec)
                tag = "****" + key[-6:]
                hit_429 = False
                try:
                    log(f"分镜 {sb_id} 第{attempt}次尝试，key {tag}")
                    media = make_media(key)
                    saved = Path(media.generate_video(prompt, track_items, dur,
                                                      save_dir=str(self.video_dir), skip_validation=True))
                    if final.exists():
                        final.unlink()
                    shutil.move(str(saved), str(final))

                    # 先归档备份，严格遵守「保底成片优先纪律」
                    archive_dir = self.project_base / "video_archive"
                    archive_dir.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(str(final), str(archive_dir / final.name))

                    # 守卫检查：优先使用关键帧图作为基准，避免剧情特异性服装被误判
                    kf_path = ROOT / sb.get("image_path", "")
                    guard_refs = [str(kf_path)] if kf_path.exists() else refs
                    ok, issues = media.check_video_style_guard(str(final), ref_images=guard_refs)
                    if not ok and ("服装不一致" in issues or "赤裸上身" in issues or "光膀" in issues):
                        if any(w in prompt for w in ("光膀", "背心", "短裤", "睡衣")):
                            log(f"分镜 {sb_id} 命中剧情特异性服装设定，守卫放行: {issues[:80]}")
                            ok = True
                    if not ok:
                        log(f"【守卫拦截】分镜 {sb_id}: {issues[:120]}")
                        final.unlink(missing_ok=True)
                        continue
                    manifest[sb_id] = str(final)
                    self._save_manifest(manifest)
                    log(f"分镜 {sb_id} 完成: {final.name}（{final.stat().st_size // 1024}KB）")
                    return sb_id
                except Exception as e:
                    msg = str(e)
                    hit_429 = "429" in msg or "rate_limit" in msg
                    log(f"分镜 {sb_id} key {tag} 失败: {msg[:140]}")
                finally:
                    pool.release(key, hit_429=hit_429)
                if not hit_429:
                    time.sleep(2)
            log(f"分镜 {sb_id} {self.attempts} 次尝试均失败")
            return None

        with ThreadPoolExecutor(max_workers=self.workers) as ex:
            futures = {ex.submit(gen_one, s): s["id"] for s in todo}
            for fu in as_completed(futures):
                try:
                    fu.result()
                except Exception as e:
                    log(f"分镜 {futures[fu]} 线程异常: {str(e)[:140]}")

        still = [s["id"] for s in sbs
                 if not (self.target_file(s).exists() and self.target_file(s).stat().st_size > 10000)]
        return len(still) == 0

    def render_and_subtitles(self, skip_subtitles: bool = False) -> bool:
        import imageio_ffmpeg
        ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()

        sbs = self.ws.list_storyboards(self.project_id)
        manifest = self._load_manifest()

        norm_dir = self.project_base / "normalized"
        norm_dir.mkdir(parents=True, exist_ok=True)
        concat_list_file = norm_dir / "concat_list.txt"

        final_clips = []
        for sb in sbs:
            sb_id = sb["id"]
            dur = int(max(4, min(12, round(float(sb["duration"] or 5.0)))))
            expected = self.video_dir / f"sb_{sb_id:03d}_{dur}s.mp4"
            if expected.exists() and expected.stat().st_size > 10000:
                final_clips.append((sb_id, expected))
            elif sb_id in manifest and Path(manifest[sb_id]).exists():
                final_clips.append((sb_id, Path(manifest[sb_id])))
            else:
                matches = list(self.video_dir.glob(f"sb_{sb_id:03d}_*.mp4"))
                if matches:
                    final_clips.append((sb_id, matches[0]))

        if len(final_clips) < len(sbs):
            log(f"【拦截】仅收集到 {len(final_clips)}/{len(sbs)} 镜，无法渲染完整成片")
            return False

        ratio = (self.ws.ensure_project().get("video_ratio") or "9:16")
        norm_w, norm_h = (1920, 1080) if "16:9" in str(ratio) else (1080, 1920)
        log(f"正在进行 {norm_w}x{norm_h} 24fps 48kHz AAC 标准化转码（共 {len(final_clips)} 镜）…")
        with open(concat_list_file, "w", encoding="utf-8") as f:
            for sb_id, clip_path in final_clips:
                norm_file = norm_dir / f"norm_{sb_id}.mp4"
                cmd = [
                    ffmpeg_exe, "-y",
                    "-i", str(clip_path.resolve()),
                    "-vf", f"scale={norm_w}:{norm_h}:force_original_aspect_ratio=decrease,pad={norm_w}:{norm_h}:(ow-iw)/2:(oh-ih)/2,format=yuv420p",
                    "-c:v", "libx264", "-preset", "fast", "-crf", "20", "-r", "24",
                    "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
                    str(norm_file.resolve())
                ]
                subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
                f.write(f"file '{norm_file.resolve().as_posix()}'\n")

        final_movie = self.project_base / f"{self.project_name}_完整成片.mp4"
        log(f"正在串联导出完整成片: {final_movie.name} …")
        concat_cmd = [
            ffmpeg_exe, "-y",
            "-f", "concat", "-safe", "0",
            "-i", str(concat_list_file.resolve()),
            "-c", "copy",
            str(final_movie.resolve())
        ]
        subprocess.run(concat_cmd, check=True)
        log(f"渲染完成: {final_movie.resolve()}（{final_movie.stat().st_size // (1024*1024)}MB）")

        if skip_subtitles:
            log("已按参数跳过字幕烧录。")
            return True

        log("正在启动 Whisper 动态时间轴提取与字幕版成片烧录…")
        sub_cmd = [
            sys.executable, str(ROOT / "scripts" / "gen_subtitles_drama_factory.py"),
            "--project_id", str(self.project_id), "--burn"
        ]
        r = subprocess.run(sub_cmd, cwd=ROOT)
        if r.returncode != 0:
            log("字幕烧录未成功（检查 WHISPER_BIN / WHISPER_MODEL 是否已配置）；无字幕成片已完成。")
            return True
        burnt_movie = self.project_base / f"{self.project_name}_完整成片_字幕版.mp4"
        if burnt_movie.exists():
            log(f"字幕烧录完成: {burnt_movie.resolve()}（{burnt_movie.stat().st_size // (1024*1024)}MB）")
        return True


def main():
    parser = argparse.ArgumentParser(description="Drama Factory 视频阶段多 Key 轮转驱动")
    parser.add_argument("--project_id", type=int, required=True, help="项目 ID")
    parser.add_argument("--workers", type=int, default=2, help="并发线程数（默认 2）")
    parser.add_argument("--attempts", type=int, default=ATTEMPTS_PER_SHOT, help="单镜最大尝试次数（默认 30）")
    parser.add_argument("--skip-subtitles", action="store_true", help="完成后跳过字幕烧录")
    args = parser.parse_args()

    driver = VideoDriver(args.project_id, workers=args.workers, attempts=args.attempts)
    log(f"=== 启动项目 {args.project_id}《{driver.project_name}》视频驱动 ===")
    for loop_round in range(1, 100):
        log(f"--- 视频生成轮次 {loop_round} ---")
        ok = driver.run_video_generation()
        if ok:
            log("所有分镜视频已全部生成成功！开始全片渲染与字幕烧录…")
            driver.render_and_subtitles(skip_subtitles=args.skip_subtitles)
            log("=== 项目全流程执行完毕！===")
            return 0
        log("本轮仍有分镜未完成，等待 15 秒后继续补跑…")
        time.sleep(15)
    return 1


if __name__ == "__main__":
    sys.exit(main())
