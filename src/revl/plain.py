"""The sentence a refusal gives the person who wrote the source (issue #3498).

A refusal carries its full `message`, its `hint` and its `code` for whoever
wants them. Beside those it carries `plain`: one sentence, two at most, for
someone who has never read the compiler's design. A product that shows a
refusal to its own user (a player who sent a rule, say) shows this one.

This module holds the sentences for the refusals an untrusted author can meet
outside `admit_profile` (whose own table, `admit_profile.PLAIN`, stays beside
its raise sites). Keyed by the refusal's code, then by which of that code's
refusals it is. `{name}` is the author's own spelling of what was refused;
some sentences name a second fact (`{line}`, `{policy}`, `{kind}`,
`{source}`).

Every sentence names no diagnostic code, no item or issue number, no compiler
file and none of the internal vocabulary
`tests/test_untrusted_refusal_plain_3432.py` rejects. That test reads every
raise site that uses this table and fails when one passes no sentence, names a
code the table does not hold, or names a kind its code has no sentence for.

A later refusal an author can meet adds its row here rather than a new shape.

Every code here is one `revl explain` answers for: an existing guarantee
(`G1`, `G2`, `G4`, `G8`, `G9`, `T1`, `T3`, `G-RETAIN`, `G-SECRET`,
`G-SECRET-FLOW`, `G-MODEL-PLACE`). A refusal that needs a new code of its own is an open
question for the maintainer: tests/test_explain_coverage_2028.py and the
evolution curriculum count a literal `RevlError(code="X")` outside the
guarantee catalogue as a reserved code that `revl explain` must refuse, and
whether a code with an `OTHER_CODES` row counts as explained in the curriculum
is not settled. Settle that before adding one here.
"""

from __future__ import annotations

PLAIN: dict[str, dict[str, str]] = {
    "G1": {
        "two_imports": "`{name}` is brought in from two files here, so it is "
                       "not clear which one is meant: where one of them is "
                       "brought in, write `as` and a new name after it.",
        "import_and_own": "`{name}` is brought in from another file and is "
                          "also written in this one, so it is not clear which "
                          "one is meant: where it is brought in, write `as` "
                          "and a new name after it.",
        "codec_operand": "`{name}` is written here as a name, not as the "
                         "JSON form: bind the value to a name first, then "
                         "write `{name}` and that name with a space between.",
    },
    "G2": {
        "unbound": "This change names a place `{name}` that has not been "
                   "chosen yet: ask the operator to choose it, or write a "
                   "fixed `realm(\"...\")` instead.",
        "unbound_route": "This change routes through a place `{name}` that "
                         "has not been chosen yet: ask the operator to choose "
                         "it, or write a fixed `realm(\"...\")` in the list "
                         "instead.",
        "twice": "This change sends `{name}` to the same place twice: ask the "
                 "operator for a different place for each entry, or drop the "
                 "repeated one.",
        "replace": "This change would replace `{name}`, which is already "
                   "running: give your component a new name.",
    },
    "T1": {
        "codec_error": "`{name}` gives back a `DecodeError` when the value "
                       "does not fit, and that type is not imported here: add "
                       "`DecodeError` to the `use` of `stdlib/json.rvl`.",
    },
    "G4": {
        "codec": "`{name}` is a `{type}`, which plain JSON cannot hold "
                 "exactly: {fix}.",
    },
    "T3": {
        "hole": "This change is not finished: `{name}` on line {line} still "
                "has to be written, so fill in every `hole` before sending it.",
    },
    "G8": {
        "use": "This change may only import files kept beside it: `{name}` "
               "reaches outside, so send that file with the change, or use an "
               "installed module by its usual name.",
    },
    "G9": {
        "flow": "`{name}` would act on input nobody has checked yet: check it "
                "first with a check you have been given, then pass on the "
                "checked value.",
        "branch": "`{name}` would act on a choice that input nobody has "
                  "checked yet made: check that input first with a check you "
                  "have been given, then choose from the checked value.",
        "undeclared_endorse": "`{name}` marks input as safe, but the function "
                              "it is in does not say it may: add `{name}` to "
                              "that function's own declaration, or remove it.",
    },
    "G-SECRET": {
        "flow": "A secret key reaches `{name}`, and a key may never leave the "
                "code it was given to: stop passing it on.",
        "endorse": "`{name}` cannot be written: a secret key can never be "
                   "marked as safe to share, so remove it.",
        "codec": "`{name}` holds a secret, and a secret is never read from "
                 "or written to plain JSON: leave it out of the type, and "
                 "carry it beside the value.",
    },
    "G-SECRET-FLOW": {
        "flow": "A private value reaches `{name}`, which could show it to "
                "others: pass it only where the receiver is marked "
                "`Secret[T]`.",
    },
    "G-MODEL-PLACE": {
        "ceiling": "`{name}` would send private data to a model it may not "
                   "reach: send it to a model kept on this machine, or leave "
                   "the private data out.",
        "reach": "`{name}` uses a model this action does not list: add that "
                 "model to the action's `route model` list, or use one it "
                 "lists.",
    },
    "G-RETAIN": {
        "past_deadline": "`{name}` would store data past the date it may be "
                         "kept: remove that write, or store the data "
                         "somewhere that does not keep it.",
        "no_policy": "`{name}` marks data as kept without saying under which "
                     "rule: write `Retained[T, <rule>]` naming a `retention` "
                     "rule that already exists.",
        "unknown_policy": "`{name}` names a rule for keeping data, "
                          "`{policy}`, that does not exist here: name one "
                          "that does.",
        "derives_kind": "`{name}` says it makes a `{kind}` copy, and that is "
                        "not a kind of copy that can be tracked: name a kind "
                        "that can.",
        "derives_input": "`{name}` says it is made from `{source}`, but it has "
                         "no input called `{source}`: name one of its own "
                         "inputs.",
        "derives_unkept": "`{name}` says it is made from `{source}`, but "
                          "`{source}` is not marked as kept data: write it as "
                          "`{source}: Retained[T, <rule>]`.",
        "derives_uncovered": "`{name}` makes a `{kind}` copy that the rule "
                             "`{policy}` does not track: make a kind of copy "
                             "that rule tracks.",
        "derives_twice": "`{name}` says twice how its result is kept: keep "
                         "either the `Retained` result or the `derives` "
                         "clause, not both.",
    },
}


def plain(code: str, kind: str, name: str, /, **more: object) -> str:
    """The author-facing sentence for one refusal: `PLAIN[code][kind]` with
    the author's own `name` and any further fact the sentence names. The
    first three are positional only, so a sentence may name a `{kind}`."""
    return PLAIN[code][kind].format(name=name, **more)
