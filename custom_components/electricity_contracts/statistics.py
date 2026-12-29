"""Write the costs as long-term statistics, and rewrite them when needed.

Each contract gets, per tranche, an energy (kWh) and a cost statistic, plus its
subscription and its total cost. The actual cost follows the contract in force
each day. Statistics are external (`electricity_contracts:…`), hourly, and their
sums start at the first hour of consumption.

Statistics are only appended to, hour by hour. They are cleared and written again
when what they depend on changes: a contract's settings or prices, the activity
periods, the consumption source, or the source's past values (a Linky import
started again). Only what counts up to the last hour written does: prices that
start later don't, and a new name only renames the statistics.
"""

import asyncio
import hashlib
import json
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from functools import partial
from typing import Any

from elec_tariffs import (
    TRANCHES,
    ContractKind,
    DayCalendar,
    HourCost,
    PricePeriod,
    Tranche,
)
from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    statistics_during_period,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfEnergy
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.helpers.recorder import get_instance
from homeassistant.helpers.storage import Store
from homeassistant.util.unit_conversion import EnergyConverter

from .const import CURRENCY, DOMAIN, FRANCE_TIME_ZONE
from .costing import (
    ActualCosted,
    ContractInput,
    Costed,
    Hour,
    Waiting,
    cost_actual,
    cost_contract,
    hourly_rows,
)
from .data import (
    Contract,
    format_time_range,
    in_language,
    price_periods,
    source_object,
    source_statistic,
)
from .prices import first_statistic_hour, hourly_prices
from .readers import hour_sums, last_rows, statistic_metadata

_LOGGER = logging.getLogger(__name__)

# Bump to rewrite every statistic after a change in how costs are computed.
COSTING_VERSION = 4
STATE_VERSION = 1
ACTUAL = "actual"
_EPOCH = datetime(2000, 1, 1, tzinfo=UTC)
# How far before the last hour written to read the source again, so that a daily
# row can be told from an hourly one by the rows around it.
_LOOKBACK = timedelta(days=2)
# How long to wait for the recorder to clear statistics, in seconds. A clear
# queued behind a first import can wait minutes.
_CLEAR_TIMEOUT = 600

_NAMES: Mapping[str, Mapping[str, str]] = {
    "en": {
        "energy": "{contract} energy {tranche}",
        "cost": "{contract} cost {tranche}",
        "fixed": "{contract} subscription",
        "total": "{contract} total cost",
        "energy_total": "{contract} total energy",
        "actual": "Actual cost",
        "actual_fixed": "Actual subscription",
        "actual_energy": "Actual energy",
    },
    "fr": {
        "energy": "{contract} énergie {tranche}",
        "cost": "{contract} coût {tranche}",
        "fixed": "{contract} abonnement",
        "total": "{contract} coût total",
        "energy_total": "{contract} énergie totale",
        "actual": "Coût réel",
        "actual_fixed": "Abonnement réel",
        "actual_energy": "Énergie réelle",
    },
}
_TRANCHE_NAMES: Mapping[str, Mapping[Tranche, str]] = {
    "en": {
        Tranche.BASE: "base",
        Tranche.HC: "off-peak",
        Tranche.HP: "peak",
        Tranche.BLUE_HC: "blue off-peak",
        Tranche.BLUE_HP: "blue peak",
        Tranche.WHITE_HC: "white off-peak",
        Tranche.WHITE_HP: "white peak",
        Tranche.RED_HC: "red off-peak",
        Tranche.RED_HP: "red peak",
    },
    "fr": {
        Tranche.BASE: "base",
        Tranche.HC: "Heures creuses",
        Tranche.HP: "Heures pleines",
        Tranche.BLUE_HC: "Bleu heures creuses",
        Tranche.BLUE_HP: "Bleu heures pleines",
        Tranche.WHITE_HC: "Blanc heures creuses",
        Tranche.WHITE_HP: "Blanc heures pleines",
        Tranche.RED_HC: "Rouge heures creuses",
        Tranche.RED_HP: "Rouge heures pleines",
    },
}


