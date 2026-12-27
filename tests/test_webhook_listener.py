"""The webhook listener names a file after ``task_id``: only a safe one gets in."""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

LISTENER = Path(__file__).resolve().parent.parent / "agent-template" / "scripts" / "webhook_listener.py"


def _response(status: int = 200, text: str = "") -> SimpleNamespace:
    return SimpleNamespace(status=status, text=text)


@pytest.fixture
def listener(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """The listener module. aiohttp is not a dependency here: responses are stand-ins."""
    web = SimpleNamespace(
        Response=_response,
        json_response=lambda data: _response(text=json.dumps(data)),
        Request=object,
        Application=object,
    )
    monkeypatch.setitem(sys.modules, "aiohttp", SimpleNamespace(web=web))
    token = tmp_path / "token"
    token.write_text("secret\n", encoding="utf-8")
    monkeypatch.setenv("WEBHOOK_BEARER_FILE", str(token))
    monkeypatch.delenv("WEBHOOK_HMAC_SECRET_FILE", raising=False)
    monkeypatch.setenv("INBOX_DIR", str(tmp_path / "inbox"))
    spec = importlib.util.spec_from_file_location("webhook_listener_under_test", LISTENER)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def _post(listener: ModuleType, payload: dict[str, Any]) -> SimpleNamespace:
    async def read() -> bytes:
        return json.dumps(payload).encode("utf-8")

    request = SimpleNamespace(
        headers={"Authorization": "Bearer secret"}, remote="127.0.0.1", read=read
    )
    return await listener.handle_webhook(request)


def _written(tmp_path: Path) -> list[Path]:
    return [p for p in tmp_path.rglob("*.json")]


@pytest.mark.parametrize(
    "task_id",
    ["nova::orion::0123456789abcdef", "t-1", "release_2.0", "a" * 128, None],
    ids=["generated", "short", "dots", "longest", "absent"],
)
async def test_usual_task_id_is_delivered(
    listener: ModuleType, tmp_path: Path, task_id: str | None
) -> None:
    response = await _post(listener, {"task_id": task_id, "from_agent": "nova"})

    assert response.status == 200
    (written,) = _written(tmp_path)
    assert written.parent == tmp_path / "inbox"
    assert written.name.endswith(f"_nova_{task_id or 'no-id'}.json")


@pytest.mark.parametrize(
    "task_id",
    ["/../../outside", "a/b", "..\\x", "a" * 129, "two words", "line\nbreak", "end\n",
     "nul\x00", "задача", {"a": 1}],
    ids=["traversal", "slash", "backslash", "too-long", "space", "newline",
         "trailing-newline", "nul", "cyrillic", "object"],
)
async def test_unsafe_task_id_is_refused_with_the_reason(
    listener: ModuleType, tmp_path: Path, task_id: object
) -> None:
    response = await _post(listener, {"task_id": task_id, "from_agent": "nova"})

    assert response.status == 400
    assert "task_id" in response.text and "A-Z a-z 0-9 _ . : -" in response.text
    assert _written(tmp_path) == []
