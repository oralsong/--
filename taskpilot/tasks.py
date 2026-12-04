from __future__ import annotations

import io
import zipfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Iterator
from xml.etree import ElementTree

from PIL import Image
from pypdf import PdfReader

from .config import TaskStateStore


SUPPORTED_EXTENSIONS = {".txt", ".md", ".docx", ".pdf"}
MAX_EXTRACTED_CHARS = 60_000
MAX_DOCUMENT_IMAGES = 4
MAX_ATTACHMENT_FILES = 200
MAX_ATTACHMENT_TEXT_CHARS = 24_000
MAX_ATTACHMENT_FILE_CHARS = 8_000
MAX_ATTACHMENT_IMAGES = 4
IGNORED_ATTACHMENT_DIRECTORIES = {
    "__pycache__",
    ".git",
    ".svn",
    ".hg",
    ".idea",
    ".venv",
    ".venv-app",
    "node_modules",
}
TEXT_ATTACHMENT_EXTENSIONS = {
    ".asm",
    ".astro",
    ".bat",
    ".c",
    ".cc",
    ".cfg",
    ".cmd",
    ".conf",
    ".cpp",
    ".cs",
    ".css",
    ".csv",
    ".dart",
    ".go",
    ".gradle",
    ".groovy",
    ".h",
    ".hpp",
    ".htm",
    ".html",
    ".ini",
    ".java",
    ".js",
    ".json",
    ".jsx",
    ".kt",
    ".kts",
    ".lua",
    ".md",
    ".mjs",
    ".php",
    ".properties",
    ".ps1",
    ".py",
    ".rb",
    ".rs",
    ".scala",
    ".sh",
    ".sql",
    ".sass",
    ".scss",
    ".swift",
    ".svelte",
    ".toml",
    ".ts",
    ".tsx",
    ".txt",
    ".vue",
    ".xml",
    ".yaml",
    ".yml",
}
IMAGE_ATTACHMENT_EXTENSIONS = {".bmp", ".gif", ".jpeg", ".jpg", ".png", ".webp"}
SOURCE_CODE_EXTENSIONS = {
    ".asm",
    ".c",
    ".cc",
    ".astro",
    ".cpp",
    ".cs",
    ".css",
    ".dart",
    ".go",
    ".h",
    ".hpp",
    ".htm",
    ".html",
    ".java",
    ".js",
    ".jsx",
    ".kt",
    ".kts",
    ".lua",
    ".mjs",
    ".php",
    ".py",
    ".rb",
    ".rs",
    ".sass",
    ".scala",
    ".scss",
    ".sh",
    ".swift",
    ".svelte",
    ".ts",
    ".tsx",
    ".vue",
}


@dataclass(frozen=True)
class TaskFile:
    path: Path
    name: str
    suffix: str
    size: int
    modified_ns: int
    modified_at: str
    status: str


@dataclass(frozen=True)
class AttachmentFile:
    relative_path: str
    size: int
    text: str = ""

    @property
    def content_included(self) -> bool:
        return bool(self.text)

    @property
    def suffix(self) -> str:
        return Path(self.relative_path).suffix.lower()


