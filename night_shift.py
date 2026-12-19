from __future__ import annotations

import hashlib
import io
import json
import os
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
import traceback
import zipfile
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from tkinter import Tk, ttk, filedialog, messagebox
from tkinter.scrolledtext import ScrolledText
from xml.etree import ElementTree as ET


BOOK_EXTENSIONS = {".epub", ".pdf", ".azw", ".azw3", ".mobi", ".fb2"}

FORMAT_PREFERENCE = {
    ".epub": 0,
    ".pdf": 1,
    ".azw3": 2,
    ".azw": 3,
    ".mobi": 4,
    ".fb2": 5,
}

OCR_CORRUPTION_THRESHOLD = 0.08
OCR_MIN_SUSPICIOUS_WORDS = 3

# Limit applies separately to each folder job.
MAX_SUBFOLDER_WORKERS = 3

# Bound GUI work per Tkinter poll to help keep the window responsive.
MAX_MESSAGES_PER_POLL = 250

# Limit visible GUI history; the complete diagnostics log remains on disk.
MAX_GUI_LOG_LINES = 1000

SCAN_CACHE_FILENAME = ".book_batch_scan_cache.json"

PRINT_PAGE_TOKEN_RE = re.compile(r"⟦PRINT_PAGE:(.*?)⟧")
RETAIL_SUFFIX_RE = re.compile(r"\s*\[\s*retail\s*\]\s*$", re.IGNORECASE)

PYRAMID_LOGO = r"""               .
              /=\\
             /===\ \
            /=====\'
           /=======\'' \
          /=========\ ' '\
         /===========\''   \
        /=============\ ' '  \
       /===============\   ''  \
      /=================\ ' ' ' '\
     /===================\' ' '  ' \
    /=====================\' '   ' ' \
   /=======================\  '   ' /
  /=========================\   ' /
 /===========================\'  /
/=============================\/"""

PANDOC_LUA_FILTER = r'''
local function plain_inlines(text)
    local result = {}
    for word in text:gmatch("%S+") do
        if #result > 0 then
            table.insert(result, pandoc.Space())
        end
        table.insert(result, pandoc.Str(word))
    end
    return result
end

local function image_name(src)
    src = (src or ""):gsub("[?#].*$", "")
    return src:match("([^/\\]+)$") or src
end

local function page_label(attributes)
    attributes = attributes or {}
    local label =
        attributes["title"]
        or attributes["aria-label"]
        or attributes["data-page"]
        or attributes["id"]
        or ""

    local number = label:match("(%d+)")
    if number then
        return number
    end
    if label ~= "" then
        return label
    end
    return "?"
end

local function is_pagebreak(attributes)
    attributes = attributes or {}
    local epub_type = attributes["epub:type"] or ""
    local role = attributes["role"] or ""
    local class = attributes["class"] or ""

    return epub_type:match("pagebreak")
        or role:match("doc%-pagebreak")
        or class:match("pagebreak")
end

local function marker(label)
    label = tostring(label or "?")
    label = label:gsub("[\r\n]", " ")
    return pandoc.Str("⟦PRINT_PAGE:" .. label .. "⟧")
end

local function raw_pagebreak(html)
    if not html then
        return nil
    end

    local lower = html:lower()
    if not lower:match("pagebreak") and not lower:match("doc%-pagebreak") then
        return nil
    end

    local label =
        html:match('[Tt][Ii][Tt][Ll][Ee]%s*=%s*"([^"]+)"')
        or html:match("[Tt][Ii][Tt][Ll][Ee]%s*=%s*'([^']+)'")
        or html:match('[Aa][Rr][Ii][Aa]%-[Ll][Aa][Bb][Ee][Ll]%s*=%s*"([^"]+)"')
        or html:match("[Aa][Rr][Ii][Aa]%-[Ll][Aa][Bb][Ee][Ll]%s*=%s*'([^']+)'")
        or html:match('[Ii][Dd]%s*=%s*"([^"]+)"')
        or html:match("[Ii][Dd]%s*=%s*'([^']+)'")
        or "?"

    local number = label:match("(%d+)")
    return marker(number or label)
end

return {
    Span = function(element)
        if is_pagebreak(element.attributes) then
            return marker(page_label(element.attributes))
        end
    end,

    Div = function(element)
        if is_pagebreak(element.attributes) then
            return pandoc.Para({marker(page_label(element.attributes))})
        end
    end,

    Image = function(element)
        local name = image_name(element.src)
        if name == "" then
            name = pandoc.utils.stringify(element.alt)
        end
        if name == "" then
            name = "unnamed"
        end
        return plain_inlines("(image: " .. name .. ")")
    end,

    Link = function(element)
        local label = pandoc.utils.stringify(element.content)
        local target = element.target or ""
        if label == "" then
            label = target
        end
        if target == "" then
            return plain_inlines("(link: " .. label .. ")")
        end
        return plain_inlines("(link: " .. label .. " — " .. target .. ")")
    end,

    RawInline = function(element)
        if element.format:match("html") then
            local page_marker = raw_pagebreak(element.text)
            if page_marker then
                return page_marker
            end
            return {}
        end
    end,

    RawBlock = function(element)
        if element.format:match("html") then
            local page_marker = raw_pagebreak(element.text)
            if page_marker then
                return pandoc.Para({page_marker})
            end
            return {}
        end
    end,
}
'''
class StopRequested(Exception):
    """Raised when a job's stop event has been set."""


@dataclass
class Job:
    job_id: int
    source: Path
    destination: Path
    status: str = "Pending"
    stop_event: threading.Event = field(default_factory=threading.Event)
    thread: threading.Thread | None = None


class UnionFind:
    def __init__(self, size: int):
        self.parent = list(range(size))

    def find(self, item: int) -> int:
        if self.parent[item] != item:
            self.parent[item] = self.find(self.parent[item])
        return self.parent[item]

    def union(self, left: int, right: int) -> None:
        left_root = self.find(left)
        right_root = self.find(right)
        if left_root != right_root:
            self.parent[right_root] = left_root


def normalize(value: str) -> str:
    value = value.casefold()
    value = re.sub(r"[\W_]+", " ", value, flags=re.UNICODE)
    return " ".join(value.split())


def normalized_stem(path: Path) -> str:
    """Normalize a filename stem, ignoring a trailing [Retail] suffix."""
    return normalize(RETAIL_SUFFIX_RE.sub("", path.stem))


def clean_report_text(value) -> str:
    if value is None:
        return ""
    text = str(value).replace("\r\n", "\n").replace("\r", "\n")
    return " ".join(text.replace("\n", " ").split())


def report_value(label: str, value) -> str:
    return f"- **{label}:** {clean_report_text(value) or '—'}"


def is_inside(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def paths_overlap(first: Path, second: Path) -> bool:
    return is_inside(first, second) or is_inside(second, first)


def check_stop(stop_event: threading.Event) -> None:
    if stop_event.is_set():
        raise StopRequested()


def sha256_file(path: Path, stop_event: threading.Event) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        while True:
            check_stop(stop_event)
            chunk = file.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def mirror_source_directories(
    source_root: Path,
    destination_root: Path,
    stop_event: threading.Event,
    report,
) -> int:
    """
    Create a complete directory-only mirror of the source beneath destination.

    The selected destination is the mirror root: source-root files map there,
    and source subfolders map to matching relative folders. No source files
    are copied. Empty directories are included.
    """
    source_root = source_root.resolve()
    destination_root.mkdir(parents=True, exist_ok=True)
    mirrored_count = 0

    def raise_walk_error(error):
        raise error

    for current, directories, _filenames in os.walk(
        source_root,
        topdown=True,
        onerror=raise_walk_error,
    ):
        check_stop(stop_event)
        directories.sort(key=str.casefold)

        current_path = Path(current)
        relative_path = current_path.relative_to(source_root)
        target_path = (
            destination_root / relative_path
            if relative_path.parts
            else destination_root
        )

        try:
            target_path.mkdir(parents=True, exist_ok=True)
        except OSError as error:
            raise RuntimeError(
                f"Could not create mirrored destination folder "
                f"{target_path}: {error}"
            ) from error

        mirrored_count += 1

    report(
        f"Created destination folder mirror: {mirrored_count} "
        f"directory/directories, including empty folders"
    )
    return mirrored_count


def load_scan_cache(path: Path, report) -> dict:
    """Load cached file stats, hashes, and metadata for one folder job."""
    if not path.is_file():
        return {}

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("files"), dict):
            return data["files"]
    except Exception as error:
        report(
            f"Scan cache could not be read; starting a fresh cache: {error}"
        )
    return {}


