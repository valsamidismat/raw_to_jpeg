"""Fast, zero-dependency macOS batch RAW-to-JPEG converter using ``sips``."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
from typing import AbstractSet, Sequence
import zlib

DEFAULT_RAW_EXTENSIONS: frozenset[str] = frozenset(
    {".arw", ".cr2", ".cr3", ".nef", ".dng", ".raf", ".orf", ".rw2"}
)
JPEG_EXTENSIONS: frozenset[str] = frozenset({".jpg", ".jpeg"})
DEFAULT_SRGB_PROFILE = Path("/System/Library/ColorSync/Profiles/sRGB Profile.icc")
DEFAULT_QUALITY = 85
DEFAULT_WORKERS = min(8, os.cpu_count() or 4)
_MIN_COMPRESSION_RATIO = 0.02
_SCAN_SAMPLE_BYTES = 524_288


@dataclass(frozen=True)
class PhotoTask:
    """Represents a single source image mapped to its JPEG output path."""

    src: Path
    dst: Path
    root_index: int
    is_raw: bool


def _raise_error(error: OSError) -> None:
    raise error


def _is_within(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def parse_extensions(value: str) -> frozenset[str]:
    """Parse a comma-separated list of file extensions into lowercase dot-prefixed tokens."""
    extensions: set[str] = set()
    for raw_item in value.split(","):
        item = raw_item.strip().lower()
        if not item:
            continue
        if not item.startswith("."):
            item = f".{item}"
        if len(item) < 2 or "/" in item or "\\" in item:
            raise ValueError(f"Invalid extension: {raw_item!r}")
        extensions.add(item)
    if not extensions:
        raise ValueError("At least one RAW extension must be provided.")
    return frozenset(extensions)


def collect_photos(
    inputs: Sequence[Path],
    output_dir: Path,
    *,
    raw_extensions: AbstractSet[str] = DEFAULT_RAW_EXTENSIONS,
    raw_only: bool = False,
) -> tuple[list[Path], list[PhotoTask]]:
    """Scan input directories/files and return ``(folders_to_create, tasks)``."""
    if not inputs:
        raise ValueError("At least one input path is required.")

    allowed_exts = set(raw_extensions) if raw_only else set(raw_extensions) | set(JPEG_EXTENSIONS)
    raw_ext_set = frozenset(ext.lower() for ext in raw_extensions)
    out_resolved = output_dir.resolve()
    multiple_inputs = len(inputs) > 1

    folders: list[Path] = []
    seen_folders: set[Path] = set()
    seen_dir_names: dict[str, Path] = {}
    groups: dict[tuple[Path, str], tuple[int, Path, list[Path]]] = {}

    def record_folder(folder: Path) -> None:
        if folder not in seen_folders:
            seen_folders.add(folder)
            folders.append(folder)

    for root_index, raw_input in enumerate(inputs):
        if raw_input.is_symlink():
            raise ValueError(f"Refusing symlink input: {raw_input}")
        if not raw_input.exists():
            raise ValueError(f"Input path does not exist: {raw_input}")

        if raw_input.is_file():
            ext = raw_input.suffix.lower()
            if ext not in allowed_exts:
                continue
            dst_dir = output_dir
            record_folder(dst_dir)
            key = (dst_dir, raw_input.stem.casefold())
            if key in groups:
                raise ValueError(
                    f"Output filename collision for {raw_input} and {groups[key][2][0]}"
                )
            groups[key] = (root_index, dst_dir, [raw_input])
            continue

        if not raw_input.is_dir():
            raise ValueError(f"Invalid input path: {raw_input}")

        input_resolved = raw_input.resolve()
        if input_resolved == out_resolved:
            raise ValueError(
                f"Output directory cannot be the same as input directory: {raw_input}"
            )

        if multiple_inputs:
            dir_name_key = raw_input.name.casefold()
            if dir_name_key in seen_dir_names:
                raise ValueError(
                    f"Duplicate input folder name {raw_input.name!r}: "
                    f"{seen_dir_names[dir_name_key]} and {raw_input}"
                )
            seen_dir_names[dir_name_key] = raw_input
            root_out = output_dir / raw_input.name
        else:
            root_out = output_dir

        for folder_str, dirs, files in os.walk(raw_input, onerror=_raise_error):
            folder = Path(folder_str)
            folder_resolved = folder.resolve()

            if _is_within(folder_resolved, out_resolved):
                dirs[:] = []
                continue

            dirs[:] = sorted(
                d
                for d in dirs
                if not d.startswith(".")
                and not (folder / d).is_symlink()
                and (folder / d).resolve() != out_resolved
            )

            rel = folder.relative_to(raw_input)
            dst_dir = root_out if rel == Path(".") else root_out / rel
            record_folder(dst_dir)

            for name in sorted(files):
                if name.startswith("."):
                    continue
                src = folder / name
                ext = src.suffix.lower()
                if ext not in allowed_exts or src.is_symlink():
                    continue
                key = (dst_dir, src.stem.casefold())
                if key not in groups:
                    groups[key] = (root_index, dst_dir, [src])
                else:
                    groups[key][2].append(src)

    tasks: list[PhotoTask] = []
    seen_dsts: dict[Path, Path] = {}
    for root_index, dst_dir, candidates in groups.values():
        if raw_only:
            choices = candidates
        else:
            jpeg_choices = [p for p in candidates if p.suffix.lower() in JPEG_EXTENSIONS]
            choices = jpeg_choices or candidates
        if len(choices) > 1:
            raise ValueError(f"Ambiguous output: {choices}")
        src = choices[0]
        dst = dst_dir / f"{src.stem}.jpg"
        dst_key = Path(str(dst.parent)) / dst.name.casefold()
        if dst_key in seen_dsts:
            raise ValueError(f"Output filename collision: {seen_dsts[dst_key]} and {src}")
        seen_dsts[dst_key] = src
        tasks.append(
            PhotoTask(
                src=src,
                dst=dst,
                root_index=root_index,
                is_raw=src.suffix.lower() in raw_ext_set,
            )
        )

    return folders, tasks


def ensure_output_dirs(base: Path, folders: Sequence[Path]) -> None:
    """Safely create ``base`` and every directory in ``folders``, refusing symlinks."""
    targets = [base]
    for folder in folders:
        if folder != base:
            targets.append(folder)
    for folder in targets:
        if folder.is_symlink():
            raise ValueError(f"Refusing output symlink: {folder}")
        folder.mkdir(parents=True, exist_ok=True)


def select_samples(
    tasks: Sequence[PhotoTask], count: int, output_dir: Path
) -> list[PhotoTask]:
    """Select up to ``count`` representative RAW tasks spread across input roots."""
    if count < 1:
        raise ValueError("Sample count must be at least 1.")

    by_root: dict[int, list[PhotoTask]] = {}
    for task in tasks:
        if task.is_raw:
            by_root.setdefault(task.root_index, []).append(task)

    groups = [by_root[idx] for idx in sorted(by_root)]
    if not groups:
        raise ValueError("No eligible RAW files found for sampling.")

    chosen: dict[str, PhotoTask] = {}
    round_num = 0
    while len(chosen) < count and any(groups):
        for group in groups:
            if not group:
                continue
            pick_idx = len(group) // 2 if round_num == 0 else len(group) // 4
            task = group.pop(pick_idx)
            stem_key = task.src.stem.casefold()
            if stem_key not in chosen:
                chosen[stem_key] = PhotoTask(
                    src=task.src,
                    dst=output_dir / f"{task.src.stem}.jpg",
                    root_index=task.root_index,
                    is_raw=True,
                )
            if len(chosen) == count:
                break
        round_num += 1

    return list(chosen.values())


def validate_jpeg(path: Path, *, min_compression_ratio: float = _MIN_COMPRESSION_RATIO) -> None:
    """Verify JPEG SOI/EOI markers and reject suspiciously blank/corrupt scan data."""
    if not path.is_file():
        raise ValueError(f"Missing output file: {path}")
    size = path.stat().st_size
    if size < 4:
        raise ValueError("Invalid JPEG: file too small")

    with path.open("rb") as stream:
        if stream.read(2) != b"\xff\xd8":
            raise ValueError("Invalid JPEG header")
        stream.seek(-2, os.SEEK_END)
        if stream.read(2) != b"\xff\xd9":
            raise ValueError("Incomplete JPEG")
        stream.seek(0)
        sos_marker, found, remainder = stream.read().partition(b"\xff\xda")
        del sos_marker
        if not found:
            raise ValueError("Invalid JPEG: missing Start of Scan marker")
        data = remainder[:_SCAN_SAMPLE_BYTES]
        if not data or len(zlib.compress(data, 1)) < len(data) * min_compression_ratio:
            raise ValueError("Suspected blank RAW decode. Check sips outside sandbox.")


def resolve_color_match_args(
    icc_profile: Path | None, disable_color_match: bool
) -> list[str]:
    """Return ``sips`` color-matching flags based on CLI options."""
    if disable_color_match:
        return []

    explicit = icc_profile is not None
    profile = icc_profile if icc_profile is not None else DEFAULT_SRGB_PROFILE
    try:
        profile.read_bytes()
    except OSError as error:
        if explicit:
            raise OSError(f"Cannot read ICC profile {profile}: {error}") from error
        print(
            f"WARNING: running without --matchTo ({profile}): {error}",
            file=sys.stderr,
            flush=True,
        )
        return []
    return ["--matchTo", str(profile)]


def convert_photo(
    src: Path,
    dst: Path,
    *,
    quality: int = DEFAULT_QUALITY,
    match_args: Sequence[str] = (),
    overwrite: bool = False,
) -> str:
    """Convert a RAW photo (or copy a JPEG) atomically into ``dst``."""
    if dst.is_symlink():
        raise ValueError(f"Refusing output symlink: {dst}")
    if dst.is_file() and not overwrite:
        return "existing"

    # Publish only complete files so interrupted runs can be safely resumed.
    with tempfile.TemporaryDirectory(dir=dst.parent, prefix=".raw_to_jpeg-") as tmp:
        tmp_out = Path(tmp) / "photo.jpg"
        if src.suffix.lower() in JPEG_EXTENSIONS:
            shutil.copy2(src, tmp_out)
            status = "copied"
        else:
            cmd = [
                "sips",
                "-s",
                "format",
                "jpeg",
                "-s",
                "formatOptions",
                str(quality),
                *match_args,
                str(src),
                "--out",
                str(tmp_out),
            ]
            result = subprocess.run(cmd, capture_output=True, text=True)
            if result.returncode or not tmp_out.is_file():
                message = result.stderr.strip() or result.stdout.strip() or "sips failed"
                raise RuntimeError(message)
            validate_jpeg(tmp_out)
            status = "converted"

        if not overwrite and (dst.exists() or dst.is_symlink()):
            raise FileExistsError(dst)
        if overwrite:
            os.replace(tmp_out, dst)
        else:
            tmp_out.rename(dst)
        return status


def batch_convert(
    tasks: Sequence[PhotoTask],
    *,
    quality: int,
    match_args: Sequence[str],
    workers: int,
    overwrite: bool,
    print_mapping: bool = False,
) -> tuple[dict[str, int], list[str]]:
    """Run ``convert_photo`` concurrently across ``tasks`` with progress reporting."""
    counts = {"existing": 0, "converted": 0, "copied": 0, "failed": 0}
    errors: list[str] = []
    total = len(tasks)
    start = last = time.monotonic()

    pending: list[PhotoTask] = []
    for task in tasks:
        if print_mapping:
            print(f"{task.src} -> {task.dst}", flush=True)
        if not overwrite and task.dst.is_file() and not task.dst.is_symlink():
            counts["existing"] += 1
        else:
            pending.append(task)

    if pending:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            jobs = {
                pool.submit(
                    convert_photo,
                    task.src,
                    task.dst,
                    quality=quality,
                    match_args=match_args,
                    overwrite=overwrite,
                ): task
                for task in pending
            }
            for idx, job in enumerate(as_completed(jobs), 1):
                try:
                    counts[job.result()] += 1
                except Exception as error:
                    counts["failed"] += 1
                    errors.append(f"{jobs[job].src}: {error}")
                now = time.monotonic()
                if now - last >= 1 or idx == len(jobs):
                    remaining = len(jobs) - idx
                    eta = round((now - start) * remaining / idx)
                    end = "\r" if sys.stdout.isatty() else "\n"
                    print(
                        f"{total - remaining}/{total} | "
                        f"ETA {eta // 3600:02}:{eta // 60 % 60:02}:{eta % 60:02} | "
                        f"errors {len(errors)}",
                        end=end,
                        flush=True,
                    )
                    last = now

    return counts, errors


def build_parser() -> argparse.ArgumentParser:
    """Create the CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="raw_to_jpeg",
        description="Batch-convert RAW photos to validated JPEGs on macOS using sips.",
    )
    parser.add_argument(
        "inputs",
        nargs="+",
        type=Path,
        help="One or more input directories or photo files.",
    )
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=Path("JPEG"),
        help="Output directory (default: ./JPEG).",
    )
    parser.add_argument(
        "-q",
        "--quality",
        type=int,
        default=DEFAULT_QUALITY,
        help=f"JPEG quality from 1 to 100 (default: {DEFAULT_QUALITY}).",
    )
    parser.add_argument(
        "-j",
        "--workers",
        type=int,
        default=DEFAULT_WORKERS,
        help=f"Parallel worker threads (default: {DEFAULT_WORKERS}).",
    )
    parser.add_argument(
        "--sample",
        type=int,
        default=None,
        metavar="N",
        help="Convert up to N representative RAW files flat into the output directory.",
    )
    parser.add_argument(
        "--raw-only",
        action="store_true",
        help="Convert RAW files only; ignore source JPEG files.",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Re-convert and overwrite existing files in the output directory.",
    )
    parser.add_argument(
        "--icc-profile",
        type=Path,
        default=None,
        help="Custom ICC color profile path (default: macOS sRGB Profile.icc).",
    )
    parser.add_argument(
        "--no-color-match",
        action="store_true",
        help="Skip ICC profile color matching.",
    )
    parser.add_argument(
        "--extensions",
        type=str,
        default=None,
        help="Comma-separated list of RAW extensions to process (e.g. .arw,.cr3,.dng).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point."""
    parser = build_parser()
    args = parser.parse_args(argv)

    if not 1 <= args.quality <= 100:
        parser.error("--quality must be between 1 and 100.")
    if args.workers < 1:
        parser.error("--workers must be at least 1.")
    if args.sample is not None and args.sample < 1:
        parser.error("--sample must be at least 1.")

    try:
        raw_extensions = (
            parse_extensions(args.extensions)
            if args.extensions is not None
            else DEFAULT_RAW_EXTENSIONS
        )
        folders, tasks = collect_photos(
            args.inputs,
            args.output,
            raw_extensions=raw_extensions,
            raw_only=args.raw_only,
        )
        if args.sample is not None:
            tasks = select_samples(tasks, args.sample, args.output)
            folders = []
        ensure_output_dirs(args.output, folders)
    except (OSError, ValueError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1

    needs_sips = any(
        task.is_raw and (args.overwrite or not task.dst.is_file() or task.dst.is_symlink())
        for task in tasks
    )
    if needs_sips and shutil.which("sips") is None:
        print(
            "Error: 'sips' command not found. This tool requires macOS (built-in sips).",
            file=sys.stderr,
        )
        return 1

    try:
        match_args = resolve_color_match_args(args.icc_profile, args.no_color_match)
    except OSError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1

    counts, errors = batch_convert(
        tasks,
        quality=args.quality,
        match_args=match_args,
        workers=args.workers,
        overwrite=args.overwrite,
        print_mapping=args.sample is not None,
    )
    print("\n", counts)
    for error in errors:
        print(error, file=sys.stderr)
    return int(bool(errors))


if __name__ == "__main__":
    sys.exit(main())
