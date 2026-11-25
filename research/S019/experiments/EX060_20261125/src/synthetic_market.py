"""Deterministic joint stock and sector OHLCV for the registered synthetic scenarios."""

from dataclasses import dataclass
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from dataflows import AssetClass, BarFrequency, EquityProduct, InstrumentId, MarketId, ProviderBinding, ProviderConfig, SourceRef
from dataflows.equity_contracts import ProviderKey, TimeInterval, TradingSession
from dataflows.equity_data import equity_metadata, session_record


NY = ZoneInfo("America/New_York")
FIRST = date(2027, 1, 4)
WARMUP, DAYS, BARS = 125, 200, 13
SEEDS = (271828, 314159, 161803)
SCENARIOS = {
    "repair": (-0.48, 1.30, False),
    "continuation": (0.48, 1.30, False),
    "divergence": (0.05, -0.40, False),
    "volume": (-0.48, 1.30, True),
}
INSTRUMENTS = (
    InstrumentId(MarketId.US, AssetClass.STOCK, "MU"),
    InstrumentId(MarketId.US, AssetClass.ETF, "SOXX"),
)
PRICE_COLUMNS = ("Open", "High", "Low", "Close")


def session(day):
    start = datetime.combine(day, time(9, 30), NY)
    end = datetime.combine(day, time(16), NY)
    return TradingSession(day, NY.key, (TimeInterval(start, end),))


def calendar(pilot=False):
    before = pd.bdate_range(end=FIRST, periods=WARMUP + 1)[:-1]
    after = pd.bdate_range(start=FIRST, periods=(15 if pilot else DAYS) + 1)
    return tuple(session(stamp.date()) for stamp in before.append(after))


def _student(rng, size):
    return rng.standard_t(7, size=size) * np.sqrt(5 / 7)


def _parts(rng, daily):
    size = len(daily)
    gap = 0.29 * daily + 0.002 * _student(rng, size)
    noise = 0.0025 * _student(rng, (size, BARS))
    bridge = noise - noise.mean(axis=1, keepdims=True)
    return gap, (daily - gap)[:, None] / BARS + bridge


def _prices(rng, sessions, start_price, gap, moves):
    daily = gap + moves.sum(axis=1)
    close = np.log(start_price) + np.r_[0., np.cumsum(daily)[:-1]]
    log_open = (close + gap)[:, None] + np.c_[np.zeros(len(sessions)), np.cumsum(moves, axis=1)[:, :-1]]
    log_close = log_open + moves
    grid = tuple(bar for day in sessions for bar in day.bars(BarFrequency.M30))
    high_wick = rng.exponential(0.0016, log_open.shape)
    low_wick = rng.exponential(0.0016, log_open.shape)
    return pd.DataFrame({"Date": [b.end for b in grid], "BarStart": [b.start for b in grid],
        "AvailableDate": [b.end for b in grid],
        "Open": np.exp(log_open.ravel()), "Close": np.exp(log_close.ravel()),
        "High": np.exp((np.maximum(log_open, log_close) + high_wick).ravel()),
        "Low": np.exp((np.minimum(log_open, log_close) - low_wick).ravel())})


def _attach_volume(frame, rng, moves, distorted, level):
    shape = moves.shape
    profile = np.array((1.85, 1.38, 1.15, .92, .86, .77, .70, .70, .76, .88, 1., 1.23, 1.58))
    volume = level * profile * np.exp(rng.normal(0., .34, shape) + np.minimum(np.abs(moves) * 28, 1.5))
    perturbation = rng.random(shape[0])
    if distorted:
        volume[:, 0] *= np.where(perturbation < .18, 6., np.where(perturbation < .36, 1. / 6., 1.))
    frame["Volume"] = np.maximum(1., np.rint(volume.ravel()))
    frame["Amount"] = frame["Volume"] * (frame["Open"] + frame["Close"]) / 2


