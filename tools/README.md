# Tools Workstream

`tools/` is the top-level namespace for developer-facing tooling that supports `xsai-env` workflows.

Related helper code also lives under:

- `scripts/` for top-level shell helpers
- component-local tool directories such as `NEMU/tools/` and `XSAI/tools/`

## Scope

- Automation helpers
- Analysis or inspection tools
- Packaging, reporting, or repository-maintenance helpers

## XSAI performance simulator

`tools/xsai-perf-sim` is a private, optional submodule. With repository
access, run these commands from the `xsai-env` root:

```bash
git submodule update --init --checkout -- tools/xsai-perf-sim
make -C tools/xsai-perf-sim -j2 check-host
export XSAI_PERF_SIM="$PWD/tools/xsai-perf-sim/build/xsai-perf-sim"
"$XSAI_PERF_SIM" --rtl-config DefaultMatrix2TopsConfig --dump-config
```

Repeat the `--checkout` command after a change to the pinned commit. Ordinary
submodule updates skip this module. The simulator runs bare-metal binaries
without QEMU; see its README for supported RTL presets and modeling limits.

## Rules

- Prefer small, deterministic tools with clear ownership.
- Do not let `tools/` become a hidden source of architectural truth that the real subsystem cannot derive.
- If a tool encodes an interface contract, document that contract in the owning subsystem and keep the tool aligned with it.

See `../docs/workstreams.md` for the full subsystem map and coupling rules.
