# ADR-0052: A path with a line break reaches no route

**Status:** Accepted
**Date:** 2026-12-02

## Context

Starlette compiles each route to a regular expression that ends in `$`. In Python, `$` matches at
the end of the text and also just before a newline that ends it. A request path is percent-decoded
before it is routed, so `/admin/v1/scopes/X%0A` was served as `/admin/v1/scopes/X`, and every other
route, on the admin API, the data plane and the probes, answered the same way under its path plus
`%0A`. The key, its scopes and the charge were checked as for the path without it, but a rule in a
proxy in front of the gateway, written for the exact path, did not apply. A `{name}` parameter also
takes a newline anywhere in it, and then reached a handler that looked the value up.

The fuzz work of the v0.1 review (FZ-02) gave the 404 for such paths the error shape, on the
belief that no route matched them; the trailing newline is the case it did not see.

## Decision

Both apps refuse a request whose percent-decoded path holds a carriage return or a line feed before
the router sees it (`gateway/line_breaks.py`), with the answer an unknown path already gets:
`not_found` in the error shape under `/admin/` (and anywhere on the admin port) and under `/v1/`,
Starlette's plain 404 elsewhere. No key is checked first, as for any other unknown path.

Only the line feed made an alias (every code point was tried against the route expressions). The
carriage return is refused with it because no route uses one and a proxy may end a line at either.

## Consequences

- No status code, error code or route is added. A path with a line break that matched no route was
  already a 404. One that a `{name}` parameter took (such as `/admin/v1/keys/a%0Ab` or
  `POST /admin/v1/keys/a%0A/revoke`) reached the operation, so its key was checked first: without a
  valid key it got 401, with one the handler's 404. It now gets 404 `not_found` before any key check,
  as does a path that aliased.
- A client that sent such a path to a working endpoint gets `not_found`. None is known: HTTP clients
  do not add a line break to a path they did not receive one in.
- Other ways to write the same path are unchanged: percent-encoding of any character, `%2F` for a
  slash in a scope path, and query strings. A proxy that matches paths should decode them first.
