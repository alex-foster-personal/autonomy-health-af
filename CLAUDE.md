# Notes for coding agents

- `peer_health.py` is the whole tool. Standard library only, Python 3.10+, macOS and Linux.
- Test with `python3 -m unittest -v`. Tests use real subprocesses, not mocks.
- Anything uncertain must report unhealthy. Do not add defaults or fallbacks that could turn a failure into a pass.
- The observer only observes: it does not start, resume or stop the work it checks.
- Do not store probe output in the receipt beyond the fields listed in README.md.
- Keep README.md, including "Known gaps", true to the code.