def save_scan_cache(path: Path, cache: dict, report) -> None:
    """Write the scan cache atomically so an interrupted write is harmless."""
    temporary_path = path.with_name(path.name + ".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary_path.write_text(
            json.dumps({"version": 1, "files": cache}, indent=2),
            encoding="utf-8",
        )
        os.replace(temporary_path, path)
        report(f"Scan cache saved: {len(cache)} file record(s)")
    except OSError as error:
        report(f"Could not save scan cache: {error}")
        try:
            temporary_path.unlink(missing_ok=True)
        except OSError:
            pass


def discover_scan_tasks(source_root: Path) -> list[dict]:
    """
    Make one recursive task for each immediate subfolder, plus one task for
    supported files directly in the selected root folder.
    """
    try:
        entries = sorted(
            source_root.iterdir(),
            key=lambda path: path.name.casefold(),
        )
    except OSError as error:
        raise RuntimeError(
            f"Could not list source folder {source_root}: {error}"
        ) from error

    tasks = []
    direct_files = [
        path for path in entries
        if path.is_file() and path.suffix.casefold() in BOOK_EXTENSIONS
    ]

    for path in entries:
        if path.is_dir():
            tasks.append({
                "path": path,
                "recursive": True,
                "label": path.name,
            })

    if direct_files:
        tasks.append({
            "path": source_root,
            "recursive": False,
            "files": direct_files,
            "label": "(files directly in main folder)",
        })

    return tasks


def scan_folder_task(
    task: dict,
    destination: Path,
    stop_event: threading.Event,
) -> tuple[list[dict], list[str]]:
    """
    Inventory supported files in one folder task.

    This stage reads file stats only. Hashing and metadata extraction happen
    later, after results from all folder tasks have been merged.
    """
    records = []
    errors = []
    destination_resolved = destination.resolve()

    def add_file(path: Path):
        check_stop(stop_event)
        if path.suffix.casefold() not in BOOK_EXTENSIONS:
            return

        try:
            resolved = path.resolve()
            if is_inside(resolved, destination_resolved):
                return

            stat = path.stat()
            records.append({
                "path": str(path),
                "filename": path.name,
                "extension": path.suffix.casefold(),
                "size_bytes": stat.st_size,
                "mtime_ns": stat.st_mtime_ns,
                "sha256": None,
                "title": path.stem,
                "author": "",
            })
        except OSError as error:
            errors.append(f"Could not stat {path}: {error}")

    if not task["recursive"]:
        for path in task.get("files", []):
            add_file(path)
        return records, errors

    def walk_error(error):
        errors.append(str(error))

    for current, directories, filenames in os.walk(
        task["path"],
        topdown=True,
        onerror=walk_error,
    ):
        check_stop(stop_event)
        current_path = Path(current)
        directories.sort(key=str.casefold)
        filenames.sort(key=str.casefold)

        for filename in filenames:
            add_file(current_path / filename)

    return records, errors
def epub_metadata(path: Path) -> tuple[str, str]:
    try:
        with zipfile.ZipFile(path) as archive:
            container = ET.fromstring(
                archive.read("META-INF/container.xml")
            )
            rootfile = next(
                node for node in container.iter()
                if node.tag.endswith("rootfile")
            )
            opf = ET.fromstring(archive.read(rootfile.attrib["full-path"]))

            title = ""
            author = ""
            for node in opf.iter():
                name = node.tag.rsplit("}", 1)[-1].casefold()
                text = (node.text or "").strip()
                if name == "title" and text and not title:
                    title = text
                elif name == "creator" and text and not author:
                    author = text
            return title, author
    except Exception:
        return "", ""


def pdf_metadata(path: Path) -> tuple[str, str]:
    try:
        import pymupdf as fitz

        with fitz.open(path) as document:
            metadata = document.metadata or {}
            return (
                (metadata.get("title") or "").strip(),
                (metadata.get("author") or "").strip(),
            )
    except Exception:
        return "", ""


def get_metadata(path: Path) -> tuple[str, str]:
    if path.suffix.casefold() == ".epub":
        title, author = epub_metadata(path)
    elif path.suffix.casefold() == ".pdf":
        title, author = pdf_metadata(path)
    else:
        title, author = "", ""
    return title or path.stem, author


def choose_preferred(records: list[dict]) -> int:
    """Return the preferred record's index within the supplied list."""
    def rank(record: dict):
        return (
            FORMAT_PREFERENCE.get(record["extension"], 99),
            -record["size_bytes"],
            record["path"].casefold(),
        )

    return min(range(len(records)), key=lambda index: rank(records[index]))


def build_groups(records: list[dict]) -> list[list[int]]:
    """
    Group exact files and same-folder filename stems.

    Exact-hash grouping is attempted only when a hash was calculated.
    Filename matching ignores the extension and a trailing [Retail] suffix.
    Title and author metadata do not determine duplicate groups.
    """
    union_find = UnionFind(len(records))
    by_hash = defaultdict(list)
    by_folder_stem = defaultdict(list)

    for index, record in enumerate(records):
        file_hash = record.get("sha256")
        if file_hash:
            by_hash[file_hash].append(index)

        path = Path(record["path"])
        folder_key = normalize(str(path.parent))
        stem_key = normalized_stem(path)
        if stem_key:
            by_folder_stem[(folder_key, stem_key)].append(index)

    for matches in list(by_hash.values()) + list(by_folder_stem.values()):
        for index in matches[1:]:
            union_find.union(matches[0], index)

    grouped = defaultdict(list)
    for index in range(len(records)):
        grouped[union_find.find(index)].append(index)

    return list(grouped.values())


def write_duplicate_report(path: Path, groups: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)

    exact_count = sum(group["type"] == "exact" for group in groups)
    likely_count = sum(group["type"] == "likely" for group in groups)
    file_count = sum(len(group["records"]) for group in groups)

    lines = [
        "# Duplicate Review",
        "",
        f"**Duplicate groups:** {len(groups)}  ",
        f"**Exact-match groups:** {exact_count}  ",
        f"**Likely-match groups:** {likely_count}  ",
        f"**Files listed:** {file_count}",
        "",
        "The selected file is the one chosen for conversion. Likely matches "
        "are grouped by filename stem within the same folder, ignoring a "
        "trailing [Retail] suffix. Title and author metadata are shown for "
        "reference but are not used for grouping.",
        "",
    ]

    if not groups:
        lines.extend(["No duplicate groups detected.", ""])
    else:
        for group in groups:
            lines.extend([
                f"## Group {group['number']}: {group['type'].title()} match",
                "",
                f"**Reason:** {group['reason']}  ",
                f"**Files:** {len(group['records'])}",
                "",
            ])

            for local_index, record in enumerate(group["records"]):
                selected = local_index == group["selected_local"]
                file_hash = record.get("sha256")
                hash_display = (
                    f"`{file_hash}`"
                    if file_hash
                    else "Not calculated (no same-size candidate)"
                )
                lines.extend([
                    f"### {'Selected for conversion — ' if selected else ''}"
                    f"{record['filename']}",
                    "",
                    report_value("Title", record["title"]),
                    report_value("Author", record["author"]),
                    report_value("Format", record["extension"]),
                    report_value("Source", record["path"]),
                    report_value("SHA-256", hash_display),
                    report_value("Selected", "Yes" if selected else "No"),
                    "",
                ])

    path.write_text("\n".join(lines), encoding="utf-8")


def write_conversion_report(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)

    succeeded = sum(row["status"] == "OK" for row in rows)
    skipped = sum(row["status"] == "SKIPPED" for row in rows)
    failed = sum(row["status"] == "FAILED" for row in rows)

    lines = [
        "# Conversion Results",
        "",
        f"**Processed:** {len(rows)}  ",
        f"**Succeeded:** {succeeded}  ",
        f"**Skipped (output already exists):** {skipped}  ",
        f"**Failed:** {failed}",
        "",
    ]

    if not rows:
        lines.extend(["No conversions were processed.", ""])
    else:
        for number, row in enumerate(rows, start=1):
            lines.extend([
                f"## {number}. {Path(row['source']).name}",
                "",
                report_value("Status", row["status"]),
                report_value("Source", row["source"]),
                report_value("Markdown output", row["markdown"]),
            ])
            if row.get("note"):
                lines.append(
                    f"- **Note:** {clean_report_text(row['note'])}"
                )
            lines.append("")

    path.write_text("\n".join(lines), encoding="utf-8")


