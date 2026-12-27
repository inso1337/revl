//! item 130 Slice 3 exit test on the rust tier — the EMITTED stream components
//! (from scenarios/stream.rvl) driven by the REAL cordis-rs runtime.
//! docs/design/130-stream-reactive-types.md §4.6 (the rust row), §9 Parts A and
//! B, §10.2 / §10.4 / §10.5.
//!
//! This tier ERASES the async color: `next` blocks on a race between the item
//! queue and the subscription's CANCEL signal, and `close` trips that signal.
//! The whole point of the race is that the bracket inverse stays reachable off
//! the teardown thread, so a `next` parked on a provider that never emits can
//! neither deadlock teardown nor leak.

use revl_stream_scn::{
    chain, consumer, fanin, handler, iterate, parked, revl_stream_live_subscriptions,
    revl_stream_marks, revl_stream_pending, revl_stream_providers, revl_stream_reset, Sink,
    Stream, StreamNext, STREAM_BUFFER_CAPACITY,
};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

fn reset() {
    revl_stream_reset();
}

fn count_mark(marks: &[String], want: &str) -> usize {
    marks.iter().filter(|m| m.as_str() == want).count()
}

fn mark_index(marks: &[String], want: &str) -> Option<usize> {
    marks.iter().position(|m| m == want)
}

/// Spin until `cond` holds or the budget runs out. Used only to observe another
/// thread reaching its park; every assertion below is on a state that is stable
/// once reached.
fn wait_for(what: &str, cond: impl Fn() -> bool) {
    let deadline = Instant::now() + Duration::from_secs(3);
    while Instant::now() < deadline {
        if cond() {
            return;
        }
        std::thread::sleep(Duration::from_millis(1));
    }
    panic!("timed out waiting for {}", what);
}

/// Load an ASYNC component on its own thread and report the outcome.
///
/// This tier erases the async color, so a `next` in an activation body BLOCKS
/// the loading thread until an item or a terminal arrives (design §4.6, the
/// rust row) — cordis-rs drives the plugin future on the caller. Loading from a
/// worker is therefore not test scaffolding but the shape the tier promises:
/// the park occupies one thread, and the provider terminal (or the owner's
/// close) arrives on ANOTHER — which is precisely why the bracket inverse stays
/// reachable.
fn drive(
    what: &'static str,
    component: fn() -> cordis::PluginHandle,
) -> std::sync::mpsc::Receiver<String> {
    let (tx, rx) = std::sync::mpsc::channel();
    std::thread::spawn(move || {
        let root = cordis::Context::new();
        let p = root.plugin(component(), ());
        let outcome = match p.try_wait() {
            Ok(_) => format!("{} activated", what),
            Err(e) => format!("{:?}", e),
        };
        let _ = tx.send(outcome);
    });
    rx
}

/// The same, but the worker also UNLOADS the component once it activates, so
/// the teardown loop runs on the thread that owned the activation. Reports
/// "disposed" once the inverses have run.
fn drive_and_dispose(
    what: &'static str,
    component: fn() -> cordis::PluginHandle,
) -> std::sync::mpsc::Receiver<String> {
    let (tx, rx) = std::sync::mpsc::channel();
    std::thread::spawn(move || {
        let root = cordis::Context::new();
        let p = root.plugin(component(), ());
        let outcome = match p.try_wait() {
            Err(e) => format!("{} failed to activate: {:?}", what, e),
            Ok(_) => match p.dispose() {
                Err(e) => format!("{} dispose failed: {:?}", what, e),
                Ok(_) => String::from("disposed"),
            },
        };
        let _ = tx.send(outcome);
    });
    rx
}

// -------------------------------------------------------------------------
// §10.2 — THE CORE GUARANTEE: unloading the owner CLOSES the stream, LIFO.
// -------------------------------------------------------------------------

#[test]
fn unload_closes_the_stream_lifo() {
    reset();
    let root = cordis::Context::new();
    let c = root.plugin(consumer(), ());
    c.try_wait().expect("Consumer did not reach ACTIVE");

    assert_eq!(
        revl_stream_live_subscriptions(),
        1,
        "the subscription is live after activation"
    );

    c.dispose().expect("Consumer dispose failed");

    let marks = revl_stream_marks();
    let sub_close = mark_index(&marks, "stream.close").expect("subscription never closed");
    let src_close =
        mark_index(&marks, "stream.source close").expect("provider never closed");
    // LIFO: the subscription (acquired last) closes first, then the source it
    // listens to. The pool acquired before either is on the same stack.
    assert!(
        sub_close < src_close,
        "teardown was not LIFO: {:?}",
        marks
    );
    assert_eq!(
        revl_stream_pending(),
        0,
        "no listener outlived the owner: {:?}",
        marks
    );
}

// -------------------------------------------------------------------------
// §9 Part A — a parked `next` is ALWAYS terminated by the owner's own close.
// The call driven here is exactly what the emitted bracket inverse runs
// (`ctx.effect("…", move || { sub_undo.close(); Ok(()) })`, pinned in
// backends/rust/test_emit_rust.py), from a DIFFERENT thread — which is where
// the teardown loop runs it.
// -------------------------------------------------------------------------

