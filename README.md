# Night Shift

Night Shift is a Windows Tkinter application for batch-converting ebook collections to Markdown. It scans selected folders, groups exact and likely duplicates, selects a preferred copy, and converts books while preserving the source folder structure.

## Features

- Scans EPUB, PDF, AZW, AZW3, MOBI, and FB2 files.
- Groups exact duplicates by SHA-256 when hashing is useful, and identifies likely duplicates by matching filename stems within the same folder.
- Selects a preferred file for conversion, favoring EPUB, followed by PDF, AZW3, AZW, MOBI, and FB2.
- Converts PDFs with PyMuPDF and EPUBs with Pandoc. Uses Calibre to convert AZW, AZW3, MOBI, and FB2 files to EPUB before converting them with Pandoc.
- Supports resumable jobs, stopping jobs, and skipping Markdown files that already exist.
- Mirrors the source folder structure in the selected destination, including empty folders.
- Writes duplicate, conversion, and diagnostic reports to the destination.

Images and links are represented as text placeholders; image files are not extracted or embedded in the Markdown. PDF OCR is optional, uses English, and may produce errors. Review conversion output, especially OCR output.

## Requirements

- Windows and Python 3.15 with Tkinter.
- PyMuPDF, installed from `requirements.txt`.
- Pandoc, installed separately and available on `PATH`.
- Calibre, installed separately; its `ebook-convert` command must be available on `PATH`.
- Optional PDF OCR: Tesseract with English language data, plus the Python packages in `requirements-ocr.txt`.

Tkinter is normally included with the standard Windows Python installation. `tesserocr` can be more installation-sensitive on Windows.

## Install from source

Open PowerShell in the repository folder. Confirm that the default Python launcher uses Python 3.15:

    py --version

If that reports Python 3.15, create and activate a virtual environment, then install the Python requirements:

    py -m venv .venv
    .\.venv\Scripts\Activate.ps1
    python --version
    python -m pip install --upgrade pip
    python -m pip install -r requirements.txt

Confirm that `python --version` inside the environment reports Python 3.15 before continuing. Install Pandoc and Calibre separately. Open a new PowerShell window after installing them and check that both commands are available:

    pandoc --version
    ebook-convert --version

Run the app:

    python night_shift.py

If you do not want to activate the virtual environment, run it directly:

    .\.venv\Scripts\python.exe night_shift.py

### Optional PDF OCR

Install the optional Python packages:

    python -m pip install -r requirements-ocr.txt

Also install Tesseract and its English language data. The app looks for `eng.traineddata` using `TESSDATA_PREFIX`, the Tesseract installation on `PATH`, or the standard `C:\Program Files\Tesseract-OCR\tessdata` folder.

## Output and privacy

Choose a destination folder outside the repository. Night Shift writes converted Markdown, a scan cache, reports, and diagnostics there. Reports and diagnostics can include book titles and full local file paths, so inspect them before sharing.

Do not commit ebooks, converted Markdown, caches, reports, or logs to GitHub. Keep personal source files and conversion output outside the repository.

The saved job queue and theme preference are stored locally in the user's application-data folder. They are not intended to be committed to the repository.

## Validation

The GUI has launched with Python 3.15.0. PyMuPDF 1.28.2 installed and imported, and Pandoc 3.13 and Calibre 9.19.0 were available on `PATH`. These checks confirm basic startup and dependency availability; test each conversion workflow with your own sample files before relying on it.

## License

MIT. See `LICENSE`.