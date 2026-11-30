"""What a site already has, or had: posts in content/blog and slugs removed with a 301 in public/_redirects.

Read from a local checkout of the site repo in vendor/<repo name> (the draft workflow checks every site repo
out there, e.g. vendor/homerivettools and vendor/devrivet). Used so the engine never proposes or drafts a topic
the site already covers, nor reuses the slug of a post that was removed on purpose.

Best-effort: if the checkout is missing or unreadable the engine prints a warning and continues with its own
records (and the GitHub listing of content/blog it already uses); it never stops drafting for this.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from engine.config import ROOT, Site

VENDOR_DIR = ROOT / "vendor"
REDIRECTS_FILE = "public/_redirects"
_BLOG_SOURCE_RE = re.compile(r"/blog/([a-z0-9][a-z0-9-]*)/?")


@dataclass(frozen=True)
class SiteContent:
    posts: dict[str, str] = field(default_factory=dict)  # slug -> title of posts in content/blog
    removed: frozenset[str] = frozenset()                # slugs redirected away in public/_redirects
    read: bool = False                                   # False = checkout missing/unreadable (nothing known)

    def blocked_slugs(self) -> set[str]:
        """Slugs a new post must not use: live posts and removed (redirected) posts."""
        return set(self.posts) | set(self.removed)

    def known_texts(self) -> list[str]:
        """Titles of live posts plus removed slugs written as words, for the duplicate-topic check."""
        return list(self.posts.values()) + [slug.replace("-", " ") for slug in sorted(self.removed)]


def checkout_dir(site: Site, vendor_dir: Path | None = None) -> Path:
    repo = str(site.publisher.get("repo", ""))
    return (vendor_dir or VENDOR_DIR) / repo.rsplit("/", 1)[-1]


def parse_redirects(text: str) -> set[str]:
    """Blog slugs that are redirect sources (`/blog/<slug>[/] <target> [code]`); comments and other paths ignored."""
    slugs: set[str] = set()
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        m = _BLOG_SOURCE_RE.fullmatch(line.split()[0])
        if m:
            slugs.add(m.group(1))
    return slugs


def _warn(site: Site, message: str) -> None:
    print(f"::warning title=[{site.name}] 사이트 글 목록 읽기 실패::{message}"[:1500].replace("\n", " "))


def load(site: Site, vendor_dir: Path | None = None) -> SiteContent:
    try:
        return _load(site, vendor_dir)
    except Exception as e:  # noqa: BLE001 — never stop drafting because the site copy can't be read
        _warn(site, f"{type(e).__name__}: {e}")
        return SiteContent()


def _load(site: Site, vendor_dir: Path | None) -> SiteContent:
    root = checkout_dir(site, vendor_dir)
    blog = root / str(site.publisher.get("path", "content/blog")).strip("/")
    if not blog.is_dir():
        _warn(site, f"{blog} not found; duplicate check uses the engine's own records only")
        return SiteContent()
    posts: dict[str, str] = {}
    for path in sorted(blog.glob("*.json")):
        try:
            title = json.loads(path.read_text(encoding="utf-8")).get("title")
        except Exception as e:  # noqa: BLE001 — one broken file must not hide the others
            _warn(site, f"{path.name}: {e}")
            title = None
        posts[path.stem] = title if isinstance(title, str) and title else path.stem.replace("-", " ")
    removed: set[str] = set()
    redirects = root / REDIRECTS_FILE
    if redirects.exists():
        try:
            removed = parse_redirects(redirects.read_text(encoding="utf-8"))
        except Exception as e:  # noqa: BLE001
            _warn(site, f"{REDIRECTS_FILE}: {e}")
    return SiteContent(posts=posts, removed=frozenset(removed - set(posts)), read=True)
