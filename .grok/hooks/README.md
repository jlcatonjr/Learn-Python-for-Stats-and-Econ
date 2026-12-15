<!-- AGENTTEAMS:BEGIN content v=1 -->
# .grok/hooks

Grok Build loads `*.json` hook files from this directory after the folder is trusted (`grok --trust`).
agentteams keeps the directory present so the confinement launcher protects it; any hook file here that
you did not write should be treated as suspect. Grok hooks fail open (a timeout or crash lets the call
through), so they are advisory, never enforcement.
<!-- AGENTTEAMS:END content -->
