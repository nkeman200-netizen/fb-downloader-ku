from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse
import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
import uuid

from flask import Flask, Response, jsonify, render_template, request, stream_with_context
import yt_dlp

# ---------------------------------------------------------------------------
# Konfigurasi Aplikasi (dioptimalkan untuk Proxmox LXC + Cloudflare Tunnel)
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("media_downloader")

app = Flask(__name__)

DOWNLOAD_DIR = Path(os.environ.get("DOWNLOAD_DIR", "/tmp/media_downloader"))
DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)

MAX_DURATION_SECONDS = int(os.environ.get("MAX_DURATION_SECONDS", "1200"))  # 20 menit
MAX_FILESIZE_MB = int(os.environ.get("MAX_FILESIZE_MB", "600"))
MIN_FREE_DISK_MB = int(os.environ.get("MIN_FREE_DISK_MB", "1024"))  # sisakan >= 1 GB di LXC
MAX_TEMP_USAGE_MB = int(os.environ.get("MAX_TEMP_USAGE_MB", "1024"))  # batas folder temp
FILE_TTL_SECONDS = int(os.environ.get("FILE_TTL_SECONDS", "600"))  # auto-hapus setelah 10 menit
MAX_WORKERS = int(os.environ.get("MAX_WORKERS", "1"))  # 1 job aktif sekaligus agar hemat RAM LXC
YOUTUBE_MAX_HEIGHT = int(os.environ.get("YOUTUBE_MAX_HEIGHT", "1080"))
COOKIES_DIR = Path(os.environ.get("COOKIES_DIR", "/app/cookies"))
COOKIES_FILE = os.environ.get("COOKIES_FILE", "/app/cookies/cookies.txt")
POT_SERVER_URL = os.environ.get("POT_SERVER_URL", "").strip()
ALLOW_ALL_DOMAINS = os.environ.get("ALLOW_ALL_DOMAINS", "0") == "1"

# Format selector per platform — WAJIB prioritaskan H.264 (avc1/h264) + AAC (mp4a)
# agar 100% bisa diputar di Galeri HP & WhatsApp (hindari HEVC/bytevc1, AV1, VP9, Opus)
CUSTOM_YTDLP_FORMAT = os.environ.get("YTDLP_FORMAT", "").strip()
DEFAULT_BEST_MP4_FORMAT = (
    "bestvideo[ext=mp4][vcodec^=avc1]+bestaudio[ext=m4a][acodec^=mp4a]/"
    "bestvideo[vcodec^=avc1]+bestaudio[acodec^=mp4a]/"
    "bestvideo[vcodec^=h264]+bestaudio[acodec^=mp4a]/"
    "best[ext=mp4][vcodec^=avc1][acodec^=mp4a]/"
    "best[ext=mp4][vcodec^=h264]/"
    "bestvideo[ext=mp4]+bestaudio[ext=m4a]/"
    "bestvideo+bestaudio/best[ext=mp4]/best"
)
TIKTOK_NO_WATERMARK_FORMAT = (
    "best[ext=mp4][vcodec^=h264][format_note!*=?watermark][format_id!*=?download]/"
    "best[ext=mp4][vcodec^=avc1][format_note!*=?watermark][format_id!*=?download]/"
    "best[ext=mp4][vcodec^=h264][format_note!*=?watermark]/"
    "best[ext=mp4][vcodec^=avc1][format_note!*=?watermark]/"
    "best[ext=mp4][format_note!*=?watermark][format_id!*=?download]/"
    "best[ext=mp4][format_note!*=?watermark]/"
    "bestvideo[ext=mp4][vcodec^=h264]+bestaudio[ext=m4a]/"
    "bestvideo[ext=mp4]+bestaudio[ext=m4a]/"
    "best[ext=mp4]/best"
)

PLATFORM_DOMAINS: dict[str, tuple[str, ...]] = {
    "facebook": (
        "facebook.com",
        "fb.watch",
        "fb.com",
        "m.facebook.com",
        "web.facebook.com",
        "l.facebook.com",
    ),
    "youtube": (
        "youtube.com",
        "youtu.be",
        "m.youtube.com",
        "music.youtube.com",
        "youtube-nocookie.com",
    ),
    "x": (
        "x.com",
        "twitter.com",
        "mobile.twitter.com",
        "mobile.x.com",
        "t.co",
        "fxtwitter.com",
        "vxtwitter.com",
        "fixupx.com",
    ),
    "tiktok": (
        "tiktok.com",
        "m.tiktok.com",
        "vm.tiktok.com",
        "vt.tiktok.com",
    ),
    "instagram": (
        "instagram.com",
        "m.instagram.com",
        "instagr.am",
        "ddinstagram.com",
    ),
}

