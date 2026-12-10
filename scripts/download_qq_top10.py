#!/usr/bin/env python3
"""下载 QQ 音乐排行榜前 N 首，转成 MP3 并保存同名 LRC 歌词。

依赖：pip install musicdl mutagen imageio-ffmpeg

用法示例：
    python scripts/download_qq_top10.py
    python scripts/download_qq_top10.py --chart-id 26 --limit 10 --bitrate 192k
"""
import argparse
import json
import re
import shutil
import subprocess
import sys
import unicodedata
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

import imageio_ffmpeg
from mutagen.mp3 import MP3

from musicdl import musicdl

CHART_URL = (
    "https://c.y.qq.com/v8/fcg-bin/fcg_v8_toplist_cp.fcg"
    "?topid={chart_id}&format=json&inCharset=utf8&outCharset=utf-8&notice=0"
    "&platform=yqq.json&needNewCode=0&tpl=3&page=detail&type=top"
    "&song_begin=0&song_num={limit}"
)
HEADERS = {
    "Referer": "https://y.qq.com/",
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
    ),
}


def fetch_chart(chart_id, limit):
    request = urllib.request.Request(
        CHART_URL.format(chart_id=chart_id, limit=limit), headers=HEADERS
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        data = json.loads(response.read().decode("utf-8"))
    songs = []
    for index, row in enumerate(data["songlist"], start=1):
        info = row["data"]
        songs.append(
            {
                "rank": index,
                "title": info["songname"],
                "singers": "/".join(singer["name"] for singer in info["singer"]),
            }
        )
    return data["topinfo"]["ListName"], songs


def norm(text):
    text = unicodedata.normalize("NFKC", str(text)).lower()
    return re.sub(r"[\s\-_·,，.。!！?？'\"“”‘’()（）\[\]【】/&、]", "", text)


def core(text):
    return norm(re.sub(r"[\(（\[【].*?[\)）\]】]", "", str(text)))


def singer_parts(text):
    return {norm(part) for part in re.split(r"[/&,，、]", str(text)) if norm(part)}


def singer_core_parts(text):
    return {core(part) for part in re.split(r"[/&,，、]", str(text)) if core(part)}


def match_score(song, candidate):
    """只接受歌名和歌手都对得上的候选，分数越高越可信。"""
    title_ok = norm(song["title"]) == norm(candidate.song_name)
    title_core_ok = bool(core(song["title"])) and core(song["title"]) == core(candidate.song_name)
    singers_ok = bool(singer_parts(song["singers"]) & singer_parts(candidate.singers))
    singers_core_ok = bool(singer_core_parts(song["singers"]) & singer_core_parts(candidate.singers))
    if not (title_ok or title_core_ok) or not (singers_ok or singers_core_ok):
        return None
    return (2 if title_ok else 0) + (1 if singers_ok else 0)


def safe_name(text):
    text = str(text).replace("\r", " ").replace("\n", " ")
    text = re.sub(r'[<>:"/\\|?*]', " ", text)
    return re.sub(r"\s+", " ", text).strip().rstrip(".")


def convert_to_mp3(source, target, bitrate):
    if source.suffix.lower() == ".mp3":
        shutil.copy2(source, target)
        return None
    command = [
        imageio_ffmpeg.get_ffmpeg_exe(), "-y", "-i", str(source), "-vn",
        "-codec:a", "libmp3lame", "-b:a", bitrate,
        "-map_metadata", "0", "-id3v2_version", "3", str(target),
    ]
    result = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", errors="ignore")
    if result.returncode != 0 or not target.exists():
        return result.stderr[-300:]
    return None


def download_song(client, song, out_dir, raw_dir, bitrate):
    print(f"\n[{song['rank']}] 搜索：{song['title']} - {song['singers']}", flush=True)
    items = client.search(f"{song['title']} {song['singers'].split('/')[0]}")["KuwoMusicClient"]
    scored = [
        (score, item)
        for item in items
        if (score := match_score(song, item)) is not None
        and item.ext in {"flac", "mp3"}
        and item.duration_s >= 60
    ]
    scored.sort(key=lambda pair: (pair[0], pair[1].file_size_bytes), reverse=True)
    if not scored:
        return False, "未找到匹配歌曲"

    print(f"  匹配到 {len(scored)} 个候选", flush=True)
    downloaded = None
    for _, candidate in scored[:3]:
        try:
            result = client.download([candidate])
            if result:
                downloaded = result[0]
                break
        except Exception as error:
            print(f"  下载重试：{error}", flush=True)
    if not downloaded:
        return False, "下载失败"

    source = Path(downloaded.save_path)
    stem = f"{song['rank']:02d} {safe_name(song['title'])} - {safe_name(song['singers'])}"
    target = out_dir / f"{stem}.mp3"
    error = convert_to_mp3(source, target, bitrate)
    if error:
        return False, f"转码失败：{error}"
    lyrics = source.with_suffix(".lrc")
    if lyrics.exists():
        shutil.copy2(lyrics, out_dir / f"{stem}.lrc")
    if source.suffix.lower() != ".mp3":
        source.unlink(missing_ok=True)

    audio = MP3(target)
    return True, f"{audio.info.length:.1f}s {audio.info.bitrate // 1000}kbps"


def main():
    parser = argparse.ArgumentParser(description="下载 QQ 音乐排行榜前 N 首为 MP3")
    parser.add_argument("--chart-id", type=int, default=26, help="榜单 ID，默认 26（巅峰榜·热歌）")
    parser.add_argument("--limit", type=int, default=10, help="下载前几名，默认 10")
    parser.add_argument("--bitrate", default="192k", help="MP3 比特率，默认 192k")
    parser.add_argument(
        "--out",
        type=Path,
        default=REPO_ROOT / "musicdl_outputs" / "QQ热歌榜Top10",
        help="MP3 输出目录",
    )
    parser.add_argument("--raw", type=Path, default=None, help="临时下载目录，默认使用系统临时目录")
    args = parser.parse_args()

    out_dir = args.out.resolve()
    raw_dir = (args.raw or Path(__import__("tempfile").gettempdir()) / "musicdl_chart_raw").resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    raw_dir.mkdir(parents=True, exist_ok=True)

    chart_name, songs = fetch_chart(args.chart_id, args.limit)
    print(f"榜单：{chart_name}（{len(songs)} 首）", flush=True)

    client = musicdl.MusicClient(
        music_sources=["KuwoMusicClient"],
        init_music_clients_cfg={
            "KuwoMusicClient": {"work_dir": str(raw_dir), "search_size_per_source": 10}
        },
    )

    results = []
    for song in songs:
        try:
            ok, note = download_song(client, song, out_dir, raw_dir, args.bitrate)
        except Exception as error:
            ok, note = False, str(error)
        results.append((song, ok, note))
        print(f"  {'OK' if ok else 'FAIL'}：{note}", flush=True)

    print(f"\n汇总：成功 {sum(1 for _, ok, _ in results if ok)}/{len(results)}", flush=True)
    for song, ok, note in results:
        print(f"  {song['rank']:>2}. {'OK ' if ok else 'FAIL'} {song['title']} - {song['singers']} {note}", flush=True)
    print(f"\n输出目录：{out_dir}", flush=True)
    return 0 if all(ok for _, ok, _ in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