#[test]
fn parked_next_is_terminated_by_the_owners_close() {
    reset();
    let src = Stream::source();
    let sub = Stream::subscribe(&src, "error", 0);

    let parked_sub = sub.clone();
    let (tx, rx) = std::sync::mpsc::channel();
    std::thread::spawn(move || {
        let _ = tx.send(parked_sub.next());
    });

    // The consumer is parked: the provider never emits and never terminates.
    assert!(
        rx.recv_timeout(Duration::from_millis(50)).is_err(),
        "next resolved with no item and no terminal"
    );

    // Teardown: the bracket inverse. It must return IMMEDIATELY — it never
    // waits for the parked next to drain — and it must resolve that park.
    let started = Instant::now();
    assert!(sub.close(), "the bracket inverse must run once");
    assert!(
        started.elapsed() < Duration::from_secs(1),
        "close waited on the parked next — delivery-behind, not cancellation-first"
    );

    match rx.recv_timeout(Duration::from_secs(3)) {
        Ok(Ok(StreamNext::Closed)) => {}
        other => panic!(
            "the parked next was not resolved as Closed by the owner's close: {:?}",
            other
        ),
    }

    assert!(!sub.close(), "close must be idempotent");
    src.close();
    assert_eq!(revl_stream_pending(), 0, "residue after teardown");
}

/// A `close` that races a buffered item still wins: cancellation-first means the
/// cancel signal is checked BEFORE the buffer, so a withdrawn owner never
/// observes one more item after its teardown began.
#[test]
fn close_wins_over_a_buffered_item() {
    reset();
    let src = Stream::source();
    let sub = Stream::subscribe(&src, "error", 0);
    src.emit(String::from("buffered"));
    sub.close();
    assert_eq!(sub.next(), Ok(StreamNext::Closed));
    src.close();
    assert_eq!(revl_stream_pending(), 0);
}

// -------------------------------------------------------------------------
// §9 Part B — provider death is a terminal, never silence, and it reaches an
// outstanding `next` end-to-end through a real activation.
// -------------------------------------------------------------------------

#[test]
fn provider_fault_terminates_a_parked_next_and_closes_the_bracket() {
    reset();
    let rx = drive("Parked", parked);

    // The activation body parks in the item/terminal/cancel race — and it parks
    // its whole LOADING THREAD, which is the erasure this tier promises (A1
    // family 2, async-extern.md §2). Nothing has completed.
    wait_for("the activation to park in next", || {
        revl_stream_live_subscriptions() == 1
    });
    assert!(
        rx.recv_timeout(Duration::from_millis(50)).is_err(),
        "the activation completed without an item or a terminal"
    );

    // The provider aborts. Its terminal must reach the parked `next`, from a
    // DIFFERENT thread than the one the park occupies.
    let providers = revl_stream_providers();
    assert_eq!(providers.len(), 1, "one provider");
    providers[0].fault(String::from("provider gone"));

    let outcome = rx
        .recv_timeout(Duration::from_secs(5))
        .expect("the parked next was never terminated by the provider's fault");
    assert!(
        outcome.contains("provider gone"),
        "a Faulted terminal must fail the activation with its reason: {}",
        outcome
    );

    // The failed activation reverted its prefix LIFO, so the subscription
    // bracket closed — a fault never leaves a subscription active.
    let marks = revl_stream_marks();
    assert!(
        mark_index(&marks, "stream.close").is_some(),
        "the failed activation did not close the subscription: {:?}",
        marks
    );
    assert_eq!(
        revl_stream_pending(),
        0,
        "residue after the fault: {:?}",
        marks
    );
}

/// The orderly twin: the provider emits, the parked activation carries on, and
/// the ordinary unload path closes the stream.
#[test]
fn parked_next_resumes_on_an_item() {
    reset();
    let rx = drive_and_dispose("Parked", parked);
    wait_for("the activation to park in next", || {
        revl_stream_live_subscriptions() == 1
    });
    revl_stream_providers()[0].emit(String::from("order-1"));

    let outcome = rx
        .recv_timeout(Duration::from_secs(5))
        .expect("an emitted item never unparked the activation");
    assert_eq!(outcome, "disposed", "{}", outcome);
    assert_eq!(revl_stream_pending(), 0, "residue after unload");
}

// -------------------------------------------------------------------------
// `merge` — multi-source teardown, and the two fan-in terminal rules.
// -------------------------------------------------------------------------

#[test]
fn merge_multi_source_teardown_is_one_lifo_stack() {
    reset();
    let rx = drive_and_dispose("Fanin", fanin);
    wait_for("the fan-in consumer to park", || {
        revl_stream_live_subscriptions() == 1
    });

    // An item from EITHER source reaches the one consumer.
    let providers = revl_stream_providers();
    assert_eq!(
        providers.len(),
        3,
        "two sources plus the derived merge the subscription owns"
    );
    providers[1].emit(String::from("from-b"));

    let outcome = rx
        .recv_timeout(Duration::from_secs(5))
        .expect("an item from the second source never reached the merged consumer");
    assert_eq!(outcome, "disposed", "{}", outcome);

    let marks = revl_stream_marks();
    let sub_close = mark_index(&marks, "stream.close").expect("subscription never closed");
    let merge_close =
        mark_index(&marks, "stream.merge close").expect("the fan-in never closed");
    // LIFO: the subscription, then the merge it OWNS, then the two sources —
    // neither of which is left holding the merged stream.
    assert!(
        sub_close < merge_close,
        "the merge closed before its subscriber: {:?}",
        marks
    );
    let source_closes = marks.iter().filter(|m| *m == "stream.source close").count();
    assert_eq!(source_closes, 2, "both sources closed: {:?}", marks);
    for (i, m) in marks.iter().enumerate() {
        if m == "stream.source close" {
            assert!(
                i > merge_close,
                "a source closed before the merge detached from it: {:?}",
                marks
            );
        }
    }
    assert_eq!(revl_stream_pending(), 0, "fan-in residue: {:?}", marks);
}

