# Project instructions

This is a personal music recommender prototype. The full design is in @SPEC.md — treat it as the source of truth.

- Do not add anything listed as out of scope (§1) unless I ask.
- If something in the spec is ambiguous or doesn't work in practice, ask me rather than guessing.
- Keep all tunable numbers in a single config file.
- Australian English in UI text and docs.
- Work on `dev`. idle-code commits, pushes and deploys after every build, with its own commands (read-only in
  /idle-commands: the Pi push, the signed Android build and `pi app` when `android/` changed, a worker restart).
  Changing this project's `pi` CLI doesn't change them; to change one, propose it (idle-code's note on its commands says how).
  Never commit, deploy or restart yourself, and never ask me to: leave the changes in the folder and finish. `main` is what's released; don't touch it unless I ask for a release.
