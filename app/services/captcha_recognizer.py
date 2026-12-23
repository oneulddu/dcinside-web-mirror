"""DC 앱 글자 이미지(226x58)를 읽는 numpy CNN을 외부 파일에서 불러 쓴다.

모델과 인식 코드는 저장소 밖 instance/captcha(또는 MIRROR_CAPTCHA_DIR)에 둔다.
torch 없이 numpy와 Pillow만 쓴다. 글자는 32x32 정규화 텐서로 만든다.
"""
import importlib.util
import os
import threading
from pathlib import Path

AUTO_THRESHOLD = 0.9992
MAX_IMAGE_BYTES = 200 * 1024

_external = None
_external_lock = threading.Lock()


def external_dir():
    configured = os.getenv("MIRROR_CAPTCHA_DIR", "").strip()
    if configured:
        return Path(configured)
    return Path(__file__).resolve().parents[2] / "instance" / "captcha"


def _load():
    global _external
    if _external is None:
        with _external_lock:
            if _external is None:
                path = external_dir() / "recognizer.py"
                if not path.is_file():
                    raise RuntimeError("captcha recognizer is not installed")
                spec = importlib.util.spec_from_file_location("mirror_captcha_recognizer", path)
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                _external = module
    return _external


def installed():
    return (external_dir() / "recognizer.py").is_file()


def remember(kind, board, key, data, content_type):
    if not installed():
        return
    _load().remember(kind, board, key, data, content_type)


def lookup(kind, board, key):
    if not installed():
        return None
    return _load().lookup(kind, board, key)


def recognize(image_bytes):
    return _load().recognize(image_bytes)


def recognize_image(image_bytes):
    return _load().recognize_image(image_bytes)


def recognized(kind, board, key):
    if not installed():
        return None
    return _load().recognized(kind, board, key, recognize)


def clear_cache():
    if _external is not None:
        _external.clear_cache()
