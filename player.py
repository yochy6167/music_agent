import asyncio
import json
import logging
import math
import os
import re
import platform
import random
import time
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, Optional, Union
from urllib.parse import urljoin, urlparse

import httpx

import song_cache
import track_cues

logger = logging.getLogger(__name__)


def _kill_process_tree(proc: "asyncio.subprocess.Process") -> None:
    """Kill a subprocess and everything it started (its own session on POSIX)."""
    if proc.returncode is not None:
        return
    try:
        if os.name == "posix":
            import signal

            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
    except (ProcessLookupError, PermissionError, OSError):
        pass


class YoutubeResolveBlocked(Exception):
    """YouTube refused a new stream URL, or a bot-check cooldown is still active."""


try:
    import vlc  # type: ignore
except Exception:  # pragma: no cover - runtime dependency
    vlc = None


def ducked_volume(current: int, duck_percent: int) -> int:
    """Music volume while an ad plays: duck_percent % of the current volume.

    The setting used to be applied as an absolute VLC volume, so a branch that
    plays at 25-30 was "ducked" to 25 — no change — and the ad, which plays at
    the music's volume, was buried under the song.
    """
    return max(1, min(int(current), round(int(current) * int(duck_percent) / 100)))


# A song uploaded to our server (Playlist "local" file / ad audio)
_SERVER_AUDIO_RE = re.compile(r"/api/v1/audio/(\d+)/stream")
# Long sets are 100-300MB; this is the wait between two pieces, not the whole download
SERVER_AUDIO_READ_TIMEOUT_S = 60.0
# Server songs downloaded ahead of time: the next few in the playlist, so a
# song plays from the disk the moment its turn comes (0 turns this off)
try:
    SERVER_PREFETCH_AHEAD = max(0, int(os.environ.get("SERVER_PREFETCH_AHEAD", "3") or 3))
except ValueError:
    SERVER_PREFETCH_AHEAD = 3
CACHE_GC_EVERY_S = 6 * 3600


