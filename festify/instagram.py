"""Collect poster images + captions from Instagram links, image files and folders."""
from __future__ import annotations

import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

import requests

IMG_EXT = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
IG_RE = re.compile(r"instagram\.com/(?:[\w.]+/)?(?:p|reel|reels|tv)/([\w-]+)", re.I)


_warned_session = False


class IGFetchError(Exception):
    pass


@dataclass
class PostInput:
    label: str
    images: list[Path] = field(default_factory=list)
    caption: str = ""
    handles: list[str] = field(default_factory=list)  # tagged / mentioned @handles


def fetch_instagram(url: str, ig_username: str = "") -> PostInput:
    """Download a post with instaloader. If the saved login fails (expired, or the account is flagged by
    Instagram), try once more without it: public posts are readable anonymously."""
    try:
        return _fetch_instagram(url, ig_username)
    except IGFetchError:
        if not ig_username:
            raise
        return _fetch_instagram(url, "")


def _fetch_instagram(url: str, ig_username: str = "") -> PostInput:
    m = IG_RE.search(url)
    if not m:
        raise IGFetchError(f"Not a recognizable Instagram post/reel URL: {url}")
    shortcode = m.group(1)
    hint = "Instagram often blocks this. Take screenshots of the post slides instead and pass the image files (or a folder)."
    try:
        import instaloader

        loader = instaloader.Instaloader(download_videos=False, save_metadata=False, quiet=True,
                                       max_connection_attempts=1)
        if ig_username:
            try:
                loader.load_session_from_file(ig_username)
            except FileNotFoundError:
                global _warned_session
                if not _warned_session:
                    _warned_session = True
                    print(f"Note: no saved Instagram session for '{ig_username}' (run `instaloader -l {ig_username}` "
                          f"to create one). Trying anonymously.")
        post = instaloader.Post.from_shortcode(loader.context, shortcode)
        urls = [n.display_url for n in post.get_sidecar_nodes()] if post.typename == "GraphSidecar" else [post.url]
        tmp = Path(tempfile.mkdtemp(prefix="festify_ig_"))
        paths = []
        for i, u in enumerate(urls):
            r = requests.get(u, timeout=30)
            r.raise_for_status()
            p = tmp / f"{shortcode}_{i}.jpg"
            p.write_bytes(r.content)
            paths.append(p)
        # the poster's own account is often one of the bands (it posts its own show)
        handles = list(dict.fromkeys([*post.tagged_users, *post.caption_mentions, post.owner_username]))
        return PostInput(label=url, images=paths, caption=post.caption or "", handles=handles)
    except IGFetchError:
        raise
    except Exception as e:  # instaloader raises many exception types for blocks/login walls
        raise IGFetchError(f"Could not fetch {url} ({type(e).__name__}: {e}). {hint}")


NOT_HANDLES = {"p", "reel", "reels", "tv", "explore", "accounts", "popular", "about", "legal", "direct", "stories"}


def fetch_via_embed(url: str, tavily_key: str) -> PostInput:
    """Fallback when Instagram blocks direct post downloads: read the post's official embed page
    (instagram.com/p/<code>/embed/captioned/, the version websites embed) through Tavily's page reader.
    It has the caption, the posting/tagged accounts and the poster image (first slide only)."""
    m = IG_RE.search(url)
    if not (m and tavily_key):
        raise IGFetchError("no fallback available")
    code = m.group(1)
    try:
        r = requests.post("https://api.tavily.com/extract", timeout=120,
                          headers={"Authorization": f"Bearer {tavily_key}"},
                          json={"urls": [f"https://www.instagram.com/p/{code}/embed/captioned/"],
                                "extract_depth": "advanced", "include_images": True})
        res = (r.json().get("results") or [None])[0] if r.status_code == 200 else None
    except (requests.RequestException, ValueError) as e:
        raise IGFetchError(f"embed fallback failed ({type(e).__name__})")
    if not res:
        raise IGFetchError("embed fallback returned nothing")
    raw = res.get("raw_content") or ""
    # main post image(s): post media ("-15/") at full size, not profile pictures or "more posts" thumbnails
    imgs = [u for u in res.get("images") or [] if "cdninstagram.com" in u and "-15/" in u
            and not re.search(r"[sp]\d{2,3}x\d{2,3}", u)]
    if not imgs:
        raise IGFetchError("embed fallback found no image")
    tmp = Path(tempfile.mkdtemp(prefix="festify_ig_"))
    paths = []
    for i, u in enumerate(imgs[:4]):
        try:
            b = requests.get(u, timeout=30)
            if b.status_code == 200 and b.headers.get("content-type", "").startswith("image/"):
                p = tmp / f"{code}_{i}.jpg"
                p.write_bytes(b.content)
                paths.append(p)
        except requests.RequestException:
            pass
    if not paths:
        raise IGFetchError("embed fallback couldn't download the image")
    handles = [h for h in re.findall(r"instagram\.com/([\w.]+)/?\?utm_source=ig_embed", raw) if h.lower() not in NOT_HANDLES]
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", raw)              # drop image markdown
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)          # keep link text, drop URLs
    caption = re.sub(r"\n{3,}", "\n\n", text).strip()[:4000]
    handles += re.findall(r"@([\w.]{2,30})", caption)
    return PostInput(label=url, images=paths, caption=caption, handles=list(dict.fromkeys(handles)))


def images_in(path: Path) -> list[Path]:
    if path.is_dir():
        return sorted(p for p in path.iterdir() if p.suffix.lower() in IMG_EXT)
    return [path] if path.suffix.lower() in IMG_EXT else []


def collect_inputs(inputs: list[str], ig_username: str = "", warn=print, tavily_key: str = "") -> list[PostInput]:
    """URLs -> one post each; folders -> one post each; loose image files -> one shared post.
    If Instagram blocks a post download and a Tavily key is set, the post's embed page is read instead."""
    posts: list[PostInput] = []
    loose: list[Path] = []
    for item in inputs:
        if item.lower().startswith(("http://", "https://")) or "instagram.com" in item.lower():
            try:
                posts.append(fetch_instagram(item, ig_username))
            except IGFetchError as e:
                if tavily_key:
                    try:
                        posts.append(fetch_via_embed(item, tavily_key))
                        warn("  (Instagram blocked the download; read the post's embed page instead)")
                        continue
                    except IGFetchError as e2:
                        warn(f"! {e}  Fallback: {e2}.")
                        continue
                warn(f"! {e}")
            continue
        p = Path(item)
        if not p.exists():
            warn(f"! Not found: {item}")
        elif p.is_dir():
            imgs = images_in(p)
            if imgs:
                posts.append(PostInput(label=str(p), images=imgs))
            else:
                warn(f"! No images in folder: {item}")
        else:
            imgs = images_in(p)
            if imgs:
                loose.extend(imgs)
            else:
                warn(f"! Not an image: {item}")
    if loose:
        posts.append(PostInput(label="screenshots", images=loose))
    return posts
