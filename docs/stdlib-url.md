# The stdlib URL module (issue #4039)

`stdlib/url.rvl` cuts a URL into its parts, so a program that checks an address
against an allow-list does not cut the host out by hand.

```revl fragment
use "stdlib/url.rvl" { url_split }

fn allowed(address: Str) -> Bool {
  return match url_split(address) {
    Ok(u) => u.scheme == "https" && u.host == "ok.example" && u.userinfo == None,
    Err(why) => false,
  }
}
```

It is pure revl with no host bodies, so all six tiers (py, ts, rust, go, java,
wasm) give the same answer.

## The surface

`url_split(u: Str) -> Result[Url, Str]`

| field | type | meaning |
|---|---|---|
| `scheme` | `Str` | lower case, without the `:` |
| `userinfo` | `Opt[Str]` | everything before the last `@` of the authority; `Some("")` for `http://@h/` |
| `host` | `Str` | lower case; an IPv6 address keeps its brackets |
| `port` | `Opt[Int]` | the port as written: `None` when absent or empty (`http://h:/`), `Some(0)` for `:0`, `Some(80)` for `:80` |
| `path` | `Str` | as written, `""` when there is none |
| `query` | `Opt[Str]` | as written, without the `?` |
| `fragment` | `Opt[Str]` | as written, without the `#` |

An `Err` is a fixed text such as `url: no host`. It never holds any part of the
input, so a password in the userinfo cannot reach a log through it.

## What `Ok` promises

`host` is the host an HTTP client connects to. Clients read some URLs
differently: browsers and node follow the WHATWG URL Standard, Python's `urllib`
follows RFC 3986. Where the two name different hosts, `url_split` refuses. A
refusal is safe for an allow-list, and a guess is not.

What it accepts and changes:

- Leading spaces and control characters are dropped, and tab, CR and LF are
  dropped everywhere, as both readings do.
- Trailing spaces and control characters are dropped after a path, query or
  fragment.
- An IPv6 address is written in its short form: `[0:0:0:0:0:0:0:1]` is `[::1]`,
  and `[::ffff:127.0.0.1]` is `[::ffff:7f00:1]`.

## What it refuses

| case | example | why |
|---|---|---|
| a backslash before the query | `http://ok.example\@evil.test/` | node reads `\` as `/` and connects to `ok.example`, Python reads `evil.test`; refused, not read the WHATWG way |
| a space or control character touching or inside the host | `http://ok.example ` | node drops it, Python keeps it |
| a percent-encoded host | `http://ok%2eexample/` | node decodes it, Python does not |
| a non-ASCII host | `http://é.example/` | the clients map it to ASCII differently; write the `xn--` form |
| an unusual numeric host | `http://127.1/`, `http://0x7f.1/`, `http://127.0.0.1./` | node reads `127.0.0.1`, Python keeps the text; only `a.b.c.d` is accepted |
| no `//`, or an empty host | `http:ok.example/`, `http:///ok.example/` | node finds a host, Python finds none |
| no scheme | `//ok.example/`, `ok.example` | node refuses it |
| an IPv6 zone or a future IP literal | `http://[fe80::1%25en0]/` | node refuses it |
| a bracket in the userinfo | `http://[::1]@ok.example/` | Python refuses it |
| a non-ASCII character in the userinfo | `http://＠@ok.example/` | Python refuses the ones that normalize to a separator; percent-encode it |
| a port that is not 0 to 65535 | `http://ok.example:65536/` | both refuse it |
| `file:` | `file://localhost/etc/hosts` | names no host to connect to |

It is also stricter than both clients in three places: a control character
anywhere, an empty label (`ok..example`), and a host with a character other than
letters, digits, `-`, `.` and `_` (`a.example,b.example`).

## What the caller still decides

- **Userinfo.** `http://evil.test@ok.example/` is a valid URL for `ok.example`.
  Most callers should refuse any `userinfo`. Python's `urllib.request` does not
  strip it from the host it looks up.
- **The trailing dot.** `ok.example.` is kept, so it does not equal
  `ok.example`. That is safe for an allow-list; a deny-list must check both.
- **The port.** Compare it too when the allow-list is about an origin.
- **What the name resolves to.** The splitter does not look names up, so an
  allowed name can still point at a private address.
- **`xn--` names.** They are not checked for valid punycode. For an invalid one
  such as `http://xn--a/`, node 22 and 25 refuse the URL and node 26 reads the
  same host, so no client connects to another host.
- **Length.** Bound the input first if it can be very long. On wasm the time
  grows with the square of the length: a 64 KB userinfo takes 10 to 15 seconds,
  startup included.
- **Paths.** `..` is not resolved and nothing is percent-decoded.

`tests/fixtures/stdlib_url_table.rvl` is the table of answers every tier runs.
`tests/test_url_stdlib.py` compares its hosts with Python's `urllib` and node's
`URL`, and lists each difference.
