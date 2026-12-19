"""控制台更新提醒条的前端行为回归：升级完成后旧提醒必须消失并刷新页面。"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

JS = Path(__file__).resolve().parents[1] / "pipeline" / "static" / "console.js"
NODE = shutil.which("node")

HARNESS = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const source = fs.readFileSync(process.argv[2], "utf8");
const start = source.indexOf("const UPDATE_WORKING_PHASES");
const end = source.indexOf("/* ---------------- 交互 ---------------- */");
assert(start >= 0 && end > start, "update section not found");
const section = source.slice(start, end);

const elements = new Map();
function el(id) {
  if (!elements.has(id)) {
    elements.set(id, {
      id, hidden: false, textContent: "", className: "", disabled: false,
      href: "", title: "", innerHTML: "",
      removeAttribute(name) { if (name === "href") this.href = ""; },
      addEventListener() {}, scrollIntoView() {},
      classList: { contains: () => false, add() {}, remove() {} },
    });
  }
  return elements.get(id);
}
el("update-banner").hidden = true;
el("update-banner-repo").hidden = true;
el("update-notes").hidden = true;
el("update-repo").hidden = true;
el("update-repo-empty").hidden = false;
el("github-link").hidden = true;
el("update-install").disabled = true;

const storage = new Map();
let responses = [];
let reloads = 0;
const context = {
  document: { getElementById: el },
  localStorage: {
    getItem: (k) => storage.has(k) ? storage.get(k) : null,
    setItem: (k, v) => storage.set(k, String(v)),
  },
  location: { reload: () => { reloads += 1; } },
  api: async () => {
    const next = responses.shift();
    if (!next) throw new Error("unexpected request");
    if (next instanceof Error) throw next;
    return next;
  },
  setChips: (id, items) => { el(id).textContent = items.map((i) => i.text).join("|"); },
  toast: () => {},
  confirm: () => true,
  setTimeout: () => 1,
  clearTimeout: () => {},
  console,
  Promise,
};
const S = vm.runInNewContext(section + `
;({
  loadUpdateStatus, installUpdate,
  banner: () => document.getElementById("update-banner"),
  bannerText: () => document.getElementById("update-banner-text").textContent,
  latest: () => updateLatestInfo,
  flow: () => updateInstallFlow,
})`, context, { filename: "console-update.js" });

async function main() {
  // 1) 旧版本时提醒条正常显示
  responses = [{
    current_version: "1.6.4",
    state: { phase: "idle", version: "", message: "", error: "" },
    latest: {
      current: "1.6.4", latest: "1.6.5", available: true,
      notes: "更新说明", published_at: "2026-12-20T00:00:00Z", size: 6000000,
      tag: "v1.6.5",
    },
    repo: "o/r", repo_url: "https://github.com/o/r", last_result: null,
  }];
  await S.loadUpdateStatus();
  assert.strictEqual(S.banner().hidden, false);
  assert(S.bannerText().includes("当前 v1.6.4"));

  // 2) 升级完成、服务端不再提供 latest 后，旧提醒条必须隐藏并更新当前版本
  responses = [{
    current_version: "1.6.5",
    state: { phase: "idle", version: "", message: "", error: "" },
    latest: null,
    repo: "o/r", repo_url: "https://github.com/o/r",
    last_result: { status: "success", version: "1.6.5" },
  }];
  await S.loadUpdateStatus();
  assert.strictEqual(S.banner().hidden, true);
  assert.strictEqual(S.latest(), null);
  assert.strictEqual(el("update-current").textContent, "当前 v1.6.5");

  // 3) 更新过程中轮询旧缓存不再把提醒条重新显示出来
  responses = [{
    current_version: "1.6.4",
    state: { phase: "idle", version: "", message: "", error: "" },
    latest: {
      current: "1.6.4", latest: "1.6.5", available: true,
      notes: "更新说明", published_at: "2026-12-20T00:00:00Z", size: 6000000,
      tag: "v1.6.5",
    },
    repo: "o/r", repo_url: "https://github.com/o/r", last_result: null,
  }];
  await S.loadUpdateStatus();
  responses = [
    { boot_id: "old-boot" },
    { ok: true, message: "开始下载更新…" },
  ];
  await S.installUpdate();
  assert.strictEqual(S.banner().hidden, true);
  assert.strictEqual(S.flow() !== null, true);

  responses = [{
    current_version: "1.6.4",
    state: { phase: "downloading", version: "1.6.5", message: "正在下载更新…", error: "" },
    latest: {
      current: "1.6.4", latest: "1.6.5", available: true,
      notes: "更新说明", published_at: "2026-12-20T00:00:00Z", size: 6000000,
      tag: "v1.6.5",
    },
    repo: "o/r", repo_url: "https://github.com/o/r", last_result: null,
  }];
  await S.loadUpdateStatus();
  assert.strictEqual(S.banner().hidden, true);

  // 4) 轮询跨过重启拿到新实例 idle 状态时，必须刷新页面，而不是停留在旧页面
  responses = [{
    current_version: "1.6.5",
    state: { phase: "idle", version: "", message: "", error: "" },
    latest: null,
    repo: "o/r", repo_url: "https://github.com/o/r",
    last_result: { status: "success", version: "1.6.5" },
  }];
  await S.loadUpdateStatus();
  assert.strictEqual(reloads, 1);
  assert.strictEqual(S.banner().hidden, true);
  assert.strictEqual(S.flow(), null);
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""


@pytest.mark.skipif(not NODE, reason="未安装 Node.js，跳过前端行为测试")
def test_update_banner_clears_and_reloads_after_upgrade(tmp_path):
    harness = tmp_path / "banner_check.js"
    harness.write_text(HARNESS, encoding="utf-8")
    proc = subprocess.run(
        [NODE, str(harness), str(JS)],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=30,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
