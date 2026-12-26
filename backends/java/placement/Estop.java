// The operator E-Stop's shared vocabulary on the java tier — roadmap item 443,
// issue #122. The java twin of `backends/go/placement_runner/estop/estop.go`,
// `backends/rust/placement_runner/src/estop.rs`, `backends/typescript/estop.ts`
// and `src/revl/estop.py`.
//
// `docs/design/443-estop.md` is the reasoning of record and
// `docs/design/443-estop-tier-contract.md` fixes the E1-E8 contract every
// honoring runtime meets identically. Item 443 landed the halt on the py
// reference tier; go and rust honored it next (PR #611). The java tier kept its
// cooperative teardown and had NO E-Stop, so a placement halt SIGKILLed a java
// child and reported its residue UNKNOWN. This class is the java tier honoring
// the latch, shared by both java placement runners (the stub `PlacementRunner`
// on JDK 17 and the reactive `RealPlacementRunner` on cordis4j / JDK 21):
//
//   - the latch READER (`latchPath`, `readLatch`, `estopEngaged`), byte-for-byte
//     the rule `src/revl/estop.py::read_latch` applies — including the
//     fail-closed rule that a malformed OR unreadable latch still reads as
//     HALTED (E1) — so the tiers cannot drift on what an armed (or corrupted)
//     latch means;
//   - the in-flight crossing REGISTRY (`beginCrossing`/`endCrossing`/
//     `inFlightCrossings`): a crossing still executing when the button is hit is
//     the AMBIGUOUS one (item 440, E4);
//   - the halt INVENTORY (`estopInventory`/`estopHaltLine`), shaped into the
//     merged residue schema `src/revl/placement.py::_estop_halt_report` reads
//     (E5), byte-compatible with the shape the py runner, the go/rust tiers and
//     the ts tier emit.
//
// A java process cannot rewrite its own environment the way the go runner does
// with `os.Setenv`, so the runner publishes the spec's latch here via
// `publishLatch`; `estopEngaged` consults that override first and the ambient
// `REVL_ESTOP_LATCH` only as the fallback (the conductor sets both). The seam
// wiring lives in the runners (the accept seam in `PlacementRunner.Stub`, the
// dispatch seam in each `BridgeClient`, the idle watcher after `UP`); this
// class is the vocabulary they share. Pure JDK, no cordis4j and no runner
// dependency, so it compiles and is exercised standalone.
//
// Below it sits `SeamCodec`, the value codec both runners share: it is here
// because this is the one runner source every build already compiles.

import java.lang.invoke.MethodType;
import java.lang.reflect.Constructor;
import java.lang.reflect.Field;
import java.lang.reflect.Method;
import java.lang.reflect.Modifier;
import java.lang.reflect.ParameterizedType;
import java.lang.reflect.Type;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.NoSuchFileException;
import java.nio.file.Path;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Optional;
import java.util.concurrent.ConcurrentHashMap;
import javax.lang.model.SourceVersion;

public final class Estop {
    private Estop() {}

    // The ambient latch path, equivalent to `--estop-latch FILE`. The conductor
    // (`src/revl/placement.py`) hands a honoring child the latch in its spec and
    // also in this environment variable; the runner publishes the spec value so
    // the seams and the watcher all read one latch. Kept identical to
    // `estop.py::LATCH_ENV` / `estop.ts::LATCH_ENV` / `estop.go::LatchEnv`.
    public static final String LATCH_ENV = "REVL_ESTOP_LATCH";

    // What a latch-honoring child prints when the latch trips: its own in-flight
    // inventory, on one line, so the conductor merges it without a second
    // channel. Kept identical to `estop.py::HALTED_LINE` / `estop.go::HaltedLine`.
    public static final String HALTED_LINE = "HALTED";

    // The spec-published latch. A java process cannot set its own environment,
    // so the runner calls `publishLatch` with the spec's `estopLatch` before the
    // first crossing; `latchPath` then prefers it over the ambient variable.
    private static volatile String ambientLatch = null;

    // Publish the spec latch so every seam and the watcher read one path. A
    // placement that was never armed carries no latch and this is never called,
    // so an unarmed run is byte-identical to the pre-443 runner (E3).
    public static void publishLatch(String path) {
        if (path != null && !path.isEmpty()) {
            ambientLatch = path;
        }
    }

