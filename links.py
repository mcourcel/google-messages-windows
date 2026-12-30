"""Finding the web links in a text message."""

import re

# A bare address such as example.com counts only with one of these endings, so that a missing space
# after a full stop ("See you then.Bye") is not taken for a link.  With a path (bit.ly/abc) any ending will do.
ENDINGS = "com|org|net|edu|gov|ca|uk|us|io|info|biz|app|dev|tv|fm"
LINK = re.compile(
    r"https?://[^\s<>\"]+"
    r"|(?<![\w@.\-/])(?:"
    r"www\.[^\s<>\"]+"
    r"|(?:[a-z0-9\-]+\.)+(?:[a-z]{2,}(?::\d+)?/[^\s<>\"]*|(?:" + ENDINGS + r")(?![\w@\-]|\.\w))(?:\?[^\s<>\"]+)?"
    r")", re.IGNORECASE)
CLOSERS = {")": "(", "]": "[", "}": "{"}


def trim(link):
    """Leave off the punctuation of the sentence around the link, but keep brackets that belong to it."""
    while link:
        last = link[-1]
        if last in ".,;:!?'*\u2019\u201d\u2026" or (last in CLOSERS and link.count(last) > link.count(CLOSERS[last])):
            link = link[:-1]
        else:
            break
    return link


def find(text):
    """The addresses in the text, in order, each once, ready for the browser."""
    found = []
    for match in LINK.finditer(text or ""):
        link = trim(match.group())
        if not re.match(r"https?://", link, re.IGNORECASE):
            link = "https://" + link
        if re.match(r"https?://\w", link, re.IGNORECASE) and link not in found:
            found.append(link)
    return found


def site(link):
    """The site a link goes to, to say when opening it."""
    host = re.split(r"[/?#\\]", link.split("://", 1)[1])[0].rsplit("@", 1)[-1]
    return host[4:] if host.lower().startswith("www.") else host
