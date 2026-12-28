"""Download engine: turns video/playlist URLs into MP3 or MP4 files with yt-dlp.

Has no UI code. Progress is reported by calling `emit` with the event objects below, from worker
threads, so a UI should hand them over to its own thread (e.g. through a queue).
"""
import csv
import glob
import os
import queue
import re
import shutil
import subprocess
import threading
import time
import urllib.parse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field

import yt_dlp
from yt_dlp.cookies import extract_cookies_from_browser
from yt_dlp.utils import DownloadCancelled, DownloadError, remove_terminal_sequences, sanitize_filename

DURATION_TOLERANCE = 3    # Seconds a fallback match may differ from the original track's length
SEARCH_CANDIDATES = 5     # How many search results to check when looking for a fallback
FETCH_WORKERS = 4         # URLs resolved in parallel (listing a playlist is cheap compared to downloading)
PROGRESS_INTERVAL = 0.25  # Seconds between progress events per download
NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)  # Don't flash a console window on Windows

AUDIO_QUALITIES = ['320', '256', '192', '128']                         # kbps
VIDEO_QUALITIES = ['best', '2160', '1440', '1080', '720', '480', '360']  # max height
CSV_TYPES = {'audio': 'mp3', 'video': 'mp4'}  # "type" column of the CSV -> format
QUALITY_UNITS = {'mp3': 'kbps', 'mp4': 'p'}
COOKIE_BROWSERS = ['firefox', 'chrome', 'edge', 'brave', 'opera', 'vivaldi', 'none']
UNAVAILABLE_TITLES = ('[Private video]', '[Deleted video]')

# Downloaded/converted-from files; next to a finished file they mean it was interrupted
SOURCE_EXTS = ('.webm', '.m4a', '.opus', '.mp4', '.mkv')
TEMP_SUFFIXES = ('.part', '.ytdl')


@dataclass
class Options:
    format: str = 'mp3'         # 'mp3' or 'mp4'; format and quality are for URLs that don't bring their own
    quality: str = '320'        # kbps for mp3, max height (or 'best') for mp4
    naming: str = 'title'       # 'title' or 'title_channel'
    cookies: str = 'firefox'    # Browser to borrow the YouTube login from, or 'none'
    output: str = 'downloads'
    workers: int = 1            # Parallel downloads. Going much higher tends to get you rate-limited
    quality_in_name: bool = False  # "Title [320kbps].mp3" / "Title [1080p].mp4"
    metadata: bool = True       # Write title/artist/etc. tags into the file


@dataclass(frozen=True)
class Item:
    """A URL to download. Without a format and quality of its own it uses the ones in Options."""
    url: str
    folder: str | None = None   # Subfolder of the output folder
    format: str | None = None
    quality: str | None = None
    error: str | None = None    # Why its CSV row can't be used; such items are skipped


@dataclass(frozen=True)
class Target:
    """What to turn a video into, and how to recognise its files on disk. A `stem` is an output path
    without extension."""
    format: str
    quality: str
    quality_in_name: bool

    def __str__(self):
        if self.format == 'mp3':
            return f"MP3 {self.quality}kbps"
        return "MP4 best available" if self.quality == 'best' else f"MP4 up to {self.quality}p"

    @property
    def ext(self):
        return '.' + self.format

    def partial_exts(self):
        # A plain .mp4 is a finished video, even next to an MP3 of the same name
        sources = tuple(e for e in SOURCE_EXTS if e != '.mp4')
        return sources + tuple(e + s for e in SOURCE_EXTS for s in TEMP_SUFFIXES)

    def video_tagged(self):
        # A video's resolution is only known once it's downloaded, so MP4s get their tag afterwards
        return self.quality_in_name and self.format == 'mp4'

    def name_tag(self):
        """Quality tag that is part of the stem up front (MP3s, whose bitrate is what we encode at)."""
        if self.quality_in_name and self.format == 'mp3':
            return f" [{self.quality}kbps]"
        return ''

    def finished_file(self, stem):
        """Path of the finished file for this stem, if there is one."""
        if self.video_tagged():
            # Any resolution up to the chosen limit counts: a lower one means that's all the video has.
            # To upgrade, delete the old files.
            limit = None if self.quality == 'best' else int(self.quality)
            for path in glob.glob(glob.escape(stem) + ' [[]*p].mp4'):
                m = re.fullmatch(r' \[(\d+)p\]\.mp4', path[len(stem):])
                if m and (limit is None or int(m[1]) <= limit):
                    return path
            return None
        return stem + self.ext if os.path.exists(stem + self.ext) else None

    def is_complete(self, stem):
        # A finished file next to a leftover source file means ffmpeg was interrupted mid-conversion
        return self.finished_file(stem) is not None and not self.has_partials(stem)

    def has_partials(self, stem):
        return any(os.path.exists(stem + ext) for ext in self.partial_exts())

    def remove_partials(self, stem):
        for ext in self.partial_exts():
            try:
                os.remove(stem + ext)
            except FileNotFoundError:
                pass


