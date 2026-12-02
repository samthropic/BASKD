"""``prepd``: the terminal interface to BASK'D (HW3 Level 2).

The CLI only calls our two services and renders what they answer: the API service for the
fixed meeting-prep workflow, and the agent service for natural-language requests and
approvals. Product rules (validation, approval, execution) live in the services, so a
caller that skips this client gets the same protection.
"""