@dataclass
class TaskContent:
    task: TaskFile
    text: str
    images: list[bytes] = field(default_factory=list)
    attachments: list[AttachmentFile] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def preview(self) -> str:
        compact = "\n".join(
            line.rstrip() for line in self.text.replace("\r\n", "\n").splitlines()
        )
        compact = compact.strip()
        if not compact:
            compact = (
                "文档主要由图片组成，执行时会把页面图像一并交给模型分析。"
                if self.images
                else "没有提取到可读内容。"
            )
        if self.attachments:
            names = "\n".join(
                f"- {attachment.relative_path}" for attachment in self.attachments
            )
            compact += f"\n\n附件 {len(self.attachments)} 个：\n{names}"
        return compact

    def attachment_prompt(
        self,
        max_chars: int = 26_000,
        omit_source_contents: bool = False,
    ) -> str:
        if not self.attachments:
            return "No attachment files were found in the task folder."
        manifest: list[str] = []
        contents: list[str] = []
        remaining = max_chars
        for attachment in self.attachments:
            is_source = attachment.suffix in SOURCE_CODE_EXTENSIONS
            source_omitted = omit_source_contents and is_source
            if source_omitted:
                mode = "source content omitted; CURRENT SOURCE BUFFER is authoritative"
            else:
                mode = (
                    "text included"
                    if attachment.content_included
                    else "metadata only"
                )
            manifest.append(
                f"- {attachment.relative_path} ({attachment.size} bytes, {mode})"
            )
            if attachment.text and remaining > 0 and not source_omitted:
                text = attachment.text[:remaining]
                if attachment.suffix in SOURCE_CODE_EXTENSIONS:
                    text = "\n".join(
                        f"{line_number:04d} | {line}"
                        for line_number, line in enumerate(
                            text.splitlines(),
                            start=1,
                        )
                    )
                contents.append(
                    f"--- BEGIN ATTACHMENT: {attachment.relative_path} ---\n"
                    f"{text}\n"
                    f"--- END ATTACHMENT: {attachment.relative_path} ---"
                )
                remaining -= len(text)
        result = (
            "ATTACHMENT MANIFEST (paths are relative to the task folder)\n"
            + "\n".join(manifest)
        )
        if contents:
            result += "\n\nATTACHMENT TEXT CONTENTS\n" + "\n\n".join(contents)
        if remaining <= 0:
            result += "\n\nSome attachment contents were omitted because the context limit was reached."
        return result

    @property
    def source_attachments(self) -> list[AttachmentFile]:
        refreshable: list[AttachmentFile] = []
        folder = self.task.path.parent
        for attachment in self.attachments:
            if attachment.suffix not in SOURCE_CODE_EXTENSIONS:
                continue
            try:
                text = read_text_file(folder / attachment.relative_path)
            except OSError:
                text = attachment.text
            refreshable.append(
                AttachmentFile(
                    relative_path=attachment.relative_path,
                    size=attachment.size,
                    text=text,
                )
            )
        return refreshable


def read_text_file(path: Path) -> str:
    raw = path.read_bytes()
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw.decode("utf-8-sig")
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16")
    if b"\x00" in raw[:256]:
        try:
            return raw.decode("utf-16")
        except UnicodeError:
            pass
    for encoding in ("utf-8", "gb18030"):
        try:
            return raw.decode(encoding)
        except UnicodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _resize_image(data: bytes, max_edge: int = 1500) -> bytes | None:
    try:
        with Image.open(io.BytesIO(data)) as image:
            image.load()
            if image.mode not in {"RGB", "L"}:
                image = image.convert("RGB")
            image.thumbnail((max_edge, max_edge), Image.Resampling.LANCZOS)
            output = io.BytesIO()
            image.convert("RGB").save(output, format="JPEG", quality=82, optimize=True)
            return output.getvalue()
    except Exception:
        return None


def _read_docx(path: Path, include_images: bool) -> tuple[str, list[bytes], list[str]]:
    images: list[bytes] = []
    warnings: list[str] = []
    with zipfile.ZipFile(path) as archive:
        try:
            document_xml = archive.read("word/document.xml")
        except KeyError as exc:
            raise ValueError("这个 Word 文件缺少正文数据，可能已经损坏。") from exc
        namespace = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
        root = ElementTree.fromstring(document_xml)
        lines: list[str] = []
        for paragraph in root.findall(".//w:p", namespace):
            chunks: list[str] = []
            for node in paragraph.iter():
                tag = node.tag.rsplit("}", 1)[-1]
                if tag == "t" and node.text:
                    chunks.append(node.text)
                elif tag == "tab":
                    chunks.append("\t")
                elif tag in {"br", "cr"}:
                    chunks.append("\n")
            line = "".join(chunks).strip()
            if line:
                lines.append(line)

        if include_images:
            media_names = sorted(
                name
                for name in archive.namelist()
                if name.startswith("word/media/") and not name.endswith("/")
            )
            for name in media_names[:MAX_DOCUMENT_IMAGES]:
                resized = _resize_image(archive.read(name))
                if resized:
                    images.append(resized)
            if len(media_names) > MAX_DOCUMENT_IMAGES:
                warnings.append(
                    f"文档图片较多，只附带了前 {MAX_DOCUMENT_IMAGES} 张。"
                )
    return "\n".join(lines), images, warnings


