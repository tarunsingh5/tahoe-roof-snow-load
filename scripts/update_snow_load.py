#!/usr/bin/env python3
"""Daily Tahoe Roof Snow Load ETL, email reporter, and reply/reset processor.

Public-repo safety invariant:
- Never write street addresses, APN numbers, email addresses, OAuth tokens,
  raw email bodies, vendor names/quotes, or personal roof photos to data.json,
  state.json, or stdout logs.
"""

from __future__ import annotations

import argparse
import base64
import email
from email import policy
from email.message import EmailMessage
from email.utils import parseaddr, parsedate_to_datetime
import html as html_lib
import imaplib
import json
import os
from pathlib import Path
import re
import smtplib
import sys
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup
from dateutil import parser as dateutil_parser
import requests

PACIFIC_TZ = ZoneInfo("America/Los_Angeles")
USER_AGENT = "tahoe-roof-snow-load/1.0 (+https://github.com/tarunsingh5/tahoe-roof-snow-load)"

# Meyers basin floor (~6,300 ft)
LAT = 38.855
LON = -120.014
ELEV_M = 1920

# Structural & physics parameters
PSF_PER_IN_WATER = 5.2
DESIGN_PG = 150.0
DESIGN_PF = 105.0
MONITOR_THRESHOLD = 40.0
CLEAR_THRESHOLD = 55.0
DEFAULT_FOOTPRINT = 1850
RAIN_MELT_COEFF = 0.007  # in SWE per in rain per deg F above 32 F (USACE advective rain melt)
HISTORY_MAX_ENTRIES = 200

SCENARIOS: dict[str, dict[str, float]] = {
    "pitched": {"snow": 0.90, "rain": 0.75, "sponge_cap": 0.35},
    "flat": {"snow": 1.00, "rain": 0.80, "sponge_cap": 0.45},
}

DEFAULT_STATIONS_META: list[dict[str, Any]] = [
    {"id": "FLFC1", "name": "Fallen Leaf Lake", "elev": "6,260 ft", "note": "Closest match to Meyers (~6,300 ft) — baseline used", "highlight": True},
    {"id": "THOC1", "name": "Tahoe City Cross", "elev": "6,791 ft", "note": "North shore, ~500 ft higher", "highlight": False},
    {"id": "HGNC1", "name": "Hagan's Meadow SNOTEL", "elev": "7,792 ft", "note": "South shore upper basin", "highlight": False},
    {"id": "HVNC1", "name": "Heavenly Valley SNOTEL", "elev": "8,573 ft", "note": "Upper mountain benchmark", "highlight": False},
    {"id": "ECOC1", "name": "Echo Peak", "elev": "7,651 ft", "note": "Sierra crest wind-loaded zone", "highlight": False},
]

NOHRSC_URL = "https://www.nohrsc.noaa.gov/nsa/reports.html?region=Sierra_Nevada&var=swe&units=e&sort=value&filter=0"
KTVL_CLI_URL = "https://forecast.weather.gov/product.php?site=NWS&product=CLI&issuedby=TVL"
NWS_ALERTS_URL = f"https://api.weather.gov/alerts/active?point={LAT},{LON}"
OPEN_METEO_URL = (
    "https://api.open-meteo.com/v1/forecast"
    f"?latitude={LAT}&longitude={LON}&elevation={ELEV_M}"
    "&past_days=3&forecast_days=11"
    "&daily=temperature_2m_max,temperature_2m_min,precipitation_sum,rain_sum,snowfall_sum,weather_code"
    "&hourly=freezing_level_height,temperature_2m,precipitation,rain,snowfall,shortwave_radiation"
    "&temperature_unit=fahrenheit&precipitation_unit=inch"
    "&timezone=America%2FLos_Angeles"
)

EMAIL_SUBJECT_PREFIX = "Tahoe Roof Snow Load Report"
REPORT_FOOTER_TEXT = (
    "Reply to this email with a roof photo to refine depth, drifting, or ice-dam estimates, "
    "or reply with the date/time snow removal occurred to reset the baseline load."
)
ENGINEERING_DISCLAIMER = (
    "This is a meteorological estimate, not a structural inspection. Actual loads vary with "
    "wind drifting, valleys, attic heat loss, shading, and ice dams. Verify exact engineered "
    "ratings against the 2004 El Dorado County permitted truss plans."
)

