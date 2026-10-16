# Contributing

Thanks for helping! Bug reports with a link that fails are the most useful
thing you can send.

## Reporting a site that doesn't work

Open an issue with the **Site doesn't work** form. Include:

* the page link (if it's not private),
* the error text (the ⋯ menu on the failed download has **Copy error**),
* the method it tried (the ⋯ menu shows "Got it via …" on finished ones).

Sites that yt-dlp itself doesn't support are welcome here: that's what
vidgrab's browser stages are for. Problems with a site yt-dlp *does* support
are often fixed by updating yt-dlp (vidgrab shows a banner when one is out).

## What vidgrab won't do

* Break DRM (Widevine, PlayReady, FairPlay…).
* Solve CAPTCHAs or "are you human" checks, or disguise itself to slip past
  bot detection.
* Ship code aimed at one piracy site.

Pull requests that do these will be closed.

## Development

Windows, Python 3.11+, [uv](https://docs.astral.sh/uv/), ffmpeg, Google Chrome.

```powershell
uv sync
uv run vidgrab serve --open      # the app, in a console, with logs
uv run pytest                    # all tests (about 5 minutes; the browser ones use local pages)
uv run pytest -m "not browser"   # the quick ones
uvx ruff check vidgrab tests
```

While vidgrab runs from the tray, `uv sync` can't replace its files. Quit it
first, or use `uv run --no-sync`.

* Tests never touch the internet: `tests/pages/` holds local stand-ins for
  the kinds of pages vidgrab handles. A fix for a real site should come with a
  local page that reproduces it.
* Keep `media.py` free of I/O; it's the unit-tested core of ranking and
  classifying URLs.
* Write UI text in plain words: say what happened and what to do next.
