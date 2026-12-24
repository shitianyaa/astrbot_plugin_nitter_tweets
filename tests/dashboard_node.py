"""Run complete classic Dashboard scripts in a shared Node VM context."""

from html.parser import HTMLParser
from pathlib import Path
import shutil
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]
DASHBOARD_JS_FILES = (
    "core.js",
    "ui.js",
    "data.js",
    "groups.js",
    "views.js",
    "config.js",
    "boot.js",
)


class DashboardScripts(HTMLParser):
    def __init__(self):
        super().__init__()
        self.sources = []
        self.inline = []
        self._inline = False
        self.feed((ROOT / "pages/dashboard/index.html").read_text(encoding="utf-8"))
        self.close()

    def handle_starttag(self, tag, attrs):
        if tag == "script":
            src = dict(attrs).get("src")
            self._inline = not src
            if src:
                self.sources.append(src)

    def handle_endtag(self, tag):
        if tag == "script":
            self._inline = False

    def handle_data(self, data):
        if self._inline:
            self.inline.append(data)


_RUNNER = """
const vm = require('node:vm');
const fs = require('node:fs');
const assert = require('node:assert/strict');
const context = vm.createContext({
  assert, console, URL, URLSearchParams, vm, setImmediate,
  document: { readyState: 'loading', addEventListener() {} },
});
for (const file of process.argv.slice(1)) {
  vm.runInContext(fs.readFileSync(file, 'utf8'), context, { filename: file });
}
const result = vm.runInContext(fs.readFileSync(0, 'utf8'), context, { filename: 'scenario.js' });
let finished = false;
process.once('beforeExit', () => assert.ok(finished, 'Dashboard scenario did not finish'));
Promise.resolve(result).then(() => { finished = true; });
"""


def run_node(script, files=DASHBOARD_JS_FILES, *, dom=False):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is required for dashboard behavior checks")
    paths = [f"pages/dashboard/{name}" for name in files]
    if dom:
        paths.append("tests/dashboard_dom.js")
    result = subprocess.run(
        [node, "-e", _RUNNER, *paths],
        cwd=ROOT,
        input=script,
        text=True,
        encoding="utf-8",
        capture_output=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout
