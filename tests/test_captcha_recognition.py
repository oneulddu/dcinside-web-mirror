import base64
import json
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

from app import create_app
from app.services import captcha_failures, captcha_recognizer, dc_write as service

ORIGIN = {"Origin": "http://localhost"}
FIXTURE = Path(__file__).resolve().parents[1] / "instance" / "captcha" / "captcha_sample.png"
KEY = "0123456789abcdef"
CAPTCHA_DIR = FIXTURE.parent


def _require_captcha():
    if not (CAPTCHA_DIR / "recognizer.py").is_file() or not (CAPTCHA_DIR / "captcha_model.npz").is_file():
        pytest.skip("captcha recognizer is not installed in instance/captcha")


class FakeManager:
    def __init__(self):
        self.calls = []
        self.result = {"ok": True, "data": {"result": True}}

    def request(self, op, deadline=None, **payload):
        self.calls.append((op, payload))
        return self.result


@pytest.fixture
def setup(tmp_path, monkeypatch):
    _require_captcha()
    monkeypatch.setenv("MIRROR_DC_LOGIN_ID", "test-slot-one")
    monkeypatch.setenv("MIRROR_DC_LOGIN_PASSWORD", "test-password")
    monkeypatch.delenv("MIRROR_DC_LOGIN_ID_2", raising=False)
    monkeypatch.delenv("MIRROR_DC_LOGIN_PASSWORD_2", raising=False)
    captcha_recognizer.clear_cache()
    app = create_app()
    path = tmp_path / "state" / "captcha_failures.json"
    app.config.update(TESTING=True, WRITE_KEY="key", SECRET_KEY="test-secret", VISITOR_CHECK=False,
                      CAPTCHA_STATE=str(path))
    manager = FakeManager()
    monkeypatch.setattr(service, "get_manager", lambda: manager)
    monkeypatch.setattr(service, "_unlock_failures", service.deque())
    monkeypatch.setattr(service, "_last_success", {})
    client = app.test_client()
    assert client.post("/write/unlock", data={"key": "key"}, headers=ORIGIN).status_code == 303
    png = FIXTURE.read_bytes()
    manager.result = {"ok": True, "data": {"content_type": "image/png",
                                           "base64": base64.b64encode(png).decode()}}
    return app, client, manager, path, png


def _with_app(setup, fn):
    app = setup[0]
    with app.app_context():
        return fn()


def captcha_query(kind="article", board="programming", key=KEY):
    return f"kind={kind}" + (f"&board={board}" if kind != "login" else "") + f"&key={key}"

def load_captcha(client, **kwargs):
    query = captcha_query(**kwargs)
    assert client.get("/write/captcha?" + query).status_code == 200
    return query


def test_recognize_endpoint_returns_text_and_confidence(setup):
    _, client, manager, _, _ = setup
    query = load_captcha(client)
    response = client.get("/write/captcha/recognize?" + query)
    assert response.status_code == 200
    data = response.json
    assert data["ok"] is True and data["text"] == "b3큐"
    assert data["kind"] == "article" and data["key"] == KEY
    assert data["auto"] is True and len(data["confidences"]) == 3
    assert min(data["confidences"]) == data["min_confidence"] >= 0.99
    assert response.headers["Cache-Control"] == "no-store"
    # 같은 키의 재요청은 디시를 다시 부르지 않고, 인식 결과는 그대로 돌려준다.
    assert client.get("/write/captcha/recognize?" + query).json["text"] == "b3큐"
    assert [op for op, _ in manager.calls] == ["captcha"]


def test_recognize_unknown_and_invalid_query(setup):
    _, client, manager, _, _ = setup
    assert client.get("/write/captcha/recognize?" + captcha_query()).status_code == 404
    for query in (captcha_query(kind="vote"),
                  "kind=article&board=../x&key=" + KEY,
                  "kind=article&board=programming&key=bad"):
        assert client.get("/write/captcha/recognize?" + query).status_code == 400
    assert manager.calls == []


