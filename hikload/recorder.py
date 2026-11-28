from urllib.parse import quote, urlsplit
from uuid import uuid4
from xml.etree import ElementTree as ET
from xml.parsers.expat import ExpatError

import xmltodict
from pyhik.isapi import HTTPMethod, ISAPIClient, ISAPIError, parse_sub_status
from requests.adapters import HTTPAdapter


SCHEMA = "http://www.hikvision.com/ver20/XMLSchema"


class _TimeoutAdapter(HTTPAdapter):
    def __init__(self, timeout):
        super().__init__()
        self.timeout = timeout

    def send(self, request, **kwargs):
        kwargs["timeout"] = self.timeout
        return super().send(request, **kwargs)


class HikvisionServer(ISAPIClient):
    def __init__(self, host, user, password, httptimeout=None):
        address = (host or "").strip()
        parsed = urlsplit(address if "://" in address else "//" + address)
        secure = parsed.scheme == "https"
        super().__init__(address, port=443 if secure else 80, username=user,
                         password=password, ssl=secure)
        if parsed.hostname and ":" in parsed.hostname:
            self.base_url = f"{parsed.scheme or 'http'}://[{self.host}]:{self.port}"
        # pyHik 0.5 sets a fixed timeout on every request. Apply the CLI
        # inactivity timeout (including unlimited) to this recorder only.
        self._session.mount(self.base_url + "/", _TimeoutAdapter(httptimeout))

    def _parse_xml(self, text):
        # Firmware may qualify the same ISAPI element with a default or named namespace.
        try:
            return xmltodict.parse(text, process_namespaces=True, namespace_separator="}",
                                   xml_attribs=False,
                                   postprocessor=lambda path, key, value: (key.rsplit("}", 1)[-1], value))
        except ExpatError as exc:
            raise ISAPIError("Recorder returned invalid XML") from exc

    def test_connection(self):
        if not self.get_device_info():
            raise ISAPIError("Recorder did not return device information")

    def playback_url(self, uri):
        parts = urlsplit(uri)
        if parts.hostname != self.host or parts.username is not None:
            return uri
        credentials = f"{quote(self.username, safe='')}:{quote(self.password, safe='')}"
        return parts._replace(netloc=f"{credentials}@{parts.netloc}").geturl()

    def search_recordings(self, track_id, start="2000-01-01T00:00:00Z",
                          end="2037-10-10T23:59:59Z"):
        span = {"startTime": start, "endTime": end}
        query = {
            "@version": "1.0", "@xmlns": SCHEMA,
            "searchID": str(uuid4()), "trackIDList": {"trackID": str(track_id)},
            "timeSpanList": {"timeSpan": span}, "maxResults": 64,
            "searchResultPosition": 0,
        }
        recordings = {}
        while True:
            response = self.request(HTTPMethod.POST, "/ISAPI/ContentMgmt/search",
                                    {"CMSearchDescription": query})
            result = response.get("CMSearchResult", {}) if isinstance(response, dict) else {}
            status = result.get("responseStatusStrg")
            if status == "NO MATCHES":
                break
            if status not in ("OK", "MORE"):
                raise ISAPIError(f"Unexpected recording search response for track {track_id}")
            page = (result.get("matchList") or {}).get("searchMatchItem", [])
            if isinstance(page, dict):
                page = [page]
            previous_count = len(recordings)
            for match in page:
                uri = match["mediaSegmentDescriptor"]["playbackURI"]
                recordings[uri] = match
            if status == "OK":
                break
            if len(recordings) > previous_count:
                query["searchResultPosition"] += len(page)
                continue
            # Older firmware ignores the offset. Restart at the last match,
            # retaining the boundary recording only once.
            last_start = page[-1]["timeSpan"]["startTime"] if page else None
            if not last_start or last_start <= span["startTime"]:
                raise ISAPIError(f"Recording search stopped advancing for track {track_id}")
            span["startTime"] = last_start
            query.update(searchID=str(uuid4()), searchResultPosition=0)
        return list(recordings.values())

    def download_media(self, uri):
        body = ET.Element("downloadRequest", version="1.0", xmlns=SCHEMA)
        ET.SubElement(body, "playbackURI").text = uri
        response = self.request_raw("GET", "/ISAPI/ContentMgmt/download",
                                    ET.tostring(body, encoding="utf-8"))
        if not 200 <= response.status_code < 300 or "xml" in response.headers.get("Content-Type", "").lower():
            detail = parse_sub_status(response.content) or f"HTTP {response.status_code}"
            raise ISAPIError(f"Recording download failed ({detail})", response.status_code)
        return response.content
