"""Converts downloaded MP4s, choosing what to do by folder:

  - inside a "Music" folder:  MP4 -> MP3 (320 kbps, the highest MP3 allows)
  - in any other folder:      videos above 1080p -> 1080p; 1080p and lower are left alone

Originals are kept unless --delete-originals is given. Needs ffmpeg and ffprobe on the PATH.

  python convert.py --dry-run             show what would be done
  python convert.py                       convert everything in Downloads
  python convert.py "D:\\Videos" "E:\\More"  convert other folders instead
"""
import argparse
import ctypes
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

DEFAULT_FOLDER = Path(__file__).resolve().parent / 'Downloads'
MUSIC_FOLDER = 'music'     # Compared in lower case
MAX_SIDE = 1080            # The shorter side, as YouTube labels it (a 1080x1920 Short is 1080p)
MP3_KBPS = 320
DURATION_TOLERANCE = 2.0   # Seconds a converted file may differ from its source
HDR_TRANSFERS = ('smpte2084', 'arib-std-b67')

QUALITY_TAG = re.compile(r' \[\d+(p|kbps)\]$')
# Separate streams and unmerged files that yt-dlp is still working on, e.g. "Title.f137.mp4"
UNFINISHED = re.compile(r'\.(f\d+(-\w+)?|temp)\.mp4$', re.IGNORECASE)

# Same width/height test for every video, so portrait ones are scaled by their width
SIZE = f"w='if(gte(iw,ih),-2,{MAX_SIDE})':h='if(gte(iw,ih),{MAX_SIDE},-2)'"
# NVIDIA: decoding, scaling and encoding all stay on the GPU, which is about twice as fast
GPU_INPUT = ['-hwaccel', 'cuda', '-hwaccel_output_format', 'cuda']
GPU_VIDEO = ['-vf', f'scale_cuda={SIZE}:interp_algo=lanczos:format=yuv420p',
             '-c:v', 'h264_nvenc', '-preset', 'p4', '-tune', 'hq', '-rc', 'vbr', '-cq', '23', '-b:v', '0']
CPU_VIDEO = ['-vf', f'scale={SIZE}:flags=lanczos,format=yuv420p',
             '-c:v', 'libx264', '-preset', 'medium', '-crf', '20']


class ConversionError(Exception):
    pass


def probe(path):
    """Returns ffprobe's streams and format info for a file."""
    result = subprocess.run(
        ['ffprobe', '-v', 'error', '-of', 'json', '-show_entries',
         'format=duration:stream=codec_type,width,height,duration,color_transfer:stream_disposition=attached_pic',
         str(path)],
        capture_output=True, encoding='utf-8', errors='replace')
    if result.returncode != 0:
        raise ConversionError(f'unreadable file: {result.stderr.strip()}')
    return json.loads(result.stdout)


def find_stream(info, kind):
    for stream in info.get('streams', []):
        if stream.get('codec_type') == kind and not stream.get('disposition', {}).get('attached_pic'):
            return stream
    return None


def duration(info, kind):
    """Length of the first audio/video stream, or of the whole file if the stream doesn't say."""
    stream = find_stream(info, kind)
    if stream is None:
        return None
    value = stream.get('duration') or info.get('format', {}).get('duration')
    return float(value) if value else None


def same_length(source_info, output, kind):
    try:
        expected, actual = duration(source_info, kind), duration(probe(output), kind)
    except ConversionError:
        return False
    return expected is not None and actual is not None and abs(expected - actual) <= DURATION_TOLERANCE


def has_nvenc():
    """Whether the NVIDIA encoder really works here; ffmpeg lists it even without a suitable GPU."""
    return subprocess.run(
        ['ffmpeg', '-v', 'quiet', '-nostdin', '-f', 'lavfi', '-i', 'color=black:s=1280x720:d=0.2',
         '-c:v', 'h264_nvenc', '-f', 'null', '-'],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0


def keep_awake():
    """Stops Windows from going to sleep until this script ends; the screen may still turn off."""
    if sys.platform == 'win32':
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000001)  # ES_CONTINUOUS | ES_SYSTEM_REQUIRED


def mp3_args():
    return ['-map', '0:a:0', '-map_metadata', '0', '-c:a', 'libmp3lame', '-b:a', f'{MP3_KBPS}k',
            '-compression_level', '0', '-id3v2_version', '3', '-f', 'mp3']


def video_args(picture_args):
    # Audio and subtitles are copied, so only the picture is re-encoded
    return ['-map', '0:V:0', '-map', '0:a?', '-map', '0:s?', '-map_metadata', '0', *picture_args,
            '-c:a', 'copy', '-c:s', 'copy', '-movflags', '+faststart', '-f', 'mp4']