def run_external(command, stop_event, stage, report, set_status) -> None:
    """Run a subprocess while continuously reading its output."""
    report(f"{stage}: starting")
    report(f"Command: {' '.join(str(item) for item in command)}")
    set_status(f"{stage}: starting")

    try:
        process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
            bufsize=1,
        )
    except FileNotFoundError as error:
        raise RuntimeError(
            f"Could not find {command[0]!r}. Install it and make sure it is "
            "available on PATH."
        ) from error

    output_queue = queue.Queue()

    def read_output():
        try:
            if process.stdout:
                for line in process.stdout:
                    output_queue.put(line.rstrip())
        finally:
            output_queue.put(None)

    reader = threading.Thread(target=read_output, daemon=True)
    reader.start()

    start = time.monotonic()
    last_status = start
    last_log = start
    output_finished = False
    recent_output = []
    last_output = ""

    while process.poll() is None or not output_finished:
        if stop_event.is_set() and process.poll() is None:
            report(f"{stage}: stop requested; terminating process")
            process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            reader.join(timeout=2)
            raise StopRequested()

        try:
            item = output_queue.get(timeout=0.25)
            if item is None:
                output_finished = True
            elif item:
                last_output = item
                recent_output.append(item)
                recent_output = recent_output[-30:]
                report(f"{stage} output: {item}")
        except queue.Empty:
            pass

        now = time.monotonic()
        if now - last_status >= 5:
            elapsed = time.strftime(
                "%H:%M:%S",
                time.gmtime(int(now - start)),
            )
            detail = (
                f"last output: {last_output[:100]}"
                if last_output
                else "no new output"
            )
            status = f"{stage}: running {elapsed}; {detail}"
            set_status(status)
            last_status = now

            if now - last_log >= 30:
                report(status)
                last_log = now

    reader.join(timeout=2)

    elapsed = time.strftime(
        "%H:%M:%S",
        time.gmtime(int(time.monotonic() - start)),
    )
    report(
        f"{stage}: finished with exit code {process.returncode} "
        f"after {elapsed}"
    )

    if process.returncode != 0:
        detail = "\n".join(recent_output).strip()
        raise RuntimeError(
            detail[-3000:]
            or f"{stage} exited with code {process.returncode}."
        )
def score_pdf_text_corruption(text: str) -> dict:
    """
    Estimate suspiciousness from unusual characters within word-like tokens.

    Single-letter words and separated tokens such as "o f" do not count as
    corruption by themselves.
    """
    if not text or not text.strip():
        return {
            "score": 1.0,
            "suspicious_words": 0,
            "total_words": 0,
            "immediate": False,
            "reason": "empty text",
        }

    if "\ufffd" in text or "\x00" in text:
        return {
            "score": 1.0,
            "suspicious_words": 0,
            "total_words": 0,
            "immediate": True,
            "reason": "replacement or null character present",
        }

    if any(ord(char) < 32 and char not in "\n\r\t" for char in text):
        return {
            "score": 1.0,
            "suspicious_words": 0,
            "total_words": 0,
            "immediate": True,
            "reason": "unexpected control character present",
        }

    tokens = re.findall(r"\S+", text)
    word_tokens = []
    suspicious_count = 0
    allowed_internal_punctuation = {"'", "’", "-", "‐", "‑"}

    for token in tokens:
        letters = [char for char in token if char.isalpha()]
        if not letters:
            continue

        word_tokens.append(token)
        token_is_suspicious = False

        if any(char.isdigit() for char in token) and len(letters) >= 2:
            token_is_suspicious = True
        else:
            for position, char in enumerate(token):
                if char.isalpha() or char in allowed_internal_punctuation:
                    continue

                previous_is_letter = (
                    position > 0 and token[position - 1].isalpha()
                )
                next_is_letter = (
                    position + 1 < len(token)
                    and token[position + 1].isalpha()
                )
                if previous_is_letter and next_is_letter:
                    token_is_suspicious = True
                    break

        if token_is_suspicious:
            suspicious_count += 1

    total_words = len(word_tokens)
    score = suspicious_count / total_words if total_words else 0.0
    return {
        "score": score,
        "suspicious_words": suspicious_count,
        "total_words": total_words,
        "immediate": False,
        "reason": (
            f"{suspicious_count} suspicious words out of {total_words}"
            if total_words
            else "no word-like tokens found"
        ),
    }


def get_ocr_modules():
    try:
        import tesserocr
        from PIL import Image

        return tesserocr, Image
    except ImportError as error:
        raise RuntimeError(
            "PDF OCR requires tesserocr and Pillow. Install with:\n"
            "py -m pip install tesserocr pillow"
        ) from error


def find_tessdata_path() -> Path:
    """Find the Tesseract data directory containing eng.traineddata."""
    candidates = []

    prefix = os.environ.get("TESSDATA_PREFIX")
    if prefix:
        prefix_path = Path(prefix)
        candidates.extend([prefix_path, prefix_path / "tessdata"])

    tesseract_exe = shutil.which("tesseract")
    if tesseract_exe:
        candidates.append(
            Path(tesseract_exe).resolve().parent / "tessdata"
        )

    candidates.append(
        Path(r"C:\Program Files\Tesseract-OCR\tessdata")
    )

    for candidate in candidates:
        try:
            if (candidate / "eng.traineddata").is_file():
                return candidate
        except OSError:
            continue

    searched = "\n".join(f"- {path}" for path in candidates)
    raise RuntimeError(
        "Could not find the Tesseract data folder containing "
        "'eng.traineddata'. Searched:\n"
        f"{searched}"
    )


def pdf_to_markdown(source, destination, stop_event, report, set_status):
    try:
        import pymupdf as fitz
    except ImportError as error:
        raise RuntimeError(
            "PDF conversion requires PyMuPDF. Install with: "
            "py -m pip install pymupdf"
        ) from error

    sections = []
    api = None
    tesserocr = None
    Image = None
    total = 0

    try:
        with fitz.open(source) as document:
            total = len(document)

            # Load by index so a malformed page-tree entry does not abort the
            # conversion of all later pages.
            for page_index in range(total):
                number = page_index + 1
                check_stop(stop_event)

                try:
                    page = document.load_page(page_index)
                except Exception as error:
                    error_text = " ".join(str(error).split())
                    report(
                        f"PDF page {number}/{total}: could not load; "
                        f"skipping page: {error_text}"
                    )
                    sections.append(
                        f"## Page {number:03d}\n\n"
                        f"(PDF page could not be loaded: {error_text})"
                    )
                    continue

                try:
                    text = page.get_text("text").strip()
                except Exception as error:
                    error_text = " ".join(str(error).split())
                    report(
                        f"PDF page {number}/{total}: text extraction failed; "
                        f"trying OCR: {error_text}"
                    )
                    text = ""

                score_info = score_pdf_text_corruption(text)

                if not text:
                    should_ocr = True
                    trigger_reason = "no extractable text"
                elif score_info["immediate"]:
                    should_ocr = True
                    trigger_reason = score_info["reason"]
                elif (
                    score_info["suspicious_words"]
                    >= OCR_MIN_SUSPICIOUS_WORDS
                    and score_info["score"] >= OCR_CORRUPTION_THRESHOLD
                ):
                    should_ocr = True
                    trigger_reason = (
                        f"estimated corruption {score_info['score']:.1%} "
                        f"({score_info['suspicious_words']}/"
                        f"{score_info['total_words']} suspicious words)"
                    )
                else:
                    should_ocr = False
                    trigger_reason = ""

                if should_ocr:
                    report(
                        f"PDF page {number}/{total}: OCR triggered: "
                        f"{trigger_reason}"
                    )
                    set_status(
                        f"English OCR: page {number} of {total}"
                    )

                    if api is None:
                        tesserocr, Image = get_ocr_modules()
                        tessdata_path = find_tessdata_path()
                        try:
                            api = tesserocr.PyTessBaseAPI(
                                path=str(tessdata_path),
                                lang="eng",
                                psm=tesserocr.PSM.AUTO,
                            )
                        except Exception as error:
                            raise RuntimeError(
                                "Could not initialize the Tesseract API with "
                                f"English data in {tessdata_path}. Check that "
                                "eng.traineddata is present."
                            ) from error

                        report(
                            "Persistent Tesseract API initialized with "
                            "English language data"
                        )

                    image = None
                    try:
                        check_stop(stop_event)

                        # Preserve the tested image path:
                        # 300-DPI grayscale render -> PNG bytes -> Pillow.
                        pixmap = page.get_pixmap(
                            matrix=fitz.Matrix(300 / 72, 300 / 72),
                            colorspace=fitz.csGRAY,
                            alpha=False,
                        )
                        image = Image.open(
                            io.BytesIO(pixmap.tobytes("png"))
                        )

                        api.Clear()
                        clear_adaptive = getattr(
                            api,
                            "ClearAdaptiveClassifier",
                            None,
                        )
                        if clear_adaptive is not None:
                            clear_adaptive()

                        api.SetImage(image)
                        ocr_text = api.GetUTF8Text().strip()
                        check_stop(stop_event)

                        if ocr_text:
                            text = ocr_text
                            report(
                                f"PDF page {number}/{total}: OCR returned "
                                f"{len(text)} characters"
                            )
                        elif not text:
                            text = (
                                "(no text recognized; manual review may "
                                "be needed)"
                            )
                            report(
                                f"PDF page {number}/{total}: "
                                "OCR returned no text"
                            )
                        else:
                            report(
                                f"PDF page {number}/{total}: OCR returned "
                                "no text; keeping existing embedded text"
                            )

                    except StopRequested:
                        raise
                    except Exception as error:
                        report(
                            f"PDF page {number}/{total}: OCR failed: {error}"
                        )
                        if not text:
                            text = f"(OCR failed: {error})"
                    finally:
                        if image is not None:
                            image.close()

                else:
                    report(
                        f"PDF page {number}/{total}: OCR skipped; estimated "
                        f"corruption {score_info['score']:.1%} "
                        f"({score_info['suspicious_words']}/"
                        f"{score_info['total_words']} suspicious words)"
                    )
                    set_status(f"PDF text: page {number} of {total}")

                if not text:
                    text = "(no extractable text)"

                section = f"## Page {number:03d}\n\n{text}"

                try:
                    image_count = len(page.get_images(full=True))
                    for image_number in range(1, image_count + 1):
                        section += (
                            f"\n\n(image/chart: image {image_number} "
                            f"on PDF page {number})"
                        )
                except Exception:
                    pass

                try:
                    for link in page.get_links():
                        if link.get("uri"):
                            section += f"\n\n(link: {link['uri']})"
                        elif link.get("page") is not None:
                            section += (
                                f"\n\n(link: PDF page "
                                f"{int(link['page']) + 1})"
                            )
                except Exception:
                    pass

                sections.append(section)

    finally:
        if api is not None:
            try:
                api.End()
            except Exception:
                pass

    check_stop(stop_event)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(
        "\n\n".join(sections) + "\n",
        encoding="utf-8",
    )
    report(f"PDF extraction complete: {total} pages")
    
