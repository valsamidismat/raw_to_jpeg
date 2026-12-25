# raw_to_jpeg

A fast, zero-dependency Python CLI for batch-converting camera RAW photos to JPEG on macOS using the built-in `sips` tool.

## Features

- **Zero dependencies** — pure Python standard library + macOS built-in `sips`.
- **sRGB ColorSync matching** — converts color profiles to sRGB by default (or use any custom `.icc` profile or `--no-color-match`).
- **Atomic & resumable** — writes to a temporary directory before publishing each JPEG, so interrupted runs can be safely resumed without corrupt files.
- **Integrity validation** — verifies JPEG SOI/EOI markers, presence of the Start of Scan (`0xFFDA`) marker, and checks scan data entropy to catch blank/corrupt RAW decodes.
- **Smart RAW + JPEG pair handling** — prefers existing camera JPEGs when both RAW and JPEG share the same stem in a folder (disable with `--raw-only`).
- **Sample preview mode** — `--sample N` picks representative RAW files spread across input folders into a flat preview directory before running a full batch.
- **Parallel processing** — concurrent conversion with live ETA and error count.
- **Safe filesystem handling** — skips hidden files/folders and refuses symlinks on inputs and output targets.

## Requirements

- **macOS** (uses built-in `/usr/bin/sips` and ColorSync ICC profiles)
- **Python 3.9+**

## Quick Start

Run directly with Python — no installation required:

```bash
# Convert a single folder (mirrors subfolder structure into ./JPEG)
python3 raw_to_jpeg.py /path/to/photos

# Convert multiple folders into a custom output directory
python3 raw_to_jpeg.py /path/to/shoot_a /path/to/shoot_b -o /path/to/output

# Quick preview: convert 5 representative RAW files flat into ./preview
python3 raw_to_jpeg.py /path/to/photos --sample 5 -o ./preview

# Convert RAW files only (ignore existing JPEGs), quality 90, 4 workers
python3 raw_to_jpeg.py /path/to/photos --raw-only -q 90 -j 4
```

### Optional Installation

To install the `raw-to-jpeg` console command locally:

```bash
pip install .
raw-to-jpeg /path/to/photos -o /path/to/output
```

## CLI Options

| Option | Default | Description |
| --- | --- | --- |
| `inputs` | *(required)* | One or more input directories or photo files. |
| `-o, --output` | `JPEG` | Output directory. |
| `-q, --quality` | `85` | JPEG quality (`1`–`100`). |
| `-j, --workers` | `min(8, cpu_count)` | Number of parallel worker threads. |
| `--sample N` | `None` | Convert up to `N` representative RAW files flat into `--output`. |
| `--raw-only` | `False` | Convert RAW files only; ignore source JPEGs. |
| `--overwrite` | `False` | Re-convert and overwrite existing output files. |
| `--icc-profile PATH` | macOS `sRGB Profile.icc` | Custom ICC color profile path for `--matchTo`. |
| `--no-color-match` | `False` | Skip ICC profile color matching. |
| `--extensions LIST` | built-in set | Comma-separated RAW extensions (e.g. `.arw,.cr3,.dng`). |

## Supported RAW Formats

By default, the following RAW extensions are recognized (case-insensitive):

`.arw` · `.cr2` · `.cr3` · `.nef` · `.dng` · `.raf` · `.orf` · `.rw2`

Use `--extensions` to override this list.

## How It Works

1. **Inventory & Deduplication**
   - For a single input directory, relative folder structure is mirrored directly inside `--output`.
   - For multiple inputs, each directory is placed under `--output/<folder_name>/`.
   - Within each folder, files are grouped by case-insensitive stem. By default, if a JPEG exists alongside a RAW file, the JPEG is copied rather than re-encoded; pass `--raw-only` to convert RAW files unconditionally.
   - Ambiguous groups (for example, two different RAW formats sharing the same stem without `--raw-only` or a JPEG) raise an explicit error instead of silently overwriting.
2. **Atomic Output**
   - Each image is written to a hidden temporary directory inside the destination folder, validated, and then moved into place. Existing valid outputs are skipped unless `--overwrite` is set.
3. **Validation**
   - Every converted RAW file is checked for valid JPEG header (`0xFFD8`), trailer (`0xFFD9`), Start of Scan marker (`0xFFDA`), and zlib compressibility above 2% on the first 512 KiB of scan data. This catches cases where `sips` exits `0` while producing a blank image (for example, inside restricted sandboxes).

## Running Tests

```bash
python3 -m unittest discover -s tests -v
```

## License

[MIT](LICENSE)
