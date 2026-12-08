<!-- fadenstack:generated:start -->
_Generated on 2026-12-02 from rules e6173a2cc6. Do not edit here; ask the maintainers. Notes for this file go below the end marker._

# Instructions for Copilot code review

Follow `AGENTS.md` at the repository root: it holds this repository's rules. Read it before reviewing a change.

Check these first in every review:

- A statement about what the software does (UI, Help, README, release notes) matches the code. An "always" or "never"
  holds without exception, or names its exception (an organisation's server, Bypass, a setting).
- No secrets, tokens, private keys or personal data in code, tests, logs, fixtures or texts.
- No liability, warranty, guarantee or certification claim ("guaranteed", "100 %", "GDPR-compliant", "free forever", "as is") outside
  the licence files; legal texts are copies and change only at their source.
- Third-party code keeps its licence and notices; a changed file from another Apache-2.0 project carries a change
  note (Apache-2.0 § 4(b)).
- New UI strings exist in English, German, French, Spanish and Chinese (Simplified), in the strings catalogue, not as
  literals in a view.
- Security-relevant changes (sign-in, approvals, network calls, storage, signing, AI marking) say which OWASP ASVS 5.0
  requirement they meet; AI marking is never weakened.
- Personal data stays in the OS user's own local app-data folder (not Roaming, never machine-wide), secrets encrypted.
- A new outbound connection is documented in the texts that list them.
- Release notes keep Security fixes apart from New, Fixed and Known limitations; a security notice carries no news.

<!-- fadenstack:generated:end -->
