from pathlib import Path
from unittest.mock import MagicMock, patch
import tempfile
import time
import unittest

import yt_dlp

import app as downloader


class HybridDownloaderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.orig_download_dir = downloader.DOWNLOAD_DIR
        self.orig_cookies_dir = downloader.COOKIES_DIR
        self.orig_cookies_file = downloader.COOKIES_FILE
        downloader.DOWNLOAD_DIR = Path(self.temp_dir.name) / "downloads"
        downloader.DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
        downloader.COOKIES_DIR = Path(self.temp_dir.name) / "cookies"
        downloader.COOKIES_DIR.mkdir(parents=True, exist_ok=True)
        downloader.COOKIES_FILE = str(downloader.COOKIES_DIR / "cookies.txt")
        with downloader.JOBS_LOCK:
            downloader.JOBS.clear()
        self.client = downloader.app.test_client()

    def tearDown(self) -> None:
        with downloader.JOBS_LOCK:
            downloader.JOBS.clear()
        downloader.DOWNLOAD_DIR = self.orig_download_dir
        downloader.COOKIES_DIR = self.orig_cookies_dir
        downloader.COOKIES_FILE = self.orig_cookies_file
        self.temp_dir.cleanup()

    def test_detect_platform_and_normalize(self) -> None:
        self.assertEqual(downloader.detect_platform("https://www.facebook.com/watch?v=123"), "facebook")
        self.assertEqual(downloader.detect_platform("https://fb.watch/abc123/"), "facebook")
        self.assertEqual(downloader.detect_platform("https://youtu.be/dQw4w9WgXcQ"), "youtube")
        self.assertEqual(downloader.detect_platform("https://www.youtube.com/shorts/abc"), "youtube")
        self.assertEqual(downloader.detect_platform("https://x.com/user/status/123"), "x")
        self.assertEqual(downloader.detect_platform("https://fxtwitter.com/user/status/123"), "x")
        self.assertEqual(downloader.detect_platform("https://vt.tiktok.com/ZSYabc123/"), "tiktok")
        self.assertEqual(downloader.detect_platform("https://www.tiktok.com/@user/video/12345"), "tiktok")
        self.assertEqual(downloader.detect_platform("https://www.instagram.com/reel/ABC123/"), "instagram")
        self.assertEqual(downloader.detect_platform("https://ddinstagram.com/reel/ABC123/"), "instagram")

        self.assertEqual(
            downloader.normalize_url("https://fxtwitter.com/user/status/123"),
            "https://x.com/user/status/123",
        )
        self.assertEqual(
            downloader.normalize_url("https://ddinstagram.com/reel/ABC123/"),
            "https://instagram.com/reel/ABC123/",
        )
        self.assertIsNone(downloader.detect_platform("https://example.com/video.mp4"))
        self.assertIsNone(downloader.detect_platform("javascript:alert(1)"))

    def test_resolve_cookies_per_platform_and_fallback(self) -> None:
        self.assertIsNone(downloader.resolve_cookies_file("instagram"))

        global_cookie = downloader.COOKIES_DIR / "cookies.txt"
        global_cookie.write_text("# global cookie\n", encoding="utf-8")
        self.assertEqual(downloader.resolve_cookies_file("instagram"), str(global_cookie))

        ig_cookie = downloader.COOKIES_DIR / "instagram.txt"
        ig_cookie.write_text("# instagram cookie\n", encoding="utf-8")
        self.assertEqual(downloader.resolve_cookies_file("instagram"), str(ig_cookie))
        self.assertEqual(downloader.resolve_cookies_file("youtube"), str(global_cookie))

    def test_format_selectors_tiktok_no_watermark_and_youtube_1080p(self) -> None:
        ydl = yt_dlp.YoutubeDL({"quiet": True})

        # TikTok harus buang versi watermark DAN prioritaskan h264 agar kompatibel Galeri/WA
        tk_sel = ydl.build_format_selector(downloader.get_format_selector("tiktok"))
        tk_sample = {
            "formats": [
                {
                    "format_id": "download_addr-0",
                    "ext": "mp4",
                    "vcodec": "h264",
                    "acodec": "aac",
                    "height": 1080,
                    "format_note": "watermarked",
                    "tbr": 3500,
                    "url": "https://tiktok.com/wm.mp4",
                },
                {
                    "format_id": "h264_540p",
                    "ext": "mp4",
                    "vcodec": "h264",
                    "acodec": "aac",
                    "height": 540,
                    "tbr": 1200,
                    "url": "https://tiktok.com/h264_540.mp4",
                },
                {
                    "format_id": "bytevc1_1080p",
                    "ext": "mp4",
                    "vcodec": "h265",
                    "acodec": "aac",
                    "height": 1080,
                    "tbr": 2200,
                    "url": "https://tiktok.com/clean1080.mp4",
                },
            ]
        }
        tk_picked = list(tk_sel(tk_sample))
        self.assertEqual(tk_picked[0]["format_id"], "h264_540p")

        # Jika TikTok hanya menyediakan bytevc1 (tanpa h264), fallback tetap pilih non-watermark
        tk_hevc_only = {
            "incomplete_formats": False,
            "formats": [
                {
                    "format_id": "download_addr-0",
                    "ext": "mp4",
                    "vcodec": "h265",
                    "acodec": "aac",
                    "height": 1080,
                    "format_note": "watermarked",
                    "tbr": 3500,
                    "url": "https://tiktok.com/wm.mp4",
                },
                {
                    "format_id": "bytevc1_1080p",
                    "ext": "mp4",
                    "vcodec": "h265",
                    "acodec": "aac",
                    "height": 1080,
                    "tbr": 2200,
                    "url": "https://tiktok.com/clean1080.mp4",
                },
            ]
        }
        self.assertEqual(list(tk_sel(tk_hevc_only))[0]["format_id"], "bytevc1_1080p")

        # YouTube harus berhenti di <= 1080p meski tersedia 4K (2160p)
        yt_sel = ydl.build_format_selector(downloader.get_format_selector("youtube"))
        yt_sample = {
            "formats": [
                {
                    "format_id": "313",
                    "ext": "webm",
                    "vcodec": "vp9",
                    "acodec": "none",
                    "height": 2160,
                    "tbr": 15000,
                    "url": "https://googlevideo.com/4k",
                },
                {
                    "format_id": "137",
                    "ext": "mp4",
                    "vcodec": "avc1.640028",
                    "acodec": "none",
                    "height": 1080,
                    "tbr": 4000,
                    "url": "https://googlevideo.com/1080",
                },
                {
                    "format_id": "140",
                    "ext": "m4a",
                    "vcodec": "none",
                    "acodec": "mp4a.40.2",
                    "abr": 128,
                    "url": "https://googlevideo.com/audio",
                },
            ]
        }
        yt_picked = list(yt_sel(yt_sample))
        self.assertEqual(yt_picked[0]["format_id"], "137+140")

    def test_pick_direct_mp4_hybrid_rules(self) -> None:
        # YouTube & TikTok selalu server-side job
        sample_prog = {
            "formats": [
                {"ext": "mp4", "protocol": "https", "vcodec": "avc1", "acodec": "mp4a", "height": 1080, "url": "https://cdn.example/1080.mp4"},
            ]
        }
        self.assertIsNone(downloader.pick_direct_mp4(sample_prog, "youtube"))
        self.assertIsNone(downloader.pick_direct_mp4(sample_prog, "tiktok"))

        # Instagram tanpa cookies & progressive tertinggi -> Direct MP4 instan
        ig_picked = downloader.pick_direct_mp4(sample_prog, "instagram", uses_cookies=False)
        self.assertIsNotNone(ig_picked)
        self.assertEqual(ig_picked["resolution"], "1080p")

        # Instagram jika sedang memakai cookies -> server-side agar bebas 403 di HP
        self.assertIsNone(downloader.pick_direct_mp4(sample_prog, "instagram", uses_cookies=True))

        # MP4 ber-codec AV1 atau HEVC harus ditolak dari Direct URL agar dikonversi ke H.264 di server
        av1_mp4 = {
            "formats": [
                {"ext": "mp4", "protocol": "https", "vcodec": "av01.0.08M.08", "acodec": "mp4a", "height": 1080, "url": "https://cdn.example/av1.mp4"},
            ]
        }
        self.assertIsNone(downloader.pick_direct_mp4(av1_mp4, "instagram"))
        self.assertIsNone(downloader.pick_direct_mp4(av1_mp4, "facebook"))

    def test_ensure_mobile_compatible_mp4_strategies(self) -> None:
        job_dir = downloader.DOWNLOAD_DIR / "compattest"
        job_dir.mkdir(parents=True, exist_ok=True)

        # 1. H.264 + AAC -> remux faststart (-c copy), tanpa libx264
        src1 = job_dir / "video1.mp4"
        src1.write_bytes(b"raw")
        captured_cmds: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            captured_cmds.append(cmd)
            Path(cmd[-1]).write_bytes(b"converted")
            m = MagicMock()
            m.returncode = 0
            return m

        with patch("app.shutil.which", return_value="/usr/bin/ffmpeg"), \
             patch("app.probe_media_streams", return_value=("h264", "yuv420p", "aac")), \
             patch("app.subprocess.run", side_effect=fake_run):
            out1 = downloader.ensure_mobile_compatible_mp4(src1, "compattest")
        self.assertEqual(out1.name, "video_compat.mp4")
        self.assertIn("copy", captured_cmds[-1])
        self.assertNotIn("libx264", captured_cmds[-1])

        # 2. H.264 + Opus -> copy video + convert audio aac
        src2 = job_dir / "video2.mp4"
        src2.write_bytes(b"raw")
        with patch("app.shutil.which", return_value="/usr/bin/ffmpeg"), \
             patch("app.probe_media_streams", return_value=("h264", "yuv420p", "opus")), \
             patch("app.subprocess.run", side_effect=fake_run):
            downloader.ensure_mobile_compatible_mp4(src2, "compattest")
        self.assertIn("-c:v", captured_cmds[-1])
        self.assertIn("copy", captured_cmds[-1])
        self.assertIn("aac", captured_cmds[-1])

        # 3. HEVC (bytevc1) -> transcode ke libx264 yuv420p + aac
        src3 = job_dir / "video3.mp4"
        src3.write_bytes(b"raw")
        with patch("app.shutil.which", return_value="/usr/bin/ffmpeg"), \
             patch("app.probe_media_streams", return_value=("hevc", "yuv420p", "aac")), \
             patch("app.subprocess.run", side_effect=fake_run):
            downloader.ensure_mobile_compatible_mp4(src3, "compattest")
        self.assertIn("libx264", captured_cmds[-1])
        self.assertIn("yuv420p", captured_cmds[-1])
        self.assertIn("+faststart", captured_cmds[-1])

        # FB progressive tertinggi -> Direct URL
        fb_prog = {
            "formats": [
                {"ext": "mp4", "protocol": "https", "vcodec": "avc1", "acodec": "mp4a", "height": 360, "url": "https://fbcdn.net/360.mp4"},
                {"ext": "mp4", "protocol": "https", "vcodec": "avc1", "acodec": "mp4a", "height": 720, "url": "https://fbcdn.net/720.mp4"},
            ]
        }
        picked = downloader.pick_direct_mp4(fb_prog, "facebook")
        self.assertIsNotNone(picked)
        self.assertEqual(picked["url"], "https://fbcdn.net/720.mp4")
        self.assertEqual(picked["resolution"], "720p")

        # FB/IG punya 1080p DASH terpisah vs 360p progressive -> wajib server mux
        dash_entry = {
            "formats": [
                {"ext": "mp4", "protocol": "https", "vcodec": "avc1", "acodec": "mp4a", "height": 360, "url": "https://cdn.example/360.mp4"},
                {"ext": "mp4", "protocol": "https", "vcodec": "avc1", "acodec": "none", "height": 1080, "url": "https://cdn.example/1080v.mp4"},
                {"ext": "m4a", "protocol": "https", "vcodec": "none", "acodec": "mp4a", "url": "https://cdn.example/audio.m4a"},
            ]
        }
        self.assertIsNone(downloader.pick_direct_mp4(dash_entry, "facebook"))
        self.assertIsNone(downloader.pick_direct_mp4(dash_entry, "instagram"))

        # X hanya HLS .m3u8 -> wajib server remux
        x_hls = {
            "formats": [
                {"ext": "mp4", "protocol": "m3u8_native", "vcodec": "avc1", "acodec": "mp4a", "height": 720, "url": "https://video.twimg.com/playlist.m3u8"},
            ]
        }
        self.assertIsNone(downloader.pick_direct_mp4(x_hls, "x"))

        # X GIF tanpa audio -> tetap bisa Direct MP4
        x_gif = {
            "formats": [
                {"ext": "mp4", "protocol": "https", "vcodec": "avc1", "acodec": "none", "height": 480, "url": "https://video.twimg.com/tweet_video/gif.mp4"},
            ]
        }
        picked_gif = downloader.pick_direct_mp4(x_gif, "x")
        self.assertIsNotNone(picked_gif)
        self.assertEqual(picked_gif["url"], "https://video.twimg.com/tweet_video/gif.mp4")

    def test_classify_errors_for_ig_and_tiktok(self) -> None:
        ig_err = downloader.classify_error(
            RuntimeError("Instagram sent an empty media response"), "instagram"
        )
        self.assertIn("instagram.txt", ig_err)

        photo_err = downloader.classify_error(
            RuntimeError("There is no video in this post"), "instagram"
        )
        self.assertIn("foto/slideshow", photo_err)

    def test_sanitize_and_content_disposition(self) -> None:
        name = downloader.sanitize_filename('Video: Test / "Baru" 🎬\n', "mp4")
        self.assertEqual(name, "Video Test Baru 🎬.mp4")
        header = downloader.build_content_disposition(name)
        self.assertIn("attachment;", header)
        self.assertIn("filename=", header)
        self.assertIn("filename*=UTF-8''", header)

    def test_index_and_health_routes(self) -> None:
        res_home = self.client.get("/")
        self.assertEqual(res_home.status_code, 200)
        self.assertIn(b"TikTok", res_home.data)
        self.assertIn(b"Instagram", res_home.data)

        res_health = self.client.get("/health")
        self.assertEqual(res_health.status_code, 200)
        self.assertEqual(res_health.get_json()["status"], "ok")

    def test_process_rejects_unsupported_domain(self) -> None:
        res = self.client.post("/api/process", json={"url": "https://vimeo.com/12345"})
        self.assertEqual(res.status_code, 400)
        self.assertIn("TikTok", res.get_json()["error"])

    def test_process_rejects_video_over_max_duration(self) -> None:
        mock_ydl = MagicMock()
        mock_ydl.__enter__.return_value.extract_info.return_value = {
            "title": "Podcast 2 Jam",
            "duration": 7200,
            "formats": [],
        }
        with patch("app.yt_dlp.YoutubeDL", return_value=mock_ydl):
            res = self.client.post("/api/process", json={"url": "https://youtu.be/longvideo"})
        self.assertEqual(res.status_code, 400)
        self.assertIn("melebihi batas", res.get_json()["error"])

    def test_process_direct_mode_for_x_multi_video(self) -> None:
        mock_ydl = MagicMock()
        mock_ydl.__enter__.return_value.extract_info.return_value = {
            "_type": "playlist",
            "title": "Tweet Multi Video",
            "entries": [
                {
                    "title": "Clip A",
                    "duration": 15,
                    "formats": [
                        {"ext": "mp4", "protocol": "https", "vcodec": "avc1", "acodec": "mp4a", "height": 720, "url": "https://video.twimg.com/a.mp4"}
                    ],
                },
                {
                    "title": "Clip B",
                    "duration": 20,
                    "formats": [
                        {"ext": "mp4", "protocol": "https", "vcodec": "avc1", "acodec": "mp4a", "height": 1080, "url": "https://video.twimg.com/b.mp4"}
                    ],
                },
            ],
        }
        with patch("app.yt_dlp.YoutubeDL", return_value=mock_ydl):
            res = self.client.post("/api/process", json={"url": "https://x.com/user/status/999"})
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertEqual(data["mode"], "direct")
        self.assertEqual(len(data["items"]), 2)
        self.assertEqual(data["items"][1]["resolution"], "1080p")

    def test_process_tiktok_always_uses_server_job(self) -> None:
        mock_ydl = MagicMock()
        mock_ydl.__enter__.return_value.extract_info.return_value = {
            "title": "Konten TikTok Keren",
            "duration": 30,
            "formats": [
                {"ext": "mp4", "protocol": "https", "vcodec": "h264", "acodec": "aac", "height": 1080, "url": "https://v16.tiktokcdn.com/video.mp4"}
            ],
        }

        fake_job = downloader.DownloadJob(
            job_id="tkjob1234567",
            url="https://vt.tiktok.com/ZSYabc123/",
            platform="tiktok",
            title="Konten TikTok Keren",
            status="queued",
        )
        with patch("app.yt_dlp.YoutubeDL", return_value=mock_ydl), \
             patch("app.has_enough_disk_space", return_value=True), \
             patch("app.enqueue_download_job", return_value=fake_job):
            res = self.client.post("/api/process", json={"url": "https://vt.tiktok.com/ZSYabc123/"})

        self.assertEqual(res.status_code, 202)
        payload = res.get_json()
        self.assertEqual(payload["mode"], "job")
        self.assertEqual(payload["platform"], "tiktok")

    def test_process_job_mode_and_file_streaming(self) -> None:
        mock_ydl = MagicMock()
        mock_ydl.__enter__.return_value.extract_info.return_value = {
            "title": "Demo YouTube 1080p",
            "duration": 120,
            "formats": [
                {"ext": "mp4", "protocol": "https", "vcodec": "avc1", "acodec": "none", "height": 1080, "url": "https://googlevideo.com/v"},
            ],
        }

        def fake_enqueue(url: str, platform: str, title: str, playlist_index=None):
            job_id = "testjob12345"
            job_dir = downloader.DOWNLOAD_DIR / job_id
            job_dir.mkdir(parents=True, exist_ok=True)
            fake_mp4 = job_dir / "video.mp4"
            fake_mp4.write_bytes(b"FAKE_MP4_BINARY_CONTENT")
            job = downloader.DownloadJob(
                job_id=job_id,
                url=url,
                platform=platform,
                title=title,
                status="ready",
                progress=100,
                message="Siap diunduh!",
                resolution="1080p",
                file_path=fake_mp4,
                filename="Demo YouTube 1080p.mp4",
                file_size=fake_mp4.stat().st_size,
                updated_at=time.time(),
            )
            with downloader.JOBS_LOCK:
                downloader.JOBS[job_id] = job
            return job

        with patch("app.yt_dlp.YoutubeDL", return_value=mock_ydl), \
             patch("app.has_enough_disk_space", return_value=True), \
             patch("app.enqueue_download_job", side_effect=fake_enqueue):
            res = self.client.post("/api/process", json={"url": "https://youtu.be/demo123"})

        self.assertEqual(res.status_code, 202)
        payload = res.get_json()
        self.assertEqual(payload["mode"], "job")
        job_id = payload["jobs"][0]["job_id"]

        status_res = self.client.get(f"/api/job/{job_id}")
        self.assertEqual(status_res.status_code, 200)
        status_data = status_res.get_json()
        self.assertEqual(status_data["status"], "ready")
        self.assertEqual(status_data["download_url"], f"/api/file/{job_id}")

        file_res = self.client.get(f"/api/file/{job_id}")
        self.assertEqual(file_res.status_code, 200)
        self.assertEqual(file_res.data, b"FAKE_MP4_BINARY_CONTENT")
        self.assertIn("attachment;", file_res.headers["Content-Disposition"])


if __name__ == "__main__":
    unittest.main()
