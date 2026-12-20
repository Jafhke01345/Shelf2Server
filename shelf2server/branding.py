"""Project-level constants that should not be user-editable settings.

DONATIONS is shown in the app's "Buy me a coffee" dialog and must match the addresses in README.md
(tests/test_branding.py enforces that), so anyone can cross-check an address against the project page.
Leave the list empty to hide the button.
"""

# Each entry: {"coin": "Bitcoin", "symbol": "BTC", "address": "<your permanent address>"}
DONATIONS = []