class RecorderNotStartedError(Exception):
    """Statistics must be cleared, and the recorder only does it once started."""


class ClearFailedError(Exception):
    """The recorder didn't clear statistics in time, or failed to."""


@dataclass(frozen=True, kw_only=True)
class SeriesStatus:
    """How far a contract, or the actual cost, has been costed."""

    last_hour: datetime | None
    waiting: Waiting | None
    first_hour: datetime | None = None
    """First hour costed: a contract priced by a sensor starts at its first price."""


@dataclass(frozen=True, kw_only=True)
class CostingStatus:
    """Progress of every series of an entry."""

    contracts: dict[str, SeriesStatus] = field(default_factory=dict)
    actual: SeriesStatus | None = None
    last_source_hour: datetime | None = None
    first_hour: datetime | None = None
    """First hour costed: hours before it only have daily totals, or nothing."""


@dataclass(frozen=True, kw_only=True)
class ContractStatistics:
    """IDs of the statistics of a contract."""

    total: str
    fixed: str
    energy: str
    tranche_energy: dict[Tranche, str]
    tranche_cost: dict[Tranche, str]


@dataclass(frozen=True, kw_only=True)
class ActualStatistics:
    """IDs of the actual cost statistics."""

    variable: str
    fixed: str
    energy: str


@dataclass(frozen=True, kw_only=True)
class _Statistic:
    statistic_id: str
    name: str
    energy: bool
    value: Callable[[Any], float]


@dataclass(frozen=True, kw_only=True)
class _Series:
    """Statistics written together, hour by hour."""

    key: str
    fingerprint: Callable[[date | None], str]
    """What the costs depend on, up to a day (French time); None for every day."""
    statistics: tuple[_Statistic, ...]

    @property
    def ids(self) -> list[str]:
        return [statistic.statistic_id for statistic in self.statistics]

    @property
    def names(self) -> list[str]:
        return [statistic.name for statistic in self.statistics]


@dataclass(frozen=True, kw_only=True)
class _Resume:
    """Where to go on with a series."""

    last_hour: datetime | None = None
    """The last hour written, None without any."""
    sums: dict[str, float] = field(default_factory=dict)
    read_from: datetime | None = None
    """The first hour to read from the source, None for all of them."""
    held: Waiting | None = None
    """Set when its first hour still can't be costed: nothing to read."""


@dataclass(kw_only=True)
class _State:
    """What was written, kept between restarts."""

    source_object: str | None = None
    source_start: float | None = None
    source_sum: float | None = None
    source_first: float | None = None
    """Start of the source's first hour when it was last costed."""
    first_hour: float | None = None
    series: dict[str, dict[str, Any]] = field(default_factory=dict)

    @classmethod
    def from_store(cls, data: dict[str, Any] | None) -> _State:
        if not data:
            return cls()
        try:
            series = {
                str(key): {
                    "fingerprint": str(value["fingerprint"]),
                    "ids": [str(item) for item in value["ids"]],
                    "first_hour": value.get("first_hour"),
                    "through": value.get("through"),
                    "names": value.get("names"),
                    "pending": value.get("pending"),
                }
                for key, value in data["series"].items()
            }
            return cls(
                source_object=data["source_object"],
                source_start=data["source_start"],
                source_sum=data["source_sum"],
                source_first=data.get("source_first"),
                first_hour=data.get("first_hour"),
                series=series,
            )
        except KeyError, TypeError, AttributeError:
            _LOGGER.warning("Ignoring an unreadable record of the written statistics")
            return cls()

    def to_store(self) -> dict[str, Any]:
        return {
            "source_object": self.source_object,
            "source_start": self.source_start,
            "source_sum": self.source_sum,
            "source_first": self.source_first,
            "first_hour": self.first_hour,
            "series": self.series,
        }

    def all_ids(self) -> list[str]:
        return [item for series in self.series.values() for item in series["ids"]]