    // The latch file to act on: an explicit path, else `<wal>.estop`, else the
    // published spec latch, else the ambient `REVL_ESTOP_LATCH`. Mirrors
    // `estop.py::latch_path` / `estop.go::LatchPath`: deriving it from the WAL is
    // not a convenience but the durable rendezvous the reconciliation path
    // (`revl recover --wal`) names.
    public static String latchPath(String latch, String wal, boolean env) {
        if (latch != null && !latch.isEmpty()) {
            return latch;
        }
        if (wal != null && !wal.isEmpty()) {
            return wal + ".estop";
        }
        String published = ambientLatch;
        if (published != null && !published.isEmpty()) {
            return published;
        }
        if (env) {
            String fromEnv = System.getenv(LATCH_ENV);
            return (fromEnv == null || fromEnv.isEmpty()) ? null : fromEnv;
        }
        return null;
    }

    // The halt an operator wrote at `path`, or null when the latch is absent.
    //
    // A latch that EXISTS but does not parse still reads as HALTED. Failing open
    // on a malformed emergency stop is the one failure mode this feature exists
    // to prevent, so every reader — the py runtime seam, the CLI, the conductor,
    // the ts/go/rust tiers and now this — applies the same rule (E1). The same
    // reasoning covers a latch we cannot READ: an EACCES on a latch whose
    // permissions changed, or an EISDIR on a path an operator turned into a
    // directory, is an existing-but-unreadable latch, not an absent one, so it
    // too reads as HALTED. Only a genuinely absent latch (NoSuchFileException)
    // reads as not-halted, matching `estop.py::read_latch`
    // (FileNotFoundError -> None, every other OSError -> fail closed).
    public static Map<String, Object> readLatch(String path) {
        if (path == null || path.isEmpty()) {
            return null;
        }
        String text;
        try {
            text = new String(Files.readAllBytes(Path.of(path)), StandardCharsets.UTF_8);
        } catch (NoSuchFileException absent) {
            return null;
        } catch (java.io.FileNotFoundException absent) {
            return null;
        } catch (java.io.IOException unreadable) {
            // Existing but unreadable (EACCES, EISDIR, ...): fail CLOSED.
            return unreadable();
        }
        Object record;
        try {
            record = Json.parse(text);
        } catch (RuntimeException malformed) {
            return unreadable();
        }
        if (record instanceof Map<?, ?> map) {
            @SuppressWarnings("unchecked")
            Map<String, Object> typed = (Map<String, Object>) map;
            return typed;
        }
        // A JSON value that is not an object (a bare array/number/string) halts.
        return unreadable();
    }

    private static Map<String, Object> unreadable() {
        Map<String, Object> record = new LinkedHashMap<>();
        record.put("halted", true);
        record.put("reason", "operator halt (unreadable latch)");
        record.put("operator", "unknown");
        return record;
    }

    // Whether a halt is in force on the latch at `path`.
    public static boolean estopEngagedAt(String path) {
        return readLatch(path) != null;
    }

    // Whether a halt is in force on the latch this process watches (the
    // published spec latch, else the ambient `REVL_ESTOP_LATCH`). The seams
    // consult this on each incoming or outgoing crossing: the cost is one file
    // read per crossing WHILE a latch is armed, and nothing at all when none is
    // — the default — because `latchPath` short-circuits to null.
    public static boolean estopEngaged() {
        return estopEngagedAt(latchPath(null, null, true));
    }

    // --- the in-flight crossing registry (item 443, issue #122; E4) ----------

    // One boundary crossing recorded while it is in flight. A crossing still in
    // the registry when the latch trips is AMBIGUOUS: its at-most-once attempt
    // may or may not have landed (item 440).
    public static final class Crossing {
        public final String key;
        public final String method;
        public final String direction; // "accept" (an incoming call being answered)
                                        // or "dispatch" (an outgoing proxy call)
        public final long seq;

        Crossing(String key, String method, String direction, long seq) {
            this.key = key;
            this.method = method;
            this.direction = direction;
            this.seq = seq;
        }
    }

    private static final Object REGISTRY_LOCK = new Object();
    private static final Map<Long, Crossing> IN_FLIGHT = new LinkedHashMap<>();
    private static long seqCounter = 0;

    // Record a crossing as in flight and return its sequence number. The seam
    // pairs it with `endCrossing` in a finally block so a throwing handler still
    // leaves the registry clean.
    public static long beginCrossing(String key, String method, String direction) {
        synchronized (REGISTRY_LOCK) {
            long seq = ++seqCounter;
            IN_FLIGHT.put(seq, new Crossing(key, method, direction, seq));
            return seq;
        }
    }

