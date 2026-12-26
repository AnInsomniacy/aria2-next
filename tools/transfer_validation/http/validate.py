#!/usr/bin/env python3

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import sys
import time
import urllib.request
from email.utils import formatdate, parsedate_to_datetime
from urllib.parse import quote
from pathlib import Path

SUITE_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SUITE_ROOT))

from core.engine import EngineProcess
from core.report import run_validation
from core.runtime import RunDirectory, create_payload, free_port, sha256
from core.services import CaddyService, ToxiproxyService, WireMockService, post_json


def validate(run: RunDirectory, engine_path: Path | None) -> dict[str, object]:
    payload = run.fixtures / "payload.bin"
    expected = create_payload(payload, 16 * 1024 * 1024)
    # A date validator must predate the response, not describe fixture creation.
    os.utime(payload, (time.time() - 120, time.time() - 120))
    automatic_name = "resume-é-下载%20.bin"
    shutil.copyfile(payload, run.fixtures / automatic_name)
    with payload.open("rb") as source:
        block = source.read(1024 * 1024)
    (run.fixtures / "empty.bin").touch()
    (run.fixtures / "tiny.bin").write_bytes(block[:60651])
    large = run.fixtures / "large.bin"
    large_hash = hashlib.sha256()
    with large.open("wb") as output:
        for index in range(320):
            chunk = hashlib.sha256(index.to_bytes(8, "big")).digest() + block[32:]
            output.write(chunk)
            large_hash.update(chunk)

    results: dict[str, object] = {}
    with CaddyService(run, "http", run.fixtures) as caddy, WireMockService(
        run, "http"
    ) as wiremock, ToxiproxyService(run, "http") as proxy:
        wiremock.stub({
            "priority": 10,
            "request": {"method": "GET", "urlPath": "/payload.bin"},
            "response": {"proxyBaseUrl": caddy.base_url},
        })
        # Fault cases match any ranged request rather than a fixed byte range:
        # the engine sizes ranges adaptively. Scenario states make each fault
        # happen once.
        size = payload.stat().st_size
        tail_range = rf"bytes=[1-9][0-9]*-{size - 1}"
        # A slow tail: the first ranged request that reaches the end of the
        # file stalls, so only a duplicate of that range can finish it in time.
        wiremock.stub({
            "priority": 1,
            "scenarioName": "tail",
            "requiredScenarioState": "Started",
            "newScenarioState": "Raced",
            "request": {
                "method": "GET", "url": "/payload.bin?case=tail",
                "headers": {"Range": {"matches": tail_range}},
            },
            "response": {"proxyBaseUrl": caddy.base_url, "fixedDelayMilliseconds": 12000},
        })
        # A refused suffix: the first ranged request that reaches the end of
        # the file gets 503 with Retry-After 1; retry-wait=10 must still apply.
        wiremock.stub({
            "priority": 1,
            "scenarioName": "tail-retry",
            "requiredScenarioState": "Started",
            "newScenarioState": "Recovered",
            "request": {
                "method": "GET", "url": "/payload.bin?case=tail-retry",
                "headers": {"Range": {"matches": tail_range}},
            },
            "response": {"status": 503, "headers": {"Retry-After": "1"}},
        })
        # A download that fails partway: the first ranged request beside the
        # running one is answered 404, which ends the only source.
        wiremock.stub({
            "priority": 1,
            "scenarioName": "retried",
            "requiredScenarioState": "Started",
            "newScenarioState": "Failed",
            "request": {
                "method": "GET", "url": "/payload.bin?case=retried",
                "headers": {"Range": {"matches": "bytes=[1-9][0-9]*-.*"}},
            },
            "response": {"status": 404},
        })
        # A server capping connections per client, as pixeldrain does: ranged
        # requests beside a running transfer are refused with 403 until fewer
        # connections ask; the download continues instead of failing.
        for state, following in (("Started", "refused-1"), ("refused-1", "refused-2"),
                                 ("refused-2", "Recovered")):
            wiremock.stub({
                "priority": 1,
                "scenarioName": "capped-403",
                "requiredScenarioState": state,
                "newScenarioState": following,
                "request": {
                    "method": "GET", "url": "/payload.bin?case=capped-403",
                    "headers": {"Range": {"matches": "bytes=[1-9][0-9]*-.*"}},
                },
                "response": {"status": 403},
            })
        # Edge WAF / rate-limit 567 (e.g. TencentEdgeOne, rayburst#886):
        # extra ranged requests beside an active transfer are refused with 567.
        for state, following in (("Started", "refused-1"), ("refused-1", "refused-2"),
                                 ("refused-2", "Recovered")):
            wiremock.stub({
                "priority": 1,
                "scenarioName": "capped-567",
                "requiredScenarioState": state,
                "newScenarioState": following,
                "request": {
                    "method": "GET", "url": "/payload.bin?case=capped-567",
                    "headers": {"Range": {"matches": "bytes=[1-9][0-9]*-.*"}},
                },
                "response": {
                    "status": 567,
                    "headers": {"Content-Type": "text/html"},
                    "body": "<html>challenge</html>",
                },
            })
        # Persistent 567 challenge must back off and fail honestly even when
        # max-tries=0 instead of looping forever at 0 B/s.
        for case in ("persistent-567", "mirror-567"):
            wiremock.stub({
                "priority": 1,
                "request": {"method": "GET", "url": f"/payload.bin?case={case}"},
                "response": {
                    "status": 567,
                    "headers": {"Content-Type": "text/html"},
                    "body": "<html>challenge</html>",
                },
            })
        wiremock.stub({
            "priority": 1,
            "request": {
                "method": "GET", "url": "/payload.bin?case=delayed",
                "headers": {"Range": {"matches": "bytes=[1-9][0-9]*-.*"}},
            },
            "response": {
                "proxyBaseUrl": caddy.base_url, "fixedDelayMilliseconds": 3000,
            },
        })
        for code in (429, 503):
            wiremock.stub({
                "priority": 1,
                "scenarioName": f"retry-{code}",
                "requiredScenarioState": "Started",
                "newScenarioState": "Recovered",
                "request": {
                    "method": "GET", "url": f"/payload.bin?case=retry-{code}",
                    "headers": {"Range": {"matches": "bytes=[1-9][0-9]*-.*"}},
                },
                "response": {
                    "status": code, "headers": {"Retry-After": "1"},
                },
            })

        with urllib.request.urlopen(caddy.base_url + "/payload.bin") as response:
            etag = response.headers["ETag"]
            modified = response.headers["Last-Modified"]
        wiremock.file("payload.bin", payload)
        whole = {"status": 200, "bodyFileName": "payload.bin",
                 "headers": {"ETag": etag, "Last-Modified": modified}}
        for header in ("If-Match", "If-Unmodified-Since"):
            wiremock.stub({
                "priority": 1,
                "request": {"method": "GET", "url": "/download?token=fixture",
                            "headers": {header: {"matches": ".+"}}},
                "response": {"status": 412},
            })
        wiremock.stub({
            "priority": 10,
            "request": {"method": "GET", "url": "/download?token=fixture"},
            "response": {"status": 302, "headers": {
                "Location": "/payload.bin?case=redirect",
                "Set-Cookie": "fixture-session=valid; Path=/; HttpOnly",
                "ETag": '"redirect-not-file"',
            }},
        })
        wiremock.stub({
            "priority": 1,
            "request": {"method": "GET", "url": "/payload.bin?case=redirect",
                        "cookies": {"fixture-session": {"equalTo": "valid"}}},
            "response": {"proxyBaseUrl": caddy.base_url},
        })
        wiremock.stub({
            "priority": 2,
            "request": {"method": "GET", "url": "/payload.bin?case=redirect"},
            "response": {"status": 401},
        })
        # First responses are slow, so ranges are requested while they run
        # instead of loopback finishing the whole file first.
        def dribbled(headers: dict[str, str]) -> dict[str, object]:
            return {
                "status": 206, "bodyFileName": "payload.bin",
                "headers": {**headers, "Accept-Ranges": "bytes",
                            "Content-Range": f"bytes 0-{size - 1}/{size}"},
                "chunkedDribbleDelay": {"numberOfChunks": 64, "totalDuration": 2000},
            }

        wiremock.stub({
            "priority": 9,
            "request": {"method": "GET", "urlPath": "/payload.bin",
                        "headers": {"Range": {"equalTo": "bytes=0-"}}},
            "response": dribbled({"ETag": etag, "Last-Modified": modified,
                                  "Date": formatdate(usegmt=True)}),
        })

        for nonzero in (False, True):
            ranges_only = "bytes=[1-9][0-9]*-.*" if nonzero else "bytes=0-.*"
            date_headers = {"ETag": 'W/"weak"'}
            wiremock.stub({
                "priority": 1,
                "request": {
                    "method": "GET", "url": "/payload.bin?case=date",
                    "headers": {"Range": {"matches": ranges_only}},
                },
                "response": {"proxyBaseUrl": caddy.base_url, "headers": date_headers}
                if nonzero else dribbled({**date_headers, "Last-Modified": modified,
                                          "Date": formatdate(usegmt=True)}),
            })
            # Dynamic endpoints sometimes stamp each response with its current
            # time. Such dates must not become strong range validators.
            fresh_date = f"Tue, 08 Sep 2026 23:00:0{int(nonzero)} GMT"
            fresh_headers = {"ETag": 'W/"weak"', "Date": fresh_date,
                             "Last-Modified": fresh_date}
            wiremock.stub({
                "priority": 1,
                "request": {
                    "method": "GET", "url": "/payload.bin?case=fresh-date",
                    "headers": {"Range": {"matches": ranges_only}},
                },
                "response": {"proxyBaseUrl": caddy.base_url, "headers": fresh_headers}
                if nonzero else dribbled(fresh_headers),
            })
            wiremock.stub({
                "priority": 1,
                "request": {
                    "method": "GET", "url": "/payload.bin?case=bare-etag",
                    "headers": {"Range": {"matches":
                        "bytes=[1-9][0-9]*-.*" if nonzero else "bytes=0-.*"}},
                },
                "response": {
                    "proxyBaseUrl": caddy.base_url,
                    "headers": {
                        "ETag": etag.strip('"'),
                        "Last-Modified": "Fri, 24 Apr 2026 06:48:00 GMT",
                    },
                } if nonzero else dribbled({"ETag": etag.strip('"'),
                                            "Last-Modified": modified}),
            })
        # cloud.mail.ru answers the open range of the first request with
        # "bytes 0-/SIZE": the body still starts at byte 0, and later bounded
        # ranges are answered normally.
        open_tail = dribbled({"ETag": etag, "Last-Modified": modified,
                              "Date": formatdate(usegmt=True)})
        open_tail["headers"]["Content-Range"] = f"bytes 0-/{size}"
        wiremock.stub({
            "priority": 1,
            "request": {"method": "GET", "url": "/payload.bin?case=open-tail",
                        "headers": {"Range": {"matches": "bytes=0-.*"}}},
            "response": open_tail,
        })
        wiremock.stub({
            "priority": 2,
            "request": {"method": "GET", "url": "/payload.bin?case=open-tail"},
            "response": {"proxyBaseUrl": caddy.base_url},
        })
        # QQ Mail attachments answer "bytes=0-0" with 200 and only that byte,
        # under a range given with the wrong status, or with no range at all.
        wiremock.stub({
            "priority": 1,
            "request": {"method": "GET", "url": "/payload.bin?case=range-as-200",
                        "headers": {"Range": {"equalTo": "bytes=0-0"}}},
            "response": {"status": 200, "body": "x",
                         "headers": {"Content-Range": f"bytes 0-0/{size}"}},
        })
        wiremock.stub({
            "priority": 1,
            "request": {"method": "GET", "url": "/payload.bin?case=byte-as-200",
                        "headers": {"Range": {"equalTo": "bytes=0-0"}}},
            "response": {"status": 200, "body": "x"},
        })
        # A server that never offers ranges answers every request in full.
        wiremock.stub({
            "priority": 1,
            "request": {"method": "GET", "url": "/payload.bin?case=unranged"},
            "response": whole,
        })
        for case in ("ignored", "changed-200", "changed-206", "changed-412", "416"):
            response = whole
            if case == "changed-200":
                response = {**whole, "headers": {"ETag": '"changed"'}}
            elif case == "changed-206":
                # A changed file has a new date as well; a new tag alone
                # under the same date and length reads as a rotating tag.
                response = {"proxyBaseUrl": caddy.base_url,
                            "headers": {"ETag": '"changed"',
                                        "Last-Modified": "Mon, 07 Sep 2026 08:00:00 GMT"}}
            elif case in ("changed-412", "416"):
                response = {"status": 412 if case == "changed-412" else 416}
            wiremock.stub({
                "priority": 1,
                "request": {"method": "GET", "url": f"/payload.bin?case={case}",
                            "headers": {"Range": {"matches": "bytes=[1-9][0-9]*-.*"}}},
                "response": response,
            })

        # A signed entry point is not a range server. Reuse its validated
        # destination, and serialize refresh when that destination expires.
        # The first stream from the old destination is slow, so the ranged
        # requests meet the expiry while it runs.
        size = payload.stat().st_size
        for expired_code in (401, 403, 404):
            entry = f"/entry?refresh={expired_code}"
            old = f"/payload.bin?case=endpoint-old-{expired_code}"
            new = f"/payload.bin?case=endpoint-new-{expired_code}"
            for state, next_state, response in (
                ("Started", "issued", {"status": 302, "headers": {"Location": old}}),
                ("issued", "retry", {"status": 503, "headers": {"Retry-After": "1"}}),
                ("retry", "renewed", {"status": 302, "headers": {"Location": new}}),
            ):
                wiremock.stub({
                    "scenarioName": f"endpoint-refresh-{expired_code}",
                    "requiredScenarioState": state, "newScenarioState": next_state,
                    "request": {"method": "GET", "url": entry},
                    "response": response,
                })
            wiremock.stub({
                "priority": 1,
                "request": {"method": "GET", "url": old,
                            "headers": {"Range": {"matches": "bytes=[1-9][0-9]*-.*"}}},
                "response": {"status": expired_code},
            })
            wiremock.stub({
                "priority": 2,
                "request": {"method": "GET", "url": old},
                "response": {
                    "status": 206, "bodyFileName": "payload.bin",
                    "headers": {"Content-Range": f"bytes 0-{size - 1}/{size}"},
                    "chunkedDribbleDelay": {"numberOfChunks": 64, "totalDuration": 4000},
                },
            })
            wiremock.stub({
                "priority": 20, "request": {"method": "GET", "url": entry},
                "response": {"status": 403},
            })
        wiremock.stub({
            "priority": 20, "request": {"method": "GET", "url": "/entry?once"},
            "response": {"status": 403},
        })
        wiremock.stub({
            "scenarioName": "endpoint-once", "requiredScenarioState": "Started",
            "newScenarioState": "issued",
            "request": {"method": "GET", "url": "/entry?once"},
            "response": {"status": 302, "headers": {
                "Location": "/payload.bin?case=endpoint-once"}},
        })
        wiremock.stub({
            "request": {"method": "GET", "url": "/entry?credentials",
                        "headers": {"Authorization": {"equalTo": "Bearer fixture"}}},
            "response": {"status": 302, "headers": {
                "Location": f"http://localhost:{wiremock.port}/payload.bin?case=credentials"}},
        })
        wiremock.stub({
            "priority": 1,
            "request": {"method": "GET", "url": "/payload.bin?case=credentials",
                        "headers": {"Authorization": {"absent": True},
                                    "Cookie": {"absent": True}}},
            "response": {"proxyBaseUrl": caddy.base_url},
        })
        wiremock.stub({
            "priority": 2,
            "request": {"method": "GET", "url": "/payload.bin?case=credentials"},
            "response": {"status": 403},
        })
        wiremock.stub({
            "request": {"method": "GET", "url": "/entry?family-bound"},
            "response": {"status": 302, "headers": {
                "Location": f"http://localhost:{wiremock.port}/payload.bin?case=family-bound"}},
        })
        wiremock.stub({
            "priority": 1,
            "request": {"method": "GET", "url": "/payload.bin?case=family-bound"},
            "response": {"status": 403},
        })

        wiremock.stub({
            "request": {"method": "GET", "url": "/named-download"},
            "response": {"status": 200, "base64Body": base64.b64encode(block).decode(),
                         "headers": {"Content-Disposition": "attachment; filename=fallback.bin; filename*=UTF-8''report-%E4%B8%AD%E6%96%87%2520.bin"}},
        })
        # URLs without a file name take their extension from the response type.
        for path, content_type in [
            ("/typed/video/?mime_type=video_mp4", "video/mp4"),
            ("/typed/song", 'audio/mpeg; codecs="mp3"'),
            ("/typed/page/", "text/html"),
        ]:
            wiremock.stub({
                "request": {"method": "GET", "url": path},
                "response": {"status": 200, "base64Body": base64.b64encode(block).decode(),
                             "headers": {"Content-Type": content_type}},
            })
        wiremock.stub({
            "request": {"method": "GET", "url": "/name-redirect"},
            "response": {"status": 302, "headers": {"Location": wiremock.base_url + "/named-download"}},
        })
        wiremock.stub({
            "priority": 1,
            "request": {"method": "GET", "url": "/payload.bin?case=naming-resume"},
            "response": {"proxyBaseUrl": caddy.base_url, "headers": {"Content-Disposition": "attachment; filename=resume%20.bin"}},
        })
        # A cache that answers a range with the length of a compressed copy
        # but sends the whole uncompressed body (gh-proxy, rayburst#695).
        wiremock.file("tiny.bin", run.fixtures / "tiny.bin")
        wiremock.stub({
            "priority": 1,
            "request": {"method": "GET", "url": "/tiny.bin?case=understated",
                        "headers": {"Range": {"matches": "bytes=.*"}}},
            "response": {
                "status": 206, "bodyFileName": "tiny.bin",
                "headers": {"Content-Range": "bytes 0-9999/10000"},
                "chunkedDribbleDelay": {"numberOfChunks": 8, "totalDuration": 400},
            },
        })
        wiremock.stub({
            "priority": 2,
            "request": {"method": "GET", "url": "/tiny.bin?case=understated"},
            "response": {"proxyBaseUrl": caddy.base_url},
        })
        # A 206 that does not place its body: no Content-Range at all
        # (cloud.mail.ru, rayburst#734), or one starting elsewhere than asked.
        # Both are read as a server that ignores ranges.
        wiremock.stub({
            "priority": 1,
            "request": {"method": "GET", "url": "/payload.bin?case=no-content-range",
                        "headers": {"Range": {"matches": "bytes=.*"}}},
            "response": {"status": 206, "bodyFileName": "payload.bin"},
        })
        wiremock.stub({
            "priority": 1,
            "request": {"method": "GET", "url": "/payload.bin?case=misplaced-range",
                        "headers": {"Range": {"matches": "bytes=[1-9][0-9]*-.*"}}},
            "response": {
                "status": 206, "bodyFileName": "payload.bin",
                "headers": {"Content-Range": f"bytes 0-{size - 1}/{size}"},
            },
        })
        engine = EngineProcess(run, "engine", engine_path)
        session = run.state / "download.session"
        engine.start([f"--save-session={session}"])
        options = {
            "stream-max-connections": "64",
            "max-tries": "4",
            "retry-wait": "1",
            "auto-file-renaming": "false",
        }

        def check(
            name: str, url: str, overrides: dict[str, str] | None = None,
            digest: str = expected, restart: bool = False,
        ) -> str:
            started = time.monotonic()
            gid = engine.add_uri(
                url, {**options, "out": name, **(overrides or {})}
            )
            if restart:
                engine.rpc.wait_status(gid, "complete", 30)
            else:
                engine.rpc.wait_complete(gid, 30)
            if sha256(engine.download_dir / name) != digest:
                raise RuntimeError(f"Payload digest mismatch: {name}")
            results[name] = round(time.monotonic() - started, 3)
            return gid

        try:
            for label, overrides, expected_name in [
                ("response", {}, "report-中文%20.bin"),
                ("hint", {"filename-hint": "README"}, "report-中文%20.bin"),
                ("browser", {"filename-hint": "browser%20.bin", "filename-hint-source": "browser"}, "browser%20.bin"),
                ("explicit", {"out": "chosen%20.bin", "filename-hint": "ignored.bin"}, "chosen%20.bin"),
            ]:
                directory = engine.download_dir / ("naming-" + label)
                gid = engine.add_uri(wiremock.base_url + "/name-redirect", {
                    **options, "dir": str(directory), "stream-max-connections": "1", **overrides,
                })
                task = engine.rpc.wait_complete(gid, 30)
                output = directory / expected_name
                if Path(task["files"][0]["path"]) != output or sha256(output) != hashlib.sha256(block).hexdigest():
                    raise RuntimeError(f"Response filename or payload mismatch: {label}")
                if (directory / "name-redirect").exists():
                    raise RuntimeError("A provisional filename was written before response naming")
                results["filename-" + label] = "passed"
            for label, path, overrides, expected_name in [
                ("typed-index", "/typed/video/?mime_type=video_mp4", {}, "index.mp4"),
                ("typed-stem", "/typed/song", {}, "song.mp3"),
                ("typed-page", "/typed/page/", {}, "index.html"),
                ("typed-hint", "/typed/video/?mime_type=video_mp4",
                 {"filename-hint": "Night snack", "filename-hint-source": "suggested"}, "Night snack.mp4"),
            ]:
                directory = engine.download_dir / ("naming-" + label)
                gid = engine.add_uri(wiremock.base_url + path, {
                    **options, "dir": str(directory), "stream-max-connections": "1", **overrides,
                })
                task = engine.rpc.wait_complete(gid, 30)
                if Path(task["files"][0]["path"]) != directory / expected_name:
                    raise RuntimeError(f"Typed response filename mismatch: {label}: {task['files'][0]['path']}")
                results["filename-" + label] = "passed"
            resume_dir = engine.download_dir / "naming-resume"
            resume_dir.mkdir()
            shutil.copyfile(payload, resume_dir / "resume%20.bin")
            gid = engine.add_uri(wiremock.base_url + "/payload.bin?case=naming-resume", {
                **options, "dir": str(resume_dir), "continue": "true",
            })
            task = engine.rpc.wait_complete(gid, 30)
            if sha256(resume_dir / "resume%20.bin") != expected or Path(task["files"][0]["path"]).name != "resume%20.bin":
                raise RuntimeError("Response naming did not retain the existing download")
            results["filename-existing-output"] = "passed"
            original = f"{caddy.base_url}/replaced-before-start.bin"
            replacement = f"{caddy.base_url}/payload.bin"
            gid = engine.add_uri(original, {
                **options, "out": "changed-uri.bin", "pause": "true",
            })
            changed = engine.rpc.call("aria2.changeUri", [
                gid, 1, [original], [replacement],
            ])
            if changed != [1, 1]:
                raise RuntimeError(f"URI replacement count mismatch: {changed}")
            engine.rpc.call("aria2.unpause", [gid])
            engine.rpc.wait_complete(gid, 30)
            if sha256(engine.download_dir / "changed-uri.bin") != expected:
                raise RuntimeError("URI replacement did not reach the stream backend")
            results["changedUri"] = "replacement downloaded with matching SHA-256"
            # A paused task keeps its chosen name; a second task for the
            # same output must not adopt or share it.
            shared_dir = engine.download_dir / "shared-output"
            shared = {"dir": str(shared_dir), "out": "shared.bin", "continue": "true", "auto-file-renaming": "true"}
            held = engine.add_uri(f"{caddy.base_url}/payload.bin?shared=held", {**options, **shared, "pause": "true"})
            second = engine.add_uri(f"{caddy.base_url}/payload.bin?shared=second", {**options, **shared})
            second_path = Path(engine.rpc.wait_complete(second, 30)["files"][0]["path"])
            engine.rpc.call("aria2.unpause", [held])
            held_path = Path(engine.rpc.wait_complete(held, 30)["files"][0]["path"])
            if (held_path.name, second_path.name) != ("shared.bin", "shared.1.bin") or any(
                    sha256(path) != expected for path in (held_path, second_path)):
                raise RuntimeError(f"Two downloads shared one output file: {held_path.name}, {second_path.name}")
            results["sharedOutput"] = "passed"
            # remote-time decides between the server's Last-Modified and the
            # completion time; the default keeps the completion time.
            server_time = "Fri, 24 Apr 2026 06:48:00 GMT"
            wiremock.stub({
                "priority": 1,
                "request": {"method": "GET", "urlPath": "/payload.bin",
                            "queryParameters": {"case": {"equalTo": "dated"}}},
                "response": {"status": 200, "bodyFileName": "payload.bin",
                             "headers": {"Last-Modified": server_time}},
            })
            started_at = time.time()
            for name, remote in (("dated-server.bin", "true"), ("dated-local.bin", "false")):
                check(name, f"{wiremock.base_url}/payload.bin?case=dated", {"remote-time": remote})
            server_mtime = parsedate_to_datetime(server_time).timestamp()
            if abs((engine.download_dir / "dated-server.bin").stat().st_mtime - server_mtime) > 2:
                raise RuntimeError("remote-time=true did not apply the server time")
            if (engine.download_dir / "dated-local.bin").stat().st_mtime < started_at - 2:
                raise RuntimeError("remote-time=false kept the server time")
            results["remoteTime"] = "passed"
            check("endpoint-once.bin", f"{wiremock.base_url}/entry?once")
            for expired_code in (401, 403, 404):
                check(f"endpoint-refresh-{expired_code}.bin",
                      f"{wiremock.base_url}/entry?refresh={expired_code}")
            check("endpoint-credentials.bin", f"{wiremock.base_url}/entry?credentials",
                  {"header": "Authorization: Bearer fixture\nCookie: manual=private"})
            # TCP/HTTP setup succeeds immediately on IPv6, but its body is
            # slow. The IPv4 listener serves the same bytes at the same port.
            dual_port = free_port()
            post_json(f"{proxy.api_url}/proxies", {
                "name": "fast-ipv4", "listen": f"127.0.0.1:{dual_port}",
                "upstream": f"127.0.0.1:{caddy.port}", "enabled": True,
            })
            proxy.add_toxic("fast-ipv4", "latency", "latency", {"latency": 100})
            post_json(f"{proxy.api_url}/proxies", {
                "name": "slow-ipv6", "listen": f"[::1]:{dual_port}",
                "upstream": f"127.0.0.1:{caddy.port}", "enabled": True,
            })
            proxy.add_toxic("slow-ipv6", "bandwidth", "bandwidth", {"rate": 32})
            dual_gid = check("dual-stack.bin", f"http://localhost:{dual_port}/payload.bin")
            if results["dual-stack.bin"] > 8:
                raise RuntimeError("The download remained on the slow IPv6 body path")
            # Delayed IPv4 workers must remain usable while IPv6 makes progress.
            # Verify actual payload on both routes after the buffered log flushes.
            wiremock.stub({
                "priority": 1,
                "request": {"method": "GET", "url": "/payload.bin?case=late-family"},
                "response": {"proxyBaseUrl": caddy.base_url,
                             "fixedDelayMilliseconds": 2500},
            })
            delayed_port = free_port()
            post_json(f"{proxy.api_url}/proxies", {
                "name": "delayed-ipv4", "listen": f"127.0.0.1:{delayed_port}",
                "upstream": f"127.0.0.1:{wiremock.port}", "enabled": True,
            })
            post_json(f"{proxy.api_url}/proxies", {
                "name": "early-ipv6", "listen": f"[::1]:{delayed_port}",
                "upstream": f"127.0.0.1:{caddy.port}", "enabled": True,
            })
            proxy.add_toxic("early-ipv6", "bandwidth", "bandwidth", {"rate": 32})
            delayed_gid = check(
                "delayed-family.bin",
                f"http://localhost:{delayed_port}/payload.bin?case=late-family",
            )
            # A healthy alternate must remain available after an early loss.
            # Change the incumbent's bandwidth only after useful progress,
            # using Toxiproxy rather than a custom HTTP implementation.
            changing_port = free_port()
            for family, listen, rate in (("ipv4", "127.0.0.1", 1024),
                                         ("ipv6", "[::1]", 2048)):
                name = f"changing-{family}"
                post_json(f"{proxy.api_url}/proxies", {
                    "name": name, "listen": f"{listen}:{changing_port}",
                    "upstream": f"127.0.0.1:{caddy.port}", "enabled": True,
                })
                proxy.add_toxic(name, "bandwidth", "bandwidth", {"rate": rate})
            proxy.add_toxic("changing-ipv4", "latency", "latency", {"latency": 100})
            started = time.monotonic()
            changing_gid = engine.add_uri(f"http://localhost:{changing_port}/payload.bin",
                {**options, "out": "changing-family.bin", "stream-max-connections": "4"})
            while time.monotonic() - started < 10:
                progress = engine.rpc.call("aria2.tellStatus", [changing_gid])
                if int(progress["completedLength"]) >= 8 * 1024 * 1024:
                    break
                time.sleep(0.05)
            else:
                raise RuntimeError("The changing-path fixture did not reach its transition")
            post_json(f"{proxy.api_url}/proxies/changing-ipv6/toxics/bandwidth",
                      {"attributes": {"rate": 32}})
            engine.rpc.wait_complete(changing_gid, 20)
            if sha256(engine.download_dir / "changing-family.bin") != expected:
                raise RuntimeError("Path reassignment corrupted the payload")
            results["changingFamily"] = round(time.monotonic() - started, 3)
            # A destination can be authorized on one address family only.
            # Rejection of a discovery transfer must not expire its good peer.
            post_json(f"{proxy.api_url}/proxies", {
                "name": "family-bound", "listen": f"[::1]:{wiremock.port}",
                "upstream": f"127.0.0.1:{caddy.port}", "enabled": True,
            })
            proxy.add_toxic("family-bound", "bandwidth", "bandwidth", {"rate": 16384})
            with EngineProcess(run, "family-bound", engine_path) as bound:
                bound.rpc.call("aria2.changeGlobalOption", [{"log-level": "trace"}])
                started = time.monotonic()
                bound_gid = bound.add_uri(f"{wiremock.base_url}/entry?family-bound",
                    {**options, "out": "payload.bin", "retry-wait": "10"})
                bound.rpc.wait_complete(bound_gid, 8)
                if sha256(bound.download_dir / "payload.bin") != expected:
                    raise RuntimeError("Address-family-bound destination corrupted the payload")
                results["familyBoundEndpoint"] = round(time.monotonic() - started, 3)
            if not re.search(r"over IPv[46] failed \(HTTP 403\)",
                             bound.engine_log.read_text(encoding="utf-8")):
                raise RuntimeError("The unavailable address family was not exercised")
            for connections in (1, 64):
                check(f"redirect-{connections}.bin",
                      f"{wiremock.base_url}/download?token=fixture",
                      {"stream-max-connections": str(connections)})
            check("bare-etag.bin", f"{wiremock.base_url}/payload.bin?case=bare-etag")
            check("open-tail.bin", f"{wiremock.base_url}/payload.bin?case=open-tail")
            check("fresh-date.bin", f"{wiremock.base_url}/payload.bin?case=fresh-date")
            automatic_url = f"{caddy.base_url}/{quote(automatic_name)}"
            for connections in (1, 64):
                directory = engine.download_dir / f"names-{connections}"
                directory.mkdir()
                gid = engine.add_uri(automatic_url, {
                    **options, "dir": str(directory),
                    "stream-max-connections": str(connections),
                })
                status = engine.rpc.wait_complete(gid, 30)
                output = directory / automatic_name
                if (Path(status["files"][0]["path"]) != output
                        or sha256(output) != expected):
                    raise RuntimeError("Automatic output filename mismatch")
            results["automaticFilename"] = "passed"
            # aria2.probe sees what a download would: redirects with the
            # cookies they set, the final URL, size and range support.
            probes = {
                "direct": engine.rpc.call("aria2.probe", [f"{caddy.base_url}/payload.bin"]),
                "redirect": engine.rpc.call("aria2.probe", [f"{wiremock.base_url}/download?token=fixture"]),
                "empty": engine.rpc.call("aria2.probe", [f"{caddy.base_url}/empty.bin"]),
                "missing": engine.rpc.call("aria2.probe", [f"{caddy.base_url}/missing.bin"]),
                "range-as-200": engine.rpc.call(
                    "aria2.probe", [f"{wiremock.base_url}/payload.bin?case=range-as-200"]),
                "byte-as-200": engine.rpc.call(
                    "aria2.probe", [f"{wiremock.base_url}/payload.bin?case=byte-as-200"]),
            }
            for case in ("direct", "redirect"):
                probe = probes[case]
                if (probe["status"] != "206" or probe["resumable"] != "true"
                        or probe["totalLength"] != str(size) or "error" in probe):
                    raise RuntimeError(f"Probe {case} mismatch: {probe}")
            if not probes["redirect"]["finalUrl"].endswith("/payload.bin?case=redirect"):
                raise RuntimeError(f"Probe lost the redirect: {probes['redirect']}")
            if (probes["empty"]["status"] != "200" or probes["empty"].get("totalLength") != "0"
                    or "error" in probes["empty"]):
                raise RuntimeError(f"Probe of an empty file: {probes['empty']}")
            if probes["missing"]["status"] != "404" or "error" not in probes["missing"]:
                raise RuntimeError(f"Probe of a missing file: {probes['missing']}")
            # The byte asked for is not taken for the whole file (connect#123).
            if probes["range-as-200"].get("totalLength") != str(size):
                raise RuntimeError(f"Probe ignored Content-Range on 200: {probes['range-as-200']}")
            if "totalLength" in probes["byte-as-200"]:
                raise RuntimeError(f"Probe took one byte for the file: {probes['byte-as-200']}")
            results["probe"] = "passed"
            for name in ("empty.bin", "tiny.bin"):
                check(name, f"{caddy.base_url}/{name}",
                      digest=sha256(run.fixtures / name))
            check("single.bin", f"{caddy.base_url}/payload.bin",
                  {"stream-max-connections": "1"})
            check("tls.bin", f"{wiremock.https_base_url}/payload.bin",
                  {"check-certificate": "false"})
            # Every connection through this proxy is cut after 3 MiB, so each
            # range ends early and its remainder must be requested again.
            short_port = proxy.create_proxy("short", caddy.port)
            # Below any fan-out range size, so every connection is cut short.
            proxy.add_toxic("short", "cut", "limit_data", {"bytes": 1024 * 1024})
            short_gid = check("short.bin", f"http://127.0.0.1:{short_port}/payload.bin",
                              {"retry-wait": "0"})
            for case in ("delayed", "tail", "retry-429", "retry-503"):
                check(f"{case}.bin",
                      f"{wiremock.base_url}/payload.bin?case={case}")
            check("capped-403.bin", f"{wiremock.base_url}/payload.bin?case=capped-403",
                  {"max-download-limit": "4M"})
            capped_567_gid = check(
                "capped-567.bin", f"{wiremock.base_url}/payload.bin?case=capped-567",
                {"max-download-limit": "4M", "retry-wait": "0"})
            persistent_567_gid = engine.add_uri(
                f"{wiremock.base_url}/payload.bin?case=persistent-567",
                {**options, "out": "persistent-567.bin", "max-tries": "0",
                 "max-file-not-found": "3", "retry-wait": "0"})
            persistent_567 = engine.rpc.wait_status(persistent_567_gid, "error", 30)
            if (persistent_567.get("errorCode") != "29"
                    or persistent_567.get("errorMessage") != "HTTP 567"):
                raise RuntimeError(
                    f"Persistent HTTP 567 failed unexpectedly: {persistent_567}")
            engine.rpc.call("aria2.removeDownloadResult", [persistent_567_gid])
            mirror_567_gid = str(engine.rpc.call("aria2.addUri", [
                [
                    f"{wiremock.base_url}/payload.bin?case=mirror-567",
                    f"{caddy.base_url}/payload.bin",
                ],
                {**options, "out": "mirror-567.bin", "max-tries": "0",
                 "max-file-not-found": "3", "retry-wait": "0"},
            ]))
            engine.rpc.wait_status(mirror_567_gid, "complete", 30)
            mirror_path = run.downloads / "mirror-567.bin"
            if sha256(mirror_path) != expected:
                raise RuntimeError("mirror-567.bin has the wrong digest")
            results["mirror-567.bin"] = "passed"
            # Retried as a new task naming the same file, as Rayburst does, the
            # download continues from the failed task's record: the allocated
            # file has its full length with holes (rayburst#767).
            failed = engine.add_uri(
                f"{wiremock.base_url}/payload.bin?case=retried",
                {**options, "out": "retried.bin", "file-allocation": "trunc",
                 "max-download-limit": "4M"})
            engine.rpc.wait_status(failed, "error", 30)
            check("retried.bin", f"{wiremock.base_url}/payload.bin?case=retried",
                  {"continue": "true", "file-allocation": "trunc"})
            engine.rpc.call("aria2.removeDownloadResult", [failed])
            if results["tail.bin"] >= 12:
                raise RuntimeError("The stalled tail was waited out instead of raced")
            # Bytes may still arrive on running connections, but no new
            # request may reach the server before retry-wait has passed.
            tail_gid = check(
                "tail-retry.bin", f"{wiremock.base_url}/payload.bin?case=tail-retry",
                {"retry-wait": "10", "stream-max-connections": "256"})

            for connections in (1, 2, 64, 256):
                check(f"conditional-{connections}.bin",
                      f"{wiremock.base_url}/payload.bin?case=conditional",
                      {"stream-max-connections": str(connections)})
            check("date.bin", f"{wiremock.base_url}/payload.bin?case=date")
            check("ignored.bin", f"{wiremock.base_url}/payload.bin?case=ignored",
                  restart=True)
            check("understated.bin", f"{wiremock.base_url}/tiny.bin?case=understated",
                  digest=hashlib.sha256(block[:60651]).hexdigest(), restart=True)
            check("no-content-range.bin",
                  f"{wiremock.base_url}/payload.bin?case=no-content-range")
            check("misplaced-range.bin",
                  f"{wiremock.base_url}/payload.bin?case=misplaced-range")
            ignored_done = time.time()
            # A file the task created is downloaded again when the remote
            # representation changes under it, so progress legitimately
            # returns to zero.
            for case in ("changed-200", "changed-206", "changed-412", "416"):
                check(f"owned-{case}.bin", f"{wiremock.base_url}/payload.bin?case={case}",
                      restart=True)
            # An existing file is only ever extended from the representation it
            # belongs to; otherwise the task fails and leaves it alone.
            for case in ("changed-200", "changed-206", "changed-412", "416", "ignored", "unranged"):
                name = f"protected-{case}.bin"
                path = engine.download_dir / name
                prefix = payload.read_bytes()[:4 * 1024 * 1024]
                path.write_bytes(prefix)
                gid = engine.add_uri(
                    f"{wiremock.base_url}/payload.bin?case={case}",
                    {**options, "out": name, "continue": "true"},
                )
                status = engine.rpc.wait_status(gid, "error", 10)
                saved = path.read_bytes()
                # Written blocks must come from the validated representation;
                # unwritten blocks of a pre-sized output remain zero.
                original = payload.read_bytes()
                block = 64 * 1024
                foreign = any(
                    saved[i:i + block] != original[i:i + block]
                    and saved[i:i + block].count(0) != len(saved[i:i + block])
                    for i in range(0, len(saved), block))
                if (status.get("errorCode") != "8" or not saved
                        or len(saved) > len(original) or foreign
                        or saved[:len(prefix)] != prefix):
                    raise RuntimeError(f"Unsafe range failure: {case}: {status}")
            results["conditionalResponses"] = "passed"

            # Native throttling keeps the 256-way transfer observable without
            # relying on an external server or a multi-gigabyte download.
            limited_port = proxy.create_proxy("fanout", caddy.port)
            proxy.add_toxic("fanout", "bandwidth", "bandwidth", {"rate": 2048})
            check("large.bin", f"http://127.0.0.1:{limited_port}/large.bin",
                  {"stream-max-connections": "256"}, large_hash.hexdigest())

            cut_port = proxy.create_proxy("cut", caddy.port)
            proxy.add_toxic("cut", "first_64k", "limit_data", {"bytes": 65536})
            gid = engine.add_uri(
                f"http://127.0.0.1:{cut_port}/payload.bin",
                {**options, "out": "cut.bin"},
            )
            time.sleep(0.5)
            proxy.remove_toxic("cut", "first_64k")
            engine.rpc.wait_complete(gid, 30)
            if sha256(engine.download_dir / "cut.bin") != expected:
                raise RuntimeError("Interrupted transfer digest mismatch")

            # Keep only the request evidence needed to detect lost or repeated
            # work; do not duplicate WireMock response bodies in the report.
            requests = []
            with urllib.request.urlopen(f"{wiremock.base_url}/__admin/requests",
                                        timeout=5) as response:
                events = json.load(response)["requests"]
            for event in events:
                entry = event["request"]
                if entry["method"] != "GET":
                    continue
                headers = {k.lower(): v for k, v in entry["headers"].items()}
                logged = entry["loggedDate"] / 1000
                requests.append({"url": entry["url"], "range": headers.get("range"),
                                 "time": logged,
                                 "status": event.get("response", {}).get("status"),
                                 "answered": logged
                                 + event.get("timing", {}).get("totalTime", 0) / 1000,
                                 "ifMatch": headers.get("if-match"),
                                 "ifRange": headers.get("if-range"),
                                 "ifUnmodifiedSince": headers.get("if-unmodified-since")})
            (run.logs / "http-requests.json").write_text(
                json.dumps(requests, indent=2)
            )

            def ranges(case):
                return [r["range"] for r in requests
                        if r["url"] == f"/payload.bin?case={case}"]

            # Credentials given for the entry point are never sent to its
            # redirect destination, so that destination stays usable; a
            # destination refused on one address family is kept for the other.
            entry_counts = {"/entry?once": 1, "/entry?credentials": 1,
                            "/entry?family-bound": 1}
            entry_counts.update({f"/entry?refresh={code}": 3 for code in (401, 403, 404)})
            for path, expected_count in entry_counts.items():
                if sum(r["url"] == path for r in requests) != expected_count:
                    raise RuntimeError(f"Repeated or missing endpoint resolution: {path}")

            for case, value in (("conditional", etag), ("bare-etag", etag),
                                ("date", modified), ("redirect", etag)):
                partial = [r for r in requests
                           if r["url"] == f"/payload.bin?case={case}"
                           and r["range"] and not r["range"].startswith("bytes=0-")]
                if not partial or any(r["ifRange"] != value or r["ifMatch"]
                                      or r["ifUnmodifiedSince"] for r in partial):
                    raise RuntimeError(f"Incorrect range precondition: {case}")
            # Ranges answered with the whole representation: the connection
            # from byte 0 carries on alone, so the file is fetched only once.
            if sum(r["url"] == "/payload.bin?case=ignored"
                   and r["time"] <= ignored_done
                   and (not r["range"] or r["range"].startswith("bytes=0-"))
                   for r in requests) != 1:
                raise RuntimeError("Range fallback fetched the file more than once")
            # "bytes 0-/SIZE" places its body; the download still splits.
            if not any(r["url"] == "/payload.bin?case=open-tail" and r["range"]
                       and not r["range"].startswith("bytes=0-") for r in requests):
                raise RuntimeError("An open Content-Range disabled ranged requests")
            fresh = [r for r in requests if r["url"] == "/payload.bin?case=fresh-date"]
            if (not any(r["range"] and not r["range"].startswith("bytes=0-") for r in fresh)
                    or any(r["ifRange"] or r["ifMatch"] or r["ifUnmodifiedSince"]
                           for r in fresh)):
                raise RuntimeError("An unqualified date became a range validator")

            # Requests of the same fan-out may reach the server shortly after
            # the refusal was answered; connection setup gets this much slack.
            setup = 0.1
            refused = sorted(r["answered"] for r in requests
                             if r["url"] == "/payload.bin?case=tail-retry"
                             and r["range"] and re.fullmatch(tail_range, r["range"]))
            later = [r["time"] for r in requests if r["url"] == "/payload.bin?case=tail-retry"
                     and refused and r["time"] > refused[0] + setup]
            if not refused or any(time < refused[0] + 10 for time in later):
                raise RuntimeError("A request was sent before the configured retry wait")
            # No new request reaches the server within Retry-After; a running
            # connection may still extend over the refused range.
            for code in (429, 503):
                url = f"/payload.bin?case=retry-{code}"
                answered = sorted(r["answered"] for r in requests
                                  if r["url"] == url and r["status"] == code)
                if not answered or any(
                        answered[0] + setup < r["time"] < answered[0] + 1
                        for r in requests if r["url"] == url):
                    raise RuntimeError(f"HTTP {code} retry was not honoured")
            # Persistent HTTP 567 must stop after exactly 3 stalled windows
            # with exponential backoff (1 s, then 2 s).
            persistent_567_reqs = sorted(
                (r for r in requests if r["url"] == "/payload.bin?case=persistent-567"),
                key=lambda r: r["time"],
            )
            if len(persistent_567_reqs) != 3:
                raise RuntimeError(
                    f"Persistent HTTP 567 sent {len(persistent_567_reqs)} requests instead of 3")
            if (persistent_567_reqs[1]["time"] - persistent_567_reqs[0]["answered"] < 0.85
                    or persistent_567_reqs[2]["time"] - persistent_567_reqs[1]["answered"] < 1.85):
                raise RuntimeError("Persistent HTTP 567 did not back off exponentially")
            stalled = [value for value in ranges("tail")
                       if value and re.fullmatch(tail_range, value)]
            if len(stalled) < 2:
                raise RuntimeError("Slow tail work was not reassigned")
            if len(ranges("tail")) > 2 * 64:
                raise RuntimeError("Tail requests exceeded the split and race budget")

            bare_gid = engine.add_uri(
                f"{wiremock.base_url}/payload.bin?case=bare-etag",
                {**options, "out": "bare-resume.bin", "max-download-limit": "1M"},
            )
            gid = engine.add_uri(
                automatic_url,
                {**options, "max-download-limit": "4M"},
            )
            time.sleep(0.2)
            engine.rpc.call("aria2.pause", [gid])
            paused = engine.rpc.wait_status(gid, "paused")
            if not 0 < int(paused["completedLength"]) < int(paused["totalLength"]):
                raise RuntimeError("Pause did not retain partial progress")
            engine.rpc.call("aria2.pause", [bare_gid])
            bare_paused = engine.rpc.wait_status(bare_gid, "paused")
            if not 0 < int(bare_paused["completedLength"]) < int(bare_paused["totalLength"]):
                raise RuntimeError("Bare ETag fixture did not reach partial progress")
            engine.rpc.call("aria2.saveSession")
            engine.stop()
            shutil.copyfile(engine.engine_log, run.logs / "before-restart.engine.log")
            engine.start([f"--save-session={session}", f"--input-file={session}"])
            bare_restored = engine.rpc.wait_status(bare_gid, "paused")
            if any(bare_restored[k] != bare_paused[k]
                   for k in ("totalLength", "completedLength")):
                raise RuntimeError(
                    "Bare ETag progress changed across restart: "
                    f"{bare_paused['completedLength']} -> {bare_restored['completedLength']}")
            engine.rpc.call("aria2.changeOption", [bare_gid, {"max-download-limit": "0"}])
            engine.rpc.call("aria2.unpause", [bare_gid])
            engine.rpc.wait_complete(bare_gid, 30)
            if sha256(engine.download_dir / "bare-resume.bin") != expected:
                raise RuntimeError("Bare ETag restart digest mismatch")
            restored = engine.rpc.wait_status(gid, "paused")
            if (any(restored[k] != paused[k]
                    for k in ("totalLength", "completedLength"))
                    or Path(restored["files"][0]["path"]) != engine.download_dir / automatic_name
                    or restored["files"][0]["path"] != paused["files"][0]["path"]):
                raise RuntimeError("Paused progress or filename changed across restart")
            engine.rpc.call("aria2.unpause", [gid])
            engine.rpc.wait_complete(gid, 30)
            if sha256(engine.download_dir / automatic_name) != expected:
                raise RuntimeError("Resumed transfer digest mismatch")

            gids = [
                engine.add_uri(
                    f"{caddy.base_url}/payload.bin",
                    {**options, "out": f"remove-{i}.bin", "max-download-limit": "1M"},
                ) for i in range(3)
            ]
            time.sleep(0.2)
            engine.rpc.call("aria2.forcePauseAll")
            for gid in gids:
                engine.rpc.wait_status(gid, "paused")
                engine.rpc.call("aria2.forceRemove", [gid])
            engine.rpc.call("aria2.purgeDownloadResult")
            if engine.rpc.call("aria2.tellActive") or engine.rpc.call(
                "aria2.tellWaiting", [0, 10]
            ):
                raise RuntimeError("Removed transfers remain in the engine")
            check("after-remove.bin", f"{caddy.base_url}/payload.bin")
            results["restartAndRemoval"] = "passed"

            # A crash mid-transfer: the last checkpoint and the session written
            # at an interval are all that survive.
            engine.stop()
            crash_options = [f"--save-session={session}", "--save-session-interval=1",
                             "--state-save-interval=1"]
            engine.start(crash_options)
            crash_gid = engine.add_uri(
                f"{caddy.base_url}/payload.bin",
                {**options, "out": "crash.bin", "max-download-limit": "4M"},
            )
            deadline = time.monotonic() + 15
            before = 0
            while time.monotonic() < deadline:
                before = int(engine.rpc.call("aria2.tellStatus", [crash_gid])["completedLength"])
                if before >= 6 * 1024 * 1024:
                    break
                time.sleep(0.1)
            time.sleep(1.5)  # a checkpoint and a session save after that point
            engine.kill()
            engine.start(crash_options + [f"--input-file={session}"])
            resumed = engine.rpc.call("aria2.tellStatus", [crash_gid])
            engine.rpc.wait_complete(crash_gid, 30)
            if sha256(engine.download_dir / "crash.bin") != expected:
                raise RuntimeError("Transfer resumed after a crash has the wrong digest")
            restart_log = engine.engine_log.read_text(encoding="utf-8", errors="replace")
            match = re.search(r"resuming .*crash\.bin at (\d+)/", restart_log)
            if not match or int(match.group(1)) < 4 * 1024 * 1024:
                raise RuntimeError(
                    f"A crash lost the checkpointed progress ({before} bytes before the crash, "
                    f"resumed: {match.group(1) if match else 'from zero'})")
            results["crashRecovery"] = {"beforeCrash": before, "resumedAt": int(match.group(1)),
                                        "statusAfterRestart": resumed.get("status")}
        finally:
            engine.stop()

        # The logger buffers debug output. Check the flushed pre-restart log,
        # rather than racing the logger immediately after RPC completion.
        retry_log = (run.logs / "before-restart.engine.log").read_text(encoding="utf-8")
        if not re.search(rf"{dual_gid}: connection \d+ received [1-9][0-9]* bytes over IPv6",
                         retry_log):
            raise RuntimeError("The slow IPv6 body path was not exercised")
        for family in ("4", "6"):
            if not re.search(
                rf"{delayed_gid}: connection \d+ received [1-9][0-9]* bytes over IPv{family}",
                retry_log,
            ):
                raise RuntimeError(f"The delayed-family case did not receive {family} payload")
        if not re.search(rf"{short_gid}: connection failed \((?:Transferred a partial file|"
                         r"The connection closed before|end of response with \d+ bytes missing)",
                         retry_log):
            raise RuntimeError("The short-response case was not exercised")
        delay = re.search(rf"{tail_gid}: .*retry in (\d+) ms", retry_log)
        if not delay or int(delay[1]) < 10000:
            raise RuntimeError("Retry diagnostics omit the actual scheduled wait")
        if not re.search(rf"{capped_567_gid}: server overloaded \(HTTP 567\)", retry_log):
            raise RuntimeError("capped-567 did not trigger overload handling")
        if not re.search(
            rf"{persistent_567_gid}: .*refused repeatedly \(HTTP 567\); giving up on source",
            retry_log,
        ):
            raise RuntimeError("persistent-567 did not log giving up on source")

    return {"sha256": expected, "runs": results}


if __name__ == "__main__":
    raise SystemExit(run_validation("http", validate))