/// One source closing does NOT strand the consumer on the other, and the LAST
/// source closing does deliver the merged `Closed` — so a parked next on a
/// fan-in is always terminated.
#[test]
fn merge_closed_is_delivered_only_when_every_source_is_done() {
    reset();
    let a = Stream::source();
    let b = Stream::source();
    let m = Stream::merge(&a, &b);
    let sub = Stream::subscribe(&m, "error", 0);

    let parked_sub = sub.clone();
    let (tx, rx) = std::sync::mpsc::channel();
    std::thread::spawn(move || {
        let _ = tx.send(parked_sub.next());
    });

    a.close(); // one source gone; `b` can still feed the consumer
    assert!(
        rx.recv_timeout(Duration::from_millis(50)).is_err(),
        "one source's close ended the fan-in early"
    );

    b.close(); // the last source: now the merged stream is done
    match rx.recv_timeout(Duration::from_secs(3)) {
        Ok(Ok(StreamNext::Closed)) => {}
        other => panic!("the last source's close did not terminate the park: {:?}", other),
    }

    // The subscription OWNS the fan-in: one close tears the merge down with it.
    sub.close();
    assert_eq!(revl_stream_pending(), 0);
}

/// A fan-in source's FAULT propagates at once: no silent loss, and no waiting on
/// the sibling source that is still live.
#[test]
fn merge_a_fault_propagates_immediately() {
    reset();
    let a = Stream::source();
    let b = Stream::source();
    let m = Stream::merge(&a, &b);
    let sub = Stream::subscribe(&m, "error", 0);

    let parked_sub = sub.clone();
    let (tx, rx) = std::sync::mpsc::channel();
    std::thread::spawn(move || {
        let _ = tx.send(parked_sub.next());
    });
    a.fault(String::from("kafka gone"));

    match rx.recv_timeout(Duration::from_secs(3)) {
        Ok(Err(reason)) => assert!(
            reason.contains("kafka gone"),
            "the fan-in fault lost its reason: {}",
            reason
        ),
        other => panic!("a source's fault never reached the merged consumer: {:?}", other),
    }

    sub.close();
    a.close();
    b.close();
    assert_eq!(revl_stream_pending(), 0);
}

/// Merging composes: a merged stream is itself a terminal-delivering provider,
/// so it can feed another merge — and ONE close on the subscription unwinds the
/// whole derived chain, leaving only the plain sources to their own brackets.
#[test]
fn merge_nests() {
    reset();
    let a = Stream::source();
    let b = Stream::source();
    let c = Stream::source();
    let inner = Stream::merge(&a, &b);
    let outer = Stream::merge(&inner, &c);
    let sub = Stream::subscribe(&outer, "error", 0);

    a.emit(String::from("deep"));
    assert_eq!(sub.next(), Ok(StreamNext::Item(String::from("deep"))));

    sub.close();
    a.close();
    b.close();
    c.close();
    assert_eq!(revl_stream_pending(), 0, "a nested fan-in left residue");
}

// -------------------------------------------------------------------------
// Backpressure: the default `error` policy faults on overflow — no silent loss.
// -------------------------------------------------------------------------
#[test]
fn backpressure_error_faults_on_overflow() {
    reset();
    let src = Stream::source();
    let sub = Stream::subscribe(&src, "error", 0);
    for _ in 0..(STREAM_BUFFER_CAPACITY + 1) {
        src.emit(String::from("x"));
    }
    // The buffered prefix is delivered first, then the overflow terminal.
    for i in 0..STREAM_BUFFER_CAPACITY {
        assert!(sub.next().is_ok(), "buffered item {} was lost", i);
    }
    match sub.next() {
        Err(reason) => assert!(
            reason.contains("overflow"),
            "overflow under the `error` policy = {}",
            reason
        ),
        other => panic!("a full bounded buffer must fault, got {:?}", other),
    }
    sub.close();
    src.close();
    assert_eq!(revl_stream_pending(), 0);
}

// -------------------------------------------------------------------------
// Backpressure: the three NON-DEFAULT policies (item 130 Slice 2, §4.4).
//
// Each case below mirrors the py reference's own case in
// backends/python/tests/test_stream_runtime.py statement for statement — same
// capacity, same emit sequence, same drained values, same trace marks. That is
// deliberate: a policy that COMPILES on this tier and behaves differently from
// the reference is strictly worse than one that is refused by name, so the
// reference's case IS this tier's specification.
// -------------------------------------------------------------------------

fn marks_with_prefix(prefix: &str) -> Vec<String> {
    revl_stream_marks()
        .into_iter()
        .filter(|m| m.starts_with(prefix))
        .collect()
}

fn next_item(sub: &revl_stream_scn::Subscription, want: &str) {
    match sub.next() {
        Ok(StreamNext::Item(item)) => assert_eq!(item, want),
        other => panic!("next = {:?}, want the item {:?}", other, want),
    }
}

/// `drop_newest` discards the INCOMING item and records the loss. A drop policy
/// never blocks the provider and never pauses the subscription.
#[test]
fn drop_newest_discards_the_incoming_item_and_records_it() {
    reset();
    let src = Stream::source();
    let sub = Stream::subscribe(&src, "drop_newest", 2);
    for item in ["i0", "i1", "i2", "i3"] {
        assert!(
            src.emit(String::from(item)),
            "a drop policy never blocks the provider ({})",
            item
        );
    }
    next_item(&sub, "i0");
    next_item(&sub, "i1");
    // the buffered prefix survives; the overflow is DISCARDED and recorded, so
    // the loss is explicit rather than silent.
    assert_eq!(
        marks_with_prefix("stream.drop_newest"),
        vec![
            String::from("stream.drop_newest i2"),
            String::from("stream.drop_newest i3")
        ]
    );
    assert_eq!(sub.state(), "active", "a drop policy never pauses");
    sub.close();
    src.close();
    assert_eq!(revl_stream_pending(), 0);
}

