"""Each user's own provider connections (API service, ``BASKD_AUTH_MODE=user``).

``service`` runs the connect flows, refreshes and revokes; ``store`` persists connections per
account; ``vault`` encrypts the tokens. Nothing in here knows about the shared developer
accounts.
"""
