"""Download, verify, and gzip the web UI's third-party libraries.

The ESP32 serves these from ``src/root/static/vendor/`` so the UI works on
isolated networks. Bootstrap Icons is subset to the icons referenced in the
templates; rerun this script after adding or removing a ``bi-*`` icon.

    uv run vendor-assets
"""

import gzip
import hashlib
import io
import re
import sys
from base64 import b64encode
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent / "root"
VENDOR_DIR = ROOT_DIR / "static" / "vendor"
HEADER_TEMPLATE = ROOT_DIR / "templates" / "base_header.html"
ICON_SOURCES = [ROOT_DIR / "templates", ROOT_DIR / "static" / "home.js"]

ICONS_VERSION = "1.11.3"
ICONS_CSS_PREFIX = "bootstrap-icons-"

# (output name, url, sha384) -- bump version and hash together.
LIBRARIES = [
    (
        "bootstrap-5.3.3.min.css",
        "https://unpkg.com/bootstrap@5.3.3/dist/css/bootstrap.min.css",
        "QWTKZyjpPEjISv5WaRU9OFeRpok6YctnYmDr5pNlyT2bRjXh0JMhjY6hW+ALEwIH",
    ),
    (
        "bootstrap-5.3.3.bundle.min.js",
        "https://unpkg.com/bootstrap@5.3.3/dist/js/bootstrap.bundle.min.js",
        "YvpcrYf0tY3lHB60NNkmXc5s9fDVZLESaAA55NDzOxhy9GkcIdslK1eN7N6jIeHz",
    ),
    (
        "alpinejs-3.15.2.min.js",
        "https://unpkg.com/alpinejs@3.15.2/dist/cdn.min.js",
        "vAaZH8GvWxVAeUkrId2leZTzMdEd6aSfjar0FL2rZh2Ocf5Z81QTnKJMHMpMSFb1",
    ),
    (
        "htmx-2.0.8.min.js",
        "https://unpkg.com/htmx.org@2.0.8/dist/htmx.min.js",
        "/TgkGk7p307TH7EXJDuUlgG3Ce1UVolAOFopFekQkkXihi5u/6OCvVKyz1W+idaz",
    ),
]
ICONS_CSS = (
    f"https://unpkg.com/bootstrap-icons@{ICONS_VERSION}/font/bootstrap-icons.min.css",
    "XGjxtQfXaH2tnPFa9x+ruJTuLE3Aa6LhHSWRr1XeTyhezb4abCG4ccI5AkVDxqC+",
)
ICONS_FONT = (
    f"https://unpkg.com/bootstrap-icons@{ICONS_VERSION}/font/fonts/bootstrap-icons.woff2",
    "QV+/zNG6sFIQ/qAWRxaR4sjpF37wr046d3pTS5QlogmJfbmyeiWip4YIIGmdK4pa",
)

_ICON_TOKEN = re.compile(r"(?<![\w-])bi-[a-z0-9]+(?:-[a-z0-9]+)*")
_ICON_RULE = re.compile(r'\.(bi-[a-z0-9-]+)::before\{content:"\\([0-9a-f]+)"\}')
_BASE_RULE = re.compile(r"\.bi::before,[^{]*\{[^}]*\}")
_HEADER_HREF = re.compile(r"/static/vendor/" + ICONS_CSS_PREFIX + r"[0-9a-f]+\.css")


def used_icons(sources=ICON_SOURCES) -> set[str]:
    """Return every ``bi-*`` icon class referenced in the UI sources."""
    files = []
    for src in sources:
        files.extend(sorted(src.rglob("*.html")) if src.is_dir() else [src])
    icons = set()
    for path in files:
        icons.update(_ICON_TOKEN.findall(path.read_text(encoding="utf-8")))
    return icons


def _fetch(url: str, sha384: str) -> bytes:
    import requests

    resp = requests.get(url, timeout=30)
    resp.raise_for_status()
    digest = b64encode(hashlib.sha384(resp.content).digest()).decode()
    if digest != sha384:
        raise SystemExit(f"Integrity mismatch for {url}\n  got sha384-{digest}")
    return resp.content


def _gzip(data: bytes) -> bytes:
    return gzip.compress(data, compresslevel=9, mtime=0)


def _subset_icons(css: str, font: bytes, icons: set[str]) -> tuple[str, str, bytes]:
    from fontTools import subset
    from fontTools.ttLib import TTFont

    codepoints = dict(_ICON_RULE.findall(css))
    unknown = sorted(icons - codepoints.keys())
    if unknown:
        raise SystemExit(f"Unknown Bootstrap Icons {unknown} in UI sources")

    options = subset.Options()
    options.flavor = "woff2"
    options.layout_features = []
    # Keep the original head.modified so the output (and its hashed name) is stable.
    tt = TTFont(io.BytesIO(font), recalcTimestamp=False)
    subsetter = subset.Subsetter(options)
    subsetter.populate(unicodes=[int(codepoints[name], 16) for name in icons])
    subsetter.subset(tt)
    out = io.BytesIO()
    tt.flavor = "woff2"
    tt.save(out)
    font_bytes = out.getvalue()

    tag = hashlib.sha256(font_bytes).hexdigest()[:8]
    base_rule = _BASE_RULE.search(css)
    if base_rule is None:
        raise SystemExit("Could not find the .bi::before base rule in icons CSS")
    rules = "".join(
        f'.{name}::before{{content:"\\{codepoints[name]}"}}' for name in sorted(icons)
    )
    subset_css = (
        f"/*! Bootstrap Icons v{ICONS_VERSION} subset | MIT License */"
        "@font-face{font-display:block;font-family:bootstrap-icons;"
        f'src:url("{ICONS_CSS_PREFIX}{tag}.woff2") format("woff2")}}'
        f"{base_rule.group(0)}{rules}"
    )
    return f"{ICONS_CSS_PREFIX}{tag}", subset_css, font_bytes


def main() -> None:
    outputs: dict[str, bytes] = {}
    for name, url, sha in LIBRARIES:
        outputs[name + ".gz"] = _gzip(_fetch(url, sha))

    icons = used_icons()
    stem, css, font = _subset_icons(
        _fetch(*ICONS_CSS).decode("utf-8"), _fetch(*ICONS_FONT), icons
    )
    outputs[stem + ".css.gz"] = _gzip(css.encode("utf-8"))
    outputs[stem + ".woff2"] = font  # woff2 is already brotli-compressed

    VENDOR_DIR.mkdir(parents=True, exist_ok=True)
    for path in VENDOR_DIR.rglob("*"):
        if path.is_file() and path.name not in outputs:
            path.unlink()
    for path in sorted(VENDOR_DIR.rglob("*"), reverse=True):
        if path.is_dir() and not any(path.iterdir()):
            path.rmdir()
    for name, data in outputs.items():
        (VENDOR_DIR / name).write_bytes(data)
        print(f"{len(data):>8} B  {name}")
    print(f"{sum(map(len, outputs.values())):>8} B  total ({len(icons)} icons)")

    with open(HEADER_TEMPLATE, encoding="utf-8", newline="") as f:
        header = f.read()
    new_header, count = _HEADER_HREF.subn(f"/static/vendor/{stem}.css", header)
    if count != 1:
        raise SystemExit(f"Expected one icons stylesheet link in {HEADER_TEMPLATE}")
    if new_header != header:
        with open(HEADER_TEMPLATE, "w", encoding="utf-8", newline="") as f:
            f.write(new_header)


if __name__ == "__main__":
    sys.exit(main())