RESET_KEYWORDS_RE = re.compile(
    r"\b("
    r"roof\s+(?:was\s+)?(?:cleared|cleaned|shoveled|raked|swept)|"
    r"snow\s+(?:was\s+)?(?:removed|cleared|shoveled|raked)|"
    r"snow\s+removal(?:\s+occurred|\s+done|\s+complete|\s+completed)?|"
    r"cleared\s+(?:the\s+)?roof|"
    r"shoveled\s+(?:the\s+)?roof|"
    r"raked\s+(?:the\s+)?roof|"
    r"reset\s+(?:the\s+)?(?:baseline|load)"
    r")\b",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# Physics & classification
# ---------------------------------------------------------------------------

def classify_status(psf: float) -> str:
    if psf >= CLEAR_THRESHOLD:
        return "CLEAR ROOF"
    if psf >= MONITOR_THRESHOLD:
        return "MONITOR"
    return "SAFE"


def compute_day_melt_swe(
    hours: list[dict[str, Any]],
    hi_f: float,
    lo_f: float,
    snow_swe_in: float,
    rain_in: float,
    mode: str = "pitched",
) -> float:
    """Estimate conservative daily roof snowmelt (in inches of SWE).

    Combines:
    - Sensible temperature-index melt (T > 32 F)
    - Solar radiation melt (shortwave > 80 W/m^2 and T > 24 F)
    - Heated-roof basal / attic melt (pitched only, T >= 28 F)
    - Warm-rain advective contact melt (0.007 in SWE / in rain / deg F > 32 F)
    Applies conservative scaling on heavy storm/ROS days (avoids double-counting
    pack absorption) and chilly freeze-thaw days (cold-eave icicle refreeze).
    Warm-rain advective melt is added after scaling because liquid contact melt
    is not blocked by cloud cover.
    """
    is_pitched = mode == "pitched"
    k_t = 0.06 if is_pitched else 0.04
    k_sw = 0.000028 if is_pitched else 0.000018
    basal_hr = (0.025 / 24.0) if is_pitched else 0.0

    m_temp = 0.0
    m_solar = 0.0
    m_basal = 0.0
    m_rain = 0.0
    for h in hours:
        t = h.get("temp_f")
        if t is None:
            continue
        sw = float(h.get("sw") or 0.0)
        h_rain = float(h.get("rain") or 0.0)
        if t > 32.0:
            m_temp += k_t * (t - 32.0) / 24.0
            if h_rain > 0.0:
                m_rain += RAIN_MELT_COEFF * h_rain * (t - 32.0)
        if sw > 80.0 and t > 24.0:
            temp_scale = min(1.0, max(0.0, (t - 24.0) / 8.0))
            m_solar += k_sw * sw * temp_scale
        if t >= 28.0:
            m_basal += basal_hr

    total = m_temp + m_solar + m_basal
    if rain_in >= 0.25 or snow_swe_in >= 0.40:
        total *= 0.35
    elif lo_f < 20.0 and hi_f < 35.0:
        total *= 0.65
    total += m_rain
    return round(max(0.0, total), 4)


def compute_series(
    forecast_days: list[dict[str, Any]],
    base_swe_flat: float,
    mode: str,
    footprint_sqft: int = DEFAULT_FOOTPRINT,
    base_psf_override: float | None = None,
    include_melt: bool = True,
) -> list[dict[str, Any]]:
    if mode not in SCENARIOS:
        raise ValueError(f"Unknown scenario mode: {mode}")
    snow_factor = SCENARIOS[mode]["snow"]
    rain_ret = SCENARIOS[mode]["rain"]
    sponge_cap = SCENARIOS[mode]["sponge_cap"]
    melt_key = "meltSweFlat" if mode == "flat" else "meltSwePitched"

    if base_psf_override is not None:
        solid_swe = base_psf_override / PSF_PER_IN_WATER
    else:
        solid_swe = base_swe_flat * snow_factor
    liquid_swe = 0.0

    results: list[dict[str, Any]] = []
    for d in forecast_days:
        snow = float(d.get("snow", 0.0))
        rain = float(d.get("rain", 0.0))
        slr = max(1.0, float(d.get("slr", 10.0)))
        lo_f = float(d.get("lo", 20.0))

        snow_swe = (snow / slr) * snow_factor
        solid_swe += snow_swe

        raw_rain_swe = rain * rain_ret
        headroom = max(0.0, solid_swe * sponge_cap - liquid_swe)
        rain_swe = min(raw_rain_swe, headroom)
        liquid_swe += rain_swe
        rain_capped = (raw_rain_swe - rain_swe) > 0.01

        added_swe = snow_swe + rain_swe
        pre_melt_swe = solid_swe + liquid_swe
        pot_melt_swe = max(0.0, float(d.get(melt_key, 0.0) or 0.0)) if include_melt else 0.0
        act_melt = min(pre_melt_swe, pot_melt_swe)
        solid_melt = min(solid_swe, act_melt)
        solid_swe -= solid_melt
        liquid_swe = max(0.0, liquid_swe - (act_melt - solid_melt))
        liquid_swe = min(liquid_swe, solid_swe * sponge_cap)
        actual_melt_swe = max(0.0, pre_melt_swe - (solid_swe + liquid_swe))

        if lo_f <= 26.0:
            solid_swe += liquid_swe
            liquid_swe = 0.0
        elif lo_f <= 30.0:
            refrozen = liquid_swe * 0.5
            solid_swe += refrozen
            liquid_swe -= refrozen

        cum_swe = max(0.0, solid_swe + liquid_swe)
        added_psf = added_swe * PSF_PER_IN_WATER
        melt_psf = actual_melt_swe * PSF_PER_IN_WATER
        net_psf = added_psf - melt_psf
        cum_psf = cum_swe * PSF_PER_IN_WATER
        pct_pf = (cum_psf / DESIGN_PF) * 100.0
        total_lbs = round(cum_psf * footprint_sqft)
        results.append(
            {
                **d,
                "addedSwe": round(added_swe, 4),
                "addedPsf": round(added_psf, 4),
                "meltSwe": round(actual_melt_swe, 4),
                "meltPsf": round(melt_psf, 4),
                "netPsf": round(net_psf, 4),
                "cumPsf": round(cum_psf, 4),
                "pctPf": round(pct_pf, 4),
                "totalLbs": total_lbs,
                "rainKeptIn": round(rain_swe, 3),
                "rainRunoffIn": round(max(0.0, rain - rain_swe), 3),
                "rainCapped": rain_capped,
                "status": classify_status(cum_psf),
            }
        )
    return results


def build_summary(
    forecast_days: list[dict[str, Any]],
    base_swe_flat: float,
    footprint_sqft: int = DEFAULT_FOOTPRINT,
    base_psf_override: float | None = None,
) -> dict[str, Any]:
    total_snow = round(sum(float(d.get("snow", 0.0)) for d in forecast_days), 2)
    total_rain = round(sum(float(d.get("rain", 0.0)) for d in forecast_days), 2)
    ros_days = sum(1 for d in forecast_days if d.get("ros"))
    peak_rain_day = max(forecast_days, key=lambda d: float(d.get("rain", 0.0))) if forecast_days else None

    summary: dict[str, Any] = {
        "total_snow_in": total_snow,
        "total_rain_in": total_rain,
        "ros_days": ros_days,
        "peak_rain_in": round(float(peak_rain_day["rain"]), 2) if peak_rain_day else 0.0,
        "peak_rain_label": peak_rain_day["label"] if (peak_rain_day and float(peak_rain_day["rain"]) > 0) else None,
    }
    for mode in ("pitched", "flat"):
        series = compute_series(forecast_days, base_swe_flat, mode, footprint_sqft, base_psf_override, include_melt=True)
        no_melt_series = compute_series(forecast_days, base_swe_flat, mode, footprint_sqft, base_psf_override, include_melt=False)
        now_swe = (base_psf_override / PSF_PER_IN_WATER) if base_psf_override is not None else (base_swe_flat * SCENARIOS[mode]["snow"])
        now_psf = max(0.0, now_swe * PSF_PER_IN_WATER)
        now_pct_pf = (now_psf / DESIGN_PF) * 100.0
        now_lbs = round(now_psf * footprint_sqft)
        now_status = classify_status(now_psf)
        eod = series[0]
        peak = max(series, key=lambda x: x["cumPsf"])
        peak_no_melt = max(no_melt_series, key=lambda x: x["cumPsf"])
        total_melt_psf = round(sum(x["meltPsf"] for x in series), 1)
        summary[mode] = {
            "current_psf": round(now_psf, 1),
            "current_pct_pf": round(now_pct_pf, 1),
            "current_lbs": now_lbs,
            "current_status": now_status,
            "today_eod_psf": round(eod["cumPsf"], 1),
            "today_eod_status": eod["status"],
            "peak_psf": round(peak["cumPsf"], 1),
            "peak_pct_pf": round(peak["pctPf"], 1),
            "peak_lbs": peak["totalLbs"],
            "peak_status": peak["status"],
            "peak_label": peak["label"],
            "peak_date": peak["date"],
            "peak_psf_no_melt": round(peak_no_melt["cumPsf"], 1),
            "peak_status_no_melt": peak_no_melt["status"],
            "total_melt_psf": total_melt_psf,
        }
    return summary


# ---------------------------------------------------------------------------
# Seasonal gate
# ---------------------------------------------------------------------------

def should_run_for_season(
    now_pacific: datetime,
    forecast_days: list[dict[str, Any]],
    force_season: bool = False,
) -> tuple[bool, str]:
    if force_season:
        return True, "Forced run (--force-season)"
    if now_pacific.month in (11, 12, 1, 2, 3, 4):
        return True, "Active snow season (Nov 1 – Apr 30)"
    total_snow = sum(float(d.get("snow", 0.0)) for d in forecast_days)
    if total_snow >= 1.0:
        return True, f"Off-season accumulating snowstorm override ({total_snow:.1f}\" forecast)"
    return False, f"Off-season (May 1 – Oct 31) — no accumulating snowstorm forecast ({total_snow:.1f}\" total)"


# ---------------------------------------------------------------------------
# Live weather fetchers & parsers
# ---------------------------------------------------------------------------

def parse_nohrsc_html(html_text: str) -> tuple[list[dict[str, Any]], str | None]:
    """Parse NOHRSC Sierra Nevada SWE report HTML table."""
    soup = BeautifulSoup(html_text, "html.parser")
    by_id: dict[str, dict[str, Any]] = {}
    for tr in soup.find_all("tr"):
        tds = tr.find_all("td")
        if len(tds) < 5:
            continue
        station_id = tds[0].get_text(strip=True).upper()
        if station_id not in {s["id"] for s in DEFAULT_STATIONS_META}:
            continue
        obs_ts = tds[1].get_text(strip=True)
        swe_str = tds[2].get_text(strip=True)
        elev_str = tds[3].get_text(strip=True)
        try:
            swe_val = float(swe_str)
        except ValueError:
            continue
        try:
            elev_val = f"{int(elev_str):,} ft"
        except ValueError:
            elev_val = elev_str
        by_id[station_id] = {
            "id": station_id,
            "obs_ts_utc": obs_ts,
            "swe": round(swe_val, 3),
            "elev": elev_val,
        }

    stations: list[dict[str, Any]] = []
    latest_ts: str | None = None
    for meta in DEFAULT_STATIONS_META:
        row = by_id.get(meta["id"])
        if not row:
            continue
        if latest_ts is None or (meta["id"] == "FLFC1"):
            latest_ts = row["obs_ts_utc"]
        stations.append(
            {
                "id": meta["id"],
                "name": meta["name"],
                "elev": row["elev"] or meta["elev"],
                "swe": round(row["swe"], 2),
                "note": meta["note"],
                "highlight": meta["highlight"],
                "obs_ts_utc": row["obs_ts_utc"],
            }
        )
    return stations, latest_ts


def fetch_nohrsc_stations() -> tuple[list[dict[str, Any]], str | None]:
    resp = requests.get(NOHRSC_URL, headers={"User-Agent": USER_AGENT}, timeout=20)
    resp.raise_for_status()
    return parse_nohrsc_html(resp.text)


def parse_ktvl_cli_text(html_or_text: str) -> dict[str, Any]:
    """Extract summary fields from NWS KTVL Climate Report (CLI product)."""
    soup = BeautifulSoup(html_or_text, "html.parser")
    pre = soup.find("pre")
    text = pre.get_text("\n") if pre else html_or_text

    result: dict[str, Any] = {
        "date": None,
        "precip_in": None,
        "max_temp_f": None,
        "min_temp_f": None,
        "peak_gust_mph": None,
    }
    m_date = re.search(r"CLIMATE SUMMARY FOR\s+([A-Z]+\s+\d+\s+\d{4})", text, re.IGNORECASE)
    if m_date:
        try:
            dt = dateutil_parser.parse(m_date.group(1))
            result["date"] = dt.strftime("%Y-%m-%d")
        except (ValueError, TypeError):
            pass

    m_precip = re.search(r"PRECIPITATION\s*\(IN\)\s*\n\s*YESTERDAY\s+([0-9.]+|T|MM)", text, re.IGNORECASE)
    if m_precip:
        raw = m_precip.group(1).upper()
        if raw == "T":
            result["precip_in"] = 0.005
        elif raw != "MM":
            try:
                result["precip_in"] = float(raw)
            except ValueError:
                pass

    m_max = re.search(r"MAXIMUM\s+(-?\d+)", text)
    if m_max:
        result["max_temp_f"] = int(m_max.group(1))
    m_min = re.search(r"MINIMUM\s+(-?\d+)", text)
    if m_min:
        result["min_temp_f"] = int(m_min.group(1))
    m_gust = re.search(r"HIGHEST GUST SPEED\s+(\d+)", text, re.IGNORECASE)
    if m_gust:
        result["peak_gust_mph"] = int(m_gust.group(1))
    return result


def fetch_ktvl_cli() -> dict[str, Any]:
    resp = requests.get(KTVL_CLI_URL, headers={"User-Agent": USER_AGENT}, timeout=20)
    resp.raise_for_status()
    return parse_ktvl_cli_text(resp.text)


def _format_alert_window(onset: str | None, ends: str | None) -> str:
    if not onset and not ends:
        return "Active"
    try:
        o_str = ""
        e_str = ""
        if onset:
            o = datetime.fromisoformat(onset).astimezone(PACIFIC_TZ)
            o_str = o.strftime("%a %-I %p")
        if ends:
            e = datetime.fromisoformat(ends).astimezone(PACIFIC_TZ)
            e_str = e.strftime("%a %-I %p")
        if o_str and e_str:
            return f"{o_str} – {e_str}"
        return o_str or e_str
    except ValueError:
        return "Active"


def fetch_nws_alerts() -> tuple[list[dict[str, Any]], dict[str, Any]]:
    resp = requests.get(NWS_ALERTS_URL, headers={"User-Agent": USER_AGENT}, timeout=20)
    resp.raise_for_status()
    data = resp.json()
    features = data.get("features", []) or []

    alerts: list[dict[str, Any]] = []
    for f in features:
        props = f.get("properties", {}) or {}
        event = str(props.get("event") or "Weather Alert").strip()
        headline = str(props.get("headline") or event).strip()
        onset = props.get("onset") or props.get("effective")
        ends = props.get("ends") or props.get("expires")
        desc = str(props.get("description") or "").strip()
        # Take concise first non-empty line/sentence
        first_para = " ".join(part.strip() for part in desc.split("\n\n")[0].splitlines() if part.strip())
        summary = first_para[:260] + ("…" if len(first_para) > 260 else "")
        alerts.append(
            {
                "event": event,
                "headline": headline,
                "onset": onset,
                "ends": ends,
                "window": _format_alert_window(onset, ends),
                "summary": summary,
            }
        )

    if alerts:
        top = alerts[0]
        if len(alerts) > 1:
            extra = ", ".join(a["event"] for a in alerts[1:3])
            combined_summary = f"{top['summary']} Also active: {extra}."
        else:
            combined_summary = top["summary"] or top["headline"]
        watch = {
            "active": True,
            "title": top["event"],
            "badge": top["window"],
            "summary": combined_summary,
        }
    else:
        watch = {
            "active": False,
            "title": "NWS Alerts",
            "badge": "None Active",
            "summary": "No active NWS Reno winter storm watches, warnings, or advisories for Meyers (~6,300 ft).",
        }
    return alerts, watch


def _choose_slr(hi_f: float, rain_in: float) -> int:
    if rain_in >= 0.05 or hi_f >= 36.0:
        return 9
    if hi_f >= 32.0:
        return 10
    if hi_f >= 26.0:
        return 11
    return 12


def _wmo_condition_label(code: int | None, snow_in: float, rain_in: float, ros: bool) -> str:
    if ros and snow_in >= 8.0:
        return "Heavy wet snow + mix"
    if ros:
        return "Rain-on-snow / mix"
    if snow_in >= 10.0:
        return "Heavy snow"
    if snow_in >= 4.0:
        return "Moderate snow"
    if snow_in >= 0.5:
        return "Light snow"
    if rain_in >= 0.1:
        return "Rain / wet mix"
    mapping = {
        0: "Clear",
        1: "Mostly sunny",
        2: "Partly cloudy",
        3: "Overcast",
        45: "Foggy",
        48: "Freezing fog",
        51: "Light drizzle",
        53: "Drizzle",
        61: "Light rain",
        63: "Rain",
        65: "Heavy rain",
        71: "Light snow",
        73: "Snow",
        75: "Heavy snow",
        77: "Snow grains",
        85: "Snow showers",
        86: "Heavy snow showers",
    }
    return mapping.get(int(code) if code is not None else -1, "Variable clouds")


def _to_feet(val: float | None, unit: str) -> float | None:
    if val is None:
        return None
    u = (unit or "m").strip().lower()
    if u in ("ft", "feet", "foot"):
        return float(val)
    return float(val) * 3.28084


def fetch_open_meteo(
    now_pacific: datetime,
    existing_snowpack: bool = True,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Fetch Open-Meteo daily forecast + hourly records (including past 3 days).

    IMPORTANT: Open-Meteo's snowfall_sum uses a fixed 7:1 ratio against SWE.
    We derive true physical snow SWE as max(0.0, precip_sum - rain_sum), choose SLR
    (9:1 to 12:1) from temperatures/rain, and store snow = round(snow_swe * slr, 2)
    so the dashboard formula (snow / slr) recovers the exact physical SWE.
    """
    resp = requests.get(OPEN_METEO_URL, headers={"User-Agent": USER_AGENT}, timeout=20)
    resp.raise_for_status()
    data = resp.json()

    daily = data.get("daily", {})
    hourly = data.get("hourly", {})
    freeze_unit = str((data.get("hourly_units") or {}).get("freezing_level_height") or "m")

    h_times: list[str] = hourly.get("time", [])
    h_precip: list[float] = hourly.get("precipitation", [])
    h_rain: list[float] = hourly.get("rain", [])
    h_freeze: list[float] = hourly.get("freezing_level_height", [])
    h_temp_f: list[float] = hourly.get("temperature_2m", [])
    h_sw: list[float] = hourly.get("shortwave_radiation", [])

    # Organize hourly records by date & keep full hourly list for post-reset accumulation
    hourly_by_date: dict[str, list[dict[str, Any]]] = {}
    all_hourly: list[dict[str, Any]] = []
    for idx, t_str in enumerate(h_times):
        dt_local = datetime.fromisoformat(t_str).replace(tzinfo=PACIFIC_TZ)
        p_in = float(h_precip[idx] or 0.0)
        r_in = float(h_rain[idx] or 0.0)
        f_raw = h_freeze[idx]
        t_f = float(h_temp_f[idx]) if (idx < len(h_temp_f) and h_temp_f[idx] is not None) else None
        sw_val = float(h_sw[idx] or 0.0) if idx < len(h_sw) else 0.0
        rec = {
            "time": dt_local,
            "date": dt_local.strftime("%Y-%m-%d"),
            "hour": dt_local.hour,
            "precip": p_in,
            "rain": r_in,
            "snow_swe": max(0.0, p_in - r_in),
            "freeze_ft": _to_feet(float(f_raw), freeze_unit) if f_raw is not None else None,
            "temp_f": t_f,
            "sw": sw_val,
        }
        hourly_by_date.setdefault(rec["date"], []).append(rec)
        all_hourly.append(rec)

    today_str = now_pacific.strftime("%Y-%m-%d")
    forecast_days: list[dict[str, Any]] = []
    d_times: list[str] = daily.get("time", [])

    for idx, date_str in enumerate(d_times):
        if date_str < today_str:
            continue
        if len(forecast_days) >= 11:
            break

        dt = datetime.strptime(date_str, "%Y-%m-%d")
        label = f"{dt.strftime('%a')} {dt.month}/{dt.day}"
        hi_f = round(float(daily["temperature_2m_max"][idx] or 32.0))
        lo_f = round(float(daily["temperature_2m_min"][idx] or 20.0))
        wcode = daily.get("weather_code", [None] * len(d_times))[idx]

        day_hours = hourly_by_date.get(date_str, [])
        if date_str == today_str:
            # Exclude hours already elapsed today so we don't double-count morning FLFC1 SWE
            target_hours = [h for h in day_hours if h["hour"] >= now_pacific.hour]
            precip_sum = sum(h["precip"] for h in target_hours)
            rain_sum = sum(h["rain"] for h in target_hours)
            active_hours = [h for h in target_hours if h["precip"] > 0.005]
        else:
            target_hours = day_hours
            precip_sum = float(daily["precipitation_sum"][idx] or 0.0)
            rain_sum = float(daily["rain_sum"][idx] or 0.0)
            active_hours = [h for h in day_hours if h["precip"] > 0.005]

        snow_swe_in = max(0.0, precip_sum - rain_sum)
        slr = _choose_slr(float(hi_f), rain_sum)
        snow_in = round(snow_swe_in * slr, 2)
        rain_in = round(rain_sum, 2)
        melt_pitched = compute_day_melt_swe(target_hours, float(hi_f), float(lo_f), snow_swe_in, rain_sum, "pitched")
        melt_flat = compute_day_melt_swe(target_hours, float(hi_f), float(lo_f), snow_swe_in, rain_sum, "flat")

        if active_hours:
            f_levels = [max(0, round((h["freeze_ft"] - 1000.0) / 100.0) * 100) for h in active_hours if h["freeze_ft"] is not None]
            if f_levels:
                mn, mx = min(f_levels), max(f_levels)
                snow_level = f"~{mn:,} ft" if mx - mn < 300 else f"{mn:,}–{mx:,}"
            else:
                snow_level = "~6,000 ft"
        else:
            snow_level = "Dry"

        ros = (rain_in >= 0.05) and (snow_in > 0.0 or existing_snowpack or len(forecast_days) > 0)
        cond = _wmo_condition_label(wcode, snow_in, rain_in, ros)
        if date_str == today_str and now_pacific.hour > 0:
            cond = f"{cond} (rem. day)" if (snow_in > 0 or rain_in > 0) else "Dry (rem. day)"

        forecast_days.append(
            {
                "date": date_str,
                "label": label,
                "hi": hi_f,
                "lo": lo_f,
                "snow": snow_in,
                "rain": rain_in,
                "slr": slr,
                "meltSwePitched": melt_pitched,
                "meltSweFlat": melt_flat,
                "snowLevel": snow_level,
                "cond": cond,
                "ros": ros,
            }
        )
    return forecast_days, all_hourly


# ---------------------------------------------------------------------------
# Reply parsing & optional Gemini Vision photo analysis
# ---------------------------------------------------------------------------

def is_user_reply_message(
    subject: str | None,
    in_reply_to: str | None,
    is_bot: bool,
) -> bool:
    """Return True only for actual user replies, never standalone automated reports."""
    if is_bot:
        return False
    subj = (subject or "").strip().lower()
    if subj.startswith("re:"):
        return True
    if (in_reply_to or "").strip():
        return True
    return False


def strip_quoted_reply(text: str) -> str:
    """Strip quoted email history, signatures, and automated report footers."""
    lines: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        lower = line.lower()
        if line.startswith(">"):
            continue
        if re.match(r"^On\s+.+\s+wrote:\s*$", line, re.IGNORECASE):
            break
        if line.startswith("-----Original Message-----"):
            break
        if "Reply to this email with a roof photo" in line:
            break
        if "Need to refine or reset this tracker?" in line:
            break
        if lower.startswith("tahoe roof snow load report"):
            break
        if line == "---":
            break
        lines.append(raw_line)
    return "\n".join(lines).strip()


def parse_reset_command(reply_text: str, email_dt_pacific: datetime) -> dict[str, Any] | None:
    """Parse snow-removal reset intent, timestamp, and optional partial psf load."""
    clean = strip_quoted_reply(reply_text)
    if not clean:
        return None
    clean_lower = clean.lower()
    if any(
        marker in clean_lower
        for marker in (
            "10-day projected peak",
            "peak 10-day projection",
            "tell me the date/time",
        )
    ):
        return None
    if not RESET_KEYWORDS_RE.search(clean):
        return None

    # Optional remaining load in psf
    reset_load_psf = 0.0
    m_psf = re.search(
        r"(?:to|at|remaining|left|down\s+to)\s*(\d+(?:\.\d+)?)\s*psf",
        clean,
        re.IGNORECASE,
    )
    if m_psf:
        reset_load_psf = max(0.0, float(m_psf.group(1)))

    # Parse date/time relative to email timestamp
    reset_dt = email_dt_pacific.astimezone(PACIFIC_TZ)
    lower = clean.lower()

    m_time = re.search(r"\b(\d{1,2})(?::(\d{2}))?\s*(am|pm)\b", lower)
    m_24h = re.search(r"\b([01]?\d|2[0-3]):([0-5]\d)\b", lower)
    parsed_time: tuple[int, int] | None = None
    if m_time:
        hh = int(m_time.group(1))
        mm = int(m_time.group(2) or 0)
        ampm = m_time.group(3)
        if ampm == "pm" and hh != 12:
            hh += 12
        elif ampm == "am" and hh == 12:
            hh = 0
        parsed_time = (hh, mm)
    elif m_24h:
        parsed_time = (int(m_24h.group(1)), int(m_24h.group(2)))

    date_found = False
    m_iso = re.search(r"\b(\d{4}-\d{2}-\d{2})(?:[T\s]+(\d{1,2}:\d{2}(?::\d{2})?))?", clean)
    m_mdy = re.search(
        r"\b((?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\.?\s+\d{1,2}(?:,?\s+\d{4})?)\b",
        clean,
        re.IGNORECASE,
    )
    m_slash = re.search(r"\b(\d{1,2}/\d{1,2}(?:/\d{2,4})?)\b", clean)

    if m_iso:
        try:
            dt = dateutil_parser.parse(m_iso.group(0))
            reset_dt = dt.replace(tzinfo=PACIFIC_TZ) if dt.tzinfo is None else dt.astimezone(PACIFIC_TZ)
            date_found = True
        except (ValueError, TypeError):
            pass
    elif m_mdy:
        try:
            default_dt = email_dt_pacific.astimezone(PACIFIC_TZ).replace(hour=12, minute=0, second=0, microsecond=0)
            dt = dateutil_parser.parse(m_mdy.group(1), default=default_dt)
            reset_dt = dt.replace(tzinfo=PACIFIC_TZ)
            date_found = True
        except (ValueError, TypeError):
            pass
    elif m_slash:
        try:
            default_dt = email_dt_pacific.astimezone(PACIFIC_TZ).replace(hour=12, minute=0, second=0, microsecond=0)
            dt = dateutil_parser.parse(m_slash.group(1), default=default_dt)
            reset_dt = dt.replace(tzinfo=PACIFIC_TZ)
            date_found = True
        except (ValueError, TypeError):
            pass
    elif "yesterday" in lower:
        reset_dt = (email_dt_pacific.astimezone(PACIFIC_TZ) - timedelta(days=1)).replace(hour=12, minute=0, second=0, microsecond=0)
        date_found = True
    elif "today" in lower:
        reset_dt = email_dt_pacific.astimezone(PACIFIC_TZ)
        date_found = True

    if parsed_time is not None and not (m_iso and m_iso.group(2)):
        reset_dt = reset_dt.replace(hour=parsed_time[0], minute=parsed_time[1], second=0, microsecond=0)
    elif date_found and parsed_time is None and "today" not in lower and not (m_iso and m_iso.group(2)):
        reset_dt = reset_dt.replace(hour=12, minute=0, second=0, microsecond=0)

    # Guard against accidental year rollover (e.g., Dec email mentioning Jan or Jan mentioning Dec)
    if reset_dt - email_dt_pacific > timedelta(days=180):
        reset_dt = reset_dt.replace(year=reset_dt.year - 1)

    return {
        "reset_at": reset_dt.isoformat(timespec="seconds"),
        "reset_load_psf": round(reset_load_psf, 1),
    }


def analyze_photo_with_gemini(image_bytes: bytes, mime_type: str, api_key: str, photo_dt_pacific: datetime) -> dict[str, Any] | None:
    """Analyze a homeowner roof photo using Gemini Vision REST API (non-sensitive JSON summary only)."""
    url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={api_key}"
    prompt = (
        "Analyze this roof snow photo for meteorological snow-load monitoring on a ~4:12–5:12 composition shingle gable roof. "
        "Return ONLY valid JSON with these keys: "
        '"estimated_depth_range" (string, e.g. "10–14 inches"), '
        '"coverage_and_drift" (string, non-sensitive summary of coverage symmetry and drifting), '
        '"sliding_behavior" (string, whether sliding/shedding is observed), '
        '"icicle_badge" (short 2-3 word label, e.g. "Moderate Icicles" or "Clear Eaves"), '
        '"icicle_summary" (1-2 sentence summary of icicles/ice-dam risk along eaves). '
        "IMPORTANT: Do NOT include any street addresses, house numbers, license plates, people, or personally identifiable information."
    )
    payload = {
        "contents": [
            {
                "parts": [
                    {"text": prompt},
                    {
                        "inline_data": {
                            "mime_type": mime_type,
                            "data": base64.b64encode(image_bytes).decode("ascii"),
                        }
                    },
                ]
            }
        ],
        "generationConfig": {"response_mime_type": "application/json", "temperature": 0.2},
    }
    resp = requests.post(url, json=payload, timeout=30)
    resp.raise_for_status()
    data = resp.json()
    text = data["candidates"][0]["content"]["parts"][0]["text"]
    parsed = json.loads(text)

    badge = photo_dt_pacific.strftime("%a, %b %-d · %-I:%M %p %Z")
    header_chip = f"Photo-Refined ({photo_dt_pacific.strftime('%b %-d')})"
    return {
        "badge": badge,
        "header_chip": header_chip,
        "ice_badge": str(parsed.get("icicle_badge") or "Photo Watch")[:40],
        "ice_summary": str(parsed.get("icicle_summary") or "Updated from latest roof photo.")[:280],
        "bullets": [
            {"label": "Estimated depth:", "text": str(parsed.get("estimated_depth_range") or "See latest photo.")[:180]},
            {"label": "Snow coverage & drift:", "text": str(parsed.get("coverage_and_drift") or "No severe drift reported.")[:240]},
            {"label": "Sliding behavior:", "text": str(parsed.get("sliding_behavior") or "Observed via photo update.")[:240]},
            {"label": "Icicles / ice dams:", "text": str(parsed.get("icicle_summary") or "Continue monitoring eaves.")[:240]},
        ],
    }


def _extract_email_address(header_val: str | None) -> str:
    _, addr = parseaddr(header_val or "")
    return addr.strip().lower()


def _oauth2_configured() -> bool:
    return bool(
        os.environ.get("GMAIL_CLIENT_ID")
        and os.environ.get("GMAIL_CLIENT_SECRET")
        and os.environ.get("GMAIL_REFRESH_TOKEN")
    )


def _app_password_configured() -> bool:
    return bool(os.environ.get("GMAIL_USER") and os.environ.get("GMAIL_APP_PASSWORD"))


def _build_gmail_service():
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build

    creds = Credentials(
        token=None,
        refresh_token=os.environ["GMAIL_REFRESH_TOKEN"],
        token_uri="https://oauth2.googleapis.com/token",
        client_id=os.environ["GMAIL_CLIENT_ID"],
        client_secret=os.environ["GMAIL_CLIENT_SECRET"],
        scopes=[
            "https://www.googleapis.com/auth/gmail.send",
            "https://www.googleapis.com/auth/gmail.readonly",
        ],
    )
    return build("gmail", "v1", credentials=creds, cache_discovery=False)


def _walk_gmail_parts(service: Any, msg_id: str, payload: dict[str, Any]) -> tuple[str, list[tuple[bytes, str]]]:
    texts: list[str] = []
    images: list[tuple[bytes, str]] = []

    def _visit(part: dict[str, Any]) -> None:
        mime = (part.get("mimeType") or "").lower()
        body = part.get("body") or {}
        if mime == "text/plain" and body.get("data"):
            raw = base64.urlsafe_b64decode(body["data"] + "==")
            texts.append(raw.decode("utf-8", errors="replace"))
        elif mime.startswith("image/"):
            img_bytes = None
            if body.get("data"):
                img_bytes = base64.urlsafe_b64decode(body["data"] + "==")
            elif body.get("attachmentId"):
                att = (
                    service.users()
                    .messages()
                    .attachments()
                    .get(userId="me", messageId=msg_id, id=body["attachmentId"])
                    .execute()
                )
                if att.get("data"):
                    img_bytes = base64.urlsafe_b64decode(att["data"] + "==")
            if img_bytes:
                images.append((img_bytes, mime))
        for child in part.get("parts") or []:
            _visit(child)

    _visit(payload)
    return "\n".join(texts), images


def _process_reply_candidate(
    state: dict[str, Any],
    plain_text: str,
    images: list[tuple[bytes, str]],
    msg_dt_pacific: datetime,
    current_flfc1_swe: float | None,
    gemini_api_key: str | None,
) -> dict[str, Any]:
    changes = {"reset_applied": False, "photo_applied": False}
    reset_cmd = parse_reset_command(plain_text, msg_dt_pacific)
    if reset_cmd:
        state["last_reset_at"] = reset_cmd["reset_at"]
        state["reset_load_psf"] = reset_cmd["reset_load_psf"]
        state["reset_baseline_station_swe"] = current_flfc1_swe
        changes["reset_applied"] = True
        print(f"Applied snow-removal reset from email reply: {reset_cmd['reset_at']} -> {reset_cmd['reset_load_psf']} psf")

    if images and gemini_api_key:
        try:
            img_bytes, mime_type = images[0]
            obs = analyze_photo_with_gemini(img_bytes, mime_type, gemini_api_key, msg_dt_pacific)
            if obs:
                state["latest_photo_observation"] = obs
                changes["photo_applied"] = True
                print("Applied structured roof photo update from email reply (image not persisted).")
        except Exception as exc:
            print(f"Warning: Gemini Vision photo analysis skipped ({type(exc).__name__}).", file=sys.stderr)
    elif images and not gemini_api_key:
        print("Notice: Photo attachment detected in reply, but GEMINI_API_KEY secret is not configured.")
    return changes


def check_email_replies(
    state: dict[str, Any],
    report_to_email: str,
    current_flfc1_swe: float | None,
) -> dict[str, Any]:
    summary = {"checked": False, "backend": None, "reset_applied": False, "photo_applied": False}
    if not report_to_email:
        return summary

    allowed_sender = report_to_email.strip().lower()
    gemini_key = os.environ.get("GEMINI_API_KEY") or None

    if _oauth2_configured():
        summary["backend"] = "gmail_oauth2"
        service = _build_gmail_service()
        res = (
            service.users()
            .messages()
            .list(userId="me", q=f'subject:"{EMAIL_SUBJECT_PREFIX}"', maxResults=25)
            .execute()
        )
        msg_refs = res.get("messages") or []
        last_id = state.get("last_processed_gmail_msg_id")
        last_internal_ms = int(state.get("last_processed_gmail_internal_date") or 0)

        fetched = []
        for ref in msg_refs:
            m = service.users().messages().get(userId="me", id=ref["id"], format="full").execute()
            internal_ms = int(m.get("internalDate") or 0)
            if internal_ms < last_internal_ms:
                continue
            if internal_ms == last_internal_ms and ref["id"] == last_id:
                continue
            fetched.append((internal_ms, ref["id"], m))

        fetched.sort(key=lambda x: (x[0], x[1]))
        summary["checked"] = True
        for internal_ms, msg_id, m in fetched:
            headers = {h["name"].lower(): h["value"] for h in (m.get("payload", {}).get("headers") or [])}
            if not is_user_reply_message(
                headers.get("subject"),
                headers.get("in-reply-to"),
                bool(headers.get("x-tahoe-snow-bot")),
            ):
                state["last_processed_gmail_msg_id"] = msg_id
                state["last_processed_gmail_internal_date"] = internal_ms
                continue
            sender = _extract_email_address(headers.get("from"))
            if sender != allowed_sender:
                state["last_processed_gmail_msg_id"] = msg_id
                state["last_processed_gmail_internal_date"] = internal_ms
                continue
            msg_dt = datetime.fromtimestamp(internal_ms / 1000.0, tz=timezone.utc).astimezone(PACIFIC_TZ)
            plain_text, images = _walk_gmail_parts(service, msg_id, m.get("payload") or {})
            chg = _process_reply_candidate(state, plain_text, images, msg_dt, current_flfc1_swe, gemini_key)
            summary["reset_applied"] = summary["reset_applied"] or chg["reset_applied"]
            summary["photo_applied"] = summary["photo_applied"] or chg["photo_applied"]
            state["last_processed_gmail_msg_id"] = msg_id
            state["last_processed_gmail_internal_date"] = internal_ms
        return summary

    if _app_password_configured():
        summary["backend"] = "gmail_imap"
        gmail_user = os.environ["GMAIL_USER"]
        gmail_pass = os.environ["GMAIL_APP_PASSWORD"]
        last_uid = int(state.get("last_processed_imap_uid") or 0)
        with imaplib.IMAP4_SSL("imap.gmail.com") as imap:
            imap.login(gmail_user, gmail_pass)
            imap.select("INBOX")
            typ, data = imap.uid("search", None, "SUBJECT", f'"{EMAIL_SUBJECT_PREFIX}"')
            summary["checked"] = True
            if typ != "OK" or not data or not data[0]:
                return summary
            uids = sorted(int(u) for u in data[0].split() if int(u) > last_uid)
            for uid in uids:
                typ_f, msg_data = imap.uid("fetch", str(uid), "(RFC822)")
                if typ_f != "OK" or not msg_data or not isinstance(msg_data[0], tuple):
                    continue
                msg = email.message_from_bytes(msg_data[0][1], policy=policy.default)
                if not is_user_reply_message(
                    msg.get("Subject"),
                    msg.get("In-Reply-To"),
                    bool(msg.get("X-Tahoe-Snow-Bot")),
                ):
                    state["last_processed_imap_uid"] = uid
                    continue
                sender = _extract_email_address(msg.get("From"))
                if sender != allowed_sender:
                    state["last_processed_imap_uid"] = uid
                    continue
                try:
                    msg_dt = parsedate_to_datetime(msg.get("Date")).astimezone(PACIFIC_TZ)
                except (TypeError, ValueError):
                    msg_dt = datetime.now(PACIFIC_TZ)

                texts: list[str] = []
                images: list[tuple[bytes, str]] = []
                for part in msg.walk():
                    ctype = part.get_content_type().lower()
                    if ctype == "text/plain" and part.get_content_disposition() != "attachment":
                        try:
                            texts.append(part.get_content())
                        except Exception:
                            payload_b = part.get_payload(decode=True)
                            if payload_b:
                                texts.append(payload_b.decode("utf-8", errors="replace"))
                    elif ctype.startswith("image/"):
                        img_b = part.get_payload(decode=True)
                        if img_b:
                            images.append((img_b, ctype))

                chg = _process_reply_candidate(state, "\n".join(texts), images, msg_dt, current_flfc1_swe, gemini_key)
                summary["reset_applied"] = summary["reset_applied"] or chg["reset_applied"]
                summary["photo_applied"] = summary["photo_applied"] or chg["photo_applied"]
                state["last_processed_imap_uid"] = uid
        return summary

    return summary


# ---------------------------------------------------------------------------
# Baseline calculation with post-reset accumulation
# ---------------------------------------------------------------------------

def parse_nohrsc_obs_utc(obs_ts_utc: str | None) -> datetime | None:
    """Parse NOHRSC timestamp strings like '2026-12-24 06' or '2026-12-24 06:00' as Pacific time."""
    if not obs_ts_utc:
        return None
    raw = str(obs_ts_utc).strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d %H"):
        try:
            dt_utc = datetime.strptime(raw, fmt).replace(tzinfo=timezone.utc)
            return dt_utc.astimezone(PACIFIC_TZ)
        except ValueError:
            continue
    return None


def accumulate_hourly_swe(start_swe_flat: float, hourly_recs: list[dict[str, Any]]) -> float:
    """Accumulate hourly Open-Meteo records using flat-baseline sponge-cap & melt physics."""
    solid_swe = max(0.0, float(start_swe_flat))
    liquid_swe = 0.0
    rain_ret = SCENARIOS["flat"]["rain"]
    sponge_cap = SCENARIOS["flat"]["sponge_cap"]

    for h in sorted(hourly_recs, key=lambda x: x["time"]):
        snow_swe = max(0.0, float(h.get("snow_swe") or 0.0))
        rain_in = max(0.0, float(h.get("rain") or 0.0))
        solid_swe += snow_swe

        raw_rain_swe = rain_in * rain_ret
        headroom = max(0.0, solid_swe * sponge_cap - liquid_swe)
        rain_swe = min(raw_rain_swe, headroom)
        liquid_swe += rain_swe

        t_f = h.get("temp_f")
        sw_val = float(h.get("sw") or 0.0)
        melt_h = 0.0
        rain_melt_h = 0.0
        if t_f is not None:
            if t_f > 32.0:
                melt_h += 0.04 * (t_f - 32.0) / 24.0
                if rain_in > 0.0:
                    rain_melt_h = RAIN_MELT_COEFF * rain_in * (t_f - 32.0)
            if sw_val > 80.0 and t_f > 24.0:
                melt_h += 0.000018 * sw_val * min(1.0, max(0.0, (t_f - 24.0) / 8.0))
            if rain_in >= 0.02 or snow_swe >= 0.05:
                melt_h *= 0.35
        total_melt_h = melt_h + rain_melt_h

        pre = solid_swe + liquid_swe
        act_melt = min(pre, total_melt_h)
        solid_melt = min(solid_swe, act_melt)
        solid_swe -= solid_melt
        liquid_swe = max(0.0, liquid_swe - (act_melt - solid_melt))
        liquid_swe = min(liquid_swe, solid_swe * sponge_cap)

        if t_f is not None:
            if t_f <= 26.0:
                solid_swe += liquid_swe
                liquid_swe = 0.0
            elif t_f <= 30.0:
                refrozen = liquid_swe * 0.25
                solid_swe += refrozen
                liquid_swe -= refrozen

    return max(0.0, solid_swe + liquid_swe)


def compute_effective_baseline(
    state: dict[str, Any],
    flfc1_swe: float,
    all_hourly: list[dict[str, Any]],
    now_pacific: datetime,
    flfc1_obs_utc: str | None = None,
) -> tuple[float, str, dict[str, Any]]:
    current_hour_start = now_pacific.replace(minute=0, second=0, microsecond=0)
    reset_at_raw = state.get("last_reset_at")
    if not reset_at_raw:
        obs_dt = parse_nohrsc_obs_utc(flfc1_obs_utc)
        if obs_dt is not None:
            lag_hours = (current_hour_start - obs_dt).total_seconds() / 3600.0
            if 0.0 < lag_hours <= 48.0:
                bridge_hours = [h for h in all_hourly if obs_dt < h["time"] < current_hour_start]
                bridged_swe = accumulate_hourly_swe(flfc1_swe, bridge_hours)
                delta = bridged_swe - flfc1_swe
                obs_label = obs_dt.strftime("%b %-d %-I %p %Z")
                now_label = current_hour_start.strftime("%-I %p %Z")
                note = (
                    f"FLFC1 sensor {flfc1_swe:.2f}\" SWE ({obs_label}) bridged with Open-Meteo hourly "
                    f"precip/melt through {now_label} ({delta:+.2f}\" SWE) = {bridged_swe:.2f}\" flat "
                    f"({bridged_swe * PSF_PER_IN_WATER:.1f} psf flat / {bridged_swe * 0.90 * PSF_PER_IN_WATER:.1f} psf pitched)."
                )
                return round(bridged_swe, 3), note, {"last_reset_at": None, "reset_load_psf": None, "note": None}

        note = (
            f"Starting SWE of {flfc1_swe:.2f}\" uses NOHRSC Fallen Leaf Lake (FLFC1, 6,260 ft) "
            f"= {flfc1_swe * PSF_PER_IN_WATER:.1f} psf flat / {flfc1_swe * 0.90 * PSF_PER_IN_WATER:.1f} psf pitched."
        )
        return flfc1_swe, note, {"last_reset_at": None, "reset_load_psf": None, "note": None}

    reset_dt = datetime.fromisoformat(reset_at_raw).astimezone(PACIFIC_TZ)
    reset_load_psf = float(state.get("reset_load_psf") or 0.0)
    age_hours = (now_pacific - reset_dt).total_seconds() / 3600.0

    if age_hours <= 72.0:
        start_swe = reset_load_psf / PSF_PER_IN_WATER
        post_hours = [h for h in all_hourly if reset_dt < h["time"] < current_hour_start]
        running_swe = accumulate_hourly_swe(start_swe, post_hours)
        post_swe = running_swe - start_swe
        method_desc = "accumulating post-clearing Open-Meteo hourly precip net of est. melt"
    else:
        ref_swe = state.get("reset_baseline_station_swe")
        if ref_swe is not None:
            post_swe = max(0.0, flfc1_swe - float(ref_swe))
            method_desc = f"accumulating FLFC1 SWE delta since reset (ref {float(ref_swe):.2f}\")"
        else:
            post_swe = 0.0
            method_desc = "reset baseline active (awaiting station delta)"

    base_swe_flat = max(0.0, (reset_load_psf / PSF_PER_IN_WATER) + post_swe)
    reset_label = reset_dt.strftime("%b %-d, %Y at %-I:%M %p %Z")
    note = f"Baseline reset to {reset_load_psf:.1f} psf after roof clearing on {reset_label}; {method_desc} ({post_swe:+.2f}\" SWE)."
    return round(base_swe_flat, 3), note, {
        "last_reset_at": reset_dt.isoformat(timespec="seconds"),
        "reset_load_psf": round(reset_load_psf, 1),
        "note": note,
    }


# ---------------------------------------------------------------------------
# Email formatting & sending
# ---------------------------------------------------------------------------

def render_email(data: dict[str, Any], dashboard_url: str) -> tuple[str, str, str]:
    summary = data["summary"]
    pitched = summary["pitched"]
    flat = summary["flat"]
    watch = data.get("weather_watch") or {}
    ice = data.get("ice_dam_watch") or {}
    reset_info = data.get("reset_info") or {}
    photo = data.get("photo_baseline") or {}
    forecast_days = data.get("forecast_days") or []

    date_short = datetime.fromisoformat(data["updated_at"]).astimezone(PACIFIC_TZ).strftime("%b %-d, %Y")
    subject = f"{EMAIL_SUBJECT_PREFIX} — {date_short}: {pitched['current_psf']:.1f} psf ({pitched['current_status']})"

    p_melt_note = ""
    if pitched.get("total_melt_psf", 0) > 0:
        p_melt_note = f" (no-melt upper bound: {pitched['peak_psf_no_melt']:.1f} psf; -{pitched['total_melt_psf']:.1f} psf est. melt)"
    f_melt_note = ""
    if flat.get("total_melt_psf", 0) > 0:
        f_melt_note = f" (no-melt upper bound: {flat['peak_psf_no_melt']:.1f} psf; -{flat['total_melt_psf']:.1f} psf est. melt)"

    ros_days = [d for d in forecast_days if d.get("ros")]
    ros_line = (
        ", ".join(f"{d['label']} ({d['rain']:.2f}\" rain / {d['snow']:.1f}\" snow)" for d in ros_days[:4])
        if ros_days
        else "None in the 10-day window"
    )
    adjustment_lines = []
    if reset_info.get("last_reset_at") and reset_info.get("note"):
        adjustment_lines.append(f"Snow-Removal Reset: {reset_info['note']}")
    if photo.get("badge"):
        adjustment_lines.append(f"Latest Photo Baseline: {photo['badge']}")
    adjustments_text = "\n".join(adjustment_lines)

    p_eod_note = ""
    if pitched.get("today_eod_psf") is not None and abs(pitched["today_eod_psf"] - pitched["current_psf"]) >= 0.1:
        p_eod_note = f" (end of today: {pitched['today_eod_psf']:.1f} psf)"
    f_eod_note = ""
    if flat.get("today_eod_psf") is not None and abs(flat["today_eod_psf"] - flat["current_psf"]) >= 0.1:
        f_eod_note = f" (end of today: {flat['today_eod_psf']:.1f} psf)"

    plain = (
        f"Tahoe Roof Snow Load Report — {data['updated_display']}\n"
        f"Meyers / South Lake Tahoe Home (~6,300 ft)\n"
        f"{'-' * 52}\n\n"
        f"CURRENT LOAD\n"
        f"  Pitched Roof (0.90 / 0.75): {pitched['current_psf']:.1f} psf "
        f"({pitched['current_pct_pf']:.1f}% of 105 psf est. Pf, ~{pitched['current_lbs']:,} lbs) — {pitched['current_status']}{p_eod_note}\n"
        f"  Ground / Flat (1.00 / 0.80): {flat['current_psf']:.1f} psf "
        f"({flat['current_pct_pf']:.1f}% of 105 psf est. Pf, ~{flat['current_lbs']:,} lbs) — {flat['current_status']}{f_eod_note}\n\n"
        + (f"{adjustments_text}\n\n" if adjustments_text else "")
        + f"PEAK 10-DAY PROJECTION (melt-adjusted)\n"
        f"  Pitched Peak: {pitched['peak_psf']:.1f} psf on {pitched['peak_label']} "
        f"({pitched['peak_pct_pf']:.1f}% of Pf, ~{pitched['peak_lbs']:,} lbs) — {pitched['peak_status']}{p_melt_note}\n"
        f"  Flat Peak:    {flat['peak_psf']:.1f} psf on {flat['peak_label']} "
        f"({flat['peak_pct_pf']:.1f}% of Pf, ~{flat['peak_lbs']:,} lbs) — {flat['peak_status']}{f_melt_note}\n"
        f"  10-Day Totals: {summary['total_snow_in']:.1f}\" snow + {summary['total_rain_in']:.2f}\" liquid rain ({summary['ros_days']} ROS days)\n"
        f"  Rain-on-Snow Dates: {ros_line}\n\n"
        f"ALERTS & ICE-DAM WATCH\n"
        f"  {watch.get('title', 'NWS Alerts')} ({watch.get('badge', 'None')}): {watch.get('summary', '')}\n"
        f"  Ice-Dam Eave Watch ({ice.get('badge', 'Watch')}): {ice.get('summary', '')}\n\n"
        f"Interactive Dashboard: {dashboard_url}\n\n"
        f"Disclaimer: {ENGINEERING_DISCLAIMER}\n\n"
        f"--\n{REPORT_FOOTER_TEXT}\n"
    )

    e = html_lib.escape
    status_color = "#059669" if pitched["current_status"] == "SAFE" else ("#d97706" if pitched["current_status"] == "MONITOR" else "#e11d48")
    adj_html = ""
    if adjustments_text:
        adj_items = "".join(f"<li style='margin:3px 0;'>{e(line)}</li>" for line in adjustment_lines)
        adj_html = f"<div style='background:#eef2ff;border:1px solid #c7d2fe;border-radius:8px;padding:10px 14px;margin:14px 0;font-size:13px;color:#1e1b4b;'><ul style='margin:0;padding-left:18px;'>{adj_items}</ul></div>"

    p_html_eod = (
        f"<br><span style='color:#475569;font-size:10.5px;'>End of today: {pitched['today_eod_psf']:.1f} psf</span>"
        if p_eod_note
        else ""
    )
    f_html_eod = (
        f"<br><span style='color:#475569;font-size:10.5px;'>End of today: {flat['today_eod_psf']:.1f} psf</span>"
        if f_eod_note
        else ""
    )
    p_html_melt = (
        f"<br><span style='color:#0f766e;font-size:10.5px;'>No-melt: {pitched['peak_psf_no_melt']:.1f} psf (−{pitched['total_melt_psf']:.1f} psf melt)</span>"
        if pitched.get("total_melt_psf", 0) > 0
        else ""
    )
    f_html_melt = (
        f"<br><span style='color:#0f766e;font-size:10.5px;'>No-melt: {flat['peak_psf_no_melt']:.1f} psf (−{flat['total_melt_psf']:.1f} psf melt)</span>"
        if flat.get("total_melt_psf", 0) > 0
        else ""
    )

    html_body = f"""<!DOCTYPE html>
<html>
<body style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;background:#f8fafc;margin:0;padding:20px;color:#0f172a;">
  <div style="max-width:640px;margin:0 auto;background:#ffffff;border:1px solid #e2e8f0;border-radius:12px;overflow:hidden;">
    <div style="background:#0f172a;color:#ffffff;padding:18px 22px;">
      <div style="font-size:11px;text-transform:uppercase;letter-spacing:0.06em;color:#7dd3fc;margin-bottom:4px;">Meyers / South Lake Tahoe · ~6,300 ft</div>
      <h1 style="margin:0;font-size:20px;">Tahoe Roof Snow Load Report</h1>
      <div style="font-size:12px;color:#cbd5e1;margin-top:4px;">{e(data['updated_display'])}</div>
    </div>
    <div style="padding:20px 22px;">
      <table style="width:100%;border-collapse:collapse;margin-bottom:16px;font-size:13px;">
        <thead>
          <tr style="background:#f1f5f9;text-align:left;">
            <th style="padding:8px 10px;border:1px solid #e2e8f0;">Scenario</th>
            <th style="padding:8px 10px;border:1px solid #e2e8f0;text-align:right;">Current</th>
            <th style="padding:8px 10px;border:1px solid #e2e8f0;text-align:right;">Peak 10-Day</th>
            <th style="padding:8px 10px;border:1px solid #e2e8f0;">Peak Status</th>
          </tr>
        </thead>
        <tbody>
          <tr>
            <td style="padding:8px 10px;border:1px solid #e2e8f0;"><strong>Pitched Roof</strong> (0.90 / 0.75)</td>
            <td style="padding:8px 10px;border:1px solid #e2e8f0;text-align:right;"><strong>{pitched['current_psf']:.1f} psf</strong><br><span style="color:#64748b;font-size:11px;">{pitched['current_pct_pf']:.1f}% P<sub>f</sub> · ~{pitched['current_lbs']:,} lbs</span>{p_html_eod}</td>
            <td style="padding:8px 10px;border:1px solid #e2e8f0;text-align:right;"><strong>{pitched['peak_psf']:.1f} psf</strong><br><span style="color:#64748b;font-size:11px;">{e(pitched['peak_label'])} · ~{pitched['peak_lbs']:,} lbs</span>{p_html_melt}</td>
            <td style="padding:8px 10px;border:1px solid #e2e8f0;font-weight:700;color:{status_color};">{e(pitched['peak_status'])}</td>
          </tr>
          <tr style="background:#f8fafc;">
            <td style="padding:8px 10px;border:1px solid #e2e8f0;"><strong>Ground / Flat</strong> (1.00 / 0.80)</td>
            <td style="padding:8px 10px;border:1px solid #e2e8f0;text-align:right;"><strong>{flat['current_psf']:.1f} psf</strong><br><span style="color:#64748b;font-size:11px;">{flat['current_pct_pf']:.1f}% P<sub>f</sub> · ~{flat['current_lbs']:,} lbs</span>{f_html_eod}</td>
            <td style="padding:8px 10px;border:1px solid #e2e8f0;text-align:right;"><strong>{flat['peak_psf']:.1f} psf</strong><br><span style="color:#64748b;font-size:11px;">{e(flat['peak_label'])} · ~{flat['peak_lbs']:,} lbs</span>{f_html_melt}</td>
            <td style="padding:8px 10px;border:1px solid #e2e8f0;font-weight:700;">{e(flat['peak_status'])}</td>
          </tr>
        </tbody>
      </table>
      {adj_html}
      <p style="font-size:13px;line-height:1.5;margin:10px 0;"><strong>10-Day Totals:</strong> {summary['total_snow_in']:.1f}" snow + {summary['total_rain_in']:.2f}" liquid rain ({summary['ros_days']} ROS days).<br><strong>Rain-on-Snow Dates:</strong> {e(ros_line)}</p>
      <div style="background:#f0f9ff;border:1px solid #bae6fd;border-radius:8px;padding:10px 14px;margin:12px 0;font-size:12.5px;color:#0c4a6e;">
        <strong>{e(watch.get('title', 'NWS Alerts'))} ({e(watch.get('badge', 'None'))}):</strong> {e(watch.get('summary', ''))}
      </div>
      <div style="background:#fffbeb;border:1px solid #fde68a;border-radius:8px;padding:10px 14px;margin:12px 0;font-size:12.5px;color:#78350f;">
        <strong>Ice-Dam Eave Watch ({e(ice.get('badge', 'Watch'))}):</strong> {e(ice.get('summary', ''))}
      </div>
      <p style="margin:18px 0;">
        <a href="{e(dashboard_url)}" style="display:inline-block;background:#0f172a;color:#ffffff;text-decoration:none;padding:10px 18px;border-radius:8px;font-weight:600;font-size:13px;">Open Live Roof Snow Load Dashboard &rarr;</a>
      </p>
      <p style="font-size:11.5px;color:#64748b;line-height:1.45;border-top:1px solid #e2e8f0;padding-top:12px;margin-top:16px;">
        <strong>Disclaimer:</strong> {e(ENGINEERING_DISCLAIMER)}
      </p>
      <p style="font-size:11.5px;color:#475569;background:#f1f5f9;border-radius:6px;padding:8px 10px;margin:10px 0 0;">
        {e(REPORT_FOOTER_TEXT)}
      </p>
    </div>
  </div>
</body>
</html>"""
    return subject, plain, html_body


def send_email_report(subject: str, plain_body: str, html_body: str, to_email: str) -> str:
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["To"] = to_email
    msg["X-Tahoe-Snow-Bot"] = "1"
    msg.set_content(plain_body)
    msg.add_alternative(html_body, subtype="html")

    if _oauth2_configured():
        service = _build_gmail_service()
        raw = base64.urlsafe_b64encode(msg.as_bytes()).decode("ascii")
        service.users().messages().send(userId="me", body={"raw": raw}).execute()
        return "gmail_oauth2"

    if _app_password_configured():
        gmail_user = os.environ["GMAIL_USER"]
        gmail_pass = os.environ["GMAIL_APP_PASSWORD"]
        msg["From"] = gmail_user
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as smtp:
            smtp.login(gmail_user, gmail_pass)
            smtp.send_message(msg)
        return "gmail_smtp"

    raise RuntimeError("No email credentials configured (set Gmail OAuth2 secrets or GMAIL_USER + GMAIL_APP_PASSWORD).")


# ---------------------------------------------------------------------------
# Main pipeline
# ---------------------------------------------------------------------------

def load_json(path: Path, default: dict[str, Any]) -> dict[str, Any]:
    if not path.exists():
        return dict(default)
    return json.loads(path.read_text(encoding="utf-8"))


def save_json(path: Path, payload: dict[str, Any]) -> None:
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def should_send_email(
    now_pacific: datetime,
    state: dict[str, Any],
    skip_email: bool,
    scheduled_hourly: bool,
) -> tuple[bool, str]:
    """Ensure scheduled hourly runs send the daily email at most once per day (starting at 8 AM Pacific)."""
    if skip_email:
        return False, "Skipped (--skip-email)"
    if not scheduled_hourly:
        return True, "Manual/direct run"
    today_str = now_pacific.strftime("%Y-%m-%d")
    if state.get("last_email_sent_date") == today_str:
        return False, f"Daily email already sent for {today_str}"
    if now_pacific.hour < 8:
        return False, f"Hourly refresh before 8 AM Pacific (hour {now_pacific.hour:02d})"
    return True, f"Daily 8 AM Pacific window ({today_str})"


# ---------------------------------------------------------------------------
# Forecast history & run-to-run diff attribution
# ---------------------------------------------------------------------------

def compute_history_diff_reason(
    prev_entry: dict[str, Any] | None,
    curr_entry: dict[str, Any],
    explicit_note: str | None = None,
) -> tuple[str, str]:
    """Return (reason_text, tag) explaining what drove the change between two forecast runs."""
    if prev_entry is None:
        return "Initial recorded baseline", "initial"
    if explicit_note:
        return explicit_note, "physics"
    if curr_entry.get("reset_active") and not prev_entry.get("reset_active"):
        return "Snow-removal baseline reset applied", "reset"

    delta_peak = float(curr_entry.get("pitched_peak", 0.0)) - float(prev_entry.get("pitched_peak", 0.0))
    prev_days = prev_entry.get("days") or {}
    curr_days = curr_entry.get("days") or {}

    drivers: list[tuple[float, str]] = []
    for date_str, c in curr_days.items():
        label = str(c.get("label") or date_str)
        c_snow = float(c.get("snow", 0.0))
        c_rain = float(c.get("rain", 0.0))
        if date_str not in prev_days:
            if c_snow >= 1.0 or c_rain >= 0.25:
                impact = c_snow / 10.0 + c_rain * 0.75
                parts = []
                if c_snow >= 1.0:
                    parts.append(f"+{c_snow:.1f}\" snow")
                if c_rain >= 0.25:
                    parts.append(f"+{c_rain:.2f}\" rain")
                drivers.append((impact, f"New {label}: {' & '.join(parts)}"))
            continue

        p = prev_days[date_str]
        d_snow = c_snow - float(p.get("snow", 0.0))
        d_rain = c_rain - float(p.get("rain", 0.0))
        impact = abs(d_snow) / 10.0 + abs(d_rain) * 0.75
        if impact >= 0.12:
            parts = []
            if abs(d_snow) >= 0.8:
                parts.append(f"{d_snow:+.1f}\" snow")
            if abs(d_rain) >= 0.10:
                parts.append(f"{d_rain:+.2f}\" rain")
            if parts:
                drivers.append((impact, f"{label} {' & '.join(parts)}"))

    d_base = float(curr_entry.get("base_swe_flat", 0.0)) - float(prev_entry.get("base_swe_flat", 0.0))
    if abs(d_base) >= 0.15:
        drivers.append((abs(d_base) * 0.9, f"Base SWE {d_base:+.2f}\""))

    drivers.sort(key=lambda x: x[0], reverse=True)
    if drivers:
        reason = "; ".join(text for _, text in drivers[:3])
    elif abs(delta_peak) < 1.0:
        reason = "Minimal change (steady forecast)"
    else:
        reason = "Gradual multi-day forecast / melt adjustment"

    if abs(delta_peak) >= 8.0:
        tag = "major_shift"
    elif abs(delta_peak) >= 2.5:
        tag = "shift"
    else:
        tag = "steady"
    return reason, tag


def build_history_entry(
    data: dict[str, Any],
    prev_entry: dict[str, Any] | None = None,
    explicit_note: str | None = None,
) -> dict[str, Any]:
    ts = str(data.get("updated_at") or datetime.now(PACIFIC_TZ).isoformat(timespec="seconds"))
    try:
        dt_pac = datetime.fromisoformat(ts).astimezone(PACIFIC_TZ)
        label = dt_pac.strftime("%b %-d · %-I:%M %p")
    except ValueError:
        label = str(data.get("updated_display") or ts)

    summary = data.get("summary") or {}
    pitched = summary.get("pitched") or {}
    flat = summary.get("flat") or {}
    reset_info = data.get("reset_info") or {}
    days_map: dict[str, dict[str, Any]] = {}
    for d in data.get("forecast_days") or []:
        date_str = str(d.get("date") or "")
        if not date_str:
            continue
        days_map[date_str] = {
            "label": str(d.get("label") or date_str),
            "snow": round(float(d.get("snow", 0.0)), 2),
            "rain": round(float(d.get("rain", 0.0)), 2),
            "hi": int(round(float(d.get("hi", 32)))),
            "lo": int(round(float(d.get("lo", 20)))),
        }

    entry: dict[str, Any] = {
        "ts": ts,
        "label": label,
        "base_swe_flat": round(float(data.get("base_swe_flat") or 0.0), 3),
        "pitched_current": round(float(pitched.get("current_psf") or 0.0), 1),
        "pitched_peak": round(float(pitched.get("peak_psf") or 0.0), 1),
        "pitched_peak_no_melt": round(float(pitched.get("peak_psf_no_melt") or pitched.get("peak_psf") or 0.0), 1),
        "pitched_peak_label": pitched.get("peak_label"),
        "pitched_peak_status": pitched.get("peak_status"),
        "flat_current": round(float(flat.get("current_psf") or 0.0), 1),
        "flat_peak": round(float(flat.get("peak_psf") or 0.0), 1),
        "flat_peak_label": flat.get("peak_label"),
        "total_snow_in": round(float(summary.get("total_snow_in") or 0.0), 2),
        "total_rain_in": round(float(summary.get("total_rain_in") or 0.0), 2),
        "ros_days": int(summary.get("ros_days") or 0),
        "reset_active": bool(reset_info.get("last_reset_at")),
        "days": days_map,
    }
    if prev_entry is None:
        entry["delta_pitched_peak"] = None
    else:
        entry["delta_pitched_peak"] = round(entry["pitched_peak"] - float(prev_entry.get("pitched_peak") or 0.0), 1)
    reason, tag = compute_history_diff_reason(prev_entry, entry, explicit_note=explicit_note)
    entry["delta_reason"] = reason
    entry["tag"] = tag
    return entry


def append_history_entry(
    history_path: Path,
    data: dict[str, Any],
    max_entries: int = HISTORY_MAX_ENTRIES,
    explicit_note: str | None = None,
) -> dict[str, Any]:
    hist = load_json(history_path, {"schema_version": 1, "entries": []})
    entries: list[dict[str, Any]] = list(hist.get("entries") or [])
    new_ts = str(data.get("updated_at") or "")

    # Deduplicate by timestamp: replace the last entry if it matches the same run timestamp
    if entries and entries[-1].get("ts") == new_ts:
        prev_entry = entries[-2] if len(entries) >= 2 else None
        entry = build_history_entry(data, prev_entry=prev_entry, explicit_note=explicit_note)
        entries[-1] = entry
    else:
        prev_entry = entries[-1] if entries else None
        entry = build_history_entry(data, prev_entry=prev_entry, explicit_note=explicit_note)
        entries.append(entry)

    if len(entries) > max_entries:
        entries = entries[-max_entries:]
    hist["schema_version"] = 1
    hist["entries"] = entries
    save_json(history_path, hist)
    return entry


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Update Tahoe Roof Snow Load dashboard data and send daily report.")
    parser.add_argument("--dry-run", action="store_true", help="Fetch live data and preview email without writing files or sending email.")
    parser.add_argument("--skip-email", action="store_true", help="Update data.json/state.json without sending an email.")
    parser.add_argument("--scheduled-hourly", action="store_true", help="Send email at most once daily starting at 8:00 AM Pacific.")
    parser.add_argument("--force-season", action="store_true", help="Bypass the May 1 – Oct 31 off-season gate.")
    parser.add_argument("--reset-at", default=None, help="Manual snow-removal reset timestamp (ISO or date string).")
    parser.add_argument("--reset-load-psf", type=float, default=None, help="Manual remaining load in psf after clearing (default 0.0).")
    parser.add_argument("--data-file", default="data.json", help="Path to data.json")
    parser.add_argument("--state-file", default="state.json", help="Path to state.json")
    parser.add_argument("--history-file", default="history.json", help="Path to history.json")
    args = parser.parse_args(argv)

    now_pacific = datetime.now(PACIFIC_TZ)
    data_path = Path(args.data_file)
    state_path = Path(args.state_file)
    history_path = Path(args.history_file)
    existing_data = load_json(data_path, {})
    state = load_json(state_path, {
        "last_reset_at": None,
        "reset_load_psf": None,
        "reset_baseline_station_swe": None,
        "last_processed_gmail_msg_id": None,
        "last_processed_gmail_internal_date": 0,
        "last_processed_imap_uid": 0,
        "last_email_sent_date": None,
        "latest_photo_observation": existing_data.get("photo_baseline"),
        "last_run_at": None,
    })

    dashboard_url = os.environ.get("DASHBOARD_URL") or "https://tarunsingh5.github.io/tahoe-roof-snow-load/"
    report_to_email = os.environ.get("REPORT_TO_EMAIL") or ""

    # 1. Fetch live weather & station observations
    stations: list[dict[str, Any]] = []
    flfc1_obs_ts: str | None = None
    try:
        stations, flfc1_obs_ts = fetch_nohrsc_stations()
    except Exception as exc:
        print(f"Warning: NOHRSC fetch failed ({type(exc).__name__}); falling back to prior stations.", file=sys.stderr)
        stations = existing_data.get("stations") or []
        flfc1_obs_ts = existing_data.get("flfc1_obs_utc")

    flfc1 = next((s for s in stations if s["id"] == "FLFC1"), None)
    flfc1_swe = float(flfc1["swe"]) if flfc1 else float(existing_data.get("flfc1_obs_swe") or existing_data.get("base_swe_flat") or 0.0)

    try:
        ktvl_cli = fetch_ktvl_cli()
    except Exception as exc:
        print(f"Warning: KTVL CLI fetch failed ({type(exc).__name__}).", file=sys.stderr)
        ktvl_cli = existing_data.get("ktvl_cli") or {}

    try:
        alerts, weather_watch = fetch_nws_alerts()
    except Exception as exc:
        print(f"Warning: NWS alerts fetch failed ({type(exc).__name__}).", file=sys.stderr)
        alerts = existing_data.get("alerts") or []
        weather_watch = existing_data.get("weather_watch") or {
            "active": False,
            "title": "NWS Alerts",
            "badge": "Unavailable",
            "summary": "Unable to retrieve NWS alerts this run.",
        }

    forecast_days, all_hourly = fetch_open_meteo(now_pacific, existing_snowpack=(flfc1_swe > 0.05))

    # 2. Check seasonal gate before checking/sending emails
    should_run, season_reason = should_run_for_season(now_pacific, forecast_days, force_season=args.force_season)
    print(f"Seasonal gate: {season_reason}")
    if not should_run and not args.dry_run and not args.reset_at:
        print("Skipping update and email outside active snow season.")
        return 0

    # 3. Apply manual reset (if supplied via CLI / workflow_dispatch)
    if args.reset_at:
        dt = dateutil_parser.parse(args.reset_at)
        reset_dt = dt.replace(tzinfo=PACIFIC_TZ) if dt.tzinfo is None else dt.astimezone(PACIFIC_TZ)
        state["last_reset_at"] = reset_dt.isoformat(timespec="seconds")
        state["reset_load_psf"] = round(float(args.reset_load_psf if args.reset_load_psf is not None else 0.0), 1)
        state["reset_baseline_station_swe"] = flfc1_swe
        print(f"Manual reset applied: {state['last_reset_at']} -> {state['reset_load_psf']} psf")

    # 4. Check email replies for resets or roof photos (unless dry-run)
    if not args.dry_run and report_to_email:
        try:
            reply_info = check_email_replies(state, report_to_email, flfc1_swe)
            if reply_info["checked"]:
                print(f"Checked email replies via {reply_info['backend']}.")
        except Exception as exc:
            print(f"Warning: Reply check failed ({type(exc).__name__}).", file=sys.stderr)

    # 5. Compute effective baseline and build updated data.json
    base_swe_flat, base_source_note, reset_info = compute_effective_baseline(
        state,
        flfc1_swe,
        all_hourly,
        now_pacific,
        flfc1_obs_utc=flfc1_obs_ts,
    )
    summary = build_summary(forecast_days, base_swe_flat, DEFAULT_FOOTPRINT)

    photo_obs = state.get("latest_photo_observation") or existing_data.get("photo_baseline") or {
        "badge": "No photo yet",
        "header_chip": None,
        "bullets": [],
    }
    ice_dam_watch = {
        "badge": photo_obs.get("ice_badge") or (existing_data.get("ice_dam_watch") or {}).get("badge") or "Watch",
        "summary": photo_obs.get("ice_summary") or (existing_data.get("ice_dam_watch") or {}).get("summary") or "Monitor eaves for icicle growth.",
    }
    stations_header = (
        f"Nearby Observed SWE Stations (NOHRSC, {flfc1_obs_ts} UTC)"
        if flfc1_obs_ts
        else "Nearby Observed SWE Stations (NOHRSC)"
    )
    stations_note = (
        f"Latest published Sierra Nevada sensor readings ({flfc1_obs_ts} UTC). Fallen Leaf Lake matches Meyers' ~6,300 ft elevation."
        if flfc1_obs_ts
        else "Latest published Sierra Nevada sensor readings. Fallen Leaf Lake matches Meyers' ~6,300 ft elevation."
    )

    new_data: dict[str, Any] = {
        "schema_version": 1,
        "updated_at": now_pacific.isoformat(timespec="seconds"),
        "updated_display": now_pacific.strftime("%a, %b %-d, %Y (%-I:%M %p %Z)"),
        "property": {
            **(existing_data.get("property") or {
                "title": "Meyers / South Lake Tahoe Home",
                "subtitle": "Meyers / South Lake Tahoe, CA 96150 · 2,286 sq ft, 2-story, built 2004, ~4:12–5:12 comp shingle",
                "elevation_label": "Meyers · ~6,300 ft",
                "county_label": "El Dorado County, CA",
                "default_footprint_sqft": DEFAULT_FOOTPRINT,
                "design_pg_psf": DESIGN_PG,
                "design_pf_psf": DESIGN_PF,
            }),
            "monitor_threshold_psf": MONITOR_THRESHOLD,
            "clear_threshold_psf": CLEAR_THRESHOLD,
        },
        "base_swe_flat": base_swe_flat,
        "flfc1_obs_swe": round(flfc1_swe, 3),
        "flfc1_obs_utc": flfc1_obs_ts,
        "base_psf_override": None,
        "base_source_note": base_source_note,
        "reset_info": reset_info,
        "weather_watch": weather_watch,
        "ice_dam_watch": ice_dam_watch,
        "photo_baseline": {
            "badge": photo_obs.get("badge"),
            "header_chip": photo_obs.get("header_chip"),
            "bullets": photo_obs.get("bullets") or [],
        },
        "stations_header": stations_header,
        "stations_updated_note": stations_note,
        "stations": [
            {k: v for k, v in s.items() if k != "obs_ts_utc"}
            for s in stations
        ],
        "forecast_days": forecast_days,
        "alerts": alerts,
        "ktvl_cli": ktvl_cli,
        "summary": summary,
    }
    state["last_run_at"] = now_pacific.isoformat(timespec="seconds")

    subject, plain_body, html_body = render_email(new_data, dashboard_url)

    print(f"Updated baseline SWE (flat): {base_swe_flat:.2f}\" (FLFC1 live: {flfc1_swe:.2f}\")")
    print(
        f"Pitched (0.90/0.75): current {summary['pitched']['current_psf']:.1f} psf "
        f"({summary['pitched']['current_status']}), peak {summary['pitched']['peak_psf']:.1f} psf "
        f"on {summary['pitched']['peak_label']} ({summary['pitched']['peak_status']})"
    )
    print(
        f"Flat    (1.00/0.80): current {summary['flat']['current_psf']:.1f} psf "
        f"({summary['flat']['current_status']}), peak {summary['flat']['peak_psf']:.1f} psf "
        f"on {summary['flat']['peak_label']} ({summary['flat']['peak_status']})"
    )
    print(f"10-day totals: {summary['total_snow_in']:.2f}\" snow, {summary['total_rain_in']:.2f}\" rain, {summary['ros_days']} ROS days")
    print(f"Email Subject Preview: {subject}")

    if args.dry_run:
        print("\n--- DRY RUN: EMAIL PREVIEW ---")
        print(plain_body)
        print("--- END DRY RUN (no files written, no email sent) ---")
        return 0

    save_json(data_path, new_data)
    save_json(state_path, state)
    hist_entry = append_history_entry(history_path, new_data)
    print(f"Wrote {data_path}, {state_path}, and {history_path} ({hist_entry['delta_reason']}).")

    send_ok, send_reason = should_send_email(now_pacific, state, args.skip_email, args.scheduled_hourly)
    print(f"Email gate: {send_reason}")
    if not send_ok:
        return 0

    if not report_to_email:
        print("Skipping email send: REPORT_TO_EMAIL secret not set.")
        return 0
    if not (_oauth2_configured() or _app_password_configured()):
        print("Skipping email send: no Gmail credentials configured in secrets.")
        return 0

    backend_used = send_email_report(subject, plain_body, html_body, report_to_email)
    state["last_email_sent_date"] = now_pacific.strftime("%Y-%m-%d")
    save_json(state_path, state)
    print(f"Sent daily report email via {backend_used} (recorded last_email_sent_date={state['last_email_sent_date']}).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
