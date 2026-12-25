#!/usr/bin/env python3
"""Unit tests for Tahoe Roof Snow Load calculations, parsers, seasonal gate, and privacy sanitization."""

from __future__ import annotations

import base64
from datetime import datetime
import json
from pathlib import Path
import sys
import unittest
from zoneinfo import ZoneInfo

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import update_snow_load as usl  # noqa: E402

PACIFIC_TZ = ZoneInfo("America/Los_Angeles")


class TestSnowLoadPhysicsAndBaseline(unittest.TestCase):
    def setUp(self) -> None:
        self.data = json.loads((REPO_ROOT / "data.json").read_text(encoding="utf-8"))
        self.dec23_forecast_days = [
            {"date": "2026-12-23", "label": "Wed 12/23", "hi": 36, "lo":  7, "snow":  0.00, "rain": 0.00, "slr": 12, "snowLevel": "Dry",         "cond": "Cloudy & cold", "ros": False},
            {"date": "2026-12-24", "label": "Thu 12/24", "hi": 39, "lo": 24, "snow":  0.95, "rain": 0.00, "slr": 11, "snowLevel": "~5,800 ft",   "cond": "Watch starts",  "ros": False},
            {"date": "2026-12-25", "label": "Fri 12/25", "hi": 38, "lo": 21, "snow":  4.98, "rain": 0.02, "slr": 10, "snowLevel": "~5,500 ft",   "cond": "Watch thru AM", "ros": False},
            {"date": "2026-12-26", "label": "Sat 12/26", "hi": 41, "lo": 23, "snow":  5.50, "rain": 1.34, "slr":  9, "snowLevel": "6,200–7,000", "cond": "ROS spike",     "ros": True},
            {"date": "2026-12-27", "label": "Sun 12/27", "hi": 33, "lo": 14, "snow":  0.23, "rain": 0.00, "slr": 12, "snowLevel": "~5,000 ft",   "cond": "Mostly sunny",  "ros": False},
            {"date": "2026-12-28", "label": "Mon 12/28", "hi": 38, "lo": 13, "snow":  1.17, "rain": 0.00, "slr": 11, "snowLevel": "~5,500 ft",   "cond": "Light snow",    "ros": False},
            {"date": "2026-12-29", "label": "Tue 12/29", "hi": 39, "lo": 21, "snow": 10.80, "rain": 0.02, "slr": 10, "snowLevel": "~5,600 ft",   "cond": "Heavy snow",    "ros": False},
            {"date": "2026-12-30", "label": "Wed 12/30", "hi": 40, "lo": 29, "snow": 16.16, "rain": 0.30, "slr":  9, "snowLevel": "6,000–6,400", "cond": "Heavy wet",     "ros": True},
            {"date": "2026-12-31", "label": "Thu 12/31", "hi": 40, "lo": 30, "snow":  3.74, "rain": 0.03, "slr":  9, "snowLevel": "~6,000 ft",   "cond": "Light snow",    "ros": False},
            {"date": "2027-01-01", "label": "Fri 1/1",   "hi": 39, "lo": 30, "snow": 17.99, "rain": 0.30, "slr":  9, "snowLevel": "6,100–6,500", "cond": "Heavy wet",     "ros": True},
            {"date": "2027-01-02", "label": "Sat 1/2",   "hi": 39, "lo": 25, "snow":  5.20, "rain": 0.19, "slr":  9, "snowLevel": "6,000–6,500", "cond": "Snow to rain",  "ros": True},
        ]

    def test_dec23_baseline_summary_exact_match(self) -> None:
        summary = usl.build_summary(
            self.dec23_forecast_days,
            1.20,
            1850,
        )
        # Pitched (0.90 / 0.75, 35% sponge cap)
        self.assertEqual(summary["pitched"]["current_psf"], 5.6)
        self.assertEqual(summary["pitched"]["current_pct_pf"], 5.3)
        self.assertEqual(summary["pitched"]["current_lbs"], 10390)
        self.assertEqual(summary["pitched"]["current_status"], "SAFE")
        self.assertEqual(summary["pitched"]["peak_psf"], 46.6)
        self.assertEqual(summary["pitched"]["peak_pct_pf"], 44.3)
        self.assertEqual(summary["pitched"]["peak_lbs"], 86144)
        self.assertEqual(summary["pitched"]["peak_status"], "MONITOR")
        self.assertEqual(summary["pitched"]["peak_label"], "Sat 1/2")

        # Flat / Ground (1.00 / 0.80, 45% sponge cap)
        self.assertEqual(summary["flat"]["current_psf"], 6.2)
        self.assertEqual(summary["flat"]["current_pct_pf"], 5.9)
        self.assertEqual(summary["flat"]["current_lbs"], 11544)
        self.assertEqual(summary["flat"]["current_status"], "SAFE")
        self.assertEqual(summary["flat"]["peak_psf"], 52.8)
        self.assertEqual(summary["flat"]["peak_pct_pf"], 50.3)
        self.assertEqual(summary["flat"]["peak_lbs"], 97631)
        self.assertEqual(summary["flat"]["peak_status"], "MONITOR")
        self.assertEqual(summary["flat"]["peak_label"], "Sat 1/2")

        # Storm totals
        self.assertEqual(summary["total_snow_in"], 66.72)
        self.assertEqual(summary["total_rain_in"], 2.2)
        self.assertEqual(summary["ros_days"], 4)

    def test_live_data_json_self_consistent(self) -> None:
        summary = usl.build_summary(
            self.data["forecast_days"],
            self.data["base_swe_flat"],
            self.data["property"]["default_footprint_sqft"],
        )
        self.assertEqual(self.data["summary"], summary)

    def test_status_thresholds(self) -> None:
        self.assertEqual(usl.classify_status(0.0), "SAFE")
        self.assertEqual(usl.classify_status(39.9), "SAFE")
        self.assertEqual(usl.classify_status(40.0), "MONITOR")
        self.assertEqual(usl.classify_status(54.9), "MONITOR")
        self.assertEqual(usl.classify_status(55.0), "CLEAR ROOF")
        self.assertEqual(usl.classify_status(110.0), "CLEAR ROOF")

    def test_melt_model_warm_sunny_vs_cold_storm(self) -> None:
        # Warm sunny clear day (~38/27 F, 500 W/m^2 midday sun)
        warm_sunny = [
            {"temp_f": 27.0 + (11.0 if 10 <= h <= 16 else 0.0), "sw": 480.0 if 10 <= h <= 15 else 0.0}
            for h in range(24)
        ]
        m_pitched_warm = usl.compute_day_melt_swe(warm_sunny, 38.0, 27.0, 0.0, 0.0, "pitched")
        m_flat_warm = usl.compute_day_melt_swe(warm_sunny, 38.0, 27.0, 0.0, 0.0, "flat")
        self.assertGreater(m_pitched_warm * 5.2, 0.5)
        self.assertLess(m_pitched_warm * 5.2, 1.4)
        self.assertGreater(m_pitched_warm, m_flat_warm)

        # Cold overcast storm day (26/11 F, heavy snow)
        cold_storm = [{"temp_f": 20.0 + (6.0 if 11 <= h <= 15 else 0.0), "sw": 90.0 if 11 <= h <= 14 else 0.0} for h in range(24)]
        m_cold = usl.compute_day_melt_swe(cold_storm, 26.0, 11.0, 1.5, 0.0, "pitched")
        self.assertLess(m_cold * 5.2, 0.05)

        # Bright sunny afternoon topping out at 32 F should still produce modest dripping
        sunny_32 = [{"temp_f": 32.0 if 12 <= h <= 15 else 15.0, "sw": 500.0 if 10 <= h <= 15 else 0.0} for h in range(24)]
        m_drip = usl.compute_day_melt_swe(sunny_32, 32.0, 1.0, 0.0, 0.0, "pitched")
        self.assertGreater(m_drip * 5.2, 0.05)

    def test_warm_rain_advective_melt(self) -> None:
        dry_hrs = [{"temp_f": 38.0, "sw": 0.0, "rain": 0.0} for _ in range(24)]
        rain_hrs = [{"temp_f": 38.0, "sw": 0.0, "rain": 0.25 if h < 16 else 0.0} for h in range(24)]  # 4.0" total
        m_dry = usl.compute_day_melt_swe(dry_hrs, 38.0, 34.0, 0.0, 0.0, "pitched")
        m_rain = usl.compute_day_melt_swe(rain_hrs, 38.0, 34.0, 0.0, 4.0, "pitched")
        # Cloud/storm scaling reduces dry melt, while 4.0" rain at +6 F adds 0.007 * 4.0 * 6 = 0.168" SWE advective melt
        expected_advective = usl.RAIN_MELT_COEFF * 4.0 * 6.0
        self.assertAlmostEqual(m_rain - (m_dry * 0.35), expected_advective, places=3)

    def test_bare_roof_retains_zero_rain(self) -> None:
        days = [
            {"date": "2026-12-30", "label": "Wed 12/30", "hi": 38, "lo": 34, "snow": 0.0, "rain": 4.0, "slr": 9},
        ]
        for mode in ("pitched", "flat"):
            series = usl.compute_series(days, 0.0, mode, include_melt=False)
            self.assertEqual(series[0]["addedPsf"], 0.0)
            self.assertEqual(series[0]["cumPsf"], 0.0)
            self.assertEqual(series[0]["rainKeptIn"], 0.0)
            self.assertAlmostEqual(series[0]["rainRunoffIn"], 4.0, places=3)
            self.assertTrue(series[0]["rainCapped"])

    def test_sponge_cap_limits_rain_retention(self) -> None:
        days = [
            {"date": "2026-12-30", "label": "Wed 12/30", "hi": 36, "lo": 33, "snow": 0.0, "rain": 4.03, "slr": 9},
        ]
        s_pitched = usl.compute_series(days, 1.5, "pitched", include_melt=False)
        solid_p = 1.5 * 0.90
        self.assertAlmostEqual(s_pitched[0]["rainKeptIn"], round(solid_p * 0.35, 3), places=3)
        self.assertTrue(s_pitched[0]["rainCapped"])
        self.assertAlmostEqual(s_pitched[0]["cumPsf"], solid_p * 1.35 * 5.2, places=2)

        s_flat = usl.compute_series(days, 1.5, "flat", include_melt=False)
        self.assertAlmostEqual(s_flat[0]["rainKeptIn"], round(1.5 * 0.45, 3), places=3)
        self.assertTrue(s_flat[0]["rainCapped"])
        self.assertAlmostEqual(s_flat[0]["cumPsf"], 1.5 * 1.45 * 5.2, places=2)

    def test_overnight_refreeze_vs_warm_night_saturation(self) -> None:
        warm_days = [
            {"date": "2026-12-30", "label": "Wed 12/30", "hi": 36, "lo": 33, "snow": 0.0, "rain": 2.0, "slr": 9},
            {"date": "2026-12-31", "label": "Thu 12/31", "hi": 36, "lo": 33, "snow": 0.0, "rain": 2.0, "slr": 9},
        ]
        cold_days = [
            {"date": "2026-12-30", "label": "Wed 12/30", "hi": 36, "lo": 18, "snow": 0.0, "rain": 2.0, "slr": 9},
            {"date": "2026-12-31", "label": "Thu 12/31", "hi": 36, "lo": 18, "snow": 0.0, "rain": 2.0, "slr": 9},
        ]
        s_warm = usl.compute_series(warm_days, 2.0, "pitched", include_melt=False)
        s_cold = usl.compute_series(cold_days, 2.0, "pitched", include_melt=False)
        # Warm night stays saturated on day 2 so day 2 rain drains
        self.assertEqual(s_warm[1]["rainKeptIn"], 0.0)
        # Hard freeze refreezes day 1 liquid into solid matrix, creating new sponge capacity on day 2
        self.assertGreater(s_cold[1]["rainKeptIn"], 0.5)
        self.assertGreater(s_cold[1]["cumPsf"], s_warm[1]["cumPsf"])

    def test_flfc1_realtime_bridge_and_reset_precedence(self) -> None:
        now_p = datetime(2026, 12, 24, 10, 30, tzinfo=PACIFIC_TZ)
        # FLFC1 2026-12-24 06 UTC == 2026-12-23 22:00 PST
        obs_dt = usl.parse_nohrsc_obs_utc("2026-12-24 06")
        self.assertIsNotNone(obs_dt)
        assert obs_dt is not None
        self.assertEqual(obs_dt.strftime("%Y-%m-%d %H:%M"), "2026-12-23 22:00")

        hourly = [
            {"time": datetime(2026, 12, 23, 22, 0, tzinfo=PACIFIC_TZ), "snow_swe": 0.5, "rain": 0.0, "temp_f": 28.0, "sw": 0.0},  # at obs time (excluded)
            {"time": datetime(2026, 12, 24, 2, 0, tzinfo=PACIFIC_TZ), "snow_swe": 0.4, "rain": 0.0, "temp_f": 28.0, "sw": 0.0},   # included
            {"time": datetime(2026, 12, 24, 10, 0, tzinfo=PACIFIC_TZ), "snow_swe": 0.9, "rain": 0.0, "temp_f": 28.0, "sw": 0.0},  # current hour (excluded, belongs to forecast_days[0])
        ]
        bridged, note, _ = usl.compute_effective_baseline(
            {"last_reset_at": None},
            1.0,
            hourly,
            now_p,
            flfc1_obs_utc="2026-12-24 06",
        )
        self.assertAlmostEqual(bridged, 1.4, places=3)
        self.assertIn("+0.40\" SWE", note)

        # Active reset overrides FLFC1 bridge
        reset_swe, reset_note, reset_info = usl.compute_effective_baseline(
            {"last_reset_at": "2026-12-24T01:00:00-08:00", "reset_load_psf": 0.0},
            1.0,
            hourly,
            now_p,
            flfc1_obs_utc="2026-12-24 06",
        )
        self.assertAlmostEqual(reset_swe, 0.4, places=3)
        self.assertIn("Baseline reset", reset_note)
        self.assertIsNotNone(reset_info["last_reset_at"])

    def test_compute_series_never_melts_below_zero(self) -> None:
        days = [
            {"date": "2026-12-23", "label": "Wed 12/23", "snow": 0.0, "rain": 0.0, "slr": 10, "meltSwePitched": 5.0, "meltSweFlat": 5.0},
        ]
        series = usl.compute_series(days, 0.5, "pitched", include_melt=True)
        self.assertEqual(series[0]["cumPsf"], 0.0)
        self.assertAlmostEqual(series[0]["meltSwe"], 0.45, places=4)

    def test_include_melt_toggle_matches_upper_bound(self) -> None:
        days = [
            {"date": "2026-12-23", "label": "Wed 12/23", "snow": 0.0, "rain": 0.0, "slr": 10, "meltSwePitched": 0.15, "meltSweFlat": 0.10},
            {"date": "2026-12-24", "label": "Thu 12/24", "snow": 10.0, "rain": 0.0, "slr": 10, "meltSwePitched": 0.05, "meltSweFlat": 0.03},
        ]
        s_melt = usl.compute_series(days, 1.0, "pitched", include_melt=True)
        s_nomelt = usl.compute_series(days, 1.0, "pitched", include_melt=False)
        self.assertTrue(all(d["meltPsf"] == 0.0 for d in s_nomelt))
        self.assertGreater(s_nomelt[-1]["cumPsf"], s_melt[-1]["cumPsf"])
        summary = usl.build_summary(days, 1.0)
        self.assertGreaterEqual(summary["pitched"]["peak_psf_no_melt"], summary["pitched"]["peak_psf"])
        self.assertGreater(summary["pitched"]["total_melt_psf"], 0.0)

    def test_build_summary_separates_right_now_from_today_eod(self) -> None:
        # Base SWE 1.359" flat -> 6.36 psf pitched right now; afternoon melt removes 0.1092" -> 5.79 psf EOD
        days_melt = [
            {"date": "2026-12-25", "label": "Fri 12/25", "snow": 0.0, "rain": 0.0, "slr": 10, "hi": 35, "lo": 23, "meltSwePitched": 0.1092, "meltSweFlat": 0.0655},
        ]
        s1 = usl.build_summary(days_melt, 1.359, 1850)
        self.assertEqual(s1["pitched"]["current_psf"], 6.4)
        self.assertEqual(s1["pitched"]["today_eod_psf"], 5.8)
        self.assertEqual(s1["flat"]["current_psf"], 7.1)
        self.assertEqual(s1["flat"]["today_eod_psf"], 6.7)

        # Remaining afternoon storm snow increases EOD relative to right-now load
        days_storm = [
            {"date": "2026-12-25", "label": "Fri 12/25", "snow": 5.0, "rain": 0.0, "slr": 10, "hi": 30, "lo": 20, "meltSwePitched": 0.0, "meltSweFlat": 0.0},
        ]
        s2 = usl.build_summary(days_storm, 1.0, 1850)
        self.assertEqual(s2["pitched"]["current_psf"], 4.7)
        self.assertEqual(s2["pitched"]["today_eod_psf"], 7.0)