/// `drop_oldest` evicts the buffer HEAD and keeps the newest item (latest-wins
/// gauges), recording the eviction.
#[test]
fn drop_oldest_evicts_the_buffer_head_and_records_it() {
    reset();
    let src = Stream::source();
    let sub = Stream::subscribe(&src, "drop_oldest", 2);
    for item in ["i0", "i1", "i2"] {
        assert!(src.emit(String::from(item)));
    }
    // latest-wins: the head was evicted, the newest item is buffered
    next_item(&sub, "i1");
    next_item(&sub, "i2");
    assert_eq!(
        marks_with_prefix("stream.drop_oldest"),
        vec![String::from("stream.drop_oldest i0")]
    );
    sub.close();
    src.close();
    assert_eq!(revl_stream_pending(), 0);
}

/// `block` REFUSES the delivery and puts the subscription in the reserved
/// `Paused` state. No implicit retry — `emit` returns false, so the provider
/// knows it is suspended, and the refusal is TRACED. Draining resumes it
/// eagerly, which is what the reference does with no `drain` window declared; a
/// declared window is refused by this tier's emitter rather than resumed early.
#[test]
fn block_pauses_the_provider_until_the_consumer_drains() {
    reset();
    let src = Stream::source();
    let sub = Stream::subscribe(&src, "block", 2);
    assert!(src.emit(String::from("i0")));
    assert!(src.emit(String::from("i1")));
    assert_eq!(sub.state(), "active");
    assert!(
        !src.emit(String::from("i2")),
        "the provider must be TOLD it is blocked — a `true` here is a silent loss"
    );
    assert_eq!(sub.state(), "paused", "the reserved `Paused` state index");
    let marks = revl_stream_marks();
    assert!(mark_index(&marks, "stream.paused").is_some(), "{:?}", marks);
    // the refused delivery is traced as such, exactly as the py reference and
    // the ts tier trace it — a refusal is never silent.
    assert!(
        mark_index(&marks, "stream.emit i2 refused").is_some(),
        "{:?}",
        marks
    );

    next_item(&sub, "i0"); // drains -> resumes eagerly
    assert_eq!(sub.state(), "active", "draining did not resume the provider");
    assert!(mark_index(&revl_stream_marks(), "stream.resume").is_some());
    assert!(
        src.emit(String::from("i2")),
        "the provider may emit again once the subscription is Active"
    );
    next_item(&sub, "i1");
    next_item(&sub, "i2"); // no silent loss: nothing was dropped
    sub.close();
    src.close();
    assert_eq!(revl_stream_pending(), 0);
}

/// A `block`-paused subscription is still torn down by its own bracket inverse:
/// the pause is a provider-side refusal, never a hold on the consumer, so the
/// core guarantee (§9 Part A) is untouched by the policy.
#[test]
fn block_a_paused_subscription_still_closes_cleanly() {
    reset();
    let src = Stream::source();
    let sub = Stream::subscribe(&src, "block", 1);
    src.emit(String::from("i0"));
    src.emit(String::from("i1")); // refused: paused
    assert_eq!(sub.state(), "paused");
    sub.close();
    assert_eq!(sub.state(), "closed");
    match sub.next() {
        Ok(StreamNext::Closed) => {}
        other => panic!("next after close = {:?}, want the Closed terminal", other),
    }
    src.close();
    assert_eq!(revl_stream_pending(), 0);
}

/// A lossy/blocking POLICY and a `take(n)` link on the SAME subscription — the
/// interaction between the two Slice 2 landings, which neither one tests alone.
///
/// Both mechanisms ride the SAME boolean: the acceptance `deliver` answers.
/// `take(n)` reserves its slot under the lock and REFUNDS it when the forward is
/// refused, and a `block` pause is exactly such a refusal. So the pause must not
/// spend the budget: a consumer that asked for two items has to receive two. If
/// the two used different signalling, `take(2)` would exhaust after ONE
/// delivered item, push its `Closed` terminal early, and the second item would
/// be gone with no overflow, no drop mark and no fault — the silent loss §4.4
/// rules out.
///
/// The sequence is the py reference's, asserted there by
/// `test_a_block_pause_does_not_spend_the_take_budget`.
#[test]
fn a_block_pause_does_not_spend_the_take_budget() {
    reset();
    let src = Stream::source();
    let chain = Stream::take(&src, 2);
    let sub = Stream::subscribe(&chain, "block", 1);

    assert!(src.emit(String::from("i0")), "the first item fits the buffer");
    // the buffer is full; `block` refuses and pauses, and the refusal travels UP
    // through the take link, which must hand its slot back.
    assert!(
        !src.emit(String::from("i1")),
        "the consumer's pause did not reach the provider through the chain"
    );
    assert_eq!(sub.state(), "paused");
    let marks = revl_stream_marks();
    assert!(
        mark_index(&marks, "stream.emit i1 refused").is_some(),
        "the refusal was not traced: {:?}",
        marks
    );
    assert!(
        mark_index(&marks, "stream.take exhausted").is_none(),
        "the refused item SPENT the take budget — take(2) exhausted after one \
         delivered item: {:?}",
        marks
    );

    next_item(&sub, "i0"); // drains -> resumes eagerly
    assert_eq!(sub.state(), "active");
    // the budget survived the pause, so the second item is still admissible
    assert!(
        src.emit(String::from("i1")),
        "the take budget was not refunded: the second item was refused"
    );
    next_item(&sub, "i1");
    match sub.next() {
        Ok(StreamNext::Closed) => {}
        other => panic!("next = {:?}, want take(2)'s Closed terminal", other),
    }
    assert_eq!(
        count_mark(&revl_stream_marks(), "stream.take exhausted"),
        1,
        "take's terminal fired more than once"
    );
    sub.close();
    src.close();
    assert_eq!(revl_stream_pending(), 0);
}

