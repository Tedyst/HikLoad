from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from xml.etree import ElementTree as ET

from pyhik.isapi import ISAPIError

from hikload.recorder import HikvisionServer


class RecorderHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, body, content_type="application/xml", status=200):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.end_headers()
        self.wfile.write(body)

    def body(self):
        return ET.fromstring(self.rfile.read(int(self.headers["Content-Length"])))

    def do_GET(self):
        if self.headers.get("Authorization") != "Basic dTpw":
            self.reply(b"", status=401)
        elif self.path == "/ISAPI/System/deviceInfo":
            self.reply(b'<h:DeviceInfo xmlns:h="urn:hik"><h:model>NVR</h:model></h:DeviceInfo>')
        elif self.path == "/ISAPI/Streaming/channels":
            self.reply(b"<StreamingChannelList><StreamingChannel><id>101</id>"
                       b"<channelName>Front</channelName></StreamingChannel></StreamingChannelList>")
        elif self.path == "/ISAPI/ContentMgmt/download":
            uri = self.body().findtext("{*}playbackURI")
            self.reply(uri.encode(), "video/mp4")
        else:
            self.reply(b"", status=404)

    def do_POST(self):
        if self.path != "/ISAPI/ContentMgmt/search":
            self.reply(b"", status=404)
            return
        query = self.body()
        position = int(query.findtext("{*}searchResultPosition"))
        self.server.positions.append(position)
        if self.server.repeat:
            position = 0
        minute = position + 1
        status = "MORE" if position == 0 else "OK"
        self.reply(f"""<CMSearchResult xmlns="urn:hik"><responseStatusStrg>{status}</responseStatusStrg>
            <matchList><searchMatchItem><timeSpan><startTime>2026-01-01T00:0{minute}:00Z</startTime>
            <endTime>2026-01-01T00:0{minute}:59Z</endTime></timeSpan><mediaSegmentDescriptor>
            <contentType>video</contentType><playbackURI>rtsp://camera/clip?a={minute}&amp;b=2</playbackURI>
            </mediaSegmentDescriptor></searchMatchItem></matchList></CMSearchResult>""".encode())


@contextmanager
def recorder(repeat=False):
    with HTTPServer(("127.0.0.1", 0), RecorderHandler) as server:
        server.repeat = repeat
        server.positions = []
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join()


class RecorderTests(unittest.TestCase):
    def test_cli_downloads_both_pages(self):
        with recorder() as server, TemporaryDirectory() as folder:
            subprocess.run([
                sys.executable, "-m", "hikload", "--server", f"http://127.0.0.1:{server.server_port}",
                "--username", "u", "--password", "p", "--downloads", folder,
                "--starttime", "2026-01-01", "--endtime", "2026-01-02", "--httptimeout", "3",
            ], check=True)
            files = sorted(Path(folder).glob("*.mp4"))
            self.assertEqual([f.read_bytes() for f in files],
                             [b"rtsp://camera/clip?a=1&b=2", b"rtsp://camera/clip?a=2&b=2"])
            self.assertEqual(server.positions, [0, 1])

    def test_non_advancing_search_terminates(self):
        with recorder(repeat=True) as server:
            with HikvisionServer(f"127.0.0.1:{server.server_port}", "u", "p") as client:
                with self.assertRaisesRegex(ISAPIError, "stopped advancing"):
                    client.search_recordings(101)
            self.assertEqual(server.positions, [0, 1, 0])
