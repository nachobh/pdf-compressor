# PDF Compressor

PDF Compressor reduces the size of scanned PDFs while retaining their image resolution. It accepts a single PDF or searches a directory recursively, preserving filenames and the folder structure in a new destination. Original files stay in place.

## Requirements

- Bash
- Python 3.11 or later with Pillow
- qpdf 11 or later with JSON update support
- Poppler utilities (`pdfimages`, `pdfsig`, `pdftoppm`, and `pdftotext`)

All processing runs locally.

## Usage

From the project directory, pass a directory to compress PDF files larger than 4 MB:

```bash
./compress-pdf.sh "/path/to/Documents"
```

By default, this creates `Documents - Compressed PDFs` alongside the source directory. Use `--destination` to choose a new output directory and `--min-mb` to change the input size threshold:

```bash
./compress-pdf.sh "/path/to/Documents" \
  --destination "$HOME/Compressed Documents" --min-mb 2.5
```

Pass a single PDF and use `--min-mb 0` to process it regardless of size:

```bash
./compress-pdf.sh "/path/to/document.pdf" --min-mb 0
```

The size threshold selects input files. The final size depends on the document. The script skips digitally signed PDFs and files it cannot make smaller. It reports verification failures and continues with the remaining documents.

## Quality checks

The script recompresses images only when they become smaller and stay within a pixel difference threshold. Before saving a copy, it verifies the PDF structure, page count, extractable text, image dimensions and resolution, and the appearance of up to three sample pages.

## License

[Apache License 2.0](LICENSE).
