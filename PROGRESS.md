# Progress: issue #202, image generation (working log, delete before merge)

A plan and log for the work on this branch, so that it survives a new session. It is not
documentation; remove it in the last commit before the pull request merges.

## Plan

1. OpenAI GPT Image: `/v1/images/generations` and `/v1/images/edits`, catalog mode `image`,
   M-55, ADR-0065. **Done**; first in draft #203, now in draft #205 from
   `feat/gpt-image-generation` (the old branch name failed the `branch-name` check).
2. Lower the two cautious holds. **Done**: reference pictures held at a measured 1,920 tokens;
   `models.<alias>.image_defaults` for size and quality left to the model.
3. CI green on #203. **In progress**, see Open below.
4. Independent security-focused review of #203 (CONTRIBUTING.md section 4), findings fixed or
   reported. **Review done**; fixes in 50e72ed, f266d85 and 93e42ba (an edit's input held once
   per picture made). A second independent review of those fixes found no new money path; its small findings are fixed.
5. Gemini image models, on the same mode, through `/v1/images/generations` translated by the
   Google adapter (ADR-0065 point 7). **Not started**: waits for #203's review, since review may
   change the mode. Needs a new session, which can read `GEMINI_API_KEY` from the environment.

## Open

- `commit-messages` check: the tool appends a footer with a link to the pull request description
  on every edit; the maintainer removes it by hand. Do not edit the description from the tool.
- Not checked: whether OpenAI's data residency hosts serve the Images API.
- Pre-existing, not this branch's: `tests/integration/test_kill_unsent.py` fails when the HTTPS
  proxy variables are set (run gates with them unset in a proxied session).

## Log

- 2026-12-18: OpenAI half implemented, gated, live-checked through the gateway (0.066 USD);
  draft #203 opened.
- 2026-12-18: eleven measured edits (0.36 USD): no reference picture above 1,536 tokens, mask
  free; bundled bound 1,920. `image_defaults` added. All gates passed on f70868b.
- 2026-12-18: CI found a new HIGH CVE in shadow-utils in the base image (fails every pull
  request); upgraded in the Dockerfile (dbdc6ec). Comment on #203 names the two blockers that
  need the maintainer.
- 2026-12-18: CI green on bbba777 except branch-name and commit-messages (both need the
  maintainer). Independent review received; fixes in 50e72ed and f266d85.
- 2026-12-19: maintainer chose to fix the edit-input finding as an ordinary pre-merge fix
  (93e42ba) and to move to `feat/gpt-image-generation`; all gates passed on 93e42ba.
- 2026-12-19: #203 closed, #205 opened from `feat/gpt-image-generation` (the old branch could not be
  deleted from the session). Second review's findings fixed; review record posted on #205.
