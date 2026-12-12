"""Tests for the fork's network-player parser (net_metadata.py)."""

import pytest

from custom_components.onkyo._vendor.aioonkyo import command
from custom_components.onkyo._vendor.aioonkyo.protocol import ISCPStatusData
from homeassistant.components.media_player import MediaPlayerState, RepeatMode
from homeassistant.components.onkyo.net_metadata import (
    NetMetadata,
    strip_cgi_preamble,
)


def _apply(meta: NetMetadata, code: bytes, parameter: bytes) -> bool:
    return meta.apply(
        ISCPStatusData.parse(b"!1" + code + parameter + b"\x1a\r\n").message
    )


@pytest.fixture
def ignore_missing_translations() -> list[str]:
    """These tests never register the legacy HDMI service."""
    return []


def test_stop_preserves_service_seek_capability() -> None:
    """Seek is a property of the service, so a stop keeps it."""
    meta = NetMetadata()
    _apply(meta, b"NMS", b"xxxxxS100")
    _apply(meta, b"NST", b"Pxx")
    _apply(meta, b"NST", b"Sxx")
    _apply(meta, b"NST", b"Pxx")
    assert meta.seek_enabled


@pytest.mark.parametrize("transport", [b"SRS", b"ERS"])
def test_idle_keeps_track_reports_until_play(transport: bytes) -> None:
    """A stopped network player keeps reporting its last track."""
    meta = NetMetadata()
    _apply(meta, b"NST", b"PRS")
    _apply(meta, b"NTI", b"Last track")
    _apply(meta, b"NJA", b"2-http://receiver/art")
    _apply(meta, b"NST", transport)
    assert meta.title == "Last track"
    assert meta.image_url is None
    assert meta.repeat is RepeatMode.ALL
    assert meta.shuffle is True
    _apply(meta, b"NTI", b"Next track")
    assert meta.image_url is None
    _apply(meta, b"NST", b"PRS")
    assert meta.title == "Next track"
    assert meta.image_url == "http://receiver/art?rev=0"


def test_eof_is_idle() -> None:
    """End of file reads as idle."""
    meta = NetMetadata()
    _apply(meta, b"NST", b"Pxx")
    _apply(meta, b"NST", b"Exx")
    assert meta.transport is MediaPlayerState.IDLE


def test_four_character_nst_reads_the_first() -> None:
    """The TX-NR6050 sends a fourth NST character."""
    meta = NetMetadata()
    _apply(meta, b"NST", b"Pxx1")
    assert meta.transport is MediaPlayerState.PLAYING


def test_unrecognized_transport_preserves_state() -> None:
    """An unknown transport code changes nothing."""
    meta = NetMetadata()
    _apply(meta, b"NST", b"Pxx")
    assert not _apply(meta, b"NST", b"N/A")
    assert meta.transport is MediaPlayerState.PLAYING


def test_backward_seek_below_throttle_publishes() -> None:
    """A backward jump is published even when it is small."""
    meta = NetMetadata()
    _apply(meta, b"NTM", b"00:00:09/00:03:00")
    assert _apply(meta, b"NTM", b"00:00:01/00:03:00")
    assert meta.position == 1


def test_pause_position_is_not_throttled() -> None:
    """While paused, every position is published."""
    meta = NetMetadata()
    _apply(meta, b"NST", b"Pxx")
    _apply(meta, b"NTM", b"00:00:10/00:03:00")
    _apply(meta, b"NST", b"pxx")
    _apply(meta, b"NTM", b"00:00:17/00:03:00")
    assert meta.position == 17


def test_forward_playback_is_throttled() -> None:
    """Playback within POSITION_STEP of the last published position is held."""
    meta = NetMetadata()
    _apply(meta, b"NST", b"Pxx")
    _apply(meta, b"NTM", b"00:00:10/00:03:00")
    assert not _apply(meta, b"NTM", b"00:00:17/00:03:00")
    assert meta.position == 10


def test_existing_url_query_is_preserved() -> None:
    """The revision is appended to an art URL's own query."""
    meta = NetMetadata(title="A", art_url="http://receiver/art?size=large")
    assert meta.image_url == "http://receiver/art?size=large&rev=0"


@pytest.mark.parametrize("value", ["00:99:99", "--:--:--", "1", "١:00"])
def test_bad_clock_rejected(value: str) -> None:
    """Malformed and buffering clocks parse to None."""
    meta = NetMetadata(position=42)
    _apply(meta, b"NTM", value.encode())
    assert meta.position is None


