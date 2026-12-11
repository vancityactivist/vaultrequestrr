# Development

## Running from source

Requires Python 3.12.

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python -m vaultrequestrr
```

## Tests

```bash
pip install -r requirements-dev.txt
pytest
```

## Dependencies

- `requirements.in` lists the direct dependencies as version ranges. Minimums are kept at releases with no known vulnerabilities.
- `requirements.txt` is generated from it with exact versions and hashes. The Docker image installs it with `pip install --require-hashes`, so a build can't silently pick up a different or tampered package.
- After changing `requirements.in`, regenerate the lock **with Python 3.12** (the image's version):

  ```bash
  pip install pip-tools
  pip-compile --generate-hashes --strip-extras --output-file=requirements.txt requirements.in
  ```

- Dependabot opens weekly update PRs against `dev` for Python packages, GitHub Actions and the Docker base image (`.github/dependabot.yml`).

## Project layout

| Path | Purpose |
| --- | --- |
| `vaultrequestrr/bot.py` | Discord bot setup and lifecycle |
| `vaultrequestrr/cogs/` | Slash-command cogs: `requests.py`, `issues.py`, `invites.py` |
| `vaultrequestrr/seerr.py` | Seerr API client |
| `vaultrequestrr/arr.py` | Direct Radarr/Sonarr API client |
| `vaultrequestrr/plex.py` | Plex (invites, OAuth) integration |
| `vaultrequestrr/linking.py` | Plex → Seerr account linking (verified Plex sign-in, admin remap) |
| `vaultrequestrr/link_ui.py` | Discord "Sign in with Plex" prompt |
| `vaultrequestrr/approvals.py` | Pending-request approval flow |
| `vaultrequestrr/issue_actions.py` | Issue re-grab/resolve lifecycle |
| `vaultrequestrr/notifications.py` | Webhook + poller DM delivery |
| `vaultrequestrr/web.py` | Admin dashboard (and webhook endpoint) |
| `vaultrequestrr/store.py` | SQLite persistence |
| `vaultrequestrr/config.py` | Environment/config handling |
| `tests/` | Pytest suite |

## CI and releases

- GitHub Actions runs the test suite on every push/PR and fails if `pip-audit` finds a known vulnerability in the locked dependencies (`ci.yml`).
- The Docker image is published to GHCR as `ghcr.io/vancityactivist/vaultrequestrr` (`docker-publish.yml`) on pushes to `main`, on `v*` tags, and **every Monday** so base-image security fixes are picked up even without code changes.
- An Unraid template lives at `unraid/vaultrequestrr.xml` — see [[Installation]].

## Contributing

Issues and PRs are welcome at <https://github.com/vancityactivist/vaultrequestrr>. Please run `pytest` before submitting.
