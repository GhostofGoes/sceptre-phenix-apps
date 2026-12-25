import re
from collections import defaultdict
from decimal import Decimal
from functools import reduce
from pathlib import Path
from typing import Annotated, Final, Self

from box import Box
from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    Field,
    NonNegativeFloat,
    NonNegativeInt,
    TypeAdapter,
    model_validator,
)

from phenix_apps.apps.scorch import ComponentBase
from phenix_apps.apps.scorch.app import Hostname, Interface, MetadataBlock
from phenix_apps.common import utils
from phenix_apps.common.logger import logger


# Like minimega (cliParseQos retries with "ms" appended), a bare number such as
# 100 means ms.
def _bare_ms(v: object) -> object:
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        v = str(v)
    if isinstance(v, str):
        v = v.strip().lower()
        if re.fullmatch(r"\d+\.?\d*|\.\d+", v):
            v += "ms"
    return v


# A Go duration, as minimega parses it: 100ms, 1s, 1m30s, .5s, 1.s. Each part
# needs a digit on one side of the optional point, and a unit.
# ponytail: no leading sign (delay cannot be negative).
Duration = Annotated[
    str,
    BeforeValidator(_bare_ms),
    Field(pattern=r"^((\d+\.?\d*|\.\d+)(ns|us|µs|μs|ms|s|m|h))+$"),
]
_RATE: Final = re.compile(r"^(\d+(?:\.\d+)?)\s*(kbit|mbit|gbit)$")
_UNITS: Final = ("kbit", "mbit", "gbit")


def _rate(value: str) -> str:
    match = _RATE.fullmatch(value.strip().lower())
    if not match:
        raise ValueError("must be a number and kbit, mbit or gbit, like '500 kbit'")
    # minimega parses the rate with strconv.ParseUint, so it must be a whole number:
    # step a fraction down to a smaller unit (1.5 mbit -> 1500 kbit).
    number, unit = Decimal(match[1]), _UNITS.index(match[2])
    while number != number.to_integral_value() and unit > 0:
        number, unit = number * 1000, unit - 1
    if number != number.to_integral_value():
        raise ValueError(
            "must be a whole number of kbit, like '1500 kbit' (not 1.0005 mbit)"
        )
    return f"{int(number)} {_UNITS[unit]}"


class VMQoS(MetadataBlock):
    hostname: Hostname
    # an index into the node's interfaces, or an interface name
    interface: NonNegativeInt | Interface = 0
    loss: Annotated[float, Field(ge=0.0, lt=100.0)] | None = None
    variable_loss: NonNegativeFloat | None = None
    delay: Duration | None = None
    rate: Annotated[str, AfterValidator(_rate)] | None = None

    @model_validator(mode="after")
    def _one_kind(self) -> Self:
        losses = self.loss is not None or self.variable_loss is not None
        if not (losses or self.delay or self.rate):
            raise ValueError("needs one of loss, variable_loss, delay or rate")
        # tc, which minimega uses, cannot combine a rate with loss or delay
        if self.rate and (losses or self.delay):
            raise ValueError("rate cannot be combined with loss or delay")
        if self.variable_loss is None and self.loss is not None and self.loss > 99.9:
            raise ValueError("loss must be 0.0 to 99.9 (minimega cannot drop 100%)")
        return self

    def loss_for(self, count: int) -> float | None:
        """Loss to apply in SCORCH iteration `count`: variable_loss x count, if set."""
        if self.variable_loss is not None:
            return self.variable_loss * count
        return self.loss


class QoSMetadata(MetadataBlock):
    """Metadata for the qos component; see README.md for each field.

    A MetadataBlock, so unknown keys are warned about; the collector reads
    qos_values_applied.json, not this block.
    """

    vms: list[VMQoS]


# The qos of one interface, by kind (loss, delay, rate), as `vm info` shows it
Settings = dict[str, str]


def _overlay(base: Settings, new: Settings) -> Settings:
    """What minimega makes of `new` on an interface that has `base`: tc cannot
    combine a rate with loss or delay, so minimega drops the other kind."""
    if "rate" in new:
        return dict(new)
    return {k: v for k, v in base.items() if k != "rate"} | new