def is_word_token(token: str) -> bool:
    cleaned = re.sub(r"^[#>*_~`]+|[#>*_~`]+$", "", token)
    return bool(re.search(r"\w", cleaned, flags=re.UNICODE))


def add_synthetic_epub_pages(
    markdown: str,
    words_per_page: int = 300,
    words_per_line: int = 20,
) -> str:
    if PRINT_PAGE_TOKEN_RE.search(markdown):
        result = PRINT_PAGE_TOKEN_RE.sub(
            lambda match: (
                f"\n\n## Page {match.group(1).strip() or '?'}\n\n"
            ),
            markdown,
        )
        return result.rstrip() + "\n"

    output = ["## Page 001", ""]
    page_number = 1
    page_words = 0
    line_words = 0
    inside_code = False

    for source_line in markdown.splitlines():
        stripped = source_line.strip()

        if stripped.startswith(("```", "~~~")):
            inside_code = not inside_code
            output.append(source_line)
            continue

        if inside_code:
            output.append(source_line)
            continue

        if not stripped:
            output.append("")
            line_words = 0
            continue

        authored_break = (
            source_line.endswith("  ") or source_line.endswith("\\")
        )
        current_line = []

        for token in source_line.rstrip().split():
            if is_word_token(token) and page_words >= words_per_page:
                if current_line:
                    output.append(" ".join(current_line) + "  ")
                    current_line = []

                page_number += 1
                page_words = 0
                line_words = 0
                output.extend(["", f"## Page {page_number:03d}", ""])

            current_line.append(token)
            if is_word_token(token):
                page_words += 1
                line_words += 1

            if line_words >= words_per_line:
                output.append(" ".join(current_line) + "  ")
                current_line = []
                line_words = 0

                if page_words >= words_per_page:
                    page_number += 1
                    page_words = 0
                    output.extend(["", f"## Page {page_number:03d}", ""])

        if current_line:
            output.append(
                " ".join(current_line) + ("  " if authored_break else "")
            )

        if authored_break:
            line_words = 0

    return "\n".join(output).rstrip() + "\n"


def pandoc_epub_to_markdown(
    source,
    destination,
    stop_event,
    report,
    set_status,
):
    destination.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory() as temp_dir:
        filter_path = Path(temp_dir) / "clean_markdown.lua"
        temporary_markdown = Path(temp_dir) / "pandoc_output.md"
        filter_path.write_text(PANDOC_LUA_FILTER, encoding="utf-8")

        set_status("Pandoc: converting EPUB to Markdown")
        run_external(
            [
                "pandoc",
                str(source),
                "--to=markdown-raw_html",
                "--wrap=none",
                f"--lua-filter={filter_path}",
                "-o",
                str(temporary_markdown),
            ],
            stop_event,
            "Pandoc",
            report,
            set_status,
        )

        check_stop(stop_event)
        markdown = temporary_markdown.read_text(encoding="utf-8")
        markdown = add_synthetic_epub_pages(markdown)
        check_stop(stop_event)
        destination.write_text(markdown, encoding="utf-8")


def convert_to_markdown(
    source,
    destination,
    stop_event,
    report,
    set_status,
):
    extension = source.suffix.casefold()

    if extension == ".pdf":
        pdf_to_markdown(
            source,
            destination,
            stop_event,
            report,
            set_status,
        )
    elif extension == ".epub":
        pandoc_epub_to_markdown(
            source,
            destination,
            stop_event,
            report,
            set_status,
        )
    else:
        with tempfile.TemporaryDirectory() as temp_dir:
            temporary_epub = Path(temp_dir) / "converted.epub"
            set_status("Calibre: converting to EPUB")

            run_external(
                ["ebook-convert", str(source), str(temporary_epub)],
                stop_event,
                "Calibre",
                report,
                set_status,
            )

            check_stop(stop_event)
            pandoc_epub_to_markdown(
                temporary_epub,
                destination,
                stop_event,
                report,
                set_status,
            )


def markdown_destination(
    source_root: Path,
    destination_root: Path,
    source: Path,
) -> Path:
    relative_folder = source.parent.relative_to(source_root)
    return destination_root / relative_folder / f"{source.stem}.md"


def atomic_convert(
    source: Path,
    output_path: Path,
    stop_event: threading.Event,
    report,
    set_status,
) -> None:
    """Convert to a temporary file, then rename only after success."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    temporary_output = output_path.with_name(
        f".{output_path.stem}.partial.md"
    )

    if temporary_output.exists():
        try:
            temporary_output.unlink()
        except OSError:
            pass

    try:
        convert_to_markdown(
            source,
            temporary_output,
            stop_event,
            report,
            set_status,
        )
        check_stop(stop_event)
        os.replace(temporary_output, output_path)
    except Exception:
        try:
            if temporary_output.exists():
                temporary_output.unlink()
        except OSError:
            pass
        raise


def default_state_path() -> Path:
    """Store the persistent job queue in the user's local app-data folder."""
    base = os.environ.get("LOCALAPPDATA")
    if base:
        directory = Path(base) / "BookBatchConverter"
    else:
        directory = Path.home() / ".book_batch_converter"

    directory.mkdir(parents=True, exist_ok=True)
    return directory / "jobs.json"
    
