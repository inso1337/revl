// issue #3304, slice 2 (the ts tier of the python runtime's `adopt_bracket`).
//
// A provide method that writes through `effect m.insert(k, v) undo ...`
// registers one cordis effect per call on the component's fiber, and nothing
// let go of it before the frame was disposed: a component called every frame
// kept one record per call for the life of the generation. Now a record whose
// `undo` is an ABSOLUTE table inverse on a literal or named key is taken off
// the fiber without running when the frame already holds such a record for the
// same key (`Frame.adoptBracket`): inverses replay LIFO, so the older record
// puts the key back to the value it held before the frame's first write, the
// value every newer record's replay would have ended at. The bound is one
// record per distinct key per frame.
//
// This drives the EMITTED module (tests/fixtures/method_effect_coalesce.ir.json,
// from the same document the python tier's `method_effect_coalesce.rvl` is).
import { beforeEach, describe, expect, it } from 'vitest'
import { Context } from 'cordis'
import { Cache } from './generated/method_effect_coalesce.ts'
import { frameForCtx, journalMisses, liveResources, resetHost } from '../runtime.ts'

beforeEach(() => resetHost())

async function activate() {
  const ctx = new Context()
  const fiber = ctx.plugin(Cache)
  await fiber.await()
  const records = () => (fiber as any)._disposables.length as number
  return { ctx, fiber, kv: (ctx as any).kv, records }
}

describe('method-body effect records: one per key per frame', () => {
  it('a restore bracket on a named key keeps one record however many calls', async () => {
    const { kv, records } = await activate()
    const base = records()
    kv.put('x', '0')
    const one = records()
    expect(one).toBe(base + 1)
    for (let i = 1; i < 500; i++) kv.put('x', String(i))
    expect(records()).toBe(one)
  })

  it('`remove` on a named key keeps one record however many calls', async () => {
    const { kv, records } = await activate()
    const base = records()
    for (let i = 0; i < 500; i++) kv.set('x', String(i))
    expect(records()).toBe(base + 1)
  })

  it('the bound is one record per distinct key', async () => {
    const { kv, records } = await activate()
    const base = records()
    for (let i = 0; i < 100; i++) for (const k of ['a', 'b', 'c', 'd', 'e']) kv.put(k, String(i))
    expect(records()).toBe(base + 5)
  })

  it('a computed key is evaluated again by the undo, so it is never coalesced', async () => {
    const { kv, records } = await activate()
    const base = records()
    for (let i = 0; i < 10; i++) kv.tag('x', String(i))
    expect(records()).toBe(base + 10)
  })

  it('a record that is not coalescible ends the run: nothing is dropped across it', async () => {
    const { kv, records } = await activate()
    const base = records()
    kv.put('a', '1')
    kv.tag('b', '1')
    kv.put('a', '2')      // the tag record sits between: kept
    kv.put('a', '3')      // run restarted at the previous put: dropped
    expect(records()).toBe(base + 3)
  })

  it('a clean unload reverses every key: no residue, the map is released', async () => {
    const { fiber, kv } = await activate()
    for (let i = 0; i < 50; i++) for (const k of ['a', 'b']) kv.put(k, String(i))
    await fiber.dispose()
    expect(journalMisses).toEqual([])
    expect([...liveResources]).toEqual([])
  })

  it('an abort replays the kept records and leaves the world as it started', async () => {
    const { fiber, kv, ctx } = await activate()
    const frame = frameForCtx(fiber.ctx)!
    for (let i = 0; i < 50; i++) for (const k of ['a', 'b']) kv.put(k, String(i))
    frame.abort()
    await fiber.dispose()
    expect(journalMisses).toEqual([])
    expect([...liveResources]).toEqual([])
    expect(frame.report().clean).toBe(true)
    void ctx
  })
})