def statistics_store(hass: HomeAssistant, entry_id: str) -> Store[dict[str, Any]]:
    """Return the store that records which statistics an entry wrote."""
    return Store(hass, STATE_VERSION, f"{DOMAIN}.{entry_id}.statistics")


def _time(timestamp: float | None) -> datetime | None:
    return datetime.fromtimestamp(timestamp, UTC) if timestamp is not None else None


def _fingerprint(value: Any) -> str:
    text = json.dumps(value, sort_keys=True, default=str)
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def _french_day(hour: datetime) -> date:
    return hour.astimezone(FRANCE_TIME_ZONE).date()


def _end_through(end: date | None, through: date | None) -> date | None:
    """Return the end of a period as seen on `through`: still open if later."""
    return None if end and through and end >= through else end


def _periods_value(periods: list[PricePeriod], through: date | None) -> list[Any]:
    return [
        [
            period.start,
            _end_through(period.end, through),
            period.fixed_per_year,
            sorted((str(tranche), price) for tranche, price in period.prices.items()),
        ]
        for period in periods
        if through is None or period.start <= through
    ]


class StatisticsWriter:
    """Cost the consumption of one entry and keep its statistics up to date."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Prepare the statistics of an entry."""
        self.hass = hass
        self.entry = entry
        self.source_id = source_statistic(entry)
        self.prefix = f"{DOMAIN}:{source_object(entry)}"
        self._store = statistics_store(hass, entry.entry_id)
        self._state = _State()
        self._recompute_all = False
        self._stopped = False
        self._names = in_language(hass, _NAMES)
        self._tranche_names = in_language(hass, _TRANCHE_NAMES)
        self._currency = CURRENCY

    async def async_load(self) -> None:
        """Load what was written before."""
        self._state = _State.from_store(await self._store.async_load())

    def contract_statistics(self, uid: str, kind: ContractKind) -> ContractStatistics:
        """Return the statistic IDs of a contract."""
        base = f"{self.prefix}_{uid}"
        return ContractStatistics(
            total=f"{base}_cost",
            fixed=f"{base}_cost_fixed",
            energy=f"{base}_energy",
            tranche_energy={t: f"{base}_energy_{t}" for t in TRANCHES[kind]},
            tranche_cost={t: f"{base}_cost_{t}" for t in TRANCHES[kind]},
        )

    def actual_statistics(self) -> ActualStatistics:
        """Return the statistic IDs of the actual cost."""
        return ActualStatistics(
            variable=f"{self.prefix}_actual_cost",
            fixed=f"{self.prefix}_actual_cost_fixed",
            energy=f"{self.prefix}_actual_energy",
        )

    def stop(self) -> None:
        """Write nothing more: the entry is unloaded."""
        self._stopped = True

    def request_recompute(self) -> None:
        """Clear and write every statistic again at the next update."""
        self._recompute_all = True

    async def async_update(
        self,
        entry_contracts: list[Contract],
        official_prices: Mapping[tuple[ContractKind, int], list[PricePeriod]],
        calendar: DayCalendar,
    ) -> CostingStatus:
        """Cost the hours not costed yet; rewrite what is out of date first.

        `official_prices` holds the prices of the official `entry_contracts`.
        """
        # Without a meter there is nothing to cost.
        inputs, series = (
            self._wanted(entry_contracts, official_prices)
            if self.source_id
            else ({}, {})
        )
        await self._async_clear_outdated(series)
        if self._stopped:
            return CostingStatus()
        if not series:
            self._state.source_object = self.prefix
            await self._store.async_save(self._state.to_store())
            return CostingStatus()

        resume = await self._async_resume(series, inputs, entry_contracts, calendar)
        source_rows, last_row = await self._async_source_rows(self._read_from(resume))

        contract_inputs = await self._async_with_hourly_prices(
            entry_contracts, list(inputs.values()), source_rows
        )
        costed, actual = await self.hass.async_add_executor_job(
            partial(
                _cost_all,
                contract_inputs,
                source_rows,
                # The coordinator's copy: nothing changes it while it is costed.
                calendar,
                ACTUAL in series,
                {key: point.held for key, point in resume.items() if point.held},
            )
        )
        if self._stopped:
            return CostingStatus()

        status: dict[str, SeriesStatus] = {}
        for key, item in series.items():
            costs = actual if key == ACTUAL else costed[key]
            assert costs is not None
            last_source = source_rows[-1][0] if source_rows else None
            status[key] = self._write_series(item, costs, resume[key], last_source)

        self._state.source_object = self.prefix
        if last_row is not None:
            self._state.source_start, self._state.source_sum = last_row
        await self._store.async_save(self._state.to_store())
        actual_status = status.get(ACTUAL)
        return CostingStatus(
            contracts={key: value for key, value in status.items() if key != ACTUAL},
            # Without a single hour, like a contract in force with no price yet,
            # there is no actual cost: the other contracts are still compared.
            actual=actual_status if actual_status and actual_status.last_hour else None,
            last_source_hour=_time(self._state.source_start),
            first_hour=_time(self._state.first_hour),
        )

    def _read_from(self, resume: Mapping[str, _Resume]) -> datetime | None:
        """Return the first hour to read from the source, None for all of them."""
        starts = [point.read_from for point in resume.values() if not point.held]
        if not starts:
            # Nothing to cost: only where the source is now.
            return _time(self._state.source_start)
        known = [start for start in starts if start is not None]
        return min(known) if len(known) == len(starts) else None

    def _write_series(
        self,
        series: _Series,
        costs: Costed | ActualCosted,
        resume: _Resume,
        last_source: datetime | None,
    ) -> SeriesStatus:
        """Write the new hours of a series, and record how far it is."""
        state = self._state
        before = state.series.get(series.key, {})
        written = self._write(series, costs, resume.last_hour, resume.sums)
        last_hour = written or resume.last_hour
        # Kept while the series is resumed: rewritten, it starts again.
        first: float | None = (
            before.get("first_hour") if resume.last_hour is not None else None
        )
        if resume.last_hour is None and written is not None:
            first = min(costs.costs).timestamp()
            if state.first_hour is None or first < state.first_hour:
                state.first_hour = first
        if (
            resume.last_hour is not None
            and written is None
            and before.get("names") != series.names
        ):
            # New rows bring the names with them.
            for item in series.statistics:
                async_add_external_statistics(self.hass, self._metadata(item), [])
        pending = before.get("pending")
        if last_hour is not None:
            pending = None
        elif resume.held is None:
            hour = costs.waiting.hour if costs.waiting else last_source
            pending = (
                {
                    "hour": hour.timestamp(),
                    "waiting": costs.waiting is not None,
                }
                if hour
                else None
            )
        reached = last_hour or (_time(pending["hour"]) if pending else None)
        through = _french_day(reached) if reached else None
        state.series[series.key] = {
            "fingerprint": series.fingerprint(through),
            "through": through.isoformat() if through else None,
            "ids": series.ids,
            "names": series.names,
            "first_hour": first,
            "pending": pending,
        }
        return SeriesStatus(
            last_hour=last_hour, waiting=costs.waiting, first_hour=_time(first)
        )

    async def _async_resume(
        self,
        series: Mapping[str, _Series],
        inputs: Mapping[str, ContractInput],
        entry_contracts: list[Contract],
        calendar: DayCalendar,
    ) -> dict[str, _Resume]:
        """Return where to go on with each series.

        A series without any hour written isn't read from the first hour of the
        source at every update: nothing changed for the hours seen before.
        """
        resume: dict[str, _Resume] = {}
        for key, item in series.items():
            last_hour, sums = await self._async_resume_point(item)
            pending = self._state.series.get(key, {}).get("pending")
            if last_hour is not None or not pending:
                resume[key] = _Resume(
                    last_hour=last_hour, sums=sums, read_from=last_hour
                )
                continue
            hour = datetime.fromtimestamp(pending["hour"], UTC)
            if key != ACTUAL:
                [contract] = await self._async_with_hourly_prices(
                    entry_contracts, [inputs[key]], [(hour, 0.0)]
                )
                resume[key] = _resume_pending(
                    contract, hour, calendar, waiting=pending["waiting"]
                )
                continue
            # Last of the series: it waits for the contract in force that day.
            active = next(
                (c for c in inputs.values() if c.active_on(_french_day(hour))), None
            )
            resume[key] = _Resume(
                read_from=hour if pending["waiting"] else None,
                held=(
                    resume[active.uid].held if active and pending["waiting"] else None
                ),
            )
        return resume

    async def _async_with_hourly_prices(
        self,
        entry_contracts: list[Contract],
        inputs: list[ContractInput],
        rows: list[tuple[datetime, float]],
    ) -> list[ContractInput]:
        """Give the contracts priced by a sensor the price of the hours to cost."""
        wanted = {item.uid for item in inputs}
        entities = {
            contract.uid: contract.entity.entity_id
            for contract in entry_contracts
            if contract.entity is not None and contract.uid in wanted
        }
        if not entities or not rows:
            return inputs
        start = rows[0][0]
        prices = await get_instance(self.hass).async_add_executor_job(
            hourly_prices, self.hass, set(entities.values()), start, None
        )
        return [
            replace(item, sensor_prices=prices[entities[item.uid]])
            if item.uid in entities
            else item
            for item in inputs
        ]

    def _wanted(
        self,
        entry_contracts: list[Contract],
        official_prices: Mapping[tuple[ContractKind, int], list[PricePeriod]],
    ) -> tuple[dict[str, ContractInput], dict[str, _Series]]:
        inputs: dict[str, ContractInput] = {}
        series: dict[str, _Series] = {}
        fingerprints: dict[str, Callable[[date | None], str]] = {}
        for contract in entry_contracts:
            # A sensor's prices are read hour by hour, with the source's rows.
            periods = (
                []
                if contract.entity is not None
                else price_periods(self.hass, contract, official_prices)
            )
            inputs[contract.uid] = ContractInput(
                uid=contract.uid,
                rules=contract.rules,
                periods=periods,
                active_from=contract.active_from,
                active_to=contract.active_to,
                fixed_per_year=(
                    contract.entity.fixed_per_year if contract.entity else 0.0
                ),
            )
            fingerprints[contract.uid] = partial(
                self._contract_fingerprint, contract, periods
            )
            series[contract.uid] = self._contract_series(
                contract, fingerprints[contract.uid]
            )
        active = [contract for contract in entry_contracts if contract.active_from]
        if active:

            def fingerprint(through: date | None) -> str:
                return _fingerprint(
                    {
                        "version": COSTING_VERSION,
                        "currency": self._currency,
                        "contracts": [
                            [
                                c.uid,
                                c.active_from,
                                _end_through(c.active_to, through),
                                fingerprints[c.uid](through),
                            ]
                            for c in active
                            if through is None
                            or (c.active_from and c.active_from <= through)
                        ],
                    }
                )

            ids = self.actual_statistics()
            series[ACTUAL] = _Series(
                key=ACTUAL,
                fingerprint=fingerprint,
                statistics=(
                    _Statistic(
                        statistic_id=ids.variable,
                        name=self._names["actual"],
                        energy=False,
                        value=lambda cost: cost.variable,
                    ),
                    _Statistic(
                        statistic_id=ids.fixed,
                        name=self._names["actual_fixed"],
                        energy=False,
                        value=lambda cost: cost.fixed,
                    ),
                    _Statistic(
                        statistic_id=ids.energy,
                        name=self._names["actual_energy"],
                        energy=True,
                        value=lambda cost: cost.energy,
                    ),
                ),
            )
        return inputs, series

    def _contract_fingerprint(
        self, contract: Contract, periods: list[PricePeriod], through: date | None
    ) -> str:
        value: dict[str, Any] = {
            "version": COSTING_VERSION,
            "currency": self._currency,
            "kind": contract.kind,
            "off_peak": [format_time_range(r) for r in contract.rules.off_peak],
            "weekend": contract.rules.weekend_off_peak,
            "periods": _periods_value(periods, through),
        }
        if contract.entity is not None:
            value["entity"] = [
                contract.entity.entity_id,
                contract.entity.fixed_per_year,
            ]
        return _fingerprint(value)

    def _contract_series(
        self, contract: Contract, fingerprint: Callable[[date | None], str]
    ) -> _Series:
        ids = self.contract_statistics(contract.uid, contract.kind)
        name = contract.name
        statistics: list[_Statistic] = []
        for tranche in TRANCHES[contract.kind]:
            tranche_name = self._tranche_names[tranche]
            statistics.append(
                _Statistic(
                    statistic_id=ids.tranche_energy[tranche],
                    name=self._names["energy"].format(
                        contract=name, tranche=tranche_name
                    ),
                    energy=True,
                    value=partial(_tranche_value, "energy", tranche),
                )
            )
            statistics.append(
                _Statistic(
                    statistic_id=ids.tranche_cost[tranche],
                    name=self._names["cost"].format(
                        contract=name, tranche=tranche_name
                    ),
                    energy=False,
                    value=partial(_tranche_value, "variable", tranche),
                )
            )
        statistics.extend(
            (
                _Statistic(
                    statistic_id=ids.energy,
                    name=self._names["energy_total"].format(contract=name),
                    energy=True,
                    value=lambda cost: sum(cost.energy.values()),
                ),
                _Statistic(
                    statistic_id=ids.fixed,
                    name=self._names["fixed"].format(contract=name),
                    energy=False,
                    value=lambda cost: cost.fixed,
                ),
                # Last: where the series stopped is read from it.
                _Statistic(
                    statistic_id=ids.total,
                    name=self._names["total"].format(contract=name),
                    energy=False,
                    value=lambda cost: cost.total,
                ),
            )
        )
        return _Series(
            key=contract.uid, fingerprint=fingerprint, statistics=tuple(statistics)
        )

    async def _async_clear_outdated(self, series: Mapping[str, _Series]) -> None:
        state = self._state
        to_clear: list[str] = []
        source_first = await self._async_source_first()
        if (
            self._recompute_all
            or state.source_object != self.prefix
            or await self._async_source_rewritten()
            # Older history imported later: its hours are costed too.
            or (
                source_first is not None
                and state.source_first is not None
                and source_first < state.source_first
            )
        ):
            if state.series:
                # By its ID: the title holds the meter number.
                _LOGGER.info(
                    "Writing every statistic of entry %s again", self.entry.entry_id
                )
            to_clear.extend(state.all_ids())
            state.series = {}
            state.source_start = state.source_sum = state.first_hour = None
            self._recompute_all = False
        for key in list(state.series):
            wanted = series.get(key)
            record = state.series[key]
            through = (
                date.fromisoformat(record["through"]) if record["through"] else None
            )
            if wanted is None or wanted.fingerprint(through) != record["fingerprint"]:
                to_clear.extend(state.series.pop(key)["ids"])
        for key, item in series.items():
            if key not in state.series:
                # Statistics left by an earlier installation would mix with new ones.
                to_clear.extend(item.ids)
        await self._async_clear(sorted(set(to_clear)))
        state.source_first = source_first

    async def _async_source_first(self) -> float | None:
        """Return the start of the source's first hour, as a timestamp."""
        if self.source_id is None:
            return None
        first = await get_instance(self.hass).async_add_executor_job(
            first_statistic_hour, self.hass, self.source_id
        )
        return first.timestamp() if first is not None else None

    async def _async_source_rewritten(self) -> bool:
        """Tell whether the source changed at the last hour costed before."""
        state = self._state
        if (
            self.source_id is None
            or state.source_start is None
            or state.source_sum is None
        ):
            return False
        start = datetime.fromtimestamp(state.source_start, UTC)
        rows = await get_instance(self.hass).async_add_executor_job(
            hour_sums, self.hass, start, {self.source_id}
        )
        series = rows.get(self.source_id)
        current = series[0].get("sum") if series else None
        if current is None:
            return True
        return abs(current - state.source_sum) > 1e-6 * max(1.0, abs(state.source_sum))

    async def _async_clear(self, ids: list[str]) -> None:
        if not self._stopped:
            await async_clear_statistics(self.hass, ids)

    async def _async_resume_point(
        self, series: _Series
    ) -> tuple[datetime | None, dict[str, float]]:
        """Return the last hour written and the sums of the series there."""
        if series.key not in self._state.series:
            return None, {}
        recorder = get_instance(self.hass)
        main = series.statistics[-1].statistic_id
        last = await recorder.async_add_executor_job(
            last_rows, self.hass, main, 1, {"sum"}
        )
        if not last:
            return None, {}
        start = datetime.fromtimestamp(last[0]["start"], UTC)
        rows = await recorder.async_add_executor_job(
            hour_sums, self.hass, start, set(series.ids)
        )
        sums: dict[str, float] = {}
        for statistic_id in series.ids:
            found = rows.get(statistic_id)
            if found and (value := found[0].get("sum")) is not None:
                sums[statistic_id] = value
        if len(sums) != len(series.ids):
            _LOGGER.warning("Writing the statistics of %s again", series.key)
            await self._async_clear(series.ids)
            return None, {}
        return start, sums

    async def _async_source_rows(
        self, after: datetime | None
    ) -> tuple[list[tuple[datetime, float]], tuple[float, float] | None]:
        """Return the source rows (start, kWh) and the last row (start, sum).

        Rows start a while before `after` (from the first row if None), so that
        daily rows can be recognised.
        """
        # Only called with series to write, so with a meter.
        source_id = self.source_id
        assert source_id is not None
        recorder = get_instance(self.hass)
        meta = await recorder.async_add_executor_job(
            statistic_metadata, self.hass, source_id
        )
        if meta is None:
            return [], None
        unit = meta["unit_of_measurement"]
        convert = EnergyConverter.converter_factory(unit, UnitOfEnergy.KILO_WATT_HOUR)
        start = after - _LOOKBACK if after else _EPOCH
        rows = await recorder.async_add_executor_job(
            statistics_during_period,
            self.hass,
            start,
            None,
            {source_id},
            "hour",
            None,
            {"change", "sum"},
        )
        series = rows.get(source_id, [])
        values = [
            (datetime.fromtimestamp(row["start"], UTC), convert(change))
            for row in series
            if (change := row.get("change")) is not None
        ]
        last_row: tuple[float, float] | None = None
        if series and (last_sum := series[-1].get("sum")) is not None:
            last_row = (series[-1]["start"], last_sum)
        return values, last_row

    def _write(
        self,
        series: _Series,
        costs: Costed | ActualCosted,
        last_start: datetime | None,
        sums: dict[str, float],
    ) -> datetime | None:
        """Add the rows after `last_start`; return the last hour written."""
        totals = {
            item.statistic_id: sums.get(item.statistic_id, 0.0)
            for item in series.statistics
        }
        rows: dict[str, list[StatisticData]] = {
            item.statistic_id: [] for item in series.statistics
        }
        written: datetime | None = None
        for start, cost in costs.costs.items():
            if last_start is not None and start <= last_start:
                continue
            for item in series.statistics:
                value = item.value(cost)
                totals[item.statistic_id] += value
                rows[item.statistic_id].append(
                    StatisticData(
                        start=start, state=value, sum=totals[item.statistic_id]
                    )
                )
            written = start
        if written is None:
            return None
        for item in series.statistics:
            async_add_external_statistics(
                self.hass, self._metadata(item), rows[item.statistic_id]
            )
        return written

    def _metadata(self, statistic: _Statistic) -> StatisticMetaData:
        return StatisticMetaData(
            mean_type=StatisticMeanType.NONE,
            has_sum=True,
            name=statistic.name,
            source=DOMAIN,
            statistic_id=statistic.statistic_id,
            unit_class=EnergyConverter.UNIT_CLASS if statistic.energy else None,
            unit_of_measurement=(
                UnitOfEnergy.KILO_WATT_HOUR if statistic.energy else self._currency
            ),
        )


