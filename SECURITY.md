# Security policy

## Supported versions

Fixes are made on the latest `main` branch.

## Reporting a vulnerability

Please do not describe the problem in a public issue, pull request or comment. Contact the
maintainer privately through [mskazemi.com](https://mskazemi.com), and include:

- what an attacker could do,
- the steps to reproduce it,
- the commit you tested.

Never send a real Zenodo token.

## Deposit mode

The optional deposit tools (`ZENODO_ENABLE_DEPOSIT=true`) can publish files under the token's account, and a
Zenodo record cannot be removed once published. They assume that a language model calling them may be steered by
text it has read. The server therefore limits uploads to one operator-chosen folder (no links, hidden or special
files), restricts changes to drafts it created itself, never sends the token to another host, and publishes only a
draft whose fingerprint the operator put in `ZENODO_PUBLISH_APPROVED`. Keep the upload folder free of anything
the model should not publish, and do not let the model write into it. Report weaknesses as described above.
