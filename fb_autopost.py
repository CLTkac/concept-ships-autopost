#!/usr/bin/env python3
"""
Concept Ships -> Facebook Page autoposter.

Each run picks the next unposted post(s) from the live Concept Ships site
(www.conceptships.org/search.json), builds a caption from Igor's own words plus
a link to the website post, posts the images to the Facebook Page feed and Story
(and, if turned on, to Instagram's feed and Story) through Meta's Graph API, and
records what was posted in state/posted.json so nothing is posted twice.

Run modes
  python fb_autopost.py --dry-run          preview captions + images, posts nothing
  python fb_autopost.py --check            confirm the Page token works
  python fb_autopost.py                    post `posts_per_run` posts (from config.yaml)
  python fb_autopost.py --count 2          post 2 posts this run

Secrets come from environment variables (set as GitHub Actions secrets):
  FB_PAGE_ID      the numeric ID of the new Concept Ships Facebook Page
  FB_PAGE_TOKEN   a long-lived Page access token for that Page
"""

import argparse
import csv
import datetime as dt
import html
import io
import json
import os
import random
import re
import sys
import time
from pathlib import Path

import requests
import yaml
from zoneinfo import ZoneInfo
from PIL import Image, ImageFilter, ImageOps

HERE = Path(__file__).resolve().parent
CONFIG_PATH = HERE / "config.yaml"
STATE_PATH = HERE / "state" / "posted.json"
ARTISTS_PATH = HERE / "artists.csv"  # artist page -> Instagram handle
OUT_DIR = HERE / "out"  # dry-run previews and the daily Story kit

USER_AGENT = "ConceptShipsAutoposter/1.0 (+https://www.conceptships.org/)"
MAX_UPLOAD_BYTES = 9_500_000  # Facebook's photo limit is 10 MB


# ---------------------------------------------------------------- helpers

def log(msg):
    print(msg, flush=True)


def load_config():
    with open(CONFIG_PATH, encoding="utf-8") as f:
        return yaml.safe_load(f)


def load_state():
    if STATE_PATH.exists():
        with open(STATE_PATH, encoding="utf-8") as f:
            return json.load(f)
    return {"posted": []}


def save_state(state):
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)
        f.write("\n")


def http_get(session, url, **kw):
    """GET with a few retries for flaky connections."""
    last = None
    for attempt in range(4):
        try:
            r = session.get(url, timeout=60, **kw)
            if r.status_code == 200:
                return r
            last = RuntimeError(f"HTTP {r.status_code} for {url}")
            if r.status_code in (404, 410):
                break
        except requests.RequestException as e:
            last = e
        time.sleep(2 * (attempt + 1))
    raise last


# ---------------------------------------------------------------- site data

BROWSER_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/131.0 Safari/537.36",
    "Accept": "application/json,text/html;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}


def describe_response(r):
    body = r.content[:400].decode("utf-8", errors="replace").replace("\n", " ")
    keep = ("content-type", "server", "content-length", "location", "set-cookie", "x-")
    hdrs = {k: v for k, v in r.headers.items() if k.lower().startswith(keep)}
    return f"HTTP {r.status_code} from {r.url}\n  headers: {hdrs}\n  first bytes: {body}"


def fetch_index(session, site):
    """search.json rows: [title, path, 'YYYY-MM-DD', thumbnail, searchable text]."""
    url = site + "/search.json"
    r = http_get(session, url)
    try:
        rows = r.json()
    except ValueError:
        log("The website did not send the post list. What it sent instead:")
        log("  " + describe_response(r))
        log("Retrying once with ordinary browser headers...")
        session.headers.update(BROWSER_HEADERS)
        r = http_get(session, url)
        try:
            rows = r.json()
            log("  That worked.")
        except ValueError:
            log("  Still blocked: " + describe_response(r))
            raise RuntimeError(
                "conceptships.org is refusing requests from GitHub's servers (see above). "
                "The website's host or firewall needs to allow them.") from None
    posts = []
    for row in rows:
        title, path, date = row[0], row[1], row[2]
        thumb = row[3] if len(row) > 3 else ""
        posts.append({"title": re.sub(r"\s+", " ", title).strip(), "path": path, "date": date, "thumb": thumb})
    return posts


_URL_RE = re.compile(
    r"(https?://\S+|www\.\S+|\b[\w-]+(?:\.[\w-]+)*\.(?:com|net|org|io|co|uk|de|fr|ru|me|info|tv|art|blogspot\.com)\b\S*)",
    re.I,
)


