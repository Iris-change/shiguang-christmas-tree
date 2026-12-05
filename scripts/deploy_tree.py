#!/usr/bin/env python3
"""Deploy and personalize「拾光圣诞 · 手势粒子树」to a local folder (default: Desktop)."""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
import webbrowser
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parent.parent
APP_TEMPLATE_DIR = SKILL_DIR / "assets" / "app"
START_SERVER_SCRIPT = SKILL_DIR / "scripts" / "start_server.py"
CACHE_DIR = Path.home() / ".shiguang-christmas-cache"

MAX_PHOTOS = 21
MAX_PHOTO_BYTES = 25 * 1024 * 1024
ALLOWED_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp"}
ALLOWED_THEMES = ("classic", "ice", "rose", "champagne")
ALLOWED_SHAPES = ("tree", "cloud", "ring", "heart")
ALLOWED_GREENERY = ("accent", "balanced", "lush")

MEDIAPIPE_VERSION = "1.2.3"
MEDIAPIPE_TARBALL_MIRRORS = [
    f"https://registry.npmmirror.com/@mediapipe/tasks-vision/-/tasks-vision-{MEDIAPIPE_VERSION}.tgz",
    f"https://registry.npmjs.org/@mediapipe/tasks-vision/-/tasks-vision-{MEDIAPIPE_VERSION}.tgz",
]
MEDIAPIPE_WHITELIST = {
    "package/vision_bundle.mjs": "vision_bundle.mjs",
    "package/wasm/vision_wasm_internal.js": "wasm/vision_wasm_internal.js",
    "package/wasm/vision_wasm_internal.wasm": "wasm/vision_wasm_internal.wasm",
    "package/wasm/vision_wasm_module_internal.js": "wasm/vision_wasm_module_internal.js",
    "package/wasm/vision_wasm_module_internal.wasm": "wasm/vision_wasm_module_internal.wasm",
}
MEDIAPIPE_MIN_SIZES = {
    "vision_bundle.mjs": 50_000,
    "wasm/vision_wasm_internal.js": 50_000,
    "wasm/vision_wasm_internal.wasm": 1_000_000,
    "wasm/vision_wasm_module_internal.js": 50_000,
    "wasm/vision_wasm_module_internal.wasm": 1_000_000,
}

HAND_MODEL_MIRRORS = [
    "https://hf-mirror.com/litert-community/MediaPipe-HandLandmarker-Full/resolve/main/hand_landmarker.task",
    "https://hf-mirror.com/ipsilondev/mediapipe-hand-landmarker/resolve/main/hand_landmarker.task",
    "https://storage.googleapis.com/mediapipe-models/hand_landmarker/hand_landmarker/float16/1/hand_landmarker.task",
]
HAND_MODEL_MIN_BYTES = 1_000_000
USER_AGENT = "Mozilla/5.0 (compatible; ShiguangChristmasSkill/1.0)"


def get_desktop_dir() -> Path:
    if sys.platform == "win32":
        try:
            import winreg  # type: ignore

            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
            ) as key:
                value, _ = winreg.QueryValueEx(key, "Desktop")
                expanded = Path(os.path.expandvars(value))
                if expanded.is_dir():
                    return expanded
        except Exception:
            pass
        for candidate in (Path.home() / "Desktop", Path.home() / "OneDrive" / "Desktop"):
            if candidate.is_dir():
                return candidate
        return Path.home() / "Desktop"

    desktop = Path.home() / "Desktop"
    return desktop if desktop.is_dir() else Path.home()


def natural_sort_key(path: Path) -> list[object]:
    return [int(part) if part.isdigit() else part.lower() for part in re.split(r"(\d+)", path.name)]


def decode_multiline(text: str | None) -> str | None:
    if text is None:
        return None
    return text.replace("\\n", "\n")


def root_fingerprint(root: Path) -> str:
    normalized = os.path.normcase(os.path.realpath(str(root)))
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]


def is_port_occupied(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind(("127.0.0.1", port))
            return False
        except OSError:
            return True


def probe_single_port(port: int, expected: str) -> bool:
    if not is_port_occupied(port):
        return False
    conn = None
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=0.5)
        conn.request("HEAD", "/")
        resp = conn.getresponse()
        resp.read()
        return resp.status == 200 and resp.getheader("X-Shiguang-Root") == expected
    except OSError:
        return False
    finally:
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass


def read_state_port(dest: Path) -> int | None:
    state_path = dest / ".server.json"
    if not state_path.is_file():
        return None
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        port = data.get("port")
        return int(port) if isinstance(port, int) and 1 <= port <= 65535 else None
    except Exception:
        return None


def find_existing_or_free_port(dest: Path, preferred_port: int, span: int = 50) -> tuple[int | None, int]:
    expected = root_fingerprint(dest)
    state_port = read_state_port(dest)
    if state_port is not None and probe_single_port(state_port, expected):
        return state_port, state_port

    for port in range(preferred_port, preferred_port + span + 1):
        if not is_port_occupied(port):
            return None, port
        if probe_single_port(port, expected):
            return port, port
    raise RuntimeError(f"找不到可用本地端口 ({preferred_port}-{preferred_port + span})")


def wait_for_server(dest: Path, expected_fingerprint: str, timeout_sec: float = 8.0) -> int | None:
    state_path = dest / ".server.json"
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        port: int | None = None
        if state_path.is_file():
            try:
                data = json.loads(state_path.read_text(encoding="utf-8"))
                if data.get("fingerprint") == expected_fingerprint and isinstance(data.get("port"), int):
                    port = data["port"]
            except Exception:
                port = None
        if port is None:
            time.sleep(0.08)
            continue
        conn = None
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=0.5)
            conn.request("HEAD", "/")
            resp = conn.getresponse()
            resp.read()
            if resp.status == 200 and resp.getheader("X-Shiguang-Root") == expected_fingerprint:
                return port
        except OSError:
            pass
        finally:
            if conn is not None:
                try:
                    conn.close()
                except OSError:
                    pass
        time.sleep(0.08)
    return None


def copy_app_template(dest: Path) -> None:
    if not APP_TEMPLATE_DIR.is_dir():
        raise FileNotFoundError(f"缺少技能模板目录: {APP_TEMPLATE_DIR}")
    dest.mkdir(parents=True, exist_ok=True)
    for src_path in APP_TEMPLATE_DIR.rglob("*"):
        rel = src_path.relative_to(APP_TEMPLATE_DIR)
        if rel == Path("custom-config.json"):
            continue
        dst_path = dest / rel
        if src_path.is_dir():
            dst_path.mkdir(parents=True, exist_ok=True)
        else:
            dst_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_path, dst_path)
    shutil.copy2(START_SERVER_SCRIPT, dest / "start_server.py")


def collect_photos(photos_dirs: list[Path], photo_files: list[Path]) -> list[Path]:
    found: list[Path] = []
    seen: set[str] = set()

    def _add(p: Path) -> None:
        if not p.is_file():
            return
        if p.suffix.lower() not in ALLOWED_IMAGE_EXTS:
            return
        try:
            if p.stat().st_size <= 0 or p.stat().st_size > MAX_PHOTO_BYTES:
                return
        except OSError:
            return
        key = os.path.normcase(os.path.realpath(str(p)))
        if key not in seen:
            seen.add(key)
            found.append(p)

    for directory in photos_dirs:
        if directory.is_dir():
            candidates = sorted(directory.iterdir(), key=natural_sort_key)
            for item in candidates:
                _add(item)
    for file_path in photo_files:
        _add(file_path)

    return found[:MAX_PHOTOS]


def sync_photos(
    dest: Path,
    photos_dirs: list[Path],
    photo_files: list[Path],
    reset_photos: bool,
    existing_photos: list[dict],
) -> tuple[list[dict], bool]:
    photos_root = dest / "photos"
    has_new_inputs = bool(photos_dirs or photo_files)

    if reset_photos and not has_new_inputs:
        if photos_root.exists():
            shutil.rmtree(photos_root)
        return [], True

    if has_new_inputs:
        selected = collect_photos(photos_dirs, photo_files)
        if photos_root.exists():
            shutil.rmtree(photos_root)
        photos_root.mkdir(parents=True, exist_ok=True)
        entries: list[dict] = []
        for idx, src_file in enumerate(selected, start=1):
            ext = src_file.suffix.lower()
            if ext == ".jpeg":
                ext = ".jpg"
            target_name = f"photo-{idx:02d}{ext}"
            shutil.copy2(src_file, photos_root / target_name)
            entries.append({"src": f"/photos/{target_name}", "title": src_file.stem})
        return entries, True

    preserved: list[dict] = []
    for item in existing_photos:
        if not isinstance(item, dict):
            continue
        src = str(item.get("src", ""))
        if not src.startswith("/photos/"):
            continue
        rel = src.lstrip("/")
        if (dest / rel).is_file():
            preserved.append({"src": src, "title": str(item.get("title") or Path(rel).stem)})
    return preserved[:MAX_PHOTOS], False