PLATFORM_LABELS = {
    "facebook": "Facebook",
    "youtube": "YouTube",
    "x": "X (Twitter)",
    "tiktok": "TikTok",
    "instagram": "Instagram",
    "other": "Video",
}


# ---------------------------------------------------------------------------
# Utilitas Platform, Validasi, & Sanitasi
# ---------------------------------------------------------------------------
def detect_platform(url: str) -> str | None:
    """Validasi URL dan deteksi platform (facebook, youtube, x, tiktok, instagram)."""
    try:
        parsed = urlparse(url.strip())
    except ValueError:
        return None

    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None

    host = parsed.hostname.lower() if parsed.hostname else ""
    if not host:
        return None

    for platform, domains in PLATFORM_DOMAINS.items():
        if any(host == d or host.endswith(f".{d}") for d in domains):
            return platform

    return "other" if ALLOW_ALL_DOMAINS else None


def normalize_url(url: str) -> str:
    """Normalisasi minor untuk link mirror X dan Instagram."""
    cleaned = url.strip()
    parsed = urlparse(cleaned)
    host = (parsed.hostname or "").lower()
    if host in ("fxtwitter.com", "vxtwitter.com", "fixupx.com"):
        return cleaned.replace(host, "x.com", 1)
    if host == "ddinstagram.com":
        return cleaned.replace(host, "instagram.com", 1)
    return cleaned


def sanitize_filename(title: str, ext: str = "mp4") -> str:
    """Buat nama file aman untuk Android, iOS, dan Desktop."""
    clean = re.sub(r'[\\/*?:"<>|\r\n\t]+', " ", title or "video")
    clean = re.sub(r"\s+", " ", clean).strip(" .")
    if not clean:
        clean = "video"
    clean = clean[:90].strip(" .")
    ext_clean = re.sub(r"[^a-zA-Z0-9]+", "", ext or "mp4").lower() or "mp4"
    return f"{clean}.{ext_clean}"


def build_content_disposition(filename: str) -> str:
    """Header Content-Disposition dengan fallback ASCII + RFC 5987 UTF-8."""
    ascii_name = filename.encode("ascii", "ignore").decode("ascii").strip()
    if not ascii_name or ascii_name.startswith("."):
        ext = Path(filename).suffix or ".mp4"
        ascii_name = f"video{ext}"
    ascii_name = ascii_name.replace('"', "")
    utf8_name = quote(filename, safe="")
    return f'attachment; filename="{ascii_name}"; filename*=UTF-8\'\'{utf8_name}'


def format_resolution(entry: dict[str, Any], fmt: dict[str, Any] | None = None) -> str:
    source = fmt or entry
    height = source.get("height")
    if height:
        return f"{height}p"
    resolution = source.get("resolution")
    if resolution and resolution != "audio only":
        return str(resolution)
    return "HD"


def resolve_cookies_file(platform: str | None) -> str | None:
    """Prioritaskan cookies per platform (mis. /app/cookies/instagram.txt), lalu cookies.txt global."""
    if platform:
        platform_file = COOKIES_DIR / f"{platform}.txt"
        if platform_file.is_file() and platform_file.stat().st_size > 0:
            return str(platform_file)

    if COOKIES_FILE:
        fallback = Path(COOKIES_FILE)
        if fallback.is_file() and fallback.stat().st_size > 0:
            return str(fallback)

    return None


def get_format_selector(platform: str) -> str:
    """Pilih format selector optimal sesuai platform dan batas resolusi LXC."""
    if CUSTOM_YTDLP_FORMAT:
        return CUSTOM_YTDLP_FORMAT

    if platform == "youtube":
        h = YOUTUBE_MAX_HEIGHT
        return (
            f"bestvideo[height<={h}][ext=mp4][vcodec^=avc1]+bestaudio[ext=m4a][acodec^=mp4a]/"
            f"bestvideo[height<={h}][vcodec^=avc1]+bestaudio[acodec^=mp4a]/"
            f"bestvideo[height<={h}][vcodec^=h264]+bestaudio[acodec^=mp4a]/"
            f"best[height<={h}][ext=mp4][vcodec^=avc1][acodec^=mp4a]/"
            f"bestvideo[height<={h}][ext=mp4]+bestaudio[ext=m4a]/"
            f"bestvideo[height<={h}]+bestaudio/"
            f"best[height<={h}][ext=mp4]/best[height<={h}]/best"
        )

    if platform == "tiktok":
        return TIKTOK_NO_WATERMARK_FORMAT

    return DEFAULT_BEST_MP4_FORMAT


