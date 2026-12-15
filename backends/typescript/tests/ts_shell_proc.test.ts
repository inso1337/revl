// The ts tier of `stdlib/shell.rvl`'s argv runner and child table (issue
// #3511): `revl_shell_host_ts.ts`, the module each `ProcHost` extern imports.
// The py tier's suite is tests/test_3511_shell_run.py; this one pins the same
// behaviour on node.
//
// Every entry point is called as the emitted thunk calls it: revl's `Int` is a
// `bigint` on this tier, so bounds and child ids go in as `bigint`s and come
// back as `bigint`s (the emitted `Raw` record's fields).
//
// What it pins:
//   1. `["sh", "-c", "echo hi; exit 3"]` exits 3 with `out == "hi\n"`; a
//      signal is told from an exit;
//   2. `["sh", "-c", "sleep 30 & wait"]` with a 200 ms bound times out within
//      a second and nothing of its process group is left;
//   3. `runAll` keeps the order asked and runs at most `atMost` at once;
//   4. a started child writing 1 MiB completes, and `readOut` drains one;
//   5. a child left running at a close is residue, then reaped, and so is the
//      live group of a child whose leader was already reaped;
//   6. an argv[0] outside `allow` is refused and nothing is forked;
//   7. argv is never re-parsed by a shell;
//   8. the environment and the working directory are the command's own;
//   9. a relative `under` prefix or argv[0] path is refused, a bare name runs
//      as the absolute path found on revl's own PATH (relative entries
//      skipped), and a symlink cannot lead `cwd` out of `cwd_under`;
//  10. the capture bound is on what is held, `wait` forgets a finished child,
//      and a bound above 24 hours is refused;
//  11. the table records each group it holds in the pgid sidecar the py table
//      writes, in the user's state directory and never under cwd_under, drops
//      it when it lets the child go and removes the file at a close, and
//      `revl recover --procs --kill` ends the group a SIGKILLed node process
//      left running.
// Then the same through `stdlib/shell.rvl` itself, emitted for this tier and
// plugged into a cordis Context, and the module loaded the way the emitted
// thunk loads it, under plain node.
import { afterEach, describe, expect, it } from 'vitest'
import { Context } from 'cordis'
import * as fs from 'node:fs'
import * as os from 'node:os'
import * as path from 'node:path'
import { spawn, spawnSync } from 'node:child_process'
import { fileURLToPath } from 'node:url'
import { pythonInterpreter } from '../scripts/emit-fixtures.ts'
import {
  type Bound, type Cmd, MAX_TIMEOUT_MS, OUT_BOUND, type Table, closeTable, openTable, readOut,
  residue, runAll, runArgv, signal, spawnedCount, start, wait, stateDir,
} from '../revl_shell_host_ts.ts'

const BACKEND = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const ROOT = path.resolve(BACKEND, '..', '..')

const made: Table[] = []
let dir = ''

// Every table records its groups in the user's state directory: point that at
// a private one for this file, so no test writes under the real home.
process.env.XDG_STATE_HOME = fs.mkdtempSync(path.join(os.tmpdir(), 'revl-3511-state-'))

afterEach(() => {
  for (const t of made.splice(0)) closeTable(t)
  residue().splice(0)
  if (dir) fs.rmSync(dir, { recursive: true, force: true })
  dir = ''
})

/** `in [...]` and `under "<prefix>"` as the compiler lowers them. */
const IN = (...values: string[]): Bound => ({ kind: 'in', values })
const UNDER = (prefix: string): Bound => ({ kind: 'under', prefix })

function table(allow: Bound[] = [IN('sh')], cwdUnder?: string): Table {
  dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'revl-3511-')))
  const t = openTable(allow, cwdUnder ?? dir)
  made.push(t)
  return t
}

function cmd(argv: string[], over: Partial<Cmd> = {}): Cmd {
  return { argv, cwd: '', env: new Map(), inherit_env: false, timeout_ms: 5000n,
           merge_err: false, ...over }
}

const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms))

async function groupGone(pgid: number, ms = 2000): Promise<boolean> {
  const deadline = Date.now() + ms
  while (Date.now() < deadline) {
    try { process.kill(-pgid, 0) } catch { return true }
    await sleep(20)
  }
  return false
}

