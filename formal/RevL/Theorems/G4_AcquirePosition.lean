/-!
# G4, the acquire-position rule: what a provide-method body may acquire

Inside a provide-method body the checker admits a let-effect bind only when
its acquisition is `spawn`, a result-declared host verb on a host local (item
397's compare-and-set, `Map.insert_if_absent`), or a direct call to a
`witnessed` extern (issue #3838's lift: the bind names the checked `Result`
the extern declares, not a handle). Anything else is refused with code G4,
category `acquire`, "only `spawn` may be acquired inside a provide-method
body" (`src/revl/lower.py`, `lower._do_registering`): the bind would need a
request-scoped teardown the method body does not have. Issue #3838's fixture
`tests/fixtures/effect_statement_rules/g4_acquire_let_effect_in_method.rvl`
bound an `acquire` extern there, and no model row covered the position rule,
so the refusal was the fatal `missed-G4`.

## The model

The export carries one fact per bind site the checker's walk reaches (a `GAP`
row): the method's top level and its `if`/`else` arms at any depth, while a
`verified` bracket and a `while`/`for` body are refused before the site is
reached, with a refusal that carries no guarantee code, with the acquisition
head's class: `spawn`, `witnessed`, `host-result` or `other`. The rule is
stated here. `legalB` is the rule for one site, `acquirePositionB` for a
file's sites, and `acquirePositionB_iff` is the bridge the oracle's `GAQ` row
rests on: the printed Bool is the declarative `AcquirePositionOK`.

The value-position and plain-call twins of this rule (an `acquire` extern
named as a value or called unbracketed in a provide-method body, issues #2972
and #2985) spell a different sentence and are not this row's; the host-acquire
rule (`Pool.open` in a position nothing registers) is the `HA` row's.

## What this does not cover

The rule is about the bind POSITION. Whether a site's `undo` is the inverse
its acquisition owns is the `INV` row's rule, and whether an emission call is
marked is the marker rule's; a bracket under a `while`/`for` body never
reaches this rule because the checker refuses it earlier, uncoded.
-/

namespace RevL.G4AcquirePosition

/-- The class of a bind site's acquisition head, as the export reads it. -/
inductive HeadClass where
  | spawn
  | witnessed
  | hostResult
  | other
  deriving Repr, DecidableEq

/-- One let-effect bind site inside a provide-method body (one `GAP` fact):
the acquisition head and its class. -/
structure Site where
  head : String
  cls : HeadClass
  deriving Repr, DecidableEq

/-- The rule for one site, declaratively: only `spawn`, a result-declared host
verb or a `witnessed` extern may be acquired in a provide-method body. -/
def Legal (s : Site) : Prop := s.cls ≠ .other

/-- The rule for one site, as the decider the oracle runs. -/
def legalB (s : Site) : Bool := decide (s.cls ≠ .other)

theorem legalB_iff (s : Site) : legalB s = true ↔ Legal s := by
  simp [legalB, Legal]

/-- An `other` site is refused, whatever its head is named. -/
theorem other_refused (s : Site) (h : s.cls = .other) : ¬ Legal s := by
  intro hL
  exact hL h

/-- A file's verdict: every bind site in its provide-method bodies is legal. -/
def AcquirePositionOK (ss : List Site) : Prop := ∀ s ∈ ss, Legal s

/-- The file verdict, as the decider the oracle runs. -/
def acquirePositionB (ss : List Site) : Bool := ss.all legalB

/-- **The `GAQ` verdict is the rule.** The oracle prints `acquirePositionB`;
this is what makes the printed Bool the model's judgment. -/
theorem acquirePositionB_iff (ss : List Site) :
    acquirePositionB ss = true ↔ AcquirePositionOK ss := by
  simp only [acquirePositionB, List.all_eq_true, AcquirePositionOK]
  exact forall_congr' fun s => imp_congr_right fun _ => legalB_iff s

/-- One illegal site refuses the file, wherever it sits in the list. -/
theorem refused_of_mem (ss : List Site) (s : Site) (hs : s ∈ ss)
    (hbad : ¬ Legal s) : ¬ AcquirePositionOK ss :=
  fun h => hbad (h s hs)

/-! ### The corpus shapes (issue #3838) -/

/-- `g4_acquire_let_effect_in_method.rvl`: an `acquire` extern bound in a
provide-method body. -/
def refusedMethod : List Site := [⟨"open_h", .other⟩]

/-- `ok_witnessed_let_effect_in_method.rvl`: a `witnessed` extern bound in a
provide-method body (issue #3838's lift). -/
def okWitnessed : List Site := [⟨"put_w", .witnessed⟩]

/-- The `spawn` bind every provide method may make. -/
def okSpawn : List Site := [⟨"Worker", .spawn⟩]

/-- `ok_let_effect_in_method_if.rvl`: the result-declared host verb
(`Map.insert_if_absent`) bound on a host local, inside an `if` arm. -/
def okHostResult : List Site := [⟨"store", .hostResult⟩]

theorem fixtures_decided :
    acquirePositionB refusedMethod = false ∧ acquirePositionB okWitnessed = true
    ∧ acquirePositionB okSpawn = true ∧ acquirePositionB okHostResult = true :=
  ⟨rfl, rfl, rfl, rfl⟩

/-- **Non-vacuity**: the rule both refuses and admits, and the refused file
differs from the admitted witnessed one by one site's class. -/
theorem acquire_position_not_vacuous :
    ¬ AcquirePositionOK refusedMethod ∧ AcquirePositionOK okWitnessed
    ∧ AcquirePositionOK okSpawn ∧ AcquirePositionOK okHostResult := by
  refine ⟨?_, ?_, ?_, ?_⟩
  · intro h
    have := (acquirePositionB_iff _).mpr h
    revert this; decide
  · rw [← acquirePositionB_iff]; decide
  · rw [← acquirePositionB_iff]; decide
  · rw [← acquirePositionB_iff]; decide

end RevL.G4AcquirePosition