def _daily(frame):
    return frame.groupby(frame.Date.dt.tz_convert(NY).dt.date, sort=True).agg(
        Date=("Date", "last"), BarStart=("BarStart", "first"), AvailableDate=("AvailableDate", "last"),
        Open=("Open", "first"), High=("High", "max"), Low=("Low", "min"), Close=("Close", "last"),
        Volume=("Volume", "sum"), Amount=("Amount", "sum")).reset_index(drop=True)


@dataclass(frozen=True)
class SyntheticPath:
    regime: str
    seed: int
    source: SourceRef
    sessions: tuple
    following: TradingSession
    frames: dict

    @property
    def name(self):
        return f"{self.regime}-{self.seed}"

    @property
    def dates(self):
        return tuple(day.session_date for day in self.sessions[WARMUP:])

    def fetch(self, request):
        p = request.parameters
        assert p.source == self.source
        days = tuple(day for day in self.sessions if p.query.start <= day.session_date <= p.query.end)
        assert days
        meta = equity_metadata(request, days, availability_basis="SYNTHETIC_CAUSAL_BARS_V1")
        if p.query.product is EquityProduct.SESSIONS:
            starts = [day.segments[0].start for day in days]
            return pd.DataFrame({"Date": starts, "AvailableDate": starts,
                "SessionDate": [day.session_date.isoformat() for day in days]}), meta
        if p.query.product is EquityProduct.TRADING_FACTS:
            subsequent = next(day for day in self.sessions + (self.following,)
                              if day.session_date > days[-1].session_date)
            meta["following_session"] = session_record(subsequent)
            starts = [bar.start for day in days for bar in day.bars(p.query.frequency)]
            return pd.DataFrame({"Date": starts, "AvailableDate": starts,
                "Tradable": True, "PriceLimitLower": None, "PriceLimitUpper": None}), meta
        assert p.query.product is EquityProduct.BARS
        frame = self.frames[p.instrument.symbol, p.query.frequency]
        frame = frame.loc[frame.BarStart.ge(days[0].segments[0].start) & frame.Date.le(days[-1].segments[-1].end)]
        if p.query.completed_through is not None:
            frame = frame.loc[frame.Date.le(p.query.completed_through)]
        meta["acquisition_method"] = "PROVIDER_ADJUSTED"
        return frame.reset_index(drop=True), meta


def generate(regime, seed, pilot=False):
    phi, beta, distortion = SCENARIOS[regime]
    *sessions, following = calendar(pilot)
    price_rng, mu_rng, sector_rng = (np.random.default_rng(s) for s in np.random.SeedSequence(seed).spawn(3))
    market = 0.012 * _student(price_rng, len(sessions))
    shocks = 0.022 * _student(price_rng, len(sessions))
    specific = np.empty_like(shocks)
    last = 0.
    for i, shock in enumerate(shocks):
        last = phi * last + np.sqrt(1 - phi * phi) * shock
        specific[i] = last
    market_gap, market_moves = _parts(price_rng, market)
    id_gap, id_moves = _parts(price_rng, specific)
    mu_moves = beta * market_moves + id_moves
    mu = _prices(price_rng, sessions, 100., beta * market_gap + id_gap, mu_moves)
    sector = _prices(price_rng, sessions, 500., market_gap, market_moves)
    _attach_volume(mu, mu_rng, mu_moves, distortion, 600_000.)
    _attach_volume(sector, sector_rng, market_moves, False, 300_000.)
    frames = {(name, frequency): frame if frequency is BarFrequency.M30 else _daily(frame)
              for name, frame in (("MU", mu), ("SOXX", sector))
              for frequency in (BarFrequency.M30, BarFrequency.DAILY)}
    tag = "pilot" if pilot else "formal"
    return SyntheticPath(regime, seed, SourceRef("synthetic", f"s019-ex059-v1-{tag}-{regime}-{seed}"),
                         tuple(sessions), following, frames)


def providers(paths):
    bindings = {ProviderKey(product, MarketId.US, path.source):
                ProviderBinding(path.source.provider, path.source.revision, path.fetch)
                for path in paths for product in EquityProduct}
    return ProviderConfig(bindings={}, equity_bindings=bindings)
