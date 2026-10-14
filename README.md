# vidgrab

Self-hosted video downloader for personal use. Paste a page URL, get the video.

It runs **yt-dlp** first (1,800+ site extractors). When that fails, it opens
the page in a real headless Chrome and gets the stream the way your browser does.

| Stage | Handles | Speed |
|---|---|---|
| 1. yt-dlp | Supported sites, plain `<video>`/og:video/embeds | Fast |
| 1b. yt-dlp as a browser | Sites behind Cloudflare-style bot checks: retried automatically with a real browser's network fingerprint when yt-dlp hits one | Fast |
| 2. Browser sniffing | Players that build the URL in JavaScript, signed/expiring URLs, HLS/DASH fetched by script, logged-in pages | Fast (page load + download) |
| 3. MediaSource capture | `blob:` players whose segment requests are opaque | Real time ÷ playback rate |

**DRM is out of scope.** If a page uses Encrypted Media Extensions (Netflix,
Disney+, Prime Video, Spotify…), or a manifest declares Widevine, PlayReady,
FairPlay or SAMPLE-AES, the job stops with status `DRM`. Plain AES-128 HLS isn't
DRM (the key is served to every client) and works normally.

## Setup (Windows)

Requires Python 3.11+, [uv](https://docs.astral.sh/uv/), ffmpeg, and Google Chrome.
Node.js or Deno is needed for YouTube.

```powershell
winget install Gyan.FFmpeg      # if missing
cd D:\github\downloader
uv sync
uv run vidgrab doctor            # checks everything
```

No Chrome? Run `uv run playwright install chromium`. The bundled Chromium
can't decode H.264/AAC, though, so many players won't start and capture fails.

## Use

Double-click **`vidgrab.bat`**. vidgrab starts in the system tray (no
console window). Click the icon to open the web UI at http://127.0.0.1:8765;
right-click it for the downloads folder, **Start with Windows**, and Quit.
You get a Windows notification when downloads finish; a whole playlist
finishing is one notification, not fifty.

In the web UI:

* **Download** queues the link(s) at the quality in the dropdown.
* **Choose quality…** shows what a link offers first: each resolution with
  its approximate size, or for a playlist/channel, its videos as a checklist.
* Paste a **playlist or channel** URL and each video becomes its own job
  (up to `VIDGRAB_MAX_PLAYLIST`).
* Pasting something you've already downloaded at the same quality finishes
  instantly as *Already downloaded*; **Download again** forces a fresh copy.

Every file gets its **thumbnail as cover art**, **chapters**, **title /
uploader / date** metadata, and **subtitles** (English by default) embedded
when the site provides them. A subtitle failure never costs you the video.

Prefer a console? `uv run vidgrab serve --open` runs the same server in the
foreground. From the command line:

```powershell
uv run vidgrab get "https://example.com/watch/123" -q 1080
uv run vidgrab get URL1 URL2 -q audio
uv run vidgrab get "https://www.youtube.com/playlist?list=..."   # every video
```

If vidgrab is already running, `get` hands the work to it (so it uses the
signed-in browser profile); `--local` runs it in-process instead.

### Browser extension: "Send to vidgrab"

The most reliable way to download from sites with logins or bot checks: your
own Chrome has already signed in and passed them, so the extension hands
vidgrab what your tab is playing, with your session.

1. Open `chrome://extensions` (Edge: `edge://extensions`) and turn on
   **Developer mode**.
2. **Load unpacked** and pick the `extension` folder in this project.
3. On a page with a video, click the vidgrab toolbar button (its badge counts
   the streams it saw), or right-click and choose **Download with vidgrab**.
   Right-click a link for **Download link with vidgrab**.

vidgrab then tries yt-dlp on the page with your session, then the exact
streams your tab played, then its own browser. The extension only talks to
the vidgrab address in its options (`127.0.0.1:8765` by default); the cookies
it sends are kept in memory for that job, never written to disk. DRM streams
are still refused.

### Sites that need a login

vidgrab uses its own Chrome profile. Sign in there once and the session is reused:

```powershell
uv run vidgrab login https://example.com/login   # stop `serve` first; close the window when done
```

yt-dlp can also read cookies from Firefox: `set VIDGRAB_COOKIES_FROM_BROWSER=firefox`.
On Windows, Chrome's own cookie store can't be read while Chrome is open
(app-bound encryption), which is why `login` exists.

### Debugging a site

`uv run vidgrab -v get URL --headed` shows the browser and logs every
sniffed request. Full logs: `%LOCALAPPDATA%\vidgrab\logs\vidgrab.log`.

## Configuration

Environment variables (all optional):

| Variable | Default | |
|---|---|---|
| `VIDGRAB_DOWNLOAD_DIR` | `~\Videos\vidgrab` | Where files go |
| `VIDGRAB_DATA_DIR` | `%LOCALAPPDATA%\vidgrab` | Job DB, browser profile, temp, logs |
| `VIDGRAB_PORT` / `VIDGRAB_HOST` | `8765` / `127.0.0.1` | |
| `VIDGRAB_MAX_JOBS` | `2` | Concurrent downloads |
| `VIDGRAB_BROWSER_TIMEOUT` | `45` | Seconds to wait for a page's player to request media |
| `VIDGRAB_CAPTURE_TIMEOUT` | `10800` | Upper limit for one MSE capture |
| `VIDGRAB_CAPTURE_RATE` | `4` | Playback speed during capture (players may clamp it) |
| `VIDGRAB_BROWSER_CHANNEL` | `chrome` if installed | `chrome`, `msedge`, or `chromium` |
| `VIDGRAB_HEADLESS` | `true` | |
| `VIDGRAB_COOKIES_FROM_BROWSER` | – | Passed to yt-dlp, e.g. `firefox` |
| `VIDGRAB_FFMPEG` | from `PATH` | |
| `VIDGRAB_EMBED` | `true` | Embed thumbnail, chapters, metadata and subtitles |
| `VIDGRAB_SUB_LANGS` | `en.*,-live_chat` | yt-dlp subtitle languages; `none` to skip subtitles |
| `VIDGRAB_MAX_PLAYLIST` | `500` | Most videos one pasted playlist/channel turns into |
| `VIDGRAB_CHECK_UPDATES` | `true` | Daily check for new yt-dlp versions (notify only) |
| `VIDGRAB_API_TOKEN` | – | Required if you bind to a non-loopback host |

## Security

* Listens on `127.0.0.1` only by default. Requests with any other `Host`
  header are rejected (stops DNS-rebinding attacks from websites you visit),
  WebSocket connections from foreign origins are refused, and the JSON-only
  API can't be hit by cross-site form posts.
* If you expose it on your LAN (`--host 0.0.0.0`), set `VIDGRAB_API_TOKEN` and
  open the UI as `http://<pc>:8765/?token=...`.
* Page cookies handed to yt-dlp are written to the job's temp dir and deleted
  right after use.

## How it works

```
vidgrab/
  pipeline.py   stage order and fallbacks
  engine.py     yt-dlp wrapper (formats, retries, progress, cancel)
  browser.py    Playwright: network sniffing, MSE capture, DRM detection, login
  media.py      URL classification, manifest inspection, ranking (pure, unit-tested)
  remux.py      ffmpeg: joins captured renditions, muxes tracks
  jobs.py       queue, workers, cancel, live events
  store.py      SQLite persistence (interrupted jobs resume on restart)
  api.py        FastAPI REST + WebSocket + security middleware
  tray.py       system-tray app, notifications, start with Windows
  capture.py    turns what the browser extension saw into download candidates
extension/      the "Send to vidgrab" Chrome/Edge extension (Manifest V3)
  static/       web UI
```

**Sniffing.** Every frame gets an init script before page code runs. Responses
are classified: HLS/DASH manifests are read to tell master playlists from
variants and to spot DRM key systems; whole files are kept, while individual
segments, ad-network requests and preview clips are dropped or ranked down.
The player is nudged (muted `play()`, common play-button selectors, a click on
the largest video or iframe). The best candidates go to yt-dlp along with
the page's headers (Referer, Origin, UA, custom `X-*` tokens) and cookies.

**Capture.** `SourceBuffer.prototype.appendBuffer` is wrapped, and every byte
the player appends is streamed to disk per track. A new init segment (adaptive
bitrate quality switch) starts a new part. On muxing, parts are scaled to the
largest rendition, re-encoded and concatenated, so the file plays cleanly.
A single part is stream-copied with no quality loss.

## Tests

```powershell
uv run pytest -m "not browser"   # unit + API, ~2s
uv run pytest                    # + end-to-end with real Chrome against a local test site, ~1.5 min
```

The end-to-end suite serves pages whose video URL is built at runtime, an HLS
manifest fetched only by script, a `blob:` MediaSource player, one with a
mid-stream quality switch, and a ClearKey EME page that must be refused.

## Known limits

* **"Best" can be AV1/VP9 in an .mkv** when that's the site's best stream.
  Modern players (VLC, mpv, recent Windows) handle it; some old TVs/phones don't.
* **Live streams found by the browser are skipped.** On a normal video page
  they're nearly always live-cam ad widgets. Pages yt-dlp supports directly
  (e.g. Twitch, YouTube Live) still record live.
* **MSE capture** runs at playback speed (×`CAPTURE_RATE`). Seeking players
  or ones that rewrite their buffer may produce gaps. Live streams record
  until cancelled or the timeout.
* Sites with aggressive bot detection (some Cloudflare setups) may still
  block headless Chrome. Try `--headed`, or `login` once in the profile.
* Keep yt-dlp current. vidgrab checks once a day (one small request to
  GitHub) and shows a banner when a new version is out. **Update** records it
  in `uv.lock`; it installs on the next start (`vidgrab.bat` runs `uv sync`), or
  right away with **Restart now** in tray mode. Nothing installs without your
  click. `VIDGRAB_CHECK_UPDATES=false` turns the check off. Click the yt-dlp
  version in the header to check now.

Only download content you have the right to download.