    // Clear a recorded crossing once its handler returns.
    public static void endCrossing(long seq) {
        synchronized (REGISTRY_LOCK) {
            IN_FLIGHT.remove(seq);
        }
    }

    // A snapshot of the crossings executing right now, ordered by sequence so
    // the inventory is deterministic.
    public static List<Crossing> inFlightCrossings() {
        synchronized (REGISTRY_LOCK) {
            List<Crossing> out = new ArrayList<>(IN_FLIGHT.values());
            out.sort((a, b) -> Long.compare(a.seq, b.seq));
            return out;
        }
    }

    // --- the halt inventory (item 443, issue #122; E5) -----------------------

    private static String stringField(Map<String, Object> record, String key, String fallback) {
        if (record != null) {
            Object value = record.get(key);
            if (value instanceof String s && !s.isEmpty()) {
                return s;
            }
        }
        return fallback;
    }

    // Shape the crossings that were in flight when the button was hit into the
    // merged residue schema (`src/revl/placement.py::_estop_halt_report`),
    // byte-compatible with the shape the py runner and the go/rust/ts tiers
    // emit.
    //
    // A crossing still executing when the operator armed the latch is AMBIGUOUS
    // — its at-most-once attempt may or may not have landed (item 440), the
    // designed outcome of an operator halt, not an edge case. This tier keeps no
    // witnessed-inverse ledger, so `stranded` is empty and HONESTLY so: the halt
    // reports what it can name (the crossings in flight) rather than inventing a
    // book it does not keep, and the conductor never reads that empty list as
    // "nothing was owed" because the ambiguous crossings are still reported.
    public static Map<String, Object> estopInventory(
            String process, List<Crossing> crossings, Map<String, Object> record) {
        List<Object> inFlightEntries = new ArrayList<>();
        for (Crossing c : crossings) {
            Map<String, Object> entry = new LinkedHashMap<>();
            entry.put("kind", "estop-ambiguous");
            entry.put("state", "unresolved");
            entry.put("component", c.key);
            entry.put("method", c.method);
            entry.put("seq", c.seq);
            entry.put("entry", "crossing");
            entry.put("direction", c.direction);
            entry.put("attemptedFlag", true);
            entry.put("outcome", "unknown");
            inFlightEntries.add(entry);
        }
        Map<String, Object> inventory = new LinkedHashMap<>();
        inventory.put("process", process);
        inventory.put("verdict", "halted");
        inventory.put("reason", stringField(record, "reason", "operator halt"));
        inventory.put("operator", stringField(record, "operator", "unknown"));
        inventory.put("activations", new ArrayList<>());
        inventory.put("inFlight", inFlightEntries);
        inventory.put("stranded", new ArrayList<>());
        inventory.put("resumable", false);
        return inventory;
    }

    // The single line a latch-honoring child prints when the button is hit:
    // `[name] HALTED {inventory}`. The conductor parses it off stdout by the
    // `HALTED_LINE` prefix (`src/revl/placement.py::pump`) and merges the
    // inventory into the halt report without a second channel — the exact
    // contract the py runner and the go/rust/ts tiers already meet.
    public static String estopHaltLine(
            String process, List<Crossing> crossings, Map<String, Object> record) {
        return "[" + process + "] " + HALTED_LINE + " "
                + Json.write(estopInventory(process, crossings, record));
    }

    // --- a minimal JSON reader/writer (no dependencies) ----------------------
    //
    // The one JSON reader and writer of the java placement runners: the latch,
    // the spec and every seam line go through it. A text it cannot read is
    // refused without quoting it, since a seam line holds a call's arguments.

    static final class Json {
        final String s;
        int i;
        Json(String s) { this.s = s; }

        static Object parse(String s) {
            Json j = new Json(s);
            try {
                Object v = j.value();
                j.ws();
                if (j.i == s.length()) return v;
            } catch (IndexOutOfBoundsException | IllegalArgumentException unreadable) {
                // its message may quote the text: say only what follows
            }
            throw new IllegalArgumentException("malformed JSON");
        }

        void eat(String token) {
            if (!s.startsWith(token, i)) throw new IllegalArgumentException();
            i += token.length();
        }

