"""Closed-liquid-phase urease equilibrium model, ported from the lab calculator.

Concentrations are mmol/L except BTB (µmol/L).  The model is a calculation aid,
not a claim of chemical accuracy: pH is an ideal concentration approximation and
gas exchange/activity effects are ignored.
"""
from __future__ import annotations

import math

CONSTANTS = (
    ("pn", "NH₄⁺ / NH₃", 9.25),
    ("pc1", "CO₂* / HCO₃⁻", 6.35),
    ("pc2", "HCO₃⁻ / CO₃²⁻", 10.33),
    ("pp1", "H₃PO₄ / H₂PO₄⁻", 2.16),
    ("pp2", "H₂PO₄⁻ / HPO₄²⁻", 7.21),
    ("pp3", "HPO₄²⁻ / PO₄³⁻", 12.32),
    ("pb", "BTB", 7.2),
    ("phep", "HEPES", 7.48),
    ("pw", "水（pKw）", 14.0),
)

DEFAULTS = {
    "c0": 10.0, "p0": 6.2, "cp": 0.0, "ch": 10.0, "cb": 40.0,
    "mw": 624.38, "n0": 0.0, "d0": 0.0,
    "xmin": 6.0, "xmax": 8.0, "blo": 6.0, "bhi": 7.6,
    **{key: value for key, _, value in CONSTANTS},
}

PARAMETER_KEYS = tuple(DEFAULTS)


def _k(pka):
    return 10.0 ** (-pka)


def species(ph, params):
    """Return the acid/base speciation at pH for the supplied composition."""
    h = _k(ph)
    kn, k1, k2 = _k(params["pn"]), _k(params["pc1"]), _k(params["pc2"])
    kp1, kp2, kp3 = _k(params["pp1"]), _k(params["pp2"]), _k(params["pp3"])
    kb, kh, kw = _k(params["pb"]), _k(params["phep"]), _k(params["pw"])
    d = h * h + k1 * h + k1 * k2
    pd = h ** 3 + kp1 * h * h + kp1 * kp2 * h + kp1 * kp2 * kp3
    return {
        "fN": h / (h + kn),
        "co2": h * h / d,
        "hco3": k1 * h / d,
        "co3": k1 * k2 / d,
        "zC": (k1 * h + 2 * k1 * k2) / d,
        "zP": (kp1 * h * h + 2 * kp1 * kp2 * h + 3 * kp1 * kp2 * kp3) / pd,
        "fB": kb / (h + kb),
        "fH": kh / (h + kh),
        "water": 1000.0 * (kw / h - h),
    }


def calc(ph, params):
    """Invert charge balance at a measured pH and return reaction extent."""
    if not isinstance(ph, (int, float)) or not math.isfinite(ph) or not 0 <= ph <= 14:
        return {"p": ph, "valid": False, "error": "pH 必须在 0–14 内", "alpha": None}
    s = species(ph, params)
    s0 = species(params["p0"], params)
    cb = params["cb"] / 1000.0
    delta = (s["water"] - s0["water"]
             + params["cp"] * (s["zP"] - s0["zP"])
             + cb * (s["fB"] - s0["fB"])
             + params["ch"] * (s["fH"] - s0["fH"])
             + params["d0"] * (s["zC"] - s0["zC"])
             - params["n0"] * (s["fN"] - s0["fN"]))
    den = 2 * s["fN"] - s["zC"]
    raw = float("nan") if abs(den) < 1e-10 else delta / den
    c = 0.0 if abs(raw) < 1e-10 or not math.isfinite(raw) else raw
    total_ammonia = params["n0"] + 2 * c
    dic = params["d0"] + c
    alpha = 100.0 * c / params["c0"] if params["c0"] > 0 else float("nan")
    valid = (math.isfinite(alpha) and -1e-7 <= alpha <= 100 + 1e-7 and den > 0)
    return {
        "p": ph, "c": c, "residual": params["c0"] - c, "alpha": alpha,
        "nh4": total_ammonia * s["fN"], "nh3": total_ammonia * (1 - s["fN"]),
        "co2": dic * s["co2"], "hco3": dic * s["hco3"], "co3": dic * s["co3"],
        "den": den, "valid": bool(valid),
        "error": None if valid else "转化率超出物理区间或电荷平衡无稳定解",
    }


def ph_at(target_alpha, params):
    """Find pH for a target conversion percent, starting at the initial pH."""
    if target_alpha == 0:
        return params["p0"]
    if not 0 < target_alpha <= 100:
        return float("nan")
    previous = params["p0"]
    previous_result = calc(previous, params)
    x = previous + 0.005
    while x <= 14:
        result = calc(x, params)
        if not math.isfinite(result["alpha"]) or result["den"] <= 0:
            break
        if previous_result["alpha"] <= target_alpha <= result["alpha"]:
            low, high = previous, x
            for _ in range(52):
                middle = (low + high) / 2
                if calc(middle, params)["alpha"] < target_alpha:
                    low = middle
                else:
                    high = middle
            return (low + high) / 2
        previous, previous_result, x = x, result, x + 0.005
    return float("nan")


def validate_params(params):
    """Return a list of human-readable validation errors."""
    errors = []
    for key in PARAMETER_KEYS:
        value = params.get(key)
        if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value):
            errors.append(f"{key} 必须是有限数值")
    if errors:
        return errors
    if params["c0"] <= 0:
        errors.append("初始尿素浓度必须大于 0")
    for key in ("cp", "ch", "cb", "n0", "d0"):
        if params[key] < 0:
            errors.append(f"{key} 不能为负")
    if params["mw"] <= 0:
        errors.append("BTB 分子量必须大于 0")
    if not 0 <= params["p0"] <= 14:
        errors.append("初始 pH 必须在 0–14 内")
    if not 0 <= params["blo"] < params["bhi"] <= 14:
        errors.append("BTB 有效区间必须满足 0 ≤ 下限 < 上限 ≤ 14")
    if not 0 <= params["xmin"] < params["xmax"] <= 14:
        errors.append("绘图区间必须满足 0 ≤ 下限 < 上限 ≤ 14")
    for key, label, value in CONSTANTS:
        if not -10 <= params[key] <= 30:
            errors.append(f"{label} pKa 超出 10–30 范围")
    return errors


def curve(params, step=0.02):
    """Return an alpha/pH curve for plotting and export."""
    low, high = params["xmin"], params["xmax"]
    points = []
    count = max(1, round((high - low) / step))
    for index in range(count + 1):
        ph = round(low + (high - low) * index / count, 8)
        result = calc(ph, params)
        points.append({
            "ph": ph, "alpha": result["alpha"] if result["valid"] else None,
            "residual": result["residual"] if result["valid"] else None,
            "nh4": result["nh4"] if result["valid"] else None,
            "hco3": result["hco3"] if result["valid"] else None,
        })
    return points
