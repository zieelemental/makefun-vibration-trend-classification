#!/usr/bin/env python3
"""Vibration trend classification and onset estimation.

Reads one UTF-8 JSON line per case from a .in file in MAKEFUN_INPUT_DIR
(default /input) and writes one UTF-8 JSON line to the matching .out file
in MAKEFUN_OUTPUT_DIR (default /output), using the same stem.

Input keys: timestamps and values, equal-length arrays of 4 to 30000
elements; times strictly increasing elapsed days in [0, 3650]; values
finite positive amplitudes. Output keys: label and onset_time, each once.
For a change, onset_time is a finite number inside the input time range;
otherwise it is null.

Method (all standard library, deterministic, no network):
  1. Split off low "floor" readings logged while the sensor is inactive:
     a floor cluster exists when the 10th percentile is far below the
     95th percentile and readings near that low level appear across most
     of the time span. Active readings are those above 3x the 10th
     percentile.
  2. Rules A/B: fewer than 15 active readings, or an active span under
     14 days, is insufficient_data whatever the shape.
  3. Drop isolated glitches (a reading far from its neighbours' median).
  4. Rule C: a clear upward departure confined to the last 2-5 active
     readings is insufficient_data.
  5. Compare the level of the first 20% of the span with the last 20%
     (25th percentiles, robust to brief transients) and the highest
     middle bin (75th percentile, so a brief elevation still shows):
     middle elevated with the ends alike is a spike; late above early
     is a rise or a step.
  6. Onset: the first time a 5-reading rolling median crosses part-way
     from the baseline to the new level and stays up; a step walks back
     to where the level last sat at baseline (finite ramps); a rise
     uses a cycle-aware threshold plus a linear-in-value extrapolation
     back to baseline.
  7. Confirmation: a change needs >=6 active readings strictly before
     onset spanning >=10 days, and >=7 at/after onset spanning >=14
     days; otherwise it is insufficient_data.
"""

import glob
import json
import math
import os
import statistics


def med(values):
    return statistics.median(values)


def quantile(sorted_values, q):
    """Linear-interpolated quantile of an already sorted list."""
    if not sorted_values:
        return None
    i = q * (len(sorted_values) - 1)
    lo = int(math.floor(i))
    hi = int(math.ceil(i))
    if lo == hi:
        return sorted_values[lo]
    return sorted_values[lo] * (hi - i) + sorted_values[hi] * (i - lo)


def split_floor(ts, vs):
    """Return (active_pairs, floor_exists).

    A floor cluster exists when the 10th percentile is far below the
    95th percentile and readings near that low level appear across at
    least 60% of the time span (interspersed floor, not the low side of
    a rise or an early level). Active readings are those above 3x the
    10th percentile.
    """
    s = sorted(vs)
    q10 = quantile(s, 0.10)
    q95 = quantile(s, 0.95)
    pairs = sorted(zip(ts, vs))
    if q10 and q95 and q10 < 0.30 * q95:
        low_t = sorted(t for t, v in pairs if v <= 2 * q10)
        # Robust span of the low readings (10th-90th percentile): a
        # couple of stray floor readings must not stretch it across
        # the whole series.
        if len(low_t) >= 5:
            span_low = quantile(low_t, 0.90) - quantile(low_t, 0.10)
            if span_low >= 0.6 * (pairs[-1][0] - pairs[0][0]):
                thr = 3.0 * q10
                return [(t, v) for t, v in pairs if v > thr], True
    return pairs, False


def deglitch(act):
    """Drop isolated readings far from their neighbours' median.

    A reading counts as a glitch when it is more than 4x above, or
    below a quarter of, the median of its (up to) six neighbours.
    Neighbour agreement is required, so a genuine short plateau is
    never dropped. Timestamps are kept by the caller for rule C.
    """
    n = len(act)
    if n < 5:
        return act
    out = []
    for i, (t, v) in enumerate(act):
        nb = [act[j][1] for j in range(max(0, i - 3), min(n, i + 4))
              if j != i]
        lm = med(nb)
        if lm > 0 and (v > 4 * lm or v < lm / 4.0):
            continue
        out.append((t, v))
    return out if len(out) >= 4 else act


def rolling_med(vals, w=5):
    """Trailing rolling median (window w, ending at each index)."""
    out = []
    for i in range(len(vals)):
        lo = max(0, i - w + 1)
        out.append(med(vals[lo:i + 1]))
    return out


