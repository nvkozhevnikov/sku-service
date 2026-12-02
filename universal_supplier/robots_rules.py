"""robots.txt evaluation after RFC 9309, for supplier collection.

urllib.robotparser is not used because it:
- rewrites ``Disallow: /?`` to ``Disallow: /`` (urlunparse drops an empty
  query), so a rule meant for "home page with parameters" blocks the site;
- treats ``*`` and ``$`` literally, so wildcard rules never match;
- applies the first matching rule instead of the longest one.

Rules here: the group whose product token equals ours, else the ``*`` group
(groups with the same agent are merged); the longest matching rule wins, and
on a tie ``Allow`` wins; ``*`` matches any sequence, a final ``$`` anchors the
end; an empty ``Disallow`` allows everything. Paths and rules are compared in
one percent-encoding, so a Cyrillic rule matches an encoded URL.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
import re
from urllib.parse import quote, unquote, urlsplit

SAFE = "/?&=:@!$'()*+,;~-._"


def _encode(text):
    # One encoding for rules and URLs: decode, then encode everything except SAFE.
    return quote(unquote(text), safe=SAFE)


@dataclass(frozen=True)
class RequestRate:
    requests: int
    seconds: float


class RobotsRules:
    def __init__(self, lines, agent):
        self._token = agent.split('/', 1)[0].strip().lower()
        groups = []                     # [(agents, [(name, value)])]
        agents, body = [], []
        for raw in lines:
            line = raw.split('#', 1)[0].strip()
            if ':' not in line:
                continue
            name, value = (part.strip() for part in line.split(':', 1))
            name = name.lower()
            if name == 'user-agent':
                if body:
                    groups.append((agents, body))
                    agents, body = [], []
                agents.append(value.lower())
            elif agents:
                body.append((name, value))
        if agents:
            groups.append((agents, body))
        own = [rules for names, rules in groups if self._token in names]
        chosen = own or [rules for names, rules in groups if '*' in names]
        directives = [item for rules in chosen for item in rules]
        self._rules = []
        self._delay = None
        self._rate = None
        for name, value in directives:
            if name in ('allow', 'disallow'):
                if not value:
                    continue            # "Disallow:" with no path allows all
                anchored = value.endswith('$')
                body_text = value[:-1] if anchored else value
                pieces = [re.escape(_encode(piece)) for piece in body_text.split('*')]
                pattern = '^' + '.*'.join(pieces) + ('$' if anchored else '')
                size = len(_encode(body_text.replace('*', '')))
                self._rules.append((size, name == 'allow', re.compile(pattern)))
            elif name == 'crawl-delay':
                try:
                    delay = float(value)
                except ValueError:
                    continue
                if math.isfinite(delay) and delay >= 0:
                    self._delay = max(self._delay or 0.0, delay)
            elif name == 'request-rate':
                match = re.fullmatch(r'\s*(\d+)\s*/\s*(\d+(?:\.\d+)?)\s*([smh]?)\s*', value)
                if match and int(match[1]) > 0:
                    seconds = float(match[2]) * {'': 1, 's': 1, 'm': 60, 'h': 3600}[match[3]]
                    self._rate = RequestRate(int(match[1]), seconds)

    def can_fetch(self, agent, url):
        parsed = urlsplit(url)
        path = _encode(parsed.path or '/')
        if parsed.query:
            path += '?' + _encode(parsed.query)
        best = None
        for size, allow, pattern in self._rules:
            if pattern.search(path) and (best is None or (size, allow) > best):
                best = (size, allow)
        return True if best is None else best[1]

    def crawl_delay(self, agent):
        return self._delay

    def request_rate(self, agent):
        return self._rate
