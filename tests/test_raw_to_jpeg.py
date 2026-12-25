"""Unit tests for raw_to_jpeg (zero external dependencies)."""

from __future__ import annotations

import io
import os
from pathlib import Path
import random
import subprocess
import tempfile
import unittest
from unittest import mock

import raw_to_jpeg as r2j


def _make_valid_jpeg_bytes(size: int = 4096, seed: int = 42) -> bytes:
    rng = random.Random(seed)
    payload = rng.randbytes(size)
    return b"\xff\xd8\xff\xe0\x00\x02\xff\xda" + payload + b"\xff\xd9"


def _make_blank_jpeg_bytes(size: int = 4096) -> bytes:
    return b"\xff\xd8\xff\xda" + (b"\x00" * size) + b"\xff\xd9"


class CollectPhotosTests(unittest.TestCase):
    def test_single_root_mirrors_relative_structure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "photos"
            (root / "day1").mkdir(parents=True)
            (root / "day1" / "IMG_001.ARW").write_bytes(b"raw")
            (root / "IMG_002.dng").write_bytes(b"raw")
            out = Path(tmp) / "out"

            folders, tasks = r2j.collect_photos([root], out)
            by_dst = {t.dst.relative_to(out).as_posix(): t for t in tasks}

            self.assertEqual(set(by_dst), {"IMG_002.jpg", "day1/IMG_001.jpg"})
            self.assertTrue(all(t.is_raw for t in tasks))
            self.assertIn(out, folders)
            self.assertIn(out / "day1", folders)

    def test_multi_root_namespaces_directories(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root_a = Path(tmp) / "shoot_a"
            root_b = Path(tmp) / "shoot_b"
            root_a.mkdir()
            root_b.mkdir()
            (root_a / "DSC001.arw").write_bytes(b"a")
            (root_b / "DSC001.arw").write_bytes(b"b")
            out = Path(tmp) / "out"

            _, tasks = r2j.collect_photos([root_a, root_b], out)
            rels = {t.dst.relative_to(out).as_posix() for t in tasks}
            self.assertEqual(rels, {"shoot_a/DSC001.jpg", "shoot_b/DSC001.jpg"})

    def test_duplicate_root_names_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root_a = Path(tmp) / "p1" / "same"
            root_b = Path(tmp) / "p2" / "same"
            root_a.mkdir(parents=True)
            root_b.mkdir(parents=True)
            with self.assertRaisesRegex(ValueError, "Duplicate input folder name"):
                r2j.collect_photos([root_a, root_b], Path(tmp) / "out")

    def test_prefers_jpeg_over_raw_unless_raw_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "photos"
            root.mkdir()
            raw_file = root / "IMG_010.CR3"
            jpg_file = root / "IMG_010.JPG"
            raw_file.write_bytes(b"raw")
            jpg_file.write_bytes(b"jpg")
            out = Path(tmp) / "out"

            _, tasks = r2j.collect_photos([root], out)
            self.assertEqual(len(tasks), 1)
            self.assertEqual(tasks[0].src, jpg_file)
            self.assertFalse(tasks[0].is_raw)

            _, raw_tasks = r2j.collect_photos([root], out, raw_only=True)
            self.assertEqual(len(raw_tasks), 1)
            self.assertEqual(raw_tasks[0].src, raw_file)
            self.assertTrue(raw_tasks[0].is_raw)

    def test_ambiguous_raw_stems_raise(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "photos"
            root.mkdir()
            (root / "IMG_010.arw").write_bytes(b"1")
            (root / "IMG_010.dng").write_bytes(b"2")
            with self.assertRaisesRegex(ValueError, "Ambiguous output"):
                r2j.collect_photos([root], Path(tmp) / "out")

    def test_skips_hidden_and_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "photos"
            hidden_dir = root / ".hidden"
            hidden_dir.mkdir(parents=True)
            (hidden_dir / "IMG_1.arw").write_bytes(b"x")
            (root / "._IMG_2.arw").write_bytes(b"x")
            valid = root / "IMG_3.arw"
            valid.write_bytes(b"x")
            os.symlink(valid, root / "IMG_4.arw")

            _, tasks = r2j.collect_photos([root], Path(tmp) / "out")
            self.assertEqual([t.src for t in tasks], [valid])

    def test_output_inside_input_skipped_and_same_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "photos"
            root.mkdir()
            (root / "IMG_1.arw").write_bytes(b"raw")
            out = root / "JPEG"
            out.mkdir()
            (out / "IMG_1.jpg").write_bytes(b"existing")

            _, tasks = r2j.collect_photos([root], out)
            self.assertEqual(len(tasks), 1)
            self.assertTrue(tasks[0].is_raw)

            with self.assertRaisesRegex(ValueError, "cannot be the same"):
                r2j.collect_photos([root], root)

    def test_single_file_input(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "single.nef"
            src.write_bytes(b"raw")
            out = Path(tmp) / "out"
            _, tasks = r2j.collect_photos([src], out)
            self.assertEqual(len(tasks), 1)
            self.assertEqual(tasks[0].dst, out / "single.jpg")


class SelectSamplesTests(unittest.TestCase):
    def test_round_robin_spread_and_distinct_stems(self) -> None:
        tasks = [
            r2j.PhotoTask(Path(f"/a/A{i}.arw"), Path(f"/out/a/A{i}.jpg"), 0, True)
            for i in range(4)
        ] + [
            r2j.PhotoTask(Path(f"/b/B{i}.arw"), Path(f"/out/b/B{i}.jpg"), 1, True)
            for i in range(4)
        ] + [
            # Duplicate stem (case-insensitive) in root 1 should be skipped
            r2j.PhotoTask(Path("/b/a2.arw"), Path("/out/b/a2.jpg"), 1, True)
        ] + [
            # Non-RAW task should be ignored
            r2j.PhotoTask(Path("/b/J1.jpg"), Path("/out/b/J1.jpg"), 1, False)
        ]

        out = Path("/preview")
        picked = r2j.select_samples(tasks, 5, out)
        self.assertEqual(len(picked), 5)
        self.assertTrue(all(t.dst.parent == out for t in picked))
        self.assertEqual(len({t.dst.name.casefold() for t in picked}), 5)
        self.assertGreaterEqual(sum(1 for t in picked if t.root_index == 0), 2)
        self.assertGreaterEqual(sum(1 for t in picked if t.root_index == 1), 2)

    def test_fewer_than_requested_raws_ok_and_zero_raises(self) -> None:
        tasks = [r2j.PhotoTask(Path("/a/only.arw"), Path("/out/only.jpg"), 0, True)]
        picked = r2j.select_samples(tasks, 5, Path("/preview"))
        self.assertEqual(len(picked), 1)

        with self.assertRaisesRegex(ValueError, "No eligible RAW"):
            r2j.select_samples([], 5, Path("/preview"))


class ValidateJpegTests(unittest.TestCase):
    def test_valid_jpeg_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "ok.jpg"
            p.write_bytes(_make_valid_jpeg_bytes())
            r2j.validate_jpeg(p)

    def test_invalid_cases_fail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cases = {
                "tiny.jpg": (b"\xff\xd8", "too small"),
                "bad_header.jpg": (b"\x00\x00\xff\xda1234\xff\xd9", "header"),
                "bad_footer.jpg": (b"\xff\xd8\xff\xda1234\x00\x00", "Incomplete"),
                "no_sos.jpg": (b"\xff\xd8\x01\x02\x03\x04\xff\xd9", "Start of Scan"),
                "blank.jpg": (_make_blank_jpeg_bytes(), "blank"),
            }
            for filename, (content, pattern) in cases.items():
                p = Path(tmp) / filename
                p.write_bytes(content)
                with self.subTest(filename=filename):
                    with self.assertRaisesRegex(ValueError, pattern):
                        r2j.validate_jpeg(p)


class ConvertPhotoTests(unittest.TestCase):
    def test_copies_jpeg_and_skips_existing_unless_overwrite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "in.jpg"
            dst = Path(tmp) / "out.jpg"
            src.write_bytes(_make_valid_jpeg_bytes(seed=1))

            self.assertEqual(r2j.convert_photo(src, dst), "copied")
            self.assertEqual(dst.read_bytes(), src.read_bytes())

            src.write_bytes(_make_valid_jpeg_bytes(seed=2))
            self.assertEqual(r2j.convert_photo(src, dst), "existing")
            self.assertNotEqual(dst.read_bytes(), src.read_bytes())

            self.assertEqual(r2j.convert_photo(src, dst, overwrite=True), "copied")
            self.assertEqual(dst.read_bytes(), src.read_bytes())

    def test_refuses_symlink_destination(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "in.jpg"
            target = Path(tmp) / "target.jpg"
            link = Path(tmp) / "link.jpg"
            src.write_bytes(b"a")
            target.write_bytes(b"b")
            os.symlink(target, link)

            with self.assertRaisesRegex(ValueError, "symlink"):
                r2j.convert_photo(src, link)

    def test_sips_success_and_no_leftover_temp_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "photo.arw"
            dst = Path(tmp) / "out" / "photo.jpg"
            dst.parent.mkdir()
            src.write_bytes(b"raw")
            valid_bytes = _make_valid_jpeg_bytes()

            def fake_run(cmd, capture_output, text):
                out_path = Path(cmd[cmd.index("--out") + 1])
                out_path.write_bytes(valid_bytes)
                return subprocess.CompletedProcess(cmd, 0, "", "")

            with mock.patch("raw_to_jpeg.subprocess.run", side_effect=fake_run) as mocked:
                status = r2j.convert_photo(
                    src, dst, quality=92, match_args=["--matchTo", "/tmp/p.icc"]
                )

            self.assertEqual(status, "converted")
            self.assertEqual(dst.read_bytes(), valid_bytes)
            called_cmd = mocked.call_args[0][0]
            self.assertIn("92", called_cmd)
            self.assertIn("--matchTo", called_cmd)
            self.assertEqual(list(dst.parent.iterdir()), [dst])

    def test_sips_failure_and_blank_decode_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "photo.arw"
            dst = Path(tmp) / "out" / "photo.jpg"
            dst.parent.mkdir()
            src.write_bytes(b"raw")

            def fail_run(cmd, capture_output, text):
                return subprocess.CompletedProcess(cmd, 1, "", "boom")

            with mock.patch("raw_to_jpeg.subprocess.run", side_effect=fail_run):
                with self.assertRaisesRegex(RuntimeError, "boom"):
                    r2j.convert_photo(src, dst)
            self.assertEqual(list(dst.parent.iterdir()), [])

            def blank_run(cmd, capture_output, text):
                out_path = Path(cmd[cmd.index("--out") + 1])
                out_path.write_bytes(_make_blank_jpeg_bytes())
                return subprocess.CompletedProcess(cmd, 0, "", "")

            with mock.patch("raw_to_jpeg.subprocess.run", side_effect=blank_run):
                with self.assertRaisesRegex(ValueError, "blank"):
                    r2j.convert_photo(src, dst)
            self.assertEqual(list(dst.parent.iterdir()), [])


class CliTests(unittest.TestCase):
    def test_invalid_arguments(self) -> None:
        stderr = io.StringIO()
        with mock.patch("sys.stderr", stderr):
            with self.assertRaises(SystemExit) as ctx:
                r2j.main(["some_dir", "--quality", "101"])
            self.assertEqual(ctx.exception.code, 2)

        stderr = io.StringIO()
        with mock.patch("sys.stderr", stderr):
            with self.assertRaises(SystemExit) as ctx:
                r2j.main(["some_dir", "--workers", "0"])
            self.assertEqual(ctx.exception.code, 2)

    def test_missing_sips_returns_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "photos"
            root.mkdir()
            (root / "IMG_1.arw").write_bytes(b"raw")
            out = Path(tmp) / "out"
            stderr = io.StringIO()
            with mock.patch("raw_to_jpeg.shutil.which", return_value=None):
                with mock.patch("sys.stderr", stderr):
                    code = r2j.main([str(root), "-o", str(out)])
            self.assertEqual(code, 1)
            self.assertIn("sips", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
