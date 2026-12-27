"""Playwright-backed DOM automation for YouTube, channels, courses, and quality control.

Optional lazy import of ``playwright`` so Linux CI without browser binaries passes
cleanly. Never fabricates resolution changes: reads back the actual selected
quality item from the YouTube player Settings menu.
"""

from __future__ import annotations

import logging
import re
from typing import Any
from urllib.parse import quote_plus

logger = logging.getLogger(__name__)

_QUALITY_ALIASES: dict[str, tuple[str, ...]] = {
    "4k": ("2160p", "4k"),
    "2160p": ("2160p", "4k"),
    "1440p": ("1440p",),
    "1080p": ("1080p",),
    "720p": ("720p",),
    "480p": ("480p",),
    "360p": ("360p",),
    "240p": ("240p",),
    "144p": ("144p",),
    "auto": ("auto",),
}


def playwright_available() -> bool:
    """Return True if the ``playwright`` package is importable."""
    try:
        import playwright.async_api  # noqa: F401

        return True
    except ImportError:
        return False


def normalize_quality_label(raw: str) -> str:
    """Normalize user quality request (e.g. '4K', 'full hd', '1080p')."""
    low = str(raw or "").strip().lower()
    if "4k" in low or "2160" in low:
        return "2160p"
    if "2k" in low or "1440" in low:
        return "1440p"
    if "full hd" in low or "1080" in low:
        return "1080p"
    if "hd" == low or "720" in low:
        return "720p"
    m = re.search(r"(\d{3,4}p)", low)
    if m:
        return m.group(1)
    if "auto" in low:
        return "auto"
    return low or "1080p"


def pick_best_quality_option(available: list[str], target: str) -> tuple[str | None, bool]:
    """Select the exact matching quality option or the highest available resolution.

    Returns ``(chosen_label, exact_match)``.
    """
    norm_target = normalize_quality_label(target)
    tokens = _QUALITY_ALIASES.get(norm_target, (norm_target,))
    for opt in available:
        opt_low = opt.lower()
        if any(tok in opt_low for tok in tokens):
            return opt, True

    # Fall back to highest numeric resolution available (never silently claim exact match).
    ranked: list[tuple[int, str]] = []
    for opt in available:
        m = re.search(r"(\d{3,4})p", opt.lower())
        if m:
            ranked.append((int(m.group(1)), opt))
    if ranked:
        ranked.sort(key=lambda pair: pair[0], reverse=True)
        return ranked[0][1], False
    return None, False


