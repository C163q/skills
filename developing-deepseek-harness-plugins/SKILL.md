---
name: developing-deepseek-harness-plugins
description: Use when creating, extending, packaging, or troubleshooting a DeepSeek Harness (dsh) plugin, including Host plugins and Web UI extensions.
---

# Developing DeepSeek Harness Plugins

DeepSeek Harness composes its capabilities as Cordis plugins. Extend it through the target release's services, events, Slots, and configuration layers rather than patching the agent loop.

## Authoritative references

- Documentation site: <https://deepseek-harness.github.io/deepseek-harness/> (replace `.html` with `.md` for raw Markdown; English pages live under `/en/`, unprefixed pages are Chinese).
- Upstream repository: <https://github.com/deepseek-ai/deepseek-harness>.

| Need | Start here |
| --- | --- |
| First plugin, tool, configuration | [Basic tutorial](https://deepseek-harness.github.io/deepseek-harness/en/develop/basic/index.md) and [`greet` tool tutorial](https://github.com/deepseek-ai/deepseek-harness/blob/master/docs/user/develop/basic/tool.md) |
| Dependencies, events, disposal | [Cordis lifecycle](https://deepseek-harness.github.io/deepseek-harness/en/develop/framework/index.md) |
| Bundle manifests, profiles, installation | [Packaging guide](https://deepseek-harness.github.io/deepseek-harness/en/develop/basic/publish.md) (includes `hello-plugin`) |
| Architecture and extension ownership | [Architecture](https://deepseek-harness.github.io/deepseek-harness/en/reference/index.md) |
| Browser entry and dependencies | [Client Modules](https://deepseek-harness.github.io/deepseek-harness/en/reference/subsystems/client-modules.md) |
| UI placement, hooks, shared state | [Web Client Slots](https://deepseek-harness.github.io/deepseek-harness/en/reference/subsystems/slots.md) |
| Maintained Web UI plugin | [`packages/client/ui-settings-web-search`](https://github.com/deepseek-ai/deepseek-harness/tree/master/packages/client/ui-settings-web-search) and [settings-card cookbook](https://github.com/deepseek-ai/deepseek-harness/blob/master/docs/cookbook/adding-a-settings-card.md) (adapt workspace dependencies and build tooling for external packages) |
| Multi-plugin external bundle with Web panel | [`dsh-superagent-prototype`](https://github.com/deepseek-ai/dsh-superagent-prototype) (`package.json`, `cordis.patch.yml`, `tsdown.config.ts`, `src/index.ts`, `src/client/index.tsx`, [architecture](https://github.com/deepseek-ai/dsh-superagent-prototype/blob/main/docs/007-architecture.md), [cookbook](https://github.com/deepseek-ai/dsh-superagent-prototype/blob/main/docs/008-cookbook.md)) |

In `dsh-superagent-prototype`, the Source protocol and `orchestrator` service belong to that bundle rather than Harness core; check its dependency versions against your target release and review its `danger-full-access` Session preset and process-wide environment overrides before reusing deployment settings.

## Working from a Harness checkout

APIs are pre-stable: record the target Harness release or commit, and use the supplied checkout or the matching upstream revision when online docs differ.

- **Docs and routes**: read `docs/architecture.md`, `docs/subsystems/`, `docs/cordis-primer.md`, and `docs/user/develop/`. `website/docs.ts` maps source docs to site routes.
- **Extension points**: inspect `packages/<group>/<package>/` (`package.json` exports, public types, callers, focused tests) and `rg` for exact service, event, or Slot names. For browser packaging, also read `packages/client/modules/README.md` and `packages/client/tsdown.client.ts`.
- **Source launch**: install with `pnpm install`, build with `pnpm run build`, and launch with `pnpm dsh web`. `pnpm dsh web` reuses built artifacts without rebuilding; use `pnpm run dev:web` to build, serve, and rebuild client bundles on source edits.
- **Missing seams**: if no extension point fits, document the missing seam before proposing a Harness change.

## Package layout

```text
dsh-example/
  package.json          # ESM, exports, supported engines, files, dsh manifest
  cordis.patch.yml      # bundle contribution with stable, unique row IDs
  src/
    index.ts            # Host entry and composition
    config.ts           # schema and resolved options, when needed
    client/             # browser-only entry/components, when needed
  test/                 # focused behavior and composition tests
  README.md             # install, configuration, behavior, limits
  lib/                  # build output for a compiled package
```

Plain JavaScript can ship directly without a build step.

## Contracts to preserve

- **Cordis lifecycle and waterfalls**: declare required services with `inject` and own registrations and resources through Cordis lifecycle APIs so unload/reload cleans up. In a waterfall, call `next()` unless intentionally intercepting the chain.
- **Host vs browser boundary**: keep Host code, security controls, and secrets out of browser bundles. Web plugins follow the current `./client` export, `dsh.client`, shared-module, and bundle-format contracts; Host-only plugins need none of that machinery.
- **Bundles and patch composition**: distributable bundles declare `dsh.bundle.patch` (a regular dependency does not activate a plugin layer; bundle and profile manifests are distinct). Patching a row's `config` replaces the entire value, not individual keys.
- **Shared Host packages**: declare shared Host package instances in `peerDependencies` (with `devDependencies` for local build/test) and independently owned runtime libraries in `dependencies`.
- **Persisted session events**: custom persisted events must follow the target release's session-format contract (including compatibility markers such as `ignorable`) so stricter hosts can resume the Session.

## Verify

- Use a disposable `DSH_HOME` and dedicated workspace so the user's daily profile stays untouched.
- Local source overlays (`--patch`) require absolute module paths because overlays do not change the profile's module-resolution directory. Inspect `dsh --profile <name> --dump-config` before diagnosing loading failures.
- For browser-visible changes, run the Web profile with Playwright and Chromium and check console/network failures. When a Playwright test opens the directory picker, pass `--patch apps/web/tests/pin-browse-picker.overlay.yml` to force the in-browser picker instead of the native OS dialog. For model-facing features, verify the resulting tool or session outcome.
- Pack the plugin and install the tarball into a clean test profile to verify exports, patch files, browser assets, runtime dependencies, and startup without local symlinks or ancestor `node_modules`. For Git installs, check build-script permissions and ensure `prepare` is self-contained per the packaging guide.