def strip_links(text):
    """Remove anything that looks like a web address. Facebook can turn a typed
    domain into a link, and Page links in posts/comments count toward the
    monthly link limit."""
    new = _URL_RE.sub("", text)
    if new != text:
        new = re.sub(r"\s+([.,!?;:])", r"\1", new)
        new = re.sub(r"\s{2,}", " ", new)
        new = new.strip(" ,-–—|")
        if re.fullmatch(r"[\W_]*", new):
            new = ""
    return new.strip()


def clean_text(raw_html):
    t = re.sub(r"(?i)<br\s*/?>", "\n", raw_html)
    t = re.sub(r"<[^>]*>", " ", t)
    t = re.sub(r"</?\w*$", " ", t)  # stray half tags like "</object"
    t = html.unescape(t)
    t = re.sub(r"</?[A-Za-z][A-Za-z0-9]*[^<>\s]*>?", " ", t)  # leftover escaped tags
    t = re.sub(r"[\u200b\u200c\u200d\u2060\ufeff]", "", t)  # invisible characters
    t = re.sub(r"[ \t ]+", " ", t)
    t = re.sub(r"\s*\n\s*", "\n", t).strip()
    # keep it to plain paragraphs
    lines = [ln.strip() for ln in t.split("\n") if ln.strip()]
    return " ".join(lines)


def parse_post(session, site, post):
    page = http_get(session, site + post["path"]).content.decode("utf-8", errors="replace")
    m = re.search(r'<div class="post-body">(.*?)</div>\s*<footer', page, re.S)
    body = m.group(1) if m else ""

    images = []
    for tag in re.findall(r"<img\b[^>]*>", body):
        full = re.search(r'data-full="([^"]+)"', tag)
        src = re.search(r'\ssrc="([^"]+)"', tag)
        u = (full or src).group(1) if (full or src) else None
        if not u:
            continue
        if u.startswith("/"):
            u = site + u
        if u not in images:
            images.append(u)
    if not images:
        og = re.search(r'property="og:image" content="([^"]+)"', page)
        if og:
            images.append(og.group(1))

    story = strip_links(clean_text(body))
    # artist links (ArtStation etc.) are not put in the caption; kept for the Story kit
    artist_links = re.findall(r'<a\s[^>]*href="(https?://(?:www\.)?artstation\.com/[^"]+)"', body)

    a = re.search(r"<article\b.*?</article>", page, re.S)
    article = a.group(0) if a else body
    slugs = []
    for sl in re.findall(r'href="/artists/([^"/]+)\.html"', article):
        if sl not in slugs:
            slugs.append(sl)

    return {
        **post,
        "url": site + post["path"],
        "images": images,
        "story": story,
        "artist_links": artist_links,
        "artist_pages": slugs,
    }