/// Subscribing to an already-terminal provider terminates at once, so the first
/// `next` cannot park on a provider that is already gone.
#[test]
fn subscribe_after_provider_close_terminates_immediately() {
    reset();
    let src = Stream::source();
    src.close();
    let sub = Stream::subscribe(&src, "error", 0);
    assert_eq!(sub.next(), Ok(StreamNext::Closed));
    sub.close();
    assert_eq!(revl_stream_pending(), 0);
}

// -------------------------------------------------------------------------
// §4.5 — the last-n replay backlog (provider-declared). The durable
// `replay(from: …)` cursor stays refused by name on this tier — its recovery
// surface is the py reference tier's WAL — and what lowers here is the
// in-memory backlog: `Stream::source_replay(n)` holds the newest n emitted
// items whether or not anyone is listening, and `Stream::subscribe_replay`
// delivers the newest k of them through the provider's own forward path
// before any live item, each traced `stream.replay <item>`. Every case
// mirrors the py reference's own case in
// backends/python/tests/test_stream_runtime.py and the java tier's
// RunStream130.java statement for statement: a backlog that COMPILES here
// and behaves differently from the reference is strictly worse than one
// refused by name, so the reference's case IS this tier's specification.
// -------------------------------------------------------------------------

/// A late subscriber receives the held backlog, oldest first, and live items
/// follow it. The declaration holds the newest n items whether or not anyone
/// is listening — a consumer that subscribes LATER is the case replay exists
/// for.
#[test]
fn a_late_subscriber_receives_the_held_backlog_then_live_items() {
    reset();
    let src = Stream::source_replay(3);
    for item in ["a", "b", "c", "d"] {
        // nobody is listening yet; the bounded backlog trims "a"
        assert!(src.emit(String::from(item)), "emit {} was refused", item);
    }
    let sub = Stream::subscribe_replay(&src, 3, "error", 0);
    next_item(&sub, "b");
    next_item(&sub, "c");
    next_item(&sub, "d");
    assert!(src.emit(String::from("e")), "the live emit was refused");
    next_item(&sub, "e");
    assert_eq!(
        marks_with_prefix("stream.replay "),
        vec![
            String::from("stream.replay b"),
            String::from("stream.replay c"),
            String::from("stream.replay d"),
        ],
        "each replayed item is traced exactly once, in order"
    );
    sub.close();
    src.close();
    assert_eq!(revl_stream_pending(), 0);
}

/// The non-vacuity control: the same timing with no declaration sees nothing
/// of what was emitted before `subscribe`, which is §4.5's default.
#[test]
fn without_a_declaration_there_is_no_backlog() {
    reset();
    let src = Stream::source();
    for item in ["a", "b", "c", "d"] {
        src.emit(String::from(item));
    }
    let sub = Stream::subscribe(&src, "error", 0);
    assert!(src.emit(String::from("e")), "the live emit was refused");
    next_item(&sub, "e");
    assert!(
        marks_with_prefix("stream.replay ").is_empty(),
        "an undeclared provider replayed"
    );
    sub.close();
    src.close();
    assert_eq!(revl_stream_pending(), 0);
}

/// A request smaller than the held backlog takes the NEWEST items; the
/// bounded backlog itself already trimmed the oldest.
#[test]
fn a_smaller_request_takes_the_newest_items() {
    reset();
    let src = Stream::source_replay(4);
    for item in ["1", "2", "3", "4", "5"] {
        src.emit(String::from(item)); // the bounded backlog trims "1"
    }
    let sub = Stream::subscribe_replay(&src, 2, "error", 0);
    next_item(&sub, "4");
    next_item(&sub, "5");
    sub.close();
    src.close();
    assert_eq!(revl_stream_pending(), 0);
}

/// A replayed item is delivered through the provider's own forward path, so
/// a backlog larger than the declared buffer is ordinary `error`-policy
/// overflow — not a special case.
#[test]
fn a_backlog_takes_the_buffer_and_the_policy() {
    reset();
    let src = Stream::source_replay(6);
    for item in ["0", "1", "2", "3", "4", "5"] {
        src.emit(String::from(item));
    }
    let sub = Stream::subscribe_replay(&src, 6, "error", 2);
    next_item(&sub, "0");
    next_item(&sub, "1");
    match sub.next() {
        Err(reason) => assert!(
            reason.contains("overflow"),
            "a full buffer under `error` = {}",
            reason
        ),
        other => panic!("a backlog past the buffer must fault, got {:?}", other),
    }
    sub.close();
    src.close();
    assert_eq!(revl_stream_pending(), 0);
}

/// The backlog lives on the provider at the chain's root, and a replayed item
/// rides the combinator chain exactly as a live one does.
#[test]
fn the_backlog_rides_the_combinator_chain() {
    reset();
    let src = Stream::source_replay(4);
    for item in ["1", "2", "3", "4"] {
        src.emit(String::from(item));
    }
    let chain = Stream::filter(&src, |x| x == "2" || x == "4");
    let sub = Stream::subscribe_replay(&chain, 4, "error", 0);
    next_item(&sub, "2");
    next_item(&sub, "4");
    sub.close();
    src.close();
    assert_eq!(revl_stream_pending(), 0);
}

