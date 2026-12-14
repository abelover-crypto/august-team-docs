"""Migrate a published GitBook to a standalone GitHub Pages site."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from html import escape
from mimetypes import guess_extension
from pathlib import Path, PurePosixPath
from posixpath import relpath
import re
import tempfile
from urllib.parse import parse_qs, unquote, urljoin, urlsplit, urlunsplit
from xml.etree import ElementTree

from bs4 import BeautifulSoup, Comment, NavigableString
import requests


SOURCE = "https://come-true-or-ct.gitbook.io/come-true-learn"
ENTRY = "product-docs/znakomstvo-s-komandoi"
TEAM = "August Team"
CONTACT = "august_taylor_seo"
BOT = "august_team_bot"
VIRTUAL_NUMBER_BOT = "GreedyProxyBot"
VIRTUAL_NUMBER_INTRO = "Легенда среди сервисов виртуальных номеров."
TELEGRAM_HOSTS = {"t.me", "telegram.me", "telegram.dog"}
TEAM_PATTERN = re.compile(
    r"(?<!\w)(?:come[\s_–-]*true(?:[\s_–-]*learn)?|ком[\s_–-]+тру)"
    r"(?:[\s_–-]+team)?(?!\w)", re.IGNORECASE
)
TELEGRAM_PATTERN = re.compile(
    r"(?<![\w/])(?:https?://)?(?:t\.me|telegram\.me|telegram\.dog)"
    r"/(?:s/)?[+\w-]+(?:/[\w-]+)*(?:\?[^\s<>\])\"']+)?",
    re.IGNORECASE,
)
MENTION_PATTERN = re.compile(r"(?<![\w@])@([a-zA-Z][a-zA-Z0-9_]{3,31})(?![\w@])")
EMAIL_PATTERN = re.compile(r"\b[\w.+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}\b")
PHONE_PATTERN = re.compile(r"(?<!\w)(?:\+\d{1,3}|8)\s*\(\d{3}\)\s*\d{3}[-\s]\d{2}[-\s]\d{2}\b")
CHANNEL_NOTICE = re.compile(
    rf"информационный\s+канал\s*\(\s*подписка\s+обязательна\s*\)\s*:\s*@{CONTACT}\b",
    re.IGNORECASE,
)
REMOVE_TAGS = "script, style, form, input, button, noscript, template, iframe, object, embed, svg"
ALLOWED_ATTRIBUTES = {
    "a": {"href", "title", "download"},
    "details": {"open"},
    "img": {"src", "alt", "title", "width", "height"},
    "video": {"src", "poster", "controls", "width", "height"},
    "audio": {"src", "controls"},
    "source": {"src", "type"},
    "td": {"colspan", "rowspan"},
    "th": {"colspan", "rowspan", "scope"},
    "ol": {"start", "reversed"},
    "li": {"value"},
    "time": {"datetime"},
}
MEDIA_TYPES = {
    "image/avif": ".avif",
    "image/jpeg": ".jpg",
    "image/svg+xml": ".svg",
    "image/webp": ".webp",
}


def fetch(url):
    response = requests.get(url, timeout=(10, 25))
    response.raise_for_status()
    return response


def sitemap_pages(url, host, visited=None):
    if visited is None:
        visited = set()
    if url in visited or urlsplit(url).netloc != host:
        return []
    visited.add(url)
    root = ElementTree.fromstring(fetch(url).content)
    entries = [node.text for node in root.findall(".//{*}loc") if node.text]
    if root.tag.endswith("sitemapindex"):
        return [page for entry in entries for page in sitemap_pages(entry, host, visited)]
    return entries


def telegram_name(url):
    original = urlsplit(url)
    if original.scheme.lower() == "tg":
        return parse_qs(original.query).get("domain", [""])[0]
    url = url if "://" in url else f"https://{url.lstrip('/')}"
    parsed = urlsplit(url)
    if parsed.hostname not in TELEGRAM_HOSTS:
        return None
    names = unquote(parsed.path).strip("/").split("/")
    if names[0] == "s" and len(names) > 1:
        return names[1]
    return names[0]


def target_handle(name):
    return BOT if name.lower().endswith("bot") else CONTACT


def contact_href(url):
    if urlsplit(url).scheme.lower() in {"mailto", "tel", "sms"}:
        return f"https://t.me/{CONTACT}"
    name = telegram_name(url)
    return f"https://t.me/{target_handle(name)}" if name is not None else None


def replace_text(text, former_handles):
    text = TEAM_PATTERN.sub(TEAM, text)
    text = TELEGRAM_PATTERN.sub(
        lambda match: contact_href(match[0]) or match[0], text
    )
    text = EMAIL_PATTERN.sub(f"@{CONTACT}", text)
    text = PHONE_PATTERN.sub(f"@{CONTACT}", text)
    text = MENTION_PATTERN.sub(lambda match: f"@{target_handle(match[1])}", text)
    if former_handles:
        text = former_handles.sub(lambda match: target_handle(match[0]), text)
    return text


def former_handles(pages):
    handles = set()
    for page in pages.values():
        candidates = [telegram_name(link["href"]) for link in page.select("main a[href]")]
        plain_urls = TELEGRAM_PATTERN.finditer(page.main.get_text(" "))
        candidates.extend(telegram_name(match[0]) for match in plain_urls)
        handles.update(
            name for name in candidates
            if name and re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]{4,31}", name)
        )
    handles.difference_update({CONTACT, BOT, "joinchat", "addstickers"})
    if not handles:
        return None
    return re.compile(
        r"(?<![\w/])(?:" + "|".join(map(re.escape, sorted(handles))) + r")(?![\w/])",
        re.IGNORECASE,
    )


def page_destination(path, scope):
    relative = unquote(path.removeprefix(scope)).strip("/")
    parts = PurePosixPath(relative).parts
    if any(part in {".", ".."} or "\\" in part or ":" in part for part in parts):
        raise ValueError("Invalid page path")
    return PurePosixPath(*parts, "index.html")


def route_for(url, host, scope):
    parsed = urlsplit(url)
    path = parsed.path.rstrip("/")
    if parsed.netloc == host and (path == scope or path.startswith(scope + "/")):
        return path
    return None


def read_navigation(menu, url, host, scope, paths, handles, tree, linked):
    for item in menu.find_all("li", recursive=False):
        link = item.find("a", href=True, recursive=False)
        if link:
            route = route_for(urljoin(url, link["href"]), host, scope)
            if route in paths:
                label = replace_text(link.get_text(" ", strip=True), handles)
                tree.setdefault(("page", route), (label, {}))
                linked.add(route)
            continue
        button = item.find("button")
        if button and button.find_parent("li") is item:
            label = replace_text(button.get_text(" ", strip=True), handles)
            _, children = tree.setdefault(("group", label), (label, {}))
            for child in item.find_all("ul"):
                if child.find_parent("li") is item:
                    read_navigation(child, url, host, scope, paths, handles, children, linked)


def build_navigation(pages, paths, titles, start, base, host, scope, handles):
    tree = {}
    linked = set()
    for route in dict.fromkeys([start, *pages]):
        menus = [ul for ul in pages[route].select("aside ul") if not ul.find_parent("ul")]
        if menus:
            menu = max(menus, key=lambda ul: len(ul.find_all("li")))
            read_navigation(menu, base + route, host, scope, paths, handles, tree, linked)
    for route in pages:
        if route not in linked:
            tree[("page", route)] = (titles[route], {})
    return tree


def render_navigation(tree, current, paths):
    items = []
    for (kind, key), (label, children) in tree.items():
        if kind == "page":
            href = relpath(paths[key].as_posix(), paths[current].parent.as_posix())
            active = ' aria-current="page"' if key == current else ""
            items.append(f'<li><a href="{escape(href)}"{active}>{escape(label)}</a></li>')
        elif children:
            nested = render_navigation(children, current, paths)
            items.append(f'<li><span class="nav-group">{escape(label)}</span>{nested}</li>')
    return f"<ul>{''.join(items)}</ul>" if items else ""


class Assets:
    def __init__(self, output):
        self.output = output
        self.files = {}

    def save(self, url):
        if url in self.files:
            return self.files[url]
        response = fetch(url)
        content_type = response.headers.get("Content-Type", "").partition(";")[0].lower()
        if content_type in {"text/html", "application/xhtml+xml", "application/javascript"}:
            raise ValueError("An asset URL returned a web page or script")
        suffix = MEDIA_TYPES.get(content_type) or guess_extension(content_type) or ".bin"
        name = sha256(response.content).hexdigest()[:20] + suffix
        path = self.output / "media" / name
        path.parent.mkdir(exist_ok=True)
        if not path.exists():
            path.write_bytes(response.content)
        self.files[url] = f"media/{name}"
        return self.files[url]


def update_page_content(main):
    for paragraph in main.find_all("p"):
        text = paragraph.get_text(" ", strip=True)
        if CHANNEL_NOTICE.search(text):
            paragraph.decompose()
        elif text.startswith(VIRTUAL_NUMBER_INTRO):
            heading = paragraph.find_previous_sibling()
            if heading and heading.name == "h3":
                link = heading.select_one(
                    f'a[href="https://t.me/{BOT}"], a[href="https://t.me/{CONTACT}"]'
                )
                if link:
                    link["href"] = f"https://t.me/{VIRTUAL_NUMBER_BOT}"
                    link.clear()
                    link.append(f"@{VIRTUAL_NUMBER_BOT}")

    for section in main.find_all("div", recursive=False):
        links = section.find_all(recursive=False)
        if not 1 <= len(links) <= 2 or any(link.name != "a" or not link.get("href") for link in links):
            continue
        labels = [link.select_one(":scope > div > span:first-child:has(+ span)") for link in links]
        if all(labels):
            section.name = "nav"
            section["class"] = "page-navigation"
            section["aria-label"] = "Переход между страницами"
            for label in labels:
                label.insert_after(" ")
            break


def clean_content(main, url, current_path, paths, scope, host, handles, assets):
    header = main.select_one("header nav")
    if header:
        header.decompose()
    for element in main.select(REMOVE_TAGS):
        element.decompose()
    for comment in main.find_all(string=lambda value: isinstance(value, Comment)):
        comment.extract()

    for element in main.select("img[src], video[src], audio[src], source[src], video[poster]"):
        for attribute in ("src", "poster"):
            if not element.get(attribute):
                continue
            source = urljoin(url, element[attribute])
            if urlsplit(source).scheme in {"http", "https"}:
                element[attribute] = relpath(assets.save(source), current_path.parent.as_posix())
            else:
                del element[attribute]
        if element.name == "img":
            element["loading"] = "lazy"

    for link in main.select("a[href]"):
        href = link["href"]
        contact = contact_href(href)
        if contact:
            link["href"] = contact
            label = link.get_text(" ", strip=True)
            if TELEGRAM_PATTERN.fullmatch(label) or EMAIL_PATTERN.fullmatch(label):
                link.clear()
                link.append("@" + contact.rsplit("/", 1)[-1])
            continue
        resolved = urljoin(url, href)
        parsed = urlsplit(resolved)
        if parsed.scheme not in {"https", "http"}:
            del link["href"]
            continue
        route = route_for(resolved, host, scope)
        if href.startswith("#"):
            continue
        if route in paths:
            local = relpath(paths[route].as_posix(), current_path.parent.as_posix())
            link["href"] = urlunsplit(("", "", local, parsed.query, parsed.fragment))
        elif link.has_attr("download") or (
            parsed.netloc == host and "/~gitbook/" in parsed.path
        ):
            link["href"] = relpath(assets.save(resolved), current_path.parent.as_posix())
        else:
            link["href"] = resolved

    for node in main.find_all(string=True):
        if isinstance(node, NavigableString) and node.strip():
            updated = replace_text(str(node), handles)
            if updated != node:
                node.replace_with(updated)
    for element in [main, *main.find_all(True)]:
        allowed = {"id", "lang", "dir", "title"} | ALLOWED_ATTRIBUTES.get(element.name, set())
        if element.name == "img":
            allowed.add("loading")
        for attribute in list(element.attrs):
            if attribute not in allowed:
                del element[attribute]
            elif attribute in {"title", "alt"}:
                element[attribute] = replace_text(element[attribute], handles)
    update_page_content(main)
    return re.sub(
        r"[ \t]+(?=\r?\n)",
        lambda match: "".join("&#32;" if char == " " else "&#9;" for char in match[0]),
        main.decode_contents(),
    )


def generate(source, output, entry):
    source = source.rstrip("/")
    parsed = urlsplit(source)
    host, scope = parsed.netloc, parsed.path
    if parsed.scheme != "https" or not host:
        raise ValueError("Source must be a public HTTPS GitBook site")
    urls = sitemap_pages(source + "/sitemap.xml", host)
    routes = dict.fromkeys(route for url in urls if (route := route_for(url, host, scope)) is not None)
    if not routes:
        raise ValueError("The sitemap contains no pages in this site")

    base = f"{parsed.scheme}://{host}"
    with ThreadPoolExecutor(max_workers=5) as executor:
        responses = executor.map(fetch, (base + route for route in routes))
        pages = {route: BeautifulSoup(response.content, "lxml") for route, response in zip(routes, responses)}
    if any(page.main is None or page.main.h1 is None for page in pages.values()):
        raise ValueError("One or more pages do not contain a GitBook article")

    handles = former_handles(pages)
    paths = {route: page_destination(route, scope) for route in pages}
    if len(set(paths.values())) != len(paths):
        raise ValueError("Two GitBook URLs map to the same output page")
    titles = {route: replace_text(page.main.h1.get_text(" ", strip=True), handles) for route, page in pages.items()}
    if entry:
        start = scope + "/" + entry.strip("/")
        if start not in pages:
            raise ValueError("The requested entry page is missing from the sitemap")
    else:
        start = scope if scope in pages else next(iter(pages))
    tree = build_navigation(pages, paths, titles, start, base, host, scope, handles)

    output = output.resolve()
    if output.exists():
        raise ValueError("Choose an output directory that does not already exist")
    output.parent.mkdir(parents=True, exist_ok=True)
    stylesheet = Path(__file__).with_name("site.css").read_text(encoding="utf-8")
    with tempfile.TemporaryDirectory(dir=output.parent, prefix=".docs-") as work:
        stage = Path(work) / "site"
        stage.mkdir()
        assets = Assets(stage)
        for route, page in pages.items():
            path = paths[route]
            current = stage / path
            current.parent.mkdir(parents=True, exist_ok=True)
            article = clean_content(page.main, base + route, path, paths, scope, host, handles, assets)
            navigation = render_navigation(tree, route, paths)
            home = relpath(paths[start].as_posix(), path.parent.as_posix())
            css = relpath("site.css", path.parent.as_posix())
            current.write_text(f"""<!doctype html>
