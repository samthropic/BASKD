"""The agent service (HW3 Milestone 2): natural-language meeting prep on top of the API.

It is a separate FastAPI service (:mod:`baskd.agent.app`). It owns the conversation, the
model loop and the proposals; the API service (:mod:`baskd.app`) owns every provider call.
The agent reaches the API only over HTTP and never imports :mod:`baskd.api`.
"""
