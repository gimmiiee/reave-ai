# Contributing

Thanks for your interest in improving JARVIS SIP Agent.

## Getting started

1. Fork the repository and create a branch from `main`.
2. Install the dependencies in a virtual environment:
   ```bash
   python -m venv .venv
   source .venv/bin/activate   # Windows: .venv\Scripts\activate
   pip install -r requirements.txt -r requirements-dev.txt
   ```
3. Copy `.env.example` to `.env` for local experiments, fill in your own test values, and never commit `.env`.
4. Run the test suite before opening a pull request: `python -m pytest`.

## Pull requests

- Keep changes focused and add or update tests for behaviour changes.
- Match the existing style (plain Python, type hints where already used, no new mandatory services).
- Do not commit secrets, `.env`, `data/`, tokens, private SIP addresses, or personal account IDs.
- Update `.env.example` and the README when you add or change an environment variable.
- Describe what you changed and how you tested it. Screenshots or logs are welcome when useful, but remove credentials and personal data first.

## Reporting bugs

Open an issue with steps to reproduce, the expected and actual behaviour, and the relevant log lines with secrets redacted. For security issues, follow [SECURITY.md](SECURITY.md) instead of opening a public issue.
