/-!
# G1, declared access over a component's real heads

`RevL.Theorems.G1_DeclaredAccess` states declared-only access over L0
statements, which have no component bodies, so nothing compared it with the
checker (issue #1807). The checker refuses a call head whose root names no
declared requirement, with code G1 ("`db` is not a declared requirement of
C", `src/revl/lower.py`): in the activation body, in a provide method, inside
an `if`/`else`/`while`/`for`/guard block and in a condition, and as the target
of an `intercept`.

## The model

The exporter reads every call head the component makes, at every nesting
depth, and drops the roots the checker resolves without a requirement: a
binding in the component (a `let`, `var`, parameter, loop variable, arrow or
`match` binder), a module `fn` or `extern`, a name a `use` imports, a host
family (`Map`, `Pool`, `Job`, `Stream`), and a type or variant constructor.
What remains are the ACCESS roots, and an `intercept` target that is not a
provision joins them. The rule is stated here: every access root is a declared
requirement. `accessB_iff` is the first slice's decider over a component's
access roots; the oracle's `G1` row is now the per-scope `componentAccessB`
below.

## Per scope (issue #2744, second slice)

The first reading above classified a root as local, callable, import, host
family or constructor in the exporter and COMPONENT-WIDE, so a name bound in
one method and used undeclared in another was read as local and the model
never saw it. The classification now belongs to the model and is per scope:
the exporter ships, for each scope (the activation, or one provide method),
the roots the scope uses with what the FILE alone resolves each to
(`FileKind`), and the names that scope itself binds; `classify` decides which
`RootClass` each root falls in, and `ScopeAccessOK` is the rule that no root of
a scope is `undeclared`. `scopeAccess_iff_roots_declared` bridges the new rule
to `AccessOK` above (it restates the per-scope rule in the first slice's terms,
and does not tie the roots to the exporter's), and
`other_scope_local_does_not_resolve` is the witness the component-wide reading
could not give.

## What this does not cover

The per-scope deciders above (`classify`, `ScopeAccessOK`,
`ComponentAccessOK`) are the first two slices' record: they read binding per
SCOPE, pooling a scope's bindings, so a name bound anywhere in a scope counts
as bound for every use in that scope. Since issue #3838 the oracle's verdict
no longer rests on them: it folds the scope's `GEV` event stream, and the
block-scope rule is stated in the section at the end of this module. They
remain as the slices' proved record and as the surface the coverage ratchet
re-decides with pooled bindings. What neither reading covers: a use in VALUE
position never resolves a declared requirement in the checker (only a call
head does), and the model's fall-through admits it; no corpus file fires
that divergence. For a call head the checker resolves a requirement or a host
family BEFORE the local scope, so `classify`'s `bound` is the checker's
reading in value position only; the verdict is the same either way. The
corpus measures the reading against the checker in both directions
(`missed-G1` and `formal-strict` are fatal).
-/

namespace RevL.G1Access

/-- **The rule.** Every access root names a declared requirement. -/
def AccessOK (declared roots : List String) : Prop := ∀ r ∈ roots, r ∈ declared

/-- The rule, as the decider the oracle runs. -/
def accessB (declared roots : List String) : Bool := roots.all (fun r => declared.contains r)

/-- **The `G1` verdict is the rule.** -/
theorem accessB_iff (declared roots : List String) :
    accessB declared roots = true ↔ AccessOK declared roots := by
  simp [accessB, AccessOK, List.all_eq_true]

/-- One undeclared access root refuses the component, wherever it sits. -/
theorem undeclared_refused (declared roots : List String) (r : String)
    (hr : r ∈ roots) (hn : r ∉ declared) : ¬ AccessOK declared roots :=
  fun h => hn (h r hr)

/-- Declaring more never refuses: the rule is monotone in the requirements. -/
theorem access_mono (declared declared' roots : List String)
    (hsub : ∀ r, r ∈ declared → r ∈ declared') (h : AccessOK declared roots) :
    AccessOK declared' roots :=
  fun r hr => hsub r (h r hr)

/-- Declaring the missing key admits the component it refused. -/
theorem declaring_admits (declared roots : List String) (r : String)
    (h : ∀ x ∈ roots, x ≠ r → x ∈ declared) : AccessOK (r :: declared) roots := by
  intro x hx
  by_cases hxr : x = r
  · subst hxr; exact List.mem_cons_self
  · exact List.mem_cons_of_mem _ (h x hx hxr)

/-! ### The corpus shapes -/

/-- `g1_undeclared_access.rvl`: `Logger` declares nothing and calls `db`. -/
def loggerRoots : List String := ["db"]

/-- `notes.rvl`-like: a component that calls its declared `store`. -/
def declaredRoots : List String := ["store"]

theorem fixtures_decided :
    accessB [] loggerRoots = false ∧ accessB ["db"] loggerRoots = true
      ∧ accessB ["store"] declaredRoots = true ∧ accessB ["db"] declaredRoots = false :=
  ⟨rfl, rfl, rfl, rfl⟩

/-- **Non-vacuity**: the rule refuses the undeclared access and admits it
once the key is declared. -/
theorem g1_access_not_vacuous :
    ¬ AccessOK [] loggerRoots ∧ AccessOK ["db"] loggerRoots :=
  ⟨fun h => absurd ((accessB_iff _ _).mpr h) (by decide), (accessB_iff _ _).mp rfl⟩


/-! ### Per scope (issue #2744)

What the FILE alone resolves a root to, which no scope can change: a module
`fn` or `extern` (`callable`), a name a `use` imports (`imported`), a host
family (`host`) and a type or variant constructor (`ctor`). `none` is a root
the file says nothing about, and `key` is a root that is only ever a
requirement: an `intercept` target, which no binding shadows. -/

/-- What the file alone resolves a root to. -/
inductive FileKind where
  | none
  | callable
  | imported
  | host
  | ctor
  | key
  deriving Repr, DecidableEq

/-- The class a root falls in, in one scope of one component. `bound` is a
binding of THAT scope. -/
inductive RootClass where
  | bound
  | callable
  | imported
  | host
  | ctor
  | declared
  | undeclared
  deriving Repr, DecidableEq

/-- **The per-scope classification.** A binding of the scope shadows what the
file resolves, as the checker's name resolution does for a name read in value
position (a call head resolves a requirement or a host family first, with the
same verdict); a root nothing else resolves is a declared requirement or is
undeclared. An `intercept` target (`key`) is never shadowed. -/
def classify (declared locals : List String) (fk : FileKind) (r : String) : RootClass :=
  match fk with
  | .key => if r ∈ declared then .declared else .undeclared
  | .none =>
      if r ∈ locals then .bound
      else if r ∈ declared then .declared else .undeclared
  | .callable => if r ∈ locals then .bound else .callable
  | .imported => if r ∈ locals then .bound else .imported
  | .host => if r ∈ locals then .bound else .host
  | .ctor => if r ∈ locals then .bound else .ctor

/-- A root a scope uses, with what the file alone resolves it to. -/
abbrev Use := String × FileKind

/-- **The per-scope rule.** No root a scope uses is undeclared. -/
def ScopeAccessOK (declared locals : List String) (uses : List Use) : Prop :=
  ∀ u ∈ uses, classify declared locals u.2 u.1 ≠ .undeclared

/-- The rule, as the decider the oracle runs. -/
def scopeAccessB (declared locals : List String) (uses : List Use) : Bool :=
  uses.all fun u => decide (classify declared locals u.2 u.1 ≠ .undeclared)

/-- **The per-scope verdict is the rule.** -/
theorem scopeAccessB_iff (declared locals : List String) (uses : List Use) :
    scopeAccessB declared locals uses = true ↔ ScopeAccessOK declared locals uses := by
  simp [scopeAccessB, ScopeAccessOK, List.all_eq_true]

/-- **A component is admitted when every scope is.** Each scope carries the
names it binds and the roots it uses. -/
def ComponentAccessOK (declared : List String) (scopes : List (List String × List Use)) :
    Prop :=
  ∀ s ∈ scopes, ScopeAccessOK declared s.1 s.2

/-- The component rule, as the decider the oracle runs. -/
def componentAccessB (declared : List String) (scopes : List (List String × List Use)) : Bool :=
  scopes.all fun s => scopeAccessB declared s.1 s.2

theorem componentAccessB_iff (declared : List String)
    (scopes : List (List String × List Use)) :
    componentAccessB declared scopes = true ↔ ComponentAccessOK declared scopes := by
  simp only [componentAccessB, ComponentAccessOK, List.all_eq_true]
  constructor
  · intro h s hs
    exact (scopeAccessB_iff _ _ _).mp (h s hs)
  · intro h s hs
    exact (scopeAccessB_iff _ _ _).mpr (h s hs)

/-- The roots of a scope that only a requirement can resolve: the ones its own
bindings and the file do not. -/
def accessRoots (declared locals : List String) (uses : List Use) : List String :=
  (uses.filter fun u =>
      decide (classify declared locals u.2 u.1 = .declared
        ∨ classify declared locals u.2 u.1 = .undeclared)).map (·.1)

/-- A class that is neither `declared` nor `undeclared` is not a requirement
root, and the other two split on membership of the declared requirements. -/
theorem classify_ok_iff (declared locals : List String) (fk : FileKind) (r : String) :
    classify declared locals fk r ≠ .undeclared ↔
      (classify declared locals fk r = .declared
        ∨ classify declared locals fk r = .undeclared → r ∈ declared) := by
  cases fk <;> unfold classify <;>
    by_cases h1 : r ∈ locals <;> by_cases h2 : r ∈ declared <;> simp [h1, h2]

/-- **The bridge to the first slice.** The per-scope rule admits a scope exactly
when `AccessOK` admits the roots that scope can only resolve through a
requirement. `accessRoots` is itself defined through `classify`, so this
restates the per-scope rule in the first slice's terms and does not tie the
roots to anything the exporter reads. -/
theorem scopeAccess_iff_roots_declared (declared locals : List String) (uses : List Use) :
    ScopeAccessOK declared locals uses ↔
      AccessOK declared (accessRoots declared locals uses) := by
  unfold ScopeAccessOK AccessOK accessRoots
  constructor
  · intro h r hr
    simp only [List.mem_map, List.mem_filter, decide_eq_true_eq] at hr
    obtain ⟨u, ⟨hu, hc⟩, rfl⟩ := hr
    exact (classify_ok_iff declared locals u.2 u.1).mp (h u hu) hc
  · intro h u hu
    rw [classify_ok_iff]
    intro hc
    exact h u.1 (List.mem_map.mpr ⟨u, List.mem_filter.mpr ⟨hu, by simpa using hc⟩, rfl⟩)

/-- One undeclared root refuses its scope. -/
theorem undeclared_root_refuses_scope (declared locals : List String) (uses : List Use)
    (u : Use) (hu : u ∈ uses) (hc : classify declared locals u.2 u.1 = .undeclared) :
    ¬ ScopeAccessOK declared locals uses :=
  fun h => h u hu hc

/-- Declaring more never refuses: the per-scope rule is monotone in the
requirements. -/
theorem scope_access_mono (declared declared' locals : List String) (uses : List Use)
    (hsub : ∀ r, r ∈ declared → r ∈ declared') (h : ScopeAccessOK declared locals uses) :
    ScopeAccessOK declared' locals uses := by
  intro u hu
  have hu' := h u hu
  have key : ∀ (fk : FileKind) (r : String),
      classify declared locals fk r ≠ .undeclared → classify declared' locals fk r ≠ .undeclared := by
    intro fk r hne
    cases fk <;> unfold classify at hne ⊢ <;>
      by_cases h1 : r ∈ locals <;> by_cases h2 : r ∈ declared <;>
      by_cases h3 : r ∈ declared' <;> simp [h1, h2, h3] at hne ⊢ <;>
      exact h3 (hsub r h2)
  exact key u.2 u.1 hu'

/-! ### The corpus shapes -/

/-- The scopes of a component whose first method binds `tmp` and whose second
uses it: the shape a component-wide classification read as local. -/
def methodA : List String × List Use := (["tmp"], [("tmp", .none)])
def methodB : List String × List Use := ([], [("tmp", .none)])

/-- The same two scopes with their bindings pooled, the component-wide reading. -/
def pooled : List String × List Use := (["tmp"], [("tmp", .none), ("tmp", .none)])

/-- **A name bound in one scope does not resolve in another.** The component
of two methods is refused, and the component-wide pooled reading of the same
two scopes is admitted, which is the difference the second slice makes. -/
theorem other_scope_local_does_not_resolve :
    ¬ ComponentAccessOK [] [methodA, methodB]
      ∧ ComponentAccessOK [] [pooled]
      ∧ ComponentAccessOK [] [methodA] := by
  refine ⟨?_, ?_, ?_⟩ <;> rw [← componentAccessB_iff] <;> decide

/-- The component rule over its scopes is decided in each scope's own binding:
the same use is `bound` where the scope binds it, and `undeclared` where it
does not. -/
theorem same_use_two_classes :
    classify [] ["tmp"] .none "tmp" = .bound
      ∧ classify [] [] .none "tmp" = .undeclared := by decide

/-- What the file resolves, a scope binding shadows, and an `intercept` target
is never shadowed. -/
theorem file_kinds_resolve_without_a_requirement :
    classify [] [] .callable "f" = .callable
      ∧ classify [] [] .imported "g" = .imported
      ∧ classify [] [] .host "Map" = .host
      ∧ classify [] [] .ctor "Some" = .ctor
      ∧ classify [] ["f"] .callable "f" = .bound
      ∧ classify [] ["db"] .key "db" = .undeclared
      ∧ classify ["db"] ["db"] .key "db" = .declared := by decide

/-- **Non-vacuity**: a scope is refused for an undeclared root, admitted for a
declared one, and the verdict moves with the scope's own bindings and with
the declared requirements. -/
theorem g1_scope_access_not_vacuous :
    ¬ ScopeAccessOK [] [] [("db", .none)]
      ∧ ScopeAccessOK ["db"] [] [("db", .none)]
      ∧ ScopeAccessOK [] ["db"] [("db", .none)]
      ∧ ScopeAccessOK [] [] [("f", .callable), ("Map", .host), ("Some", .ctor)]
      ∧ ¬ ScopeAccessOK [] [] [("db", .key)] := by
  refine ⟨?_, ?_, ?_, ?_, ?_⟩ <;> first
    | (rw [← scopeAccessB_iff]; decide)
    | (intro h; have := (scopeAccessB_iff _ _ _).mpr h; revert this; decide)

/-! ### Block scope (issue #3838)

The checker resolves a name WHERE IT IS READ, against the bindings in view
there: a binding counts from its own statement onward, inside its own block
and the blocks nested in it, and nowhere else. A `let` inside an `if` arm
leaves scope when the arm ends, a use before its binding is refused, and an
arrow's parameter or a `match` arm's binder binds inside its own block only.
The per-scope reading above pooled a scope's bindings, which admitted the
read-after-the-arm shape; no corpus file carried one until issue #3838's
fixtures did, and the checker's refusal of
`g1_witnessed_let_effect_read_after_if.rvl` was the fatal `missed-G1`.

The export therefore walks each scope as an ordered event stream (the `GEV`
rows) instead of pooling its bindings, and the rule is stated here over that
stream. `GAL` still lists the scope's top-level bindings, the surface the
coverage ratchet pools, but the verdict folds the stream: `enter` opens a
block, `leave` closes it, `bind` adds a name to the top block, and a `use`
is IN VIEW when its root sits in some block of the stack at that point. A
bracket's own walk order is the checker's: the `setup` statements open a
block whose bindings stay in view through the acquisition, the binding
itself is registered after the acquisition and is in view in the site
`undo` (the own-undo exemption).

What this still does not cover: a use in VALUE position never resolves a
declared requirement in the checker (only a call head does), and the model's
fall-through admits it, the same divergence the per-scope reading carried,
which no corpus file fires. For a call head the checker resolves a
requirement or a host family before the local scope, so `bound` remains the
checker's reading in value position only, with the same verdict either way. -/

/-- One event of a scope's walk: a root read, a name bound, a block opened
or closed. -/
inductive AccessEvent where
  | use (root : String)
  | bind (name : String)
  | enter
  | leave
  deriving Repr, DecidableEq

/-- Whether `root` sits in some block of the stack. -/
def inViewB (stack : List (List String)) (root : String) : Bool :=
  stack.any (fun block => block.contains root)

/-- The class of ONE use event: an `intercept` target (`key`) is never
shadowed, a root in view at its use site is `bound`, and anything else falls
through to what the file resolves it to or to the declared requirements. This
is `classify` with the scope's pooled bindings replaced by this one use's
in-view answer. -/
def eventClass (declared : List String) (fk : FileKind) (root : String)
    (inView : Bool) : RootClass :=
  if fk == .key then
    if root ∈ declared then .declared else .undeclared
  else if inView then .bound
  else
    match fk with
    | .none => if root ∈ declared then .declared else .undeclared
    | .callable => .callable
    | .imported => .imported
    | .host => .host
    | .ctor => .ctor
    | .key => .undeclared

/-- Fold a scope's event stream into the in-view answer of each use, in walk
order. -/
def useViews (events : List AccessEvent) : List (String × Bool) :=
  go events [[]] []
where
  go : List AccessEvent → List (List String) → List (String × Bool) → List (String × Bool)
    | [], _stack, acc => acc.reverse
    | .enter :: rest, stack, acc => go rest ([] :: stack) acc
    | .leave :: rest, _top :: stack, acc => go rest stack acc
    | .leave :: rest, [], acc => go rest [] acc
    | .bind name :: rest, top :: stack, acc => go rest ((name :: top) :: stack) acc
    | .bind name :: rest, [], acc => go rest [[name]] acc
    | .use root :: rest, stack, acc => go rest stack ((root, inViewB stack root) :: acc)

/-- The in-view answers of one root's uses. -/
def viewsOf (root : String) (views : List (String × Bool)) : List Bool :=
  (views.filter (fun v => v.1 == root)).map (·.2)

/-- The class of one root over its uses' in-view answers: `undeclared` when
any use classifies so, `bound` when any use is in view, and otherwise the
fall-through class its file kind and the declared requirements give it (a
root with no use event takes the fall-through of a not-in-view use). -/
def rootClass (declared : List String) (fk : FileKind) (root : String)
    (views : List Bool) : RootClass :=
  let classes := (if views.isEmpty then [false] else views).map
    (fun v => eventClass declared fk root v)
  if classes.contains .undeclared then .undeclared
  else if classes.contains .bound then .bound
  else match classes with
    | c :: _ => c
    | [] => .undeclared

/-- **The per-scope rule over the event stream.** No root a scope uses
classifies `undeclared` when its uses are read where the walk reads them. -/
def ScopeEventsOK (declared : List String) (uses : List Use)
    (events : List AccessEvent) : Prop :=
  ∀ u ∈ uses, rootClass declared u.2 u.1 (viewsOf u.1 (useViews events)) ≠ .undeclared

/-- The rule, as the decider the oracle runs. -/
def scopeEventsB (declared : List String) (uses : List Use)
    (events : List AccessEvent) : Bool :=
  uses.all fun u =>
    decide (rootClass declared u.2 u.1 (viewsOf u.1 (useViews events)) ≠ .undeclared)

/-- **The per-scope verdict is the rule.** -/
theorem scopeEventsB_iff (declared : List String) (uses : List Use)
    (events : List AccessEvent) :
    scopeEventsB declared uses events = true ↔ ScopeEventsOK declared uses events := by
  simp [scopeEventsB, ScopeEventsOK, List.all_eq_true]

/-- **A component is admitted when every scope is**, each scope carrying its
uses and its event stream. -/
def ComponentEventsOK (declared : List String)
    (scopes : List (List Use × List AccessEvent)) : Prop :=
  ∀ s ∈ scopes, ScopeEventsOK declared s.1 s.2

/-- The component rule, as the decider the oracle runs. -/
def componentEventsB (declared : List String)
    (scopes : List (List Use × List AccessEvent)) : Bool :=
  scopes.all fun s => scopeEventsB declared s.1 s.2

theorem componentEventsB_iff (declared : List String)
    (scopes : List (List Use × List AccessEvent)) :
    componentEventsB declared scopes = true ↔ ComponentEventsOK declared scopes := by
  simp only [componentEventsB, ComponentEventsOK, List.all_eq_true]
  constructor
  · intro h s hs
    exact (scopeEventsB_iff _ _ _).mp (h s hs)
  · intro h s hs
    exact (scopeEventsB_iff _ _ _).mpr (h s hs)

/-! ### The block-scope corpus shapes (issue #3838) -/

/-- `g1_witnessed_let_effect_read_after_if.rvl`: `r` bound inside an `if`
arm, read after the arm closed. The arm's block opens and closes around the
bind, so the read after it sees nothing. -/
def armBindReadAfter : List AccessEvent :=
  [.enter, .bind "r", .leave, .use "r"]

/-- The admitted twin: the same bind read inside the same arm. -/
def armBindReadInside : List AccessEvent :=
  [.enter, .bind "r", .use "r", .leave]

/-- A use before its binding in the same block: refused. -/
def useBeforeBind : List AccessEvent := [.use "r", .bind "r"]

/-- A top-level binding read later inside a nested block: admitted. -/
def topBindReadNested : List AccessEvent :=
  [.bind "r", .enter, .use "r", .leave]

/-- A binding in one arm read in the sibling arm: refused. -/
def siblingArms : List AccessEvent :=
  [.enter, .bind "r", .leave, .enter, .use "r", .leave]

theorem block_fixtures_decided :
    scopeEventsB [] [("r", .none)] armBindReadAfter = false
    ∧ scopeEventsB [] [("r", .none)] armBindReadInside = true
    ∧ scopeEventsB [] [("r", .none)] useBeforeBind = false
    ∧ scopeEventsB [] [("r", .none)] topBindReadNested = true
    ∧ scopeEventsB [] [("r", .none)] siblingArms = false
    ∧ scopeEventsB ["r"] [("r", .none)] armBindReadAfter = true := by
  decide

/-- **The bite**: the same bind and use pooled into one block (the per-scope
reading's shape) is admitted, and block-scoped it is refused; a declared
requirement admits the read after the arm where the binding does not reach. -/
theorem block_scope_bites :
    scopeEventsB [] [("r", .none)] [.bind "r", .use "r"] = true
    ∧ scopeEventsB [] [("r", .none)] armBindReadAfter = false
    ∧ scopeEventsB ["r"] [("r", .none)] armBindReadAfter = true := by
  decide

/-- **Non-vacuity**: the block-scope rule both refuses and admits, and the
refused shape differs from the admitted twin by where the read sits. -/
theorem g1_block_scope_not_vacuous :
    ¬ ScopeEventsOK [] [("r", .none)] armBindReadAfter
    ∧ ScopeEventsOK [] [("r", .none)] armBindReadInside
    ∧ ScopeEventsOK [] [("r", .none)] topBindReadNested := by
  refine ⟨?_, ?_, ?_⟩
  · intro h
    have := (scopeEventsB_iff _ _ _).mpr h
    revert this; decide
  · rw [← scopeEventsB_iff]; decide
  · rw [← scopeEventsB_iff]; decide

end RevL.G1Access
