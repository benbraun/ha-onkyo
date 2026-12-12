"""Translate aioonkyo playback reports into Home Assistant state."""

from dataclasses import dataclass
import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from homeassistant.components.media_player import MediaPlayerState, RepeatMode

from ._vendor.aioonkyo import Code, NetArtType, NetPlaybackState, Status, status

MUSIC_SERVER_SERVICE = "00"
CAST_SERVICE = "40"
NET_CODES = (
    Code.NST,
    Code.NTI,
    Code.NAT,
    Code.NAL,
    Code.NTM,
    Code.NTR,
    Code.NMS,
    Code.NJA,
)

TRANSPORT_STATES = {
    NetPlaybackState.STOPPED: MediaPlayerState.IDLE,
    NetPlaybackState.END: MediaPlayerState.IDLE,
    NetPlaybackState.PLAYING: MediaPlayerState.PLAYING,
    NetPlaybackState.PAUSED: MediaPlayerState.PAUSED,
    NetPlaybackState.FAST_FORWARD: MediaPlayerState.PLAYING,
    NetPlaybackState.FAST_REVERSE: MediaPlayerState.PLAYING,
}

#: NTM arrives about once a second and every published change is a recorder
#: row. The frontend interpolates from media_position_updated_at, so a coarse
#: position is invisible in the UI but much cheaper in the database.
POSITION_STEP = 10

_TRACKED = (
    "transport",
    "title",
    "artist",
    "album",
    "position",
    "duration",
    "art_url",
    "track",
    "service_id",
    "repeat",
    "shuffle",
    "repeat_code",
    "shuffle_code",
)

#: album_art.cgi is a broken CGI: it emits its own header block into the
#: response *body* and sets no HTTP Content-Type, so the bytes arrive as
#: b"Content-size: 212345\nContent-type: image/jpeg\n\n" + JPEG. A browser
#: handed that URL gets an untyped response that does not begin with JPEG magic
#: and renders nothing, which is why the art has to be proxied and repaired.
_CGI_HEADER_LIMIT = 512
_CGI_CONTENT_TYPE = re.compile(
    rb"^content-type:[ \t]*([\w.+-]+/[\w.+-]+)", re.IGNORECASE | re.MULTILINE
)


def strip_cgi_preamble(content: bytes) -> tuple[bytes, str | None]:
    """Remove a CGI header block the receiver leaked into the body.

    Returns the payload and the content type that block named. Content without
    such a block comes back untouched, so this turns into a no-op if the
    firmware is ever fixed.
    """
    head = content[:_CGI_HEADER_LIMIT]
    match = _CGI_CONTENT_TYPE.search(head)
    if match is None:
        return content, None
    content_type = match.group(1).decode("ascii", "replace")
    # Accept both CGI line-ending conventions.
    for separator in (b"\r\n\r\n", b"\n\n"):
        end = head.find(separator)
        if end != -1:
            return content[end + len(separator) :], content_type
    return content, content_type