def download_file(urls: list[str], target_path: Path, min_bytes: int, label: str) -> bool:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    for url in urls:
        tmp_path = target_path.with_suffix(target_path.suffix + ".part")
        try:
            print(f"正在下载 {label}: {url}", flush=True)
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=35) as resp, tmp_path.open("wb") as out:
                shutil.copyfileobj(resp, out, length=128 * 1024)
            if tmp_path.stat().st_size >= min_bytes:
                os.replace(tmp_path, target_path)
                return True
            print(f"警告：{label} 文件大小异常 ({tmp_path.stat().st_size} bytes)，尝试下一个镜像…", file=sys.stderr)
        except Exception as exc:
            print(f"警告：从 {url} 下载 {label} 失败 ({exc})，尝试下一个镜像…", file=sys.stderr)
        finally:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
    return False


def has_valid_mediapipe(base_dir: Path) -> bool:
    for rel, min_size in MEDIAPIPE_MIN_SIZES.items():
        p = base_dir / rel
        if not p.is_file() or p.stat().st_size < min_size:
            return False
    return True


def copy_mediapipe_files(src_dir: Path, dst_dir: Path) -> bool:
    if not has_valid_mediapipe(src_dir):
        return False
    for rel in MEDIAPIPE_MIN_SIZES:
        target = dst_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_dir / rel, target)
    return True


def ensure_mediapipe(dest: Path, assets_source: Path | None, skip_download: bool) -> bool:
    dest_mp = dest / "vendor" / "mediapipe"
    cache_mp = CACHE_DIR / f"mediapipe-{MEDIAPIPE_VERSION}"

    if has_valid_mediapipe(dest_mp):
        return True

    if assets_source is not None:
        for candidate in (
            assets_source / "node_modules" / "@mediapipe" / "tasks-vision",
            assets_source / "vendor" / "mediapipe",
        ):
            if has_valid_mediapipe(candidate):
                copy_mediapipe_files(candidate, cache_mp)
                return copy_mediapipe_files(candidate, dest_mp)

    if has_valid_mediapipe(cache_mp):
        return copy_mediapipe_files(cache_mp, dest_mp)

    if skip_download:
        return False

    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="shiguang-mp-") as tmpdir:
        tgz_path = Path(tmpdir) / "tasks-vision.tgz"
        if not download_file(MEDIAPIPE_TARBALL_MIRRORS, tgz_path, 500_000, "MediaPipe 手势运行库"):
            return False
        try:
            cache_mp.mkdir(parents=True, exist_ok=True)
            with tarfile.open(tgz_path, "r:gz") as tf:
                for member in tf.getmembers():
                    if not member.isfile():
                        continue
                    norm_name = member.name.lstrip("./")
                    mapped = MEDIAPIPE_WHITELIST.get(norm_name)
                    if not mapped:
                        continue
                    extracted = tf.extractfile(member)
                    if extracted is None:
                        continue
                    out_file = cache_mp / mapped
                    out_file.parent.mkdir(parents=True, exist_ok=True)
                    tmp_out = out_file.with_suffix(out_file.suffix + ".part")
                    with extracted, tmp_out.open("wb") as fh:
                        shutil.copyfileobj(extracted, fh)
                    os.replace(tmp_out, out_file)
        except Exception as exc:
            print(f"警告：解压 MediaPipe 运行库失败: {exc}", file=sys.stderr)
            return False

    return copy_mediapipe_files(cache_mp, dest_mp)


