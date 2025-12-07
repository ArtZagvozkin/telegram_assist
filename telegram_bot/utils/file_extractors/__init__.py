from __future__ import annotations

from typing import Dict, Any, List, Optional

from config import logger
from .base import extract_text_from_file

from . import docx
from . import pptx
from . import xlsx
from . import pdf


def enrich_message_with_file_text(user_message: Dict[str, Any]) -> Dict[str, Any]:
    """
    Пробегается по user_message['files'], вытаскивает текст из поддерживаемых
    офисных форматов и PDF, добавляет его в content и убирает такие файлы
    из списка files, чтобы не слать их в LLM как bytes.
    """
    files: List[Dict[str, Any]] = user_message.get("files") or []
    if not files:
        return user_message

    text_blocks: List[str] = []
    remaining_files: List[Dict[str, Any]] = []

    for f in files:
        data = f.get("data")
        if not isinstance(data, (bytes, bytearray)):
            remaining_files.append(f)
            continue

        mime_type = f.get("mime_type")
        name = f.get("name")

        text, handled = extract_text_from_file(data, mime_type, name)
        if handled:
            if text:
                pretty_name = name or "безымянный файл"
                text_blocks.append(f"---\nСодержимое файла *{pretty_name}*:\n\n{text}")
        else:
            remaining_files.append(f)

    if text_blocks:
        base_content = user_message.get("content") or ""
        files_text = "\n\n".join(text_blocks)
        if base_content:
            user_message["content"] = base_content + "\n\n\n" + files_text
        else:
            user_message["content"] = files_text

        if remaining_files:
            user_message["files"] = remaining_files
        else:
            user_message.pop("files", None)

    return user_message
