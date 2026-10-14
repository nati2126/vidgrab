from yt_dlp.utils import DownloadCancelled


class VidgrabError(Exception):
    """An expected failure with a message fit to show the user."""


class DRMProtectedError(VidgrabError):
    def __init__(self, detail: str = "") -> None:
        msg = "This video is DRM-protected (encrypted media). vidgrab does not download DRM content."
        super().__init__(f"{msg} [{detail}]" if detail else msg)


class NoMediaFoundError(VidgrabError):
    pass


class LoginRequiredError(VidgrabError):
    """The site wants a signed-in (or human-verified) session first."""

    def __init__(self, site: str, detail: str = "") -> None:
        self.site = site
        msg = (
            f"{site} requires you to sign in or prove you're human before it serves this video. "
            "Use \"Sign in & retry\": sign in (and complete any check) in the window that opens, then close it."
        )
        super().__init__(f"{msg} [{detail}]" if detail else msg)


class JobCancelled(DownloadCancelled):
    """Raised inside yt-dlp hooks; subclassing DownloadCancelled lets it pass
    straight through yt-dlp's error wrapping."""

    msg = "Cancelled"
