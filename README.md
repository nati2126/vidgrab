# vidgrab

Self-hosted video downloader for personal use. Paste a page URL, get the video.

It runs **yt-dlp** first (1,800+ site extractors). When that fails, it opens
the page in a real headless Chrome and gets the stream the way your browser does.

| Stage | Handles | Speed |
|---|---|---|
| 1. yt-dlp | Supported sites, plain `<video>`/og:video/embeds | Fast |
| 1b. yt-dlp as a browser | Sites behind Cloudflare-style bot checks: retried automatically with a real browser's network fingerprint when yt-dlp hits one | Fast |
| 2. Browser sniffing | Players that build the URL in JavaScript, signed/expiring URLs, HLS/DASH fetched by script, logged-in pages | Fast (page load + download) |
| 3. Follow the bytes | `blob:` players whose segment requests are opaque or disguised | Fast (network speed) |
| 3b. MediaSource capture | Whatever following the bytes can't work out | Real time ÷ playback rate |

**DRM is out of scope.** If a page uses Encrypted Media Extensions (Netflix,
Disney+, Prime Video, Spotify…), or a manifest declares Widevine, PlayReady,
FairPlay or SAMPLE-AES, the job stops with status `DRM`. Plain AES-128 HLS isn't
DRM (the key is served to every client) and works normally.

## Install (Windows 10/11)

Download **`vidgrab-setup-<version>.exe`** from the
[Releases](../../releases) page and run it. No admin rights needed. Setup
downloads what vidgrab runs on (Python, yt-dlp, a JavaScript runtime for
YouTube, and ffmpeg if your PC has none: about 300 MB, a few minutes), then
puts **vidgrab** in the Start menu (and on the Desktop, if you leave that
ticked). It uses your Google Chrome, or Microsoft Edge, which every Windows PC
has.

Uninstall it from **Settings → Apps** like any other app. Your downloaded
videos and vidgrab's settings (`%LOCALAPPDATA%idgrab`) stay.

Windows may warn that the installer is from an unknown publisher (it isn't
code-signed yet): choose **More info → Run anyway**.

### From source

