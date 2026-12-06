# Releasing

How the maintainer ships a release. Contributors do not need this page; [CONTRIBUTING.md](../CONTRIBUTING.md)
covers changes and pull requests.

## Normal release

1. **Release commit.** A pull request that bumps `version` in `pyproject.toml`, runs `uv lock` (the
   lock records the project version) and turns `## [Unreleased]` in `CHANGELOG.md` into
   `## [X.Y.Z] - YYYY-MM-DD` with a fresh empty `## [Unreleased]` above it. It also adds the `Changed`
   lines of [price updates](#price-updates). Merge it once CI is green.
2. **Tag, do not draft a release.** Once [before the tag](#before-the-tag) is answered, push the tag
   on the merged commit: `git tag vX.Y.Z <sha> && git push origin vX.Y.Z` (the tag ruleset lets only
   the maintainer create `v*` tags). Do not create the GitHub Release by hand: the release workflow
   creates it from the CHANGELOG section once everything is published, and a Release that already
   exists makes that last step fail.
3. **Approve the `release` environment** twice in the workflow run: the image job and the PyPI job
   each wait for it. The `check` job first verifies that the tag matches the project version and that
   the CHANGELOG has a non-empty section for it.
4. **Check** what was published, by [after the release](#after-the-release).

### Before the tag

Copy this list into the release pull request and answer every line there, with links (a security release
keeps it [private](#security-release)). A line that is not met is written as not met, and nothing is tagged
before the maintainer has read it. Public items only: until its advisory is published, what is in the
scope of [SECURITY.md](../SECURITY.md) is not listed, counted or hinted at here.

- [ ] **Open work**, read from the tracker now (`gh issue list`, `gh pr list`), never from memory: what
  is open, and which public issues the release notes name as known and not fixed.
- [ ] **Reviews** (CONTRIBUTING sections 4 and 6), one row per pull request since the last tag that needs
  a security-focused review or that the maintainer is told first, from `git log --oneline vX.Y.Z..HEAD`.
  Every cell is a link, "not needed" or "missing"; a release review is a comment on the release pull
  request or a file in [reviews/](reviews/).

  | Change | Review, not by its author | Maintainer's answer (reviewed, delegated) |
  |---|---|---|
  | #N | security-focused review | |
  | everything since the last tag | code review; security review | |

  A **price-only** patch release needs no review rows. It is one whose only changes since the last tag
  are price watch pull requests that change nothing but `src/spendgate/catalog/prices.yaml`, each
  reviewed against the providers' pages before it merged ([price updates](#price-updates)), and a
  release commit that changes nothing but the version (`pyproject.toml` and spendgate's own entry in
  `uv.lock`) and `CHANGELOG.md`. A price edited by hand, another file in a price pull
  request, or any other change since the last tag makes it a normal release, with its reviews.

- [ ] **Price watch:** each of its pull requests since the last tag has its `Changed` line.
- [ ] **Docs sweep:** the change table (CONTRIBUTING section 4) walked over the whole diff since the last
  tag; versions, counts and "not yet" statements in the pages it names still hold.
- [ ] **Upgrade note:** one, and every `Changed` and `Security` entry, and every `Fixed` entry that makes
  something stop working, is either in it or needs nothing from anyone.
- [ ] **Version:** the number fits what the section contains (SemVer, CONTRIBUTING section 4).
- [ ] **CI** is green on the merged release commit on `main`.

Releases 0.5.0 and 0.6.0 shipped without the reviews this list now requires.

### After the release

- [ ] **PyPI** has the version, and it installs and starts in a clean environment (`spendgate --version`).
- [ ] **Images:** `docker buildx imagetools inspect ghcr.io/jmmfcoutinho/spendgate:X.Y.Z`, and the same
  for `X.Y.Z-full`, each list `linux/amd64` and `linux/arm64`, and the signature of each verifies
  ([local.md](deploy/local.md#container-image)).
- [ ] **GitHub Release** exists and its text is the changelog section.
- [ ] **Advisories** that name this version as patched are published, once PyPI has it.
- [ ] **Roadmap and issues:** finished items are under "Done" with the version; the issues the release
  fixes are closed.

## Price updates

The daily price watch ([catalog-how-to.md](catalog-how-to.md#12-how-prices-stay-current)) opens one
pull request from `prices/daily-watch`, authored by `github-actions[bot]`.

1. **Review it** against the providers' pages, as that section says. Its CI run is a
   `workflow_dispatch` run that the price-watch workflow starts on the branch; it reports the
   required `CI gate` check on the head commit. If it is missing (the dispatch failed), start it:
   `gh workflow run ci.yml --ref prices/daily-watch`.
2. **Squash-merge** it once `CI gate` is green and you have approved it. Its commit is unsigned; the
   squash commit GitHub makes on `main` is signed, which is what the `main` ruleset requires. The
   pull request does not touch `CHANGELOG.md`, so that daily updates never conflict.
3. **Ship it in a patch release** (a normal release, `X.Y.Z+1`): the release commit adds a `Changed`
   line to the CHANGELOG naming the price pull request and the ids whose prices changed. A merged
   price change waits for no other work: until it is released, installs keep the old prices. With
   nothing else in it, the release is [price-only](#before-the-tag) and needs no release review.

## Security release

Nothing about a vulnerability (see [SECURITY.md](../SECURITY.md)) is public before the maintainer merges
its fix from the advisory page (step 4): no issue, pull request, branch, commit message or comment. The
merge makes the fix, its commit messages and its changelog section public. From there until the advisory
is published (step 6), nothing is added to them beyond the tag and the release made from it. If CI on
`main` fails, the correction goes through the advisory page again, or is a commit that says only what CI
reported; the maintainer decides. Be ready to tag and approve at once: until step 6 the fix is public and
the advisory is not.

The answers to [before the tag](#before-the-tag) and the review record are kept in a private file of the
maintainer's, with the evidence, and never only in the temporary fork: "Publishing a security advisory deletes
the temporary private fork" ([GitHub's documentation][publish], read 2026-11-30). Whether the advisory's
own comments outlast publication is not documented there, so do not rely on them.

[publish]: https://docs.github.com/en/code-security/security-advisories/working-with-repository-security-advisories/publishing-a-repository-security-advisory

1. **Draft the advisory** on the Security tab (New draft security advisory): title, summary, details,
   proof of concept, impact, affected and patched versions, CVSS and CWEs. Check every statement
   against the code of the affected version before saving.
2. **Build the fix locally**, on top of the current `main`, with the release commit (step 1 of a normal
   release) as its last commit. Run every gate locally (`make -k check`, the Postgres suite and
   `make load`): GitHub Actions do not run in the temporary private fork. Rebase onto the current
   `main` right before pushing; GitHub merges without any local merge driver, so a stale branch can
   conflict in `CHANGELOG.md` on the advisory page.
3. **Start a temporary private fork** from the advisory page, push the branch to it and open a pull
   request there against `main` (a normal one, not a draft).
4. **Merge from the advisory page.** The pull request page only says that merging is done from the
   advisory. On the advisory page, leave the repository rules as they are: tick **Merge and bypass
   branch protections** and click **Merge pull request**. The required `CI gate` check never reports
   in a private fork, and the bypass is how a repository admin merges anyway.
5. **Wait for CI on `main`** to pass on the merged result, then tag and approve as in a normal release.
6. **Publish the advisory** once the patched version is on PyPI. Requesting a CVE is optional and
   helps scanners other than Dependabot match the advisory.

## Merging a stack of pull requests

When several pull requests build on each other (each one's base is the previous one's branch), merge
them in order with a merge commit. A squash merge rewrites the merged commits, so every later pull
request in the stack then conflicts and has to be rebased and re-run before it can merge.

- **The bypass is needed.** The `main` ruleset allows only squash merges and requires a code owner's
  review, so the maintainer merges with the admin bypass: `gh pr merge <n> --merge --admin
  --match-head-commit <full head sha>`, one pull request at a time, in order.
- **Check the base first.** Deleting the previous branch after its merge retargets the next pull
  request to `main` automatically; wait until it shows `main` and GitHub has computed whether it can
  merge.
- **A retarget does not re-run CI.** The `pull_request` trigger does not fire on a base change, so
  the green run on the pull request is the one made against the old base. It still covers what lands
  when merging the head into `main` yields exactly the head's tree:
  `git merge-tree --write-tree origin/main <head>` equals `git rev-parse <head>^{tree}`. If it does
  not (`main` moved, or a conflict), merge `main` into the branch and let CI run again.
