"""Read point-in-time slices from a verified, ordered equity bar asset."""
from dataclasses import dataclass
from copy import deepcopy
from hashlib import sha256
from itertools import chain

import pandas as pd
from numpy import dtype
from pandas.core.util.hashing import combine_hash_arrays


def indexable_bar_dtype(kind):
    return isinstance(kind, pd.DatetimeTZDtype) or (isinstance(kind, dtype) and kind.kind in "biuf")


class _EquityBarFrame(pd.DataFrame):
    """Keep pandas semantics, with column-wise boxing for ordinary bar records."""

    @property
    def _constructor(self):
        return _EquityBarFrame

    def _constructor_from_mgr(self, mgr, axes):
        return self._from_mgr(mgr, axes)

    def to_dict(self, orient="dict", *, into=dict, index=True):
        if orient == "records" and into is dict and index is True and self.columns.is_unique:
            columns = []
            for values in self._iter_column_arrays():
                if not indexable_bar_dtype(values.dtype):
                    break
                columns.append(values.tolist())
            else:
                names = self.columns.tolist()
                return [dict(zip(names, row, strict=True)) for row in zip(*columns, strict=True)]
        return super().to_dict(orient=orient, into=into, index=index)


@dataclass(frozen=True, slots=True)
class PreparedBarSlice:
    """Read-only host slice. The strategy runtime takes a defensive frame copy."""
    dataframe: pd.DataFrame
    content_sha256: str
    first: str
    last: str
    source_end: pd.Timestamp
    available_end: pd.Timestamp


class PreparedBarSlices:
    """Reuse the date index and per-column hashing work across equity windows."""

    def __init__(self, stored, frame_schema):
        self.frame = _EquityBarFrame(stored.dataframe, copy=False)
        self.frame.attrs = deepcopy(stored.dataframe.attrs)
        self.dates = pd.DatetimeIndex(self.frame["Date"])
        self.availability = pd.DatetimeIndex(self.frame["AvailableDate"])
        self.ordered_availability = self.availability.is_monotonic_increasing
        self.columns = tuple(pd.util.hash_pandas_object(column, index=False).to_numpy()
                             for _, column in self.frame.items())
        self.range_index_hashes = pd.util.hash_pandas_object(pd.RangeIndex(len(self.frame))).to_numpy()
        self.schema = frame_schema(self.frame.iloc[:0].reset_index(drop=True))
        self._last = None

    def read(self, start, end, cutoff):
        if cutoff is not None:
            right = self.dates.searchsorted(cutoff, side="right")
            if not right or self.dates[right - 1] != cutoff:
                return None
            end = min(end, cutoff)
        first = self.dates.searchsorted(start, side="left")
        last = self.dates.searchsorted(end, side="right")
        if first == last:
            return None
        bounds = (first, last)
        cached = self._last
        if cached is not None and cached[0] == bounds:
            return cached[1]
        hashes = chain((column[first:last] for column in self.columns),
                       (self.range_index_hashes[:last-first],))
        values = combine_hash_arrays(hashes, len(self.columns) + 1)
        digest = sha256(self.schema)
        digest.update(values.tobytes())
        frame = self.frame.iloc[first:last]
        frame.index = pd.RangeIndex(last-first)
        final = self.dates[last - 1]
        available = self.availability[last - 1] if self.ordered_availability else self.availability[first:last].max()
        result = PreparedBarSlice(frame, digest.hexdigest(), self.dates[first].isoformat(), final.isoformat(),
                                  final, available)
        self._last = (bounds, result)
        return result