def _pdf_page_images(page: object) -> list[bytes]:
    results: list[tuple[int, bytes]] = []
    try:
        for image in page.images:
            try:
                resized = _resize_image(image.data)
                if resized:
                    results.append((len(resized), resized))
            except Exception:
                continue
    except Exception:
        return []
    results.sort(key=lambda item: item[0], reverse=True)
    return [data for _, data in results[:1]]


def _read_pdf(path: Path, include_images: bool) -> tuple[str, list[bytes], list[str]]:
    reader = PdfReader(str(path))
    warnings: list[str] = []
    if reader.is_encrypted:
        try:
            reader.decrypt("")
        except Exception as exc:
            raise ValueError("PDF 已加密，无法读取。") from exc

    parts: list[str] = []
    image_pages: list[list[bytes]] = []
    total_length = 0
    for page_number, page in enumerate(reader.pages, start=1):
        try:
            text = page.extract_text() or ""
        except Exception:
            text = ""
        if text.strip():
            parts.append(f"\n--- 第 {page_number} 页 ---\n{text.strip()}")
            total_length += len(text)
        if include_images and len(image_pages) < MAX_DOCUMENT_IMAGES:
            page_images = _pdf_page_images(page)
            if page_images:
                image_pages.append(page_images)
        if total_length >= MAX_EXTRACTED_CHARS:
            warnings.append("PDF 较长，只读取了前一部分正文。")
            break

    text = "\n".join(parts).strip()
    images: list[bytes] = []
    if include_images:
        if not text:
            for page_images in image_pages[:MAX_DOCUMENT_IMAGES]:
                images.extend(page_images)
            if not images:
                warnings.append("PDF 没有可提取的文字或页面图片，可能需要 OCR。")
        elif len(text) < 800:
            for page_images in image_pages[:2]:
                images.extend(page_images)
    return text[:MAX_EXTRACTED_CHARS], images, warnings


def _iter_task_folder_files(folder: Path) -> Iterator[Path]:
    if not folder.exists():
        return
    for path in folder.rglob("*"):
        try:
            relative = path.relative_to(folder)
        except ValueError:
            continue
        if any(part in IGNORED_ATTACHMENT_DIRECTORIES for part in relative.parts[:-1]):
            continue
        if path.name.startswith((".", "~$")) or not path.is_file():
            continue
        yield path


def _attachment_text(path: Path, max_chars: int) -> str:
    suffix = path.suffix.lower()
    try:
        if path.stat().st_size > 2_000_000:
            return ""
        if suffix in TEXT_ATTACHMENT_EXTENSIONS:
            return read_text_file(path)[:max_chars]
        if suffix == ".docx":
            return _read_docx(path, include_images=False)[0][:max_chars]
        if suffix == ".pdf":
            return _read_pdf(path, include_images=False)[0][:max_chars]
    except (OSError, ValueError, zipfile.BadZipFile):
        return ""
    return ""