        Object value() {
            ws();
            char c = s.charAt(i);
            switch (c) {
                case '{': return object();
                case '[': return array();
                case '"': return string();
                case 't': eat("true"); return Boolean.TRUE;
                case 'f': eat("false"); return Boolean.FALSE;
                case 'n': eat("null"); return null;
                default: return number();
            }
        }

        Map<String, Object> object() {
            Map<String, Object> m = new LinkedHashMap<>();
            eat("{"); ws();
            if (s.charAt(i) == '}') { i++; return m; }
            while (true) {
                ws();
                String k = string();
                ws(); eat(":");
                m.put(k, value());
                ws();
                if (s.charAt(i) == ',') { i++; continue; }
                eat("}");
                return m;
            }
        }

        List<Object> array() {
            List<Object> a = new ArrayList<>();
            eat("["); ws();
            if (s.charAt(i) == ']') { i++; return a; }
            while (true) {
                a.add(value());
                ws();
                if (s.charAt(i) == ',') { i++; continue; }
                eat("]");
                return a;
            }
        }

        String string() {
            StringBuilder b = new StringBuilder();
            i++; // opening quote
            while (true) {
                char c = s.charAt(i++);
                if (c == '"') break;
                if (c == '\\') {
                    char e = s.charAt(i++);
                    switch (e) {
                        case 'n': b.append('\n'); break;
                        case 't': b.append('\t'); break;
                        case 'r': b.append('\r'); break;
                        case 'b': b.append('\b'); break;
                        case 'f': b.append('\f'); break;
                        case '/': b.append('/'); break;
                        case '"': b.append('"'); break;
                        case '\\': b.append('\\'); break;
                        case 'u': b.append((char) Integer.parseInt(s.substring(i, i + 4), 16)); i += 4; break;
                        default: b.append(e);
                    }
                } else {
                    b.append(c);
                }
            }
            return b.toString();
        }

        Object number() {
            int start = i;
            while (i < s.length() && "+-0123456789.eE".indexOf(s.charAt(i)) >= 0) i++;
            String n = s.substring(start, i);
            // Both readers take time linear in the length of `n`. Past 64 bits no
            // `Int` holds the number, so it can only be a `Float`.
            try {
                return Long.parseLong(n);
            } catch (NumberFormatException notInt64) {
                return Double.parseDouble(n);
            }
        }

        void ws() { while (i < s.length() && Character.isWhitespace(s.charAt(i))) i++; }

        static String write(Object v) {
            StringBuilder b = new StringBuilder();
            writeTo(v, b);
            return b.toString();
        }

        static void writeTo(Object v, StringBuilder b) {
            if (v == null) { b.append("null"); return; }
            if (v instanceof String str) { b.append('"'); esc(str, b); b.append('"'); return; }
            if (v instanceof Boolean || v instanceof Number) { b.append(v); return; }
            if (v instanceof Map<?, ?> m) {
                b.append('{');
                boolean first = true;
                for (Map.Entry<?, ?> e : m.entrySet()) {
                    if (!first) b.append(',');
                    first = false;
                    b.append('"'); esc(String.valueOf(e.getKey()), b); b.append("\":");
                    writeTo(e.getValue(), b);
                }
                b.append('}');
                return;
            }
            if (v instanceof List<?> list) {
                b.append('[');
                for (int k = 0; k < list.size(); k++) { if (k > 0) b.append(','); writeTo(list.get(k), b); }
                b.append(']');
                return;
            }
            b.append('"'); esc(v.toString(), b); b.append('"');
        }

        static void esc(String s, StringBuilder b) {
            for (int k = 0; k < s.length(); k++) {
                char c = s.charAt(k);
                switch (c) {
                    case '"': b.append("\\\""); break;
                    case '\\': b.append("\\\\"); break;
                    case '\n': b.append("\\n"); break;
                    case '\t': b.append("\\t"); break;
                    case '\r': b.append("\\r"); break;
                    default: b.append(c);
                }
            }
        }
    }
}

// A refusal a runner decides itself, not one the provider raised: its text is
// the whole reply, with no exception class in front of it.
final class SeamRefusal extends RuntimeException {
    SeamRefusal(String message) { super(message); }
}

// The value codec of the java seam, shared by both placement runners (issues
// #1627 and #4249). The wire form is docs/interop-bridge.md, "Canonical value
// encoding". It sits in this file because every build of a runner compiles it.
//
// Encoding reads the value; decoding follows the DECLARED type, as reflection
// gives it, so an argument, a reply and a probe literal are read by one rule. A
// value that is not of its declared type is refused. The refusal names the
// parameter, the declared type and the position, and never the received value:
// the parameter may be a Secret[T] that nothing has registered yet.
final class SeamCodec {
    private SeamCodec() {}

