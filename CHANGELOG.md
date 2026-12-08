# Changelog

Notable changes to this repository, newest first. One line per change.

## Unreleased

### Added

- Helm: Z-Image-Turbo text-to-image chart served by vLLM-Omni on an A40-48C
  node; only image generation is routed, from KTH cluster networks, with an API key.
- Open WebUI: Questionnaire Data Cleanup Event deleting a user's questionnaire
  answers from whale-auth-tools when the account is deleted.
- Open WebUI: ALTCHA Browser Gate Event serving a browser check for the NGINX
  proxy; clearance persists across tabs and cross-site links.
- Open WebUI: Registration Questionnaire Event asking pending users about
  affiliation and planned use; answers are stored in whale-auth-tools.
- Repo: `CHANGELOG.md` and a `sync-changelog` agent skill that keeps it updated.

### Changed

- Open WebUI: Registration Questionnaire sends the account ID to whale-auth-tools
  so answers can be deleted with the account.
- Open WebUI: Account Approval Notification returns users approved without a
  questionnaire submission to pending (`require_questionnaire`, default on).
- Open WebUI: Condensed the Functions README to setup, settings, and key caveats.