def test_recognize_accepts_posted_image_bytes_and_json(setup):
    _, client, _, _, png = setup
    response = client.post("/write/captcha/recognize", data=png, headers=ORIGIN,
                           content_type="application/octet-stream")
    assert response.status_code == 200 and response.json["text"] == "b3큐"
    response = client.post("/write/captcha/recognize",
                           json={"image": base64.b64encode(png).decode()}, headers=ORIGIN)
    assert response.status_code == 200 and response.json["auto"] is True
    assert client.post("/write/captcha/recognize", data=b"not-an-image", headers=ORIGIN,
                       content_type="application/octet-stream").status_code == 400
    assert client.post("/write/captcha/recognize", json={"image": "!!!"}, headers=ORIGIN).status_code == 400


def test_low_confidence_does_not_auto_submit(setup, monkeypatch):
    _, client, _, _, _ = setup
    monkeypatch.setattr(captcha_recognizer, "recognize",
                        lambda data: {"text": "b3큐", "confidences": [0.5], "min_confidence": 0.5, "auto": False})
    query = load_captcha(client)
    data = client.get("/write/captcha/recognize?" + query).json
    assert data["text"] == "b3큐" and data["auto"] is False


def test_low_confidence_captcha_is_queued_before_submit(setup, monkeypatch):
    _, client, _, _, _ = setup
    monkeypatch.setattr(captcha_recognizer, "recognize",
                        lambda data: {"text": "b3큐", "confidences": [0.5], "min_confidence": 0.5, "auto": False})
    query = load_captcha(client)
    client.get("/write/captcha/recognize?" + query)
    pending = _with_app(setup, captcha_failures.pending)
    assert len(pending) == 1
    assert pending[0]["reason"] == "low" and pending[0]["predicted"] == "b3큐"
    assert pending[0]["corrected"] == "b3큐"
    page = client.get("/write/captcha/review", headers={"Sec-Fetch-Site": "none"})
    assert "확신도 낮음" in page.get_data(as_text=True)
    # 통과한 답으로 대기 항목이 라벨로 넘어간다.
    manager = setup[2]
    manager.result = {"ok": True, "data": {"result": True}}
    response = client.post("/write", json={"board": "programming", "subject": "제목", "body": "본문",
                                           "nickname": "ㅇㅇ", "password": "pw",
                                           "captcha_key": KEY, "captcha_code": "b3쿠"}, headers=ORIGIN)
    assert response.json["ok"] is True
    assert _with_app(setup, captcha_failures.pending) == []
    labels = _with_app(setup, captcha_failures.labels)
    assert len(labels) == 1 and labels[0]["label"] == "b3쿠" and labels[0]["reason"] == "low"


def test_rejected_item_survives_repeated_low_recognition_and_success(setup, monkeypatch):
    _, client, manager, _, _ = setup
    monkeypatch.setattr(captcha_recognizer, "recognize",
                        lambda data: {"text": "b3큐", "confidences": [0.5], "min_confidence": 0.5, "auto": False})
    query = load_captcha(client)
    client.get("/write/captcha/recognize?" + query)
    manager.result = {"ok": False, "error": {"name": "CaptchaRequiredError", "cause": ""}}
    body = {"board": "programming", "subject": "제목", "body": "본문",
            "nickname": "ㅇㅇ", "password": "pw", "captcha_key": KEY, "captcha_code": "b3쿠"}
    assert client.post("/write", json=body, headers=ORIGIN).json["code"] == "captcha_required"
    pending = _with_app(setup, captcha_failures.pending)
    assert sorted(item["reason"] for item in pending) == ["low", "rejected"]
    client.get("/write/captcha/recognize?" + query)
    pending = _with_app(setup, captcha_failures.pending)
    assert sorted(item["reason"] for item in pending) == ["low", "rejected"]
    manager.result = {"ok": True, "data": {"result": True, "no": 321}}
    assert client.post("/write", json={**body, "captcha_code": "b3큐"}, headers=ORIGIN).json["ok"] is True
    pending = _with_app(setup, captcha_failures.pending)
    assert len(pending) == 1 and pending[0]["reason"] == "rejected" and pending[0]["corrected"] == "b3쿠"


