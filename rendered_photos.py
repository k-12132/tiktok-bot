"""Extract images from the visible public slideshow, without login or challenge bypass."""
from urllib.parse import urlsplit
import re

SELECTORS = '[data-e2e="photo-mode"],[data-e2e="photo-carousel"],[data-e2e="photo-mode-container"],[data-e2e="image-post"],[class*="SwiperPhoto"],[class*="PhotoMode"]'

def rendered_photo_urls(url, allowed, limit=20):
    from playwright.sync_api import sync_playwright
    if not allowed(url, "TikTok"):
        return []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, args=["--disable-dev-shm-usage"])
        try:
            context = browser.new_context(accept_downloads=False)
            def guard(route):
                request = route.request
                if request.resource_type in ("font", "media") or not allowed(request.url, "TikTok", True):
                    route.abort()
                else:
                    route.continue_()
            context.route("**/*", guard)
            page = context.new_page()
            response = page.goto(url, wait_until="domcontentloaded", timeout=20000)
            if not response or response.status >= 400:
                return []
            if not allowed(page.url, "TikTok") or not re.search(r"/photo/\d+(?:/|$)",urlsplit(page.url).path):
                return []
            try:
                page.locator(SELECTORS).first.wait_for(state="visible", timeout=10000)
            except Exception:
                return []
            candidates = page.locator(SELECTORS).evaluate_all("""nodes => nodes.filter(n => !nodes.some(o => o !== n && o.contains(n))).map(n => Array.from(n.querySelectorAll('img')).filter(i => i.naturalWidth >= 200 && i.naturalHeight >= 200).map(i => i.currentSrc || i.src))""")
            groups = [list(dict.fromkeys(u for u in g if allowed(u,"TikTok",True))) for g in candidates]
            groups = [g for g in groups if g]
            return groups[0][:limit] if len(groups)==1 else []
        finally:
            browser.close()