/// A declaration nobody requests replays nothing: the plain `subscribe` sees
/// only live items, exactly as the py reference's does.
#[test]
fn a_declaration_alone_replays_nothing() {
    reset();
    let src = Stream::source_replay(4);
    src.emit(String::from("old"));
    let sub = Stream::subscribe(&src, "error", 0);
    assert!(src.emit(String::from("new")), "the live emit was refused");
    next_item(&sub, "new");
    assert!(
        marks_with_prefix("stream.replay ").is_empty(),
        "a declaration nobody asked for replayed"
    );
    sub.close();
    src.close();
    assert_eq!(revl_stream_pending(), 0);
}

// -------------------------------------------------------------------------
// §4.7/§6 — the iteration loop. `every x in sub { … }` and its typed-event
// sibling `on <Event> as e in sub { … }` lower to ONE loop, so they are driven
// here through the emitted components, and both surfaces are used.
//
// What the tier must show by RUNNING, not by shape:
//
//   * a `Closed` terminal ends the loop WITHOUT becoming an item — the body
//     never sees it, on either form — and it is not validated against the
//     event's schema, because the terminal test sits BEFORE the gate;
//   * a `Faulted` terminal is NOT caught: it fails the activation and the
//     prefix reverts LIFO with the subscription bracket on it. A schema
//     violation takes the same path, which is §6's "a failed handler leaves no
//     active subscription" without a line of teardown written for it;
//   * a conforming item reaches the typed body, and an in-window redelivery of
//     its identity key is COLLAPSED — traced, not silent.
//
// The tier erases the async color, so there is no `yield` and no second
// suspension point: the iteration boundary IS the return of the blocking
// `next`, and the gate between it and the body is pure (a JSON type check plus
// a bounded LRU probe), so no divert can interleave after the item was accepted
// and before the body ran. The emitted bytes pin that ordering —
// `test_typed_event_gate_sits_between_the_await_and_the_body` in
// backends/rust/test_emit_rust.py.
// -------------------------------------------------------------------------

/// The observable the iteration and handler bodies write into
/// (`emit sink.write(…)`): a hand-written impl of the emitted `Sink` service.
struct CollectSink {
    got: Arc<Mutex<Vec<String>>>,
}

impl Sink for CollectSink {
    fn write(&self, v: String) {
        self.got.lock().unwrap().push(v);
    }
}

fn snapshot(got: &Arc<Mutex<Vec<String>>>) -> Vec<String> {
    got.lock().unwrap().clone()
}

/// `drive`/`drive_and_dispose` with the `sink` service the iteration components
/// require provided, so their activation actually runs. `dispose` mirrors the
/// existing helpers: the teardown loop runs on the thread that owns the
/// activation, which is the only thread that may run it while the loop's park
/// holds the fiber's transition.
fn drive_stream_consumer(
    what: &'static str,
    component: fn() -> cordis::PluginHandle,
    sink: Arc<Mutex<Vec<String>>>,
    dispose: bool,
) -> std::sync::mpsc::Receiver<String> {
    let (tx, rx) = std::sync::mpsc::channel();
    std::thread::spawn(move || {
        let root = cordis::Context::new();
        let service: Box<dyn Sink> = Box::new(CollectSink { got: sink });
        root.provide("sink", service)
            .expect("the sink service is provided");
        let p = root.plugin(component(), ());
        let outcome = match p.try_wait() {
            Err(e) => format!("{} failed to activate: {:?}", what, e),
            Ok(_) if !dispose => format!("{} activated", what),
            Ok(_) => match p.dispose() {
                Err(e) => format!("{} dispose failed: {:?}", what, e),
                Ok(_) => String::from("disposed"),
            },
        };
        let _ = tx.send(outcome);
    });
    rx
}

#[test]
fn iteration_delivers_each_item_and_ends_on_the_closed_terminal() {
    reset();
    let got = Arc::new(Mutex::new(Vec::<String>::new()));
    let rx = drive_stream_consumer("Iterate", iterate, got.clone(), true);

    wait_for("the iteration to subscribe", || {
        revl_stream_live_subscriptions() == 1
    });
    let providers = revl_stream_providers();
    assert_eq!(providers.len(), 1, "the iteration's own source");

    // Two items, then an orderly close. Each item runs the body once; the
    // `Closed` terminal ends the loop and is never delivered as an item.
    providers[0].emit(String::from("a"));
    providers[0].emit(String::from("b"));
    providers[0].close();

    let outcome = rx
        .recv_timeout(Duration::from_secs(5))
        .expect("the Closed terminal never ended the iteration loop");
    assert_eq!(outcome, "disposed", "{}", outcome);
    assert_eq!(
        snapshot(&got),
        vec!["a", "b"],
        "each item runs the body once and the terminal never does"
    );

    // The orderly unload ran on the owning thread: the bracket inverses revert
    // LIFO, so the subscription is closed and nothing is left behind.
    let marks = revl_stream_marks();
    assert!(
        mark_index(&marks, "stream.close").is_some(),
        "unloading the iteration did not close the subscription: {:?}",
        marks
    );
    assert_eq!(revl_stream_pending(), 0, "residue: {:?}", marks);
}

