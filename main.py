"""0/1 knapsack batch solver.

Reads /input/<id>.in, writes /output/<id>.out (falls back to ./input and
./output when /input does not exist, for local testing only).

Per case, after dropping unusable items (weight > W or value == 0):
  * if every usable item fits, the answer is the total value;
  * otherwise the cheapest exact method is picked among
      - DP over capacities   (cost ~ n * min(W, total weight))
      - DP over values       (cost ~ n * total value)
      - meet in the middle   (cost ~ 2 ** (n / 2), only for n <= 30)

The two DPs run on a packed big integer for large tables: every table
cell is one fixed-width field of a single Python int, with a guard bit
per field, so one item update is a handful of C-level bigint shifts,
adds and masks instead of a Python loop over the row (a SWAR trick).
Small tables use plain list comprehensions, which are faster there.

For small capacities many items share a weight; then only the best
floor(W / w) values of each weight can ever be taken, which shrinks n
before the capacity DP runs.

Identical (weight, value) pairs are first merged into binary-split
bundles (k copies become bundles of 1, 2, 4, ... copies), which keeps
every reachable (weight, value) pair intact while shrinking n whenever
duplicates are common.
"""

import os
from bisect import bisect_right


# ---------------------------------------------------------------- plain DPs

def _dp_capacity_list(items, cap):
    dp = [0] * (cap + 1)
    for w, v in items:
        if w > cap:
            continue
        src = dp[: cap + 1 - w]
        dp[w:] = [max(a, b + v) for a, b in zip(dp[w:], src)]
    return dp[cap]


def _dp_value_list(items, total_value, limit):
    inf = limit + 1 + 10**18
    dp = [inf] * (total_value + 1)
    dp[0] = 0
    for w, v in items:
        src = dp[: total_value + 1 - v]
        dp[v:] = [min(a, b + w) for a, b in zip(dp[v:], src)]
    for val in range(total_value, 0, -1):
        if dp[val] <= limit:
            return val
    return 0


# ---------------------------------------------------------------- SWAR DPs
# Field layout: cell i occupies bits [i*F, (i+1)*F) of one int.  The top
# bit of each field is a guard bit and stays 0 in stored values.  For two
# packed rows A, B:  t = (A | GUARDS) - B  keeps a field's guard bit set
# exactly when A >= B in that field (no borrow escapes a field, because
# A + guard - B lies in [1, 2*guard] when every field is < guard).
# Expanding those guard bits into full-field masks gives a per-field max
# (or, with the operands swapped, a per-field min) in a few bigint ops:
# the selector bit of each chosen field (its guard bit shifted down to
# the field's low bit) times (2**F - 1) paints exactly that field's
# bits, and the painted blocks of neighbouring fields never overlap.

def _expand(guard_bits, field_bits, field_mask):
    return (guard_bits >> (field_bits - 1)) * field_mask


def _dp_capacity_swar(items, cap, total_v):
    F = total_v.bit_length() + 2
    field_mask = (1 << F) - 1
    mask_all = (1 << ((cap + 1) * F)) - 1
    ones = mask_all // field_mask
    guard = ones << (F - 1)
    dp = 0
    for w, v in items:
        if w > cap:
            continue
        shift = w * F
        cand = ((dp << shift) + v * ones) & mask_all
        cand &= mask_all ^ ((1 << shift) - 1)  # cells below w keep dp
        t = (dp | guard) - cand
        m = _expand(t & guard, F, field_mask)
        dp = (dp & m) | (cand & (mask_all ^ m))
    return (dp >> (cap * F)) & field_mask


def _dp_value_swar(items, total_v, limit, total_w, max_w):
    # Cell = minimum weight achieving that exact value; INF marks
    # unreachable cells.  INF + any single item weight still fits a
    # field, so unreachable cells never carry into a neighbour.
    F = total_w.bit_length() + 2
    inf = (1 << (F - 1)) - 1 - max_w
    field_mask = (1 << F) - 1
    mask_all = (1 << ((total_v + 1) * F)) - 1
    ones = mask_all // field_mask
    guard = ones << (F - 1)
    inf_ones = inf * ones
    dp = inf_ones & (mask_all ^ field_mask)  # cell 0 := weight 0
    for w, v in items:
        shift = v * F
        cand = ((dp << shift) + w * ones) & mask_all
        cand &= mask_all ^ ((1 << shift) - 1)
        cand |= inf_ones & ((1 << shift) - 1)  # cells below v keep dp
        t = (cand | guard) - dp
        m = _expand(t & guard, F, field_mask)
        dp = (dp & m) | (cand & (mask_all ^ m))
    # Highest value whose minimum weight fits: per field, the guard bit
    # of (limit | guard) - dp survives exactly when dp <= limit there.
    t = ((limit * ones) | guard) - dp
    good = t & guard
    if not good:
        return 0
    top_bit = good.bit_length() - 1  # a guard bit: index*F + F - 1
    return (top_bit - (F - 1)) // F


