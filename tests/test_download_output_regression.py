import ast
import tempfile
import unittest
from pathlib import Path

# Load only pure helpers; importing the bot would initialize application state.
tree = ast.parse((Path(__file__).resolve().parents[1] / "bot.py").read_text(encoding="utf-8"))
nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in {"select_downloaded_video", "download_failure_message"}]
scope = {"Path": Path, "MAX_VIDEO_BYTES": 10}
exec(compile(ast.Module(body=nodes, type_ignores=[]), "bot.py", "exec"), scope)
select = scope["select_downloaded_video"]
message = scope["download_failure_message"]

class DownloadOutputTests(unittest.TestCase):
    def test_sidecar_ignored(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            (p / "video.mp4").write_bytes(b"video")
            (p / "video.info.json").write_text("{}")
            (p / "video.mp4.part").write_bytes(b"part")
            self.assertEqual(select(p), p / "video.mp4")

    def test_partial_only_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            (p / "video.mp4.part").write_bytes(b"part")
            with self.assertRaisesRegex(RuntimeError, "no completed"):
                select(p)

    def test_empty_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            (p / "video.mp4").touch()
            with self.assertRaisesRegex(RuntimeError, "no completed"):
                select(p)

    def test_oversize_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            (p / "video.mp4").write_bytes(b"x" * 11)
            with self.assertRaisesRegex(RuntimeError, "exceeds"):
                select(p)

    def test_ambiguous_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            for name in ("video.mp4", "video.webm"):
                (p / name).write_bytes(b"video")
            with self.assertRaisesRegex(RuntimeError, "ambiguous"):
                select(p)

    def test_login_message(self):
        self.assertIn("تسجيل الدخول", message(RuntimeError("Log in for access")))

if __name__ == "__main__":
    unittest.main()