def ensure_hand_model(dest: Path, assets_source: Path | None, skip_download: bool) -> bool:
    dest_model = dest / "public" / "models" / "hand_landmarker.task"
    cache_model = CACHE_DIR / "hand_landmarker.task"

    if dest_model.is_file() and dest_model.stat().st_size >= HAND_MODEL_MIN_BYTES:
        return True

    if assets_source is not None:
        for candidate in (
            assets_source / "public" / "models" / "hand_landmarker.task",
            assets_source / "hand_landmarker.task",
        ):
            if candidate.is_file() and candidate.stat().st_size >= HAND_MODEL_MIN_BYTES:
                cache_model.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(candidate, cache_model)
                dest_model.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(candidate, dest_model)
                return True

    if cache_model.is_file() and cache_model.stat().st_size >= HAND_MODEL_MIN_BYTES:
        dest_model.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(cache_model, dest_model)
        return True

    if skip_download:
        return False

    if not download_file(HAND_MODEL_MIRRORS, cache_model, HAND_MODEL_MIN_BYTES, "hand_landmarker.task 手势模型"):
        return False

    dest_model.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(cache_model, dest_model)
    return True


def write_launchers(dest: Path, desktop_dir: Path, create_desktop_shortcut: bool) -> Path:
    local_bat = dest / "点我打开圣诞树.bat"
    local_bat_content = (
        "@echo off\r\n"
        "chcp 65001 >nul\r\n"
        "title 拾光圣诞 · 手势粒子树\r\n"
        "cd /d \"%~dp0\"\r\n"
        "where py >nul 2>nul && (py -3 \"%~dp0start_server.py\" & goto :done)\r\n"
        "where python >nul 2>nul && (python \"%~dp0start_server.py\" & goto :done)\r\n"
        "where python3 >nul 2>nul && (python3 \"%~dp0start_server.py\" & goto :done)\r\n"
        "echo 未检测到 Python 3，请先安装 Python 3 后再双击运行。\r\n"
        "pause\r\n"
        ":done\r\n"
    )
    local_bat.write_bytes(local_bat_content.encode("utf-8"))

    local_cmd = dest / "点我打开圣诞树.command"
    local_cmd_content = (
        "#!/usr/bin/env bash\n"
        "set -e\n"
        "DIR=\"$(cd \"$(dirname \"$0\")\" && pwd)\"\n"
        "cd \"$DIR\"\n"
        "if command -v python3 >/dev/null 2>&1; then\n"
        "  exec python3 \"$DIR/start_server.py\"\n"
        "elif command -v python >/dev/null 2>&1; then\n"
        "  exec python \"$DIR/start_server.py\"\n"
        "else\n"
        "  echo \"未检测到 Python 3，请先安装 Python 3。\"\n"
        "  read -r -p \"按回车键退出...\"\n"
        "fi\n"
    )
    local_cmd.write_bytes(local_cmd_content.encode("utf-8"))
    try:
        local_cmd.chmod(0o755)
    except OSError:
        pass

    primary_launcher = local_bat if sys.platform == "win32" else local_cmd
    same_as_desktop = os.path.normcase(os.path.realpath(str(dest))) == os.path.normcase(os.path.realpath(str(desktop_dir)))

    if create_desktop_shortcut and desktop_dir.is_dir() and not same_as_desktop:
        server_abs = str((dest / "start_server.py").resolve())
        dest_abs = str(dest.resolve())
        if sys.platform == "win32":
            shortcut = desktop_dir / "打开拾光圣诞树.bat"
            shortcut_content = (
                "@echo off\r\n"
                "chcp 65001 >nul\r\n"
                "title 拾光圣诞 · 手势粒子树\r\n"
                f"cd /d \"{dest_abs}\"\r\n"
                f"where py >nul 2>nul && (py -3 \"{server_abs}\" & goto :done)\r\n"
                f"where python >nul 2>nul && (python \"{server_abs}\" & goto :done)\r\n"
                f"where python3 >nul 2>nul && (python3 \"{server_abs}\" & goto :done)\r\n"
                "echo 未检测到 Python 3，请先安装 Python 3 后再双击运行。\r\n"
                "pause\r\n"
                ":done\r\n"
            )
            shortcut.write_bytes(shortcut_content.encode("utf-8"))
            primary_launcher = shortcut
        else:
            shortcut = desktop_dir / "打开拾光圣诞树.command"
            shortcut_content = (
                "#!/usr/bin/env bash\n"
                "set -e\n"
                f"cd \"{dest_abs}\"\n"
                "if command -v python3 >/dev/null 2>&1; then\n"
                f"  exec python3 \"{server_abs}\"\n"
                "elif command -v python >/dev/null 2>&1; then\n"
                f"  exec python \"{server_abs}\"\n"
                "else\n"
                "  echo \"未检测到 Python 3，请先安装 Python 3。\"\n"
                "  read -r -p \"按回车键退出...\"\n"
                "fi\n"
            )
            shortcut.write_bytes(shortcut_content.encode("utf-8"))
            try:
                shortcut.chmod(0o755)
            except OSError:
                pass
            primary_launcher = shortcut

    return primary_launcher