<html lang="ru">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{escape(titles[route])} · {TEAM}</title>
  <link rel="stylesheet" href="{escape(css)}">
</head>
<body>
  <header class="masthead">
    <a class="brand" href="{escape(home)}">{TEAM}</a>
    <div><a href="https://t.me/{CONTACT}">Связаться</a><a href="https://t.me/{BOT}">Бот</a></div>
  </header>
  <div class="layout">
    <aside><nav aria-label="Документация">{navigation}</nav></aside>
    <main id="content">{article}</main>
  </div>
</body>
</html>
""", encoding="utf-8")
        if paths[start] != PurePosixPath("index.html"):
            home = escape(paths[start].as_posix())
            (stage / "index.html").write_text(
                f'''<!doctype html>
<html lang="ru">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta http-equiv="refresh" content="0;url={home}">
  <title>{TEAM}</title>
</head>
<body><a href="{home}">{TEAM}</a></body>
</html>
''', encoding="utf-8"
            )
        (stage / "site.css").write_text(stylesheet, encoding="utf-8")
        (stage / ".nojekyll").touch()
        stage.rename(output)
    print(f"Generated {len(pages)} pages and {len(set(assets.files.values()))} media files.")


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--source", default=SOURCE)
    cli.add_argument("--entry", help="Path of the home page relative to the GitBook site")
    cli.add_argument("--output", type=Path, default=Path("docs"))
    args = cli.parse_args()
    try:
        entry = args.entry or (ENTRY if args.source.rstrip("/") == SOURCE else None)
        generate(args.source, args.output, entry)
    except requests.RequestException as exc:
        cli.exit(1, f"Could not download required data ({type(exc).__name__}).\n")