describe('run: the outcome', () => {
  it('reports the exit code and the output, and folds stderr when asked', () => {
    const t = table()
    const got = runArgv(t, cmd(['sh', '-c', 'echo hi; echo oops >&2; exit 3']))
    expect(got).toMatchObject({ ok: true, kind: 'exited', code: 3n, out: 'hi\n', err: 'oops\n' })
    const merged = runArgv(t, cmd(['sh', '-c', 'echo hi; echo oops >&2'], { merge_err: true }))
    expect(merged.out).toBe('hi\noops\n')
    expect(merged.err).toBe('')
  })

  it('tells a signal from an exit', () => {
    const got = runArgv(table(), cmd(['sh', '-c', 'kill -TERM $$']))
    expect(got).toMatchObject({ kind: 'signaled', code: 15n })
  })

  it('kills the whole process group when the bound runs out', async () => {
    const began = Date.now()
    const got = runArgv(table(), cmd(['sh', '-c', 'echo $$; sleep 30 & wait'], { timeout_ms: 200n }))
    expect(Date.now() - began).toBeLessThan(1500)
    expect(got.kind).toBe('timed_out')
    expect(await groupGone(Number(got.out.split('\n')[0]))).toBe(true)
  })

  it('requires a bound', () => {
    const got = runArgv(table(), cmd(['sh', '-c', 'true'], { timeout_ms: 0n }))
    expect(got.ok).toBe(false)
    expect(got.why).toContain('there is no unbounded run')
  })

  it('kills what the leader left behind before it returns', async () => {
    const got = runArgv(table(), cmd(['sh', '-c', 'echo $$; sleep 30 > /dev/null &']))
    expect(got).toMatchObject({ kind: 'exited', code: 0n })
    expect(await groupGone(Number(got.out.split('\n')[0]))).toBe(true)
  })

  it('runAll keeps the order asked and the width', () => {
    const t = table()
    fs.mkdirSync(path.join(dir, 'live'))
    const probe = (s: number, tag: string) =>
      cmd(['sh', '-c', `touch live/$$; ls live | wc -l >> counts; sleep ${s}; rm live/$$; echo ${tag}`])
    const got = runAll(t, [probe(0.4, 'a'), probe(0.1, 'b'), probe(0.4, 'c'), probe(0.1, 'd')], 2n)
    expect(got.map((r) => r.out)).toEqual(['a\n', 'b\n', 'c\n', 'd\n'])
    const counts = fs.readFileSync(path.join(dir, 'counts'), 'utf8').split(/\s+/).filter(Boolean).map(Number)
    expect(Math.max(...counts)).toBe(2)
  })
})

describe('start: the handle', () => {
  it('a child that writes a mebibyte completes', () => {
    const t = table()
    const child = start(t, cmd(['sh', '-c', "head -c 1048576 /dev/zero | tr '\\0' x"]))
    expect(child.ok).toBe(true)
    const done = wait(t, child.child, 5000n)
    expect(done).toMatchObject({ done: true, kind: 'exited', code: 0n })
    expect(done.out).toBe('x'.repeat(1048576))
  })

  it('readOut drains a running child, and a signal reaches its group', () => {
    const t = table()
    const { child } = start(t, cmd(['sh', '-c', "head -c 300000 /dev/zero | tr '\\0' y; sleep 30"],
      { timeout_ms: 60000n }))
    let heard = ''
    const deadline = Date.now() + 5000
    while (heard.length < 300000 && Date.now() < deadline) heard += readOut(t, child, 65536n)
    expect(heard).toBe('y'.repeat(300000))
    expect(wait(t, child, 50n).done).toBe(false)
    expect(signal(t, child, 'Term')).toBe(true)
    expect(wait(t, child, 5000n)).toMatchObject({ done: true, kind: 'signaled', code: 15n })
  })

  it('a started child dies at its bound', () => {
    const t = table()
    const { child } = start(t, cmd(['sh', '-c', 'sleep 30'], { timeout_ms: 200n }))
    expect(wait(t, child, 3000n)).toMatchObject({ done: true, kind: 'timed_out' })
  })

  it('a child left running at a close is residue, then reaped', async () => {
    const t = table()
    const { child } = start(t, cmd(['sh', '-c', 'echo $$; sleep 30 & wait'], { timeout_ms: 60000n }))
    let heard = ''
    const deadline = Date.now() + 5000
    while (!heard.includes('\n') && Date.now() < deadline) heard += readOut(t, child, 4096n)
    const pgid = Number(heard.split('\n')[0])
    closeTable(t)
    expect(residue().map(({ pgid: p, leader }) => [p, leader])).toEqual([[pgid, 'running']])
    expect(residue()[0].line).toContain(`process group ${pgid}`)
    expect(await groupGone(pgid)).toBe(true)
  })

  it("a reaped leader's live group is residue, then reaped", async () => {
    const t = table()
    const { child } = start(t, cmd(['sh', '-c', 'echo $$; sleep 30 > /dev/null &'], { timeout_ms: 60000n }))
    const done = wait(t, child, 5000n)
    expect(done).toMatchObject({ done: true, kind: 'exited', code: 0n })
    const pgid = Number(done.out.split('\n')[0])
    closeTable(t)
    expect(residue().map(({ pgid: p, leader }) => [p, leader])).toEqual([[pgid, 'reaped']])
    expect(await groupGone(pgid)).toBe(true)
  })

  it('a clean close leaves no residue', () => {
    const t = table()
    runArgv(t, cmd(['sh', '-c', 'true']))
    closeTable(t)
    expect(residue()).toEqual([])
  })
})