def build_base_ydl_opts(platform: str | None = None) -> dict[str, Any]:
    opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "socket_timeout": 20,
        "retries": 3,
        "fragment_retries": 3,
        "concurrent_fragment_downloads": 2,
    }

    cookie_path = resolve_cookies_file(platform)
    if cookie_path:
        opts["cookiefile"] = cookie_path

    if POT_SERVER_URL and platform == "youtube":
        opts["extractor_args"] = {
            "youtubepot-bgutilhttp": {"base_url": [POT_SERVER_URL]},
        }

    return opts


# ---------------------------------------------------------------------------
# Utilitas Kompatibilitas Codec HP / WhatsApp (H.264 yuv420p + AAC + faststart)
# ---------------------------------------------------------------------------
def is_mobile_compatible_vcodec(vcodec: str | None) -> bool:
    if not vcodec or vcodec == "none":
        return False
    c = vcodec.lower()
    return c.startswith(("avc", "h264", "x264"))


def is_mobile_compatible_acodec(acodec: str | None) -> bool:
    if not acodec or acodec == "none":
        return True
    c = acodec.lower()
    return c.startswith(("mp4a", "aac"))


def probe_media_streams(file_path: Path) -> tuple[str | None, str | None, str | None]:
    """Kembalikan (video_codec, pix_fmt, audio_codec) memakai ffprobe."""
    if not shutil.which("ffprobe"):
        return None, None, None

    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "stream=codec_type,codec_name,pix_fmt",
        "-of",
        "json",
        str(file_path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15, check=False)
    if proc.returncode != 0:
        return None, None, None

    try:
        data = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError:
        return None, None, None

    vcodec: str | None = None
    pix_fmt: str | None = None
    acodec: str | None = None
    for stream in data.get("streams") or []:
        stype = stream.get("codec_type")
        if stype == "video" and not vcodec:
            vcodec = (stream.get("codec_name") or "").lower()
            pix_fmt = (stream.get("pix_fmt") or "").lower()
        elif stype == "audio" and not acodec:
            acodec = (stream.get("codec_name") or "").lower()

    return vcodec, pix_fmt, acodec


def ensure_mobile_compatible_mp4(file_path: Path, job_id: str) -> Path:
    """
    Pastikan output akhir adalah MP4 H.264 (yuv420p) + AAC + faststart agar
    pasti muncul thumbnail dan bisa diputar di Galeri HP & WhatsApp.
    - Jika sudah h264 + yuv420p + aac + .mp4: hanya remux faststart (-c copy) sangat cepat.
    - Jika video sudah h264 yuv420p tapi audio opus/lain: copy video + convert audio AAC.
    - Jika video HEVC/AV1/VP9/10-bit: transcode ringan ke libx264 yuv420p + AAC.
    """
    if not shutil.which("ffmpeg"):
        return file_path

    vcodec, pix_fmt, acodec = probe_media_streams(file_path)
    if not vcodec:
        return file_path

    video_ok = vcodec == "h264" and (not pix_fmt or pix_fmt == "yuv420p")
    audio_ok = acodec in (None, "aac")

    target_path = file_path.with_name("video_compat.mp4")

    if video_ok and audio_ok:
        # Remux ringan <0.3s agar moov atom selalu di depan (thumbnail Galeri/WA langsung muncul)
        cmd = [
            "ffmpeg",
            "-y",
            "-i",
            str(file_path),
            "-map",
            "0:v:0",
            "-map",
            "0:a:0?",
            "-c",
            "copy",
            "-movflags",
            "+faststart",
            str(target_path),
        ]
    elif video_ok and not audio_ok:
        update_job(
            job_id,
            status="merging",
            progress=96,
            message="Menyesuaikan audio agar kompatibel WhatsApp...",
        )
        cmd = [
            "ffmpeg",
            "-y",
            "-i",
            str(file_path),
            "-map",
            "0:v:0",
            "-map",
            "0:a:0?",
            "-c:v",
            "copy",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-movflags",
            "+faststart",
            str(target_path),
        ]
    else:
        logger.info(
            "Job %s transcode ke H.264 (asal: v=%s pix=%s a=%s)",
            job_id,
            vcodec,
            pix_fmt,
            acodec,
        )
        update_job(
            job_id,
            status="merging",
            progress=96,
            message="Mengonversi codec ke MP4 (H.264) untuk Galeri & WA...",
        )
        cmd = [
            "ffmpeg",
            "-y",
            "-i",
            str(file_path),
            "-map",
            "0:v:0",
            "-map",
            "0:a:0?",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "23",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-movflags",
            "+faststart",
            "-threads",
            "2",
            str(target_path),
        ]

    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300, check=False)
    if proc.returncode == 0 and target_path.is_file() and target_path.stat().st_size > 0:
        try:
            file_path.unlink(missing_ok=True)
        except OSError:
            pass
        return target_path

    logger.warning("Konversi kompatibilitas job %s gagal (rc=%s), pakai file asli", job_id, proc.returncode)
    target_path.unlink(missing_ok=True)
    return file_path


