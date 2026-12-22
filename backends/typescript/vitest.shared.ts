import { fileURLToPath } from 'node:url'
import { defineConfig } from 'vitest/config'

// The settings both vitest configs share. Two configs exist because they run
// different things: `vitest.config.ts` is the compiler's own suite (`npm
// test`) and emits every fixture module before collection, while
// `vitest.user.config.ts` is what `revl test --backend ts` runs on the one
// generated module for a user's file, which needs none of those fixtures.
// Neither config may import the other: importing `vitest.config.ts` would run
// its fixture emission, the cost the user config exists to avoid (#3508).

// The wall-clock bound on ONE generated ts test module's `vitest run`, raised
// from the same `REVL_TS_TIMEOUT` the runner in src/revl/test.py reads (issue
// #2229). 180s there / 60s here is the ratio these two literals already had, so
// an unset variable is exactly today's 60s and an exported `900` gives 300s.
// Vitest's bound is deliberately the LOWER of the two: on a loaded host it then
// reports first, naming the test that ran out of time, instead of the runner's
// outer bound killing the whole run without saying which test was working.
function tsTimeoutSeconds(): number {
  const raw = process.env.REVL_TS_TIMEOUT
  if (raw === undefined) return 180
  if (/^[0-9]+$/.test(raw.trim()) && Number(raw) > 0 &&
      Number(raw) <= 86400) return Number(raw)
  throw new Error(
    `REVL_TS_TIMEOUT must be a positive integer number of seconds, at most 86400, got '${raw}'`)
}
const TS_TIMEOUT_S = tsTimeoutSeconds()
const TS_TIMEOUT_MS = (TS_TIMEOUT_S * 1000) / 3

// `include` is what differs between the two configs; everything else is here.
export function baseConfig(include: string[]) {
  return defineConfig({
    // Both configs live in backends/typescript, and every path below and on
    // the command line resolves against it.
    root: fileURLToPath(new URL('.', import.meta.url)),
    test: {
      include,
      // `emitter.test.ts > emits IR v3 test blocks as runnable vitest its`
      // spawns a *nested* `vitest run`, which boots another node process and
      // re-evaluates vitest.config.ts (one python3 emit.py invocation per
      // fixture) before it executes a single assertion. Standalone that takes
      // ~1.4s; sharing the machine with the other files it regularly crossed
      // vitest's 5s default and failed as "Test timed out", a red herring that
      // says nothing about the emitter, and one that got worse every time a
      // file was added to the suite. The assertion is untouched; only the
      // clock is.
      testTimeout: TS_TIMEOUT_MS,
      hookTimeout: TS_TIMEOUT_MS,
    },
  })
}
