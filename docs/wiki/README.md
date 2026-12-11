# Wiki updates for the Plex sign-in release

These are full copies of the wiki pages that change with verified Plex sign-in
linking and the locked dependencies. The wiki is a separate repository, so they
can't be updated in the same pull request.

**After this is merged to `main` and the new image is published**, replace the
matching pages on the [wiki](https://github.com/vancityactivist/vaultrequestrr/wiki)
with these files (paste each into the page's editor, or copy them into a clone
of `vaultrequestrr.wiki.git` and push). Then delete this `docs/wiki/` folder.

| File | What changed |
| --- | --- |
| `Account-Linking.md` | Rewritten for the Sign in with Plex flow: matching order, what the bot reads from Plex, why typed linking was removed, one Discord account per Seerr account, upgrade notes, troubleshooting |
| `Home.md` | Intro describes signing in with Plex |
| `Commands.md` | First-command and `/unlink` notes |
| `Troubleshooting-and-FAQ.md` | New messages: not confirmed yet, no Seerr account, already linked |
| `Development.md` | `requirements.in` + hash-locked `requirements.txt`, Dependabot, pip-audit in CI, weekly image rebuild |
