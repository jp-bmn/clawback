"""Run the offline browser regression using CHROME_BIN or an installed Chromium browser."""
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import shutil
import subprocess
import threading

import pytest


def test_dashboard_actions_follow_the_visible_receipt(tmp_path):
    binaries = [os.getenv("CHROME_BIN"), "chromium", "chromium-browser", "google-chrome",
                "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"]
    chrome = next((shutil.which(name) for name in binaries if name and shutil.which(name)), None)
    if not chrome:
        pytest.skip("Install Chromium or set CHROME_BIN to run dashboard browser regression")

    root = Path(__file__).resolve().parents[1]
    site = tmp_path / "site"
    (site / "tests").mkdir(parents=True)
    shutil.copy(root / "tests/dashboard_ui.html", site / "tests")
    for directory in ("admin", "shared"):
        shutil.copytree(root / "web" / directory, site / "web" / directory)
    handler = partial(SimpleHTTPRequestHandler, directory=str(site))
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}/tests/dashboard_ui.html"
            args = [chrome, "--headless", "--disable-gpu", "--disable-background-networking",
                    "--no-first-run", f"--user-data-dir={tmp_path / 'profile'}", "--virtual-time-budget=10000",
                    "--dump-dom", url]
            output = subprocess.run(args, capture_output=True, text=True, timeout=30, check=True)
        finally:
            server.shutdown()
            worker.join()
    assert "<output>PASS</output>" in output.stdout, output.stdout