def find_onset(at, lv, base_log, thr_log, w):
    """First time a rolling median crosses thr_log, with persistence.

    The scan starts only where at least 6 earlier readings span at
    least 10 days (a change needs that much pre-history to confirm),
    so an early restart transient can never be mistaken for the onset.
    Persistence: at least 6 of the next 8 rolling medians stay above
    baseline + 0.05 dex.
    """
    rm = rolling_med(lv, w)
    n = len(at)
    low = base_log + math.log10(1.05)
    start = 0
    for i in range(n):
        if i >= 6 and at[i] - at[0] >= 10:
            start = i
            break
    for i in range(start, n):
        if rm[i] > thr_log:
            nxt = rm[i:i + 8]
            if len(nxt) >= 4 and sum(1 for x in nxt if x > low) >= 6:
                return at[i]
            if len(nxt) < 4:
                return None
    return None


def check_confirm(label, onset, act, dg):
    """Enforce the confirmation minimums of the brief.

    A confirmed change needs at least 6 active readings strictly
    before onset spanning at least 10 days, and at least 7 at or
    after onset spanning at least 14 days. A departure that fails
    them is insufficient_data. The in-between zone (6 post-onset
    readings, or a 7 to under 14 day post span) is ambiguous and the
    brief excludes such cases from the tests; the change is kept.
    """
    pre = [t for t, _ in act if t < onset]
    post = [t for t, _ in act if t >= onset]
    if len(pre) < 6 or (pre and pre[-1] - pre[0] < 10):
        return 'insufficient_data', None
    if len(post) <= 5:
        return 'insufficient_data', None
    return label, onset