# ---------------------------------------------------------------------------
# Logika Hybrid: Pilih Direct URL jika resolusi terbaik sudah single MP4
# ---------------------------------------------------------------------------
def pick_direct_mp4(
    entry: dict[str, Any],
    platform: str,
    uses_cookies: bool = False,
) -> dict[str, Any] | None:
    """
    Mengembalikan format direct MP4 jika aman dipakai langsung oleh browser HP
    tanpa mengorbankan resolusi tertinggi maupun kompatibilitas Galeri/WhatsApp.

    - YouTube: selalu server-side mux (DASH split stream >360p & IP-locked CDN).
    - TikTok: selalu server-side download agar 100% tanpa watermark, H.264/AAC,
      bebas 403 CDN, dan langsung save MP4 di HP.
    - Facebook, X, & Instagram (tanpa cookies): pakai Direct URL hanya jika format
      progressive MP4 H.264 + AAC sudah menyamai resolusi tertinggi video tersebut.
    """
    if platform in ("youtube", "tiktok") or uses_cookies:
        return None

    formats = entry.get("formats") or []
    if not formats:
        direct_url = entry.get("url")
        protocol = (entry.get("protocol") or "").lower()
        ext = (entry.get("ext") or "").lower()
        vcodec = entry.get("vcodec")
        acodec = entry.get("acodec")
        # Jika codec tidak diketahui (misal extractor lama), izinkan hanya jika bukan hevc/av1/vp9
        vcodec_ok = (vcodec is None) or is_mobile_compatible_vcodec(vcodec)
        acodec_ok = is_mobile_compatible_acodec(acodec)
        if (
            direct_url
            and protocol in ("http", "https", "")
            and ext == "mp4"
            and ".m3u8" not in direct_url
            and vcodec_ok
            and acodec_ok
        ):
            return {
                "url": direct_url,
                "ext": "mp4",
                "height": entry.get("height") or 0,
                "resolution": format_resolution(entry),
            }
        return None

    video_formats = [f for f in formats if f.get("vcodec") not in (None, "none")]
    max_height = max((int(f.get("height") or 0) for f in video_formats), default=0)
    has_any_audio = any(f.get("acodec") not in (None, "none") for f in formats)

    progressive_candidates: list[dict[str, Any]] = []
    for fmt in video_formats:
        url = fmt.get("url") or ""
        ext = (fmt.get("ext") or "").lower()
        protocol = (fmt.get("protocol") or "").lower()
        vcodec = fmt.get("vcodec")
        acodec = fmt.get("acodec")

        if not url or ext != "mp4":
            continue
        if protocol not in ("http", "https") or ".m3u8" in url:
            continue
        # Wajib H.264 & AAC agar tidak rusak di Galeri HP / WhatsApp
        if vcodec and not is_mobile_compatible_vcodec(vcodec):
            continue
        if not is_mobile_compatible_acodec(acodec):
            continue
        # Jika video memang memiliki track audio, format direct wajib punya audio juga
        if has_any_audio and acodec in (None, "none"):
            continue
        progressive_candidates.append(fmt)

    if not progressive_candidates:
        return None

    progressive_candidates.sort(
        key=lambda f: (
            int(f.get("height") or 0),
            float(f.get("tbr") or 0),
            int(f.get("filesize") or f.get("filesize_approx") or 0),
        ),
        reverse=True,
    )
    best_prog = progressive_candidates[0]
    best_prog_height = int(best_prog.get("height") or 0)

    # Jika ada stream terpisah yang lebih tinggi resolusinya (mis. FB/IG 1080p DASH vs 360p SD),
    # gunakan jalur server-side muxing agar user tetap mendapat resolusi tertinggi.
    if max_height > 0 and best_prog_height < max_height:
        return None

    return {
        "url": best_prog["url"],
        "ext": "mp4",
        "height": best_prog_height,
        "resolution": format_resolution(entry, best_prog),
    }