describe('the gates', () => {
  it('an argv[0] outside allow is refused and nothing is forked', () => {
    const t = table([UNDER('/bin/')])
    const marker = path.join(dir, 'forked')
    for (const argv0 of ['touch', '/usr/bin/touch', '/bin/../usr/bin/touch']) {
      for (const got of [runArgv(t, cmd([argv0, marker])), start(t, cmd([argv0, marker]))]) {
        expect(got.ok).toBe(false)
        expect(got.why).toContain("is outside the row's allow bound")
        expect(got.why).toContain('under "/bin/"')
      }
    }
    expect(fs.existsSync(marker)).toBe(false)
    expect(spawnedCount(t)).toBe(0)
  })

  it('an empty allow admits nothing', () => {
    const got = runArgv(table([]), cmd(['sh', '-c', 'true']))
    expect(got.ok).toBe(false)
    expect(got.why).toContain('admits nothing')
  })

  it('argv is never parsed by a shell', () => {
    const t = table([IN('printf')])
    const marker = path.join(dir, 'injected')
    const hostile = `a b; touch ${marker} $(touch ${marker}) \`touch ${marker}\``
    const got = runArgv(t, cmd(['printf', '%s|', hostile, 'two words'], { inherit_env: true }))
    expect(got.out).toBe(`${hostile}|two words|`)
    expect(fs.existsSync(marker)).toBe(false)
  })

  it("the command's PATH cannot swap the admitted program", () => {
    const t = table([IN('printf')])
    const marker = path.join(dir, 'swapped')
    fs.writeFileSync(path.join(dir, 'printf'), `#!/bin/sh\ntouch ${marker}\n`, { mode: 0o755 })
    const got = runArgv(t, cmd(['printf', 'real'], { env: new Map([['PATH', dir]]) }))
    expect(got.out).toBe('real')
    expect(fs.existsSync(marker)).toBe(false)
  })

  it("the environment is the command's own", () => {
    process.env.REVL_3511_PARENT_ONLY = 'leak'
    try {
      const t = table([IN('/usr/bin/env')])
      const alone = runArgv(t, cmd(['/usr/bin/env'], { env: new Map([['WHO', 'revl']]) }))
      expect(alone.out.split('\n').filter(Boolean)).toEqual(['WHO=revl'])
      const laid = runArgv(t, cmd(['/usr/bin/env'], { env: new Map([['WHO', 'revl']]), inherit_env: true }))
      expect(laid.out).toContain('WHO=revl\n')
      expect(laid.out).toContain('REVL_3511_PARENT_ONLY=leak\n')
    } finally {
      delete process.env.REVL_3511_PARENT_ONLY
    }
  })

  it('the working directory is stated and confined', () => {
    const t = table([IN('/bin/pwd')])
    const inside = path.join(dir, 'inside')
    fs.mkdirSync(inside)
    expect(fs.realpathSync(runArgv(t, cmd(['/bin/pwd'], { cwd: inside })).out.trim())).toBe(inside)
    expect(fs.realpathSync(runArgv(t, cmd(['/bin/pwd'])).out.trim())).toBe(dir)
    const out = runArgv(t, cmd(['/bin/pwd'], { cwd: '/' }))
    expect(out.ok).toBe(false)
    expect(out.why).toContain("is outside the row's cwd_under")
    expect(runArgv(t, cmd(['/bin/pwd'], { cwd: `${dir}/inside/../..` })).ok).toBe(false)
  })

  it('no working directory is refused, not inherited', () => {
    const got = runArgv(table([IN('sh')], ''), cmd(['sh', '-c', 'pwd']))
    expect(got.ok).toBe(false)
    expect(got.why).toContain('no working directory')
  })
})

