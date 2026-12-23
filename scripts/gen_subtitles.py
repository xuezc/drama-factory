# -*- coding: utf-8 -*-
"""drama_factory 字幕环节：为完整成片生成抖音风字幕（SRT + ASS）并可选烧录。

适配自根目录 gen_subtitles.py（同一套换行算法与 ASS 样式：微软雅黑加粗、
描边 5、PlayRes 1080x1920、底边距 170）。区别在于时间轴来源：drama_factory 没有
voice_timeline.json，改为——
1. 按 video_manifest.json 的分镜顺序，ffprobe normalized/norm_*.mp4 精确时长
   累加出每个分镜在成片中的绝对偏移；
2. 每个分镜抽音频用 whisper（-ml 1）拿语音区间，把该镜期望对白
   （video_prompts.json 的 dialogue/VO 段）按汉字数比例切分铺进语音区间；
   文本用期望对白而非 ASR 转写，避免错别字上屏；
3. 写 projects/{pid}/subtitles/subtitle.srt + combined.ass，
   --burn 时烧录为 <项目名>_完整成片_字幕版.mp4。

用法（drama_factory 根目录下）：
    python scripts/gen_subtitles_drama_factory.py --project_id 1            # 仅生成字幕文件
    python scripts/gen_subtitles_drama_factory.py --project_id 1 --burn     # 生成并烧录字幕版成片
"""
import argparse
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

WHISPER_BIN = __import__("os").environ.get("WHISPER_BIN", "")      # whisper.cpp 的 whisper-cli 可执行文件路径
WHISPER_MODEL = __import__("os").environ.get("WHISPER_MODEL", "")  # ggml 模型文件路径（如 ggml-small.bin）


def _require_whisper():
    if not WHISPER_BIN or not WHISPER_MODEL:
        raise SystemExit(
            "未配置 whisper：请设置环境变量 WHISPER_BIN（whisper-cli 可执行文件路径）"
            "与 WHISPER_MODEL（ggml 模型路径，如 ggml-small.bin）。"
        )
DIALOGUE = re.compile(r"[A-Za-z\u4e00-\u9fff]*（[^）]*）[：:]\s*((?:「[^」]+」)+)")
CJK = re.compile(r"[\u4e00-\u9fff]")


def ffmpeg_exe() -> str:
    import imageio_ffmpeg

    return imageio_ffmpeg.get_ffmpeg_exe()


# ── 以下两节复用 gen_subtitles.py 的算法 ─────────────────────────
def wrap_text(text, max_line):
    segs = []
    buf = ""
    for ch in text:
        buf += ch
        if ch in "，。！？；：、":
            segs.append(buf)
            buf = ""
    if buf:
        segs.append(buf)
    total = "".join(segs)
    if len(total) <= max_line:
        return [total]
    best = None
    for i in range(1, len(segs)):
        l1 = "".join(segs[:i]); l2 = "".join(segs[i:])
        if len(l1) <= max_line and len(l2) <= max_line:
            diff = abs(len(l1) - len(l2))
            if best is None or diff < best[0]:
                best = (diff, l1, l2)
    if best:
        return [best[1], best[2]]
    if len(total) <= max_line * 2:
        half = (len(total) + 1) // 2
        cut = half
        for i in range(half, max(0, half - 10), -1):
            if total[i - 1] in "，。！？；：、":
                cut = i
                break
        l1, l2 = total[:cut], total[cut:]
        return [l1, l2] if l2 else [l1]
    res = []
    while len(total) > max_line:
        res.append(total[:max_line]); total = total[max_line:]
    res.append(total)
    return res


def clean_subtitle_lines(lines: list[str]) -> list[str]:
    """抖音风去标点：行尾标点删除；句内逗号/顿号等改空格；仅保留问号、叹号。

    单句条目（如"是意料之外的账单。"）整体不带任何标点；
    多分句条目（如"记住、较真的人、不好惹"）分句间以空格分隔。
    """
    out = []
    for ln in lines:
        ln = ln.strip()
        ln = re.sub(r"[，。；：、,;:]$", "", ln)          # 行尾标点删除（保留？！）
        ln = re.sub(r"[，。；：、,;:]", " ", ln)          # 句内标点改空格
        ln = re.sub(r"\s+", " ", ln).strip()
        out.append(ln)
    return out