def extract_entries(info: dict[str, Any]) -> list[dict[str, Any]]:
    if info.get("_type") == "playlist" or info.get("entries"):
        entries = [e for e in (info.get("entries") or []) if isinstance(e, dict)]
        return entries[:10]
    return [info]


def classify_error(err: Exception, platform: str | None) -> str:
    msg = str(err).lower()
    if "sign in to confirm" in msg or "not a bot" in msg:
        return (
            "YouTube memblokir sementara IP server ini. "
            "Tambahkan cookies/youtube.txt atau aktifkan PO Token provider di server."
        )
    if "no video formats found" in msg or "there is no video in this post" in msg or "photo" in msg and platform in ("tiktok", "instagram"):
        return "Link ini berupa foto/slideshow. Saat ini aplikasi hanya mendukung unduhan video."
    if platform == "instagram" and (
        "empty media response" in msg
        or "login required" in msg
        or "rate-limit" in msg
        or "checkpoint" in msg
        or "requested content is not available" in msg
    ):
        return (
            "Instagram membatasi akses tanpa login atau postingan bersifat privat. "
            "Coba lagi nanti atau tambahkan cookies/instagram.txt di server."
        )
    if platform == "tiktok" and ("status code 10204" in msg or "unable to extract" in msg or "blocked" in msg):
        return "TikTok membatasi permintaan sementara atau video tidak tersedia secara publik."
    if "private" in msg or "login required" in msg or "registered users" in msg:
        return "Video bersifat privat atau memerlukan login (cookies)."
    if "age" in msg or "nsfw" in msg or "adult" in msg:
        return "Konten dibatasi usia/sensitif dan memerlukan cookies akun."
    if "unavailable" in msg or "deleted" in msg or "not found" in msg or "404" in msg:
        return "Video tidak ditemukan atau sudah dihapus."
    if "unsupported url" in msg:
        return "Link tidak dikenali sebagai postingan video."
    if "timed out" in msg or "timeout" in msg:
        return "Koneksi ke server video terlalu lambat. Silakan coba lagi."
    if platform == "x":
        return "Gagal mengambil video dari X. Pastikan link tweet berisi video dan bersifat publik."
    if platform == "instagram":
        return "Gagal mengambil video dari Instagram. Pastikan link adalah Reels/Video publik."
    if platform == "tiktok":
        return "Gagal mengambil video dari TikTok. Pastikan link adalah video publik (bukan foto slideshow)."
    return "Gagal mengambil video. Pastikan link benar dan video bersifat publik."


# ---------------------------------------------------------------------------
# Background Job Queue & Manajemen Disk Temp (Anti Cloudflare 524 Timeout)
# ---------------------------------------------------------------------------
@dataclass
class DownloadJob:
    job_id: str
    url: str
    platform: str
    title: str
    playlist_index: int | None = None
    status: str = "queued"  # queued | downloading | merging | ready | error
    progress: int = 0
    message: str = "Menyiapkan unduhan..."
    resolution: str = ""
    file_path: Path | None = None
    filename: str = "video.mp4"
    file_size: int = 0
    error: str | None = None
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)


JOBS: dict[str, DownloadJob] = {}
JOBS_LOCK = threading.Lock()
EXECUTOR = ThreadPoolExecutor(max_workers=MAX_WORKERS)


def get_dir_size_bytes(path: Path) -> int:
    total = 0
    if not path.exists():
        return 0
    for item in path.rglob("*"):
        if item.is_file():
            try:
                total += item.stat().st_size
            except OSError:
                pass
    return total


