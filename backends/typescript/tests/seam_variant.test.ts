// issues #4200, #4207, #4208: a seam value is coded by its declared type, in both
// directions. A variant crosses as `{ $kind, $value? }` and a record that looks
// like one does not. The two-process runs are tests/test_ts_seam_variant_args_4200.py.
import { describe, expect, it } from 'vitest'

import { SeamTypeError, decodeAs, encodeAs, parseWire } from '../bridge.ts'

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

const BIG = 9007199254740993n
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
  ['a map', new Map([['b', 2n], ['a', 1n], ['__proto__', 3n]]), 'Map[Str, Int]', JSON.parse('{"b":2,"a":1,"__proto__":3}')],
  ['an empty map', new Map(), 'Map[Str, Int]', {}],
  ['a map of Int keys', new Map([[-7n, pro], [BIG, sta]]), 'Map[Int, Acc]',
    { '-7': { $kind: 'Pro', $value: 3 }, '9007199254740993': { $kind: 'Sta' } }],
  ['a map of look-alike records', new Map([['a', { kind: 'Pro', value: 3n }]]), 'Map[Str, Tag]', { a: { kind: 'Pro', value: 3 } }],
  ['floats', [NaN, Infinity, -Infinity, -0, 0, 1.5], 'List[Float]', [NaN, Infinity, -Infinity, -0, 0, 1.5]],
  ['Int32', [-2147483648, 7], 'List[Int32]', [-2147483648, 7]],
  ['a Unit payload', { kind: 'Ok', value: undefined }, 'Result[Unit, Str]', { $kind: 'Ok', $value: null }],
  ['text that holds the words', 'NaN "-Infinity\\" é😀', 'Str', 'NaN "-Infinity\\" é😀'],
]

const REC = 'ODD-9a8b7c6d'

/** value, declared type, the error: declared names and types, never the value */
const UNSENT: Array<[unknown, string, string]> = [
  [REC, 'Secret[Int]', 'p: expected Secret[Int]'],
  [2n ** 63n, 'Int', 'p: expected Int'],
  [2147483648, 'Int32', 'p: expected Int32'],
  [1.5, 'Int', 'p: expected Int'],
  [undefined, 'Str', 'p: expected Str'],
  [{ kind: REC }, 'Acc', 'p: expected Acc'],
  [{ kind: 'Pro', value: REC }, 'Acc', 'p: Pro: expected Int'],
  [{ kind: 'Sta', value: REC }, 'Acc', 'p: expected Acc'],
  [{ acc: { kind: REC }, tag: { kind: 'x', value: 1n } }, 'Holder', 'p: acc: expected Acc'],
  [{ kind: REC }, 'Tag', 'p: value: expected Int'],
  [[pro, REC], 'List[Acc]', 'p: a list item: expected Acc'],
  [new Map([[REC, 1n]]), 'Map[Int, Int]', 'p: a map key: expected Int'],
  [new Map([['a', REC]]), 'Map[Str, Int]', 'p: a map value: expected Int'],
  [new Map([['$kind', 'x']]), 'Map[Str, Str]', 'p: expected Map[Str, Str]'],
  [new TextEncoder().encode(REC), 'Bytes', 'p: Bytes has no wire form'],
  [{ item: new Uint8Array(2) }, 'Gen[Opt[Bytes]]', 'p: item: Bytes has no wire form'],
  [() => REC, 'Value', 'p: a host value has no wire form'],
]
const UNREAD: Array<[unknown, string, string]> = [
  [{ $kind: REC }, 'Acc', 'p: expected Acc'],
  [{ $kind: 'Pro' }, 'Acc', 'p: Pro: expected Int'],
  [{ kind: 'Pro', value: 3 }, 'Acc', 'p: expected Acc'],
  [{ $kind: 'Ok', $value: REC }, 'Result[Holder, Str]', 'p: Ok: expected Holder'],
  [{ $kind: 'Pro', $value: 3 }, 'OnlyKind', 'p: expected OnlyKind'],
  [{ '01': 1 }, 'Map[Int, Int]', 'p: expected Map[Int, Int]'],
  [{ [REC]: 1 }, 'Map[Int, Int]', 'p: expected Map[Int, Int]'],
  [[1], 'Map[Str, Int]', 'p: expected Map[Str, Int]'],
  [{ 0: 1 }, 'List[Int]', 'p: expected List[Int]'],
  [null, 'Str', 'p: expected Str'],
  [REC, 'Bytes', 'p: Bytes has no wire form'],
]

