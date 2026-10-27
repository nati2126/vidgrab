# vidgrab

Download videos from almost any website. Paste a link, get the video.

vidgrab tries [yt-dlp](https://github.com/yt-dlp/yt-dlp) first (1,800+ sites).
If that fails, it opens the page in a real browser and saves the video the way
your browser plays it. Everything runs on your own PC.

## Features

- Works on most sites, including many yt-dlp can't handle alone
- Choose the quality (up to 4K) or audio only
- Whole playlists and channels
- Fast: several connections per download
- Blocks ads and skips trailers and ad clips
- Subtitles, cover art and chapters added to every file
- Browser extension for sites where you're signed in
- Send links from your phone through Telegram

## Install (Windows 10/11)

1. Download `vidgrab-setup-<version>.exe` from [Releases](../../releases).
2. Run it. If Windows says "unknown publisher", click **More info → Run anyway**.
3. Open **vidgrab** from the Start menu.

**From source** (needs [uv](https://docs.astral.sh/uv/) and Chrome or Edge):

```powershell
git clone https://github.com/nati2126/vidgrab
cd vidgrab
uv sync
uv run vidgrab setup
```

Then double-click `vidgrab.bat`. It adds a vidgrab shortcut to your Desktop and Start menu.

## Use

1. Paste a link and click **Download**.
2. Find your videos in `Videos\vidgrab`, or click **Play**.

vidgrab keeps running in the system tray, so downloads carry on when you close the window.

From the command line:

```powershell
uv run vidgrab get "https://example.com/video" -q 1080
uv run vidgrab get "https://example.com/video" -q audio
```

## Browser extension

For sites that need a login or block bots:

1. Open `chrome://extensions` and turn on **Developer mode**.
2. Click **Load unpacked** and choose the `extension` folder.
3. On a video page, click the vidgrab button.

## Send links from your phone

1. In Telegram, open [@BotFather](https://t.me/BotFather), send `/newbot`, and copy the token.
2. In vidgrab, open **Settings → Send links from your phone** and paste the token.
3. Send your new bot the code vidgrab shows. Now share any video link to the bot.

## Not supported

DRM-protected services (Netflix, Disney+, Spotify and similar) and "are you human" checks.

## More

- [Advanced guide](docs/advanced.md): settings, logins, how it works, tests
- [Contributing](CONTRIBUTING.md) · [Security](SECURITY.md)

Only download videos you have the right to download.

## License

[AGPL-3.0](LICENSE). Built on [yt-dlp](https://github.com/yt-dlp/yt-dlp),
[Playwright](https://playwright.dev), [adblock-rust](https://github.com/brave/adblock-rust)
with [EasyList](https://easylist.to), and [ffmpeg](https://ffmpeg.org).