@dataclass
class NetMetadata:
    """What the receiver's network player is currently doing."""

    transport: MediaPlayerState | None = None
    title: str | None = None
    artist: str | None = None
    album: str | None = None
    position: int | None = None
    duration: int | None = None
    art_url: str | None = None
    #: Whether the receiver will accept a time seek for the current service.
    seek_enabled: bool = False
    track: int | None = None
    service_id: str | None = None
    repeat: RepeatMode | None = None
    shuffle: bool | None = None
    # A neutral Music Server flag stays meaningful after a non-off mode on
    # this service. Each unsupported flag revokes just that control's evidence.
    _repeat_seen_active: bool = False
    _shuffle_seen_active: bool = False
    repeat_code: str | None = None
    shuffle_code: str | None = None
    #: album_art.cgi is one fixed URL for every track, so a browser would cache
    #: the first cover forever. This goes on the URL as a query string.
    #:
    #: Bumped when the receiver ANNOUNCES new art (NJA), not when the title
    #: changes. The new NTI arrives about three seconds before album_art.cgi
    #: starts serving the new image, so re-stamping on the title cached the
    #: *previous* cover under the new track's token -- and since every NJA
    #: carries the same URL string, nothing corrected it afterwards. That is
    #: what made the art lag exactly one song behind.
    art_revision: int = 0

    @property
    def image_url(self) -> str | None:
        """Cover art for the current track, cache-busted per track."""
        if (
            self.transport is MediaPlayerState.IDLE
            or not self.art_url
            or not self.title
        ):
            return None
        parts = urlsplit(self.art_url)
        query = [(k, v) for k, v in parse_qsl(parts.query) if k != "rev"]
        query.append(("rev", str(self.art_revision)))
        return urlunsplit(parts._replace(query=urlencode(query)))

    def clear(self) -> bool:
        """Forget the current track. True if anything actually changed."""
        changed = False
        for name in _TRACKED:
            if getattr(self, name) is not None:
                setattr(self, name, None)
                changed = True
        if self.seek_enabled:
            # Seek is a property of the service, so it does not survive a
            # source change or a disconnect.
            self.seek_enabled = False
            changed = True
        self._repeat_seen_active = False
        self._shuffle_seen_active = False
        return changed

    def apply(self, message: Status, *, source_code: str | None = None) -> bool:
        """Fold a decoded playback report into the current track."""
        match message:
            case status.NetTitle():
                return self._set("title", message.text or None)
            case status.NetArtist():
                return self._set("artist", message.text or None)
            case status.NetAlbum():
                return self._set("album", message.text or None)
            case status.NetTime():
                return self._set_progress(message.position, message.duration)
            case status.NetPlayStatus():
                needs_evidence = self.service_id == MUSIC_SERVER_SERVICE or (
                    self.service_id is None and source_code in {"27", "2B"}
                )
                return self._set_transport(message, needs_evidence)
            case status.NetJacketArt():
                if message.image_type is NetArtType.NONE:
                    return self._set("art_url", None)
                return self._set_art(message.url)
            case status.NetTrack():
                return self._set("track", message.current or None)
            case status.NetMenu():
                return self._set_menu(message.service, message.seek is True)
            case status.NotAvailable():
                fields = {
                    Code.NTI.kind: "title",
                    Code.NAT.kind: "artist",
                    Code.NAL.kind: "album",
                    Code.NTR.kind: "track",
                    Code.NJA.kind: "art_url",
                }
                if field := fields.get(message.kind):
                    return self._set(field, None)
                if message.code is Code.NTM:
                    return self._set_progress(None, None)
                if message.code is Code.NMS:
                    return self._set_menu(None, False)
        return False

    def _set(self, name: str, value: object) -> bool:
        if getattr(self, name) == value:
            return False
        setattr(self, name, value)
        return True

    def bump_art_revision(self) -> bool:
        """Re-stamp the cover so viewers refetch it. False if there is no art."""
        if self.art_url is None:
            return False
        self.art_revision += 1
        return True

    def _set_progress(self, position: int | None, duration: int | None) -> bool:
        changed = self._set("duration", duration)
        if (
            not changed
            and position is not None
            and self.position is not None
            and self.transport is MediaPlayerState.PLAYING
            and 0 <= position - self.position < POSITION_STEP
        ):
            # Deliberately leave self.position at the last *published* value:
            # updating it here would make every step comparison tiny and the
            # position would never be published again.
            return False
        return self._set("position", position) or changed

    def _set_transport(
        self, report: status.NetPlayStatus, needs_evidence: bool
    ) -> bool:
        transport = TRANSPORT_STATES.get(report.playback)
        if transport is None:
            return False
        repeat_code = report.repeat.value if report.repeat else "x"
        shuffle_code = report.shuffle.value if report.shuffle else "x"
        changed = self._set("transport", transport)
        changed |= self._set_repeat(repeat_code, needs_evidence)
        changed |= self._set_shuffle(shuffle_code, needs_evidence)
        return changed

    def _set_repeat(self, code: str, needs_evidence: bool) -> bool:
        modes = {
            "-": RepeatMode.OFF,
            "R": RepeatMode.ALL,
            "F": RepeatMode.ALL,
            "1": RepeatMode.ONE,
        }
        changed = self._set("repeat_code", code)
        if code != "-":
            self._repeat_seen_active = code in modes
        mode = (
            modes.get(code) if self._repeat_seen_active or not needs_evidence else None
        )
        changed |= self._set("repeat", mode)
        return changed

    def _set_shuffle(self, code: str, needs_evidence: bool) -> bool:
        modes = {"-": False, "S": True, "A": True, "F": True}
        changed = self._set("shuffle_code", code)
        if code != "-":
            self._shuffle_seen_active = code in modes
        mode = (
            modes.get(code) if self._shuffle_seen_active or not needs_evidence else None
        )
        changed |= self._set("shuffle", mode)
        return changed

    def _set_menu(self, service_id: str | None, seek: bool) -> bool:
        previous_service = self.service_id
        if service_id != previous_service:
            if CAST_SERVICE in (service_id, previous_service):
                # Cast owns its transport and metadata. Discard stale native
                # replies at either boundary, including before the first NMS.
                self.clear()
            elif previous_service is not None:
                self._set_repeat("x", False)
                self._set_shuffle("x", False)
            else:
                # The first NST can precede NMS. Reinterpret both off codes
                # now that we know whether this service needs positive feedback.
                needs_evidence = service_id == MUSIC_SERVER_SERVICE
                if self.repeat_code is not None:
                    self._set_repeat(self.repeat_code, needs_evidence)
                if self.shuffle_code is not None:
                    self._set_shuffle(self.shuffle_code, needs_evidence)
        changed = self._set("service_id", service_id)
        return (
            self._set(
                "seek_enabled",
                service_id != CAST_SERVICE and seek,
            )
            or changed
        )

    def _set_art(self, url: str | None) -> bool:
        if not url:
            return False
        try:
            parts = urlsplit(url)
            if not parts.hostname or any(c.isspace() for c in parts.hostname):
                return False
            # urlsplit defers checking the port until it is accessed.
            _ = parts.port
        except ValueError:
            return False
        # A repeated valid URL announces a new cover at the same address.
        self.art_url = url
        return True
