"""Read supported local documents for the editor, loading converters on demand."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from html import escape
from io import BytesIO
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

DOCUMENT_EXTENSIONS = frozenset({".pdf", ".docx", ".pptx", ".xlsx", ".wav", ".mp3", ".m4a", ".flac"})


def read_document(path: Path) -> str:
    match path.suffix.lower():
        case ".pdf":
            from pdfminer.high_level import extract_text

            text = extract_text(str(path))
        case ".docx":
            text = _word(path)
        case ".xlsx":
            import pandas as pd

            sheets = pd.read_excel(path, sheet_name=None, engine="openpyxl")
            text = "\n\n".join(
                f"## {name}\n{_markdown(frame.to_html(index=False)).strip()}"
                for name, frame in sheets.items()
            ).strip()
        case ".pptx":
            text = _slides(path)
        case ".wav" | ".mp3" | ".m4a" | ".flac":
            text = _audio(path)
        case _:
            raise ValueError(f"Unsupported document format: {path.suffix}")
    lines = (line.rstrip() for line in text.split("\n"))
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines))


def _markdown(html: str) -> str:
    from bs4 import BeautifulSoup
    from markdownify import ATX, MarkdownConverter

    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style"]):
        tag.decompose()
    for link in soup.find_all("a", href=True):
        try:
            url = urlsplit(link["href"])
            if url.scheme in ("", "http", "https", "file"):
                link["href"] = url._replace(path=quote(unquote(url.path))).geturl()
                continue
        except ValueError:
            pass
        link.unwrap()
    for heading in soup.find_all(re.compile("^h[1-6]$")):
        heading.insert_before("\n")
    return MarkdownConverter(heading_style=ATX).convert_soup(soup)


def _word(path: Path) -> str:
    import mammoth

    # Keep image descriptions without reading or returning embedded image data.
    def image_reference(image) -> dict[str, str]:
        return {"src": f"data:{image.content_type};base64..."}

    with path.open("rb") as stream:
        result = mammoth.convert_to_html(
            stream, convert_image=mammoth.images.img_element(image_reference)
        )
    return _markdown(result.value)


def _slides(path: Path) -> str:
    from pptx import Presentation
    from pptx.enum.shapes import MSO_SHAPE_TYPE

    slides = []
    for number, slide in enumerate(Presentation(str(path)).slides, 1):
        lines = [f"<!-- Slide number: {number} -->"]
        for shape in slide.shapes:
            if shape.has_table:
                rows = []
                for i, row in enumerate(shape.table.rows):
                    tag = "td" if i else "th"
                    cells = "".join(f"<{tag}>{escape(c.text)}</{tag}>" for c in row.cells)
                    rows.append(f"<tr>{cells}</tr>")
                lines.extend(["", _markdown("<table>" + "".join(rows) + "</table>").strip()])
            elif shape.shape_type == MSO_SHAPE_TYPE.PICTURE or (
                shape.is_placeholder and hasattr(shape, "image")
            ):
                description = shape.element.find(".//{*}cNvPr")
                alt = description.get("descr") if description is not None else None
                name = re.sub(r"\W", "", shape.name)
                lines.extend(["", f"![{alt or shape.name}]({name}.jpg)"])
            elif shape.has_text_frame:
                lines.append("# " + shape.text.lstrip() if shape == slide.shapes.title else shape.text)
        body = "\n".join(lines).strip()
        if slide.has_notes_slide:
            notes = slide.notes_slide.notes_text_frame
            body += "\n\n### Notes:\n" + (notes.text if notes else "")
        slides.append(body.strip())
    return "\n\n".join(slides)


def _audio_metadata(path: Path) -> list[str]:
    executable = shutil.which("exiftool")
    if not executable:
        return []
    fields = (
        "Title", "Artist", "Author", "Band", "Album", "Genre", "Track",
        "DateTimeOriginal", "CreateDate", "Duration",
    )
    try:
        result = subprocess.run(
            [executable, "-json", str(path.absolute())], check=True,
            capture_output=True, text=True, timeout=15,
        )
        metadata = json.loads(result.stdout)[0]
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return []
    return [f"{key}: {metadata[key]}" for key in fields if key in metadata]


def _audio(path: Path) -> str:
    import speech_recognition as sr

    metadata = "\n".join(_audio_metadata(path))
    source = str(path)
    if path.suffix.lower() != ".wav":
        if not (shutil.which("ffmpeg") or shutil.which("avconv")):
            return metadata + "\n\n### Audio Transcript:\nTranscription unavailable - ffmpeg/avconv not installed."
        from pydub import AudioSegment

        sound = AudioSegment.from_file(source, format=path.suffix[1:].lower())
        source = sound.export(BytesIO(), format="wav")
    try:
        recognizer = sr.Recognizer()
        with sr.AudioFile(source) as audio:
            recording = recognizer.record(audio)
        transcript = recognizer.recognize_google(recording).strip() or "[No speech detected]"
    except (OSError, ValueError, EOFError, AssertionError, sr.RequestError, sr.UnknownValueError):
        # AudioFile asserts that the input is mono or stereo. Keep metadata on failure.
        transcript = "Error. Could not transcribe this audio."
    return f"{metadata}\n\n### Audio Transcript:\n{transcript}".strip()
