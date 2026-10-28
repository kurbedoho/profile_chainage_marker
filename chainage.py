# -*- coding: utf-8 -*-
"""Chainage point calculation along profile lines."""

from qgis.core import (
    QgsFeature,
    QgsGeometry,
    QgsLineString,
    QgsMultiLineString,
    QgsPointXY,
    QgsWkbTypes,
)


def as_single_line(geometry):
    """Return one line (longest part for multipart)."""
    if geometry is None or geometry.isEmpty():
        return None

    geom = QgsGeometry(geometry)
    if QgsWkbTypes.isMultiType(geom.wkbType()):
        parts = geom.asGeometryCollection()
        best = None
        best_len = -1.0
        for part in parts:
            if part.type() != QgsWkbTypes.GeometryType.LineGeometry:
                continue
            length = part.length()
            if length > best_len:
                best_len = length
                best = part
        return QgsGeometry(best) if best is not None else None

    if geom.type() != QgsWkbTypes.GeometryType.LineGeometry:
        return None
    return geom


def reversed_line(geometry):
    """Reverse line without modifying the source feature."""
    geom = as_single_line(geometry)
    if geom is None:
        return QgsGeometry()

    engine = geom.constGet().clone()
    if isinstance(engine, QgsLineString):
        return QgsGeometry(engine.reversed())
    if isinstance(engine, QgsMultiLineString) and engine.numGeometries() > 0:
        line = engine.geometryN(0)
        if isinstance(line, QgsLineString):
            return QgsGeometry(line.reversed())

    pts = geom.asPolyline()
    if not pts:
        multi = geom.asMultiPolyline()
        if not multi:
            return QgsGeometry(geom)
        pts = multi[0]
    pts = list(reversed(pts))
    return QgsGeometry.fromPolylineXY(pts)


def direction_endpoints(geometry, reverse: bool):
    """Start/end points with optional reverse."""
    geom = as_single_line(geometry)
    if geom is None:
        return None, None
    if reverse:
        geom = reversed_line(geom)
    polyline = geom.asPolyline()
    if len(polyline) < 2:
        multi = geom.asMultiPolyline()
        if not multi or len(multi[0]) < 2:
            return None, None
        polyline = multi[0]
    return QgsPointXY(polyline[0]), QgsPointXY(polyline[-1])


def _polyline_vertices(geom: QgsGeometry):
    pts = geom.asPolyline()
    if pts:
        return list(pts)
    multi = geom.asMultiPolyline()
    if multi:
        return list(multi[0])
    return []


def step_decimal_places(step: float) -> int:
    """
    Decimal places implied by step.
    100 → 0, 0.5 → 1, 0.25 → 2.
    """
    if step is None or step <= 0:
        return 0
    text = f"{float(step):.10f}".rstrip("0").rstrip(".")
    if "." not in text:
        return 0
    return len(text.split(".", 1)[1])


def round_mark(value: float, step: float) -> float:
    """Round mark value to the precision of step."""
    return round(float(value), step_decimal_places(step))


def mark_values(start_mark: float, step: float, length_mark: float):
    """Mark labels from start to start+length; end always included; rounded by step."""
    start_mark = float(start_mark)
    end_mark = start_mark + float(length_mark)
    if length_mark <= 0:
        return [round_mark(start_mark, step), round_mark(end_mark, step)]

    if step <= 0 or length_mark <= step:
        return [round_mark(start_mark, step), round_mark(end_mark, step)]

    values = []
    current = start_mark
    max_points = int(length_mark / step) + 3
    for _ in range(max_points):
        if current >= end_mark - 1e-9:
            break
        values.append(round_mark(current, step))
        current += step

    if not values:
        values = [round_mark(start_mark, step)]
    end_rounded = round_mark(end_mark, step)
    if abs(values[-1] - end_rounded) > 1e-9:
        values.append(end_rounded)
    else:
        values[-1] = end_rounded
    return values


def _mark_from_fraction(start_mark: float, length_mark: float, fraction: float) -> float:
    fraction = max(0.0, min(1.0, fraction))
    if length_mark > 0:
        return start_mark + fraction * length_mark
    return start_mark if fraction < 0.5 else start_mark + length_mark


def _merge_mark_stations(stations, tol_fraction: float):
    """Merge close stations: [(fraction, mark), ...], sorted by fraction."""
    if not stations:
        return []
    stations = sorted(stations, key=lambda x: x[0])
    merged = [stations[0]]
    for frac, mark in stations[1:]:
        prev_frac, _prev_mark = merged[-1]
        if abs(frac - prev_frac) <= tol_fraction:
            # keep existing (usually step mark) when bend coincides
            continue
        merged.append((frac, mark))
    return merged


def bend_stations(
    geom: QgsGeometry,
    real_length: float,
    start_mark: float,
    length_mark: float,
    step: float,
):
    """
    Intermediate vertices (bends) with marks scaled to
    [start_mark, start_mark + length_mark] by length fraction.
    """
    verts = _polyline_vertices(geom)
    if len(verts) < 3 or real_length <= 0:
        return []

    stations = []
    for pt in verts[1:-1]:
        dist = geom.lineLocatePoint(QgsGeometry.fromPointXY(QgsPointXY(pt)))
        if dist < 0:
            continue
        fraction = dist / real_length
        if fraction <= 1e-9 or fraction >= 1.0 - 1e-9:
            continue
        mark = round_mark(
            _mark_from_fraction(start_mark, length_mark, fraction),
            step,
        )
        stations.append((fraction, mark))
    return stations


def build_point_features(
    geometry,
    reverse: bool,
    step: float,
    length_mark: float,
    start_mark: float,
    profile_id,
    fields,
    include_bends: bool = False,
):
    """
    Create point features along the line.
    Labels use mark length scale; coordinates use real length.
    """
    geom = as_single_line(geometry)
    if geom is None:
        return []

    if reverse:
        geom = reversed_line(geom)

    real_length = geom.length()
    if real_length <= 0:
        return []

    stations = []
    marks = mark_values(start_mark, step, length_mark)
    for mark in marks:
        if length_mark > 0:
            fraction = (mark - start_mark) / length_mark
        else:
            fraction = 0.0 if mark == start_mark else 1.0
        fraction = max(0.0, min(1.0, fraction))
        stations.append((fraction, mark))

    if include_bends:
        stations.extend(
            bend_stations(geom, real_length, start_mark, length_mark, step)
        )

    stations = _merge_mark_stations(stations, tol_fraction=1e-9)

    features = []
    for seq, (fraction, mark) in enumerate(stations):
        point_geom = geom.interpolate(fraction * real_length)
        if point_geom is None or point_geom.isEmpty():
            continue

        feat = QgsFeature(fields)
        feat.setGeometry(point_geom)
        feat.setAttribute("profile_id", profile_id)
        feat.setAttribute("mark", mark)
        feat.setAttribute("seq", seq)
        features.append(feat)
    return features