def test_high_confidence_captcha_is_not_queued(setup):
    _, client, _, _, _ = setup
    query = load_captcha(client)
    data = client.get("/write/captcha/recognize?" + query).json
    assert data["auto"] is True
    assert _with_app(setup, captcha_failures.pending) == []


def test_threshold_from_calibration():
    _require_captcha()
    assert captcha_recognizer.AUTO_THRESHOLD == 0.9992
    with pytest.raises(ValueError):
        captcha_recognizer.recognize(b"")


@pytest.mark.parametrize("op,path,body", [
    ("write", "/write", {"board": "programming", "subject": "제목", "body": "본문",
                         "nickname": "ㅇㅇ", "password": "pw"}),
    ("comment", "/read/comment", {"board": "programming", "pid": 123, "content": "댓글",
                                  "nickname": "ㅇㅇ", "password": "pw"}),
])
def test_rejected_answer_records_image_prediction_and_correction(setup, op, path, body):
    _, client, manager, state_path, png = setup
    query = load_captcha(client, kind="article" if op == "write" else "comment")
    assert client.get("/write/captcha/recognize?" + query).json["text"] == "b3큐"
    manager.result = {"ok": False, "error": {"name": "CaptchaRequiredError", "cause": "보안 코드가 맞지 않아요"}}
    response = client.post(path, json={**body, "captcha_key": KEY, "captcha_code": "b3쿠"}, headers=ORIGIN)
    assert response.status_code == 200 and response.json["code"] == "captcha_required"
    pending = _with_app(setup, captcha_failures.pending)
    assert len(pending) == 1
    entry = pending[0]
    assert entry["op"] == op and entry["board"] == "programming"
    assert entry["kind"] == ("article" if op == "write" else "comment")
    assert entry["predicted"] == "b3큐" and entry["corrected"] == "b3쿠"
    assert entry["key"] == KEY and entry["min_confidence"] >= 0.99
    assert stat.S_IMODE(state_path.stat().st_mode) == 0o600
    assert _with_app(setup, lambda: captcha_failures.image(entry["id"])) == (png, "image/png")
    # 같은 사진을 다시 보내 또 거절당하면 항목을 늘리지 않고 바꾼다.
    manager.result = {"ok": False, "error": {"name": "CaptchaRequiredError", "cause": ""}}
    response = client.post(path, json={**body, "captcha_key": KEY, "captcha_code": "b3큐"}, headers=ORIGIN)
    assert response.json["code"] == "captcha_required"
    updated = _with_app(setup, captcha_failures.pending)
    assert len(updated) == 1 and updated[0]["corrected"] == "b3큐"


def test_login_captcha_rejection_is_recorded(setup):
    _, client, manager, _, _ = setup
    query = load_captcha(client, kind="login", board="")
    assert client.get("/write/captcha/recognize?" + query).json["text"] == "b3큐"
    manager.result = {"ok": False, "error": {"name": "LoginNeeded", "reason": "captcha", "sent": False,
                                            "captcha_key": "f" * 16}}
    response = client.post("/write/account/login",
                           json={"captcha": {"key": KEY, "code": "wrong"}}, headers=ORIGIN)
    assert response.json["code"] == "login_needed" and response.json["reason"] == "captcha"
    pending = _with_app(setup, captcha_failures.pending)
    assert len(pending) == 1 and pending[0]["kind"] == "login" and pending[0]["board"] == ""
    assert pending[0]["predicted"] == "b3큐" and pending[0]["corrected"] == "wrong"


