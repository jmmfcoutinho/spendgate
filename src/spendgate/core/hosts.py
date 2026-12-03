"""The host a deployment's `base_url` names, read one way for every decision that depends on it."""

import re
from urllib.parse import urlsplit

# IDNA reads these as full stops too: the HTTP client sends a host written with them to the
# host written with `.`.
_OTHER_DOTS = re.compile("[\u3002\uff0e\uff61]")  # ideographic, fullwidth, halfwidth


def url_host(url: str) -> str:
    """The host of `url` in lower case, with IDNA's full stops as dots and without the final dot of
    a fully qualified name: `https://EU.api.openai.com./v1` -> `eu.api.openai.com`; "" if none.

    Whether a host is a provider's own API (what a rejected call costs, M-28) and which OpenAI data
    residency host it is (what every call costs, M-45) both come from this reading: read two ways,
    one host could take the regional price and still be charged as anyone else's on a rejected
    call. Where the HTTP client (httpx) accepts a URL with an ASCII host, it reads the same host
    (a non-ASCII one it writes in its `xn--` form, which no provider domain matches either way).
    """
    try:
        host = urlsplit(url).hostname or ""
    except ValueError:  # e.g. an unclosed `[` in an IPv6 literal
        return ""
    # `hostname` lower-cases only up to a `%` (an IPv6 zone): `KR%.API.OPENAI.COM` stays upper case
    return _OTHER_DOTS.sub(".", host).rstrip(".").lower()