class TestSeasonalGate(unittest.TestCase):
    def test_active_season_nov_through_apr(self) -> None:
        for month in (11, 12, 1, 2, 3, 4):
            dt = datetime(2026, month, 15, 8, 0, tzinfo=PACIFIC_TZ)
            run, _ = usl.should_run_for_season(dt, [{"snow": 0.0}])
            self.assertTrue(run, f"Expected active season for month {month}")

    def test_off_season_skips_dry(self) -> None:
        for month in (5, 6, 7, 8, 9, 10):
            dt = datetime(2026, month, 15, 8, 0, tzinfo=PACIFIC_TZ)
            run, _ = usl.should_run_for_season(dt, [{"snow": 0.2}, {"snow": 0.3}])
            self.assertFalse(run, f"Expected off-season skip for month {month}")

    def test_off_season_runs_for_snowstorm(self) -> None:
        dt = datetime(2026, 6, 10, 8, 0, tzinfo=PACIFIC_TZ)
        run, reason = usl.should_run_for_season(dt, [{"snow": 0.5}, {"snow": 1.2}])
        self.assertTrue(run)
        self.assertIn("override", reason.lower())

    def test_force_season_overrides_off_season(self) -> None:
        dt = datetime(2026, 8, 1, 8, 0, tzinfo=PACIFIC_TZ)
        run, _ = usl.should_run_for_season(dt, [{"snow": 0.0}], force_season=True)
        self.assertTrue(run)


