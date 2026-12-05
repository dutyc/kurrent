# Contributing

Kurrent is led by a small group of maintainers, with AI used for assisted implementation. Contribution is assessed not by code volume but by understanding of the system's load-bearing structure.

## Repository layout

- **`control_plane/`** — FastAPI control plane: declaration validation, routers, PKI, ledgers, audit, and background tasks.
- **`storager/agent/`** — Storage-node host Agent: certificate bootstrap, master scanning, credential delivery, backend orchestration.
- **`storager/nvmeof/nvmet-host/`** — NVMe/TCP host management service: configfs, subsystems, ports, DH-HMAC-CHAP.
- **`cli/`** — Single-binary CLI written in Go.
- **`webui/`** — React management UI and nginx deployment.
- **`tftp/`, `dnsmasq/`** — Boot scripts, first-hop firmware, and DHCP configuration.
- **`docs/`** — Bilingual documentation site (VitePress); the API reference lives in `docs/reference/api/`.
- **`tests/`** — Python tests, deployment probes, and test tooling.
- **`about/`** — Architecture, roadmap, and project notes.

The repository tracks products, verification, and public documentation only. Upstream reference sources, audit evidence, design blueprints, personal deliverables, and old documentation snapshots live under the local `.local/` directory; runtime data such as disk images is pointed at an out-of-repository directory by `spec.agent.diskDir` / `KURRENT_DISK_DIR`. Neither is versioned.

Firmware lives in the separate `dutyc/kurrent-firmware` repository, which maintains only iPXE difference patches and build assets.

## Build and test

| Target | Command |
| --- | --- |
| Docs | `npm ci && npm run docs:build` |
| Docs (Pages form) | `VITEPRESS_BASE=/kurrent/ VITEPRESS_NO_CLEAN=1 npm run docs:build` |
| CLI | `mkdir -p bin && cd cli && go vet ./... && go test ./... && go build -o ../bin/kurrent .` |
| Control plane and nodes | `.venv-linux/bin/python -m pytest tests/ -q` |
| WebUI | `cd webui/app && npm ci && npm test && npm run build` |
| Deployment probe | `bash tests/deploy/probe_edge.sh` against a running deployment |

Python tests must be limited to `tests/`.

Changes touching the boot chain, credentials, or data plane need an end-to-end verification on real hardware or QEMU in addition to unit tests, with evidence in the PR.

## Documentation rules

- Chinese is the default site and `/en/` is its isomorphic English mirror; add or change pages in pairs and keep the page sets aligned.
- Interfaces are authoritative in the bilingual pages under `docs/reference/api/`, maintained as a synchronized pair.
- Internal risk identifiers, trust-level codes, and test counts must not appear; state facts with descriptive names.
- Unimplemented capabilities must not be described as implemented; the roadmap and current boundaries must match the code.
- Site-internal links use relative `.md` paths; manual links on the homepage must remain compatible with GitHub Pages `.html` output.
- Documentation uses a formal engineering register; manifestos, command-style instructions, and placeholders are excluded.

## AI assistance

AI is used in this project to generate implementation, tests, and refactoring. The division of responsibility:

- **Syntax and implementation can go to AI**; architectural judgment, boundary drawing, and state ownership stay with people.
- AI tools are driven by people and are not independent contributors; changes produced with their assistance remain the responsibility of the person directing the work, who must run the actual builds and tests and report measured results before submitting. Unattended, purely automated submissions are not accepted.
- Development must be premised on understanding the system architecture: a PR author can explain where the change sits in the load-bearing structure and what it affects, rather than merely restating implementation details.
- Implementation-level imperfections are acceptable and can be iterated; changes that break load-bearing structure are not.
- A change whose rationale cannot be explained beyond what was changed should begin as an Issue; that is more valuable than a direct PR.

## Issues and pull requests

Issues are for:

- architecture and boundary questions;
- requirements and usage scenarios;
- reproducible defects;
- documentation errors.

PRs are for:

- changes with a clear boundary and a verifiable outcome;
- implementation after direction has been agreed;
- tests and documentation updated together.

A PR description should include:

1. the problem the change solves;
2. the boundaries and state ownership involved;
3. how it was verified and the result;
4. impact on existing deployments or upgrades.

Keys, tokens, private keys, PSKs, and unredacted audit logs must not be pasted into an Issue or PR. Security-sensitive matters should be raised with the maintainers privately before the disclosure scope is determined.

## Commit conventions

- Conventional Commits with English subject and body;
- commits split by topic, with unrelated changes kept separate;
- docs, tests, and implementation in the same themed commit;
- runtime state, credentials, build outputs, and local configuration excluded from commits.

## License

The project uses the Apache License 2.0. Submitting a contribution means agreeing to publish it under the same license.

## What's next

- [Project Overview](../concepts/overview.md)
- [Architecture Overview](../concepts/architecture/index.md)
- [Roadmap](./roadmap.md)
- [Configuration Reference](../reference/configuration.md)
