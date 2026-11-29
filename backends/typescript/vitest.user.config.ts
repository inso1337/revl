import { baseConfig } from './vitest.shared'

// What `revl test --backend ts` runs (src/revl/test.py `run_ts`): the one
// generated `tests/generated/revl_test_<pid>.test.ts` module for a user's
// file. No fixture emission, which is the compiler suite's job in
// vitest.config.ts and was most of the fixed cost of every call (#3508).
export default baseConfig(['tests/generated/revl_test_*.test.ts'])