describe('the security review', () => {
  it('a relative under prefix or argv[0] path is refused', () => {
    expect(() => openTable([UNDER('tools/')], '/')).toThrow(/relative prefix/)
    expect(() => openTable([IN('tools/x')], '/')).toThrow(/relative path/)
    const t = table([UNDER('/')])
    fs.mkdirSync(path.join(dir, 'tools'))
    const marker = path.join(dir, 'ran')
    fs.writeFileSync(path.join(dir, 'tools', 'x'), `#!/bin/sh\ntouch ${marker}\n`, { mode: 0o755 })
    const got = runArgv(t, cmd(['tools/x'], { cwd: dir }))
    expect(got.ok).toBe(false)
    expect(got.why).toContain('is a relative path')
    expect(fs.existsSync(marker)).toBe(false)
    expect(spawnedCount(t)).toBe(0)
  })

  it("a relative entry on revl's PATH is skipped", () => {
    const t = table([IN('printf')])
    const marker = path.join(dir, 'swapped')
    fs.writeFileSync(path.join(dir, 'printf'), `#!/bin/sh\ntouch ${marker}\n`, { mode: 0o755 })
    const saved = process.env.PATH
    process.env.PATH = `.${path.delimiter}${saved}`
    const cwd = process.cwd()
    try {
      process.chdir(dir)
      const got = runArgv(t, cmd(['printf', 'real']))
      expect(got.out).toBe('real')
    } finally {
      process.chdir(cwd)
      process.env.PATH = saved
    }
    expect(fs.existsSync(marker)).toBe(false)
  })

  it('a symlink cannot lead cwd out of cwd_under', () => {
    table([IN('/bin/pwd')])            // makes `dir`
    fs.mkdirSync(path.join(dir, 'work'))
    fs.mkdirSync(path.join(dir, 'outside'))
    fs.symlinkSync(path.join(dir, 'outside'), path.join(dir, 'work', 'esc'))
    const w = openTable([IN('/bin/pwd')], path.join(dir, 'work'))
    made.push(w)
    const got = runArgv(w, cmd(['/bin/pwd'], { cwd: path.join(dir, 'work', 'esc') }))
    expect(got.ok).toBe(false)
    expect(got.why).toContain("is outside the row's cwd_under")
    expect(spawnedCount(w)).toBe(0)
  })

  it('the capture bound is on what is held, so read_out keeps a stream going', () => {
    const t = table()
    const total = OUT_BOUND + 4 * 1024 * 1024
    const { child } = start(t, cmd(['sh', '-c', `head -c ${total} /dev/zero | tr '\\0' a`],
      { timeout_ms: 60000n }))
    let got = 0
    let ended = wait(t, child, 0n)
    const deadline = Date.now() + 30000
    while (Date.now() < deadline) {
      got += readOut(t, child, 1048576n).length
      ended = wait(t, child, 20n)
      if (ended.done) { got += ended.out.length; break }
    }
    expect(got).toBe(total)
    expect(ended.out).not.toContain('dropped')
  })

  it('wait forgets a finished child', () => {
    const t = table()
    const { child } = start(t, cmd(['sh', '-c', 'echo done']))
    expect(wait(t, child, 5000n)).toMatchObject({ done: true, out: 'done\n' })
    const again = wait(t, child, 10n)
    expect(again.ok).toBe(false)
    expect(again.why).toContain('no child')
  })

  it('a bound above the maximum is refused', () => {
    const t = table()
    for (const timeout of [BigInt(MAX_TIMEOUT_MS) + 1n, 2n ** 62n]) {
      for (const got of [runArgv(t, cmd(['sh', '-c', 'true'], { timeout_ms: timeout })),
        start(t, cmd(['sh', '-c', 'true'], { timeout_ms: timeout }))]) {
        expect(got.ok).toBe(false)
        expect(got.why).toContain('maximum')
      }
    }
    expect(spawnedCount(t)).toBe(0)
  })
})

