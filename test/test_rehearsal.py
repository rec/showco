from __future__ import annotations

import unittest

from showco.runtime import rehearsal


class RehearsalTests(unittest.TestCase):
    def test_show_phases_change_simulated_recording_and_music(self) -> None:
        recs = rehearsal.RehearsalRecsClient()
        streamo = rehearsal.RehearsalStreamoClient()
        music = rehearsal.music_controller(recs, streamo, [], [])
        self.addCleanup(music.close)
        original_session = recs.status().session_directory

        self.assertTrue(music.setup().ok)
        self.assertEqual(music.status().mode, 'setup')
        self.assertEqual(music.status().state, 'playing')
        self.assertTrue(recs.status().paused)
        paused_seconds = recs.status().recorded_seconds
        self.assertEqual(recs.status().recorded_seconds, paused_seconds)
        self.assertEqual(streamo.status().stream_state, 'stopped')

        self.assertTrue(music.record().ok)
        self.assertEqual(music.status().mode, 'record')
        self.assertEqual(music.status().state, 'stopped')
        self.assertFalse(recs.status().paused)
        self.assertNotEqual(recs.status().session_directory, original_session)

        self.assertTrue(music.teardown().ok)
        self.assertEqual(music.status().mode, 'teardown')
        self.assertEqual(music.status().state, 'playing')
        self.assertFalse(recs.status().paused)

    def test_rehearsal_recs_returns_recording_status(self) -> None:
        recs = rehearsal.RehearsalRecsClient()

        status = recs.status()

        self.assertEqual(status.service.state, 'connected')
        self.assertTrue(status.snapshot_available)
        self.assertEqual(len(status.channels), 18)
        self.assertIn('healthy', {c.state for c in status.channels})

    def test_rehearsal_streamo_actions_change_status(self) -> None:
        streamo = rehearsal.RehearsalStreamoClient()

        mute = streamo.action('mute')
        muted = streamo.status()
        stop = streamo.action('stop')
        stopped = streamo.status()

        self.assertTrue(mute.ok)
        self.assertTrue(stop.ok)
        self.assertTrue(muted.muted)
        self.assertEqual(muted.output_bitrate_kbps, 310.0)
        self.assertEqual(stopped.stream_state, 'stopped')

    def test_rehearsal_system_reports_temperature(self) -> None:
        status = rehearsal.RehearsalSystemMonitor().status()

        self.assertEqual(status.temperature_c, 48.5)
        self.assertIsNone(status.temperature_error)

    def test_rehearsal_mixer_reports_latency(self) -> None:
        status = rehearsal.RehearsalMixersMonitor().status(set(), {})

        self.assertEqual(status[0].name, 'X18')
        self.assertEqual(status[0].latency_ms, 4.2)
        self.assertEqual(status[1].name, 'Flow 8')
        self.assertEqual(status[1].state, 'waiting')


if __name__ == '__main__':
    unittest.main()