def convert(source, source_info, output, args, kind, input_args=()):
    """Converts into a temporary file that only gets its final name once it's complete."""
    temp = output.with_name(output.name + '.tmp')
    progress = ['-stats'] if sys.stderr.isatty() else []
    try:
        result = subprocess.run(['ffmpeg', '-v', 'error', *progress, '-nostdin', '-y', *input_args,
                                 '-i', str(source), *args, str(temp)])
        if result.returncode != 0:
            raise ConversionError(f'ffmpeg failed (exit code {result.returncode})')
        if not same_length(source_info, temp, kind):
            raise ConversionError("the converted file's length doesn't match the original")
        os.replace(temp, output)
    finally:
        temp.unlink(missing_ok=True)


def convert_video(source, source_info, output, use_gpu):
    if use_gpu:
        try:
            return convert(source, source_info, output, video_args(GPU_VIDEO), 'video', GPU_INPUT)
        except ConversionError as err:
            print(f'GPU conversion failed ({err}), trying the CPU', flush=True)
    convert(source, source_info, output, video_args(CPU_VIDEO), 'video')


def is_music(path, root):
    folders = (root.name, *path.relative_to(root).parts[:-1])
    return any(folder.lower() == MUSIC_FOLDER for folder in folders)


def find_mp4s(roots):
    """All finished MP4s below the folders as {path: is it music}, without duplicates."""
    found = {}
    for root in roots:
        for path in sorted(root.rglob('*')):
            if path.suffix.lower() == '.mp4' and path.is_file() and not UNFINISHED.search(path.name):
                found.setdefault(path, is_music(path, root))
    return found


def process(path, music, options, use_gpu):
    """Handles one file and returns 'converted', 'done' (converted earlier) or 'unchanged'."""
    info = probe(path)
    title = QUALITY_TAG.sub('', path.stem)
    if music:
        kind = 'audio'
        if find_stream(info, kind) is None:
            raise ConversionError('it has no audio')
        output = path.with_name(f'{title} [{MP3_KBPS}kbps].mp3')
        change = f'MP3 {MP3_KBPS} kbps'
    else:
        kind = 'video'
        video = find_stream(info, kind)
        if video is None:
            raise ConversionError('it has no video')
        side = min(video['width'], video['height'])
        if side <= MAX_SIDE:
            return 'unchanged'
        if video.get('color_transfer') in HDR_TRANSFERS:
            raise ConversionError('HDR video; a plain conversion would wash out its colours')
        output = path.with_name(f'{title} [{MAX_SIDE}p].mp4')
        if output == path:  # Tagged 1080p although it's larger
            output = path.with_name(f'{title} (converted) [{MAX_SIDE}p].mp4')
        change = f'{side}p -> {MAX_SIDE}p'

    if output.exists():
        if not same_length(info, output, kind):
            raise ConversionError(f'"{output.name}" already exists but has a different length; neither was touched')
        status = 'done'
    else:
        print(f'{change}: {path}', flush=True)
        if not options.dry_run:
            if music:
                convert(path, info, output, mp3_args(), kind)
            else:
                convert_video(path, info, output, use_gpu)
        status = 'converted'

    if options.delete_originals:
        print(f'{"Would delete" if options.dry_run else "Deleting"} original: {path}', flush=True)
        if not options.dry_run:
            path.unlink()
    return status


def parse_args():
    parser = argparse.ArgumentParser(
        description='Converts MP4s in Music folders to MP3, and other MP4s above 1080p to 1080p.')
    parser.add_argument('folders', nargs='*', type=Path, default=[DEFAULT_FOLDER],
                        help='folders to search, including subfolders (default: Downloads next to this script)')
    parser.add_argument('--dry-run', action='store_true', help='only show what would be done')
    parser.add_argument('--delete-originals', action='store_true',
                        help='delete each original once its converted file is complete')
    return parser.parse_args()


def main():
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(errors='replace')  # Titles can contain characters the console can't show
    options = parse_args()

    missing = [tool for tool in ('ffmpeg', 'ffprobe') if not shutil.which(tool)]
    if missing:
        sys.exit(f'Not found on the PATH: {", ".join(missing)}')
    roots = [folder.resolve() for folder in options.folders]
    for root in roots:
        if not root.is_dir():
            sys.exit(f'Folder not found: {root}')

    files = find_mp4s(roots)
    use_gpu = has_nvenc()
    print(f'{len(files)} MP4 files found. Converting videos on the {"GPU" if use_gpu else "CPU"}.', flush=True)
    if not options.dry_run:
        keep_awake()

    counts = {'converted': 0, 'done': 0, 'unchanged': 0}
    failed = []
    try:
        for path, music in files.items():
            try:
                counts[process(path, music, options, use_gpu)] += 1
            except (ConversionError, OSError) as err:
                print(f'Skipped {path}: {err}', flush=True)
                failed.append(path)
    except KeyboardInterrupt:
        print('\nStopped. Run it again to continue with the remaining files.')

    print(f'\n{"To convert" if options.dry_run else "Converted"}: {counts["converted"]}, '
          f'already converted: {counts["done"]}, '
          f'left as is (1080p or lower): {counts["unchanged"]}, skipped with a problem: {len(failed)}')
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
