// Single-process, once-mode runner for `revl run --backend java --once`
// (docs/v2.0-roadmap.md §2, "Toward early production"). The multi-process
// PlacementRunner in this directory holds a composition live and serves its
// keys across sockets; this runner is the degenerate single-process form the
// `run` driver needs: load every component in load order on one stub-cordis4j
// Context, prove the composition is UP, tear it down LIFO (consumers before
// providers), and prove the live runtime holds no residue afterwards — the
// Java mirror of the rust runner's registry/reflect no-residue check
// (backends/rust/placement_runner/src/main.rs) and the py driver's
// registry.size==0 / reflect.store=={} teardown check (src/revl/run.py).
//
// It shares PlacementRunner's JSON parser (PlacementRunner.Json) — compile the
// two together — and carries no composition-specific knowledge: the emitted
// revl.Components (backends/java/emit.py) supplies the Plugin classes and the
// service interfaces, looked up reflectively from the spec.
//
// Residue is read through the *public* Context API: a provided key resolves
// with ctx.get(iface) while the composition is up, and — after a full LIFO
// teardown, when every provide-disposable has run and removed its entry — the
// same ctx.get must fail (no provider). No provider still resolving is the
// proof the registry was left empty, expressed without reaching into runtime
// internals, so the check reads the same against the real cordis4j Context.

import io.cordis4j.core.Context;
import io.cordis4j.core.Disposable;
import io.cordis4j.core.Plugin;

import java.nio.file.Files;
import java.nio.file.Path;
import java.util.ArrayList;
import java.util.List;
import java.util.Map;

public final class RunOnce {
    static String name = "run";

    // Every console line reads through the declared Secret[T] registry the
    // emitted Components carries (item 421 F6); PlacementRunner binds it.
    static void log(String channel, String subject, String detail) {
        System.out.println(("[" + name + "] " + pad(channel, 6) + "| "
                + pad(PlacementRunner.redactSecrets(subject), 16) + "| "
                + PlacementRunner.redactSecrets(detail)).stripTrailing());
    }

    /** The spec's provisions: each (key, iface, realm) the composition
     *  publishes. A spec written before issue #1550 carries only `provides` +
     *  `ifaces`, which are read as shared-realm provisions. */
    @SuppressWarnings("unchecked")
    static List<Map<String, Object>> placementsOf(Map<String, Object> spec) {
        Object placements = spec.get("placements");
        if (placements != null) {
            return (List<Map<String, Object>>) placements;
        }
        Map<String, Object> ifaces = (Map<String, Object>) spec.getOrDefault("ifaces", Map.of());
        List<Map<String, Object>> out = new ArrayList<>();
        for (Object key : (List<Object>) spec.getOrDefault("provides", List.of())) {
            Object iface = ifaces.get((String) key);
            if (iface != null) {
                Map<String, Object> p = new java.util.HashMap<>();
                p.put("key", key);
                p.put("iface", iface);
                out.add(p);
            }
        }
        return out;
    }

    /** `kv` for a shared-realm provision, `kv@tenant_a` for an isolated one
     *  (the `revl audit` spelling). */
    static String label(Map<String, Object> p) {
        Object realm = p.get("realm");
        return realm == null ? (String) p.get("key") : p.get("key") + "@" + realm;
    }

    /** Whether the provision answers now: a shared-realm read for a shared
     *  provision, a STRICT single-realm read (no fallback) for an isolated
     *  one, so a withdrawn tenant never reads as the other tenant's live one. */
    static boolean isLive(Context ctx, Map<String, Object> p) throws ClassNotFoundException {
        Class<?> type = Class.forName((String) p.get("iface"));
        Object realm = p.get("realm");
        if (realm != null) {
            return ctx.serviceInRealm(type, (String) realm).isPresent();
        }
        try {
            ctx.get(type);
            return true;
        } catch (RuntimeException notLive) {
            return false;
        }
    }

    static String pad(String s, int n) {
        StringBuilder b = new StringBuilder(s);
        while (b.length() < n) b.append(' ');
        return b.toString();
    }

    /** Whether an activation stopped on a requirement nothing provides yet,
     *  rather than on its own body (issue #4128). cordis4j has no PENDING state:
     *  it throws from the `ctx.get` an emitted `apply` reads each requirement
     *  with. That is the only `ctx.get` an `apply` calls directly, so the throw
     *  site tells the two apart, for a spawned component as for a loaded one. */
    static boolean isUnmetRequirement(RuntimeException fault) {
        StackTraceElement[] at = fault.getStackTrace();
        return fault instanceof io.cordis4j.core.CordisException
                && at.length > 1
                && at[0].getClassName().equals(Context.class.getName())
                && at[0].getMethodName().equals("get")
                && at[1].getMethodName().equals("apply");
    }

