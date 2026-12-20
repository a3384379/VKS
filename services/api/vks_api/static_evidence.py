"""Inspect local page identities and literal UI declarations without running scripts."""
import base64
import json
import posixpath
import re
from html.parser import HTMLParser


class Page(HTMLParser):
    def __init__(self):
        super().__init__()
        self.controls = {}
        self.scripts = []
        self.title = ""
        self.in_title = False
        self.button = None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if len(a) != len(attrs):
            raise ValueError("ambiguous attributes")
        a.pop("_caption", None)
        self.in_title = tag == "title"
        if tag == "script" and a.get("src"):
            self.scripts.append(a["src"])
        self.button = a if tag in {"a", "button"} else None
        for key in ("id", "data-vks-id", "data-testid", "data-key"):
            if a.get(key):
                self.controls.setdefault((key, a[key]), []).append((tag, a))

    def handle_endtag(self, tag):
        self.in_title = False
        self.button = None

    def handle_data(self, data):
        if self.button is not None:
            self.button["_caption"] = self.button.get("_caption", "") + data
        if self.in_title:
            self.title = literal(data)


def literal(text):
    return text.strip() if text and re.fullmatch(r"[\w \u3000·，。！？：、（）-]{1,96}", text) else ""


def unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate site member")
        result[key] = value
    return result


def site_files(raw):
    start = b'<script id="vks-site" type="application/json">'
    if raw.count(start) != 1:
        return {}
    from .material_site import site_html

    prefix, _, rest = raw.partition(start)
    body, end, tail = rest.partition(b"</script>")
    entry = tail.rpartition(b"window.__prototypePack.show(")[2].partition(b");")[0]
    path = json.loads(entry)
    if not isinstance(path, str):
        raise TypeError("invalid site entry")
    expected, _, script = site_html(path, []).partition(start)
    if prefix != expected or not end or tail != script.split(b"</script>", 1)[1]:
        raise ValueError("unrecognized site wrapper")
    files = json.loads(body, object_pairs_hook=unique)
    if not isinstance(files, dict) or len(files) > 10000 or path not in files:
        raise ValueError("invalid manifest")
    return files


def inspect_site(files, targets, labels):
    def source(path, types, limit):
        item = files.get(path, {})
        if item.get("type", "").split(";")[0] not in types or len(item["data"]) > limit:
            return ""
        return base64.b64decode(item["data"], validate=True).decode("utf-8")

    return inspect_sources(source, targets, labels)


def inspect_sources(source, targets, labels):
    """Read only exact local paths using the same identity checks for both package formats."""
    def resolve(path, relative):
        if not relative or re.search(r"[:?#%\\]", relative) or relative.startswith("/"):
            return ""
        resolved = posixpath.normpath(posixpath.join(posixpath.dirname(path), relative))
        return "" if resolved == ".." or resolved.startswith("../") else resolved

    result = {}
    pages = {}
    for key, target in targets.items():
        route = target["route"]
        if not re.fullmatch(r"/?[\w./-]+", route) or ".." in route.split("/") or route.startswith("//"):
            continue
        if target.get("state") or target.get("open_steps") or target.get("frame_path") not in ([], ["actualPage"], None):
            continue
        path = route.lstrip("/")
        if path not in pages:
            html = source(path, {"text/html"}, 1500000)
            if not html:
                continue
            page = Page()
            page.feed(html)
            page.close()
            pages[path] = page, labels(html)
        page, captions = pages[path]
        selector = target["selector"]
        if selector == "body":
            if len(captions) >= 2:
                result[key] = (list(dict.fromkeys(([page.title] if page.title else []) + captions)), [], [])
            continue
        if re.fullmatch(r"#[\w-]{1,100}", selector):
            identity = ("id", selector[1:])
        else:
            match = re.fullmatch(r"""\[(id|data-vks-id|data-testid|data-key)=(["'])([\w-]{1,100})\2\]""", selector)
            if not match:
                continue
            identity = (match[1], match[3])
        matches = page.controls.get(identity, [])
        if len(matches) != 1:
            continue
        tag, attrs = matches[0]
        if any(k in attrs for k in ("hidden", "v-if", "v-show", "v-for", "v-bind", "v-html", "v-text")) or any(
            k.startswith((":", "v-bind:")) for k in attrs
        ):
            continue
        name = literal(attrs.get("aria-label") or attrs.get("title") or attrs.get("placeholder") or attrs.get("_caption"))
        if not name or name != target.get("label") or tag not in {"a", "button", "input", "select", "textarea"}:
            continue
        role = {"a": "链接", "button": "按钮", "input": "输入控件", "select": "选择框", "textarea": "文本框"}[tag]
        facts = [f"当前页面中的“{name}”是{role}，标识为 {selector}。"]
        dest = resolve(path, attrs.get("href"))
        if tag == "a" and dest and re.fullmatch(r"[\w./-]+", dest) and source(dest, {"text/html"}, 1500000):
            facts.append(f"链接声明的目标页面是 {dest}，应核对实际打开的页面。")
        action = attrs.get("data-action") or ""
        if re.fullmatch(r"[\w-]{1,100}", action):
            definitions = []
            for src in page.scripts[:8]:
                code = source(resolve(path, src), {"application/javascript", "text/javascript"}, 500000)
                pattern = r'(?m)^\s*"' + re.escape(action) + r'"\s*:\s*\{\s*title:\s*"([^"\n]+)",\s*help:\s*"([^"\n]+)"'
                definitions.extend(re.findall(pattern, code))
            if len(definitions) == 1 and all(literal(x) for x in definitions[0]):
                title, help_text = definitions[0]
                facts.append(f"同名动作的静态说明为“{title}”“{help_text}”。此说明不代表实际执行结果。")
        result[key] = ([name, page.title or role], [], facts)
    return result