class TestReplyParser(unittest.TestCase):
    def test_is_user_reply_message_filters_non_replies_and_bots(self) -> None:
        self.assertFalse(
            usl.is_user_reply_message(
                "Tahoe Roof Snow Load Report — Dec 23, 2026: 6.2 psf (SAFE)",
                None,
                is_bot=False,
            )
        )
        self.assertTrue(
            usl.is_user_reply_message(
                "Re: Tahoe Roof Snow Load Report — Dec 23, 2026: 6.2 psf (SAFE)",
                None,
                is_bot=False,
            )
        )
        self.assertTrue(
            usl.is_user_reply_message(
                "Snow update",
                "<msg-id@example.com>",
                is_bot=False,
            )
        )
        self.assertFalse(
            usl.is_user_reply_message(
                "Re: Tahoe Roof Snow Load Report — Dec 23, 2026: 6.2 psf (SAFE)",
                "<msg-id@example.com>",
                is_bot=True,
            )
        )

    def test_full_clear_with_date_and_time(self) -> None:
        email_dt = datetime(2026, 12, 27, 16, 15, tzinfo=PACIFIC_TZ)
        body = "Roof cleared Dec 27 at 2 PM.\n\nOn Sun, Dec 27, 2026 wrote:\n> old report"
        parsed = usl.parse_reset_command(body, email_dt)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed["reset_load_psf"], 0.0)
        self.assertTrue(parsed["reset_at"].startswith("2026-12-27T14:00:00"))

    def test_partial_clear_with_psf(self) -> None:
        email_dt = datetime(2026, 12, 28, 9, 0, tzinfo=PACIFIC_TZ)
        body = "Crew did a partial snow removal yesterday at 3:30 PM, down to 12.5 psf remaining."
        parsed = usl.parse_reset_command(body, email_dt)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed["reset_load_psf"], 12.5)
        self.assertTrue(parsed["reset_at"].startswith("2026-12-27T15:30:00"))

    def test_ignores_unrelated_reply_and_quoted_footer(self) -> None:
        email_dt = datetime(2026, 12, 24, 9, 0, tzinfo=PACIFIC_TZ)
        body = (
            "Thanks, looks good!\n"
            "Reply to this email with a roof photo to refine depth, or reply with the date/time snow removal occurred.\n"
            "> Tahoe Roof Snow Load Report\n"
            "> roof cleared Dec 1"
        )
        self.assertIsNone(usl.parse_reset_command(body, email_dt))

    def test_ignores_automated_report_body_with_reset_instructions(self) -> None:
        email_dt = datetime(2026, 12, 23, 8, 42, tzinfo=PACIFIC_TZ)
        body = (
            "Tahoe Roof Snow Load Report — Wednesday, December 23, 2026 (8:41 AM PST)\n"
            "Current Load — SAFE\n"
            "10-Day Projected Peak (through Sat, Jan 2, 2027)\n"
            "---\n"
            "Need to refine or reset this tracker? Reply to this email with a photo of the roof "
            "or tell me the date/time roof snow removal occurred to reset the baseline to 0 psf.\n"
        )
        self.assertIsNone(usl.parse_reset_command(body, email_dt))

    def test_ignores_inline_report_instructions_without_header(self) -> None:
        email_dt = datetime(2026, 12, 23, 8, 42, tzinfo=PACIFIC_TZ)
        body = (
            "Check completed. 10-Day Projected Peak looks manageable.\n"
            "Please tell me the date/time roof snow removal occurred to reset the baseline to 0 psf.\n"
        )
        self.assertIsNone(usl.parse_reset_command(body, email_dt))