    /** Component names are identifiers, so they need no JSON escaping. */
    static String jsonNames(List<String> names) {
        return names.isEmpty() ? "[]" : "[\"" + String.join("\", \"", names) + "\"]";
    }

    // The first line of stdin, read a byte at a time (issue #1621).
    private static String readProofToken() throws java.io.IOException {
        StringBuilder token = new StringBuilder();
        int b;
        while ((b = System.in.read()) != -1 && b != '\n') {
            token.append((char) b);
        }
        return token.toString().trim();
    }

    @SuppressWarnings("unchecked")
    public static void main(String[] argv) throws Exception {
        Map<String, Object> spec = (Map<String, Object>) PlacementRunner.Json.parse(Files.readString(Path.of(argv[0])));
        name = (String) spec.getOrDefault("name", "run");
        // issue #1621: the `--once` runner hands this process a per-run token as
        // the first line of stdin, and the four proof lines (UP, NO-RESIDUE,
        // RESIDUE-LEFT, DOWN) carry it, so a program's own output cannot forge
        // them. Read before any component loads (so before any host code runs),
        // into a local of main that no other class can name. The spec carries
        // only the flag: it is a file the program could read.
        String proofName = Boolean.TRUE.equals(spec.get("proofOnStdin"))
                ? name + "#" + readProofToken()
                : name;
        String container = (String) spec.getOrDefault("module", "revl.Components");
        PlacementRunner.bindSecretRegistry(container); // before the first line is printed
        Map<String, Object> config = (Map<String, Object>) spec.getOrDefault("config", Map.of());
        List<Object> components = (List<Object>) spec.getOrDefault("components", List.of());

        Context ctx = new Context();

        // 1. load this composition's components, in load order (providers first)
        List<String> order = new ArrayList<>();
        List<Disposable> fibers = new ArrayList<>();
        List<String> faulted = new ArrayList<>();
        List<String> failed = new ArrayList<>();  // faulted by their own body
        List<String> pending = new ArrayList<>(); // faulted on an unmet requirement
        for (Object comp : components) {
            String cname = (String) comp;
            Class<?> cls = Class.forName(container + "$" + cname + "Plugin");
            Plugin plugin = (Plugin) instantiate(cls, (Map<String, Object>) config.getOrDefault(cname, Map.of()));
            // A faulting activation (a `fail` step, or the fault sweep's
            // injected `fail`) throws out of apply(). The emitted apply()
            // SELF-REVERTS first — it disposes its own effect scope and runs
            // the frame's Phase-2 compensations before rethrowing — so the
            // failed component leaves nothing behind. Mirror the go/py runners
            // (backends/go/placement_runner/main.go step 2 logs the load error
            // and continues; src/revl/run.py the same): record the load error
            // and press on to the LIFO teardown of the components that DID
            // come up and the no-residue proof, rather than letting the throw
            // abort the process. This is what lets the java tier drive a
            // faulting activation and JOIN the cross-tier fault-sweep
            // agreement (roadmap item 341 / fault-sweep item 125).
            Disposable disposable;
            try {
                disposable = plugin.apply(ctx);
            } catch (RuntimeException activationFault) {
                faulted.add(cname);
                (isUnmetRequirement(activationFault) ? pending : failed).add(cname);
                log("load", cname, "load error: " + activationFault.getMessage());
                continue;
            }
            fibers.add(disposable);
            order.add(cname);
            log("load", cname, "state=Active");
        }

        // 2. every provision resolves while the composition is up, in the realm
        //    it is published in (issue #1550: an isolated key is not in the
        //    shared realm, so a shared-realm read threw `no provider` for a
        //    composition that had loaded cleanly). When a component FAULTED
        //    during load (a `fail`; the fault sweep) the provisions it would
        //    have made are legitimately absent, so a non-resolving one is
        //    expected there, not an error. On a normal run (nothing faulted)
        //    the UP proof stays strict: an absent provision is a real failure
        //    and still aborts, exactly as before.
        List<Map<String, Object>> placements = placementsOf(spec);
        for (Map<String, Object> p : placements) {
            String iface = (String) p.get("iface");
            if (!isLive(ctx, p)) {
                if (faulted.isEmpty()) {
                    throw new io.cordis4j.core.CordisException(
                            "no provider for " + iface + " at " + label(p));
                }
                log("provide", label(p), "not live (a component faulted this run)");
                continue;
            }
            log("provide", label(p), "live [" + simple(iface) + "]");
        }

        // issue #4128: the `--once` driver fails the run on a component that
        // FAILED and names the ones PENDING behind it, so it is told which.
        if (Boolean.TRUE.equals(spec.get("proofOnStdin"))) {
            System.out.println("[" + proofName + "] COMPONENTS {\"failed\": "
                    + jsonNames(failed) + ", \"pending\": " + jsonNames(pending) + "}");
        }
        System.out.println("[" + proofName + "] UP");
        System.out.flush();

        // 3. teardown, consumers before providers (reverse load order) — the
        //    same LIFO contract run.py's _dispose_all and the rust runner enforce
        //    A dispose that threw stopped its own inverse chain part-way, so the
        //    unwind is not finished (issue #2339): keep going so every other
        //    fiber still gets its dispose, then print no residue verdict and no
        //    `DOWN` (the conductor reads `DOWN` as proof the LIFO unwind
        //    completed). The java dispose is synchronous, so there is no wait to
        //    bound.
        List<String> unconfirmed = new ArrayList<>();
        for (int idx = fibers.size() - 1; idx >= 0; idx--) {
            try {
                fibers.get(idx).dispose();
            } catch (Throwable failure) {
                unconfirmed.add(order.get(idx));
                log("swap", order.get(idx), "dispose NOT confirmed: "
                        + failure.getClass().getSimpleName());
                continue;
            }
            log("swap", order.get(idx), "dispose -> inverses replay (LIFO)");
        }
        if (!unconfirmed.isEmpty()) {
            PlacementRunner.haltTeardownIncomplete(name, unconfirmed);
        }

        // 4. no-residue proof: after teardown no provision still resolves, each
        //    read in the realm it was published in (issue #1550)
        int live = 0;
        for (Map<String, Object> p : placements) {
            if (isLive(ctx, p)) {
                live++;
                log("residue", label(p), "STILL LIVE [" + simple((String) p.get("iface")) + "]");
            }
        }
        log("residue", "provisions", live + " service(s) still provided");
        if (live == 0) {
            // item 322 Slice 2: a clean unload. Under REVL_WAL, stamp the WAL's
            // discharge + terminal marker so `revl recover` rolls this activation
            // FORWARD (a crash before this point leaves no marker -> roll-back).
            recordCleanUnload(container);
            System.out.println("[" + proofName + "] NO-RESIDUE — the composition left nothing behind");
        } else {
            System.out.println("[" + proofName + "] RESIDUE-LEFT — see the residue lines above");
        }
        System.out.println("[" + proofName + "] DOWN");
        System.out.flush();
    }

