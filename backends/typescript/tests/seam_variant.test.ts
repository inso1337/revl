// issue #4200: a seam argument is encoded by its declared type, so a variant
// crosses as `{ $kind, $value? }` and a record that merely looks like one does
// not. The real two-process runs are tests/test_ts_seam_variant_args_4200.py.
import { describe, expect, it } from 'vitest'

import { decodeAs, encodeAs } from '../bridge.ts'

const TYPES = {
  Acc: { kind: 'variant', params: [], cases: [{ name: 'Pro', payload: 'Int' }, { name: 'Sta', payload: null }] },
  Tag: { kind: 'record', params: [], fields: { kind: 'Str', value: 'Int' } },
  OnlyKind: { kind: 'record', params: [], fields: { kind: 'Str' } },
  Holder: { kind: 'record', params: [], fields: { acc: 'Acc', tag: 'Tag' } },
  Box: { kind: 'variant', params: ['T'], cases: [{ name: 'Full', payload: 'T' }, { name: 'Void', payload: null }] },
  Gen: { kind: 'record', params: ['T'], fields: { item: 'T' } },
  Kept: { kind: 'record', params: [], fields: { s: 'Secret[Acc]', o: 'Untrusted[Opt[Trusted[Acc]]]' } },
  Hid: { kind: 'variant', params: [], cases: [{ name: 'Hide', payload: 'Retained[Secret[Acc], short]' }] },
  May: { kind: 'variant', params: [], cases: [{ name: 'Has', payload: 'Opt[Acc]' }] },
}

const pro = { kind: 'Pro', value: 3n }
const sta = { kind: 'Sta' }

/** value, declared type, wire */
const CASES: Array<[string, unknown, string, unknown]> = [
  ['a payload case', pro, 'Acc', { $kind: 'Pro', $value: 3 }],
  ['a nullary case', sta, 'Acc', { $kind: 'Sta' }],
  ['a list', [sta, pro], 'List[Acc]', [{ $kind: 'Sta' }, { $kind: 'Pro', $value: 3 }]],
  ['Some', pro, 'Opt[Acc]', { $kind: 'Pro', $value: 3 }],
  ['None', undefined, 'Opt[Acc]', null],
  ['Ok', { kind: 'Ok', value: pro }, 'Result[Acc, Tag]', { $kind: 'Ok', $value: { $kind: 'Pro', $value: 3 } }],
  ['Err of a look-alike record', { kind: 'Err', value: { kind: 'Pro', value: 1n } }, 'Result[Acc, Tag]',
    { $kind: 'Err', $value: { kind: 'Pro', value: 1 } }],
  ['a record { kind, value }', { kind: 'Pro', value: 3n }, 'Tag', { kind: 'Pro', value: 3 }],
  ['a record { kind }', { kind: 'Pro' }, 'OnlyKind', { kind: 'Pro' }],
  ['a record holding both', { acc: pro, tag: { kind: 'Sta', value: 1n } }, 'Holder',
    { acc: { $kind: 'Pro', $value: 3 }, tag: { kind: 'Sta', value: 1 } }],
  ['a generic variant', { kind: 'Full', value: pro }, 'Box[Acc]', { $kind: 'Full', $value: { $kind: 'Pro', $value: 3 } }],
  ['a generic variant of a record', { kind: 'Full', value: { kind: 'x', value: 1n } }, 'Box[Tag]',
    { $kind: 'Full', $value: { kind: 'x', value: 1 } }],
  ['a generic record', { item: sta }, 'Gen[Acc]', { item: { $kind: 'Sta' } }],
  ['qualified fields', { s: pro, o: undefined }, 'Kept', { s: { $kind: 'Pro', $value: 3 }, o: null }],
  ['a qualified payload', { kind: 'Hide', value: pro }, 'Hid', { $kind: 'Hide', $value: { $kind: 'Pro', $value: 3 } }],
  ['a list of a qualified type', [sta], 'List[Secret[Acc]]', [{ $kind: 'Sta' }]],
  ['a payload that is None', { kind: 'Has', value: undefined }, 'May', { $kind: 'Has', $value: null }],
]

describe('encodeAs', () => {
  it.each(CASES)('%s', (_name, value, type, wire) => {
    const sent = encodeAs(value, type, TYPES)
    expect(JSON.parse(JSON.stringify(sent))).toEqual(wire)
    expect(decodeAs(sent, type, TYPES)).toEqual(value)
  })

  it('writes every digit of an Int payload past 2^53', () => {
    expect(JSON.stringify(encodeAs({ kind: 'Pro', value: 9007199254740993n }, 'Acc', TYPES)))
      .toBe('{"$kind":"Pro","$value":9007199254740993}')
  })

  it('leaves an undeclared shape as it is, but for its bigints', () => {
    const raw = { kind: 'Pro', value: 3n }
    expect(encodeAs(raw, 'Value', TYPES)).toEqual({ kind: 'Pro', value: 3 })
    expect(encodeAs(raw, null, TYPES)).toEqual({ kind: 'Pro', value: 3 })
    // an inherited name is not a declared type
    expect(encodeAs(raw, 'constructor', TYPES)).toEqual({ kind: 'Pro', value: 3 })
  })

  it('carries a `__proto__` key as an own property', () => {
    const sent = encodeAs(JSON.parse('{"__proto__": {"x": 1}, "kind": "a", "value": 1}'), 'Tag', TYPES)
    expect(Object.getPrototypeOf(sent)).toBe(Object.prototype)
    expect(JSON.stringify(sent)).toBe('{"__proto__":{"x":1},"kind":"a","value":1}')
  })
})