#[test]
fn iteration_parked_next_is_ended_by_the_terminal_without_running_the_body() {
    reset();
    let got = Arc::new(Mutex::new(Vec::<String>::new()));
    let rx = drive_stream_consumer("Iterate", iterate, got.clone(), true);

    wait_for("the iteration to park in next", || {
        revl_stream_live_subscriptions() == 1
    });
    // The provider has emitted nothing and terminated nothing: the loop is
    // parked in the item/terminal race, holding its loading thread (A1 family
    // 2 — this tier parks a THREAD).
    assert!(
        rx.recv_timeout(Duration::from_millis(50)).is_err(),
        "the loop left the park with no item and no terminal"
    );

    revl_stream_providers()[0].close();

    let outcome = rx
        .recv_timeout(Duration::from_secs(5))
        .expect("the source close never unparked the iteration");
    assert_eq!(outcome, "disposed", "{}", outcome);
    assert!(
        snapshot(&got).is_empty(),
        "the body ran on a terminal: {:?}",
        snapshot(&got)
    );
    let marks = revl_stream_marks();
    assert!(
        mark_index(&marks, "stream.close").is_some(),
        "the parked iteration's subscription was not closed: {:?}",
        marks
    );
    assert_eq!(revl_stream_pending(), 0, "residue: {:?}", marks);
}

/// A `Faulted` terminal through a real activation: the loop does NOT catch it,
/// so the activation fails carrying the provider's reason and the prefix — the
/// subscription bracket on it — reverts LIFO. The gate's schema-violation return
/// is deliberately the same shape, so this is the property it rests on.
#[test]
fn iteration_fault_fails_the_activation_and_reverts_the_bracket() {
    reset();
    let got = Arc::new(Mutex::new(Vec::<String>::new()));
    let rx = drive_stream_consumer("Iterate", iterate, got.clone(), false);

    wait_for("the iteration to park in next", || {
        revl_stream_live_subscriptions() == 1
    });
    revl_stream_providers()[0].fault(String::from("provider gone"));

    let outcome = rx
        .recv_timeout(Duration::from_secs(5))
        .expect("the provider's fault never reached the parked iteration");
    assert!(
        outcome.contains("provider gone"),
        "a Faulted terminal must fail the activation with its reason: {}",
        outcome
    );
    assert!(
        snapshot(&got).is_empty(),
        "the body ran on a fault: {:?}",
        snapshot(&got)
    );

    let marks = revl_stream_marks();
    assert!(
        mark_index(&marks, "stream.close").is_some(),
        "the failed iteration did not close the subscription: {:?}",
        marks
    );
    assert_eq!(revl_stream_pending(), 0, "residue after the fault: {:?}", marks);
}

