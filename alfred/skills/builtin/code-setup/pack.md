name: code-setup
title: Start a project properly
when: start, set up, scaffold or create a new code project, repository or package
capabilities: code.setup

1. One folder per project with a README saying what it is and how to run its tests.
2. Code lives in a package folder; tests live in tests/ and run with one command.
3. A .gitignore that keeps out caches, virtual environments and secrets (.env).
4. A first test that passes, so you know the setup itself works before adding features.
5. Settings and keys come from environment variables, never from files in the repository.
