"""글자 인식으로 보낸 답이 거절된 사진과 예측을 모아 두는 상태 파일."""
import base64
import fcntl
import json
import os
import re
import secrets
import time
from pathlib import Path

from flask import current_app

from . import state_file

APP_KINDS = ("article", "comment", "recommend", "login")
OPS = ("write", "modify", "comment", "upvote", "downvote", "login")
MAX_PENDING = 100
MAX_LABELS = 300
MAX_TOTAL_IMAGE_BYTES = 4 * 1024 * 1024
MAX_IMAGE_BYTES = 200 * 1024
BASE64_MAX = ((MAX_IMAGE_BYTES + 2) // 3) * 4
MAX_TEXT = 10


def _path():
    configured = current_app.config.get("CAPTCHA_STATE") if current_app else None
    if configured:
        return Path(configured)
    return Path(current_app.instance_path) / "captcha_failures.json"


def _empty():
    return {"pending": [], "labels": []}


def state_path():
    return _path()


def _valid_entry(entry):
    if not isinstance(entry, dict):
        return False
    for field in ("id", "kind", "board", "op", "key", "predicted", "corrected", "content_type", "image"):
        if not isinstance(entry.get(field), str):
            return False
    if not isinstance(entry.get("at"), int) or isinstance(entry.get("at"), bool):
        return False
    if not isinstance(entry.get("min_confidence"), (int, float)) \
            or isinstance(entry.get("min_confidence"), bool):
        return False
    if not re.fullmatch(r"[0-9a-f]{16}", entry["id"]) or len(entry["image"]) > BASE64_MAX:
        return False
    if entry["kind"] not in APP_KINDS or entry["op"] not in OPS:
        return False
    if not re.fullmatch(r"[0-9a-f]{16}", entry["key"]):
        return False
    if not re.fullmatch(r"image/[a-zA-Z0-9.+-]+", entry["content_type"]):
        return False
    if len(entry["predicted"]) > MAX_TEXT or len(entry["corrected"]) > MAX_TEXT or len(entry["board"]) > 80:
        return False
    if "label" in entry and (not isinstance(entry["label"], str) or not 1 <= len(entry["label"]) <= MAX_TEXT):
        return False
    return True


def _load(path):
    if path.is_symlink():
        raise ValueError("symlink")
    try:
        with path.open(encoding="utf-8") as source:
            state = json.load(source)
    except FileNotFoundError:
        return _empty()
    if (not isinstance(state, dict) or set(state) != {"pending", "labels"}
            or not isinstance(state["pending"], list) or not isinstance(state["labels"], list)
            or not all(_valid_entry(item) for item in state["pending"] + state["labels"])):
        raise ValueError("invalid state")
    return state


def _image_bytes(entry):
    try:
        return base64.b64decode(entry.get("image", ""), validate=True)
    except (ValueError, TypeError):
        return b""


def _total_image_bytes(items):
    return sum(len(_image_bytes(item)) for item in items)


def _trim(state):
    state["pending"] = state["pending"][-MAX_PENDING:]
    state["labels"] = state["labels"][-MAX_LABELS:]
    while _total_image_bytes(state["pending"] + state["labels"]) > MAX_TOTAL_IMAGE_BYTES:
        if state["labels"]:
            state["labels"].pop(0)
        elif len(state["pending"]) > 1:
            state["pending"].pop(0)
        else:
            break


def _preserve_corrupt(path):
    """덮어쓰기 전에 읽지 못한 원본 파일을 옆에 보존한다."""
    try:
        data = path.read_bytes()
    except OSError:
        return None
    backup = path.with_name(path.name + ".corrupt")
    index = 1
    while backup.exists():
        backup = path.with_name(f"{path.name}.corrupt.{index}")
        index += 1
    try:
        fd = os.open(str(backup), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
    except OSError:
        return None
    return backup


def _mutate(change):
    path = _path()
    try:
        with state_file.lock_file(path, ".lock") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                state = _load(path)
            except (ValueError, RecursionError):
                if _preserve_corrupt(path) is None:
                    return None
                state = _empty()
            result = change(state)
            _trim(state)
            state_file.save(path, state)
            return result
    except OSError:
        return None


def record(*, kind, board, op, key, predicted, corrected, min_confidence, image, content_type):
    """거절된 답의 사진과 메타데이터를 저장하고 항목 id를 돌려준다."""
    if len(image) > MAX_IMAGE_BYTES:
        raise ValueError("image too large")
    encoded = base64.b64encode(image).decode("ascii")
    entry = {
        "id": secrets.token_hex(8),
        "at": time.time_ns() // 1_000_000,
        "kind": kind,
        "board": board,
        "op": op,
        "key": key,
        "predicted": predicted,
        "corrected": corrected,
        "min_confidence": round(float(min_confidence), 6),
        "image": encoded,
        "content_type": content_type,
    }

    def change(state):
        state["pending"] = [item for item in state["pending"]
                            if not (item["key"] == key and item["kind"] == kind and item["board"] == board)]
        state["pending"].append(entry)
        return entry["id"]

    return _mutate(change)


def pending():
    try:
        path = _path()
        with state_file.lock_file(path, ".lock") as lock:
            fcntl.flock(lock, fcntl.LOCK_SH)
            state = _load(path)
    except (OSError, ValueError, RecursionError):
        return []
    return [{k: v for k, v in item.items() if k != "image"} for item in state["pending"]]


def labels():
    try:
        path = _path()
        with state_file.lock_file(path, ".lock") as lock:
            fcntl.flock(lock, fcntl.LOCK_SH)
            state = _load(path)
    except (OSError, ValueError, RecursionError):
        return []
    return [{k: v for k, v in item.items() if k != "image"} for item in state["labels"]]


def label(item_id, value):
    """검토 화면에서 고친 정답을 라벨로 남긴다. 항목이 없으면 False."""
    if not isinstance(value, str) or not 1 <= len(value) <= MAX_TEXT:
        raise ValueError("invalid label")

    def change(state):
        for index, item in enumerate(state["pending"]):
            if item["id"] == item_id:
                saved = dict(item)
                saved["label"] = value
                saved["labeled_at"] = time.time_ns() // 1_000_000
                state["pending"].pop(index)
                state["labels"].append(saved)
                return True
        return False

    result = _mutate(change)
    if result is None:
        return None
    return bool(result)


def image(item_id):
    try:
        path = _path()
        with state_file.lock_file(path, ".lock") as lock:
            fcntl.flock(lock, fcntl.LOCK_SH)
            state = _load(path)
    except (OSError, ValueError, RecursionError):
        return None
    for item in state["pending"] + state["labels"]:
        if item["id"] == item_id:
            raw = _image_bytes(item)
            return (raw, item["content_type"]) if raw else None
    return None


def clear():
    """테스트·초기화용: 상태 파일과 잠금 파일을 지운다."""
    for suffix in ("", ".lock"):
        try:
            Path(str(_path()) + suffix).unlink(missing_ok=True)
        except OSError:
            pass