def test_state_limits_and_corruption_recovery(setup):
    app, _, _, state_path, png = setup
    with app.app_context():
        for n in range(captcha_failures.MAX_PENDING + 5):
            captcha_failures.record(kind="article", board="programming", op="write",
                                    key=f"{n:016x}", predicted="ab", corrected="cd",
                                    min_confidence=0.9, image=png, content_type="image/png")
        pending = captcha_failures.pending()
        assert len(pending) == captcha_failures.MAX_PENDING
        assert pending[0]["key"] == f"{5:016x}"
        assert captcha_failures.image(pending[-1]["id"])[0] == png
        for item in pending:
            assert captcha_failures.label(item["id"], "b3큐")
        assert captcha_failures.pending() == []
        labels = captcha_failures.labels()
        assert len(labels) == captcha_failures.MAX_PENDING and labels[0]["label"] == "b3큐"
        # 라벨도 개수 상한을 지킨다.
        for n in range(captcha_failures.MAX_LABELS):
            captcha_failures.record(kind="article", board="programming", op="write",
                                    key=f"{n:016x}", predicted="ab", corrected="cd",
                                    min_confidence=0.9, image=png, content_type="image/png")
            target = captcha_failures.pending()[-1]["id"]
            captcha_failures.label(target, "ab")
        assert len(captcha_failures.labels()) == captcha_failures.MAX_LABELS
    state_path.write_text("{broken", encoding="utf-8")
    with app.app_context():
        assert captcha_failures.pending() == []
        assert captcha_failures.labels() == []
        # 손상된 원본은 다음 변경 전에 옆 파일로 보존한다.
        captcha_failures.record(kind="article", board="programming", op="write",
                                key="a" * 16, predicted="ab", corrected="cd",
                                min_confidence=0.9, image=png, content_type="image/png")
        backup = state_path.with_name(state_path.name + ".corrupt")
        assert backup.read_bytes() == b"{broken"
        assert stat.S_IMODE(backup.stat().st_mode) == 0o600
        assert len(captcha_failures.pending()) == 1
        # 다음 손상은 앞의 백업을 덮지 않고 새 이름으로 남긴다.
        state_path.write_text("{twice", encoding="utf-8")
        captcha_failures.record(kind="article", board="programming", op="write",
                                key="b" * 16, predicted="ab", corrected="cd",
                                min_confidence=0.9, image=png, content_type="image/png")
        assert backup.read_bytes() == b"{broken"
        assert state_path.with_name(state_path.name + ".corrupt.1").read_bytes() == b"{twice"


def test_review_save_io_failure_is_not_reported_as_already_saved(setup, monkeypatch):
    _, client, _, _, _ = setup
    item_id = _with_app(setup, lambda: captcha_failures.record(
        kind="article", board="programming", op="write", key=KEY, predicted="b3큐",
        corrected="wrong", min_confidence=0.9, image=b"png", content_type="image/png"))
    monkeypatch.setattr(captcha_failures, "_mutate", lambda change: None)
    response = client.post("/write/captcha/review/save", json={"id": item_id, "value": "b4큐"},
                           headers=ORIGIN)
    assert response.status_code == 503 and response.json["code"] == "unavailable"
    assert "이미 저장" not in response.json["message"]
    page = client.post("/write/captcha/review/save", data={"id": item_id, "value": "b4큐"},
                       headers=ORIGIN)
    assert page.status_code == 303 and page.location.endswith("/write/captcha/review?saved=2")
    html = client.get("/write/captcha/review?saved=2").get_data(as_text=True)
    assert "저장하지 못했어요" in html and "이미 저장했거나" not in html


