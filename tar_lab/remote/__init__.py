"""Remote execution (requirements §15 C10, C11): work orders' commands on a GPU machine
reached over SSH, while the agent loop stays on this machine.

- :mod:`.config`: ``remote.toml`` (hosts, prices, how a machine is started and stopped).
- :mod:`.transport`: commands, background jobs, file transfer and hashing over SSH.
- :mod:`.server`: the ``remote`` MCP server work orders use; every call is ledgered, and the
  sealed final evaluation runs only as one batch job of the protocol's command.
"""
