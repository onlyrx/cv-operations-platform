# Third-party notices

The repository contains integration code for third-party systems. Each
component remains subject to its own license. The platform's Apache-2.0 license
does not relicense those components or any content processed by the platform.

## Runtime integrations

- WVP-GB28181-pro: MIT License, copyright (c) 2020 swwhaha. The deployment
  helper retrieves a pinned upstream revision; the upstream license and
  copyright notice must remain with redistributed copies.
- ZLMediaKit: obtained through the WVP deployment process and governed by its
  upstream license. It is not part of the platform source distribution.
- Label Studio, Kubernetes, Argo Workflows, Triton Inference Server, vLLM and
  compatible model APIs are optional external services and are not bundled.

## Application dependencies

The JavaScript and Python dependencies are declared in `package-lock.json` and
`requirements.txt`. Their licenses include MIT, BSD, ISC and Apache-2.0. A
release maintainer must regenerate the dependency inventory and review it
before every tagged release.

## Excluded assets

Model weights, datasets, annotations, sample images, video recordings,
training outputs and production databases are intentionally excluded. Do not
add any such asset unless its provenance and redistribution terms are recorded
and reviewed separately.

