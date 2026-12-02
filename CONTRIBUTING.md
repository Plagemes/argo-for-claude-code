# Contributing to Argo

Thanks for helping. A few rules keep the project small, safe and easy to trust.

## Ground rules

- **Standard library only.** No third-party Python dependencies, ever. Python 3.12.
- **Tests are required.** Every behavior change or bug fix comes with a test. Tests must not touch
  the network: mock `lib.gh` or inject a fake API (see `tests/fakes.py` and `tests/helpers.py`).
- **Keep the contracts.** `ARCHITECTURE.md` describes every CLI, signature, JSON shape and exit code.
  If you change one, update the document in the same pull request.
- **Third-party text is data.** Never write code that treats README, description or skill content as
  instructions, and sanitize it before it reaches a model.
- **No outward actions.** Argo must not push, comment, star or fork on GitHub (Constitution Art. 7).
- **No personal data** in code, tests, docs or sample data: no usernames, emails, local paths or
  private URLs.

## Protected files

`CONSTITUTION.md` and the files listed in `PROTECTED_FILES` in `evolve/guard.py` are covered by the
integrity lock. Changes to them need explicit maintainer review and a human re-seal
(`python argo_human.py seal`), and the pull request must explain why the change is safe. Changes
that weaken the human gate, the immune scan or the constitution limits will not be accepted without
a strong, documented reason.

## Workflow

1. Fork and create a branch.
2. Make the change, with tests.
3. Run the whole suite:

   ```bash
   python -m unittest discover -s tests -t .
   ```

   It takes a couple of minutes. CI runs the same command on Ubuntu and Windows.
4. Open a pull request using the template. Keep it focused: one change per pull request.

## Reporting bugs and ideas

Use the issue templates. For security problems, do not open an issue; follow [SECURITY.md](SECURITY.md).

By contributing you agree that your contribution is licensed under the MIT License.