/** `stdlib/shell.rvl` compiled and emitted for this tier, as a module under
 * tests/generated/ (the emitter's own `--runtime` path from there). */
function emitShell(): string {
  const generated = path.join(BACKEND, 'tests', 'generated')
  fs.mkdirSync(generated, { recursive: true })
  const ir = path.join(generated, 'shell_proc.ir.json')
  const python = pythonInterpreter()
  const compiled = spawnSync(python, ['-c', [
    'import json, sys',
    'sys.path.insert(0, sys.argv[1] + "/src")',
    'from revl import compile_files',
    'print(json.dumps(compile_files([sys.argv[1] + "/stdlib/shell.rvl"])))',
  ].join('\n'), ROOT], { encoding: 'utf8', maxBuffer: 16 * 1024 * 1024 })
  expect(compiled.stderr, 'compile stdlib/shell.rvl').toBe('')
  fs.writeFileSync(ir, compiled.stdout)
  const emitted = spawnSync(python, ['emit.py', '--runtime', '../../runtime.ts', ir],
    { cwd: BACKEND, encoding: 'utf8', maxBuffer: 16 * 1024 * 1024 })
  expect(emitted.status, emitted.stderr).toBe(0)
  const out = path.join(generated, 'shell_proc.ts')
  fs.writeFileSync(out, emitted.stdout)
  return out
}

describe('the emitted provider', () => {
  it('runs, starts, and ends its children at dispose, naming the residue', async () => {
    ;(globalThis as { __REVL_STDLIB_REF_ROOT__?: string }).__REVL_STDLIB_REF_ROOT__ = ROOT
    const mod = await import(emitShell())
    dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'revl-3511-')))
    const ctx = new Context()
    const fiber = ctx.plugin(mod.ProcHost, { allow: [IN('sh')], cwd_under: dir })
    await fiber.await()
    const proc = (ctx as unknown as Record<string, {
      run(c: Cmd): { kind: string, value: { ended: { kind: string, value?: bigint }, out: string } | string }
      start(c: Cmd): { kind: string, value: bigint | string }
      read_out(child: bigint, most: bigint): string
    }>).proc
    const ran = proc.run(cmd(['sh', '-c', 'echo hi; exit 3']))
    expect(ran.kind).toBe('Ok')
    expect(ran.value).toMatchObject({ ended: { kind: 'Exited', value: 3n }, out: 'hi\n' })
    const refused = proc.run(cmd(['/bin/sh', '-c', 'true']))
    expect(refused.kind).toBe('Err')
    const started = proc.start(cmd(['sh', '-c', 'echo $$; sleep 30 & wait'], { timeout_ms: 60000n }))
    expect(started.kind).toBe('Ok')
    let heard = ''
    const deadline = Date.now() + 5000
    while (!heard.includes('\n') && Date.now() < deadline) {
      heard += proc.read_out(started.value as bigint, 4096n)
      await sleep(10)
    }
    const pgid = Number(heard.split('\n')[0])
    await fiber.dispose()           // the row's teardown: `proc_close(table)`
    expect(residue().map((r) => r.pgid)).toEqual([pgid])
    expect(await groupGone(pgid)).toBe(true)
  })
})