# Events passed to `emit`. `key` identifies the worker thread, so parallel downloads can be told apart.
@dataclass
class Log:
    message: str


@dataclass
class Phase:
    text: str


@dataclass
class Started:
    total: int          # All items, including ones already downloaded
    to_download: int


@dataclass
class FileStarted:
    key: str
    title: str


@dataclass
class FileProgress:
    key: str
    downloaded: int
    total: int | None
    speed: float | None
    eta: float | None


@dataclass
class FileProcessing:
    key: str            # A part finished downloading; ffmpeg converts/merges next


@dataclass
class FileEnded:
    key: str


@dataclass
class AskRename:
    renames: list       # (old path, new path) of files downloaded under the other naming style
    reply: queue.Queue  # Gets True to rename them, False to download them again under the new name


@dataclass
class ItemDone:
    status: str         # 'ok', 'skipped', 'failed' or 'pending' (left for the next run)


@dataclass
class Finished:
    pass


@dataclass
class Job:
    entry: dict
    stem: str           # Output path without extension
    output_dir: str
    other_stem: str     # Where the file would be under the other naming style
    target: Target
    lock: threading.Lock = field(default_factory=threading.Lock)  # Shared by jobs with the same stem
    result: str = ''    # What it was downloaded as, e.g. "MP4 | 1080P"


class SilentLogger:
    # Errors are reported through events instead, so yt-dlp's own messages are dropped
    def debug(self, msg): pass
    def info(self, msg): pass
    def warning(self, msg): pass
    def error(self, msg): pass


def is_rate_limit(err):
    msg = str(err)
    return '429' in msg or 'Too Many Requests' in msg or 'not a bot' in msg


def is_stale_login(err):
    # YouTube's answer to every request made with out-of-date login cookies
    return 'page needs to be reloaded' in str(err)


def needs_login(err):
    # yt-dlp distrusts a playlist fetched with login cookies when its page didn't load
    return 'require authentication' in str(err)


def clean_error(err):
    return remove_terminal_sequences(str(err)).removeprefix('ERROR: ').strip()


def missing_tools():
    return [tool for tool in ('ffmpeg', 'ffprobe') if not shutil.which(tool)]


def file_duration(path):
    try:
        out = subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'csv=p=0', path],
                             capture_output=True, text=True, timeout=30, creationflags=NO_WINDOW).stdout
        return float(out.strip())
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def video_resolution(info):
    # The shorter side, as YouTube labels it (a 1080x1920 Short is 1080p)
    return min((s for s in (info.get('width'), info.get('height')) if s), default=None)


def entry_artist(entry):
    return (entry.get('channel') or entry.get('uploader') or '').removesuffix(' - Topic')


def parse_type_quality(type_, quality):
    """Turns the CSV's "type" (audio/video) and "quality" (max, 320kbps, 1080p, ...) into a format and
    quality as used in Options. Both empty means (None, None); anything unusable raises ValueError."""
    if not type_ and not quality:
        return None, None
    fmt = CSV_TYPES.get(type_.lower())
    if not fmt:
        raise ValueError(f'invalid type "{type_}", use {" or ".join(CSV_TYPES)}')
    qualities = AUDIO_QUALITIES if fmt == 'mp3' else VIDEO_QUALITIES
    unit = QUALITY_UNITS[fmt]
    value = quality.lower().replace(' ', '')
    if value == 'max':
        return fmt, qualities[0]
    number = value.removesuffix(unit)
    if not number.isdigit() or number not in qualities:
        valid = ', '.join(['max'] + [q + unit for q in qualities if q.isdigit()])
        raise ValueError(f'invalid quality "{quality}" for {type_.lower()}, use one of: {valid}')
    return fmt, number