class TestWeatherParsers(unittest.TestCase):
    def test_nohrsc_html_parser(self) -> None:
        sample = """
        <table>
          <tr><td class="desc" title="(38.93410 N, -120.05460 W)"><a href="#">FLFC1</a></td><td>2026-12-23 06</td><td>1.000</td><td>6260</td><td class="desc">FALLEN LEAF LAKE</td></tr>
          <tr><td class="desc"><a href="#">THOC1</a></td><td>2026-12-23 06</td><td>2.300</td><td>6791</td><td class="desc">TAHOE CITY CROSS</td></tr>
          <tr><td class="desc"><a href="#">HGNC1</a></td><td>2026-12-23 06</td><td>3.200</td><td>7792</td><td class="desc">HAGAN'S MEADOW SNOTEL</td></tr>
          <tr><td class="desc"><a href="#">HVNC1</a></td><td>2026-12-23 06</td><td>5.600</td><td>8573</td><td class="desc">HEAVENLY VALLEY SNOTEL</td></tr>
          <tr><td class="desc"><a href="#">ECOC1</a></td><td>2026-12-23 06</td><td>8.300</td><td>7651</td><td class="desc">ECHO PEAK</td></tr>
        </table>
        """
        stations, ts = usl.parse_nohrsc_html(sample)
        self.assertEqual(len(stations), 5)
        self.assertEqual(ts, "2026-12-23 06")
        self.assertEqual(stations[0]["id"], "FLFC1")
        self.assertEqual(stations[0]["swe"], 1.0)
        self.assertEqual(stations[0]["elev"], "6,260 ft")
        self.assertTrue(stations[0]["highlight"])

    def test_ktvl_cli_parser(self) -> None:
        sample = """<pre>
...THE SOUTH LAKE TAHOE CA CLIMATE SUMMARY FOR DECEMBER 22 2026...
TEMPERATURE (F)
 YESTERDAY
  MAXIMUM         27    110 PM
  MINIMUM         -2    444 AM
PRECIPITATION (IN)
  YESTERDAY        0.37
  HIGHEST GUST SPEED  51
</pre>"""
        parsed = usl.parse_ktvl_cli_text(sample)
        self.assertEqual(parsed["date"], "2026-12-22")
        self.assertEqual(parsed["precip_in"], 0.37)
        self.assertEqual(parsed["max_temp_f"], 27)
        self.assertEqual(parsed["min_temp_f"], -2)
        self.assertEqual(parsed["peak_gust_mph"], 51)

    def test_to_feet_unit_conversion(self) -> None:
        self.assertAlmostEqual(usl._to_feet(5500.0, "ft"), 5500.0)
        self.assertAlmostEqual(usl._to_feet(1920.0, "m"), 1920.0 * 3.28084, places=2)
        self.assertIsNone(usl._to_feet(None, "ft"))
        self.assertIsNone(usl._to_feet(None, "m"))


