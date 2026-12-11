"""BTB dual-wavelength pH calibration and current-spectrum inversion."""
from __future__ import annotations

import math
import statistics

DEFAULT_WINDOWS = {"short_nm": [445.0, 455.0], "long_nm": [604.0, 610.0]}
# The fixed-slope result from the 2026-12-02 BTB report:
# pH = 7.18648338 + log10(A607 / A450).  y = log10(R), y = a*pH + b.
DEFAULT_COEFFICIENTS = {
    "method": "fixed",
    "slope": 1.0,
    "intercept": -7.18648338,
    "source": "BTB 双峰历史标定（6 组，固定斜率）",
    "ph_min": 5.85,
    "ph_max": 7.40,
}


def _finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _regression(points):
    """Least-squares y = slope*x + intercept for [(x, y), ...]."""
    n = len(points)
    mean_x = sum(x for x, _ in points) / n
    mean_y = sum(y for _, y in points) / n
    variance = sum((x - mean_x) ** 2 for x, _ in points)
    if variance < 1e-15:
        raise ValueError("pH 分布过窄，无法拟合")
    covariance = sum((x - mean_x) * (y - mean_y) for x, y in points)
    slope = covariance / variance
    intercept = mean_y - slope * mean_x
    return slope, intercept


def _predict(coefficients, ph):
    return coefficients["slope"] * ph + coefficients["intercept"]


def _invert(coefficients, y):
    slope = coefficients["slope"]
    if not _finite(slope) or abs(slope) < 1e-12:
        return float("nan")
    return (y - coefficients["intercept"]) / slope


def _stats(rows, coefficients, method):
    ys = []
    for row in rows:
        ph, y = row["ph"], row["y"]
        ys.append((ph, y, _predict(coefficients, ph)))
    sse = sum((y - predicted) ** 2 for _, y, predicted in ys)
    mean_y = sum(y for _, y, _ in ys) / len(ys)
    sst = sum((y - mean_y) ** 2 for _, y, _ in ys)
    errors = [abs(_invert(coefficients, y) - ph) for ph, y, _ in ys]
    return {
        "r2": 1 - sse / sst if sst > 0 else float("nan"),
        "rmse_y": math.sqrt(sse / len(ys)),
        "mae_ph": sum(errors) / len(errors),
        "max_error_ph": max(errors),
    }


def _loocv(rows, method):
    if len(rows) < (3 if method == "free" else 2):
        return float("nan")
    errors = []
    for index, row in enumerate(rows):
        training = [item for position, item in enumerate(rows) if position != index]
        try:
            coefficients = _fit_rows(training, method)
        except ValueError:
            return float("nan")
        predicted = _invert(coefficients, row["y"])
        if not _finite(predicted):
            return float("nan")
        errors.append(abs(predicted - row["ph"]))
    return sum(errors) / len(errors)


def _fit_rows(rows, method):
    if method == "fixed":
        intercept = sum(row["y"] - row["ph"] for row in rows) / len(rows)
        return {"method": method, "slope": 1.0, "intercept": intercept}
    slope, intercept = _regression([(row["ph"], row["y"]) for row in rows])
    if abs(slope) < 1e-9:
        raise ValueError("标定斜率接近零，无法反演 pH")
    return {"method": method, "slope": slope, "intercept": intercept}


def prepare_rows(rows, method="fixed"):
    """Validate calibration rows and turn absorbance into log responses."""
    if not isinstance(rows, list) or not rows:
        raise ValueError("请至少输入一组标定数据")
    prepared = []
    for index, row in enumerate(rows, 1):
        if not isinstance(row, dict):
            raise ValueError(f"第 {index} 行格式无效")
        ph = row.get("ph")
        if not _finite(ph) or not 0 <= ph <= 14:
            raise ValueError(f"第 {index} 行 pH 无效")
        if method == "single":
            value = row.get("a607")
            if not _finite(value) or value <= 0:
                raise ValueError(f"第 {index} 行 A607 必须为正数")
            y = math.log10(value)
        else:
            a450, a607 = row.get("a450"), row.get("a607")
            if not _finite(a450) or not _finite(a607):
                raise ValueError(f"第 {index} 行 A450/A607 无效")
            if a450 == 0 or (a607 / a450) <= 0:
                raise ValueError(f"第 {index} 行 A607/A450 必须为正数")
            y = math.log10(a607 / a450)
        prepared.append({"ph": float(ph), "y": y, "a450": row.get("a450"),
                         "a607": row.get("a607"), "label": row.get("label", "")})
    if len(prepared) < (4 if method == "free" else (2 if method == "fixed" else 2)):
        raise ValueError("固定斜率至少需要 2 个 pH 点；自由斜率至少需要 4 个 pH 点")
    if len({row["ph"] for row in prepared}) < 2:
        raise ValueError("至少需要两个不同 pH 点")
    return prepared