def _tranche_value(table: str, tranche: Tranche, cost: HourCost) -> float:
    values: dict[Tranche, float] = getattr(cost, table)
    return values.get(tranche, 0.0)


def _cost_all(
    inputs: list[ContractInput],
    rows: list[tuple[datetime, float]],
    calendar: DayCalendar,
    with_actual: bool,  # noqa: FBT001 - called through partial
    held: Mapping[str, Waiting],
) -> tuple[dict[str, Costed], ActualCosted | None]:
    """Cost the rows under each contract, but those `held` back before them."""
    hours = hourly_rows(rows)
    costed = {
        item.uid: Costed(waiting=held[item.uid])
        if item.uid in held
        else cost_contract(item, hours, calendar)
        for item in inputs
    }
    if not with_actual:
        return costed, None
    if ACTUAL in held:
        return costed, ActualCosted(waiting=held[ACTUAL])
    return costed, cost_actual(inputs, costed, hours)


def _resume_pending(
    contract: ContractInput, hour: datetime, calendar: DayCalendar, *, waiting: bool
) -> _Resume:
    """Return where to go on with a contract without any hour written.

    `hour` is the first one it was `waiting` for, else the last one seen: none
    before it could be costed.
    """
    if waiting:
        found = cost_contract(contract, [Hour(start=hour, kwh=0.0)], calendar)
        return _Resume(read_from=hour, held=found.waiting)
    sensor = contract.sensor_prices
    if sensor is None or not sensor.before_first(hour):
        # Only daily rows until now, which are told by the rows around them, or
        # a sensor given older prices: every row is read again.
        return _Resume()
    return _Resume(read_from=hour)