describe('encodeAs', () => {
  it.each(CASES)('%s', (_name, value, type, wire) => {
    const sent = encodeAs(value, type, TYPES)
    expect(parseWire(sent)).toEqual(wire)
    expect(decodeAs(parseWire(sent), type, TYPES)).toEqual(value)
  })

  it.each(UNSENT)('refuses to send %o as %s', (value, type, text) => {
    expect(() => encodeAs(value, type, TYPES, 'p')).toThrow(new SeamTypeError(text))
  })

  it.each(UNREAD)('refuses to read %o as %s', (wire, type, text) => {
    expect(() => decodeAs(wire, type, TYPES, 'p')).toThrow(new SeamTypeError(text))
  })

  // value, its type, the wire: a declaration comes before the built-in it is named like
  it.each([
    [{ a: 'x' }, 'Int', '{"a":"x"}'], [3n, 'Int', '3'], [{ a: 1n }, 'Unit', '{"a":1}'], [undefined, 'Unit', 'null'],
    [{ a: 1n }, 'Opt[Rec]', '{"a":1}'], [{ a: 1n }, 'Any', '{"a":1}'], [true, 'Any', 'true'],
  ])('sends and reads %o as the declared or the built-in %s', (value, type, wire) => {
    const record = (a: string, params: string[] = []) => ({ params, kind: 'record', fields: { a } })
    const types = { Int: record('Str'), Unit: record('Int64'), Opt: record('T', ['T']), Any: record('Int64'), Rec: record('Int64') }
    // `Int` is redeclared here, so the fields of the others go by an erased name
    const text = encodeAs(value, type, types)
    expect(text).toBe(wire)
    expect(encodeAs(decodeAs(parseWire(text), type, types), type, types)).toBe(wire)
  })

  it('refuses what neither a declaration nor its built-in name takes', () => {
    const types = { Unit: { kind: 'record', fields: { a: 'Int' } }, Bytes: { kind: 'variant', cases: [{ name: 'Raw' }] } }
    expect(() => encodeAs({ a: REC }, 'Unit', types, 'p')).toThrow('p: a: expected Int')
    expect(() => decodeAs(REC, 'Unit', types, 'p')).toThrow('p: expected Unit')
    expect(() => encodeAs(new Uint8Array(2), 'Bytes', types, 'p')).toThrow('p: Bytes has no wire form')
  })

  it('names the parameter of a value nested past the stack', () => {
    const deep: unknown[] = []
    deep.push(deep)
    expect(() => encodeAs(deep, 'Value', TYPES, 'p')).toThrow('p: the value cannot be coded as Value')
  })

  it('writes a Float as py does', () => {
    expect(encodeAs([NaN, Infinity, -Infinity, -0, 3, 2 ** 60, 1.5, 1e21], 'List[Float]'))
      .toBe('[NaN,Infinity,-Infinity,-0.0,3.0,1152921504606847000.0,1.5,1e+21]')
  })

  it('writes every digit of an Int payload past 2^53', () => {
    expect(encodeAs({ kind: 'Pro', value: BIG }, 'Acc', TYPES))
      .toBe('{"$kind":"Pro","$value":9007199254740993}')
  })

  it('goes by the declared cases where the type is erased', () => {
    const { Acc } = TYPES
    // an inherited name is not a declared type
    for (const type of ['Value', null, 'constructor']) {
      expect(encodeAs([pro, { kind: 'x', value: 3n }], type, { Acc })).toBe('[{"$kind":"Pro","$value":3},{"kind":"x","value":3}]')
      expect(encodeAs({ kind: 'x', value: 3n }, type, TYPES)).toBe('{"kind":"x","value":3}')
      expect(() => encodeAs(pro, type, TYPES, 'p')).toThrow('p: a variant and a record look alike here: declare the type')
    }
  })

  it('carries a `__proto__` key as an own property', () => {
    const wire = '{"__proto__":{"x":1},"kind":"a","value":1}'
    expect(encodeAs(JSON.parse(wire), 'Tag', TYPES)).toBe(wire)
    expect(Object.getPrototypeOf(decodeAs(JSON.parse(wire), 'Tag', TYPES))).toBe(Object.prototype)
  })
})
