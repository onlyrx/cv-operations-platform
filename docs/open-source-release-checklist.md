# Open-source release checklist

## Legal

- Confirm the organization or contributors own the code being released.
- Review `LICENSE`, `NOTICE` and `THIRD_PARTY_NOTICES.md`.
- Do not bundle model weights, datasets or media without written provenance and
  redistribution approval.
- Preserve upstream licenses for any redistributed WVP or ZLMediaKit source.

## Security and privacy

- Run `npm run check:release` and the secret-scanning workflow.
- Review the complete Git history, not only the current working tree.
- Verify that no `.env`, database, master key, upload, capture, log or export is
  tracked.
- Start from an empty database and confirm the administrator password is
  required.

## Engineering

- Run `npm ci`, install `requirements.txt`, build, and execute the complete test
  suite on Linux.
- Build both Docker images and start `compose.yaml` with a new named volume.
- Verify login, model registration, dataset import, workflow execution and
  video upload against the empty installation.
- Record known limitations in the release notes. External GB28181,
  Kubernetes, model quality and 24-hour stability require environment-specific
  acceptance evidence.