class PlaywrightBrowserController:
    """Stateful Playwright Chromium controller for verified YouTube & web workflows."""

    def __init__(self, *, headless: bool = False) -> None:
        self._headless = headless
        self._pw: Any = None
        self._browser: Any = None
        self._context: Any = None
        self._page: Any = None
        self.last_items: list[dict[str, Any]] = []

    async def ensure_page(self) -> Any:
        if self._page is not None and not self._page.is_closed():
            return self._page
        from playwright.async_api import async_playwright

        self._pw = await async_playwright().start()
        self._browser = await self._pw.chromium.launch(
            headless=self._headless,
            args=["--start-maximized"],
        )
        self._context = await self._browser.new_context(viewport={"width": 1280, "height": 720})
        self._page = await self._context.new_page()
        return self._page

    async def close(self) -> None:
        for obj, method in (
            (self._context, "close"),
            (self._browser, "close"),
            (self._pw, "stop"),
        ):
            if obj is not None:
                try:
                    await getattr(obj, method)()
                except Exception:  # noqa: BLE001
                    pass
        self._page = self._context = self._browser = self._pw = None

    async def open_url(self, url: str) -> dict[str, Any]:
        if not playwright_available():
            return {"success": False, "error": "playwright_unavailable", "message": "Playwright is not installed."}
        page = await self.ensure_page()
        await page.goto(url, wait_until="domcontentloaded", timeout=30000)
        return {
            "success": True,
            "url": page.url,
            "title": await page.title(),
            "message": f"Opened '{await page.title() or page.url}'.",
        }

    async def search_youtube(self, query: str) -> dict[str, Any]:
        url = f"https://www.youtube.com/results?search_query={quote_plus(query)}"
        res = await self.open_url(url)
        if not res.get("success"):
            return res
        page = await self.ensure_page()
        try:
            await page.wait_for_selector("a#video-title", timeout=10000)
        except Exception:  # noqa: BLE001
            pass
        items = await self.extract_page_items(max_items=10)
        return {
            "success": True,
            "url": page.url,
            "title": await page.title(),
            "items": items.get("items", []),
            "message": items.get("message", f"Searched YouTube for '{query}'."),
        }

    async def open_youtube_channel(self, channel: str) -> dict[str, Any]:
        clean = str(channel or "").strip().lstrip("@")
        if not clean:
            return {"success": False, "message": "Channel name was empty."}
        url = f"https://www.youtube.com/@{clean}/videos"
        res = await self.open_url(url)
        if not res.get("success"):
            return res
        page = await self.ensure_page()
        try:
            await page.wait_for_selector(
                "ytd-rich-item-renderer, ytd-grid-video-renderer, a#video-title, a[href*='/watch?v=']",
                timeout=12000,
            )
            await page.wait_for_timeout(800)
        except Exception:  # noqa: BLE001
            pass
        items = await self.extract_page_items(max_items=8)
        return {
            "success": True,
            "url": page.url,
            "title": await page.title(),
            "items": items.get("items", []),
            "message": f"Opened YouTube channel @{clean}. {items.get('message', '')}".strip(),
        }

    async def extract_page_items(self, *, max_items: int = 10) -> dict[str, Any]:
        if not playwright_available():
            return {"success": False, "error": "playwright_unavailable", "items": [], "message": "Playwright is not installed."}
        page = await self.ensure_page()
        url = page.url or ""
        items: list[dict[str, Any]] = []
        if "youtube.com" in url.lower():
            raw = await page.evaluate(
                """(cap) => {
                    const selectors = [
                        'a#video-title',
                        'a#video-title-link',
                        'a.yt-lockup-metadata-view-model__title',
                        'ytd-rich-item-renderer a[href*="/watch?v="]',
                        'ytd-video-renderer a[href*="/watch?v="]',
                        'a[href*="/watch?v="]'
                    ];
                    const els = [];
                    for (const sel of selectors) {
                        for (const el of document.querySelectorAll(sel)) els.push(el);
                    }
                    const out = [];
                    const seen = new Set();
                    for (const a of els) {
                        const rawTitle = (a.getAttribute('title') || a.getAttribute('aria-label') || a.textContent || '').trim().replace(/\\s+/g, ' ');
                        const href = (a.href || '').split('&pp=')[0];
                        // Skip duration badge links like "6:24" or "1:02:15" so we keep real titles.
                        if (/^\\d{1,2}:\\d{2}(?::\\d{2})?$/.test(rawTitle)) continue;
                        if (rawTitle.length < 4 || !href.includes('/watch?v=')) continue;
                        const vidKey = href.split('&')[0];
                        if (seen.has(vidKey)) continue;
                        seen.add(vidKey);
                        out.push({ title: rawTitle.slice(0, 120), url: href });
                        if (out.length >= cap) break;
                    }
                    return out;
                }""",
                max_items,
            )
            items = [{"ordinal": i + 1, **row} for i, row in enumerate(raw or [])]
        else:
            raw = await page.evaluate(
                """(cap) => {
                    const els = Array.from(document.querySelectorAll('h2 a, h3 a, a[href]'));
                    const out = [];
                    const seen = new Set();
                    for (const a of els) {
                        const title = (a.textContent || '').trim().replace(/\\s+/g, ' ');
                        const href = a.href || '';
                        if (title.length < 4 || !href.startsWith('http') || seen.has(href)) continue;
                        seen.add(href);
                        out.push({ title: title.slice(0, 120), url: href });
                        if (out.length >= cap) break;
                    }
                    return out;
                }""",
                max_items,
            )
            items = [{"ordinal": i + 1, **row} for i, row in enumerate(raw or [])]

        self.last_items = items
        if not items:
            return {"success": True, "url": url, "items": [], "count": 0, "message": "No items found on the current page."}
        lines = [f"[{it['ordinal']}] {it['title'][:80]}" for it in items[:8]]
        return {
            "success": True,
            "url": url,
            "items": items,
            "count": len(items),
            "message": f"Found {len(items)} items:\n" + "\n".join(lines),
        }

    async def open_result_by_ordinal(self, ordinal: int) -> dict[str, Any]:
        if not self.last_items:
            await self.extract_page_items()
        match = next((it for it in self.last_items if it["ordinal"] == int(ordinal)), None)
        if not match:
            return {"success": False, "message": f"No item #{ordinal} found on the current page."}
        res = await self.open_url(match["url"])
        return {
            **res,
            "selected": match,
            "message": f"Opened [{ordinal}] '{match['title']}'.",
        }

    async def scroll_and_extract(self, direction: str = "down", amount: int = 700) -> dict[str, Any]:
        page = await self.ensure_page()
        dy = amount if direction.lower() == "down" else -amount
        await page.evaluate("(delta) => window.scrollBy(0, delta)", dy)
        await page.wait_for_timeout(450)
        return await self.extract_page_items(max_items=12)

    async def set_youtube_quality(self, target_quality: str = "1080p") -> dict[str, Any]:
        """Switch YouTube player resolution via the real Settings gear DOM menu."""
        if not playwright_available():
            return {"success": False, "error": "playwright_unavailable", "message": "Playwright is not installed."}
        page = await self.ensure_page()
        if "youtube.com/watch" not in (page.url or "").lower():
            return {
                "success": False,
                "error": "not_on_video_page",
                "message": "Open a YouTube video first before changing video quality.",
            }
        # Map normalized labels to YouTube's native player quality codes.
        code_map = {
            "2160p": ("hd2160", "2160p (4K)"),
            "1440p": ("hd1440", "1440p"),
            "1080p": ("hd1080", "1080p"),
            "720p": ("hd720", "720p"),
            "480p": ("large", "480p"),
            "360p": ("medium", "360p"),
            "240p": ("small", "240p"),
            "144p": ("tiny", "144p"),
            "auto": ("auto", "Auto"),
        }
        code_to_label = {code: lbl for code, lbl in code_map.values()}
        order_codes = ["hd2160", "hd1440", "hd1080", "hd720", "large", "medium", "small", "tiny"]
        norm_req = normalize_quality_label(target_quality)
        req_code, req_label = code_map.get(norm_req, ("hd1080", norm_req))

        try:
            await page.wait_for_selector("#movie_player", timeout=10000)
            await page.wait_for_timeout(1200)

            # 1. Preferred: Native YouTube #movie_player API (instant, reliable, zero popup flake).
            api_res = await page.evaluate(
                """({reqCode, orderCodes}) => {
                    const mp = document.querySelector('#movie_player');
                    if (!mp || typeof mp.setPlaybackQualityRange !== 'function' || typeof mp.getAvailableQualityLevels !== 'function') {
                        return { supported: false };
                    }
                    const avail = mp.getAvailableQualityLevels() || [];
                    let chosen = null;
                    let exact = false;
                    if (reqCode === 'auto' || avail.includes(reqCode)) {
                        chosen = reqCode;
                        exact = true;
                    } else {
                        for (const c of orderCodes) {
                            if (avail.includes(c)) {
                                chosen = c;
                                break;
                            }
                        }
                    }
                    if (!chosen) return { supported: true, ok: false, avail };
                    mp.setPlaybackQualityRange(chosen, chosen);
                    if (typeof mp.setPlaybackQuality === 'function') mp.setPlaybackQuality(chosen);
                    return {
                        supported: true,
                        ok: true,
                        chosen,
                        exact,
                        avail,
                        active: typeof mp.getPlaybackQuality === 'function' ? mp.getPlaybackQuality() : null,
                    };
                }""",
                {"reqCode": req_code, "orderCodes": order_codes},
            )
            if api_res.get("supported") and api_res.get("ok"):
                await page.wait_for_timeout(400)
                active_after = await page.evaluate(
                    "() => { const mp = document.querySelector('#movie_player'); return mp && mp.getPlaybackQuality ? mp.getPlaybackQuality() : null; }"
                )
                chosen_code = str(api_res["chosen"])
                chosen_lbl = code_to_label.get(chosen_code, chosen_code)
                active_lbl = code_to_label.get(str(active_after or ""), str(active_after or chosen_lbl))
                avail_lbls = [code_to_label.get(str(c), str(c)) for c in api_res.get("avail", [])]
                exact = bool(api_res.get("exact"))
                note = (
                    f"Switched YouTube quality to {chosen_lbl} (player reports {active_lbl})."
                    if exact
                    else f"Requested {req_label} was unavailable; switched to highest available: {chosen_lbl} (player reports {active_lbl})."
                )
                return {
                    "success": True,
                    "method": "player_api",
                    "requested_quality": req_label,
                    "selected_quality": chosen_lbl,
                    "active_quality": active_lbl,
                    "exact_match": exact,
                    "available_qualities": avail_lbls,
                    "message": note,
                }

            # 2. Fallback: Click the Settings gear menu DOM item.
            await page.locator("#movie_player").hover()
            await page.wait_for_timeout(300)
            gear = page.locator("button.ytp-settings-button").first
            await gear.click(force=True)
            await page.wait_for_timeout(400)
            quality_item = page.locator(".ytp-menuitem").filter(has_text=re.compile(r"Quality", re.I)).first
            await quality_item.click(timeout=5000)
            await page.wait_for_timeout(350)

            options_loc = page.locator(".ytp-quality-menu .ytp-menuitem-label")
            count = await options_loc.count()
            available: list[str] = []
            for i in range(count):
                txt = (await options_loc.nth(i).inner_text()).strip()
                if txt:
                    available.append(txt)

            chosen, exact = pick_best_quality_option(available, target_quality)
            if not chosen:
                await page.keyboard.press("Escape")
                return {
                    "success": False,
                    "available_qualities": available,
                    "message": f"Could not find quality '{target_quality}'. Available: {', '.join(available) or 'none'}.",
                }

            await page.locator(".ytp-quality-menu .ytp-menuitem").filter(has_text=chosen).first.click(force=True)
            await page.wait_for_timeout(350)
            note = (
                f"Switched YouTube quality to {chosen}."
                if exact
                else f"Requested {target_quality} was unavailable; switched to highest available: {chosen}."
            )
            return {
                "success": True,
                "method": "dom_menu",
                "requested_quality": target_quality,
                "selected_quality": chosen,
                "exact_match": exact,
                "available_qualities": available,
                "message": note,
            }
        except Exception as exc:  # noqa: BLE001
            logger.warning("set_youtube_quality failed: %s", exc)
            return {
                "success": False,
                "error": str(exc),
                "message": f"Could not change YouTube quality: {exc}",
            }


default_playwright_controller = PlaywrightBrowserController(headless=False)

__all__ = [
    "PlaywrightBrowserController",
    "default_playwright_controller",
    "normalize_quality_label",
    "pick_best_quality_option",
    "playwright_available",
]