def load_artist_handles():
    """artists.csv columns: artist_page, name, instagram, source. Blank instagram = no tag."""
    handles = {}
    if ARTISTS_PATH.exists():
        with open(ARTISTS_PATH, encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                h = (row.get("instagram") or "").strip().lstrip("@")
                if h and row.get("artist_page"):
                    handles[row["artist_page"].strip()] = h
    return handles


def instagram_tags(post, handles, limit=5):
    tags = []
    for sl in post.get("artist_pages", []):
        h = handles.get(sl)
        if h and h not in tags:
            tags.append(h)
    return tags[:limit]


def artist_from_title(title):
    m = re.search(r"\bby\s+(.+)$", title, re.I)
    return m.group(1).strip() if m else ""


# ---------------------------------------------------------------- choosing posts

def choose_posts(cfg, index, state, count):
    done = {p["path"] for p in state.get("posted", [])}
    done |= {p["path"] for p in state.get("skipped", [])}
    skip_words = [w.lower() for w in cfg.get("skip_title_contains", [])]
    skip_paths = set(cfg.get("skip_paths", []))
    pool = [
        p for p in index
        if p["path"] not in done
        and p["path"] not in skip_paths
        and not any(w in p["title"].lower() for w in skip_words)
    ]
    order = cfg.get("order", "newest")
    if order == "oldest":
        pool.sort(key=lambda p: p["date"])
    elif order == "random":
        rnd = random.Random(cfg.get("random_seed", 1724))  # stable order between runs
        rnd.shuffle(pool)
    else:  # newest
        pool.sort(key=lambda p: p["date"], reverse=True)
    return apply_themed_days(cfg, pool, state), count


def local_now(cfg):
    fake = os.environ.get("AUTOPOST_TODAY")  # for testing: YYYY-MM-DD
    tz = ZoneInfo(cfg.get("timezone", "America/Denver"))
    if fake:
        return dt.datetime.fromisoformat(fake).replace(hour=12, tzinfo=tz)
    return dt.datetime.now(tz)


def apply_themed_days(cfg, pool, state):
    """Posts like "STAR WARS Saturday" only go out on their day. On that day the
    first run(s) post them first, up to per_day; every other day they're held back."""
    themes = cfg.get("themed_days") or []
    if not themes:
        return pool
    now = local_now(cfg)
    tz = now.tzinfo

    def theme_of(title):
        for t in themes:
            if t["title_contains"].lower() in title.lower():
                return t
        return None

    def posted_today(t):
        n = 0
        for r in state.get("posted", []):
            if theme_of(r.get("title", "")) is t and r.get("posted_at"):
                when = dt.datetime.fromisoformat(r["posted_at"]).astimezone(tz)
                n += when.date() == now.date()
        return n

    first = []
    for t in themes:
        if t["day"].strip().lower() == now.strftime("%A").lower():
            left = int(t.get("per_day", 1)) - posted_today(t)
            if left > 0:
                first += [p for p in pool if theme_of(p["title"]) is t][:left]
    rest = [p for p in pool if theme_of(p["title"]) is None]
    return first + rest


# ---------------------------------------------------------------- captions

LINK_TOKEN = "\u0000LINK\u0000"
TAGS_TOKEN = "\u0000TAGS\u0000"


def build_caption(cfg, post, include_link=False, platform="facebook"):
    date = dt.date.fromisoformat(post["date"])
    story = post["story"]
    norm = lambda x: re.sub(r"[\W_]+", " ", x).strip().lower()
    if norm(story) and (norm(story) in norm(post["title"]) or norm(post["title"]) == norm(story)):
        story = ""
    max_story = int(cfg.get("max_story_chars", 600))
    if platform == "instagram":
        max_story = min(max_story, 1500)
    if len(story) > max_story:
        story = story[:max_story].rsplit(" ", 1)[0] + "…"
    values = {
        "title": post["title"],
        "story": story,
        "artist": artist_from_title(post["title"]),
        "month_year": date.strftime("%B %Y"),
        "year": date.year,
        "hashtags": " ".join(cfg.get("hashtags", [])[:30]),
        "link_line": LINK_TOKEN if include_link else "",
        "artist_tags": TAGS_TOKEN if post.get("ig_tags") else "",
    }
    if platform == "instagram":
        template = cfg.get("instagram", {}).get("caption_template") or cfg["caption_template"]
    else:
        template = cfg["caption_template"]
    out = []
    for line in template.split("\n"):
        # drop template lines whose placeholders came out empty
        names = re.findall(r"{(\w+)}", line)
        if names and all(not str(values.get(n, "")).strip() for n in names):
            continue
        out.append(line.format(**values))
    caption = "\n".join(out)
    caption = re.sub(r"\n{3,}", "\n\n", caption).strip()
    # strip any typed web addresses, then put the one intended link back in
    caption = strip_links_keep_lines(caption)
    caption = caption.replace(TAGS_TOKEN, " ".join("@" + h for h in post.get("ig_tags", [])))
    if include_link:
        caption = caption.replace(LINK_TOKEN, cfg.get("link_line", "Full post: {url}").format(url=post["url"]))
    if platform == "instagram":
        caption = caption[:2200]
    return caption


def strip_links_keep_lines(caption):
    return "\n".join(strip_links(ln) if _URL_RE.search(ln) else ln for ln in caption.split("\n"))


def link_allowed(cfg, state):
    """Captions carry the website link unless Facebook refused a link post this month."""
    if not cfg.get("link_in_caption", True):
        return False
    return state.get("link_blocked_month") != dt.date.today().strftime("%Y-%m")


# ---------------------------------------------------------------- images

def fetch_jpeg(session, url):
    """Download an image and return JPEG bytes Facebook will accept
    (the site serves .webp, which Facebook's photo upload does not list)."""
    raw = http_get(session, url).content
    img = Image.open(io.BytesIO(raw))
    try:
        img.seek(0)  # first frame of animated GIFs
    except EOFError:
        pass
    img = ImageOps.exif_transpose(img)
    if img.mode not in ("RGB", "L"):
        bg = Image.new("RGB", img.size, (0, 0, 0))
        rgba = img.convert("RGBA")
        bg.paste(rgba, mask=rgba.split()[-1])
        img = bg
    img = img.convert("RGB")
    longest = max(img.size)
    if longest > 2048:
        scale = 2048 / longest
        img = img.resize((round(img.width * scale), round(img.height * scale)), Image.LANCZOS)
    for q in (92, 85, 78, 70):
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=q, optimize=True)
        if buf.tell() <= MAX_UPLOAD_BYTES:
            return buf.getvalue(), img
    return buf.getvalue(), img