#[test]
fn typed_event_handler_dispatches_conforming_items_and_collapses_a_duplicate() {
    reset();
    let got = Arc::new(Mutex::new(Vec::<String>::new()));
    let rx = drive_stream_consumer("Handler", handler, got.clone(), true);

    wait_for("the handler to subscribe", || {
        revl_stream_live_subscriptions() == 1
    });
    let providers = revl_stream_providers();
    assert_eq!(providers.len(), 1, "the handler's own source");

    providers[0].emit(String::from(r#"{"order_id":"o1","quantity":1}"#));
    providers[0].emit(String::from(r#"{"order_id":"o2","quantity":2}"#));
    // A redelivery of `o1` INSIDE the window: collapsed, so its identity does
    // not run the body a second time.
    providers[0].emit(String::from(r#"{"order_id":"o1","quantity":9}"#));
    providers[0].close();

    let outcome = rx
        .recv_timeout(Duration::from_secs(5))
        .expect("the Closed terminal never ended the handler's loop");
    assert_eq!(outcome, "disposed", "{}", outcome);
    assert_eq!(
        snapshot(&got),
        vec!["o1", "o2"],
        "the redelivery must collapse, and the terminal must not dispatch"
    );

    let marks = revl_stream_marks();
    assert_eq!(
        count_mark(&marks, "event.OrderCreated admit"),
        2,
        "one admit per identity: {:?}",
        marks
    );
    assert_eq!(
        count_mark(&marks, "event.OrderCreated duplicate"),
        1,
        "the collapse is traced, not silent: {:?}",
        marks
    );
    assert_eq!(revl_stream_pending(), 0, "residue: {:?}", marks);
}

/// A schema violation is the SAME terminal a provider abort delivers: the gate
/// hands the error back, the loop returns it uncaught, the activation fails and
/// the prefix — the subscription bracket on it — reverts LIFO. The malformed
/// item never reaches the body, and nothing is left behind (§6, A8).
#[test]
fn typed_event_handler_schema_violation_faults_and_closes_the_subscription() {
    reset();
    let got = Arc::new(Mutex::new(Vec::<String>::new()));
    let rx = drive_stream_consumer("Handler", handler, got.clone(), false);

    wait_for("the handler to subscribe", || {
        revl_stream_live_subscriptions() == 1
    });

    // `quantity` is required by the derived schema and absent here: the item
    // fails validation BEFORE the body, so it is never dispatched.
    revl_stream_providers()[0].emit(String::from(r#"{"order_id":"o1"}"#));

    let outcome = rx
        .recv_timeout(Duration::from_secs(5))
        .expect("the schema violation never terminated the handler");
    assert!(
        outcome.contains("failed its schema"),
        "activation outcome = {}, want a schema-violation fault",
        outcome
    );
    assert!(
        snapshot(&got).is_empty(),
        "a malformed item reached the body: {:?}",
        snapshot(&got)
    );

    let marks = revl_stream_marks();
    assert!(
        mark_index(&marks, "stream.close").is_some(),
        "the failed handler did not close the subscription: {:?}",
        marks
    );
    assert_eq!(revl_stream_pending(), 0, "stream residue after the fault: {:?}", marks);
}

/// The contract the gate carries, driven directly: validation runs BEFORE the
/// dedup probe (so no malformed item ever reaches the table or the body), and
/// the table is a BOUNDED window, not a history — an identity that ages out
/// runs again, so memory stays constant in the length of the stream.
#[test]
fn event_contract_is_bounded_and_validates_before_it_dedups() {
    reset();
    let schema = concat!(
        r#"{"type":"object","properties":{"order_id":{"type":"string"},"#,
        r#""quantity":{"type":"integer"}},"required":["order_id","quantity"]}"#
    );
    let o1 = r#"{"order_id":"o1","quantity":1}"#;
    let mut c = Stream::contract("OrderCreated", schema, "order_id", 2);

    assert_eq!(c.admit(o1, "probe"), Ok(true), "first delivery runs the body");
    assert_eq!(c.admit(o1, "probe"), Ok(false), "a redelivery collapses");

    // Two further identities push `o1` out of a two-entry window: its next
    // delivery is admitted again rather than remembered forever.
    assert_eq!(
        c.admit(r#"{"order_id":"o2","quantity":2}"#, "probe"),
        Ok(true)
    );
    assert_eq!(
        c.admit(r#"{"order_id":"o3","quantity":3}"#, "probe"),
        Ok(true)
    );
    assert_eq!(c.admit(o1, "probe"), Ok(true), "the window is bounded");

    // Validation is FIRST: a malformed item carrying an admitted key faults
    // instead of collapsing, so the table is only ever fed sound items.
    let mut c = Stream::contract("OrderCreated", schema, "order_id", 2);
    assert_eq!(c.admit(o1, "probe"), Ok(true));
    match c.admit(r#"{"order_id":"o1"}"#, "probe") {
        Err(reason) => assert!(
            reason.contains("failed its schema"),
            "the reason must name the schema: {}",
            reason
        ),
        other => panic!("a malformed item did not fault: {:?}", other),
    }
}

// ---------------------------------------------------------------------------
// Slice 2 — the derived-stream combinator chain, executed (§1).
//
// The compile-time half proves the chain EMITS; only running it proves the three
// answers agree with the py reference, which is the whole point of lowering it
// here rather than leaving it refused:
//
//   * `filter(p)` drops an item without it ever reaching the body, and a
//     rejection is NOT backpressure (the provider's emit still succeeds);
//   * `map(f)` reaches the body TRANSFORMED;
//   * `take(n)` ends the derived stream with a `Closed` TERMINAL after n
//     accepted items — the loop ends on it, the terminal never enters the body,
//     and a later emit is not delivered;
//   * the whole chain unwinds off the ONE bracket the `subscribe` registered.
// ---------------------------------------------------------------------------

#[test]
fn combinator_chain_filters_maps_and_ends_on_take() {
    reset();
    let got = Arc::new(Mutex::new(Vec::<String>::new()));
    let rx = drive_stream_consumer("Chain", chain, got.clone(), true);

    wait_for("the chain to subscribe", || {
        revl_stream_live_subscriptions() == 1
    });
    // one PROVIDER plus three derived links (filter, map, take) — every link is
    // a live stream owned by the subscription below it.
    wait_for("the three combinator links to open", || {
        revl_stream_providers().len() == 4
    });
    let providers = revl_stream_providers();
    assert_eq!(providers[0].kind(), "source", "the first stream is the provider");

    providers[0].emit(String::from("skip")); // filtered: never reaches the body
    providers[0].emit(String::from("one")); // -> "one!"
    providers[0].emit(String::from("skip")); // filtered again
    providers[0].emit(String::from("two")); // -> "two!", which spends take(2)
    providers[0].emit(String::from("three")); // past take(2): never delivered

    let outcome = rx
        .recv_timeout(Duration::from_secs(5))
        .expect("a spent take(n) never ended the loop");
    assert_eq!(outcome, "disposed", "{}", outcome);
    assert_eq!(
        snapshot(&got),
        vec!["one!", "two!"],
        "filtered items never reach the body, mapped ones reach it transformed, \
         and take(2) bounds it"
    );
    let marks = revl_stream_marks();
    assert!(
        mark_index(&marks, "stream.take exhausted").is_some(),
        "take(2) did not synthesise its terminal: {:?}",
        marks
    );
    assert_eq!(revl_stream_pending(), 0, "residue: {:?}", marks);
}

/// The core guarantee still holds THROUGH a chain: an orderly source close
/// reaches the parked consumer through every link, and the ONE bracket inverse
/// closes each derived link down to (but not including) the provider.
#[test]
fn combinator_chain_unwinds_off_the_one_bracket() {
    reset();
    let got = Arc::new(Mutex::new(Vec::<String>::new()));
    let rx = drive_stream_consumer("Chain", chain, got.clone(), true);

    wait_for("the chain to park in next", || {
        revl_stream_live_subscriptions() == 1
    });
    assert!(
        rx.recv_timeout(Duration::from_millis(50)).is_err(),
        "the loop left the park with no item and no terminal"
    );

    revl_stream_providers()[0].close();

    let outcome = rx
        .recv_timeout(Duration::from_secs(5))
        .expect("the terminal never reached the consumer through the chain");
    assert_eq!(outcome, "disposed", "{}", outcome);
    assert!(
        snapshot(&got).is_empty(),
        "the body ran on a terminal: {:?}",
        snapshot(&got)
    );
    let marks = revl_stream_marks();
    for want in [
        "stream.stage close take",
        "stream.stage close map",
        "stream.stage close filter",
    ] {
        assert!(
            mark_index(&marks, want).is_some(),
            "the chain did not unwind ({} missing): {:?}",
            want,
            marks
        );
    }
    assert_eq!(revl_stream_pending(), 0, "residue: {:?}", marks);
}
