"""Identify credential changes without retaining keys or running a login flow."""

import hashlib


def credential_context(model, key):
    """Fingerprint resolved keys, including provider-owned subscription auth."""
    credential = model.key or key
    if type(model).__module__ == "llm_openai_codex":
        # The provider manages its own login outside datasette-llm. Read only,
        # never rotate a token just to check a cooldown.
        from llm_openai_codex import BorrowKeyError, get_codex_key

        try:
            token, account = get_codex_key(refresh=False)
            credential = account or token
        except BorrowKeyError:
            credential = None
    if credential:
        return hashlib.sha256(credential.encode()).digest()
    return None
