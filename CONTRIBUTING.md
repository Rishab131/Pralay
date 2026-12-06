# Contributing to Pralay

Pralay is an early prototype. Bug reports, small fixes, tests, and documentation improvements are welcome.

## Report a bug or propose a change

- Search existing issues first. For a bug, include the Pralay version, Python version, whether you used the offline demo or a live provider, and steps to reproduce it. Say what you expected and what happened.
- Use synthetic examples. Never post API keys, private conversations, or your local memory database. If a bug appears after a restart, include the exact synthetic turns from both sessions.
- Open an issue before starting a large change, especially one affecting memory formats, provider interfaces, or which data is sent to a provider.

## Run the offline checks

From the repo root, preferably in a fresh virtual environment:

```sh
python -m pip install -e .
python -m unittest discover -s tests -v
python examples/two_sessions.py
```

The demo uses a scripted model and does not need an OpenRouter key. For memory changes, test both which evidence was retrieved and how the answer used it. Keep any live-provider results separate from scripted results.

## Submit a pull request

1. Fork the repo and work on a branch.
2. Keep the change focused. Add or update a test for changed behavior and update the docs if users will notice it.
3. Describe the change, the reason for it, and which checks you ran. Note anything you couldn't verify.

Only submit work you have the right to contribute. Contributions are made under the repository's current [LICENSE](LICENSE).
