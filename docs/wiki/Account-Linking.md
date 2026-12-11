# Account Linking

Linking is the core idea of VaultRequestrr: every request is submitted to Seerr as the **requester's own Seerr user**, so their per-user quotas and permissions apply.

## How it works

1. A user runs `/movie`, `/tv`, `/anime`, `/issue` or `/invite`.
2. If they aren't linked yet, the bot replies (only they can see it) with two buttons:
   - **Sign in with Plex**: opens Plex's own sign-in page. The user signs in (if needed) and approves **VaultRequestrr**.
   - **I've signed in**: pressed back in Discord once they've approved.
3. The bot asks Plex which account just signed in and finds the matching Seerr user by, in order:
   1. the **Plex account ID** (Seerr stores this for every user imported from Plex),
   2. the Plex account's **email**,
   3. the Plex account's **username**.

   Display names are never used for matching.
4. The link is saved (SQLite) and the Discord ID is written back into the user's Seerr notification settings, so it's also visible in the Seerr UI.
5. The original command carries on: the search results appear, the request is submitted, the issue form opens, or the invite prompt appears.

From then on, every request, issue and invite from that Discord user is attributed to their Seerr account automatically.

### What VaultRequestrr sees from Plex

Signing in gives the bot a short-lived Plex login, which it uses **once** to read the account's ID, username and email, and then throws away. It is never stored or logged, and it isn't used to access the user's Plex libraries.

### Why sign-in is required

Earlier versions asked users to *type* their Plex username or email. Because nothing checked that the account was theirs, any server member could link themselves to someone else's account, then request under that person's permissions (for example skipping approval), use up their quota and receive their notification DMs. Signing in with Plex proves ownership.

### One Discord account per Seerr account

If a Seerr account is already linked to a **different** Discord account, the bot refuses the new link and tells the user to ask an admin. An admin can unlink the old account on the dashboard **Links** page. Links for other platforms (such as Home Assistant links created through the REST API) don't count: the same person can be linked on Discord and Home Assistant.

## Managing links

- Users can check their link with `/linkstatus` and remove it with `/unlink` (they'll be asked to sign in again on the next command).
- Admins can **unlink or remap** any user on the [[Admin Dashboard]] **Links** page, and set per-user [[Plex Invites]] caps there. Remap still accepts a typed Plex username/email, because only the dashboard admin can use it.
- The REST API (`POST /api/v1/links`) also links by typed Plex username/email. It requires an API key minted by the admin, so treat those keys like the dashboard password.

## Upgrading from a version with typed linking

Existing links are kept as they are, so users don't have to link again. Because those links were never verified, it's worth a look at the **Links** page after upgrading: check that each Discord user is linked to the Seerr account you expect, and unlink any that look wrong. Unlinked users simply sign in with Plex on their next command.

## Disabling the link requirement

Set `REQUIRE_LINKING=false` to let users request without linking. Unattributed requests then fall back to `DEFAULT_SEERR_USER_ID`: a single shared Seerr user, which means shared quota. See [[Configuration]].

## Troubleshooting

- **"Plex hasn't confirmed your sign-in yet"**: the user pressed **I've signed in** before approving on Plex's page. Click **Sign in with Plex**, approve, then press the button again.
- **"Your Plex account doesn't have a Seerr account yet"**: have the user log into Seerr once with Plex so their account is imported, then press **I've signed in** again (no need to restart the command).
- **"That Plex account is already linked to a different Discord account"**: an admin needs to unlink the old Discord account on the **Links** page first.
- **The buttons stopped working**: the prompt expires after 10 minutes. Run the command again for a fresh one.

More in [[Troubleshooting and FAQ]].
