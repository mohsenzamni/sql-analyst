"""Core implementation package for the SQL Analyst agent.

This package is analogous to several Java classes kept in one package:
``Agent`` is in ``agent.py``, database tools are in ``tools.py``, guardrails
are in ``guardrails.py``, and prompt text is in ``prompts.py``.  The module
exports no public symbols on purpose; importing a submodule is explicit.
"""