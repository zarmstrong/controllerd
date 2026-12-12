# Two-factor sign-in and audit log

Optional hardening for the console's sign-in: authenticator-app codes per
user (required for everyone with `CONTROLLERD_REQUIRE_TOTP`), Discord alerts
for sign-ins and lockouts, and an audit log of who did what.
[Console security](security.md) covers sessions, sign-in limits and the rest.

## Two-factor sign-in

A user with two-factor sign-in gives, after the right password, a code from
an authenticator app (time-based codes as in RFC 6238: HMAC-SHA1, 6 digits,
a new code every 30 seconds), or one of 10 one-time recovery codes. The
code of the current 30 seconds is accepted, and the one before and after it
too, so a clock off by up to about 30 seconds still works. Each code works
once: the server stores the last step (30-second period) it accepted for the
user and refuses that step's code and every earlier one from then on.
Recovery codes are 10 characters from an alphabet without look-alikes
(no `0`/`o`, `1`/`l`/`i`), shown as `xxxxx-xxxxx`; they are accepted with
or without the dash and in any case, in the same field as a code, and each
works once.

**From the host.** `controllerd totp enable --username NAME` makes a new
key (160 random bits), prints it in groups of 4 and as an
`otpauth://totp/controllerd:NAME?secret=...&issuer=controllerd` setup link,
then asks for the code the app shows (3 tries). The key is saved only when
a code matches; then the 10 recovery codes are printed, once. It refuses a
user that doesn't exist, and one that has two-factor sign-in already unless
`--replace` is given (the old key and its recovery codes stop working).
For scripts, `--secret KEY --code CODE` uses a key you already have
instead of a new one (a code can only be checked against a known key; a
key on the command line is visible to other local users in the process
list). Also:

- `controllerd totp disable --username NAME` turns it off.
- `controllerd totp recovery-codes --username NAME` makes 10 new recovery
  codes, printed once; the old ones stop working.
- `controllerd totp status` lists the users, whether each has two-factor
  sign-in (since when, and how many recovery codes are left) or a damaged
  entry. It never shows keys or codes.

