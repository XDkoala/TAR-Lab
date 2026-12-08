"""``$XDG_CONFIG_HOME/tar-lab/remote.toml``: the GPU machines work orders may use.

No secrets go here: a host is an alias in ``~/.ssh/config`` that logs in with a key. A
machine the provider only starts from its web console (e.g. Gpushare, 恒源云) has
``start = "manual"``: the platform asks the user to start it, takes over over SSH, and stops
it with ``shutdown_command`` once it is idle or its time cap is reached::

    [exchange_rates]          # US dollars per unit of each currency used below
    CNY = 0.14

    [hosts.hy4090]
    ssh = "hy-4090"           # Host alias in ~/.ssh/config (key login, no password)
    workdir = "/hy-tmp/tarlab"
    gpu = "RTX 4090"
    provider = "gpushare"
    price = { per_hour = 1.89, currency = "CNY" }
    billing = "hourly"        # "hourly": stopped when idle | "prepaid": daily/weekly rental
    start = "manual"
    shutdown_command = "shutdown"
    idle_minutes = 20         # stop after this long with no remote work (hourly billing);
                              # 0: never for idleness, only at max_hours or project end
    max_hours = 8             # hard cap per lease
    watchdog_minutes = 60     # the machine stops itself when the platform has been out of
                              # touch this long and no job has run meanwhile; 0: no watchdog

A cluster's login node that hands jobs to Slurm is ``scheduler = "slurm"`` with
``start = "always_on"``: background jobs are submitted with ``sbatch`` (plus
``slurm_options``, e.g. ``["--gres=gpu:1", "--time=08:00:00"]``), wait in its queue and are
cancelled with ``scancel``; the platform never stops such a machine::

    [hosts.cluster]
    ssh = "hpc"
    workdir = "/scratch/me/tarlab"
    start = "always_on"
    billing = "prepaid"
    scheduler = "slurm"
    slurm_options = ["--partition=gpu", "--gres=gpu:1", "--time=08:00:00"]
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal


class RemoteError(RuntimeError):
    pass


@dataclass(frozen=True)
class Host:
    name: str
    ssh: str
    workdir: str
    gpu: str = ""
    provider: str = ""
    usd_per_hour: float = 0.0
    price_note: str = ""  # the price as configured, e.g. "1.89 CNY/h"
    billing: Literal["hourly", "prepaid"] = "hourly"
    start: Literal["manual", "always_on"] = "manual"
    shutdown_command: str = "shutdown"
    idle_minutes: float = 20.0
    max_hours: float = 8.0
    watchdog_minutes: float = 60.0
    scheduler: Literal["none", "slurm"] = "none"
    slurm_options: tuple[str, ...] = ()

    @property
    def platform_stops(self) -> bool:
        """Whether stopping the machine is the platform's job (it is billed by the hour and
        the user starts it by hand)."""
        return self.billing == "hourly" and self.start == "manual"

    @property
    def marginal_usd_per_hour(self) -> float:
        """What another hour costs: nothing on a prepaid rental."""
        return self.usd_per_hour if self.billing == "hourly" else 0.0


def config_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "tar-lab" / "remote.toml"


def load(path: Path | None = None) -> dict[str, Host]:
    """The configured hosts (none when the file is missing). Raises RemoteError on a bad
    file, naming every problem."""
    path = path or config_path()
    if not path.is_file():
        return {}
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise RemoteError(f"{path}: {exc}") from exc
    rates = {str(k).upper(): float(v) for k, v in data.get("exchange_rates", {}).items()}
    rates.setdefault("USD", 1.0)
    hosts, errors = {}, []
    for name, raw in data.get("hosts", {}).items():
        try:
            hosts[name] = _host(name, raw, rates)
        except (KeyError, TypeError, ValueError) as exc:
            errors.append(f"[hosts.{name}]: {exc}")
    if errors:
        raise RemoteError(f"{path}: " + "; ".join(errors))
    return hosts


def _host(name: str, raw: dict[str, Any], rates: dict[str, float]) -> Host:
    for key in ("ssh", "workdir"):
        if not str(raw.get(key, "")).strip():
            raise ValueError(f"`{key}` is required")
    workdir = str(raw["workdir"]).rstrip("/")
    if not workdir.startswith("/") or workdir in ("", "/"):
        raise ValueError("`workdir` must be an absolute directory other than /")
    price = raw.get("price", {})
    per_hour = float(price.get("per_hour", 0.0))
    currency = str(price.get("currency", "USD")).upper()
    if currency not in rates:
        raise ValueError(f"no exchange rate for {currency} in [exchange_rates]")
    billing = raw.get("billing", "hourly")
    start = raw.get("start", "manual")
    if float(raw.get("idle_minutes", 20.0)) < 0 or float(raw.get("max_hours", 8.0)) <= 0:
        raise ValueError("`idle_minutes` must be >= 0 and `max_hours` > 0")
    if float(raw.get("watchdog_minutes", 60.0)) < 0:
        raise ValueError("`watchdog_minutes` must be >= 0")
    if billing not in ("hourly", "prepaid"):
        raise ValueError("`billing` must be hourly or prepaid")
    if start not in ("manual", "always_on"):
        raise ValueError("`start` must be manual or always_on")
    scheduler = raw.get("scheduler", "none")
    if scheduler not in ("none", "slurm"):
        raise ValueError("`scheduler` must be none or slurm")
    if scheduler == "slurm" and start != "always_on":
        raise ValueError("a Slurm cluster's login node is `start = \"always_on\"`")
    options = raw.get("slurm_options", [])
    if not isinstance(options, list) or not all(isinstance(o, str) for o in options):
        raise ValueError("`slurm_options` must be a list of strings")
    return Host(name, str(raw["ssh"]), workdir, str(raw.get("gpu", "")),
                str(raw.get("provider", "")), per_hour * rates[currency],
                f"{per_hour:g} {currency}/h" if per_hour else "", billing, start,
                str(raw.get("shutdown_command", "shutdown")),
                float(raw.get("idle_minutes", 20.0)), float(raw.get("max_hours", 8.0)),
                float(raw.get("watchdog_minutes", 60.0)), scheduler, tuple(options))