class TestSanitizationAudit(unittest.TestCase):
    def test_no_sensitive_strings_in_repo(self) -> None:
        # Base64-encoded forbidden tokens so this test file itself contains no literal PII
        forbidden_b64 = [
            "MTA3NQ==",                 # street number
            "bW9oYXdr",                 # street name
            "aG9waQ==",                 # cross street
            "MDM0ODI1MDIxMDAw",         # APN
            "dGFydW40NQ==",             # personal email prefix
            "YmFzaW5hbmRiZXlvbmQ=",     # vendor domain/name
            "c2FyYWggZ2FsbGFnaGVy",     # vendor contact name
            "cmVkZmlu",                 # listing reference
        ]
        forbidden = [base64.b64decode(x).decode("utf-8").lower() for x in forbidden_b64]

        offenders: list[str] = []
        for path in REPO_ROOT.rglob("*"):
            if not path.is_file():
                continue
            if ".git" in path.parts or "__pycache__" in path.parts:
                continue
            try:
                content = path.read_text(encoding="utf-8").lower()
            except UnicodeDecodeError:
                continue
            for token in forbidden:
                if token in content:
                    offenders.append(f"{path.relative_to(REPO_ROOT)} contains forbidden token")
        self.assertEqual(offenders, [], f"Sanitization audit failed: {offenders}")


