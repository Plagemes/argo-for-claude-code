# Security policy

## Reporting a vulnerability

Please report vulnerabilities **privately**. Do not open a public issue.

Use GitHub Security Advisories: open the repository's **Security** tab and choose
**Report a vulnerability**. Include what you found, how to reproduce it, and the impact you expect.
You should get an acknowledgement within a few days. Please allow reasonable time for a fix before
disclosing publicly; we will credit you in the release notes if you wish.

Only the latest release is supported.

## Threat model (summary)

Argo reads untrusted text from GitHub and can write to a user's Claude Code skills folder. The
assets it protects are the user's machine, credentials, and the instructions Claude Code follows.

In scope for reports:

- **Bypassing the human gate**: getting a human-only operation (adopt, reject, unreject, watch,
  rollback, constitution seal) to run without a console `y` or a Claude Code approval.
- **Bypassing the constitution or the guard**: modifying a protected file without `guard.py verify`
  failing, or exceeding the limits in Annex A of `CONSTITUTION.md`.
- **Auto-adoption of something unsafe**: a skill containing code, hooks, scripts or high-risk content
  that passes the immune scan and the skill policy and is installed without a human.
- **Prompt injection through third-party text** that makes Argo or a subagent act on instructions
  from a README, description or skill file.
- **Path traversal or unsafe file writes** during installation, quarantine, rollback or evolution.
- **Secret exposure**: reading, logging or transmitting tokens or credentials.

Known limits (not vulnerabilities by themselves):

- The immune scan is pattern-based and can be evaded by a determined attacker. Defense in depth is
  text-only adoption, quarantine, rollback and human review.
- The human gate protects the documented CLI paths. Code that imports Argo's modules in-process, or
  a Claude Code session with permission prompts disabled, is outside it.
- The human gate (`argo_human.py`, Claude Code ask rules, interactive confirmation) protects against an
  agent's honest mistakes and casual prompt injection. It does not protect against a fully compromised
  agent or a malicious local process running as the user.
- A text-only skill is still text that Claude reads; a malicious one is a prompt-injection vector.
- Automatic adoption is opt-in (`adopt.auto_kinds` ships empty). The immune system is a pattern
  blocklist that a determined attacker can evade, so quarantine plus human review is recommended
  when it is enabled.

Hardening: `python install.py --harden` sets Claude Code's `disableSkillShellExecution: true` to block
shell execution embedded in skills. Fenced blocks starting with ```` ```! ```` in skills are treated as high risk.

Out of scope: vulnerabilities in third-party repositories Argo recommends, in Claude Code, or in the
GitHub CLI; report those to their maintainers.