def fit(rows, method="fixed"):
    """Fit the BTB pH model.  method: fixed, free, or single."""
    if method not in ("fixed", "free", "single"):
        raise ValueError("未知标定方法")
    prepared = prepare_rows(rows, method)
    if method == "free" and len(prepared) < 4:
        raise ValueError("自由斜率至少需要 4 个不同 pH 点")
    coefficients = _fit_rows(prepared, method)
    coefficients.update(
        method=method,
        n=len(prepared),
        ph_min=min(row["ph"] for row in prepared),
        ph_max=max(row["ph"] for row in prepared),
        source="当前实验标定",
        loocv_mae_ph=_loocv(prepared, method),
        **_stats(prepared, coefficients, method),
    )
    if method == "single":
        coefficients["intercept"] -= 0  # y is log10(A607); formula is explicit below
    coefficients["equation"] = _equation(coefficients, method)
    coefficients["points"] = [
        {
            "ph": row["ph"],
            "a450": row["a450"],
            "a607": row["a607"],
            "y": row["y"],
            "predicted_ph": _invert(coefficients, row["y"]),
            "residual_ph": _invert(coefficients, row["y"]) - row["ph"],
        }
        for row in prepared
    ]
    return coefficients


def _equation(coefficients, method):
    slope, intercept = coefficients["slope"], coefficients["intercept"]
    sign = "+" if intercept >= 0 else "−"
    offset = f"{sign} {abs(intercept):.6f}"
    if method == "single":
        return f"pH = ({slope:.6f} × log10(A607) {offset})"
    return f"pH = (log10(A607/A450) {offset}) / {slope:.6f}"


def ph_from_ratio(ratio, coefficients):
    if not _finite(ratio) or ratio <= 0:
        return float("nan")
    return _invert(coefficients, math.log10(ratio))


def ratio_from_ph(ph, coefficients):
    return 10 ** _predict(coefficients, ph)


def _median(values):
    usable = [value for value in values if _finite(value)]
    if not usable:
        return float("nan")
    return statistics.median(usable)


def absorbance_metrics(record, coefficients=None, windows=None):
    """Extract A450/A607, ratio and pH from a processed spectrum record.

    The record may be a live ``Spectrometer`` record or a saved capture JSON.
    It must carry ``wavelength_nm`` and dark/reference-corrected absorbance.
    """
    coefficients = coefficients or DEFAULT_COEFFICIENTS
    windows = windows or DEFAULT_WINDOWS
    if not isinstance(record, dict):
        raise ValueError("没有可处理的光谱")
    wavelengths = record.get("wavelength_nm")
    photometry = record.get("photometry") or {}
    absorbance = photometry.get("absorbance")
    if not isinstance(wavelengths, list) or not isinstance(absorbance, list):
        raise ValueError("当前光谱没有波长或吸光度；请先载入波长标定并保存空白 I₀")
    if len(wavelengths) != len(absorbance):
        raise ValueError("波长与吸光度长度不一致")
    short = [a for w, a in zip(wavelengths, absorbance)
             if _finite(w) and windows["short_nm"][0] <= w <= windows["short_nm"][1]]
    long = [a for w, a in zip(wavelengths, absorbance)
            if _finite(w) and windows["long_nm"][0] <= w <= windows["long_nm"][1]]
    if not short or not long:
        raise ValueError("当前波长范围不包含 450 nm 或 607 nm 窗口")
    a450, a607 = _median(short), _median(long)
    ratio = a607 / a450 if _finite(a450) and a450 > 0 else float("nan")
    ph = ph_from_ratio(ratio, coefficients)
    return {
        "a450": a450 if _finite(a450) else None,
        "a607": a607 if _finite(a607) else None,
        "ratio": ratio if _finite(ratio) else None,
        "ph": ph if _finite(ph) else None,
        "short_n": len(short), "long_n": len(long),
        "windows": windows,
        "reference_id": photometry.get("reference_id"),
        "valid": bool(_finite(a450) and _finite(a607) and a450 > 0 and _finite(ph)),
        "message": None if _finite(ph) else "A450 或 A607 无效，无法计算 pH",
    }