Enabling, replacing or disabling it from the host signs out all of that
user's sessions (they were signed in some other way than sign-in now
requires). It writes `totp.json` first and ends the sessions second (the
console does the same): a sign-in in progress at that moment records its
session and then reads `totp.json` again, and if the user's two-factor
state is no longer the one it signed in with (turned on, its key replaced,
or turned off), it deletes that session again and answers `409` ("Two-factor
sign-in for this user changed while you were signing in, so you aren't
signed in. Sign in again."). Either that re-read sees the change, or the
change's sign-out runs after the session exists and ends it.

**In the console.** Settings → Two-factor sign-in → **Set up** makes a key
and keeps it in the signed session cookie only, for 10 minutes. (Signed,
not encrypted: whoever holds the cookie can read it.) Nothing is written to
`totp.json` until the setup is confirmed. The page shows the key and the
setup link as text; there's no QR code, and most authenticator apps and
password managers accept the key typed or pasted in. **Turn on** takes your
password and the code the app shows; then the key is saved, the 10 recovery
codes are shown once (from the answer, never in the page's HTML), and your
other sessions are signed out. The session you confirmed from stays signed
in: it has just given the password and a code. **Turn off** and **New
recovery codes** each take the password and a current code or a recovery
code (which is then used up); turning it off signs out your other sessions
too. With `CONTROLLERD_REQUIRE_TOTP` on, it can't be turned off in the
console (replace it from the host instead). Each of these checks counts
against the sign-in limits as a sign-in does, and checks the session again
once the request has arrived. The code's check, its use and the change
(turned off, or the new recovery codes saved) are one locked update of
`totp.json`, against the entry as it is then: a key replaced from the host
meanwhile is never turned off, or given new recovery codes, by a code of
the old one. Turning it on saves the key only if the user still has no
entry (a damaged one counts as one) at that moment.

**Signing in.** The password step is unchanged. For a user with two-factor
sign-in no session is created yet: the cookie gets a pending marker (the
user, the password's fingerprint, a random id, the time and a CSRF token of
its own, no session id) and the browser goes to `/login/code`. The marker
lasts 5 minutes, and only while the user's password is still the one given.
It is never a session: no page or action accepts it. An accepted code
creates the session as a password-only sign-in does and removes the
marker, and one marker completes one sign-in only: a copy of the cookie
can't complete a second one, after a restart either, because the marker is
recorded in `totp.json` in the same locked update that accepts its code
(see below), with an authenticator code and with a recovery code alike. A
new password step replaces the marker. The marker also names the two-factor
entry the password step found: if the key is replaced from the host before
the code is entered, the code step refuses it ("Your sign-in changed
meanwhile") without using the code. A wrong code
answers `401` on the code page, where you can try again. After a sign-in
with a recovery code, the dashboard says how many are left.

**Sign-in limits.** Each code is an attempt counted against the client and
the username exactly as a password is (see [Sign-in limits](security.md#sign-in-limits)): the same
`429` and `Retry-After`, a blocked client refused before its request body
is read, an accepted code clearing both keys, a wrong one staying counted.
The right password of a user with two-factor sign-in gives back its own
attempt but doesn't clear the keys the way a completed sign-in does, so
failed passwords and failed codes stay counted until a code is accepted: a
stolen password gets at most 5 code guesses per client and 10 per username
in 15 minutes, however often it is entered.

**`CONTROLLERD_REQUIRE_TOTP`** (default off). When on, a user without
two-factor sign-in who gives the right password is refused (`403`: "Two-factor
sign-in is required. Set it up on the host with `controllerd totp enable --username NAME`"), and no session is created. The attempt counts as a
successful one for the sign-in limits (the password was right), so an owner
who hasn't set it up yet doesn't lock themselves out finding that out. The
console never offers to set it up after a password alone in that mode: that
would let a stolen password enrol the thief's own device. Sessions that
were signed in before it was turned on aren't ended by it (`controllerd sign-out --all` does that).

**`totp.json`** in the data directory, written through the data
directory's checks (mode 0600):

```json
{"users": {"alice": {"secret": "<base32 key>", "last_step": 59012345,
                    "recovery": ["<sha256 hex>", "..."], "enabled_at": 1765400000,
                    "completed": [["<sha256 hex>", 1765400100]]}}}
```

The key itself is stored (the server needs it to check codes), so whoever
can read the data directory can make codes. Recovery codes are stored only
as the SHA-256 of the normalized code. Checking a code and recording it
(the new last step, or the recovery code removed) is one locked update of
the file, so two sign-ins with the same code at the same moment can't both
pass. The checks run on the bounded password-hashing workers, never on the
event loop. `completed` (optional) lists the console's code-page markers
that completed a sign-in, as the SHA-256 of the marker's id and the time
the marker was issued; each is kept for the marker's 5 minutes, at most 128
per user. If 128 of a user's sign-ins completed within 5 minutes, the next
code is refused (`429`) without being used.

It fails closed. Only a missing file means no user has two-factor sign-in. A
file that is there but can't be read, isn't JSON, or isn't an object with a
`users` object (`{}` included: the server always writes `users`) refuses
every sign-in whose password was right (`503`; never read as "no two-factor
sign-in"), and the `totp` commands refuse to change it: fix it, or remove
it (which turns two-factor sign-in off for everyone). Only a username with
no key under `users` has no two-factor sign-in. Anything else under a
user's key that isn't a well-formed entry (`null`, a list, a string, a
number, an object with missing or wrong fields, an `enabled_at` or a
`completed` time outside 0 to 2^33) is a damaged entry, for the sign-in, the
code step, Settings and the `totp` commands alike: it refuses that user's
sign-in (`503`) until it is fixed from the host (`controllerd totp enable --replace --username NAME`, or `disable`); other users are unaffected, and
writes keep a damaged entry as it is.

The server reads at most 1 MiB of `totp.json`. A change that would make it
larger (too many users with two-factor sign-in) is refused and nothing is
written: `controllerd totp`
prints "too many users with two-factor sign-in" and exits 1, Settings
answers `503` with the same reason, and a code step whose record wouldn't
fit is refused (`503`) without using the code.

**What it doesn't cover.** There's no QR code (the console runs no
third-party code and uses no CDN under its CSP), no passkeys or WebAuthn,
and no codes by SMS or email. It doesn't protect against someone who can
read the data directory (the keys are there) or who already holds a
signed-in session's cookie.

**Upgrading and rolling back.** The previous image ignores `totp.json` and
the cookie's pending marker: after a rollback, sign-in is password-only
again until you redeploy this version. The file is left as it is and
applies again after the redeploy.

## Sign-in alerts

With `CONTROLLERD_SIGNIN_ALERTS` on (the default when
`CONTROLLERD_DISCORD_WEBHOOK_URL` is set; nothing is sent without a
webhook), the console posts to the same Discord webhook as the update
notices, with mentions turned off:

- a sign-in: the username, the client address, a short description of the
  browser ("Firefox on Linux", or the first 60 characters of a user agent it
  doesn't recognise) and whether a code was used (authenticator or recovery);
- a lockout: a client address or username reaching its sign-in limit, once
  per key per 15 minutes (not once per refused attempt);
- a recovery code used, saying what for: to sign in (with how many are
  left), to turn two-factor sign-in off, or to make new recovery codes;
- two-factor sign-in turned on or off in the console, and turned on,
  replaced or off with `controllerd totp` (sent by the command itself,
  bounded the same way; a failure prints a warning and doesn't fail the
  command);
- Sign out everywhere.

Usernames and user agents in them are cut to a fixed length, with control
characters dropped and Discord's markdown, mention and link characters
escaped. They never hold passwords, codes, keys, cookies or the webhook URL.

Sending never holds up a request or the shutdown. One background thread
sends them from a queue of at most 50 (when it is full an alert is dropped
and counted, and the count goes out with the next message), and each send
is given up on after 15 seconds (one given up on may still arrive later).
At most one send is in flight: while a send that was given up on is still
running (a webhook that answers very slowly), no other starts; the next
alert waits for it up to 15 seconds and is otherwise counted and
summarised later. At most 20 requests go to Discord per 10 minutes,
whatever they carry (alerts, summaries, retries, the shutdown's last
summary), counted when they are sent, in the 10 minutes they are sent in
(an alert queued before a new period starts counts in the new one); alerts
over that are never sent: they are counted and summarised in one message
once those 10 minutes have passed. A summary that fails is tried again
after 30 seconds, then 60, doubling up to 10 minutes, and only while the 10
minutes still have requests left. One that got no answer within 15 seconds
may still arrive, so it isn't resent as it was: its count goes into the
next summary, which says some of it may repeat an earlier one. At
shutdown, queued alerts get at most 3 seconds, and a send still running
from before isn't waited for. A failed send logs one line with the
error's type and HTTP status only, never its message (it can carry the
webhook URL).

## Audit log

`audit.log` in the data directory holds one JSON object per line:

```json
{"t": 1765400000, "event": "signin", "user": "alice", "client": "192.0.2.10", "detail": "password and authenticator code"}
```

`user` is the signed-in user (for `signin_failed`, the username tried, cut
to 64 characters); `client` is the address the sign-in limits count (for an
action, the address its session signed in from; `"cli"` for commands run
on the host); all values are printable text cut to a fixed length, never
passwords, codes, keys, cookies or setting values. The events:

| Event | When |
|---|---|
| `signin` | a sign-in; detail: `password only`, `password and authenticator code` or `password and recovery code` |
| `signin_failed` | a wrong password, `CONTROLLERD_REQUIRE_TOTP` refusing a user without it, a `totp.json` (or entry) that can't be read, a `totp.json` too full to record the code (`two-factor data full`), a code-page marker that completed a sign-in already (`sign-in completed already (copied cookie)`), a session that couldn't be recorded, or a sign-in withdrawn because the user's two-factor sign-in changed meanwhile (`two-factor sign-in changed meanwhile`) |
| `signin_locked` | a client or username reaching its sign-in limit, once per key per 15 minutes |
| `code_failed` | a wrong code at sign-in, or a wrong password or code in Settings → Two-factor sign-in |
| `recovery_used` | a recovery code used; detail: what for (`to sign in; N left`, `to turn off two-factor sign-in`, `to make new recovery codes`) |
| `signout` | Sign out |
| `session_revoked` | a session signed out from Settings → Sessions |
| `signout_everywhere` | Sign out everywhere; `controllerd sign-out` |
| `totp_enabled`, `totp_disabled`, `recovery_codes_new` | two-factor changes, in the console or with `controllerd totp` |
| `settings_saved` | the Settings page saved; detail: the names of the settings that changed, never their values |
| `check`, `update_all`, `repo_build`, `repo_update`, `repo_switch`, `image_pull`, `summarize` | a console action that started a job; detail: the repo path, the image and its services, or the summary's target |
| `job_cancel` | a job cancelled; detail: its id |
| `password_set`, `unlock` | `controllerd set-password`, `controllerd unlock` |
| `dropped` | entries that couldn't be written; detail: how many |

The console writes from one background thread, from a queue of at most
1,000 entries, so a request never waits for the disk and a failed write
never fails a request: a full queue or a failed write drops the entry and
counts it, and a `dropped` line with the count is written once a write
succeeds again (also at shutdown, which waits at most 3 seconds). The CLI
writes its own entries as it runs; a failure prints a warning and doesn't
fail the command. Each line is one append to a file opened through the data
directory's checks (no links, this user's, mode 0600). At 5 MiB `audit.log`
becomes `audit.log.1`, replacing the previous one, so the two hold at most
about 10 MiB. Writers (the console and the CLI) hold `audit.log.lock`
shared while they open and write the file, and the rotation holds it
exclusive, so an entry is never written to a file that was rotated away
meanwhile. Both wait at most 2 seconds: a rotation that can't get the lock
is skipped until the next write, and a write that can't get it counts its
entries as dropped (the console) or prints a warning (the CLI). A write
cut short (a full disk) can leave part of a line at the end of the file;
the next write then starts on a new line, so the partial line is skipped
when reading and never takes the next entry with it. A `dropped` count is
kept until its own line has been written whole.

`controllerd audit` prints the newest entries first from both files (`--limit N`, default 50; `--user NAME`; `--json` for one object per line), reading at
most the last 6 MiB of each and skipping lines that aren't well formed
(including a `t` outside 0 to 2^33). Settings → Recent activity shows the
newest 50, everyone's. Both read the two files while holding
`audit.log.lock` shared, so a rotation can't happen between the two reads.
If the lock stays held for 2 seconds (a rotation stuck in another process),
they read anyway and say the list may be incomplete: `controllerd audit`
prints a warning on stderr, and Settings shows a note.

It records what the console and the CLI do, not every request: page loads,
polls and attempts refused while a client is locked out aren't in it. It
is not tamper-proof: whoever can write the data directory can change or
delete it.
