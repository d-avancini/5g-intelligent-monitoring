"""Robust distribution statistics shared by the offline baseline collector (scripts/collect-anomaly-
baseline.py), the rule generator (scripts/generate-anomaly-rules.py) and this service. Kept here, not
duplicated, so a threshold formula and the number that produced it are always computed the same way
(services/README.md: the formula and k must be justified by the data).

Never falls over on the real-world edge cases of the baseline: MAD=0 (constant distribution), too
few samples, NaN/infinite values (filtered out before they arrive here), empty windows.
"""
import math
import statistics


def _percentile(sorted_vals, p):
    if not sorted_vals:
        return None
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    k = (len(sorted_vals) - 1) * p
    f, c = math.floor(k), math.ceil(k)
    if f == c:
        return sorted_vals[int(k)]
    return sorted_vals[f] + (sorted_vals[c] - sorted_vals[f]) * (k - f)


def distribution_stats(values):
    """{sample_count, missing_count, coverage, min, max, median, mad, iqr, p50, p95, p99} of `values`,
    a list that may contain None for a missing/absent sample (never dropped silently -- counted)."""
    present = [v for v in values if v is not None and not (isinstance(v, float) and (math.isnan(v) or math.isinf(v)))]
    missing = len(values) - len(present)
    coverage = (len(present) / len(values)) if values else 0.0
    if not present:
        return {'sample_count': 0, 'missing_count': missing, 'coverage': coverage, 'min': None, 'max': None,
                'median': None, 'mad': None, 'iqr': None, 'p50': None, 'p95': None, 'p99': None}
    s = sorted(present)
    med = statistics.median(s)
    mad = statistics.median([abs(x - med) for x in s])   # 0 for a constant distribution -- a real value, not an error
    p25, p75 = _percentile(s, 0.25), _percentile(s, 0.75)
    return {'sample_count': len(s), 'missing_count': missing, 'coverage': coverage,
            'min': s[0], 'max': s[-1], 'median': med, 'mad': mad,
            'iqr': (p75 - p25) if (p25 is not None and p75 is not None) else None,
            'p50': _percentile(s, 0.50), 'p95': _percentile(s, 0.95), 'p99': _percentile(s, 0.99)}


def upper_threshold(stats, static_floor, k=3.0):
    """services/README.md formula: max(static_floor, median + k*MAD, p99). Every input
    that can legitimately be missing (median/mad/p99 all None on zero real samples) degrades to
    static_floor alone rather than raising -- the caller is expected to also check `uncalibrated` before
    trusting the result as anything but a floor."""
    candidates = [static_floor]
    if stats.get('median') is not None and stats.get('mad') is not None:
        candidates.append(stats['median'] + k * stats['mad'])
    if stats.get('p99') is not None:
        candidates.append(stats['p99'])
    return max(candidates)


MIN_SAMPLES_FOR_CALIBRATION = 20


def is_calibrated(stats, minimum_samples=MIN_SAMPLES_FOR_CALIBRATION):
    return stats.get('sample_count', 0) >= minimum_samples