Requires [uv](https://docs.astral.sh/uv/) and Google Chrome (or Edge).

```powershell
git clone <this repository> vidgrab
cd vidgrab
uv sync
uv run vidgrab setup             # fetches ffmpeg if you have none
uv run vidgrab doctor            # checks everything
```

Then double-click `vidgrab.bat` once. That first start puts a **vidgrab**
shortcut, with its icon, on your Desktop and in the Start menu. From then
on, start vidgrab from those (pin it to the taskbar if you like). If you
delete them, `uv run vidgrab shortcuts` or **Settings → Add shortcuts** brings
them back.

To build the installer yourself: `winget install JRSoftware.InnoSetup`, then
`powershell -ExecutionPolicy Bypass -File installeruild.ps1`. Pushing a
`v*` tag builds it on GitHub and publishes a release.

## Use

Click the **vidgrab** shortcut. vidgrab opens in its own window (an app
window of Chrome or Edge: no tabs or address bar) and keeps running in the
system tray when you close it, so downloads carry on. Clicking the shortcut
again brings the same window back. Right-click the tray icon for the
downloads folder, **Start with Windows** (starts quietly, without the
window), and Quit. You get a Windows notification when downloads finish; a
whole playlist finishing is one notification, not fifty.

After a `git pull` that changes the packages (`uv.lock`), the next start
installs them first by itself. `vidgrab.bat` still works, too.

In the web UI:

* **Download** queues the link(s) at the quality in the dropdown.
* **Choose quality…** shows what a link offers first: each resolution with
  its approximate size, or for a playlist/channel, its videos as a checklist.
* Paste a **playlist or channel** URL and each video becomes its own job
  (up to `VIDGRAB_MAX_PLAYLIST`).
* Pasting something you've already downloaded at the same quality finishes
  instantly as *Already downloaded*; **Download again** (in the ⋯ menu)
  forces a fresh copy.
* Each download shows a picture: the site's thumbnail while it downloads,
  then a frame from the file itself. **Play** opens it in your video player.
  **Search** finds old downloads by title, site or file name.
* **Settings** (the gear): download folder, how many downloads run at once,
  subtitles, cover art, ad blocking, appearance (light, dark or system),
  Start with Windows, yt-dlp update checks. Changes that need a restart say
  so, with a **Restart now** button; downloads in progress resume after it.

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

The extension also looks inside the page (`page_hooks.js`), the same way
vidgrab's own browser does. It finds playlists the page builds in memory, and
asks the page's player (hls.js, Shaka, dash.js, video.js, JW Player) what it's
playing. For players that stream piece by piece, it follows the bytes: for every
chunk the player plays, it notes which response it came from and where. Only
sizes, positions and fingerprints are sent, never the video. vidgrab then
fetches the rest of the pieces itself, as you, at network speed. This works on
the sites that block vidgrab's own browser, since your browser has already
passed their checks. After updating vidgrab, reload the extension once on
`chrome://extensions`.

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

Most people only need **Settings** in the app. Those are saved in
`%LOCALAPPDATA%idgrab\settings.json`. Environment variables (all
optional) win over Settings, and Settings shows which ones are set:

| Variable | Default | |
|---|---|---|
| `VIDGRAB_DOWNLOAD_DIR` | `~\Videos\vidgrab` | Where files go |
| `VIDGRAB_DATA_DIR` | `%LOCALAPPDATA%\vidgrab` | Job DB, browser profile, temp, logs |
| `VIDGRAB_PORT` / `VIDGRAB_HOST` | `8765` / `127.0.0.1` | |
| `VIDGRAB_MAX_JOBS` | `3` | Concurrent downloads |
| `VIDGRAB_CONNECTIONS` | `8` | Most connections per download (HLS/DASH fragments, or byte ranges of one file; adapts below this) |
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
| `VIDGRAB_ADBLOCK` | `true` | Block ads in vidgrab's browser with EasyList (refreshed weekly) |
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
  fastdl.py     multi-connection downloads of single HTTP files (byte ranges)
  browser.py    Playwright: network sniffing, MSE capture, DRM detection, login
  media.py      URL classification, manifest inspection, ranking (pure, unit-tested)
  remux.py      ffmpeg: joins captured renditions, muxes tracks
  jobs.py       queue, workers, cancel, live events
  store.py      SQLite persistence (interrupted jobs resume on restart)
  api.py        FastAPI REST + WebSocket + security middleware
  tray.py       system-tray app, notifications, start with Windows
  desktop.py    app window, Desktop/Start menu shortcuts, folder picker, play
  icon.py       the app icon, drawn at any size (tray, .ico, web, extension)
  components.py fetches ffmpeg when the PC has none (`vidgrab setup`)
installer/      the Windows installer (Inno Setup): vidgrab.iss, setup.cmd, build.ps1
  capture.py    turns what the browser extension saw into download candidates
  follow.py     follow the bytes: match played data to responses, plan and fetch the pieces
  sites.py      per-site memory of what worked
  adfilter.py   EasyList ad blocking (adblock-rust) for the browser and extension captures
extension/      the "Send to vidgrab" Chrome/Edge extension (Manifest V3): background.js
                (network view, sending), page_hooks.js (in the page: playlists, players,
                follow the bytes), relay.js (page -> extension)
  static/       web UI
```

**Sniffing.** Every frame gets an init script before page code runs. Responses
are classified: HLS/DASH manifests are read to tell master playlists from
variants and to spot DRM key systems; whole files are kept, while individual
segments, ad-network requests and preview clips are dropped or ranked down.
The player is nudged (muted `play()`, common play-button selectors, a click on
the largest video or iframe). The best candidates go to yt-dlp along with
the page's headers (Referer, Origin, UA, custom `X-*` tokens) and cookies.

**Speed.** Servers often cap each connection, so a plain file (a progressive
MP4, YouTube's separate video and audio files, a sniffed CDN file) is split
into byte ranges fetched over several connections, through yt-dlp's own
fragment downloader (same retries, resume and progress as HLS). How many
adapts to the server. It starts at two and doubles while that makes the download
faster, up to `VIDGRAB_CONNECTIONS`. If more connections bring nothing (the
server caps each client, not each connection), it goes back to what helped.
If the server answers "too many" (429/503/403), it halves the count and stays
there. Servers without range support get one connection, as before. Picking a quality
with **Choose quality…** and then downloading reuses that lookup instead of
extracting the page twice. Files are assembled on the download folder's drive,
so a finished file is renamed into place rather than copied across drives. For
pages yt-dlp has no extractor for, Chrome starts while yt-dlp is still trying,
launches once (its UA is remembered), and closes after 10 idle minutes.

**Follow the bytes.** While a `blob:` player plays, vidgrab records both what
the page downloaded and every chunk the player appended, and matches them byte
for byte. Ads and previews never match. Pieces disguised as images (a fake
header in front of the media) are found anyway, with the number of bytes to
strip. Once each track's source is clear (numbered pieces like `seg-7.jpg`,
`seg-8.jpg`, or byte ranges of one URL), recording stops and the rest is fetched
in parallel with the page's cookies. Each piece the player already played must
match byte for byte, and the result must be as long as the video. Otherwise
vidgrab falls back to recording in real time. This needs the player to declare
the video's length, so live streams are always recorded.

Players that run their MediaSource in a background worker (possible since
Chrome 108) are covered too. vidgrab hooks every worker a page starts. Since a
worker's own network requests don't show up in the page's network events, it
also keeps the worker's responses as evidence.

A headless player starts on a low rendition, so before downloading vidgrab
looks for a better one: when the piece URLs carry the rendition (`/720p/`,
`_1280x720_`), it tries the higher ones (up to the job's quality setting). It
switches only when the new stream's own header confirms that height, and the
current stream's header matches the current URL, so a number that merely
looks like a height (a video ID, say) is never touched.

The browser page loads once: it records the player from the start while it
looks for manifests, and if there are none it carries on capturing instead of
reloading. Service workers are blocked in vidgrab's browser, because a worker
answering the page's requests would hide them from the sniffer.

**Per-site memory.** After each job, vidgrab remembers per site (example.com)
which method worked, whether yt-dlp failed, and whether yt-dlp needed to
connect like a browser. Once yt-dlp has failed twice on a site that the browser
handles, later jobs go straight to the browser (straight to following the bytes
if that's what worked). yt-dlp is tried again weekly. Memory only reorders. If a
remembered method fails, the remaining steps still run and the site is
forgotten. **Sites** in the web UI shows what's remembered, and forgets a site
(`GET`/`DELETE /api/sites`).

**Ad blocking.** Every request vidgrab's browser makes is checked against
EasyList, the list uBlock Origin and Adblock Plus use, through Brave's
adblock-rust engine (about 3 µs a check). Ad requests are refused, so pages
load faster and an ad's video can't be mistaken for the real one. Media the
browser extension reports from ad networks is dropped too. The list (about
2 MB) is downloaded on first use and refreshed weekly from easylist.to.
Without it, a short built-in list of ad hosts applies. Set
`VIDGRAB_ADBLOCK=false` to turn it off.

**Embedded players.** Many sites don't host their video; they embed a player
from another site. When yt-dlp has no extractor for the page itself, the
browser lists the page's embedded players (iframes, including ones added by
script, lazy ones and nested ones, plus click-to-load placeholders such as
`<lite-youtube>` or a YouTube thumbnail standing in for the player). Any whose
host yt-dlp has an extractor for is downloaded with that extractor, with the
page as Referer, since many embed hosts only play on the page they're
embedded in. If nothing is playing after a few seconds but such a player is
there, vidgrab stops waiting and uses it.

**Asking the page.** Not everything crosses the network in a recognisable
form, so the page is also asked directly:

* *Playlists built in memory.* Some sites assemble the HLS/DASH playlist in
  JavaScript and hand the player a `blob:` or `data:` URL. vidgrab catches the
  playlist text there, saves it, and downloads from it. A saved playlist may
  only point at `http(s)` addresses (or other captured playlists). Anything
  else, such as `file:` references, rejects it, so a page can't make
  vidgrab read local files.
* *The player's own word.* hls.js, Shaka and dash.js are caught loading their
  source (when the page exposes them as globals), and video.js and JW Player
  are asked for theirs. That finds playlists whose URL and content type give
  nothing away, and those sources rank above guesses from the network. During
  capture, the same players are asked to switch to their best rendition.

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
  in `uv.lock`; it installs on the next start, or right away with **Restart
  now** in tray mode. Nothing installs without your click. Turn the check off
  in Settings (or `VIDGRAB_CHECK_UPDATES=false`); **Check now** is there too.

## Legal

Only download content you have the right to download: your own videos,
freely licensed ones, or where the site's terms and your local law allow it.
vidgrab doesn't break DRM or solve "are you human" checks, and won't.

## Contributing

Bug reports for sites that don't work are very welcome; see
[CONTRIBUTING.md](CONTRIBUTING.md). Security problems: [SECURITY.md](SECURITY.md).

## License

[AGPL-3.0](LICENSE) or later. You can use, change and share vidgrab freely;
if you share a changed version, or run one as a service for other people,
you must publish your changes under the same license. vidgrab builds on [yt-dlp](https://github.com/yt-dlp/yt-dlp)
(Unlicense), [Playwright](https://playwright.dev) (Apache 2.0),
[adblock-rust](https://github.com/brave/adblock-rust) (MPL 2.0) with
[EasyList](https://easylist.to) (downloaded when vidgrab runs; GPLv3 /
CC BY-SA 3.0), and [ffmpeg](https://ffmpeg.org).