def test_clock_round_trip() -> None:
    """A seek position matches the receiver playback clock."""
    meta = NetMetadata()
    _apply(meta, b"NTM", command.NetTimeSeek(275).parameter)
    assert meta.position == 275


def test_title_does_not_invalidate_art_early() -> None:
    """A new title arrives before the new art exists, so only NJA re-stamps."""
    meta = NetMetadata(title="A", art_url="http://receiver/art")
    url = meta.image_url
    _apply(meta, b"NTI", b"B")
    assert meta.image_url == url
    meta.bump_art_revision()
    assert meta.image_url != url


def test_art_needs_a_url() -> None:
    """Only NJA type 2 with an http(s) URL is art."""
    meta = NetMetadata()
    assert not _apply(meta, b"NJA", b"LINK\x1a\n\n")
    assert not _apply(meta, b"NJA", b"2-ftp://receiver/art")
    assert _apply(meta, b"NJA", b"2-http://receiver/album_art.cgi")
    assert meta.art_url == "http://receiver/album_art.cgi"


@pytest.mark.parametrize(
    "announcement",
    [b"2-http://[bad", b"2-http:///art", b"2-http://receiver:bad/art"],
)
def test_malformed_art_preserves_last_url(announcement: bytes) -> None:
    """Reject an unusable URL before it can replace valid artwork."""
    meta = NetMetadata(title="A", art_url="http://receiver/art")
    assert not _apply(meta, b"NJA", announcement)
    assert meta.image_url == "http://receiver/art?rev=0"


def test_terminators_are_stripped() -> None:
    """ISCP terminators aioonkyo leaves on a parameter never reach a title."""
    meta = NetMetadata()
    _apply(meta, b"NTI", b"Title\x1a\r\n")
    assert meta.title == "Title"


@pytest.mark.parametrize("separator", [b"\n", b"\r\n"])
def test_cgi_payload_is_stripped(separator: bytes) -> None:
    """The header block album_art.cgi writes into the body is removed."""
    jpeg = b"\xff\xd8\xff\xe0test\xff\xd9"
    body = (
        b"Content-size: 10"
        + separator
        + b"Content-type: image/jpeg"
        + separator * 2
        + jpeg
    )
    assert strip_cgi_preamble(body) == (jpeg, "image/jpeg")


def test_clean_image_is_untouched() -> None:
    """Fixed firmware would send a plain image; that passes through."""
    jpeg = b"\xff\xd8\xff\xe0test\xff\xd9"
    assert strip_cgi_preamble(jpeg) == (jpeg, None)


def test_repeat_and_shuffle_status_is_parsed() -> None:
    """NST's second and third characters are repeat and shuffle."""
    meta = NetMetadata()
    _apply(meta, b"NST", b"PRS")
    assert meta.repeat is RepeatMode.ALL
    assert meta.shuffle is True


def test_folder_repeat_is_all() -> None:
    """HA has no folder repeat; it reads as all, and the raw code is kept."""
    meta = NetMetadata()
    _apply(meta, b"NST", b"PF-")
    assert meta.repeat is RepeatMode.ALL
    assert meta.repeat_code == "F"


def test_disabled_repeat_and_shuffle_are_not_supported() -> None:
    """An x means the service does not offer the control."""
    meta = NetMetadata()
    _apply(meta, b"NST", b"Pxx")
    assert meta.repeat is None
    assert meta.shuffle is None


def test_clear_resets_service() -> None:
    """Clearing forgets the service's capabilities too."""
    meta = NetMetadata(seek_enabled=True)
    _apply(meta, b"NST", b"PRS")
    assert meta.clear()
    assert not meta.seek_enabled
    assert meta.repeat is None
    assert meta.shuffle is None
    assert not meta.clear()


def test_track_number_reported_and_cleared() -> None:
    """NTR's current track is reported until cleared."""
    meta = NetMetadata()
    _apply(meta, b"NTR", b"0002/0012")
    assert meta.track == 2
    meta.clear()
    assert meta.track is None


def test_unknown_track_is_not_zero() -> None:
    """A dashed track is unknown, not zero."""
    meta = NetMetadata()
    _apply(meta, b"NTR", b"----/----")
    assert meta.track is None


def test_service_id_and_seek_flag() -> None:
    """NMS carries the service id and the time-seek flag."""
    meta = NetMetadata()
    _apply(meta, b"NMS", b"xxxxxx10a")
    assert meta.service_id == "0A"
    assert not meta.seek_enabled