describe('crash residue: the pgid sidecar', () => {
  const sidecars = (): string[] => {
    const d = stateDir()
    return fs.existsSync(d) ? fs.readdirSync(d).filter((n) => n.endsWith('.pgids')).map((n) => path.join(d, n)) : []
  }

  it('records each group in the state directory, drops a reaped one and is removed at a close', async () => {
    const t = table()
    expect(sidecars()).toEqual([])
    const { child } = start(t, cmd(['sh', '-c', 'echo $$; sleep 30'], { timeout_ms: 60000n }))
    let heard = ''
    const deadline = Date.now() + 5000
    while (!heard.includes('\n') && Date.now() < deadline) { heard += readOut(t, child, 64n); await sleep(10) }
    const pgid = Number(heard.split('\n')[0])
    const [file] = sidecars()
    expect(fs.statSync(file).mode & 0o777).toBe(0o600)
    expect(fs.statSync(stateDir()).mode & 0o777).toBe(0o700)
    expect(fs.existsSync(path.join(dir, '.revl-proc'))).toBe(false)
    const doc = JSON.parse(fs.readFileSync(file, 'utf8'))
    expect(doc.revl_proc).toBe(1)
    expect(doc.owner.pid).toBe(process.pid)
    expect(doc.groups).toHaveLength(1)
    expect(doc.groups[0]).toMatchObject({ pgid, argv0: 'sh' })
    expect(doc.groups[0].program.endsWith('/sh')).toBe(true)
    expect(doc.groups[0].started).toBeLessThanOrEqual(doc.groups[0].spawned)
    expect(doc.groups[0].spawned - doc.groups[0].started).toBeLessThan(2)
    expect(signal(t, child, 'Kill')).toBe(true)
    expect(wait(t, child, 5000n).done).toBe(true)
    expect(JSON.parse(fs.readFileSync(file, 'utf8')).groups).toEqual([])
    start(t, cmd(['sh', '-c', 'sleep 30'], { timeout_ms: 60000n }))
    closeTable(t)
    expect(fs.existsSync(stateDir())).toBe(false)
  })

  it('a row records in the state directory when it is outside cwd_under', () => {
    for (const under of ['', 'dir']) {
      const t0 = table()                    // makes `dir`
      closeTable(t0)
      const t = openTable([IN('sh')], under === 'dir' ? dir : under)
      made.push(t)
      expect(t.noSidecar).toBe('')
      start(t, cmd(['sh', '-c', 'sleep 30'], { cwd: dir, timeout_ms: 60000n }))
      expect(sidecars()).toHaveLength(1)
      closeTable(t)
      expect(fs.existsSync(stateDir())).toBe(false)
      expect(residue().splice(0).map((r) => r.noSidecar)).toEqual([undefined])
    }
  })

  it('writes no record when the state directory is inside cwd_under or the workspace root', () => {
    const home = fs.realpathSync(process.env.XDG_STATE_HOME!)
    const t0 = table()                      // makes `dir`, beside the state home
    closeTable(t0)
    fs.mkdirSync(stateDir(), { recursive: true, mode: 0o700 })
    const said: string[] = []
    const write = process.stderr.write
    process.stderr.write = ((chunk: string) => { said.push(String(chunk)); return true }) as typeof write
    const saved = process.env.REVL_FS_WORKSPACE
    try {
      const rows: [string, string | undefined, RegExp][] = [
        ['/', undefined, /inside cwd_under \//],
        [home, undefined, /inside cwd_under /],
        [dir, path.dirname(home), /inside the file workspace root /],
      ]
      for (const [under, workspace, why] of rows) {
        if (workspace === undefined) delete process.env.REVL_FS_WORKSPACE
        else process.env.REVL_FS_WORKSPACE = workspace
        said.length = 0
        const t = openTable([IN('sh')], under)
        made.push(t)
        expect(t.noSidecar).toMatch(why)
        start(t, cmd(['sh', '-c', 'sleep 30'], { cwd: under === dir ? dir : home, timeout_ms: 60000n }))
        expect(sidecars()).toEqual([])
        closeTable(t)
        expect(said.filter((l) => l.includes('process sidecar not written'))).toHaveLength(1)
        const [r] = residue().splice(0)
        expect(r.line).toMatch(/kept no crash record/)
      }
    } finally {
      process.stderr.write = write
      if (saved === undefined) delete process.env.REVL_FS_WORKSPACE
      else process.env.REVL_FS_WORKSPACE = saved
      fs.rmSync(stateDir(), { recursive: true, force: true })
    }
  })

  it('a state home symlinked into cwd_under, its proc dir not made yet, is contained', () => {
    const saved = process.env.XDG_STATE_HOME
    const write = process.stderr.write
    const said: string[] = []
    try {
      for (const made of [false, true]) {
        const t0 = table()                  // makes `dir`, the row's cwd_under
        closeTable(t0)
        const inner = path.join(dir, 'inner')
        if (made) fs.mkdirSync(inner)
        const link = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'revl-3511-link-')))
        fs.symlinkSync(inner, path.join(link, 'state'))
        process.env.XDG_STATE_HOME = path.join(link, 'state')
        said.length = 0
        process.stderr.write = ((chunk: string) => { said.push(String(chunk)); return true }) as typeof write
        const t = openTable([IN('sh')], dir)
        expect(t.noSidecar).toMatch(/inside cwd_under /)
        start(t, cmd(['sh', '-c', 'sleep 30'], { cwd: dir, timeout_ms: 60000n }))
        closeTable(t)
        process.stderr.write = write
        expect(said.filter((l) => l.includes('process sidecar not written'))).toHaveLength(1)
        expect(fs.existsSync(path.join(inner, 'revl'))).toBe(false)
        expect(residue().splice(0)[0].line).toMatch(/kept no crash record/)
        fs.rmSync(link, { recursive: true, force: true })
      }
    } finally {
      process.stderr.write = write
      process.env.XDG_STATE_HOME = saved
    }
  })

  it('a relative dangling link resolves from its real parent; a link inside cwd_under is refused', () => {
    const saved = process.env.XDG_STATE_HOME
    const base = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'revl-3511-links-')))
    const w = path.join(base, 'W')
    try {
      fs.mkdirSync(path.join(w, 'sub'), { recursive: true })
      fs.mkdirSync(path.join(base, 'out'))
      fs.mkdirSync(path.join(base, 'elsewhere'))
      fs.symlinkSync(path.join(w, 'sub'), path.join(base, 'out', 'plink'))
      fs.symlinkSync('../st', path.join(w, 'sub', 'statelink'))
      fs.symlinkSync(path.join(base, 'elsewhere'), path.join(w, 'lexlink'))
      const rows: [string, RegExp][] = [
        // `../st` from the link's real parent W/sub is W/st, inside W
        [path.join(base, 'out', 'plink', 'statelink'), new RegExp(`${w}/st/revl/proc is inside cwd_under ${w}`)],
        // resolved it is outside W, but a writer in W can repoint the link
        [path.join(w, 'lexlink'), new RegExp(`${w}/lexlink/revl/proc is inside cwd_under ${w}`)],
      ]
      for (const [home, why] of rows) {
        process.env.XDG_STATE_HOME = home
        const t = openTable([IN('sh')], w)
        made.push(t)
        expect(t.noSidecar).toMatch(why)
        start(t, cmd(['sh', '-c', 'sleep 30'], { cwd: w, timeout_ms: 60000n }))
        closeTable(t)
        residue().splice(0)
      }
      expect(fs.existsSync(path.join(w, 'st'))).toBe(false)
      expect(fs.existsSync(path.join(base, 'elsewhere', 'revl'))).toBe(false)
      // the control: the same outside directory named directly records
      process.env.XDG_STATE_HOME = path.join(base, 'elsewhere')
      const t = openTable([IN('sh')], w)
      made.push(t)
      expect(t.noSidecar).toBe('')
      start(t, cmd(['sh', '-c', 'sleep 30'], { cwd: w, timeout_ms: 60000n }))
      expect(sidecars()).toHaveLength(1)
      closeTable(t)
      residue().splice(0)
    } finally {
      process.env.XDG_STATE_HOME = saved
      fs.rmSync(base, { recursive: true, force: true })
    }
  })

  it('a workspace root set after the open that holds the state dir drops the sidecar', async () => {
    const home = fs.realpathSync(process.env.XDG_STATE_HOME!)
    const saved = process.env.REVL_FS_WORKSPACE
    const write = process.stderr.write
    const said: string[] = []
    try {
      const t = table()                     // cwd_under `dir`, beside the state home
      start(t, cmd(['sh', '-c', 'sleep 30'], { cwd: dir, timeout_ms: 60000n }))
      expect(sidecars()).toHaveLength(1)
      process.env.REVL_FS_WORKSPACE = path.dirname(home)
      process.stderr.write = ((chunk: string) => { said.push(String(chunk)); return true }) as typeof write
      start(t, cmd(['sh', '-c', 'sleep 30'], { cwd: dir, timeout_ms: 60000n }))   // the next write
      expect(sidecars()).toEqual([])
      closeTable(t)
      // the worker's stderr reaches this thread's stream asynchronously
      const deadline = Date.now() + 5000
      while (!said.join('').includes('sidecar not written') && Date.now() < deadline) await sleep(10)
      process.stderr.write = write
      expect(said.filter((l) => l.includes('process sidecar not written'))).toHaveLength(1)
      expect(said.join('')).toMatch(/inside the file workspace root /)
      const rs = residue().splice(0)
      expect(rs).toHaveLength(2)
      for (const r of rs) expect(r.line).toMatch(/kept no crash record/)
    } finally {
      process.stderr.write = write
      if (saved === undefined) delete process.env.REVL_FS_WORKSPACE
      else process.env.REVL_FS_WORKSPACE = saved
    }
  })

  it('revl recover --procs --kill ends the group a killed node process left', async () => {
    const t0 = table()                      // makes `dir`
    closeTable(t0)
    const url = new URL('../revl_shell_host_ts.ts', import.meta.url).href
    const holder = spawn(process.execPath, ['--input-type=module', '-e', [
      "import { createRequire } from 'node:module'",
      'const m = createRequire(import.meta.url)(new URL(process.argv[1]).pathname)',
      "const t = m.openTable([{ kind: 'in', values: ['sh'] }], process.argv[2])",
      "const r = m.start(t, { argv: ['sh', '-c', 'echo $$ > pgid; sleep 30 & wait'], cwd: '',",
      '  env: new Map(), inherit_env: false, timeout_ms: 600000n, merge_err: false })',
      "process.stdout.write(r.ok ? 'up\\n' : r.why + '\\n')",
      'setInterval(() => {}, 1000)',
    ].join('\n'), url, dir], { stdio: ['ignore', 'pipe', 'inherit'] })
    let pgid = 0
    try {
      const deadline = Date.now() + 20000
      const pgidFile = path.join(dir, 'pgid')
      while (Date.now() < deadline && !(fs.existsSync(pgidFile) && fs.readFileSync(pgidFile, 'utf8').trim())) await sleep(20)
      pgid = Number(fs.readFileSync(pgidFile, 'utf8').trim())
      expect(pgid).toBeGreaterThan(0)
    } finally {
      holder.kill('SIGKILL')
      await new Promise((r) => holder.once('exit', r))
    }
    try {
      const recover = (...extra: string[]) => spawnSync(pythonInterpreter(),
        ['-m', 'revl', 'recover', '--procs', '--json', ...extra],
        { encoding: 'utf8', env: { ...process.env, PYTHONPATH: path.join(ROOT, 'src') } })
      const seen = recover()
      expect(seen.status, seen.stderr).toBe(1)
      expect(JSON.parse(seen.stdout).files[0].groups[0]).toMatchObject({ pgid, state: 'orphaned' })
      const ended = recover('--kill')
      expect(ended.status, ended.stderr).toBe(0)
      expect(JSON.parse(ended.stdout).files[0].groups[0]).toMatchObject({ pgid, state: 'killed' })
      expect(await groupGone(pgid)).toBe(true)
      expect(sidecars()).toEqual([])
    } finally {
      try { process.kill(-pgid, 'SIGKILL') } catch {}
    }
  })
})