# ---------------------------------------------------------------- MITM

def _subsets(items, limit):
    subs = [(0, 0)]
    for w, v in items:
        subs += [(sw + w, sv + v) for sw, sv in subs if sw + w <= limit]
    return subs


def _mitm(items, limit):
    half = len(items) // 2
    left = _subsets(items[:half], limit)
    right = _subsets(items[half:], limit)
    left.sort()
    # Pareto frontier of the left half: weights ascending, values
    # strictly increasing (best value at or below each listed weight).
    lw = []
    lv = []
    best = -1
    for sw, sv in left:
        if sv > best:
            lw.append(sw)
            lv.append(sv)
            best = sv
    ans = 0
    for sw, sv in right:
        i = bisect_right(lw, limit - sw) - 1
        cand = sv + lv[i]
        if cand > ans:
            ans = cand
    return ans


# ---------------------------------------------------------------- dispatch

def _group_by_weight(items, cap):
    """Keep, per distinct weight w, only the cap//w highest values."""
    groups = {}
    for w, v in items:
        lst = groups.get(w)
        if lst is None:
            groups[w] = [v]
        else:
            lst.append(v)
    out = []
    for w, vals in groups.items():
        keep = cap // w
        if len(vals) > keep:
            vals.sort(reverse=True)
            del vals[keep:]
        out.extend((w, v) for v in vals)
    return out


def _compress_duplicates(items):
    """Merge identical (weight, value) pairs into binary-split bundles.

    k copies of (w, v) become items (c*w, c*v) for bundle sizes c of
    1, 2, 4, ... plus the remainder; every count 0..k is a sum of a
    subcollection of those sizes, so the set of reachable (weight,
    value) pairs — and hence the optimum — is unchanged, while n
    shrinks.  Total weight and total value are preserved.
    """
    counts = {}
    for wv in items:
        counts[wv] = counts.get(wv, 0) + 1
    if len(counts) == len(items):
        return items
    out = []
    for (w, v), k in counts.items():
        take = 1
        while k:
            c = take if take < k else k
            out.append((w * c, v * c))
            k -= c
            take <<= 1
    return out


def _solve_case(items, total_w, total_v, cap_limit):
    if not items:
        return 0
    if total_w <= cap_limit:
        return total_v
    items = _compress_duplicates(items)
    n = len(items)
    eff_cap = cap_limit if cap_limit < total_w else total_w
    cap_cells = n * (eff_cap + 1)
    val_cells = n * (total_v + 1)
    cheapest = cap_cells if cap_cells < val_cells else val_cells
    if n <= 30:
        # Subset enumeration costs roughly 2 ** (n/2) tuple operations,
        # each several times pricier than one DP cell update.
        mitm_cost = (1 << (n // 2 + 1)) * 6
        if mitm_cost <= cheapest:
            return _mitm(items, cap_limit)
    if cap_cells <= val_cells:
        if eff_cap <= 5000 and n > eff_cap:
            items = _group_by_weight(items, eff_cap)
            total_v = sum(v for _, v in items)
        if cap_cells >= 8192:
            return _dp_capacity_swar(items, eff_cap, total_v)
        return _dp_capacity_list(items, eff_cap)
    if val_cells >= 8192:
        max_w = max(w for w, _ in items)
        return _dp_value_swar(items, total_v, cap_limit, total_w, max_w)
    return _dp_value_list(items, total_v, cap_limit)


def main():
    if os.path.isdir("/input"):
        in_dir = "/input"
        out_dir = "/output"
    else:
        in_dir = "input"
        out_dir = "output"
    names = os.listdir(in_dir)
    name = None
    for cand in names:
        if cand.endswith(".in"):
            name = cand
            break
    if name is None:
        name = names[0]
    test_id = name[:-3] if name.endswith(".in") else name
    with open(os.path.join(in_dir, name), "rb") as fh:
        data = fh.read()
    nums = list(map(int, data.split()))
    pos = 0
    t = nums[pos]
    pos += 1
    answers = []
    append = answers.append
    for _ in range(t):
        n_items = nums[pos]
        cap_limit = nums[pos + 1]
        pos += 2
        items = []
        iappend = items.append
        total_w = 0
        total_v = 0
        for _ in range(n_items):
            w = nums[pos]
            v = nums[pos + 1]
            pos += 2
            if v and w <= cap_limit:
                iappend((w, v))
                total_w += w
                total_v += v
        append(str(_solve_case(items, total_w, total_v, cap_limit)))
    os.makedirs(out_dir, exist_ok=True)
    out_path = os.path.join(out_dir, test_id + ".out")
    with open(out_path, "w", newline="\n") as fh:
        fh.write("\n".join(answers))
        fh.write("\n")
    os.chmod(out_path, 0o644)


if __name__ == "__main__":
    main()