def load_csv(path):
    """Returns the CSV's Items. It either has a header with a "url" column and optionally "folder" (the
    subfolder of the output folder to save into), "type" and "quality" (see parse_type_quality), or just
    URLs in the first column. Blank rows and rows starting with # are ignored. Rows with an invalid type
    or quality come back with `error` set."""
    with open(path, newline='', encoding='utf-8-sig') as f:
        rows = [r for r in csv.reader(f) if r and r[0].strip() and not r[0].strip().startswith('#')]
    if not rows:
        return []
    header = [c.strip().lower() for c in rows[0]]
    if 'url' not in header:
        return [Item(r[0].strip()) for r in rows]

    items = []
    for r in rows[1:]:
        row = dict(zip(header, (c.strip() for c in r)))
        if not row.get('url'):
            continue
        fmt = quality = error = None
        try:
            fmt, quality = parse_type_quality(row.get('type', ''), row.get('quality', ''))
        except ValueError as err:
            error = str(err)
        items.append(Item(row['url'], row.get('folder') or None, fmt, quality, error))
    return items


class Downloader:
    def __init__(self, options, emit):
        self.opts = options
        self.emit = emit
        self.stop_requested = threading.Event()
        self.rate_limited = threading.Event()  # Once YouTube blocks us, the remaining items are left for later
        self.skip_cookies = threading.Event()  # Set once the browser's YouTube login turns out to be stale
        self._lock = threading.Lock()
        self.failed_urls = []                  # "url  (reason)" for URLs that were skipped
        self._local = threading.local()        # Per-thread time of the last progress event

    def stop(self):
        """Cancels the running downloads; their partial files are resumed next time."""
        self.stop_requested.set()

    def halted(self):
        return self.stop_requested.is_set() or self.rate_limited.is_set()

    def log(self, message):
        self.emit(Log(message))

    # ---- yt-dlp options ----

    def base_opts(self):
        return {
            'logger': SilentLogger(),
            'quiet': True,
            'no_warnings': True,
            'noprogress': True,
            # Lets yt-dlp solve YouTube's JS challenges; logged-in requests fail without it
            **({'js_runtimes': {'node': {'path': None}}, 'remote_components': ['ejs:github']}
               if shutil.which('node') else {}),
            'retries': 10,
            'fragment_retries': 10,
            'continuedl': True,  # Resume half-finished .part files
            'cookiesfrombrowser': (self.opts.cookies,) if self.uses_cookies() else None,
        }

    def uses_cookies(self):
        return self.opts.cookies != 'none' and not self.skip_cookies.is_set()

    def drop_cookies(self):
        """Continues without the browser's login, which YouTube rejected."""
        with self._lock:
            if self.skip_cookies.is_set():
                return
            self.skip_cookies.set()
        self.log(f"Your YouTube login in {self.opts.cookies} looks out of date (YouTube says \"The page needs "
                 "to be reloaded\"), so the rest is downloaded without it. To use it again, open YouTube in "
                 f"{self.opts.cookies}, check you're still logged in, play a video, then close the browser.")

    def target_for(self, item):
        return Target(item.format or self.opts.format, item.quality or self.opts.quality, self.opts.quality_in_name)

    def format_opts(self, target):
        postprocessors = []
        if target.format == 'mp3':
            opts = {'format': 'bestaudio/best'}
            postprocessors.append({'key': 'FFmpegExtractAudio', 'preferredcodec': 'mp3',
                                   'preferredquality': target.quality})
        else:
            res = 'res' if target.quality == 'best' else f'res:{target.quality}'
            opts = {
                'format': 'bv*+ba/b',
                # Highest resolution up to the limit, then H.264 + AAC where available so the .mp4
                # plays everywhere (YouTube only has H.264 up to 1080p; above that VP9/AV1 is used)
                'format_sort': [res, 'vcodec:h264', 'acodec:aac'],
                'merge_output_format': 'mp4',
            }
        if self.opts.metadata:
            postprocessors.append({'key': 'FFmpegMetadata', 'add_metadata': True})
        return {**opts, 'postprocessors': postprocessors}

    # ---- naming ----

    def base_name(self, entry, naming=None):
        """File name (before sanitising) for a naming style (the chosen one by default):
        "Title" or "Title - Channel"."""
        title = entry.get('title') or entry['id']
        artist = entry_artist(entry)
        if (naming or self.opts.naming) == 'title_channel' and artist and artist.lower() != title.lower():
            return f"{title} - {artist}"
        return title

    def assign_stems(self, entries, targets, output_dir, naming=None):
        """Gives every entry of one folder its own output path (without extension), following the
        naming style so already-downloaded files are recognised. Different videos sharing a name
        (covers, remixes, re-uploads) get the artist, or failing that the video ID, appended.
        `targets` maps video IDs to Targets, which all have the same format."""
        naming = naming or self.opts.naming
        ext = targets[entries[0]['id']].ext
        outtmpl = os.path.join(output_dir, '%(title)s.%(ext)s')
        with yt_dlp.YoutubeDL({**self.base_opts(), 'outtmpl': outtmpl}) as ydl:
            def stem_for(entry, name):
                info = {'id': entry['id'], 'title': name + targets[entry['id']].name_tag(), 'ext': ext[1:]}
                return os.path.splitext(ydl.prepare_filename(info))[0]

            groups = defaultdict(list)
            for entry in entries:
                groups[stem_for(entry, self.base_name(entry, naming)).lower()].append(entry)  # Windows ignores case

            stems = {}
            used = set(groups)
            for group in groups.values():
                plain = stem_for(group[0], self.base_name(group[0], naming))
                owner = group[0]
                if len(group) > 1 and os.path.exists(plain + ext):
                    # Earlier runs saved only one of these under the plain name; its length tells us which one
                    have = file_duration(plain + ext)
                    timed = [e for e in group if e.get('duration') and have]
                    best = min(timed, key=lambda e: abs(e['duration'] - have), default=None)
                    if best and abs(best['duration'] - have) <= DURATION_TOLERANCE + 2:
                        owner = best
                for entry in group:
                    if entry is owner:
                        stems[entry['id']] = plain
                        continue
                    artist = entry_artist(entry)
                    if naming == 'title_channel' or artist.lower() == (entry.get('title') or '').lower():
                        artist = ''  # Already in the name, or e.g. a "Stereo Love - Topic" channel; the ID is more useful
                    for suffix in filter(None, (artist, entry['id'])):
                        stem = stem_for(entry, f"{self.base_name(entry, naming)} ({suffix})")
                        if stem.lower() not in used:
                            break
                    used.add(stem.lower())
                    stems[entry['id']] = stem
        return stems

    # ---- resolving URLs ----

    def fetch(self, url, cookies=True):
        """Returns (playlist title or None, entries). A single video comes back as a one-entry list."""
        opts = {**self.base_opts(), 'extract_flat': 'in_playlist'}
        if not cookies:
            opts['cookiesfrombrowser'] = None
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
        if 'entries' in info:
            return info.get('title'), [e for e in info['entries'] or [] if e]
        return None, [info]

    def fetch_with_fallback(self, url):
        try:
            return self.fetch(url)
        except DownloadError as err:
            if not (needs_login(err) and self.uses_cookies()):
                raise
        # Usually the browser's login is out of date; a public playlist loads fine without it
        return self.fetch(url, cookies=False)

    def url_failed(self, url, err):
        """Notes a URL that can't be used; the run carries on with the other URLs."""
        if needs_login(err):
            reason = f"needs a working YouTube login: it's private, or your login in {self.opts.cookies} is out of date"
        else:
            reason = clean_error(err)
        with self._lock:
            self.failed_urls.append(f"{url}  ({reason})")
        self.log(f"Skipped {url}: {reason}")

    def resolve(self, item):
        """Returns (output_dir, entries) for one Item. A playlist goes into a subfolder named after it,
        a single video into the output folder itself, unless the item's folder says otherwise."""
        url = item.url
        if item.error:
            self.url_failed(url, item.error)
            return None, []
        if self.halted():
            return None, []
        try:
            playlist_title, entries = self.fetch_with_fallback(url)
        except Exception as err:  # Whatever goes wrong with one URL, the others still get downloaded
            if isinstance(err, DownloadError) and is_rate_limit(err):
                self.rate_limited.set()
            self.url_failed(url, err)
            return None, []
        sub = item.folder or (sanitize_filename(playlist_title).strip() if playlist_title else '')
        output_dir = os.path.normpath(os.path.join(self.opts.output, sub))
        if playlist_title:
            self.log(f'Playlist "{playlist_title}": {len(entries)} items -> {output_dir} ({self.target_for(item)})')
        else:
            self.log(f"Video: {entries[0].get('title') or url} ({self.target_for(item)})")
        return output_dir, entries

    def plan(self, items):
        """Resolves all Items and returns the jobs. Entries are grouped per output folder and format first,
        so the same video listed twice is downloaded once (in the quality listed first) and unrelated
        videos never fight over one file name."""
        with ThreadPoolExecutor(max_workers=FETCH_WORKERS) as pool:
            resolved = list(pool.map(self.resolve, items))

        groups = defaultdict(dict)  # (output_dir, format) -> {video id: (entry, target)}, in listing order
        for item, (output_dir, entries) in zip(items, resolved):
            target = self.target_for(item)
            for entry in entries:
                groups[output_dir, target.format].setdefault(entry['id'], (entry, target))

        other_naming = 'title' if self.opts.naming == 'title_channel' else 'title_channel'
        locks = defaultdict(threading.Lock)
        jobs = []
        for (output_dir, _), group in groups.items():
            os.makedirs(output_dir, exist_ok=True)
            entries = [entry for entry, _ in group.values()]
            targets = {video_id: target for video_id, (_, target) in group.items()}
            stems = self.assign_stems(entries, targets, output_dir)
            other = self.assign_stems(entries, targets, output_dir, other_naming)
            jobs += [Job(e, stems[e['id']], output_dir, other[e['id']], targets[e['id']],
                         locks[stems[e['id']].lower()]) for e in entries]
        return jobs

    def find_renames(self, jobs):
        """Missing files that were already downloaded under the other naming style, as
        (job, old path, new path)."""
        # Files that belong to another video under the new naming
        taken = {(job.target.format, job.stem.lower()) for job in jobs}
        renames = []
        for job in jobs:
            old, target = job.other_stem, job.target
            if (target.format, old.lower()) in taken or target.is_complete(job.stem) or not target.is_complete(old):
                continue
            path = target.finished_file(old)
            renames.append((job, path, job.stem + path[len(old):]))  # Keeps a " [1080p].mp4" tag
        return renames

    def offer_renames(self, jobs):
        """Asks whether files downloaded under the other naming style should be renamed instead of
        downloaded again, and renames them if so."""
        renames = self.find_renames(jobs)
        if not renames:
            return
        reply = queue.Queue()
        self.emit(AskRename([(old, new) for _, old, new in renames], reply))
        answer = None
        while answer is None and not self.stop_requested.is_set():
            try:
                answer = reply.get(timeout=0.25)
            except queue.Empty:
                pass
        if not answer:
            return
        done = 0
        for job, old, new in renames:
            try:
                job.target.remove_partials(job.stem)  # An unfinished download under the new name is no longer needed
                os.rename(old, new)
                done += 1
            except OSError as err:
                self.log(f"Couldn't rename {old}: {err}")
        self.log(f"Renamed {done} file(s) to the new naming style.")

    # ---- downloading ----

    def progress_hook(self, d):
        if self.stop_requested.is_set():
            raise DownloadCancelled()
        key = threading.current_thread().name
        if d['status'] == 'finished':
            self.emit(FileProcessing(key))
        elif d['status'] == 'downloading':
            now = time.monotonic()
            if now - getattr(self._local, 'last', 0) >= PROGRESS_INTERVAL:
                self._local.last = now
                self.emit(FileProgress(key, d.get('downloaded_bytes') or 0,
                                       d.get('total_bytes') or d.get('total_bytes_estimate'),
                                       d.get('speed'), d.get('eta')))

    def download(self, video_id, job):
        opts = {
            **self.base_opts(),
            **self.format_opts(job.target),
            'outtmpl': job.stem.replace('%', '%%') + '.%(ext)s',
            'progress_hooks': [self.progress_hook],
            'sleep_interval': 1,       # Small random pause before each download to avoid getting rate-limited
            'max_sleep_interval': 3,
        }
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(f"https://www.youtube.com/watch?v={video_id}")
        if job.target.format == 'mp3':
            job.result = f"MP3 | {job.target.quality}kbps"
            return
        resolution = video_resolution(info)
        job.result = f"MP4 | {resolution}P" if resolution else "MP4"
        path = job.stem + '.mp4'
        if job.target.video_tagged() and resolution and os.path.exists(path):
            os.replace(path, f"{job.stem} [{resolution}p].mp4")

    def try_download(self, video_id, job):
        """Returns None on success, otherwise the error. Rate-limit errors are raised instead."""
        with_cookies = self.uses_cookies()
        try:
            self.download(video_id, job)
            return None
        except DownloadError as err:
            if is_rate_limit(err):
                raise
            if with_cookies and is_stale_login(err):
                self.drop_cookies()
                return self.try_download(video_id, job)
            return err

    def find_alternative(self, entry):
        """Topic / "Artist - Topic" tracks are sometimes blocked under their own ID, while YouTube Music
        silently plays another upload of the same song. Search for that upload, matching on duration."""
        query = f"{entry_artist(entry)} {entry.get('title', '')}".strip()
        want = entry.get('duration')
        searches = [
            f"https://music.youtube.com/search?q={urllib.parse.quote(query)}#songs",
            f"ytsearch{SEARCH_CANDIDATES}:{query}",
        ]
        opts = {**self.base_opts(), 'extract_flat': 'in_playlist', 'playlistend': SEARCH_CANDIDATES}
        with yt_dlp.YoutubeDL(opts) as ydl:
            def extract(url):
                if self.stop_requested.is_set():
                    raise DownloadCancelled()
                try:
                    return ydl.extract_info(url, download=False)
                except DownloadError as err:
                    if is_rate_limit(err):
                        raise
                    return None

            for search in searches:
                for cand in (extract(search) or {}).get('entries') or []:
                    if not cand or cand.get('id') == entry['id']:
                        continue
                    if want is None:
                        return cand['id']
                    info = extract(f"https://www.youtube.com/watch?v={cand['id']}")
                    if info and info.get('duration') and abs(info['duration'] - want) <= DURATION_TOLERANCE:
                        return cand['id']
        return None

    def download_with_fallback(self, job, title):
        entry = job.entry
        error = self.try_download(entry['id'], job)
        if error and job.target.has_partials(job.stem):
            # Leftovers from an interrupted run (e.g. a finished .part that couldn't be renamed, which
            # makes resuming fail with HTTP 416, or a corrupt .webm). Start this one from scratch.
            job.target.remove_partials(job.stem)
            error = self.try_download(entry['id'], job)
        if not error:
            return 'ok', f'{title} | {job.result}'

        if not entry.get('title'):
            # Nothing to search for; guessing would download the wrong song
            return 'failed', f'{title} (unavailable, no title to search for)'

        alt_id = self.find_alternative(entry)
        if not alt_id:
            return 'failed', f'{title} ({entry["id"]}): {clean_error(error)}; no alternative with the same length found'
        job.target.remove_partials(job.stem)  # Don't let the alternative "resume" the original video's partial file
        self.download(alt_id, job)
        return 'ok', f'{title} | {job.result}  (unavailable, used alternative {alt_id})'

    def process(self, job):
        with job.lock:  # An MP3 and MP4 of the same name share temporary files, so they take turns
            return self._process(job)

    def _process(self, job):
        entry = job.entry
        title = entry.get('title') or entry['id']
        if title in UNAVAILABLE_TITLES:
            return 'failed', f'{title} ({entry["id"]})'
        if job.target.is_complete(job.stem):
            return 'skipped', title
        if self.halted():
            return 'pending', title

        key = threading.current_thread().name
        self.emit(FileStarted(key, title))
        try:
            return self.download_with_fallback(job, title)
        except DownloadCancelled:
            return 'pending', title
        except DownloadError as err:
            if is_rate_limit(err):
                self.rate_limited.set()
                return 'pending', title
            raise
        finally:
            self.emit(FileEnded(key))

    def check_cookies(self):
        """Reads the browser's cookies once up front, so a problem shows up as one clear message
        instead of every download failing."""
        if self.opts.cookies == 'none':
            return True
        try:
            extract_cookies_from_browser(self.opts.cookies, logger=SilentLogger())
            return True
        except Exception as err:
            self.log(f"Couldn't read cookies from {self.opts.cookies}: {clean_error(err)}\n"
                     "Close that browser and try again, pick another browser under Cookies, or choose 'none'.")
            return False

    def write_failed_urls(self):
        path = os.path.join(self.opts.output, 'failed_urls.txt')
        try:
            os.makedirs(self.opts.output, exist_ok=True)
            with open(path, 'w', encoding='utf-8') as f:
                f.write('\n'.join(self.failed_urls))
            self.log(f"{len(self.failed_urls)} URL(s) were skipped; listed with the reason in {path}")
        except OSError as err:
            self.log(f"Couldn't write {path}: {err}")

    def run(self, items):
        """Downloads everything behind `items` (Items). Blocks until done or stopped."""
        try:
            if self.check_cookies():
                self._run(items)
        finally:
            self.emit(Finished())

    def _run(self, items):
        self.emit(Phase(f"Fetching {len(items)} URL(s)..."))
        jobs = self.plan(items)
        if self.failed_urls:
            self.write_failed_urls()
        self.offer_renames(jobs)
        to_download = sum(not job.target.is_complete(job.stem) for job in jobs)
        self.log(f"\n{len(jobs)} item(s) in total, {len(jobs) - to_download} already downloaded, "
                 f"{to_download} to download.\n")
        self.emit(Started(len(jobs), to_download))

        counts = dict.fromkeys(('ok', 'skipped', 'failed', 'pending'), 0)
        failed = defaultdict(list)  # output_dir -> messages
        with ThreadPoolExecutor(max_workers=max(1, self.opts.workers), thread_name_prefix='dl') as pool:
            futures = {pool.submit(self.process, job): job for job in jobs}
            for done, future in enumerate(as_completed(futures), 1):
                job = futures[future]
                try:
                    status, msg = future.result()
                except Exception as err:
                    status, msg = 'failed', f"{job.entry.get('title')} ({job.entry['id']}): {clean_error(err)}"
                counts[status] += 1
                if status == 'failed':
                    failed[job.output_dir].append(msg)
                if status in ('ok', 'failed'):
                    self.log(f"[{done}/{len(jobs)}] {status.upper():6} {msg}")
                self.emit(ItemDone(status))

        for output_dir, msgs in failed.items():
            path = os.path.join(output_dir, 'failed.txt')
            with open(path, 'w', encoding='utf-8') as f:
                f.write('\n'.join(msgs))
            self.log(f"Failed items listed in {path}")

        self.log(f"\nDownloaded: {counts['ok']}, already had: {counts['skipped']}, failed: {counts['failed']}"
                 + (f", left for later: {counts['pending']}" if counts['pending'] else '')
                 + (f", URLs skipped: {len(self.failed_urls)}" if self.failed_urls else ''))
        if self.rate_limited.is_set():
            self.log("YouTube rate-limited this IP, so the rest was left for later. Wait a while (an hour or so) "
                     "and start again; finished files are skipped. If it keeps happening, use fewer parallel "
                     "downloads and make sure you're logged into YouTube in the browser chosen under Cookies.")
        elif self.stop_requested.is_set():
            self.log("Stopped. Start again to resume where you left off.")
