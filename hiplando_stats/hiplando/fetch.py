"""Policy-gated live fetching.

Nothing here runs unless the global `fetch.allow_live_fetch` switch is on AND the
source's access_policy permits network access AND (for public pages) robots.txt
allows our user agent. Every refusal is raised as AccessRestricted so callers log
it and fall back to authorized files instead of trying another route.
"""

from __future__ import annotations

import time
import urllib.error
import urllib.request
import urllib.robotparser
from typing import Callable, Dict, Optional
from urllib.parse import urlsplit

NETWORK_POLICIES = {"authorized_api", "public_robots_checked"}

_last_request: Dict[str, float] = {}


class AccessRestricted(Exception):
    pass


def check_allowed(url: str, source: dict, fetch_cfg: dict,
                  robots_loader: Optional[Callable[[str], urllib.robotparser.RobotFileParser]] = None) -> None:
    if not fetch_cfg.get("allow_live_fetch"):
        raise AccessRestricted("live fetching is disabled (fetch.allow_live_fetch = false); import an authorized file instead")
    policy = source.get("access_policy", "sample_only")
    if policy not in NETWORK_POLICIES:
        raise AccessRestricted(f"source access policy '{policy}' does not permit network access")
    if policy == "public_robots_checked":
        parts = urlsplit(url)
        robots_url = f"{parts.scheme}://{parts.netloc}/robots.txt"
        rp = robots_loader(robots_url) if robots_loader else _load_robots(robots_url, fetch_cfg)
        if not rp.can_fetch(fetch_cfg["user_agent"], url):
            raise AccessRestricted(f"robots.txt at {robots_url} disallows {url}")


def _load_robots(robots_url: str, fetch_cfg: dict) -> urllib.robotparser.RobotFileParser:
    rp = urllib.robotparser.RobotFileParser()
    req = urllib.request.Request(robots_url, headers={"User-Agent": fetch_cfg["user_agent"]})
    try:
        with urllib.request.urlopen(req, timeout=fetch_cfg.get("timeout_seconds", 30)) as resp:
            rp.parse(resp.read().decode("utf-8", errors="replace").splitlines())
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            # A protected robots.txt is treated as "do not crawl".
            raise AccessRestricted(f"robots.txt returned HTTP {exc.code}") from exc
        rp.parse([])  # 404 etc.: no rules published
    except (urllib.error.URLError, OSError) as exc:
        raise AccessRestricted(f"cannot reach {robots_url}: {exc}") from exc
    return rp


def fetch_text(url: str, source: dict, fetch_cfg: dict) -> str:
    check_allowed(url, source, fetch_cfg)
    host = urlsplit(url).netloc
    wait = fetch_cfg.get("min_interval_seconds", 10) - (time.monotonic() - _last_request.get(host, -1e9))
    if wait > 0:
        time.sleep(wait)
    req = urllib.request.Request(url, headers={"User-Agent": fetch_cfg["user_agent"]})
    try:
        with urllib.request.urlopen(req, timeout=fetch_cfg.get("timeout_seconds", 30)) as resp:
            body = resp.read().decode(resp.headers.get_content_charset() or "utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403, 429):
            raise AccessRestricted(f"{url} refused access (HTTP {exc.code})") from exc
        raise
    except urllib.error.URLError as exc:
        raise AccessRestricted(f"cannot reach {url}: {exc.reason}") from exc
    finally:
        _last_request[host] = time.monotonic()
    return body