async def async_statistic_first_day(
    hass: HomeAssistant, statistic_id: str
) -> date | None:
    """Return the day, French time, of a statistic's first hour; None without one."""
    first = await get_instance(hass).async_add_executor_job(
        first_statistic_hour, hass, statistic_id
    )
    return first.astimezone(FRANCE_TIME_ZONE).date() if first else None


async def async_clear_statistics(hass: HomeAssistant, ids: list[str]) -> None:
    """Clear statistics and wait until the recorder has done it.

    Raise ClearFailedError if it hasn't after `_CLEAR_TIMEOUT`: the recorder
    only says when a clear worked, so after a database error it never would.
    """
    if not ids:
        return
    # The recorder only runs its queue once Home Assistant has started:
    # waiting for the clear during startup would hold it up until it gives up.
    if hass.state is not CoreState.running:
        raise RecorderNotStartedError
    done = hass.loop.create_future()

    def _set_done() -> None:
        if not done.done():
            done.set_result(None)

    def _on_done() -> None:
        # Called from the recorder's thread.
        hass.loop.call_soon_threadsafe(_set_done)

    get_instance(hass).async_clear_statistics(ids, on_done=_on_done)
    try:
        async with asyncio.timeout(_CLEAR_TIMEOUT):
            await done
    except TimeoutError as err:
        raise ClearFailedError from err


async def async_remove_statistics(hass: HomeAssistant, entry_id: str) -> None:
    """Clear the statistics an entry wrote and forget them."""
    store = statistics_store(hass, entry_id)
    state = _State.from_store(await store.async_load())
    if ids := state.all_ids():
        get_instance(hass).async_clear_statistics(ids)
    await store.async_remove()
