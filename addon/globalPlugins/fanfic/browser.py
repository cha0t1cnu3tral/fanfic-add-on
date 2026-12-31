from urllib.parse import urlsplit
import re

WORK_PATH = re.compile(r"/(?:collections/[^/]+/)?works/([0-9]+)(?:/chapters/([0-9]+))?/?$")


def workURL(value):
    if not isinstance(value, str):
        return None
    try:
        url = urlsplit(value.strip())
        if url.scheme not in ("https", "http") or url.hostname not in (
            "archiveofourown.org", "www.archiveofourown.org", "ao3.org",
        ):
            return None
        match = WORK_PATH.fullmatch(url.path)
        return match.groups() if match else None
    except ValueError:
        return None


def page(focus, ancestors):
    """Prefer the innermost browse buffer, even while the caret is unavailable."""
    seen = set()
    for obj in (focus, *reversed(ancestors)):
        try:
            buffer = obj.treeInterceptor
            if buffer is None or id(buffer) in seen:
                continue
            seen.add(id(buffer))
            root = getattr(buffer, 'rootNVDAObject', None)
        except Exception:
            continue
        for source, name in ((buffer, "documentURL"), (buffer, "documentConstantIdentifier"), (root, "value")):
            try:
                value = getattr(source, name, None)
            except Exception:
                continue
            result = workURL(value)
            if result:
                return buffer, result
    return None, None