def test_review_routes_gate_and_save(setup):
    _, client, manager, _, png = setup
    query = load_captcha(client)
    client.get("/write/captcha/recognize?" + query)
    manager.result = {"ok": False, "error": {"name": "CaptchaRequiredError", "cause": ""}}
    client.post("/write", json={"board": "programming", "subject": "제목", "body": "본문",
                                "nickname": "ㅇㅇ", "password": "pw",
                                "captcha_key": KEY, "captcha_code": "wrong"}, headers=ORIGIN)
    calls = len(manager.calls)
    page = client.get("/write/captcha/review", headers={"Sec-Fetch-Site": "none"})
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    assert "글자 확인 검토" in html and "b3큐" in html and "확신도" in html
    assert "programming" in html and "글쓰기" in html
    assert len(manager.calls) == calls  # 검토 화면은 디시에 접속하지 않는다.
    assert client.get("/write/captcha/review", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    item = _with_app(setup, captcha_failures.pending)[0]
    image = client.get(f"/write/captcha/review/image/{item['id']}")
    assert image.status_code == 200 and image.data == png and image.content_type == "image/png"
    assert image.headers["Content-Security-Policy"] == "default-src 'none'; sandbox"
    assert client.get("/write/captcha/review/image/" + "0" * 16).status_code == 404
    saved = client.post("/write/captcha/review/save", data={"id": item["id"], "value": "b4큐"},
                        headers=ORIGIN)
    assert saved.status_code == 303 and "/write/captcha/review?saved=1" in saved.location
    assert _with_app(setup, captcha_failures.pending) == []
    labels = _with_app(setup, captcha_failures.labels)
    assert len(labels) == 1 and labels[0]["label"] == "b4큐"
    # 같은 항목을 다시 저장하면 없는 항목이다.
    again = client.post("/write/captcha/review/save", json={"id": item["id"], "value": "b4큐"},
                        headers=ORIGIN)
    assert again.status_code == 404 and again.json["code"] == "missing"
    for bad in ({"id": "bad", "value": "x"}, {"id": item["id"], "value": ""}):
        assert client.post("/write/captcha/review/save", json=bad, headers=ORIGIN).status_code == 400
    assert len(manager.calls) == calls


def test_review_and_recognize_gates(setup):
    app, client, manager, _, _ = setup
    fresh = app.test_client()
    assert fresh.get("/write/captcha/review").status_code == 403
    assert fresh.get("/write/captcha/recognize?kind=login&key=" + KEY).status_code == 403
    app.config["WRITE_KEY"] = ""
    assert fresh.get("/write/captcha/review").status_code == 404
    assert fresh.get("/write/captcha/recognize?kind=login&key=" + KEY).status_code == 404
    assert manager.calls == []


def test_captcha_attempt_counts_and_review_summary(setup):
    _, client, manager, state_path, _ = setup
    query = load_captcha(client)
    assert client.get("/write/captcha/recognize?" + query).json["text"] == "b3큐"
    body = {"board": "programming", "subject": "제목", "body": "본문",
            "nickname": "ㅇㅇ", "password": "pw", "captcha_key": KEY, "captcha_code": "b3쿠",
            "captcha_auto": True}
    manager.result = {"ok": False, "error": {"name": "CaptchaRequiredError", "cause": ""}}
    assert client.post("/write", json=body, headers=ORIGIN).json["code"] == "captcha_required"
    service._last_success.clear()
    manager.result = {"ok": True, "data": {"result": True, "no": 321}}
    assert client.post("/write", json={**body, "captcha_code": "b3큐", "captcha_auto": False},
                       headers=ORIGIN).json["ok"] is True
    stats = _with_app(setup, captcha_failures.summary)
    assert stats["total"]["requests"] == 2 and stats["total"]["passed"] == 1
    assert stats["total"]["failed"] == 1 and stats["total"]["pass_rate"] == 50.0
    assert stats["total"]["auto"] == 1 and stats["total"]["auto_passed"] == 0
    assert stats["total"]["manual"] == 1
    assert stats["today"]["requests"] == 2 and stats["today"]["passed"] == 1
    assert stats["pending"] == 1 and stats["labeled"] == 0
    item = _with_app(setup, captcha_failures.pending)[0]
    assert client.post("/write/captcha/review/save", data={"id": item["id"], "value": "b3큐"},
                       headers=ORIGIN).status_code == 303
    html = client.get("/write/captcha/review").get_data(as_text=True)
    assert "글자 확인 현황" in html and "전체 요청" in html and "통과율" in html
    assert "50.0%" in html and "자동 제출" in html and "직접 입력" in html
    assert "저장 라벨" in html and "최근 저장한 라벨" in html and "b3큐" in html
    assert stat.S_IMODE(state_path.stat().st_mode) == 0o600
    assert client.get("/write?board=programming").status_code == 200
    write_html = client.get("/write?board=programming").get_data(as_text=True)
    assert 'href="/write/captcha/review"' in write_html


@pytest.mark.parametrize("kind,extra", [(None, {}), ("minor", {"kind": "minor"}), ("mini", {"kind": "mini"})])
def test_pc_vote_captcha_attempts_are_counted(setup, kind, extra):
    _, client, manager, _, _ = setup
    manager.result = {"ok": False, "error": {"name": "CaptchaRequiredError", "cause": ""}}
    rejected = client.post("/read/vote", json={
        "board": "programming", "pid": 123, "captcha_key": KEY, "captcha_code": "wrong",
        "captcha_auto": True, **extra}, headers=ORIGIN)
    assert rejected.json["code"] == "captcha_required"
    stats = _with_app(setup, captcha_failures.summary)
    assert stats["total"]["requests"] == 1 and stats["total"]["failed"] == 1
    assert stats["total"]["auto"] == 1 and stats["total"]["auto_passed"] == 0
    service._last_success.clear()
    manager.result = {"ok": True, "data": {"result": True, "count": 4}}
    passed = client.post("/read/vote", json={
        "board": "programming", "pid": 123, "captcha_key": KEY, "captcha_code": "right",
        "captcha_auto": False, **extra}, headers=ORIGIN)
    assert passed.json == {"ok": True, "message": "추천했어요."}
    stats = _with_app(setup, captcha_failures.summary)
    assert stats["total"]["requests"] == 2 and stats["total"]["passed"] == 1
    assert stats["total"]["failed"] == 1 and stats["total"]["manual"] == 1
    assert stats["total"]["pass_rate"] == 50.0


def test_blocked_account_captcha_answer_is_not_counted(setup):
    _, client, manager, _, _ = setup
    manager.result = {"ok": False, "error": {"name": "LoginNeeded", "reason": "captcha", "sent": False,
                                            "captcha_key": "f" * 16}}
    response = client.post("/read/comment", json={
        "board": "programming", "pid": 123, "mode": "account", "account": "1",
        "content": "댓글", "captcha_key": KEY, "captcha_code": "wrong"}, headers=ORIGIN)
    assert response.json["code"] == "login_needed" and response.json["reason"] == "captcha"
    stats = _with_app(setup, captcha_failures.summary)
    assert stats["total"]["requests"] == 0 and stats["total"]["failed"] == 0


def test_login_captcha_counts_only_when_answer_sent(setup):
    _, client, manager, _, _ = setup
    manager.result = {"ok": False, "error": {"name": "LoginNeeded", "reason": "captcha", "sent": False,
                                            "captcha_key": "f" * 16}}
    assert client.post("/write/account/login", json={}, headers=ORIGIN).json["reason"] == "captcha"
    stats = _with_app(setup, captcha_failures.summary)
    assert stats["total"]["requests"] == 0 and stats["total"]["failed"] == 0
    manager.result = {"ok": False, "error": {"name": "LoginNeeded", "reason": "captcha", "sent": False,
                                            "captcha_key": "f" * 16}}
    response = client.post("/write/account/login",
                           json={"captcha": {"key": KEY, "code": "wrong"}, "captcha_auto": True},
                           headers=ORIGIN)
    assert response.json["reason"] == "captcha"
    stats = _with_app(setup, captcha_failures.summary)
    assert stats["total"]["requests"] == 1 and stats["total"]["failed"] == 1
    assert stats["total"]["auto"] == 1 and stats["total"]["auto_passed"] == 0
    manager.result = {"ok": True, "data": {"result": True, "logged_in": True, "name": "닉"}}
    assert client.post("/write/account/login",
                       json={"captcha": {"key": KEY, "code": "right"}}, headers=ORIGIN).json["ok"] is True
    stats = _with_app(setup, captcha_failures.summary)
    assert stats["total"]["passed"] == 1 and stats["total"]["manual"] == 1


def test_legacy_state_without_counts_and_day_limit(setup):
    app, client, _, state_path, png = setup
    item_id = "0123456789abcdef"
    legacy = {"pending": [], "labels": [{
        "id": item_id, "at": 1, "kind": "article", "board": "programming", "op": "write",
        "key": KEY, "predicted": "ab", "corrected": "cd", "min_confidence": 0.9,
        "image": base64.b64encode(png).decode(), "content_type": "image/png", "label": "ab"}]}
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps(legacy), encoding="utf-8")
    with app.app_context():
        stats = captcha_failures.summary()
        assert stats["total"]["requests"] == 0 and stats["labeled"] == 1
        assert captcha_failures.labels()[0]["label"] == "ab"
        for day in range(40):
            captcha_failures.record_attempt(passed=day % 2 == 0, failed=day % 2 == 1, at=day * 86400)
        state = json.loads(state_path.read_text(encoding="utf-8"))
        assert len(state["counts"]["days"]) == captcha_failures.MAX_DAYS
        assert state["counts"]["total"]["requests"] == 40
    html = client.get("/write/captcha/review").get_data(as_text=True)
    assert "40건" in html and "20건" in html


