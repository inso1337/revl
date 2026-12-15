# The stdlib shell module: running host commands

`stdlib/shell.rvl` gives a program three ways to reach the host's commands:

- `sh(cmd)`: one shell line in, its text out. The opaque fallback.
- `classify(cmd)`: a pure verdict on a shell line, used to lower plain file
  traffic (`mv`, `rm`, `mkdir`, `cp`) onto the witnessed `stdlib/fs.rvl` ops
  (roadmap item 252). Not covered here; see the module's header comment.
- `Procs`: run a command as an argv list, with its environment, working
  directory and a time bound, and tell an exit code from a signal from the
  bound (issue #3511). This page is mostly about `Procs`.

Tiers: py and ts. The rust, go and java bodies are not written yet; a program
that uses `Procs` compiles only for py and ts.

## The capability table

Every call that starts or touches a process is one `emission[proc.*]` crossing.
A boundary policy grants or denies it by that token, and `revl audit` lists it.

| call | token | what it does |
|---|---|---|
| `sh(cmd: Str) -> Str` | `proc.sh` | runs `cmd` through the system shell, stderr folded into the text |
| `proc.run(cmd: Cmd) -> Result[Outcome, Str]` | `proc.run` | runs one command to its end or its bound |
| `proc.run_all(cmds: List[Cmd], at_most: Int) -> List[Result[Outcome, Str]]` | `proc.run` | runs every command, at most `at_most` at once; results in the order asked |
| `proc.start(cmd: Cmd) -> Result[Int, Str]` | `proc.start` | starts a command and returns its child id |
| `proc.signal(child: Int, s: Sig) -> Bool` | `proc.signal` | sends `SigTerm`, `SigKill`, `SigStop` or `SigCont` to the child's whole process group |
| `proc.wait(child: Int, timeout_ms: Int) -> Opt[Outcome]` | `proc.wait` | waits at most `timeout_ms` for a started child to end |
| `proc.read_out(child: Int, most: Int) -> Str` | `proc.wait` | takes up to `most` bytes of a started child's stdout |

The row's own `proc_open` and `proc_close` are `acquire` externs: they make and
end the child table, and take no capability token.

`sh` carried a bare `emission` before #3511, and an unscoped extern is graded
by its own name, so a policy rule had to name `sh`. It now carries
`emission[proc.sh]`. A rule that names `sh` stops matching until it is
changed to `proc.sh`: an allow rule then refuses, and a deny rule
(`may not reach sh`) denies nothing, which fails open wherever a broader allow
such as `may reach proc.*` covers `proc.sh`. Policy enforcement warns that
such a deny rule denies nothing. A `proc.*` rule now covers `sh` as well as
`Procs`. `revl audit --diff` against a baseline
taken before the change reports it as `host-scope:<Component>:sh` under "host
extern policy token CHANGED", which fails the gate until it is acknowledged
with `--accept host-scope:<Component>:sh`.

## Using `Procs`

```revl fragment
use "stdlib/shell.rvl" { Procs, Cmd, Outcome }

// the exit code; 128 + the signal; -1 at the bound; -2 refused
service Check { emission fn go(path: Str) -> Int }

component Tests requires proc: Procs provides check: Check {
  provide check {
    fn go(path: Str) {
      let r = emit proc.run({ argv: ["pytest", "-q", path], cwd: "", env: Map.empty(),
                              inherit_env: true, timeout_ms: 600000, merge_err: true })
      return match r {
        Ok(o) => match o.ended { Exited(c) => c, Signaled(s) => 128 + s, TimedOut => -1 },
        Err(_) => -2,
      }
    }
  }
}
```

The provider is the `ProcHost` row:

```revl
composition Ops {
  row @proc from "stdlib/shell.rvl" provides proc
    config { allow: [in ["pytest"], under "/usr/bin/"], cwd_under: "/srv/app" }
}
```

`Cmd` is `{ argv, cwd, env, inherit_env, timeout_ms, merge_err }`:

- `argv` is passed as a list and never joined into a shell line. A program that
  wants a shell names one (`["sh", "-c", ...]`), and `allow` must admit it.
- `env` is the child's whole environment when `inherit_env` is false; when it
  is true, `env` is laid over the environment of the process running revl.
- `cwd` is the child's working directory and must be absolute. `""` means the
  row's `cwd_under`. With both empty the command is refused: revl's own
  directory is never taken silently. With `cwd_under` set, `cwd` must be under
  it once both are resolved, symlinks included, and the resolved directory is
  the one the child gets.
- stdin is `/dev/null`.
- `timeout_ms` is required, above 0 and at most 24 hours. There is no
  unbounded run.
- `merge_err` folds stderr into `out`.

`Outcome` is `{ ended, out, err, ms }`, `ended` being `Exited(code)`,
`Signaled(number)` or `TimedOut`.

## The `allow` bound

`allow` bounds which programs may be started, before anything is forked. It is
written in the boot contract's bound grammar, the same `under` and `in` a
`boot` field takes, and each item is typed `Bound`:

| item | admits |
|---|---|
| `under "/usr/bin/"` | an absolute argv[0] inside that absolute prefix |
| `in ["pytest", "/opt/tool/bin/run"]` | exactly the bare names and absolute paths listed |

- An `under` prefix must be absolute; a relative one is refused when the row is
  parsed, and again by the host for a config that did not come through the
  parser.
- The check is lexical, as the boot contract's is: a path with a `..` segment
  never matches, and the normalised path that was checked is the one executed.
- An argv[0] with a `/` in it must be absolute.
- A bare name is admitted only by an `in` listing. It is looked up now on the
  absolute entries of the PATH of the process running revl (a relative entry
  such as `.` is skipped), never on the PATH the command gives its child, and
  the absolute path found is what runs. So neither the command's `env` nor its
  `cwd` can swap in another program.
- `allow` has no default. `[]` admits nothing, so composing the row is not
  itself a grant.

A command outside the bound is `Err` with a sentence that names the bound, for
example `argv[0] "/bin/sh" is outside the row's allow bound: it admits in
["sh"], under "/usr/bin/"`.

## Lifetime and residue

Every child leads its own session and process group and is signalled as a
group, so the children of `["sh", "-c", ...]` go with it.

- `run` kills the group when the bound runs out (`TimedOut`), and when the
  leader ends first it kills what the leader left behind before returning.
- A started child also dies at its bound.
- The row's one `acquire` owns the child table, and its undo is `proc_close`.
  Teardown, abort and E-stop therefore end every child: TERM to each live group,
  a one second grace, then KILL.
- Output is drained as it comes, so a child nobody reads never blocks on a full
  pipe. Each stream holds at most 16 MiB not yet consumed; past that the bytes
  are dropped and one closing line says how many.
- `wait` forgets a finished child once it has returned the outcome, unless
  members of its group are still alive.

**Teardown residue.** A group that still has a live member when the table
closes, whether its leader is still running or has already been reaped, is
residue (a reaped child's process group counts, decided on the issue). It is
killed, written to stderr, and named: `revl run`'s teardown adds a FAIL
`children` check and says RESIDUE LEFT, and an MCP session's unload report
gets `checks.children: false` with the groups in `detail.children`.

### Crash residue

A revl that is killed (SIGKILL, a crash, the OOM killer) runs no teardown, and
an `acquire` is not in the WAL, so its children keep running. To find them, the
table writes the groups it holds to a sidecar file in the user's state
directory:

```
$XDG_STATE_HOME/revl/proc/<pid>-<ms>-<n>.pgids     (else ~/.local/state/revl/proc/)
```

It is rewritten when a child starts and when the table lets one go, and
removed when the table closes, so a file that is left names a table that never
closed. The directory is owner only (`0700`) and each file `0600`. Each group
is recorded with its argv[0], the absolute path of the program that ran, and
the wall-clock window around its fork.

A table keeps no sidecar at all when the state directory is at or under its
`cwd_under` (a `cwd_under` of `/` included) or under the file workspace root
(the root `bind_workspace_root` pinned, else `REVL_FS_WORKSPACE`). Its
children or the program's own file capability could write there, and a record
they planted would make an operator's `--kill` signal whatever group they
named. Paths are compared after resolving symlinks: each path is walked as
the kernel walks it, each link from its real parent, and the part not made
yet is appended, so a state directory not made yet is placed
where a symlinked state home leads. The check refuses when the state home is
inside either root, as written or resolved, so a state home routed through a
link inside the root is refused too. The check runs when the
table opens and again before every sidecar write, on py and ts alike, so a
workspace root bound or set after the open removes the sidecar and stops the
writes. Reading the root for this check does not count as using the
workspace, so it never blocks a later `bind_workspace_root`. The table says
so once on stderr, and each teardown residue line for it adds that the table
kept no crash record, so `revl recover --procs` cannot help with that table
after a crash.

`revl recover --procs` reads the state directory and reports each recorded
group (`--procs DIR` reads another directory, for a report only: `--kill` acts
on nothing outside the state directory):

| state | meaning | `--kill` |
|---|---|---|
| ended | no process of the group is left | the record is dropped |
| STILL RUNNING | the leader is alive, this user's, started inside the recorded window, and runs the recorded program | TERM, one second, KILL |
| reused | a live process holds the id but started at another time: the recorded group ended and the system gave the id to something else | left alone; the record is dropped |
| leaderless | the leader has ended and members still run | left alone, with the `kill -TERM -<pgid>` to run by hand |
| another program | the leader started inside the window but now runs another program (it exec'd, or the record is wrong) | left alone, with the `kill -TERM -<pgid>` to run by hand |
| untrusted record | the pgid is not an integer above 1; the fork window is not finite, runs backwards, or is wider than 2 seconds; or the pgid is recorded more than once across all the files read | never acted on |

A table never holds two live children with one group id, so one pgid in two
records means a record was planted: many narrow windows for one group would
together admit any start time. A file that records more than 4096 groups is
refused whole, as untrusted.

The program check compares the basename of the recorded path with what
`ps -o comm=` reports (argv[0] as given on macOS, the first 15 bytes of the
executable's name on Linux).

recover never signals a group for a file whose revl is still running (its
teardown owns them), or for a file or directory this user does not own or
that is not owner only. Exit status: `0` when no group that may be revl's is
left running, `1` when one is or a record could not be read or trusted.

## Known limits

- **Double fork.** A child that leaves its process group (a double fork with
  `setsid`, the classic daemon) is beyond the group signals and is not seen as
  residue, at teardown or by recover.
- **Lexical allow.** `allow` prefixes are checked on the path as written,
  without following symlinks, so a symlink inside an `under` directory runs
  whatever it points to. Keep only trusted entries in an allowed directory.
- **The cwd window.** `cwd` is resolved and checked, then the child changes
  into it. Something else writing inside `cwd_under` (a started child, say)
  could swap a directory for a symlink in between and lead the child's cwd out.
- **A reaped leader's group at close.** The group id of a leader that has been
  reaped is probed, then killed. While a member is alive the id cannot be
  reused; once the group is empty a new group could take the id between the
  probe and the kill. `wait` forgets a finished child whose group is empty,
  which keeps that window to children nobody waited on.
- **The record follows the fork.** A revl killed between forking a child and
  rewriting the sidecar leaves that one child unrecorded.
- **Leaderless groups after a crash.** recover reports them but does not kill
  them: it holds no record of the members, so it cannot tell the recorded
  group from a new one that took the id after the recorded group emptied.
- **Start-time precision.** recover compares the leader's start time from `ps`,
  which has one second resolution, with one second of slack. A pid reused
  within the same second as the recorded fork would pass that check; the
  leader must also belong to the same user.
- **Who can write the record.** The sidecar is written only while the state
  directory is outside the table's `cwd_under` and outside the file workspace
  root, checked at open and before every write on both tiers, and it is
  owner only. A writer who can still reach the state directory
  (an admitted program that writes to a path it is given, or a file
  capability rooted elsewhere) can plant a record. With the duplicate check,
  a planted record gets a kill only if it carries the victim's start second,
  its pgid and its argv[0], one record per group; anything that does not match
  all three is reported, never signalled.
- **Program names on macOS.** `ps -o comm=` on macOS shows argv[0] as the
  process gave it. A child started through an interpreter (a script with an
  `env python3` shebang, say) reads as the interpreter, not the recorded
  program, so it is "another program" and report-only.
- **Text capture.** `out` and `err` are `Str`; bytes that are not UTF-8 are
  replaced.