def calculate_candidate_hashes(
    records: list[dict],
    cache: dict,
    stop_event: threading.Event,
    report,
    progress_callback=None,
) -> dict:
    """
    Reuse cached hashes; hash only files sharing a size with another file.

    Different-size files cannot be byte-identical.
    """
    by_size = defaultdict(list)

    for index, record in enumerate(records):
        check_stop(stop_event)
        cache_key = str(Path(record["path"]).resolve())
        record["_cache_key"] = cache_key
        cached = cache.get(cache_key)

        cache_is_current = (
            isinstance(cached, dict)
            and cached.get("size_bytes") == record["size_bytes"]
            and cached.get("mtime_ns") == record["mtime_ns"]
        )

        if cache_is_current:
            record["sha256"] = cached.get("sha256") or None
            if cached.get("metadata_read"):
                record["title"] = (
                    cached.get("title") or Path(record["path"]).stem
                )
                record["author"] = cached.get("author") or ""
                record["_metadata_cached"] = True
            else:
                record["_metadata_cached"] = False
        else:
            record["sha256"] = None
            record["_metadata_cached"] = False
            cache[cache_key] = {
                "size_bytes": record["size_bytes"],
                "mtime_ns": record["mtime_ns"],
            }

        by_size[record["size_bytes"]].append(index)

    candidates = [
        index
        for same_size_indices in by_size.values()
        if len(same_size_indices) > 1
        for index in same_size_indices
        if not records[index].get("sha256")
    ]

    if not candidates:
        report("Hashing: no uncached same-size candidates to hash")
        if progress_callback:
            progress_callback(1, 1, "No new hashes needed")
        return cache

    worker_count = min(MAX_SUBFOLDER_WORKERS, len(candidates))
    report(
        f"Hashing: calculating {len(candidates)} hash(es) for "
        f"same-size candidates using {worker_count} worker(s)"
    )

    completed = 0
    with ThreadPoolExecutor(
        max_workers=worker_count,
        thread_name_prefix="BookHash",
    ) as executor:
        futures = {
            executor.submit(
                sha256_file,
                Path(records[index]["path"]),
                stop_event,
            ): index
            for index in candidates
        }

        for future in as_completed(futures):
            check_stop(stop_event)
            index = futures[future]
            record = records[index]

            try:
                record["sha256"] = future.result()
            except StopRequested:
                raise
            except Exception as error:
                report(f"Could not hash {record['path']}: {error}")
                record["sha256"] = None

            completed += 1
            if progress_callback:
                progress_callback(
                    completed,
                    len(candidates),
                    f"Hashing: {record['filename']}",
                )

    for record in records:
        entry = cache.setdefault(record["_cache_key"], {})
        entry["size_bytes"] = record["size_bytes"]
        entry["mtime_ns"] = record["mtime_ns"]

        if record.get("sha256"):
            entry["sha256"] = record["sha256"]
        else:
            entry.pop("sha256", None)

        if record.get("_metadata_cached"):
            entry["metadata_read"] = True
            entry["title"] = record.get("title", "")
            entry["author"] = record.get("author", "")

    return cache


def load_metadata_for_duplicate_records(
    records: list[dict],
    groups: list[list[int]],
    cache: dict,
    stop_event: threading.Event,
    report,
) -> dict:
    """Read EPUB/PDF metadata only for files included in the duplicate report."""
    metadata_file_count = sum(
        1
        for indices in groups
        if len(indices) > 1
        for index in indices
        if not records[index].get("_metadata_cached")
    )

    if metadata_file_count == 0:
        report("Metadata: duplicate-report metadata already cached")
        return cache

    report(
        f"Metadata: reading details for {metadata_file_count} "
        "duplicate-report file(s)"
    )

    for indices in groups:
        if len(indices) <= 1:
            continue

        for index in indices:
            check_stop(stop_event)
            record = records[index]
            if record.get("_metadata_cached"):
                continue

            title, author = get_metadata(Path(record["path"]))
            record["title"] = title
            record["author"] = author

            entry = cache.setdefault(record["_cache_key"], {})
            entry.update({
                "size_bytes": record["size_bytes"],
                "mtime_ns": record["mtime_ns"],
                "metadata_read": True,
                "title": title,
                "author": author,
            })
            if record.get("sha256"):
                entry["sha256"] = record["sha256"]

    return cache
    
