import json
import os
import re
import shutil
import ssl
import subprocess
import tempfile
import time
import requests
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path
from utils.realtime_logger import info, error, warning, success

# Ensure npm global bin and pyenv bin are in PATH so mcporter and yt-dlp are findable
_EXTRA_PATH_DIRS = [
    os.path.expanduser('~/.npm-global/bin'),
    os.path.expanduser('~/.pyenv/shims'),
    os.path.expanduser('~/.pyenv/versions/3.11.9/bin'),
]
for _p in _EXTRA_PATH_DIRS:
    if _p not in os.environ.get('PATH', ''):
        os.environ['PATH'] = _p + ':' + os.environ.get('PATH', '')


class XHSServiceError(Exception):
    pass


class XHSService:
    """XiaoHongShu post downloader service."""

    # Host pattern for XHS share short links. XHS rotates the TLD (.com → .cn),
    # so match any TLD rather than hardcoding one.
    SHORTLINK_HOST_PATTERN = r'(?:[\w-]+\.)*xhslink\.[a-z]{2,6}'

    def __init__(self, base_path: str = None, create_date_folders: bool = True):
        if base_path is None:
            data_dir = os.environ.get('DATA_DIR', str(Path(__file__).parent.parent))
            base_path = str(Path(data_dir) / 'saved_tweets')
        self.base_path = Path(base_path)
        self.base_path.mkdir(parents=True, exist_ok=True)
        self.create_date_folders = create_date_folders

    # ------------------------------------------------------------------
    # URL parsing
    # ------------------------------------------------------------------

    @staticmethod
    def is_xhslink(url: str) -> bool:
        """True if the URL is a XHS share short link.

        The TLD is deliberately not pinned: XHS has shipped both xhslink.com
        and xhslink.cn, and swaps it without notice.
        """
        return bool(re.search(XHSService.SHORTLINK_HOST_PATTERN, url, re.I))

    @staticmethod
    def extract_url_from_share_text(text: str) -> str:
        """Extract a XHS or xhslink URL from mobile app share text.

        The share text format looks like:
            放只龟进去，就变龟缸了~ http://xhslink.cn/o/37WXzj3a3B 复制后打开【小红书】查看笔记！

        Returns the first xhslink or xiaohongshu.com URL found, or the
        original text stripped if no match (so callers can still try validation).
        """
        m = re.search(
            r'https?://(?:' + XHSService.SHORTLINK_HOST_PATTERN +
            r'|(?:www\.)?xiaohongshu\.com)/\S+',
            text, re.I,
        )
        return m.group(0).rstrip('，。！,.') if m else text.strip()

    @staticmethod
    def resolve_xhslink(url: str) -> str:
        """Follow xhslink short URL redirects and return the final URL."""
        if not XHSService.is_xhslink(url):
            return url
        # Follow redirects step-by-step so we get the real note URL,
        # stopping before unauthenticated redirects to /login.
        current = url
        session = requests.Session()
        for _ in range(5):
            try:
                resp = session.get(
                    current,
                    headers={'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'},
                    allow_redirects=False,
                    timeout=10,
                )
                if resp.status_code in (301, 302, 303, 307, 308):
                    loc = resp.headers.get('Location')
                    if not loc:
                        break
                    next_url = urllib.parse.urljoin(current, loc)
                    # If redirected to /login, extract target from redirectPath instead of landing on login page
                    if '/login' in next_url:
                        parsed = urllib.parse.urlparse(next_url)
                        params = urllib.parse.parse_qs(parsed.query)
                        target = params.get('redirectPath', [''])[0]
                        if target:
                            current = urllib.parse.unquote(target)
                            if not current.startswith('http'):
                                current = urllib.parse.urljoin('https://www.xiaohongshu.com', current)
                        break
                    current = next_url
                    if XHSService.is_valid_xhs_url(current):
                        break
                else:
                    break
            except Exception as e:
                warning(f'resolve_xhslink failed for {current}: {e}')
                break
        if current == url:
            warning(f'URL_FORMAT_WATCH: xhslink did not redirect, still {current} '
                    f'— XHS may have changed its share-link format')
        else:
            info(f'Resolved xhslink {url} -> {current}')
        return current

    @staticmethod
    def is_valid_xhs_url(url: str) -> bool:
        return bool(re.search(
            r'https?://(?:www\.)?xiaohongshu\.com/(?:explore|discovery/item)/[a-f0-9]+',
            url
        ))

    @staticmethod
    def normalize_xhs_url(url: str) -> str:
        """Convert /discovery/item/<id> to /explore/<id> keeping query params.

        Also handles xiaohongshu.com/404?noteId=<id> and /login?redirectPath=...
        redirects produced by the share-link resolver, extracting the target
        to rebuild a proper explore URL.
        """
        parsed = urllib.parse.urlparse(url)
        path = parsed.path.rstrip('/')
        if '/discovery/item/' in path:
            feed_id = path.split('/')[-1]
            path = f'/explore/{feed_id}'
            parsed = parsed._replace(scheme='https', path=path)
            url = urllib.parse.urlunparse(parsed)
        elif path == '/404' and 'xiaohongshu.com' in parsed.netloc:
            params = urllib.parse.parse_qs(parsed.query)
            note_id = params.get('noteId', [''])[0]
            if note_id:
                xsec_token = params.get('xsec_token', [''])[0]
                if xsec_token:
                    url = f'https://www.xiaohongshu.com/explore/{note_id}?xsec_token={urllib.parse.quote(xsec_token, safe="")}&xsec_source=app_share'
                else:
                    url = f'https://www.xiaohongshu.com/explore/{note_id}'
        elif path == '/login' and 'xiaohongshu.com' in parsed.netloc:
            params = urllib.parse.parse_qs(parsed.query)
            redirect_path = params.get('redirectPath', [''])[0]
            if redirect_path:
                target = urllib.parse.unquote(redirect_path)
                if not target.startswith('http'):
                    target = urllib.parse.urljoin('https://www.xiaohongshu.com', target)
                return XHSService.normalize_xhs_url(target)
        return url

    @staticmethod
    def parse_url(url: str) -> tuple[str, str]:
        """Return (feed_id, xsec_token) from a full XHS URL."""
        parsed = urllib.parse.urlparse(url)
        feed_id = parsed.path.rstrip('/').split('/')[-1]
        params = urllib.parse.parse_qs(parsed.query)
        xsec_token = params.get('xsec_token', [''])[0]
        return feed_id, xsec_token

    # ------------------------------------------------------------------
    # Favorites (收藏) via Playwright
    # ------------------------------------------------------------------

    _COOKIES_PATH = os.path.expanduser('~/.agent-reach/xhs/cookies.json')

    def get_favorites(self, user_id: str = None) -> list[dict]:
        """Scrape 我的收藏 page and return {feed_id, xsec_token, url} for each post.

        Requires Playwright and valid XHS cookies at ~/.agent-reach/xhs/cookies.json.
        """
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            raise XHSServiceError('playwright not installed — run: pip install playwright && playwright install chromium')

        if not os.path.exists(self._COOKIES_PATH):
            raise XHSServiceError(f'XHS cookies not found at {self._COOKIES_PATH}')

        cookies_list = json.loads(Path(self._COOKIES_PATH).read_text())

        # Resolve user_id from cookies if not provided
        if not user_id:
            # Try to read from saved metadata or use a known default
            web_session = next((c for c in cookies_list if c.get('name') == 'web_session'), None)
            if not web_session:
                raise XHSServiceError('Cannot determine user_id — please pass it explicitly')

        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            ctx = browser.new_context(
                user_agent='Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'
            )
            ctx.add_cookies([{
                'name': c['name'], 'value': c['value'],
                'domain': c.get('domain', '.xiaohongshu.com'),
                'path': c.get('path', '/'),
            } for c in cookies_list if isinstance(c, dict)])

            page = ctx.new_page()
            uid = user_id or ''
            collect_url = f'https://www.xiaohongshu.com/user/profile/{uid}/collect' if uid else 'https://www.xiaohongshu.com/user/profile/me/collect'
            page.goto(collect_url, timeout=30000)
            import time as _time
            _time.sleep(5)

            # Extract all /explore/<id>?xsec_token=... links
            links = page.query_selector_all('a[href*="/explore/"]')
            seen = set()
            feeds = []
            for link in links:
                href = link.get_attribute('href') or ''
                if 'xsec_token' not in href:
                    continue
                full = f'https://www.xiaohongshu.com{href}' if href.startswith('/') else href
                feed_id, xsec_token = self.parse_url(full)
                if feed_id and feed_id not in seen:
                    seen.add(feed_id)
                    feeds.append({'feed_id': feed_id, 'xsec_token': xsec_token, 'url': full})

            browser.close()

        info(f'Found {len(feeds)} favorites on 收藏 page')
        return feeds

    # ------------------------------------------------------------------
    # Feed list (home feed) — kept for reference
    # ------------------------------------------------------------------

    def get_feed_list(self) -> list[dict]:
        """Fetch home feed. Returns list of {feed_id, xsec_token, url}."""
        result = subprocess.run(
            ['mcporter', 'call', 'xiaohongshu.list_feeds()'],
            capture_output=True, text=True, timeout=90
        )
        if result.returncode != 0:
            raise XHSServiceError(f'mcporter error: {result.stderr.strip()}')
        data = json.loads(result.stdout)
        feeds = []
        for item in data.get('feeds', []):
            feed_id = item.get('id', '')
            xsec_token = item.get('xsecToken', '')
            if feed_id:
                url = f'https://www.xiaohongshu.com/explore/{feed_id}?xsec_token={xsec_token}'
                feeds.append({'feed_id': feed_id, 'xsec_token': xsec_token, 'url': url})
        return feeds

    # ------------------------------------------------------------------
    # Core fetch
    # ------------------------------------------------------------------

    def _check_login_status(self) -> tuple[bool, str]:
        """Return whether XHS MCP is logged in, plus a human-readable message."""
        try:
            result = subprocess.run(
                ['mcporter', 'call', '--output', 'json', 'xiaohongshu.check_login_status'],
                capture_output=True, text=True, timeout=30
            )
            if result.returncode != 0:
                detail = result.stderr.strip() or result.stdout.strip() or 'unknown error'
                return False, f'XHS MCP login check failed: {detail}'

            text = result.stdout or ''
            if '✅ 已登录' in text:
                return True, 'XHS MCP 已登录'
            if '❌ 未登录' in text:
                return False, 'XHS MCP 未登录，cookie 可能已过期，请更新 cookie 后重试'
            return False, f'XHS MCP 登录状态未知: {text.strip()[:200]}'
        except Exception as e:
            return False, f'XHS MCP login check failed: {e}'

    @staticmethod
    def _extract_initial_state_note(html: str, feed_id: str) -> dict | None:
        """Extract note dict for feed_id from SSR window.__INITIAL_STATE__."""
        m = re.search(
            r'window\.__INITIAL_STATE__\s*=\s*(\{.*?\})\s*</script>',
            html,
            re.S,
        )
        if not m:
            return None
        raw = m.group(1)
        raw = re.sub(r'(?<=[:\[,])\s*undefined(?=\s*[,\]\}])', 'null', raw)
        raw = re.sub(r'(?<=[:\[,])\s*new (?:Map|Set)\(\[\]\)(?=\s*[,\]\}])', '{}', raw)
        state = json.loads(raw)
        note_detail_map = state.get('note', {}).get('noteDetailMap', {})
        entry = note_detail_map.get(feed_id)
        if not isinstance(entry, dict):
            return None
        note = entry.get('note')
        if not isinstance(note, dict) or not any(
            note.get(k) for k in ('noteId', 'title', 'desc', 'user', 'imageList')
        ):
            return None
        return note

    def _get_post_via_http(self, url: str, feed_id: str) -> dict | None:
        """Fetch post metadata directly from XHS SSR HTML.

        Avoids launching headless Chrome in xiaohongshu-mcp, which can hang
        past the 60s timeout on video posts due to autoplay/software decoding.
        Returns {'data': {'note': ...}} on success, or None to trigger MCP fallback.
        """
        cookies = {}
        if os.path.exists(self._COOKIES_PATH):
            try:
                cookies_raw = json.loads(Path(self._COOKIES_PATH).read_text(encoding='utf-8'))
                cookies = {
                    c['name']: c['value']
                    for c in cookies_raw
                    if isinstance(c, dict) and c.get('name')
                }
            except Exception as e:
                warning(f'Failed to load XHS cookies for HTTP fetch: {e}')

        headers = {
            'User-Agent': (
                'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                'AppleWebKit/537.36 (KHTML, like Gecko) '
                'Chrome/124.0.0.0 Safari/537.36'
            ),
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
            'Accept-Language': 'zh-CN,zh;q=0.9',
        }
        try:
            resp = requests.get(url, headers=headers, cookies=cookies, timeout=20)
            if resp.status_code != 200:
                warning(f'XHS direct HTTP fetch returned status {resp.status_code} for {feed_id}')
                return None
            note = self._extract_initial_state_note(resp.text, feed_id)
            if not note:
                warning(f'XHS direct HTTP fetch found no note data in __INITIAL_STATE__ for {feed_id}')
                return None
            return {'data': {'note': note}}
        except Exception as e:
            warning(f'XHS direct HTTP fetch failed for {feed_id}: {e}')
            return None

    def _get_post(self, feed_id: str, xsec_token: str) -> dict:
        result = subprocess.run(
            ['mcporter', 'call',
             f'xiaohongshu.get_feed_detail(feed_id: "{feed_id}", xsec_token: "{xsec_token}")'],
            capture_output=True, text=True, timeout=90
        )
        if result.returncode != 0:
            raise XHSServiceError(f'mcporter error: {result.stderr.strip()}')
        return json.loads(result.stdout)

    # ------------------------------------------------------------------
    # Download helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _sanitize(name: str) -> str:
        return re.sub(r'[\\/:*?"<>|]', '_', name).strip()[:60]

    @staticmethod
    def _download_image(url: str, path: Path):
        req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
        last_error = None
        contexts = [None, ssl._create_unverified_context()]
        for attempt in range(3):
            for context in contexts:
                try:
                    with urllib.request.urlopen(req, timeout=20, context=context) as resp:
                        path.write_bytes(resp.read())
                        return
                except Exception as e:
                    last_error = e
            time.sleep(0.5 * (attempt + 1))
        raise last_error

    _COOKIES_NETSCAPE_PATH = os.path.expanduser('~/.agent-reach/xhs/cookies.txt')

    @classmethod
    def _ensure_netscape_cookies(cls) -> str | None:
        """Convert ~/.agent-reach/xhs/cookies.json to Netscape format for yt-dlp.

        Returns the path to the Netscape cookies file, or None if unavailable.
        """
        src = os.path.expanduser('~/.agent-reach/xhs/cookies.json')
        dst = cls._COOKIES_NETSCAPE_PATH
        if not os.path.exists(src):
            return None
        try:
            cookies = json.loads(open(src).read())
            lines = ['# Netscape HTTP Cookie File']
            for c in cookies:
                domain = c.get('domain', '')
                flag = 'TRUE' if domain.startswith('.') else 'FALSE'
                path = c.get('path', '/')
                secure = 'TRUE' if c.get('secure') in (True, 'True', 'true') else 'FALSE'
                exp = str(int(float(c.get('expirationDate', 0))))
                name = c.get('name', '')
                value = c.get('value', '')
                lines.append(f'{domain}\t{flag}\t{path}\t{secure}\t{exp}\t{name}\t{value}')
            open(dst, 'w').write('\n'.join(lines) + '\n')
            return dst
        except Exception as e:
            warning(f'Failed to convert XHS cookies for yt-dlp: {e}')
            return None

    @classmethod
    def _download_video(cls, post_url: str, output_dir: Path):
        # Download to /tmp first to avoid NAS I/O errors during ffmpeg merge
        tmp_dir = tempfile.mkdtemp(prefix='xhs_dl_')
        try:
            cmd = ['yt-dlp', '-o', os.path.join(tmp_dir, 'video.%(ext)s'),
                   '--no-playlist', '--merge-output-format', 'mp4']
            cookies_file = cls._ensure_netscape_cookies()
            if cookies_file:
                cmd += ['--cookies', cookies_file]
            cmd.append(post_url)
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
            if result.returncode != 0:
                raise XHSServiceError(f'yt-dlp failed: {result.stderr.strip()[:200]}')
            # Move downloaded file(s) to final output_dir
            for fname in os.listdir(tmp_dir):
                shutil.move(os.path.join(tmp_dir, fname), str(output_dir / fname))
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    # ------------------------------------------------------------------
    # Main entry point
    # ------------------------------------------------------------------

    def save_post(self, url: str) -> dict:
        """
        Download a XiaoHongShu post and save it locally.

        Files are saved in a Twitter-compatible layout so the web frontend
        can display them:
          content.txt     — plain-text post description
          content.md      — richer markdown version
          metadata.json   — full API response (no comments)
          avatar.jpg      — author profile picture
          images/         — image posts: 01.webp, 02.webp, …
          videos/         — video posts: <title>.mp4
          thumbnails/     — video posts: cover.webp

        Returns:
            dict with keys: feed_id, title, type, save_path, image_count,
                            author_username, author_name, tweet_text
        """
        # Short links can reach here unresolved (e.g. submitted via /api/submit,
        # or when the resolver was unreachable at submit time)
        url = self.resolve_xhslink(url)
        url = self.normalize_xhs_url(url)

        if not self.is_valid_xhs_url(url):
            raise XHSServiceError(f'Invalid XiaoHongShu URL: {url}')

        feed_id, xsec_token = self.parse_url(url)
        if not xsec_token:
            raise XHSServiceError('xsec_token missing from URL')

        info(f'Fetching XHS post {feed_id}...')
        data = self._get_post_via_http(url, feed_id)
        if data is None:
            info(f'Direct HTTP fetch unavailable for {feed_id}, falling back to XHS MCP...')
            logged_in, login_message = self._check_login_status()
            if not logged_in:
                raise XHSServiceError(login_message)
            data = self._get_post(feed_id, xsec_token)
        note = data['data']['note']
        post_type = note.get('type', 'normal')

        desc = note.get('desc', '')
        title = note.get('title')
        if not title or title.strip() == '':
            # Fallback to first line of description if title is missing
            first_line = desc.splitlines()[0].strip() if desc else ''
            title = first_line[:60] if first_line else 'untitled'

        now = datetime.now()
        date_str = now.strftime('%Y-%m-%d')
        folder_name = f'{datetime.now().strftime("%Y-%m-%d")}_{feed_id}'
        if self.create_date_folders:
            post_dir = self.base_path / now.strftime('%Y') / now.strftime('%m') / folder_name
        else:
            post_dir = self.base_path / folder_name
        post_dir.mkdir(parents=True, exist_ok=True)

        user = note.get('user', {})
        interact = note.get('interactInfo', {})
        ts = note.get('time', 0)
        post_date = datetime.fromtimestamp(ts / 1000).strftime('%Y-%m-%d %H:%M') if ts else 'unknown'
        author_username = user.get('userId', '') or user.get('id', '')
        author_name = user.get('nickname', '') or user.get('nickName', '')

        # metadata.json (no comments)
        clean = {k: v for k, v in note.items() if k not in ('comments', 'commentList')}
        # Ensure title is present and correct in metadata
        clean['title'] = title
        (post_dir / 'metadata.json').write_text(
            json.dumps(clean, ensure_ascii=False, indent=2), encoding='utf-8'
        )

        # content.txt — plain text for frontend preview
        (post_dir / 'content.txt').write_text(desc, encoding='utf-8')

        # content.md — richer markdown
        safe_desc = re.sub(r'(?m)^#', r'\#', desc)
        safe_title = re.sub(r'^#', r'\#', title)

        md = '\n'.join([
            f"# {safe_title}",
            '',
            f"**作者**: {author_name}  ",
            f"**发布时间**: {post_date}  ",
            f"**IP归属**: {note.get('ipLocation', '')}  ",
            f"**类型**: {'视频' if post_type == 'video' else '图文'}  ",
            f"**点赞**: {interact.get('likedCount', '')}  ",
            f"**收藏**: {interact.get('collectedCount', '')}  ",
            f"**评论**: {interact.get('commentCount', '')}",
            '',
            '---',
            '',
            safe_desc,
            '',
            '---',
            '',
            f'**链接**: {url}',
        ])
        (post_dir / 'content.md').write_text(md, encoding='utf-8')

        # avatar.jpg — author profile picture
        avatar_url = user.get('avatar', '') or user.get('avatarUrl', '')
        if avatar_url:
            try:
                self._download_image(avatar_url, post_dir / 'avatar.jpg')
            except Exception as e:
                warning(f'Avatar download failed: {e}')

        images = note.get('imageList', [])
        image_count = 0
        media_count = 0

        if post_type == 'video':
            # Cover → thumbnails/cover.webp
            if images:
                cover_url = images[0].get('urlDefault') or images[0].get('urlPre', '')
                if cover_url:
                    try:
                        thumbnails_dir = post_dir / 'thumbnails'
                        thumbnails_dir.mkdir(exist_ok=True)
                        self._download_image(cover_url, thumbnails_dir / 'cover.webp')
                        success('Cover image saved')
                        image_count = 1
                    except Exception as e:
                        warning(f'Cover image failed: {e}')
            # Video → videos/<title>.mp4
            info('Downloading video...')
            videos_dir = post_dir / 'videos'
            videos_dir.mkdir(exist_ok=True)
            self._download_video(url, videos_dir)
            success('Video saved')
            media_count = image_count + len(list(videos_dir.glob('*.mp4')))
        else:
            # Images → images/01.webp, 02.webp, …
            if images:
                img_dir = post_dir / 'images'
                img_dir.mkdir(exist_ok=True)
                for i, img in enumerate(images):
                    img_url = img.get('urlDefault') or img.get('urlPre', '')
                    if not img_url:
                        continue
                    try:
                        self._download_image(img_url, img_dir / f'{i+1:02d}.webp')
                        image_count += 1
                    except Exception as e:
                        warning(f'Image {i+1} failed: {e}')
            media_count = image_count

        success(f'XHS post saved to {post_dir}')
        return {
            'feed_id': feed_id,
            'title': title,
            'type': post_type,
            'save_path': str(post_dir),
            'image_count': image_count,
            'media_count': media_count,
            'author_username': author_username,
            'author_name': author_name,
            'tweet_text': desc,
        }
