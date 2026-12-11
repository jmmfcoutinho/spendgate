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


# The providers' own API hosts; a domain counts with its subdomains. They are as narrow as we could
# write them, so that a server a customer runs under the same parent is not taken for the API (a VM
# is `<name>.<region>.cloudapp.azure.com`); that none is inside them is our reading.
OPENAI = ("api.openai.com",)
ANTHROPIC = ("api.anthropic.com",)
AZURE_OPENAI = (
    "openai.azure.com",
    "openai.azure.us",
    "openai.azure.cn",
    "services.ai.azure.com",
    "cognitiveservices.azure.com",
    "cognitiveservices.azure.us",
    "cognitiveservices.azure.cn",
)


def at_host(base_url: str, *domains: str) -> bool:
    """Whether `base_url` is the provider's own API (a domain or a subdomain of it).

    A documented "not billed" is the provider's promise for its own service. Behind a `base_url`
    of anyone else (LiteLLM, another cloud, a proxy) the same status can follow billed work.
    """
    host = url_host(base_url)  # as residency_region reads it (M-45)
    return any(host == d or host.endswith("." + d) for d in domains)
