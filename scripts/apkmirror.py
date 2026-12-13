#!/usr/bin/env python3
from __future__ import annotations

import argparse
import os
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast
from urllib.parse import urljoin

from bs4 import BeautifulSoup, Tag
from curl_cffi import requests as curl_requests

BASE = "https://www.apkmirror.com"

ARCHITECTURE_PATTERN = re.compile(
    r"\b(universal|arm64-v8a|armeabi-v7a|x86_64|x86)\b",
    re.IGNORECASE,
)
DPI_PATTERN = re.compile(r"\b(?:\d+-\d+dpi|nodpi)\b", re.IGNORECASE)

# Optional escape hatch: route every request through a proxy, e.g. a residential
# proxy, when Cloudflare refuses the CI runner's datacenter IP.
PROXY = os.environ.get("APKMIRROR_PROXY") or None
ALWAYS_USE_BROWSER = os.environ.get("APKMIRROR_BROWSER", "").strip().lower() in {
    "1",
    "true",
    "yes",
    "always",
}
RETRY_STATUS = {403, 429, 500, 502, 503, 520, 521, 522, 524}


@dataclass
class Version:
    version: str
    link: str


@dataclass
class Variant:
    is_bundle: bool
    architecture: str
    dpi: str
    link: str


_state: dict[str, Any] = {"session": None, "cleared": False}


def session() -> curl_requests.Session:
    if _state["session"] is None:
        # APKMirror sits behind Cloudflare, which rejects the TLS fingerprint of
        # plain requests/cloudscraper. curl_cffi impersonates a real Chrome.
        sess = curl_requests.Session(impersonate="chrome")
        sess.headers.update(
            {
                "Accept-Language": "en-US,en;q=0.9",
            }
        )
        if PROXY:
            sess.proxies = {"http": PROXY, "https": PROXY}
        _state["session"] = sess
    return cast(curl_requests.Session, _state["session"])


def _is_challenge(title: str) -> bool:
    return "just a moment" in title.lower()


def _desktop_user_agent(version: str) -> str:
    if sys.platform.startswith("win"):
        platform = "Windows NT 10.0; Win64; x64"
    elif sys.platform == "darwin":
        platform = "Macintosh; Intel Mac OS X 10_15_7"
    else:
        platform = "X11; Linux x86_64"
    return (
        f"Mozilla/5.0 ({platform}) AppleWebKit/537.36 "
        f"(KHTML, like Gecko) Chrome/{version} Safari/537.36"
    )


def _browser_clearance(url: str) -> None:
    """Solve the Cloudflare challenge in a real browser and reuse its cookies.

    curl_cffi can copy a browser's TLS/HTTP2 fingerprint, but it cannot run the
    JavaScript challenge Cloudflare serves to datacenter IPs (GitHub Actions
    runners). A headless browser can, and the resulting cf_clearance cookie is
    valid for this runner's IP and user agent.
    """
    print(
        f"Cloudflare challenge detected for {url}; opening it in a real browser...",
        file=sys.stderr,
    )
    from playwright.sync_api import sync_playwright

    launch: dict[str, Any] = {
        "headless": True,
        "args": ["--disable-blink-features=AutomationControlled"],
    }
    if PROXY:
        launch["proxy"] = {"server": PROXY}

    with sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch(channel="chrome", **launch)
        except Exception:
            browser = playwright.chromium.launch(**launch)
        # Headless Chrome advertises "HeadlessChrome" in its user agent, which
        # Cloudflare blocks outright. Use a normal desktop UA for both the
        # browser and the follow-up curl_cffi requests so cf_clearance stays valid.
        user_agent = _desktop_user_agent(browser.version)
        try:
            context = browser.new_context(
                user_agent=user_agent,
                locale="en-US",
                viewport={"width": 1366, "height": 900},
            )
            page = context.new_page()
            page.goto(url, wait_until="domcontentloaded", timeout=90_000)

            deadline = time.time() + 60
            while time.time() < deadline:
                cookie_names = {cookie["name"] for cookie in context.cookies()}
                if "cf_clearance" in cookie_names or not _is_challenge(page.title()):
                    break
                page.wait_for_timeout(1000)

            page.wait_for_timeout(1500)
            title = page.title()
            cookies = context.cookies()
        finally:
            browser.close()

    if _is_challenge(title):
        raise RuntimeError(
            f"Cloudflare challenge could not be solved for {url} (title={title!r})"
        )

    sess = session()
    sess.headers["User-Agent"] = user_agent
    for cookie in cookies:
        domain = cookie.get("domain", "")
        if "apkmirror.com" not in domain:
            continue
        sess.cookies.set(
            cookie["name"],
            cookie["value"],
            domain=domain,
            path=cookie.get("path", "/"),
        )

    print(
        f"Cloudflare clearance obtained (cookies={len(cookies)}, browser={user_agent})",
        file=sys.stderr,
    )


