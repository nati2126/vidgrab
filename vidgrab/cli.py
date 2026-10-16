"""Command line: `vidgrab serve | get | login | doctor`."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import logging.handlers
import shutil
import sys
import threading
import time

from . import __version__
from .config import Settings
from .models import QUALITIES, Job, JobOptions, JobStatus


def setup_logging(settings: Settings, verbose: bool = False) -> None:
    settings.log_dir.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    file_handler = logging.handlers.RotatingFileHandler(
        settings.log_dir / "vidgrab.log", maxBytes=5_000_000, backupCount=3, encoding="utf-8"
    )
    file_handler.setFormatter(fmt)
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    root.addHandler(file_handler)
    if sys.stderr is not None:  # None when started without a console (tray)
        console = logging.StreamHandler()
        console.setFormatter(fmt)
        console.setLevel(logging.DEBUG if verbose else logging.WARNING)
        root.addHandler(console)
    logging.getLogger("vidgrab.yt-dlp").setLevel(logging.DEBUG if verbose else logging.WARNING)


def cmd_serve(args: argparse.Namespace, settings: Settings) -> int:
    import uvicorn

    from .api import create_app, open_in_browser

    app = create_app(settings)
    config = uvicorn.Config(app, host=settings.host, port=settings.port, log_config=None, access_log=False)
    server = uvicorn.Server(config)
    url = f"http://{'127.0.0.1' if settings.host in ('0.0.0.0', '::') else settings.host}:{settings.port}"
    print(f"vidgrab {__version__} on {url}  (downloads -> {settings.download_dir})")
    if args.open:
        threading.Timer(1.0, open_in_browser, args=(url,)).start()
    # Call serve() directly rather than run(): uvicorn's run() may install a
    # selector event loop on Windows, which can't spawn the browser subprocess.
    asyncio.run(server.serve())
    return 0


def _server_url(settings: Settings) -> str | None:
    """Base URL of a running `vidgrab serve` on this machine, if any."""
    import urllib.request

    base = f"http://127.0.0.1:{settings.port}"
    try:
        with urllib.request.urlopen(f"{base}/api/health", timeout=1) as r:
            return base if json.load(r).get("ok") else None
    except Exception:
        return None


def _api(settings: Settings, base: str, method: str, path: str, body: dict | None = None):
    import urllib.request

    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(f"{base}{path}", method=method, data=data)
    req.add_header("Content-Type", "application/json")
    if settings.api_token:
        req.add_header("Authorization", f"Bearer {settings.api_token}")
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.load(r) if r.status != 204 else None


def _progress_line(job: Job) -> str:
    pct = f"{job.progress * 100:5.1f}%" if job.progress is not None else "  ... "
    speed = f" {job.speed / 1e6:6.2f} MB/s" if job.speed else ""
    return f"\r[{job.status.value:>11}] {pct}{speed}  {(job.message or '')[:60]}".ljust(110)


def _get_via_server(args: argparse.Namespace, settings: Settings, base: str) -> int:
    """Queue on the running server (it owns the signed-in browser profile) and follow progress."""
    print(f"(using the running vidgrab server at {base})", file=sys.stderr)
    jobs = _api(settings, base, "POST", "/api/jobs", {"urls": args.urls, "quality": args.quality})
    failures = 0
    for created in jobs:
        print(f"==> {created['url']}", file=sys.stderr)
        try:
            while True:
                job = Job.from_dict(_api(settings, base, "GET", f"/api/jobs/{created['id']}"))
                sys.stderr.write(_progress_line(job))
                sys.stderr.flush()
                if job.status.terminal:
                    break
                time.sleep(0.5)
        except KeyboardInterrupt:
            _api(settings, base, "POST", f"/api/jobs/{created['id']}/cancel")
            print("\nCancelled", file=sys.stderr)
            return 130
        if job.status is JobStatus.DONE:
            print(f"\n  OK via {job.method}", file=sys.stderr)
            for f in job.files:
                print(f)
        else:
            failures += 1
            print(f"\n  {job.status.value.upper()}: {job.error}", file=sys.stderr)
    return 1 if failures else 0


def cmd_get(args: argparse.Namespace, settings: Settings) -> int:
    if not args.local and (base := _server_url(settings)):
        return _get_via_server(args, settings, base)

    from .browser import BrowserManager
    from .errors import DRMProtectedError, JobCancelled, VidgrabError
    from .pipeline import JobContext, run_pipeline

    async def main() -> int:
        browser = BrowserManager(settings, allow_temp_profile=True)
        failures = 0
        try:
            pending = list(args.urls)
            while pending:
                url = pending.pop(0)
                job = Job(url=url, options=JobOptions(quality=args.quality))
                cancel = threading.Event()
                last = [0.0]

                def report(job=job, last=last, **f):
                    for k, v in f.items():
                        setattr(job, k, JobStatus(v) if k == "status" else v)
                    now = time.monotonic()
                    if now - last[0] < 0.2:
                        return
                    last[0] = now
                    sys.stderr.write(_progress_line(job))
                    sys.stderr.flush()

                print(f"==> {url}", file=sys.stderr)
                try:
                    result = await run_pipeline(JobContext(job, settings, browser, cancel, report))
                except DRMProtectedError as e:
                    print(f"\n  DRM: {e}", file=sys.stderr)
                    failures += 1
                except (VidgrabError, JobCancelled) as e:
                    print(f"\n  FAILED: {e}", file=sys.stderr)
                    failures += 1
                else:
                    if result.entries:
                        print(f"\n  playlist: {len(result.entries)} videos", file=sys.stderr)
                        pending[0:0] = [e["url"] for e in result.entries]
                        continue
                    print(f"\n  OK via {result.method}", file=sys.stderr)
                    for f in result.files:
                        print(f)
                finally:
                    shutil.rmtree(settings.tmp_dir / job.id, ignore_errors=True)
        finally:
            await browser.close()
        return 1 if failures else 0

    try:
        return asyncio.run(main())
    except KeyboardInterrupt:
        print("\nInterrupted", file=sys.stderr)
        return 130


def cmd_login(args: argparse.Namespace, settings: Settings) -> int:
    from .browser import login

    print("A browser window will open. Sign in to the site (and complete any 'are you human' check),")
    print("then close the window. The session is saved in vidgrab's browser profile for future downloads.")
    if base := _server_url(settings):
        try:
            _api(settings, base, "POST", "/api/login", {"url": args.url})
        except Exception as e:
            detail = e.read().decode(errors="replace") if hasattr(e, "read") else str(e)
            print(f"The running server couldn't open the window: {detail}", file=sys.stderr)
            return 1
        print("(opened by the running vidgrab server)")
        return 0
    try:
        asyncio.run(login(settings, args.url))
    except Exception as e:
        print(f"Could not open the browser: {e}", file=sys.stderr)
        return 1
    print("Saved.")
    return 0


def cmd_shortcuts(args: argparse.Namespace, settings: Settings) -> int:
    from .desktop import install_shortcuts, remove_shortcuts

    try:
        paths = remove_shortcuts() if args.remove else install_shortcuts(settings.data_dir)
    except OSError as e:
        print(e, file=sys.stderr)
        return 1
    for p in paths:
        print(("Removed " if args.remove else "Made ") + str(p))
    if not paths:
        print("No vidgrab shortcuts found.")
    return 0


def cmd_doctor(args: argparse.Namespace, settings: Settings) -> int:
    import subprocess

    import yt_dlp.version

    ok = True

    def line(good: bool, what: str, detail: str = "") -> None:
        nonlocal ok
        ok &= good
        print(f"  [{'ok' if good else '!!'}] {what}{(': ' + detail) if detail else ''}")

    print(f"vidgrab {__version__}")
    line(True, "yt-dlp", yt_dlp.version.__version__)
    ff = settings.ffmpeg
    line(bool(ff), "ffmpeg", ff or "not found. Run `vidgrab setup` to fetch it")
    from .engine import js_runtimes

    if path := js_runtimes()["deno"].get("path") or shutil.which("deno") or shutil.which("node"):
        line(True, "JS runtime", path)
    else:
        line(False, "JS runtime", "none: `uv sync` installs Deno (needed by yt-dlp for YouTube)")
    line(True, "browser channel", settings.browser_channel or "bundled chromium (no H.264/AAC; install Chrome for best results)")

    async def check_browser() -> str | None:
        from playwright.async_api import async_playwright

        async with async_playwright() as pw:
            b = await pw.chromium.launch(channel=settings.browser_channel, headless=True)
            v = b.version
            await b.close()
            return v

    try:
        line(True, "browser launches", asyncio.run(check_browser()))
    except Exception as e:
        hint = "run `uv run playwright install chromium`" if not settings.browser_channel else str(e).splitlines()[0]
        line(False, "browser launches", hint)
    for name, d in (("data dir", settings.data_dir), ("download dir", settings.download_dir)):
        try:
            d.mkdir(parents=True, exist_ok=True)
            probe = d / ".write-test"
            probe.write_text("x")
            probe.unlink()
            line(True, name, str(d))
        except OSError as e:
            line(False, name, f"{d} ({e})")
    if ff:
        enc = subprocess.run([ff, "-hide_banner", "-encoders"], capture_output=True, text=True).stdout
        line("libx264" in enc, "ffmpeg libx264", "" if "libx264" in enc else "needed to join quality switches in captured streams")
    print("All good." if ok else "Some checks failed.")
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="vidgrab", description="Self-hosted video downloader")
    parser.add_argument("-v", "--verbose", action="store_true")
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("serve", help="run the web UI + API")
    p.add_argument("--host")
    p.add_argument("--port", type=int)
    p.add_argument("--open", action="store_true", help="open the UI in your browser")
    p.add_argument("--headed", action="store_true", help="show the browser window (debugging)")
    p.set_defaults(func=cmd_serve)

    p = sub.add_parser("tray", help="run in the system tray with notifications (what the vidgrab shortcut starts)")
    p.add_argument("--background", action="store_true", help="don't open the window (starting with Windows)")
    p.set_defaults(func=lambda a, s: __import__("vidgrab.tray", fromlist=["run"]).run(s, background=a.background))

    p = sub.add_parser("shortcuts", help="add vidgrab to the Desktop and Start menu (or --remove)")
    p.add_argument("--remove", action="store_true")
    p.set_defaults(func=cmd_shortcuts)

    p = sub.add_parser("get", help="download URLs from the command line")
    p.add_argument("urls", nargs="+")
    p.add_argument("-q", "--quality", choices=QUALITIES, default="best")
    p.add_argument("--headed", action="store_true", help="show the browser window (debugging)")
    p.add_argument("--local", action="store_true", help="don't hand off to a running server")
    p.set_defaults(func=cmd_get)

    p = sub.add_parser("login", help="sign in to a site in vidgrab's browser profile")
    p.add_argument("url", nargs="?")
    p.set_defaults(func=cmd_login)

    p = sub.add_parser("setup", help="fetch what's missing (ffmpeg); the installer runs this")
    p.set_defaults(func=lambda a, s: __import__("vidgrab.components", fromlist=["setup"]).setup(s))

    p = sub.add_parser("doctor", help="check dependencies")
    p.set_defaults(func=cmd_doctor)

    args = parser.parse_args(argv)
    settings = Settings.from_env()
    overrides = {}
    if getattr(args, "host", None):
        overrides["host"] = args.host
    if getattr(args, "port", None):
        overrides["port"] = args.port
    if getattr(args, "headed", False):
        overrides["headless"] = False
    if overrides:
        from dataclasses import replace

        settings = replace(settings, **overrides)
    settings.ensure_dirs()
    setup_logging(settings, args.verbose)
    return args.func(args, settings)


if __name__ == "__main__":
    sys.exit(main())
