"""Keep the regulated prices and the Tempo calendar up to date."""

import hashlib
import logging
import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

from elec_tariffs import (
    ContractKind,
    FallbackTempoSource,
    GasPricePeriod,
    GasProfile,
    OpenMeteoClient,
    PricePeriod,
    PrvgClient,
    PrvgError,
    RteOfficialTempoClient,
    RtePublicTempoClient,
    TempoAuthError,
    TempoCalendarSource,
    TempoColor,
    TempoError,
    Tranche,
    TrvClient,
    TrvError,
    WeatherError,
    season_bounds,
    season_of,
)
from homeassistant.components.recorder.statistics import (
    get_last_statistics,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.recorder import get_instance
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .comparison import async_wait_for_recorder
from .const import (
    CONF_RTE_CLIENT_ID,
    CONF_RTE_CLIENT_SECRET,
    DOMAIN,
    FRANCE_TIME_ZONE,
    PRICES_MAX_AGE_HOURS,
    SEASON_RETRY_HOURS,
    SOURCE_ISSUE_AFTER_HOURS,
    STORAGE_VERSION,
    TOMORROW_JITTER_MINUTES,
    TOMORROW_PUBLISHED,
    TOMORROW_RETRY_MINUTES,
)
from .data import (
    Contract,
    Heating,
    contracts,
    gas_contracts,
    source_statistic,
)
from .statistics import (
    ClearFailedError,
    CostingStatus,
    RecorderNotStartedError,
    SeriesStatus,
    StatisticsWriter,
    async_statistic_first_day,
)
from .weather import WeatherWriter

_LOGGER = logging.getLogger(__name__)

SOURCE_TEMPO = "tempo"
SOURCE_PRICES = "prices"
SOURCE_WEATHER = "weather"
SOURCE_GAS = "gas_prices"
_HOUR = timedelta(hours=1)

type ElectricityContractsConfigEntry = ConfigEntry[ElectricityContractsCoordinator]
type PricesKey = tuple[ContractKind, int]


_ERROR_LENGTH = 200
_MARKDOWN = re.compile(r"([\\`*_{}\[\]()<>#+!|~])")


def _plain(error: str) -> str:
    """Return a server's error as one short line that Markdown leaves as is.

    Repairs render their text as Markdown: a link or an image in an error
    would show.
    """
    line = " ".join(error.split())
    if len(line) > _ERROR_LENGTH:
        line = line[: _ERROR_LENGTH - 1] + "…"
    return _MARKDOWN.sub(r"\\\1", line)


@dataclass(frozen=True, kw_only=True)
class SourcesData:
    """What the contracts need to be costed."""

    first_day: date
    calendar: dict[date, TempoColor]
    official_prices: dict[PricesKey, list[PricePeriod]]
    gas_prices: dict[GasProfile, list[GasPricePeriod]] = field(default_factory=dict)
    """The reference prices of the profiles the gas contracts follow."""


@dataclass(frozen=True, kw_only=True)
class ElectricityContractsData:
    """The sources and how far the statistics were written."""

    sources: SourcesData
    costing: CostingStatus
    heating_end: datetime | None = None
    """Without a meter: the end of the last hour of the heating statistics."""


def _prices_key(kind: ContractKind, kva: int) -> str:
    return f"{kind.value}:{kva}"


def _period_to_store(period: PricePeriod) -> dict[str, Any]:
    return {
        "start": period.start.isoformat(),
        "end": period.end.isoformat() if period.end else None,
        "fixed_per_year": period.fixed_per_year,
        "prices": {tranche.value: price for tranche, price in period.prices.items()},
    }


def _period_from_store(data: dict[str, Any]) -> PricePeriod:
    return PricePeriod(
        start=date.fromisoformat(data["start"]),
        end=date.fromisoformat(data["end"]) if data["end"] else None,
        fixed_per_year=float(data["fixed_per_year"]),
        prices={Tranche(key): float(value) for key, value in data["prices"].items()},
    )


def _gas_period_to_store(period: GasPricePeriod) -> dict[str, Any]:
    return {
        "start": period.start.isoformat(),
        "end": period.end.isoformat() if period.end else None,
        "fixed_per_year": period.fixed_per_year,
        "price": period.price,
    }


def _gas_period_from_store(data: dict[str, Any]) -> GasPricePeriod:
    return GasPricePeriod(
        start=date.fromisoformat(data["start"]),
        end=date.fromisoformat(data["end"]) if data["end"] else None,
        fixed_per_year=float(data["fixed_per_year"]),
        price=float(data["price"]),
    )


def _time(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


@dataclass(kw_only=True)
class _Cache:
    """What was downloaded, kept between restarts."""

    calendar: dict[date, TempoColor] = field(default_factory=dict)
    season_checked: dict[str, datetime] = field(default_factory=dict)
    tomorrow_checked: datetime | None = None
    prices: dict[str, list[PricePeriod]] = field(default_factory=dict)
    prices_fetched: dict[str, datetime] = field(default_factory=dict)
    gas_prices: dict[GasProfile, list[GasPricePeriod]] = field(default_factory=dict)
    gas_fetched: dict[GasProfile, datetime] = field(default_factory=dict)
    failing_since: dict[str, datetime] = field(default_factory=dict)

    @classmethod
    def from_store(cls, data: dict[str, Any] | None) -> _Cache:
        """Read the stored cache; start afresh if it can't be read."""
        if data is None:
            return cls()
        try:
            return cls(
                calendar={
                    date.fromisoformat(day): TempoColor(color)
                    for day, color in data["calendar"].items()
                },
                season_checked={
                    season: datetime.fromisoformat(when)
                    for season, when in data["season_checked"].items()
                },
                tomorrow_checked=_time(data["tomorrow_checked"]),
                prices={
                    key: [_period_from_store(period) for period in periods]
                    for key, periods in data["prices"].items()
                },
                prices_fetched={
                    key: datetime.fromisoformat(when)
                    for key, when in data["prices_fetched"].items()
                },
                # Kept since 0.7.
                gas_prices={
                    GasProfile(profile): [
                        _gas_period_from_store(period) for period in periods
                    ]
                    for profile, periods in data.get("gas_prices", {}).items()
                },
                gas_fetched={
                    GasProfile(profile): datetime.fromisoformat(when)
                    for profile, when in data.get("gas_fetched", {}).items()
                },
                failing_since={
                    source: datetime.fromisoformat(when)
                    for source, when in data["failing_since"].items()
                },
            )
        except KeyError, TypeError, ValueError, AttributeError:
            _LOGGER.warning("Ignoring an unreadable cache of prices and Tempo colors")
            return cls()

    def to_store(self) -> dict[str, Any]:
        """Return the cache in a JSON-friendly form."""
        return {
            "calendar": {
                day.isoformat(): color.value
                for day, color in sorted(self.calendar.items())
            },
            "season_checked": {
                season: when.isoformat() for season, when in self.season_checked.items()
            },
            "tomorrow_checked": (
                self.tomorrow_checked.isoformat() if self.tomorrow_checked else None
            ),
            "prices": {
                key: [_period_to_store(period) for period in periods]
                for key, periods in self.prices.items()
            },
            "prices_fetched": {
                key: when.isoformat() for key, when in self.prices_fetched.items()
            },
            "gas_prices": {
                profile.value: [_gas_period_to_store(period) for period in periods]
                for profile, periods in self.gas_prices.items()
            },
            "gas_fetched": {
                profile.value: when.isoformat()
                for profile, when in self.gas_fetched.items()
            },
            "failing_since": {
                source: when.isoformat() for source, when in self.failing_since.items()
            },
        }


def cache_store(hass: HomeAssistant, entry_id: str) -> Store[dict[str, Any]]:
    """Return the store that keeps the downloads of an entry."""
    return Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry_id}")


class ElectricityContractsCoordinator(DataUpdateCoordinator[ElectricityContractsData]):
    """Keep the sources of one consumption source and write its cost statistics."""

    config_entry: ElectricityContractsConfigEntry

    def __init__(
        self, hass: HomeAssistant, config_entry: ElectricityContractsConfigEntry
    ) -> None:
        """Set up the clients of the price and calendar sources."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=DOMAIN,
            update_interval=timedelta(hours=1),
        )
        session = async_get_clientsession(hass)
        self.statistic_id = source_statistic(config_entry)
        self.trv = TrvClient(session)
        self.prvg = PrvgClient(session)
        sources: list[TempoCalendarSource] = [RtePublicTempoClient(session)]
        options = config_entry.options
        self.has_credentials = CONF_RTE_CLIENT_ID in options
        if self.has_credentials:
            sources.append(
                RteOfficialTempoClient(
                    session,
                    options[CONF_RTE_CLIENT_ID],
                    options[CONF_RTE_CLIENT_SECRET],
                )
            )
        self.tempo = FallbackTempoSource(sources)
        # Spread the requests of every installation over a few minutes.
        digest = hashlib.sha256(config_entry.entry_id.encode()).digest()
        self._tomorrow_delay = timedelta(
            minutes=int.from_bytes(digest[:4]) % TOMORROW_JITTER_MINUTES
        )
        self._store = cache_store(hass, config_entry.entry_id)
        self._cache = _Cache()
        self._first_day: date | None = None
        self._heating_first_day: date | None = None
        self.last_errors: dict[str, str] = {}
        self.costing = StatisticsWriter(hass, config_entry)
        self.weather = WeatherWriter(hass, config_entry, OpenMeteoClient(session))
        self._stopped = False

    @callback
    def stop(self) -> None:
        """Write nothing more: the entry is unloaded.

        An update still running would otherwise write statistics and files
        after a removal deleted them.
        """
        self._stopped = True
        self.costing.stop()
        self.weather.stop()

    async def _async_setup(self) -> None:
        """Load the cache and what was written."""
        self._cache = _Cache.from_store(await self._store.async_load())
        await self.costing.async_load()
        await self.weather.async_load()

    def _read_ids(self) -> list[str]:
        """Return the statistics the data starts with: the meter, or the heating."""
        if self.statistic_id:
            return [self.statistic_id]
        heating = Heating.from_options(self.config_entry.options, outdoor=None)
        water = [heating.water_statistic] if heating.water_statistic else []
        return [*heating.statistics, *water]

    async def _async_first_day(self) -> date:
        """Return the day of the first hour of data, or today if none."""
        days = [
            day
            for statistic_id in self._read_ids()
            if (day := await async_statistic_first_day(self.hass, statistic_id))
        ]
        return min(days) if days else dt_util.now(FRANCE_TIME_ZONE).date()

    async def async_heating_first_day(self) -> date | None:
        """Return the first day of the heating statistics, None without one.

        Kept once known: a change of options reloads the entry.
        """
        if self._heating_first_day is None:
            heating = Heating.from_options(self.config_entry.options, outdoor=None)
            days = [
                day
                for statistic_id in heating.statistics
                if (day := await async_statistic_first_day(self.hass, statistic_id))
            ]
            self._heating_first_day = min(days) if days else None
        return self._heating_first_day

    async def _async_heating_end(self) -> datetime | None:
        """Return the end of the last hour of the heating statistics."""
        ids = self._read_ids()
        if not ids:
            return None
        last = await get_instance(self.hass).async_add_executor_job(
            lambda: [
                get_last_statistics(
                    self.hass, 1, statistic_id, convert_units=False, types={"sum"}
                ).get(statistic_id)
                for statistic_id in ids
            ]
        )
        starts = [rows[0]["start"] for rows in last if rows]
        return datetime.fromtimestamp(max(starts), UTC) + _HOUR if starts else None

    async def _async_update_data(self) -> ElectricityContractsData:
        """Fetch what is missing, then cost the hours not costed yet."""
        # Read at every update: the Linky app can import older history later,
        # and its Tempo seasons are then needed too.
        self._first_day = await self._async_first_day()
        now = dt_util.utcnow()
        entry_contracts = contracts(self.config_entry)
        needed_prices = sorted(
            {
                (contract.kind, contract.kva)
                for contract in entry_contracts
                if contract.official and contract.kva is not None
            }
        )
        needs_tempo = any(
            contract.kind is ContractKind.TEMPO for contract in entry_contracts
        )
        needed_gas = sorted(
            {
                contract.profile
                for contract in gas_contracts(self.config_entry)
                if contract.profile is not None
            }
        )
        changed = False
        if needed_prices:
            changed |= await self._async_refresh_prices(needed_prices, now)
        if needed_gas:
            changed |= await self._async_refresh_gas(needed_gas, now)
        if needs_tempo:
            # Hours before 6:00 on the first day belong to the day before's color.
            changed |= await self._async_refresh_tempo(
                self._first_day - timedelta(days=1), now
            )
        changed |= await self._async_refresh_weather(now)
        if changed and not self._stopped:
            await self._store.async_save(self._cache.to_store())
        self._update_issues(
            now,
            needs_tempo=needs_tempo,
            needs_prices=bool(needed_prices),
            needs_gas=bool(needed_gas),
            needs_weather=self.weather.enabled,
        )

        missing = [
            _prices_key(kind, kva)
            for kind, kva in needed_prices
            if not self._cache.prices.get(_prices_key(kind, kva))
        ]
        if needs_tempo and not self._cache.calendar:
            missing.append(SOURCE_TEMPO)
        if missing:
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="sources_unavailable",
                translation_placeholders={"missing": ", ".join(missing)},
            )
        sources = SourcesData(
            first_day=self._first_day,
            calendar=dict(self._cache.calendar),
            official_prices={
                (kind, kva): self._cache.prices[_prices_key(kind, kva)]
                for kind, kva in needed_prices
            },
            # The gas only prices the heating: without its prices, the heating
            # is counted in kWh until they come.
            gas_prices={
                profile: self._cache.gas_prices.get(profile, [])
                for profile in needed_gas
            },
        )
        # Where each series stopped is read back from the statistics, and so
        # are the totals: both need the imports queued before to be written.
        # A first import takes minutes, and a reload meanwhile would queue it
        # again.
        await self._async_wait_for_recorder()
        try:
            # The contracts the prices were fetched for: one added meanwhile
            # waits for the reload.
            costing = await self.costing.async_update(
                entry_contracts, sources.official_prices, sources.calendar
            )
        except RecorderNotStartedError as err:
            raise UpdateFailed(
                translation_domain=DOMAIN, translation_key="recorder_starting"
            ) from err
        except ClearFailedError as err:
            raise UpdateFailed(
                translation_domain=DOMAIN, translation_key="recorder_busy"
            ) from err
        await self._async_wait_for_recorder()
        self._update_price_issues(costing, entry_contracts)
        return ElectricityContractsData(
            sources=sources,
            costing=costing,
            heating_end=None if self.statistic_id else await self._async_heating_end(),
        )

    async def _async_wait_for_recorder(self) -> None:
        if not await async_wait_for_recorder(self.hass):
            raise UpdateFailed(
                translation_domain=DOMAIN, translation_key="recorder_busy"
            )

    def _update_price_issues(
        self, costing: CostingStatus, entry_contracts: list[Contract]
    ) -> None:
        """Raise an issue for each contract waiting for a price, clear the others.

        A contract priced by hand that has no price yet is still being set up:
        the Contracts page shows it waiting, with a link to add them.
        """
        if self._stopped:
            return
        prefix = f"missing_price_{self.config_entry.entry_id}_"
        wanted: dict[str, tuple[Contract, date]] = {}
        for contract in entry_contracts:
            status = costing.contracts.get(contract.uid)
            # A sensor's price of the last hours comes with its next statistics.
            if (
                status
                and status.waiting
                and status.waiting.reason == "price"
                and (contract.official or contract.periods)
            ):
                wanted[f"{prefix}{contract.uid}"] = (contract, status.waiting.day)
        registry = ir.async_get(self.hass)
        for domain, issue_id in list(registry.issues):
            if (
                domain == DOMAIN
                and issue_id.startswith(prefix)
                and issue_id not in wanted
            ):
                ir.async_delete_issue(self.hass, DOMAIN, issue_id)
        for issue_id, (contract, day) in wanted.items():
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=(
                    "missing_price_official" if contract.official else "missing_price"
                ),
                translation_placeholders={
                    "contract": contract.name,
                    "day": day.isoformat(),
                    "kva": str(contract.kva or ""),
                },
            )

    async def async_recompute(self) -> None:
        """Clear and write every statistic again; raise if that fails."""
        self.costing.request_recompute()
        await self.async_refresh()
        if not self.last_update_success:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="recompute_failed",
                translation_placeholders={"error": str(self.last_exception)},
            ) from self.last_exception

    async def _async_refresh_prices(
        self, needed: list[PricesKey], now: datetime
    ) -> bool:
        changed = False
        failure: TrvError | None = None
        max_age = timedelta(hours=PRICES_MAX_AGE_HOURS)
        for kind, kva in needed:
            key = _prices_key(kind, kva)
            fetched = self._cache.prices_fetched.get(key)
            if fetched and now - fetched < max_age:
                continue
            try:
                periods = await self.trv.async_price_periods(kind, kva)
            except TrvError as err:
                failure = err
                continue
            self._cache.prices[key] = periods
            self._cache.prices_fetched[key] = now
            changed = True
        return (
            self._record_outcome(SOURCE_PRICES, now, failure=failure, fetched=changed)
            or changed
        )

    async def _async_refresh_gas(self, needed: list[GasProfile], now: datetime) -> bool:
        changed = False
        failure: PrvgError | None = None
        max_age = timedelta(hours=PRICES_MAX_AGE_HOURS)
        for profile in needed:
            fetched = self._cache.gas_fetched.get(profile)
            if fetched and now - fetched < max_age:
                continue
            try:
                periods = await self.prvg.async_price_periods(profile)
            except PrvgError as err:
                failure = err
                continue
            self._cache.gas_prices[profile] = periods
            self._cache.gas_fetched[profile] = now
            changed = True
        return (
            self._record_outcome(SOURCE_GAS, now, failure=failure, fetched=changed)
            or changed
        )

    async def _async_refresh_weather(self, now: datetime) -> bool:
        """Write the Open-Meteo temperature; return whether the cache changed.

        The temperature only feeds the charts: a failure doesn't stop the costing.
        """
        assert self._first_day is not None
        try:
            await self.weather.async_update(self._first_day, now)
        except RecorderNotStartedError, ClearFailedError:
            # Cleared at the next update, once Home Assistant has started or
            # the recorder can.
            return False
        except WeatherError as err:
            return self._record_failure(SOURCE_WEATHER, err, now)
        return self._record_success(SOURCE_WEATHER)

    async def _async_refresh_tempo(self, first_day: date, now: datetime) -> bool:
        today = now.astimezone(FRANCE_TIME_ZONE).date()
        tomorrow = today + timedelta(days=1)
        changed = False
        try:
            for season in self._seasons(first_day, today):
                # The whole season: the colors left count the days already placed,
                # and the first day moves back when older data arrives.
                start, end = season_bounds(season)
                if not self._season_needs_fetch(season, start, min(end, today), now):
                    continue
                colors = await self.tempo.async_calendar(start, min(end, tomorrow))
                self._cache.calendar.update(colors)
                self._cache.season_checked[season] = now
                changed = True
            if self._tomorrow_needs_fetch(tomorrow, now):
                colors = await self.tempo.async_calendar(today, tomorrow)
                self._cache.calendar.update(colors)
                self._cache.tomorrow_checked = now
                changed = True
        except TempoError as err:
            changed |= self._record_failure(SOURCE_TEMPO, err, now)
        else:
            changed |= self._record_success(SOURCE_TEMPO)
        return changed

    @staticmethod
    def _seasons(first_day: date, today: date) -> list[str]:
        first = int(season_of(first_day)[:4])
        last = int(season_of(today)[:4])
        return [f"{year}-{year + 1}" for year in range(first, last + 1)]

    def _season_needs_fetch(
        self, season: str, start: date, end: date, now: datetime
    ) -> bool:
        day = start
        while day <= end:
            if day not in self._cache.calendar:
                break
            day += timedelta(days=1)
        else:
            return False
        checked = self._cache.season_checked.get(season)
        return checked is None or now - checked >= timedelta(hours=SEASON_RETRY_HOURS)

    def _tomorrow_needs_fetch(self, tomorrow: date, now: datetime) -> bool:
        if tomorrow in self._cache.calendar:
            return False
        local = now.astimezone(FRANCE_TIME_ZONE)
        published = (
            datetime.combine(local.date(), TOMORROW_PUBLISHED, FRANCE_TIME_ZONE)
            + self._tomorrow_delay
        )
        if local < published:
            return False
        checked = self._cache.tomorrow_checked
        return checked is None or now - checked >= timedelta(
            minutes=TOMORROW_RETRY_MINUTES
        )

    def _record_failure(self, source: str, err: Exception, now: datetime) -> bool:
        if source not in self.last_errors:
            _LOGGER.warning("Could not update the %s source: %s", source, err)
        self.last_errors[source] = str(err)
        if source == SOURCE_TEMPO:
            self._update_credentials_issue()
        if source in self._cache.failing_since:
            return False
        self._cache.failing_since[source] = now
        return True

    def _record_outcome(
        self,
        source: str,
        now: datetime,
        *,
        failure: Exception | None,
        fetched: bool,
    ) -> bool:
        """Record how a source fetched several keys; return whether the cache changed.

        One key failing is enough for the source to keep failing: the keys that
        come back don't clear it.
        """
        if failure is not None:
            return self._record_failure(source, failure, now)
        return self._record_success(source) if fetched else False

    def _record_success(self, source: str) -> bool:
        if self.last_errors.pop(source, None) is not None:
            _LOGGER.info("The %s source works again", source)
        if source == SOURCE_TEMPO:
            self._update_credentials_issue()
        return self._cache.failing_since.pop(source, None) is not None

    def _update_credentials_issue(self) -> None:
        if self._stopped:  # See _update_issues.
            return
        issue_id = f"rte_credentials_refused_{self.config_entry.entry_id}"
        refused = isinstance(self.tempo.last_errors.get("rte_official"), TempoAuthError)
        if refused:
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.ERROR,
                translation_key="rte_credentials_refused",
                translation_placeholders={"title": self.config_entry.title},
            )
        else:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)

    def _update_issues(
        self,
        now: datetime,
        *,
        needs_tempo: bool,
        needs_prices: bool,
        needs_gas: bool,
        needs_weather: bool,
    ) -> None:
        # Stopped, the repairs were deleted with the entry: none comes back.
        if self._stopped:
            return
        threshold = timedelta(hours=SOURCE_ISSUE_AFTER_HOURS)
        for source, needed, translation_key in (
            (
                SOURCE_TEMPO,
                needs_tempo,
                "tempo_unavailable_official"
                if self.has_credentials
                else "tempo_unavailable",
            ),
            (SOURCE_PRICES, needs_prices, "prices_unavailable"),
            (SOURCE_GAS, needs_gas, "gas_prices_unavailable"),
            (SOURCE_WEATHER, needs_weather, "weather_unavailable"),
        ):
            issue_id = f"{source}_unavailable_{self.config_entry.entry_id}"
            since = self._cache.failing_since.get(source)
            if needed and since is not None and now - since >= threshold:
                ir.async_create_issue(
                    self.hass,
                    DOMAIN,
                    issue_id,
                    is_fixable=False,
                    severity=ir.IssueSeverity.WARNING,
                    translation_key=translation_key,
                    translation_placeholders={
                        "title": self.config_entry.title,
                        "since": dt_util.as_local(since).strftime("%Y-%m-%d %H:%M"),
                        "error": _plain(self.last_errors.get(source, "")),
                    },
                )
            else:
                ir.async_delete_issue(self.hass, DOMAIN, issue_id)
        if not needs_tempo:
            # RTE is no longer asked: refused credentials don't matter any more.
            ir.async_delete_issue(
                self.hass,
                DOMAIN,
                f"rte_credentials_refused_{self.config_entry.entry_id}",
            )

    def diagnostics(self) -> dict[str, Any]:
        """Summarise the sources without personal data."""
        colors = list(self._cache.calendar.values())
        return {
            "first_day": self._first_day.isoformat() if self._first_day else None,
            "tempo_sources": self.tempo.name,
            "tempo_last_source": self.tempo.last_source,
            "calendar": {
                "days": len(colors),
                "first": min(self._cache.calendar).isoformat() if colors else None,
                "last": max(self._cache.calendar).isoformat() if colors else None,
                **{color.value: colors.count(color) for color in TempoColor},
            },
            "season_checked": {
                season: when.isoformat()
                for season, when in self._cache.season_checked.items()
            },
            "prices": {
                key: {
                    "fetched": self._cache.prices_fetched[key].isoformat()
                    if key in self._cache.prices_fetched
                    else None,
                    "periods": len(periods),
                    "latest": _period_to_store(periods[-1]) if periods else None,
                }
                for key, periods in self._cache.prices.items()
            },
            "gas_prices": {
                profile.value: {
                    "fetched": self._cache.gas_fetched[profile].isoformat()
                    if profile in self._cache.gas_fetched
                    else None,
                    "periods": len(periods),
                    "latest": _gas_period_to_store(periods[-1]) if periods else None,
                }
                for profile, periods in self._cache.gas_prices.items()
            },
            "failing_since": {
                source: when.isoformat()
                for source, when in self._cache.failing_since.items()
            },
            "last_errors": self.last_errors,
            "weather": self.weather.enabled,
            "costing": _costing_diagnostics(self.data.costing),
        }


def _series_diagnostics(status: SeriesStatus | None) -> dict[str, Any] | None:
    if status is None:
        return None
    return {
        "first_hour": status.first_hour.isoformat() if status.first_hour else None,
        "last_hour": status.last_hour.isoformat() if status.last_hour else None,
        "waiting": (
            {"reason": status.waiting.reason, "day": status.waiting.day.isoformat()}
            if status.waiting
            else None
        ),
    }


def _costing_diagnostics(status: CostingStatus) -> dict[str, Any]:
    return {
        "last_source_hour": (
            status.last_source_hour.isoformat() if status.last_source_hour else None
        ),
        "contracts": {
            uid: _series_diagnostics(item) for uid, item in status.contracts.items()
        },
        "actual": _series_diagnostics(status.actual),
    }


@callback
def async_delete_issues(hass: HomeAssistant, entry_id: str) -> None:
    """Delete the repair issues of an entry."""
    for prefix in (
        "rte_credentials_refused",
        f"{SOURCE_TEMPO}_unavailable",
        f"{SOURCE_PRICES}_unavailable",
        f"{SOURCE_GAS}_unavailable",
        f"{SOURCE_WEATHER}_unavailable",
    ):
        ir.async_delete_issue(hass, DOMAIN, f"{prefix}_{entry_id}")
    prefix = f"missing_price_{entry_id}_"
    for domain, issue_id in list(ir.async_get(hass).issues):
        if domain == DOMAIN and issue_id.startswith(prefix):
            ir.async_delete_issue(hass, DOMAIN, issue_id)