def test_state_corrupt_resets_counts_and_preserves_file(setup):
    app, _, _, state_path, _ = setup
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text("{broken", encoding="utf-8")
    with app.app_context():
        assert captcha_failures.summary()["total"]["requests"] == 0
        captcha_failures.record_attempt(passed=True)
        assert captcha_failures.summary()["total"]["passed"] == 1
    assert state_path.with_name(state_path.name + ".corrupt").read_bytes() == b"{broken"
    assert stat.S_IMODE(state_path.stat().st_mode) == 0o600


def test_inconsistent_counts_are_repaired(setup):
    app, _, _, state_path, _ = setup
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps({
        "pending": [], "labels": [], "counts": {
            "total": {"requests": 2, "passed": 1, "failed": 5, "auto": 5, "auto_passed": 3},
            "days": {captcha_failures._day_key(): {"requests": 1, "passed": 2, "failed": 0, "auto": 2, "auto_passed": 2}},
        }}), encoding="utf-8")
    with app.app_context():
        stats = captcha_failures.summary()
        assert stats["total"] == {"requests": 2, "passed": 1, "failed": 1, "auto": 2,
                                  "auto_passed": 1, "manual": 0, "pass_rate": 50.0}
        assert stats["today"]["requests"] == 1 and stats["today"]["passed"] == 1
        assert stats["today"]["auto"] == 1 and stats["today"]["auto_passed"] == 1
        captcha_failures.record_attempt(passed=True)
        saved = json.loads(state_path.read_text(encoding="utf-8"))
        saved = saved["counts"]["total"]
        assert saved["passed"] + saved["failed"] <= saved["requests"]
        assert saved["auto"] <= saved["requests"]
        assert saved["auto_passed"] <= saved["auto"] and saved["auto_passed"] <= saved["passed"]
    assert not state_path.with_name(state_path.name + ".corrupt").exists()


def test_browser_captcha_auto_submit_contract():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js required")
    subprocess.run([node, "--test", str(Path(__file__).parent / "javascript/captcha_auto_submit.test.cjs")],
                   check=True, timeout=30)
