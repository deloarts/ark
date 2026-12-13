## What and why

<!-- What this changes and the reason for it. Link the issue if there is one. -->

## Interface

Apps depend on the interface, not on the code: the env, the HTTP API, the backup folder layout and the restore command, as `docs/interface.md` describes them.

- [ ] Nothing an app or an operator can see changes.
- [ ] Something they can see changes, and:
  - [ ] `docs/interface.md` describes the new behaviour, and the `contract` skill agrees with it.
  - [ ] `openapi/openapi.json` is regenerated (`make api`) when a route or a model changed.
  - [ ] Older backups still verify and restore, or the CHANGELOG says how to handle them.

SemVer level of this change (docs/RELEASING.md section 1):

- [ ] patch: a fix, nothing an app can see changes
- [ ] minor: added behaviour, or before 1.0 any interface change
- [ ] major: after 1.0 only, removes or breaks something an app relies on

## Checks

- [ ] `make gates` and `make test` pass; `make test-integration` passes when runs, sources, restore, verify, encryption or the cloud tier changed.
- [ ] A line under `[Unreleased]` in `CHANGELOG.md` for every change an operator or an app notices.
- [ ] No password, key, token or identity is printed, logged or passed on a command line.