class MusicPlayer:
    CACHE_EXT = ".mp3"
    # A track whose position has not moved for this long is treated as dead and restarted.
    FROZEN_TIMEOUT_S = 12.0
    # Time after a start during which a non-advancing position is still normal (buffer fill).
    FROZEN_GRACE_S = 15.0
    # Restarts of the same track before giving up on it and advancing.
    FROZEN_MAX_RESTARTS = 2
    # Waits between reconnects of a dropped radio broadcast (the last one repeats)
    LIVE_RETRY_DELAYS_S = (5.0, 15.0, 30.0, 60.0, 120.0)
    # Playing this long counts as a good connection again (back to the short wait)
    LIVE_HEALTHY_AFTER_S = 60.0
    RESOLVE_BACKOFF_BASE_S = 120.0
    RESOLVE_BACKOFF_MAX_S = 3600.0
    # Consecutive unresolvable tracks that suggest the playlist itself is stale.
    RELOAD_AFTER_FAILURES = 3
    # Floor between self-triggered reloads, so a bad network cannot cause a storm.
    RELOAD_COOLDOWN_S = 300.0
    # After YouTube's bot-check, further yt-dlp calls only make the flag worse.
    YOUTUBE_BOT_COOLDOWN_S = 180.0
    # This many tracks in a row with no usable format pauses resolves like a
    # bot-check: walking the whole playlist only gets the IP flagged.
    YOUTUBE_FORMAT_FAILS_BEFORE_PAUSE = 3
    # Repeat the "cookies expired" warning at most this often.
    YOUTUBE_COOKIE_WARN_EVERY_S = 60 * 60
    YOUTUBE_COOKIES_FILE = Path.home() / ".soundops_agent" / "youtube.cookies.txt"
    # A URL that already started can be replayed through a bot-check. Signed
    # googlevideo links usually outlive the 15-minute prefetch cache.
    YOUTUBE_HOLD_URL_MAX_AGE_S = 2 * 60 * 60
    # Resolve the next track once the current one is this far through.
    PREFETCH_AT_FRACTION = 0.60
    # Cap for the above, so tracks of unknown length still get prefetched.
    PREFETCH_MAX_WAIT_S = 150.0
    # Open the next song in the standby player this long before the current one ends.
    PRELOAD_LEAD_S = 25.0
    # How long a volume set through libvlc takes to reach the speaker (ALSA via the
    # PulseAudio/PipeWire plug-in). Measured on the test VM: 1.8s.
    TAIL_FADE_LATENCY_S = float(os.environ.get("TAIL_FADE_LATENCY_S", "1.8"))
    # Silence held after a seek while VLC refetches and refills its buffer.
    SEEK_REBUFFER_S = 1.2
    # Extra silence after un-pausing, covering the audio output restart.
    SEEK_RESUME_MUTE_S = 0.3
    # A nightly reboot should resume. A Pi that was off for hours should not
    # start playing on its own outside the schedule window.
    RESUME_MAX_AGE_S = 6 * 60 * 60

    def __init__(self, api_url: str, device_token: str) -> None:
        self.api_url = api_url.rstrip("/")
        self.device_token = device_token
        self.cache_dir = Path.home() / ".soundops_agent" / "audio_cache"
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        # Songs from our server being downloaded (one download per song)
        self._server_audio_downloads: Dict[str, asyncio.Future] = {}
        self._server_prefetch_task: Optional[asyncio.Task] = None
        # Cached songs that play now or soon: never cleaned up
        self._cache_protected: set = set()
        self._last_cache_gc = 0.0
        self.instance = None
        self.ad_instance = None
        self.player = None
        self.current_playlist_id: Optional[int] = None
        self.current_track_id: Optional[int] = None
        self.current_playlist: list = []
        self.current_index: int = 0
        self.volume: float = 50.0
        self.repeat_mode: str = "repeat_all"
        self.shuffle: bool = False
        self._original_playlist: list = []
        self.current_track: Optional[Dict[str, Any]] = None
        self._event_loop: Optional[asyncio.AbstractEventLoop] = None
        # Called when a song ends, before the next starts; True holds the next song
        self.on_before_advance: Optional[Callable[[], Awaitable[bool]]] = None
        self.on_track_ended: Optional[
            Callable[[int, Optional[int], float], Union[Awaitable[None], None]]
        ] = None
        self.on_ad_transition_check: Optional[Callable[[], Union[Awaitable[bool], bool]]] = None
        self.on_ad_finished: Optional[
            Callable[..., Union[Awaitable[None], None]]
        ] = None

        self._ad_lock = asyncio.Lock()
        self._ad_watchdog_task: Optional[asyncio.Task] = None
        self._ad_playing = False
        self._ad_campaign_id: Optional[int] = None
        self._ad_started_at: float = 0.0
        self._ad_resume_was_playing = False
        self._tracks_since_ad = 0
        self.ad_player = None
        self._ad_overlay_mode = "duck"
        self._ad_pre_music_volume: Optional[int] = None
        # A schedule's volume change glides instead of jumping (see set_volume)
        self._volume_fade_task: Optional[asyncio.Task] = None
        self._ad_saved_position_ms: Optional[int] = None
        self._ad_after_finish_action: Optional[str] = None
        self._ad_campaign_name: Optional[str] = None
        self._ad_schedule_config: dict = {}
        self._expect_playing = False
        self._stall_since: Optional[float] = None
        # track_id -> (media_url, expires_at_monotonic)
        self._url_cache: Dict[str, tuple] = {}
        # track_id -> (failure_count, retry_not_before_monotonic)
        self._failed_urls: Dict[str, tuple] = {}
        self._prefetch_task: Optional[asyncio.Task] = None
        # Kept well under YouTube's link lifetime; a stale entry means a failed start.
        self._url_cache_ttl_s = 15 * 60
        self._play_started_at: float = 0.0
        self._last_known_position_s: float = 0.0
        self._play_lock = asyncio.Lock()
        # Bumped by every user command that sets what should be playing (play,
        # pause, stop, next, previous). A track start, an auto-advance or a
        # watchdog restart records it when it begins and gives up as soon as it
        # changes, so a stop or pause can never be undone by a start that was
        # already resolving a YouTube URL when the user pressed it.
        self._intent: int = 0
        # True while a fresh track plays muted to fill its buffer; a volume
        # change then only records the level, applied when the warmup ends.
        self._warming_up = False
        self._progress_position_ms: int = -1
        self._progress_changed_at: float = time.monotonic()
        self._seeked_at: float = 0.0
        self._frozen_track_id: Optional[Any] = None
        self._frozen_restarts: int = 0
        # Where it froze: progress counts only past this point
        self._frozen_at_ms: int = 0
        self._last_reload_at: float = 0.0
        self._resolve_failures_since_reload: int = 0
        self._youtube_blocked_until: float = 0.0
        # Consecutive "no usable format" answers from yt-dlp. A run of them means
        # YouTube changed what the client gets, not that one video is broken.
        self._youtube_format_failures: int = 0
        # One yt-dlp call per video at a time: the prefetch and the cooldown-resume
        # task used to resolve the same song in parallel (two calls at the same
        # second, both bot-checked; seen on soundops-a9a181, 15 Dec).
        self._youtube_inflight: Dict[str, "asyncio.Future[Optional[str]]"] = {}
        # Cookie-health reporting: whether the cookies file was announced, and
        # when an "expired cookies" warning was last logged (rate-limited).
        self._youtube_cookies_announced: bool = False
        self._youtube_cookies_warned_at: float = 0.0
        self._youtube_resume_task: Optional[asyncio.Task] = None
        # Internet radio: a dropped broadcast is reconnected, never skipped or given up
        self._live_reconnect_task: Optional[asyncio.Task] = None
        self._live_retries = 0
        # Last YouTube URL that actually started, so a bot-check can replay it.
        self._youtube_hold_url: Optional[str] = None
        self._youtube_hold_track_id: Optional[Any] = None
        self._youtube_hold_saved_at: float = 0.0
        # Gapless: the next song waits in a second VLC player, opened and paused on
        # its first sample, so the switch is an un-pause (~0.3s) instead of a cold
        # start with a muted warmup (~3s). GAPLESS=0 turns it off.
        self._gapless = os.environ.get("GAPLESS", "1").strip().lower() not in ("0", "false", "no")
        self._standby_player = None
        # Silence trimming: play each song from where its music starts to where
        # it ends (track_cues.py). SILENCE_TRIM=0 turns it off.
        self._silence_trim = os.environ.get("SILENCE_TRIM", "1").strip().lower() not in ("0", "false", "no")
        self.cues = track_cues.CueStore(self.cache_dir.parent / "track_cues.json")
        self._cue_task: Optional[asyncio.Task] = None
        # (end_s, fade_s) actually put on each track's media (by cache key): a song
        # fades out only when its media really stops at end_s.
        self._applied_stop: Dict[str, tuple] = {}
        # Tracks whose media got any cue (start-time / stop-time), and videos whose
        # cue kept them from opening: those play untrimmed from now on.
        self._cued_media: set = set()
        self._bad_cues: set = set()
        self._tail_fade_task: Optional[asyncio.Task] = None
        # {"key": cache key of the waiting track, "player": the standby player}
        self._preloaded: Optional[dict] = None
        self._preload_task: Optional[asyncio.Task] = None
        # Order of the next shuffled cycle, fixed before the current one ends
        self._next_cycle: Optional[list] = None
        # The song a start is working on (resolving, opening, warming up), so the
        # dashboard can say "loading X" instead of showing the old song or a muted one.
        self._starting_track: Optional[Dict[str, Any]] = None
        # Called (no args, on the event loop) whenever what the dashboard shows
        # changes: a start begins or ends, pause, resume, stop, an ad starts or ends.
        self.on_state_changed: Optional[Callable[[], None]] = None

        self._init_vlc()

    def _playback_state_path(self) -> Path:
        return self.cache_dir.parent / "playback_state.json"

    def _persist_playback_state(self) -> None:
        payload = {
            "playlist_id": self.current_playlist_id,
            "track_id": self.current_track_id,
            "repeat_mode": self.repeat_mode,
            "shuffle": self._shuffle_enabled(),
            "volume": self.volume,
            "expect_playing": bool(self._expect_playing),
            "saved_at": time.time(),
        }
        path = self._playback_state_path()
        tmp = Path(str(path) + ".part")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(payload), encoding="utf-8")
            os.replace(tmp, path)
        except Exception as exc:
            logger.warning("Could not save playback state: %s", exc)
            try:
                tmp.unlink()
            except OSError:
                pass

    def _load_playback_state(self) -> Optional[dict]:
        try:
            data = json.loads(self._playback_state_path().read_text(encoding="utf-8"))
        except Exception:
            return None
        return data if isinstance(data, dict) else None

    def restore_saved_volume(self) -> None:
        """Restore the dashboard volume only. Never starts playback."""
        state = self._load_playback_state()
        if not state or state.get("volume") is None:
            return
        try:
            self.volume = float(state["volume"])
        except (TypeError, ValueError):
            return

    def saved_resume_hint(self, playlist_id: int) -> Optional[int]:
        """Track to continue after the server has authorized this playlist.

        The hint is not permission to play. A Shabbat boot must stay silent
        unless the server says a schedule is on.
        """
        state = self._load_playback_state()
        if not state or not state.get("expect_playing"):
            return None
        if str(state.get("playlist_id")) != str(playlist_id):
            return None
        try:
            saved_at = float(state.get("saved_at") or 0)
        except (TypeError, ValueError):
            return None
        if not saved_at or time.time() - saved_at > self.RESUME_MAX_AGE_S:
            return None
        track_id = state.get("track_id")
        try:
            return int(track_id) if track_id is not None else None
        except (TypeError, ValueError):
            return None

    def _shuffle_enabled(self) -> bool:
        return bool(self.shuffle) or self.repeat_mode == "shuffle"

    def _loop_mode(self) -> str:
        """Repeat/loop behavior only — shuffle is independent."""
        if self.repeat_mode == "shuffle":
            return "repeat_all"
        return self.repeat_mode or "repeat_all"

    def set_shuffle(self, enabled: bool) -> None:
        """Toggle shuffle without changing loop/repeat mode."""
        enabled = bool(enabled)
        if enabled == self._shuffle_enabled() and self.repeat_mode != "shuffle":
            return
        previous = self._shuffle_enabled()
        current_id = self.current_track_id
        self.shuffle = enabled
        if self.repeat_mode == "shuffle":
            self.repeat_mode = "repeat_all"
        now_shuffle = self._shuffle_enabled()
        if now_shuffle and not previous:
            self._reshuffle_playlist(keep_track_id=current_id)
            if current_id is not None:
                self.current_index = 0
            logger.info("Shuffle enabled — playlist order randomized")
        elif previous and not now_shuffle:
            self._restore_original_order(keep_track_id=current_id)
            logger.info("Shuffle disabled — restored playlist order")
        self._persist_playback_state()
        self._replan_preload()

    def set_repeat_mode(self, mode: Optional[str]) -> None:
        """Update loop/repeat mode. Legacy 'shuffle' maps to shuffle+repeat_all."""
        if not mode:
            return
        if mode == "shuffle":
            was_shuffle = self._shuffle_enabled()
            was_legacy = self.repeat_mode == "shuffle"
            self.set_shuffle(True)
            self.repeat_mode = "repeat_all"
            if not was_shuffle or was_legacy:
                logger.info("Legacy repeat_mode=shuffle → shuffle on + repeat_all")
            self._persist_playback_state()
            return
        mode = str(mode)
        if mode == self.repeat_mode:
            return
        self.repeat_mode = mode
        logger.info(
            "Repeat/loop mode set to: %s (shuffle=%s)",
            mode,
            self._shuffle_enabled(),
        )
        self._persist_playback_state()
        self._replan_preload()

    def _replan_preload(self) -> None:
        """The next song may have changed (order or loop mode): prepare it again."""
        if not self._expect_playing or not self.current_playlist:
            return
        # The URL fetched ahead may be for the old next song, too. Both are
        # cheap when nothing changed: the URL is cached, the song still preloaded.
        self._schedule_prefetch_next()
        self._schedule_preload()

    def _reshuffle_playlist(self, keep_track_id=None, avoid_first_id=None) -> None:
        """Fisher-Yates shuffle of the canonical playlist. No song repeats in a cycle."""
        self._next_cycle = None
        self.current_playlist = self._shuffled_order(keep_track_id, avoid_first_id)
        if len(self.current_playlist) > 1:
            logger.info(
                "Shuffled playlist (%s tracks), first=%s",
                len(self.current_playlist),
                self.current_playlist[0].get("title"),
            )

    def _shuffled_order(self, keep_track_id=None, avoid_first_id=None) -> list:
        source = list(self._original_playlist or self.current_playlist or [])
        if len(source) <= 1:
            return source
        shuffled = source[:]
        random.shuffle(shuffled)
        if (
            avoid_first_id is not None
            and shuffled
            and str(shuffled[0].get("id")) == str(avoid_first_id)
            and len(shuffled) > 1
        ):
            swap_with = random.randint(1, len(shuffled) - 1)
            shuffled[0], shuffled[swap_with] = shuffled[swap_with], shuffled[0]
        if keep_track_id is not None:
            for i, track in enumerate(shuffled):
                if str(track.get("id")) == str(keep_track_id):
                    shuffled.insert(0, shuffled.pop(i))
                    break
        return shuffled

    def _starts_new_shuffled_cycle(self) -> bool:
        """Auto-advance from here reshuffles: last song of a shuffled cycle."""
        return (
            bool(self.current_playlist)
            and self._shuffle_enabled()
            and self._loop_mode() == "repeat_all"
            and self.current_index >= len(self.current_playlist) - 1
        )

    def _planned_next_cycle(self) -> list:
        """The order of the next shuffled cycle, decided while its last song still
        plays, so prefetch and preload get the song the new cycle really starts with."""
        ids = sorted(str(t.get("id")) for t in self.current_playlist)
        if not self._next_cycle or sorted(str(t.get("id")) for t in self._next_cycle) != ids:
            last_id = self.current_playlist[self.current_index].get("id")
            self._next_cycle = self._shuffled_order(avoid_first_id=last_id)
        return self._next_cycle

    def _next_track(self) -> Optional[Dict[str, Any]]:
        """The song auto-advance plays next (None: playback ends after this one)."""
        idx = self._next_track_index()
        if idx is None:
            return None
        if self._starts_new_shuffled_cycle():
            return self._planned_next_cycle()[0]
        return self.current_playlist[idx]

    def _restore_original_order(self, keep_track_id=None) -> None:
        self._next_cycle = None
        if self._original_playlist:
            self.current_playlist = list(self._original_playlist)
        if keep_track_id is not None and self.current_playlist:
            for i, track in enumerate(self.current_playlist):
                if str(track.get("id")) == str(keep_track_id):
                    self.current_index = i
                    return
        if not self.current_playlist:
            self.current_index = 0
            return
        if self.current_index is None or self.current_index >= len(self.current_playlist):
            self.current_index = 0

    def set_event_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._event_loop = loop

    def _init_vlc(self) -> None:
        if vlc is None:
            logger.error("python-vlc not installed or VLC missing")
            return

        vlc_options = [
            "--intf",
            "dummy",
            "--no-video",
            "--no-xlib",
            "--quiet",
        ]
        # network-caching is the PTS delay: how far ahead VLC schedules the first
        # sample. The previous 60000 meant a 60s delay before the track was considered
        # started, which delays recovery and inflates memory for no benefit — 5s is
        # ample for background music. clock-jitter/clock-synchro are deliberately left
        # at their defaults; pinning them to 0 removes all drift tolerance, so ordinary
        # HTTP arrival jitter gets treated as a stream discontinuity.
        vlc_options.extend(
            [
                "--file-caching=3000",
                "--network-caching=5000",
                "--http-reconnect",
                # No "--ipv4" here: VLC 3 removed that option and only printed
                # "option --ipv4 no longer exists" for it. yt-dlp still resolves
                # over IPv4 (--force-ipv4 below).
            ]
        )
        if platform.system() == "Windows":
            vlc_options.append("--aout=adp")
        elif platform.system() == "Linux":
            # VLC's native PulseAudio output glitches badly on the Pi: measured over
            # 45s of the same track it produced repeated "cannot synchronize start",
            # buffer underruns and dropped buffers, heard as audio cutting in and out.
            # Its ALSA output was clean in the same test. ALSA "default" still reaches
            # PulseAudio through the alsa-pulse plugin, so pactl volume control, the
            # ad/music mixing and HDMI-vs-jack selection all keep working — only the
            # faulty output module is bypassed.
            vlc_options.append("--aout=alsa")
            alsa_device = os.environ.get("ALSA_AUDIO_DEVICE", "default").strip()
            if alsa_device:
                vlc_options.append(f"--alsa-audio-device={alsa_device}")
        try:
            self.instance = vlc.Instance(vlc_options)
            self.player = self.instance.media_player_new()
            self.player.audio_set_volume(int(self.volume))
            event_manager = self.player.event_manager()
            event_manager.event_attach(vlc.EventType.MediaPlayerEndReached, self._on_track_end, self.player)
            if self._gapless:
                # Same instance (ALSA). A paused player opens no audio output, so
                # the two never hold the card at once.
                self._standby_player = self.instance.media_player_new()
                self._standby_player.event_manager().event_attach(
                    vlc.EventType.MediaPlayerEndReached, self._on_track_end, self._standby_player
                )
            self.ad_instance = self.instance
            ad_aout = {"Windows": "waveout", "Linux": "pulse"}.get(platform.system())
            if ad_aout:
                # The ad needs a different output module than the music, not just a
                # separate player. Two ALSA clients starve this card as soon as they
                # overlap: measured over six ads, sharing ALSA gave 12.6s of dead
                # air that got worse with each ad, while sending only the ad through
                # PulseAudio gave 2.9s and improved with each ad. The music itself
                # must stay on ALSA — VLC's PulseAudio output cannot hold a long
                # HTTP stream here (28s of dropouts in a 25s window).
                try:
                    ad_vlc_options = [
                        o for o in vlc_options
                        if not o.startswith(("--aout", "--alsa-audio-device"))
                    ]
                    ad_vlc_options.append(f"--aout={ad_aout}")
                    self.ad_instance = vlc.Instance(ad_vlc_options)
                except Exception:
                    self.ad_instance = self.instance
            self.ad_player = self.ad_instance.media_player_new()
            if self.ad_player:
                self.ad_player.audio_set_volume(int(self.volume))
                ad_events = self.ad_player.event_manager()
                ad_events.event_attach(vlc.EventType.MediaPlayerEndReached, self._on_ad_end)
            else:
                logger.warning("Failed to create secondary VLC player for ads")
            logger.info("VLC initialized (headless)")
        except Exception as exc:
            logger.error("VLC init failed: %s", exc)
            self.instance = None
            self.player = None

    def is_healthy(self) -> bool:
        return self.player is not None

    def get_capabilities(self) -> Dict[str, bool]:
        return {
            "spotify": False,
            "youtube": True,
            "local": True,
            "stream": True,
        }

    async def set_volume(self, volume: float, fade_seconds: float = 0.0) -> None:
        """The music volume. ``fade_seconds``: glide there (a schedule's change), else at once."""
        if self._volume_fade_task and not self._volume_fade_task.done():
            self._volume_fade_task.cancel()
        start = self._vlc_software_volume()
        self.volume = float(volume)
        if (
            fade_seconds > 0 and self.player and not self._ad_playing and not self._warming_up
            and start is not None and start != int(self.volume)
        ):
            self._volume_fade_task = asyncio.create_task(
                self._fade_music_volume(self.player, start, int(self.volume), min(float(fade_seconds), 30.0))
            )
            self._persist_playback_state()
            return
        if self._ad_playing:
            # The music is ducked or paused under the ad: change the level it
            # returns to afterwards, not the music now (that undid the duck).
            self._ad_pre_music_volume = int(self.volume)
        elif self.player and not self._warming_up:
            self._apply_intended_volume(int(self.volume))
        if self.ad_player and self._ad_playing:
            self._force_ad_player_volume(int(self.volume))
        self._persist_playback_state()

    async def _fade_music_volume(self, player: Any, start: int, end: int, seconds: float) -> None:
        """Step the music from start to end; an ad, a new track or a newer change takes over."""
        steps = max(int(seconds * 10), 1)
        try:
            for step in range(1, steps + 1):
                if self._ad_playing or player is not self.player:
                    return
                player.audio_set_volume(max(0, min(100, int(round(start + (end - start) * step / steps)))))
                await asyncio.sleep(seconds / steps)
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            logger.debug("Volume fade stopped: %s", exc)

    def _vlc_software_volume(self) -> Optional[int]:
        """What libvlc is actually mixing, not the dashboard-facing self.volume."""
        if not self.player:
            return None
        try:
            current = self.player.audio_get_volume()
        except Exception:
            return None
        if current is None:
            return None
        return int(current)

    def _apply_intended_volume(self, volume: Optional[int] = None) -> None:
        """Push volume to VLC and clear a stuck mute flag.

        audio_set_volume() before the ALSA output is fully up is often a no-op, and
        a leftover mute then leaves the device silent while the dashboard still
        shows self.volume (the intended level).
        """
        if not self.player:
            return
        target = max(0, min(100, int(self.volume if volume is None else volume)))
        try:
            setter = getattr(self.player, "audio_set_mute", None)
            if setter:
                setter(False)
        except Exception:
            pass
        try:
            self.player.audio_set_volume(target)
        except Exception:
            pass

    def _intended_music_volume(self) -> int:
        """Volume the music should return to once an ad finishes.

        audio_get_volume() alone is not safe here: a track that is still warming
        up is deliberately muted, so an ad starting in that window would capture
        0 and leave the music silent for good after the ad.
        """
        current = self._vlc_software_volume()
        if current is not None and current > 0:
            return current
        return max(int(self.volume or 50), 5)

    def _ensure_music_audible(self, *, reason: str = "play") -> None:
        if not self.player or self._ad_playing:
            return
        if float(self.volume or 0) <= 0:
            return
        current = self._vlc_software_volume()
        if current is not None and current > 0:
            return
        target = max(5, min(100, int(self._ad_pre_music_volume or self.volume or 50)))
        logger.warning(
            "VLC software volume was %s while dashboard volume is %s (%s) — restoring to %s",
            current,
            int(self.volume),
            reason,
            target,
        )
        self._apply_intended_volume(target)

    async def _unmute_after_warmup(self, target_vol: int) -> None:
        """Retry unmute until libvlc actually accepts it.

        On this Pi the ALSA output is often not ready at the first Playing sample,
        so a single audio_set_volume() after warmup is silently dropped and the
        track stays at 0 for its whole duration.
        """
        target = max(0, min(100, int(target_vol)))
        if target <= 0:
            return
        last = None
        for attempt in range(6):
            self._apply_intended_volume(target)
            await asyncio.sleep(0.15)
            last = self._vlc_software_volume()
            if last is not None and last > 0:
                if attempt:
                    logger.info(
                        "VLC volume applied on attempt %s (now %s)",
                        attempt + 1,
                        last,
                    )
                return
        logger.warning(
            "VLC software volume still %s after warmup unmute (intended %s)",
            last,
            target,
        )

    async def play(
        self,
        playlist_id: Optional[int] = None,
        track_id: Optional[int] = None,
        shuffle: Optional[bool] = None,
        restart_shuffled: bool = False,
    ) -> None:
        if not self.player:
            logger.error("VLC player not initialized")
            return
        if self._ad_playing:
            logger.info("Ignoring play() — ad is currently playing")
            return
        self._intent += 1
        self._ensure_music_audible()

        switching = bool(playlist_id) and (playlist_id != self.current_playlist_id or not self.current_playlist)

        # Resume a paused track before anything else: a play after pause carries
        # the branch's shuffle flag, and reshuffling here jumped to a random song.
        if not switching and track_id is None:
            try:
                paused = bool(vlc) and self.player.get_state() == vlc.State.Paused
            except Exception:
                paused = False
            if paused and self.current_track_id is not None:
                logger.info("Resuming paused track %s", self.current_track_id)
                self.player.set_pause(False)
                self._expect_playing = True
                self._stall_since = None
                self._progress_position_ms = -1
                self._progress_changed_at = time.monotonic()
                self._play_started_at = time.monotonic()
                self._persist_playback_state()
                self._notify_state()
                return

        if shuffle is True:
            self.set_shuffle(True)
        elif shuffle is False:
            self.set_shuffle(False)
        if shuffle is True and track_id is None:
            restart_shuffled = True

        previous_state = (
            self.current_playlist_id,
            self.current_playlist,
            self._original_playlist,
            self.current_index,
        )
        if switching:
            if not await self._load_playlist(int(playlist_id)):
                # Keep what is playing (and the list it auto-advances through)
                # rather than going quiet with an empty playlist.
                logger.error("Could not switch to playlist %s — keeping the current one", playlist_id)
                return

        if not self.current_playlist:
            logger.error("No playlist loaded")
            return

        if self._shuffle_enabled() and self.current_playlist:
            if restart_shuffled and track_id is None:
                self._reshuffle_playlist()
                self.current_index = 0
                logger.info("Starting shuffled playlist from the beginning")
            elif track_id is not None:
                self._reshuffle_playlist(keep_track_id=track_id)
                self.current_index = 0

        if track_id is not None:
            self._set_index_for_track(track_id)
        else:
            if self.current_index >= len(self.current_playlist):
                self.current_index = 0

        target = self.current_playlist[self.current_index]
        target_id = target.get("id")
        try:
            state = self.player.get_state()
        except Exception:
            state = None

        same_track = (
            target_id is not None
            and self.current_track_id is not None
            and str(target_id) == str(self.current_track_id)
        )
        active_states = set()
        if vlc:
            active_states = {
                vlc.State.Playing,
                vlc.State.Buffering,
                vlc.State.Opening,
            }

        # CRITICAL: dashboard often re-sends play while VLC is still Buffering/Opening
        # after a YouTube start. Re-calling play() restarts the track from 0 in a loop.
        if same_track and state in active_states:
            logger.info(
                "Already active on track %s (state=%s) — ignoring duplicate play",
                target_id,
                getattr(state, "name", state),
            )
            self._expect_playing = True
            self._persist_playback_state()
            return

        if same_track and vlc and state == vlc.State.Paused:
            logger.info("Resuming paused track %s", target_id)
            self.player.set_pause(False)
            self._expect_playing = True
            self._stall_since = None
            self._progress_position_ms = -1
            self._progress_changed_at = time.monotonic()
            self._play_started_at = time.monotonic()
            self._persist_playback_state()
            self._notify_state()
            return

        # Grace window: even if state flickers to Stopped for a moment, don't restart.
        if (
            same_track
            and self._expect_playing
            and self._play_started_at
            and (time.monotonic() - self._play_started_at) < 20.0
            and state not in ({vlc.State.Ended, vlc.State.Error} if vlc else set())
        ):
            logger.info(
                "Track %s started %.1fs ago — ignoring duplicate play (state=%s)",
                target_id,
                time.monotonic() - self._play_started_at,
                getattr(state, "name", state),
            )
            return

        self._expect_playing = True
        try:
            await self._play_current_track()
        finally:
            # The switch never got as far as a track of the new playlist (a newer
            # command took over, or this one timed out): the old track is still
            # what VLC holds, so keep reporting the playlist it belongs to.
            # Only when there *was* an old list: reverting a cold start (nothing
            # loaded before) to an empty playlist left the bot-check resume task
            # with nothing to start, so the branch stayed silent for hours until
            # someone restarted the agent (music-agent-02, 14 Dec 2026).
            if switching and previous_state[1] and str(self.current_playlist_id) == str(playlist_id) and not any(
                str(t.get("id")) == str(self.current_track_id) for t in self.current_playlist
            ):
                (
                    self.current_playlist_id,
                    self.current_playlist,
                    self._original_playlist,
                    self.current_index,
                ) = previous_state
                logger.info("Switch to playlist %s did not start; still on %s", playlist_id, self.current_playlist_id)

    def _notify_state(self) -> None:
        callback = self.on_state_changed
        if callback is None:
            return
        try:
            callback()
        except Exception as exc:
            logger.debug("on_state_changed failed: %s", exc)

    def supersede_pending_start(self) -> None:
        """A user command just arrived (it may still wait in a queue): a track
        start that is still resolving gives way instead of playing first."""
        self._intent += 1

    async def pause(self) -> None:
        if not self.player:
            return
        self._intent += 1
        try:
            state = self.player.get_state()
        except Exception:
            state = None
        # libvlc pause() TOGGLES — must use set_pause(True) or duplicate
        # pause commands from the dashboard resume playback unexpectedly.
        if vlc and state == vlc.State.Paused:
            logger.info("Already paused — ignoring duplicate pause")
            self._expect_playing = False
            self._stall_since = None
            self._persist_playback_state()
            return
        if vlc and state in (vlc.State.Stopped, vlc.State.Ended, vlc.State.Error):
            self._expect_playing = False
            self._stall_since = None
            self._persist_playback_state()
            return
        self.player.set_pause(True)
        self._expect_playing = False
        self._stall_since = None
        self._persist_playback_state()
        logger.info("Paused playback")
        self._notify_state()

    async def stop(self) -> None:
        self._intent += 1
        if self.player:
            self.player.stop()
            self._expect_playing = False
            self._stall_since = None
            self._persist_playback_state()
        self._notify_state()
        await self._discard_preload()

    async def next(self, steps: int = 1, *, user: bool = False, epoch: Optional[int] = None) -> None:
        """Advance ``steps`` tracks. ``user``: a dashboard command (a new intent).
        Otherwise (auto-advance, watchdog) pass the ``epoch`` the caller started
        under; if a user command came in since, this advance is dropped."""
        if user:
            self._intent += 1
        elif epoch is not None and epoch != self._intent:
            logger.info("Auto-advance dropped — a newer command took over")
            return
        if not self.current_playlist:
            return
        for _ in range(max(1, int(steps))):
            at_end = self.current_index >= len(self.current_playlist) - 1
            if at_end and self._shuffle_enabled():
                # The order prefetch/preload already prepared, if still valid
                planned = self._planned_next_cycle()
                self._next_cycle = None
                self.current_playlist = planned
                self.current_index = 0
                logger.info("Reshuffled playlist for a new cycle")
            else:
                self.current_index = (self.current_index + 1) % len(self.current_playlist)
        self._expect_playing = True
        await self._play_current_track(epoch=self._intent)

    async def previous(self, steps: int = 1) -> None:
        self._intent += 1
        if not self.current_playlist:
            return
        self.current_index = (self.current_index - max(1, int(steps))) % len(self.current_playlist)
        self._expect_playing = True
        await self._play_current_track(epoch=self._intent)

    async def seek(self, position_seconds: float) -> None:
        if not self.player:
            return
        target_ms = max(int(float(position_seconds) * 1000), 0)
        try:
            length_ms = self.player.get_length()
        except Exception:
            length_ms = 0
        if length_ms and length_ms > 0:
            length_ms = self._effective_length_ms(length_ms)
            target_ms = min(target_ms, max(length_ms - 1000, 0))

        # A seek makes VLC re-request the HTTP range, but it keeps feeding the
        # audio output while the buffer is starved. Measured at the speaker, a
        # backward seek produced ~1.7s of ~150ms gaps — audible as machine-gun
        # stuttering. Pausing across the refill lets the buffer fill in silence
        # and turns that into one short, clean gap.
        resume_volume: Optional[int] = None
        bridged = self._expect_playing and not self._ad_playing
        if bridged:
            try:
                current = self.player.audio_get_volume()
                if current is not None and current > 0:
                    resume_volume = int(current)
                    self.player.audio_set_volume(0)
                self.player.set_pause(True)
            except Exception:
                bridged = False

        self.player.set_time(target_ms)

        # Set before the wait so a status read during it reports the target, not
        # the pre-seek position: the clamp in get_status() would otherwise treat
        # the post-seek 0 as a buffering artefact, and the stall watchdog would
        # read the jump as "position stopped advancing".
        self._seeked_at = time.monotonic()
        self._last_known_position_s = target_ms / 1000.0
        self._progress_position_ms = -1
        self._progress_changed_at = time.monotonic()
        self._stall_since = None
        logger.info("Seek to %.1fs", target_ms / 1000.0)

        if bridged:
            await asyncio.sleep(self.SEEK_REBUFFER_S)
            try:
                self.player.set_pause(False)
                # Restarting the audio output costs ~150ms of silence. Staying
                # muted across it keeps that inside the one intentional gap
                # instead of surfacing as a second glitch after audio resumed.
                await asyncio.sleep(self.SEEK_RESUME_MUTE_S)
                # The dashboard level now, not the one captured before the wait:
                # a volume change during the seek used to be reverted here.
                self._apply_intended_volume(int(self.volume))
            except Exception:
                pass
            self._seeked_at = time.monotonic()
            self._progress_changed_at = time.monotonic()

    async def get_status(self) -> Dict[str, Any]:
        if not self.player:
            return {
                "is_playing": False,
                "state": "stopped",
                "loading_track": None,
                "volume": self.volume,
                "current_track_id": self.current_track_id,
                "current_playlist_id": self.current_playlist_id,
                "current_track": self.current_track,
                "track_position": None,
            "playback_position": 0.0,
            "playback_length": 0.0,
            "ad_playing": False,
            "ad_campaign_id": None,
            "ad_campaign_name": None,
        }

        state = self.player.get_state()
        # Treat Buffering/Opening as playing so the dashboard doesn't flicker "stopped"
        # during network hiccups while audio is still coming out of the buffer.
        if vlc and state in (vlc.State.Playing, vlc.State.Buffering, vlc.State.Opening):
            is_playing = True
        elif vlc and state in (vlc.State.Ended, vlc.State.Error):
            is_playing = False
        elif vlc and state == vlc.State.Stopped:
            is_playing = False
        else:
            is_playing = bool(self._expect_playing)
        position_sec = max(self.player.get_time() / 1000.0, 0.0)
        if self._ad_playing and self._ad_overlay_mode == "fade_pause":
            is_playing = False
            if self._ad_saved_position_ms is not None and self._ad_saved_position_ms >= 0:
                position_sec = self._ad_saved_position_ms / 1000.0
        # YouTube/VLC often reports time=0 while Buffering; don't tell the dashboard
        # we jumped back to the start (that triggers another play command).
        if is_playing and position_sec <= 0.25 and self._last_known_position_s > 1.0:
            position_sec = self._last_known_position_s
        elif position_sec > 0.25:
            self._last_known_position_s = position_sec
        length_sec = max(self.player.get_length() / 1000.0, 0.0)
        track_position = None
        if self.current_playlist:
            # Report original playlist order so the dashboard matches the song list
            # even while shuffle plays a different order.
            source = self._original_playlist or self.current_playlist
            original_index = None
            track_id = self.current_track_id or (
                self.current_track.get("id") if self.current_track else None
            )
            if track_id is not None and source:
                for i, track in enumerate(source):
                    if str(track.get("id")) == str(track_id):
                        original_index = i
                        break
            track_position = {
                "index": original_index if original_index is not None else self.current_index,
                "total": len(source) if source else len(self.current_playlist),
            }
        return {
            "is_playing": is_playing,
            "state": self._player_state(state, is_playing),
            "loading_track": self._track_summary(self._starting_track),
            "volume": self.volume,
            "current_track_id": self.current_track_id,
            "current_playlist_id": self.current_playlist_id,
            "current_track": self.current_track,
            "track_position": track_position,
            "playback_position": position_sec,
            "playback_length": length_sec,
            "ad_playing": self._ad_playing,
            "ad_campaign_id": self._ad_campaign_id if self._ad_playing else None,
            "ad_campaign_name": self._ad_campaign_name if self._ad_playing else None,
        }

    def _player_state(self, vlc_state: Any, is_playing: bool) -> str:
        """One word for what a listener hears: loading, playing, paused, ad or stopped."""
        if self._starting_track is not None:
            return "loading"
        # The music is silent under these (between songs, or faded out and stopped);
        # under a ducked ad it keeps playing, quieter.
        if self._ad_playing and self._ad_overlay_mode != "duck":
            return "ad"
        if is_playing:
            return "playing"
        if vlc and vlc_state == vlc.State.Paused:
            return "paused"
        return "stopped"

    @staticmethod
    def _track_summary(track: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        if not track:
            return None
        return {key: track.get(key) for key in ("id", "title", "artist", "thumbnail_url", "source_id") if key in track}

    async def _load_playlist(self, playlist_id: int) -> bool:
        """Fetch and switch to a playlist. On failure nothing changes (returns False)."""
        playlist_data = await self._fetch_playlist(playlist_id)
        if not playlist_data or not playlist_data.get("items"):
            logger.error("Failed to load playlist %s", playlist_id)
            return False

        items = playlist_data.get("items", [])
        self._original_playlist = list(items)
        self.current_playlist_id = playlist_id
        if self._shuffle_enabled() and items:
            self._reshuffle_playlist()
            self.current_index = 0
        else:
            self.current_playlist = items
            self.current_index = 0
        logger.info("Loaded playlist %s (%d items)", playlist_id, len(items))
        return True

    async def reload_playlist(self, playlist_id: Optional[int] = None) -> bool:
        """Re-fetch the loaded playlist without interrupting what is playing.

        A refresh on the server can delete tracks, and the agent otherwise keeps
        serving the list it fetched when playback started: every deleted track is
        then a failed resolve and several seconds of silence. play() cannot be
        reused for this because it deliberately skips loading when the playlist is
        already loaded, and it would restart the track from zero.
        """
        target = int(playlist_id or self.current_playlist_id or 0)
        if not target:
            logger.warning("Playlist reload requested with no playlist loaded")
            return False

        data = await self._fetch_playlist(target)
        items = (data or {}).get("items") or []
        if not items:
            # Keeping a stale list beats dropping playback over a failed request
            # or an empty response, so this deliberately does not clear anything.
            logger.warning(
                "Playlist %s reload returned nothing usable — keeping the loaded list",
                target,
            )
            return False

        # The swap itself is held against the play lock: a track start that is
        # mid-flight picks its next track from the cursor, and must not see the
        # list and the cursor from two different versions of the playlist.
        async with self._play_lock:
            playing_id = self.current_track_id
            before = len(self.current_playlist)
            self._original_playlist = list(items)
            self.current_playlist_id = target
            if self._shuffle_enabled():
                self._reshuffle_playlist(keep_track_id=playing_id)
            else:
                self.current_playlist = items
            self._last_reload_at = time.monotonic()
            self._resolve_failures_since_reload = 0

            index = next(
                (i for i, item in enumerate(self.current_playlist) if str(item.get("id")) == str(playing_id)),
                None,
            )
            if index is not None:
                self.current_index = index
            else:
                # The track playing right now is gone upstream. It keeps playing
                # from VLC's own buffer; only the cursor needs to land somewhere
                # sane so the following track is picked from the new list.
                self.current_index = min(max(self.current_index, 0), len(self.current_playlist) - 1)

            logger.info(
                "Playlist %s reloaded: %d -> %d item(s); current track %s %s",
                target,
                before,
                len(items),
                playing_id,
                "kept in place" if index is not None else "no longer in the playlist",
            )

            # Anything prefetched now refers to the old ordering.
            if self._prefetch_task and not self._prefetch_task.done():
                self._prefetch_task.cancel()
            if self._expect_playing:
                self._schedule_prefetch_next()
        return True

    async def _fetch_playlist(self, playlist_id: int) -> Optional[Dict[str, Any]]:
        url = f"{self.api_url}/api/v1/playlists/{playlist_id}"
        headers = {"X-Device-Token": self.device_token}
        # A busy server or a slow line used to cost the whole switch; one retry
        # with a longer timeout rides out a blip.
        for attempt in (1, 2):
            try:
                async with httpx.AsyncClient(timeout=10.0) as client:
                    response = await client.get(url, headers=headers)
                    response.raise_for_status()
                    return response.json()
            except httpx.HTTPError as exc:
                logger.error("Playlist fetch failed (attempt %s): %s", attempt, exc)
                if attempt == 1:
                    await asyncio.sleep(1.0)
        return None

    def _set_index_for_track(self, track_id: Any) -> None:
        for idx, track in enumerate(self.current_playlist):
            item_id = track.get("id")
            if str(item_id) == str(track_id):
                self.current_index = idx
                return
        logger.warning("Track %s not found in playlist", track_id)

    async def _play_current_track(self, *, _skip_depth: int = 0, epoch: Optional[int] = None) -> None:
        """Serialised entry point for starting a track.

        Auto-advance runs from the VLC end-of-track event while dashboard commands
        run on the command worker, so two callers can reach this concurrently. Two
        overlapping set_media()/play() calls on one media player leave VLC wedged,
        so the whole start sequence is guarded by a lock.

        ``epoch``: the intent the caller acted on. A start that waited for the lock
        while the user stopped, paused or picked something else is dropped.
        """
        async with self._play_lock:
            if epoch is not None and epoch != self._intent:
                logger.info("Track start dropped — a newer command took over")
                return
            try:
                await self._play_current_track_locked(_skip_depth=_skip_depth)
            finally:
                # Playing, failed or dropped: no longer loading either way.
                self._starting_track = None
                self._notify_state()

    async def _play_current_track_locked(
        self,
        *,
        _skip_depth: int = 0,
        _fresh_retry: bool = False,
        _youtube_hold: bool = False,
        media_url_override: Optional[str] = None,
        _no_cue: bool = False,
    ) -> None:
        if not self.current_playlist or not self.player:
            return
        epoch = self._intent
        if _skip_depth >= min(len(self.current_playlist), 12) and self._only_live_streams():
            self._schedule_live_reconnect(epoch, "is not answering")
            return
        if _skip_depth >= min(len(self.current_playlist), 12):
            logger.error(
                "Too many unplayable tracks in a row (%s); stopping auto-advance",
                _skip_depth,
            )
            self._expect_playing = False
            self._persist_playback_state()
            return

        track = self.current_playlist[self.current_index]
        if self._starting_track is not track:
            self._starting_track = track
            self._notify_state()
        if self._preloaded:
            if (
                self._preloaded["key"] == self._cache_key(track)
                and not (_fresh_retry or _youtube_hold or media_url_override)
            ):
                if await self._start_preloaded(track, epoch):
                    return
                # It would not run: most likely the link went stale, resolve afresh.
                self._invalidate_cached_url(track)
                _fresh_retry = True
            else:
                await self._discard_preload()
        elif self._preload_task and not self._preload_task.done():
            # Still opening for the song that just ended; this start goes cold.
            await self._discard_preload()
        used_cached_url = False
        media_url = None
        blocked = False
        if media_url_override:
            media_url = media_url_override
            used_cached_url = True
        else:
            cached = None if _fresh_retry else self._get_cached_url(track)
            used_cached_url = cached is not None
            if cached:
                logger.info("Using prefetched URL for track %s", track.get("id"))
                media_url = cached
            else:
                try:
                    media_url = await self._get_media_url(track, use_cache=False)
                except YoutubeResolveBlocked:
                    media_url = None
                    blocked = True
                if media_url:
                    self._put_cached_url(track, media_url)
                elif not blocked:
                    self._mark_resolve_failed(track)

        # Resolving can take a minute. A stop/pause/new play that arrived meanwhile
        # wins: starting this track now would undo it.
        if epoch != self._intent:
            logger.info("Start of track %s dropped — a newer command arrived while resolving", track.get("id"))
            return

        if not media_url:
            youtube_track = track.get("source") == "youtube"
            if blocked or (youtube_track and self._youtube_bot_blocked()):
                # Skipping the playlist would fire a yt-dlp process per track and
                # deepen the bot flag. Stopping auto-advance is worse: the branch
                # stays silent until somebody presses play. Keep audio going.
                if _youtube_hold:
                    logger.warning(
                        "YouTube bot-check — track %s still blocked; waiting to resolve again",
                        track.get("id"),
                    )
                    self._expect_playing = True
                    self._schedule_youtube_resume()
                    return
                await self._continue_through_youtube_block()
                return
            logger.warning("No playable URL, skipping track %s", track.get("id"))
            self.current_index = (self.current_index + 1) % len(self.current_playlist)
            await self._play_current_track_locked(_skip_depth=_skip_depth + 1)
            return

        if _no_cue:
            self._applied_stop.pop(self._cache_key(track), None)
            self._cued_media.discard(self._cache_key(track))
        media = self._new_music_media(media_url, track=None if _no_cue else track)

        # Mute while VLC fills the network buffer, so a rough start is inaudible.
        self._warming_up = True
        try:
            self.player.audio_set_volume(0)
        except Exception:
            pass

        # Claim the track *before* awaiting the warmup: until these are set, a
        # concurrent play() for the same track sees a stale current_track_id and
        # cannot recognise it as a duplicate.
        self.current_track_id = track.get("id")
        self.current_track = track
        self._expect_playing = True
        self._persist_playback_state()
        self._stall_since = None
        self._play_started_at = time.monotonic()
        self._last_known_position_s = 0.0
        self._progress_position_ms = -1
        self._progress_changed_at = time.monotonic()
        self._seeked_at = 0.0

        # libvlc refuses to restart a player that has reached a terminal state:
        # set_media() + play() leave it sitting in Ended and nothing ever starts. Every
        # natural end-of-track transition hit this, which is why playback died a few
        # songs in and only came back ~10s later when the stall watchdog issued its own
        # stop(). Resetting here is what makes an unassisted transition work.
        await self._reset_player_for_new_media()
        if epoch != self._intent:
            self._warming_up = False
            logger.info("Start of track %s dropped — a newer command arrived", track.get("id"))
            return

        self.player.set_media(media)
        # libvlc keeps its own reference once the media is attached to the player;
        # dropping ours here avoids leaking one media object per track.
        try:
            media.release()
        except Exception:
            pass
        self.player.play()
        # stop() rebuilt the ALSA output; mute the new one too so warmup stays silent.
        try:
            self.player.audio_set_volume(0)
        except Exception:
            pass

        try:
            warmed = await self._wait_for_playback_buffer(timeout_s=8.0)
        finally:
            self._warming_up = False
        # The level the dashboard shows now; one captured before the warmup
        # reverted a volume change made during it.
        if not self._ad_playing:
            await self._unmute_after_warmup(int(self.volume))

        # A prefetched YouTube URL can be rejected by the time it is used (the CDN
        # link is only good for a while), and VLC then goes straight to Ended/Error
        # within a fraction of a second. Without handling that here the track is
        # silently skipped and the branch stays quiet until the watchdog notices.
        # _expect_playing guards against a stop/pause that landed during warmup: that
        # leaves VLC in the same state as a failure but must not advance the playlist.
        if self._expect_playing and epoch == self._intent and self._failed_to_start():
            if _youtube_hold:
                logger.warning(
                    "Track %s could not be replayed during YouTube bot-check — waiting to resolve again",
                    track.get("id"),
                )
                if str(track.get("id")) == str(self._youtube_hold_track_id):
                    self._youtube_hold_url = None
                    self._youtube_hold_track_id = None
                self._expect_playing = True
                self._schedule_youtube_resume()
                return
            if used_cached_url and not _fresh_retry:
                logger.warning(
                    "Track %s would not open with the prefetched URL — re-resolving",
                    track.get("id"),
                )
                self._invalidate_cached_url(track)
                await self._play_current_track_locked(
                    _skip_depth=_skip_depth, _fresh_retry=True
                )
                return
            if not _no_cue and self._cache_key(track) in self._cued_media:
                # A cue that breaks the start (a seek the stream refuses, a bad value)
                # would skip the song on every player: try the same URL once without it.
                logger.warning("Track %s would not start with its silence cues — trying once without them", track.get("id"))
                await self._play_current_track_locked(
                    _skip_depth=_skip_depth, _fresh_retry=True, media_url_override=media_url, _no_cue=True
                )
                return
            try:
                vlc_state = self.player.get_state() if self.player else None
            except Exception:
                vlc_state = None
            if str(track.get("source") or "").lower() == "stream" and self._only_live_streams():
                # Radio only: the station is down or refusing for now; skipping to
                # "the next song" would just give up. Try again shortly.
                logger.error(
                    "Radio stream %s did not start (vlc state=%s)", track.get("id"), vlc_state
                )
                self._schedule_live_reconnect(epoch, "is not answering")
                return
            logger.error(
                "Track %s failed to start even with a fresh URL (vlc state=%s) — skipping",
                track.get("id"),
                vlc_state,
            )
            self._mark_resolve_failed(track)
            self.current_index = (self.current_index + 1) % len(self.current_playlist)
            await self._play_current_track_locked(_skip_depth=_skip_depth + 1)
            return

        self._play_started_at = time.monotonic()
        self._progress_changed_at = time.monotonic()
        if _no_cue and track.get("source_id"):
            self._drop_bad_cue(track)
        if track.get("source") == "youtube" and media_url:
            self._youtube_hold_url = media_url
            self._youtube_hold_track_id = track.get("id")
            self._youtube_hold_saved_at = time.monotonic()
        if warmed:
            logger.info("Playing track %s (buffer ready)", self.current_track_id)
        else:
            logger.warning(
                "Playing track %s (buffer warmup slow — may stutter briefly)",
                self.current_track_id,
            )
        # Resolve the *next* track in the background so song transitions are near-instant.
        self._schedule_prefetch_next()
        self._schedule_preload()
        # A song that started cold without a cue (the first after a start, a fallback
        # during a bot-check) is measured now: it plays trimmed from next time on, on
        # every player (measured: an unmeasured song left a 4.7s hole at its end).
        if media_url:
            self._schedule_cue_analysis(track, media_url)

    def _cue_for(self, track: Optional[Dict[str, Any]]) -> Optional[tuple]:
        """(start_s, end_s or None, fade_s) where the song's music is, when it was measured."""
        if not self._silence_trim or not track or track.get("source") != "youtube":
            return None
        if track.get("source_id") in self._bad_cues or self.cues.is_bad(track.get("source_id")):
            return None
        server = None
        if track.get("play_start_s") is not None:
            server = self._sane_cue(track, track.get("play_start_s"), track.get("play_end_s"), track.get("play_fade_s"))
            if server and self._server_cue_current(track):
                return server
        local = self.cues.get(track.get("source_id"))
        if local:
            sane = self._sane_cue(track, local.get("s"), local.get("e"), local.get("f"))
            if sane:
                return sane
        # An older analyzer's cue still beats none until the song is measured again.
        return server

    # The most a cue may cut. Measured cuts so far: up to 3s at the start, 7.9s at the
    # end; the analyzer looks at 20s / 30s. Anything beyond is more likely a bad value
    # (from the server or a store) than silence, so the song plays untrimmed.
    MAX_CUE_LEAD_S = 12.0
    MAX_CUE_TAIL_S = 15.0

    def _sane_cue(self, track: Dict[str, Any], start: Any, end: Any, fade: Any) -> Optional[tuple]:
        """(start_s, end_s, fade_s) when the values make sense for this song, else None."""
        try:
            start_s = float(start or 0.0)
            end_s = None if end in (None, "") else float(end)
            fade_s = float(fade or 0.0)
        except (TypeError, ValueError):
            return None
        if not all(math.isfinite(v) for v in (start_s, fade_s) + (() if end_s is None else (end_s,))):
            return None
        if not (0.0 <= start_s <= self.MAX_CUE_LEAD_S) or not (0.0 <= fade_s <= 5.0):
            return None
        if end_s is not None:
            if end_s - start_s < 30.0:
                return None
            try:
                duration = float(track.get("duration") or 0.0)
            except (TypeError, ValueError):
                duration = 0.0
            # YouTube rounds durations to whole seconds; a cue may be up to 1s past it.
            if duration > 0 and not (duration - self.MAX_CUE_TAIL_S - 1.0 <= end_s <= duration + 1.5):
                return None
        return start_s, end_s, fade_s

    @staticmethod
    def _server_cue_current(track: Dict[str, Any]) -> bool:
        # Servers before play_cue_version only had version-1 cues.
        return track.get("play_start_s") is not None and int(track.get("play_cue_version") or 1) >= track_cues.VERSION

    def _cue_current(self, track: Dict[str, Any]) -> bool:
        """Measured by this analyzer version (here or by another player): no new analysis needed."""
        return self._server_cue_current(track) or self.cues.get(track.get("source_id")) is not None

    def _effective_length_ms(self, length_ms: int) -> int:
        """Where the current song ends when its silent tail is cut (:stop-time)."""
        track = self.current_track
        applied = self._applied_stop.get(self._cache_key(track)) if track else None
        if applied and length_ms and length_ms > 0:
            return min(length_ms, int(applied[0] * 1000))
        return length_ms

    def _new_music_media(self, url: str, *, start_paused: bool = False, track: Optional[Dict[str, Any]] = None) -> Any:
        media = self.instance.media_new(url)
        # Media-level options stick more reliably than instance flags for HTTP/DASH.
        options = [":network-caching=5000", ":file-caching=3000", ":http-reconnect", ":no-video"]
        if start_paused:
            # Opens the stream and fills the buffer, then waits on the first sample.
            options.append(":start-paused")
        cue = self._cue_for(track)
        key = self._cache_key(track) if track else None
        if key:
            self._applied_stop.pop(key, None)
            self._cued_media.discard(key)
        if cue and key:
            self._cued_media.add(key)
        if cue:
            # Skip the silent edges. stop-time ends the song (EndReached) there,
            # so the switch to the next song happens where the music stops.
            start_s, end_s, fade_s = cue
            if start_s and start_s > 0.05:
                options.append(f":start-time={float(start_s):.2f}")
            if end_s:
                options.append(f":stop-time={float(end_s):.2f}")
                if key:
                    self._applied_stop[key] = (float(end_s), float(fade_s or 0.0))
        for opt in options:
            try:
                media.add_option(opt)
            except Exception:
                pass
        return media

    def _schedule_tail_fade(self) -> None:
        """Fade the current song out into its cut end, if its media has one."""
        if self._tail_fade_task and not self._tail_fade_task.done():
            self._tail_fade_task.cancel()
        # Off unless TAIL_FADE=1: any libvlc volume change at a song's end broke the
        # next song's start in 3 of 9 test switches on the VM (dropouts), 0 of 9 without.
        if os.environ.get("TAIL_FADE", "0").strip().lower() not in ("1", "true", "yes"):
            return
        # The fade is timed for VLC's buffer through the PulseAudio/PipeWire plug-in.
        if os.environ.get("ALSA_AUDIO_DEVICE", "default").strip() not in ("", "default"):
            return
        track = self.current_track
        applied = self._applied_stop.get(self._cache_key(track)) if track else None
        if not applied or applied[1] < 0.2:
            return
        try:
            self._tail_fade_task = asyncio.get_running_loop().create_task(
                self._fade_out_tail(self.current_track_id, applied[0], applied[1])
            )
        except RuntimeError:
            return

    async def _fade_out_tail(self, track_id: Any, end_s: float, fade_s: float) -> None:
        """Fade this song out over the last fade_s before its stop-time.

        libvlc applies a volume to the audio it is preparing, which reaches the
        speaker TAIL_FADE_LATENCY_S later (measured on the VM: 1.8s, VLC's ALSA
        buffer through the PulseAudio/PipeWire plug-in). So the fade runs that much
        ahead of the position, and the level goes back once every sample up to the
        cut is prepared. Left down, the player's next song started silent for those
        1.8s (measured: a 2.7s gap at every switch). Only on the "default" ALSA
        device: a direct hardware device has a shorter buffer, and the restore
        would replay the last notes loud. Paused, seeked or an ad: restored at once.
        """
        end_ms, fade_ms = end_s * 1000.0, fade_s * 1000.0
        lat_ms = self.TAIL_FADE_LATENCY_S * 1000.0
        player = None
        start_vol = None
        try:
            while True:  # wait for the fade point
                if self.current_track_id != track_id:
                    return
                player = self.player
                try:
                    pos = int(player.get_time()) if player else -1
                except Exception:
                    pos = -1
                if pos >= 0 and self._expect_playing and not self._ad_playing:
                    remaining = end_ms - pos
                    if remaining <= fade_ms + lat_ms:
                        break
                    await asyncio.sleep(min(1.0, max(0.05, (remaining - fade_ms - lat_ms) / 1000.0 - 0.05)))
                else:
                    await asyncio.sleep(0.5)
            start_vol = player.audio_get_volume()
            if not start_vol or start_vol <= 0:
                return
            pos_ref, t_ref = float(player.get_time()), time.monotonic()
            logger.info(
                "Fading out track %s over %.1fs into its cut end (%.1fs ahead for the output latency)",
                track_id, fade_s, self.TAIL_FADE_LATENCY_S,
            )
            while True:
                if self.current_track_id != track_id or player is not self.player:
                    return  # switched already
                if self._ad_playing or not self._expect_playing:
                    break  # an ad takes over the volume / paused: restore below
                pos = pos_ref + (time.monotonic() - t_ref) * 1000.0
                try:
                    real = float(player.get_time())
                except Exception:
                    real = pos
                if real >= 0 and abs(real - pos) > 1500:
                    break  # a seek
                # How far the audio being prepared right now is from the cut. Once it is
                # all prepared the level goes back (below), while this output still runs:
                # put back at the switch instead, the next song on this player played
                # broken in 2 of 6 switches on the VM.
                prepared_left = end_ms - pos - lat_ms
                if prepared_left <= 0:
                    break
                frac = max(0.0, min(1.0, prepared_left / fade_ms))
                # An S-curve: starts gently, ends at silence.
                gain = 0.5 - 0.5 * math.cos(math.pi * frac)
                player.audio_set_volume(max(0, min(100, int(round(start_vol * gain)))))
                await asyncio.sleep(0.05)
            if player is self.player and not self._ad_playing:
                self._apply_intended_volume()
        except asyncio.CancelledError:
            if player is not None and player is self.player and start_vol and not self._ad_playing:
                self._apply_intended_volume()
            raise
        except Exception as exc:
            logger.debug("Tail fade stopped: %s", exc)
            # Never leave the song (or this player's next one) down after an error.
            try:
                if player is not None and player is self.player and start_vol and not self._ad_playing:
                    self._apply_intended_volume()
            except Exception:
                pass

    def _schedule_preload(self) -> None:
        self._schedule_tail_fade()
        if not self._gapless or not self._standby_player:
            return
        if self._preload_task and not self._preload_task.done():
            self._preload_task.cancel()
        try:
            self._preload_task = asyncio.get_running_loop().create_task(self._preload_next_track())
        except RuntimeError:
            return

    async def _preload_next_track(self) -> None:
        """Near the end of this song, open the next one paused in the standby player."""
        # Tied to the song, not to the intent: a pause and resume keep it waiting,
        # a switch to another song ends it (stop cancels it).
        track_id = self.current_track_id
        try:
            while True:
                await asyncio.sleep(1.0)
                if self.current_track_id != track_id:
                    return
                # Under a ducked ad the song keeps playing (quietly) and may end
                # there; the standby opens no output, so preparing is still fine.
                ad_blocks = self._ad_playing and self._ad_overlay_mode != "duck"
                if ad_blocks or not self.player or not self._expect_playing:
                    continue
                try:
                    length_ms = self.player.get_length()
                    pos_ms = self.player.get_time()
                except Exception:
                    return
                if not length_ms or length_ms <= 0 or pos_ms < 0:
                    continue
                # A trimmed song ends at its stop-time, not at the stream's end.
                length_ms = self._effective_length_ms(length_ms)
                if length_ms - pos_ms > self.PRELOAD_LEAD_S * 1000:
                    continue
                nxt_track = self._next_track()
                if nxt_track is None:
                    return
                if self._preloaded and self._preloaded["key"] == self._cache_key(nxt_track):
                    return  # a re-plan that didn't change the next song
                url = self._get_cached_url(nxt_track)
                if not url:
                    # The prefetch may still land before the song ends.
                    if length_ms - pos_ms < 3000:
                        return
                    continue
                await self._preload_standby(nxt_track, url, track_id)
                return
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            logger.warning("Preload failed: %s", exc)

    async def _preload_standby(self, track: Dict[str, Any], url: str, playing_id: Any) -> None:
        """Open `track` paused in the standby player, while `playing_id` still plays."""
        standby = self._standby_player
        if not standby or not vlc:
            return
        await self._discard_preload(keep_task=True)
        media = self._new_music_media(url, start_paused=True, track=track)
        standby.set_media(media)
        try:
            media.release()
        except Exception:
            pass
        standby.audio_set_volume(0)
        standby.play()
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            await asyncio.sleep(0.1)
            if self.current_track_id != playing_id or standby is self.player:
                break
            try:
                if standby.get_state() == vlc.State.Paused:
                    self._preloaded = {"key": self._cache_key(track), "player": standby}
                    logger.info("Preloaded next track %s (paused, ready)", track.get("id"))
                    return
                if standby.get_state() in (vlc.State.Error, vlc.State.Ended):
                    break
            except Exception:
                break
        logger.info("Preload of track %s did not get ready; the switch will start it cold", track.get("id"))
        await self._discard_preload(keep_task=True)

    async def _discard_preload(self, *, keep_task: bool = False) -> None:
        """Drop the song waiting in the standby player (stops its stream)."""
        self._preloaded = None
        if not keep_task and self._preload_task and not self._preload_task.done():
            if self._preload_task is not asyncio.current_task():
                self._preload_task.cancel()
        standby = self._standby_player
        if standby is not None and standby is not self.player:
            await self._reset_player_for_new_media(standby)

    async def _start_preloaded(self, track: Dict[str, Any], epoch: int) -> bool:
        """Switch to the song waiting paused in the standby player. False: not usable."""
        new = self._preloaded["player"]
        self._preloaded = None
        old = self.player
        try:
            if new is None or new.get_state() != vlc.State.Paused:
                if new is not None:
                    new.stop()
                return False
        except Exception:
            return False

        self.current_track_id = track.get("id")
        self.current_track = track
        self._expect_playing = True
        self._persist_playback_state()
        self._stall_since = None
        self._play_started_at = time.monotonic()
        self._last_known_position_s = 0.0
        self._progress_position_ms = -1
        self._progress_changed_at = time.monotonic()
        self._seeked_at = 0.0

        switch_at = time.monotonic()
        # The old player plays the song after next: it must not keep a faded level
        # (it would start that song silent). The fade puts it back itself; this is the
        # safety net for a fade cut short, so only when it really is still down.
        if not self._ad_playing:
            try:
                target_vol = max(0, min(100, int(self.volume)))
                if old.audio_get_volume() != target_vol:
                    old.audio_set_volume(target_vol)
            except Exception:
                pass
        # The old song first: its output must be gone before the new one opens.
        try:
            old.stop()
        except Exception:
            pass
        self.player, self._standby_player = new, old
        target = int(self.volume)
        if self._ad_playing:
            new.audio_set_volume(0)  # the ad's end restores the music level
        else:
            self._apply_intended_volume(target)
        new.set_pause(0)

        start_ms = int(new.get_time() or 0)
        running = False
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            await asyncio.sleep(0.02)
            try:
                if new.get_state() == vlc.State.Playing and int(new.get_time() or 0) > start_ms + 100:
                    running = True
                    break
                if new.get_state() in (vlc.State.Error, vlc.State.Ended):
                    break
            except Exception:
                break
        if running:
            # Un-paused, a :start-paused input often keeps a stale clock: the
            # audio output then drops every buffer as "too late" and the song
            # plays as silence (seen on the test VM in half the switches). A seek
            # to where it is flushes the buffers and restarts the clock; measured
            # 6 of 6 switches clean, audible after 0.1-0.9s.
            try:
                new.set_time(int(new.get_time() or 0))
            except Exception:
                pass
            resync_ms = int(new.get_time() or 0)
            running = False
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                await asyncio.sleep(0.02)
                try:
                    if new.get_state() == vlc.State.Playing and int(new.get_time() or 0) > resync_ms + 100:
                        running = True
                        break
                    if new.get_state() in (vlc.State.Error, vlc.State.Ended):
                        break
                except Exception:
                    break
        if not running:
            logger.warning("Preloaded track %s would not run — starting it fresh", track.get("id"))
            try:
                new.stop()
            except Exception:
                pass
            return False
        if not self._ad_playing:
            # Same check as after a warmup: the output may drop the first set.
            await self._unmute_after_warmup(int(self.volume))

        self._play_started_at = time.monotonic()
        self._progress_changed_at = time.monotonic()
        url = self._get_cached_url(track)
        if track.get("source") == "youtube" and url:
            self._youtube_hold_url = url
            self._youtube_hold_track_id = track.get("id")
            self._youtube_hold_saved_at = time.monotonic()
        logger.info(
            "Playing track %s (preloaded, switch %.0f ms)",
            self.current_track_id,
            (time.monotonic() - switch_at) * 1000,
        )
        if epoch == self._intent:
            self._schedule_prefetch_next()
            self._schedule_preload()
        return True

    async def _reset_player_for_new_media(self, player: Any = None) -> None:
        """Return a media player to a state from which play() is honoured.

        stop() is asynchronous, so we also wait for libvlc to actually tear the old
        input down; starting new media while the previous one is still closing lets the
        tail of that teardown cancel the fresh playback.
        """
        player = player or self.player
        if not player or not vlc:
            return
        try:
            if player.get_state() == vlc.State.NothingSpecial:
                return
            player.stop()
        except Exception:
            return
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            await asyncio.sleep(0.05)
            try:
                if player.get_state() in (vlc.State.NothingSpecial, vlc.State.Stopped):
                    return
            except Exception:
                return

    def _failed_to_start(self) -> bool:
        """True when VLC gave up on the media instead of starting playback."""
        if not self.player or not vlc:
            return False
        try:
            state = self.player.get_state()
        except Exception:
            return False
        return state in (vlc.State.Error, vlc.State.Ended, vlc.State.Stopped)

    async def _wait_for_playback_buffer(self, timeout_s: float = 12.0) -> bool:
        """Wait until VLC leaves Buffering and stays in Playing long enough to fill cache."""
        if not self.player or not vlc:
            await asyncio.sleep(0.5)
            return False
        started_at = time.monotonic()
        deadline = started_at + timeout_s
        stable_since: Optional[float] = None
        saw_playing = False
        saw_active = False
        while time.monotonic() < deadline:
            try:
                state = self.player.get_state()
            except Exception:
                await asyncio.sleep(0.2)
                continue
            if state in (vlc.State.Error, vlc.State.Ended, vlc.State.Stopped):
                # play() is asynchronous, so until this media is seen opening the state
                # still describes the previous one. Treating that as failure aborted the
                # warmup after ~150ms and reported a bogus timeout.
                if saw_active or time.monotonic() - started_at >= 2.0:
                    return False
                await asyncio.sleep(0.05)
                continue
            if state in (vlc.State.Opening, vlc.State.Buffering):
                saw_active = True
                stable_since = None
            elif state == vlc.State.Playing:
                saw_active = True
                saw_playing = True
                # Prefer a bit of decoded audio in the pipe (pos>0) + stable Playing.
                try:
                    pos_ms = int(self.player.get_time() or 0)
                except Exception:
                    pos_ms = 0
                if pos_ms >= 400:
                    if stable_since is None:
                        stable_since = time.monotonic()
                    elif time.monotonic() - stable_since >= 1.2:
                        return True
                else:
                    stable_since = None
            await asyncio.sleep(0.15)
        return saw_playing

    def _cache_key(self, track: Dict[str, Any]) -> str:
        return str(track.get("id") or track.get("source_id") or track.get("source_url") or "")

    def _get_cached_url(self, track: Dict[str, Any]) -> Optional[str]:
        key = self._cache_key(track)
        if not key:
            return None
        entry = self._url_cache.get(key)
        if not entry:
            return None
        url, expires_at = entry
        if time.monotonic() >= expires_at:
            self._url_cache.pop(key, None)
            return None
        return url

    def _put_cached_url(self, track: Dict[str, Any], url: str) -> None:
        key = self._cache_key(track)
        if key and url:
            self._url_cache[key] = (url, time.monotonic() + self._url_cache_ttl_s)
            self._failed_urls.pop(key, None)

    def _invalidate_cached_url(self, track: Dict[str, Any]) -> None:
        key = self._cache_key(track)
        if key:
            self._url_cache.pop(key, None)

    def _mark_resolve_failed(self, track: Dict[str, Any]) -> None:
        """Back off on tracks whose URL cannot be resolved.

        Without this, a permanently unavailable video (deleted, region-locked) makes
        ensure_next_prefetched() spawn a fresh yt-dlp process on every watchdog tick.
        Each spawn is a whole Python interpreter, which is heavy enough on a Pi to
        disturb the audio output of the track currently playing.
        """
        key = self._cache_key(track)
        if not key:
            return
        failures = self._failed_urls.get(key, (0, 0.0))[0] + 1
        backoff = min(self.RESOLVE_BACKOFF_BASE_S * (2 ** (failures - 1)), self.RESOLVE_BACKOFF_MAX_S)
        self._failed_urls[key] = (failures, time.monotonic() + backoff)
        logger.warning(
            "Track %s failed to resolve (attempt %s) — not retrying for %.0fs",
            track.get("id"),
            failures,
            backoff,
        )
        self._resolve_failures_since_reload += 1
        self._maybe_reload_after_failures()

    def _maybe_reload_after_failures(self) -> None:
        """Re-fetch the playlist once several tracks in a row cannot be resolved.

        The server sends a reload command when a refresh removes tracks, but that
        command can be missed while a device is offline. Repeated resolve failures
        are the symptom of exactly that, so the agent recovers on its own instead
        of paying a silence for every removed track until the next restart.
        """
        if self._resolve_failures_since_reload < self.RELOAD_AFTER_FAILURES:
            return
        if time.monotonic() - self._last_reload_at < self.RELOAD_COOLDOWN_S:
            return
        if not self.current_playlist_id:
            return
        loop = self._event_loop or asyncio.get_event_loop()
        # Fire and forget: this runs inside the play path, which must not wait on
        # an HTTP round trip before it moves on to the next track.
        self._last_reload_at = time.monotonic()
        self._resolve_failures_since_reload = 0
        logger.info(
            "%s tracks failed to resolve — re-fetching playlist %s in the background",
            self.RELOAD_AFTER_FAILURES,
            self.current_playlist_id,
        )
        loop.create_task(self.reload_playlist())

    def _resolve_backoff_active(self, track: Dict[str, Any]) -> bool:
        key = self._cache_key(track)
        if not key:
            return False
        entry = self._failed_urls.get(key)
        if not entry:
            return False
        if time.monotonic() >= entry[1]:
            return False
        return True

    def _next_track_index(self) -> Optional[int]:
        if not self.current_playlist:
            return None
        loop = self._loop_mode()
        if loop == "repeat_one":
            return self.current_index
        if loop == "play_once":
            nxt = self.current_index + 1
            if nxt >= len(self.current_playlist):
                return None
            return nxt
        if loop == "single":
            return None
        # repeat_all (shuffle only affects order)
        return (self.current_index + 1) % len(self.current_playlist)

    def _schedule_prefetch_next(self) -> None:
        self._schedule_server_prefetch()
        if self._prefetch_task and not self._prefetch_task.done():
            self._prefetch_task.cancel()
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._prefetch_task = loop.create_task(self._prefetch_next_track())

    async def _wait_until_prefetch_point(self) -> None:
        """Delay prefetching until the current track is most of the way through.

        Resolving right after a track starts produced URLs that were ~5 minutes old
        by the time they were used, and YouTube had already invalidated them. Waiting
        keeps the link fresh while still resolving well before the track ends.
        """
        deadline = time.monotonic() + self.PREFETCH_MAX_WAIT_S
        while time.monotonic() < deadline:
            if not self._expect_playing or self._ad_playing:
                return
            try:
                length_ms = self.player.get_length() if self.player else 0
                pos_ms = self.player.get_time() if self.player else 0
            except Exception:
                return
            # Unknown length (live/odd streams): fall back to the timeout.
            if length_ms and length_ms > 0 and pos_ms >= length_ms * self.PREFETCH_AT_FRACTION:
                return
            await asyncio.sleep(2.0)

    async def _prefetch_next_track(self) -> None:
        try:
            # Let the current track finish its buffer warmup before competing for CPU.
            await asyncio.sleep(5.0)
            await self._wait_until_prefetch_point()
            # The wait also ends on stop/pause; resolving then is wasted CPU.
            if not self.current_playlist or self._ad_playing or not self._expect_playing:
                return
            track = self._next_track()
            if track is None:
                return
            cached = self._get_cached_url(track)
            if cached:
                logger.info("Next track %s already prefetched", track.get("id"))
                self._schedule_cue_analysis(track, cached)
                return
            if self._youtube_bot_blocked():
                self._schedule_youtube_resume()
                return
            if self._resolve_backoff_active(track):
                return
            logger.info("Prefetching next track %s", track.get("id"))
            try:
                url = await self._get_media_url(track, use_cache=False)
            except YoutubeResolveBlocked:
                logger.warning(
                    "Prefetch deferred — YouTube bot-check; current track keeps playing"
                )
                self._schedule_youtube_resume()
                return
            if url:
                self._put_cached_url(track, url)
                logger.info("Prefetched next track %s", track.get("id"))
                self._schedule_cue_analysis(track, url)
            else:
                self._mark_resolve_failed(track)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Prefetch failed: %s", exc)

    def _drop_bad_cue(self, track: Dict[str, Any]) -> None:
        """The song played only without its cue: play it untrimmed, here and everywhere."""
        source_id = track["source_id"]
        self._bad_cues.add(source_id)
        track["play_start_s"], track["play_end_s"], track["play_fade_s"] = 0.0, None, 0.0
        duration = track.get("duration")
        self.cues.mark_bad(source_id, float(duration) if duration else None)
        logger.warning("Silence cues for track %s kept it from starting: dropped (it plays untrimmed)", track.get("id"))
        if duration:
            # The server keeps a cue per video for every player: replace it with "nothing to cut".
            asyncio.get_running_loop().create_task(self._report_cue(source_id, float(duration), 0.0, None, 0.0))

    async def _report_cue(self, source_id: str, duration_s: float, start_s: float, end_s: Optional[float], fade_s: float) -> None:
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                response = await client.post(
                    f"{self.api_url}/api/v1/devices/track-cues",
                    headers={"X-Device-Token": self.device_token},
                    json={"source_id": source_id, "duration_s": duration_s, "start_s": start_s, "end_s": end_s,
                          "fade_s": fade_s, "version": track_cues.VERSION},
                )
                if response.status_code >= 400:
                    logger.info("Server did not take silence cues for %s: %s", source_id, response.status_code)
        except httpx.HTTPError as exc:
            logger.info("Could not report silence cues for %s: %s", source_id, exc)

    def _schedule_cue_analysis(self, track: Dict[str, Any], url: str) -> None:
        """Measure the next song's silent edges while this one plays (once per song)."""
        if not self._silence_trim or track.get("source") != "youtube" or not track.get("source_id"):
            return
        if self._cue_current(track):
            return
        if self._cue_task and not self._cue_task.done():
            return  # one at a time; the next prefetch tries again
        try:
            self._cue_task = asyncio.get_running_loop().create_task(self._analyze_cue(track, url))
        except RuntimeError:
            return

    async def _analyze_cue(self, track: Dict[str, Any], url: str) -> None:
        source_id = track["source_id"]
        try:
            cue = await track_cues.analyze(url, track.get("duration"))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Silence analysis failed for track %s: %s", track.get("id"), exc)
            return
        if cue is None:
            logger.info("Silence analysis: nothing measurable for track %s", track.get("id"))
            return
        self.cues.put(source_id, cue["start_s"], cue["end_s"], cue["duration_s"], cue.get("fade_s") or 0.0)
        end_text = f"{cue['end_s']:.2f}" if cue["end_s"] else "end"
        logger.info(
            "Silence cues for track %s: %.2fs silent at the start, %.2fs at the end -> play %.2f..%s (took %.1fs, fade %.1fs)",
            track.get("id"), cue["lead_s"], cue["tail_s"], cue["start_s"], end_text, cue["took_s"], cue.get("fade_s") or 0.0,
        )
        # Share it: the server hands it to every player with the playlist.
        await self._report_cue(source_id, cue["duration_s"], cue["start_s"], cue["end_s"], cue.get("fade_s") or 0.0)

    async def ensure_next_prefetched(self) -> None:
        """Call periodically near end-of-track to make sure next URL is ready."""
        if not self.player or not self._expect_playing or self._ad_playing:
            return
        if self._youtube_bot_blocked():
            self._schedule_youtube_resume()
            return
        if not self.current_playlist:
            return
        try:
            length_ms = self.player.get_length()
            pos_ms = self.player.get_time()
        except Exception:
            return
        if length_ms <= 0 or pos_ms < 0:
            return
        # Safety net for the scheduled prefetch: same trigger point, so a cancelled or
        # crashed prefetch task still gets the next URL cached before the track ends.
        if pos_ms < length_ms * self.PREFETCH_AT_FRACTION:
            return
        track = self._next_track()
        if track is None:
            return
        if self._get_cached_url(track):
            return
        if self._resolve_backoff_active(track):
            return
        if self._prefetch_task and not self._prefetch_task.done():
            return
        self._schedule_prefetch_next()

    async def recover_if_stalled(self, stall_seconds: float = 20.0) -> bool:
        """Recover playback that has died without VLC reporting Ended/Error.

        Two distinct failure modes are handled:

        1. VLC reports Ended/Error while we still expect audio -> advance.
        2. VLC still reports Playing/Buffering but the playback position stops
           moving. This is what happens when the HTTP source dies mid-track: the
           input socket is gone, libvlc never transitions out of Playing, and the
           device stays silent indefinitely while still reporting "playing" to the
           dashboard. Only a position check can see it.
        """
        if not self.player or not self._expect_playing or self._ad_playing:
            self._stall_since = None
            self._progress_changed_at = time.monotonic()
            return False
        if not self.current_playlist:
            return False
        epoch = self._intent
        # A start is already in flight; let it finish before judging progress.
        if self._play_lock.locked():
            self._progress_changed_at = time.monotonic()
            return False
        # Seek briefly mutes on purpose; don't fight that 1.5s window.
        if self._seeked_at and (time.monotonic() - self._seeked_at) < 2.0:
            return False
        # Playing + advancing position with VLC volume stuck at 0 looks healthy
        # on the dashboard (it reports self.volume) but the branch is silent.
        self._ensure_music_audible(reason="watchdog")

        try:
            state = self.player.get_state()
        except Exception:
            return False

        stalled_states = {vlc.State.Ended, vlc.State.Error} if vlc else set()
        if (
            vlc
            and self._youtube_bot_blocked()
            and state in (
                vlc.State.Ended,
                vlc.State.Error,
                vlc.State.Stopped,
                vlc.State.NothingSpecial,
            )
        ):
            # The track-end path already kept or replayed audio. Walking next()
            # here would skip the playlist while every resolve is refused.
            self._stall_since = None
            self._schedule_youtube_resume()
            return False
        if state in stalled_states and self._is_live_stream():
            self._stall_since = None
            if not (self._live_reconnect_task and not self._live_reconnect_task.done()):
                self._schedule_live_reconnect(epoch, f"ended ({getattr(state, 'name', state)})")
            return True
        if state in stalled_states:
            now = time.time()
            if self._stall_since is None:
                self._stall_since = now
                return False
            if now - self._stall_since < stall_seconds:
                return False
            logger.warning(
                "Playback stalled (vlc_state=%s) for %.0fs — advancing to next track",
                getattr(state, "name", state),
                now - self._stall_since,
            )
            self._stall_since = None
            await self.next(epoch=epoch)
            return True

        self._stall_since = None
        return await self._recover_if_position_frozen(state, epoch)

    # ---------------------------------------------------------------- internet radio

    def _current_track(self) -> Optional[Dict[str, Any]]:
        if self.current_playlist and 0 <= self.current_index < len(self.current_playlist):
            return self.current_playlist[self.current_index]
        return None

    def _is_live_stream(self, track: Optional[Dict[str, Any]] = None) -> bool:
        """A live broadcast: a "stream" item that has no length. A stream link to an
        ordinary file has a length and ends normally."""
        track = track if track is not None else self._current_track()
        if not track or str(track.get("source") or "").lower() != "stream":
            return False
        try:
            length = int(self.player.get_length()) if self.player else -1
        except Exception:
            length = -1
        return length <= 0

    def _only_live_streams(self) -> bool:
        return bool(self.current_playlist) and all(
            str(t.get("source") or "").lower() == "stream" for t in self.current_playlist
        )

    def _schedule_live_reconnect(self, epoch: Optional[int], reason: str) -> None:
        """Reconnect the broadcast after a short wait that grows (5s ... 2min) — for as
        long as the branch should be playing. Radio stations drop listeners now and
        then; giving up left a branch silent for hours (soundops-a9a181, 20 Dec)."""
        if self._live_reconnect_task and not self._live_reconnect_task.done():
            return
        delays = self.LIVE_RETRY_DELAYS_S
        delay = delays[min(self._live_retries, len(delays) - 1)]
        self._live_retries += 1
        track = self._current_track() or {}
        logger.warning(
            "Radio stream %s (track %s) — reconnecting in %.0fs (attempt %d)",
            reason, track.get("id"), delay, self._live_retries,
        )
        self._expect_playing = True
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = self._event_loop
        if loop is None or not loop.is_running():
            return
        self._live_reconnect_task = loop.create_task(self._live_reconnect(epoch, delay))

    async def _live_reconnect(self, epoch: Optional[int], delay: float) -> None:
        await asyncio.sleep(delay)
        if epoch is not None and epoch != self._intent:
            return  # paused, stopped or something else was chosen meanwhile
        if not self._expect_playing:
            return
        track = self._current_track()
        if track is not None:
            self._invalidate_cached_url(track)
        await self._play_current_track(epoch=epoch)

    async def _recover_if_position_frozen(self, state: Any, epoch: Optional[int] = None) -> bool:
        """Restart the current track if its position has stopped advancing."""
        # Don't fight the initial buffer fill — a fresh start legitimately sits at 0.
        if self._play_started_at and (time.monotonic() - self._play_started_at) < self.FROZEN_GRACE_S:
            return False
        # A seek re-fills the same buffer, so allow it the same grace as a start.
        if self._seeked_at and (time.monotonic() - self._seeked_at) < self.FROZEN_GRACE_S:
            return False
        try:
            pos_ms = int(self.player.get_time() or 0)
        except Exception:
            return False

        now = time.monotonic()
        # Treat anything beyond a poll-jitter allowance as real forward progress.
        if pos_ms < 0 or abs(pos_ms - self._progress_position_ms) > 250:
            self._progress_position_ms = pos_ms
            self._progress_changed_at = now
            # Playback well past the freeze point clears the give-up counter, so a
            # later, separate freeze still gets its retries. Any progress used to
            # clear it: a restart plays from the start, so a stream that always
            # dies at the same second restarted forever and was never skipped.
            if self._frozen_track_id is not None and pos_ms > self._frozen_at_ms + 5000:
                self._frozen_track_id = None
                self._frozen_restarts = 0
            if (
                self._live_retries
                and self._play_started_at
                and now - self._play_started_at > self.LIVE_HEALTHY_AFTER_S
            ):
                self._live_retries = 0
            return False

        frozen_for = now - self._progress_changed_at
        if frozen_for < self.FROZEN_TIMEOUT_S:
            return False

        self._progress_changed_at = now
        self._progress_position_ms = -1
        if self.current_index >= len(self.current_playlist):
            self.current_index = 0

        if self._is_live_stream():
            logger.error(
                "Radio stream frozen at %.1fs for %.0fs (vlc_state=%s) on track %s",
                pos_ms / 1000.0, frozen_for, getattr(state, "name", state), self.current_track_id,
            )
            try:
                self.player.stop()
            except Exception:
                pass
            self._schedule_live_reconnect(epoch, "stopped sending")
            return True

        if self._frozen_track_id != self.current_track_id:
            self._frozen_track_id = self.current_track_id
            self._frozen_restarts = 0
        self._frozen_restarts += 1
        self._frozen_at_ms = max(pos_ms, 0)

        # Retrying the same track forever would leave the branch silent, so give up
        # on it after a couple of attempts and move on to the next one.
        give_up = self._frozen_restarts > self.FROZEN_MAX_RESTARTS
        logger.error(
            "Playback frozen at %.1fs for %.0fs (vlc_state=%s) on track %s — %s",
            pos_ms / 1000.0,
            frozen_for,
            getattr(state, "name", state),
            self.current_track_id,
            "skipping to next track" if give_up else f"restart attempt {self._frozen_restarts}",
        )
        # The cached stream URL is the most likely culprit, so force a fresh resolve.
        self._invalidate_cached_url(self.current_playlist[self.current_index])
        try:
            self.player.stop()
        except Exception:
            pass
        await asyncio.sleep(0.3)
        if give_up:
            self._frozen_track_id = None
            self._frozen_restarts = 0
            await self.next(epoch=epoch)
        else:
            await self._play_current_track(epoch=epoch)
        return True

    def _on_track_end(self, event: Any, source: Any = None) -> None:
        # Gapless swaps the two players; an end from the one that is no longer
        # the active player (it was just replaced) is not the music ending.
        if source is not None and source is not self.player:
            return
        if self._event_loop and self._event_loop.is_running():
            asyncio.run_coroutine_threadsafe(self._handle_track_end(), self._event_loop)

    def _on_ad_end(self, event: Any) -> None:
        if self._event_loop and self._event_loop.is_running():
            asyncio.run_coroutine_threadsafe(self._finish_ad_playback(completed=True), self._event_loop)

    async def _handle_track_end(self) -> None:
        # What the user wanted when this track ended; a pause/stop/new play that
        # lands while the ad check or analytics run must not be overridden.
        epoch = self._intent
        if self._starting_track is not None:
            # A song that is being started "ended": its stream failed (a stale link
            # ends at once). The start retries or skips it itself; advancing here
            # as well skipped one more song (heard on the test VM: a preloaded
            # song failed on its switch, played 6s from a fresh start, then the
            # second advance cut it off).
            logger.info("Track end during a track start — left to the start")
            return
        if self._ad_playing:
            if self._ad_overlay_mode == "duck":
                self._ad_after_finish_action = self._ad_after_finish_action or "next"
            return

        if self.on_ad_transition_check:
            try:
                result = self.on_ad_transition_check()
                handled = await result if asyncio.iscoroutine(result) else result
                if handled:
                    return
            except Exception as exc:
                logger.warning("on_ad_transition_check failed: %s", exc)

        ended_track_id = self.current_track_id
        ended_playlist_id = self.current_playlist_id
        duration_played = 0.0
        if self.player:
            try:
                duration_played = max(self.player.get_time() / 1000.0, 0.0)
            except Exception:
                duration_played = 0.0

        # Don't block the next track on analytics — log in the background.
        if self.on_track_ended and ended_track_id is not None:
            try:
                result = self.on_track_ended(
                    int(ended_track_id),
                    int(ended_playlist_id) if ended_playlist_id is not None else None,
                    duration_played,
                )
                if asyncio.iscoroutine(result):
                    asyncio.create_task(result)
            except Exception as exc:
                logger.warning("on_track_ended callback failed: %s", exc)

        loop = self._loop_mode()
        if epoch != self._intent or not self._expect_playing:
            logger.info("Track ended after a newer command — not advancing")
            return

        # Something (an update set to run "after the song") wants the gap between songs
        if self.on_before_advance:
            try:
                if await self.on_before_advance():
                    logger.info("Track ended — next song held for a pending update")
                    return
            except Exception as exc:
                logger.warning("on_before_advance callback failed: %s", exc)

        if self._is_live_stream():
            # A broadcast has no end: the station dropped us. Reconnect, don't advance.
            self._schedule_live_reconnect(epoch, "dropped the connection")
            return

        if loop == "repeat_one":
            logger.info("Repeat mode: repeat_one - replaying current track")
            await self._play_current_track(epoch=epoch)
            return

        if loop == "single":
            logger.info("Repeat mode: single - stopping playback")
            await self.stop()
            return

        if not self.current_playlist:
            return

        if loop == "play_once":
            if self.current_index >= len(self.current_playlist) - 1:
                logger.info("Repeat mode: play_once - reached end of playlist, stopping")
                await self.stop()
                return

        logger.info(
            "Repeat mode: %s (shuffle=%s) - playing next track",
            loop,
            self._shuffle_enabled(),
        )
        await self.next(epoch=epoch)

    def _absolutize_url(self, url: str) -> str:
        if not url:
            return url
        if url.startswith(("http://", "https://")):
            return url
        if url.startswith("/"):
            return f"{self.api_url}{url}"
        return f"{self.api_url}/{url.lstrip('/')}"

    def _is_own_api_url(self, url: str) -> bool:
        try:
            target = urlparse(url)
            api = urlparse(self.api_url)
        except Exception:
            return False
        return (
            target.scheme in {"http", "https"}
            and bool(target.hostname)
            and target.hostname.lower() == (api.hostname or "").lower()
        )

    def _cache_is_complete(self, path: Path) -> bool:
        return song_cache.is_complete(path)

    async def _download_to_cache(
        self, cache_key: int, url: str, dst: Path, timeout: float = 15.0
    ) -> bool:
        # Short timeout: ad downloads run inline with playback decisions, so we'd
        # rather fail fast and fall back to streaming than freeze for a long time.
        part = Path(str(dst) + ".part")
        expected_sha: Optional[str] = None
        try:
            client_timeout = httpx.Timeout(timeout, connect=5.0)
            current = url
            async with httpx.AsyncClient(timeout=client_timeout, follow_redirects=False) as client:
                for _hop in range(5):
                    # The device token authenticates our API only. A redirect, or an
                    # ad file hosted elsewhere, must not receive it.
                    headers = (
                        {"X-Device-Token": self.device_token}
                        if self.device_token and self._is_own_api_url(current)
                        else {}
                    )
                    async with client.stream("GET", current, headers=headers) as response:
                        # Our server names the file's checksum, also when it sends
                        # the download on to storage elsewhere
                        expected_sha = response.headers.get("x-content-sha256") or expected_sha
                        if response.status_code in {301, 302, 303, 307, 308}:
                            location = response.headers.get("location")
                            if not location:
                                raise httpx.HTTPError("redirect without location")
                            current = urljoin(current, location)
                            continue
                        response.raise_for_status()
                        expected = response.headers.get("content-length")
                        encoded = (response.headers.get("content-encoding") or "identity").lower()
                        check = song_cache.DownloadCheck(
                            int(expected) if expected and expected.isdigit() and encoded == "identity" else None,
                            expected_sha,
                        )
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        with part.open("wb") as handle:
                            async for chunk in response.aiter_bytes():
                                handle.write(chunk)
                                check.update(chunk)
                        problem = check.problem()
                        if problem:
                            raise httpx.HTTPError(problem)
                        song_cache.forget(dst, with_part=False)  # an older copy and its marker
                        os.replace(part, dst)
                        song_cache.write_marker(dst, check.size, check.sha256)
                        return True
                raise httpx.HTTPError("too many redirects")
        except Exception as exc:
            logger.error("Cache download failed for %s: %s", cache_key, exc)
            try:
                part.unlink()
            except OSError:
                pass
            return False

    async def _resolve_ad_play_url(self, url: str, cache_key: int) -> Optional[str]:
        abs_url = self._absolutize_url(url)
        cache_path = self.cache_dir / f"ad_{cache_key}{self.CACHE_EXT}"
        if self._cache_is_complete(cache_path):
            try:
                os.utime(cache_path)  # in use: the cleanup keeps it
            except OSError:
                pass
            return str(cache_path)
        if await self._download_to_cache(cache_key, abs_url, cache_path):
            return str(cache_path)
        return abs_url

    def _force_ad_player_volume(self, volume: int = 100) -> int:
        if not self.ad_player:
            return 0
        vol = max(5, min(100, int(volume)))
        for _ in range(5):
            self.ad_player.audio_set_volume(vol)
            try:
                reported = self.ad_player.audio_get_volume()
                if reported is not None and reported > 0:
                    return reported
            except Exception:
                pass
        return vol

    async def _wait_ad_audio_tail(self, extra_seconds: float = 0.45) -> None:
        ap = self.ad_player
        if not ap:
            return
        try:
            length_ms = ap.get_length()
            for _ in range(60):
                state = ap.get_state()
                pos = ap.get_time()
                if state in (vlc.State.Ended, vlc.State.Stopped):
                    break
                if length_ms > 0 and pos >= 0 and pos >= length_ms - 250:
                    break
                await asyncio.sleep(0.05)
        except Exception:
            pass
        await asyncio.sleep(extra_seconds)

    def _resolve_overlay_mode(
        self,
        play_type: Optional[str],
        schedule_config: Optional[dict],
        music_playing: bool,
        from_track_end: bool,
    ) -> str:
        cfg = schedule_config or {}
        if from_track_end and play_type == "transition_between_songs":
            return "between_tracks"
        if play_type in ("interval_minutes", "scheduled_time"):
            return str(cfg.get("overlay_mode") or "duck")
        return str(cfg.get("overlay_mode") or "duck")

    async def _fade_player_volume(
        self,
        player: Any,
        start_volume: int,
        end_volume: int,
        duration_seconds: float,
    ) -> None:
        if not player:
            return
        if duration_seconds <= 0:
            player.audio_set_volume(max(0, min(100, int(end_volume))))
            return
        steps = max(int(duration_seconds * 20), 1)
        for step in range(1, steps + 1):
            volume = start_volume + (end_volume - start_volume) * step / steps
            player.audio_set_volume(max(0, min(100, int(volume))))
            await asyncio.sleep(duration_seconds / steps)

    async def _apply_music_overlay_before_ad(self, schedule_config: Optional[dict]) -> None:
        cfg = schedule_config or {}
        if not self.player:
            return
        if self._ad_overlay_mode == "between_tracks":
            return
        if self._ad_overlay_mode == "fade_pause":
            fade_out = float(cfg.get("fade_out_seconds") or 2.0)
            current = self._intended_music_volume()
            self._ad_pre_music_volume = current
            try:
                self._ad_saved_position_ms = max(self.player.get_time(), 0)
            except Exception:
                self._ad_saved_position_ms = 0
            await self._fade_player_volume(self.player, current, 0, fade_out)
            return
        duck_percent = int(cfg.get("duck_music_volume_percent") or 25)
        duck_percent = max(5, min(duck_percent, 80))
        current = self._intended_music_volume()
        self._ad_pre_music_volume = current
        await self._fade_player_volume(self.player, current, ducked_volume(current, duck_percent), 0.35)

    async def _restore_music_after_ad(
        self,
        schedule_config: Optional[dict],
        *,
        overlay_mode: str,
        resume_was_playing: bool,
    ) -> None:
        cfg = schedule_config or {}
        if not self.player:
            return
        target = self._ad_pre_music_volume if self._ad_pre_music_volume is not None else int(self.volume)
        if overlay_mode == "between_tracks":
            return
        if not resume_was_playing:
            self.player.audio_set_volume(target)
            return
        if overlay_mode == "fade_pause":
            fade_in = float(cfg.get("fade_in_seconds") or 2.0)
            saved_ms = self._ad_saved_position_ms if self._ad_saved_position_ms is not None else 0
            await self._play_current_track()
            await asyncio.sleep(0.4)
            if saved_ms > 0:
                self.player.set_time(saved_ms)
            self.player.audio_set_volume(0)
            await self._fade_player_volume(self.player, 0, target, fade_in)
            return
        current = self.player.audio_get_volume()
        if current < 0:
            current = target
        await self._fade_player_volume(self.player, current, target, 0.35)

    async def play_ad(
        self,
        audio_url: str,
        campaign_id: int,
        audio_media_id: Optional[int] = None,
        *,
        campaign_name: Optional[str] = None,
        play_type: Optional[str] = None,
        schedule_config: Optional[dict] = None,
        from_track_end: bool = False,
    ) -> bool:
        if not self.player or not self.instance:
            logger.error("Cannot play ad — VLC not initialized")
            return False
        if not self.ad_player:
            logger.error("Ad player not initialized")
            return False

        async with self._ad_lock:
            if self._ad_playing:
                age = time.time() - self._ad_started_at if self._ad_started_at else 999.0
                if age < 120:
                    logger.warning(
                        "Ad already playing (campaign=%s, %.0fs) — ignoring duplicate",
                        self._ad_campaign_id,
                        age,
                    )
                    return False
                await self._finish_ad_playback_unlocked(completed=False, error="stale_replaced")

            status = await self.get_status()
            music_playing = bool(status.get("is_playing"))
            self._ad_resume_was_playing = music_playing
            self._ad_overlay_mode = self._resolve_overlay_mode(
                play_type, schedule_config, music_playing, from_track_end
            )
            self._ad_after_finish_action = "next" if self._ad_overlay_mode == "between_tracks" else None
            self._ad_campaign_name = campaign_name
            self._ad_pre_music_volume = None
            self._ad_saved_position_ms = None

            if music_playing and self._ad_overlay_mode in ("duck", "fade_pause"):
                await self._apply_music_overlay_before_ad(schedule_config)

            if self._ad_overlay_mode == "fade_pause":
                try:
                    self.player.stop()
                except Exception:
                    pass
                await asyncio.sleep(0.25)

            cache_key = audio_media_id if audio_media_id is not None else campaign_id
            logger.info("Starting ad campaign %s mode=%s", campaign_id, self._ad_overlay_mode)
            play_url = await self._resolve_ad_play_url(audio_url, cache_key)
            if not play_url:
                await self._finish_ad_playback_unlocked(
                    completed=False, error="missing_audio_url", schedule_config=schedule_config
                )
                return False

            self._ad_playing = True
            self._ad_campaign_id = campaign_id
            self._ad_started_at = time.time()
            self._ad_schedule_config = schedule_config or {}

            try:
                ad_inst = self.ad_instance or self.instance
                media = ad_inst.media_new(play_url)
                if not media:
                    await self._finish_ad_playback_unlocked(
                        completed=False, error="vlc_media_failed", schedule_config=schedule_config
                    )
                    return False
                # Same libvlc constraint as music: a player left in a terminal state
                # ignores play(), and the stop() issued when the previous ad finished is
                # asynchronous, so make sure it has landed before reusing the player.
                await self._reset_player_for_new_media(self.ad_player)
                self.ad_player.set_media(media)
                try:
                    media.release()
                except Exception:
                    pass
                result = self.ad_player.play()
                if result != 0:
                    await self._finish_ad_playback_unlocked(
                        completed=False,
                        error=f"vlc_play_code_{result}",
                        schedule_config=schedule_config,
                    )
                    return False
                ad_volume = int(self.volume)
                self._force_ad_player_volume(ad_volume)
                await asyncio.sleep(0.15)
                self._force_ad_player_volume(ad_volume)
                logger.info("Playing ad campaign %s on overlay player", campaign_id)
                self._start_ad_watchdog(campaign_id)
                self._notify_state()
                return True
            except Exception as exc:
                logger.error("play_ad failed: %s", exc, exc_info=True)
                await self._finish_ad_playback_unlocked(
                    completed=False, error=str(exc), schedule_config=schedule_config
                )
                return False

    def _start_ad_watchdog(self, campaign_id: int) -> None:
        if self._ad_watchdog_task and not self._ad_watchdog_task.done():
            self._ad_watchdog_task.cancel()
        self._ad_watchdog_task = asyncio.create_task(self._watch_ad_playback(campaign_id))

    async def _watch_ad_playback(self, campaign_id: int, max_seconds: float = 300.0) -> None:
        deadline = time.time() + max_seconds
        try:
            while self._ad_playing and time.time() < deadline:
                await asyncio.sleep(0.5)
                ap = self.ad_player
                if not ap:
                    break
                state = ap.get_state()
                if state == vlc.State.Error:
                    async with self._ad_lock:
                        if self._ad_playing and self._ad_campaign_id == campaign_id:
                            await self._finish_ad_playback_unlocked(
                                completed=False, error="vlc_error"
                            )
                    return
                if state in (vlc.State.Ended, vlc.State.Stopped):
                    async with self._ad_lock:
                        if self._ad_playing and self._ad_campaign_id == campaign_id:
                            await self._wait_ad_audio_tail()
                            await self._finish_ad_playback_unlocked(completed=True)
                    return
            if self._ad_playing and self._ad_campaign_id == campaign_id:
                async with self._ad_lock:
                    if self._ad_playing and self._ad_campaign_id == campaign_id:
                        await self._finish_ad_playback_unlocked(
                            completed=False, error="timeout"
                        )
        except asyncio.CancelledError:
            pass

    async def _finish_ad_playback(
        self,
        *,
        completed: bool = True,
        error: Optional[str] = None,
    ) -> None:
        async with self._ad_lock:
            if completed and self._ad_playing and self.ad_player:
                await self._wait_ad_audio_tail()
            await self._finish_ad_playback_unlocked(completed=completed, error=error)

    async def _finish_ad_playback_unlocked(
        self,
        *,
        completed: bool = True,
        error: Optional[str] = None,
        schedule_config: Optional[dict] = None,
    ) -> None:
        if not self._ad_playing and self._ad_campaign_id is None:
            return

        if self._ad_watchdog_task and not self._ad_watchdog_task.done():
            self._ad_watchdog_task.cancel()
            self._ad_watchdog_task = None

        cfg = schedule_config if schedule_config is not None else getattr(self, "_ad_schedule_config", {}) or {}
        overlay_mode = self._ad_overlay_mode
        after_action = self._ad_after_finish_action
        resume_was_playing = self._ad_resume_was_playing
        campaign_id = self._ad_campaign_id
        duration = max(0.0, time.time() - self._ad_started_at) if self._ad_started_at else 0.0

        if self.ad_player:
            try:
                self.ad_player.stop()
            except Exception:
                pass

        self._ad_playing = False
        self._ad_campaign_id = None
        self._ad_campaign_name = None
        self._ad_started_at = 0.0
        self._ad_resume_was_playing = False
        self._ad_overlay_mode = "duck"
        self._ad_after_finish_action = None
        self._ad_schedule_config = {}
        self._notify_state()

        if self.on_ad_finished and campaign_id is not None:
            try:
                result = self.on_ad_finished(
                    campaign_id=campaign_id,
                    completed=completed,
                    duration_played=duration,
                    error=error,
                )
                if asyncio.iscoroutine(result):
                    await result
            except Exception as exc:
                logger.error("on_ad_finished callback failed: %s", exc, exc_info=True)

        try:
            if overlay_mode == "between_tracks":
                if after_action == "next" and self.current_playlist:
                    await self.next()
            elif overlay_mode in ("duck", "fade_pause"):
                await self._restore_music_after_ad(
                    cfg,
                    overlay_mode=overlay_mode,
                    resume_was_playing=resume_was_playing,
                )
                # The music finished underneath a ducked ad, so the player is
                # sitting in Ended: restoring its volume alone leaves the device
                # silent until the stall watchdog eventually advances the track.
                if overlay_mode == "duck" and after_action == "next" and self.current_playlist:
                    await self.next()
        except Exception as exc:
            logger.warning("Could not restore music after ad: %s", exc)

        self._ad_pre_music_volume = None
        self._ad_saved_position_ms = None

    async def _server_audio_file(self, url: str) -> Optional[str]:
        """A song uploaded to our server, as a file in the cache (downloaded once).

        The stream endpoint needs X-Device-Token, which VLC cannot send, so the
        file is fetched with the token first. It stays cached, so a 2-hour set
        is downloaded once and later plays even when the line is slow or down.
        """
        match = _SERVER_AUDIO_RE.search(url)
        key = match.group(1) if match else str(abs(hash(url)))
        path = self.cache_dir / f"track_{key}{self.CACHE_EXT}"
        if self._cache_is_complete(path):
            try:
                os.utime(path)  # recently used: kept by the cleanup
            except OSError:
                pass
            return str(path)
        task = self._server_audio_downloads.get(key)
        if task is None or task.done():
            logger.info("Downloading song %s from the server into the cache", key)
            task = asyncio.ensure_future(
                self._download_to_cache(key, url, path, timeout=SERVER_AUDIO_READ_TIMEOUT_S)
            )
            self._server_audio_downloads[key] = task
        ok = await asyncio.shield(task)
        if not ok:
            logger.error("Could not download song %s from the server", key)
            return None
        size_mb = path.stat().st_size / (1024 * 1024) if path.exists() else 0
        logger.info("Song %s cached and checked (%.1f MB)", key, size_mb)
        await self._collect_cache_garbage(path)
        return str(path)

    def _server_cache_path(self, url: str) -> Optional[Path]:
        match = _SERVER_AUDIO_RE.search(url)
        return self.cache_dir / f"track_{match.group(1)}{self.CACHE_EXT}" if match else None

    async def _collect_cache_garbage(self, *keep: Path) -> None:
        """Keep the song cache within its limits (see song_cache); never the songs in use."""
        protected = set(self._cache_protected) | set(keep)
        try:
            await asyncio.to_thread(
                song_cache.collect_garbage, self.cache_dir, (f"track_*{self.CACHE_EXT}", f"ad_*{self.CACHE_EXT}"), protected
            )
        except Exception as exc:
            logger.warning("Song cache cleanup failed: %s", exc)
        self._last_cache_gc = time.monotonic()

    def _upcoming_tracks(self, count: int) -> list:
        """The songs auto-advance plays after this one, in order (as far as known)."""
        if not self.current_playlist or count <= 0:
            return []
        loop = self._loop_mode()
        if loop in {"repeat_one", "single"}:
            return []
        rest = list(self.current_playlist[self.current_index + 1 :])
        if loop == "repeat_all" and len(rest) < count:
            if self._shuffle_enabled():
                try:
                    rest += list(self._planned_next_cycle())
                except Exception:
                    pass
            else:
                rest += list(self.current_playlist[: self.current_index + 1])
        return rest[:count]

    def _schedule_server_prefetch(self) -> None:
        if SERVER_PREFETCH_AHEAD <= 0 and time.monotonic() - self._last_cache_gc < CACHE_GC_EVERY_S:
            return
        if self._server_prefetch_task and not self._server_prefetch_task.done():
            self._server_prefetch_task.cancel()  # a running download goes on (shielded)
        try:
            self._server_prefetch_task = asyncio.get_running_loop().create_task(self._prefetch_server_songs())
        except RuntimeError:
            return

    async def _prefetch_server_songs(self) -> None:
        """Download the next songs that come from our server, one at a time, now.

        Unlike YouTube links (which expire), a server song can be fetched early,
        so it plays from the disk the moment its turn comes, even if the line is
        slow or drops by then.
        """
        try:
            await asyncio.sleep(3.0)  # let the song that just started settle
            current = self._current_track()
            wanted = ([current] if current else []) + self._upcoming_tracks(SERVER_PREFETCH_AHEAD)
            urls = []
            for track in wanted:
                if not track or track.get("source") != "local":
                    continue
                raw = track.get("source_url")
                if not raw or str(raw).startswith("blob:"):
                    continue
                url = self._absolutize_url(str(raw))
                if self._is_own_api_url(url) and self._server_cache_path(url) is not None:
                    urls.append(url)
            self._cache_protected = {self._server_cache_path(u) for u in urls}
            for url in urls:  # the playing song first: already cached, or being downloaded
                path = self._server_cache_path(url)
                if path is not None and self._cache_is_complete(path):
                    continue
                if not self._expect_playing:
                    break
                logger.info("Downloading an upcoming song ahead of time (%s)", path.name if path else url)
                await self._server_audio_file(url)
            if time.monotonic() - self._last_cache_gc >= CACHE_GC_EVERY_S:
                await self._collect_cache_garbage()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Downloading upcoming songs failed: %s", exc)

    async def _get_media_url(self, track: Dict[str, Any], *, use_cache: bool = True) -> Optional[str]:
        if use_cache:
            cached = self._get_cached_url(track)
            if cached:
                return cached

        source = track.get("source")
        source_url = track.get("source_url")
        source_id = track.get("source_id")

        if source == "local":
            file_path = track.get("file_path")
            if file_path:
                # Only a full path on this player; a bare name is just the name the
                # song had on the computer it was uploaded from
                path = Path(file_path)
                if path.is_absolute() and path.is_file():
                    return str(path.resolve())
            if source_url and not str(source_url).startswith("blob:"):
                url = self._absolutize_url(str(source_url))
                if self._is_own_api_url(url):
                    # Our server wants the device token, which VLC cannot send
                    return await self._server_audio_file(url)
                return url
            return None

        if source == "youtube":
            youtube_url = source_url or (f"https://www.youtube.com/watch?v={source_id}" if source_id else None)
            if not youtube_url:
                return None
            resolved = await self._get_youtube_stream_url(str(youtube_url))
            if resolved:
                self._put_cached_url(track, resolved)
            return resolved

        if source_url:
            return self._absolutize_url(str(source_url))

        return None

    async def _get_youtube_stream_url(self, youtube_url: str) -> Optional[str]:
        # CRITICAL: yt-dlp is pure-Python and holds the GIL. asyncio.to_thread is NOT
        # enough — it freezes heartbeats/WS pings/commands on the Pi for minutes.
        # Run extraction in a separate *process* via the yt-dlp CLI instead.
        if self._youtube_bot_blocked():
            raise YoutubeResolveBlocked()
        inflight = self._youtube_inflight.get(youtube_url)
        if inflight is not None and not inflight.done():
            logger.info("Already resolving %s — sharing that call", youtube_url)
            return await asyncio.shield(inflight)
        task = asyncio.ensure_future(self._resolve_youtube_once(youtube_url))
        self._youtube_inflight[youtube_url] = task
        task.add_done_callback(
            lambda t, url=youtube_url: self._youtube_inflight.pop(url) if self._youtube_inflight.get(url) is t else None
        )
        # shield: a caller that gets cancelled must not kill the call the other waits on
        return await asyncio.shield(task)

    async def _resolve_youtube_once(self, youtube_url: str) -> Optional[str]:
        logger.info("Resolving YouTube URL via subprocess: %s", youtube_url)
        try:
            return await asyncio.wait_for(
                self._extract_youtube_url_subprocess(youtube_url),
                timeout=60.0,
            )
        except YoutubeResolveBlocked:
            raise
        except asyncio.TimeoutError:
            logger.error("yt-dlp subprocess timed out for %s", youtube_url)
            return None
        except Exception as exc:
            logger.error("yt-dlp subprocess error: %s", exc)
            return None

    async def _extract_youtube_url_subprocess(self, youtube_url: str) -> Optional[str]:
        import sys

        if self._youtube_bot_blocked():
            raise YoutubeResolveBlocked()

        cmd = [
            sys.executable,
            "-m",
            "yt_dlp",
            "--quiet",
            # Warnings are kept (stderr only; stdout still carries just the URL):
            # yt-dlp reports expired account cookies only as a warning.
            "--no-playlist",
            "--skip-download",
            # This Pi has working IPv4 and a YouTube-flagged IPv6 prefix. yt-dlp
            # otherwise prefers AAAA and every extract dies with "Sign in to confirm
            # you're not a bot". Measured: --force-ipv4 returns a playable URL,
            # --force-ipv6 does not.
            "--force-ipv4",
            # Prefer AAC/m4a (140) over webm/opus (251): VLC on Pi often stutters on opus DASH.
            "-f",
            "140/bestaudio[ext=m4a]/bestaudio[acodec^=mp4a]/bestaudio/best",
            "-g",
            youtube_url,
        ]
        # Client choice. Dec 2026: YouTube made the android client SABR-only, so it
        # returns no stream URLs at all ("Requested format is not available"); on
        # music-agent-02 yt-dlp's default client set returned 140/m4a over https.
        # Avoid android_vr: its googlevideo URLs 403 unless the client sends a small
        # bounded Range header, which VLC's HTTP module does not. Override with
        # YTDLP_PLAYER_CLIENT (e.g. "default" or "tv,web_safari") without a deploy.
        player_client = os.environ.get("YTDLP_PLAYER_CLIENT", "").strip()
        if player_client:
            cmd[-2:-2] = ["--extractor-args", f"youtube:player_client={player_client}"]
        cookies = self.YOUTUBE_COOKIES_FILE
        using_cookies = cookies.is_file() and cookies.stat().st_size > 0
        if using_cookies:
            cmd.extend(["--cookies", str(cookies)])
        if not self._youtube_cookies_announced:
            self._youtube_cookies_announced = True
            if using_cookies:
                logger.info("YouTube cookies: using %s", cookies)
            else:
                logger.info("YouTube cookies: none (%s not found) — resolving anonymously", cookies)

        env = os.environ.copy()
        deno_bin = str(Path.home() / ".deno" / "bin")
        env["PATH"] = deno_bin + os.pathsep + env.get("PATH", "")

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
            # Its own process group, so a timeout can kill yt-dlp *and* the deno
            # it spawns; orphans kept burning the Pi's CPU after every timeout.
            start_new_session=(os.name == "posix"),
        )
        try:
            stdout, stderr = await proc.communicate()
        except BaseException:
            _kill_process_tree(proc)
            raise
        err = (stderr or b"").decode(errors="replace").strip()
        if using_cookies and self._is_youtube_cookie_expired(err):
            self._warn_youtube_cookies_expired()
        if proc.returncode != 0:
            error_lines = [ln for ln in err.splitlines() if ln.startswith("ERROR")]
            logger.error("yt-dlp exited %s: %s", proc.returncode, ("\n".join(error_lines) or err)[:500])
            if self._is_youtube_bot_error(err):
                self._youtube_blocked_until = time.monotonic() + self.YOUTUBE_BOT_COOLDOWN_S
                logger.error(
                    "YouTube bot-check — pausing new resolves for %.0fs; playback continues on cached audio",
                    self.YOUTUBE_BOT_COOLDOWN_S,
                )
                raise YoutubeResolveBlocked()
            if self._is_youtube_format_error(err):
                self._youtube_format_failures += 1
                if self._youtube_format_failures >= self.YOUTUBE_FORMAT_FAILS_BEFORE_PAUSE:
                    self._youtube_format_failures = 0
                    self._youtube_blocked_until = time.monotonic() + self.YOUTUBE_BOT_COOLDOWN_S
                    logger.error(
                        "YouTube returned no usable format for %s tracks in a row — the "
                        "player client is likely broken (try YTDLP_PLAYER_CLIENT); "
                        "pausing new resolves for %.0fs",
                        self.YOUTUBE_FORMAT_FAILS_BEFORE_PAUSE,
                        self.YOUTUBE_BOT_COOLDOWN_S,
                    )
                    raise YoutubeResolveBlocked()
            return None
        lines = (stdout or b"").decode(errors="replace").strip().splitlines()
        for line in lines:
            url = line.strip()
            if url.startswith("http://") or url.startswith("https://"):
                self._youtube_format_failures = 0
                return url
        return None

    def _youtube_bot_blocked(self) -> bool:
        return time.monotonic() < self._youtube_blocked_until

    @staticmethod
    def _is_youtube_bot_error(err: str) -> bool:
        lowered = err.lower()
        return "not a bot" in lowered or "sign in to confirm" in lowered

    @staticmethod
    def _is_youtube_cookie_expired(err: str) -> bool:
        lowered = err.lower()
        return "cookies are no longer valid" in lowered or "likely been rotated" in lowered

    def _warn_youtube_cookies_expired(self) -> None:
        now = time.monotonic()
        if self._youtube_cookies_warned_at and now - self._youtube_cookies_warned_at < self.YOUTUBE_COOKIE_WARN_EVERY_S:
            return
        self._youtube_cookies_warned_at = now
        logger.error(
            "YouTube cookies EXPIRED — yt-dlp is resolving anonymously. Re-export cookies "
            "from the dedicated account into %s",
            self.YOUTUBE_COOKIES_FILE,
        )

    @staticmethod
    def _is_youtube_format_error(err: str) -> bool:
        lowered = err.lower()
        return "requested format is not available" in lowered or "only images are available" in lowered

    def _schedule_youtube_resume(self) -> None:
        if self._youtube_resume_task and not self._youtube_resume_task.done():
            return
        loop = None
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = self._event_loop
        if loop is None or not loop.is_running():
            return
        self._youtube_resume_task = loop.create_task(self._resume_after_youtube_block())

    def _vlc_reports_playing(self) -> bool:
        if not self.player or not vlc:
            return False
        try:
            return self.player.get_state() in (
                vlc.State.Playing,
                vlc.State.Buffering,
                vlc.State.Opening,
            )
        except Exception:
            return False

    def _usable_youtube_hold_url(self) -> Optional[str]:
        if not self._youtube_hold_url:
            return None
        age = time.monotonic() - self._youtube_hold_saved_at
        if age > self.YOUTUBE_HOLD_URL_MAX_AGE_S:
            return None
        return self._youtube_hold_url

    def _index_of_track_id(self, track_id: Any) -> Optional[int]:
        if track_id is None:
            return None
        for idx, track in enumerate(self.current_playlist):
            if str(track.get("id")) == str(track_id):
                return idx
        return None

    def _find_index_playable_offline(self, failed_index: int) -> Optional[int]:
        """Next playlist entry that can start without a new YouTube resolve."""
        count = len(self.current_playlist)
        if count <= 1:
            return None
        for offset in range(1, count):
            idx = (failed_index + offset) % count
            track = self.current_playlist[idx]
            source = track.get("source")
            if self._get_cached_url(track):
                return idx
            if source == "local":
                return idx
            if source not in (None, "youtube") and track.get("source_url"):
                return idx
        return None

    async def _continue_through_youtube_block(self) -> None:
        """Keep the branch audible while YouTube refuses new stream URLs.

        Called with the play lock already held. Does not clear _expect_playing:
        that flag is what left the store silent until someone pressed play.
        """
        failed_index = self.current_index
        fallback = self._find_index_playable_offline(failed_index)
        if fallback is not None:
            track = self.current_playlist[fallback]
            logger.warning(
                "YouTube bot-check — playing track %s without a new resolve",
                track.get("id"),
            )
            self.current_index = fallback
            self._schedule_youtube_resume()
            await self._play_current_track_locked(_youtube_hold=True)
            return

        hold_url = self._usable_youtube_hold_url()
        hold_index = self._index_of_track_id(self._youtube_hold_track_id) if hold_url else None
        if hold_url and hold_index is not None:
            logger.warning(
                "YouTube bot-check — replaying track %s until resolves work again",
                self._youtube_hold_track_id,
            )
            self.current_index = hold_index
            self._schedule_youtube_resume()
            await self._play_current_track_locked(
                _youtube_hold=True,
                media_url_override=hold_url,
            )
            return

        remaining = max(0.0, self._youtube_blocked_until - time.monotonic())
        logger.warning(
            "YouTube bot-check — no cached audio to play; retrying when cooldown ends (%.0fs)",
            remaining,
        )
        self._expect_playing = True
        self._schedule_youtube_resume()

    async def _resume_after_youtube_block(self) -> None:
        """After the cooldown, resolve again and start audio if the branch is silent."""
        epoch = self._intent
        try:
            while True:
                while self._youtube_bot_blocked():
                    remaining = self._youtube_blocked_until - time.monotonic()
                    await asyncio.sleep(min(30.0, max(1.0, remaining)))
                if not self.current_playlist or not self._expect_playing or self._ad_playing:
                    if self._expect_playing and not self.current_playlist:
                        logger.warning(
                            "YouTube cooldown ended but no playlist is loaded — nothing to resume"
                        )
                    return
                playing = self._vlc_reports_playing()
                if playing:
                    await self._wait_until_prefetch_point()
                    if not self._expect_playing or self._ad_playing:
                        return
                    if self._youtube_bot_blocked():
                        continue
                    idx = self._next_track_index()
                else:
                    idx = self.current_index
                if idx is None:
                    return
                track = self.current_playlist[idx]
                if self._get_cached_url(track):
                    if not playing and not self._vlc_reports_playing():
                        self.current_index = idx
                        await self._play_current_track(epoch=epoch)
                    return
                logger.info(
                    "YouTube cooldown ended — resolving track %s",
                    track.get("id"),
                )
                try:
                    url = await self._get_media_url(track, use_cache=False)
                except YoutubeResolveBlocked:
                    logger.warning(
                        "YouTube still blocking resolves — keeping current audio"
                    )
                    continue
                if not url:
                    self._mark_resolve_failed(track)
                    return
                self._put_cached_url(track, url)
                logger.info(
                    "YouTube resolves resumed — track %s is ready",
                    track.get("id"),
                )
                if not self._vlc_reports_playing():
                    self.current_index = idx
                    await self._play_current_track(epoch=epoch)
                    if self._youtube_bot_blocked() and not self._vlc_reports_playing():
                        continue
                return
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("YouTube resume probe failed: %s", exc)
