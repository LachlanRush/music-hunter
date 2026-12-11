# Project instructions

This is a personal music recommender prototype. The full design is in @SPEC.md — treat it as the source of truth.

- Do not add anything listed as out of scope (§1) unless I ask.
- If something in the spec is ambiguous or doesn't work in practice, ask me rather than guessing.
- Keep all tunable numbers in a single config file.
- Australian English in UI text and docs.
- Branches: work on `dev`. Commit there and put it on the Pi with `uv run music-hunter pi push` (and
  `uv run music-hunter pi app` when `android/` changed). Don't commit to, push or tag `main` unless I ask for a release:
  `main` is what's released.
