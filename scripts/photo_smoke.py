import sys
import tempfile
from pathlib import Path
from urllib.parse import urlsplit
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from public_photos import fetch, photo_urls, gallery_urls, download_public_photos, PAGE_LIMIT

URL = "https://vt.tiktok.com/ZSGBrPGdv/"
try:
    final, mime, body = fetch(URL, "TikTok", PAGE_LIMIT)
    path = urlsplit(final).path
    kind = "photo" if "/photo/" in path else "video" if "/video/" in path else "other"
    html = body.decode("utf-8", "replace")
    print("route=", kind, "mime=", mime, "bytes=", len(body), flush=True)
    print("imagePost markers=", html.count("imagePost"), "image_post_info markers=", html.count("image_post_info"), "candidate_count=", len(photo_urls(html, final, "TikTok")), flush=True)
    print("gallery_candidates=", len(gallery_urls(html, final)), flush=True)
    with tempfile.TemporaryDirectory() as tmp:
        files = download_public_photos(URL, "TikTok", Path(tmp))
        if not files:
            raise RuntimeError("no public photos")
        print("verified photos=", len(files), "bytes=", sum(p.stat().st_size for p in files))
except Exception as exc:
    print("live photo check failed:", type(exc).__name__, flush=True)
    sys.exit(1)
