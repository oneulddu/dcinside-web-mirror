"""글자 인식으로 보낸 답이 거절된 사진과 예측을 모아 두는 상태 파일."""
import base64
import fcntl
import json
import os
import re
import secrets
import time
from datetime import datetime, timedelta, timezone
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
MAX_DAYS = 31
COUNT_KEYS = ("requests", "passed", "failed", "auto", "auto_passed")
_KST = timezone(timedelta(hours=9))


def _path():
    configured = current_app.config.get("CAPTCHA_STATE") if current_app else None
    if configured:
        return Path(configured)
    return Path(current_app.instance_path) / "captcha_failures.json"


def _empty_counts():
    return {"total": _zero_bucket(), "days": {}}


def _zero_bucket():
    return {key: 0 for key in COUNT_KEYS}


def _empty():
    return {"pending": [], "labels": [], "counts": _empty_counts()}


def _valid_bucket(bucket):
    return (isinstance(bucket, dict) and set(bucket) == set(COUNT_KEYS)
            and all(type(bucket[key]) is int and bucket[key] >= 0 for key in COUNT_KEYS))


def _sanitize_bucket(bucket):
    requests = bucket["requests"]
    passed = min(bucket["passed"], requests)
    failed = min(bucket["failed"], requests - passed)
    auto = min(bucket["auto"], requests)
    auto_passed = min(bucket["auto_passed"], auto, passed)
    bucket.update(requests=requests, passed=passed, failed=failed, auto=auto, auto_passed=auto_passed)
    return bucket


def _sanitize_counts(counts):
    _sanitize_bucket(counts["total"])
    days = counts["days"]
    for bucket in days.values():
        _sanitize_bucket(bucket)
    for day in sorted(days)[:-MAX_DAYS]:
        del days[day]
    return counts


def _valid_counts(counts):
    if not isinstance(counts, dict) or set(counts) != {"total", "days"}:
        return False
    if not _valid_bucket(counts["total"]) or not isinstance(counts["days"], dict):
        return False
    return all(re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", day) and _valid_bucket(bucket)
               for day, bucket in counts["days"].items())


def _day_key(timestamp=None):
    moment = datetime.fromtimestamp(time.time() if timestamp is None else timestamp, tz=_KST)
    return moment.strftime("%Y-%m-%d")


def _bump(bucket, *, passed, failed, auto):
    bucket["requests"] += 1
    if passed:
        bucket["passed"] += 1
    if failed:
        bucket["failed"] += 1
    if auto:
        bucket["auto"] += 1
        if passed:
            bucket["auto_passed"] += 1


def _public_bucket(bucket):
    result = dict(bucket)
    result["manual"] = result["requests"] - result["auto"]
    result["pass_rate"] = round(result["passed"] * 100 / result["requests"], 1) if result["requests"] else 0.0
    return result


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
    if "reason" in entry and entry["reason"] not in ("rejected", "low"):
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
    if (not isinstance(state, dict) or not {"pending", "labels"} <= set(state)
            or not set(state) <= {"pending", "labels", "counts"}
            or not isinstance(state["pending"], list) or not isinstance(state["labels"], list)
            or not all(_valid_entry(item) for item in state["pending"] + state["labels"])):
        raise ValueError("invalid state")
    if "counts" not in state:
        state["counts"] = _empty_counts()
    elif not _valid_counts(state["counts"]):
        raise ValueError("invalid state")
    else:
        _sanitize_counts(state["counts"])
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
    days = state["counts"]["days"]
    for day in sorted(days)[:-MAX_DAYS]:
        del days[day]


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


def record(*, kind, board, op, key, predicted, corrected, min_confidence, image, content_type, reason="rejected"):
    """검토할 사진과 메타데이터를 저장하고 항목 id를 돌려준다.

    reason은 "rejected"(보낸 답이 거절됨) 또는 "low"(확신도가 낮아 제출 전에 모음)다.
    """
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
        "reason": reason,
    }

    def change(state):
        state["pending"] = [item for item in state["pending"]
                            if not (item["key"] == key and item["kind"] == kind and item["board"] == board
                                    and item.get("reason") == reason)]
        state["pending"].append(entry)
        return entry["id"]

    return _mutate(change)


def resolve(*, kind, board, key, label):
    """통과한 답으로 확신도 낮음 대기 항목을 라벨로 옮긴다. 옮길 항목이 없으면 False.

    거절된 항목은 통과 뒤에도 사용자가 직접 확인하도록 대기에 남긴다.
    """
    if not isinstance(label, str) or not 1 <= len(label) <= MAX_TEXT:
        raise ValueError("invalid label")

    def change(state):
        for index, item in enumerate(state["pending"]):
            if (item["key"] == key and item["kind"] == kind and item["board"] == board
                    and item.get("reason") == "low"):
                saved = dict(item)
                saved["label"] = label
                saved["labeled_at"] = time.time_ns() // 1_000_000
                state["pending"].pop(index)
                state["labels"].append(saved)
                return True
        return False

    result = _mutate(change)
    if result is None:
        return None
    return bool(result)


def record_attempt(*, passed=False, failed=False, auto=False, at=None):
    """캡차 답 검증 시도 하나를 합계와 날짜별로 센다."""
    day = _day_key(at)

    def change(state):
        _bump(state["counts"]["total"], passed=passed, failed=failed, auto=auto)
        bucket = state["counts"]["days"].setdefault(day, _zero_bucket())
        _bump(bucket, passed=passed, failed=failed, auto=auto)
        return True

    return _mutate(change)


def summary():
    try:
        path = _path()
        with state_file.lock_file(path, ".lock") as lock:
            fcntl.flock(lock, fcntl.LOCK_SH)
            state = _load(path)
    except (OSError, ValueError, RecursionError):
        state = _empty()
    counts = state["counts"]
    return {
        "total": _public_bucket(counts["total"]),
        "today": _public_bucket(counts["days"].get(_day_key(), _zero_bucket())),
        "pending": len(state["pending"]),
        "labeled": len(state["labels"]),
    }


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