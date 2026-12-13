"""Public post photos only. No credentials, cookies or access bypass."""
import json
import os
import re
import urllib.request
import urllib.error
from html.parser import HTMLParser
from urllib.parse import urlsplit, urljoin

MAX_PHOTOS = 20
MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_TOTAL_BYTES = 60 * 1024 * 1024
PAGE_LIMIT = 8 * 1024 * 1024

def allowed(url, platform, media=False):
    try:
        p = urlsplit(url)
        host = (p.hostname or "").lower()
        roots = (("tiktok.com", "tiktokcdn.com", "tiktokcdn-us.com", "tiktokv.com", "byteoversea.com") if platform == "TikTok"
                 else ("instagram.com", "cdninstagram.com", "fbcdn.net")) if media else (("tiktok.com",) if platform == "TikTok" else ("instagram.com",))
        return p.scheme == "https" and not p.username and not p.password and p.port in (None,443) and any(host == r or host.endswith("."+r) for r in roots)
    except ValueError:
        return False

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None

def fetch(url, platform, limit, media=False):
    opener = urllib.request.build_opener(NoRedirect())
    for _ in range(6):
        if not allowed(url, platform, media):
            raise ValueError("untrusted photo URL")
        req = urllib.request.Request(url, headers={"User-Agent":"Mozilla/5.0", "Accept":"image/*" if media else "text/html,application/xhtml+xml"})
        try:
            response = opener.open(req, timeout=12)
        except urllib.error.HTTPError as exc:
            location = exc.headers.get("Location")
            code = exc.code
            exc.close()
            if code not in (301,302,303,307,308) or not location:
                raise ValueError("public photo request unavailable") from None
            url = urljoin(url, location)
            continue
        with response:
            mime = response.headers.get_content_type()
            data = response.read(limit+1)
            if len(data) > limit:
                raise ValueError("photo size limit")
            return url, mime, data
    raise ValueError("too many redirects")

class Scripts(HTMLParser):
    def __init__(self):
        super().__init__()
        self.active = False
        self.parts = []
        self.docs = []
    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "script":
            self.active = a.get("type") in ("application/json","application/ld+json") or a.get("id") in ("__UNIVERSAL_DATA_FOR_REHYDRATION__","SIGI_STATE")
            self.parts = []
    def handle_data(self, data):
        if self.active:
            self.parts.append(data)
    def handle_endtag(self, tag):
        if tag == "script" and self.active:
            self.active = False
            try:
                self.docs.append(json.loads("".join(self.parts)))
            except (ValueError, RecursionError):
                pass

def photo_urls(html, final_url, platform):
    """Require matching post identity; do not download thumbnails or unrelated feed items."""
    pattern = r"/photo/(\d+)(?:/|$)" if platform == "TikTok" else r"/p/([A-Za-z0-9_-]+)(?:/|$)"
    match = re.search(pattern, urlsplit(final_url).path)
    if not match:
        return []
    ident = match.group(1)
    parser = Scripts()
    parser.feed(html)
    stack = list(parser.docs)
    groups = []
    def first_valid(values):
        if isinstance(values, str):
            values = [values]
        return next((u for u in values if isinstance(u,str) and allowed(u,platform,True)), None) if isinstance(values,list) else None
    while stack:
        node = stack.pop()
        if isinstance(node, list):
            stack.extend(node)
        elif isinstance(node, dict):
            urls = []
            if platform == "TikTok" and str(node.get("id") or node.get("itemId") or node.get("aweme_id") or "") == ident:
                post = node.get("imagePost") or node.get("image_post_info")
                if isinstance(post,dict) and isinstance(post.get("images"),list):
                    for item in post["images"]:
                        if not isinstance(item,dict):
                            continue
                        display = item.get("imageURL") or item.get("displayImage") or item.get("display_image") or item
                        if isinstance(display,dict):
                            u = first_valid(display.get("urlList") or display.get("UrlList") or display.get("url_list"))
                            if u:
                                urls.append(u)
            if platform == "Instagram" and (node.get("shortcode") == ident or node.get("code") == ident):
                if node.get("is_video") is True or node.get("media_type") == 2:
                    continue
                sidecar = node.get("edge_sidecar_to_children")
                edges = sidecar.get("edges",[]) if isinstance(sidecar,dict) else []
                children = [e.get("node",{}) for e in edges if isinstance(e,dict)] or node.get("carousel_media") or [node]
                if isinstance(children,list):
                    for child in children:
                        if not isinstance(child,dict) or child.get("is_video") is True or child.get("media_type") == 2 or child.get("video_url"):
                            continue
                        u = first_valid(child.get("display_url"))
                        if not u:
                            versions = child.get("image_versions2")
                            candidates = versions.get("candidates",[]) if isinstance(versions,dict) else []
                            u = first_valid([c.get("url") for c in candidates if isinstance(c,dict)])
                        if u:
                            urls.append(u)
            if urls:
                group = list(dict.fromkeys(urls))
                if group not in groups:
                    groups.append(group)
            stack.extend(v for v in node.values() if isinstance(v,(dict,list)))
    return groups[0][:MAX_PHOTOS] if len(groups)==1 else []

