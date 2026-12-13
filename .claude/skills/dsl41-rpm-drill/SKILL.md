---
name: dsl41-rpm-drill
description: Rehearse the reference offline RPM upgrade from state 29 to v2.2.0 on a disposable Rocky 8 host, or check saved drill evidence. Excludes live deployments and the single-package example.
---

For maintainers checking the reference RPM. Follow the [packager procedure](../../../docs/deploy.md#rehearse-the-reference-rpm-upgrade).

- For existing evidence, run only the documented `--check` command. Report missing or inconsistent files. Never source or execute the evidence.
- For an authorized rehearsal, use the [driver](../../../scripts/offline/drill/run.py) with a trusted local image and a fresh private directory. Select `--lifecycle` for the additional failed installation and erase cases. Never supply a site root or publish either RPM.
- Stop on failure. Keep the directory and report the failing phase and first diagnostic. Check container identity and ownership before any cleanup. Never retry a transaction in the same container.
- Report the source pins, image and architecture, profiles exercised, cut, retained history and evidence location. Distinguish a saved check from fresh execution. The local drill does not approve a release.