    // A declared type with every type parameter bound; primitives are boxed.
    record Shape(Class<?> raw, List<Shape> args) {
        static final Shape ANY = new Shape(Object.class, List.of());

        static Shape of(Type t, Map<Type, Shape> bound) {
            if (t instanceof Class<?> c) return new Shape(MethodType.methodType(c).wrap().returnType(), List.of());
            if (!(t instanceof ParameterizedType p)) return bound.getOrDefault(t, ANY);
            List<Shape> args = new ArrayList<>();
            for (Type a : p.getActualTypeArguments()) args.add(of(a, bound));
            return new Shape((Class<?>) p.getRawType(), args);
        }

        Shape arg(int i) { return i < args.size() ? args.get(i) : ANY; }

        // What the type parameters of `c` stand for: `c` is this type, or a case of it.
        Map<Type, Shape> bind(Class<?> c) {
            Type[] params = c.getTypeParameters();
            for (Type t : c.getGenericInterfaces())
                if (t instanceof ParameterizedType p && p.getRawType() == raw) params = p.getActualTypeArguments();
            Map<Type, Shape> bound = new java.util.HashMap<>();
            for (int i = 0; i < params.length; i++) bound.put(params[i], arg(i));
            return bound;
        }

        // As revl writes it.
        @Override public String toString() {
            String head = REVL_NAMES.getOrDefault(raw, raw.getSimpleName());
            if (head.equals("RevlResult")) head = "Result";
            List<String> inner = new ArrayList<>();
            for (Shape a : args) inner.add(a.toString());
            return inner.isEmpty() ? head : head + "[" + String.join(", ", inner) + "]";
        }
    }

    private static final Map<Class<?>, String> REVL_NAMES = Map.of(
            Long.class, "Int", Integer.class, "Int32", Double.class, "Float", Boolean.class, "Bool",
            String.class, "Str", byte[].class, "Bytes", Void.class, "Unit", Object.class, "Any",
            Optional.class, "Opt");

    // --- a call's arguments, a reply, a probe's literals ---------------------

    record Param(String label, String name, Shape type) {}

    // Reflection hands out a fresh copy per read, and a request must not pay for one (item 433 F7).
    private static final Map<Method, Param[]> PARAMS = new ConcurrentHashMap<>();

    static Param[] params(Method m) {
        return PARAMS.computeIfAbsent(m, k -> {
            Param[] out = new Param[k.getParameterCount()];
            Type[] types = k.getGenericParameterTypes();
            for (int i = 0; i < out.length; i++) {
                String at = "argument " + (i + 1);
                Shape type = Shape.of(types[i], Map.of());
                // a unit compiled without `-parameters` has no name to give
                boolean named = k.getParameters()[i].isNamePresent();
                String name = named ? contractName(k.getParameters()[i].getName()) : at;
                out[i] = new Param(at + " (`" + (named ? name + ": " : "") + type + "`) of `"
                        + contractName(k.getName()) + "`", name, type);
            }
            return out;
        });
    }

    static Object[] decodeArgs(Method m, List<Object> args) {
        Param[] want = params(m);
        Object[] out = new Object[want.length];
        for (int i = 0; i < want.length; i++) out[i] = decodeAs(args.get(i), want[i]);
        return out;
    }

    static Object decodeReply(Method m, Object json) {
        Shape type = Shape.of(m.getGenericReturnType(), Map.of());
        return decodeAs(json, new Param("the reply (`" + type + "`) of `" + contractName(m.getName()) + "`",
                "the reply", type));
    }

    private static Object decodeAs(Object json, Param want) {
        try {
            return decode(json, want.type(), want.name());
        } catch (SeamRefusal bad) {
            throw new SeamRefusal(want.label() + ": " + bad.getMessage());
        }
    }