class TestEmailScheduleGuard(unittest.TestCase):
    def test_scheduled_hourly_before_8am_skips_email(self) -> None:
        dt = datetime(2026, 12, 24, 7, 5, tzinfo=PACIFIC_TZ)
        send, _ = usl.should_send_email(dt, {"last_email_sent_date": None}, skip_email=False, scheduled_hourly=True)
        self.assertFalse(send)

    def test_scheduled_hourly_at_8am_sends_once(self) -> None:
        dt = datetime(2026, 12, 24, 8, 5, tzinfo=PACIFIC_TZ)
        send, _ = usl.should_send_email(dt, {"last_email_sent_date": "2026-12-23"}, skip_email=False, scheduled_hourly=True)
        self.assertTrue(send)

    def test_scheduled_hourly_at_9am_skips_if_already_sent(self) -> None:
        dt = datetime(2026, 12, 24, 9, 5, tzinfo=PACIFIC_TZ)
        send, _ = usl.should_send_email(dt, {"last_email_sent_date": "2026-12-24"}, skip_email=False, scheduled_hourly=True)
        self.assertFalse(send)

    def test_scheduled_hourly_at_9am_recovers_if_8am_missed(self) -> None:
        dt = datetime(2026, 12, 24, 9, 5, tzinfo=PACIFIC_TZ)
        send, _ = usl.should_send_email(dt, {"last_email_sent_date": "2026-12-23"}, skip_email=False, scheduled_hourly=True)
        self.assertTrue(send)

    def test_manual_run_sends_even_if_already_sent_today(self) -> None:
        dt = datetime(2026, 12, 24, 15, 0, tzinfo=PACIFIC_TZ)
        send, _ = usl.should_send_email(dt, {"last_email_sent_date": "2026-12-24"}, skip_email=False, scheduled_hourly=False)
        self.assertTrue(send)

    def test_skip_email_flag_always_skips(self) -> None:
        dt = datetime(2026, 12, 24, 8, 5, tzinfo=PACIFIC_TZ)
        send, _ = usl.should_send_email(dt, {"last_email_sent_date": None}, skip_email=True, scheduled_hourly=False)
        self.assertFalse(send)


