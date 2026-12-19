# Night Shift

Night Shift is a Tkinter application for batch-converting ebook collections to Markdown. It scans selected folders, groups exact and likely duplicates, selects a preferred copy, and converts books while preserving the source folder structure. If you want to search your Markdown files, we recommend using Mentat: https://github.com/MythosNoir/mentat-corpus-search/

## Features

- Scans EPUB, PDF, AZW, AZW3, MOBI, and FB2 files.
- Groups exact duplicates by SHA-256 when hashing is useful, and identifies likely duplicates by matching filename stems within the same folder.
- Selects a preferred file for conversion, favoring EPUB, followed by PDF, AZW3, AZW, MOBI, and FB2.
- Converts PDFs with PyMuPDF and EPUBs with Pandoc. Uses Calibre to convert AZW, AZW3, MOBI, and FB2 files to EPUB before converting them with Pandoc.
- Supports resumable jobs, stopping jobs, and skipping Markdown files that already exist.
- Mirrors the source folder structure in the selected destination, including empty folders.
- Writes duplicate, conversion, and diagnostic reports to the destination.

Images and links are represented as text placeholders; image files are not extracted or embedded in the Markdown. PDF OCR is optional, uses English, and may produce errors. Review conversion output, especially OCR output.

OCR will default to converting a page in a PDF if there are more than 8% corrupted / unreadable characters. This means that some pages with a small amount of corrupted / unreadable characters may not result in readable text; always review Markdown output. 

## Requirements (Windows; macOS/Linux, see below)

- Python 3.15 with Tkinter.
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

## macOS and Linux (experimental; not yet tested)

Night Shift was developed for Windows. macOS and Linux may work, but are not currently supported or verified. You need Python 3.15 with Tkinter, PyMuPDF, Pandoc, and Calibre. The `pandoc` and `ebook-convert` commands must be available on `PATH`.

### Check Python and Tkinter

Install Python 3.15 with Tkinter support. Check that the interpreter can open Tkinter's test window:

    python3.15 --version
    python3.15 -m tkinter

Close the small test window, then create a virtual environment and install the Python requirements:

    python3.15 -m venv .venv
    source .venv/bin/activate
    python -m pip install --upgrade pip
    python -m pip install -r requirements.txt

### macOS

Install Pandoc using Homebrew:

    brew install pandoc

Install Calibre with its official macOS installer. Make sure `ebook-convert` is available from Terminal:

    pandoc --version
    ebook-convert --version

If `ebook-convert` is not found, add the Calibre command-line tools to `PATH`.

### Linux

On Debian or Ubuntu, install the external programs and Tkinter support using the distribution package manager:

    sudo apt update
    sudo apt install python3-tk pandoc calibre

If Python 3.15 was installed separately from the distribution's default Python, install the Tkinter package that matches that Python 3.15 installation. Confirm Tkinter works with:

    python3.15 -m tkinter

Check that the external commands are available:

    pandoc --version
    ebook-convert --version

### Run the app

Activate the virtual environment, then run:

    python night_shift.py

### Optional PDF OCR

Install Tesseract and English language data using your platform's package manager. Then install the optional Python packages:

    python -m pip install -r requirements-ocr.txt

Set `TESSDATA_PREFIX` to the directory containing `eng.traineddata` if Night Shift cannot find the English data automatically. For example, in a shell:

    export TESSDATA_PREFIX="/path/to/tessdata"

OCR output should be reviewed. Conversion results and external-tool availability have not yet been validated on macOS or Linux.

## Output and privacy

Choose a destination folder outside the repository. Night Shift writes converted Markdown, a scan cache, reports, and diagnostics there. Reports and diagnostics can include book titles and full local file paths, so inspect them before sharing. This is all done locally.

## License

MIT. See `LICENSE`.
