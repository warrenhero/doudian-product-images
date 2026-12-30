"""成品总览大图查看：点击成品图弹层支持左右翻页查看本款其他成品。"""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "pipeline"


def _read(name: str) -> str:
    return (ROOT / name).read_text(encoding="utf-8")


def test_gallery_lightbox_markup_has_prev_next_controls():
    html = _read("console_ui.html")
    for marker in ("id=\"gallery-lightbox\"", "id=\"gallery-lightbox-img\"",
                   "id=\"gallery-lightbox-cap\"", "id=\"gallery-lightbox-close\"",
                   "id=\"gallery-lightbox-prev\"", "id=\"gallery-lightbox-next\"",
                   "上一张（←）", "下一张（→）"):
        assert marker in html, marker


def test_gallery_js_groups_product_images_and_supports_prev_next():
    js = _read("static/console.js")
    for marker in ("const galleryPhotos = new Map();",
                   "data-gallery-product=\"${productIndex}\"",
                   "data-gallery-shot=\"${shotIndex}\"",
                   "galleryPhotos.set(productIndex, shots);",
                   "openGalleryLightbox(shots, Number(link.dataset.galleryShot))",
                   "function showGalleryShot(index)",
                   "galleryLightbox.index + delta",
                   "gallery-lightbox-prev", "gallery-lightbox-next",
                   "event.key === \"ArrowLeft\"", "event.key === \"ArrowRight\"",
                   "event.key === \"Escape\""):
        assert marker in js, marker
    # 同一款内跨分组按截图顺序汇总；只切换本款列表，不跳到其他款
    assert "p.groups.filter((g) => g.images.length).map((g, index)" in js
    assert "event.preventDefault();" in js


def test_gallery_lightbox_css_and_mobile_controls():
    css = _read("static/console.css")
    for marker in (".gallery-lightbox {", ".gallery-lightbox.open { display: flex;",
                   ".gallery-lightbox .lightbox-nav.prev { left: 18px; }",
                   ".gallery-lightbox .lightbox-nav.next { right: 18px; }",
                   ".gallery-lightbox .lightbox-nav[hidden] { display: none; }"):
        assert marker in css, marker