def fmt_ts(sec):
    sec = max(0.0, float(sec))
    h = int(sec // 3600); m = int((sec % 3600) // 60); s = sec % 60
    return "%02d:%02d:%06.3f" % (h, m, s)


def ass_ts(sec):
    sec = max(0.0, float(sec)); cs = int(round(sec * 100))
    h, rem = divmod(cs, 360000); m, rem = divmod(rem, 6000); s, c = divmod(rem, 100)
    return "%d:%02d:%02d.%02d" % (h, m, s, c)


# ── drama_factory 适配：分镜时间轴 + whisper 语音区间 ──────────────────
def probe_duration(path: Path, ff: str) -> float:
    r = subprocess.run(
        [ff, "-hide_banner", "-i", str(path.resolve())],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    m = re.search(r"Duration: (\d+):(\d+):([\d.]+)", r.stderr or "")
    if not m:
        raise RuntimeError(f"无法读取时长: {path}")
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))


def speech_spans(clip: Path, ff: str) -> list[tuple[float, float]]:
    """whisper 转写分镜音频，返回 (相对起点, 相对终点) 语音区间列表。"""
    _require_whisper()
    with tempfile.TemporaryDirectory() as td:
        wav = Path(td) / "a.wav"
        subprocess.run([ff, "-y", "-v", "error", "-i", str(clip.resolve()),
                        "-ar", "16000", "-ac", "1", str(wav.resolve())], check=True)
        r = subprocess.run(
            [WHISPER_BIN, "-m", WHISPER_MODEL, "-l", "zh", "-f", str(wav.resolve()), "-np", "-ml", "1"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
    spans = []
    # whisper-cli 的分段时间戳打在 stderr，stdout 是纯文本，两个流都要扫；
    # 时间戳格式为 [时:分:秒.毫秒]（毫秒 3 位，勿按厘秒解析）
    dur = probe_duration(clip, ff)
    for line in ((r.stdout or "") + "\n" + (r.stderr or "")).splitlines():
        m = re.search(r"\[(\d+):(\d+):(\d+)\.(\d+) --> (\d+):(\d+):(\d+)\.(\d+)\]\s*(\S.*)", line)
        if not m:
            continue
        g = [int(x) for x in m.groups()[:8]]
        s = g[0] * 3600 + g[1] * 60 + g[2] + g[3] / 1000
        e = g[4] * 3600 + g[5] * 60 + g[6] + g[7] / 1000
        if e > dur:  # 丢弃超出音频长度的幻觉时间戳
            continue
        if CJK.search(m.group(9)):  # 过滤纯标点/噪声段
            spans.append((s, e))
    return spans


def shot_dialogues(prompt: str) -> list[str]:
    """提取对白段。说话人标注后可能是连续多个引号块（如「好心」「假货」「苏晓彤」…），
    逐块拆开返回。"""
    segs = []
    for run in DIALOGUE.findall(prompt or ""):
        segs += re.findall(r"「([^」]+)」", run)
    return segs


def merge_short(chunks: list[str], min_chars: int = 6, max_total: int = 30) -> list[str]:
    """跨块合并碎片：显示字数少于 min_chars 的块并入相邻块，合并后不超过 max_total 字。"""
    merged: list[str] = []
    disp_len = lambda c: len(CJK.findall(c))  # 去标点后的显示字数
    for c in chunks:
        if not CJK.search(c):
            continue
        if merged and (disp_len(merged[-1]) < min_chars or disp_len(c) < min_chars) \
                and disp_len(merged[-1]) + disp_len(c) <= max_total:
            merged[-1] += c
        else:
            merged.append(c)
    return merged


def chunk_dialogue(seg: str, max_chars: int = 16, min_chars: int = 6) -> list[str]:
    """把长对白按标点切成句子、贪心打包成 ≤max_chars 的字幕块（抖音风短条）。

    打包后再做一轮短块合并：少于 min_chars 的碎片（如"啧、"被单独成句）并入
    相邻块，避免 1~3 字字幕快速闪现；合并后总长不超过 30 字（约 2 行）。
    """
    sentences = re.findall(r"[^，。！？；：、]+[，。！？；：、]?", seg)
    chunks, buf = [], ""
    for s in sentences:
        while len(buf) + len(s) > max_chars and buf:
            chunks.append(buf)
            buf = ""
        while len(s) > max_chars:  # 单句超长时硬切
            cut = s.rfind("，", 0, max_chars)
            cut = cut if cut > 4 else max_chars
            chunks.append(s[:cut])
            s = s[cut:]
        buf += s
    if buf.strip():
        chunks.append(buf)
    return merge_short(chunks, min_chars, 30)


def build_timeline(project_id: int) -> list[dict]:
    """返回成片绝对时间轴 [{start,end,text,sb_id}]。"""
    base = Path(ROOT) / "projects" / str(project_id)
    prompts = json.loads((base / "video_prompts.json").read_text(encoding="utf-8"))
    manifest = json.loads((base / "video_manifest.json").read_text(encoding="utf-8"))
    norm_dir = base / "normalized"
    ff = ffmpeg_exe()

    items = []
    offset = 0.0
    with tempfile.TemporaryDirectory() as td:
        for sb_id in sorted(manifest, key=int):
            norm = norm_dir / f"norm_{sb_id}.mp4"
            dur_src = norm if norm.exists() else Path(manifest[sb_id])
            dur = probe_duration(dur_src, ff)
            segs = shot_dialogues(prompts.get(sb_id, ""))
            spans = speech_spans(Path(manifest[sb_id]), ff) if segs else []
            if segs and spans:
                # 语音区间：首段起点 → 末段终点；先按对白段、再按字幕块两级按汉字数比例切分。
                # 各对白段的字幕块拼起来后做一次跨段碎片合并（连续引号块会被拆成多个对白段）
                s0, e0 = spans[0][0], spans[-1][1]
                flat = [c for seg in segs for c in chunk_dialogue(seg)]
                chunks = [(c, max(1, len(CJK.findall(c)))) for c in merge_short(flat)]
                total_w = sum(w for _, w in chunks)
                cur = offset + s0
                unit = (e0 - s0) / total_w if total_w else 0
                for text, w in chunks:
                    end = cur + unit * w
                    items.append({"start": min(cur, offset + dur - 0.1),
                                  "end": min(end, offset + dur - 0.05),
                                  "text": text, "sb_id": int(sb_id)})
                    cur = end
            offset += dur
    return items


def write_ass(items: list[dict], path: Path, fontsize: int, margin_v: int, max_line: int):
    STYLE_SUB = ("Style: Default,Microsoft YaHei,%d,&H00FFFFFF,&H000000FF,&H00000000,&H80000000,1,0,0,0,"
                 "100,100,0,0,1,5,3,2,50,50,%d,1" % (fontsize, margin_v))
    HEADER = ["[Script Info]", "ScriptType: v4.00+", "PlayResX: 1080", "PlayResY: 1920",
              "WrapStyle: 2", "ScaledBorderAndShadow: yes", "", "[V4+ Styles]",
              "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding"]
    EVENTS = ["[Events]", "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text"]
    events = ["Dialogue: 0,%s,%s,Default,,0,0,0,,%s" % (ass_ts(i["start"]), ass_ts(i["end"]),
                                                        "\n".join(clean_subtitle_lines(wrap_text(i["text"], max_line))).replace("\n", "\\N"))
              for i in items]
    path.write_text("\r\n".join(HEADER + [STYLE_SUB, ""] + EVENTS + events) + "\r\n", encoding="utf-8")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--project_id", type=int, required=True)
    ap.add_argument("--fontsize", type=int, default=66)
    ap.add_argument("--max-line", type=int, default=14)
    ap.add_argument("--margin-v", type=int, default=170)
    ap.add_argument("--burn", action="store_true", help="烧录字幕，输出 <项目名>_完整成片_字幕版.mp4")
    args = ap.parse_args()

    base = Path(ROOT) / "projects" / str(args.project_id)
    sub_dir = base / "subtitles"
    sub_dir.mkdir(exist_ok=True)
    movie = next(base.glob("*_完整成片.mp4"), None)
    if not movie:
        raise SystemExit("找不到 *_完整成片.mp4，请先运行 render 阶段")

    items = build_timeline(args.project_id)
    print(f"字幕条目 {len(items)} 条")

    # SRT
    srt = []
    for n, i in enumerate(items, 1):
        srt += [str(n), "%s --> %s" % (fmt_ts(i["start"]), fmt_ts(i["end"])),
                "\n".join(clean_subtitle_lines(wrap_text(i["text"], args.max_line))), ""]
    (sub_dir / "subtitle.srt").write_text("\n".join(srt), encoding="utf-8")
    write_ass(items, sub_dir / "combined.ass", args.fontsize, args.margin_v, args.max_line)
    print(f"subtitles written: {sub_dir / 'subtitle.srt'} | combined.ass")

    if args.burn:
        ff = ffmpeg_exe()
        out = base / movie.name.replace("_完整成片.mp4", "_完整成片_字幕版.mp4")
        ass_arg = str((sub_dir / "combined.ass").resolve()).replace("\\", "/").replace(":", "\\:")
        subprocess.run([ff, "-y", "-v", "error", "-i", str(movie.resolve()),
                        "-vf", f"ass='{ass_arg}'",
                        "-c:v", "libx264", "-preset", "fast", "-crf", "18", "-r", "24",
                        "-c:a", "copy", str(out.resolve())], check=True)
        print(f"字幕版成片: {out}")


if __name__ == "__main__":
    main()
