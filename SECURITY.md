# Security

vidgrab runs a web server on your PC (http://127.0.0.1:8765) and opens web
pages in a real browser, so security problems matter. Thank you for reporting
them privately.

## Reporting a problem

Please **don't open a public issue** for a security problem. Use GitHub's
**Report a vulnerability** button on the repository's *Security* tab (private
vulnerability reporting). Include what an attacker could do, and the steps to
show it. You'll get a reply within a week.

## What vidgrab protects against

* **Other websites.** A page you visit can make your browser send requests to
  127.0.0.1. vidgrab refuses any change (starting, cancelling or deleting
  downloads, settings, restarting) that comes from another site, and refuses
  hostnames other than 127.0.0.1/localhost (DNS rebinding).
* **Other people on your network.** vidgrab listens on 127.0.0.1 only. If you
  set `VIDGRAB_HOST` to listen on your network, also set `VIDGRAB_API_TOKEN`.
* **What pages contain.** Page playlists saved for yt-dlp may only point at
  http(s) addresses; cookies handed to yt-dlp are deleted right after use;
  only media files can be opened from the UI.

## Out of scope

* Anything that needs someone already running programs as you on your PC.
* Sites detecting or blocking vidgrab.
