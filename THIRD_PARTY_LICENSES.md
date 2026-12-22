# Third-Party Open-Source Licenses

In accordance with the Intellectual Property & Open-Source compliance rules of **VNPT AI Hackathon 2026 — Track 2 (The Builder)**, all third-party open-source packages used by `conflict-roi-harness` (Team `conflict rồi` — Quang Cường) are declared below.

## Runtime Dependencies

| Package | Version Constraint | License | Source |
|---|---|---|---|
| `harbor` | `==0.27.0` | Apache-2.0 / Official Track 2 Framework | Provided via VNPT AI Track 2 Starter Kit |
| `openai` | `>=1.50.0,<3.0.0` | Apache-2.0 | https://github.com/openai/openai-python |
| `pillow` | `>=10.0.0` | MIT-CMU (HPND) | https://github.com/python-pillow/Pillow |

## Development Dependencies (Not Required at Runtime)

| Package | Version Constraint | License | Source |
|---|---|---|---|
| `pytest` | `>=8.0.0` | MIT | https://github.com/pytest-dev/pytest |
| `pytest-asyncio` | `>=0.23.0` | Apache-2.0 | https://github.com/pytest-dev/pytest-asyncio |
| `ruff` | `>=0.6.0` | MIT | https://github.com/astral-sh/ruff |
| `mypy` | `>=1.11.0` | MIT | https://github.com/python/mypy |

---

*Note: This list is kept in sync with `pyproject.toml` on every dependency update. All core harness logic in `conflict_roi/` is original clean-room code authored by Quang Cường.*