def remove_job_dir(job_id: str) -> None:
    job_dir = DOWNLOAD_DIR / job_id
    if job_dir.exists():
        shutil.rmtree(job_dir, ignore_errors=True)


def cleanup_temp_files(force_free_space: bool = False) -> None:
    now = time.time()
    expired_ids: list[str] = []

    with JOBS_LOCK:
        for jid, job in list(JOBS.items()):
            if job.status in ("ready", "error") and (now - job.updated_at) > FILE_TTL_SECONDS:
                expired_ids.append(jid)
                JOBS.pop(jid, None)

    for jid in expired_ids:
        remove_job_dir(jid)

    # Hapus folder yatim di DOWNLOAD_DIR yang tidak tercatat di memori (misal sisa restart)
    active_ids: set[str]
    with JOBS_LOCK:
        active_ids = set(JOBS.keys())

    if DOWNLOAD_DIR.exists():
        for child in DOWNLOAD_DIR.iterdir():
            if not child.is_dir():
                continue
            if child.name not in active_ids:
                try:
                    age = now - child.stat().st_mtime
                    if age > 60 or force_free_space:
                        shutil.rmtree(child, ignore_errors=True)
                except OSError:
                    pass

    # Jika pemakaian folder temp melebihi kuota, buang job selesai paling lama
    max_bytes = MAX_TEMP_USAGE_MB * 1024 * 1024
    if force_free_space or get_dir_size_bytes(DOWNLOAD_DIR) > max_bytes:
        with JOBS_LOCK:
            removable = sorted(
                (j for j in JOBS.values() if j.status in ("ready", "error")),
                key=lambda j: j.updated_at,
            )
        for job in removable:
            if get_dir_size_bytes(DOWNLOAD_DIR) <= max_bytes and not force_free_space:
                break
            with JOBS_LOCK:
                JOBS.pop(job.job_id, None)
            remove_job_dir(job.job_id)


def has_enough_disk_space() -> bool:
    cleanup_temp_files(force_free_space=False)
    free_bytes = shutil.disk_usage(DOWNLOAD_DIR).free
    if free_bytes < MIN_FREE_DISK_MB * 1024 * 1024:
        cleanup_temp_files(force_free_space=True)
        free_bytes = shutil.disk_usage(DOWNLOAD_DIR).free
    return free_bytes >= MIN_FREE_DISK_MB * 1024 * 1024


def start_janitor_thread() -> None:
    def _loop() -> None:
        while True:
            time.sleep(60)
            try:
                cleanup_temp_files()
            except Exception:
                logger.exception("Gagal menjalankan pembersihan file temp")

    t = threading.Thread(target=_loop, name="temp-janitor", daemon=True)
    t.start()


def update_job(job_id: str, **kwargs: Any) -> None:
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if not job:
            return
        for key, value in kwargs.items():
            setattr(job, key, value)
        job.updated_at = time.time()