class TestForecastHistory(unittest.TestCase):
    def test_diff_reason_variants(self) -> None:
        base = {
            "base_swe_flat": 1.0,
            "pitched_peak": 56.0,
            "reset_active": False,
            "days": {
                "2026-12-31": {"label": "Thu 12/31", "snow": 13.6, "rain": 1.18},
                "2027-01-01": {"label": "Fri 1/1", "snow": 23.7, "rain": 0.0},
            },
        }
        # Initial entry
        r0, t0 = usl.compute_history_diff_reason(None, base)
        self.assertEqual(t0, "initial")
        self.assertIn("Initial", r0)

        # Explicit physics note
        rp, tp = usl.compute_history_diff_reason(base, base, explicit_note="Model upgrade")
        self.assertEqual((rp, tp), ("Model upgrade", "physics"))

        # Reset active
        reset_curr = {**base, "reset_active": True}
        rr, tr = usl.compute_history_diff_reason(base, reset_curr)
        self.assertEqual(tr, "reset")
        self.assertIn("reset", rr.lower())

        # Major storm drop + new Day 10
        drop_curr = {
            "base_swe_flat": 1.0,
            "pitched_peak": 24.0,
            "reset_active": False,
            "days": {
                "2026-12-31": {"label": "Thu 12/31", "snow": 4.2, "rain": 1.03},
                "2027-01-01": {"label": "Fri 1/1", "snow": 10.8, "rain": 0.0},
                "2027-01-03": {"label": "Sun 1/3", "snow": 5.5, "rain": 0.4},
            },
        }
        rd, td = usl.compute_history_diff_reason(base, drop_curr)
        self.assertEqual(td, "major_shift")
        self.assertIn("Fri 1/1 -12.9\" snow", rd)
        self.assertIn("New Sun 1/3", rd)

        # Steady forecast
        rs, ts = usl.compute_history_diff_reason(base, {**base, "pitched_peak": 56.2})
        self.assertEqual(ts, "steady")
        self.assertIn("Minimal", rs)

    def test_append_history_dedupes_and_caps(self) -> None:
        import tempfile
        with tempfile.TemporaryDirectory() as tmpdir:
            hp = Path(tmpdir) / "history.json"
            sample = {
                "updated_at": "2026-12-24T10:00:00-08:00",
                "base_swe_flat": 1.1,
                "reset_info": {"last_reset_at": None},
                "forecast_days": [{"date": "2026-12-25", "label": "Fri 12/25", "snow": 5.0, "rain": 0.0, "hi": 34, "lo": 20}],
                "summary": {
                    "total_snow_in": 5.0,
                    "total_rain_in": 0.0,
                    "ros_days": 0,
                    "pitched": {"current_psf": 5.0, "peak_psf": 7.5, "peak_psf_no_melt": 7.8, "peak_label": "Fri 12/25", "peak_status": "SAFE"},
                    "flat": {"current_psf": 5.7, "peak_psf": 8.4, "peak_label": "Fri 12/25"},
                },
            }
            usl.append_history_entry(hp, sample, max_entries=3)
            # Same timestamp should replace rather than duplicate
            usl.append_history_entry(hp, {**sample, "base_swe_flat": 1.2}, max_entries=3)
            hist = json.loads(hp.read_text(encoding="utf-8"))
            self.assertEqual(len(hist["entries"]), 1)
            self.assertEqual(hist["entries"][0]["base_swe_flat"], 1.2)

            # Adding 3 more timestamps enforces max_entries=3
            for hr in (11, 12, 13):
                usl.append_history_entry(hp, {**sample, "updated_at": f"2026-12-24T{hr:02d}:00:00-08:00"}, max_entries=3)
            hist = json.loads(hp.read_text(encoding="utf-8"))
            self.assertEqual(len(hist["entries"]), 3)
            self.assertEqual(hist["entries"][0]["ts"], "2026-12-24T11:00:00-08:00")
            self.assertEqual(hist["entries"][-1]["ts"], "2026-12-24T13:00:00-08:00")


if __name__ == "__main__":
    unittest.main()