class PublicGallery(HTMLParser):
    """Only collect images inside an explicitly labelled public slideshow."""
    def __init__(self):
        super().__init__()
        self.stack = []
        self.groups = []
    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        marker = (a.get("data-e2e") or "").lower()
        group = self.stack[-1][1] if self.stack else None
        if marker in ("photo-mode", "photo-carousel", "photo-mode-container", "image-post"):
            if group is None:
                group = []
                self.groups.append(group)
        if tag == "img" and group is not None:
            link = a.get("src") or a.get("data-src")
            if link and allowed(link, "TikTok", True) and link not in group:
                group.append(link)
        if tag not in ("img","meta","link","input","br","hr","source","area","base","col","embed","param","track","wbr"):
            self.stack.append((tag,group))
    def handle_endtag(self, tag):
        for i in range(len(self.stack)-1,-1,-1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                break

def gallery_urls(html, final_url):
    if not is_photo_post(final_url, "TikTok"):
        return []
    parser = PublicGallery()
    parser.feed(html)
    groups = [g for g in parser.groups if g]
    return groups[0][:MAX_PHOTOS] if len(groups)==1 else []

def is_photo_post(url, platform):
    return platform == "TikTok" and bool(re.search(r"/photo/\d+(?:/|$)", urlsplit(url).path))

class PhotoUnavailable(ValueError):
    """The resolved URL is a photo post, but its public images are unavailable."""


def download_public_photos(url, platform, directory):
    final, mime, data = fetch(url, platform, PAGE_LIMIT)
    if mime not in ("text/html","application/xhtml+xml"):
        if is_photo_post(final, platform):
            raise PhotoUnavailable("photo page unavailable")
        return []
    urls = photo_urls(data.decode("utf-8","replace"), final, platform)
    if is_photo_post(final, platform) and not urls:
        urls = gallery_urls(data.decode("utf-8","replace"), final)
    if is_photo_post(final, platform) and not urls and os.getenv("ENABLE_RENDERED_PHOTOS") == "1":
        from rendered_photos import rendered_photo_urls
        try:
            urls = rendered_photo_urls(final, allowed, MAX_PHOTOS)
        except Exception:
            raise PhotoUnavailable("rendered public gallery unavailable") from None
    if is_photo_post(final, platform) and not urls:
        raise PhotoUnavailable("public photo metadata unavailable")
    paths = []
    total = 0
    for index, link in enumerate(urls,1):
        _, mime, data = fetch(link, platform, MAX_IMAGE_BYTES, media=True)
        ext = {"image/jpeg":".jpg","image/png":".png","image/webp":".webp"}.get(mime)
        valid = (mime=="image/jpeg" and data.startswith(b"\xff\xd8\xff")) or (mime=="image/png" and data.startswith(b"\x89PNG\r\n\x1a\n")) or (mime=="image/webp" and data.startswith(b"RIFF") and data[8:12]==b"WEBP")
        if not ext or not valid or total+len(data)>MAX_TOTAL_BYTES:
            raise ValueError("unsupported photo or size limit")
        total += len(data)
        path = directory / ("photo-%02d"%index + ext)
        path.write_bytes(data)
        paths.append(path)
    return paths