def run_download_job(job_id: str) -> None:
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if not job:
            return
        url = job.url
        platform = job.platform
        playlist_index = job.playlist_index

    job_dir = DOWNLOAD_DIR / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    update_job(job_id, status="downloading", progress=5, message="Mengunduh video resolusi tertinggi...")

    def progress_hook(data: dict[str, Any]) -> None:
        status = data.get("status")
        if status == "downloading":
            total = data.get("total_bytes") or data.get("total_bytes_estimate") or 0
            downloaded = data.get("downloaded_bytes") or 0
            if total > 0:
                pct = min(90, max(5, int((downloaded / total) * 85) + 5))
                update_job(
                    job_id,
                    status="downloading",
                    progress=pct,
                    message=f"Mengunduh video... {pct}%",
                )
        elif status == "finished":
            update_job(
                job_id,
                status="merging",
                progress=92,
                message="Menyiapkan file MP4...",
            )

    def postprocessor_hook(data: dict[str, Any]) -> None:
        if data.get("status") == "started":
            update_job(
                job_id,
                status="merging",
                progress=95,
                message="Menyatukan audio & video...",
            )

    ydl_opts = build_base_ydl_opts(platform)
    if playlist_index is not None:
        ydl_opts["noplaylist"] = False
        ydl_opts["playlist_items"] = str(playlist_index)

    ydl_opts.update(
        {
            "format": get_format_selector(platform),
            "merge_output_format": "mp4",
            "outtmpl": str(job_dir / "video.%(ext)s"),
            "progress_hooks": [progress_hook],
            "postprocessor_hooks": [postprocessor_hook],
            "max_filesize": MAX_FILESIZE_MB * 1024 * 1024,
        }
    )

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=True)

        output_files = sorted(
            (
                p
                for p in job_dir.iterdir()
                if p.is_file() and not p.name.endswith((".part", ".ytdl", ".temp"))
            ),
            key=lambda p: p.stat().st_size,
            reverse=True,
        )
        if not output_files:
            raise RuntimeError("File hasil unduhan tidak ditemukan.")

        final_file = ensure_mobile_compatible_mp4(output_files[0], job_id)
        resolved_info = info
        if isinstance(info, dict) and info.get("entries"):
            first_entry = next((e for e in info["entries"] if isinstance(e, dict)), None)
            if first_entry:
                resolved_info = first_entry

        title = (resolved_info.get("title") if isinstance(resolved_info, dict) else None) or job.title
        ext = final_file.suffix.lstrip(".") or "mp4"
        filename = sanitize_filename(title, ext)
        resolution = format_resolution(resolved_info) if isinstance(resolved_info, dict) else "HD"

        update_job(
            job_id,
            status="ready",
            progress=100,
            message="Siap diunduh!",
            title=title,
            resolution=resolution,
            file_path=final_file,
            filename=filename,
            file_size=final_file.stat().st_size,
        )
    except Exception as exc:
        logger.warning("Job %s gagal (%s): %s", job_id, platform, exc)
        remove_job_dir(job_id)
        update_job(
            job_id,
            status="error",
            progress=0,
            message="Gagal memproses video.",
            error=classify_error(exc, platform),
        )


def enqueue_download_job(
    url: str,
    platform: str,
    title: str,
    playlist_index: int | None = None,
) -> DownloadJob:
    job_id = uuid.uuid4().hex[:12]
    job = DownloadJob(
        job_id=job_id,
        url=url,
        platform=platform,
        title=title,
        playlist_index=playlist_index,
    )
    with JOBS_LOCK:
        JOBS[job_id] = job
    EXECUTOR.submit(run_download_job, job_id)
    return job


# Bersihkan file temp lama saat startup & jalankan thread janitor
cleanup_temp_files(force_free_space=True)
start_janitor_thread()


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------
@app.route("/")
def index():
    return render_template("index.html")


@app.route("/health")
def health():
    free_mb = shutil.disk_usage(DOWNLOAD_DIR).free // (1024 * 1024)
    return jsonify({"status": "ok", "free_disk_mb": free_mb})


