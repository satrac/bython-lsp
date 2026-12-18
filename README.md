# bython-lsp

An LSP proxy that lets [basedpyright](https://github.com/DetachHead/basedpyright)
analyze Bython `.by` brace-syntax modules, plus runner/debug adapter scripts
that let debugpy set breakpoints in `.by` source.

The runtime translator comes from the packaged `bython-runtime` project
(`bython_runtime`, sibling checkout `../bython-runtime/src`, or an installed
package). It falls back to the legacy `../bython-runtime-sample/brace_import.py`;
`BYTHON_RUNTIME_DIR` may override the runtime project location. The proxy reuses
the translator so `.by` semantics stay identical.

## How it works

```text
editor (Neovim / VS Code)
        │  LSP over stdio, language=bython, original .by/.py URIs
        ▼
bython_lsp.py proxy
  ├─ LSP checks if .by: translate with line-preserving mapping
  ├─ builds a temporary mirror workspace:
  │    .by  -> translated .py files
  │    .py/.pyi/config files -> symlinks to originals
  ├─ forwards translated docs/requests to basedpyright
  └─ maps diagnostics/hover/edits/URIs back to original files
        │
        ▼
basedpyright-langserver --stdio
```

Because translation preserves line numbers:

- Diagnostics, hover, completion, signature help, definitions, references,
  document symbols, highlights, inlay hints, semantic tokens, rename/code
  actions, and pull/push diagnostics map back to `.by` lines/columns.
- Cross-language navigation works in both directions: ordinary `.py` files can
  go to definitions in `.by` modules, and `.by` modules can go to `.py` files.
- The temporary mirror is removed when the proxy exits.

Limitations: single workspace root; lazy resolve for completion/code-action/
inlay-hint items is disabled in the advertised capabilities (core completions
and edits work, but provider-specific resolve docs are not requested);
formatting is not provided by basedpyright and is not mapped.

## Diagnostics and type-checking mode

The proxy forwards basedpyright's diagnostics unchanged (only mapping URIs and
ranges), so noise or strictness comes from basedpyright settings, not the
proxy. The VS Code extension and the Neovim `bython_basedpyright` client default
`.by` files to `diagnosticMode = "openFilesOnly"` and
`typeCheckingMode = "standard"` because basedpyright's own default is
`recommended`, which reports many unknown/unannotated-type warnings on lightly
typed code. Explicit `basedpyright.analysis.typeCheckingMode` settings or a
project `pyrightconfig.json`/`pyproject.toml` override these defaults.

Under `recommended`, annotate heterogeneous containers explicitly (for example
`dict[str, tuple[float, ...]]` instead of a dict mixing floats and tuples) and
use `@override` on overridden subclass methods if you want to silence
`reportImplicitOverride` warnings.

## Requirements

- Python 3.12+ (runtime translator uses `typing.override`)
- `bython-runtime` installed, or a sibling checkout at `../bython-runtime`
  (legacy fallback: `../bython-runtime-sample`)
- `basedpyright-langserver`. Auto-detection checks `--basedpyright`,
  `BYTHON_BASEDPYRIGHT`, `PATH`, and the Mason path
  `~/.local/share/nvim/mason/bin/basedpyright-langserver`.

## CLI

```bash
python3 ~/shared/dev/bython-lsp/bython_lsp.py --stdio
python3 ~/shared/dev/bython-lsp/bython_lsp.py --stdio \
  --basedpyright /path/to/basedpyright-langserver
```

Debug logging: set `BYTHON_LSP_DEBUG=1` (stderr) or pass `--log-file PATH`.

## Neovim / VS Code integration

- Neovim config lives in `~/.dotfiles/nvim/.config/nvim/lua/config/lsp.lua`.
  The `bython_basedpyright` client serves filetype `bython` through this proxy.
  The regular `basedpyright` Python client also uses the proxy only when the
  workspace contains `.by` files; ordinary Python-only projects use
  `basedpyright-langserver` directly and do not need this project installed.
  Mixed `.py`/`.by` projects therefore resolve cross-language imports without
  `.pyi` stubs. Filetype/syntax support lives in `ftdetect/bython.lua`,
  `syntax/bython.vim`, and `after/ftplugin/bython.lua`.
- VS Code extension lives in `../vscode-bython` and launches this proxy with
  `vscode-languageclient`. Set `bython.lsp.includePython: true` and
  `python.languageServer: "None"` in workspace settings to have the proxy serve
  both `.py` and `.by` files; `.py` files resolve `.by` modules through the
  mirror workspace with no stub files.

## Debugging `.by` files

`bython_run.py` translates and executes a `.by` script with the original
`.by` filename and line numbers in code objects. `bython_debug_adapter.py`
launches debugpy's DAP adapter, using system debugpy if installed or falling
back to debugpy bundled in the VS Code `ms-python.debugpy` extension.

```bash
python3 bython_run.py ../bython-runtime-sample/samples/app.by
```

- Neovim: `dap.configurations.bython` launches `bython_run.py` through
  `bython_debug_adapter.py`; breakpoints in `.by` lines bind directly.
- VS Code: the `vscode-bython` extension contributes the `bython` debug type
  and converts a `.by` `program` into the runner invocation. Breakpoints,
  stepping, stack traces, locals/watch, and evaluate work against `.by` lines.

## Tests

```bash
cd ~/shared/dev/bython-lsp
python3 -m unittest discover -s tests -v
```

Tests include end-to-end checks against the real basedpyright language server
when it is installed (`find_basedpyright()`), text-map and workspace mirror unit
tests, runner tests, and DAP integration tests through the debug adapter wrapper
(breakpoints in Allman K&R/mixed `.by` files and imported `.by` modules, stack
frames, locals, evaluate, stepping, and termination). DAP tests are skipped
automatically if neither system debugpy nor VS Code's bundled debugpy is
available.
