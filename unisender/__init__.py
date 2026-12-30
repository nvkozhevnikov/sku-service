"""«UniSender → Списки»: read-only control of the target lists (ADR-041).

This package reads UniSender and never changes it.  The API client has no method that writes.
It lives outside ``universal_supplier/`` so that its edits do not change the engine fingerprint.
"""


class UnisenderError(RuntimeError):
    """Only fixed messages of this package.  The panel may show them."""