class Link(BaseModel):
    """What the qos components of an experiment did to one VM interface."""

    before: Settings = Field(default_factory=dict)  # what something else had set
    # what each component set, in the order of their starts
    applied: dict[str, Settings] = Field(default_factory=dict)

    @property
    def expected(self) -> Settings:
        return reduce(_overlay, self.applied.values(), self.before)

    def sync(self, current: Settings) -> None:
        """Take over what something else did to the interface since: a setting
        that no longer has our value is not ours, and is not to be undone."""
        if self.expected == current:
            return
        kept = {
            name: {k: v for k, v in settings.items() if current.get(k) == v}
            for name, settings in self.applied.items()
        }
        self.applied = {name: settings for name, settings in kept.items() if settings}
        ours = {k for settings in self.applied.values() for k in settings}
        # a rate hides a loss or delay, and the other way round, so what ours hides
        # is still to be put back
        hidden = {
            k for k in self.before if ours and (k == "rate") != ("rate" in ours)
        } | ours
        self.before = {k: v for k, v in self.before.items() if k in hidden} | {
            k: v for k, v in current.items() if k not in ours
        }


# by "<hostname>:<interface index>"
_LINKS: Final = TypeAdapter(dict[str, Link])


class QoS(ComponentBase):
    """
    Implements minimega's "qos" API for applying quality of service (QoS) limits.

    minimega keeps no owner of a qos setting, so every start records what it sets
    and what was there before in `<experiment>/scorch-qos.json`. stop and cleanup
    undo exactly that. The record is not in the run's folder, which phenix deletes
    when the run starts again, so it outlives a run that was killed.
    """

    metadata_model = QoSMetadata
    config: QoSMetadata

    def __init__(self):
        ComponentBase.__init__(self, "qos")
        self.execute_stage()

    def start(self):
        logger.info(f"Starting user component: {self.name}")

        self._undo()  # what a run that was killed left

        values_applied: dict[str, dict] = defaultdict(dict)
        # by hostname and interface index: one can be listed more than once
        targets: dict[tuple[str, int], Settings] = {}

        for vm in self.config.vms:
            hostname, interface = self.get_host_and_iface(Box(vm.model_dump()))
            values_applied[hostname]["interface"] = interface
            settings: Settings = {}

            loss = vm.loss_for(self.count)
            if loss is not None:
                if vm.variable_loss is not None:
                    logger.info(
                        f"variable_loss is set, {vm.variable_loss} * {self.count} => {loss} loss for run iteration {self.count}"
                    )
                if loss > 99.9:
                    raise ValueError(
                        f"loss of {loss} for {hostname} is not between 0.0 - 99.9 (note: 100% loss is not possible with minimega)"
                    )
                settings["loss"] = str(loss)
                values_applied[hostname]["loss"] = loss

            if vm.delay is not None:
                settings["delay"] = vm.delay
                values_applied[hostname]["delay"] = vm.delay

            if vm.rate is not None:
                settings["rate"] = vm.rate.replace(" ", "")
                values_applied[hostname]["rate"] = vm.rate

            target = hostname, interface
            targets[target] = _overlay(targets.get(target, {}), settings)

        logger.info(f"applying qos to {len(targets)} VM interfaces")
        for (hostname, interface), settings in targets.items():
            self._apply(hostname, interface, settings)

        qos_path = Path(self.base_dir, "qos_values_applied.json")
        logger.info(f"saving qos values applied to {qos_path}")
        utils.write_json(qos_path, values_applied)

        logger.info(f"Started user component: {self.name}")

    def stop(self):
        logger.info(f"Stopping user component: {self.name}")
        self._undo()
        logger.info(f"Stopped user component: {self.name}")

    def cleanup(self):
        """For a run whose stop did not execute, such as one that was killed."""
        logger.info(f"Cleaning up user component: {self.name}")
        self._undo()
        logger.info(f"Cleaned up user component: {self.name}")

    def _apply(self, hostname: str, interface: int, settings: Settings) -> None:
        where = f"interface {interface} on node {hostname}"
        links = self._read_links()
        current = self._current(hostname, interface)

        link = links.setdefault(f"{hostname}:{interface}", Link())
        link.sync(current)
        link.applied[self.name] = settings
        # before the commands, so that a start that dies here can be undone
        self._write_links(links)

        try:
            for kind, value in settings.items():
                logger.info(f"adding {kind} of {value} to {where}")
                self._add(hostname, interface, kind, value)
        except Exception:
            # minimega clears the interface when tc refuses a setting
            if current:
                try:
                    self._set(hostname, interface, current)
                except Exception as ex:
                    logger.error(f"failed to put back the qos of {where}: {ex}")
            raise

    def _undo(self) -> None:
        """Take back what this component set, and leave what anything else set
        before or since. Without a record of a start there is nothing to do."""
        links = self._read_links()
        undone = False
        failed: list[str] = []

        for key, before in list(links.items()):
            if self.name not in before.applied:
                continue

            hostname, _, index = key.rpartition(":")
            interface = int(index)
            where = f"interface {interface} on node {hostname}"
            try:
                current = self._current(hostname, interface)
                link = before.model_copy(deep=True)
                link.sync(current)
                link.applied.pop(self.name, None)
                if link.expected != current:
                    logger.info(
                        f"clearing qos for {where}"
                        + (f", leaving {link.expected}" if link.expected else "")
                    )
                    self._set(hostname, interface, link.expected)
            except Exception as ex:
                # the others still have to be undone; the record stays for a retry
                failed.append(f"{where}: {ex}")
                continue

            undone = True
            if link.applied:
                links[key] = link
            else:
                del links[key]
            self._write_links(links)

        if failed:
            raise RuntimeError(f"failed to clear the qos of {'; '.join(failed)}")
        if not undone:
            logger.info("no qos of this component to clear")

    def _current(self, hostname: str, interface: int) -> Settings:
        """The qos of an interface, from the qos column of `vm info`, such as
        `[0: loss 0.5 delay 100ms, 1: rate 10mbit]`. A VM that minimega no longer
        has is without qos; an error of any cluster host is raised."""
        for resp in self.mm.vm_info():
            header = resp.get("Header") or []
            for row in resp.get("Tabular") or []:
                vm = dict(zip(header, row, strict=False))
                if vm["name"] != hostname:
                    continue
                for entry in vm["qos"].strip("[]").split(", "):
                    index, _, settings = entry.partition(": ")
                    if index == str(interface):
                        words = settings.split()
                        return dict(zip(words[::2], words[1::2], strict=True))
        return {}

    def _set(self, hostname: str, interface: int, settings: Settings) -> None:
        self.mm.clear_qos(hostname, interface)
        for kind, value in settings.items():
            self._add(hostname, interface, kind, value)

    def _add(self, hostname: str, interface: int, kind: str, value: str) -> None:
        if kind == "loss":
            self.mm.qos_add_loss(hostname, interface, value)
        elif kind == "delay":
            self.mm.qos_add_delay(hostname, interface, value)
        else:
            bw, unit = value[:-4], value[-4:]  # kbit, mbit or gbit
            self.mm.qos_add_rate(hostname, interface, bw, unit)

    @property
    def _links_file(self) -> Path:
        return self.exp_dir / "scorch-qos.json"

    def _read_links(self) -> dict[str, Link]:
        # no lock: phenix executes one run of an experiment at a time, and a run
        # starts its components one after the other
        if not self._links_file.exists():
            return {}
        return _LINKS.validate_json(self._links_file.read_bytes())

    def _write_links(self, links: dict[str, Link]) -> None:
        self._links_file.parent.mkdir(parents=True, exist_ok=True)
        partial = self._links_file.with_suffix(".tmp")
        partial.write_bytes(_LINKS.dump_json(links, indent=4))
        partial.replace(self._links_file)


def main():
    QoS()


if __name__ == "__main__":
    main()