    // A probe's arguments: quoted text, or a JSON value (`None` is `null`). A
    // bare number or `true` for a declared Str is that text, as
    // `placement._probe_arg` reads it for the rust and go runners.
    static Object[] probeArgs(Method m, List<String> literals) {
        Param[] want = params(m);
        List<Object> args = new ArrayList<>();
        for (int i = 0; i < want.length; i++) {
            String t = literals.get(i);
            Object value;
            try {
                value = quoted(t) ? t.substring(1, t.length() - 1) : t.equals("None") ? null : Estop.Json.parse(t);
            } catch (IllegalArgumentException unreadable) {
                throw new SeamRefusal(want[i].label() + ": not a literal");
            }
            boolean bare = value instanceof Number || value instanceof Boolean;
            args.add(bare && want[i].type().raw() == String.class ? t : value);
        }
        return decodeArgs(m, args);
    }

    private static boolean quoted(String t) {
        return t.length() > 1 && (t.charAt(0) == '\'' || t.charAt(0) == '"') && t.charAt(t.length() - 1) == t.charAt(0);
    }

    static List<String> splitArgs(String s) {
        List<String> out = new ArrayList<>();
        int depth = 0, start = 0;
        char quote = 0;
        for (int i = 0; i < s.length(); i++) {
            char c = s.charAt(i);
            if (quote != 0) {
                if (c == '\\' && depth > 0) i++; // only a JSON string has escapes
                else if (c == quote) quote = 0;
            } else if (c == '\'' || c == '"') quote = c;
            else if ("([{".indexOf(c) >= 0) depth++;
            else if (")]}".indexOf(c) >= 0) depth--;
            else if (c == ',' && depth == 0) { out.add(s.substring(start, i).trim()); start = i + 1; }
        }
        if (!s.isBlank()) out.add(s.substring(start).trim());
        return out;
    }

    // --- wire -> value -------------------------------------------------------

    private static Object decode(Object json, Shape want, String at) {
        Class<?> raw = want.raw();
        boolean past = json instanceof Double d && d.isInfinite(); // `1e999`: no Float holds it
        if (raw == Object.class && !past) return json; // an erased type: there is nothing to rebuild it as
        if (raw == Void.class) return null;
        if (raw == Optional.class) return Optional.ofNullable(json == null ? null : decode(json, want.arg(0), at));
        if (raw == byte[].class) throw new SeamRefusal(NO_BYTES);
        if (raw == Double.class && json instanceof Number n && !past) return n.doubleValue();
        if (raw == Boolean.class && json instanceof Boolean || raw == String.class && json instanceof String) return json;
        if (json instanceof Number n && (raw == Long.class || raw == Integer.class)) {
            Long whole = whole(n);
            if (whole != null && raw == Long.class) return whole;
            if (whole != null && whole == whole.intValue()) return whole.intValue();
        }
        if (raw == List.class && json instanceof List<?> items) {
            List<Object> out = new ArrayList<>();
            for (Object item : items) out.add(decode(item, want.arg(0), at + "[" + out.size() + "]"));
            return out;
        }
        if (json instanceof Map<?, ?> m) {
            if (raw == Map.class) {
                Map<Object, Object> out = new LinkedHashMap<>();
                for (Map.Entry<?, ?> e : m.entrySet())
                    out.put(key((String) e.getKey(), want.arg(0), at), decode(e.getValue(), want.arg(1), "a value of " + at));
                return out;
            }
            if (raw.isSealed()) {
                for (Class<?> c : raw.getPermittedSubclasses())
                    if (contractName(c.getSimpleName()).equals(m.get("$kind"))) return variant(m, want, c, at);
            } else if (raw.getEnclosingClass() != null && !raw.isInterface() && !m.containsKey("$kind")) {
                return record(m, want, at);
            }
        }
        throw new SeamRefusal("`" + at + "` must be " + want + ", got " + described(json, raw));
    }

    private static Object variant(Map<?, ?> m, Shape want, Class<?> c, String at) {
        Constructor<?> ctor = c.getDeclaredConstructors()[0];
        Type[] payload = ctor.getGenericParameterTypes();
        String inside = "the " + contractName(c.getSimpleName()) + " payload of " + at;
        if (payload.length > 0)
            return build(ctor, decode(m.get("$value"), Shape.of(payload[0], want.bind(c)), inside));
        if (m.get("$value") != null) throw new SeamRefusal("`" + at + "`: that case of " + want + " takes no payload");
        return build(ctor);
    }

    private static Object record(Map<?, ?> m, Shape want, String at) {
        Map<Type, Shape> bound = want.bind(want.raw());
        List<Object> values = new ArrayList<>();
        for (Field f : dataFields(want.raw())) {
            String name = contractName(f.getName());
            values.add(decode(m.get(name), Shape.of(f.getGenericType(), bound), at + "." + name));
        }
        return build(want.raw().getDeclaredConstructors()[0], values.toArray());
    }

