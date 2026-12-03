from __future__ import annotations

import json
import socket
import tempfile
import threading
import unittest
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib import parse, request

from showco.runtime import gui_schema
from showco.runtime.rehearsal import RehearsalRecsClient, RehearsalStreamoClient
from showco.runtime.server import make_server


class SmokeTests(unittest.TestCase):
    def test_toml_alone_adds_an_edit_page(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'gui.toml'
            path.write_text(
                gui_schema.DEFAULT_GUI_PATH.read_text()
                + """
[[pages]]
name = "edit-list"
title = "Edit list"

[[pages.sections]]
name = "names"
title = "Musician track labels"

[[pages.sections.elements]]
name = "tracks"
kind = "repeat"
source = "show.recs.channels"
empty_text = "No tracks available."

[[pages.sections.elements.children]]
name = "track_name"
kind = "text_field"
label = "Track label"
value = "item.name"
action = "recs-track-name"

[[pages.sections.elements]]
name = "save_names"
kind = "button"
label = "Store labels"
operation = "save_track_names"
"""
            )
            try:
                gui_schema.configure_gui(path)
                with running_rehearsal_server(
                    RehearsalRecsClient(), RehearsalStreamoClient()
                ) as url:
                    html = read_url(f'{url}/edit-list')
            finally:
                gui_schema.configure_gui(gui_schema.DEFAULT_GUI_PATH)

        self.assertIn('href="/edit-list"', html)
        self.assertIn('Musician track labels', html)
        self.assertIn('id="tracks"', html)
        self.assertIn('data-template="tracks-template"', html)
        self.assertIn('aria-label="Track label"', html)
        self.assertIn('>Store labels</button>', html)
        self.assertNotIn('class="calibrate-channel"', html)
        self.assertNotIn('new EventSource("/waveforms")', html)

    def test_rehearsal_server_serves_status_pages_and_accepts_actions(self) -> None:
        recs = RehearsalRecsClient()
        streamo = RehearsalStreamoClient()
        with running_rehearsal_server(recs, streamo) as url:
            channels = read_url(f'{url}/channels')
            self.assertIn('Recording channels', channels)
            with self.assertRaises(request.HTTPError) as removed:
                read_url(f'{url}/health')
            self.assertEqual(removed.exception.code, 404)

            status = read_json(f'{url}/status')
            self.assertEqual(status['recs']['service']['state'], 'connected')
            self.assertEqual(status['streamo']['service']['state'], 'connected')

            response = post_form(f'{url}/actions', {'action': 'streamo-mute'})
            self.assertEqual(response.status, 200)
            self.assertTrue(streamo.status().muted)

            actions = response.read().decode()
            self.assertIn('rehearsal streamo mute succeeded', actions)

    def test_rehearsal_server_exercises_recs_calibration(self) -> None:
        recs = RehearsalRecsClient()
        streamo = RehearsalStreamoClient()
        with running_rehearsal_server(recs, streamo) as url:
            response = post_form(f'{url}/actions', {'action': 'recs-calibrate'})

            self.assertEqual(response.status, 200)
            self.assertEqual(recs.calibration_count, 1)
            self.assertIn('rehearsal recs calibration 1', response.read().decode())

    def test_rehearsal_server_returns_track_name_result_as_json(self) -> None:
        recs = RehearsalRecsClient()
        streamo = RehearsalStreamoClient()
        with running_rehearsal_server(recs, streamo) as url:
            response = post_json_form(
                f'{url}/actions',
                {
                    'action': 'recs-track-name',
                    'device': 'X18',
                    'channel': '1',
                    'track_name': 'Lead Vocal',
                    'expected_name': '1',
                },
            )

            self.assertEqual(response.status, 200)
            self.assertEqual(
                json.loads(response.read()),
                {
                    'ok': True,
                    'message': 'rehearsal recs track name Lead Vocal',
                },
            )


@contextmanager
def running_rehearsal_server(
    recs: RehearsalRecsClient, streamo: RehearsalStreamoClient
) -> Iterator[str]:
    server = make_server(
        '127.0.0.1',
        unused_port(),
        recs=recs,
        streamo=streamo,
        streamo_enabled=True,
    )
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        host, port = server.server_address
        yield f'http://{host}:{port}'
    finally:
        stop_server(server, thread)


def read_url(url: str) -> str:
    with request.urlopen(url, timeout=2) as response:
        return response.read().decode()


def read_json(url: str) -> dict[str, object]:
    with request.urlopen(url, timeout=2) as response:
        return json.loads(response.read())


def post_form(url: str, form: dict[str, str]) -> object:
    data = parse.urlencode(form).encode()
    opener = request.build_opener(NoRedirectHandler)
    return opener.open(url, data=data, timeout=2)


def post_json_form(url: str, form: dict[str, str]) -> object:
    data = parse.urlencode(form).encode()
    request_data = request.Request(
        url, data=data, headers={'Accept': 'application/json'}
    )
    return request.urlopen(request_data, timeout=2)


def stop_server(server: ThreadingHTTPServer, thread: threading.Thread) -> None:
    server.shutdown()
    server.server_close()
    thread.join(timeout=2)


def unused_port() -> int:
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return int(sock.getsockname()[1])


class NoRedirectHandler(request.HTTPRedirectHandler):
    def redirect_request(
        self,
        req: request.Request,
        fp: object,
        code: int,
        msg: str,
        headers: object,
        newurl: str,
    ) -> request.Request | None:
        if code == 303:
            return request.Request(newurl, method='GET')
        return super().redirect_request(req, fp, code, msg, headers, newurl)


if __name__ == '__main__':
    unittest.main()
