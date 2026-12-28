# SCAN-POLICY — scan-before-push contract for this repository

**Status:** DRAFT for Andy's tap. Not yet in force.
**Model:** the design of NVIDIA/security-workflows (Apache-2.0,
head `53b38b62` at intake, 29 Dec 2026) — one contract per scan,
local-advisory vs server-enforced split, fail-closed, structured
audit record per run — adapted to this estate's existing route.
**Scope:** `andyle777/PS5-AI-Cloud-RAM` first; written so other
estate repos can adopt the same contract unchanged.

## The route this formalises (already standing practice)

Nothing below invents a new gate. It names the gates that already
exist so a reader — human or agent — can check a push against
them without reconstructing them from campaign reports.

1. **Scan before push, per file.** Every file in a push is
   scanned first with IrohRedux
   (`cli/iroh.js --analyze <file>`). Findings are hand-verified
   before they are acted on; a scanner finding is evidence, not
   a verdict.
2. **Scanner-cannot-process is recorded, never silent.** Where
   the scanner cannot process a tree (include paths, generated
   headers, missing dependencies), the push record states that
   plainly and names the fallback actually used (build + tests,
   or read-through). A skipped scan is a defect in the record.
3. **Push route.** Connector snapshot push
   (`github push-files`, UTF-8 text only). Binary artefacts do
   not ride this route.
4. **Blob verification.** After every push, each pushed file is
   fetched back and its SHA compared against the local
   `git hash-object` value. A push is not "landed" until the
   fetch-back matches.
5. **Fail-closed.** A scan failure, a verification mismatch, or
   an HTTP 429 stops that repo's writes for the run. State is
   banked and reported; there are no retry loops.

## Contract table (one contract per scan surface)

| Surface | Tool | When | Advisory or enforced | Failure behaviour |
|---|---|---|---|---|
| Code scan (per file) | IrohRedux `--analyze` | Before every push | Enforced — push does not proceed on an unverified finding | Hand-verify; fix or record the scanner limitation |
| Secret scan | Manual read-through today; trufflehog CLI is the named candidate (see below) | Before every push | Advisory today | Any suspected secret stops the push outright |
| Test suite | Repo suites (shim Cases 1–5) | Before code pushes | Enforced for code; n/a for doc-only pushes | Baseline comparison; any non-environmental regression blocks |
| Blob verification | Fetch-back SHA vs `git hash-object` | After every push | Enforced | Mismatch = push not landed; report, do not re-push blindly |

## What this estate deliberately does NOT adopt from the model

- **Pulse-class server scans** (secret / vulnerability / malware
  on NVIDIA-internal runners and services — Vault, `nvcr.io`,
  nSpect, Charon): not consumable outside NVIDIA. No equivalent
  is claimed.
- **CodeQL SAST as a merge gate:** in the model repo the CodeQL
  workflow always exits 0; enforcement lives in code-scanning
  alert rules and branch protection, i.e. in repository settings
  this estate has not adopted. If CodeQL is ever added here, this
  document must be amended to say where its enforcement lives —
  a scan whose exit code never fails is advisory, whatever it is
  called.
- **SHA pinning of third-party Actions:** this repo runs no
  GitHub Actions workflows today, so there is nothing to pin.
  The rule is recorded for the day that changes: any future
  `uses:` reference is pinned by 40-character commit SHA, never
  a branch or a movable tag.

## Audit record per push (the structured record)

Every push to this repo leaves a record containing, at minimum:

- repo and branch; head SHA before and after;
- the file list pushed, with byte counts;
- per-file scan outcome (clean / finding + disposition /
  scanner-cannot-process + fallback used);
- test evidence where code changed (suite, counts, baseline);
- blob-verification result per file (match / mismatch);
- the tap or standing order the push was made under.

Campaign reports under `~/workspace/` are the current home of
these records. The record is part of the push, not an optional
extra: a push without its record is treated as unverified.

## Candidate addition (named, not adopted)

- **trufflehog pre-commit hook** (open-source CLI, the portable
  half of the model's secret-scan surface): would move the
  secret scan from manual read-through to a named tool with a
  repeatable invocation. Adoption is a separate tap: install,
  one trial run over this repo, results recorded here.
