#!/usr/bin/env python3
import argparse
import json
import math
import os
import re
import subprocess
import sys
import threading
import webbrowser
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_ROOT_NAMES = ("原清单", "推荐17首")
AUDIO_SUFFIX = ".mp3"
LYRIC_SUFFIXES = (".lrc", ".LRC")

PICKER_SCRIPT = r"""
import sys
import tkinter as tk
from tkinter import filedialog
sys.stdout.reconfigure(encoding="utf-8")
root = tk.Tk()
root.withdraw()
root.attributes("-topmost", True)
selected = filedialog.askdirectory(parent=root, title="选择包含 MP3 的目录（自动扫描子目录）")
root.destroy()
print(selected)
"""


def normalize_path(value):
    path = Path(str(value)).expanduser()
    if not path.is_absolute():
        path = BASE_DIR / path
    return os.path.normcase(os.path.abspath(os.fspath(path)))


def unique_paths(values):
    result = []
    seen = set()
    for value in values:
        item = normalize_path(value)
        if item not in seen:
            seen.add(item)
            result.append(item)
    return result


def natural_key(value):
    return [int(part) if part.isdigit() else part.casefold()
            for part in re.split(r"(\d+)", str(value))]


def is_within(path, root):
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


class PlayerService:
    def __init__(self, config_path):
        self.config_path = Path(config_path).expanduser().resolve()
        self.lock = threading.RLock()
        self.config = self.load_config()
        if not self.config_path.exists():
            try:
                self.save_config()
            except OSError:
                pass

    def default_state(self):
        return {
            "track": None,
            "position": 0.0,
            "volume": 0.8,
            "selected": None,
            "scrollTop": None,
            "theme": "dark",
            "lyricSize": 13,
        }

    def default_config(self):
        return {
            "roots": unique_paths(BASE_DIR / name for name in DEFAULT_ROOT_NAMES),
            "removed": [],
            "order": [],
            "state": self.default_state(),
        }

    def sanitize_state(self, raw):
        defaults = self.default_state()
        if not isinstance(raw, dict):
            return defaults
        track = raw.get("track")
        if isinstance(track, str) and track.strip():
            track = normalize_path(track.strip())
        else:
            track = None
        selected = raw.get("selected")
        if isinstance(selected, str) and selected.strip():
            selected = normalize_path(selected.strip())
        else:
            selected = None
        try:
            position = float(raw.get("position", 0.0))
        except (TypeError, ValueError):
            position = 0.0
        if not math.isfinite(position) or position < 0:
            position = 0.0
        try:
            volume = float(raw.get("volume", 0.8))
        except (TypeError, ValueError):
            volume = 0.8
        if not math.isfinite(volume):
            volume = 0.8
        scroll_top = raw.get("scrollTop")
        if scroll_top is None:
            scroll_top = None
        else:
            try:
                scroll_top = float(scroll_top)
            except (TypeError, ValueError):
                scroll_top = None
            if not math.isfinite(scroll_top) or scroll_top < 0:
                scroll_top = None
            else:
                scroll_top = round(scroll_top, 1)
        theme = raw.get("theme")
        if theme not in {"dark", "light"}:
            # 旧配置没有该字段时返回 None，避免覆盖浏览器里已有的主题选择
            theme = "dark" if "theme" in raw else None
        lyric_size = raw.get("lyricSize")
        if lyric_size is None and "lyricSize" not in raw:
            lyric_size = None
        else:
            try:
                lyric_size = int(round(float(lyric_size)))
            except (TypeError, ValueError):
                lyric_size = 13
            lyric_size = min(26, max(10, lyric_size))
        return {
            "track": track,
            "position": round(position, 3),
            "volume": round(min(1.0, max(0.0, volume)), 3),
            "selected": selected,
            "scrollTop": scroll_top,
            "theme": theme,
            "lyricSize": lyric_size,
        }

    def load_config(self):
        if not self.config_path.exists():
            return self.default_config()
        try:
            data = json.loads(self.config_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise RuntimeError(f"无法读取歌单配置 {self.config_path}：{error}") from error
        defaults = self.default_config()
        return {
            "roots": unique_paths(data.get("roots", defaults["roots"])),
            "removed": unique_paths(data.get("removed", [])),
            "order": unique_paths(data.get("order", [])),
            "state": self.sanitize_state(data.get("state", defaults["state"])),
        }

    def save_state(self, raw):
        with self.lock:
            merged = {**self.config["state"], **(raw if isinstance(raw, dict) else {})}
            state = self.sanitize_state(merged)
            self.config["state"] = state
            self.save_config()
        return {"ok": True, "state": state}

    def save_config(self):
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.config_path.with_name(self.config_path.name + ".tmp")
        temporary.write_text(
            json.dumps(self.config, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(temporary, self.config_path)

    def scan_tracks(self):
        tracks = []
        errors = []
        seen = set()

        for root_id in self.config["roots"]:
            root = Path(root_id)
            if not root.is_dir():
                errors.append(f"目录不可用：{root}")
                continue

            files = []

            def on_walk_error(error):
                errors.append(f"无法读取目录：{error}")

            for directory, dirnames, filenames in os.walk(root, onerror=on_walk_error):
                dirnames.sort(key=natural_key)
                for filename in filenames:
                    if not filename.lower().endswith(AUDIO_SUFFIX):
                        continue
                    file_path = Path(directory) / filename
                    if file_path.is_symlink() or not file_path.is_file():
                        continue
                    relative = file_path.relative_to(root)
                    sort_key = tuple(natural_key(part) for part in relative.parts)
                    files.append((sort_key, file_path, relative))

            files.sort(key=lambda item: item[0])
            for _, file_path, relative in files:
                track_id = normalize_path(file_path)
                if track_id in seen:
                    continue
                seen.add(track_id)

                parent = relative.parent
                folder = root.name if str(parent) == "." else str(Path(root.name) / parent)
                lyric_path = None
                for suffix in LYRIC_SUFFIXES:
                    candidate = file_path.with_suffix(suffix)
                    if candidate.is_file():
                        lyric_path = candidate
                        break

                track = {
                    "id": track_id,
                    "name": file_path.stem,
                    "folder": folder,
                    "url": "/media?" + urlencode({"path": track_id}),
                }
                if lyric_path:
                    track["lyricsUrl"] = "/media?" + urlencode({
                        "path": normalize_path(lyric_path)
                    })
                tracks.append(track)

        return tracks, errors

    def ordered_tracks(self, tracks):
        rank = {track_id: index for index, track_id in enumerate(self.config["order"])}
        return sorted(
            tracks,
            key=lambda track: (0, rank[track["id"]]) if track["id"] in rank else (1, 0),
        )

    def playlist(self):
        with self.lock:
            all_tracks, errors = self.scan_tracks()
            removed = set(self.config["removed"])
            tracks = [
                track for track in self.ordered_tracks(all_tracks)
                if track["id"] not in removed
            ]
            return {
                "tracks": tracks,
                "errors": errors,
                "rootCount": len(self.config["roots"]),
                "state": dict(self.config["state"]),
            }

    def add_root(self, raw_path):
        if not isinstance(raw_path, str) or not raw_path.strip():
            raise ApiError(400, "没有选择目录")
        root_id = normalize_path(raw_path.strip())
        root = Path(root_id)
        if not root.is_dir():
            raise ApiError(400, f"目录不存在或无法访问：{root}")

        with self.lock:
            already_exists = root_id in self.config["roots"]
            restored = 0
            if already_exists:
                kept_removed = []
                for track_id in self.config["removed"]:
                    if is_within(Path(track_id), root):
                        restored += 1
                    else:
                        kept_removed.append(track_id)
                self.config["removed"] = kept_removed
            else:
                self.config["roots"].append(root_id)
            self.save_config()
            result = self.playlist()
            result.update({
                "added": not already_exists,
                "restored": restored,
                "path": root_id,
            })
            return result

    def remove_track(self, track_id):
        with self.lock:
            all_tracks, _ = self.scan_tracks()
            if track_id not in {track["id"] for track in all_tracks}:
                raise ApiError(404, "找不到这首歌曲")
            if track_id not in self.config["removed"]:
                self.config["removed"].append(track_id)
                self.save_config()
            return self.playlist()

    def move_track(self, track_id, direction):
        if direction not in ("up", "down"):
            raise ApiError(400, "无效的移动方向")

        with self.lock:
            all_tracks, _ = self.scan_tracks()
            ordered = self.ordered_tracks(all_tracks)
            removed = set(self.config["removed"])
            visible = [track for track in ordered if track["id"] not in removed]
            visible_ids = [track["id"] for track in visible]
            if track_id not in visible_ids:
                raise ApiError(404, "歌单中找不到这首歌曲")

            current_position = visible_ids.index(track_id)
            target_position = current_position + (-1 if direction == "up" else 1)
            if target_position < 0 or target_position >= len(visible_ids):
                return self.playlist()

            target_id = visible_ids[target_position]
            full_order = list(self.config["order"])
            known = set(full_order)
            for track in ordered:
                if track["id"] not in known:
                    full_order.append(track["id"])
                    known.add(track["id"])

            current_raw = full_order.index(track_id)
            target_raw = full_order.index(target_id)
            full_order[current_raw], full_order[target_raw] = (
                full_order[target_raw], full_order[current_raw]
            )
            self.config["order"] = full_order
            self.save_config()
            return self.playlist()

    def resolve_media(self, raw_path):
        if not raw_path:
            raise ApiError(400, "缺少文件路径")
        path = Path(normalize_path(raw_path))
        if path.suffix.lower() not in (AUDIO_SUFFIX, ".lrc"):
            raise ApiError(403, "不支持的媒体类型")
        try:
            resolved = path.resolve(strict=True)
        except (OSError, RuntimeError):
            raise ApiError(404, "文件不存在")
        if not resolved.is_file():
            raise ApiError(404, "文件不存在")

        with self.lock:
            roots = [Path(root) for root in self.config["roots"]]
        for root in roots:
            try:
                resolved_root = root.resolve(strict=True)
            except (OSError, RuntimeError):
                continue
            if is_within(resolved, resolved_root):
                return resolved
        raise ApiError(404, "文件不在已添加的目录中")


class PlayerHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


class PlayerHandler(BaseHTTPRequestHandler):
    server_version = "LocalMusicPlayer/1.0"

    @property
    def service(self):
        return self.server.service

    def host_allowed(self):
        hostname = urlsplit("//" + self.headers.get("Host", "")).hostname
        return hostname in ("127.0.0.1", "localhost")

    def send_bytes(self, status, content_type, body, extra_headers=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def send_json(self, payload, status=200):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_bytes(status, "application/json; charset=utf-8", body)

    def send_api_error(self, error):
        self.send_json({"error": error.message}, error.status)

    def read_json(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            raise ApiError(400, "无效的请求长度")
        if length < 0 or length > 1_000_000:
            raise ApiError(400, "请求内容过大")
        if length == 0:
            return {}
        try:
            data = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ApiError(400, "无效的 JSON 请求")
        if not isinstance(data, dict):
            raise ApiError(400, "请求必须是 JSON 对象")
        return data

    def do_GET(self):
        if not self.host_allowed():
            self.send_json({"error": "禁止访问"}, 403)
            return
        parsed = urlsplit(self.path)
        try:
            if parsed.path == "/api/playlist":
                self.send_json(self.service.playlist())
                return
            if parsed.path == "/media":
                query = parse_qs(parsed.query)
                self.serve_media(query.get("path", [""])[0])
                return
            if parsed.path in ("/", "/player.html"):
                body = (BASE_DIR / "player.html").read_bytes()
                self.send_bytes(200, "text/html; charset=utf-8", body)
                return
            if parsed.path == "/favicon.ico":
                self.send_response(204)
                self.end_headers()
                return
            self.send_json({"error": "未找到页面"}, 404)
        except ApiError as error:
            self.send_api_error(error)
        except ConnectionError:
            return
        except Exception as error:
            self.log_error("GET %s failed: %r", self.path, error)
            self.send_json({"error": "服务器读取失败"}, 500)

    def do_HEAD(self):
        if not self.host_allowed():
            self.send_response(403)
            self.end_headers()
            return
        parsed = urlsplit(self.path)
        try:
            if parsed.path in ("/", "/player.html"):
                body = (BASE_DIR / "player.html").read_bytes()
                self.send_bytes(200, "text/html; charset=utf-8", body)
                return
            if parsed.path == "/media":
                query = parse_qs(parsed.query)
                self.serve_media(query.get("path", [""])[0])
                return
            self.send_response(404)
            self.end_headers()
        except ApiError as error:
            self.send_json({"error": error.message}, error.status)

    def do_POST(self):
        if not self.host_allowed():
            self.send_json({"error": "禁止访问"}, 403)
            return
        parsed = urlsplit(self.path)
        try:
            if parsed.path == "/api/pick-folder":
                result = subprocess.run(
                    [sys.executable, "-c", PICKER_SCRIPT],
                    capture_output=True,
                    encoding="utf-8",
                    errors="replace",
                    check=False,
                )
                if result.returncode != 0:
                    raise ApiError(500, "无法打开文件夹选择框")
                self.send_json({"path": result.stdout.strip()})
                return

            data = self.read_json()
            if parsed.path == "/api/roots":
                self.send_json(self.service.add_root(data.get("path")))
                return
            if parsed.path == "/api/remove":
                self.send_json(self.service.remove_track(data.get("id", "")))
                return
            if parsed.path == "/api/move":
                self.send_json(self.service.move_track(
                    data.get("id", ""), data.get("direction", "")
                ))
                return
            if parsed.path == "/api/state":
                self.send_json(self.service.save_state(data))
                return
            self.send_json({"error": "未找到接口"}, 404)
        except ApiError as error:
            self.send_api_error(error)
        except ConnectionError:
            return
        except Exception as error:
            self.log_error("POST %s failed: %r", self.path, error)
            self.send_json({"error": "服务器处理失败"}, 500)

    def serve_media(self, raw_path):
        file_path = self.service.resolve_media(raw_path)
        file_size = file_path.stat().st_size
        content_type = "audio/mpeg" if file_path.suffix.lower() == ".mp3" else "text/plain; charset=utf-8"
        start = 0
        end = file_size - 1
        status = 200
        extra_headers = {
            "Accept-Ranges": "bytes",
            "Last-Modified": formatdate(file_path.stat().st_mtime, usegmt=True),
        }

        range_header = self.headers.get("Range", "").strip()
        if range_header:
            match = re.fullmatch(r"bytes=(\d*)-(\d*)", range_header)
            if not match or (not match.group(1) and not match.group(2)) or "," in range_header:
                self.send_bytes(
                    416,
                    "text/plain; charset=utf-8",
                    b"Invalid range",
                    {"Content-Range": f"bytes */{file_size}"},
                )
                return

            first, last = match.groups()
            if not first:
                suffix_length = int(last)
                if suffix_length <= 0:
                    self.send_bytes(
                        416,
                        "text/plain; charset=utf-8",
                        b"Invalid range",
                        {"Content-Range": f"bytes */{file_size}"},
                    )
                    return
                start = max(0, file_size - suffix_length)
            else:
                start = int(first)
                if last:
                    end = int(last)
            if start >= file_size or start > end:
                self.send_bytes(
                    416,
                    "text/plain; charset=utf-8",
                    b"Invalid range",
                    {"Content-Range": f"bytes */{file_size}"},
                )
                return
            end = min(end, file_size - 1)
            status = 206
            extra_headers["Content-Range"] = f"bytes {start}-{end}/{file_size}"

        length = max(0, end - start + 1) if file_size else 0
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-cache")
        for key, value in extra_headers.items():
            self.send_header(key, value)
        self.end_headers()

        if self.command == "HEAD" or length == 0:
            return
        with file_path.open("rb") as file:
            file.seek(start)
            remaining = length
            while remaining:
                chunk = file.read(min(65536, remaining))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)

    def log_request(self, code="-", size="-"):
        # 只记录出错的请求，正常访问（尤其是 /api/state 轮询）不刷屏
        if isinstance(code, int) and code >= 400:
            super().log_request(code, size)


def main():
    parser = argparse.ArgumentParser(description="本地精选歌单播放器")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--config", type=Path, default=BASE_DIR / "player_config.json")
    parser.add_argument("--open", action="store_true", dest="open_browser")
    args = parser.parse_args()

    service = PlayerService(args.config)
    server = PlayerHTTPServer(("127.0.0.1", args.port), PlayerHandler)
    server.service = service
    url = f"http://127.0.0.1:{args.port}/player.html"
    print(f"播放器已启动：{url}", flush=True)
    print("关闭此窗口即可停止播放器服务。", flush=True)
    if args.open_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