def _collect_attachments(
    primary: Path,
    include_images: bool,
) -> tuple[list[AttachmentFile], list[bytes], list[str]]:
    folder = primary.parent
    primary_resolved = primary.resolve()
    attachments: list[AttachmentFile] = []
    images: list[bytes] = []
    warnings: list[str] = []
    text_budget = MAX_ATTACHMENT_TEXT_CHARS
    seen = 0
    candidates = sorted(
        _iter_task_folder_files(folder),
        key=lambda path: path.relative_to(folder).as_posix().casefold(),
    )
    for path in candidates:
        if path.resolve() == primary_resolved:
            continue
        if (
            path.parent == folder
            and path.suffix.lower() in SUPPORTED_EXTENSIONS | {".doc"}
        ):
            continue
        if seen >= MAX_ATTACHMENT_FILES:
            warnings.append(
                f"附件较多，只列出了前 {MAX_ATTACHMENT_FILES} 个文件。"
            )
            break
        try:
            stat = path.stat()
        except OSError:
            continue
        relative_path = path.relative_to(folder).as_posix()
        text = ""
        if text_budget > 0:
            text = _attachment_text(
                path,
                min(MAX_ATTACHMENT_FILE_CHARS, text_budget),
            )
            text_budget -= len(text)
        if (
            include_images
            and len(images) < MAX_ATTACHMENT_IMAGES
            and path.suffix.lower() in IMAGE_ATTACHMENT_EXTENSIONS
        ):
            try:
                resized = _resize_image(path.read_bytes())
                if resized:
                    images.append(resized)
            except OSError:
                pass
        attachments.append(
            AttachmentFile(
                relative_path=relative_path,
                size=stat.st_size,
                text=text,
            )
        )
        seen += 1
    return attachments, images, warnings


def read_task(path: Path, include_images: bool = True) -> TaskContent:
    stat = path.stat()
    task = TaskFile(
        path=path,
        name=path.name,
        suffix=path.suffix.lower(),
        size=stat.st_size,
        modified_ns=stat.st_mtime_ns,
        modified_at=datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M"),
        status="pending",
    )
    suffix = path.suffix.lower()
    warnings: list[str] = []
    images: list[bytes] = []
    if suffix in {".txt", ".md"}:
        text = read_text_file(path)
    elif suffix == ".docx":
        text, images, warnings = _read_docx(path, include_images)
    elif suffix == ".pdf":
        text, images, warnings = _read_pdf(path, include_images)
    elif suffix == ".doc":
        raise ValueError("旧版 .doc 暂不支持，请在 Word 中另存为 .docx。")
    else:
        raise ValueError(f"不支持的任务格式：{suffix or '未知'}")
    text = text.strip()
    attachments, attachment_images, attachment_warnings = _collect_attachments(
        path,
        include_images,
    )
    images.extend(attachment_images)
    warnings.extend(attachment_warnings)
    if not text and not images:
        warnings.append("没有从任务文件中读取到内容。")
    return TaskContent(
        task=task,
        text=text,
        images=images,
        attachments=attachments,
        warnings=warnings,
    )


def scan_tasks(folder: Path, states: TaskStateStore) -> list[TaskFile]:
    if not folder.exists():
        return []
    tasks: list[TaskFile] = []
    for path in folder.iterdir():
        if not path.is_file() or path.name.startswith("~$"):
            continue
        if path.suffix.lower() not in SUPPORTED_EXTENSIONS | {".doc"}:
            continue
        try:
            stat = path.stat()
        except OSError:
            continue
        tasks.append(
            TaskFile(
                path=path,
                name=path.stem,
                suffix=path.suffix.lower().lstrip(".").upper(),
                size=stat.st_size,
                modified_ns=stat.st_mtime_ns,
                modified_at=datetime.fromtimestamp(stat.st_mtime).strftime(
                    "%m-%d %H:%M"
                ),
                status=states.status_for(path, stat.st_mtime_ns),
            )
        )
    status_order = {"pending": 0, "failed": 1, "done": 2}
    tasks.sort(
        key=lambda item: (status_order.get(item.status, 3), -item.modified_ns)
    )
    return tasks


def task_folder_signature(folder: Path) -> tuple[tuple[str, int, int], ...]:
    if not folder.exists():
        return ()
    entries: list[tuple[str, int, int]] = []
    for path in _iter_task_folder_files(folder):
        try:
            stat = path.stat()
        except OSError:
            continue
        entries.append(
            (
                path.relative_to(folder).as_posix().casefold(),
                stat.st_size,
                stat.st_mtime_ns,
            )
        )
    return tuple(sorted(entries))
