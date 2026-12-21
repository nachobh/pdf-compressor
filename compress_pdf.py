"""Compress scanned PDFs with qpdf and Pillow."""

import argparse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from decimal import Decimal
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import NamedTemporaryFile, TemporaryDirectory
from threading import Lock
import zlib


COLOR_MODES = {"/DeviceRGB": "RGB", "/DeviceGray": "L"}
MAX_IMAGE_PIXELS = 40_000_000
IMAGE_RMS_LIMIT = 3.0
PAGE_RMS_LIMIT = 4.0
PUBLISH_LOCK = Lock()


def command(*args, check=True):
    return subprocess.run(args, capture_output=True, check=check)


def pdf_images(pdf):
    listing = command("pdfimages", "-list", pdf).stdout.decode()
    return [fields for line in listing.splitlines()[2:]
            if len(fields := line.split()) >= 16]


def listed_size(value):
    match = re.fullmatch(r"(\d+(?:\.\d+)?)([BKMGT]?)", value)
    if not match:
        raise ValueError(f"Unrecognized image size: {value}")
    quantity, unit = match.groups()
    return float(quantity) * 1024 ** "BKMGT".index(unit or "B")


def jpeg_candidate(image, original_size, existing_jpeg):
    # Try full color resolution first. For existing JPEGs, also try progressive
    # encoding if the initial savings are small.
    options = [(88, 0), (92, 0), (96, 0)]
    if existing_jpeg:
        options += [(75, 2), (80, 2), (84, 2), (88, 2)]
    best = None
    size_limit = original_size * 0.97
    for quality, subsampling in options:
        buffer = BytesIO()
        image.save(buffer, "JPEG", quality=quality, subsampling=subsampling,
                   optimize=True, progressive=bool(subsampling))
        if buffer.tell() >= size_limit:
            continue
        buffer.seek(0)
        with Image.open(buffer) as decoded:
            rms = max(ImageStat.Stat(ImageChops.difference(image, decoded)).rms)
        if rms <= IMAGE_RMS_LIMIT:
            best = buffer.getvalue()
            size_limit = len(best)
            if len(best) <= original_size * 0.9:
                break
    return best


def rewrite_images(original, rows, folder):
    objects = {(row[10], row[11]): row for row in rows
               if row[2] == "image" and row[7] == "8" and row[5] in ("rgb", "gray")
               and row[8] in ("image", "jpeg") and row[10].isdigit() and row[11].isdigit()}
    updates = {}
    if objects:
        selectors = [f"--json-object={obj},{gen}" for obj, gen in objects]
        data = json.loads(command(
            "qpdf", "--json-output", "--json-stream-data=file", "--decode-level=generalized",
            f"--json-stream-prefix={folder / 'stream'}", *selectors, original,
        ).stdout)
        for (obj, gen), row in objects.items():
            key = f"obj:{obj} {gen} R"
            if key not in data["qpdf"][1]:
                continue
            stream = data["qpdf"][1][key]["stream"]
            attrs = stream["dict"]
            color = attrs.get("/ColorSpace")
            filters = attrs.get("/Filter")
            if not isinstance(color, str) or color not in COLOR_MODES:
                continue
            if any(name in attrs for name in ("/Decode", "/DecodeParms", "/ImageMask", "/Mask", "/SMask")):
                continue

            mode = COLOR_MODES[color]
            size = attrs["/Width"], attrs["/Height"]
            if size[0] * size[1] > MAX_IMAGE_PIXELS:
                continue
            raw = Path(stream["datafile"])
            wrapped = filters == ["/FlateDecode", "/DCTDecode"]
            existing_jpeg = filters in ("/DCTDecode", ["/DCTDecode"]) or wrapped
            if existing_jpeg:
                jpeg = BytesIO(zlib.decompress(raw.read_bytes())) if wrapped else raw
                with Image.open(jpeg) as decoded:
                    if decoded.size != size or decoded.mode != mode:
                        continue
                    image = decoded.copy()
                original_size = raw.stat().st_size
            elif filters is None:
                image = Image.frombytes(mode, size, raw.read_bytes())
                original_size = listed_size(row[14])
            else:
                continue

            candidate = jpeg_candidate(image, original_size, existing_jpeg)
            if candidate is not None:
                new_stream = folder / f"jpeg-{obj}-{gen}"
                new_stream.write_bytes(candidate)
                attrs["/Filter"] = "/DCTDecode"
                stream["datafile"] = str(new_stream)
                updates[key] = {"stream": stream}

    result = folder / "compressed.pdf"
    options = ["--object-streams=generate", "--recompress-flate", "--compression-level=9"]
    if updates:
        data["qpdf"][1] = updates
        changes = folder / "changes.json"
        changes.write_text(json.dumps(data), encoding="utf-8")
        options.append(f"--update-from-json={changes}")
    command("qpdf", original, *options, result)
    return result