def story_card(img):
    """9:16 Story image: the artwork centered over a blurred, darkened copy of itself."""
    W, H = 1080, 1920
    bg = ImageOps.fit(img, (W, H), Image.LANCZOS).filter(ImageFilter.GaussianBlur(40))
    bg = Image.blend(bg, Image.new("RGB", (W, H), (0, 0, 0)), 0.45)
    art = img.copy()
    art.thumbnail((W - 80, H - 400), Image.LANCZOS)
    bg.paste(art, ((W - art.width) // 2, (H - art.height) // 2))
    buf = io.BytesIO()
    bg.save(buf, "JPEG", quality=90, optimize=True)
    return buf.getvalue()


def clamp_ratio(w, h):
    """Instagram feed images must be between 4:5 (portrait) and 1.91:1 (landscape)."""
    return min(max(w / h, 0.8), 1.91)


def ig_fit(img, ratio):
    """Pad (never crop) the artwork to an exact aspect ratio over a blurred copy of itself."""
    W = min(1440, max(img.width, 1080))
    H = round(W / ratio)
    bg = ImageOps.fit(img, (W, H), Image.LANCZOS).filter(ImageFilter.GaussianBlur(40))
    bg = Image.blend(bg, Image.new("RGB", (W, H), (0, 0, 0)), 0.45)
    art = img.copy()
    scale = min(W / art.width, H / art.height)
    art = art.resize((max(1, round(art.width * scale)), max(1, round(art.height * scale))), Image.LANCZOS)
    bg.paste(art, ((W - art.width) // 2, (H - art.height) // 2))
    buf = io.BytesIO()
    for q in (90, 82, 75):
        buf = io.BytesIO()
        bg.save(buf, "JPEG", quality=q, optimize=True)
        if buf.tell() <= 7_500_000:  # Instagram's limit is 8 MB
            break
    return buf.getvalue()


# ---------------------------------------------------------------- Facebook

class FacebookError(RuntimeError):
    def __init__(self, msg, code=None):
        super().__init__(msg)
        self.code = code


class Facebook:
    def __init__(self, page_id, token, version, base="https://graph.facebook.com"):
        self.page_id = page_id
        self.token = token
        self.base = f"{base.rstrip('/')}/{version}"
        self.s = requests.Session()

    def _call(self, method, path, data=None, files=None):
        data = dict(data or {})
        data["access_token"] = self.token
        url = f"{self.base}/{path.lstrip('/')}"
        if method == "GET":
            r = self.s.get(url, params=data, timeout=120)
        else:
            r = self.s.post(url, data=data, files=files, timeout=300)
        try:
            body = r.json()
        except ValueError:
            body = {"raw": r.text[:500]}
        if r.status_code != 200 or "error" in body:
            err = body.get("error", body)
            code = err.get("code") if isinstance(err, dict) else None
            sub = err.get("error_subcode") if isinstance(err, dict) else None
            extra = ""
            if isinstance(err, dict):
                for k in ("error_user_title", "error_user_msg"):
                    if err.get(k):
                        extra += f" | {err[k]}"
            raise FacebookError(
                f"{method} {path} failed (HTTP {r.status_code}): "
                f"{err.get('message', err) if isinstance(err, dict) else err} "
                f"[code {code if code is not None else '?'}"
                f"{', subcode ' + str(sub) if sub else ''}]{extra}", code)
        return body

    def check(self):
        page = self._call("GET", self.page_id, {"fields": "id,name"})
        return page

    def upload_photo(self, jpeg_bytes, published, caption=None):
        data = {"published": "true" if published else "false"}
        if caption:
            data["caption"] = caption
        files = {"source": ("image.jpg", jpeg_bytes, "image/jpeg")}
        return self._call("POST", f"{self.page_id}/photos", data, files)

    def post_multi(self, photo_ids, message):
        data = {"message": message}
        for i, pid in enumerate(photo_ids):
            data[f"attached_media[{i}]"] = json.dumps({"media_fbid": pid})
        return self._call("POST", f"{self.page_id}/feed", data)

    def post_photo_story(self, jpeg_bytes):
        up = self.upload_photo(jpeg_bytes, published=False)
        return self._call("POST", f"{self.page_id}/photo_stories", {"photo_id": up["id"]})

    def host_image(self, jpeg_bytes):
        """Instagram fetches images from a public URL. Upload the JPEG to the Page as an
        unpublished photo (it doesn't appear on the Page) and hand Instagram its URL."""
        up = self.upload_photo(jpeg_bytes, published=False)
        info = self._call("GET", up["id"], {"fields": "images"})
        best = max(info.get("images", []), key=lambda i: i.get("width", 0), default=None)
        if not best or not best.get("source"):
            raise FacebookError("could not get a public URL for the uploaded photo")
        return best["source"]

    # ---- Instagram (Instagram API with Facebook Login: uses the same Page token)

    def instagram_id(self):
        r = self._call("GET", self.page_id, {"fields": "instagram_business_account{id,username}"})
        acct = r.get("instagram_business_account")
        if not acct:
            raise FacebookError("no Instagram professional account is connected to this Page")
        return acct["id"], acct.get("username", "")

    def _ig_wait(self, container_id, tries=20):
        for _ in range(tries):
            st = self._call("GET", container_id, {"fields": "status_code"}).get("status_code")
            if st in ("FINISHED", None):
                return
            if st in ("ERROR", "EXPIRED"):
                raise FacebookError(f"Instagram couldn't process the media (status {st})")
            time.sleep(3)
        raise FacebookError("Instagram media still processing after a minute")

    def _ig_publish_container(self, ig_id, creation_id):
        """Instagram sometimes answers 'resource does not exist' (code 24) or 'not ready'
        (9007) for a container that is fine a moment later. Meta's advice: try again
        within 30 seconds to 2 minutes."""
        for attempt in range(4):
            try:
                return self._call("POST", f"{ig_id}/media_publish", {"creation_id": creation_id})
            except FacebookError as e:
                if e.code not in (24, 9007) or attempt == 3:
                    raise
                wait = self.retry_wait * (attempt + 1)
                log(f"    Instagram not ready yet (code {e.code}); trying again in {wait}s")
                time.sleep(wait)

    retry_wait = 30

    def ig_publish(self, ig_id, image_urls, caption, tags=None):
        """tags: Instagram usernames to tag on the first image."""
        tag_json = json.dumps([{"username": h, "x": 0.5, "y": 0.5} for h in (tags or [])])

        def container(data, tagged):
            if tagged and tags:
                try:
                    return self._call("POST", f"{ig_id}/media", {**data, "user_tags": tag_json})
                except FacebookError as e:
                    log(f"    Instagram wouldn't accept the artist tag ({e}); posting without the photo tag")
            return self._call("POST", f"{ig_id}/media", data)

        if len(image_urls) == 1:
            c = container({"image_url": image_urls[0], "caption": caption}, True)
        else:
            kids = [container({"image_url": u, "is_carousel_item": "true"}, i == 0)["id"]
                    for i, u in enumerate(image_urls)]
            for k in kids:
                self._ig_wait(k)
            c = self._call("POST", f"{ig_id}/media",
                           {"media_type": "CAROUSEL", "children": ",".join(kids), "caption": caption})
        self._ig_wait(c["id"])
        return self._ig_publish_container(ig_id, c["id"])

    def ig_story(self, ig_id, image_url):
        c = self._call("POST", f"{ig_id}/media", {"image_url": image_url, "media_type": "STORIES"})
        self._ig_wait(c["id"])
        return self._ig_publish_container(ig_id, c["id"])


# ---------------------------------------------------------------- main flow

def publish_one(cfg, session, fb, post, dry_run, kit_dir, state):
    """Post one website post to the Facebook feed and Facebook Story.
    Instagram has its own queue (see publish_instagram)."""
    max_images = max(1, min(int(cfg.get("max_images_per_post", 4)), 10))
    use_link = link_allowed(cfg, state)
    caption = build_caption(cfg, post, include_link=use_link)
    imgs = post["images"][:max_images]

    log("\n" + "=" * 70)
    log(f"{post['date']}  {post['title']}")
    log(f"site post: {post['url']}")
    log(f"images: {len(imgs)} of {len(post['images'])}")
    log("-" * 70)
    log(caption)
    log("-" * 70)

    jpegs, pil_imgs = [], []
    for u in imgs:
        try:
            b, im = fetch_jpeg(session, u)
            jpegs.append(b)
            pil_imgs.append(im)
        except Exception as e:  # a missing image shouldn't sink the whole post
            log(f"  skipped image {u}: {e}")
    if not jpegs:
        raise RuntimeError("no usable images")

    n_story = max(1, int(cfg.get("max_story_images", 4)))
    cards = [story_card(im) for im in pil_imgs[:n_story]]
    card = cards[0]
    slug = post["path"].strip("/").replace("/", "_").removesuffix(".html")
    if cfg.get("story_kit", False):
        kit_dir.mkdir(parents=True, exist_ok=True)
        for i, c in enumerate(cards, 1):
            (kit_dir / f"{slug}_story_{i}.jpg").write_bytes(c)

    result = {"path": post["path"], "title": post["title"],
              "posted_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")}

    if dry_run:
        prev = OUT_DIR / "preview"
        prev.mkdir(parents=True, exist_ok=True)
        for i, b in enumerate(jpegs, 1):
            (prev / f"{slug}_{i}.jpg").write_bytes(b)
        for i, c in enumerate(cards, 1):
            (prev / f"{slug}_story_{i}.jpg").write_bytes(c)
        (prev / f"{slug}_caption.txt").write_text(caption, encoding="utf-8")
        log(f"  dry run: nothing posted. Preview saved in {prev}")
        return result

    # ---- Facebook feed post (retry once without the link if Facebook refuses it)
    def feed(cap):
        if len(jpegs) == 1:
            r = fb.upload_photo(jpegs[0], published=True, caption=cap)
            return r.get("post_id") or r.get("id")
        if not hasattr(feed, "ids"):
            feed.ids = [fb.upload_photo(b, published=False)["id"] for b in jpegs]
        return fb.post_multi(feed.ids, cap).get("id")

    try:
        result["post_id"] = feed(caption)
        result["link"] = use_link
    except FacebookError as e:
        if not use_link:
            raise
        log(f"  Facebook refused the post with a link ({e}). Retrying without the link.")
        result["post_id"] = feed(build_caption(cfg, post, include_link=False))
        result["link"] = False
        state["link_blocked_month"] = dt.date.today().strftime("%Y-%m")
        log("  Posted without the link. Links are switched off for the rest of this month.")
    log(f"  Facebook post: {result['post_id']}")

    # ---- Facebook Story (the API publishes the image only; no link or tap-through)
    if cfg.get("post_story", True):
        ids = []
        for i, c in enumerate(cards, 1):
            try:
                sres = fb.post_photo_story(c)
                ids.append(sres.get("post_id") or sres.get("id"))
                log(f"  Facebook Story {i} of {len(cards)}: {ids[-1]}")
            except FacebookError as e:
                result["story_error"] = str(e)[:300]
                log(f"  Facebook Story {i} failed (feed post is fine): {e}")
                break
        result["story_ids"] = ids

    return result


# ---------------------------------------------------------------- Instagram queue

LIMIT_CODES = (4, 9, 17, 32, 613)


def ig_queue(cfg, state):
    """Posts that went to Facebook but not (yet) to Instagram, oldest first."""
    skip = set(cfg.get("instagram", {}).get("skip_paths") or [])
    give_up = int(cfg.get("instagram", {}).get("give_up_after_attempts", 3))
    return [r for r in state.get("posted", [])
            if not r.get("ig_post_id") and r["path"] not in skip
            and int(r.get("ig_attempts", 0)) < give_up]


def write_ig_backlog(cfg, state, site):
    """state/not-on-instagram.csv: every Facebook post that isn't on Instagram yet."""
    skip = set(cfg.get("instagram", {}).get("skip_paths") or [])
    rows = [r for r in state.get("posted", []) if not r.get("ig_post_id") and r["path"] not in skip]
    with open(STATE_PATH.parent / "not-on-instagram.csv", "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["on_facebook", "title", "website_post", "instagram_attempts", "last_instagram_error"])
        for r in rows:
            w.writerow([(r.get("posted_at") or "")[:10], r["title"], site + r["path"],
                        r.get("ig_attempts", 0), (r.get("ig_error") or "")[:200]])
    return len(rows)


def publish_instagram(cfg, session, fb, ig, entry, index_by_path, site, state, dry_run):
    """Post one earlier Facebook post to Instagram (carousel + Story). Updates `entry`.
    Returns True on success, False on an Instagram error."""
    icfg = cfg.get("instagram", {})
    post = index_by_path.get(entry["path"])
    if not post:
        entry["ig_error"] = "post no longer on the website"
        entry["ig_attempts"] = int(entry.get("ig_attempts", 0)) + 99
        return True
    full = parse_post(session, site, post)
    if icfg.get("tag_artists", True):
        full["ig_tags"] = instagram_tags(full, load_artist_handles())
    caption = build_caption(cfg, full, include_link=False, platform="instagram")
    ig_max = max(1, min(int(icfg.get("max_images_per_post", 4)), 10))
    pil_imgs = []
    for u in full["images"][:ig_max]:
        try:
            pil_imgs.append(fetch_jpeg(session, u)[1])
        except Exception as e:
            log(f"  skipped image {u}: {e}")
    if not pil_imgs:
        entry["ig_error"] = "no usable images"
        entry["ig_attempts"] = int(entry.get("ig_attempts", 0)) + 1
        return False
    ratio = clamp_ratio(*pil_imgs[0].size)
    ig_jpegs = [ig_fit(im, ratio) for im in pil_imgs]
    cards = [story_card(im) for im in pil_imgs[:max(1, int(icfg.get("max_story_images", 1)))]]

    log("\n" + "-" * 70)
    log(f"Instagram: {full['title']} (on Facebook {(entry.get('posted_at') or '')[:10]})")
    log(caption)
    log("-" * 70)
    if dry_run:
        prev = OUT_DIR / "preview"
        prev.mkdir(parents=True, exist_ok=True)
        slug = entry["path"].strip("/").replace("/", "_").removesuffix(".html")
        for i, b in enumerate(ig_jpegs, 1):
            (prev / f"{slug}_instagram_{i}.jpg").write_bytes(b)
        (prev / f"{slug}_instagram_caption.txt").write_text(caption, encoding="utf-8")
        log("  dry run: nothing posted to Instagram.")
        return True

    entry["ig_attempts"] = int(entry.get("ig_attempts", 0)) + 1
    try:
        urls = [fb.host_image(b) for b in ig_jpegs]
        r = fb.ig_publish(ig[0], urls, caption, full.get("ig_tags"))
        entry["ig_post_id"] = r.get("id")
        entry["ig_posted_at"] = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
        entry.pop("ig_error", None)
        tagged = ", ".join("@" + h for h in full.get("ig_tags", [])) or "no artist handle on file"
        log(f"  Instagram post: {entry['ig_post_id']} (tagged: {tagged})")
    except FacebookError as e:
        entry["ig_error"] = str(e)[:400]
        log(f"  INSTAGRAM ERROR (it stays in the Instagram queue): {e}")
        if e.code in LIMIT_CODES:
            entry["ig_attempts"] -= 1  # a block isn't this post's fault
            hours = int(icfg.get("pause_hours_after_limit", 72))
            until = dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=hours)
            state["ig_paused_until"] = until.isoformat(timespec="seconds")
            log(f"  Instagram says it's over a limit. Pausing Instagram for {hours} hours "
                f"(until {until:%Y-%m-%d %H:%M} UTC). Facebook keeps posting.")
        return False

    if icfg.get("post_story", True):
        entry["ig_story_ids"] = []
        gap = int(icfg.get("seconds_between_stories", 15))
        for i, c in enumerate(cards, 1):
            time.sleep(gap)
            try:
                rr = fb.ig_story(ig[0], fb.host_image(c))
                entry["ig_story_ids"].append(rr.get("id"))
                log(f"  Instagram Story {i} of {len(cards)}: {rr.get('id')}")
            except FacebookError as e:
                entry["ig_story_warning"] = str(e)[:300]
                log(f"  Instagram Story {i} skipped (the post itself is fine): {e}")
    return True


def write_kit_index(kit_dir, done_today):
    if not done_today or not kit_dir.exists():
        return
    lines = ["# Story kit", "",
             "Schedule these in Meta Business Suite: Create story, upload the image, "
             "add a Link sticker with the link below.", ""]
    for r in done_today:
        slug = r["path"].strip("/").replace("/", "_").removesuffix(".html")
        lines += [f"## {r['title']}", f"- Image: {slug}_story.jpg",
                  f"- Link sticker URL: https://www.conceptships.org{r['path']}", ""]
    with open(kit_dir / "README.md", "a", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def run_instagram_step(cfg, session, fb, index, site, state, dry_run):
    """One Instagram post per run at most, from the Instagram queue. Returns True on a problem."""
    icfg = cfg.get("instagram", {})
    if not icfg.get("enabled", False):
        return False
    now = dt.datetime.now(dt.timezone.utc)
    paused = state.get("ig_paused_until")
    if paused and dt.datetime.fromisoformat(paused) > now:
        log(f"Instagram is paused until {paused} UTC after a limit error.")
        return False
    state.pop("ig_paused_until", None)
    cap = int(icfg.get("max_posts_per_day", 0) or 0)
    if cap:
        tz = local_now(cfg).tzinfo
        today = local_now(cfg).date()
        n = sum(1 for r in state.get("posted", []) if r.get("ig_post_id")
                and (r.get("ig_posted_at") or r.get("posted_at"))
                and dt.datetime.fromisoformat(r.get("ig_posted_at") or r["posted_at"]).astimezone(tz).date() == today)
        if n >= cap:
            log(f"Instagram already has {n} post(s) today (limit {cap}).")
            return False
    queue = ig_queue(cfg, state)
    if not queue:
        log("Instagram queue is empty.")
        return False
    ig = None
    if not dry_run:
        try:
            ig = fb.instagram_id()
        except FacebookError as e:
            log(f"INSTAGRAM ERROR: {e}")
            return True
    by_path = {p["path"]: p for p in index}
    try:
        ok = publish_instagram(cfg, session, fb, ig, queue[0], by_path, site, state, dry_run)
    except Exception as e:
        queue[0]["ig_error"] = str(e)[:400]
        queue[0]["ig_attempts"] = int(queue[0].get("ig_attempts", 0)) + 1
        log(f"INSTAGRAM ERROR on '{queue[0]['title']}': {e}")
        ok = False
    return not ok


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true", help="preview only, post nothing")
    ap.add_argument("--check", action="store_true", help="confirm the Page token works, then stop")
    ap.add_argument("--count", type=int, default=None, help="posts this run (default: posts_per_run)")
    args = ap.parse_args()

    cfg = load_config()
    dry_run = args.dry_run or str(os.environ.get("DRY_RUN", "")).lower() in ("1", "true", "yes")
    site = cfg.get("site", "https://www.conceptships.org").rstrip("/")

    fb = None
    if not dry_run or args.check:
        page_id = os.environ.get("FB_PAGE_ID", "").strip()
        token = os.environ.get("FB_PAGE_TOKEN", "").strip()
        if not page_id or not token:
            log("Missing FB_PAGE_ID or FB_PAGE_TOKEN. Add them as GitHub secrets (see SETUP.md).")
            return 2
        fb = Facebook(page_id, token, cfg.get("graph_api_version", "v25.0"),
                      os.environ.get("FB_GRAPH_BASE", "https://graph.facebook.com"))
        if args.check:
            try:
                page = fb.check()
            except FacebookError as e:
                log(f"Token check FAILED: {e}\n"
                    "Make a new Page token and update the FB_PAGE_TOKEN secret (SETUP.md, step 4).")
                return 1
            log(f"Token works. Posting as Page: {page.get('name')} ({page.get('id')})")
            if cfg.get("instagram", {}).get("enabled", False):
                try:
                    ig_id, ig_user = fb.instagram_id()
                    log(f"Instagram works too: @{ig_user} ({ig_id})")
                except FacebookError as e:
                    log(f"Instagram check FAILED: {e}\n"
                        "Connect the Instagram account to the Page and add the Instagram "
                        "permissions to the token (SETUP.md, Instagram section).")
                    return 1
            return 0

    if cfg.get("paused", False) and not dry_run:
        log("paused: true in config.yaml, so nothing was posted.")
        return 0

    session = requests.Session()
    session.headers["User-Agent"] = USER_AGENT
    state = load_state()
    index = fetch_index(session, site)
    count = args.count if args.count is not None else int(cfg.get("posts_per_run", 1))
    pool, count = choose_posts(cfg, index, state, count)
    log(f"{len(index)} posts on the site, {len(state['posted'])} already posted, "
        f"{len(pool)} left in the queue. Posting {count} this run{' (dry run)' if dry_run else ''}.")

    kit_dir = OUT_DIR / "story-kit"
    done, failures, fb_error = [], 0, False
    for post in pool:
        if len(done) >= count:
            break
        try:
            full = parse_post(session, site, post)
            if not full["images"]:
                log(f"skip (no images): {post['title']}")
                state.setdefault("skipped", []).append({"path": post["path"], "reason": "no images"})
                continue
            r = publish_one(cfg, session, fb, full, dry_run, kit_dir, state)
            done.append(r)
            if not dry_run:
                state["posted"].append(r)
                save_state(state)  # save after every post so a later failure can't cause repeats
        except FacebookError as e:
            log(f"FACEBOOK ERROR on '{post['title']}': {e}")
            failures += 1
            fb_error = True
            break  # token/permission/limit problems affect every post; stop and report
        except Exception as e:
            log(f"skip '{post['title']}': {e}")
            failures += 1
            if failures >= 3:
                break
        if not dry_run and len(done) < count:
            time.sleep(int(cfg.get("seconds_between_posts", 60)))

    if not dry_run:
        save_state(state)
    write_kit_index(kit_dir, done)
    log(f"\nFacebook: {len(done)} {'previewed' if dry_run else 'posted'}, {failures} problem(s).")

    ig_problem = run_instagram_step(cfg, session, fb, index, site, state, dry_run)
    if not dry_run:
        save_state(state)
        n = write_ig_backlog(cfg, state, site)
        log(f"Instagram backlog: {n} Facebook post(s) not on Instagram yet "
            f"(list: state/not-on-instagram.csv).")
    # A failed run makes GitHub email the repo owner.
    return 1 if (fb_error or ig_problem or (failures and not done)) else 0


if __name__ == "__main__":
    sys.exit(main())