def launch_detached_server(dest: Path, preferred_port: int, open_browser: bool) -> str:
    existing_port, port = find_existing_or_free_port(dest, preferred_port)
    if existing_port is not None:
        url = f"http://127.0.0.1:{existing_port}/"
        if open_browser:
            webbrowser.open(url)
        return url

    expected_fp = root_fingerprint(dest)
    state_path = dest / ".server.json"
    try:
        state_path.unlink(missing_ok=True)
    except OSError:
        pass

    log_path = dest / ".server.log"
    cmd = [
        sys.executable,
        str((dest / "start_server.py").resolve()),
        "--root",
        str(dest.resolve()),
        "--port",
        str(port),
        "--no-open",
    ]
    with log_path.open("ab") as log_file:
        kwargs: dict = {
            "cwd": str(dest.resolve()),
            "stdin": subprocess.DEVNULL,
            "stdout": log_file,
            "stderr": log_file,
            "close_fds": True,
        }
        if sys.platform == "win32":
            flags = (
                getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
                | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            )
            kwargs["creationflags"] = flags
        else:
            kwargs["start_new_session"] = True
        subprocess.Popen(cmd, **kwargs)

    actual_port = wait_for_server(dest, expected_fp, timeout_sec=8.0)
    if actual_port is None:
        raise RuntimeError(f"本地服务未能就绪，请检查日志: {log_path}")

    url = f"http://127.0.0.1:{actual_port}/"
    if open_browser:
        webbrowser.open(url)
    return url