def rendered_page(pdf, page):
    output = command("pdftoppm", "-f", str(page), "-l", str(page),
                     "-scale-to", "1800", "-singlefile", "-png", pdf).stdout
    with Image.open(BytesIO(output)) as image:
        return image.convert("RGB")


def verify(original, result, original_images):
    command("qpdf", "--check", result)
    pages = int(command("qpdf", "--show-npages", original).stdout)
    if int(command("qpdf", "--show-npages", result).stdout) != pages:
        raise ValueError("the page count changed")
    if command("pdftotext", "-layout", original, "-").stdout != command(
        "pdftotext", "-layout", result, "-"
    ).stdout:
        raise ValueError("the extractable text changed")
    # Compare page, type, dimensions, color, bit depth, and resolution.
    fields = (0, 2, 3, 4, 5, 6, 7, 12, 13)
    before = [tuple(row[i] for i in fields) for row in original_images]
    after = [tuple(row[i] for i in fields) for row in pdf_images(result)]
    if before != after:
        raise ValueError("image properties changed")
    for page in sorted({1, (pages + 1) // 2, pages}):
        before_page = rendered_page(original, page)
        after_page = rendered_page(result, page)
        if before_page.size != after_page.size:
            raise ValueError(f"the dimensions of page {page} changed")
        rms = max(ImageStat.Stat(ImageChops.difference(before_page, after_page)).rms)
        if rms > PAGE_RMS_LIMIT:
            raise ValueError(f"the visual difference on page {page} exceeds the limit")


def publish(result, destination):
    destination.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=destination.parent, delete=False) as temporary:
        temporary_path = Path(temporary.name)
    try:
        shutil.copyfile(result, temporary_path)
        with PUBLISH_LOCK:
            if destination.exists():
                raise FileExistsError(f"a copy already exists at {destination}")
            os.replace(temporary_path, destination)
    finally:
        temporary_path.unlink(missing_ok=True)


def compress(files, root, destination):
    original = files[0]
    signatures = command("pdfsig", "-nocert", original, check=False)
    report = signatures.stdout + signatures.stderr
    if b"does not contain any signatures" not in report:
        if b"Signature #" in report:
            return None, "digital signature"
        raise ValueError("could not check for digital signatures")
    rows = pdf_images(original)
    with TemporaryDirectory(prefix="pdf-compressor-") as directory:
        result = rewrite_images(original, rows, Path(directory))
        before, after = original.stat().st_size, result.stat().st_size
        if after >= before:
            return None, "no size reduction"
        verify(original, result, rows)
        for pdf in files:
            publish(result, destination / pdf.relative_to(root))
    return (before, after), None


def decimal_mb(value):
    try:
        number = Decimal(value)
        if not number.is_finite() or number < 0:
            raise ValueError
        return number
    except (ArithmeticError, ValueError):
        raise argparse.ArgumentTypeError("enter a non-negative number") from None


def arguments():
    parser = argparse.ArgumentParser(
        prog="compress-pdf.sh",
        description="Compress PDFs and verify the copies while preserving the original files.",
    )
    parser.add_argument("source", type=Path, help="PDF file or directory to search recursively")
    parser.add_argument("-d", "--destination", type=Path, help="new directory for compressed copies")
    parser.add_argument("--min-mb", type=decimal_mb, default=Decimal(4),
                        help="process files larger than this size in MB (default: 4)")
    return parser, parser.parse_args()


def dependencies():
    global Image, ImageChops, ImageStat
    missing = [exe for exe in ("qpdf", "pdfimages", "pdfsig", "pdftoppm", "pdftotext")
               if not shutil.which(exe)]
    try:
        from PIL import Image, ImageChops, ImageStat
    except ImportError:
        missing.append("Pillow for Python 3")
    if missing:
        raise SystemExit(f"Missing dependencies: {', '.join(missing)}")
    if command("qpdf", "--help=--update-from-json", check=False).returncode:
        raise SystemExit("qpdf 11 or later with --update-from-json is required.")


def find_candidates(source, minimum):
    if source.is_file():
        paths = [source]
    else:
        paths = (Path(parent) / name
                 for parent, _, filenames in os.walk(source, onerror=raise_walk_error)
                 for name in filenames)
    return sorted(pdf for pdf in paths
                  if pdf.suffix.casefold() == ".pdf" and not pdf.is_symlink()
                  and pdf.is_file() and pdf.stat().st_size > minimum)


def raise_walk_error(error):
    raise error


def mb(size):
    return f"{size / 1_000_000:.2f} MB"


def main():
    parser, args = arguments()
    dependencies()
    source = args.source.expanduser().resolve()
    if not source.is_dir() and not (source.is_file() and source.suffix.casefold() == ".pdf"):
        parser.error("the source must be an existing directory or PDF file")
    root = source if source.is_dir() else source.parent
    default_name = f"{source.name if source.is_dir() else source.stem} - Compressed PDFs"
    destination = args.destination.expanduser().resolve() if args.destination else source.with_name(default_name)
    if destination.exists():
        parser.error(f"the destination already exists. Choose a new directory with --destination: {destination}")

    files = find_candidates(source, args.min_mb * 1_000_000)
    if not files:
        print("No PDFs exceed the specified size threshold.")
        return 0
    destination.mkdir(parents=True, exist_ok=False)
    grouped = defaultdict(list)
    for pdf in files:
        with pdf.open("rb") as stream:
            grouped[hashlib.file_digest(stream, "sha256").digest()].append(pdf)

    print(f"Found {len(files)} PDF files larger than {args.min_mb} MB. Destination: {destination}", flush=True)
    compressed = omitted = failures = before_total = after_total = 0
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = {pool.submit(compress, copies, root, destination): copies
                   for copies in grouped.values()}
        for future in as_completed(futures):
            copies = futures[future]
            names = ", ".join(str(pdf.relative_to(root)) for pdf in copies)
            try:
                sizes, reason = future.result()
            except (OSError, ValueError, subprocess.CalledProcessError, zlib.error) as error:
                failures += len(copies)
                detail = error.stderr.decode(errors="replace").strip() if isinstance(
                    error, subprocess.CalledProcessError
                ) and error.stderr else str(error)
                print(f"Error processing {names}: {detail}", file=sys.stderr, flush=True)
                continue
            if sizes is None:
                omitted += len(copies)
                print(f"Skipped ({reason}): {names}", flush=True)
                continue
            before, after = sizes
            compressed += len(copies)
            before_total += before * len(copies)
            after_total += after * len(copies)
            print(f"{mb(before)} → {mb(after)} per file: {names}", flush=True)

    print(f"Compressed: {compressed}. Skipped: {omitted}. Errors: {failures}.")
    if compressed:
        print(f"Total size of compressed files: {mb(before_total)} → {mb(after_total)}.")
    return int(bool(failures))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except OSError as error:
        sys.exit(str(error))
