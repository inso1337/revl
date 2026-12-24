# The stdlib Derived module (derived values that go stale)

**The need:** a value computed from other values (a conclusion, a quote, a
pending order) does not know when one of its inputs is replaced or withdrawn,
so after a correction it still reads as current. `stdlib/derived.rvl` records,
for a derived value, which inputs and which versions it was computed from, and
gives a defined reading when any of them moves on.

It is a **library**, not a language construct: it adds no syntax and no checker
rule. The check is by recorded input versions only; it never guesses what a
function read.

## The surface

`use "stdlib/derived.rvl" { inputs_empty, supersede_in, retract_in, unsupersede_in, derive, derived_get, Reading, Derived, InputStore }`

| fn | type | meaning |
|---|---|---|
| `inputs_empty()` | `() -> InputStore` | a store with no inputs |
| `input_version(store, key)` | `(InputStore, Str) -> Int` | the latest version of `key`, `0` when none |
| `supersede_in(store, key, value)` | `(InputStore, Str, Str) -> InputStore` | record `value` as the next version of `key` |
| `retract_in(store, key)` | `(InputStore, Str) -> InputStore` | withdraw `key`: the next version is a retraction |
| `unsupersede_in(store, key)` | `(InputStore, Str) -> InputStore` | the inverse of both: drop the latest version of `key` |
| `derive(store, keys, value)` | `(InputStore, List[Str], Str) -> Derived` | record `value` as computed from `keys` at their current versions |
| `derived_get(store, d)` | `(InputStore, Derived) -> Reading` | read `d` against the store as it is now |

`Reading` is `Current(Str) | Stale(List[InputChange]) | Retracted(List[Str])`:

- **`Current(value)`** while every input the record used is at the version it
  used.
- **`Stale(changes)`** when one was superseded. Each `InputChange` names the
  key, the old and new version and the old and new value, so the reader can see
  what moved.
- **`Retracted(keys)`** when one was withdrawn. The value is not returned at
  all; a retraction wins over a supersede of another input.

Versions start at 1 and only grow. `unsupersede_in` restores the version before
the latest one, so undoing a supersede makes the record `Current` again.

The store is a plain value and `supersede_in` is a pure function, not a
registered effect: this slice gives the inverse (`unsupersede_in`) but does not
wire it into an `effect ... undo` form. Binding a supersede to the effect
accumulator is left to the caller and is not yet shown by a test.

## What the checker enforces

Nothing new, on purpose. A derived value is an ordinary value, so the flow walk
that carries an input's origin into whatever is computed from it carries it into
`Derived.value` and out of `derived_get`. A value derived from an
`Untrusted[Str]` input is still untrusted: a `Trusted[T]` sink refuses it with
`G9` until a declared `endorse` declassifies it. The module does not invent a
second rule for derivatives.

Staleness never grants or removes authority. It is information for the reader
and for any policy that wants to refuse on it.

## Limits

- Values are `Str`. A caller encodes structured inputs before storing them.
- The store is an in-memory list of every version; it is not a persistence
  service. Use `stdlib/memory.rvl` for a stored item.
- Nothing relates this to `cache ... invalidated_by`, which drops an entry on a
  capability-token event instead of marking a value stale.

## An example

`examples/derived_quote.rvl` is a `Quotes` component: a quote computed from a
price reads as stale with the old and new price once the price is revised, and
as withdrawn once the price is retracted.