    private static Object build(Constructor<?> ctor, Object... values) {
        try {
            ctor.setAccessible(true);
            return ctor.newInstance(values);
        } catch (ReflectiveOperationException ex) {
            throw new SeamRefusal("cannot build a " + ctor.getDeclaringClass().getSimpleName());
        }
    }

    // A JSON object's keys are text, whatever the Map's declared key type.
    private static Object key(String text, Shape want, String at) {
        if (want.raw() == String.class || want.raw() == Object.class) return text;
        try {
            return decode(Estop.Json.parse(text), want, "a key of " + at);
        } catch (IllegalArgumentException unreadable) {
            throw new SeamRefusal("`a key of " + at + "` must be " + want);
        }
    }

    // The 64-bit integer a JSON number is, or null. A peer may write a whole
    // number as `3.0`; past 2^53 a double no longer says which integer it was.
    private static Long whole(Number n) {
        if (n instanceof Long l) return l;
        double d = n.doubleValue();
        return n instanceof Double && d == Math.rint(d) && Math.abs(d) <= 1L << 53 ? (Long) (long) d : null;
    }

    private static String described(Object json, Class<?> raw) {
        if (json == null) return "no value";
        if (json instanceof Boolean) return "a boolean";
        if (json instanceof String) return "a string";
        if (json instanceof List<?>) return "a list";
        if (json instanceof Map<?, ?>) return raw.isSealed() ? "an object that names no case of it" : "an object";
        if (raw == Double.class) return "a number too large for one";
        return raw == Long.class || raw == Integer.class ? "a number that is not one" : "a number";
    }

    // --- value -> wire -------------------------------------------------------

    static Object encode(Object v) {
        if (v == null || v instanceof Boolean || v instanceof Number || v instanceof String) return v;
        if (v instanceof byte[]) throw new SeamRefusal(NO_BYTES);
        if (v instanceof Optional<?> o) return o.isPresent() ? encode(o.get()) : null;
        if (v instanceof List<?> list) {
            List<Object> out = new ArrayList<>();
            for (Object e : list) out.add(encode(e));
            return out;
        }
        Map<String, Object> out = new LinkedHashMap<>();
        if (v instanceof Map<?, ?> m) {
            for (Map.Entry<?, ?> e : m.entrySet()) out.put(String.valueOf(e.getKey()), encode(e.getValue()));
            return out;
        }
        Class<?> cls = v.getClass();
        boolean variant = false;
        for (Class<?> i : cls.getInterfaces()) variant |= i.isSealed();
        if (variant) out.put("$kind", contractName(cls.getSimpleName()));
        try {
            for (Field f : dataFields(cls)) {
                f.setAccessible(true);
                out.put(variant ? "$value" : contractName(f.getName()), encode(f.get(v)));
            }
        } catch (IllegalAccessException ex) {
            throw new SeamRefusal("cannot encode a " + cls.getSimpleName());
        }
        return out;
    }

    // How a probe prints a result: the structure, not java's `Box@1b2c`.
    static String render(Object v) {
        if (v == null) return "null";
        if (v instanceof Optional<?> o) return o.isPresent() ? render(o.get()) : "None";
        if (v instanceof String) return "\"" + v + "\"";
        if (v instanceof Boolean || v instanceof Number) return String.valueOf(v);
        try {
            return Estop.Json.write(encode(v));
        } catch (SeamRefusal bytes) {
            return "<a value holding Bytes>";
        }
    }

    private static final String NO_BYTES = "a `Bytes` value has no wire form and does not cross a process seam";

    private static List<Field> dataFields(Class<?> cls) {
        List<Field> out = new ArrayList<>();
        for (Field f : cls.getDeclaredFields())
            if (!Modifier.isStatic(f.getModifiers()) && !f.isSynthetic()) out.add(f);
        return out;
    }

    // The declared name behind a java one: the emitter escapes a java keyword
    // with one trailing `_` (`default` -> `default_`; `_mangle` in emit.py).
    static String contractName(String java) {
        String root = java.replaceAll("_+$", "");
        boolean escaped = !root.equals(java) && (SourceVersion.isKeyword(root)
                || root.equals("record") || root.equals("var") || root.equals("yield"));
        return escaped ? java.substring(0, java.length() - 1) : java;
    }
}
