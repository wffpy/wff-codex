import os
import stat
import tempfile
import unittest
from pathlib import Path

from aicenter.workspace_files import FileChanged, MAX_EDIT_BYTES, save_text


class SaveTextTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "workspace"
        self.root.mkdir()
        self.note = self.root / "notes.md"
        self.note.write_text("old", encoding="utf-8")
        self.mtime = self.note.stat().st_mtime_ns

    def tearDown(self):
        self.temp.cleanup()

    def test_saves_when_base_matches_and_returns_new_mtime(self):
        result = save_text(self.root, "notes.md", "new text 中文", self.mtime)
        self.assertEqual(self.note.read_text(encoding="utf-8"), "new text 中文")
        self.assertEqual(result["mtimeNs"], self.note.stat().st_mtime_ns)
        self.assertEqual(result["size"], len("new text 中文".encode("utf-8")))
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ["notes.md"])

    def test_refuses_when_file_changed_on_disk(self):
        os.utime(self.note, ns=(self.mtime + 5_000_000_000, self.mtime + 5_000_000_000))
        with self.assertRaises(FileChanged) as caught:
            save_text(self.root, "notes.md", "mine", self.mtime)
        self.assertEqual(self.note.read_text(encoding="utf-8"), "old")
        self.assertEqual(caught.exception.current_mtime_ns, self.note.stat().st_mtime_ns)

    def test_keeps_file_permissions(self):
        os.chmod(self.note, 0o640)
        save_text(self.root, "notes.md", "changed", self.note.stat().st_mtime_ns)
        self.assertEqual(stat.S_IMODE(self.note.stat().st_mode), 0o640)

    def test_rejects_paths_outside_workspace(self):
        outside = Path(self.temp.name) / "secret.md"
        outside.write_text("secret", encoding="utf-8")
        for relative in ("../secret.md", "/etc/passwd", "", "sub/../../secret.md"):
            with self.subTest(relative=relative):
                with self.assertRaises((ValueError, FileNotFoundError)):
                    save_text(self.root, relative, "pwned", outside.stat().st_mtime_ns)
        self.assertEqual(outside.read_text(encoding="utf-8"), "secret")

    def test_rejects_symlink_that_points_outside_workspace(self):
        outside = Path(self.temp.name) / "outside.md"
        outside.write_text("secret", encoding="utf-8")
        link = self.root / "link.md"
        link.symlink_to(outside)
        with self.assertRaises(FileNotFoundError):
            save_text(self.root, "link.md", "pwned", outside.stat().st_mtime_ns)
        self.assertEqual(outside.read_text(encoding="utf-8"), "secret")

    def test_rejects_non_text_extensions_and_missing_files(self):
        image = self.root / "pic.png"
        image.write_bytes(b"\x89PNG")
        with self.assertRaises(ValueError):
            save_text(self.root, "pic.png", "x", image.stat().st_mtime_ns)
        with self.assertRaises(FileNotFoundError):
            save_text(self.root, "missing.md", "x", 1)
        self.assertEqual(image.read_bytes(), b"\x89PNG")

    def test_rejects_binary_oversized_and_non_string_content(self):
        with self.assertRaises(ValueError):
            save_text(self.root, "notes.md", "a\x00b", self.mtime)
        with self.assertRaises(ValueError):
            save_text(self.root, "notes.md", "x" * (MAX_EDIT_BYTES + 1), self.mtime)
        with self.assertRaises(ValueError):
            save_text(self.root, "notes.md", None, self.mtime)
        self.assertEqual(self.note.read_text(encoding="utf-8"), "old")

    def test_requires_base_mtime(self):
        with self.assertRaises(ValueError):
            save_text(self.root, "notes.md", "x", None)
        with self.assertRaises(ValueError):
            save_text(self.root, "notes.md", "x", "not-a-number")


if __name__ == "__main__":
    unittest.main()
