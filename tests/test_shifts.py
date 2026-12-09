import unittest

from hockey_data.shifts import clock_seconds, parse_shift_game


def shift(player_id, team, start, end, period=1, name="Player"):
    return {
        "playerId": player_id,
        "teamAbbrev": team,
        "period": period,
        "startTime": start,
        "endTime": end,
        "firstName": name,
        "lastName": str(player_id),
    }


class ShiftParsingTests(unittest.TestCase):
    def test_clock(self):
        self.assertEqual(clock_seconds("00:34"), 34)
        self.assertEqual(clock_seconds("19:59"), 1199)

    def test_even_strength_toi(self):
        rows = [
            shift(1, "AAA", "00:00", "01:00"),
            shift(2, "AAA", "00:00", "01:00"),
            shift(3, "BBB", "00:00", "01:00"),
            shift(4, "BBB", "00:00", "01:00"),
        ]
        parsed = parse_shift_game(rows)
        self.assertEqual(parsed["toi"][1]["EV"], 60)
        self.assertEqual(parsed["toi"][1]["total"], 60)

    def test_power_play_and_penalty_kill(self):
        rows = [shift(player, "AAA", "00:00", "01:00") for player in (1, 2, 3, 4, 5)]
        rows += [shift(player, "BBB", "00:00", "01:00") for player in (6, 7, 8, 9)]
        parsed = parse_shift_game(rows)
        self.assertEqual(parsed["toi"][1]["PP"], 60)
        self.assertEqual(parsed["toi"][6]["SH"], 60)

    def test_empty_net_counts_as_even_strength(self):
        rows = [shift(player, "AAA", "00:00", "00:30") for player in (1, 2, 3, 4, 5, 6)]
        rows += [shift(player, "BBB", "00:00", "00:30") for player in (7, 8, 9, 10, 11)]
        parsed = parse_shift_game(rows)
        self.assertEqual(parsed["toi"][1]["EV"], 30)
        self.assertEqual(parsed["toi"][1]["PP"], 0)

    def test_goalie_shifts_are_excluded(self):
        rows = [
            shift(1, "AAA", "00:00", "01:00"),
            shift(2, "AAA", "00:00", "01:00"),
            shift(30, "AAA", "00:00", "20:00"),
        ]
        parsed = parse_shift_game(rows)
        self.assertNotIn(30, parsed["toi"])
        self.assertNotIn(30, parsed["players"])

    def test_periods_are_offsets(self):
        rows = [
            shift(1, "AAA", "19:00", "20:00", period=1),
            shift(1, "AAA", "00:00", "01:00", period=2),
            shift(2, "AAA", "19:00", "20:00", period=1),
            shift(2, "AAA", "00:00", "01:00", period=2),
            shift(3, "BBB", "19:00", "20:00", period=1),
            shift(3, "BBB", "00:00", "01:00", period=2),
            shift(4, "BBB", "19:00", "20:00", period=1),
            shift(4, "BBB", "00:00", "01:00", period=2),
        ]
        parsed = parse_shift_game(rows)
        self.assertEqual(parsed["toi"][1]["total"], 120)


TOI_HTML = """
<table>
<tr><td class="playerHeading + border" colspan="8">4 SCHNEIDER, BRADEN</td></tr>
<tr><td>Shift #</td><td>Per</td><td>Start</td><td>End</td><td>Duration</td><td>Event</td></tr>
<tr><td align="center">1</td><td align="center">1</td><td>1:15 / 18:45</td><td>1:51 / 18:09</td><td>00:36</td><td>&nbsp;</td></tr>
<tr><td align="center">2</td><td align="center">2</td><td>0:10 / 19:50</td><td>0:40 / 19:20</td><td>00:30</td><td>G</td></tr>
<tr><td align="center">1</td><td align="center">9</td><td>00:50</td><td>07:38</td><td>05:33</td><td>00:03</td></tr>
</table>
"""


class ToiReportTests(unittest.TestCase):
    def test_parses_shift_rows_and_skips_summary(self):
        from hockey_data.shifts import parse_toi_report

        rows = parse_toi_report(TOI_HTML, "NYR", {"exact": {}, "last": {}})
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["period"], 1)
        self.assertEqual(rows[0]["startTime"], "1:15")
        self.assertEqual(rows[1]["period"], 2)
        self.assertLess(rows[0]["playerId"], 0)

    def test_same_name_different_number_gets_distinct_keys(self):
        from hockey_data.shifts import parse_toi_report

        html = TOI_HTML.replace("4 SCHNEIDER, BRADEN", "25 PETTERSSON, ELIAS")
        first = parse_toi_report(html, "VAN", {"exact": {}, "last": {}})
        html2 = html.replace("25 PETTERSSON, ELIAS", "29 PETTERSSON, ELIAS")
        second = parse_toi_report(html2, "VAN", {"exact": {}, "last": {}})
        self.assertNotEqual(first[0]["playerId"], second[0]["playerId"])
