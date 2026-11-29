import argparse
import asyncio
import json
import logging
import os
import time
import webbrowser
from pathlib import Path

from aiohttp import web

from .adb import AdbReader
from .lyrics import LyricsManager
from .server import Controller, Store, make_app, setup_logging
from .auth import CloudAuth
from .google_login import GoogleLogin


def main():
    parser = argparse.ArgumentParser(description="家庭 KTV 歌词同步与点歌：无线 ADB，手机独立播放伴奏")
    parser.add_argument("--adb", default="/opt/homebrew/bin/adb", help="ADB 可执行文件路径")
    parser.add_argument("--device", help="adb devices 中的目标 serial；未指定时自动识别唯一设备")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--poll-interval", type=float, default=0.5, help="采样间隔，单位秒")
    parser.add_argument("--data-dir", type=Path, default=Path(__file__).resolve().parent.parent / "data")
    parser.add_argument("--open-browser", action="store_true")
    parser.add_argument("--diagnose", action="store_true", help="仅采样并输出 JSON，不启动网页")
    parser.add_argument("--duration", type=float, default=60, help="诊断持续秒数")
    parser.add_argument("--cloud", action="store_true", help="云端接收模式，不连接本地 ADB")
    parser.add_argument("--base-path", default="", help="例如 /ktv")
    parser.add_argument("--public-origin", help="云端 HTTPS 域名，例如 https://ktv.example.com")
    parser.add_argument("--viewer-token-file", type=Path)
    parser.add_argument("--public-view", action="store_true", help="云端网页直接访问，不需要网页访问码；采集端仍需密钥")
    parser.add_argument("--publish-token-file", type=Path)
    parser.add_argument("--require-google-login", action="store_true", help="云端公开观看，登录 Google 账号后才能搜索和点歌")
    parser.add_argument("--google-client-id-file", type=Path, help="Google Web OAuth Client ID 文件，不是 Client Secret")
    args = parser.parse_args()
    if args.poll_interval < 0.1 or args.duration <= 0 or not 1024 <= args.port <= 65535:
        parser.error("采样间隔至少 0.1 秒，诊断时长需为正数，端口范围为 1024–65535")
    auth = None
    google_client_id = None
    require_google = args.require_google_login or args.google_client_id_file is not None
    if require_google and (not args.cloud or not args.public_view):
        parser.error("Google 点歌登录仅用于 cloud + public-view 模式")
    if args.google_client_id_file:
        try:
            google_client_id = args.google_client_id_file.read_text(encoding="utf-8").strip()
            if not google_client_id:
                raise ValueError("empty client ID")
        except (ValueError, OSError, UnicodeError):
            parser.error("Google Client ID 文件无法读取或为空")
    if args.public_view and not args.cloud:
        parser.error("public-view 仅用于 cloud 模式")
    if args.cloud:
        if args.diagnose or args.device or not all((args.public_origin, args.publish_token_file)):
            parser.error("云端模式需要 public-origin 和 publish-token-file，不使用 device 或 diagnose")
        if not args.public_view and not args.viewer_token_file:
            parser.error("请指定 public-view 直接开放网页，或提供 viewer-token-file")
        try:
            auth = CloudAuth(None if args.public_view else args.viewer_token_file.read_text().strip(), args.publish_token_file.read_text().strip(),
                             args.public_origin, args.base_path)
        except (OSError, ValueError):
            parser.error("云端配置或密钥文件无效，请检查文件权限和参数")
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
    store = Store(args.data_dir)
    if args.device:
        store.values["device"] = args.device
        store.save()
    if args.diagnose:
        async def diagnose():
            reader = AdbReader(adb_path=args.adb, device=args.device or store.values.get("device"))
            deadline = time.monotonic() + args.duration
            while time.monotonic() < deadline:
                started = time.monotonic()
                try:
                    result = await reader.read()
                except Exception as exc:
                    result = {"error": str(exc)}
                print(json.dumps(result, ensure_ascii=False), flush=True)
                await asyncio.sleep(max(0.05, args.poll_interval - (time.monotonic() - started)))
        asyncio.run(diagnose())
        return
    setup_logging(store.directory)
    url = (args.public_origin.rstrip("/") if auth else "http://127.0.0.1:%d" % args.port) + args.base_path + "/"
    async def create_app():
        # Python 3.9 binds Event/Lock to the current loop at construction time.
        # Construct all async services inside web.run_app's actual running loop.
        reader = None if auth else AdbReader(adb_path=args.adb, device=args.device or store.values.get("device"))
        # One cloud queue controls automatic singing. The optional local display
        # keeps it off by default so two running processes cannot compete.
        controller = Controller(reader, LyricsManager(store.directory), store, args.poll_interval,
                                auto_next_default=auth is not None,
                                gift_admin_email=os.environ.get("KTV_GIFT_ADMIN_EMAIL"))
        try:
            google_login = GoogleLogin(store.directory, google_client_id, base_path=args.base_path) if require_google else None
        except (ValueError, OSError):
            parser.error("Google 登录配置无效，请检查 Client ID 与数据目录")
        app = make_app(controller, port=args.port, start_poller=not auth, base_path=args.base_path,
                       cloud_auth=auth, google_login=google_login)
        if args.open_browser:
            async def open_browser(app):
                async def open_later():
                    await asyncio.sleep(0.7)
                    await asyncio.get_running_loop().run_in_executor(None, webbrowser.open, url)
                app["open_browser_task"] = asyncio.create_task(open_later())
            app.on_startup.append(open_browser)
        return app
    print("歌词页面：%s\n网页可点歌；暂停与进度仍在手机控制。按 Ctrl+C 停止。" % url, flush=True)
    web.run_app(create_app(), host="127.0.0.1", port=args.port, print=None, access_log=None)


if __name__ == "__main__":
    main()