class NightShiftApp:
    RUNNABLE_STATUSES = {
        "Pending",
        "Pending (recovered)",
        "Stopped",
        "Error",
    }

    def __init__(self, root: Tk):
        self.root = root
        self.root.title("Night Shift — Book to Markdown")
        self.root.geometry("1100x720")
        self.root.minsize(800, 520)

        self.messages = queue.Queue()
        self.jobs: dict[int, Job] = {}
        self.next_job_id = 1
        self.state_path = default_state_path()
        self.theme_path = self.state_path.with_name("theme.json")
        self.theme_mode = self._load_theme_mode()
        self.closing = False

        self._build_ui()
        self._apply_theme()
        self._load_jobs()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(100, self._poll_messages)

    def _build_ui(self):
        self.root.columnconfigure(0, weight=1)
        self.root.rowconfigure(2, weight=2)
        self.root.rowconfigure(4, weight=3)

        # Night Shift identity header
        header = ttk.Frame(self.root, padding=(12, 10))
        header.grid(row=0, column=0, sticky="ew")
        header.columnconfigure(1, weight=1)

        logo = ttk.Label(
            header,
            text=PYRAMID_LOGO,
            font=("Consolas", 7),
            justify="left",
        )
        logo.grid(row=0, column=0, rowspan=2, sticky="nw", padx=(0, 16))

        brand = ttk.Label(
            header,
            text="NIGHT SHIFT",
            style="Brand.TLabel",
            font=("Consolas", 20, "bold"),
        )
        brand.grid(row=0, column=1, sticky="sw")

        subtitle = ttk.Label(
            header,
            text="EBOOK DEDUPLICATION + MARKDOWN CONVERSION  //  MYTHOS NOIR",
            style="Accent.TLabel",
            font=("Consolas", 10, "bold"),
        )
        subtitle.grid(row=1, column=1, sticky="nw", pady=(4, 0))

        self.theme_button = ttk.Button(
            header,
            text="MODE: DARK",
            command=self._toggle_theme,
        )
        self.theme_button.grid(row=0, column=2, rowspan=2, sticky="ne", padx=4)

        # Command strip
        toolbar = ttk.Frame(self.root, padding=(10, 4))
        toolbar.grid(row=1, column=0, sticky="ew")

        ttk.Button(
            toolbar,
            text="ADD FOLDER JOB",
            command=self._add_job,
        ).pack(side="left", padx=(0, 8))

        ttk.Button(
            toolbar,
            text="RUN / RESUME PENDING",
            command=self._run_pending,
        ).pack(side="left", padx=(0, 8))

        ttk.Button(
            toolbar,
            text="RUN / RESUME SELECTED",
            command=self._run_selected,
        ).pack(side="left", padx=(0, 8))

        ttk.Button(
            toolbar,
            text="STOP SELECTED",
            command=self._stop_selected,
        ).pack(side="left", padx=(0, 8))

        ttk.Button(
            toolbar,
            text="STOP ALL",
            command=self._stop_all,
        ).pack(side="left", padx=(0, 8))

        ttk.Button(
            toolbar,
            text="REMOVE SELECTED",
            command=self._remove_selected,
        ).pack(side="left")

        # Job queue
        jobs_frame = ttk.LabelFrame(
            self.root,
            text=" JOB QUEUE ",
            padding=8,
        )
        jobs_frame.grid(
            row=2,
            column=0,
            sticky="nsew",
            padx=10,
            pady=(2, 8),
        )
        jobs_frame.columnconfigure(0, weight=1)
        jobs_frame.rowconfigure(0, weight=1)

        columns = ("source", "destination", "status", "progress")
        self.job_tree = ttk.Treeview(
            jobs_frame,
            columns=columns,
            show="headings",
            selectmode="extended",
        )

        for column, label, width in (
            ("source", "SOURCE FOLDER", 330),
            ("destination", "MARKDOWN DESTINATION", 330),
            ("status", "STATUS", 300),
            ("progress", "PROGRESS", 90),
        ):
            self.job_tree.heading(column, text=label)
            self.job_tree.column(column, width=width, anchor="w")

        tree_scroll = ttk.Scrollbar(
            jobs_frame,
            orient="vertical",
            command=self.job_tree.yview,
        )
        self.job_tree.configure(yscrollcommand=tree_scroll.set)
        self.job_tree.grid(row=0, column=0, sticky="nsew")
        tree_scroll.grid(row=0, column=1, sticky="ns")

        help_label = ttk.Label(
            self.root,
            text=(
                "JOBS SCAN SUBFOLDERS  //  DESTINATIONS MUST NOT OVERLAP SOURCES  //  "
                "EXISTING MARKDOWN OUTPUTS ARE SKIPPED ON RESUME\n"
                "EPUB IS PREFERRED FOR DUPLICATE GROUPS  //  PDF OCR USES ENGLISH "
                "AND MAY REQUIRE MANUAL PROOFREADING"
            ),
            style="Muted.TLabel",
            wraplength=1050,
            justify="left",
            font=("Consolas", 9),
        )
        help_label.grid(
            row=3,
            column=0,
            sticky="ew",
            padx=14,
            pady=(0, 8),
        )

        # Diagnostics terminal
        log_frame = ttk.LabelFrame(
            self.root,
            text=" DIAGNOSTICS // TRANSMISSION LOG ",
            padding=8,
        )
        log_frame.grid(
            row=4,
            column=0,
            sticky="nsew",
            padx=10,
            pady=(0, 10),
        )
        log_frame.columnconfigure(0, weight=1)
        log_frame.rowconfigure(0, weight=1)

        self.log_view = ScrolledText(
            log_frame,
            height=12,
            wrap="word",
            state="disabled",
            font=("Consolas", 9),
            borderwidth=1,
            relief="solid",
        )
        self.log_view.grid(row=0, column=0, sticky="nsew")

    def _load_theme_mode(self) -> str:
        try:
            data = json.loads(self.theme_path.read_text(encoding="utf-8"))
            mode = data.get("theme")
            if mode in {"dark", "light"}:
                return mode
        except (OSError, json.JSONDecodeError, AttributeError):
            pass
        return "dark"

    def _toggle_theme(self):
        self.theme_mode = "light" if self.theme_mode == "dark" else "dark"
        self._apply_theme()

        try:
            self.theme_path.write_text(
                json.dumps({"theme": self.theme_mode}, indent=2),
                encoding="utf-8",
            )
        except OSError as error:
            self._append_log(f"Could not save theme preference: {error}")

    def _apply_theme(self):
        style = ttk.Style(self.root)

        try:
            style.theme_use("clam")
        except Exception:
            pass

        if self.theme_mode == "dark":
            colors = {
                "bg": "#030703",
                "panel": "#080F08",
                "field": "#020502",
                "fg": "#78D77D",
                "muted": "#499653",
                "border": "#4D9F55",
                "accent": "#78D77D",
                "selected_bg": "#78D77D",
                "selected_fg": "#020502",
                "button": "#0A150A",
            }
        else:
            colors = {
                "bg": "#C0C0C0",
                "panel": "#C0C0C0",
                "field": "#D5D5D5",
                "fg": "#111811",
                "muted": "#344A37",
                "border": "#008000",
                "accent": "#006B2D",
                "selected_bg": "#008000",
                "selected_fg": "#FFFFFF",
                "button": "#C8C8C8",
            }

        self.root.configure(background=colors["bg"])

        style.configure(
            ".",
            background=colors["bg"],
            foreground=colors["fg"],
            font=("Consolas", 10),
        )
        style.configure("TFrame", background=colors["bg"])
        style.configure(
            "TLabelframe",
            background=colors["bg"],
            bordercolor=colors["border"],
            relief="solid",
        )
        style.configure(
            "TLabelframe.Label",
            background=colors["bg"],
            foreground=colors["accent"],
            font=("Consolas", 10, "bold"),
        )
        style.configure(
            "TLabel",
            background=colors["bg"],
            foreground=colors["fg"],
        )
        style.configure(
            "Brand.TLabel",
            background=colors["bg"],
            foreground=colors["accent"],
            font=("Consolas", 20, "bold"),
        )
        style.configure(
            "Accent.TLabel",
            background=colors["bg"],
            foreground=colors["accent"],
        )
        style.configure(
            "Muted.TLabel",
            background=colors["bg"],
            foreground=colors["muted"],
        )
        style.configure(
            "TButton",
            background=colors["button"],
            foreground=colors["fg"],
            bordercolor=colors["border"],
            padding=(10, 5),
            relief="raised",
            font=("Consolas", 9, "bold"),
        )
        style.map(
            "TButton",
            background=[
                ("pressed", colors["accent"]),
                ("active", colors["panel"]),
            ],
            foreground=[
                ("pressed", colors["selected_fg"]),
                ("active", colors["accent"]),
            ],
        )
        style.configure(
            "Treeview",
            background=colors["field"],
            fieldbackground=colors["field"],
            foreground=colors["fg"],
            bordercolor=colors["border"],
            rowheight=25,
            font=("Consolas", 9),
        )
        style.map(
            "Treeview",
            background=[("selected", colors["selected_bg"])],
            foreground=[("selected", colors["selected_fg"])],
        )
        style.configure(
            "Treeview.Heading",
            background=colors["panel"],
            foreground=colors["accent"],
            bordercolor=colors["border"],
            relief="solid",
            font=("Consolas", 9, "bold"),
        )
        style.map(
            "Treeview.Heading",
            background=[("active", colors["button"])],
            foreground=[("active", colors["accent"])],
        )
        style.configure(
            "Vertical.TScrollbar",
            background=colors["button"],
            troughcolor=colors["bg"],
            bordercolor=colors["border"],
            arrowcolor=colors["accent"],
        )

        self.log_view.configure(
            background=colors["field"],
            foreground=colors["fg"],
            insertbackground=colors["accent"],
            selectbackground=colors["selected_bg"],
            selectforeground=colors["selected_fg"],
            highlightbackground=colors["border"],
            highlightcolor=colors["accent"],
        )

        try:
            self.log_view.vbar.configure(
                background=colors["button"],
                troughcolor=colors["bg"],
                activebackground=colors["accent"],
                highlightbackground=colors["border"],
            )
        except Exception:
            pass

        self.theme_button.configure(
            text=f"MODE: {self.theme_mode.upper()}",
        )
        
    def _append_logs(self, messages: list[str]):
        if not messages:
            return

        try:
            was_at_bottom = self.log_view.yview()[1] >= 0.999
        except Exception:
            was_at_bottom = True

        self.log_view.configure(state="normal")
        self.log_view.insert("end", "\n".join(messages) + "\n")

        try:
            line_count = int(
                self.log_view.index("end-1c").split(".")[0]
            )
            if line_count > MAX_GUI_LOG_LINES:
                delete_through = line_count - MAX_GUI_LOG_LINES
                self.log_view.delete("1.0", f"{delete_through}.0")
        except Exception:
            pass

        if was_at_bottom:
            self.log_view.see("end")
        self.log_view.configure(state="disabled")

    def _append_log(self, text: str):
        self._append_logs([text])

    def _persist_jobs(self):
        data = {
            "version": 1,
            "next_job_id": self.next_job_id,
            "jobs": [
                {
                    "job_id": job.job_id,
                    "source": str(job.source),
                    "destination": str(job.destination),
                    "status": job.status,
                }
                for job in self.jobs.values()
            ],
        }

        temporary_path = self.state_path.with_suffix(".tmp")
        try:
            temporary_path.write_text(
                json.dumps(data, indent=2),
                encoding="utf-8",
            )
            os.replace(temporary_path, self.state_path)
        except OSError as error:
            self._append_log(f"Could not save job list: {error}")

    def _load_jobs(self):
        if not self.state_path.exists():
            return

        try:
            data = json.loads(
                self.state_path.read_text(encoding="utf-8")
            )
        except Exception:
            self._append_log(
                "Saved job list could not be loaded. "
                f"File: {self.state_path}"
            )
            return

        self.next_job_id = int(data.get("next_job_id", 1))

        for saved in data.get("jobs", []):
            try:
                job_id = int(saved["job_id"])
                source = Path(saved["source"])
                destination = Path(saved["destination"])
                old_status = str(saved.get("status", "Pending"))

                if (
                    old_status in {"Running", "Starting…"}
                    or old_status.startswith((
                        "Scanning:",
                        "Hashing:",
                        "Deduplicating:",
                        "Conversion:",
                        "Pandoc:",
                        "Calibre:",
                        "English OCR:",
                    ))
                ):
                    status = "Pending (recovered)"
                else:
                    status = old_status

                job = Job(
                    job_id=job_id,
                    source=source,
                    destination=destination,
                    status=status,
                )
                self.jobs[job_id] = job

                self.job_tree.insert(
                    "",
                    "end",
                    iid=str(job_id),
                    values=(
                        str(source),
                        str(destination),
                        status,
                        "—",
                    ),
                )

                if status == "Pending (recovered)":
                    job.status = "Pending"
            except Exception as error:
                self._append_log(f"Could not restore a saved job: {error}")

        if self.jobs:
            self.next_job_id = max(
                self.next_job_id,
                max(self.jobs) + 1,
            )
            self._persist_jobs()
            self._append_log(
                f"Restored {len(self.jobs)} saved job(s). "
                "Run pending or selected jobs to resume."
            )

    def _add_job(self):
        source_text = filedialog.askdirectory(
            title="Select source folder"
        )
        if not source_text:
            return

        destination_text = filedialog.askdirectory(
            title="Select Markdown destination folder"
        )
        if not destination_text:
            return

        source = Path(source_text).resolve()
        destination = Path(destination_text).resolve()

        if not source.is_dir():
            messagebox.showerror(
                "Source folder",
                "Select a valid source folder.",
            )
            return

        if paths_overlap(source, destination):
            messagebox.showerror(
                "Folder selection",
                "The source and destination folders must not be the same "
                "or contain one another. Choose a separate destination "
                "tree for the mirrored folders and Markdown files.",
            )
            return

        job_id = self.next_job_id
        self.next_job_id += 1
        job = Job(
            job_id=job_id,
            source=source,
            destination=destination,
        )
        self.jobs[job_id] = job

        self.job_tree.insert(
            "",
            "end",
            iid=str(job_id),
            values=(
                str(source),
                str(destination),
                "Pending",
                "—",
            ),
        )
        self._persist_jobs()

    def _selected_job_ids(self) -> list[int]:
        result = []
        for item in self.job_tree.selection():
            try:
                result.append(int(item))
            except ValueError:
                pass
        return result

    def _remove_selected(self):
        selected_ids = self._selected_job_ids()

        for job_id in selected_ids:
            job = self.jobs.get(job_id)
            if job and job.thread and job.thread.is_alive():
                messagebox.showwarning(
                    "Job is running",
                    "Stop a running job before removing it.",
                )
                return

        for job_id in selected_ids:
            self.jobs.pop(job_id, None)
            if self.job_tree.exists(str(job_id)):
                self.job_tree.delete(str(job_id))

        self._persist_jobs()

    def _validate_destinations(self, jobs: list[Job]) -> bool:
        pending_ids = {job.job_id for job in jobs}
        relevant_jobs = [
            job
            for job in self.jobs.values()
            if job.job_id in pending_ids
            or (job.thread and job.thread.is_alive())
        ]

        for index, left in enumerate(relevant_jobs):
            for right in relevant_jobs[index + 1:]:
                if paths_overlap(left.destination, right.destination):
                    messagebox.showerror(
                        "Destination conflict",
                        "Two jobs have the same or overlapping destination "
                        "folders. Give each job a separate destination.",
                    )
                    return False

        for job in relevant_jobs:
            if paths_overlap(job.source, job.destination):
                messagebox.showerror(
                    "Folder conflict",
                    "A job's source and destination folders overlap. "
                    "Choose a separate destination tree.",
                )
                return False

        for job in relevant_jobs:
            for other in relevant_jobs:
                if (
                    job.job_id != other.job_id
                    and is_inside(job.destination, other.source)
                ):
                    messagebox.showerror(
                        "Folder conflict",
                        "A job's destination is inside another job's source "
                        "folder. Choose a destination outside all source "
                        "folders.",
                    )
                    return False

        return True

    def _start_jobs(self, jobs: list[Job]):
        if not jobs:
            return
        if not self._validate_destinations(jobs):
            return

        # Folder jobs remain concurrent; each job's scan/conversion worker
        # limit is enforced separately inside that job.
        for job in jobs:
            job.stop_event.clear()
            job.status = "Running"
            self._set_row(
                job,
                status="Starting…",
                progress="0%",
            )
            job.thread = threading.Thread(
                target=self._run_job,
                args=(job,),
                daemon=True,
            )
            job.thread.start()

        self._persist_jobs()
        self._append_log(f"Started {len(jobs)} job(s) concurrently.")

    def _run_pending(self):
        pending = [
            job
            for job in self.jobs.values()
            if job.status in self.RUNNABLE_STATUSES
            and not (job.thread and job.thread.is_alive())
        ]

        if not pending:
            messagebox.showinfo(
                "No pending jobs",
                "There are no pending, stopped, or errored jobs to run.",
            )
            return

        self._start_jobs(pending)

    def _run_selected(self):
        selected_ids = set(self._selected_job_ids())
        if not selected_ids:
            messagebox.showinfo(
                "No jobs selected",
                "Select one or more job rows first.",
            )
            return

        selected = [
            self.jobs[job_id]
            for job_id in selected_ids
            if job_id in self.jobs
        ]
        runnable = [
            job
            for job in selected
            if job.status in self.RUNNABLE_STATUSES
            and not (job.thread and job.thread.is_alive())
        ]
        ignored = len(selected) - len(runnable)

        if not runnable:
            messagebox.showinfo(
                "No selected jobs to run",
                "Selected jobs must be Pending, Stopped, or Error, and not "
                "already running. Completed jobs are not restarted.",
            )
            return

        self._start_jobs(runnable)
        if ignored:
            self._append_log(
                f"Ignored {ignored} selected job(s) that were completed, "
                "already running, or otherwise not runnable."
            )
    def _stop_selected(self):
        for job_id in self._selected_job_ids():
            job = self.jobs.get(job_id)
            if job and job.thread and job.thread.is_alive():
                job.stop_event.set()
                self._append_log(f"[Job {job_id}] Stop requested.")

    def _stop_all(self):
        count = 0
        for job in self.jobs.values():
            if job.thread and job.thread.is_alive():
                job.stop_event.set()
                count += 1
        self._append_log(
            f"Stop requested for {count} running job(s)."
        )

    def _set_row(self, job: Job, status=None, progress=None):
        item_id = str(job.job_id)
        if not self.job_tree.exists(item_id):
            return

        values = list(self.job_tree.item(item_id, "values"))
        if status is not None:
            values[2] = status
        if progress is not None:
            values[3] = progress
        self.job_tree.item(item_id, values=values)

    def _send(self, *message):
        self.messages.put(message)
        
    def _run_job(self, job: Job):
        source_root = job.source
        destination = job.destination
        records = []
        duplicate_groups = []
        conversion_rows = []
        log_path = destination / "conversion_diagnostics.log"
        cache_path = destination / SCAN_CACHE_FILENAME
        outcome = "completed"

        log_lock = threading.Lock()
        rows_lock = threading.Lock()
        progress_lock = threading.Lock()

        def report(text: str):
            line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {text}"
            try:
                destination.mkdir(parents=True, exist_ok=True)
                with log_lock:
                    with log_path.open("a", encoding="utf-8") as file:
                        file.write(line + "\n")
            except OSError:
                pass
            self._send("log", job.job_id, line)

        def set_status(text: str):
            self._send("status", job.job_id, text)

        def send_progress(phase, current, total, detail):
            self._send(
                "progress",
                job.job_id,
                phase,
                current,
                total,
                detail,
            )

        try:
            destination.mkdir(parents=True, exist_ok=True)
            report("==== New or resumed run ====")
            report(f"Source: {source_root}")
            report(f"Destination: {destination}")

            # Create every directory in the source tree in the destination,
            # including empty folders, before scanning or converting files.
            mirror_source_directories(
                source_root,
                destination,
                job.stop_event,
                report,
            )

            tasks = discover_scan_tasks(source_root)
            cache = load_scan_cache(cache_path, report)

            report(
                f"Created {len(tasks)} scan task(s); up to "
                f"{MAX_SUBFOLDER_WORKERS} run concurrently per job."
            )
            send_progress(
                "Scanning",
                0,
                len(tasks),
                "Starting folder scans",
            )

            if tasks:
                worker_count = min(MAX_SUBFOLDER_WORKERS, len(tasks))
                completed_tasks = 0

                with ThreadPoolExecutor(
                    max_workers=worker_count,
                    thread_name_prefix=f"BookScan-{job.job_id}",
                ) as executor:
                    future_to_task = {
                        executor.submit(
                            scan_folder_task,
                            task,
                            destination,
                            job.stop_event,
                        ): task
                        for task in tasks
                    }

                    for future in as_completed(future_to_task):
                        check_stop(job.stop_event)
                        task = future_to_task[future]

                        try:
                            task_records, scan_errors = future.result()
                            records.extend(task_records)
                            for error in scan_errors:
                                report(
                                    f"Scan warning ({task['label']}): {error}"
                                )
                        except StopRequested:
                            raise
                        except Exception:
                            report(
                                f"Scan task failed ({task['label']}):\n"
                                f"{traceback.format_exc()}"
                            )

                        completed_tasks += 1
                        send_progress(
                            "Scanning",
                            completed_tasks,
                            len(tasks),
                            f"Finished: {task['label']}",
                        )

            records.sort(key=lambda item: item["path"].casefold())
            report(
                f"Folder scan complete: found {len(records)} supported file(s)"
            )
            check_stop(job.stop_event)

            def hash_progress(current, total, detail):
                send_progress("Hashing", current, total, detail)

            cache = calculate_candidate_hashes(
                records,
                cache,
                job.stop_event,
                report,
                progress_callback=hash_progress,
            )

            send_progress(
                "Deduplicating",
                0,
                1,
                "Grouping files across the entire source folder",
            )
            groups = build_groups(records)

            cache = load_metadata_for_duplicate_records(
                records,
                groups,
                cache,
                job.stop_event,
                report,
            )

            current_cache_keys = {
                record["_cache_key"] for record in records
            }
            cache = {
                key: value
                for key, value in cache.items()
                if key in current_cache_keys
            }
            save_scan_cache(cache_path, cache, report)

            selected_indices = []
            duplicate_group_number = 0

            for indices in groups:
                member_records = [records[index] for index in indices]
                selected_local = choose_preferred(member_records)
                selected_indices.append(indices[selected_local])

                if len(member_records) > 1:
                    duplicate_group_number += 1
                    hashes = [
                        record.get("sha256")
                        for record in member_records
                    ]
                    identical = all(hashes) and len(set(hashes)) == 1

                    same_folder_stem = len({
                        (
                            normalize(str(Path(record["path"]).parent)),
                            normalized_stem(Path(record["path"])),
                        )
                        for record in member_records
                    }) == 1

                    if identical:
                        reason = "Files have identical SHA-256 hashes"
                        kind = "exact"
                    elif same_folder_stem:
                        reason = (
                            "Same folder and filename stem after ignoring "
                            "trailing [Retail]"
                        )
                        kind = "likely"
                    else:
                        reason = (
                            "Connected by exact-hash and filename-stem matches"
                        )
                        kind = "likely"

                    duplicate_groups.append({
                        "number": duplicate_group_number,
                        "type": kind,
                        "reason": reason,
                        "records": member_records,
                        "selected_local": selected_local,
                    })

            write_duplicate_report(
                destination / "duplicate_report.md",
                duplicate_groups,
            )
            report(
                f"Global duplicate scan complete: "
                f"{len(duplicate_groups)} duplicate group(s)"
            )
            check_stop(job.stop_event)
            
            # Preserve the global duplicate decision, then convert in parallel
            # by immediate subfolder. Each output keeps its relative path.
            conversion_tasks = defaultdict(list)
            for index in selected_indices:
                source_path = Path(records[index]["path"])
                relative_path = source_path.relative_to(source_root)

                if len(relative_path.parts) > 1:
                    task_key = relative_path.parts[0]
                else:
                    task_key = "(files directly in main folder)"

                conversion_tasks[task_key].append(index)

            ordered_conversion_tasks = sorted(
                conversion_tasks.items(),
                key=lambda item: item[0].casefold(),
            )
            conversion_total = len(selected_indices)

            send_progress(
                "Conversion",
                0,
                conversion_total,
                "Starting subfolder conversions",
            )
            completed_books = 0

            def convert_folder(task_key, indices):
                nonlocal completed_books

                for index in indices:
                    check_stop(job.stop_event)
                    record = records[index]
                    source_path = Path(record["path"])
                    output_path = markdown_destination(
                        source_root,
                        destination,
                        source_path,
                    )

                    def set_book_status(
                        text,
                        book_name=source_path.name,
                    ):
                        self._send(
                            "status",
                            job.job_id,
                            f"{book_name} — {text}",
                        )

                    if output_path.exists():
                        status = "SKIPPED"
                        note = (
                            "Markdown output already exists; left unchanged."
                        )
                        report(f"Skipped existing output: {output_path}")
                    else:
                        report(f"Starting conversion: {source_path}")
                        set_book_status(
                            f"Preparing: {source_path.name}"
                        )

                        try:
                            atomic_convert(
                                source_path,
                                output_path,
                                job.stop_event,
                                report,
                                set_book_status,
                            )
                            status = "OK"
                            note = ""
                            report(f"Conversion committed: {output_path}")
                        except StopRequested:
                            raise
                        except Exception:
                            status = "FAILED"
                            note = traceback.format_exc()
                            report(
                                f"Conversion failed for {source_path}:\n{note}"
                            )

                    with rows_lock:
                        conversion_rows.append({
                            "source": str(source_path),
                            "markdown": str(output_path),
                            "status": status,
                            "note": note,
                        })

                    with progress_lock:
                        completed_books += 1
                        current = completed_books

                    send_progress(
                        "Conversion",
                        current,
                        conversion_total,
                        f"{status}: {source_path.name}",
                    )

            if ordered_conversion_tasks:
                conversion_worker_count = min(
                    MAX_SUBFOLDER_WORKERS,
                    len(ordered_conversion_tasks),
                )
                report(
                    f"Starting conversions for "
                    f"{len(ordered_conversion_tasks)} folder task(s) with "
                    f"up to {conversion_worker_count} worker(s)."
                )

                with ThreadPoolExecutor(
                    max_workers=conversion_worker_count,
                    thread_name_prefix=f"BookConvert-{job.job_id}",
                ) as executor:
                    future_to_task = {
                        executor.submit(convert_folder, task_key, indices):
                        task_key
                        for task_key, indices in ordered_conversion_tasks
                    }

                    for future in as_completed(future_to_task):
                        check_stop(job.stop_event)
                        task_key = future_to_task[future]
                        try:
                            future.result()
                        except StopRequested:
                            raise
                        except Exception:
                            report(
                                f"Conversion task failed ({task_key}):\n"
                                f"{traceback.format_exc()}"
                            )

            conversion_rows.sort(
                key=lambda row: row["source"].casefold()
            )

        except StopRequested:
            outcome = "stopped"
            report("Stop requested; processing halted.")
        except Exception:
            outcome = "error"
            details = traceback.format_exc()
            report(f"Fatal error:\n{details}")
            self._send("fatal", job.job_id, details)
        finally:
            try:
                write_duplicate_report(
                    destination / "duplicate_report.md",
                    duplicate_groups,
                )
                write_conversion_report(
                    destination / "conversion_log.md",
                    conversion_rows,
                )
            except Exception:
                report(
                    "Could not write reports:\n" + traceback.format_exc()
                )

            report(f"Run finished: {outcome}")
            self._send("finished", job.job_id, outcome)
            
    def _on_close(self):
        active = [
            job
            for job in self.jobs.values()
            if job.thread and job.thread.is_alive()
        ]

        if not active:
            self._persist_jobs()
            self.root.destroy()
            return

        confirmed = messagebox.askyesno(
            "Stop jobs and close?",
            "There are active jobs. Stop them and close the app? "
            "Completed Markdown files will be kept, and unfinished jobs can "
            "be resumed the next time you start the app.",
        )
        if not confirmed:
            return

        self.closing = True
        for job in active:
            job.stop_event.set()

        self._persist_jobs()
        self._append_log("Stopping active jobs before closing…")
        self.root.after(250, self._check_close_ready)

    def _check_close_ready(self):
        active = [
            job
            for job in self.jobs.values()
            if job.thread and job.thread.is_alive()
        ]

        if active:
            self.root.after(250, self._check_close_ready)
            return

        self._persist_jobs()
        self.root.destroy()

    def _poll_messages(self):
        log_messages = []
        processed = 0

        while processed < MAX_MESSAGES_PER_POLL:
            try:
                message = self.messages.get_nowait()
            except queue.Empty:
                break

            processed += 1
            kind = message[0]

            if kind == "log":
                _, job_id, text = message
                log_messages.append(f"[Job {job_id}] {text}")

            elif kind == "status":
                _, job_id, status = message
                job = self.jobs.get(job_id)
                if job:
                    self._set_row(job, status=status)

            elif kind == "progress":
                _, job_id, phase, current, total, detail = message
                job = self.jobs.get(job_id)
                if job:
                    percent = int(current * 100 / total) if total else 100
                    self._set_row(
                        job,
                        status=f"{phase}: {detail}",
                        progress=f"{percent}%",
                    )

            elif kind == "fatal":
                _, job_id, details = message
                log_messages.append(
                    f"[Job {job_id}] Fatal error:\n{details}"
                )

            elif kind == "finished":
                _, job_id, outcome = message
                job = self.jobs.get(job_id)

                if job:
                    job.status = {
                        "completed": "Completed",
                        "stopped": "Stopped",
                        "error": "Error",
                    }.get(outcome, outcome)
                    self._set_row(job, status=job.status)
                    self._persist_jobs()

                log_messages.append(
                    f"[Job {job_id}] Finished: {outcome}"
                )

        self._append_logs(log_messages)
        self.root.after(50, self._poll_messages)


if __name__ == "__main__":
    root = Tk()
    app = NightShiftApp(root)
    root.mainloop()