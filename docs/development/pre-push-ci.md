# Pre-push CI gate (backend)

Before merging to `main`, run the same checks as [`.github/workflows/ci.yml`](../../.github/workflows/ci.yml).

**Full parallel pytest is mandatory** — gate-only jobs are not enough:

```powershell
pip install -r requirements.txt pytest-xdist hypothesis
python scripts/verify_architecture.py
python scripts/verify_imports.py
python scripts/verify_tools.py
python -m pytest tests/ -q --no-cov -n auto
```

Agent skill (local): `arrotech-hub-pre-push-ci-gate` in your Cursor/agents skills folder.