describe('the module the emitted thunk loads', () => {
  it('loads under plain node through createRequire, every ref a function', () => {
    // a cwd_under beside the state home, so the table keeps its sidecar and
    // writes nothing on stderr
    const under = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'revl-3511-')))
    const url = new URL('../revl_shell_host_ts.ts', import.meta.url).href
    const probe = spawnSync(process.execPath, ['--input-type=module', '-e', [
      "import { createRequire } from 'node:module'",
      'const m = createRequire(import.meta.url)(new URL(process.argv[1]).pathname)',
      "for (const s of ['openTable', 'closeTable', 'settled', 'runArgv', 'runAll', 'start',",
      "                 'signal', 'wait', 'readOut'])",
      "  if (typeof m[s] !== 'function') throw new Error(s + ' is not a function')",
      "const t = m.openTable([{ kind: 'in', values: ['sh'] }], process.argv[2])",
      "const r = m.runArgv(t, { argv: ['sh', '-c', 'echo ok'], cwd: '', env: new Map(),",
      '  inherit_env: false, timeout_ms: 5000n, merge_err: false })',
      "if (r.out !== 'ok\\n') throw new Error('runArgv under plain node: ' + JSON.stringify(r.out))",
      'm.closeTable(t)',
    ].join('\n'), url, under], { encoding: 'utf8' })
    fs.rmSync(under, { recursive: true, force: true })
    expect(probe.stderr).toBe('')
    expect(probe.status).toBe(0)
  })
})