@app.route("/api/process", methods=["POST"])
@app.route("/get-video", methods=["POST"])  # kompatibilitas endpoint lama
def process_video():
    payload = request.get_json(silent=True) or {}
    raw_url = (payload.get("url") or "").strip()

    if not raw_url:
        return jsonify({"error": "URL tidak boleh kosong."}), 400

    platform = detect_platform(raw_url)
    if not platform:
        return (
            jsonify(
                {
                    "error": (
                        "Platform belum didukung. Masukkan link video dari "
                        "Facebook, YouTube, X (Twitter), TikTok, atau Instagram."
                    )
                }
            ),
            400,
        )

    url = normalize_url(raw_url)
    uses_cookies = resolve_cookies_file(platform) is not None

    # 1. Ekstraksi metadata cepat (download=False)
    inspect_opts = build_base_ydl_opts(platform)
    inspect_opts["skip_download"] = True

    try:
        with yt_dlp.YoutubeDL(inspect_opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except Exception as exc:
        logger.warning("Ekstraksi gagal (%s): %s", platform, exc)
        return jsonify({"error": classify_error(exc, platform)}), 500

    if not isinstance(info, dict):
        return jsonify({"error": "Tidak dapat membaca informasi video dari link tersebut."}), 500

    entries = extract_entries(info)
    if not entries:
        return jsonify({"error": "Tidak ada video ditemukan pada link tersebut."}), 404

    # 2. Coba jalur cepat (Direct URL) untuk FB, X, & IG jika resolusi tertinggi sudah single MP4
    direct_items: list[dict[str, Any]] = []
    all_direct_ok = True

    for idx, entry in enumerate(entries, start=1):
        duration = entry.get("duration") or 0
        if duration and duration > MAX_DURATION_SECONDS:
            max_min = MAX_DURATION_SECONDS // 60
            return (
                jsonify(
                    {
                        "error": f"Durasi video melebihi batas {max_min} menit untuk menjaga ruang disk server."
                    }
                ),
                400,
            )

        direct = pick_direct_mp4(entry, platform, uses_cookies=uses_cookies)
        if direct:
            entry_title = entry.get("title") or info.get("title") or f"Video_{PLATFORM_LABELS[platform]}"
            if len(entries) > 1:
                entry_title = f"{entry_title} (Video {idx})"
            direct_items.append(
                {
                    "title": entry_title,
                    "download_url": direct["url"],
                    "resolution": direct["resolution"],
                    "ext": direct["ext"],
                    "direct": True,
                }
            )
        else:
            all_direct_ok = False

    if all_direct_ok and direct_items:
        first = direct_items[0]
        return jsonify(
            {
                "mode": "direct",
                "platform": platform,
                "platform_label": PLATFORM_LABELS.get(platform, "Video"),
                "title": first["title"],
                "video_url": first["download_url"],  # kompatibilitas klien lama
                "items": direct_items,
            }
        )

    # 3. Jalur Server-Side Download & FFmpeg Remux (YouTube HD, TikTok no-watermark, FB/IG DASH, X HLS)
    if not has_enough_disk_space():
        return (
            jsonify(
                {
                    "error": "Ruang penyimpanan sementara server sedang penuh. Tunggu sebentar lalu coba lagi."
                }
            ),
            507,
        )

    jobs_payload: list[dict[str, Any]] = []
    for idx, entry in enumerate(entries, start=1):
        entry_url = entry.get("webpage_url") or url
        entry_title = entry.get("title") or info.get("title") or f"Video_{PLATFORM_LABELS[platform]}"
        if len(entries) > 1:
            entry_title = f"{entry_title} (Video {idx})"

        direct = pick_direct_mp4(entry, platform, uses_cookies=uses_cookies)
        if direct:
            jobs_payload.append(
                {
                    "status": "ready",
                    "direct": True,
                    "title": entry_title,
                    "resolution": direct["resolution"],
                    "download_url": direct["url"],
                }
            )
        else:
            p_idx = idx if len(entries) > 1 else None
            job = enqueue_download_job(url if p_idx else entry_url, platform, entry_title, playlist_index=p_idx)
            jobs_payload.append(
                {
                    "job_id": job.job_id,
                    "status": job.status,
                    "direct": False,
                    "title": entry_title,
                }
            )

    return (
        jsonify(
            {
                "mode": "job",
                "platform": platform,
                "platform_label": PLATFORM_LABELS.get(platform, "Video"),
                "title": info.get("title") or jobs_payload[0]["title"],
                "jobs": jobs_payload,
            }
        ),
        202,
    )


@app.route("/api/job/<job_id>", methods=["GET"])
def get_job_status(job_id: str):
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if not job:
            return jsonify({"error": "Tugas unduhan tidak ditemukan atau sudah kedaluwarsa."}), 404

        response: dict[str, Any] = {
            "job_id": job.job_id,
            "status": job.status,
            "progress": job.progress,
            "message": job.message,
            "title": job.title,
            "resolution": job.resolution,
            "error": job.error,
        }
        if job.status == "ready" and job.file_path and job.file_path.is_file():
            response["download_url"] = f"/api/file/{job.job_id}"
            response["filename"] = job.filename
            response["file_size_mb"] = round(job.file_size / (1024 * 1024), 2)

    return jsonify(response)


@app.route("/api/file/<job_id>", methods=["GET"])
def download_job_file(job_id: str):
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if not job or job.status != "ready" or not job.file_path or not job.file_path.is_file():
            return jsonify({"error": "File tidak tersedia atau sudah dihapus otomatis."}), 404
        file_path = job.file_path
        filename = job.filename
        file_size = job.file_size
        job.updated_at = time.time()

    def generate_chunks():
        with file_path.open("rb") as fh:
            while True:
                chunk = fh.read(64 * 1024)
                if not chunk:
                    break
                yield chunk

    headers = {
        "Content-Disposition": build_content_disposition(filename),
        "Content-Length": str(file_size),
        "Cache-Control": "no-store",
        "X-Accel-Buffering": "no",
    }
    return Response(
        stream_with_context(generate_chunks()),
        mimetype="video/mp4",
        headers=headers,
    )


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8080"))
    app.run(host="0.0.0.0", port=port)