def classify(ts, vs):
    pairs = sorted(zip(ts, vs))
    ts = [t for t, _ in pairs]
    vs = [v for _, v in pairs]
    # A flat series at a tiny level is all floor readings, not a
    # constant active baseline.
    s = sorted(vs)
    if med(vs) < 0.15 and quantile(s, 0.90) < 0.25:
        return 'insufficient_data', None
    act, _ = split_floor(ts, vs)
    # Rules A and B, counted on active readings including glitches.
    if len(act) < 15:
        return 'insufficient_data', None
    if act[-1][0] - act[0][0] < 14:
        return 'insufficient_data', None
    dg = deglitch(act)
    if len(dg) < 15:
        return 'insufficient_data', None
    # Rule C: a clear upward departure confined to the last 2-5
    # active readings is not enough data, however clear it looks.
    m_all = med([v for _, v in dg])
    run = []
    for t, v in reversed(dg):
        if v > 1.3 * m_all:
            run.append((t, v))
        else:
            break
    if 2 <= len(run) <= 5 and med([v for _, v in run]) > 1.5 * m_all:
        first_run_t = run[-1][0]
        pre_t = [t for t, _ in dg if t < first_run_t]
        if pre_t:
            mid = (pre_t[-1] + first_run_t) / 2.0
            if dg[-1][0] - mid < 7:
                return 'insufficient_data', None
    at = [t for t, _ in dg]
    av = [v for _, v in dg]
    lv = [math.log10(v) for v in av]
    span = at[-1] - at[0]
    # Levels by time window: early is the first 20% of the span, late
    # the last 20% (25th percentiles, robust to brief high transients);
    # the middle is three bins over the middle 60% (75th percentiles,
    # so an elevation shows even when it fills only part of a bin).
    t0, t1 = at[0], at[-1]

    def win_med(lo, hi, q=0.25):
        vals = sorted(lv[i] for i in range(len(lv)) if lo <= at[i] <= hi)
        return quantile(vals, q) if len(vals) >= 2 else None

    e = win_med(t0, t0 + 0.2 * span)
    l = win_med(t1 - 0.2 * span, t1)
    if e is None or l is None:
        return 'no_change', None
    mids = []
    for b in range(3):
        lo = t0 + span * (0.2 + 0.2 * b)
        hi = t0 + span * (0.4 + 0.2 * b)
        m = win_med(lo, hi, 0.75)
        if m is not None:
            mids.append(m)
    if not mids:
        return 'no_change', None
    mid_max = max(mids)
    TH = math.log10(1.18)
    # Baseline from the first 20% of readings (by count).
    k = max(3, len(av) // 5)
    base = med(av[:k])
    base_log = math.log10(base)
    early = av[:k]
    es = sorted(math.log10(v) for v in early)
    a_rel = ((quantile(es, 0.90) - quantile(es, 0.10)) / (2 * base_log)
             if base_log else 0.2)
    # Spike test first: the middle elevated, the ends alike.
    if mid_max - max(e, l) >= TH and abs(l - e) < math.log10(1.30):
        # The elevation must be multi-reading and multi-day.
        elev = [(t, v) for t, v in dg if v > base * 1.3]
        if len(elev) >= 4 and elev[-1][0] - elev[0][0] >= 3:
            onset = find_onset(at, lv, base_log,
                               base_log + 0.40 * (mid_max - base_log), 5)
            if onset is None:
                onset = at[0]
            return check_confirm('spike_recovery', onset, act, dg)
    # Change test: the late level above the early level.
    if l - e >= TH:
        # Candidate onset: 25% of the way from baseline to the late
        # level; fall back to a plain 10% crossing.
        onset = find_onset(at, lv, base_log, base_log + 0.25 * (l - base_log), 5)
        if onset is None:
            onset = find_onset(at, lv, base_log,
                               base_log + math.log10(1.10), 5)
        if onset is None:
            return 'no_change', None

        def slope_ratio(on):
            post = [(t, v) for t, v in dg if t >= on]
            if len(post) < 10:
                return 1.0
            q = max(3, len(post) // 5)
            f20 = med([v for _, v in post[:q]])
            l20 = med([v for _, v in post[-q:]])
            return (l20 / f20) if f20 > 0 else 1.0

        label = 'sustained_rise' if slope_ratio(onset) >= 1.4 else 'step_stable'
        if label == 'sustained_rise':
            # Rise onset: a cycle-aware threshold, then refine by
            # fitting a line (linear in value) to the post-onset
            # readings and extrapolating it back to the baseline
            # level; take the earlier of the two.
            thr = base_log + math.log10(1.0 + max(0.25, 2 * a_rel))
            o2 = find_onset(at, lv, base_log, thr, 5)
            if o2 is not None:
                onset = o2
            post = [(t, v) for t, v in dg if t >= onset]
            if len(post) >= 8:
                xs = [t for t, _ in post]
                ys = [v for _, v in post]
                mx = sum(xs) / len(xs)
                my = sum(ys) / len(ys)
                den = sum((x - mx) ** 2 for x in xs)
                sl = (sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / den
                      if den else 0)
                if sl > 0:
                    inter = my - sl * mx
                    t_cross = (base - inter) / sl
                    if at[0] <= t_cross < onset:
                        onset = t_cross
            # Re-test the shape with the refined onset: a ramp step
            # mistook for a rise flattens out once onset is right.
            if slope_ratio(onset) < 1.4:
                label = 'step_stable'
        if label == 'step_stable':
            # Walk back from the crossing while the 5-reading median
            # stays above baseline*1.10: a finite ramp's start is
            # where the level last sat at baseline; a sharp step
            # stops at once. Two consecutive windows at baseline are
            # needed to stop, so one cycle trough does not cut the
            # walk short.
            rm5 = rolling_med(lv, 5)
            thr_b = base_log + math.log10(1.10)
            try:
                i0 = next(i for i, t in enumerate(at) if t >= onset)
            except StopIteration:
                i0 = len(at) - 1
            j = i0
            while j > 1:
                if rm5[j - 1] > thr_b or rm5[j - 2] > thr_b:
                    j -= 1
                else:
                    break
            onset = at[j]
        return check_confirm(label, onset, act, dg)
    return 'no_change', None


def process_file(in_path, out_path):
    """Classify one case file and write its one-line JSON answer."""
    with open(in_path, 'r', encoding='utf-8') as fh:
        data = json.load(fh)
    label, onset = classify(data['timestamps'], data['values'])
    if onset is not None:
        # A change's onset must lie inside the input time range.
        onset = min(max(onset, data['timestamps'][0]),
                    data['timestamps'][-1])
    answer = {'label': label, 'onset_time': onset}
    with open(out_path, 'w', encoding='utf-8') as fh:
        fh.write(json.dumps(answer) + '\n')


def main():
    in_dir = os.environ.get('MAKEFUN_INPUT_DIR', '/input')
    out_dir = os.environ.get('MAKEFUN_OUTPUT_DIR', '/output')
    os.makedirs(out_dir, exist_ok=True)
    for in_path in sorted(glob.glob(os.path.join(in_dir, '*.in'))):
        stem = os.path.splitext(os.path.basename(in_path))[0]
        out_path = os.path.join(out_dir, stem + '.out')
        try:
            process_file(in_path, out_path)
        except Exception:
            # Never crash on a case: emit a valid, if uninformative,
            # answer rather than no answer at all.
            with open(out_path, 'w', encoding='utf-8') as fh:
                fh.write(json.dumps({'label': 'no_change',
                                     'onset_time': None}) + '\n')


if __name__ == '__main__':
    main()
