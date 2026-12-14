import { emitFixtures } from './scripts/emit-fixtures'
import { baseConfig } from './vitest.shared'

// The compiler's own suite (`npm test`). `revl test --backend ts` runs
// vitest.user.config.ts instead; vitest.shared.ts says why there are two.
//
// Emit the fixture modules NOW, while this config is being evaluated: vitest
// imports the config before it resolves the `include` glob below. One of the
// emitted modules is itself a test file (`tests/generated/v3_tests.test.ts`);
// generating it here guarantees it exists on disk before collection, so a cold
// checkout (no `tests/generated/` yet) collects exactly the same files as a
// warm one. Doing this in a `globalSetup` instead runs it *after* glob
// resolution, silently dropping that file on cold runs.
emitFixtures()

export default baseConfig(['tests/**/*.test.ts'])
