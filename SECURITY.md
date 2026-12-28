# Security policy

## Reporting a vulnerability

Please **do not open a public issue** for a security problem. Write to
[contact@gtaf.org](mailto:contact@gtaf.org) with "AI Software Product Factory security" in the
subject, and include:

- what an attacker could do, and what they need to start with;
- the steps, request or repository content that shows it;
- the version or commit you tested.

Remove real tokens, keys and private code from the report.

## Supported versions

Only the latest commit on `main` receives security fixes.

## What to know before you run it

- **It runs code written by an AI model.** That code runs in a Docker sandbox without secrets other
  than the model key and without open internet access. Keep the sandbox settings as they are unless
  you understand the effect, and use a dedicated, spend-limited model key.
- **The control API has no authentication.** Keep it on `127.0.0.1` or put an authenticating proxy
  in front of it.
- **The GitLab bot must be a Developer,** never a Maintainer or Owner, and the target branch must be
  protected.
- **Requests and repositories are untrusted input.** The factory fences and filters them, but a
  person must still review every Draft merge request.

The full model is in the [README](README.md#security-model) and in `docs/architecture.md`,
section 11. The tests that attack it are in `tests/security/redteam/`.