    // Stamp the WAL commit-path proof + terminal marker via the emitted recording
    // sink, reflectively so this runner still compiles against a Components
    // emitted WITHOUT --record (no sink present) and no-ops when REVL_WAL is
    // unset. The java mirror of go's crash producer calling revlRecordDischarge /
    // revlRecordActivationComplete on a clean dispose.
    static void recordCleanUnload(String container) {
        String wal = System.getenv("REVL_WAL");
        if (wal == null || wal.isEmpty()) {
            return;
        }
        try {
            Class<?> comp = Class.forName(container);
            comp.getMethod("revlRecordDischarge").invoke(null);
            comp.getMethod("revlRecordActivationComplete").invoke(null);
        } catch (ReflectiveOperationException absent) {
            // Components was emitted without --record (no sink): nothing to stamp.
        }
    }

    static String simple(String binaryName) {
        int at = Math.max(binaryName.lastIndexOf('$'), binaryName.lastIndexOf('.'));
        return at >= 0 ? binaryName.substring(at + 1) : binaryName;
    }

    static Object instantiate(Class<?> cls, Map<String, Object> config) throws Exception {
        if (config == null || config.isEmpty()) {
            return cls.getDeclaredConstructor().newInstance();
        }
        Object[] values = config.values().toArray();
        for (java.lang.reflect.Constructor<?> ctor : cls.getDeclaredConstructors()) {
            if (ctor.getParameterCount() == values.length) {
                Class<?>[] types = ctor.getParameterTypes();
                Object[] coerced = new Object[values.length];
                for (int i = 0; i < values.length; i++) {
                    coerced[i] = coerce(values[i], types[i]);
                }
                return ctor.newInstance(coerced);
            }
        }
        return cls.getDeclaredConstructor().newInstance();
    }

    static Object coerce(Object value, Class<?> type) {
        if (value instanceof Number n) {
            if (type == int.class || type == Integer.class) return n.intValue();
            if (type == long.class || type == Long.class) return n.longValue();
            if (type == double.class || type == Double.class) return n.doubleValue();
        }
        return value;
    }
}
