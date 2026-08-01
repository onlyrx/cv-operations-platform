# Contributing

## Development setup

Use Node.js 20 or newer and Python 3.10 or newer.

```bash
npm ci
python -m pip install -r requirements.txt
```

Set the variables described in `.env.example`, then run the API and frontend
in separate terminals:

```bash
npm run dev:api
npm run dev
```

## Change requirements

- Keep production databases, credentials, models, media and generated evidence
  outside the repository.
- Add focused tests for changed behavior and preserve existing API contracts.
- Run `npm run check:release`, `npm run build` and `npm run test:api` before
  opening a pull request.
- Document new environment variables and third-party runtime dependencies.
- Do not weaken authentication, audit logging, path validation or production
  approval gates to make a test pass.

By submitting a contribution, you agree that it is licensed under Apache-2.0
and that you have the right to submit it.

