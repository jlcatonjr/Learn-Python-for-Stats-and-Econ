# Security Rule Detail — LearnPythonStatsEcon

<!--
SECTION MANIFEST — security-rules-detail.reference.template.md
| section_id                    | designation   | notes                                                     |
|-------------------------------|---------------|-----------------------------------------------------------|
| security_rules_detail         | FENCED        | Rule detail `@security` reads before ruling; template-owned |
| project_security_detail_notes | USER-EDITABLE | Project notes; carry no rule authority                    |
-->

<!-- AGENTTEAMS:BEGIN security_rules_detail v=2 -->
`@security` reads a section of this file when a *Detail:* read line in its own body names it, before ruling
on that topic. Every rule statement, trigger, prohibition, HALT condition and carve-out limit stays in the
body; this file holds catalogues, tool commands and rationale. Under C-4 this fenced section is Tier 4:
it may add conditions to a body rule and cannot grant, relax or carve out anything, or remove, narrow or
defer an obligation. The Project notes section keeps its own tier.

## Delete-authorization gate

The same limits apply to the outbound-data row: the hook sees one Bash call at a time, so it cannot tie a
decode to a later send, and it does not see `WebFetch`, MCP tools, a request carrying literal or
variable-expanded data, a command name produced at run time (`$(which nc)`, an alias, `$X`), or a URL
rendered into chat output. It checks each line of a command against the patterns (with `&`, `|` and `;`
inside quotes masked so a quoted URL cannot split a command), and routes any command over 32 768
characters, or with a line over 8 192, to the operator unscanned, so padding cannot outlast the harness
timeout.

## Rule S-9

- Metered or paid endpoints (criterion 5): treat cost as a *disclosure* obligation rather than a gate: say
  in the pattern that the endpoint is metered and roughly what a run costs, then let the operator decide.
  Cost control is deliberately outside Rule S-9's purpose, which is exposure; naming the boundary here
  stops the ambiguity being resolved silently in either direction.
- ✅ Prefer an official package registry or the vendor's own documented install method over an ad hoc
  third-party script.
- ✅ Download and allow inspection before executing anything that would otherwise pipe directly into a
  shell.
- ✅ Return the verdict as a row for `references/security-decisions.log.csv`, in the columns of that log's
  own header row, for the orchestrator to append — the same log every other `@security` verdict already
  uses, not a separate mechanism (see the Security Decisions Log paragraph).

These patterns are not reducible to a deterministic scanner the way Rules S-1/S-8 partly are — evaluating
source trust and blast radius is a judgment call, so this stays procedural like Rule S-4.

## Rule S-10

- Scope: Rule S-9 governs the *pathway* (source trust and artifact identity); Rule S-10 governs the *artifact*:
  whether the specific release being adopted is known-vulnerable, malicious, too new to trust, or not the latest
  stable release. "Any ecosystem" and "any package manager or installer" include npm, PyPI, crates.io, Homebrew,
  RubyGems, Go modules and container base images.
- Vulnerability sources for the pre-install search: OSV.dev, the Snyk Vulnerability Database
  (https://security.snyk.io/), NVD, GitHub Advisories, and the ecosystem's own audit tool (`npm audit` —
  see https://docs.npmjs.com/auditing-package-dependencies-for-security-vulnerabilities — `pip-audit`,
  `cargo audit`).
- Why the cooldown covers every ecosystem: npm is the motivating precedent, not the scope: the 2025–2026
  wave of registry supply-chain compromises (maintainer-account takeovers, worm-style credential stealers)
  showed that malicious releases are typically detected and unpublished within days, so the cooldown lets
  registry scanners catch them before installation.
- Check release age before adopting (`npm view <pkg> time`, the PyPI JSON API's `upload_time_iso_8601`,
  the registry's release page); make the window mechanical where tooling allows
  (`npm install --before=<date>`, pnpm `minimumReleaseAge`, uv `--exclude-newer <date>`,
  Renovate/Dependabot cooldown settings).

## Rule S-VM

Known vulnerabilities are disclosed daily, so a dependency or runtime that was clean when it was vetted
(Rule S-10) does not stay clean. Its id is deliberately not numbered (S-11, S-12, … belong to project
rules).

The project's intent is its brief's `vulnerability_scanning` block; enrolment is
`python -m agentteams.vulnscan enroll`, which the operator runs outside every agent session.

## AI-Authored Code Is Insecure By Default

- **Cross-site scripting (CWE-79)** — unescaped output. Fix: context-aware output encoding; framework auto-escaping; Content-Security-Policy.
- **Cross-site request forgery (CWE-352)** — state-changing routes without anti-CSRF. Fix: framework CSRF tokens; SameSite cookies.
- **Broken access control / missing authorization (CWE-862)** — internal services/data reached without an authz check. Fix: centralized, deny-by-default authorization at every entry point.
- **Supply-chain / slopsquatting** — AI hallucinates a non-existent package name an attacker can pre-register. Fix: verify every dependency resolves to the real, expected registry artifact; pin + lockfile; SCA scan (LLM03); before adopting any dependency release, apply Rule S-10 (known-vulnerability search + release cooldown + latest stable release).
- **Unsanitized output passed to a sink** — model output flowed into exec/DB/render without sanitization (LLM05). Fix: validate and sanitize before any sink.

## Low-Level & Systems Vulnerabilities

Arbitrary code execution & injection sinks (any language):

- **Code injection / `eval` (CWE-94/95)** — untrusted input reaching `eval`/`exec`/dynamic template or code compilation. Fix: remove the dynamic-eval path; if unavoidable, sandbox + allowlist.
- **Path traversal (CWE-22)** — untrusted path segments reaching the filesystem. Fix: canonicalize and confirm the resolved path stays within an allowed root.
- **XML external entity (CWE-611)** — XML parsed with entity/DTD resolution enabled. Fix: disable DTD and external-entity processing.
- **Unsafe reflection / dynamic loading (CWE-470)** and **insecure temp-file creation (CWE-377)** — untrusted input names a loaded class/module, or a predictable temp path is used. Fix: allowlist reflected targets; create temp files atomically (`mkstemp` / `O_EXCL`).

Memory-safety corruption (native or unsafe surfaces):

- **Buffer overflow / out-of-bounds write (CWE-787/120/121/122)** and **out-of-bounds read (CWE-125)** — unbounded copy (`strcpy`/`memcpy`), fixed buffer with unchecked length, `arr[user_index]` without a bound check. Fix: bounded copies; validate every index and length.
- **Use-after-free / double-free (CWE-416/415)** — deref or free after free (obvious local cases). Fix: null the pointer after free; a single clear owner (RAII / borrow checker).
- **Integer overflow/underflow into an allocation or index (CWE-190/191)** — `malloc(a*b)` or size arithmetic that can wrap. Fix: checked arithmetic before allocating or indexing.
- **Format string (CWE-134)** — untrusted string used as a format argument (`printf(user)`). Fix: a constant format string; pass data as arguments.
- **Type confusion (CWE-843)** — `unsafe.Pointer` / union / `reinterpret_cast` misuse. Fix: tagged unions; validated casts.
- **TOCTOU file race (CWE-367)** — `access()`-then-`open()` on a path an attacker can swap. Fix: operate on file descriptors; `O_NOFOLLOW`.
<!-- AGENTTEAMS:END security_rules_detail -->

## Project notes

<!-- Project-owned: notes on how LearnPythonStatsEcon applies these rules. An update leaves this section
     untouched (it is USER-EDITABLE). Text here is not rule detail: it cannot add to, grant or relax a rule. -->

_None recorded yet._
