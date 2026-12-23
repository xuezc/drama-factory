"""分镜对白语音 QC：whisper 转写 vs 提示词期望对白，不合格可自动重生成。

用法（在 drama_factory 根目录下）：
    python scripts/audio_qc_whisper.py --project_id 1            # 仅体检，输出报告
    python scripts/audio_qc_whisper.py --project_id 1 --regen    # 不合格镜头自动重生成+重渲

原理：
1. 对 projects/{pid}/video/sb_*.mp4 逐条抽 16kHz 单声道 WAV；
2. 调 whisper.cpp（whisper-cli.exe，-l zh）转写；
3. 期望对白取自 projects/{pid}/video_prompts.json 中 `dialogue（角色）：「…」` 段落；
4. 繁简归一后做字符覆盖率比对：整体覆盖率低于阈值（默认 0.45），或任一足够长的
   分句覆盖率低于 0.35（定位"半句话乱码/说外语"类问题），或对白开始前出现
   ≥4 个与期望对白无关的乱码音节（"开口先哼一段 gibberish"），判为不合格。

依赖：whisper.cpp 的 whisper-cli + ggml 模型（如 ggml-small.bin），
通过环境变量 WHISPER_BIN / WHISPER_MODEL 指定路径。
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

WHISPER_BIN = os.environ.get("WHISPER_BIN", "")      # whisper.cpp 的 whisper-cli 可执行文件路径
WHISPER_MODEL = os.environ.get("WHISPER_MODEL", "")  # ggml 模型文件路径（如 ggml-small.bin）

CJK = re.compile(r"[\u4e00-\u9fff]")
# 匹配 dialogue（角色）：「…」 / VO（角色）：「…」 等带说话人标注的对白；
# 不能用裸「…」兜底，否则 [References] 段的 角色「A」、道具「B」 会被误当对白
DIALOGUE = re.compile(r"[A-Za-z\u4e00-\u9fff]*（[^）]*）[：:]\s*((?:「[^」]+」)+)")


def ffmpeg_exe() -> str:
    import imageio_ffmpeg

    return imageio_ffmpeg.get_ffmpeg_exe()


def transcribe(wav_path: Path) -> str:
    if not WHISPER_BIN or not WHISPER_MODEL:
        raise SystemExit(
            "未配置 whisper：请设置环境变量 WHISPER_BIN（whisper-cli 可执行文件路径）"
            "与 WHISPER_MODEL（ggml 模型路径，如 ggml-small.bin）。"
        )
    r = subprocess.run(
        [WHISPER_BIN, "-m", WHISPER_MODEL, "-l", "zh", "-f", str(wav_path), "-np", "-nt"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    return (r.stdout or "").strip()


def expected_dialogue_segments(prompt: str) -> list[str]:
    """说话人标注后可能是连续多个引号块（「好心」「假货」…），逐块拆开。"""
    segs = []
    for run in DIALOGUE.findall(prompt or ""):
        segs += re.findall(r"「([^」]+)」", run)
    return segs


def expected_dialogue(prompt: str) -> str:
    return "".join(expected_dialogue_segments(prompt))


def to_simp(s: str) -> str:
    try:
        from zhconv import convert

        return convert(s, "zh-cn")
    except ImportError:
        return s


def cjk_chars(s: str) -> list[str]:
    return CJK.findall(to_simp(s))


def coverage(expected: str, transcript: str) -> float:
    exp = cjk_chars(expected)
    if not exp:
        return 1.0
    got = set(cjk_chars(transcript))
    hit = sum(1 for ch in exp if ch in got)
    return hit / len(exp)


def leading_garbage(transcript: str, expected: str, window: int = 6, min_run: int = 4) -> int:
    """对白开始前的最大连续乱码字串长度。

    找到转写中第一段连续 window 个字都落在期望对白字符集里的位置作为"对白起点"，
    起点之前与期望字符集无交集的最长连续字母/汉字串即为乱码（忽略标点与数字——
    数字常是 ASR 对"924/128"类读法的写法差异）。只罚连续串：孤立的单字误听
    （如"索赔"被听成"所赔"）属正常 ASR 噪声，不算乱码；连续 ≥min_run 个字都不沾边
    才是模型哼 gibberish（缺陷实例：项目1分镜2开头"賽根加顧的賽技吧"）。
    """
    trans = to_simp(transcript)
    exp_set = set(cjk_chars(expected))
    if not exp_set:
        return 0
    start = len(trans)
    for i in range(len(trans) - window + 1):
        if all(ch in exp_set for ch in trans[i:i + window]):
            start = i
            break
    best = run = 0
    for ch in trans[:start]:
        if ch.isalnum() and not ch.isdigit() and ch not in exp_set:
            run += 1
            best = max(best, run)
        else:
            run = 0
    return best


def qc_project(project_id: int, threshold: float, min_garbage: int = 4) -> tuple[list[dict], list[int]]:
    base = ROOT / "projects" / str(project_id)
    prompts = json.loads((base / "video_prompts.json").read_text(encoding="utf-8"))
    manifest = json.loads((base / "video_manifest.json").read_text(encoding="utf-8"))
    ff = ffmpeg_exe()
    results, failed = [], []
    with tempfile.TemporaryDirectory() as td:
        for sb_id in sorted(manifest, key=int):
            clip = Path(manifest[sb_id])
            row = {"sb_id": int(sb_id), "clip": str(clip), "ok": True, "coverage": None,
                   "transcript": "", "expected": ""}
            if not clip.exists():
                row["ok"] = False
                row["transcript"] = "clip缺失"
                results.append(row)
                failed.append(int(sb_id))
                continue
            wav = Path(td) / f"{sb_id}.wav"
            subprocess.run([ff, "-y", "-v", "error", "-i", str(clip), "-ar", "16000", "-ac", "1", str(wav)],
                           check=True)
            text = transcribe(wav)
            segs = expected_dialogue_segments(prompts.get(sb_id, ""))
            exp = "".join(segs)
            cov = coverage(exp, text)
            lead = leading_garbage(text, exp)
            row.update(coverage=round(cov, 3), transcript=text[:120], expected=exp[:120])
            # 分句级检测：足够长的分句（≥6 个汉字）覆盖率过低 = 半句话乱码/说外语
            bad_seg = [
                seg for seg in segs
                if len(cjk_chars(seg)) >= 6 and coverage(seg, text) < 0.35
            ]
            has_exp_cjk = bool(cjk_chars(exp))
            if has_exp_cjk and (cov < threshold or bad_seg or lead >= min_garbage):
                row["ok"] = False
                if bad_seg:
                    row["bad_segments"] = [s[:60] for s in bad_seg]
                if lead >= min_garbage:
                    row["leading_garbage"] = lead
                failed.append(int(sb_id))
            results.append(row)
    return results, failed


def clear_and_prepare_regen(project_id: int, failed: list[int], results: list[dict],
                            attempts: dict, round_no: int) -> int:
    """归档并删除不合格镜头的当前视频，返回清理数量。

    每次重生成都先把当前片段连同其 QC 指标归档到 projects/{pid}/video/_attempts/，
    以便达到重生成上限后"择优录取"问题最小的候选版本。
    """
    base = ROOT / "projects" / str(project_id)
    man_path = base / "video_manifest.json"
    manifest = json.loads(man_path.read_text(encoding="utf-8"))
    att_dir = base / "video" / "_attempts"
    metrics = {r["sb_id"]: r for r in results}
    n = 0
    for sb in map(str, failed):
        if sb not in manifest:
            continue
        att_dir.mkdir(parents=True, exist_ok=True)
        m = metrics.get(int(sb), {})
        cand = attempts.setdefault(int(sb), [])
        tag = f"try{len(cand) + 1}_cov{m.get('coverage', 0)}_lead{m.get('leading_garbage', 0)}"
        dst = att_dir / f"sb_{int(sb):03d}_{tag}.mp4"
        shutil.copy2(manifest[sb], dst)
        cand.append((dst, m))
        p = Path(manifest.pop(sb))
        if p.exists():
            p.unlink()
        n += 1
    man_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return n


def restore_best_attempt(project_id: int, failed: list[int], results: list[dict],
                         attempts: dict) -> list[int]:
    """重生成次数用尽仍不合格的镜头：归档当前版本后，择优恢复问题最小的候选。

    择优键（越小越好）：(乱码分句数, 对白前乱码音节, -覆盖率)。
    返回恢复的镜头列表。候选不足（无归档）的镜头跳过，保持现状。
    """
    base = ROOT / "projects" / str(project_id)
    man_path = base / "video_manifest.json"
    manifest = json.loads(man_path.read_text(encoding="utf-8"))
    metrics = {r["sb_id"]: r for r in results}
    restored = []
    for sb in failed:
        cands = list(attempts.get(sb, []))
        cur = metrics.get(sb)
        if cur and manifest.get(str(sb)):
            cands.append((Path(manifest[str(sb)]), cur))
        if not cands:
            continue
        def sort_key(item):
            m = item[1]
            return (len(m.get("bad_segments", [])), m.get("leading_garbage") or 0,
                    -(m.get("coverage") or 0))
        best_path, best_m = sorted(cands, key=sort_key)[0]
        manifest[str(sb)] = str(best_path)
        restored.append(sb)
        print(f"【择优录取】分镜{sb} 重生成达上限，选用问题最小候选: {best_path.name} "
              f"(覆盖率={best_m.get('coverage')}, 对白前乱码={best_m.get('leading_garbage')}, "
              f"乱码分句={len(best_m.get('bad_segments', []))})")
    man_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return restored


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--project_id", type=int, required=True)
    ap.add_argument("--threshold", type=float, default=0.45)
    ap.add_argument("--min-garbage", type=int, default=4,
                    help="对白前连续乱码音节的判定门槛（默认 4；难产镜头可降到 3 收紧）")
    ap.add_argument("--regen", action="store_true",
                    help="不合格镜头自动重生成；每镜最多 --max-rounds 次，"
                         "超限后自动择优录取问题最小的候选作为最终视频并重渲")
    ap.add_argument("--max-rounds", type=int, default=2, help="每镜重生成次数上限（默认 2 次）")
    args = ap.parse_args()
    min_garbage = args.min_garbage
    attempts: dict = {}
    still_failed: list[int] = []

    for round_no in range(1, args.max_rounds + 2 if args.regen else 2):
        print(f"===== 第 {round_no} 轮语音 QC（project {args.project_id}）=====")
        results, failed = qc_project(args.project_id, args.threshold, min_garbage)
        for r in results:
            mark = "PASS" if r["ok"] else "FAIL"
            print(f"[{mark}] 分镜{r['sb_id']} 覆盖率={r['coverage']}")
            if r.get("leading_garbage"):
                print(f"    对白前乱码音节: {r['leading_garbage']} 个")
            if r.get("bad_segments"):
                for s in r["bad_segments"]:
                    print(f"    乱码分句: {s}")
            if r["expected"]:
                print(f"    期望: {r['expected']}")
            print(f"    转写: {r['transcript']}")
        if not failed:
            print("全部合格 ✅")
            return
        print(f"不合格分镜: {failed}")
        still_failed = failed
        if not args.regen or round_no > args.max_rounds:
            break
        n = clear_and_prepare_regen(args.project_id, failed, results, attempts, round_no)
        print(f"已归档并清理 {n} 条不合格视频（每镜最多重生成 {args.max_rounds} 次），重跑 video+render …")
        subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "pipeline_master_run.py"),
             "--project_id", str(args.project_id), "--stage", "video", "render",
             "--review-rounds", "2", "--concurrency", "2"],
            cwd=ROOT, check=True,
        )

    # 重生成次数用尽仍不合格：按"问题最小"择优录取作为最终版本，再重渲一次
    if args.regen and still_failed:
        restored = restore_best_attempt(args.project_id, still_failed, results, attempts)
        if restored:
            print(f"已按问题最小原则恢复分镜: {restored}，重新渲染最终成片 …")
            subprocess.run(
                [sys.executable, str(ROOT / "scripts" / "pipeline_master_run.py"),
                 "--project_id", str(args.project_id), "--stage", "render",
                 "--review-rounds", "2"],
                cwd=ROOT, check=True,
            )
            print("【警告】以下镜头经 2 次重生成后仍不达标，已择优录取问题最小版本作为最终视频，"
                  "建议人工复听：", still_failed)
            return
    sys.exit(1)


if __name__ == "__main__":
    main()
