from pathlib import Path
from unittest.mock import MagicMock, patch
import tempfile
import time
import unittest

import app as downloader


class HybridDownloaderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.orig_download_dir = downloader.DOWNLOAD_DIR
        downloader.DOWNLOAD_DIR = Path(self.temp_dir.name)
        with downloader.JOBS_LOCK:
            downloader.JOBS.clear()
        self.client = downloader.app.test_client()

    def tearDown(self) -> None:
        with downloader.JOBS_LOCK:
            downloader.JOBS.clear()
        downloader.DOWNLOAD_DIR = self.orig_download_dir
        self.temp_dir.cleanup()

    def test_detect_platform_and_normalize(self) -> None:
        self.assertEqual(downloader.detect_platform("https://www.facebook.com/watch?v=123"), "facebook")
        self.assertEqual(downloader.detect_platform("https://fb.watch/abc123/"), "facebook")
        self.assertEqual(downloader.detect_platform("https://youtu.be/dQw4w9WgXcQ"), "youtube")
        self.assertEqual(downloader.detect_platform("https://www.youtube.com/shorts/abc"), "youtube")
        self.assertEqual(downloader.detect_platform("https://x.com/user/status/123"), "x")
        self.assertEqual(downloader.detect_platform("https://fxtwitter.com/user/status/123"), "x")
        self.assertEqual(
            downloader.normalize_url("https://fxtwitter.com/user/status/123"),
            "https://x.com/user/status/123",
        )
        self.assertIsNone(downloader.detect_platform("https://example.com/video.mp4"))
        self.assertIsNone(downloader.detect_platform("javascript:alert(1)"))

    def test_pick_direct_mp4_hybrid_rules(self) -> None:
        # YouTube selalu server-side mux (DASH + IP-locked CDN)
        yt_entry = {
            "formats": [
                {"ext": "mp4", "protocol": "https", "vcodec": "avc1", "acodec": "mp4a", "height": 360, "url": "https://googlevideo.com/a"},
            ]
        }
        self.assertIsNone(downloader.pick_direct_mp4(yt_entry, "youtube"))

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

        # FB punya 1080p DASH terpisah vs 360p progressive -> wajib server mux agar dapat 1080p
        fb_dash = {
            "formats": [
                {"ext": "mp4", "protocol": "https", "vcodec": "avc1", "acodec": "mp4a", "height": 360, "url": "https://fbcdn.net/360.mp4"},
                {"ext": "mp4", "protocol": "https", "vcodec": "avc1", "acodec": "none", "height": 1080, "url": "https://fbcdn.net/1080v.mp4"},
                {"ext": "m4a", "protocol": "https", "vcodec": "none", "acodec": "mp4a", "url": "https://fbcdn.net/audio.m4a"},
            ]
        }
        self.assertIsNone(downloader.pick_direct_mp4(fb_dash, "facebook"))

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
        self.assertIn(b"Video Downloader", res_home.data)

        res_health = self.client.get("/health")
        self.assertEqual(res_health.status_code, 200)
        self.assertEqual(res_health.get_json()["status"], "ok")

    def test_process_rejects_unsupported_domain(self) -> None:
        res = self.client.post("/api/process", json={"url": "https://vimeo.com/12345"})
        self.assertEqual(res.status_code, 400)
        self.assertIn("Platform belum didukung", res.get_json()["error"])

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
