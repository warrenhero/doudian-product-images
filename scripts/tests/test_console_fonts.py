"""水印/尺码图字体设置：自定义字体上传、字体列表、尺码图规则覆盖与配置持久化。"""

import base64
from pathlib import Path
from types import SimpleNamespace

from pipeline import layout, size_chart
from pipeline.config import FontsConfig, WatermarkConfig, _fonts_config, load_config
from pipeline.console_server import ConsoleServer


def _small_font() -> Path:
    fonts = [layout.resolve_font(name) for name, _label in layout._COMMON_FONTS]
    fonts = [path for path in fonts if path is not None]
    assert fonts, "当前系统应有可用字体"
    return min(fonts, key=lambda path: path.stat().st_size)


def _server(tmp_path, *, running=False, size_chart_font=""):
    server = ConsoleServer.__new__(ConsoleServer)
    server.cfg = SimpleNamespace(
        staging_root=tmp_path / "staging",
        console=SimpleNamespace(host="0.0.0.0", token=""),
        review=SimpleNamespace(base_url="", tunnel_enabled=False),
        feishu=SimpleNamespace(chat_id="", lark_cli="lark-cli"),
        doubao=SimpleNamespace(cli="doubao.cmd"),
        service=SimpleNamespace(auto_enabled=False, run_window=[], scan_seconds=5),
        watermark=WatermarkConfig(),
        fonts=FontsConfig(size_chart=size_chart_font),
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
    saved: dict = {}

    def save_config(mutate):
        data: dict = {}
        mutate(data)
        saved.update(data)
        if "fonts" in data:
            server.cfg.fonts = FontsConfig(**data["fonts"])
        if "watermark" in data:
            server.cfg.watermark = WatermarkConfig(**data["watermark"])
        return tmp_path / "config.yaml.bak"

    server._save_config = save_config
    return server, saved


def test_fonts_config_reads_and_trims_size_chart(tmp_path):
    assert _fonts_config({}).size_chart == ""
    assert _fonts_config({"fonts": {"size_chart": "  C:/fonts/a.ttf  "}}).size_chart == "C:/fonts/a.ttf"

    path = tmp_path / "config.yaml"
    # 复用模板，确保 load_config 其它必需段齐全
    template = (Path(__file__).resolve().parents[2] / "assets" / "config.yaml").read_text(encoding="utf-8")
    path.write_text(template.replace('size_chart: ""', 'size_chart: "C:/fonts/a.ttf"'),
                    encoding="utf-8")
    assert load_config(path).fonts.size_chart == "C:/fonts/a.ttf"


def test_save_custom_font_lists_in_settings_and_watermark(tmp_path):
    server, _saved = _server(tmp_path)
    source = _small_font()
    encoded = base64.b64encode(source.read_bytes()).decode("ascii")

    out = server.save_font({"name": "我的字体.TTF",
                            "data": f"data:font/ttf;base64,{encoded}"})

    assert out["ok"] is True
    item = out["font"]
    assert item["label"] == "我的字体.ttf"
    font_path = Path(item["value"])
    assert font_path.parent == (tmp_path / "fonts").resolve()
    assert font_path.is_file()
    data = server.settings()
    assert any(entry["value"] == item["value"] for entry in data["watermark_fonts"])
    assert [entry["label"] for entry in data["fonts"]["custom"]] == ["我的字体.ttf"]

    wm = server.save_watermark({"text": "ACME", "font": item["value"], "size": 68,
                                "color": "#FFFFFF", "position_y": 0.5})
    assert wm["ok"] is True
    assert wm["watermark"]["font"] == item["value"]

    # 重复上传同一字体不重复堆积
    again = server.save_font({"name": "我的字体.TTF", "data": encoded})
    assert again["font"]["value"] == item["value"]


def test_save_custom_font_rejects_invalid_uploads(tmp_path):
    server, _saved = _server(tmp_path)

    for body in (
        {"name": "x.exe", "data": base64.b64encode(b"MZ").decode("ascii")},
        {"name": "x.ttf", "data": "not-base64!!!"},
        {"name": "x.ttf", "data": base64.b64encode(b"not a font").decode("ascii")},
        {"name": "x.ttf", "data": ""},
    ):
        try:
            server.save_font(body)
        except ValueError:
            continue
        raise AssertionError(f"应拒绝非法字体上传：{body}")
    assert not (tmp_path / "fonts").exists() or not list((tmp_path / "fonts").iterdir())


def test_save_size_font_writes_config_and_restarts_running_service(tmp_path):
    server, saved = _server(tmp_path, running=True)
    font_path = str(_small_font())

    out = server.save_size_font({"font": font_path})

    assert saved["fonts"]["size_chart"] == font_path
    assert out["ok"] and out["changed"] and out["restarting"]
    assert out["size_chart"] == font_path
    assert server.service.restart_calls == 1


def test_save_size_font_allows_reset_and_unchanged_and_rejects_missing(tmp_path):
    server, saved = _server(tmp_path, size_chart_font=str(_small_font()))

    same = server.save_size_font({"font": str(_small_font())})
    assert same["changed"] is False and saved == {}

    reset = server.save_size_font({"font": ""})
    assert reset["changed"] is True and saved["fonts"]["size_chart"] == ""
    assert reset["restarting"] is False

    try:
        server.save_size_font({"font": "C:/no/such/font.ttf"})
    except ValueError:
        pass
    else:
        raise AssertionError("不存在的字体应被拒绝")


def test_size_chart_with_font_overrides_all_roles(tmp_path):
    rule = {"fonts": {"chinese": ["a.ttf"], "chinese_bold": ["b.ttf"],
                      "latin": ["c.ttf"], "latin_bold": ["d.ttf"]}}
    font = _small_font()

    updated = size_chart.with_font(rule, font)

    assert updated is not rule
    assert updated["fonts"] == {role: [str(font)] for role in size_chart.FONT_ROLES}
    assert rule["fonts"]["latin"] == ["c.ttf"]
    assert size_chart.with_font(rule, None) is rule
    assert size_chart.with_font(rule, tmp_path / "missing.ttf") is rule


def test_console_ui_exposes_font_settings_and_apis():
    base = Path(__file__).resolve().parents[1] / "pipeline"
    html = (base / "console_ui.html").read_text(encoding="utf-8")
    js = (base / "static" / "console.js").read_text(encoding="utf-8")

    assert "<h2>水印与字体</h2>" in html
    assert 'id="card-watermark"' not in html
    for marker in ("wm-font-upload", "size-font", "size-font-upload", "size-font-save"):
        assert marker in html and marker in js
    assert "/api/settings/fonts" in js
    assert "/api/settings/size-font" in js


def test_deps_size_fn_applies_configured_size_chart_font(tmp_path, monkeypatch):
    """保存的尺码图字体要真正传给渲染规则，而不是只写 config。"""
    from pipeline import deps as deps_mod
    from pipeline.config import IntakeConfig
    from pipeline.doubao import DailyLimit
    from pipeline.orchestrator import build_deps
    from pipeline.select import Selection
    from pipeline.size_chart import SizeRow, SizeTable

    font = _small_font()
    cfg = SimpleNamespace(
        staging_root=tmp_path / "staging",
        input_dir="01_原始资料",
        fonts=FontsConfig(size_chart=str(font)),
        doubao=SimpleNamespace(cli="doubao.cmd", timeout_seconds=60,
                               daily_task_limit=100, model=None, effort=None,
                               permission_mode=None),
        feishu=SimpleNamespace(chat_id="", lark_cli="lark"),
        intake=IntakeConfig(table_ext=(".xlsx",), thumb_edge=128, thumb_quality=80),
    )
    limit = DailyLimit(tmp_path / "daily.json", limit=100,
                       day_fn=lambda now: "20261219")
    deps = build_deps(cfg, limit=limit)
    product = tmp_path / "watch" / "p1"
    source = product / "01_原始资料"
    source.mkdir(parents=True)
    (source / "size.jpg").write_bytes(b"x")
    selection = Selection("main.jpg", [], purposes={"size.jpg": "model_size"})
    monkeypatch.setattr(
        size_chart, "recognize",
        lambda *args, **kwargs: SizeTable(sizes=["S"], rows=[
            SizeRow(key="胸围", label="胸围", values=[90])], confidence=1.0),
    )
    seen: dict = {}

    def fake_render(table, rule, out_dir):
        seen["fonts"] = rule["fonts"]
        out = Path(out_dir) / "尺码图.jpg"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"x")
        return [out]

    monkeypatch.setattr(size_chart, "render", fake_render)

    outputs = deps.size_fn(product, selection, tmp_path / "out")

    assert [path.name for path in outputs] == ["尺码图.jpg"]
    assert seen["fonts"] == {role: [str(font)] for role in size_chart.FONT_ROLES}