def get(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    stream: bool = False,
    timeout: int = 60,
    tries: int = 3,
):
    last_error: Exception | None = None
    for attempt in range(1, tries + 1):
        if ALWAYS_USE_BROWSER and not _state["cleared"] and not stream:
            _browser_clearance(url)
            _state["cleared"] = True

        try:
            response = session().get(
                url,
                headers=headers,
                timeout=timeout,
                stream=stream,
            )
        except Exception as error:  # noqa: BLE001 - network errors are retried
            last_error = error
        else:
            if response.status_code not in RETRY_STATUS:
                response.raise_for_status()
                return response

            if not _state["cleared"] and not stream:
                response.close()
                _browser_clearance(url)
                _state["cleared"] = True
                continue

            details = ""
            if not stream:
                details = response.text[:300]
            last_error = RuntimeError(
                f"HTTP {response.status_code} for {url} "
                f"(cf-mitigated={response.headers.get('cf-mitigated')}, "
                f"cf-ray={response.headers.get('cf-ray')}): {details}"
            )
            response.close()

        if attempt < tries:
            time.sleep(min(30, 2**attempt))

    raise RuntimeError(f"Could not fetch {url}") from last_error


def version_from_string(version: str) -> Version:
    slug = version.replace(".", "-")
    return Version(version, f"{BASE}/apk/x-corp/twitter/x-{slug}-release/")


def get_variants(version: Version) -> list[Variant]:
    soup = BeautifulSoup(get(version.link).content, "html.parser")
    table = soup.find("div", class_="table")
    if table is None:
        raise RuntimeError(f"Could not find variant table for {version.version}")

    variants: list[Variant] = []
    rows = cast(Tag, table).find_all("div", recursive=False)[1:]
    for row in rows:
        cells = row.find_all("div", class_="table-cell", recursive=False)
        if len(cells) < 2:
            continue
        badge = row.find("span", class_="apkm-badge")
        anchor = row.find("a", class_="accent_color", href=True)
        if anchor is None:
            continue

        cell_texts = [cell.get_text(" ", strip=True) for cell in cells]
        architecture = next(
            (text for text in cell_texts if ARCHITECTURE_PATTERN.search(text)),
            cell_texts[1],
        )
        dpi = next((text for text in cell_texts if DPI_PATTERN.search(text)), "")

        variants.append(
            Variant(
                is_bundle=badge is not None and badge.get_text(strip=True) == "BUNDLE",
                architecture=architecture,
                dpi=dpi,
                link=urljoin(BASE, cast(Tag, anchor)["href"]),
            )
        )
    return variants


def bundle_score(variant: Variant) -> tuple[int, int, int, int]:
    """Prefer ARM bundles with both ABIs, then modern phone DPI buckets."""
    architecture = variant.architecture.lower()
    dpi = variant.dpi.lower()

    has_arm = int("arm64-v8a" in architecture or "armeabi-v7a" in architecture)
    has_both_arm_abis = int(
        "arm64-v8a" in architecture and "armeabi-v7a" in architecture
    )
    preferred_dpi = int("480-640" in dpi or "640" in dpi)
    has_arm64 = int("arm64-v8a" in architecture)
    return has_arm, has_both_arm_abis, preferred_dpi, has_arm64


def choose_source_bundle(version: Version) -> Variant:
    variants = get_variants(version)

    for variant in variants:
        if variant.is_bundle and "universal" in variant.architecture.lower():
            return variant

    bundles = [variant for variant in variants if variant.is_bundle]
    if not bundles:
        raise RuntimeError(
            f"Could not find an APKM bundle for X {version.version}. "
            f"Found: {[(v.architecture, v.dpi, v.is_bundle) for v in variants]}"
        )

    return max(bundles, key=bundle_score)


def download_bundle(version: Version, output: Path) -> None:
    variant = choose_source_bundle(version)
    page = BeautifulSoup(get(variant.link).content, "html.parser")
    button = page.find("a", class_="downloadButton", href=True)
    if button is None:
        raise RuntimeError("Could not find APKMirror download button")

    download_page_url = urljoin(BASE, cast(Tag, button)["href"])
    download_page = BeautifulSoup(get(download_page_url).content, "html.parser")
    direct = download_page.find("a", rel="nofollow", href=True)
    if direct is None:
        raise RuntimeError("Could not find APKMirror direct download link")

    direct_url = urljoin(BASE, cast(Tag, direct)["href"])
    print(f"Downloading {version.version} from {direct_url}", file=sys.stderr)
    response = get(
        direct_url,
        headers={"Referer": download_page_url},
        timeout=180,
        stream=True,
        tries=2,
    )
    try:
        output.parent.mkdir(parents=True, exist_ok=True)
        with output.open("wb") as fh:
            for chunk in response.iter_content(chunk_size=1024 * 1024):
                if chunk:
                    fh.write(chunk)
    finally:
        response.close()


def main() -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)

    download = sub.add_parser("download")
    download.add_argument("version")
    download.add_argument("output", type=Path)

    args = parser.parse_args()
    if args.command == "download":
        download_bundle(version_from_string(args.version), args.output)
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
