"""控制台品牌与商标设置：默认商标补齐、新增品牌、替换商标及校验。"""

import base64
import io
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from pipeline import brands
from pipeline.config import WatermarkConfig
from pipeline.console_server import ConsoleServer


def _png_bytes(color=(30, 60, 90), size=(100, 50)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "PNG")
    return buf.getvalue()


def _encoded(raw: bytes) -> str:
    return "data:image/png;base64," + base64.b64encode(raw).decode("ascii")


def _server(tmp_path, *, running=False):
    server = ConsoleServer.__new__(ConsoleServer)
    server.cfg = SimpleNamespace(
        staging_root=tmp_path / "staging",
        console=SimpleNamespace(host="0.0.0.0", token=""),
        review=SimpleNamespace(base_url="", tunnel_enabled=False),
        feishu=SimpleNamespace(chat_id="", lark_cli="lark-cli"),
        doubao=SimpleNamespace(cli="doubao.cmd"),
        service=SimpleNamespace(auto_enabled=False, run_window=[], scan_seconds=5),
        watermark=WatermarkConfig(),
    )

    class FakeService:
        def __init__(self):
            self.running = running
            self.exiting = False
            self.restart_calls = 0

        def status(self):
            return {"running": self.running, "exiting": self.exiting}

        def restart(self):
            self.restart_calls += 1

    server.service = FakeService()
    server.config_path = tmp_path / "config.yaml"
    return server


def test_settings_exposes_default_brands_and_logo_urls(tmp_path):
    server = _server(tmp_path)

    data = server.settings()["brands"]
    ids = [item["id"] for item in data["items"]]
    assert ids == [b.id for b in brands.load_library(brands.DEFAULT_DIR)]
    assert len(ids) == 9
    assert all(item["has_image"] for item in data["items"])
    assert all("/api/brands/image?id=" in item["image_url"] for item in data["items"])
    assert data["dir"] == str((tmp_path / "brands").resolve())
    assert (tmp_path / "brands" / "brands.json").is_file()


def test_brand_image_serves_current_logo_and_rejects_unknown(tmp_path):
    server = _server(tmp_path)
    server.settings()

    image = server.brand_image("prada")
    assert image is not None
    body, ctype = image
    assert ctype == "image/png" and body[:8] == b"\x89PNG\r\n\x1a\n"
    assert server.brand_image("not-there") is None
    assert server.brand_image("../brands.json") is None


def test_add_brand_without_logo_and_with_uploaded_logo(tmp_path):
    server = _server(tmp_path)

    out = server.save_brand({"action": "add", "name": "NewBrand"})
    assert out["ok"] is True
    item = next(i for i in out["brands"]["items"] if i["name"] == "NewBrand")
    assert item["has_image"] is False and item["image_url"] == ""
    assert "未上传" in out["message"]

    out = server.save_brand({"action": "add", "name": "LogoBrand",
                             "data": _encoded(_png_bytes())})
    item = next(i for i in out["brands"]["items"] if i["name"] == "LogoBrand")
    assert item["has_image"] is True and "/api/brands/image?id=" in item["image_url"]
    image = server.brand_image(item["id"])
    assert image is not None and image[0][:8] == b"\x89PNG\r\n\x1a\n"


def test_replace_brand_logo_updates_preview_url(tmp_path):
    server = _server(tmp_path)
    before = server.settings()["brands"]["items"]
    old = next(i for i in before if i["id"] == "prada")

    out = server.save_brand({"action": "replace", "id": "prada",
                             "data": _encoded(_png_bytes((220, 10, 10), (70, 40)))})
    assert out["ok"] is True and "已替换" in out["message"]
    new = next(i for i in out["brands"]["items"] if i["id"] == "prada")
    assert new["name"] == old["name"] == "PRADA"
    assert new["image_url"] != old["image_url"]
    image = server.brand_image("prada")
    assert image is not None
    with Image.open(io.BytesIO(image[0])) as img:
        assert img.size == (70, 40)


def test_save_brand_rejects_invalid_actions_names_and_images(tmp_path):
    server = _server(tmp_path)
    server.settings()
    before = (tmp_path / "brands" / "brands.json").read_text(encoding="utf-8")

    bad_bodies = [
        {"action": "add", "name": "   "},
        {"action": "add", "name": "PRADA"},
        {"action": "add", "name": "BadImage", "data": _encoded(b"not-image")},
        {"action": "add", "name": "BadBase64", "data": "!!!not-base64!!!"},
        {"action": "replace", "id": "missing", "data": _encoded(_png_bytes())},
        {"action": "replace", "id": "prada", "data": ""},
        {"action": "replace", "id": "prada"},
        {"action": "delete", "id": "prada"},
    ]
    for body in bad_bodies:
        with pytest.raises(ValueError):
            server.save_brand(body)

    assert (tmp_path / "brands" / "brands.json").read_text(encoding="utf-8") == before


def test_console_page_and_script_wire_brand_settings():
    root = Path(__file__).resolve().parents[1] / "pipeline"
    html = (root / "console_ui.html").read_text(encoding="utf-8")
    script = (root / "static" / "console.js").read_text(encoding="utf-8")
    assert 'id="card-brands"' in html
    assert 'id="brand-list"' in html
    assert "/api/settings/brands" in script
    assert "/api/brands/image" in (root / "console_server.py").read_text(encoding="utf-8")