def clamp_int(value: int, low: int, high: int) -> int:
    return max(low, min(high, int(value)))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="一键部署并定制「拾光圣诞 · 手势粒子树」")
    parser.add_argument("--dest", type=Path, default=None, help="部署目录（默认桌面/拾光圣诞）")
    parser.add_argument("--photos-dir", action="append", type=Path, default=[], help="导入照片文件夹（可重复）")
    parser.add_argument("--photo", action="append", type=Path, default=[], help="导入单张照片路径（可重复）")
    parser.add_argument("--reset-photos", action="store_true", help="清空已预装照片，恢复示例卡片")
    parser.add_argument("--reset-config", action="store_true", help="重置自定义文案与光效为默认")
    parser.add_argument("--page-title", type=str, default=None)
    parser.add_argument("--brand-title", type=str, default=None)
    parser.add_argument("--brand-subtitle", type=str, default=None)
    parser.add_argument("--edition", type=str, default=None)
    parser.add_argument("--headline", type=str, default=None)
    parser.add_argument("--subtitle", type=str, default=None)
    parser.add_argument("--footer-tagline", type=str, default=None)
    parser.add_argument("--theme", choices=ALLOWED_THEMES, default="classic", help="本次部署的配色，默认原版松绿暖金")
    parser.add_argument("--shape", choices=ALLOWED_SHAPES, default=None)
    parser.add_argument("--photo-count", type=int, default=None)
    parser.add_argument("--greenery", choices=ALLOWED_GREENERY, default=None)
    parser.add_argument("--tree-brightness", type=int, default=None)
    parser.add_argument("--cloud-brightness", type=int, default=None)
    parser.add_argument("--glow", type=int, default=None)
    parser.add_argument("--twinkle", type=int, default=None)
    bell_group = parser.add_mutually_exclusive_group()
    bell_group.add_argument("--bell-sound", dest="bell_sound", action="store_true", default=None)
    bell_group.add_argument("--no-bell-sound", dest="bell_sound", action="store_false")
    parser.add_argument("--port", type=int, default=5173)
    parser.add_argument("--no-launch", action="store_true", help="仅部署，不启动本地服务")
    parser.add_argument("--no-open", action="store_true", help="启动服务但不自动打开浏览器")
    parser.add_argument("--no-desktop-shortcut", action="store_true", help="不在桌面额外创建快捷启动脚本")
    parser.add_argument("--assets-source", type=Path, default=None, help="本地已有 MediaPipe 与模型目录")
    parser.add_argument("--skip-gesture-download", action="store_true", help="离线测试：跳过在线下载手势模型")
    args = parser.parse_args(argv)

    desktop_dir = get_desktop_dir()
    dest = (args.dest if args.dest is not None else desktop_dir / "拾光圣诞").expanduser().resolve()

    existing_config: dict = {}
    config_path = dest / "custom-config.json"
    if not args.reset_config and config_path.is_file():
        try:
            loaded = json.loads(config_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing_config = loaded
        except Exception:
            existing_config = {}

    copy_app_template(dest)

    existing_photos = existing_config.get("photos", []) if isinstance(existing_config.get("photos"), list) else []
    photos_entries, photos_updated = sync_photos(
        dest=dest,
        photos_dirs=[p.expanduser() for p in args.photos_dir],
        photo_files=[p.expanduser() for p in args.photo],
        reset_photos=args.reset_photos,
        existing_photos=existing_photos,
    )

    config: dict = {} if args.reset_config else dict(existing_config)
    text_updates = {
        "pageTitle": args.page_title,
        "brandTitle": args.brand_title,
        "brandSubtitle": args.brand_subtitle,
        "edition": args.edition,
        "headline": decode_multiline(args.headline),
        "subtitle": decode_multiline(args.subtitle),
        "footerTagline": args.footer_tagline,
    }
    for key, val in text_updates.items():
        if val is not None:
            config[key] = val

    config["theme"] = args.theme

    if args.shape is not None:
        config["defaultShape"] = args.shape
    else:
        config.setdefault("defaultShape", "tree")

    lighting = dict(config.get("lighting")) if isinstance(config.get("lighting"), dict) else {}
    if args.photo_count is not None:
        lighting["photoCount"] = clamp_int(args.photo_count, 1, MAX_PHOTOS)
    elif photos_updated:
        lighting["photoCount"] = clamp_int(max(7, len(photos_entries)), 1, MAX_PHOTOS) if photos_entries else 7
    else:
        lighting.setdefault("photoCount", 7)

    if args.greenery is not None:
        lighting["greenery"] = args.greenery
    if args.tree_brightness is not None:
        lighting["treeBrightness"] = clamp_int(args.tree_brightness, 50, 150)
    if args.cloud_brightness is not None:
        lighting["cloudBrightness"] = clamp_int(args.cloud_brightness, 50, 170)
    if args.glow is not None:
        lighting["glow"] = clamp_int(args.glow, 0, 150)
    if args.twinkle is not None:
        lighting["twinkle"] = clamp_int(args.twinkle, 0, 130)
    if args.bell_sound is not None:
        lighting["bellSound"] = bool(args.bell_sound)

    config["lighting"] = lighting
    config["photos"] = photos_entries
    config["configVersion"] = str(int(time.time() * 1000))

    config_path.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    assets_source = args.assets_source.expanduser().resolve() if args.assets_source is not None else None
    mp_ok = ensure_mediapipe(dest, assets_source, args.skip_gesture_download)
    model_ok = ensure_hand_model(dest, assets_source, args.skip_gesture_download)
    gesture_ready = mp_ok and model_ok
    if not gesture_ready:
        print(
            "提示：手势识别模型暂未就绪（可能是当前离线或镜像暂不可达），3D 圣诞树与照片功能已可正常鼠标浏览；联网后重新运行部署脚本即可自动补全手势模型。",
            file=sys.stderr,
        )

    launcher = write_launchers(dest, desktop_dir, create_desktop_shortcut=not args.no_desktop_shortcut)

    url = ""
    if not args.no_launch:
        url = launch_detached_server(dest, preferred_port=args.port, open_browser=not args.no_open)

    print(f"DEST={dest}")
    if url:
        print(f"URL={url}")
    print(f"GESTURE_READY={'true' if gesture_ready else 'false'}")
    print(f"PHOTOS_LOADED={len(photos_entries)}")
    print(f"THEME={config['theme']}")
    print(f"LAUNCHER={launcher}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
